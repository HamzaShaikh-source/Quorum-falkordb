from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from app.auth import get_auth_context, AuthContext, require_role
from app.models.graph import GraphResponse, NodeDetailResponse, StatusHistoryEntry
from app.models.common import ErrorCode, Status

from app.graph.queries import get_graph_store
from app.config import settings
from app.services import workspace as ws
from app.services.event_bus import event_bus
import time

router = APIRouter()


@router.get("/graph", response_model=GraphResponse)
def get_graph(as_of: Optional[int] = None, auth: AuthContext = Depends(get_auth_context)):
    store = get_graph_store(tenant=auth.tenant)
    now_ms = int(time.time() * 1000)
    with store._lock:
        if as_of is not None:
            nodes = store.get_as_of(as_of)
        else:
            nodes = list(store.nodes.values())

        viewer = ws.viewer_for(store, auth.member_id)
        nodes = [n for n in nodes if viewer.can_see(n)]
        node_ids = {n.id for n in nodes}
        edges = [e for e in store.edges if e.source in node_ids and e.target in node_ids]
        epoch = store.epoch

    return GraphResponse(
        contract_version=settings.CONTRACT_VERSION,
        tenant=auth.tenant,
        epoch=epoch,
        # Must match the SSE stream's numbering, or a client that opens the stream from this seq replays or misses events.
        seq=event_bus.get_tenant_buffer(auth.tenant).current_seq,
        as_of=as_of,
        generated_at=now_ms,
        truncated=False,
        nodes=nodes,
        edges=edges,
    )


@router.get("/node/{node_id}", response_model=NodeDetailResponse)
def get_node(node_id: str, auth: AuthContext = Depends(get_auth_context)):
    store = get_graph_store(tenant=auth.tenant)
    viewer = ws.viewer_for(store, auth.member_id)
    target = None
    with store._lock:
        cand = store.nodes.get(node_id)
        if cand is not None and viewer.can_see(cand):
            target = cand
            edges = list(store.edges)
            all_nodes = {i: n for i, n in store.nodes.items() if viewer.can_see(n)}
            base_ts = target.valid_from or int(time.time() * 1000)

    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "error": {
                    "code": ErrorCode.NOT_FOUND.value,
                    "message": f"Node with id '{node_id}' not found.",
                }
            },
        )

    # Compute provenance path to root
    path = [target]
    curr_id = node_id
    visited_ids = {curr_id}
    while True:
        parent_edge = next((e for e in edges if e.target == curr_id and (e.type.value in ["LEADS_TO", "SUPPORTS", "FROM_SOURCE"] if hasattr(e.type, 'value') else str(e.type) in ["LEADS_TO", "SUPPORTS", "FROM_SOURCE"])), None)
        if not parent_edge or parent_edge.source in visited_ids:
            break
        parent_node = all_nodes.get(parent_edge.source)
        if not parent_node:
            break
        path.insert(0, parent_node)
        visited_ids.add(parent_node.id)
        curr_id = parent_node.id

    # Descendants count
    descendant_count = sum(1 for e in edges if e.source == node_id and e.target in all_nodes)

    status_history = [
        StatusHistoryEntry(
            ts=target.valid_from or base_ts,
            status=Status.HEALTHY,
            reason="Node created from source",
        )
    ]
    if target.status == Status.QUARANTINED:
        status_history.append(
            StatusHistoryEntry(
                ts=target.quarantined_at or base_ts,
                status=Status.QUARANTINED,
                reason=f"Cascade invalidation from root {target.quarantine_root or 'poison'}",
            )
        )
    elif target.status == Status.SUPERSEDED:
        status_history.append(
            StatusHistoryEntry(
                ts=target.valid_to or base_ts,
                status=Status.SUPERSEDED,
                reason="Superseded by verified newer policy",
            )
        )

    return NodeDetailResponse(
        node=target,
        path=path,
        descendant_count=descendant_count,
        status_history=status_history,
    )


class GraphRestoreRequest(BaseModel):
    root_id: Optional[str] = None
    node_id: Optional[str] = None


class GraphRestoreResponse(BaseModel):
    success: bool
    root_id: str
    restored_nodes: list[str]
    restored_count: int
    epoch: int


@router.post("/graph/restore", response_model=GraphRestoreResponse)
def restore_graph(
    payload: GraphRestoreRequest,
    request: Request,
    auth: AuthContext = Depends(require_role(["auditor", "human"])),
):
    from app.services.auditor import auditor_service
    target_id = (payload.root_id or payload.node_id or "").strip()
    if not target_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": {"code": ErrorCode.VALIDATION.value, "message": "Either root_id or node_id must be provided."}},
        )
    req_id = getattr(request.state, "request_id", None)
    store = get_graph_store(tenant=auth.tenant)
    with store._lock:
        target = store.nodes.get(target_id)
        viewer = ws.viewer_for(store, auth.member_id)
        if target is None or not viewer.can_see(target):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": f"Node '{target_id}' not found."}},
            )
        restored = auditor_service.restore(store, target_id, tenant=auth.tenant, request_id=req_id)
        if not restored and target.status != Status.QUARANTINED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": {"code": ErrorCode.CONFLICT.value, "message": f"Node '{target_id}' is {target.status.value}, not QUARANTINED."}},
            )
        store.commit(req_id)
        visible_restored = [nid for nid in restored if nid in store.nodes and viewer.can_see(store.nodes[nid])]
        return GraphRestoreResponse(
            success=True,
            root_id=target_id,
            restored_nodes=visible_restored,
            restored_count=len(visible_restored),
            epoch=store.epoch,
        )
