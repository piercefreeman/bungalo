import os
from pathlib import Path
from types import SimpleNamespace
from typing import Generator
from unittest.mock import MagicMock, patch

import pytest

from bungalo import ipc
from bungalo.config import BungaloConfig
from bungalo.plugins import base, ups
from bungalo.plugins.base import Workload


@pytest.fixture()
def patched_run() -> Generator[tuple[MagicMock, MagicMock], None, None]:
    """
    Intercept *all* subprocess.run calls and pretend they succeed.
    """
    with patch("subprocess.run") as sync_run:
        with patch("asyncio.create_subprocess_exec") as async_run:
            sync_run.return_value = SimpleNamespace(
                returncode=0, stdout=b"", stderr=b""
            )
            async_run.return_value = SimpleNamespace(
                returncode=0, stdout=b"", stderr=b""
            )
            yield sync_run, async_run


@pytest.fixture
def plugin_config(tmp_path, monkeypatch):
    monkeypatch.setattr(base, "DATA", tmp_path)
    monkeypatch.setattr(ipc, "RUN", tmp_path / "run")
    ipc.RUN.mkdir()
    monkeypatch.setattr(Workload, "identity", lambda self: (os.getuid(), os.getgid()))
    monkeypatch.setattr(ups, "ups_device", lambda: Path("/dev/null"))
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
