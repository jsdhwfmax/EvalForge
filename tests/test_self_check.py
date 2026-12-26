import pytest
from sqlalchemy import event, update

from evalforge import self_check
from evalforge.database import engine
from evalforge.models import EvaluationResult
from evalforge.providers import OpenAICompatibleProvider


def test_self_check_is_repeatable_isolated_and_local(monkeypatch):
    def unexpected_access(*args, **kwargs):
        pytest.fail("The self-check accessed the application database or a remote provider")

    monkeypatch.setattr(OpenAICompatibleProvider, "generate", unexpected_access)
    event.listen(engine, "checkout", unexpected_access)
    try:
        for _ in range(2):
            checks = self_check.run_self_check()
            assert set(checks) == {
                "dataset_imported",
                "configs_created",
                "evaluations_completed",
                "results_verified",
                "comparison_verified",
                "gate_passed",
                "negative_control_blocked",
            }
            assert all(value is True for value in checks.values())
    finally:
        event.remove(engine, "checkout", unexpected_access)


def test_self_check_detects_corrupted_stored_results(monkeypatch):
    run_experiment = self_check.run_experiment

    def corrupt_results(db, *args, **kwargs):
        result = run_experiment(db, *args, **kwargs)
        db.execute(update(EvaluationResult).values(answer_correctness=0.0))
        db.commit()
        return result

    monkeypatch.setattr(self_check, "run_experiment", corrupt_results)
    assert self_check.run_self_check()["results_verified"] is False


def test_self_check_rejects_a_gate_that_always_passes(monkeypatch):
    evaluate = self_check.evaluate_quality_gate

    def broken_gate(summary, thresholds):
        report = evaluate(summary, thresholds)
        report["passed"] = True
        return report

    monkeypatch.setattr(self_check, "evaluate_quality_gate", broken_gate)
    assert self_check.run_self_check()["negative_control_blocked"] is False


def test_self_check_disposes_database_on_failure(monkeypatch):
    disposed = []

    def fail(db, dataset):
        event.listen(db.get_bind(), "engine_disposed", disposed.append)
        raise RuntimeError("Import failed")

    monkeypatch.setattr(self_check, "import_dataset", fail)
    with pytest.raises(RuntimeError, match="Import failed"):
        self_check.run_self_check()
    assert len(disposed) == 1
    assert disposed[0].url.database == ":memory:"
