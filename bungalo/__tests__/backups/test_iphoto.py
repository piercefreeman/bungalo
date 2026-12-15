import asyncio
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pyicloud_ipd.version_size import AssetVersionSize

from bungalo.app_manager import AppManager
from bungalo.backups.iphoto import _PhotoService, iPhotoSync


def test_apple_frame_header() -> None:
    """Regression guard for Apple's 503 when the sign-in request lacks a frame ID."""
    service = _PhotoService.__new__(_PhotoService)
    service.client_id = "test-client"
    service.session_data = {"scnt": "test-session"}
    headers = service._get_auth_headers({"Accept": "application/json"})
    assert (
        headers["X-Apple-Frame-Id"] == headers["X-Apple-OAuth-State"] == "test-client"
    )
    assert headers["scnt"] == "test-session"
    assert headers["Accept"] == "application/json"


@pytest.mark.asyncio
async def test_dashboard_never_returns_verification_codes() -> None:
    """Regression guard against exposing submitted iCloud codes through the dashboard."""
    manager = AppManager()
    task = await manager.create_task(title="Verification", prompt="Enter code")
    await manager.submit_task_value(task.task_id, "test-code")
    assert await task.wait() == "test-code"
    assert "test-code" not in str(task.info().to_dict())
    await task.mark_completed()
    assert "test-code" not in str(task.info().to_dict())


@pytest.fixture()
def syncer(tmp_path: Path) -> iPhotoSync:
    return iPhotoSync(
        username="test",
        password="unused",
        client_id=None,
        photo_size=AssetVersionSize.ORIGINAL,
        output_path=tmp_path,
        cookie_path=tmp_path,
        slack_client=AsyncMock(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("skipped", [False, True])
async def test_sync_finishes_without_eligible_photos(
    syncer: iPhotoSync, skipped: bool
) -> None:
    """Regression guard for empty or filtered albums that used to leave workers waiting."""
    album = [SimpleNamespace(filename="skipped", item_type=None)] if skipped else []
    with patch.object(syncer, "icloud_login") as login:
        login.return_value.photos.all = album
        await asyncio.wait_for(syncer.sync(), timeout=3)
    assert isinstance(syncer.slack_client, AsyncMock)
    assert "0 photos" in syncer.slack_client.update_status.call_args.args[1]


@pytest.mark.asyncio
async def test_sync_propagates_listing_failure(syncer: iPhotoSync) -> None:
    """Regression guard for album failures leaving blocked download workers."""

    def broken():
        raise OSError("listing unavailable")
        yield

    with patch.object(syncer, "icloud_login") as login:
        login.return_value.photos.all = broken()
        with pytest.raises(OSError, match="listing unavailable"):
            await asyncio.wait_for(syncer.sync(), timeout=3)


@pytest.mark.asyncio
async def test_sync_reports_failed_downloads(syncer: iPhotoSync) -> None:
    """Regression guard for silently reporting failed downloads as successful."""
    item = SimpleNamespace(output_path=Path("photo.jpg"))
    with (
        patch.object(syncer, "icloud_login"),
        patch.object(syncer, "iter_photos", return_value=iter([item, item])),
        patch.object(
            syncer, "sync_photo", side_effect=[OSError("offline"), None]
        ) as download,
    ):
        with pytest.raises(RuntimeError, match="1 of 2"):
            await syncer.sync()
        assert download.call_count == 2


@pytest.mark.asyncio
async def test_login_does_not_block_dashboard(syncer: iPhotoSync) -> None:
    """Regression guard for slow Apple authentication stalling the dashboard."""
    loop_thread = get_ident()

    def login(**kwargs):
        assert get_ident() != loop_thread
        return SimpleNamespace(requires_2fa=False, requires_2sa=False)

    with patch("bungalo.backups.iphoto._PhotoService", side_effect=login):
        await syncer.icloud_login()
