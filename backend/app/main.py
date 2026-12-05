# Copyright (c) 2026 Aaditya Arunpal, Hamza Shaikh, and Janani S. All Rights Reserved.
# SPDX-License-Identifier: AGPL-3.0-only
# Dual-licensed under GNU AGPLv3 and Commercial License (see COMMERCIAL_LICENSE.md).

import sys
from pathlib import Path

# Ensure repo root and backend are always in sys.path
_repo_root = str(Path(__file__).resolve().parent.parent.parent)
_backend_dir = str(Path(__file__).resolve().parent.parent)
if _repo_root not in sys.path:
    sys.path.insert(0, _repo_root)
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app import db
from app.db import FalkorUnavailable
from app.observability import clear_issue, configure_logging, report_issue, request_id_var
from app.auth import resolve_token
from app.graph.queries import sync_all
from app.ratelimit import _is_trusted_proxy as _is_trusted_proxy, auth_failures, client_ip, http_limiter
from app.services import console_audit
from app.services.mcp_guard import record_event
from app.models.common import ErrorCode
from app.routes import (
    meta,
    graph,
    events,
    scenario,
    blast,
    handoffs,
    actions,
    agents,
    procedures,
    prompt_diff,
    brain,
    system,
    health,
    workspace as workspace_routes,
    mcp_info,
    catalog,
    observe,
    audit,
    session as session_routes,
    falkordb_proof,
    connect as connect_routes,
    work as work_routes,
    guide as guide_routes,
)

configure_logging()
logger = logging.getLogger("quorum.api")

_mcp_app = None
if os.getenv("QUORUM_EMBED_MCP") == "1":
    from app.mcp_embed import build_mcp_app

    _mcp_app = build_mcp_app()


def _flusher(stop: threading.Event) -> None:
    """Persists changes made by background work (agents, saga) that happen outside a request."""
    backoff_s = 0.5
    last_warn_ts = 0.0
    while not stop.wait(backoff_s):
        had_error = False
        try:
            from app.graph.queries import _stores, _stores_lock, get_graph_store
            from app.services.saga import saga_worker

            # Discover persisted tenants too, so recovery does not wait for a user request after restart.
            for name in db.get_client().list_graphs():
                if name.startswith("quorum:"):
                    tenant_id = name[len("quorum:"):]
                    try:
                        get_graph_store(tenant_id)
                    except Exception as exc:
                        had_error = True
                        report_issue("flusher", f"Failed loading tenant {tenant_id}: {type(exc).__name__}: {exc}"[:200])
                        logger.warning("Flusher failed loading tenant %s: %s", tenant_id, exc)
            with _stores_lock:
                stores = list(_stores.values())
            for store in stores:
                try:
                    saga_worker.process_pending(store, tenant=store.tenant)
                except Exception as exc:
                    had_error = True
                    report_issue("saga", f"Saga worker error for {store.tenant}: {type(exc).__name__}: {exc}"[:200])
                    logger.warning("Saga worker failed for tenant %s: %s", store.tenant, exc)
                try:
                    store.commit()
                except Exception as exc:
                    had_error = True
                    report_issue("flusher", f"Commit failed for {store.tenant}: {type(exc).__name__}: {exc}"[:200])
                    logger.warning("Flusher commit failed for tenant %s: %s", store.tenant, exc)
            if not had_error:
                clear_issue("flusher")
                clear_issue("saga")
                backoff_s = 0.5
            else:
                backoff_s = min(15.0, max(1.0, backoff_s * 2.0))
        except Exception as exc:
            report_issue("flusher", f"{type(exc).__name__}: {exc}"[:200])
            now = time.monotonic()
            if now - last_warn_ts >= 15.0:
                logger.warning("Flusher pass failed: %s", exc)
                last_warn_ts = now
            backoff_s = min(15.0, max(1.0, backoff_s * 2.0))


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    t = None
    if settings.PERSISTENCE == "falkordb":
        db.check_health(force=True)
        t = threading.Thread(target=_flusher, args=(stop,), daemon=True, name="quorum-flusher")
        t.start()
    try:
        if _mcp_app is not None:
            try:
                async with _mcp_app.router.lifespan_context(_mcp_app):
                    yield
            except RuntimeError as exc:
                if "can only be called once" in str(exc):
                    yield
                else:
                    raise
        else:
            yield
    finally:
        stop.set()
        if t is not None:
            t.join(timeout=2)


app = FastAPI(
    lifespan=lifespan,
    title="Quorum API",
    version=settings.CONTRACT_VERSION,
    description="Quorum Graph Memory & Multi-Agent Coordination Engine",
    docs_url="/docs",
    openapi_url="/openapi.json",
)


_READ_ONLY_POSTS = ("/api/context/retrieve", "/api/work/announce", "/api/brain/ask", "/api/blast/")


def _is_read_only_post(path: str) -> bool:
    return path == "/api/events" or path.startswith(_READ_ONLY_POSTS)


def _is_open_path(path: str) -> bool:
    return path in ("/api/health", "/docs", "/openapi.json", "/redoc") or path.startswith("/docs/")


def _unavailable(reason: str, request_id: str | None = None) -> JSONResponse:
    details = {"reason": reason, "url": db.redacted_url(), "steps": db.SETUP_STEPS}
    if request_id:
        details["request_id"] = request_id
    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": ErrorCode.FALKORDB_UNAVAILABLE.value,
                "message": "FalkorDB is not set up or not running. Quorum needs it and will not run without it.",
                "details": details,
            }
        },
        headers={"Retry-After": "3"},
    )


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return (request.headers.get("x-quorum-token") or "").strip()


def _problem(
    status_code: int,
    code: str,
    message: str,
    headers: dict | None = None,
    request_id: str | None = None,
) -> JSONResponse:
    err: dict = {"code": code, "message": message}
    if request_id:
        err["details"] = {"request_id": request_id}
    return JSONResponse(status_code=status_code, content={"error": err}, headers=headers or {})


class _PayloadTooLarge(Exception):
    pass


def _client_ip(request: Request) -> str:
    return client_ip(request)


def _audit_console_action(request: Request, token: str, ms: float) -> None:
    """Writes by people (or the console) go into the same log as agent tool calls. Never lets a logging problem fail the request."""
    try:
        hit = console_audit.describe(request.method, request.url.path)
        info = resolve_token(token) if hit else None
        if hit and info:
            record_event(info, hit[0], hit[1], ms)
    except Exception as exc:
        logger.warning("Console audit recording failed on %s %s: %s", request.method, request.url.path, exc)


@app.middleware("http")
async def falkordb_gate(request: Request, call_next):
    """Every API call needs FalkorDB. If it is down, nothing is served and the caller is told how to fix it."""
    path = request.url.path
    req_id = getattr(request.state, "request_id", None)
    guarded = (path.startswith("/api/") or path.startswith("/mcp")) and not _is_open_path(path)
    if settings.PERSISTENCE != "falkordb" or not guarded or request.method == "OPTIONS":
        return await call_next(request)
    h = db.check_health()
    if not h["up"]:
        return _unavailable(h["error"] or "unreachable", req_id)
    try:
        response = await call_next(request)
        if request.method != "GET" and response.status_code < 400 and not _is_read_only_post(path):
            # Writes are durable before the caller hears "accepted".
            await run_in_threadpool(sync_all, req_id)
        return response
    except FalkorUnavailable as e:
        logger.warning("FalkorDB unavailable during %s %s: %s", request.method, path, e.reason)
        return _unavailable(e.reason, req_id)
    except Exception as e:  # redis / falkordb driver errors mean the database went away mid-request
        if e.__class__.__module__.split(".")[0] in ("redis", "falkordb"):
            logger.warning("FalkorDB driver disconnect during %s %s: %s: %s", request.method, path, type(e).__name__, e)
            db.reset_client()
            db.check_health(force=True)
            return _unavailable(f"{type(e).__name__}: {e}"[:300], req_id)
        raise


@app.middleware("http")
async def edge_guard(request: Request, call_next):
    """
    Everything between the network and a route: body size cap, failed-sign-in lockout, rate limits, the Authorization
    header check on /mcp, and a record of what people do through the console.
    """
    path = request.url.path
    req_id = getattr(request.state, "request_id", None)
    is_mcp = path == "/mcp" or path.startswith("/mcp/")
    if request.method == "OPTIONS" or not (is_mcp or path.startswith("/api/")) or _is_open_path(path):
        return await call_next(request)
    try:
        content_length = int(request.headers.get("content-length") or 0)
    except (ValueError, TypeError):
        content_length = 0
    if content_length > settings.MAX_BODY_BYTES:
        return _problem(413, ErrorCode.PAYLOAD_TOO_LARGE.value, f"Requests are limited to {settings.MAX_BODY_BYTES} bytes.", request_id=req_id)
    ip = _client_ip(request)
    wait = auth_failures.locked(ip)
    if wait:
        return _problem(429, ErrorCode.LOCKED_OUT.value, f"Too many failed sign-ins. Try again in {int(wait) + 1}s.", {"Retry-After": str(int(wait) + 1)}, request_id=req_id)
    token = _bearer(request)
    limiter_key = token if (token and resolve_token(token)) else ip
    if path != "/api/events":
        ok, wait = http_limiter.allow(limiter_key)
        if not ok:
            return _problem(429, ErrorCode.RATE_LIMITED.value, f"Too many requests. Retry in {wait:.1f}s.", {"Retry-After": str(max(1, int(wait + 0.999)))}, request_id=req_id)
    if is_mcp:
        if token:
            if not resolve_token(token):
                auth_failures.record(ip)
                return _problem(401, ErrorCode.UNAUTHENTICATED.value, "Invalid token in the Authorization header.", {"WWW-Authenticate": "Bearer"}, request_id=req_id)
        elif settings.mcp_header_required():
            return _problem(401, ErrorCode.UNAUTHENTICATED.value, "This hub requires Authorization: Bearer <token> on /mcp.", {"WWW-Authenticate": "Bearer"}, request_id=req_id)

    seen_bytes = 0
    orig_receive = getattr(request, "_receive", None)
    if orig_receive is not None:
        async def _capped_receive():
            nonlocal seen_bytes
            msg = await orig_receive()
            if msg.get("type") == "http.request":
                seen_bytes += len(msg.get("body", b""))
                if seen_bytes > settings.MAX_BODY_BYTES:
                    raise _PayloadTooLarge()
            return msg

        request._receive = _capped_receive

    t0 = time.time()
    try:
        response = await call_next(request)
    except _PayloadTooLarge:
        return _problem(413, ErrorCode.PAYLOAD_TOO_LARGE.value, f"Requests are limited to {settings.MAX_BODY_BYTES} bytes.", request_id=req_id)
    if response.status_code == 401:
        auth_failures.record(ip)
    elif request.method != "GET" and response.status_code < 400 and token:
        _audit_console_action(request, token, (time.time() - t0) * 1000)
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Headers every response carries: no sniffing, no framing, no referrer, and API answers are never cached."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith(("/api/", "/mcp")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    req_id = request.headers.get("X-Request-Id") or f"req_{uuid.uuid4().hex[:8]}"
    request.state.request_id = req_id
    token = request_id_var.set(req_id)
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        response = JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL.value,
                    "message": "Unexpected server error. Check server logs with request_id.",
                    "details": {"request_id": req_id},
                }
            },
        )
    finally:
        request_id_var.reset(token)
    response.headers["X-Request-Id"] = req_id
    return response


def _status_error_code(status_code: int) -> str:
    if status_code == 401:
        return ErrorCode.UNAUTHENTICATED.value
    if status_code == 403:
        return ErrorCode.FORBIDDEN_ROLE.value
    if status_code == 404:
        return ErrorCode.NOT_FOUND.value
    if status_code == 409:
        return ErrorCode.CONFLICT.value
    if status_code == 413:
        return ErrorCode.PAYLOAD_TOO_LARGE.value
    if status_code == 429:
        return ErrorCode.RATE_LIMITED.value
    if status_code == 503:
        return ErrorCode.FALKORDB_UNAVAILABLE.value
    if status_code >= 500:
        return ErrorCode.INTERNAL.value
    return ErrorCode.VALIDATION.value


# Standardized error responses matching docs/CONTRACT.md
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    hdrs = dict(exc.headers) if exc.headers else None
    req_id = getattr(request.state, "request_id", None)
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        body = dict(exc.detail)
        err = dict(body["error"])
        if req_id:
            details = dict(err.get("details") or {})
            details.setdefault("request_id", req_id)
            err["details"] = details
        body["error"] = err
        return JSONResponse(status_code=exc.status_code, content=body, headers=hdrs)

    err_obj: dict = {
        "code": _status_error_code(exc.status_code),
        "message": str(exc.detail),
    }
    if req_id:
        err_obj["details"] = {"request_id": req_id}
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": err_obj},
        headers=hdrs,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    req_id = getattr(request.state, "request_id", None)
    details: dict = {"errors": exc.errors()}
    if req_id:
        details["request_id"] = req_id
    logger.warning("Validation error on %s %s: %s", request.method, request.url.path, exc.errors())
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "error": {
                "code": ErrorCode.VALIDATION.value,
                "message": "Invalid request parameters or payload.",
                "details": details,
            }
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    req_id = getattr(request.state, "request_id", None)
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": {
                "code": ErrorCode.INTERNAL.value,
                "message": "Unexpected server error. Check server logs with request_id.",
                "details": {"request_id": req_id} if req_id else None,
            }
        },
    )


# CORS configuration — registered AFTER all @app.middleware("http") functions so it wraps every response (including 401/413/429/503).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id"],
)


# Mount routes under /api
api_prefix = settings.API_PREFIX

app.include_router(health.router, prefix=api_prefix, tags=["Health"])
app.include_router(workspace_routes.router, prefix=api_prefix, tags=["Workspace"])
app.include_router(mcp_info.router, prefix=api_prefix, tags=["MCP"])
app.include_router(catalog.router, prefix=api_prefix, tags=["MCP"])
app.include_router(observe.router, prefix=api_prefix, tags=["MCP"])
app.include_router(audit.router, prefix=api_prefix, tags=["MCP"])
app.include_router(session_routes.router, prefix=api_prefix, tags=["Session"])
app.include_router(falkordb_proof.router, prefix=api_prefix, tags=["FalkorDB"])
app.include_router(connect_routes.router, prefix=api_prefix, tags=["Connect"])
app.include_router(work_routes.router, prefix=api_prefix, tags=["Coordination"])
app.include_router(guide_routes.router, prefix=api_prefix, tags=["Guide"])
app.include_router(meta.router, prefix=api_prefix, tags=["Meta"])
app.include_router(graph.router, prefix=api_prefix, tags=["Graph"])
app.include_router(events.router, prefix=api_prefix, tags=["Events"])
app.include_router(scenario.router, prefix=api_prefix, tags=["Scenario"])
app.include_router(blast.router, prefix=api_prefix, tags=["Blast"])
app.include_router(handoffs.router, prefix=api_prefix, tags=["Handoffs"])
app.include_router(actions.router, prefix=api_prefix, tags=["Actions"])
app.include_router(agents.router, prefix=api_prefix, tags=["Agents"])
app.include_router(procedures.router, prefix=api_prefix, tags=["Procedures"])
app.include_router(prompt_diff.router, prefix=api_prefix, tags=["Prompt Diff"])
app.include_router(brain.router, prefix=api_prefix, tags=["Company Brain"])
app.include_router(system.router, prefix=api_prefix, tags=["System & Benchmarks"])


if _mcp_app is not None:
    from app.mcp_embed import mount

    mount(app, _mcp_app)


@app.get("/")
def root():
    return {
        "service": "Quorum API",
        "version": settings.CONTRACT_VERSION,
        "docs": "/docs",
        "openapi": "/openapi.json",
    }
