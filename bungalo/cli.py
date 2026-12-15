import asyncio
import os
from pathlib import Path
from tomllib import loads as toml_loads

from click import group

from bungalo.app_manager import AppManager
from bungalo.backups.iphoto import main as iphoto_main
from bungalo.backups.remote import main as remote_main
from bungalo.backups.validation import main as remote_validation_main
from bungalo.config import BungaloConfig
from bungalo.constants import DEFAULT_CONFIG_FILE
from bungalo.dashboard import serve_dashboard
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

    tasks = [
        battery_main(config),
        iphoto_main(config),
        remote_main(config),
        remote_validation_main(config),
    ]
    if config.root.dashboard_clients:
        port = int(os.environ.get("BUNGALO_NEXT_PORT", "80"))
        AppManager.get().dashboard_base_url = f"http://{config.root.self_ip}:{port}"
        tasks.append(serve_dashboard(config.root, port))
    if config.media_server and config.media_server.plugin == "jellyfin":
        tasks.append(jellyfin_main(config))
    if config.home_assistant.enabled:
        tasks.append(home_assistant_main(config))
    if config.media_ingest:
        tasks.append(run_media_ingest(config))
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
