"""Policy-as-code gates and CI report renderers for evaluation artifacts."""

import hashlib
import html
import json
import math
import operator
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from evalforge.artifacts import EvaluationArtifact
from evalforge.json_input import load_json

GateOperator = Literal["gte", "lte", "delta_gte", "delta_lte"]


class GateCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    metric: str = Field(min_length=1)
    op: GateOperator
    value: float = Field(strict=True)
    severity: Literal["error", "warning"] = "error"
    description: str = ""
    unit: Optional[str] = Field(default=None, min_length=1)
    direction: Optional[Literal["higher", "lower", "neutral"]] = None

    @field_validator("unit")
    @classmethod
    def unit_is_not_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and not value.strip():
            raise ValueError("Metric unit must be a non-empty string")
        return value


class ComparisonPolicy(BaseModel):
    """Opt-in evidence identity requirements, including absolute-only policies."""

    model_config = ConfigDict(extra="forbid", strict=True)

    require_same_dataset: bool = False
    require_same_producer: bool = False
    require_same_metric_version: bool = False


class GatePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_uri: Optional[str] = Field(default=None, alias="$schema")
    version: Literal[1] = 1
    name: str = Field(default="EvalForge quality policy", min_length=1)
    checks: List[GateCheck] = Field(min_length=1)
    comparison: ComparisonPolicy = Field(default_factory=ComparisonPolicy)

    @model_validator(mode="after")
    def check_ids_are_unique(self) -> "GatePolicy":
        counts = Counter(check.id for check in self.checks)
        duplicates = sorted(check_id for check_id, count in counts.items() if count > 1)
        if duplicates:
            raise ValueError("Gate check IDs must be unique: %s" % ", ".join(duplicates))
        return self


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    metric: str
    op: GateOperator
    expected: float
    actual: Optional[float] = None
    baseline: Optional[float] = None
    observed: Optional[float] = None
    severity: Literal["error", "warning"]
    outcome: Literal["pass", "fail", "warn", "error"]
    message: str


class GateReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    policy_name: str
    candidate_run_id: Optional[str] = None
    baseline_run_id: Optional[str] = None
    passed: bool
    checks: List[CheckResult]
    evidence: Dict[str, Any] = Field(default_factory=dict)


COMPARATORS: Dict[str, Callable[[float, float], bool]] = {
    "gte": operator.ge,
    "lte": operator.le,
    "delta_gte": operator.ge,
    "delta_lte": operator.le,
}

OPERATOR_LABELS = {
    "gte": ">=",
    "lte": "<=",
    "delta_gte": "delta >=",
    "delta_lte": "delta <=",
}


def load_policy(path: Path) -> GatePolicy:
    payload = load_json(path, label="Policy")
    try:
        return GatePolicy.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Policy does not match schema version 1: %s" % exc) from exc


def _error_result(check: GateCheck, message: str) -> CheckResult:
    return CheckResult(
        id=check.id,
        metric=check.metric,
        op=check.op,
        expected=check.value,
        severity=check.severity,
        outcome="error",
        message=message,
    )


def _digest(payload: Dict[str, Any]) -> str:
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _artifact_evidence(artifact: EvaluationArtifact) -> Dict[str, Any]:
    payload = artifact.model_dump(mode="json", by_alias=True, exclude_none=True)
    identities = {
        key: value if isinstance(value, str) and value.strip() else None
        for key in ("dataset_fingerprint", "metric_version")
        for value in (artifact.metadata.get(key),)
    }
    return {
        "sha256": _digest(payload),
        "producer": artifact.producer.model_dump(),
        "run": artifact.run.model_dump(exclude_none=True),
        **identities,
    }


def _comparison_error(
    policy: ComparisonPolicy,
    candidate: EvaluationArtifact,
    baseline: Optional[EvaluationArtifact],
) -> Optional[str]:
    if not any(policy.model_dump().values()):
        return None
    if baseline is None:
        return "Comparison policy requires a baseline artifact"
    identities = []
    if policy.require_same_dataset:
        identities.append("dataset_fingerprint")
    if policy.require_same_metric_version:
        identities.append("metric_version")
    for key in identities:
        candidate_value = candidate.metadata.get(key)
        baseline_value = baseline.metadata.get(key)
        if not all(isinstance(value, str) and value.strip() for value in (
            candidate_value, baseline_value
        )):
            return "Comparison requires a non-empty %s in both artifacts" % key
        if candidate_value != baseline_value:
            return "Comparison %s does not match" % key
    if policy.require_same_producer:
        for artifact in (candidate, baseline):
            if (
                not artifact.producer.name.strip()
                or not artifact.producer.version.strip()
                or artifact.producer.version.strip().lower() == "unknown"
            ):
                return "Comparison requires a known producer version in both artifacts"
        if candidate.producer != baseline.producer:
            return "Comparison producer name or version does not match"
    return None


def _report_number(value: float) -> str:
    compact = "%.6g" % value
    return compact if float(compact) == value else str(value)


def evaluate_gate(
    policy: GatePolicy,
    candidate: EvaluationArtifact,
    baseline: Optional[EvaluationArtifact] = None,
) -> GateReport:
    results: List[CheckResult] = []
    comparison_error = _comparison_error(policy.comparison, candidate, baseline)
    for check in policy.checks:
        if comparison_error:
            results.append(_error_result(check, comparison_error))
            continue
        candidate_metric = candidate.metrics.get(check.metric)
        if candidate_metric is None:
            results.append(_error_result(check, "Candidate metric is missing: %s" % check.metric))
            continue
        if check.unit is not None and candidate_metric.unit != check.unit:
            results.append(_error_result(
                check,
                "Candidate metric unit does not match policy for %s: expected=%s, actual=%s"
                % (check.metric, check.unit, candidate_metric.unit),
            ))
            continue
        if check.direction is not None and candidate_metric.direction != check.direction:
            results.append(_error_result(
                check,
                "Candidate metric direction does not match policy for %s: expected=%s, actual=%s"
                % (check.metric, check.direction, candidate_metric.direction),
            ))
            continue

        actual = candidate_metric.value
        baseline_value: Optional[float] = None
        observed = actual
        if check.op.startswith("delta_"):
            if baseline is None:
                results.append(
                    _error_result(check, "Baseline artifact is required for %s" % check.op)
                )
                continue
            baseline_metric = baseline.metrics.get(check.metric)
            if baseline_metric is None:
                results.append(
                    _error_result(check, "Baseline metric is missing: %s" % check.metric)
                )
                continue
            if candidate_metric.unit != baseline_metric.unit:
                results.append(
                    _error_result(
                        check,
                        "Metric units do not match for %s: candidate=%s, baseline=%s"
                        % (check.metric, candidate_metric.unit, baseline_metric.unit),
                    )
                )
                continue
            if candidate_metric.direction != baseline_metric.direction:
                results.append(
                    _error_result(
                        check,
                        "Metric directions do not match for %s: candidate=%s, baseline=%s"
                        % (
                            check.metric,
                            candidate_metric.direction,
                            baseline_metric.direction,
                        ),
                    )
                )
                continue
            baseline_value = baseline_metric.value
            observed = actual - baseline_value
            if not math.isfinite(observed):
                results.append(
                    _error_result(check, "Metric delta is not finite: %s" % check.metric)
                )
                continue

        passed = COMPARATORS[check.op](observed, check.value)
        outcome: Literal["pass", "fail", "warn", "error"]
        if passed:
            outcome = "pass"
        elif check.severity == "warning":
            outcome = "warn"
        else:
            outcome = "fail"
        message = "%s: %s %s %s" % (
            check.metric,
            _report_number(observed),
            OPERATOR_LABELS[check.op],
            _report_number(check.value),
        )
        if check.description:
            message = "%s — %s" % (message, check.description)
        results.append(
            CheckResult(
                id=check.id,
                metric=check.metric,
                op=check.op,
                expected=check.value,
                actual=actual,
                baseline=baseline_value,
                observed=observed,
                severity=check.severity,
                outcome=outcome,
                message=message,
            )
        )

    gate_passed = all(result.outcome in {"pass", "warn"} for result in results)
    return GateReport(
        policy_name=policy.name,
        candidate_run_id=candidate.run.id,
        baseline_run_id=baseline.run.id if baseline else None,
        passed=gate_passed,
        checks=results,
        evidence={
            "digest_format": "evalforge.canonical-json.v1",
            "policy_sha256": _digest(policy.model_dump(mode="json", by_alias=True)),
            "candidate": _artifact_evidence(candidate),
            "baseline": _artifact_evidence(baseline) if baseline else None,
        },
    )


def render_terminal(report: GateReport) -> str:
    symbols = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "error": "ERROR"}
    lines = ["EvalForge gate: %s" % ("PASS" if report.passed else "FAIL")]
    for result in report.checks:
        lines.append("[%s] %s — %s" % (symbols[result.outcome], result.id, result.message))
    return "\n".join(lines)


def render_json(report: GateReport) -> str:
    payload = report.model_dump(mode="json", exclude_none=True)
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _markdown_text(value: Any) -> str:
    text = html.escape(str(value), quote=True)
    for char in ("\\", "`", "*", "_", "[", "]"):
        text = text.replace(char, "\\" + char)
    return text.replace("|", "&#124;").replace("\r", " ").replace("\n", " ")


def render_markdown(report: GateReport) -> str:
    """A self-contained CI summary; input text never becomes HTML or table syntax."""
    lines = [
        "## EvalForge gate: %s" % ("PASS" if report.passed else "FAIL"),
        "", "Policy: %s" % _markdown_text(report.policy_name), "",
        "| Check | Result | Candidate | Baseline | Observed | Requirement |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    for check in report.checks:
        numbers = ["—" if value is None else _report_number(value) for value in (
            check.actual, check.baseline, check.observed
        )]
        lines.append("| %s | %s | %s | %s | %s | %s %s |" % (
            _markdown_text(check.id), check.outcome.upper(), numbers[0], numbers[1], numbers[2],
            _markdown_text(OPERATOR_LABELS[check.op]), _report_number(check.expected),
        ))
    for check in report.checks:
        if check.outcome != "pass":
            lines.extend(["", "- **%s**: %s" % (
                _markdown_text(check.id), _markdown_text(check.message)
            )])
    if report.evidence:
        lines.extend(["", "### Evidence", ""])
        for label in ("candidate", "baseline"):
            evidence = report.evidence.get(label)
            if not evidence:
                continue
            producer = evidence["producer"]
            lines.append("- %s: %s %s; revision %s; SHA-256 `%s`" % (
                label.capitalize(), _markdown_text(producer["name"]),
                _markdown_text(producer["version"]),
                _markdown_text(evidence["run"].get("source_revision", "unspecified")),
                evidence["sha256"],
            ))
        lines.append("- Policy SHA-256: `%s`" % report.evidence["policy_sha256"])
    return "\n".join(lines) + "\n"


def _xml_text(value: str) -> str:
    """Replace characters XML 1.0 cannot represent, preserving ordinary Unicode."""
    return "".join(
        char if (
            char in "\t\n\r"
            or 0x20 <= ord(char) <= 0xD7FF
            or 0xE000 <= ord(char) <= 0xFFFD
            or 0x10000 <= ord(char) <= 0x10FFFF
        ) else "\ufffd"
        for char in value
    )


def render_junit(report: GateReport) -> str:
    failures = sum(result.outcome == "fail" for result in report.checks)
    errors = sum(result.outcome == "error" for result in report.checks)
    suite = ElementTree.Element(
        "testsuite",
        {
            "name": "evalforge",
            "tests": str(len(report.checks)),
            "failures": str(failures),
            "errors": str(errors),
            "skipped": "0",
        },
    )
    properties = ElementTree.SubElement(suite, "properties")
    ElementTree.SubElement(properties, "property", {
        "name": "policy", "value": _xml_text(report.policy_name)
    })
    if report.evidence:
        ElementTree.SubElement(properties, "property", {
            "name": "evalforge.evidence", "value": json.dumps(report.evidence, allow_nan=False)
        })
    for result in report.checks:
        case = ElementTree.SubElement(
            suite,
            "testcase",
            {"classname": "evalforge.gate", "name": _xml_text(result.id)},
        )
        message = _xml_text(result.message)
        if result.outcome == "fail":
            failure = ElementTree.SubElement(case, "failure", {"message": message})
            failure.text = message
        elif result.outcome == "error":
            error = ElementTree.SubElement(case, "error", {"message": message})
            error.text = message
        elif result.outcome == "warn":
            output = ElementTree.SubElement(case, "system-out")
            output.text = "warning: %s" % message
    ElementTree.indent(suite, space="  ")
    return ElementTree.tostring(suite, encoding="unicode", xml_declaration=True) + "\n"


def render_sarif(report: GateReport) -> str:
    rules = []
    results = []
    for check in report.checks:
        rules.append(
            {
                "id": check.id,
                "name": check.id,
                "shortDescription": {"text": "Evaluation policy check for %s" % check.metric},
                "properties": {"metric": check.metric, "operator": check.op},
            }
        )
        if check.outcome == "pass":
            continue
        level = "warning" if check.outcome == "warn" else "error"
        results.append(
            {
                "ruleId": check.id,
                "level": level,
                "message": {"text": check.message},
                "properties": {
                    "metric": check.metric,
                    "outcome": check.outcome,
                    "expected": check.expected,
                    "actual": check.actual,
                    "baseline": check.baseline,
                    "observed": check.observed,
                },
            }
        )
    payload = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "EvalForge",
                        "informationUri": "https://github.com/jsdhwfmax/EvalForge",
                        "rules": rules,
                    }
                },
                "invocations": [
                    {"executionSuccessful": True, "exitCode": 0 if report.passed else 1}
                ],
                "results": results,
                "properties": {"evalforgeEvidence": report.evidence},
            }
        ],
    }
    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"


def write_report(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


METRIC_RULES = {
    "retrieval_recall_at_k": ("min", "Retrieval Recall@K"),
    "answer_correctness": ("min", "Answer correctness"),
    "citation_support": ("min", "Citation support"),
    "hallucination_rate": ("max", "Hallucination rate"),
    "security_pass_rate": ("min", "Security pass rate"),
    "latency_ms": ("max", "Mean latency"),
    "total_cost_usd": ("max", "Total cost"),
}


def _finite_summary_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def evaluate_quality_gate(summary: Dict[str, Any], thresholds: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate dashboard/API thresholds against a stored experiment summary."""

    checks = []
    for metric, threshold in thresholds.items():
        if threshold is None or metric not in METRIC_RULES:
            continue
        operator_name, label = METRIC_RULES[metric]
        numeric_threshold = _finite_summary_number(threshold)
        if numeric_threshold is None:
            raise ValueError("Threshold for %s must be a finite number" % metric)
        actual = _finite_summary_number(summary.get(metric))
        passed = actual is not None and (
            actual >= numeric_threshold if operator_name == "min" else actual <= numeric_threshold
        )
        check = {
            "metric": metric,
            "label": label,
            "actual": actual,
            "operator": ">=" if operator_name == "min" else "<=",
            "threshold": numeric_threshold,
            "passed": passed,
        }
        if actual is None:
            check["reason"] = "Metric is missing or is not a finite number"
        checks.append(check)
    return {
        "passed": bool(checks) and all(check["passed"] for check in checks),
        "checks": checks,
    }


def compare_experiment_summaries(
    baseline_id: str,
    baseline_summary: Dict[str, Any],
    candidate_id: str,
    candidate_summary: Dict[str, Any],
) -> Dict[str, Any]:
    """Describe finite deltas, grading them only when evidence is comparable."""

    identity_matches = {}
    incompatibilities = []
    for identity in ("dataset_fingerprint", "metric_version"):
        baseline_identity = baseline_summary.get(identity)
        candidate_identity = candidate_summary.get(identity)
        identity_matches[identity] = (
            isinstance(baseline_identity, str)
            and bool(baseline_identity.strip())
            and isinstance(candidate_identity, str)
            and bool(candidate_identity.strip())
            and baseline_identity == candidate_identity
        )
        if not identity_matches[identity]:
            incompatibilities.append(
                "Both experiments must have the same non-empty %s" % identity
            )

    metrics: Dict[str, Dict[str, Any]] = {}
    for metric, (direction, label) in METRIC_RULES.items():
        baseline_raw = baseline_summary.get(metric)
        candidate_raw = candidate_summary.get(metric)
        baseline = _finite_summary_number(baseline_raw)
        candidate = _finite_summary_number(candidate_raw)
        for side, raw, number in (
            ("Baseline", baseline_raw, baseline), ("Candidate", candidate_raw, candidate)
        ):
            if raw is not None and number is None:
                incompatibilities.append("%s metric %s is not a finite number" % (side, metric))
        if baseline is None or candidate is None:
            continue
        delta = round(candidate - baseline, 8)
        if not math.isfinite(delta):
            incompatibilities.append("Metric delta for %s is not finite" % metric)
            continue
        metrics[metric] = {
            "label": label,
            "baseline": baseline,
            "candidate": candidate,
            "delta": delta,
            "direction": "higher_is_better" if direction == "min" else "lower_is_better",
        }
    if not metrics:
        incompatibilities.append("No shared finite metrics are available")
    comparable = not incompatibilities
    for item in metrics.values():
        preferred_delta = (
            item["delta"] if item["direction"] == "higher_is_better" else -item["delta"]
        )
        if not comparable:
            item["verdict"] = "not_comparable"
        elif abs(preferred_delta) < 1e-12:
            item["verdict"] = "unchanged"
        elif preferred_delta > 0:
            item["verdict"] = "improved"
        else:
            item["verdict"] = "regressed"
    return {
        "baseline_experiment_id": baseline_id,
        "candidate_experiment_id": candidate_id,
        "dataset_fingerprint_match": identity_matches["dataset_fingerprint"],
        "metric_version_match": identity_matches["metric_version"],
        "comparable": comparable,
        "incompatibilities": incompatibilities,
        "metrics": metrics,
        "improvements": sum(item["verdict"] == "improved" for item in metrics.values()),
        "regressions": sum(item["verdict"] == "regressed" for item in metrics.values()),
    }
