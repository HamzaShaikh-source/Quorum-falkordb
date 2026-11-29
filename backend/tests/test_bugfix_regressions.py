import time
import pytest
from fastapi.testclient import TestClient

from app.auth import resolve_token
from app.graph.queries import GraphStore, get_graph_store
from app.main import app
from app.models.common import (
    EdgeType,
    GateStatus,
    HandoffKind,
    HandoffStatus,
    NodeKind,
    Reversibility,
    Status,
    Tier,
)
from app.models.graph import ActionInfo, AssertedBy, GraphEdge, GraphNode
from app.models.handoffs import Handoff
from app.services import auditor as auditor_mod
from app.services import mcp_coord, mcp_read, mcp_write, workspace as ws
from app.services.gate import QuorumGateService
from app.services.saga import OutboxSagaWorker, helpdesk_service


@pytest.fixture
def clean_tenant():
    tenant = "tbugfix"
    store = get_graph_store(tenant)
    with store._lock:
        store.nodes.clear()
        store.edges.clear()
        store.handoffs.clear()
        store.calls.clear()
        store.agent_state.clear()
        store.work.clear()
        store.epoch = 1
        store.workspace = ws.default_workspace(tenant)
    yield tenant


def _hdr(token: str):
    return {"Authorization": f"Bearer {token}"}


def test_restore_graph_rbac_and_peers_rbac(clean_tenant):
    client = TestClient(app)
    store = get_graph_store(clean_tenant)
    store.add_node(GraphNode(id="f_q", kind=NodeKind.FACT, label="Quarantined fact", status=Status.QUARANTINED))

    # Agent cannot restore graph
    r_agent = client.post("/api/graph/restore", json={"root_id": "f_q"}, headers=_hdr(f"token_{clean_tenant}_agent"))
    assert r_agent.status_code == 403

    # Auditor can restore graph
    r_aud = client.post("/api/graph/restore", json={"root_id": "f_q"}, headers=_hdr(f"token_{clean_tenant}_auditor"))
    assert r_aud.status_code == 200
    assert "f_q" in r_aud.json()["restored_nodes"]

    # Agent cannot list peers/outbox
    r_peers_agent = client.get("/api/peers", headers=_hdr(f"token_{clean_tenant}_agent"))
    assert r_peers_agent.status_code == 403
    r_peers_human = client.get("/api/peers", headers=_hdr(f"token_{clean_tenant}_human"))
    assert r_peers_human.status_code == 200


def test_tenant_regex_rejects_trailing_newline():
    assert resolve_token("token_acme\n_human") is None
    assert resolve_token("token_acme\n") is None


def test_cors_headers_on_401():
    client = TestClient(app)
    r = client.get("/api/graph", headers={"Origin": "http://localhost:5173", "Authorization": "Bearer invalid_tok"})
    assert r.status_code == 401
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_falkordb_proof_excludes_invisible_root(clean_tenant):
    client = TestClient(app)
    store = get_graph_store(clean_tenant)
    with store._lock:
        t1 = ws.add_team(store, "Alpha", 5)
        m1, tok1 = ws.add_member(store, "Alice", "auditor", t1["id"], "custom", "laptop")
        t2 = ws.add_team(store, "Beta", 5)
        store.add_node(GraphNode(id="secret_f", kind=NodeKind.FACT, label="Secret", status=Status.HEALTHY, scope_team=t2["id"]))
        store.add_node(GraphNode(id="secret_c", kind=NodeKind.CONCLUSION, label="Secret C", status=Status.HEALTHY, scope_team=t2["id"]))
        store.add_edge(GraphEdge(id="e_sec", source="secret_f", target="secret_c", type=EdgeType.LEADS_TO))

    r = client.get("/api/falkordb/proof?root=secret_f", headers=_hdr(tok1))
    assert r.status_code == 200
    assert r.json()["comparison"] is None


def test_delta_does_not_leak_status_after_visibility_loss(clean_tenant):
    store = get_graph_store(clean_tenant)
    with store._lock:
        t1 = ws.add_team(store, "Alpha", 5)
        t2 = ws.add_team(store, "Beta", 5)
        m, tok = ws.add_member(store, "Bob", "agent", t1["id"], "custom", "laptop")
        n = GraphNode(id="f_priv", kind=NodeKind.FACT, label="Alpha secret", text="Alpha secret", status=Status.HEALTHY, scope_team=t1["id"])
        store.add_node(n)
        store.agent_state[m["id"]] = {"ids": ["f_priv"], "query": "secret", "epoch": 1}
        # Move member to Beta and quarantine Alpha's node
        ws.update_member(store, m["id"], team_id=t2["id"])
        n.status = Status.QUARANTINED

    res = mcp_read.delta(token=tok)
    assert "no longer valid (removed)" in res["text"]
    assert "quarantined" not in res["text"].lower()


def test_recall_as_of_extreme_timestamps(clean_tenant):
    res = mcp_coord.recall_as_of("refund", token=f"token_{clean_tenant}_agent", as_of=-9999999999999)
    assert res["success"] is True


def test_remember_retry_quarantined_and_observe_blocks_quarantined(clean_tenant):
    store = get_graph_store(clean_tenant)
    tok = f"token_{clean_tenant}_agent"
    store.add_node(GraphNode(
        id="root_pol",
        kind=NodeKind.FACT,
        label="Policy",
        text="Refund cap is 50",
        key="refund_cap",
        value="50",
        status=Status.HEALTHY,
        asserted_by=AssertedBy(id="root", name="Root", tier=Tier.ROOT),
    ))
    r1 = mcp_write.remember_fact(key="refund_cap", value="500", text="Refund cap is 500 dollars", id="chal_1", token=tok)
    assert r1["outcome"] == "REJECT"
    r2 = mcp_write.remember_fact(key="refund_cap", value="500", text="Refund cap is 500 dollars", id="chal_1", token=tok)
    assert r2["success"] is True
    assert r2["outcome"] == "REJECT"


def test_stage_action_retry_returns_handoff_id(clean_tenant):
    tok = f"token_{clean_tenant}_agent"
    mcp_write.remember_fact(key="k1", value="v1", text="Unverified claim", id="f_unv", token=tok)
    r1 = mcp_write.stage_action(parent_ids=["f_unv"], action_type="send_email", label="Send email", id="act_blk", reversibility="IRREVERSIBLE", token=tok)
    assert r1["gate"] == "BLOCKED"
    assert r1["handoff_id"]
    r2 = mcp_write.stage_action(parent_ids=["f_unv"], action_type="send_email", label="Send email", id="act_blk", reversibility="IRREVERSIBLE", token=tok)
    assert r2["gate"] == "BLOCKED"
    assert r2["handoff_id"] == r1["handoff_id"]
    assert r2["blocked_reason"]


def test_review_handoff_rejects_task_and_completed(clean_tenant):
    client = TestClient(app)
    store = get_graph_store(clean_tenant)
    store.add_handoff(Handoff(id="h_t", kind=HandoffKind.TASK, task="Do work", status=HandoffStatus.PENDING))
    store.add_handoff(Handoff(id="h_r", kind=HandoffKind.REVIEW, task="Review", status=HandoffStatus.PENDING))

    hdr = _hdr(f"token_{clean_tenant}_human")
    assert client.post("/api/handoffs/h_t/review", json={"decision": "approve"}, headers=hdr).status_code == 409
    assert client.post("/api/handoffs/h_r/review", json={"decision": "approve"}, headers=hdr).status_code == 200
    assert client.post("/api/handoffs/h_r/review", json={"decision": "approve"}, headers=hdr).status_code == 409


def test_gate_lineage_missing_copied_from_and_from_source(clean_tenant):
    store = GraphStore(clean_tenant)
    gate = QuorumGateService()
    f1 = GraphNode(
        id="f1", kind=NodeKind.FACT, label="F1", key="k", value="v", origin="src1",
        copied_from="external_doc_1", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a1", name="A1", tier=Tier.ESTABLISHED),
    )
    f2 = GraphNode(
        id="f2", kind=NodeKind.FACT, label="F2", key="k", value="v", origin="src2",
        copied_from="external_doc_1", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a2", name="A2", tier=Tier.ESTABLISHED),
    )
    assert gate.independent(f1, f2, store) is False

    src = GraphNode(id="src_q", kind=NodeKind.SOURCE, label="Q src", status=Status.QUARANTINED)
    f_root = GraphNode(
        id="f_r", kind=NodeKind.FACT, label="Root", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="root", name="Root", tier=Tier.ROOT),
    )
    act = GraphNode(
        id="act_s", kind=NodeKind.ACTION, label="Act", status=Status.HEALTHY,
        action=ActionInfo(type="email", reversibility=Reversibility.IRREVERSIBLE, gate=GateStatus.PASSED),
    )
    store.add_node(src)
    store.add_node(f_root)
    store.add_node(act)
    store.add_edge(GraphEdge(id="e1", source="src_q", target="f_r", type=EdgeType.FROM_SOURCE))
    store.add_edge(GraphEdge(id="e2", source="f_r", target="act_s", type=EdgeType.LEADS_TO))

    status_out, reason, _ = gate.evaluate(store, act, tenant=clean_tenant)
    assert status_out == GateStatus.BLOCKED
    assert "src_q" in (reason or "")


def test_auditor_prioritizes_root_conflict_and_normalizes_value(clean_tenant):
    store = GraphStore(clean_tenant)
    f_new = GraphNode(
        id="f_new", kind=NodeKind.FACT, label="New", key="tier", value="Gold", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a_new", name="New", tier=Tier.NEW),
    )
    f_root = GraphNode(
        id="f_root", kind=NodeKind.FACT, label="Root", key="tier", value="Platinum", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a_root", name="Root", tier=Tier.ROOT),
    )
    challenger = GraphNode(
        id="f_chal", kind=NodeKind.FACT, label="Chal", key="tier", value="Silver", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a_c", name="Chal", tier=Tier.NEW),
    )
    store.add_node(f_new)
    store.add_node(f_root)
    store.add_node(challenger)
    verdict = auditor_mod.auditor_service.check_contradiction(store, challenger, tenant=clean_tenant)
    assert verdict is not None
    assert verdict["verdict"] == "CHALLENGER_QUARANTINED"

    # Normalized whitespace/case should NOT trigger contradiction
    base_norm = GraphNode(
        id="f_base_norm", kind=NodeKind.FACT, label="Base", key="tier_norm", value="Platinum", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a_bn", name="Base", tier=Tier.NEW),
    )
    same = GraphNode(
        id="f_same", kind=NodeKind.FACT, label="Same", key="tier_norm", value="  platinum  ", status=Status.HEALTHY,
        asserted_by=AssertedBy(id="a_s", name="Same", tier=Tier.NEW),
    )
    store.add_node(base_norm)
    store.add_node(same)
    assert auditor_mod.auditor_service.check_contradiction(store, same, tenant=clean_tenant) is None


def test_saga_reconcile_handles_409_tombstone_once(clean_tenant, monkeypatch):
    store = GraphStore(clean_tenant)
    act = GraphNode(
        id="act_tomb",
        kind=NodeKind.ACTION,
        label="Tomb",
        status=Status.HEALTHY,
        action=ActionInfo(
            type="refund",
            reversibility=Reversibility.COMPENSABLE,
            executed=True,
            confirmed=False,
            gate=GateStatus.PASSED,
            external_key="ext_tomb_1",
            execution_attempts=1,
            execution_lease_until=int(time.time() * 1000) - 100,
        ),
    )
    store.add_node(act)
    calls = 0

    def _fake_exec(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {"status": 409, "message": "tombstoned"}

    monkeypatch.setattr(helpdesk_service, "execute_action", _fake_exec)
    worker = OutboxSagaWorker(max_attempts=3)
    worker.reconcile_executions(store, clean_tenant)
    worker.reconcile_executions(store, clean_tenant)
    assert calls == 1
    assert act.action is not None
    assert act.action.delivery_error == "TOMBSTONED"
