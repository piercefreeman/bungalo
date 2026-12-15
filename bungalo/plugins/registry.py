"""The fixed set of trusted plugins shared by startup, children and readiness."""

from bungalo.config import BungaloConfig
from bungalo.plugins import barman, home_assistant, jellyfin, power, ups, web, worker
from bungalo.plugins.base import Plugin, Workload

PLUGINS = (
    power.PLUGIN,
    ups.PLUGIN,
    worker.PLUGIN,
    barman.PLUGIN,
    web.PLUGIN,
    jellyfin.PLUGIN,
    home_assistant.PLUGIN,
)
WORKLOADS = {p.service: p for p in PLUGINS if isinstance(p, Workload)}


def enabled_plugins(config: BungaloConfig) -> list[Plugin]:
    return [p for p in PLUGINS if p.enabled(config)]
