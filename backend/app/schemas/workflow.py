"""Workflow API schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.models.enums import FeedbackType


class ApprovalDecision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    FEEDBACK_REQUIRED = "feedback_required"


class FeedbackInput(BaseModel):
    feedback_type: FeedbackType = FeedbackType.GENERAL
    feedback_text: str = Field(..., min_length=1)


class WorkflowStartResponse(BaseModel):
    workflow_run_id: str
    newsletter_id: str
    issue_number: int
    current_step: str | None = None
    approval_status: str | None = None
    publish_status: str | None = None
    paused: bool = False
    run_state: str | None = None


class StageView(BaseModel):
    key: str
    label: str
    state: str  # pending | active | done | failed | interrupted


class PublicationView(BaseModel):
    """Where an issue was published, with its public URL when known."""

    channel: str | None = None
    status: str | None = None  # published | failed | retrying | pending
    url: str | None = None  # Beehiiv web_url / LinkedIn post URL (real publishing only)
    simulated: bool = False
    external_id: str | None = None
    published_at: str | None = None
    error: str | None = None
    retry: dict | None = None  # queued automatic retry (status, attempt, next_attempt_at, ...)


class WorkflowStatusResponse(BaseModel):
    workflow_run_id: str
    newsletter_id: str | None = None
    current_step: str | None = None
    approval_status: str | None = None
    publish_status: str | None = None
    review_session_id: str | None = None
    errors: list[str] = []
    next: list[str] = []
    paused: bool = False
    run_state: str | None = None
    progress_percent: int = 0
    current_stage: str | None = None
    stages: list[StageView] = []
    publications: list[PublicationView] = []
    checkpointer: str | None = None  # postgres | sqlite | memory


class ReviewRequest(BaseModel):
    approval_status: ApprovalDecision
    feedback_items: list[FeedbackInput] = []


class WorkflowStateResponse(BaseModel):
    workflow_run_id: str
    state: dict[str, Any]


class WorkflowRunListItem(BaseModel):
    workflow_run_id: str
    newsletter_id: str | None = None
    issue_number: int | None = None
    title: str | None = None
    newsletter_status: str | None = None
    run_state: str | None = None
    publications: list[PublicationView] = []
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
