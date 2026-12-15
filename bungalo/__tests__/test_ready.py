from unittest.mock import MagicMock

from bungalo import ready
from bungalo.config import BungaloConfig
from bungalo.constants import Service
from bungalo.plugins import base
from bungalo.plugins.registry import enabled_plugins


def test_require_configured_services(monkeypatch):
    cfg = BungaloConfig.model_validate(
        dict(
            root=dict(dashboard_clients=["100.64.0.2"], self_ip="100.64.0.1"),
            nut=dict(
                managed_hardware=[
                    dict(name="nas", local_ip="192.0.2.2", username="test")
                ]
            ),
            slack=dict(channel="#test", bot_token="test", app_token="test"),
            backups=dict(sync=[]),
        )
    )
    monkeypatch.setattr(ready, "get_config", lambda: cfg)
    monkeypatch.delenv("BUNGALO_NEXT_PORT", raising=False)
    check = MagicMock()
    monkeypatch.setattr(ready.subprocess, "check_output", check)
    names = "bungalo-ups\nbungalo-worker\nbungalo-web\nbungalo-power"
    check.side_effect = [
        "bungalo-ups",
        names,
        "",
        names,
        "OL",
        "0.0.0.0:80",
        names,
        "OL",
        "100.64.0.1%tailscale0:80",
    ]
    assert not ready.ready()
    assert not ready.ready()
    assert not ready.ready()
    assert ready.ready()

    assert check.call_args_list[-2].args[0][2] == Service.UPS.container_name


def test_plugin_containers_and_ports(monkeypatch):
    cfg = BungaloConfig.model_validate(
        dict(
            slack=dict(channel="#test", bot_token="test", app_token="test"),
            backups=dict(sync=[]),
            home_assistant=dict(enabled=True, port=8124),
            media_server=dict(
                plugin="jellyfin", transcode="nas:disk://cache/temporary"
            ),
            endpoints=dict(
                nas=[
                    dict(
                        nickname="disk",
                        ip_address="192.0.2.1",
                        username="test",
                        password="test",
                    )
                ]
            ),
        )
    )
    assert {p.service for p in enabled_plugins(cfg)} == {
        Service.UPS,
        Service.WORKER,
        Service.HOME_ASSISTANT,
        Service.JELLYFIN,
    }
    monkeypatch.setattr(ready, "get_config", lambda: cfg)
    connect = MagicMock()
    monkeypatch.setattr(base.socket, "create_connection", connect)
    names = "bungalo-ups\nbungalo-worker\nbungalo-home-assistant\nbungalo-jellyfin"
    check = MagicMock(side_effect=[names, names + "\nbungalo-matter-server", "OL"])
    monkeypatch.setattr(ready.subprocess, "check_output", check)
    assert not ready.ready()
    assert ready.ready()
    assert {call.args[0][1] for call in connect.call_args_list} == {8124, 8096, 5580}
