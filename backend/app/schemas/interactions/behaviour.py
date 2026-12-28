from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, UUID4, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConsentChange(Input):
    enabled: StrictBool
    expected_version: UUID | None


class FeedbackChange(Input):
    state: Literal["none", "dismiss", "not_interested"]
    expected_version: UUID | None


class Observation(Input):
    event_id: UUID4
    entertainment_id: Annotated[int, Field(strict=True, ge=1, le=2147483647)]
    kind: Literal["detail_view", "recommendation_click", "impression"]


class Batch(Input):
    consent_version: UUID
    epoch: UUID
    proof: str | None = Field(None, min_length=1, max_length=2048)
    events: list[Observation] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def check_attribution(self):
        if any((event.kind == "detail_view") != (self.proof is None) for event in self.events):
            raise ValueError("Submit detail views separately from attributed actions")
        return self
