"""Barman owns one local receiver and catalog per configured primary."""

import time
from functools import partial

from bungalo.backups.barman import run_barman_backups
from bungalo.backups.barman.receiver import receiver_name
from bungalo.backups.barman.supervisor import POLL, readiness_file
from bungalo.config import BungaloConfig
from bungalo.constants import Service
from bungalo.plugins.base import Integration


class BarmanIntegration(Integration):
    def container_names(self, config: BungaloConfig) -> list[str]:
        """Require one running receiver for each configured cluster."""
        return [receiver_name(job) for job in config.backups.barman]


def ready(config: BungaloConfig) -> bool:
    """Only accept recent, successful observations of every replication connection."""
    try:
        return all(
            time.time() - readiness_file(job).stat().st_mtime < 2 * POLL
            for job in config.backups.barman
        )
    except FileNotFoundError:
        return False


PLUGIN = BarmanIntegration(
    service=Service.BARMAN,
    enabled=lambda config: bool(config.backups.barman),
    start=partial(run_barman_backups, supervised=True),
    ready=ready,
)
