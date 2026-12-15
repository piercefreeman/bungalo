from types import SimpleNamespace
from unittest.mock import MagicMock

from bungalo import ready


def test_require_configured_services(monkeypatch):
    cfg = SimpleNamespace(
        root=SimpleNamespace(dashboard_clients=["laptop"], self_ip="100.64.0.1"),
        nut=SimpleNamespace(managed_hardware=["nas"]),
        media_server=None,
        home_assistant=SimpleNamespace(enabled=False),
    )
    monkeypatch.setattr(ready, "get_config", lambda: cfg)
    monkeypatch.delenv("BUNGALO_NEXT_PORT", raising=False)
    check = MagicMock()
    monkeypatch.setattr(ready.subprocess, "check_output", check)
    names = "bungalo-ups\nbungalo-worker\nbungalo-web\nbungalo-power"
    check.side_effect = [
        "bungalo-ups",
        names,
        "0.0.0.0:80",
        names,
        "100.64.0.1%tailscale0:80",
        "OL",
    ]
    assert not ready.ready()
    assert not ready.ready()
    assert ready.ready()
