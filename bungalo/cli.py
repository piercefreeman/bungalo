import os
from pathlib import Path
from tomllib import loads as toml_loads

from click import group

from bungalo.backups.barman import run_barman_backups
from bungalo.backups.iphoto import run_iphoto_backup
from bungalo.backups.postgres import run_postgres_backups
from bungalo.backups.remote import run_remote_backup
from bungalo.config import BungaloConfig
from bungalo.constants import DEFAULT_CONFIG_FILE
from bungalo.io import async_to_sync
from bungalo.media_ingest.service import run_media_ingest
from bungalo.nut.cli import run_ups_monitor
from bungalo.plugins.home_assistant import run_home_assistant
from bungalo.plugins.jellyfin import run_jellyfin
from bungalo.ssh import setup_ssh


@group()
def cli():
    pass


@cli.command()
@async_to_sync
async def run_all():
    """Launch supervised, isolated workloads under the nested Docker daemon."""
    from bungalo.launcher import main

    if not os.environ.get("BUNGALO_RUNTIME"):
        raise RuntimeError("Use the Docker entrypoint for run-all")
    await main(get_config())


@cli.command()
@async_to_sync
async def auto_shutdown():
    """Launch a daemon to monitor battery status and shutdown local machines when low."""
    config = get_config()
    await run_ups_monitor(config)


@cli.command()
@async_to_sync
async def iphoto_backup():
    """Backup iPhoto library to NAS."""
    config = get_config()
    await run_iphoto_backup(config)


@cli.command()
@async_to_sync
async def remote_backup():
    """Sync configured paths between SFTP servers, NAS shares, and backup storage."""
    config = get_config()
    await run_remote_backup(config)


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
    await setup_ssh()


@cli.command()
@async_to_sync
async def jellyfin():
    """Launch the Jellyfin media server plugin."""
    config = get_config()
    await run_jellyfin(config)


@cli.command()
@async_to_sync
async def home_assistant():
    """Launch the Home Assistant container."""
    config = get_config()
    await run_home_assistant(config)


@cli.command()
@async_to_sync
async def media_ingest():
    """Offer new footage on a remote Mac's volumes for upload through Slack."""
    config = get_config()
    await run_media_ingest(config)


def get_config():
    config_raw = Path(DEFAULT_CONFIG_FILE).expanduser().read_text()
    return BungaloConfig.model_validate(toml_loads(config_raw))
