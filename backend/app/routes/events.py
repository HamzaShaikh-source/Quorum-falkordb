import asyncio
import json
import logging
import time
from typing import Any, Optional
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from app import db
from app.auth import get_auth_context, AuthContext, resolve_token
from app.config import settings
from app.db import FalkorUnavailable
from app.graph.queries import get_graph_store
from app.services import workspace as ws
from app.services.event_bus import event_bus
from app.services.event_scope import event_visible

router = APIRouter()
logger = logging.getLogger("quorum.events")


def _parse_last_id(raw: Any) -> tuple[Optional[int], bool]:
    if raw is None:
        return None, False
    if isinstance(raw, int):
        return raw, False
    text = str(raw).strip()
    if not text:
        return None, False
    try:
        return int(text), False
    except ValueError:
        return None, True


@router.get("/events")
async def sse_events(
    request: Request = None,  # type: ignore[assignment]
    last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
    query_last_id: Optional[int] = Query(None, alias="last_event_id"),
    auth: AuthContext = Depends(get_auth_context),
):
    parsed_hdr, bad_hdr = _parse_last_id(last_event_id)
    effective_last_id = parsed_hdr if parsed_hdr is not None else query_last_id
    buf = event_bus.get_tenant_buffer(auth.tenant)
    store = get_graph_store(auth.tenant)
    req_id = getattr(getattr(request, "state", None), "request_id", None)

    def current_viewer():
        info = resolve_token(auth.token)
        if info is None or info.get("member_id") != auth.member_id:
            return None
        return ws.viewer_for(store, auth.member_id)

    async def event_generator():
        queue = buf.subscribe()
        last_replayed_seq = effective_last_id or 0
        next_heartbeat = time.monotonic() + 15.0
        try:
            # Flush the response headers right away so clients can tell the stream is open before the first real event.
            yield f"event: heartbeat\ndata: {{\"ts\": {int(time.time() * 1000)}}}\n: keep-alive\n\n"
            if bad_hdr:
                yield "event: resync_required\ndata: {}\n\n"
                return
            # Check re-sync
            if effective_last_id is not None:
                missed = buf.get_events_since(effective_last_id)
                if missed is None:
                    yield "event: resync_required\ndata: {}\n\n"
                    return
                for ev in missed:
                    viewer = current_viewer()
                    if viewer is None:
                        logger.info("Closing SSE stream during replay: session token revoked")
                        return
                    if not event_visible(store, viewer, ev):
                        continue
                    last_replayed_seq = max(last_replayed_seq, ev.seq)
                    yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {ev.model_dump_json()}\n\n"

            while True:
                timeout = max(0.1, next_heartbeat - time.monotonic())
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=timeout)
                    if ev.seq > last_replayed_seq:
                        viewer = current_viewer()
                        if viewer is None:
                            logger.info("Closing SSE stream: session token revoked")
                            return
                        if event_visible(store, viewer, ev):
                            last_replayed_seq = max(last_replayed_seq, ev.seq)
                            yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {ev.model_dump_json()}\n\n"
                except asyncio.TimeoutError:
                    pass

                if time.monotonic() >= next_heartbeat:
                    next_heartbeat = time.monotonic() + 15.0
                    if current_viewer() is None:
                        logger.info("Closing SSE stream on heartbeat: session token revoked")
                        return
                    if settings.PERSISTENCE == "falkordb" and not db.check_health()["up"]:
                        yield f"event: error\ndata: {json.dumps({'code': 'FALKORDB_UNAVAILABLE', 'message': 'FalkorDB connection lost.', 'request_id': req_id})}\n\n"
                        return
                    now_ms = int(time.time() * 1000)
                    yield f"event: heartbeat\ndata: {{\"ts\": {now_ms}}}\n\n"
        except FalkorUnavailable as exc:
            logger.warning("SSE stream closed due to FalkorDB unavailability: %s", exc.reason)
            yield f"event: error\ndata: {json.dumps({'code': 'FALKORDB_UNAVAILABLE', 'message': exc.reason, 'request_id': req_id})}\n\n"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("SSE stream failed unexpectedly for tenant %s", auth.tenant)
            yield f"event: error\ndata: {json.dumps({'code': 'INTERNAL', 'message': f'{type(exc).__name__}: {exc}'[:200], 'request_id': req_id})}\n\n"
        finally:
            buf.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
