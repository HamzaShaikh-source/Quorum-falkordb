"""Write tools: remember_fact, observe, derive, stage_action, execute_action, claim_handoff, review_handoff."""
import re
import time
import hashlib
from fastapi import HTTPException
import uuid
from typing import Any, Dict, List, Optional

from app.config import settings
from app.graph.queries import get_graph_store
from app.models.common import EdgeType, GateStatus, HandoffKind, HandoffStatus, NodeKind, Reversibility, Status, Tier
from app.models.graph import ActionInfo, AssertedBy, GraphEdge, GraphNode
from app.services.access import inherited_scopes, handoff_visible, node_for, creation_matches
from app.services import observer
from app.services import roles
from app.services.auditor import auditor_service
from app.services.context_pack import resolve_ref
from app.services.event_bus import event_bus
from app.services.executor import action_executor
from app.services.gate import quorum_gate
from app.services.mcp_guard import AuthError, _get_auth, effective_token, emit as _emit, guarded, viewer_of as _viewer  # noqa: F401


_ID_OK = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LIMITS = {"key": 120, "value": 500, "text": 4000, "quote": 1000, "origin": 40}


def validate_fields(**fields: Any) -> Optional[str]:
    """The write gate's plain-code checks: ids, sizes, control characters, credentials. Returns the reason to refuse, or None."""
    for name, v in fields.items():
        if v is None:
            continue
        if name == "id":
            if not isinstance(v, str) or not _ID_OK.match(v):
                return "id must be 1 to 80 characters of letters, digits and _ . : -"
            continue
        if not isinstance(v, str):
            return f"{name} must be a string."
        if len(v) > _LIMITS.get(name, 4000):
            return f"{name} is too long (limit {_LIMITS.get(name, 4000)} characters)."
        if _CTRL.search(v):
            return f"{name} contains control characters."
        if observer.has_secret(v):
            return f"{name} looks like a credential, so it was not stored. Remove the secret and describe the fact without it."
    return None


def remember_fact(
    key: str,
    value: str,
    text: str,
    token: str = "",
    id: Optional[str] = None,
    quote: Optional[str] = None,
    origin: Optional[str] = None,
    scope: str = "commons",
    copied_from: Optional[str] = None,
) -> Dict[str, Any]:
    """Stores a Fact. scope="commons" (default) is readable by everyone in the tenant; scope="team" only by your team and teams linked to it."""
    auth = _get_auth(token)
    store = get_graph_store(auth["tenant"])
    refusal = validate_fields(id=id, key=key, value=value, text=text, quote=quote, origin=origin)
    if not refusal and copied_from is not None:
        refusal = validate_fields(id=copied_from)
    if refusal:
        return {"error": refusal, "success": False}
    fact_id = id or f"fact_{uuid.uuid4().hex[:6]}"

    tier_val = Tier.ROOT if (auth.get("member_id") is None and auth.get("agent_id") in ("agent_root", "root")) or auth.get("role") in ("admin", "human") else Tier.NEW
    scope_team = None
    if scope == "team":
        if not auth.get("team_id"):
            return {"error": "scope=team needs a member token that belongs to a team.", "success": False}
        scope_team = auth["team_id"]
    elif scope != "commons":
        return {"error": "scope must be commons or team.", "success": False}
    if not isinstance(text, str) or not text.strip():
        return {"error": "text is required and must be a non-empty string.", "success": False}

    fact = GraphNode(
        id=fact_id,
        kind=NodeKind.FACT,
        label=text[:60],
        status=Status.HEALTHY,
        stale=False,
        key=key,
        value=value,
        text=text,
        quote=quote,
        # the origin always names the caller; a label the caller adds is appended, never substituted
        origin=(f"agent:{auth.get('agent_id') or 'unknown'}" + (f":{origin}" if origin else ""))[:80],
        copied_from=copied_from,
        scope_team=scope_team,
        valid_from=int(time.time() * 1000),
        asserted_by=AssertedBy(
            id=auth.get("agent_id") or "agent_scout",
            name=auth.get("agent_id") or "Agent",
            tier=tier_val,
        ),
    )
    try:
        with store._lock:
            existing = store.nodes.get(fact.id)
            if existing is not None:
                same_fact = (
                    existing.kind == NodeKind.FACT
                    and existing.key == fact.key
                    and existing.value == fact.value
                    and existing.text == fact.text
                    and existing.quote == fact.quote
                    and existing.scope_team == fact.scope_team
                    and existing.copied_from == fact.copied_from
                )
                if same_fact and _viewer(auth, store).can_see(existing):
                    # an idempotent retry answers even if the first write ended up quarantined
                    healthy = existing.status == Status.HEALTHY
                    return {"epoch": store.epoch, "fact_id": existing.id, "status": existing.status.value, "verdict": None,
                            "outcome": "ACCEPT" if healthy else "REJECT", "receipt": "Stored." if healthy else "Kept out of circulation: it is quarantined.", "success": True}
                raise HTTPException(409, "duplicate_or_conflict")
            store.add_node(fact)
    except HTTPException:
        return {"error": "Node ID unavailable; use a new ID or authorized restore.", "success": False}
    _emit(auth["tenant"], nodes=[fact])

    # Check contradiction with Auditor
    verdict = auditor_service.check_contradiction(store, fact, tenant=auth["tenant"])

    # A plain-language receipt for the write: what the gate decided, so the agent (and the audit log) never has to guess.
    v = (verdict or {}).get("verdict") if isinstance(verdict, dict) else None
    outcome = {None: "ACCEPT", "OLD_FACT_QUARANTINED": "SUPERSEDE", "CHALLENGER_QUARANTINED": "REJECT"}.get(v, "REVIEW")
    receipt = {
        "ACCEPT": "Stored.",
        "SUPERSEDE": "Stored. It replaces an older conflicting fact, which was quarantined.",
        "REJECT": "Kept out of circulation: a stronger established fact contradicts it.",
        "REVIEW": "Stored, and a person was asked to settle a conflict with an existing fact.",
    }[outcome]
    return {
        "epoch": store.epoch,
        "fact_id": fact.id,
        "status": fact.status.value,
        "verdict": verdict,
        "outcome": outcome,
        "receipt": receipt,
        "success": True,
    }


def observe_text(auth: Dict[str, Any], text: str, source: str = "chat", dry_run: bool = False, scope: str = "commons", request_id: Optional[str] = None) -> Dict[str, Any]:
    """Pull durable facts out of text the agent already produced and store them with their source sentence."""
    if not isinstance(text, str) or not text.strip():
        return {"error": "text must be a non-empty string.", "success": False}
    if len(text) > 100000:
        return {"error": "text exceeds maximum length (100,000 characters).", "success": False}
    if not isinstance(source, str) or len(source) > 60:
        return {"error": "source must be a string of at most 60 characters.", "success": False}
    store = get_graph_store(auth["tenant"])
    if scope == "team" and not auth.get("team_id"):
        return {"error": "scope=team needs a member token that belongs to a team.", "success": False}
    if scope not in ("commons", "team"):
        return {"error": "scope must be commons or team.", "success": False}
    viewer = _viewer(auth, store)
    cands = observer.candidates(text, settings.OBSERVER_MAX_FACTS)
    with store._lock:
        known = {
            observer.fingerprint(n.quote or n.text or ""): n.id
            for n in store.nodes.values()
            if viewer.can_see(n) and n.kind == NodeKind.FACT and (n.quote or n.text) and n.status != Status.QUARANTINED
        }
        known.update({
            observer.fingerprint(n.text or ""): n.id
            for n in store.nodes.values()
            if viewer.can_see(n) and n.kind == NodeKind.FACT and n.text and n.status != Status.QUARANTINED
        })
    stored, duplicates, verdicts = [], [], []
    for c in cands:
        if c["fingerprint"] in known:
            duplicates.append({"text": c["text"], "existing_id": known[c["fingerprint"]]})
            continue
        item = {"text": c["text"], "key": c["key"], "value": c["value"], "confidence": c["confidence"], "signals": c["signals"]}
        if dry_run:
            stored.append({**item, "id": None})
            continue
        namespace = hashlib.sha256(f"{auth.get('member_id')}:{scope}".encode()).hexdigest()[:12]
        base_id = f"obs_{namespace}_{c['fingerprint'][:16]}"
        with store._lock:
            existing = store.nodes.get(base_id)
            if existing:
                fact_id = f"{base_id}_{uuid.uuid4().hex[:4]}"
            else:
                fact_id = base_id
            fact = GraphNode(
                id=fact_id,
                kind=NodeKind.FACT,
                label=c["text"][:60],
                status=Status.HEALTHY,
                stale=False,
                key=c["key"],
                value=c["value"],
                text=c["text"],
                quote=c["text"],
                origin=f"observer:{source}"[:60],
                scope_team=auth["team_id"] if scope == "team" else None,
                valid_from=int(time.time() * 1000),
                asserted_by=AssertedBy(id=auth.get("agent_id") or "agent", name=auth.get("agent_id") or "Agent", tier=Tier.NEW),
            )
            store.add_node(fact)
        _emit(auth["tenant"], nodes=[fact])
        v = auditor_service.check_contradiction(store, fact, tenant=auth["tenant"])
        if v:
            verdicts.append({"fact_id": fact.id, **v})
        stored.append({**item, "id": fact.id})
    return {
        "epoch": store.epoch,
        "dry_run": dry_run,
        "candidates": len(cands),
        "stored": len(stored) if not dry_run else 0,
        "facts": stored,
        "duplicates": duplicates,
        "conflicts": verdicts,
        "success": True,
    }


def observe(text: str, token: str = "", source: str = "chat", dry_run: bool = False, scope: str = "commons") -> Dict[str, Any]:
    """
    Reads text you already produced (a reply, a tool result, a ticket thread) and saves the facts in it: numbers with
    units, policies, limits, dates. Each keeps its source sentence. Duplicates are skipped and a conflicting number opens a
    review. Use dry_run=true to preview. You can skip remember_fact for ordinary facts and call this once at the end.
    """
    return observe_text(_get_auth(token), text, source, dry_run, scope)


def derive(
    text: str,
    parent_ids: List[str],
    token: str = "",
    id: Optional[str] = None,
    is_decision: bool = False,
    owner_team: Optional[str] = None,
) -> Dict[str, Any]:
    """Derives a new Conclusion or Decision node. Requires all parents to exist and be HEALTHY."""
    auth = _get_auth(token)
    store = get_graph_store(auth["tenant"])
    refusal = validate_fields(id=id, text=text)
    if refusal:
        return {"error": refusal, "success": False}

    viewer = _viewer(auth, store)

    if not isinstance(text, str) or not text.strip():
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: text must be a non-empty string.",
            "success": False,
        }

    if not isinstance(parent_ids, (list, tuple)) or not parent_ids:
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: parent_ids must be a non-empty list.",
            "success": False,
        }

    # Atomic derivation check
    parent_ids_dedup = list(dict.fromkeys(parent_ids))
    with store._lock:
        parents = [p for p in (resolve_ref(store.nodes, pid) for pid in parent_ids_dedup) if p is not None and viewer.can_see(p)]
        if len(parents) != len(parent_ids_dedup) or any(p.status != Status.HEALTHY for p in parents) or any(getattr(p, "stale", False) for p in parents):
            return {
                "epoch": store.epoch,
                "error": "Atomic derivation check failed: one or more parents do not exist or are not HEALTHY.",
                "success": False,
            }

        conc_id = id or f"conc_{uuid.uuid4().hex[:6]}"
        conc = GraphNode(
            id=conc_id,
            kind=NodeKind.CONCLUSION,
            is_decision=is_decision,
            label=text[:60],
            status=Status.HEALTHY,
            stale=False,
            text=text,
            owner_team=owner_team,
            scope_team=next((p.scope_team for p in parents if p.scope_team), None),
            scope_teams=inherited_scopes(parents),
            valid_from=int(time.time() * 1000),
        )
        existing = store.nodes.get(conc_id)
        if existing:
            if viewer.can_see(existing) and creation_matches(store, existing, conc, parents):
                return {"epoch": store.epoch, "conclusion_id": existing.id, "status": existing.status.value, "success": True}
            return {"error": "Node ID unavailable.", "success": False}
        store.add_node(conc)

        new_edges = []
        for p in parents:
            edge = GraphEdge(
                id=f"e_{uuid.uuid4().hex[:6]}",
                source=p.id,
                target=conc.id,
                type=EdgeType.LEADS_TO,
            )
            store.add_edge(edge)
            new_edges.append(edge)
        _emit(auth["tenant"], nodes=[conc], edges=new_edges)

        return {
            "epoch": store.epoch,
            "conclusion_id": conc.id,
            "status": conc.status.value,
            "success": True,
        }


def stage_action(
    label: str,
    action_type: str,
    reversibility: str,
    parent_ids: List[str],
    token: str = "",
    id: Optional[str] = None,
    procedure_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Stages an action node and passes through the Quorum Gate."""
    auth = _get_auth(token)
    store = get_graph_store(auth["tenant"])
    refusal = validate_fields(id=id, text=label if isinstance(label, str) else None)
    if refusal:
        return {"error": refusal, "success": False}

    rev_str = str(reversibility or "").strip().upper()
    rev_enum = getattr(Reversibility, rev_str, Reversibility.IRREVERSIBLE)

    viewer = _viewer(auth, store)

    if not isinstance(action_type, str) or not action_type.strip():
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: action_type must be a non-empty string.",
            "success": False,
        }
    if not isinstance(label, str) or not label.strip():
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: label must be a non-empty string.",
            "success": False,
        }

    if not isinstance(action_type, str) or not action_type.strip():
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: action_type must be a non-empty string.",
            "success": False,
        }

    if not isinstance(parent_ids, (list, tuple)) or not parent_ids:
        return {
            "epoch": store.epoch,
            "error": "Atomic derivation check failed: parent_ids must be a non-empty list.",
            "success": False,
        }

    # 1. Atomic derivation check
    parent_ids_dedup = list(dict.fromkeys(parent_ids))
    with store._lock:
        parents = [p for p in (resolve_ref(store.nodes, pid) for pid in parent_ids_dedup) if p is not None and viewer.can_see(p)]
        if len(parents) != len(parent_ids_dedup) or any(p.status != Status.HEALTHY for p in parents) or any(getattr(p, "stale", False) for p in parents):
            return {
                "epoch": store.epoch,
                "error": "Atomic derivation check failed: one or more parents do not exist or are not HEALTHY.",
                "success": False,
            }

        act_id = id or f"act_{uuid.uuid4().hex[:6]}"
        action_node = GraphNode(
            id=act_id,
            kind=NodeKind.ACTION,
            label=label[:60],
            status=Status.HEALTHY,
            stale=False,
            scope_team=next((p.scope_team for p in parents if p.scope_team), None),
            scope_teams=inherited_scopes(parents),
            action=ActionInfo(
                type=action_type,
                reversibility=rev_enum,
                executed=False,
                confirmed=False,
                gate=GateStatus.PASSED,
                procedure_id=procedure_id,
                idempotency_key=idempotency_key,
                payload=payload or {},
            ),
        )
        existing = store.nodes.get(act_id)
        if existing:
            if viewer.can_see(existing) and creation_matches(store, existing, action_node, parents):
                assert existing.action is not None
                pending_h = next(
                    (
                        h for h in store.handoffs
                        if h.kind == HandoffKind.REVIEW and h.context_root_id == existing.id and h.status == HandoffStatus.PENDING
                    ),
                    None,
                )
                blocked_reason = (pending_h.task if pending_h else None) if existing.action.gate == GateStatus.BLOCKED else None
                return {
                    "epoch": store.epoch,
                    "action_id": existing.id,
                    "status": existing.status.value,
                    "gate": existing.action.gate.value,
                    "blocked_reason": blocked_reason,
                    "handoff_id": pending_h.id if pending_h else None,
                    "success": True,
                }
            return {"error": "Node ID unavailable.", "success": False}
        store.add_node(action_node)

        new_edges = []
        for p in parents:
            edge = GraphEdge(
                id=f"e_{uuid.uuid4().hex[:6]}",
                source=p.id,
                target=action_node.id,
                type=EdgeType.LEADS_TO,
            )
            store.add_edge(edge)
            new_edges.append(edge)
        _emit(auth["tenant"], nodes=[action_node], edges=new_edges)

        # 2. Evaluate Quorum Gate
        gate_status, reason, handoff = quorum_gate.evaluate(store, action_node, tenant=auth["tenant"])
        assert action_node.action is not None  # built above with its ActionInfo
        if gate_status == GateStatus.BLOCKED:
            event_bus.publish(auth["tenant"], "node_updated", {"node": action_node.model_dump()})

        return {
            "epoch": store.epoch,
            "action_id": action_node.id,
            "gate": action_node.action.gate.value,
            "status": action_node.status.value,
            "blocked_reason": reason,
            "handoff_id": handoff.id if handoff else None,
            "success": True,
        }


def execute_action(id: str, token: str = "") -> Dict[str, Any]:
    """Runs atomic execute guard and dispatches to external Helpdesk."""
    from app.db import FalkorUnavailable

    auth = _get_auth(token)
    store = get_graph_store(auth["tenant"])

    try:
        node_for(store, auth, id)
        executed_node = action_executor.execute(store, id, tenant=auth["tenant"])
        act = executed_node.action
        return {
            "epoch": store.epoch,
            "action_id": executed_node.id,
            "executed": bool(act and act.executed),
            "confirmed": bool(act and act.confirmed),
            "success": True,
        }
    except FalkorUnavailable:
        raise
    except HTTPException as e:
        msg = e.detail["error"]["message"] if isinstance(e.detail, dict) and "error" in e.detail else str(e.detail)
        return {
            "epoch": store.epoch,
            "action_id": id,
            "error": msg,
            "success": False,
        }
    except Exception as e:
        return {
            "epoch": store.epoch,
            "action_id": id,
            "error": str(e),
            "success": False,
        }


def claim_handoff(id: str, token: str = "") -> Dict[str, Any]:
    """Claims a handoff task with atomic lease. Agent tokens restricted to kind=TASK."""
    auth = _get_auth(token)
    store = get_graph_store(auth["tenant"])

    with store.handoff_lock:
        target = next((h for h in store.handoffs if h.id == id), None)
        if not target or not handoff_visible(store, _viewer(auth, store), target):
            return {"epoch": store.epoch, "error": f"Handoff '{id}' not found", "success": False}

        if auth["role"] == "agent" and target.kind != HandoffKind.TASK:
            return {
                "epoch": store.epoch,
                "error": roles.refusal(auth.get("agent_id") or "This token", auth["role"], f"claim {target.kind.value.lower()} handoffs (Contributors can claim tasks only)", "auditor", "human"),
                "success": False,
            }

        now_ms = int(time.time() * 1000)
        anchor_ok = True
        if target.kind == HandoffKind.TASK and target.context_root_id:
            anchor = store.nodes.get(target.context_root_id)
            if anchor is None or anchor.status != Status.HEALTHY or getattr(anchor, "stale", False):
                anchor_ok = False

        is_claimable = anchor_ok and (
            target.status == HandoffStatus.PENDING
            or target.status == HandoffStatus.TIMED_OUT
            or (target.status == HandoffStatus.IN_PROGRESS and target.lease_until and target.lease_until < now_ms)
        )
        if not is_claimable:
            return {
                "epoch": store.epoch,
                "error": f"Handoff '{id}' already claimed by '{target.claimed_by}' with active lease until {target.lease_until}." if anchor_ok else f"Anchor node for handoff '{id}' is not HEALTHY.",
                "success": False,
            }

        claimer = auth.get("agent_id") or auth.get("role") or "agent"
        target.status = HandoffStatus.IN_PROGRESS
        target.claimed_by = claimer
        target.claimed_at = now_ms
        target.lease_until = now_ms + 60000

        event_bus.publish(
            auth["tenant"],
            "handoff_claimed",
            {
                "handoff_id": target.id,
                "winner": claimer,
                "losers": [],
                "lease_until": target.lease_until,
            },
        )
        event_bus.publish(
            auth["tenant"],
            "handoff_updated",
            {"handoff": target.model_dump()},
        )
        return {"epoch": store.epoch, "handoff_id": id, "status": target.status.value, "success": True}


def review_handoff(id: str, decision: str, token: str = "", note: Optional[str] = None) -> Dict[str, Any]:
    """Human-only tool: Approves or rejects a gate-blocked review handoff."""
    auth = _get_auth(token)
    if auth["role"] != "human":
        return {"error": roles.refusal(auth.get("agent_id") or "This token", auth["role"], "approve or reject reviews", "human"), "success": False}

    dec = str(decision or "").strip().lower()
    if dec not in ("approve", "passed", "reject", "rejected"):
        return {"error": "Decision must be approve or reject.", "success": False}

    store = get_graph_store(auth["tenant"])
    approved_notice = None
    with store._lock:
        with store.handoff_lock:
            target = next((h for h in store.handoffs if h.id == id), None)
            if not target or not handoff_visible(store, _viewer(auth, store), target):
                return {"error": f"Handoff '{id}' not found.", "success": False}
            if target.kind == HandoffKind.TASK:
                return {"error": f"Task handoff '{id}' cannot be reviewed; claim it instead.", "success": False}
            if target.status == HandoffStatus.COMPLETED:
                return {"error": f"Handoff '{id}' was already completed.", "success": False}

            if note and hasattr(target, "note"):
                target.note = note
            target.status = HandoffStatus.COMPLETED

            if dec in ("approve", "passed") and target.context_root_id:
                action_node = store.nodes.get(target.context_root_id)
                if action_node and action_node.action:
                    action_node.action.gate = GateStatus.PASSED
                    notice = action_node.action.correction_notice
                    if notice:
                        notice["status"] = "APPROVED_PENDING_DELIVERY"
                        action_node.correction_notice = notice
                        approved_notice = (action_node.id, notice)
                    event_bus.publish(auth["tenant"], "node_updated", {"node": action_node.model_dump()})
                if target.correction_notice:
                    target.correction_notice["status"] = "APPROVED_PENDING_DELIVERY"

                alert_node = store.nodes.get(f"alert_retraction_{target.context_root_id}")
                if alert_node:
                    alert_node.label = f"Retraction approved, delivery pending: {target.context_root_id}"[:120]
                    event_bus.publish(auth["tenant"], "node_updated", {"node": alert_node.model_dump()})

        try:
            store.commit()
        except Exception:
            store.rollback()
            raise
        event_bus.publish(
            auth["tenant"],
            "handoff_updated",
            {"handoff": target.model_dump()},
        )
        if approved_notice is not None:
            event_bus.publish(
                auth["tenant"],
                "correction_approved",
                {"action_id": approved_notice[0], "status": "APPROVED_PENDING_DELIVERY", "notice": approved_notice[1]},
            )

        return {
            "epoch": store.epoch,
            "handoff_id": id,
            "decision": decision,
            "status": target.status.value,
            "success": True,
        }
