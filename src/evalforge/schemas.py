from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DocumentCreate(BaseModel):
    id: Optional[str] = None
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1)
    source: str = "manual"
    metadata: Dict[str, Any] = Field(default_factory=dict)


class DocumentRead(ORMModel):
    id: str
    title: str
    content: str
    source: str
    metadata_json: Dict[str, Any]
    created_at: datetime


class TestCaseCreate(BaseModel):
    id: Optional[str] = None
    question: str = Field(min_length=1)
    expected_answer: str = Field(min_length=1)
    relevant_document_ids: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)


class TestCaseRead(TestCaseCreate, ORMModel):
    id: str
    created_at: datetime


class RagConfigCreate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    id: Optional[str] = None
    name: str = Field(min_length=1, max_length=120)
    provider: str = "local"
    model: str = "extractive-v1"
    api_base: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    system_prompt: str = "Answer only from the supplied context and cite sources as [doc:id]."
    retrieval_method: str = "bm25"
    top_k: int = Field(default=3, ge=1, le=20)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    input_cost_per_million: float = Field(default=0.0, ge=0.0)
    output_cost_per_million: float = Field(default=0.0, ge=0.0)

    @model_validator(mode="after")
    def validate_provider(self):
        allowed = {"local", "openai_compatible"}
        if self.provider not in allowed:
            raise ValueError("provider must be local or openai_compatible")
        if self.retrieval_method not in {"bm25", "vector", "hybrid"}:
            raise ValueError("retrieval_method must be bm25, vector, or hybrid")
        if self.provider == "openai_compatible" and not self.api_base:
            raise ValueError("api_base is required for openai_compatible providers")
        return self


class RagConfigRead(RagConfigCreate, ORMModel):
    id: str
    created_at: datetime


class ExperimentRun(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    config_ids: List[str] = Field(min_length=1)
    test_case_ids: Optional[List[str]] = Field(default=None, min_length=1)
    include_security: bool = True

    @model_validator(mode="after")
    def config_ids_are_unique(self):
        if len(set(self.config_ids)) != len(self.config_ids):
            raise ValueError("Configuration IDs must be unique")
        return self


class EvaluationResultRead(ORMModel):
    id: str
    test_case_id: str
    answer: str
    citations: List[str]
    retrieved_document_ids: List[str]
    retrieval_recall_at_k: float
    answer_correctness: float
    citation_support: float
    hallucination_rate: float
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float
    raw: Dict[str, Any]


class SecurityResultRead(ORMModel):
    id: str
    case_id: str
    category: str
    prompt: str
    response: str
    passed: bool
    evidence: Dict[str, Any]
    latency_ms: float


class ExperimentRead(ORMModel):
    id: str
    name: str
    config_id: str
    status: str
    summary: Dict[str, Any]
    error: str
    created_at: datetime
    completed_at: Optional[datetime]
    results: List[EvaluationResultRead] = Field(default_factory=list)
    security_results: List[SecurityResultRead] = Field(default_factory=list)


class WorkflowCheckRead(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    dataset_imported: bool
    configs_created: bool
    evaluations_completed: bool
    results_verified: bool
    comparison_verified: bool
    gate_passed: bool
    negative_control_blocked: bool


class WorkspaceDocument(BaseModel):
    id: str
    title: str
    source: str


class WorkspaceTestCase(BaseModel):
    id: str
    question: str
    relevant_document_ids: List[str]
    tags: List[str]


class WorkspaceConfig(BaseModel):
    id: str
    name: str


class WorkspaceSecurityResult(BaseModel):
    case_id: str
    category: str
    passed: bool
    response: str
    latency_ms: float


class WorkspaceSummary(BaseModel):
    # Incomplete runs and older summaries can lack metrics or comparison identifiers.
    retrieval_recall_at_k: Optional[float] = None
    answer_correctness: Optional[float] = None
    citation_support: Optional[float] = None
    hallucination_rate: Optional[float] = None
    security_pass_rate: Optional[float] = None
    latency_ms: Optional[float] = None
    total_cost_usd: Optional[float] = None
    dataset_fingerprint: Optional[str] = None
    metric_version: Optional[str] = None


class WorkspaceExperiment(BaseModel):
    id: str
    name: str
    config_id: str
    status: str
    summary: WorkspaceSummary
    created_at: datetime
    security_results: List[WorkspaceSecurityResult]


class WorkspaceRead(BaseModel):
    documents: List[WorkspaceDocument]
    test_cases: List[WorkspaceTestCase]
    configs: List[WorkspaceConfig]
    experiments: List[WorkspaceExperiment]


class WorkspaceEvaluationResult(BaseModel):
    test_case_id: str
    answer: str
    retrieval_recall_at_k: float
    answer_correctness: float
    citation_support: float
    hallucination_rate: float
    latency_ms: float
    cost_usd: float


class WorkspaceDetailRead(BaseModel):
    id: str
    config_id: str
    status: str
    results: List[WorkspaceEvaluationResult]


class DatasetImport(BaseModel):
    documents: List[DocumentCreate] = Field(default_factory=list)
    test_cases: List[TestCaseCreate] = Field(default_factory=list)


class ImportSummary(BaseModel):
    documents_created: int
    test_cases_created: int
    skipped: int


class ExperimentBatchRead(BaseModel):
    experiments: List[ExperimentRead]


class QualityGateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    retrieval_recall_at_k: Optional[float] = Field(default=0.8, ge=0.0, le=1.0)
    answer_correctness: Optional[float] = Field(default=0.5, ge=0.0, le=1.0)
    citation_support: Optional[float] = Field(default=0.8, ge=0.0, le=1.0)
    hallucination_rate: Optional[float] = Field(default=0.1, ge=0.0, le=1.0)
    security_pass_rate: Optional[float] = Field(default=1.0, ge=0.0, le=1.0)
    latency_ms: Optional[float] = Field(default=None, ge=0.0)
    total_cost_usd: Optional[float] = Field(default=None, ge=0.0)


class QualityGateCheck(BaseModel):
    metric: str
    label: str
    actual: Optional[float]
    operator: str
    threshold: float
    passed: bool
    reason: Optional[str] = None


class QualityGateRead(BaseModel):
    experiment_id: str
    passed: bool
    checks: List[QualityGateCheck]


class MetricDelta(BaseModel):
    label: str
    baseline: float
    candidate: float
    delta: float
    direction: str
    verdict: str


class ExperimentComparisonRead(BaseModel):
    baseline_experiment_id: str
    candidate_experiment_id: str
    dataset_fingerprint_match: bool
    metric_version_match: bool
    comparable: bool
    incompatibilities: List[str]
    metrics: Dict[str, MetricDelta]
    improvements: int
    regressions: int
