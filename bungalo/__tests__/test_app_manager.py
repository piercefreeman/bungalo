import pytest

from bungalo.app_manager import AppManager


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
