"""The routing agent: picks the department and the visit type for an ordinary request.

The LLM looks things up with tools, then answers with a RoutingVerdict. Code then checks that answer:
the department must exist and the confidence be high enough, or a person routes it instead.
A follow-up for a department the patient has never visited becomes a new visit.
"""

import logging

from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime

from app.agents.routing.prompt import PROMPT_VERSION, SYSTEM_PROMPT
from app.agents.routing.schema import RoutingVerdict
from app.config import Settings
from app.graph.state import RequestState, WorkflowContext
from app.llm.client import make_model
from app.llm.mask import mask
from app.llm.tools import call_with_tools
from app.services import appointment, department
from app.tools.routing import make_routing_tools

log = logging.getLogger(__name__)


def route_request(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """Ask the LLM where the request goes, then check its answer against the database."""
    db, settings = runtime.context.db, runtime.context.settings
    llm_meta = {"model": settings.llm_model, "prompt_version": PROMPT_VERSION}
    tools = make_routing_tools(db, state["patient_id"])
    try:
        verdict, tool_calls, tokens = ask_llm(mask(state["request_text"], state["patient_name"]), tools, settings)
    except Exception as error:  # No API key, a timeout, OpenRouter down, or an answer that doesn't fit the form.
        log.exception("The routing LLM failed for run %s", state["run_id"])
        routing = {"result": "FAILED", "reason": "The routing agent could not run, so a person needs to route this request."}
        return {"routing": routing, "llm_meta": llm_meta | {"error": type(error).__name__}}

    routing = check_verdict(
        verdict,
        department.list_departments(db),
        appointment.list_patient_visits(db, state["patient_id"]),
        settings.routing_confidence_threshold,
    )
    return {"routing": routing, "tool_calls": tool_calls, "llm_meta": llm_meta | tokens}


def check_verdict(verdict: RoutingVerdict, departments, visits, threshold: float) -> dict:
    """Never trust the LLM blindly: check its answer against the departments and the patient's visits."""
    routing = verdict.model_dump()
    found = next((d for d in departments if d["code"] == verdict.department), None)
    if found is None or verdict.confidence < threshold:
        return routing | {"result": "LOW_CONFIDENCE"}

    visited = any(v["department"] == found["code"] and v["status"] == "COMPLETED" for v in visits)
    changed_to_new = verdict.visit_type == "FOLLOW_UP" and not visited
    return routing | {
        "result": "ROUTED",
        "department_id": found["id"],
        "department_name": found["name"],
        "visit_type": "NEW" if changed_to_new else verdict.visit_type,
        "changed_to_new": changed_to_new,
    }


def ask_llm(masked_text: str, tools: list[BaseTool], settings: Settings) -> tuple[RoutingVerdict, list[dict], dict]:
    """The LLM's verdict on an already masked request, the tools it called, and the tokens it used."""
    # tool_choice="any": every reply must call a tool, and RoutingVerdict counts as one.
    model = make_model(settings).bind_tools([*tools, RoutingVerdict], tool_choice="any")
    return call_with_tools(model, SYSTEM_PROMPT, masked_text, tools, RoutingVerdict)
