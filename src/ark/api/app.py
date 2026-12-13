"""The HTTP API under /v1 and the server's lifespan with the scheduler."""

import asyncio
import contextlib
import hmac
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from dataclasses import field
from typing import Annotated
from typing import Any
from typing import Protocol

from fastapi import APIRouter
from fastapi import Depends
from fastapi import FastAPI
from fastapi import Query
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.security import HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp
from starlette.types import Message
from starlette.types import Receive
from starlette.types import Scope
from starlette.types import Send

from ark import API_VERSION
from ark import __version__
from ark.api.models import BackupOut
from ark.api.models import CloudOut
from ark.api.models import CloudTestOut
from ark.api.models import EncryptionOut
from ark.api.models import ErrorBody
from ark.api.models import Health
from ark.api.models import PauseIn
from ark.api.models import PauseOut
from ark.api.models import ProblemOut
from ark.api.models import RestoreOut
from ark.api.models import RestoreTestOut
from ark.api.models import RunIn
from ark.api.models import SourceOut
from ark.api.models import SourcesIn
from ark.api.models import SourcesOut
from ark.api.models import Status
from ark.cloud.result import CLOUD_CHECK
from ark.crypto import signing
from ark.errors import ArkError
from ark.logs import register_secret
from ark.models.config import BackupConfig
from ark.models.run import RunRecord
from ark.models.sources import public_view
from ark.recovery.journal import Journal
from ark.run.engine import CloudTier
from ark.run.engine import Engine
from ark.run.pause import PauseStore
from ark.run.runner import Runner
from ark.run.schedule import due_slot
from ark.run.schedule import is_restore_test_day
from ark.run.schedule import next_run
from ark.run.status import compute_problems
from ark.run.status import healthy
from ark.run.status import last_restore_test
from ark.run.status import last_success
from ark.settings import Settings
from ark.sources.check import SourceChecker
from ark.state.secrets import SecretBox
from ark.state.store import Reachability
from ark.state.store import SourcesState
from ark.state.store import StateStore
from ark.timeutil import iso
from ark.timeutil import utcnow

log = logging.getLogger(__name__)
SCHEDULER_TICK = 30.0
# The first check waits a little after start, so the app can send its configuration and sources
# before a missed slot is caught up.
SCHEDULER_START_DELAY = 120.0
# No request needs more; a larger body is refused before it is parsed.
MAX_BODY = 1024 * 1024


class CheckableCloud(CloudTier, Protocol):
    def check(self) -> None: ...


@dataclass
class Services:
    settings: Settings
    state: StateStore
    engine: Engine
    runner: Runner
    cloud: CheckableCloud | None
    checker: SourceChecker = field(default_factory=SourceChecker)


def _error(status: int, code: str, message: str, details: dict[str, Any] | None = None) -> Any:
    body = ErrorBody(code=code, message=message, details=details or {})
    return JSONResponse(status_code=status, content=body.model_dump())


def _services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


ServicesDep = Annotated[Services, Depends(_services)]
bearer = HTTPBearer(auto_error=False)


def require_token(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    settings = _services(request).settings
    given = credentials.credentials.encode() if credentials else b""
    valid = [value for value in (settings.token, settings.token_previous) if value]
    matched = False
    for value in valid:
        matched |= hmac.compare_digest(given, value.encode())
    if not matched:
        raise ArkError("unauthorized", "A valid bearer token is required.", 401)


class BodyLimit:
    """Refuses a request body above MAX_BODY with 413 body_too_large. The body is read here
    up to the limit and handed on whole, so no handler ever parses a larger one."""

    def __init__(self, app: ASGIApp, limit: int = MAX_BODY) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.limit):
            await self._refuse(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.limit:
                await self._refuse(scope, receive, send)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = _error(413, "body_too_large", f"A request body is at most {self.limit} bytes.")
        await response(scope, receive, send)


def _sources_out(services: Services) -> SourcesOut:
    state = services.state.sources()
    if state is None:
        return SourcesOut(generation=None, received=None, confirmed=None, sources=[])
    items = []
    for source in state.sources:
        reach = state.reachability.get(source.id, Reachability())
        items.append(
            SourceOut(
                **public_view(source),
                reachable=reach.reachable,
                error=reach.error,
                checked=reach.checked,
            )
        )
    return SourcesOut(
        generation=state.generation,
        received=state.received,
        confirmed=state.confirmed,
        sources=items,
        accept_shrink=state.accept_shrink,
    )


def build_status(services: Services) -> Status:
    settings, state = services.settings, services.state
    now = utcnow()
    problems = compute_problems(settings, state, now)
    runs = state.runs()
    config, received = state.config()
    finished = [run for run in runs if run.finished]
    success = last_success(runs)
    tested = last_restore_test(runs)
    sources = state.sources()
    cloud = settings.cloud
    restore = Journal(settings.state_dir).current_safe()
    return Status(
        api_version=API_VERSION,
        ark_version=__version__,
        configured=received is not None,
        healthy=healthy(problems),
        problems=[ProblemOut(**problem.__dict__) for problem in problems],
        running=services.runner.current,
        last_run=finished[-1] if finished else None,
        last_success=success.finished if success else None,
        last_restore_test=RestoreTestOut(
            finished=tested.finished,
            ok=tested.restore_test == "passed",
            error=None
            if tested.restore_test == "passed" or tested.error is None
            else tested.error.message,
        )
        if tested
        else None,
        last_restore=RestoreOut(**restore.model_dump()) if restore else None,
        paused=pause_out(services, probe_lock=False),
        sources_generation=sources.generation if sources else None,
        sources_confirmed=sources.confirmed if sources else None,
        next_run=iso(next_run(now, config.schedule.hour_utc, runs, config.restore_test.weekday)),
        encryption=EncryptionOut(
            enabled=settings.age_recipient is not None, recipient=settings.age_recipient
        ),
        cloud=CloudOut(
            enabled=True,
            endpoint=cloud.endpoint,
            bucket=cloud.bucket,
            prefix=cloud.prefix,
            lock_days=cloud.lock_days,
        )
        if cloud
        else CloudOut(enabled=False),
    )


def pause_out(services: Services, probe_lock: bool = True) -> PauseOut:
    """The pause and whether a run still reads the sources. Only the pause endpoints probe the
    run lock, which also sees runs of other processes; the status relies on this process."""
    pause = PauseStore(services.settings.state_dir).active(utcnow())
    busy = services.runner.current is not None or (probe_lock and not services.state.lock.is_free())
    if pause is None:
        return PauseOut(paused=False, run_in_progress=busy)
    return PauseOut(
        paused=True,
        since=pause.since,
        until=pause.until,
        reason=pause.reason,
        run_in_progress=busy,
    )


# The errors every authenticated route can answer; a route adds the 404, 409 and 503 codes it can
# return itself, so the schema names only answers that really occur.
ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "`unauthorized`"},
    413: {"model": ErrorBody, "description": "`body_too_large`"},
    422: {"model": ErrorBody, "description": "`invalid_request`"},
    500: {"model": ErrorBody, "description": "`internal_error`"},
}
NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody, "description": "`not_found`"}
}
STATE_BUSY: dict[int | str, dict[str, Any]] = {
    503: {"model": ErrorBody, "description": "`state_busy`"}
}


def _conflict(*codes: str) -> dict[int | str, dict[str, Any]]:
    return {409: {"model": ErrorBody, "description": ", ".join(f"`{c}`" for c in codes)}}


def _put_sources(services: Services, body: SourcesIn) -> SourcesOut:
    """Stores or confirms the list and checks every source. The checker takes one list at a
    time; a second request while it works is refused with state_busy."""
    services.checker.reserve()
    try:
        outcome = services.state.put_sources(body.generation, list(body.sources))
        if outcome == "stale":
            raise ArkError(
                "stale_generation",
                "A newer or different source list with this generation is stored.",
                409,
            )
        checks = services.checker.check(body.sources, services.settings)
    finally:
        services.checker.release()

    def store_checks(state: SourcesState) -> None:
        state.reachability.update(checks)

    services.state.update_sources(store_checks)
    return _sources_out(services)


def _accept_shrink(services: Services, source_id: str) -> SourcesOut:
    """Accepts the shrink of a listed source, so the next successful run starts its history
    again."""
    state = services.state.sources()
    if state is None or source_id not in {source.id for source in state.sources}:
        raise ArkError("not_found", "No source with this id is stored.", 404)

    def accept(current: SourcesState) -> None:
        if source_id not in current.accept_shrink:
            current.accept_shrink.append(source_id)

    services.state.update_sources(accept)
    return _sources_out(services)


def _cloud_test(services: Services) -> CloudTestOut:
    cloud = services.cloud
    if cloud is None:
        return CloudTestOut(
            ok=False, code="cloud_off", message="No cloud tier is configured in Ark's env."
        )
    try:
        cloud.check()
    except ArkError as exc:
        return CloudTestOut(ok=False, code=exc.code, message=exc.message)
    services.state.save(CLOUD_CHECK, {})
    return CloudTestOut(ok=True)


def _start_run(services: Services, body: RunIn) -> Any:
    runner = services.runner
    if body.trigger == "pre-migration":
        assert body.revision is not None
        run = runner.pre_migration(body.revision)
        if run.error is not None:
            return _error(500, run.error.code, run.error.message, {"run": run.model_dump()})
        return JSONResponse(status_code=200, content=run.model_dump())
    if body.trigger == "verify":
        return runner.start_verify()
    return runner.start(body.trigger, body.trigger == "restore-test")


def _get_run(services: Services, run_id: str) -> RunRecord:
    current = services.runner.current
    if current is not None and current.id == run_id:
        return current
    for run in services.state.runs():
        if run.id == run_id:
            return run
    raise ArkError("not_found", "No run with this id.", 404)


def _put_pause(services: Services, body: PauseIn) -> PauseOut:
    PauseStore(services.settings.state_dir).start(utcnow(), body.minutes, body.reason)
    log.info("Backups paused for %s minutes: %s", body.minutes, body.reason)
    return pause_out(services)


def _delete_pause(services: Services) -> PauseOut:
    PauseStore(services.settings.state_dir).end()
    log.info("Backups resumed.")
    return pause_out(services)


def _health(services: Services) -> Any:
    problems = compute_problems(services.settings, services.state, utcnow())
    if healthy(problems):
        return Health(healthy=True)
    codes = [problem.code for problem in problems if problem.severity == "error"]
    return JSONResponse(status_code=503, content=Health(healthy=False, problems=codes).model_dump())


def _open_routes() -> APIRouter:
    router = APIRouter(prefix="/v1")

    @router.get(
        "/health", response_model=Health, responses={503: {"model": Health}}, tags=["health"]
    )
    async def health(services: ServicesDep) -> Any:
        return await run_in_threadpool(_health, services)

    return router


def _source_routes(router: APIRouter) -> None:
    @router.get("/sources", response_model=SourcesOut, responses=ERRORS, tags=["sources"])
    async def get_sources(services: ServicesDep) -> SourcesOut:
        return await run_in_threadpool(_sources_out, services)

    @router.put(
        "/sources",
        response_model=SourcesOut,
        responses={**ERRORS, **_conflict("stale_generation"), **STATE_BUSY},
        tags=["sources"],
    )
    async def put_sources(body: SourcesIn, services: ServicesDep) -> SourcesOut:
        return await run_in_threadpool(_put_sources, services, body)

    @router.post(
        "/sources/{source_id}/accept-shrink",
        response_model=SourcesOut,
        responses={**ERRORS, **NOT_FOUND, **STATE_BUSY},
        tags=["sources"],
    )
    async def accept_shrink(source_id: str, services: ServicesDep) -> SourcesOut:
        return await run_in_threadpool(_accept_shrink, services, source_id)


def _config_routes(router: APIRouter) -> None:
    @router.get("/status", response_model=Status, responses=ERRORS, tags=["status"])
    async def status(services: ServicesDep) -> Status:
        return await run_in_threadpool(build_status, services)

    @router.get("/openapi.json", include_in_schema=False)
    async def openapi(request: Request) -> Any:
        return request.app.openapi()

    @router.get("/config", response_model=BackupConfig, responses=ERRORS, tags=["config"])
    async def get_config(services: ServicesDep) -> BackupConfig:
        config, _ = await run_in_threadpool(services.state.config)
        return config

    @router.put("/config", response_model=BackupConfig, responses=ERRORS, tags=["config"])
    async def put_config(body: BackupConfig, services: ServicesDep) -> BackupConfig:
        await run_in_threadpool(services.state.set_config, body)
        return body

    @router.post("/cloud/test", response_model=CloudTestOut, responses=ERRORS, tags=["config"])
    async def cloud_test(services: ServicesDep) -> CloudTestOut:
        return await run_in_threadpool(_cloud_test, services)


def _run_routes(router: APIRouter) -> None:
    @router.post(
        "/runs",
        response_model=RunRecord,
        status_code=202,
        responses={
            **ERRORS,
            200: {"model": RunRecord, "description": "The finished pre-migration dump."},
            **_conflict("run_in_progress", "paused", "restore_pending"),
            500: {
                "model": ErrorBody,
                "description": "`internal_error`, or the error of a failed pre-migration dump"
                " with the run record under `run`.",
            },
        },
        tags=["runs"],
    )
    async def start_run(body: RunIn, services: ServicesDep) -> Any:
        return await run_in_threadpool(_start_run, services, body)

    @router.get("/runs", response_model=list[RunRecord], responses=ERRORS, tags=["runs"])
    async def list_runs(
        services: ServicesDep, limit: Annotated[int, Query(ge=1, le=500)] = 20
    ) -> list[RunRecord]:
        runs = await run_in_threadpool(services.state.runs)
        return list(reversed(runs))[:limit]

    @router.get(
        "/runs/{run_id}",
        response_model=RunRecord,
        responses={**ERRORS, **NOT_FOUND},
        tags=["runs"],
    )
    async def get_run(run_id: str, services: ServicesDep) -> RunRecord:
        return await run_in_threadpool(_get_run, services, run_id)

    @router.get("/backups", response_model=list[BackupOut], responses=ERRORS, tags=["backups"])
    async def backups(services: ServicesDep) -> list[BackupOut]:
        return await run_in_threadpool(list_backups, services)


def _pause_routes(router: APIRouter) -> None:
    @router.get("/pause", response_model=PauseOut, responses=ERRORS, tags=["pause"])
    async def get_pause(services: ServicesDep) -> PauseOut:
        return await run_in_threadpool(pause_out, services)

    @router.put(
        "/pause",
        response_model=PauseOut,
        responses=ERRORS,
        tags=["pause"],
    )
    async def put_pause(body: PauseIn, services: ServicesDep) -> PauseOut:
        return await run_in_threadpool(_put_pause, services, body)

    @router.delete("/pause", response_model=PauseOut, responses=ERRORS, tags=["pause"])
    async def delete_pause(services: ServicesDep) -> PauseOut:
        return await run_in_threadpool(_delete_pause, services)


def build_router() -> APIRouter:
    router = APIRouter(prefix="/v1", dependencies=[Depends(require_token)])
    _config_routes(router)
    _source_routes(router)
    _run_routes(router)
    _pause_routes(router)
    combined = APIRouter()
    combined.include_router(_open_routes())
    combined.include_router(router)
    return combined


def list_backups(services: Services) -> list[BackupOut]:
    runs = {run.id: run for run in services.state.runs()}
    verified = services.state.load("verified")
    in_cloud = set(services.state.load("cloud").get("backups", []))
    result = []
    for backup in reversed(services.engine.layout.backups()):
        index = backup.index
        run = runs.get(index.id)
        result.append(
            BackupOut(
                id=index.id,
                trigger=index.trigger,
                created=index.created,
                revision=index.revision,
                postgres_version=index.postgres_version,
                dump_bytes=index.dump.stored_size,
                encrypted=index.encrypted,
                files=index.files,
                restore_tested=bool(run and run.restore_test == "passed"),
                verified=verified.get(index.id),
                in_cloud=backup.directory.name in in_cloud,
            )
        )
    return result


async def _scheduler(services: Services) -> None:
    await asyncio.sleep(SCHEDULER_START_DELAY)
    while True:
        try:
            await run_in_threadpool(_tick, services)
        except Exception:
            log.exception("The scheduler tick failed.")
        await asyncio.sleep(SCHEDULER_TICK)


def _tick(services: Services) -> None:
    services.runner.settle_restore()
    config, _ = services.state.config()
    now = utcnow()
    runs = services.state.runs()
    if services.runner.current is None and any(run.state in ("queued", "running") for run in runs):
        # A command killed outside the server leaves its run marked running, which would
        # hold the slot for good; recover() marks it interrupted once nobody holds the lock.
        services.runner.recover()
        runs = services.state.runs()
    slot = due_slot(now, config.schedule.hour_utc, runs, config.restore_test.weekday)
    if slot is None or PauseStore(services.settings.state_dir).active(now) is not None:
        return
    with contextlib.suppress(ArkError):
        services.runner.start("scheduled", is_restore_test_day(slot, config.restore_test.weekday))


def build_services(settings: Settings, cloud: CheckableCloud | None = None) -> Services:
    settings.require_server()
    for secret in (
        settings.token,
        settings.token_previous,
        settings.secret_key,
        settings.secret_key_previous,
        settings.cloud.secret_access_key if settings.cloud else None,
    ):
        register_secret(secret)
    assert settings.secret_key is not None
    box = SecretBox(settings.secret_key, settings.secret_key_previous)
    state = StateStore(settings.state_dir, box)
    if state.sources() is not None and box.used_previous:
        log.info("Re-encrypting the stored secrets with the current key.")
        state.rewrite_secrets()
    if cloud is None and settings.cloud is not None:
        from ark.cloud.s3 import S3Cloud

        cloud = S3Cloud(settings.cloud)
    try:
        key = signing.load(settings.state_dir)
        if key is not None:
            log.info("Ark signs its indexes with %s.", signing.public_text(key.public_key()))
    except ArkError as exc:
        # Every run fails with signing_failed and shows it; the API stays up to report it.
        log.error("%s", exc.message)
    engine = Engine(settings, state, cloud)
    runner = Runner(engine)
    runner.recover()
    return Services(settings, state, engine, runner, cloud)


def create_app(services: Services, scheduler: bool = True) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if services.cloud is not None:
            await run_in_threadpool(_check_cloud, services)
        if scheduler:
            task = asyncio.create_task(_scheduler(services))
        yield
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title="Ark",
        version=__version__,
        description="The backup sidecar's API for the app it runs next to.",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.services = services
    app.add_middleware(BodyLimit)
    app.include_router(build_router())

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = get_openapi(
                title=app.title,
                version=app.version,
                description=app.description,
                routes=app.routes,
            )
        return app.openapi_schema

    # FastAPI documents replacing this method to customize the schema; mypy sees a method.
    app.openapi = openapi  # type: ignore[method-assign]

    @app.exception_handler(ArkError)
    async def ark_error(_: Request, exc: ArkError) -> JSONResponse:
        response: JSONResponse = _error(exc.status, exc.code, exc.message)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {
                "loc": list(error.get("loc", ())),
                "msg": error.get("msg", ""),
                "type": error.get("type"),
            }
            for error in exc.errors()
        ]
        first = errors[0] if errors else {"loc": [], "msg": "invalid"}
        where = ".".join(str(part) for part in first["loc"][1:]) or "body"
        response: JSONResponse = _error(
            422, "invalid_request", f"{where}: {first['msg']}", {"errors": errors}
        )
        return response

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("The request failed unexpectedly.", exc_info=exc)
        response: JSONResponse = _error(
            500, "internal_error", "The request failed unexpectedly; see Ark's log."
        )
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        response: JSONResponse = _error(
            exc.status_code, codes.get(exc.status_code, "http_error"), str(exc.detail)
        )
        return response

    return app


def _check_cloud(services: Services) -> None:
    assert services.cloud is not None
    check: dict[str, str] = {}
    try:
        services.cloud.check()
    except ArkError as exc:
        log.error("The cloud tier check failed: %s", exc.message)
        check["check_error"] = exc.message
    services.state.save(CLOUD_CHECK, check)
