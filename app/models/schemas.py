
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class WorkflowName(str, Enum):
    CONTENT = "content"
    COMPETITOR = "competitor"
    OUTREACH = "outreach"
    KPI = "kpi"


class RunRequest(BaseModel):
    workflow: WorkflowName
    payload: dict[str, Any] = Field(default_factory=dict)


class Evidence(BaseModel):
    source: str
    title: str
    detail: str
    confidence: float = Field(ge=0, le=1)
    url: str | None = None
    observed_at: datetime | None = None


class Usage(BaseModel):
    provider: str = "unknown"
    model: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float | None = None
    cost_estimate_available: bool = False


class WorkflowResult(BaseModel):
    run_id: str
    workflow: WorkflowName
    status: str
    output: dict[str, Any]
    evidence: list[Evidence] = Field(default_factory=list)
    duration_ms: int
    created_at: datetime
    usage: Usage | None = None
    warnings: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    demo_mode: bool
    execution_mode: str = "redis_worker"


class ApprovalRequest(BaseModel):
    decision: str = Field(pattern="^(approved|rejected)$")
    note: str = Field(default="", max_length=1000)
    item_index: int | None = Field(default=None, ge=0, strict=True)

    # Deprecated compatibility field.
    # Never use this as the authenticated reviewer identity.
    reviewer: str | None = Field(default=None, max_length=100)


class ApprovalResponse(BaseModel):
    approval_id: str
    run_id: str
    decision: str
    reviewer: str
    note: str
    decided_at: datetime
    item_index: int | None = None


class RunListResponse(BaseModel):
    runs: list[WorkflowResult]
    total: int


class RunEvent(BaseModel):
    event: str
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class RunEventListResponse(BaseModel):
    run_id: str
    events: list[RunEvent] = Field(default_factory=list)
    total: int


class MetricResponse(BaseModel):
    workflow_runs_total: int
    workflow_runs_completed: int
    workflow_runs_failed: int
    workflow_approvals_total: int
    workflow_approvals_approved: int
    workflow_approvals_pending: int = 0
    workflow_runs_queued: int = 0
    workflow_runs_running: int = 0
