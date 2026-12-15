from ipaddress import IPv4Address

import pytest

from bungalo.config.config import RootConfig
from bungalo.dashboard import serve_dashboard

CLIENT = "100.64.0.11"
SERVER = "100.64.0.10"


@pytest.mark.asyncio
async def test_no_dashboard_by_default():
    await serve_dashboard(RootConfig(), 80)
    with pytest.raises(ValueError):
        RootConfig(self_ip="0.0.0.0", dashboard_clients=[IPv4Address(CLIENT)])
    with pytest.raises(ValueError):
        RootConfig(self_ip=SERVER, dashboard_clients=[IPv4Address("192.168.1.2")])
