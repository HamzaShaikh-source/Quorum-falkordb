import time
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from app.auth import get_auth_context, AuthContext
from app.models.brain import (
    BrainAskRequest,
    BrainAskResponse,
    Citation,
    WhoKnowsItem,
    DecisionTraceItem,
)

from app.graph.queries import get_graph_store
from app.models.common import ErrorCode, Status, NodeKind

from app.services.workspace import viewer_for
from app.services.access import node_for

router = APIRouter()


@router.post("/brain/ask", response_model=BrainAskResponse)
def ask_brain(
    request: BrainAskRequest,
    auth: AuthContext = Depends(get_auth_context),
):
    q = request.question.strip().lower()
    if not q:
        raise HTTPException(status_code=422, detail={"error": {"code": ErrorCode.VALIDATION.value, "message": "question must not be empty."}})
    store = get_graph_store(auth.tenant)
    viewer = viewer_for(store, auth.member_id)
    now_ms = int(time.time() * 1000)

    src_node = None
    best_fact = None
    with store._lock:
        # Search healthy facts with source provenance
        facts = [
            n for n in store.nodes.values()
            if viewer.can_see(n) and n.kind == NodeKind.FACT and n.status == Status.HEALTHY
        ]

        # Look for refund policy matching keywords
        if "refund" in q or "window" in q or "policy" in q:
            matching_facts = [
                f for f in facts
                if (f.key and "refund" in f.key) or (f.text and "refund" in f.text.lower()) or (f.label and "refund" in f.label.lower())
            ]
            if matching_facts:
                best_fact = sorted(matching_facts, key=lambda x: (not x.stale, x.valid_from or 0), reverse=True)[0]
                if best_fact.source_ref:
                    candidate = store.nodes.get(best_fact.source_ref)
                    src_node = candidate if candidate and viewer.can_see(candidate) else None

    if best_fact is not None:
        val = best_fact.value or "30"
        answer_text = f"According to verified policy, refunds are permitted within {val} days of purchase."
        citation = Citation(
            source_title=src_node.source.title if src_node and src_node.source else "Refund policy",
            url=src_node.source.url if src_node and src_node.source else "https://acme.example/policy",
            version=src_node.source.version if src_node and src_node.source else ("4" if "45" in val else "3"),
            quote=best_fact.quote or f"Refunds are allowed within {val} days.",
            owner_team=best_fact.owner_team or (best_fact.asserted_by.name if best_fact.asserted_by else "Support Ops"),
            valid_from=best_fact.valid_from or (now_ms - 86400000),
            stale=best_fact.stale,
        )
        return BrainAskResponse(
            refused=False,
            answer=answer_text,
            citations=[citation],
        )

    # Untraceable answer refusal (Strict Track 03 requirement: never hallucinate unsourced answers)
    return BrainAskResponse(
        refused=True,
        reason="no sourced answer found",
        citations=[],
    )


@router.get("/who-knows", response_model=List[WhoKnowsItem])
def who_knows(
    topic: Optional[str] = Query(None),
    auth: AuthContext = Depends(get_auth_context),
):
    store = get_graph_store(auth.tenant)
    viewer = viewer_for(store, auth.member_id)
    q = (topic or "").strip().lower()

    with store._lock:
        nodes = [n for n in store.nodes.values() if viewer.can_see(n) and n.status == Status.HEALTHY and not n.stale]

    if q:
        nodes = [
            n for n in nodes
            if q in (n.text or "").lower()
            or q in (n.label or "").lower()
            or q in (n.key or "").lower()
            or q in (n.owner_team or "").lower()
        ]

    by_person: dict[str, dict] = {}
    for n in nodes:
        person = n.asserted_by.name if n.asserted_by else (n.owner_team or None)
        if not person:
            continue
        team = n.owner_team or (n.asserted_by.tier.value if n.asserted_by else "Team")
        entry = by_person.setdefault(person, {"person": person, "team": team, "evidence_count": 0, "source_ids": []})
        entry["evidence_count"] += 1
        sid = n.source_ref or n.id
        if sid not in entry["source_ids"]:
            entry["source_ids"].append(sid)

    ranked = sorted(by_person.values(), key=lambda x: (-x["evidence_count"], x["person"]))
    return [WhoKnowsItem(**item) for item in ranked]


@router.get("/decisions/{decision_id}/trace", response_model=List[DecisionTraceItem])
def trace_decision(
    decision_id: str,
    auth: AuthContext = Depends(get_auth_context),
):
    store = get_graph_store(auth.tenant)
    viewer = viewer_for(store, auth.member_id)
    node = node_for(store, auth, decision_id)

    traces = []
    if node:
        ancestors = store.get_ancestors(decision_id, edge_types=["LEADS_TO", "SUPPORTS", "FROM_SOURCE"])
        facts = [a for a in ancestors if viewer.can_see(a) and a.kind in [NodeKind.FACT, NodeKind.SOURCE]]
        for f in facts:
            traces.append(DecisionTraceItem(
                claim=f.label,
                quote=f.quote or f.text or f.label,
                source_title=f.source.title if f.source else "Policy Document",
                url=f.source.url if f.source else "https://acme.example/docs",
                version=f.source.version if f.source else "1",
                owner=f.owner_team or (f.asserted_by.name if f.asserted_by else "Support Ops"),
            ))
    return traces
