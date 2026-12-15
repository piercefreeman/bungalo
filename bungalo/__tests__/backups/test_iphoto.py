import asyncio
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pyicloud_ipd.base import PyiCloudService
from pyicloud_ipd.version_size import AssetVersionSize

from bungalo.backups.iphoto import iPhotoSync


def test_apple_frame_header() -> None:
    """Regression guard for Apple's 503 when the sign-in request lacks a frame ID."""
    service = PyiCloudService.__new__(PyiCloudService)
    service.domain = "com"
    service.client_id = "test-client"
    service.session_data = {"scnt": "test-session"}
    headers = service._get_auth_headers({"Accept": "application/json"})
    assert (
        headers["X-Apple-Frame-Id"] == headers["X-Apple-OAuth-State"] == "test-client"
    )
    assert headers["scnt"] == "test-session"
    assert headers["Accept"] == "application/json"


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
        assert kwargs["password_provider"]() == syncer.password
        return SimpleNamespace(requires_2fa=False, requires_2sa=False)

    with patch(
        "bungalo.backups.iphoto.PyiCloudService", autospec=True, side_effect=login
    ):
        await syncer.icloud_login()


def test_interrupted_nas_copy_is_retried(syncer: iPhotoSync, tmp_path: Path) -> None:
    """Regression guard against a partial destination suppressing the next download."""
    destination = tmp_path / "photo.jpg"
    item = MagicMock(output_path=destination)

    def download(*, download_path: str, **kwargs) -> bool:
        Path(download_path).write_bytes(b"complete")
        return True

    def interrupt(src: Path, dst: Path) -> None:
        dst.write_bytes(b"partial")
        raise OSError("connection lost")

    with (
        patch(
            "bungalo.backups.iphoto.download.download_media",
            autospec=True,
            side_effect=download,
        ) as fetch,
        patch.object(syncer, "inject_exif"),
    ):
        with (
            patch("bungalo.backups.iphoto.copyfile", side_effect=interrupt),
            pytest.raises(OSError),
        ):
            syncer.sync_photo(MagicMock(), item)
        assert not list(tmp_path.iterdir())
        syncer.sync_photo(MagicMock(), item)
        assert fetch.call_count == 2
        assert destination.read_bytes() == b"complete"


@pytest.mark.asyncio
async def test_two_factor_requests_device_prompt(syncer: iPhotoSync) -> None:
    """Regression guard for a dashboard task appearing without an Apple prompt."""
    client = MagicMock(spec=PyiCloudService)
    client.trigger_push_notification.return_value = True
    client.validate_2fa_code.return_value = True
    task = AsyncMock()
    task.url = "http://dashboard.test/tasks/one"
    task.wait.return_value = "123456"
    with patch("bungalo.backups.iphoto.AppManager.get") as manager:
        manager.return_value.create_task = AsyncMock(return_value=task)
        await syncer.request_2fa(client)
    client.trigger_push_notification.assert_called_once_with()
    client.validate_2fa_code.assert_called_once_with("123456")
    task.mark_completed.assert_awaited_once()
