"""The status agent's answer: which of the patient's visits and requests the question is about."""

from pydantic import BaseModel, Field


class StatusMatches(BaseModel):
    """The visits and requests the patient's question is about, from the lists you were given."""

    visit_ids: list[int]
    request_ids: list[int]
    reason: str = Field(description="One short sentence saying why, without any personal details.")
