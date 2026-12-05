import uuid
from fastapi.testclient import TestClient

from app import observability
from app.graph.queries import get_graph_store
from app.main import app
from app.services import mcp_write, workspace


client = TestClient(app)


def test_request_id_on_error_envelopes():
    res = client.get("/api/graph", headers={"X-Request-Id": "req-test-123"})
    assert res.status_code == 401
    assert res.headers.get("X-Request-Id") == "req-test-123"
    body = res.json()
    assert body["error"]["code"] == "UNAUTHENTICATED"
    assert body["error"]["details"]["request_id"] == "req-test-123"


def test_brain_ask_rejects_blank_question():
    tenant = f"errt_{uuid.uuid4().hex[:8]}"
    res = client.post(
        "/api/brain/ask",
        headers={"Authorization": f"Bearer token_{tenant}_human"},
        json={"question": "   "},
    )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "VALIDATION"


def test_observe_text_rejects_blank_text():
    tenant = f"obs_{uuid.uuid4().hex[:8]}"
    out = mcp_write.observe("", f"token_{tenant}_agent")
    assert out["success"] is False
    assert "non-empty" in out["error"]


def test_workspace_seats_rejects_non_integer():
    store = get_graph_store(f"ws_{uuid.uuid4().hex[:8]}")
    try:
        workspace.add_team(store, "Ops", "not-a-number")  # type: ignore[arg-type]
        raise AssertionError("Expected WorkspaceError")
    except workspace.WorkspaceError as exc:
        assert exc.code == "VALIDATION"


def test_health_surfaces_observability_issues():
    observability.report_issue("test_issue", "Simulated background warning")
    try:
        res = client.get("/api/health")
        assert res.status_code == 200
        assert any("Simulated background warning" in w for w in res.json()["warnings"])
    finally:
        observability.clear_issue("test_issue")
