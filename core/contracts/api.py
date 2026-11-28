"""Founder-facing API request bodies (v1). Responses are documented by the
routes' response models and read models."""

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from core.contracts.approvals import StepUpAssertion


class NewProjectRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    business_line: str = Field(default="", max_length=120)
    # Stored verbatim (business-rules §2): no trimming, no normalisation.
    specification: str = Field(min_length=1, max_length=100_000)


class AmendmentRequest(BaseModel):
    specification: str = Field(min_length=1, max_length=100_000)


class ClarificationAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=10_000)


class QuestionRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4_000)
    project_id: uuid.UUID | None = None


class ControlRequest(BaseModel):
    target_type: Literal["task", "project", "department"]
    target_id: str = Field(min_length=1, max_length=100)
    action: Literal[
        "cancel", "retry", "note", "accept", "request_changes", "pause", "resume"
    ]
    text: str = Field(default="", max_length=4_000)


class ApprovalRejection(BaseModel):
    reason: str = Field(default="", max_length=4_000)


class MemoryEntryRequest(BaseModel):
    kind: Literal["department_knowledge", "lesson"]
    scope: Literal["department", "project"]
    scope_id: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=10_000)
    source: str = Field(min_length=1, max_length=500)


class MemoryReview(BaseModel):
    decision: Literal["approved", "rejected"]


class SetupCode(BaseModel):
    code: str = Field(min_length=8, max_length=200)


class StepUpRequest(BaseModel):
    action: Literal["passkey_add", "passkey_revoke", "recovery_codes"]
    target_id: uuid.UUID | None = None


class RegistrationOptionsRequest(BaseModel):
    # Needed when a full session adds a passkey; not in a setup/recovery session.
    step_up: StepUpAssertion | None = None


class RegistrationFinish(BaseModel):
    challenge_id: uuid.UUID
    credential: dict[str, Any]
    label: str = Field(default="passkey", max_length=80)


class StepUpOnly(BaseModel):
    step_up: StepUpAssertion | None = None


PushCategory = Literal["approval", "blocked", "budget", "health", "completion"]


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=10, max_length=100)


class PushSubscriptionRequest(BaseModel):
    """The browser's PushSubscription.toJSON(), plus the founder's choices."""

    endpoint: str = Field(min_length=10, max_length=1000)
    keys: PushKeys
    label: str = Field(default="", max_length=80)
    categories: list[PushCategory] = Field(
        default_factory=lambda: ["approval", "blocked", "budget", "health", "completion"]
    )


class PushCategoriesUpdate(BaseModel):
    categories: list[PushCategory]
