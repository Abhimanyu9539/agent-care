"""The status agent: finds the visits and requests a patient's status question is about.

Code gathers the patient's upcoming visits and the requests still waiting on someone. The LLM sees them as
codes only (never the patient's name, the text of their requests or any free text) and picks the ones the
question is about. Code keeps only ids it sent; when none are left, the page shows them all instead.
Answering never changes anything.
"""

import logging
from collections.abc import Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from langgraph.runtime import Runtime
from sqlalchemy import RowMapping

from app.agents.status.prompt import PROMPT_VERSION, build_prompt
from app.agents.status.schema import StatusMatches
from app.config import Settings
from app.graph.state import RequestState, WorkflowContext
from app.llm.mask import mask
from app.llm.structured import ask_structured
from app.services.status import list_open_requests, list_upcoming_visits

log = logging.getLogger(__name__)

# How many upcoming visits, and how many open requests, the LLM picks from: the soonest and the newest.
CANDIDATES = 20


def check_status(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """Ask the LLM which of the patient's upcoming visits and open requests the question is about, then check its answer."""
    db, settings = runtime.context.db, runtime.context.settings
    visits = list_upcoming_visits(db, state["patient_id"], settings.hospital_tz, CANDIDATES)
    requests = list_open_requests(db, state["patient_id"], state["run_id"], settings.hospital_tz, CANDIDATES)
    if not visits and not requests:  # nothing to pick from, so no need to ask
        reason = "The patient has no upcoming visits or open requests."
        return {"status": {"result": "NOTHING_MATCHED", "visit_ids": [], "request_ids": [], "reason": reason}}

    today = datetime.now(ZoneInfo(settings.hospital_tz)).date()  # the hospital's date, wherever the server is
    llm_meta = {"model": settings.llm_model, "prompt_version": PROMPT_VERSION}
    try:
        masked = mask(state["request_text"], state["patient_name"])
        answer, tokens = ask_llm(masked, candidate_lines(visits, requests), today, settings)
    except Exception as error:  # No API key, a timeout, OpenRouter down, or an answer that doesn't fit the form.
        log.exception("The status LLM failed for run %s", state["run_id"])
        status = {"result": "FAILED", "reason": "The status agent could not run, so a person needs to answer this question."}
        return {"status": status, "llm_meta": llm_meta | {"error": type(error).__name__}}

    return {"status": check_matches(answer, visits, requests), "llm_meta": llm_meta | tokens}


def candidate_lines(visits: Sequence[RowMapping], requests: Sequence[RowMapping]) -> str:
    """The visits and requests the LLM picks from, one line each, as codes only. Dates carry their weekday,
    so the LLM never has to work one out."""
    lines = [
        f"visit {v['id']}: {v['starts_at']:%a %Y-%m-%d %H:%M}, {v['department']}, {v['visit_type']}, {v['doctor']}, {v['status']}"
        for v in visits
    ]
    lines += [
        f"request {r['id']}: {r['intent'] or 'none'}, {r['department'] or 'none'}, {r['status']}, sent {r['sent_on']:%a %Y-%m-%d}"
        for r in requests
    ]
    return "\n".join(lines)


def check_matches(answer: StatusMatches, visits: Sequence[RowMapping], requests: Sequence[RowMapping]) -> dict:
    """Never trust the LLM blindly: keep only ids it was sent, once each, in the lists' order.

    When none are left, nothing matched, and the lists hold every visit and request it was sent.
    """
    visit_ids = [v["id"] for v in visits if v["id"] in answer.visit_ids]
    request_ids = [r["id"] for r in requests if r["id"] in answer.request_ids]
    if not visit_ids and not request_ids:
        return {
            "result": "NOTHING_MATCHED",
            "visit_ids": [v["id"] for v in visits],
            "request_ids": [r["id"] for r in requests],
            "reason": answer.reason,
        }
    return {"result": "FOUND", "visit_ids": visit_ids, "request_ids": request_ids, "reason": answer.reason}


def ask_llm(masked_text: str, candidates: str, today: date, settings: Settings) -> tuple[StatusMatches, dict]:
    """The LLM's picks for an already masked question, and the tokens it used. Raises if it can't answer."""
    message = f"Patient question:\n{masked_text}\n\nTheir upcoming visits and open requests:\n{candidates}"
    return ask_structured(settings, StatusMatches, build_prompt(today), message)
