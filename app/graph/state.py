"""What the workflow carries from step to step: the shared notebook every node reads and adds to.

Also what each run is given (its context): the settings and a database session.
"""

from dataclasses import dataclass
from typing import NotRequired, TypedDict

from sqlalchemy.orm import Session

from app.config import Settings


class RequestState(TypedDict):
    run_id: int
    request_text: str
    patient_id: int  # for the tools; never sent to the LLM
    patient_name: str  # only so it can be masked before the text goes to the LLM
    # Set by the safety step: {"category", "rule_id", "reason", "source": "rules" | "llm"}.
    # category is EMERGENCY, CLINICAL_ADVICE or ADMIN, or UNCHECKED when the LLM could not answer.
    safety: NotRequired[dict]
    # Set by each coordinator turn that asks the LLM: {"result": "DECIDED" | "FAILED", "reason", ...}.
    # When DECIDED: "intent" (the first turn's), and "picked" (the agent the LLM named; next_agent is what code let run).
    coordinator: NotRequired[dict]
    # The agent the coordinator hands the request to next, after code checked the LLM's pick ("finish" at the end).
    next_agent: NotRequired[str]
    # Set by the routing step: {"result": "ROUTED" | "LOW_CONFIDENCE" | "FAILED", "reason", ...}.
    # When ROUTED: "department_id", "department_name", "visit_type", and "changed_to_new" when the patient
    # asked for a follow-up but has never visited that department, so it became a new visit.
    routing: NotRequired[dict]
    # Set by the documents step: {"missing": [{"document_type", "max_age_days"}]}: the mandatory documents
    # the patient has no usable copy of.
    documents: NotRequired[dict]
    # Set by the appointment step: {"result": "OFFERED" | "NO_SLOTS" | "FAILED", "reason", ...}.
    # When OFFERED: "slot_ids" (up to 3, best first), "asked_from" and "asked_to" (the days the patient
    # asked for, as YYYY-MM-DD, or None), and "exact_match" (False when the times are on other days).
    # The booking step then makes it "BOOKED", adding "appointment_id" and "visit_date" (YYYY-MM-DD, hospital
    # time), or adds "taken_slot_id" when the time picked was taken since, and the result stays OFFERED.
    appointment: NotRequired[dict]
    # Set by the status step: {"result": "FOUND" | "NOTHING_MATCHED" | "FAILED", "reason", ...}.
    # When FOUND or NOTHING_MATCHED: "visit_ids" and "request_ids" to show the patient: the ones the question
    # is about, or every upcoming visit and open request it could pick from when NOTHING_MATCHED.
    status: NotRequired[dict]
    # Set by a step that called the LLM: {"model", "prompt_version", "tokens_in", "tokens_out"}, or "error".
    llm_meta: NotRequired[dict]
    # Set by a step whose LLM called tools: [{"tool", "args", "ok", "ms", "result_ref"}].
    tool_calls: NotRequired[list]


@dataclass
class WorkflowContext:
    settings: Settings
    db: Session
