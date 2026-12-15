import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, AsyncGenerator, cast

from aiohttp import ClientError
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.async_listeners import AsyncSocketModeRequestListener
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient

from bungalo.config.config import SlackConfig
from bungalo.logger import LOGGER
from bungalo.plugins.bungalo_automations.messages import notice as notice


@dataclass
class SlackMessage:
    tid: str
    command_errored: bool = False


class MessageQueue:
    """
    A simple queue interface for receiving Slack messages.
    Provides a blocking .next() method to get the next message.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def next(self, timeout: float | None = None) -> dict[str, Any]:
        """
        Get the next message from the queue.

        :raises asyncio.TimeoutError: If no message is received within the timeout
        :return: The next message
        """
        return await asyncio.wait_for(
            self.queue.get(),
            timeout=timeout,
        )

    def _put(self, message: dict[str, Any]) -> None:
        """Internal method to add messages to the queue."""
        self.queue.put_nowait(message)


class SlackClient:
    """
    Async helper for long-running Slack interactions that need to:

    • start a new thread
    • listen for replies (without a public webhook)
    • post periodic updates to that thread
    • keep a single "status" message edited in-place (e.g. progress bar)

    The manager runs entirely over Socket Mode, so we don't need to separately
    expose a webhook over the public internet.

    """

    bot_token: str
    """
    xoxb-… token with `chat:write`, `channels:read`
    """

    app_token: str
    """
    xapp-… token with the `connections:write` scope
    """

    channel_id: str
    """
    destination channel (could be a DM id)
    """

    _web: AsyncWebClient

    def __init__(
        self,
        *,
        bot_token: str,
        app_token: str,
        channel_id: str,
    ):
        self.bot_token = bot_token
        self.app_token = app_token
        self.channel_id = channel_id

        self._web = AsyncWebClient(token=self.bot_token)
        self._channel_cache: dict[str, str] = {}

    @classmethod
    def from_config(
        cls, config: SlackConfig, channel: str | None = None
    ) -> "SlackClient":
        """Use the sender's channel when set, otherwise inherit the app default."""
        return cls(
            app_token=config.app_token,
            bot_token=config.bot_token,
            channel_id=channel if channel is not None else config.channel,
        )

    async def create_status(
        self, text: str, parent_ts: SlackMessage | None = None
    ) -> SlackMessage:
        """
        Post a message, can be used either for status reporting or threading.
        If Slack API call fails, returns a mock message with command_errored=True.
        """
        try:
            resp = await self._web.chat_postMessage(
                channel=await self._get_channel_id(),
                text=text,
                unfurl_links=False,
                unfurl_media=False,
                thread_ts=(
                    parent_ts.tid
                    if parent_ts and not parent_ts.command_errored
                    else None
                ),
            )
            thread_id = resp["ts"]
            if not isinstance(thread_id, str):
                raise ValueError("Slack returned a non-string thread ID")
            return SlackMessage(tid=thread_id, command_errored=False)
        except (SlackApiError, ValueError, ClientError, TimeoutError) as e:
            LOGGER.error(
                "Failed to post status to %s (%s)",
                self.channel_id,
                e.response.get("error")
                if isinstance(e, SlackApiError)
                else type(e).__name__,
            )
            return SlackMessage(tid="error", command_errored=True)

    async def update_status(self, status_ts: SlackMessage, new_text: str) -> None:
        """
        Replace the contents of the message identified by `status_ts`.
        Allows for updating status messages (e.g. progress 0 % → 100 %).
        No-ops if the original message had an error.
        """
        if status_ts.command_errored:
            LOGGER.error("Skipping status update for previously failed Slack message")
            return

        try:
            await self._web.chat_update(
                channel=await self._get_channel_id(),
                ts=status_ts.tid,
                text=new_text,
            )
        except SlackApiError as e:
            LOGGER.error(f"Failed to update Slack status message: {e}")

    async def delete_message(self, message: SlackMessage) -> None:
        """Remove a message this bot posted."""
        try:
            await self._web.chat_delete(
                channel=await self._get_channel_id(), ts=message.tid
            )
        except SlackApiError as e:
            LOGGER.error(f"Failed to delete Slack message: {e}")

    async def add_reaction(self, message: SlackMessage, emoji: str) -> None:
        """React to a message. Requires `reactions:write`; a failure is only logged."""
        try:
            await self._web.reactions_add(
                channel=await self._get_channel_id(),
                timestamp=message.tid,
                name=emoji,
            )
        except SlackApiError as e:
            if e.response["error"] != "already_reacted":
                LOGGER.error(f"Failed to react to Slack message: {e}")

    async def upload_file(
        self,
        parent: SlackMessage,
        *,
        content: bytes,
        filename: str,
        title: str,
    ) -> None:
        """Attach a file to a thread. Requires `files:write`; raises on failure."""
        await self._web.files_upload_v2(
            channel=await self._get_channel_id(),
            thread_ts=parent.tid,
            file=content,
            filename=filename,
            title=title,
        )

    async def list_thread_replies(
        self, parent: SlackMessage, *, after_ts: str
    ) -> list[dict[str, Any]]:
        """
        People's replies in a thread newer than `after_ts`, oldest first. Reads
        history, so replies made while Bungalo was down are still returned.
        """
        channel = await self._get_channel_id()
        replies: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            response = await self._web.conversations_replies(
                channel=channel,
                ts=parent.tid,
                oldest=after_ts,
                limit=200,
                cursor=cursor,
            )
            replies += [
                message
                for message in response.get("messages") or []
                if Decimal(message["ts"]) > Decimal(after_ts)
                and message["ts"] != parent.tid
                and not message.get("bot_id")
                and message.get("subtype") in (None, "thread_broadcast")
            ]
            metadata = response.get("response_metadata") or {}
            cursor = metadata.get("next_cursor")
            if not cursor:
                return sorted(replies, key=lambda m: Decimal(m["ts"]))

    @asynccontextmanager
    async def listen_for_replies(
        self,
        parent_ts: SlackMessage,
        *,
        user_filter: set[str] | None = None,
    ) -> AsyncGenerator[MessageQueue, None]:
        """
        Listen for replies in a thread.

        Usage:
        ```python
        async with client.listen_for_replies(thread_ts) as queue:
            message = await queue.next()
        ```

        If the parent message had an error, yields an empty queue that will timeout.

        :param parent_ts: Thread to listen to
        :param timeout: Maximum time to wait for each message
        :param user_filter: Optional set of user IDs to filter messages by
        :return: A MessageQueue that yields messages matching the criteria
        :raises asyncio.TimeoutError: If no message is received within the timeout
        """
        if parent_ts.command_errored:
            LOGGER.error("Skipping reply listener for previously failed Slack message")
            queue = MessageQueue()
            yield queue
            return

        try:
            async with self.use_socket() as slack_socket:
                queue = MessageQueue()

                async def _push(
                    client: SocketModeClient, req: SocketModeRequest
                ) -> None:
                    LOGGER.info(f"Received Slack event: {req.type}")
                    if req.type != "events_api":
                        return
                    evt = req.payload.get("event", {})
                    if (
                        evt.get("type") == "message"
                        and evt.get("thread_ts") == parent_ts.tid
                        and evt.get("subtype") is None  # ignore edits, bot_msgs, etc.
                        and (user_filter is None or evt.get("user") in user_filter)
                    ):
                        queue._put(evt)

                slack_socket.socket_mode_request_listeners.append(
                    cast(AsyncSocketModeRequestListener, _push)
                )

                try:
                    yield queue
                finally:
                    slack_socket.socket_mode_request_listeners.remove(
                        cast(AsyncSocketModeRequestListener, _push)
                    )
        except SlackApiError as e:
            LOGGER.error(f"Failed to establish Slack socket connection: {e}")
            queue = MessageQueue()
            yield queue

    @asynccontextmanager
    async def use_socket(self):
        slack_socket = SocketModeClient(
            app_token=self.app_token,
            web_client=self._web,
        )
        # ensure events are ACKed automatically
        slack_socket.socket_mode_request_listeners.append(
            cast(AsyncSocketModeRequestListener, self._auto_ack)
        )
        await slack_socket.connect()
        try:
            yield slack_socket
        finally:
            await slack_socket.close()

    @staticmethod
    async def _auto_ack(client: SocketModeClient, req: SocketModeRequest) -> None:
        """
        Slack *requires* every envelope-id be ACKed; ignoring this will disconnect
        the app after ~10 seconds.
        """
        if req.envelope_id:  # not every request type needs an ACK, but guard anyway
            await client.send_socket_mode_response(
                SocketModeResponse(envelope_id=req.envelope_id)
            )

    async def _get_channel_id(self):
        return (
            self.channel_id
            if self.channel_id.startswith(("C", "G", "D"))
            else await self._channel_id_from_name(self.channel_id.lstrip("#"))
        )

    async def _channel_id_from_name(self, name: str) -> str:
        # requires channels:read
        if name in self._channel_cache:
            return self._channel_cache[name]

        responses = await self._web.conversations_list(limit=1000)
        channels = responses["channels"]
        if channels is None:
            raise ValueError("Failed to fetch channels")
        for ch in channels:
            if ch["name"] == name:
                self._channel_cache[name] = ch["id"]
                return ch["id"]
        raise ValueError(f"Channel #{name} not found or bot not invited")
