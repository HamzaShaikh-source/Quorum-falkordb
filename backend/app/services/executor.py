import logging
import time
from typing import Optional
from fastapi import HTTPException, status

from app.graph.queries import GraphStore
from app.models.common import ErrorCode
from app.models.graph import GraphNode
from app.services.helpdesk import helpdesk_service, external_key
from app.services.event_bus import event_bus

logger = logging.getLogger("quorum.executor")


class ActionExecutorService:
    """
    Handles action execution with the atomic execute guard.
    - Runs execute_guard (check-and-set).
    - If 0 rows return, NEVER calls the external API and returns 409 GUARD_REFUSED.
    - If guard succeeds, dispatches to helpdesk and sets confirmed=True on 200.
    """
    def execute(
        self,
        store: GraphStore,
        action_id: str,
        tenant: str = "acme",
        request_id: Optional[str] = None,
    ) -> GraphNode:
        action = store.nodes.get(action_id)
        if not action or not action.action:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": f"Action '{action_id}' not found."}},
            )

        # 1. Atomic execute guard check-and-set
        with store._lock:
            guard_passed = store.execute_guard(action_id, request_id=request_id)
            if guard_passed:
                idempotency_key = external_key(tenant, action)
                action.action.executed_at = int(time.time() * 1000)
                action.action.execution_attempts = 1
                action.action.execution_lease_until = action.action.executed_at + 30000
                # No external call until execution intent and stable key are durable.
                try:
                    store.commit(request_id)
                except BaseException:
                    action.action.executed = False
                    action.action.confirmed = False
                    action.action.executed_at = None
                    action.action.execution_attempts = 0
                    action.action.execution_lease_until = None
                    raise
        if not guard_passed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": ErrorCode.GUARD_REFUSED.value,
                        "message": f"Execute guard refused action '{action_id}': one or more ancestors or supporters are not healthy, or gate was blocked.",
                    }
                },
            )

        # 2. Call external API (Helpdesk) with idempotency key
        try:
            resp = helpdesk_service.execute_action(
                idempotency_key=idempotency_key,
                action_type=action.action.type,
                payload=action.action.payload,
            )
        except Exception as exc:
            logger.warning("Helpdesk execution transport error for action %s: %s: %s", action_id, type(exc).__name__, exc)
            with store._lock:
                action.action.delivery_error = f"{type(exc).__name__}: {exc}"[:200]
                action.action.execution_lease_until = None
                store.commit(request_id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": {"code": ErrorCode.SERVICE_UNAVAILABLE.value, "message": "External service unavailable; execution outcome requires reconciliation."}},
            ) from exc

        with store._lock:
            if resp.get("status") == 200:
                action.action.confirmed = True
                action.action.executed_at = int(time.time() * 1000)
                action.action.delivery_error = None
                action.action.execution_lease_until = None
                store.commit(request_id)
                event_bus.publish(
                    tenant,
                    "action_executed",
                    {"action_id": action.id, "confirmed": True},
                    request_id=request_id,
                )
                return action
            elif resp.get("status") == 409:
                # Action was tombstoned!
                action.action.confirmed = False
                action.action.delivery_error = "TOMBSTONED"
                action.action.execution_lease_until = None
                store.commit(request_id)
                event_bus.publish(
                    tenant,
                    "action_executed",
                    {"action_id": action.id, "confirmed": False},
                    request_id=request_id,
                )
                msg = resp.get("message") or resp.get("detail") or "Action tombstoned."
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"error": {"code": ErrorCode.CONFLICT.value, "message": msg}},
                )
            else:
                upstream_status = int(resp.get("status") or 500)
                detail_msg = str(resp.get("error") or resp.get("detail") or resp.get("message") or f"HTTP {upstream_status}")[:200]
                logger.warning("Helpdesk returned HTTP %s for action %s: %s", upstream_status, action_id, detail_msg)
                action.action.confirmed = False
                action.action.delivery_error = f"HTTP {upstream_status}: {detail_msg}"[:200]
                action.action.execution_lease_until = None
                store.commit(request_id)
                if 400 <= upstream_status < 500 and upstream_status not in (408, 429):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail={"error": {"code": ErrorCode.VALIDATION.value, "message": f"External service rejected action payload ({upstream_status}): {detail_msg}"}},
                    )
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={"error": {"code": ErrorCode.UPSTREAM.value, "message": f"External service error ({upstream_status}): {detail_msg}"}},
                )


action_executor = ActionExecutorService()
