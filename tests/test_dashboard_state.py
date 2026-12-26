from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
WORKSPACE = "/api/v1/workspace"
WORKSPACE_READS = ["/health", WORKSPACE]
DETAIL = WORKSPACE + "/experiments/"


def widget(elements, label):
    return next(element for element in elements if element.label == label)


@pytest.fixture
def dashboard(monkeypatch):
    experiments = []
    created_at = "2026-01-01T00:00:00Z"
    for identifier in ("first-run", "second-run"):
        experiments.append(
            {
                "id": identifier,
                "name": "Repeated experiment name",
                "config_id": "config",
                "status": "completed",
                "summary": {"security_pass_rate": 1.0},
                "created_at": created_at,
                "completed_at": created_at,
                "error": "",
                "results": [
                    {
                        "id": "result-" + identifier,
                        "test_case_id": "test-case",
                        "answer": "Answer from " + identifier,
                        "citations": [],
                        "retrieved_document_ids": [],
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "raw": {},
                        "retrieval_recall_at_k": 1.0,
                        "answer_correctness": 1.0,
                        "citation_support": 1.0,
                        "hallucination_rate": 0.0,
                        "latency_ms": 1.0,
                        "cost_usd": 0.0,
                    }
                ],
                "security_results": [],
            }
        )
    responses = {
        "/health": {"status": "ok", "database": "sqlite", "version": "test"},
        "/api/v1/experiments": experiments,
        "/api/v1/configs": [{"id": "config", "name": "Local", "created_at": created_at}],
        "/api/v1/documents": [],
        "/api/v1/test-cases": [{
            "id": "test-case", "question": "Question", "expected_answer": "Answer",
            "relevant_document_ids": [], "tags": [], "created_at": created_at,
        }],
    }
    calls = []
    failures = set()

    def request(method, url, **kwargs):
        path = urlsplit(url).path
        calls.append((method, path, kwargs))
        if path in failures:
            return httpx.Response(
                503, json={"detail": "internal failure details"}, request=httpx.Request(method, url)
            )
        if isinstance(responses.get(path), httpx.RequestError):
            raise responses[path]
        if path == WORKSPACE:
            result = {
                "experiments": [
                    {key: value for key, value in run.items() if key != "results"}
                    for run in responses["/api/v1/experiments"]
                ],
                "documents": responses["/api/v1/documents"],
                "configs": responses["/api/v1/configs"],
                "test_cases": responses["/api/v1/test-cases"],
            }
            result = responses.get(WORKSPACE, result)
        elif path.startswith(DETAIL):
            run_id = path[len(DETAIL):]
            result = next(item for item in responses["/api/v1/experiments"] if item["id"] == run_id)
            result = {**result, **responses.get("detail_override", {})}
        elif path.endswith("/compare"):
            result = {
                "baseline_experiment_id": kwargs["params"]["baseline_id"],
                "candidate_experiment_id": kwargs["params"]["candidate_id"],
                "improvements": 1,
                "regressions": 0,
                "dataset_fingerprint_match": True,
                "metric_version_match": True,
                "comparable": True,
                "incompatibilities": [],
                "metrics": {},
            }
            result.update(responses.get("comparison_override", {}))
        elif path.endswith("/gate"):
            result = {"experiment_id": path.split("/")[-2], "passed": True, "checks": []}
        else:
            result = responses[path]
        return httpx.Response(200, json=result, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", request)
    monkeypatch.setattr(httpx.Client, "request", staticmethod(request))
    app = AppTest.from_file(str(DASHBOARD), default_timeout=10).run()
    assert not app.exception
    return app, calls, failures, responses


def test_missing_health_status_stops_before_any_private_request(dashboard):
    app, calls, _, responses = dashboard
    del responses["/health"]["status"]
    calls.clear()
    app.run()
    assert not app.exception and not app.tabs
    assert "unexpected response" in app.error[0].value
    assert [path for _, path, _ in calls] == ["/health"]


def test_overview_uses_one_completed_run_per_config_and_keeps_history(dashboard, monkeypatch):
    import plotly.express as px

    app, _, _, responses = dashboard
    runs = responses["/api/v1/experiments"]
    runs[0]["summary"]["answer_correctness"] = 0.75
    runs[1]["summary"]["answer_correctness"] = 0.25
    runs.append(dict(runs[1], id="other", config_id="other-config"))
    runs.insert(0, dict(runs[0], id="failed", status="failed", summary={}))
    charts = []
    bar = px.bar

    def capture(data, **kwargs):
        charts.append(data)
        return bar(data, **kwargs)

    monkeypatch.setattr(px, "bar", capture)
    app.run()
    assert not app.exception
    assert widget(app.metric, "Correctness").value == "75.0%"
    assert widget(app.selectbox, "Inspect test-level results").value == "first-run"
    assert any("first-ru" in element.value for element in app.caption)
    scores = charts[0].query("Metric == 'Correctness'")
    assert list(scores["Configuration"]) == ["Local", "other-config"]
    assert list(scores["Score"]) == [0.75, 0.25]
    history = next(item.value for item in app.dataframe if "Status" in item.value.columns)
    assert len(history) == 4
    assert history.iloc[0]["Status"] == "failed"


def test_no_successful_runs_show_history_without_scores(dashboard):
    app, _, _, responses = dashboard
    for run in responses["/api/v1/experiments"]:
        run.update(status="failed", summary={}, results=[])
    app.run()
    assert not app.exception
    assert any("Metrics will appear" in element.value for element in app.info)
    assert not any(item.label == "Correctness" for item in app.metric)
    assert not app.get("plotly_chart")
    assert any("Status" in item.value.columns for item in app.dataframe)


@pytest.mark.parametrize("failed_path", WORKSPACE_READS)
def test_workspace_stops_at_first_failure_and_reloads_without_stale_data(dashboard, failed_path):
    app, calls, failures, responses = dashboard
    widget(app.button, "Evaluate release gate").click().run()
    widget(app.button, "Compare baseline and candidate").click().run()
    assert "gate_result" in app.session_state
    assert "comparison_report" in app.session_state
    app.session_state["last_batch_result"] = responses["/api/v1/experiments"]
    failures.add(failed_path)
    calls.clear()

    app.run()

    assert not app.exception
    failed_index = WORKSPACE_READS.index(failed_path)
    assert [path for _, path, _ in calls] == WORKSPACE_READS[:failed_index + 1]
    assert not app.tabs and not app.metric and not app.dataframe and not app.info
    assert not app.success
    assert len(app.error) == 1
    assert "503" in app.error[0].value
    assert "internal failure details" not in app.error[0].value
    for key in ("gate_result", "comparison_report", "last_batch_result"):
        assert key not in app.session_state

    calls.clear()
    failures.clear()
    responses["/api/v1/experiments"][0]["name"] = "Fresh run"
    widget(app.button, "Retry loading workspace").click().run()

    assert not app.exception and not app.error
    assert [path for _, path, _ in calls] == WORKSPACE_READS + [DETAIL + "first-run"]
    for method, _, kwargs in calls:
        assert method == "GET"
        assert kwargs["timeout"].connect <= 2 and kwargs["timeout"].read <= 5
    overview = next(item.value for item in app.dataframe if "Status" in item.value.columns)
    assert overview.iloc[0]["Experiment"] == "Fresh run"
    assert not any(item.value.startswith(("PASS", "Last batch")) for item in app.success)
    assert not any(item.label == "Improvements" for item in app.metric)


@pytest.mark.parametrize("payload", [
    None, {"detail": "private data"}, {"documents": [], "configs": [], "experiments": []},
    {"documents": [], "configs": [], "test_cases": [], "experiments": [{"id": "private data"}]},
])
def test_invalid_data_is_not_displayed_as_an_empty_workspace(dashboard, payload):
    app, calls, _, responses = dashboard
    responses[WORKSPACE] = payload
    calls.clear()

    app.run()

    assert not app.exception and not app.tabs
    assert [path for _, path, _ in calls] == WORKSPACE_READS
    assert "unexpected response" in app.error[0].value
    assert "private data" not in app.error[0].value


def test_run_timeout_never_replays_post_or_displays_previous_batch(dashboard):
    app, calls, _, responses = dashboard
    run_path = "/api/v1/experiments/run"
    responses[run_path] = {"experiments": responses["/api/v1/experiments"]}
    widget(app.button, "Run evaluation").click().run()
    assert any(item.value.startswith("Last batch") for item in app.success)
    calls.clear()
    responses[run_path] = httpx.ReadTimeout("private details")

    widget(app.button, "Run evaluation").click().run()

    assert not app.exception
    assert "timed out" in app.error[0].value and "not retried" in app.error[0].value
    assert "private details" not in app.error[0].value
    assert "last_batch_result" not in app.session_state
    assert not any(item.value.startswith("Last batch") for item in app.success)
    app.run()
    posts = [kwargs for method, _, kwargs in calls if method == "POST"]
    assert len(posts) == 1 and posts[0]["timeout"].read == 120


def test_duplicate_names_inspect_the_selected_experiment(dashboard):
    app, calls, _, _ = dashboard
    assert [path for _, path, _ in calls] == WORKSPACE_READS + [DETAIL + "first-run"]
    calls.clear()

    widget(app.selectbox, "Inspect test-level results").set_value("second-run").run()

    assert not app.exception
    assert [path for _, path, _ in calls] == WORKSPACE_READS + [DETAIL + "second-run"]
    results = next(item.value for item in app.dataframe if "Answer" in item.value.columns)
    assert list(results["Answer"]) == ["Answer from second-run"]


def test_unfinished_experiment_does_not_request_details(dashboard):
    app, calls, _, responses = dashboard
    responses["/api/v1/experiments"][1]["status"] = "running"
    calls.clear()
    widget(app.selectbox, "Inspect test-level results").set_value("second-run").run()
    assert not app.exception and not app.error
    assert [path for _, path, _ in calls] == WORKSPACE_READS
    assert not any("Answer" in item.value.columns for item in app.dataframe)


@pytest.mark.parametrize("mismatch", [
    {"id": "first-run"}, {"config_id": "another-config"}, {"status": "running"},
    {"results": [{"answer": "private data"}]},
])
def test_malformed_or_mismatched_detail_cannot_replace_selected_answers(dashboard, mismatch):
    app, _, _, responses = dashboard
    responses["detail_override"] = mismatch
    widget(app.selectbox, "Inspect test-level results").set_value("second-run").run()
    assert not app.exception and app.error and app.tabs
    assert "private data" not in app.error[0].value
    assert not any("Answer" in item.value.columns for item in app.dataframe)


def test_retry_results_preserves_selection_and_history_without_replaying_writes(dashboard):
    app, calls, failures, _ = dashboard
    failures.add(DETAIL + "second-run")
    widget(app.selectbox, "Inspect test-level results").set_value("second-run").run()
    assert not app.exception and "503" in app.error[0].value
    assert any("Status" in item.value.columns for item in app.dataframe)
    assert not any("Answer" in item.value.columns for item in app.dataframe)
    calls.clear()
    failures.clear()
    widget(app.button, "Retry loading results").click().run()
    assert not app.exception and not app.error
    assert all(method == "GET" for method, _, _ in calls)
    assert [path for _, path, _ in calls] == WORKSPACE_READS + [DETAIL + "second-run"]
    results = next(item.value for item in app.dataframe if "Answer" in item.value.columns)
    assert list(results["Answer"]) == ["Answer from second-run"]


@pytest.mark.parametrize("selector", ["Baseline experiment", "Candidate experiment"])
def test_comparison_is_cleared_when_either_experiment_changes(dashboard, selector):
    app, calls, _, _ = dashboard
    widget(app.button, "Compare baseline and candidate").click().run()
    assert app.session_state["comparison_report"]["improvements"] == 1
    assert app.session_state["comparison_request"] == calls[-1][2]["params"]
    assert any(item.label == "Improvements" for item in app.metric)

    selection = widget(app.selectbox, selector)
    selection.set_value("first-run" if selection.value == "second-run" else "second-run").run()

    assert not app.exception
    assert "comparison_report" not in app.session_state
    assert not any(item.label == "Improvements" for item in app.metric)


@pytest.mark.parametrize("change", ["experiment", "threshold", "cost"])
def test_gate_pass_is_cleared_when_its_request_changes(dashboard, change):
    app, calls, _, _ = dashboard
    widget(app.button, "Evaluate release gate").click().run()
    assert app.session_state["gate_result"]["passed"]
    assert app.session_state["gate_request"]["thresholds"] == calls[-1][2]["json"]
    assert any(item.value.startswith("PASS") for item in app.success)

    if change == "experiment":
        widget(app.selectbox, "Experiment to gate").set_value("second-run").run()
    elif change == "threshold":
        widget(app.number_input, "Minimum correctness").set_value(0.9).run()
    else:
        widget(app.checkbox, "Enforce a total cost ceiling").check().run()

    assert not app.exception
    assert "gate_result" not in app.session_state
    assert not any(item.value.startswith("PASS") for item in app.success)


@pytest.mark.parametrize(
    ("button", "path", "state_key"),
    [
        ("Compare baseline and candidate", "/api/v1/experiments/compare", "comparison_report"),
        ("Evaluate release gate", "/api/v1/experiments/first-run/gate", "gate_result"),
    ],
)
def test_failed_retry_clears_previous_result(dashboard, button, path, state_key):
    app, _, failures, _ = dashboard
    widget(app.button, button).click().run()
    assert state_key in app.session_state
    failures.add(path)

    widget(app.button, button).click().run()

    assert not app.exception
    assert state_key not in app.session_state
    assert any("API request failed (503)" in item.value for item in app.error)


def test_unrelated_widget_change_preserves_matching_gate_result(dashboard):
    app, _, _, _ = dashboard
    widget(app.button, "Evaluate release gate").click().run()

    widget(app.selectbox, "Inspect test-level results").set_value("second-run").run()

    assert not app.exception
    assert app.session_state["gate_result"]["passed"]
    assert any(item.value.startswith("PASS") for item in app.success)


def test_incompatible_metric_versions_show_comparison_warning(dashboard):
    app, _, _, responses = dashboard
    responses["comparison_override"] = {
        "metric_version_match": False,
        "comparable": False,
        "incompatibilities": ["Metric versions do not match; rerun the baseline."],
        "improvements": 0,
        "regressions": 0,
    }

    widget(app.button, "Compare baseline and candidate").click().run()

    assert not app.exception
    assert widget(app.metric, "Comparable evidence").value == "No"
    assert any("Metric versions do not match" in item.value for item in app.warning)


def test_partial_batch_failure_stays_visible_after_refresh(dashboard):
    app, calls, _, responses = dashboard
    failed = dict(responses["/api/v1/experiments"][1])
    failed.update(id="failed-run", status="failed", error="Provider unavailable", summary={})
    responses["/api/v1/experiments/run"] = {
        "experiments": [responses["/api/v1/experiments"][0], failed]
    }
    responses["/api/v1/experiments"] = responses["/api/v1/experiments/run"]["experiments"]

    widget(app.button, "Run evaluation").click().run()

    assert not app.exception
    assert any("1 completed, 1 failed" in item.value for item in app.error)
    assert not any("Last batch" in item.value for item in app.success)
    failed_rows = next(item.value for item in app.dataframe if "Error" in item.value.columns)
    assert failed_rows.iloc[0]["Experiment ID"] == "failed-run"
    assert "Provider unavailable" not in failed_rows.iloc[0]["Error"]
    overview = next(item.value for item in app.dataframe if "Status" in item.value.columns)
    row = overview[overview["Status"] == "failed"].iloc[0]
    assert all(pd.isna(row[column]) for column in (
        "Recall@K", "Groundedness", "Security", "Cost (USD)"
    ))
    assert sum(method == "POST" and path.endswith("/run") for method, path, _ in calls) == 1
