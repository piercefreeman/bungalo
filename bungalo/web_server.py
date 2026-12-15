import os
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import RequestResponseEndpoint

from bungalo import ipc
from bungalo.app_manager import AppManager, TaskNotFoundError
from bungalo.config.config import RootConfig
from bungalo.constants import Service

FRONTEND = Path(__file__).resolve().parents[1] / "frontend" / "out"
router = APIRouter()


class TaskSubmission(BaseModel):
    value: str


@router.get("/api/state")
async def read_state():
    """Return the service and task snapshot without submitted codes."""
    if os.environ.get("BUNGALO_ROLE") == Service.WEB:
        return ipc.combined_state()
    return await AppManager.get().get_state()


@router.get("/api/tasks/{task_id}")
async def read_task(task_id: str):
    """Resolve a dashboard task or return 404."""
    state = await read_state()
    task = next((task for task in state["tasks"] if task["id"] == task_id), None)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.post("/api/tasks/{task_id}")
async def submit_task(task_id: str, submission: TaskSubmission):
    """Deliver a response to the workflow awaiting this task."""
    try:
        if os.environ.get("BUNGALO_ROLE") == Service.WEB:
            code = submission.value.strip()
            if len(code) != 6 or not code.isascii() or not code.isdigit():
                raise HTTPException(422, "Enter six digits")
            if not await ipc.request(
                ipc.RUN / "worker/verify", UUID(task_id).bytes + code.encode()
            ):
                raise TaskNotFoundError(task_id)
        else:
            await AppManager.get().submit_task_value(task_id, submission.value)
    except (OSError, TimeoutError) as exc:
        raise HTTPException(503, "Verification unavailable") from exc
    except (
        TaskNotFoundError,
        ValueError,
    ) as exc:  # pragma: no cover - FastAPI handles response
        raise HTTPException(status_code=404, detail="Task not found") from exc
    return {"status": "submitted"}


@router.get("/healthz")
async def healthcheck():
    """Report process availability to an approved device."""
    return {"status": "ok"}


@router.get("/tasks/{task_id}")
async def task_page(task_id: str):
    """Serve the static task shell for a direct verification link."""
    return FileResponse(FRONTEND / "tasks.html")


def create_app(root: RootConfig, port: int) -> FastAPI:
    """Authorize the actual socket peer on a Tailscale-bound, proxy-free listener."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    clients = {str(ip) for ip in root.dashboard_clients}
    host = root.self_ip if port == 80 else f"{root.self_ip}:{port}"
    origin = f"http://{host}"

    @app.middleware("http")
    async def authorize(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # The interface authenticates the peer. Never trust forwarded identity headers.
        if not request.client or request.client.host not in clients:
            return Response(status_code=403)
        if request.headers.get("host") != host:
            return Response(status_code=403)
        source = request.headers.get("origin")
        if (source is not None or request.method == "POST") and source != origin:
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    app.include_router(router)

    app.mount("/", StaticFiles(directory=FRONTEND, html=True))
    return app
