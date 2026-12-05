import time
from typing import List
from fastapi import APIRouter, Depends, HTTPException, Request, status
from app.auth import get_auth_context, AuthContext, require_role
from app.models.handoffs import Handoff, ReviewRequest, ReviewDecision
from app.models.common import ErrorCode, HandoffStatus, HandoffKind, Status
from app.graph.queries import get_graph_store
from app.services.event_bus import event_bus

from app.services.access import handoff_visible
from app.services.workspace import viewer_for

router = APIRouter()


@router.get("/handoffs", response_model=List[Handoff])
def list_handoffs(auth: AuthContext = Depends(get_auth_context)):
    store = get_graph_store(auth.tenant)
    with store.handoff_lock:
        return [h for h in store.handoffs if handoff_visible(store, viewer_for(store, auth.member_id), h)]


@router.post("/handoffs/{handoff_id}/claim", response_model=Handoff)
def claim_handoff(
    handoff_id: str,
    request: Request,
    auth: AuthContext = Depends(get_auth_context),
):
    store = get_graph_store(auth.tenant)
    req_id = getattr(request.state, "request_id", None)
    with store.handoff_lock:
        target = next((h for h in store.handoffs if h.id == handoff_id), None)
        if not target or not handoff_visible(store, viewer_for(store, auth.member_id), target):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": f"Handoff '{handoff_id}' not found."}},
            )

        # Role enforcement
        if auth.role == "agent" and target.kind != HandoffKind.TASK:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": {
                        "code": ErrorCode.FORBIDDEN_ROLE.value,
                        "message": f"Agents may only claim TASK handoffs. Handoff '{handoff_id}' is kind '{target.kind.value}'.",
                    }
                },
            )

        if target.status == HandoffStatus.COMPLETED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"error": {"code": ErrorCode.CONFLICT.value, "message": f"Handoff '{handoff_id}' is already COMPLETED."}},
            )

        now_ms = int(time.time() * 1000)

        # Atomic lease check (Brief Section 5.8)
        # Allowed if PENDING or if IN_PROGRESS with expired lease
        anchor_ok = True
        if target.kind == HandoffKind.TASK and target.context_root_id:
            anchor = store.nodes.get(target.context_root_id)
            if anchor is None or anchor.status != Status.HEALTHY or getattr(anchor, "stale", False):
                anchor_ok = False

        is_claimable = anchor_ok and (
            target.status == HandoffStatus.PENDING
            or target.status == HandoffStatus.TIMED_OUT
            or (target.status == HandoffStatus.IN_PROGRESS and target.lease_until is not None and target.lease_until < now_ms)
        )

        if not is_claimable:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": ErrorCode.CONFLICT.value,
                        "message": f"Handoff '{handoff_id}' already claimed by '{target.claimed_by}' with active lease until {target.lease_until}." if anchor_ok else f"Anchor node for handoff '{handoff_id}' is not HEALTHY.",
                    }
                },
            )

        prev = (target.status, target.claimed_by, target.claimed_at, target.lease_until)
        claimer = auth.agent_id or auth.role
        target.status = HandoffStatus.IN_PROGRESS
        target.claimed_by = claimer
        target.claimed_at = now_ms
        target.lease_until = now_ms + 60000
        try:
            store.commit(req_id)
        except BaseException:
            target.status, target.claimed_by, target.claimed_at, target.lease_until = prev
            raise

    event_bus.publish(
        auth.tenant,
        "handoff_claimed",
        {
            "handoff_id": target.id,
            "winner": claimer,
            "losers": [],
            "lease_until": target.lease_until,
        },
        request_id=req_id,
    )
    event_bus.publish(
        auth.tenant,
        "handoff_updated",
        {"handoff": target.model_dump()},
        request_id=req_id,
    )

    return target


@router.post("/handoffs/{handoff_id}/review", response_model=Handoff)
def review_handoff(
    handoff_id: str,
    body: ReviewRequest,
    request: Request,
    auth: AuthContext = Depends(require_role(["human"])),
):
    store = get_graph_store(auth.tenant)
    req_id = getattr(request.state, "request_id", None)
    approved_notice = None
    pending_node_events: list[dict] = []
    with store._lock:
        with store.handoff_lock:
            target = next((h for h in store.handoffs if h.id == handoff_id), None)
            if not target or not handoff_visible(store, viewer_for(store, auth.member_id), target):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": f"Handoff '{handoff_id}' not found."}},
                )
            if target.kind == HandoffKind.TASK:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error": {"code": ErrorCode.CONFLICT.value, "message": f"Task handoff '{handoff_id}' cannot be reviewed; claim it instead."}},
                )
            if target.status == HandoffStatus.COMPLETED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error": {"code": ErrorCode.CONFLICT.value, "message": f"Handoff '{handoff_id}' was already completed."}},
                )

            target.status = HandoffStatus.COMPLETED
            note_val = body.note or body.notes
            if note_val:
                target.note = note_val

            if body.decision in [ReviewDecision.APPROVE, "approve", "APPROVE"] and target.context_root_id:
                from app.models.common import GateStatus
                action_node = store.nodes.get(target.context_root_id)
                if action_node and action_node.action:
                    action_node.action.gate = GateStatus.PASSED
                    notice = action_node.action.correction_notice
                    if notice:
                        notice["status"] = "APPROVED_PENDING_DELIVERY"
                        action_node.correction_notice = notice
                        approved_notice = (action_node.id, notice)
                    pending_node_events.append({"node": action_node.model_dump()})
                if target.correction_notice:
                    target.correction_notice["status"] = "APPROVED_PENDING_DELIVERY"

                alert_node = store.nodes.get(f"alert_retraction_{target.context_root_id}")
                if alert_node:
                    alert_node.label = f"Retraction approved, delivery pending: {target.context_root_id}"[:120]
                    pending_node_events.append({"node": alert_node.model_dump()})

        store.commit(req_id)

    for ev_data in pending_node_events:
        event_bus.publish(auth.tenant, "node_updated", ev_data, request_id=req_id)
    event_bus.publish(
        auth.tenant,
        "handoff_updated",
        {"handoff": target.model_dump()},
        request_id=req_id,
    )
    if approved_notice is not None:
        event_bus.publish(
            auth.tenant,
            "correction_approved",
            {"action_id": approved_notice[0], "status": "APPROVED_PENDING_DELIVERY", "notice": approved_notice[1]},
            request_id=req_id,
        )

    return target
