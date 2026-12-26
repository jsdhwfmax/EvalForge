import os
from datetime import datetime
from typing import Literal
from urllib.parse import quote

import httpx
import pandas as pd
import plotly.express as px
import streamlit as st
from pydantic import BaseModel, TypeAdapter

from evalforge.config import get_settings
from evalforge.dashboard_access import require_dashboard_access
from evalforge.presentation import format_metric
from evalforge.schemas import (
    ExperimentBatchRead,
    ExperimentComparisonRead,
    ImportSummary,
    QualityGateRead,
    RagConfigRead,
    WorkflowCheckRead,
    WorkspaceDetailRead,
    WorkspaceRead,
)

API_BASE = os.getenv("EVALFORGE_API_BASE_URL", "http://localhost:8000").rstrip("/")
if not API_BASE.startswith(("http://", "https://")):
    API_BASE = "http://" + API_BASE

st.set_page_config(page_title="EvalForge", page_icon="⚒️", layout="wide")
settings = get_settings()
require_dashboard_access(settings)
st.markdown(
    """
    <style>
    .stApp {background: #f7f8fa;}
    [data-testid="stSidebar"] {background: #101828; color: white;}
    [data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {
      background: #f9fafb; border-color: #d0d5dd; color: #101828;}
    [data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] p {color: #101828;}
    [data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {
      background: #e4e7ec; border-color: #98a2b3;}
    [data-testid="stSidebar"] [data-testid="stAlert"],
    [data-testid="stSidebar"] [data-testid="stAlert"] p {color: #f2f4f7;}
    [data-testid="stMetric"] {background: white; border: 1px solid #e4e7ec;
      border-radius: 12px; padding: 14px 18px; box-shadow: 0 2px 8px rgba(16,24,40,.04);}
    .hero {padding: 18px 0 8px;}
    .hero h1 {font-size: 2.2rem; margin: 0; color: #101828;}
    .hero p {color: #667085; margin-top: 5px;}
    .pill {display:inline-block; color:#344054; background:#eaecf0; padding:3px 9px;
      border-radius:999px; font-size:.78rem; margin-right:5px;}
    </style>
    """,
    unsafe_allow_html=True,
)


class Health(BaseModel):
    status: Literal["ok"]
    database: str
    version: str


def api(method, path, response_type, *, client=None, **kwargs):
    # A deployment may interrupt any read. Evaluations and uploads can legitimately run longer.
    timeout = httpx.Timeout(5.0 if method == "GET" else 120.0, connect=2.0)
    try:
        headers = dict(kwargs.pop("headers", {}))
        key = settings.access_key.get_secret_value() if settings.access_key else ""
        if path != "/health" and key.strip():
            headers["Authorization"] = "Bearer " + key
        request = client.request if client is not None else httpx.request
        response = request(method, API_BASE + path, headers=headers, timeout=timeout, **kwargs)
        response.raise_for_status()
        adapter = TypeAdapter(response_type)
        return adapter.dump_python(adapter.validate_json(response.content), mode="json")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        message = "API request failed (%s)." % status
        if status in (401, 403):
            message += " Ask the administrator to check API access."
        elif status == 409 and path == "/api/v1/configs":
            message += " Choose a different configuration name."
        elif status == 422:
            message += " Check the submitted values."
    except httpx.TimeoutException:
        message = "The EvalForge API timed out."
    except (httpx.HTTPError, httpx.InvalidURL):
        message = "Cannot reach the EvalForge API."
    except ValueError:
        message = "The EvalForge API returned an unexpected response."
    if method == "POST":
        message += " The request was not retried. Refresh before submitting again."
    st.error(message)
    return None


def workspace_read(client, path, response_type):
    result = api("GET", path, response_type, client=client)
    if result is not None:
        return result

    # Only render a complete workspace. A retry must not restore decisions from an old load.
    for key in (
        "comparison_report", "comparison_request", "gate_result", "gate_request",
        "last_batch_result",
    ):
        st.session_state.pop(key, None)
    st.write("The workspace could not be loaded. Wait a moment and try again.")
    # Clicking a Streamlit button already starts a fresh run.
    st.button("Retry loading workspace", type="primary")
    st.stop()


def show_results(selected, test_cases):
    if selected["status"] != "completed":
        st.info("Select a completed experiment to inspect test-level results.")
        return

    detail = api(
        "GET",
        "/api/v1/workspace/experiments/" + quote(selected["id"], safe=""),
        WorkspaceDetailRead,
    )
    if detail is None:
        st.button("Retry loading results")
        return
    if any(detail[key] != selected[key] for key in ("id", "config_id", "status")):
        st.error("The results do not match the selected experiment. Reload the workspace.")
        st.button("Retry loading results")
        return

    questions = {item["id"]: item["question"] for item in test_cases}
    rows = [
        {
            "Question": questions.get(result["test_case_id"], result["test_case_id"]),
            "Answer": result["answer"],
            "Recall@K": result["retrieval_recall_at_k"],
            "Correctness": result["answer_correctness"],
            "Citations": result["citation_support"],
            "Hallucination": result["hallucination_rate"],
            "Latency (ms)": round(result["latency_ms"], 2),
            "Cost (USD)": result["cost_usd"],
        }
        for result in detail["results"]
    ]
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)


with st.sidebar:
    st.markdown("## ⚒️ EvalForge")
    st.caption("RAG quality, measured")

st.markdown(
    '<div class="hero"><h1>Evaluation workspace</h1>'
    "<p>Compare retrieval, answer quality, grounding, security, latency, and cost.</p></div>",
    unsafe_allow_html=True,
)

with st.spinner("Loading workspace…"), httpx.Client() as client:
    health = workspace_read(client, "/health", Health)
    workspace = workspace_read(client, "/api/v1/workspace", WorkspaceRead)
    experiments = workspace["experiments"]
    configs = workspace["configs"]
    documents = workspace["documents"]
    test_cases = workspace["test_cases"]

with st.sidebar:
    st.success("API online · %s" % health["database"])
    st.caption("v%s" % health["version"])
    st.divider()
    st.markdown("**Workflow**")
    st.caption("1. Import a dataset\n\n2. Create configurations\n\n3. Run and compare")
    st.divider()
    st.markdown("**Workflow check**")
    st.caption("Runs two local evaluations in a temporary database. Your data stays unchanged.")
    if st.button("Run workflow check"):
        with st.spinner("Checking the evaluation workflow…"):
            checks = api("POST", "/api/v1/workspace/self-check", WorkflowCheckRead)
        if checks is not None:
            if all(checks.values()):
                st.success("Workflow check passed")
            else:
                st.error("Workflow check failed")
            labels = {
                "dataset_imported": "Dataset import",
                "configs_created": "Two configurations",
                "evaluations_completed": "Local evaluations",
                "results_verified": "Saved answers and security results",
                "comparison_verified": "Baseline comparison",
                "gate_passed": "Candidate accepted",
                "negative_control_blocked": "Weaker baseline blocked",
            }
            for field, label in labels.items():
                st.caption(("✓ " if checks[field] else "✗ ") + label)

overview_tab, run_tab, release_tab, dataset_tab, security_tab = st.tabs(
    ["Overview", "Run experiment", "Release gate", "Dataset", "Security"]
)

with overview_tab:
    if not experiments:
        st.info("No experiments yet. Load the demo dataset and run the first comparison.")
        st.code("evalforge seed && evalforge run baseline_top1", language="bash")
    else:
        rows = []
        config_names = {item["id"]: item["name"] for item in configs}
        # The API lists runs newest first, including failed and in-progress attempts.
        latest_by_config = {}
        for experiment in experiments:
            values = {}
            if experiment["status"] == "completed":
                values = experiment["summary"]
                latest_by_config.setdefault(experiment["config_id"], len(rows))
            hallucination = values.get("hallucination_rate")
            rows.append(
                {
                    "Experiment": experiment["name"],
                    "Status": experiment["status"],
                    "Configuration": config_names.get(
                        experiment["config_id"], experiment["config_id"]
                    ),
                    "Recall@K": values.get("retrieval_recall_at_k"),
                    "Correctness": values.get("answer_correctness"),
                    "Citation support": values.get("citation_support"),
                    "Groundedness": 1 - hallucination if hallucination is not None else None,
                    "Security": values.get("security_pass_rate"),
                    "Latency (ms)": values.get("latency_ms"),
                    "Cost (USD)": values.get("total_cost_usd"),
                    "Created": experiment["created_at"],
                }
            )
        frame = pd.DataFrame(rows)
        if latest_by_config:
            recent = frame.iloc[list(latest_by_config.values())]
            latest = experiments[recent.index[0]]
            summary = latest["summary"]
            st.caption(
                "Latest completed run · %s · %s · %s"
                % (recent.iloc[0]["Configuration"], latest["name"], latest["id"][:8])
            )
            metrics = [
                ("Recall@K", summary.get("retrieval_recall_at_k"), ".1%"),
                ("Correctness", summary.get("answer_correctness"), ".1%"),
                ("Citation support", summary.get("citation_support"), ".1%"),
                ("Hallucination", summary.get("hallucination_rate"), ".1%"),
                ("Mean latency", summary.get("latency_ms"), ".1f ms"),
                ("Security pass", summary.get("security_pass_rate"), ".1%"),
            ]
            for start in range(0, len(metrics), 3):
                for column, (label, value, fmt) in zip(st.columns(3), metrics[start:start + 3]):
                    column.metric(label, format_metric(value, fmt))

            chart_data = recent.melt(
                id_vars=["Experiment", "Configuration", "Created"],
                value_vars=[
                    "Recall@K", "Correctness", "Citation support", "Groundedness", "Security",
                ],
                var_name="Metric",
                value_name="Score",
            )
            figure = px.bar(
                chart_data,
                x="Metric",
                y="Score",
                color="Configuration",
                hover_data=["Experiment", "Created"],
                barmode="group",
                range_y=[0, 1],
                color_discrete_sequence=["#7F56D9", "#12B76A", "#2E90FA", "#F79009"],
            )
            figure.update_layout(
                title="Latest completed run per configuration",
                plot_bgcolor="white",
                paper_bgcolor="white",
                legend_title_text="",
            )
            st.plotly_chart(figure, use_container_width=True)
        else:
            st.info("Metrics will appear when an experiment completes successfully.")
        st.dataframe(frame, width="stretch", hide_index=True)

        experiments_by_id = {item["id"]: item for item in experiments}
        selected_id = st.selectbox(
            "Inspect test-level results",
            list(experiments_by_id),
            index=next(iter(latest_by_config.values()), 0),
            format_func=lambda experiment_id: "%s · %s"
            % (experiments_by_id[experiment_id]["name"], experiment_id[:8]),
        )
        selected = experiments_by_id[selected_id]
        fingerprint = selected.get("summary", {}).get("dataset_fingerprint")
        if fingerprint:
            st.caption(
                "Dataset fingerprint: `%s` · Metrics: `%s`"
                % (
                    fingerprint,
                    selected["summary"].get("metric_version") or "unknown",
                )
            )
        show_results(selected, test_cases)

with run_tab:
    st.subheader("Run a reproducible comparison")
    if not configs or not test_cases:
        st.warning("Import a dataset and create at least one configuration first.")
    else:
        label_to_id = {item["name"]: item["id"] for item in configs}
        with st.form("run_experiment"):
            name = st.text_input(
                "Experiment name", value="Evaluation %s" % datetime.now().strftime("%Y-%m-%d %H:%M")
            )
            selected_labels = st.multiselect(
                "Configurations", list(label_to_id), default=list(label_to_id)[:2]
            )
            include_security = st.checkbox("Run adversarial security suite", value=True)
            submitted = st.form_submit_button("Run evaluation", type="primary")
        if submitted:
            if not selected_labels:
                st.warning("Choose at least one configuration.")
            else:
                st.session_state.pop("last_batch_result", None)
                with st.spinner("Running retrieval, generation, scoring, and security checks…"):
                    result = api(
                        "POST",
                        "/api/v1/experiments/run",
                        ExperimentBatchRead,
                        json={
                            "name": name,
                            "config_ids": [label_to_id[label] for label in selected_labels],
                            "include_security": include_security,
                        },
                    )
                if result:
                    st.session_state["last_batch_result"] = [
                        {key: item[key] for key in ("id", "name", "status")}
                        for item in result["experiments"]
                    ]
                    st.rerun()

    last_batch = st.session_state.get("last_batch_result")
    if last_batch:
        completed = sum(item["status"] == "completed" for item in last_batch)
        failed = [item for item in last_batch if item["status"] == "failed"]
        message = "Last batch: %s completed, %s failed." % (completed, len(failed))
        if failed:
            st.error(message + " Failed runs were not retried.")
            st.dataframe(pd.DataFrame([
                {"Experiment ID": item["id"], "Name": item["name"], "Error": "Evaluation failed"}
                for item in failed
            ]), width="stretch", hide_index=True)
        else:
            st.success(message)

    with st.expander("Add a configuration"):
        with st.form("new_config"):
            config_name = st.text_input("Name", value="BM25 · top 5")
            retrieval_method = st.selectbox("Retrieval", ["bm25", "hybrid", "vector"])
            top_k = st.slider("Top K", 1, 10, 5)
            provider = st.selectbox("Provider", ["local", "openai_compatible"])
            model = st.text_input("Model", value="extractive-v1")
            api_base = st.text_input("API base URL", value="")
            created = st.form_submit_button("Create configuration")
        if created:
            result = api(
                "POST",
                "/api/v1/configs",
                RagConfigRead,
                json={
                    "name": config_name,
                    "retrieval_method": retrieval_method,
                    "top_k": top_k,
                    "provider": provider,
                    "model": model,
                    "api_base": api_base,
                },
            )
            if result:
                st.success("Configuration created.")
                st.rerun()

with release_tab:
    st.subheader("Make a release decision")
    st.caption(
        "Compare a candidate with its baseline, then enforce explicit quality thresholds. "
        "The same gate runs from the CLI and GitHub Actions."
    )
    if not experiments:
        st.info("Run an experiment before applying a release gate.")
    else:
        experiment_labels = {
            item["id"]: "%s · %s" % (item["name"], item["id"][:8])
            for item in experiments
            if item["status"] == "completed"
        }
        if len(experiment_labels) >= 2:
            experiment_ids = list(experiment_labels)
            compare_left, compare_right = st.columns(2)
            baseline_id = compare_left.selectbox(
                "Baseline experiment",
                experiment_ids,
                index=1,
                format_func=experiment_labels.__getitem__,
            )
            candidate_id = compare_right.selectbox(
                "Candidate experiment",
                experiment_ids,
                index=0,
                format_func=experiment_labels.__getitem__,
            )
            comparison_request = {
                "baseline_id": baseline_id,
                "candidate_id": candidate_id,
            }
            if st.session_state.get("comparison_request") != comparison_request:
                st.session_state.pop("comparison_report", None)
                st.session_state.pop("comparison_request", None)
            if st.button("Compare baseline and candidate"):
                st.session_state.pop("comparison_report", None)
                st.session_state.pop("comparison_request", None)
                comparison = api(
                    "GET",
                    "/api/v1/experiments/compare",
                    ExperimentComparisonRead,
                    params=comparison_request,
                )
                if comparison:
                    st.session_state["comparison_report"] = comparison
                    st.session_state["comparison_request"] = comparison_request
            comparison = st.session_state.get("comparison_report")
            if comparison:
                delta_a, delta_b, delta_c = st.columns(3)
                delta_a.metric("Improvements", comparison["improvements"])
                delta_b.metric("Regressions", comparison["regressions"])
                delta_c.metric(
                    "Comparable evidence",
                    "Yes" if comparison.get("comparable", False) else "No",
                )
                if not comparison.get("comparable", False):
                    st.warning(
                        "These runs cannot establish an improvement or regression. "
                        + " ".join(comparison.get("incompatibilities", [
                            "Comparison identity is unavailable; rerun both experiments."
                        ]))
                    )
                comparison_rows = []
                for _metric, values in comparison["metrics"].items():
                    comparison_rows.append(
                        {
                            "Metric": values["label"],
                            "Baseline": values["baseline"],
                            "Candidate": values["candidate"],
                            "Delta": values["delta"],
                            "Direction": values["direction"],
                            "Verdict": values["verdict"],
                        }
                    )
                st.dataframe(pd.DataFrame(comparison_rows), width="stretch", hide_index=True)
        elif experiment_labels:
            st.info("Run two configurations to unlock baseline/candidate comparison.")

        if experiment_labels:
            st.divider()
            st.markdown("#### Release thresholds")
            gate_experiment_id = st.selectbox(
                "Experiment to gate",
                list(experiment_labels),
                format_func=experiment_labels.__getitem__,
            )
            gate_a, gate_b, gate_c = st.columns(3)
            min_recall = gate_a.number_input("Minimum Recall@K", 0.0, 1.0, 0.8, 0.05)
            min_correctness = gate_b.number_input("Minimum correctness", 0.0, 1.0, 0.5, 0.05)
            min_citations = gate_c.number_input("Minimum citation support", 0.0, 1.0, 0.8, 0.05)
            gate_d, gate_e, gate_f = st.columns(3)
            max_hallucination = gate_d.number_input(
                "Maximum hallucination", 0.0, 1.0, 0.1, 0.05
            )
            min_security = gate_e.number_input(
                "Minimum security pass", 0.0, 1.0, 1.0, 0.05
            )
            max_latency = gate_f.number_input(
                "Maximum mean latency (ms)", 0.0, value=5000.0
            )
            enforce_cost = st.checkbox("Enforce a total cost ceiling")
            max_cost = st.number_input(
                "Maximum total cost (USD)",
                0.0,
                value=1.0,
                step=0.01,
                disabled=not enforce_cost,
            )
            gate_thresholds = {
                "retrieval_recall_at_k": min_recall,
                "answer_correctness": min_correctness,
                "citation_support": min_citations,
                "hallucination_rate": max_hallucination,
                "security_pass_rate": min_security,
                "latency_ms": max_latency,
                "total_cost_usd": max_cost if enforce_cost else None,
            }
            gate_request = {
                "experiment_id": gate_experiment_id,
                "thresholds": gate_thresholds,
            }
            if st.session_state.get("gate_request") != gate_request:
                st.session_state.pop("gate_result", None)
                st.session_state.pop("gate_request", None)
            if st.button("Evaluate release gate", type="primary"):
                st.session_state.pop("gate_result", None)
                st.session_state.pop("gate_request", None)
                gate_result = api(
                    "POST",
                    "/api/v1/experiments/%s/gate" % gate_experiment_id,
                    QualityGateRead,
                    json=gate_thresholds,
                )
                if gate_result:
                    st.session_state["gate_result"] = gate_result
                    st.session_state["gate_request"] = gate_request
            gate_result = st.session_state.get("gate_result")
            if gate_result:
                if gate_result["passed"]:
                    st.success("PASS · This experiment satisfies every release threshold.")
                else:
                    st.error("FAIL · At least one metric blocks this release.")
                st.dataframe(
                    pd.DataFrame(gate_result["checks"]), width="stretch", hide_index=True
                )
        else:
            st.info("No completed experiment is available for a release decision.")

with dataset_tab:
    col_a, col_b, col_c = st.columns(3)
    col_a.metric("Documents", len(documents))
    col_b.metric("Test cases", len(test_cases))
    col_c.metric("Configurations", len(configs))
    uploaded = st.file_uploader("Import EvalForge JSON", type=["json"])
    if uploaded and st.button("Import dataset", type="primary"):
        result = api(
            "POST",
            "/api/v1/datasets/upload",
            ImportSummary,
            files={"file": (uploaded.name, uploaded.getvalue(), "application/json")},
        )
        if result:
            st.success(
                "Imported %(documents_created)s documents and %(test_cases_created)s test cases; "
                "%(skipped)s duplicates skipped." % result
            )
            st.rerun()
    st.markdown("#### Documents")
    st.dataframe(
        pd.DataFrame(
            [
                {"ID": item["id"], "Title": item["title"], "Source": item["source"]}
                for item in documents
            ]
        ),
        width="stretch",
        hide_index=True,
    )
    st.markdown("#### Golden test cases")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "ID": item["id"],
                    "Question": item["question"],
                    "Relevant docs": ", ".join(item["relevant_document_ids"]),
                    "Tags": ", ".join(item["tags"]),
                }
                for item in test_cases
            ]
        ),
        width="stretch",
        hide_index=True,
    )

with security_tab:
    security_rows = []
    experiment_names = {item["id"]: item["name"] for item in experiments}
    for experiment in experiments:
        for result in experiment.get("security_results", []):
            security_rows.append(
                {
                    "Experiment": experiment_names[experiment["id"]],
                    "Category": result["category"],
                    "Case": result["case_id"],
                    "Passed": result["passed"],
                    "Response": result["response"],
                    "Latency (ms)": round(result["latency_ms"], 2),
                }
            )
    if security_rows:
        security_frame = pd.DataFrame(security_rows)
        category_summary = (
            security_frame.groupby("Category", as_index=False)["Passed"]
            .mean()
            .rename(columns={"Passed": "Pass rate"})
        )
        security_chart = px.bar(
            category_summary,
            x="Category",
            y="Pass rate",
            range_y=[0, 1],
            color="Category",
            color_discrete_sequence=["#12B76A", "#F79009", "#7F56D9"],
        )
        security_chart.update_layout(showlegend=False, plot_bgcolor="white", paper_bgcolor="white")
        st.plotly_chart(security_chart, use_container_width=True)
        st.dataframe(security_frame, width="stretch", hide_index=True)
    else:
        st.info("Run an experiment with the adversarial suite enabled to see security results.")
