import os
from contextlib import ExitStack
from pathlib import Path

import pytest
from pydantic import SecretStr

from bungalo import launcher
from bungalo.config import BungaloConfig
from bungalo.config.config import (
    MediaIngestConfig,
    MediaIngestTranscodeConfig,
    PostgresBackup,
    PowerConfig,
    RootConfig,
    SyncPair,
    UpsConfig,
    WorkerConfig,
    iPhotoBackupConfig,
)
from bungalo.config.endpoints import PRIVATE_WORKER_FILE, B2Endpoint
from bungalo.config.paths import NASPath
from bungalo.constants import Service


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
    assert set(configured.roles) == {
        Service.WEB,
        Service.WORKER,
        Service.POWER,
        Service.UPS,
    }
    for role in configured.roles:
        directory = tmp_path / role
        data = launcher.role_config(role, configured, directory, os.getuid())
        payload = data.model_dump_json(context=PRIVATE_WORKER_FILE)
        assert "disk-password" not in data.model_dump_json()
        assert "slack-app" not in payload and "unused-password" not in payload
        assert ("slack-bot" in payload) == (role in ("worker", "ups"))
        assert ("disk-password" in payload) == (role == "worker")
        assert (directory / ".bungalo/id_rsa").exists() == (role == "power")
        assert (directory / "sftp-0-key_file").exists() == (role == "worker")
        expected = {
            Service.WEB: RootConfig,
            Service.WORKER: WorkerConfig,
            Service.UPS: UpsConfig,
            Service.POWER: PowerConfig,
        }[role]
        assert type(data) is expected
        assert expected.model_validate_json(payload) == data
        with ExitStack() as stack:
            args = launcher.command(role, configured, stack)
        assert args[args.index("--name") + 1] == role.container_name
        assert f"USER=bungalo-{role}" in args
        assert "--privileged" not in args and "--cap-drop=ALL" in args
        assert "--security-opt=no-new-privileges" in args and "--read-only" in args
        assert args[args.index("--user") + 1] == "123:456"
        assert all("docker.sock" not in v and "/root/.bungalo" not in v for v in args)
        assert not any("/restore" in arg for arg in args)
        assert ("--device" in args) == (role == "ups")
        assert args[args.index("--network") + 1] == (
            "none" if role == "web" else "bungalo-egress"
        )
        if role == "web":
            assert all(
                v.endswith(":ro") for i, v in enumerate(args) if args[i - 1] == "-v"
            )
            assert not any("power" in v for v in args)


def test_worker_matches_endpoint_type_and_nickname(tmp_path, configured: BungaloConfig):
    # Only the NAS named disk and the SFTP server named backup are used.
    configured.endpoints.b2.append(
        B2Endpoint(
            nickname="disk", key_id="unused", application_key=SecretStr("unrelated")
        )
    )
    unused = configured.endpoints.sftp[0].model_copy()
    unused.nickname = "disk"
    configured.endpoints.sftp.append(unused)
    configured.endpoints.nas[1].nickname = "backup"

    directory = tmp_path / "worker"
    worker = launcher.worker_config(configured, directory, os.getuid())
    assert not worker.endpoints.b2
    assert [e.nickname for e in worker.endpoints.nas] == ["disk"]
    assert [e.nickname for e in worker.endpoints.sftp] == ["backup"]
    assert not (directory / "sftp-1-key_file").exists()
    assert not (directory / "sftp-1-known_hosts_file").exists()


def test_postgres_worker_access(tmp_path, configured: BungaloConfig, monkeypatch):
    configured.endpoints.b2.append(
        B2Endpoint(nickname="offsite", key_id="key", application_key=SecretStr("test"))
    )
    configured.backups.sync = [
        SyncPair.model_validate(dict(src="nas:disk://storage", dst="b2:offsite://test"))
    ]
    configured.backups.postgres = [
        PostgresBackup.model_validate(
            dict(
                name="db",
                ssh_endpoint="backup",
                database="app",
                output="nas:disk://storage/dumps",
                restore_image="postgres:16",
                check_sql="SELECT true",
            )
        )
    ]
    worker = launcher.worker_config(configured, tmp_path / "worker", os.getuid())
    assert [e.nickname for e in worker.endpoints.sftp] == ["backup"]
    assert (
        WorkerConfig.model_validate_json(
            worker.model_dump_json(context=PRIVATE_WORKER_FILE)
        )
        == worker
    )
    monkeypatch.setattr(launcher, "identity", lambda role: (123, 456))
    monkeypatch.setattr(launcher, "ups_device", lambda: Path("/dev/null"))
    for role in configured.roles:
        with ExitStack() as stack:
            args = launcher.command(role, configured, stack)
        assert all("docker.sock" not in arg for arg in args)
        assert ("/run/bungalo/restore:/run/bungalo/restore:ro" in args) == (
            role == Service.WORKER
        )


def test_worker_private_config_round_trip(tmp_path, configured: BungaloConfig):
    configured.endpoints.b2.append(
        B2Endpoint(
            nickname="archive",
            key_id="test",
            application_key=SecretStr("b2-secret"),
            encrypt_key=SecretStr("crypt-secret"),
        )
    )
    configured.backups.sync.append(
        SyncPair.model_validate(
            dict(src="nas:disk://storage/files", dst="b2:archive://bucket/data")
        )
    )
    configured.iphoto = iPhotoBackupConfig(
        username="photos",
        password="dummy",
        output=NASPath.model_validate("nas:unused://photos/library"),
    )
    configured.endpoints.nas[1].encrypt_key = SecretStr("photos-key")
    configured.media_ingest = MediaIngestConfig(
        ssh_endpoint="backup",
        studio_url="https://studio.example.com",
        volumes=["CARD"],
        transcode=MediaIngestTranscodeConfig(
            template=str(tmp_path / "media_ingest" / "transcode.sh"),
            output_suffix=".mp4",
        ),
    )
    original = configured.model_copy(deep=True)
    worker = launcher.worker_config(configured, tmp_path / "worker", os.getuid())
    assert configured == original
    assert "b2-secret" not in worker.model_dump_json()
    assert "crypt-secret" not in worker.model_dump_json()
    serialized = worker.model_dump_json(context=PRIVATE_WORKER_FILE)
    assert "photos-key" not in serialized and "unused-password" not in serialized
    restored = WorkerConfig.model_validate_json(serialized)
    assert restored.endpoints.b2 == configured.endpoints.b2
    assert restored.endpoints.nas[0] == configured.endpoints.nas[0]
    assert restored.endpoints.nas[1].password.get_secret_value() == ""
    assert restored.endpoints.sftp[0].key_file == "/run/private/sftp-0-key_file"
    assert (
        restored.endpoints.sftp[0].known_hosts_file
        == "/run/private/sftp-0-known_hosts_file"
    )
    assert restored.media_ingest and restored.media_ingest.transcode
    assert (
        restored.media_ingest.transcode.template == "/state/media_ingest/transcode.sh"
    )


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
