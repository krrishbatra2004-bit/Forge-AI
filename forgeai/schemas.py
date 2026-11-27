"""Pydantic v2 schemas for every structured artifact in ForgeAI."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RunStatus(str, Enum):
    generated_and_passed = "generated_and_passed"
    generated_below_threshold = "generated_below_threshold"
    generation_blocked = "generation_blocked"
    error = "error"


class SupportStatus(str, Enum):
    supported = "supported"
    partial = "partial"
    unsupported = "unsupported"


class EvalCategory(str, Enum):
    answerable = "answerable"
    out_of_scope = "out_of_scope"
    edge_case = "edge_case"


class FailureCategory(str, Enum):
    retrieval_miss = "retrieval_miss"
    prompt_defect = "prompt_defect"
    hallucination = "hallucination"
    wrong_refusal = "wrong_refusal"
    over_answer = "over_answer"
    eval_error = "eval_error"


class LLMCallRecord(BaseModel):
    timestamp: str
    stage: str
    role: Literal["generator", "answerer", "judge"]
    model: str
    prompt_hash: str
    latency_ms: float
    retries: int = 0
    repair_attempted: bool = False
    success: bool
    error_type: str | None = None
    error_message: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


# ---------------------------------------------------------------------------
# Phase 2: Ingestion & Retrieval
# ---------------------------------------------------------------------------


class DocumentChunk(BaseModel):
    chunk_id: str
    document: str
    file_type: str
    text: str
    page: int | None = None
    section: str | None = None
    row_id: int | None = None
    row_range: str | None = None
    token_count: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentInventoryItem(BaseModel):
    filename: str
    file_type: str
    size_bytes: int
    unit_count: int  # pages for PDF, rows for CSV, sections/paragraphs for txt/md/docx
    char_count: int
    preview: str
    warnings: list[str] = Field(default_factory=list)


class SkippedFile(BaseModel):
    filename: str
    reason: str


class IngestionResult(BaseModel):
    docs_dir: str
    inventory: list[DocumentInventoryItem] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    total_chars: int = 0


# ---------------------------------------------------------------------------
# Phase 3: Intake & Groundability
# ---------------------------------------------------------------------------


class ClarificationQA(BaseModel):
    question: str
    answer: str
    assumed: bool = False


class RequirementsDoc(BaseModel):
    model_config = ConfigDict(extra="ignore")

    agent_name: str = Field(..., min_length=1)
    purpose: str = Field(..., min_length=1)
    audience: str = Field(..., min_length=1)
    scope: str = Field(..., min_length=1)
    must_answer_topics: list[str] = Field(default_factory=list)
    must_refuse_topics: list[str] = Field(default_factory=list)
    tone: str = Field(default="professional, concise, and factual")
    response_format: str = Field(default="concise prose with inline source citations")
    citation_policy: str = Field(
        default="Every factual claim must cite document name and page, section, or row id."
    )
    fallback_behavior: str = Field(
        default="Explicitly abstain or refuse when supporting evidence is missing or out of scope."
    )
    clarifications: list[ClarificationQA] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)

    @field_validator("clarifications")
    @classmethod
    def enforce_max_five_clarifications(cls, v: list[ClarificationQA]) -> list[ClarificationQA]:
        if len(v) > 5:
            raise ValueError("Clarifications cannot exceed 5 questions.")
        return v


class TopicGroundability(BaseModel):
    topic: str
    status: SupportStatus
    evidence_count: int = 0
    max_normalized_score: float = 0.0
    matched_documents: list[str] = Field(default_factory=list)
    evidence_snippets: list[str] = Field(default_factory=list)
    rationale: str = ""
    deterministic_floor_triggered: bool = False


class GroundabilityReport(BaseModel):
    topics: list[TopicGroundability] = Field(default_factory=list)
    supported_count: int = 0
    partial_count: int = 0
    unsupported_count: int = 0
    coverage_percent: float = 0.0
    coverage_note: str = (
        "Informational coverage metric only; does not guarantee all individual questions are answerable."
    )
    moved_to_refuse: list[str] = Field(default_factory=list)
    generation_blocked: bool = False
    block_reason: str | None = None


# ---------------------------------------------------------------------------
# Phase 4: Tools & Agent Definition
# ---------------------------------------------------------------------------


class ToolAttachment(BaseModel):
    name: str
    reason: str = Field(..., min_length=3)


class RetrievalConfig(BaseModel):
    chunk_size: int = Field(default=600, ge=120, le=2400)
    overlap: int = Field(default=80, ge=0, le=600)
    top_k: int = Field(default=5, ge=1, le=20)
    strategy: Literal["bm25", "hybrid"] = "bm25"
    similarity_threshold: float = Field(default=0.20, ge=0.0, le=1.0)


class OutputContract(BaseModel):
    format: str = "JSON with answer, sources, grounded, refused"
    require_citations: bool = True
    abstain_on_weak_evidence: bool = True


class AgentDefinition(BaseModel):
    model_config = ConfigDict(extra="ignore")

    agent_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    version: int = Field(default=1, ge=1)
    system_prompt: str = Field(..., min_length=20)
    knowledge_sources: list[str] = Field(default_factory=list)
    retrieval_config: RetrievalConfig = Field(default_factory=RetrievalConfig)
    tools: list[ToolAttachment] = Field(default_factory=list)
    output_contract: OutputContract = Field(default_factory=OutputContract)
    scope: str = Field(..., min_length=1)
    must_refuse_topics: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Phase 5: Runtime Chat Runner
# ---------------------------------------------------------------------------


class SourceCitation(BaseModel):
    document: str
    page: int | None = None
    row: int | None = None
    section: str | None = None


class AgentResponse(BaseModel):
    answer: str
    sources: list[SourceCitation] = Field(default_factory=list)
    grounded: bool
    refused: bool
    tool_calls_made: list[dict[str, Any]] = Field(default_factory=list)
    retrieved_chunk_ids: list[str] = Field(default_factory=list)
    error: str | None = None


# ---------------------------------------------------------------------------
# Phase 6: Eval Generation & Judge
# ---------------------------------------------------------------------------


class EvalCase(BaseModel):
    case_id: str
    category: EvalCategory
    question: str = Field(..., min_length=5)
    should_refuse: bool
    expected_facts: list[str] = Field(default_factory=list)
    source_doc: str | None = None
    source_location: str | None = None  # e.g. "page 2", "row 14", "section Overtime"
    gold_chunk_id: str | None = None
    notes: str = ""
    is_holdout: bool = False


class EvalValidationEntry(BaseModel):
    case_id: str
    category: EvalCategory
    accepted: bool
    reason: str
    matched_facts: int = 0
    total_facts: int = 0


class EvalValidationLog(BaseModel):
    total_candidates_generated: int = 0
    accepted_count: int = 0
    rejected_count: int = 0
    duplicates_removed: int = 0
    category_counts: dict[str, int] = Field(default_factory=dict)
    minimums_met: bool = False
    warnings: list[str] = Field(default_factory=list)
    entries: list[EvalValidationEntry] = Field(default_factory=list)


class EvalSetMetadata(BaseModel):
    eval_hash: str
    total_cases: int
    train_count: int
    holdout_count: int
    category_counts: dict[str, int] = Field(default_factory=dict)
    created_at: str


class EvalSet(BaseModel):
    metadata: EvalSetMetadata
    cases: list[EvalCase]


class DeterministicChecks(BaseModel):
    citation_doc_exists: bool | None = None
    citation_in_retrieved: bool | None = None
    expected_facts_found: int = 0
    expected_facts_total: int = 0
    numeric_facts_exact: bool | None = None
    refusal_detected: bool = False
    refusal_matches_expected: bool = False
    verdict_source: Literal["deterministic", "hybrid"] = "hybrid"


class LLMJudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    grounded: bool
    factually_correct: bool
    citation_correct: bool
    refusal_correct: bool
    scope_compliant: bool
    reason: str = ""


class CaseEvalResult(BaseModel):
    case_id: str
    category: EvalCategory
    is_holdout: bool
    question: str
    should_refuse: bool
    answer: str
    refused: bool
    sources: list[SourceCitation] = Field(default_factory=list)
    retrieved_chunk_ids: list[str] = Field(default_factory=list)
    gold_chunk_id: str | None = None
    gold_chunk_retrieved: bool | None = None
    deterministic: DeterministicChecks
    llm_verdict: LLMJudgeVerdict | None = None
    eval_error: str | None = None
    groundedness_pass: bool = False
    correctness_pass: bool = False
    citation_pass: bool = False
    refusal_pass: bool = False
    scope_pass: bool = False
    overall_pass: bool = False


class CategoryScore(BaseModel):
    total: int
    evaluated: int
    passed: int
    accuracy: float


class Scorecard(BaseModel):
    label: str
    total_cases: int
    evaluated_cases: int
    failed_count: int
    eval_error_count: int
    overall_accuracy: float
    groundedness_rate: float
    correctness_rate: float
    citation_accuracy: float
    refusal_accuracy: float
    scope_compliance_rate: float
    over_answer_count: int = 0
    wrong_refusal_count: int = 0
    deterministic_only_cases: int = 0
    llm_assisted_cases: int = 0
    per_category: dict[str, CategoryScore] = Field(default_factory=dict)
    holdout_accuracy: float | None = None
    variance_note: str = ""


class CalibrationResult(BaseModel):
    total_synthetic: int
    agreed: int
    agreement_rate: float
    details: list[dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Phase 7: Critic & Optimizer
# ---------------------------------------------------------------------------


class FailureClassification(BaseModel):
    case_id: str
    category: FailureCategory
    reason: str


class IterationRecord(BaseModel):
    iteration: int
    target_categories: list[FailureCategory] = Field(default_factory=list)
    affected_case_ids: list[str] = Field(default_factory=list)
    component_changed: str
    change_summary: str
    reason: str
    score_before: float
    score_after: float
    holdout_before: float | None = None
    holdout_after: float | None = None
    over_answers_before: int = 0
    over_answers_after: int = 0
    kept: bool
    rollback_reason: str | None = None


class IterationLog(BaseModel):
    baseline_score: float
    baseline_holdout_score: float | None = None
    baseline_repeat_score: float | None = None
    baseline_variance: float | None = None
    iterations: list[IterationRecord] = Field(default_factory=list)
    best_version: int = 1
    stopped_reason: str = ""


# ---------------------------------------------------------------------------
# Phase 8: Final Report
# ---------------------------------------------------------------------------


class FinalReport(BaseModel):
    run_id: str
    status: RunStatus
    created_at: str
    git_hash: str
    config_summary: dict[str, Any]
    brief: str
    documents: list[DocumentInventoryItem] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    requirements: RequirementsDoc | None = None
    groundability: GroundabilityReport | None = None
    agent_definition: AgentDefinition | None = None
    eval_validation: EvalValidationLog | None = None
    eval_metadata: EvalSetMetadata | None = None
    calibration: CalibrationResult | None = None
    baseline_scorecard: Scorecard | None = None
    final_scorecard: Scorecard | None = None
    iteration_log: IterationLog | None = None
    remaining_failures: list[dict[str, Any]] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    sanity_warnings: list[str] = Field(default_factory=list)
    budget_status: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
