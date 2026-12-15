from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from bungalo.backups.validation import (
    _LISTING,
    RcloneFile,
    _build_object_path,
    _sample_files,
    _validate_pair,
)
from bungalo.config.config import SyncPair


def test_quiet_share_sampling() -> None:
    """Regression guard against treating a day without edits as a broken backup."""
    now = datetime.now(timezone.utc)
    old = RcloneFile(Path="old", Size=9, ModTime=now - timedelta(days=90))
    recent = RcloneFile(Path="recent", Size=4, ModTime=now - timedelta(hours=32))
    ineligible = [
        RcloneFile(Path="empty", Size=0, ModTime=old["ModTime"]),
        RcloneFile(Path="new", Size=1, ModTime=now),
    ]
    assert _sample_files(ineligible, now=now) == []
    assert _sample_files([old, *ineligible], now=now) == [old]
    assert _sample_files([old, recent, old], now=now) == [recent]
    assert len(_sample_files([old] * 100, now=now)) == 25


def test_listing_contract() -> None:
    """Regression guard against silently ignoring malformed file sizes."""
    with pytest.raises(ValidationError):
        _LISTING.validate_json(
            b'[{"Path":"a","Bytes":4,"ModTime":"2020-01-01T00:00:00Z"}]'
        )


@pytest.mark.parametrize("directory", ["data", "metadata"])
def test_source_filename_matches_destination_suffix(directory: str) -> None:
    """Regression guard against reading the parent directory as the sampled file."""
    file = RcloneFile(Path="data", Size=5, ModTime=datetime.now(timezone.utc))
    base = f"nas:share/{directory}"
    assert _build_object_path(base, file) == f"{base}/data"


@pytest.mark.asyncio
async def test_sftp_to_nas_validation(tmp_path: Path) -> None:
    pair = SyncPair.model_validate(
        {
            "src": "sftp:server:///srv/data",
            "dst": "nas:nas1://share/server",
            "exclude": ["/db/**"],
        }
    )
    entry = {
        "Path": "nested/data.txt",
        "Name": "data.txt",
        "Size": 4,
        "ModTime": datetime.now(timezone.utc) - timedelta(hours=36),
    }
    config_path = tmp_path / "rclone.conf"
    with (
        patch(
            "bungalo.backups.validation._list_remote_files",
            new_callable=AsyncMock,
            return_value=[entry],
        ) as list_files,
        patch(
            "bungalo.backups.validation._validate_remote_file",
            new_callable=AsyncMock,
            return_value=1,
        ) as read_file,
    ):
        assert await _validate_pair(pair, config_path=config_path) == (1, [])

    assert list_files.call_args.args == ("server:/srv/data", config_path)
    assert "--max-age" not in list_files.call_args.kwargs["extra_args"]
    assert "--exclude=/db/**" in list_files.call_args.kwargs["extra_args"]
    read_file.assert_awaited_once_with("nas1:share/server/nested/data.txt", config_path)


@pytest.mark.asyncio
async def test_unreadable_old_backup_still_fails(tmp_path: Path) -> None:
    """Regression guard against masking missing objects when using older samples."""
    pair = SyncPair.model_validate(
        {"src": "nas:nas1://share/data", "dst": "b2:cloud://bucket/data"}
    )
    entry = {
        "Path": "file",
        "Size": 1,
        "ModTime": datetime(2020, 1, 1, tzinfo=timezone.utc),
    }
    with (
        patch("bungalo.backups.validation._list_remote_files", return_value=[entry]),
        patch("bungalo.backups.validation._validate_remote_file", return_value=0),
    ):
        checked, errors = await _validate_pair(
            pair, config_path=tmp_path / "rclone.conf"
        )
    assert checked == 1
    assert len(errors) == 1 and "zero bytes" in errors[0]
