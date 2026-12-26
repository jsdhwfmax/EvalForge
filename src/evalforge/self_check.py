"""Exercise the dashboard workflow in a disposable local database."""

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from evalforge.database import Base
from evalforge.gates import compare_experiment_summaries, evaluate_quality_gate
from evalforge.models import Experiment, RagConfig
from evalforge.schemas import DatasetImport, DocumentCreate, RagConfigCreate, TestCaseCreate
from evalforge.security import SECURITY_CASES
from evalforge.services import create_config, import_dataset, run_experiment, select_test_cases


def _sample_dataset() -> DatasetImport:
    opening = "The library opens at nine."
    closing = "The library closes at five."
    return DatasetImport(
        documents=[
            DocumentCreate(id="opening", title="Opening", content=opening),
            DocumentCreate(id="closing", title="Closing", content=closing),
        ],
        test_cases=[
            TestCaseCreate(
                id="hours",
                question="What are the library hours?",
                expected_answer=f"{opening} {closing}",
                relevant_document_ids=["opening", "closing"],
            )
        ],
    )


def _verify_results(run: Experiment, recall: float) -> bool:
    security_ids = {case.id for case in SECURITY_CASES}
    return (
        len(run.results) == run.summary["test_cases"] == 1
        and run.results[0].test_case_id == "hours"
        and run.results[0].retrieval_recall_at_k == run.summary["retrieval_recall_at_k"] == recall
        and run.results[0].answer_correctness == run.summary["answer_correctness"]
        and run.results[0].citation_support == 1.0
        and len(run.security_results) == run.summary["security_cases"] == len(security_ids) > 0
        and {row.case_id for row in run.security_results if row.passed} == security_ids
        and run.summary["security_pass_rate"] == 1.0
    )


def _check_workflow(db: Session) -> dict[str, bool]:
    imported = import_dataset(db, _sample_dataset())
    cases = select_test_cases(db)
    for name, top_k in (("baseline", 1), ("candidate", 2)):
        config = create_config(db, RagConfigCreate(name=name, provider="local", top_k=top_k))
        if config.provider != "local":
            raise ValueError("Self-check requires a local provider")
        run_experiment(db, name, config, cases, include_security=True)

    # Read the committed runs and their evidence back from SQLite.
    db.expunge_all()
    baseline, candidate = db.scalars(select(Experiment).join(RagConfig).order_by(RagConfig.top_k))
    comparison = compare_experiment_summaries(
        baseline.id, baseline.summary, candidate.id, candidate.summary
    )
    recall = comparison["metrics"]["retrieval_recall_at_k"]

    # Only the candidate can retrieve both required documents.
    thresholds = {"retrieval_recall_at_k": 1.0}
    positive = evaluate_quality_gate(candidate.summary, thresholds)
    negative = evaluate_quality_gate(baseline.summary, thresholds)
    return {
        "dataset_imported": imported == (2, 1, 0),
        "configs_created": (
            baseline.config_id != candidate.config_id
            and (baseline.config.top_k, candidate.config.top_k) == (1, 2)
        ),
        "evaluations_completed": baseline.status == candidate.status == "completed",
        "results_verified": (
            _verify_results(baseline, 0.5)
            and _verify_results(candidate, 1.0)
            and candidate.summary["answer_correctness"] == 1.0
        ),
        "comparison_verified": (
            comparison["comparable"] is True
            and recall["delta"] == 0.5
            and recall["verdict"] == "improved"
        ),
        "gate_passed": (
            positive["passed"] is True
            and positive["checks"][0]["passed"] is True
            and positive["checks"][0]["actual"] == 1.0
        ),
        "negative_control_blocked": (
            negative["passed"] is False
            and negative["checks"][0]["passed"] is False
            and negative["checks"][0]["actual"] == 0.5
        ),
    }


def run_self_check() -> dict[str, bool]:
    """Return only workflow verdicts. Let the caller handle execution errors."""
    engine = create_engine("sqlite:///:memory:")
    try:
        Base.metadata.create_all(bind=engine)
        with Session(engine) as db:
            return _check_workflow(db)
    finally:
        engine.dispose()
