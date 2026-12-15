import asyncio
import os
import socket
from dataclasses import dataclass

from wakeonlan import BROADCAST_IP, DEFAULT_PORT, create_magic_packet

from bungalo import ipc
from bungalo.constants import Service
from bungalo.logger import CONSOLE
from bungalo.ssh import SSHManager

PROBE = 'echo "Connection test"'
SHUTDOWN = "sudo shutdown -h now"
ACTIONS = (PROBE, SHUTDOWN)


@dataclass
class ClientMachine:
    hostname: str
    username: str
    mac_address: str | None = None
    supports_wake_on_lan: bool = False


class ClientManager:
    def __init__(self, clients: list[ClientMachine]):
        self.clients = clients

    async def handle_request(self, payload: bytes) -> bool:
        # Neither a command line nor a hostname crosses this boundary.
        if len(payload) != 2:
            return False
        action, index = payload
        if action >= len(ACTIONS) or index >= len(self.clients):
            return False
        return await self._run(self.clients[index], ACTIONS[action])

    async def shutdown_clients(
        self, clients: list[ClientMachine]
    ) -> list[ClientMachine]:
        """Return only clients that still need a shutdown on the next low reading."""
        results = await asyncio.gather(
            *(self._run(client, SHUTDOWN) for client in clients)
        )
        return [client for client, ok in zip(clients, results, strict=True) if not ok]

    async def healthcheck(self) -> dict[str, bool]:
        """Check both pinned host identity and permission to run the harmless probe."""
        results = await asyncio.gather(
            *(self._run(client, PROBE) for client in self.clients)
        )
        return {
            f"{client.hostname}:{client.username}": ok
            for client, ok in zip(self.clients, results, strict=True)
        }

    async def wake_clients(self) -> None:
        """
        Send Wake-on-LAN magic packets to wake up all client machines.
        """
        for client in self.clients:
            if not client.supports_wake_on_lan:
                CONSOLE.print(
                    f"Skipping {client.hostname} because it doesn't support Wake-on-LAN"
                )
                continue
            if not client.mac_address:
                CONSOLE.print(
                    f"Skipping {client.hostname} because it doesn't have a MAC address"
                )
                continue

            try:
                packet = create_magic_packet(client.mac_address)
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.setblocking(False)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    await asyncio.get_running_loop().sock_sendto(
                        sock, packet, (BROADCAST_IP, DEFAULT_PORT)
                    )
            except Exception as e:
                CONSOLE.print(f"Failed to wake {client.hostname}: {str(e)}")

    async def _run(self, client: ClientMachine, command: str) -> bool:
        try:
            if os.environ.get("BUNGALO_ROLE") == Service.UPS:
                payload = bytes((ACTIONS.index(command), self.clients.index(client)))
                return await ipc.request(ipc.RUN / "power/control", payload)
            async with SSHManager().connect(client.hostname, client.username) as conn:
                await conn.run(command, timeout=10, check=True)
        except Exception as exc:
            CONSOLE.print(f"UPS command failed for {client.hostname}: {exc}")
            return False
        return True
