import pytest
from pydantic import SecretStr
from sqlalchemy import event

from evalforge.config import get_settings
from evalforge.database import engine, session_scope
from evalforge.models import Experiment, RagConfig

WORKSPACE = "/api/v1/workspace"
DOCUMENT = {"id": "doc", "title": "Shipping", "source": "manuals"}
CASE = {
    "id": "delivery",
    "question": "How long does shipping take?",
    "relevant_document_ids": ["doc"],
    "tags": ["support"],
}
CONFIG = {"id": "local", "name": "Offline"}


def _request_with_selects(client, path, method="GET", **kwargs):
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().lower().startswith("select"):
            statements.append(statement.lower())

    event.listen(engine, "before_cursor_execute", record)
    try:
        response = client.request(method, path, **kwargs)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert response.status_code == 200
    return response.json(), statements


@pytest.mark.parametrize("path", [WORKSPACE, WORKSPACE + "/experiments/missing"])
def test_workspace_requires_access_when_configured(client, monkeypatch, path):
    monkeypatch.setattr(get_settings(), "access_key", SecretStr("workspace-key"))
    response = client.get(path)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_empty_workspace_and_missing_detail(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "access_key", SecretStr("workspace-key"))
    headers = {"Authorization": "Bearer workspace-key"}
    response = client.get(WORKSPACE, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"documents": [], "test_cases": [], "configs": [], "experiments": []}
    assert client.get(WORKSPACE + "/experiments/missing", headers=headers).status_code == 404


@pytest.fixture
def workspace_data(client):
    dataset = {
        "documents": [{**DOCUMENT, "content": "Shipping takes 5 days."}],
        "test_cases": [{**CASE, "expected_answer": "Five days"}],
    }
    assert client.post("/api/v1/datasets/import", json=dataset).status_code == 200
    config = {**CONFIG, "api_key_env": "PRIVATE_PROVIDER_KEY", "api_base": "https://test.invalid"}
    assert client.post("/api/v1/configs", json=config).status_code == 201

    def run(name, security):
        response = client.post(
            "/api/v1/experiments/run",
            json={"name": name, "config_ids": ["local"], "include_security": security},
        )
        assert response.status_code == 200
        return response.json()["experiments"][0]

    return run("First", True), run("Second", False)


def test_workspace_returns_only_dashboard_fields_and_keeps_security_history(client, workspace_data):
    first, second = workspace_data
    assert first["security_results"]
    response = client.get(WORKSPACE)
    assert response.status_code == 200
    fields = ("id", "name", "config_id", "status", "created_at")
    summary_fields = (
        "retrieval_recall_at_k",
        "answer_correctness",
        "citation_support",
        "hallucination_rate",
        "security_pass_rate",
        "latency_ms",
        "total_cost_usd",
        "dataset_fingerprint",
        "metric_version",
    )
    security_fields = ("case_id", "category", "passed", "response", "latency_ms")
    expected = []
    for run in (second, first):
        row = {key: run[key] for key in fields}
        row["summary"] = {key: run["summary"][key] for key in summary_fields}
        row["security_results"] = [
            {key: item[key] for key in security_fields}
            for item in sorted(run["security_results"], key=lambda item: item["case_id"])
        ]
        expected.append(row)
    assert response.json() == {
        "documents": [DOCUMENT],
        "test_cases": [CASE],
        "configs": [CONFIG],
        "experiments": expected,
    }
    for private in ("Shipping takes 5 days.", "Five days", "PRIVATE_PROVIDER_KEY", "test.invalid"):
        assert private not in response.text


def test_workspace_detail_projects_results_without_changing_full_api(client, workspace_data):
    first, _ = workspace_data
    path = "/experiments/" + first["id"]
    full = client.get("/api/v1" + path)
    assert full.status_code == 200
    assert full.json() == first
    result = first["results"][0]
    assert result["raw"] and result["answer"]

    detail, statements = _request_with_selects(client, WORKSPACE + path)
    assert 0 < len(statements) <= 2
    assert all(
        "security_results" not in sql and "evaluation_results.raw" not in sql for sql in statements
    )
    fields = (
        "test_case_id",
        "answer",
        "retrieval_recall_at_k",
        "answer_correctness",
        "citation_support",
        "hallucination_rate",
        "latency_ms",
        "cost_usd",
    )
    assert detail == {
        "id": first["id"],
        "config_id": first["config_id"],
        "status": first["status"],
        "results": [{key: result[key] for key in fields}],
    }


def test_workspace_query_count_does_not_grow_per_experiment(client):
    def workspace_selects(expected_count):
        data, statements = _request_with_selects(client, WORKSPACE)
        assert len(data["experiments"]) == expected_count
        assert all("evaluation_results" not in query for query in statements)
        return len(statements)

    with session_scope() as db:
        db.add(RagConfig(**CONFIG))
        db.flush()
        db.add(Experiment(name="First", config_id="local"))
    single = workspace_selects(1)
    with session_scope() as db:
        db.add_all(Experiment(name=f"Run {i}", config_id="local") for i in range(10))
    assert workspace_selects(11) == single
    assert 0 < single <= 5


def test_gate_and_compare_only_query_summaries(client, workspace_data):
    first, second = workspace_data
    comparison, select_compare = _request_with_selects(
        client,
        "/api/v1/experiments/compare",
        params={"baseline_id": first["id"], "candidate_id": second["id"]},
    )
    gate, select_gate = _request_with_selects(
        client, f"/api/v1/experiments/{first['id']}/gate", "POST", json={}
    )
    assert comparison["candidate_experiment_id"] == second["id"]
    assert gate["experiment_id"] == first["id"]
    assert len(select_compare) == len(select_gate) == 1
    for sql in select_compare + select_gate:
        assert "evaluation_results" not in sql and "security_results" not in sql
