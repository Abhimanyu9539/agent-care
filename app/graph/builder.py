"""The workflow as a LangGraph flowchart: nodes are steps, edges say which step comes next.

Safety runs first; only an ordinary (ADMIN) request goes on to the coordinator. The coordinator is the hub:
it hands the request to one agent at a time (routing, documents and appointment, or the status agent for
a status question), and every agent reports back to it, until it finishes.
When the appointment agent has offered times, the request pauses in its booking step until the patient
picks one; the pick resumes it there, and once the time is booked the agent reports back. The run's state
is saved by the checkpointer meanwhile.
Each run gets a WorkflowContext (settings and a database session), so nodes can reach the LLM and the tools.
Draw it as a PNG with `python -m app.graph.builder` (writes workflow_graph.png next to this file).
"""

from pathlib import Path

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.agents.appointment.agent import book_slot, offer_slots
from app.agents.coordinator.agent import coordinate
from app.agents.document.agent import check_documents
from app.agents.routing.agent import route_request
from app.agents.safety.agent import safety_intake
from app.agents.status.agent import check_status
from app.graph.state import RequestState, WorkflowContext

# The agents the coordinator can hand a request to, and their graph nodes.
WORKERS = {
    "routing": "route_request",
    "documents": "check_documents",
    "appointment": "offer_slots",
    "status": "check_status",
}


def after_safety(state: RequestState) -> str:
    return "coordinator" if state["safety"]["category"] == "ADMIN" else END


def after_coordinator(state: RequestState) -> str:
    return WORKERS.get(state["next_agent"], END)  # "finish" ends the run


def after_offer(state: RequestState) -> str:
    """Times offered: wait for the patient's pick. None found, or the agent failed: report back."""
    return "book_slot" if state["appointment"]["result"] == "OFFERED" else "coordinator"


def after_booking(state: RequestState) -> str:
    """Booked: report back. The time was taken since: wait for another pick."""
    return "coordinator" if state["appointment"]["result"] == "BOOKED" else "book_slot"


def build_graph(checkpointer: BaseCheckpointSaver | None = None):
    """The workflow graph. A run that pauses for the patient needs a checkpointer to save its state."""
    graph = StateGraph(RequestState, context_schema=WorkflowContext)
    graph.add_node("safety_intake", safety_intake)
    graph.add_node("coordinator", coordinate)
    graph.add_node("route_request", route_request)
    graph.add_node("check_documents", check_documents)
    graph.add_node("offer_slots", offer_slots)
    graph.add_node("book_slot", book_slot)
    graph.add_node("check_status", check_status)

    graph.add_edge(START, "safety_intake")
    graph.add_conditional_edges("safety_intake", after_safety, ["coordinator", END])
    graph.add_conditional_edges("coordinator", after_coordinator, [*WORKERS.values(), END])
    for node in ("route_request", "check_documents", "check_status"):
        graph.add_edge(node, "coordinator")  # every agent reports back to the coordinator
    # The appointment agent reports back once the time is booked, or straight away when it has nothing to offer.
    graph.add_conditional_edges("offer_slots", after_offer, ["book_slot", "coordinator"])
    graph.add_conditional_edges("book_slot", after_booking, ["coordinator", "book_slot"])

    return graph.compile(checkpointer=checkpointer)


GRAPH = build_graph()  # without a checkpointer: for drawing; each run builds its own


if __name__ == "__main__":
    # Rendered by the mermaid.ink web service (LangGraph's default); only node names are sent.
    png_file = Path(__file__).parent / "workflow_graph.png"
    GRAPH.get_graph().draw_mermaid_png(output_file_path=str(png_file))
    print(f"Wrote {png_file}")
