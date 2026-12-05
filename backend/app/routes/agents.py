from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from app.auth import get_auth_context, AuthContext
from app.graph.queries import get_graph_store
from app.models.agents import AgentItem, AgentResumeResponse, AgentMemoryItem
from app.models.common import ErrorCode, NodeKind, Status
from app.services.fixtures import get_fixture_agents
from app.services.workspace import viewer_for

router = APIRouter()


@router.get("/agents", response_model=List[AgentItem])
def list_agents(auth: AuthContext = Depends(get_auth_context)):
    from app.config import settings

    return get_fixture_agents() if settings.DEMO else []


@router.get("/agents/{agent_id}/resume", response_model=AgentResumeResponse)
def resume_agent(agent_id: str, auth: AuthContext = Depends(get_auth_context)):
    from app.config import settings

    store = get_graph_store(auth.tenant)
    viewer = viewer_for(store, auth.member_id)
    known = {a.id for a in get_fixture_agents()} if settings.DEMO else set()
    with store._lock:
        known.update(store.agent_state.keys())
        known.update(m["id"] for m in (store.workspace or {}).get("members", []))
        if agent_id not in known:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": {"code": ErrorCode.NOT_FOUND.value, "message": f"Agent '{agent_id}' not found."}},
            )
        epoch = store.epoch
        memories = [
            AgentMemoryItem(
                fact_id=n.id,
                text=n.text or n.label,
                source_ref=n.source_ref or "unknown",
                quote=n.quote or n.text or n.label,
                status=n.status,
            )
            for n in store.nodes.values()
            if viewer.can_see(n) and n.kind == NodeKind.FACT and n.status == Status.HEALTHY and not n.stale
        ]
    return AgentResumeResponse(
        session_id=f"sess_{agent_id}_{epoch}",
        summary=f"Resumed {agent_id} at epoch {epoch} with {len(memories)} healthy facts.",
        memories=memories,
    )
