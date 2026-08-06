"""The coordinator: the hub that hands an ordinary request to the agents it needs, one at a time.

Every agent reports back here. Each time, the LLM reads what the agents have reported so far and picks
the next agent, or says the request is done. Code checks each pick (check_turn): a status question goes
to the status agent first and every other request is routed first, each agent runs at most once, so the
request can't loop, and an agent the intent doesn't need never runs. The coordinator stops early, without
asking the LLM, when routing hands the request to a person.
"""

import logging

from langgraph.runtime import Runtime

from app.agents.coordinator.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from app.agents.coordinator.schema import CoordinatorTurn
from app.config import Settings
from app.graph.state import RequestState, WorkflowContext
from app.llm.mask import mask
from app.llm.structured import ask_structured

log = logging.getLogger(__name__)


def coordinate(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """Ask the LLM which agent handles the request next, then check its pick."""
    routing = state.get("routing")
    if routing and routing["result"] != "ROUTED":
        return {"next_agent": "finish"}  # a person routes it by hand, so the other agents have nothing to go on

    settings = runtime.context.settings
    llm_meta = {"model": settings.llm_model, "prompt_version": PROMPT_VERSION}
    # The first turn's intent stands, so a later answer can't change which agents the request may use.
    first_intent = state["coordinator"]["intent"] if "coordinator" in state else None
    try:
        answer, tokens = ask_llm(mask(state["request_text"], state["patient_name"]), progress(state), first_intent, settings)
    except Exception as error:  # No API key, a timeout, OpenRouter down, or an answer that doesn't fit the form.
        log.exception("The coordinator LLM failed for run %s", state["run_id"])
        coordinator = {"result": "FAILED", "reason": "The coordinator could not run, so a person needs to handle this request."}
        return {"coordinator": coordinator, "next_agent": "finish", "llm_meta": llm_meta | {"error": type(error).__name__}}

    intent = first_intent or answer.intent
    done = {agent for agent in AGENTS if agent in state}
    coordinator = {"result": "DECIDED", "intent": intent, "picked": answer.next_agent, "reason": answer.reason}
    return {"coordinator": coordinator, "next_agent": check_turn(intent, answer.next_agent, done), "llm_meta": llm_meta | tokens}


# The agents the coordinator can hand a request to. Each saves its result in the state under its own name.
AGENTS = ("routing", "documents", "appointment", "status")
# The intents each agent is for.
NEEDED_FOR = {
    "routing": {"BOOK", "RESCHEDULE", "CANCEL", "DOCUMENTS_ONLY"},
    "documents": {"BOOK", "DOCUMENTS_ONLY"},
    "appointment": {"BOOK"},
    "status": {"STATUS"},
}


def check_turn(intent: str, picked: str, done: set[str]) -> str:
    """The agent that really runs next, given the one the LLM picked and the agents that already ran.

    A status question goes to the status agent first, and every other request is routed first. After that,
    finishing, an agent that already ran, or one the intent doesn't need all end the request.
    """
    first = "status" if intent == "STATUS" else "routing"
    if first not in done:
        return first
    if picked == "finish" or picked in done or intent not in NEEDED_FOR.get(picked, {intent}):
        return "finish"
    return picked


def progress(state: RequestState) -> str:
    """What the agents have reported so far, one line each, as codes only: never the patient's words,
    an id or an LLM's free text. Empty before any agent has reported."""
    lines = []
    if routing := state.get("routing"):
        line = f"routing: {routing['result']}"
        if routing["result"] == "ROUTED":
            line += f" to {routing['department_name']}, {routing['visit_type']} visit"
        lines.append(line)
    if documents := state.get("documents"):
        missing = [doc["document_type"] for doc in documents["missing"]]
        lines.append(f"documents: missing {', '.join(missing)}" if missing else "documents: nothing missing")
    if appointment := state.get("appointment"):
        line = f"appointment: {appointment['result']}"
        if appointment["result"] == "OFFERED":
            line += f" {len(appointment['slot_ids'])} times"
        lines.append(line)
    if status := state.get("status"):
        line = f"status: {status['result']}"
        if status["result"] == "FOUND":
            visits, requests = len(status["visit_ids"]), len(status["request_ids"])
            line += f" {visits} visit{'' if visits == 1 else 's'}, {requests} request{'' if requests == 1 else 's'}"
        lines.append(line)
    return "\n".join(lines)


def ask_llm(masked_text: str, reported: str, first_intent: str | None, settings: Settings) -> tuple[CoordinatorTurn, dict]:
    """The LLM's decision for this turn, and the tokens it used. Raises if it can't answer.

    `masked_text` is the already masked request; `reported` is what the agents have reported (see progress);
    `first_intent` is the intent the first turn decided, or None on the first turn.
    """
    message = f"Patient request:\n{masked_text}\n\nWhat the agents have reported so far:\n{reported or 'nothing yet'}"
    if first_intent:
        message += f"\n\nIntent decided on the first turn: {first_intent}"
    return ask_structured(settings, CoordinatorTurn, SYSTEM_PROMPT, message)
