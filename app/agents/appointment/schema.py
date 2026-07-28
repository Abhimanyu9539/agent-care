"""The appointment agent's final answer. The LLM gives it by calling SlotOffer as if it were a tool."""

from datetime import date

from pydantic import BaseModel, Field


class SlotOffer(BaseModel):
    """Your final answer: the times to offer the patient, best first, and the days they asked for."""

    slot_ids: list[int] = Field(
        description="Up to 3 slot_id values that search_slots returned, best first. Empty if nothing was free."
    )
    asked_from: date | None = Field(description="The first day the patient asked for. Empty if they named no day.")
    asked_to: date | None = Field(
        description="The last day the patient asked for: the same as asked_from for one day. Empty if they named no day."
    )
    reason: str = Field(description="One short sentence saying why, without any personal details.")
