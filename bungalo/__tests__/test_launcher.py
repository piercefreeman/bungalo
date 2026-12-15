import json
import os
from contextlib import ExitStack
from pathlib import Path

import pytest

from bungalo import launcher
from bungalo.config import BungaloConfig


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "DATA", tmp_path)
    monkeypatch.setenv("BUNGALO_RUNTIME", "test-image")
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    (tmp_path / "id_rsa").write_text("appliance-secret")
    (ssh / "ups-known_hosts").write_text("ups pins")
    (ssh / "backup").write_text("backup-only")
    (ssh / "pins").write_text("backup pins")
    return BungaloConfig.model_validate(
        dict(
            root=dict(self_ip="100.64.0.10", dashboard_clients=["100.64.0.11"]),
            slack=dict(channel="#test", app_token="slack-app", bot_token="slack-bot"),
            nut=dict(
                managed_hardware=[
                    dict(name="router", local_ip="192.0.2.1", username="operator")
                ]
            ),
            backups=dict(
                sync=[dict(src="sftp:backup://folder", dst="nas:disk://storage/files")]
            ),
            endpoints=dict(
                nas=[
                    dict(
                        nickname=name,
                        ip_address="192.0.2.2",
                        username="test",
                        password=name + "-password",
                    )
                    for name in ("disk", "unused")
                ],
                sftp=[
                    dict(
                        nickname="backup",
                        username="test",
                        host="192.0.2.3",
                        key_file=str(ssh / "backup"),
                        known_hosts_file=str(ssh / "pins"),
                    )
                ],
            ),
        )
    )


def test_secrets_and_mounts(tmp_path, configured, monkeypatch):
    monkeypatch.setattr(launcher, "identity", lambda role: (123, 456))
    monkeypatch.setattr(launcher, "ups_device", lambda: Path("/dev/null"))
    for role in ("web", "worker", "power", "ups"):
        directory = tmp_path / role
        data = launcher.role_config(role, configured, directory, os.getuid())
        payload = json.dumps(data)
        assert "slack-app" not in payload and "unused-password" not in payload
        assert ("slack-bot" in payload) == (role in ("worker", "ups"))
        assert ("disk-password" in payload) == (role == "worker")
        assert (directory / ".bungalo/id_rsa").exists() == (role == "power")
        assert (directory / "sftp-0-key_file").exists() == (role == "worker")
        if role != "web":
            BungaloConfig.model_validate_json(payload)
        else:
            assert set(data) == {"self_ip", "dashboard_clients"}
        with ExitStack() as stack:
            args = launcher.command(role, configured, stack)
        assert f"USER=bungalo-{role}" in args
        assert "--privileged" not in args and "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges" in args and "--read-only" in args
        assert args[args.index("--user") + 1] == "123:456"
        assert all("docker.sock" not in v and "/root/.bungalo" not in v for v in args)
        assert ("--device" in args) == (role == "ups")
        assert args[args.index("--network") + 1] == (
            "none" if role == "web" else "bungalo-egress"
        )
        if role == "web":
            assert all(
                v.endswith(":ro") for i, v in enumerate(args) if args[i - 1] == "-v"
            )
            assert not any("power" in v for v in args)


def test_ups_matches_only_one_device(tmp_path):
    for i in (1, 2):
        dev = tmp_path / str(i)
        dev.mkdir()
        for k, v in dict(
            idVendor="0764", idProduct="0601", busnum="1", devnum=str(i)
        ).items():
            (dev / k).write_text(v)
        if i == 1:
            assert launcher.ups_device(tmp_path) == Path("/dev/bus/usb/001/001")
    with pytest.raises(RuntimeError):
        launcher.ups_device(tmp_path)


def test_state_refuses_links(tmp_path, configured):
    state = tmp_path / "media_ingest"
    state.mkdir()
    (state / "state.json").symlink_to(tmp_path / "id_rsa")
    with pytest.raises(ValueError):
        launcher.worker_state("media_ingest", os.getuid())
