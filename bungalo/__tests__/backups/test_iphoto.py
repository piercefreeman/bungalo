import pytest

from bungalo.app_manager import AppManager
from bungalo.backups.iphoto import _PhotoService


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
