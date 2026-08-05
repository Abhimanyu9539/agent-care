"""The coordinator: the hub that hands an ordinary request to the agents it needs, one at a time.

On its first turn it asks the LLM for the patient's intent and a plan (which agents, in order).
Every agent reports back here; on later turns plain code hands the request to the next agent in the
plan, and finishes when none are left. The LLM is asked once, and each agent runs at most once,
so the request can't loop. Code checks the LLM's plan (check_plan), and stops early when routing
hands the request to a person.
"""

import logging

from langgraph.runtime import Runtime

from app.agents.coordinator.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from app.agents.coordinator.schema import CoordinatorPlan
from app.config import Settings
from app.graph.state import RequestState, WorkflowContext
from app.llm.mask import mask
from app.llm.structured import ask_structured

log = logging.getLogger(__name__)


def coordinate(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """First turn: plan with the LLM. Later turns: follow the plan, then finish."""
    if "coordinator" in state:
        routing = state.get("routing")
        if routing and routing["result"] != "ROUTED":
            return next_agent([])  # a person routes it by hand, so the other agents have nothing to go on
        return next_agent(state["plan"])

    settings = runtime.context.settings
    llm_meta = {"model": settings.llm_model, "prompt_version": PROMPT_VERSION}
    try:
        answer, tokens = ask_llm(mask(state["request_text"], state["patient_name"]), settings)
    except Exception as error:  # No API key, a timeout, OpenRouter down, or an answer that doesn't fit the form.
        log.exception("The coordinator LLM failed for run %s", state["run_id"])
        coordinator = {"result": "FAILED", "reason": "The coordinator could not run, so a person needs to handle this request."}
        return {"coordinator": coordinator, "next_agent": "finish", "plan": [], "llm_meta": llm_meta | {"error": type(error).__name__}}

    plan = check_plan(answer.intent, answer.plan)
    coordinator = {"result": "PLANNED", "intent": answer.intent, "plan": plan, "reason": answer.reason}
    return {"coordinator": coordinator, **next_agent(plan), "llm_meta": llm_meta | tokens}


# The order the agents always run in: documents before booking, so the patient sees what's missing
# while choosing a time.
ORDER = ["routing", "documents", "appointment"]
# The intents each agent is for. Routing is for every request.
NEEDED_FOR = {"documents": {"BOOK", "DOCUMENTS_ONLY"}, "appointment": {"BOOK"}}


def check_plan(intent: str, plan: list[str]) -> list[str]:
    """Never trust the LLM blindly: routing always runs first, the agents run once each in a fixed order,
    and an agent the intent doesn't need is dropped (only a booking needs free times, for now)."""
    wanted = {"routing", *plan}
    return [agent for agent in ORDER if agent in wanted and intent in NEEDED_FOR.get(agent, {intent})]


# The agents the coordinator can hand a request to. Each saves its result in the state under its own name.
AGENTS = ("routing", "documents", "appointment")


def check_turn(intent: str, picked: str, done: set[str]) -> str:
    """The agent that really runs next, given the one the LLM picked and the agents that already ran.

    Every request is routed first. After that, finishing, an agent that already ran, or one the intent
    doesn't need all end the request.
    """
    if "routing" not in done:
        return "routing"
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
    return "\n".join(lines)


def next_agent(plan: list[str]) -> dict:
    """Hand the request to the next agent in the plan, or finish when none are left."""
    if plan:
        return {"next_agent": plan[0], "plan": plan[1:]}
    return {"next_agent": "finish", "plan": []}


def ask_llm(masked_text: str, settings: Settings) -> tuple[CoordinatorPlan, dict]:
    """The LLM's plan for an already masked request, and the tokens it used. Raises if it can't answer."""
    return ask_structured(settings, CoordinatorPlan, SYSTEM_PROMPT, masked_text)
