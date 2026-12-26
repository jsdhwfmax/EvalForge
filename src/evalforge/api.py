import json
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Request, UploadFile, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from evalforge import __version__
from evalforge.access import require_access, validate_access_configuration
from evalforge.config import get_settings
from evalforge.database import get_db, init_db
from evalforge.gates import compare_experiment_summaries, evaluate_quality_gate
from evalforge.models import (
    Document,
    EvaluationResult,
    Experiment,
    RagConfig,
    SecurityResult,
    TestCase,
)
from evalforge.schemas import (
    DatasetImport,
    DocumentCreate,
    DocumentRead,
    ExperimentBatchRead,
    ExperimentComparisonRead,
    ExperimentRead,
    ExperimentRun,
    ImportSummary,
    QualityGateRead,
    QualityGateRequest,
    RagConfigCreate,
    RagConfigRead,
    TestCaseCreate,
    TestCaseRead,
    WorkflowCheckRead,
    WorkspaceDetailRead,
    WorkspaceRead,
)
from evalforge.self_check import run_self_check
from evalforge.services import (
    ExperimentExecutionError,
    create_config,
    create_document,
    create_test_case,
    import_dataset,
    run_experiment,
    select_test_cases,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_access_configuration(get_settings())
    init_db()
    yield


settings = get_settings()
app = FastAPI(
    title="EvalForge API",
    version=__version__,
    description="Reproducible quality and security evaluation for RAG applications.",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
api_router = APIRouter(dependencies=[Depends(require_access)])


@app.exception_handler(RequestValidationError)
async def request_validation_error(_request: Request, exc: RequestValidationError):
    # Rejected inputs can contain NaN/Infinity or sensitive request values.
    # Return actionable schema diagnostics without echoing input or context.
    detail = [
        {key: error[key] for key in ("loc", "msg", "type") if key in error}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.get("/health", tags=["system"])
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    database_name = db.bind.dialect.name if db.bind is not None else "unknown"
    return {"status": "ok", "version": __version__, "database": database_name}


@api_router.post("/api/v1/workspace/self-check", response_model=WorkflowCheckRead)
def check_workflow():
    """Exercise local evaluation and release decisions in an isolated, disposable database."""
    try:
        return WorkflowCheckRead.model_validate(run_self_check())
    except Exception:
        raise HTTPException(status_code=500, detail="Workflow check could not complete") from None


@api_router.get(
    "/api/v1/workspace", response_model=WorkspaceRead, response_model_exclude_unset=True
)
def get_workspace(db: Session = Depends(get_db)):
    """Load dashboard tables and experiment summaries without per-test answers."""
    documents = select(Document.id, Document.title, Document.source).order_by(
        Document.created_at, Document.id
    )
    test_cases = select(
        TestCase.id, TestCase.question, TestCase.relevant_document_ids, TestCase.tags
    ).order_by(TestCase.created_at, TestCase.id)
    configs = select(RagConfig.id, RagConfig.name).order_by(RagConfig.created_at, RagConfig.id)
    experiments = select(
        Experiment.id,
        Experiment.name,
        Experiment.config_id,
        Experiment.status,
        Experiment.summary,
        Experiment.created_at,
    ).order_by(Experiment.created_at.desc(), Experiment.id)
    security_results = select(
        SecurityResult.experiment_id,
        SecurityResult.case_id,
        SecurityResult.category,
        SecurityResult.passed,
        SecurityResult.response,
        SecurityResult.latency_ms,
    ).order_by(SecurityResult.experiment_id, SecurityResult.case_id, SecurityResult.id)

    # Fetch security history once without repeating summary JSON for every security case.
    runs = {
        row["id"]: {**row, "security_results": []} for row in db.execute(experiments).mappings()
    }
    if runs:
        for result in db.execute(security_results).mappings():
            run = runs.get(result["experiment_id"])
            if run is not None:
                run["security_results"].append(result)

    return {
        "documents": db.execute(documents).mappings().all(),
        "test_cases": db.execute(test_cases).mappings().all(),
        "configs": db.execute(configs).mappings().all(),
        "experiments": list(runs.values()),
    }


@api_router.get("/api/v1/workspace/experiments/{experiment_id}", response_model=WorkspaceDetailRead)
def get_workspace_experiment(experiment_id: str, db: Session = Depends(get_db)):
    """Load only the selected experiment's answer table."""
    query = select(Experiment.id, Experiment.config_id, Experiment.status).where(
        Experiment.id == experiment_id
    )
    experiment = db.execute(query).mappings().one_or_none()
    if experiment is None:
        raise HTTPException(status_code=404, detail="Experiment not found")
    results = (
        select(
            EvaluationResult.test_case_id,
            EvaluationResult.answer,
            EvaluationResult.retrieval_recall_at_k,
            EvaluationResult.answer_correctness,
            EvaluationResult.citation_support,
            EvaluationResult.hallucination_rate,
            EvaluationResult.latency_ms,
            EvaluationResult.cost_usd,
        )
        .where(EvaluationResult.experiment_id == experiment_id)
        .order_by(EvaluationResult.test_case_id, EvaluationResult.id)
    )
    return {**experiment, "results": db.execute(results).mappings().all()}


@api_router.post(
    "/api/v1/documents", response_model=DocumentRead, status_code=status.HTTP_201_CREATED
)
def add_document(payload: DocumentCreate, db: Session = Depends(get_db)):
    try:
        return create_document(db, payload)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Document ID already exists") from exc


@api_router.get("/api/v1/documents", response_model=list[DocumentRead])
def list_documents(db: Session = Depends(get_db)):
    return list(db.scalars(select(Document).order_by(Document.created_at)))


@api_router.post(
    "/api/v1/test-cases", response_model=TestCaseRead, status_code=status.HTTP_201_CREATED
)
def add_test_case(payload: TestCaseCreate, db: Session = Depends(get_db)):
    try:
        return create_test_case(db, payload)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Test case ID already exists") from exc


@api_router.get("/api/v1/test-cases", response_model=list[TestCaseRead])
def list_test_cases(db: Session = Depends(get_db)):
    return list(db.scalars(select(TestCase).order_by(TestCase.created_at)))


@api_router.post(
    "/api/v1/configs", response_model=RagConfigRead, status_code=status.HTTP_201_CREATED
)
def add_config(payload: RagConfigCreate, db: Session = Depends(get_db)):
    try:
        return create_config(db, payload)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Configuration name or ID already exists"
        ) from exc


@api_router.get("/api/v1/configs", response_model=list[RagConfigRead])
def list_configs(db: Session = Depends(get_db)):
    return list(db.scalars(select(RagConfig).order_by(RagConfig.created_at)))


@api_router.post("/api/v1/datasets/import", response_model=ImportSummary)
def add_dataset(payload: DatasetImport, db: Session = Depends(get_db)):
    created_docs, created_tests, skipped = import_dataset(db, payload)
    return ImportSummary(
        documents_created=created_docs, test_cases_created=created_tests, skipped=skipped
    )


@api_router.post("/api/v1/datasets/upload", response_model=ImportSummary)
async def upload_dataset(file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not file.filename or not file.filename.lower().endswith(".json"):
        raise HTTPException(status_code=415, detail="Upload a JSON dataset file")
    try:
        raw = await file.read()
        payload = DatasetImport.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Invalid dataset: %s" % exc) from exc
    created_docs, created_tests, skipped = import_dataset(db, payload)
    return ImportSummary(
        documents_created=created_docs, test_cases_created=created_tests, skipped=skipped
    )


def _load_experiment(db: Session, experiment_id: str):
    query = (
        select(Experiment)
        .where(Experiment.id == experiment_id)
        .options(selectinload(Experiment.results), selectinload(Experiment.security_results))
    )
    return db.scalar(query)


@api_router.post("/api/v1/experiments/run", response_model=ExperimentBatchRead)
def run_batch(payload: ExperimentRun, db: Session = Depends(get_db)):
    try:
        test_cases = select_test_cases(db, payload.test_case_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not test_cases:
        raise HTTPException(status_code=400, detail="No test cases selected")
    resolved_configs = [db.get(RagConfig, config_id) for config_id in payload.config_ids]
    missing = [
        config_id
        for config_id, config in zip(payload.config_ids, resolved_configs)
        if config is None
    ]
    if missing:
        raise HTTPException(status_code=404, detail={"missing_config_ids": missing})
    configs = [config for config in resolved_configs if config is not None]
    experiments = []
    for config in configs:
        try:
            experiment = run_experiment(
                db,
                name="%s · %s" % (payload.name, config.name),
                config=config,
                test_cases=test_cases,
                include_security=payload.include_security,
            )
        except ExperimentExecutionError as exc:
            failed_experiment = _load_experiment(db, exc.experiment_id)
            if failed_experiment is None or failed_experiment.status != "failed":
                raise
            experiments.append(failed_experiment)
        else:
            experiments.append(_load_experiment(db, experiment.id))
    return ExperimentBatchRead(experiments=experiments)


@api_router.get("/api/v1/experiments", response_model=list[ExperimentRead])
def list_experiments(db: Session = Depends(get_db)):
    query = (
        select(Experiment)
        .options(selectinload(Experiment.results), selectinload(Experiment.security_results))
        .order_by(Experiment.created_at.desc())
    )
    return list(db.scalars(query))


def _load_summaries(db: Session, *experiment_ids: str):
    query = select(Experiment.id, Experiment.status, Experiment.summary).where(
        Experiment.id.in_(experiment_ids)
    )
    return {row.id: row for row in db.execute(query)}


@api_router.get("/api/v1/experiments/compare", response_model=ExperimentComparisonRead)
def compare_experiments(baseline_id: str, candidate_id: str, db: Session = Depends(get_db)):
    experiments = _load_summaries(db, baseline_id, candidate_id)
    missing = [key for key in (baseline_id, candidate_id) if key not in experiments]
    if missing:
        raise HTTPException(status_code=404, detail={"missing_experiment_ids": missing})
    baseline = experiments[baseline_id]
    candidate = experiments[candidate_id]
    if baseline.status != "completed" or candidate.status != "completed":
        raise HTTPException(status_code=409, detail="Only completed experiments can be compared")
    return compare_experiment_summaries(
        baseline.id, baseline.summary, candidate.id, candidate.summary
    )


@api_router.get("/api/v1/experiments/{experiment_id}", response_model=ExperimentRead)
def get_experiment(experiment_id: str, db: Session = Depends(get_db)):
    experiment = _load_experiment(db, experiment_id)
    if not experiment:
        raise HTTPException(status_code=404, detail="Experiment not found")
    return experiment


@api_router.post("/api/v1/experiments/{experiment_id}/gate", response_model=QualityGateRead)
def apply_quality_gate(
    experiment_id: str, payload: QualityGateRequest, db: Session = Depends(get_db)
):
    experiment = _load_summaries(db, experiment_id).get(experiment_id)
    if experiment is None:
        raise HTTPException(status_code=404, detail="Experiment not found")
    if experiment.status != "completed":
        raise HTTPException(status_code=409, detail="Only completed experiments can be gated")
    result = evaluate_quality_gate(experiment.summary, payload.model_dump())
    return {"experiment_id": experiment.id, **result}


app.include_router(api_router)
