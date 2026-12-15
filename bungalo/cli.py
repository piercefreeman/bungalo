import asyncio
import os
from pathlib import Path
from tomllib import loads as toml_loads

from click import group

from bungalo.app_manager import AppManager
from bungalo.backups.barman import run_barman_backups
from bungalo.backups.iphoto import main as iphoto_main
from bungalo.backups.postgres import run_postgres_backups
from bungalo.backups.remote import main as remote_main
from bungalo.backups.validation import main as remote_validation_main
from bungalo.config import BungaloConfig
from bungalo.constants import DEFAULT_CONFIG_FILE
from bungalo.dashboard import start_dashboard_services
from bungalo.io import async_to_sync
from bungalo.media_ingest.service import run_media_ingest
from bungalo.nut.cli import main as battery_main
from bungalo.plugins.home_assistant import main as home_assistant_main
from bungalo.plugins.jellyfin import main as jellyfin_main
from bungalo.ssh import main as ssh_main


@group()
def cli():
    pass


@cli.command()
@async_to_sync
async def run_all():
    """Run all bungalo workflows."""
    config = get_config()

    dashboard_port_raw = os.environ.get("BUNGALO_NEXT_PORT")
    try:
        dashboard_port = int(dashboard_port_raw) if dashboard_port_raw else 80
    except ValueError:
        dashboard_port = 80
    api_port_raw = os.environ.get("BUNGALO_API_PORT")
    try:
        api_port = int(api_port_raw) if api_port_raw else 5006
    except ValueError:
        api_port = 5006

    external_host = config.root.self_ip or os.environ.get("BUNGALO_EXTERNAL_HOST")
    if config.root.self_ip:
        os.environ["BUNGALO_EXTERNAL_HOST"] = config.root.self_ip

    os.environ.setdefault("BUNGALO_API_HOST", "0.0.0.0")

    if external_host:
        os.environ.setdefault(
            "NEXT_PUBLIC_API_BASE", f"http://{external_host}:{api_port}"
        )

    dashboard_host = external_host or "127.0.0.1"
    os.environ.setdefault(
        "BUNGALO_DASHBOARD_URL", f"http://{dashboard_host}:{dashboard_port}"
    )
    AppManager.get()  # Ensure singleton initializes with dashboard URL

    tasks = [
        start_dashboard_services(),
        battery_main(config),
        iphoto_main(config),
        remote_main(config),
        remote_validation_main(config),
    ]
    if config.media_server and config.media_server.plugin == "jellyfin":
        tasks.append(jellyfin_main(config))
    if config.home_assistant.enabled:
        tasks.append(home_assistant_main(config))
    if config.media_ingest:
        tasks.append(run_media_ingest(config))
    if config.backups.postgres:
        tasks.append(run_postgres_backups(config))
    if config.backups.barman:
        tasks.append(run_barman_backups(config))
    await asyncio.gather(*tasks)


@cli.command()
@async_to_sync
async def auto_shutdown():
    """Launch a daemon to monitor battery status and shutdown local machines when low."""
    config = get_config()
    await battery_main(config)


@cli.command()
@async_to_sync
async def iphoto_backup():
    """Backup iPhoto library to NAS."""
    config = get_config()
    await iphoto_main(config)


@cli.command()
@async_to_sync
async def remote_backup():
    """Sync configured paths between SFTP servers, NAS shares, and backup storage."""
    config = get_config()
    await remote_main(config)


@cli.command()
@async_to_sync
async def postgres_backup():
    """Schedule PostgreSQL dumps and restore checks against the B2 mirrors."""
    await run_postgres_backups(get_config())


@cli.command()
@async_to_sync
async def barman_backup():
    """Stream WAL and manage physical PostgreSQL backups on Bungalo."""
    await run_barman_backups(get_config())


@cli.command()
@async_to_sync
async def ssh_setup():
    """Generate SSH key and show instructions for UniFi Network setup."""
    await ssh_main()


@cli.command()
@async_to_sync
async def jellyfin():
    """Launch the Jellyfin media server plugin."""
    config = get_config()
    await jellyfin_main(config)


@cli.command()
@async_to_sync
async def home_assistant():
    """Launch the Home Assistant container."""
    config = get_config()
    await home_assistant_main(config)


@cli.command()
@async_to_sync
async def media_ingest():
    """Offer new footage on a remote Mac's volumes for upload through Slack."""
    config = get_config()
    await run_media_ingest(config)


def get_config():
    config_raw = Path(DEFAULT_CONFIG_FILE).expanduser().read_text()
    return BungaloConfig.model_validate(toml_loads(config_raw))
