import logging
import uuid
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request, status
from starlette.concurrency import run_in_threadpool
from app.auth import AuthContext, require_role
from app.models.scenario import ScenarioResponse
from app.models.common import ErrorCode
from app.services.event_bus import event_bus

from app.services.scenario_orchestrator import scenario_orchestrator

router = APIRouter()
logger = logging.getLogger("quorum.scenario")

ScenarioStep = Literal["inject_poison", "run_agents", "audit", "supersede", "restore", "reset"]


@router.post("/scenario/{step}", response_model=ScenarioResponse)
async def run_scenario_step(
    step: ScenarioStep,
    request: Request,
    auth: AuthContext = Depends(require_role(["auditor", "human"])),
):
    from app.config import settings

    if not settings.DEMO:
        raise HTTPException(status_code=404, detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": "The guided scenario is off. Set QUORUM_DEMO=1 to run it."}})
    req_id = getattr(request.state, "request_id", None)
    run_id = f"run_{uuid.uuid4().hex[:8]}"

    # Broadcast step start
    event_bus.publish(
        auth.tenant,
        "scenario_progress",
        {"run_id": run_id, "step": step, "state": "started"},
        request_id=req_id,
    )

    try:
        await run_in_threadpool(scenario_orchestrator.execute_step, step, tenant=auth.tenant, request_id=req_id or run_id)
    except ValueError as e:
        logger.warning("Scenario validation error on step %s: %s", step, e)
        event_bus.publish(
            auth.tenant,
            "scenario_progress",
            {"run_id": run_id, "step": step, "state": "failed", "detail": str(e)},
            request_id=req_id,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": {"code": ErrorCode.VALIDATION.value, "message": str(e)}},
        )
    except HTTPException as e:
        detail_msg = e.detail["error"]["message"] if isinstance(e.detail, dict) and "error" in e.detail else str(e.detail)
        logger.warning("Scenario HTTP %s on step %s: %s", e.status_code, step, detail_msg)
        event_bus.publish(
            auth.tenant,
            "scenario_progress",
            {"run_id": run_id, "step": step, "state": "failed", "detail": detail_msg},
            request_id=req_id,
        )
        raise
    except Exception as e:
        logger.exception("Scenario step %s failed unexpectedly", step)
        event_bus.publish(
            auth.tenant,
            "scenario_progress",
            {"run_id": run_id, "step": step, "state": "failed", "detail": f"{type(e).__name__}: {e}"[:200]},
            request_id=req_id,
        )
        raise

    # Broadcast step completion
    event_bus.publish(
        auth.tenant,
        "scenario_progress",
        {"run_id": run_id, "step": step, "state": "finished", "detail": f"Step '{step}' executed successfully."},
        request_id=req_id,
    )

    return ScenarioResponse(run_id=run_id, accepted=True)

