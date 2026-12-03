"""
The ticketing service's HTTP API, contract v1.1 (openapi.yaml in querydesk-docs):

    POST  /sr               create, or replay an Idempotency-Key (200)
    GET   /sr               list: user_id, status (comma list), updated_since, paged
    GET   /sr/{id}          one SR
    PATCH /sr/{id}/status   move an SR (approver only)

plus what the contract leaves to the service: an approver page (`/approve`)
and `/health`. Status changes and the approver page need HTTP Basic auth with
`ticketing_approver_password`; the orchestrator's calls (POST/GET) don't, so
the service must stay on a private network (compose: not published in prod).

    uv run uvicorn querydesk_ticketing.main:app --port 8081
"""

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from importlib import resources
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from querydesk.core.config import settings
from querydesk.services import catalog
from querydesk_ticketing import worker
from querydesk_ticketing.states import (
    OPEN,
    BadRequest,
    NotFound,
    Status,
    TicketingError,
    allowed_targets,
    parse_status,
    revert_at,
)
from querydesk_ticketing.store import NewSR, PgStore, Store

log = logging.getLogger(__name__)

KEY_PATTERN = r"^[0-9a-f]{32}$"


class SRCreate(BaseModel):
    user_id: str = Field(min_length=1)
    category_id: str
    description: str
    requires_approval: bool
    metadata: dict[str, str] = Field(default_factory=dict)


class StatusChange(BaseModel):
    status: str
    note: str | None = None
    changed_by: str | None = None


_basic = HTTPBasic(auto_error=False)


def approver(credentials: Annotated[HTTPBasicCredentials | None, Depends(_basic)]) -> str:
    """The approver's user name, or 401. No password configured disables approving."""
    password = settings.ticketing_approver_password
    if not password:
        raise HTTPException(
            status_code=503,
            detail="Approving is disabled: set TICKETING_APPROVER_PASSWORD",
        )
    if credentials is None or not secrets.compare_digest(
        credentials.password.encode("utf-8"), password.encode("utf-8")
    ):
        raise HTTPException(
            status_code=401,
            detail="Approver password required",
            headers={"WWW-Authenticate": 'Basic realm="QueryDesk approvals"'},
        )
    return credentials.username or "approver"


def _now() -> datetime:
    return datetime.now(UTC)


def _statuses(raw: str | None) -> set[Status] | None:
    if not raw:
        return None
    return {parse_status(s.strip()) for s in raw.split(",") if s.strip()}


def create_app(store: Store | None = None, run_worker: bool = True) -> FastAPI:
    """
    The app. Tests pass an in-memory `store` and run_worker=False; served, it
    connects to TICKETING_POSTGRES_DSN and starts the outbox/revert worker.
    """

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = store is None
        if owned:
            if not settings.ticketing_postgres_dsn:
                raise RuntimeError("TICKETING_POSTGRES_DSN is not set")
            app.state.store = await PgStore.connect(
                settings.ticketing_postgres_dsn, settings.ticketing_postgres_pool_max
            )
        else:
            app.state.store = store
        task = asyncio.create_task(worker.run_forever(app.state.store)) if run_worker else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if owned:
                await app.state.store.close()

    app = FastAPI(title="QueryDesk ticketing service", version="1.1.0", lifespan=lifespan)
    if store is not None:
        # Usable without the lifespan too (httpx's ASGITransport doesn't run it).
        app.state.store = store

    def get_store(request: Request) -> Store:
        return request.app.state.store

    StoreDep = Annotated[Store, Depends(get_store)]

    # Contract: errors are {"message": ...}, and a body or query that fails
    # validation is a 400 (FastAPI's default is 422).
    @app.exception_handler(TicketingError)
    async def _ticketing_error(_: Request, exc: TicketingError) -> JSONResponse:
        return JSONResponse({"message": str(exc)}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
        )
        return JSONResponse({"message": problems}, status_code=400)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"message": exc.detail}, status_code=exc.status_code, headers=exc.headers
        )

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/sr", status_code=201)
    async def create_sr(
        sr: SRCreate,
        response: Response,
        store: StoreDep,
        idempotency_key: Annotated[str, Header(pattern=KEY_PATTERN)],
    ) -> dict:
        if sr.category_id not in catalog.all_categories():
            raise BadRequest(f"Unknown category {sr.category_id!r}")
        record, created = await store.create(
            NewSR(
                user_id=sr.user_id,
                category_id=sr.category_id,
                description=sr.description,
                requires_approval=sr.requires_approval,
                metadata=sr.metadata,
                idempotency_key=idempotency_key,
                revert_at=revert_at(sr.metadata),
            ),
            _now(),
        )
        if created:
            log.info("Created SR %s (%s) for %s", record["id"], sr.category_id, sr.user_id)
        else:
            response.status_code = 200  # a replay returns the original, whatever its status
        return record

    @app.get("/sr")
    async def list_srs(
        store: StoreDep,
        user_id: str | None = None,
        status: str | None = None,
        updated_since: datetime | None = None,
        page: Annotated[int, Query(ge=0)] = 0,
        size: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict:
        if updated_since is not None and updated_since.tzinfo is None:
            raise BadRequest("updated_since needs a UTC offset")
        items, total = await store.list_srs(user_id, _statuses(status), updated_since, page, size)
        return {
            "items": items,
            "page": page,
            "size": size,
            "total_items": total,
            "total_pages": -(-total // size),
        }

    @app.get("/sr/{sr_id}")
    async def get_sr(sr_id: int, store: StoreDep) -> dict:
        record = await store.get(sr_id)
        if record is None:
            raise NotFound(f"SR {sr_id} not found")
        return record

    @app.patch("/sr/{sr_id}/status")
    async def change_status(
        sr_id: int,
        change: StatusChange,
        store: StoreDep,
        who: Annotated[str, Depends(approver)],
    ) -> dict:
        target = parse_status(change.status)
        record = await store.change_status(
            sr_id, target, change.note, change.changed_by or who, _now()
        )
        log.info("SR %s -> %s by %s", sr_id, target, change.changed_by or who)
        return record

    # --- approver page (not in the contract: the service's own UI) ------------

    @app.get("/approve", response_class=HTMLResponse, include_in_schema=False)
    async def approve_page(_: Annotated[str, Depends(approver)]) -> str:
        return (
            resources.files("querydesk_ticketing")
            .joinpath("static/approve.html")
            .read_text(encoding="utf-8")
        )

    @app.get("/approve/srs", include_in_schema=False)
    async def approver_list(
        store: StoreDep,
        _: Annotated[str, Depends(approver)],
        scope: str = "open",
    ) -> dict:
        statuses = set(OPEN) if scope == "open" else None
        items, total = await store.list_srs(None, statuses, None, 0, 200)
        items.sort(key=lambda r: r["id"], reverse=True)
        for r in items:
            r["next"] = sorted(allowed_targets(Status(r["status"]), r["requires_approval"]))
            r["category_name"] = (
                catalog.get(r["category_id"]).name
                if r["category_id"] in catalog.all_categories()
                else r["category_id"]
            )
        return {"items": items, "total_items": total}

    @app.get("/approve/srs/{sr_id}/history", include_in_schema=False)
    async def approver_history(
        sr_id: int, store: StoreDep, _: Annotated[str, Depends(approver)]
    ) -> list[dict]:
        if await store.get(sr_id) is None:
            raise NotFound(f"SR {sr_id} not found")
        return await store.history(sr_id)

    return app


app = create_app()
