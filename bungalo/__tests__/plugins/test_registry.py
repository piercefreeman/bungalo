from bungalo.constants import Service
from bungalo.plugins.registry import PLUGINS, WORKLOADS


def test_each_service_has_one_owner():
    services = [service for p in PLUGINS for service in (p.service, *p.companions)]
    assert sorted(services) == sorted(Service)
    assert set(WORKLOADS) == {Service.WEB, Service.WORKER, Service.UPS, Service.POWER}
