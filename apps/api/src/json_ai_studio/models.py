"""JSON AI Studio — Pydantic models (canonical wire format per ADR-0011).

All schemas derived from openapi/spec.yaml. These models serialise directly to
JSON via FastAPI, so field names and types are the single source of truth for
the frontend's TypeScript types.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from uuid import uuid4

from pydantic import BaseModel, Field

# -- Core Domain Models --


class Session(BaseModel):
    """Full session state (in-memory, per ADR-0006)."""

    id: str
    name: str | None = None
    working_json: dict[str, Any]
    baseline_json: dict[str, Any] = {}
    versions: list[VersionSnapshot] = []
    conversation_history: list[ChatTurn] = []
    applied_diffs: list[str] = []
    rejected_diffs: list[str] = []
    created_at: datetime
    updated_at: datetime


class VersionSnapshot(BaseModel):
    """Immutable point-in-time JSON snapshot."""

    id: str
    parent_id: str | None = None
    json_data: dict[str, Any]
    label: str
    created_at: datetime


DiffStatus = Literal["pending", "accepted", "rejected", "failed"]
TurnStatus = Literal["complete", "failed", "interrupted"]
TurnErrorCode = Literal[
    "provider_error", "timeout", "rate_limit", "internal_error", "interrupted"
]


class TurnUsage(BaseModel):
    """What one assistant turn's model call(s) cost (spec: TurnUsage).

    shadow_* = cost at the deployment's shadow price when the provider bills
    the model at $0 (free tier); 0 for paid models. 1 credit = $0.001.
    """

    model: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    credits_used: float = 0.0
    shadow_cost_usd: float = 0.0
    shadow_credits: float = 0.0


class ChatTurn(BaseModel):
    """Single chat message with role and optional attached diffs.

    `kind="boundary"` marks a context reset (e.g. version switch): turns
    before it stay visible but are not replayed to the LLM.
    """

    id: str = Field(default_factory=lambda: uuid4().hex)
    role: Literal["user", "assistant"]
    kind: Literal["message", "boundary", "job_proposal", "job_batch"] = "message"
    content: str
    diffs: list[DiffEntry] | None = None
    # Bulk ops the model emitted (pattern + where), expanded into `diffs`.
    bulk: list[dict[str, Any]] | None = None
    # Clarifying question the model asked: {"text": str, "options": [str]}.
    question: dict[str, Any] | None = None
    # kind="job_proposal": the proposed batch review job (ADR-0026).
    job_proposal: JobProposal | None = None
    # kind="job_batch": the review job and 1-based batch this turn records.
    job_id: str | None = None
    batch_no: int | None = None
    # Assistant turns (ADR-0028): failed / interrupted mid-turn; the latest
    # one can be resumed while the server holds its trace (server-only, never
    # a field here, so it never reaches the wire).
    status: TurnStatus = "complete"
    error_code: TurnErrorCode | None = None
    read_paths: list[str] | None = None
    # Assistant turns that called the model: tokens + cost (real and shadow).
    usage: TurnUsage | None = None
    created_at: datetime | None = None


class JobProposal(BaseModel):
    """Cost of a whole-document review as a batch job (spec: JobProposal)."""

    scope_path: str
    record_count: int
    batch_count: int
    est_tokens: int
    eta_s: int
    instruction: str


# -- Wire Contracts --


class DiffEntry(BaseModel):
    """One field-level change (add / modify / delete)."""

    path: str
    operation: Literal["add", "modify", "delete"]
    old_value: Any | None = None
    new_value: Any | None = None
    id: str = ""  # UNIQUE ID — backend generates, frontend uses for accept/reject
    # Lifecycle: pending (previewed in working_json) -> accepted | rejected.
    # failed = proposed but did not resolve against the JSON (never applied).
    status: DiffStatus = "pending"
    failure_reason: str | None = None
    # Review job / batch that produced this diff (ADR-0026).
    job_id: str | None = None
    batch_no: int | None = None


class ValidationErrorItem(BaseModel):
    """One validation error with optional JSON Pointer path."""

    path: str | None = None
    message: str


class Error(BaseModel):
    """Wire contract for all error responses (ADR-0007)."""

    error: str
    hint: str | None = None


class CreateJobRequest(BaseModel):
    """Body for POST /api/sessions/{id}/jobs (spec: CreateJobRequest)."""

    scope_path: str | None = None
    instruction: str = Field(min_length=1, max_length=4_000)
    source_turn_id: str | None = None


class NextBatchRequest(BaseModel):
    """Optional body for POST .../jobs/{id}/next (spec: NextBatchRequest).

    `guidance` answers the question of a held batch (one of its options or
    free text); it is added to the job's instruction before the batch runs.
    """

    guidance: str | None = Field(default=None, min_length=1, max_length=1_000)


class JobBatch(BaseModel):
    """Summary of one finished review batch (spec: JobBatch)."""

    batch_no: int
    start: int
    end: int
    diffs: int
    failed: int
    explanation: str = ""


JobStatus = Literal["ready", "running", "done", "failed", "cancelled"]


class Job(BaseModel):
    """Client-driven whole-document review (spec: Job, ADR-0026)."""

    id: str
    status: JobStatus
    scope_path: str
    instruction: str
    source_turn_id: str | None = None
    cursor: int
    total: int
    batches_done: int
    batch_count: int | None = None
    diffs_pending: int = 0
    eta_s: int | None = None
    error: str | None = None
    held: str | None = None
    question: dict[str, Any] | None = None
    batches: list[JobBatch] = []
    created_at: datetime | None = None
    updated_at: datetime | None = None


# -- Request / Response Wrappers --


class CreateSessionRequest(BaseModel):
    name: str


class SeedFromTemplateRequest(BaseModel):
    """Open-in-Workspace payload from a static template page (ADR-0020).

    `json` (wire) maps to `json_doc` to avoid clashing with BaseModel.json().
    """

    templateSlug: str = Field(..., max_length=200)
    templateTitle: str | None = None
    json_doc: dict[str, Any] = Field(..., alias="json")
    starterPrompts: list[str] = Field(default_factory=list, max_length=8)

    model_config = {"populate_by_name": True}


class SessionResponse(Session):
    """Full session state returned by GET and POST endpoints."""

    # Transient: only populated by POST /api/sessions/from-template so the
    # studio can render starter-prompt chips. Not persisted session state.
    starter_prompts: list[str] = Field(default_factory=list)


class CreateVersionRequest(BaseModel):
    label: str
    json_data: dict[str, Any]


class SelectVersionRequest(BaseModel):
    """Request body for POST /api/sessions/{id}/versions/select."""

    versionId: str


class ChatRequest(BaseModel):
    # History is server-authoritative: never accepted from the client here.
    session_id: str
    working_json: dict[str, Any]
    message: str


class UploadResponse(BaseModel):
    session_id: str
    parsed_json: dict[str, Any]
    schema_summary: SchemaSummary | None = None


class SchemaSummary(BaseModel):
    top_level_keys: list[str]
    nested_depth: int
    array_lengths: dict[str, int] = {}


class ValidateRequest(BaseModel):
    json_data: dict[str, Any]


class ValidateResponse(BaseModel):
    valid: bool
    errors: list[ValidationErrorItem] = []


class DiffAcceptResponse(BaseModel):
    success: bool
    working_json: dict[str, Any]
    baseline_json: dict[str, Any] = {}
    diffs: list[DiffEntry] = []
    validation_passed: bool = True


class DiffRejectResponse(BaseModel):
    success: bool
    working_json: dict[str, Any]
    baseline_json: dict[str, Any] = {}


class RestoreVersionsRequest(BaseModel):
    """Request body for POST /api/sessions/{id}/versions/restore.

    Snapshots come from the browser's IndexedDB cache after a backend
    restart; ids, labels, parent chains, and timestamps are preserved.
    """

    versions: list[VersionSnapshot]
    working_json: dict[str, Any] | None = None
    baseline_json: dict[str, Any] | None = None
    active_version_id: str | None = None
    # Mirrored chat thread (with diff statuses). The only path where
    # client-held history enters the server.
    conversation_history: list[ChatTurn] | None = None


class QuotaErrorDetail(BaseModel):
    """Structured 402/429 detail body (spec: QuotaError, ADR-0015)."""

    error: str
    hint: str | None = None
    login_available: bool
    retry_after: int | None = None


class CreditsInfo(BaseModel):
    monthly_limit: int
    used: float
    remaining: float
    billing_cycle_start: str


class UserProfile(BaseModel):
    """Response body for GET /api/me (spec: UserProfile, ADR-0015)."""

    id: str
    email: str | None = None
    name: str | None = None
    picture: str | None = None
    plan: str
    credits: CreditsInfo
    per_minute_token_limit: int


# -- Workspaces (ADR-0018) --


class WorkspaceSummary(BaseModel):
    """List/response shape for a workspace (spec: WorkspaceSummary)."""

    id: str
    name: str
    is_default: bool
    document_count: int
    updated_at: datetime


class CreateWorkspaceRequest(BaseModel):
    """Body for POST /api/workspaces and PATCH /api/workspaces/{id}."""

    name: str = Field(min_length=1, max_length=100)


class RenameJsonRequest(BaseModel):
    """Body for PATCH .../jsons/{documentId} (tag rename)."""

    tag: str = Field(min_length=1, max_length=100)


class JsonDocumentSummary(BaseModel):
    """List/response shape for a document (spec: JsonDocumentSummary)."""

    id: str
    tag: str
    version_count: int
    latest_version_number: int
    updated_at: datetime


class WorkspaceJsonVersion(BaseModel):
    """One persisted snapshot (spec: WorkspaceJsonVersion)."""

    id: str
    version_number: int
    label: str | None = None
    content: dict[str, Any]
    created_at: datetime


class JsonDocumentDetail(BaseModel):
    """GET .../jsons/{documentId} — versions ordered by version_number."""

    id: str
    tag: str
    versions: list[WorkspaceJsonVersion]


class NewVersionPayload(BaseModel):
    """One snapshot to persist (spec: NewVersionPayload)."""

    label: str | None = None
    content: dict[str, Any]


class SaveJsonRequest(BaseModel):
    """Body for POST .../jsons — bulk save of a new document."""

    tag: str = Field(min_length=1, max_length=100)
    versions: list[NewVersionPayload] = Field(min_length=1, max_length=5)


class AppendVersionsRequest(BaseModel):
    """Body for POST .../jsons/{documentId}/versions — append-only."""

    versions: list[NewVersionPayload] = Field(min_length=1)
