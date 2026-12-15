import asyncio
import json
import tempfile
from contextlib import suppress
from pathlib import Path
from uuid import UUID

import pytest

from bungalo import ipc
from bungalo.app_manager import AppManager


@pytest.mark.asyncio
async def test_worker_only_accepts_pending_icloud_code(monkeypatch):
    manager = AppManager()
    monkeypatch.setattr(AppManager, "_instance", manager)
    task = await manager.create_task(
        title="test", prompt="code", metadata={"type": "icloud_2fa"}
    )
    other = await manager.create_task(title="test", prompt="unrelated")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        path = Path(tmp) / "verify"
        server = asyncio.create_task(ipc.serve(path, 22, ipc.verify))
        try:
            async with asyncio.timeout(2):
                while not path.exists():
                    await asyncio.sleep(0.01)
            prefix = UUID(task.task_id).bytes
            assert not await ipc.request(path, UUID(other.task_id).bytes + b"123456")
            assert not await ipc.request(path, prefix + b"abc123")
            assert not await ipc.request(path, prefix + b"1234567")
            assert await ipc.request(path, prefix + b"001234")
            assert not await ipc.request(path, prefix + b"123456")
            assert await task.wait() == "001234"
            assert "001234" not in json.dumps(await manager.get_state(metrics=False))
        finally:
            server.cancel()
            with suppress(asyncio.CancelledError):
                await server
