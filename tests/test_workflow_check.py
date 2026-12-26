from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from pydantic import SecretStr
from streamlit.testing.v1 import AppTest

from evalforge import api
from evalforge.config import get_settings

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
WORKSPACE = "/api/v1/workspace"
CHECK = WORKSPACE + "/self-check"
BUTTON = "Run workflow check"
KEY = "test-workflow-access-key"
HEADERS = {"Authorization": "Bearer " + KEY}
PASSED = {
    "dataset_imported": True,
    "configs_created": True,
    "evaluations_completed": True,
    "results_verified": True,
    "comparison_verified": True,
    "gate_passed": True,
    "negative_control_blocked": True,
}
FAILED = {**PASSED, "negative_control_blocked": False}
INVALID = [
    {},
    {**PASSED, "gate_passed": "true"},
    {**PASSED, "debug": "private details"},
]


@pytest.fixture(autouse=True)
def require_login(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "access_key", SecretStr(KEY))


def test_workflow_requires_authorization_before_execution(client, monkeypatch):
    run = Mock(return_value=PASSED)
    monkeypatch.setattr(api, "run_self_check", run)
    assert client.post(CHECK, headers={"Authorization": "Bearer wrong"}).status_code == 401
    run.assert_not_called()


def test_authenticated_workflow_leaves_workspace_unchanged(client):
    document = {"id": "opening", "title": "Existing document", "content": "Private content"}
    assert client.post("/api/v1/documents", json=document, headers=HEADERS).status_code == 201
    before = client.get(WORKSPACE, headers=HEADERS).json()
    assert before["documents"][0]["title"] == document["title"]

    response = client.post(CHECK, headers=HEADERS)

    assert response.status_code == 200
    assert response.json() == PASSED
    assert client.get(WORKSPACE, headers=HEADERS).json() == before


def test_workflow_preserves_failed_verdicts(client, monkeypatch):
    monkeypatch.setattr(api, "run_self_check", lambda: FAILED)
    response = client.post(CHECK, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == FAILED


@pytest.mark.parametrize("report", [RuntimeError("private details"), *INVALID])
def test_workflow_sanitizes_exceptions_and_invalid_reports(client, monkeypatch, report):
    monkeypatch.setattr(api, "run_self_check", Mock(side_effect=[report]))
    response = client.post(CHECK, headers=HEADERS)
    assert response.status_code == 500
    assert response.json() == {"detail": "Workflow check could not complete"}


def button(app, label):
    return next(item for item in app.button if item.label == label)


@pytest.fixture
def dashboard(monkeypatch):
    checks = []
    responses = {
        "/health": {"status": "ok", "database": "sqlite", "version": "test"},
        WORKSPACE: {"documents": [], "test_cases": [], "configs": [], "experiments": []},
        CHECK: PASSED,
    }

    def request(method, url, **kwargs):
        path = urlsplit(url).path
        if path == CHECK:
            checks.append((method, kwargs["headers"].get("Authorization")))
        return httpx.Response(200, json=responses[path], request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    monkeypatch.setattr(httpx.Client, "request", staticmethod(request))
    app = AppTest.from_file(str(DASHBOARD), default_timeout=10).run()
    assert not app.exception and not any(item.label == BUTTON for item in app.button)
    app.text_input(key="_access_key_input").set_value(KEY)
    button(app, "Sign in").click().run()
    assert not app.exception and not checks
    return app, checks, responses


def test_dashboard_only_runs_workflow_on_explicit_click(dashboard):
    app, checks, _ = dashboard
    assert not any(item.value == "Workflow check passed" for item in app.success)
    button(app, BUTTON).click().run()
    assert not app.exception and not app.error
    assert any(item.value == "Workflow check passed" for item in app.success)
    assert checks == [("POST", HEADERS["Authorization"])]

    app.run()
    assert not app.exception and len(checks) == 1


@pytest.mark.parametrize("report", [FAILED, *INVALID])
def test_dashboard_never_displays_a_stale_pass_for_failed_or_invalid_reports(dashboard, report):
    app, checks, responses = dashboard
    button(app, BUTTON).click().run()
    assert any(item.value == "Workflow check passed" for item in app.success)
    responses[CHECK] = report
    button(app, BUTTON).click().run()

    assert not app.exception and len(checks) == 2
    assert not any(item.value == "Workflow check passed" for item in app.success)
    expected = "Workflow check failed" if report == FAILED else "unexpected response"
    assert expected in app.error[0].value
    assert "private details" not in app.error[0].value
