import time
from typing import Optional
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from app.auth import get_auth_context, AuthContext
from app.graph.queries import get_graph_store
from app.models.common import ErrorCode, NodeKind, Reversibility, Status
from app.models.scenario import BlastPreviewResponse, BlastReportResponse, BlastActionsBreakdown

from app.services.workspace import viewer_for
from app.services.access import node_for

router = APIRouter()


class BlastPreviewRequest(BaseModel):
    node_id: Optional[str] = None
    root_id: Optional[str] = None


@router.post("/blast/preview", response_model=BlastPreviewResponse)
def blast_preview_post(payload: BlastPreviewRequest, auth: AuthContext = Depends(get_auth_context)):
    target_id = (payload.node_id or payload.root_id or "").strip()
    if not target_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": {"code": ErrorCode.VALIDATION.value, "message": "Either node_id or root_id is required."}},
        )
    return blast_preview(target_id, auth)


@router.post("/blast/{node_id}/preview", response_model=BlastPreviewResponse)
def blast_preview_post_path(node_id: str, auth: AuthContext = Depends(get_auth_context)):
    return blast_preview(node_id, auth)


@router.get("/blast/{node_id}/preview", response_model=BlastPreviewResponse)
def blast_preview(node_id: str, auth: AuthContext = Depends(get_auth_context)):
    node_id = node_id.strip()
    if not node_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": {"code": ErrorCode.VALIDATION.value, "message": "node_id must not be empty."}},
        )
    store = get_graph_store(auth.tenant)
    with store._lock:
        viewer = viewer_for(store, auth.member_id)
        node_for(store, auth, node_id)
        descendants = store.get_descendants(node_id, edge_types=["LEADS_TO", "SUPPORTS", "FROM_SOURCE"])
        all_affected = [store.nodes[node_id]] + [n for n in descendants if viewer.can_see(n)]
        facts = sum(1 for n in all_affected if n.kind == NodeKind.FACT)
        conclusions = sum(1 for n in all_affected if n.kind == NodeKind.CONCLUSION)
        actions = [n for n in all_affected if n.kind == NodeKind.ACTION]
        staged = sum(1 for a in actions if a.action and not a.action.executed)
        executed_rev = sum(1 for a in actions if a.action and a.action.executed and a.action.reversibility == Reversibility.REVERSIBLE)
        executed_comp = sum(1 for a in actions if a.action and a.action.executed and a.action.reversibility == Reversibility.COMPENSABLE)
        executed_irrev = sum(1 for a in actions if a.action and a.action.executed and a.action.reversibility == Reversibility.IRREVERSIBLE)

        return BlastPreviewResponse(
            root_id=node_id,
            node_ids=[n.id for n in all_affected],
            facts=facts,
            conclusions=conclusions,
            actions=BlastActionsBreakdown(
                staged=staged,
                executed_reversible=executed_rev,
                executed_compensable=executed_comp,
                executed_irreversible=executed_irrev,
            ),
        )


@router.get("/blast/{node_id}/report", response_model=BlastReportResponse)
def blast_report(node_id: str, auth: AuthContext = Depends(get_auth_context)):
    node_id = node_id.strip()
    if not node_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": {"code": ErrorCode.VALIDATION.value, "message": "node_id must not be empty."}},
        )
    now_ms = int(time.time() * 1000)
    store = get_graph_store(auth.tenant)
    with store._lock:
        viewer = viewer_for(store, auth.member_id)
        root_node = node_for(store, auth, node_id)
        if root_node.status != Status.QUARANTINED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": {"code": ErrorCode.CONFLICT.value, "message": f"Node '{node_id}' is {root_node.status.value}, not QUARANTINED."}},
            )

        # Compute visible depths & affected nodes consistently
        depth_map = {node_id: 0}
        queue = [node_id]
        while queue:
            curr = queue.pop(0)
            curr_d = depth_map[curr]
            for e in store.edges:
                if e.source == curr and e.type.value in ["LEADS_TO", "SUPPORTS", "FROM_SOURCE"] and e.target in store.nodes and viewer.can_see(store.nodes[e.target]):
                    if e.target not in depth_map:
                        depth_map[e.target] = curr_d + 1
                        queue.append(e.target)

        all_affected = [store.nodes[nid] for nid in depth_map]
        facts = sum(1 for n in all_affected if n.kind == NodeKind.FACT)
        conclusions = sum(1 for n in all_affected if n.kind == NodeKind.CONCLUSION)
        actions = [n for n in all_affected if n.kind == NodeKind.ACTION]
        actions_cancelled = sum(1 for a in actions if a.action and not a.action.executed)
        actions_compensated = sum(1 for a in actions if a.action and a.action.executed and a.action.compensation and a.action.compensation.status.value in ["COMPENSATED", "PENDING_COMPENSATION"])
        actions_escalated = sum(1 for a in actions if a.action and a.action.executed and a.action.reversibility == Reversibility.IRREVERSIBLE)

        by_depth = defaultdict(list)
        for nid, d in depth_map.items():
            by_depth[d].append(nid)

        node_ids_by_depth = [by_depth[d] for d in sorted(by_depth.keys())]

        return BlastReportResponse(
            root_id=node_id,
            quarantined_at=root_node.quarantined_at or now_ms,
            ms_to_containment=1,
            facts=facts,
            conclusions=conclusions,
            actions_cancelled=actions_cancelled,
            actions_compensated=actions_compensated,
            actions_escalated=actions_escalated,
            node_ids_by_depth=node_ids_by_depth,
        )
