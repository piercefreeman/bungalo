import asyncio
import sys
from datetime import timedelta
from traceback import format_exc

from bungalo.app_manager import AppManager
from bungalo.config import BungaloConfig
from bungalo.constants import NUT_SERVER_PORT
from bungalo.logger import CONSOLE, LOGGER
from bungalo.nut.battery import UPSMonitor
from bungalo.nut.bootstrap import bootstrap_nut, check_nut_status
from bungalo.nut.client_manager import ClientMachine, ClientManager
from bungalo.slack import SlackClient, notice


async def _notify(slack_client: SlackClient, message: str) -> None:
    try:
        async with asyncio.timeout(5):
            await slack_client.create_status(message)
    except Exception:
        LOGGER.exception("UPS notification failed")


async def run_ups_monitor(config: BungaloConfig):
    """Poll local NUT and check client access independently of USB driver ownership."""
    client_manager = ClientManager(
        [
            ClientMachine(
                hostname=client.local_ip,
                username=client.username,
            )
            for client in config.nut.managed_hardware
        ]
    )
    slack_client = SlackClient.from_config(config.slack, config.nut.slack_channel)
    app_manager = AppManager.get()
    service_name = "nut_monitor"

    await app_manager.update_service(
        service_name,
        state="running",
        detail="Initializing UPS monitoring service",
    )

    tasks = [
        poll_task(
            client_manager,
            slack_client,
            config,
            app_manager=app_manager,
            service_name=service_name,
        ),
        healthcheck_task(
            client_manager,
            slack_client,
            app_manager=app_manager,
            service_name=service_name,
        ),
    ]
    if sys.platform == "linux" and not config.nut.external:
        tasks.append(
            bootstrap_task(
                slack_client,
                config.nut.bootstrap_retry_interval,
                app_manager=app_manager,
                service_name=service_name,
            )
        )
    await asyncio.gather(*tasks)


async def bootstrap_task(
    slack_client: SlackClient,
    retry_interval: timedelta,
    *,
    app_manager: AppManager | None = None,
    service_name: str = "nut_monitor",
):
    """Start NUT and recover the local driver if telemetry stops."""
    bootstrap_successful = False

    while True:
        if not bootstrap_successful:
            try:
                LOGGER.info("Attempting to bootstrap NUT...")
                await bootstrap_nut()
                await _notify(slack_client, notice("UPS monitor", "Online"))
                if app_manager:
                    await app_manager.update_service(
                        service_name,
                        state="running",
                        detail="NUT bootstrap completed successfully",
                    )
                bootstrap_successful = True
                LOGGER.info("NUT bootstrap successful, monitoring for failures...")
            except Exception as e:
                error_msg = f"Failed to bootstrap NUT: {e}"
                CONSOLE.print(f"[red]{error_msg}[/red]")
                LOGGER.error(f"{error_msg}\n{format_exc()}")
                await _notify(
                    slack_client, notice("UPS monitor", "Startup failed", str(e))
                )
                if app_manager:
                    await app_manager.update_service(
                        service_name,
                        state="error",
                        detail=error_msg,
                    )
                LOGGER.info(
                    f"Retrying NUT bootstrap in {retry_interval.total_seconds()} seconds..."
                )
                await asyncio.sleep(retry_interval.total_seconds())
                continue

        # If bootstrap was successful, check if NUT is still running
        try:
            if not await check_nut_status():
                LOGGER.warning(
                    "NUT is no longer responding, will attempt to re-bootstrap"
                )
                await _notify(slack_client, notice("UPS monitor", "Reconnecting"))
                bootstrap_successful = False
                continue
        except Exception as e:
            LOGGER.error(f"Error checking NUT status: {e}")
            if app_manager:
                await app_manager.update_service(
                    service_name,
                    state="error",
                    detail=f"NUT status check failed: {e}",
                )
            bootstrap_successful = False
            continue

        # Wait before next health check
        await asyncio.sleep(60)  # Check NUT health every minute


async def poll_task(
    client_manager: ClientManager,
    slack_client: SlackClient,
    config: BungaloConfig,
    *,
    app_manager: AppManager | None = None,
    service_name: str = "nut_monitor",
):
    """Act on confirmed power readings before attempting notifications."""
    LOGGER.info("Waiting for NUT to be available before starting polling...")
    while True:
        try:
            if await check_nut_status():
                LOGGER.info("NUT is available, starting UPS monitoring...")
                if app_manager:
                    await app_manager.update_service(
                        service_name,
                        state="running",
                        detail="Monitoring UPS telemetry",
                    )
                break
        except Exception as e:
            LOGGER.debug(f"NUT not yet available: {e}")
        await asyncio.sleep(10)  # Check every 10 seconds

    # Update these values based on your NUT server configuration
    monitor = UPSMonitor(host="localhost", port=NUT_SERVER_PORT, ups_name="ups")
    pending = client_manager.clients
    attempts = 0
    async for status in monitor.poll():
        charge = status.battery_charge
        on_battery = status.statuses.is_on_battery()
        if charge is None or on_battery is None:
            continue

        message = None
        if on_battery and charge <= config.nut.shutdown_threshold:
            # Only retry on fresh low readings. Power may return between attempts.
            if pending and attempts < 3:
                pending = await client_manager.shutdown_clients(pending)
                attempts += 1
                message = notice("UPS", f"Shutdown requested · {charge}% remaining")
                if pending:
                    message = notice(
                        "UPS", "Shutdown failed", ", ".join(c.hostname for c in pending)
                    )
        elif on_battery and not attempts:
            message = notice("UPS", f"On battery · {charge}% remaining")
        elif not on_battery and charge >= config.nut.startup_threshold and attempts:
            await client_manager.wake_clients()
            attempts = 0
            pending = client_manager.clients

        if message:
            await _notify(slack_client, message)
        if app_manager:
            human_power = "On battery" if on_battery else "On AC"
            await app_manager.update_service(
                service_name,
                state="warning" if attempts and pending else "running",
                detail=f"Battery {charge}% · {human_power}",
            )


async def healthcheck_task(
    client_manager: ClientManager,
    slack_client: SlackClient,
    *,
    app_manager: AppManager | None = None,
    service_name: str = "nut_monitor",
    interval: int = 5 * 60,
):
    """Report unreachable UPS clients without issuing a power command."""
    while True:
        results = await client_manager.healthcheck()
        failed_clients = [client for client, status in results.items() if not status]
        if failed_clients:
            await _notify(
                slack_client,
                notice("UPS monitor", "Clients unreachable", ", ".join(failed_clients)),
            )
            if app_manager:
                await app_manager.update_service(
                    service_name,
                    state="warning",
                    detail=f"Unreachable clients: {', '.join(failed_clients)}",
                )
        await asyncio.sleep(interval)
