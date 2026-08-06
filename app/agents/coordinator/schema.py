"""The coordinator's answer on each turn: what the patient wants, and which agent handles the request next."""

from typing import Literal

from pydantic import BaseModel, Field


class CoordinatorTurn(BaseModel):
    """Your decision for this turn: what the patient wants, and which agent handles the request next."""

    intent: Literal["BOOK", "RESCHEDULE", "CANCEL", "DOCUMENTS_ONLY", "STATUS"]
    # Only agents that exist can be named, or finish when the request needs nothing more.
    next_agent: Literal["routing", "documents", "appointment", "status", "finish"]
    reason: str = Field(description="One short sentence saying why, without any personal details.")
