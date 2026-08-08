"""The appointment agent: finds free times for a routed request, offers up to 3 to the patient, and books
the one they pick.

offer_slots: the LLM reads the patient's words ("tomorrow after 3 pm"), searches with the search_slots tool,
then answers with a SlotOffer. Code then checks that answer: only times the tool really found are kept,
and code, not the LLM, decides whether they fall on the days the patient asked for.
book_slot: the request pauses until the patient picks one of the times, then code books it. No LLM.
"""

import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.agents.appointment.prompt import PROMPT_VERSION, build_prompt
from app.agents.appointment.schema import SlotOffer
from app.config import Settings
from app.graph.state import RequestState, WorkflowContext
from app.llm.client import make_model
from app.llm.mask import mask
from app.llm.tools import call_with_tools
from app.services.appointment import book_offered_slot, get_booking
from app.tools.appointment import make_appointment_tools

log = logging.getLogger(__name__)

MAX_OFFERED = 3


def offer_slots(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """Ask the LLM which free times to offer, then check its answer against what the tool found."""
    db, settings = runtime.context.db, runtime.context.settings
    llm_meta = {"model": settings.llm_model, "prompt_version": PROMPT_VERSION}
    today = datetime.now(ZoneInfo(settings.hospital_tz)).date()  # the hospital's date, wherever the server is
    found = {}
    tools = make_appointment_tools(
        db, settings, patient_id=state["patient_id"], department_id=state["routing"]["department_id"],
        today=today, found=found,
    )
    try:
        offer, tool_calls, tokens = ask_llm(mask(state["request_text"], state["patient_name"]), tools, settings, today)
    except Exception as error:  # No API key, a timeout, OpenRouter down, or an answer that doesn't fit the form.
        log.exception("The appointment LLM failed for run %s", state["run_id"])
        appointment = {"result": "FAILED", "reason": "The appointment agent could not run, so a person needs to book this."}
        return {"appointment": appointment, "llm_meta": llm_meta | {"error": type(error).__name__}}

    return {"appointment": check_offer(offer, found), "tool_calls": tool_calls, "llm_meta": llm_meta | tokens}


def check_offer(offer: SlotOffer, found: dict[int, dict]) -> dict:
    """Never trust the LLM blindly: keep only times search_slots found, and work out if they match the days asked for."""
    slot_ids = [slot_id for slot_id in dict.fromkeys(offer.slot_ids) if slot_id in found][:MAX_OFFERED]
    if not slot_ids:
        return {"result": "NO_SLOTS", "reason": offer.reason}

    asked_from = offer.asked_from
    asked_to = offer.asked_to or asked_from
    days = [date.fromisoformat(found[slot_id]["date"]) for slot_id in slot_ids]
    exact_match = asked_from is None or all(asked_from <= day <= asked_to for day in days)
    return {
        "result": "OFFERED",
        "slot_ids": slot_ids,
        "asked_from": asked_from.isoformat() if asked_from else None,
        "asked_to": asked_to.isoformat() if asked_to else None,
        "exact_match": exact_match,
        "reason": offer.reason,
    }


def book_slot(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """Wait for the patient to pick one of the times offered, then book it.

    The request pauses at interrupt(), with its state saved, until the patient's pick resumes it with the
    slot id. Resuming runs this node again from the start, so nothing comes before interrupt().
    Booked: the result is BOOKED, with appointment_id and visit_date (YYYY-MM-DD, hospital time).
    Taken since the patient saw it: the result stays OFFERED, with taken_slot_id, and the request waits again.
    """
    slot_id = interrupt({"offered_slot_ids": state["appointment"]["slot_ids"]})
    db, settings = runtime.context.db, runtime.context.settings
    appointment_id = book_offered_slot(db, state["run_id"], slot_id)
    if appointment_id is None:
        return {"appointment": state["appointment"] | {"taken_slot_id": slot_id}}
    visit_date = get_booking(db, state["run_id"], settings.hospital_tz)["starts_at"].date()
    booked = {"result": "BOOKED", "appointment_id": appointment_id, "visit_date": visit_date.isoformat()}
    return {"appointment": state["appointment"] | booked}


def ask_llm(masked_text: str, tools: list[BaseTool], settings: Settings, today: date) -> tuple[SlotOffer, list[dict], dict]:
    """The LLM's offer for an already masked request, the tools it called, and the tokens it used."""
    # tool_choice="any": every reply must call a tool, and SlotOffer counts as one.
    model = make_model(settings).bind_tools([*tools, SlotOffer], tool_choice="any")
    return call_with_tools(model, build_prompt(today, settings.booking_horizon_days), masked_text, tools, SlotOffer)
