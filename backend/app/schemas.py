from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _trusted_utc_timestamp(value: object) -> datetime | None:
    """Parse an offset-aware timestamp; naive or malformed source dates fail closed."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


class CaseRecord(BaseModel):
    id: str
    title: str
    requester: str
    channel: str
    created_at: str
    priority: str
    category: str
    status: str
    body: str
    impact: str
    tags: list[str] = Field(default_factory=list)
    source: str = "demo"
    external_key: str | None = None
    source_created_at: datetime | None = None
    source_updated_at: datetime | None = None
    closed_at: datetime | None = None

    @field_validator("source_created_at", "source_updated_at", "closed_at", mode="before")
    @classmethod
    def require_trusted_source_timestamp(cls, value: object) -> datetime | None:
        return _trusted_utc_timestamp(value)


class CasePage(BaseModel):
    items: list[CaseRecord]
    next_cursor: str | None = None


class StageRecord(BaseModel):
    id: str
    label: str
    status: Literal["complete", "review", "warning", "pending", "failed"]
    detail: str
    actor: str
    elapsed_ms: int = 0


class ReviewFinding(BaseModel):
    lane: str
    score: float
    verdict: str
    findings: list[str] = Field(default_factory=list)


class WorkLaneResult(BaseModel):
    lane: str
    scope: str
    finding: str
    evidence_ids: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


class CouncilOption(BaseModel):
    label: str
    proposal: str
    score: float
    rationale: str = ""
    criteria: list[str] = Field(default_factory=list)


class PlanReviewRound(BaseModel):
    round: int
    origin: Literal["architect", "deterministic_fallback"] = "architect"
    critic_score: float
    score: float
    verdict: Literal["pass", "revise", "stop"]
    plan: list[str]
    findings: list[str] = Field(default_factory=list)
    missing_checks: list[str] = Field(default_factory=list)
    deterministic_findings: list[str] = Field(default_factory=list)


class WorkflowResult(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    id: str
    case_id: str
    status: Literal["awaiting_human", "approved", "edited", "rejected", "failed"]
    provider_mode: str
    model_name: str
    started_at: str
    terminal_at: datetime | None = None
    elapsed_ms: int
    source_snapshot_hash: str | None = None
    approval_version: int = 0
    score: float
    rounds: int
    model_calls: int = 0
    model_input_tokens: int = Field(default=0, ge=0, le=100_000_000)
    model_output_tokens: int = Field(default=0, ge=0, le=100_000_000)
    model_usage_unreported_attempts: int = Field(default=0, ge=0, le=40)
    execution_mode: Literal["standard", "synthetic_test"] = "standard"
    revision_count: int = 0
    human_edited: bool = False
    candidate_count: int
    category: str
    urgency: str
    support_level: Literal["N1", "N2", "N3", "N3+"] | None = "N1"
    support_route_reason: str = ""
    confidence: float
    evidence: list[dict[str, str]]
    plan: list[str]
    plan_reviews: list[PlanReviewRound] = Field(default_factory=list)
    draft: str
    verifier_findings: list[str] = Field(default_factory=list)
    reviewer_findings: list[ReviewFinding]
    work_lanes: list[WorkLaneResult] = Field(default_factory=list)
    council_options: list[CouncilOption] = Field(default_factory=list)
    stages: list[StageRecord]
    human_decision: str | None = None
    ticket_comment_published: bool = False
    ticket_comment_id: str | None = None
    ticket_comment_outcome: Literal["not_started", "published", "unknown", "failed"] = (
        "not_started"
    )
    workflow_id: str | None = None
    workflow_version: int | None = None
    workflow_content_hash: str | None = None
    workflow_node_ids: list[str] = Field(default_factory=list)
    workflow_node_statuses: dict[
        str, Literal["pending", "running", "completed", "skipped", "failed"]
    ] = Field(default_factory=dict)
    approval_required_role: Literal["Owner", "Admin", "Approver"] = "Approver"

    @model_validator(mode="before")
    @classmethod
    def mark_legacy_usage_unreported(cls, value: object) -> object:
        if isinstance(value, dict) and "model_usage_unreported_attempts" not in value:
            calls = value.get("model_calls", 0)
            mode = value.get("provider_mode")
            value = dict(value)
            value["model_usage_unreported_attempts"] = (
                min(calls, 40)
                if mode == "live" and isinstance(calls, int) and not isinstance(calls, bool)
                else 0
            )
        return value

    @field_validator("terminal_at", mode="before")
    @classmethod
    def require_trusted_terminal_timestamp(cls, value: object) -> datetime | None:
        return _trusted_utc_timestamp(value)


class WorkflowRunPage(BaseModel):
    items: list[WorkflowResult]
    next_cursor: str | None = None


class RunRequest(BaseModel):
    case_id: str
    candidate_count: int = Field(default=2, ge=1, le=3)
    include_model_council: bool = False


class PublishedWorkflowRunRequest(BaseModel):
    case_id: str = Field(min_length=1, max_length=100)
    workflow_version: int = Field(ge=1)
    workflow_content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    execution_mode: Literal["live", "synthetic_test"] = "live"
    candidate_count: int = Field(default=2, ge=1, le=3)
    include_model_council: bool = False


class DecisionRequest(BaseModel):
    decision: Literal["approve", "edit", "reject"]
    expected_version: int = Field(ge=0)
    edited_draft: str | None = Field(default=None, max_length=5000)


class PublishReconciliationRequest(BaseModel):
    comment_id: str = Field(min_length=1, max_length=128, pattern=r"^\d+$")
    confirmed_published: Literal[True]


class IntakeRequest(BaseModel):
    title: str = Field(min_length=4, max_length=120)
    requester: str = Field(min_length=2, max_length=80)
    body: str = Field(min_length=15, max_length=4000)
    impact: str = Field(default="Unknown impact", max_length=200)

    @field_validator("title", "requester", "body", "impact", mode="before")
    @classmethod
    def trim_intake_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class WorkspaceMetrics(BaseModel):
    open_cases: int
    total_cases: int
    workflow_runs: int
    live_model_runs: int
    live_model_calls: int = 0
    live_model_input_tokens: int = 0
    live_model_output_tokens: int = 0
    live_model_usage_unreported_attempts: int = 0
    drafts_passing_gate: int
    reviewer_approved_runs: int
    reviewer_edited_runs: int
    reviewer_rejected_runs: int
    public_replies_published: int
    median_triage_seconds: float | None
