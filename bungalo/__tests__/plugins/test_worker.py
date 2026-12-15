import os
from contextlib import ExitStack

import pytest
from pydantic import SecretStr

from bungalo.config import BungaloConfig
from bungalo.config.config import (
    MediaIngestConfig,
    MediaIngestTranscodeConfig,
    PostgresBackup,
    SyncPair,
    WorkerConfig,
    iPhotoBackupConfig,
)
from bungalo.config.endpoints import PRIVATE_WORKER_FILE, B2Endpoint
from bungalo.config.paths import NASPath
from bungalo.constants import Service
from bungalo.plugins import worker as worker_plugin
from bungalo.plugins.registry import WORKLOADS


def test_worker_matches_endpoint_type_and_nickname(
    tmp_path, plugin_config: BungaloConfig
):
    # Only the NAS named disk and the SFTP server named backup are used.
    plugin_config.endpoints.b2.append(
        B2Endpoint(
            nickname="disk", key_id="unused", application_key=SecretStr("unrelated")
        )
    )
    unused = plugin_config.endpoints.sftp[0].model_copy()
    unused.nickname = "disk"
    plugin_config.endpoints.sftp.append(unused)
    plugin_config.endpoints.nas[1].nickname = "backup"

    directory = tmp_path / "worker"
    worker = worker_plugin.worker_config(plugin_config, directory, os.getuid())
    assert not worker.endpoints.b2
    assert [e.nickname for e in worker.endpoints.nas] == ["disk"]
    assert [e.nickname for e in worker.endpoints.sftp] == ["backup"]
    assert not (directory / "sftp-1-key_file").exists()
    assert not (directory / "sftp-1-known_hosts_file").exists()


def test_postgres_worker_access(tmp_path, plugin_config: BungaloConfig):
    plugin_config.endpoints.b2.append(
        B2Endpoint(nickname="offsite", key_id="key", application_key=SecretStr("test"))
    )
    plugin_config.backups.sync = [
        SyncPair.model_validate(dict(src="nas:disk://storage", dst="b2:offsite://test"))
    ]
    plugin_config.backups.postgres = [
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
    worker = worker_plugin.worker_config(
        plugin_config, tmp_path / "worker", os.getuid()
    )
    assert [e.nickname for e in worker.endpoints.sftp] == ["backup"]
    assert (
        WorkerConfig.model_validate_json(
            worker.model_dump_json(context=PRIVATE_WORKER_FILE)
        )
        == worker
    )
    for role, plugin in WORKLOADS.items():
        with ExitStack() as stack:
            args = plugin.command(plugin_config, stack)
        assert all("docker.sock" not in arg for arg in args)
        assert ("/run/bungalo/restore:/run/bungalo/restore:ro" in args) == (
            role == Service.WORKER
        )


def test_worker_private_config_round_trip(tmp_path, plugin_config: BungaloConfig):
    plugin_config.endpoints.b2.append(
        B2Endpoint(
            nickname="archive",
            key_id="test",
            application_key=SecretStr("b2-secret"),
            encrypt_key=SecretStr("crypt-secret"),
        )
    )
    plugin_config.backups.sync.append(
        SyncPair.model_validate(
            dict(src="nas:disk://storage/files", dst="b2:archive://bucket/data")
        )
    )
    plugin_config.iphoto = iPhotoBackupConfig(
        username="photos",
        password="dummy",
        output=NASPath.model_validate("nas:unused://photos/library"),
    )
    plugin_config.endpoints.nas[1].encrypt_key = SecretStr("photos-key")
    plugin_config.media_ingest = MediaIngestConfig(
        ssh_endpoint="backup",
        studio_url="https://studio.example.com",
        volumes=["CARD"],
        transcode=MediaIngestTranscodeConfig(
            template=str(tmp_path / "media_ingest" / "transcode.sh"),
            output_suffix=".mp4",
        ),
    )
    original = plugin_config.model_copy(deep=True)
    worker = worker_plugin.worker_config(
        plugin_config, tmp_path / "worker", os.getuid()
    )
    assert plugin_config == original
    assert "b2-secret" not in worker.model_dump_json()
    assert "crypt-secret" not in worker.model_dump_json()
    serialized = worker.model_dump_json(context=PRIVATE_WORKER_FILE)
    assert "photos-key" not in serialized and "unused-password" not in serialized
    restored = WorkerConfig.model_validate_json(serialized)
    assert restored.endpoints.b2 == plugin_config.endpoints.b2
    assert restored.endpoints.nas[0] == plugin_config.endpoints.nas[0]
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


def test_state_refuses_links(tmp_path, plugin_config):
    state = tmp_path / "media_ingest"
    state.mkdir()
    (state / "state.json").symlink_to(tmp_path / "id_rsa")
    with pytest.raises(ValueError):
        worker_plugin.worker_state("media_ingest", os.getuid())
