from typing import Optional
from fastapi import APIRouter, Depends, Query
from app.auth import get_auth_context, AuthContext
from app.models.agents import PromptDiffResponse, PromptDiffNode
from app.models.common import Status

from app.graph.queries import get_graph_store
from app.models.common import NodeKind

from app.services.workspace import viewer_for

router = APIRouter()


@router.get("/prompt-diff", response_model=PromptDiffResponse)
def get_prompt_diff(
    agent: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_auth_context),
):
    store = get_graph_store(auth.tenant)
    viewer = viewer_for(store, auth.member_id)
    agent_filter = (agent or "").strip()
    with store._lock:
        epoch_after = store.epoch
        visible = [
            n for n in store.nodes.values()
            if viewer.can_see(n)
            and n.kind in [NodeKind.FACT, NodeKind.CONCLUSION]
            and (
                not agent_filter
                or (n.asserted_by and n.asserted_by.id == agent_filter)
                or n.origin == agent_filter
            )
        ]
        quarantined = [n for n in visible if n.status == Status.QUARANTINED]
        healthy = [n for n in visible if n.status == Status.HEALTHY]

    after_nodes = [
        PromptDiffNode(node_id=n.id, text=n.text or n.label, status=n.status)
        for n in healthy
    ]
    if quarantined:
        removed_ids = [n.id for n in quarantined]
        before_nodes = after_nodes + [
            PromptDiffNode(node_id=n.id, text=n.text or n.label, status=Status.HEALTHY)
            for n in quarantined
        ]
        return PromptDiffResponse(
            epoch_before=max(1, epoch_after - 1),
            epoch_after=epoch_after,
            before=before_nodes,
            after=after_nodes,
            removed_ids=removed_ids,
        )

    return PromptDiffResponse(
        epoch_before=epoch_after,
        epoch_after=epoch_after,
        before=after_nodes,
        after=after_nodes,
        removed_ids=[],
    )
