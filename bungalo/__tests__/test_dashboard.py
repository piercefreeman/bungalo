from ipaddress import IPv4Address
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bungalo import web_server
from bungalo.app_manager import AppManager
from bungalo.config.config import RootConfig
from bungalo.dashboard import serve_dashboard

SERVER = "100.64.0.10"
CLIENT = "100.64.0.11"
ORIGIN = f"http://{SERVER}"


@pytest.mark.asyncio
async def test_dashboard_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(web_server, "FRONTEND", tmp_path)
    (tmp_path / "index.html").write_text("dashboard")
    (tmp_path / "tasks.html").write_text("task")
    manager = AppManager()
    monkeypatch.setattr(AppManager, "_instance", manager)
    task = await manager.create_task(title="Verification", prompt="Enter code")
    root = RootConfig(self_ip=SERVER, dashboard_clients=[IPv4Address(CLIENT)])
    app = web_server.create_app(root, 80)
    path = f"/api/tasks/{task.task_id}"

    for address in ("192.168.1.2", "100.64.0.12", "127.0.0.1"):
        with TestClient(app, base_url=ORIGIN, client=(address, 1234)) as client:
            client.headers.update({"X-Forwarded-For": CLIENT, "Origin": ORIGIN})
            for url in ("/", "/api/state", path, "/tasks/one", "/healthz"):
                assert client.get(url).status_code == 403
            assert client.post(path, json={"value": "bad"}).status_code == 403

    with TestClient(app, base_url=ORIGIN, client=(CLIENT, 1234)) as client:
        assert client.get("/").text == "dashboard"
        assert client.get(f"/tasks/{task.task_id}").text == "task"
        assert client.get("/", headers={"Host": "other.test"}).status_code == 403
        assert client.post(path, json={"value": "bad"}).status_code == 403
        client.headers["Origin"] = "https://other.test"
        assert client.post(path, json={"value": "bad"}).status_code == 403
        assert "access-control-allow-origin" not in client.options(path).headers
        client.headers["Origin"] = ORIGIN
        assert client.get("/api/state").status_code == 200
        assert client.post(path, json={"value": "ok"}).status_code == 200
        assert await task.wait() == "ok"


@pytest.mark.asyncio
async def test_no_dashboard_by_default():
    await serve_dashboard(RootConfig(), 80)
    with pytest.raises(ValueError):
        RootConfig(self_ip="0.0.0.0", dashboard_clients=[IPv4Address(CLIENT)])
    with pytest.raises(ValueError):
        RootConfig(self_ip=SERVER, dashboard_clients=[IPv4Address("192.168.1.2")])
