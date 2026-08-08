"""Runs a request through the workflow graph, saves each step, then saves the outcome.

A booking pauses once times are offered, with the run's state saved by the checkpointer, and the patient's
pick resumes it (resume_request). Each attempt saves its own state (thread "<run id>:<attempt>"), so a retry
starts over; it is deleted once the run stops for good.
If anything unexpected goes wrong, the run is marked FAILED, so it never stays RUNNING; staff can retry it.
"""

import logging
import time

from langgraph.types import Command
from sqlalchemy import RowMapping
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.graph.builder import build_graph
from app.graph.checkpointer import open_checkpointer
from app.graph.state import WorkflowContext
from app.services import appointment, audit, escalation, workflow

log = logging.getLogger(__name__)

# Which agent each graph node belongs to, for the timeline.
AGENTS = {
    "safety_intake": "safety",
    "coordinator": "coordinator",
    "route_request": "routing",
    "check_documents": "documents",
    "offer_slots": "appointment",
    "book_slot": "appointment",
    "check_status": "status",
}


class NothingToResume(Exception):
    """The run has no saved pause to resume, such as a request left waiting from before pauses were saved."""


def run_request(session_factory: sessionmaker[Session], settings: Settings, run_id: int) -> None:
    """Run the workflow for one saved request, from the start.

    Runs as a background task after the patient's request is saved, or after staff press Retry,
    so it opens its own database session.
    """
    _run_safely(session_factory, settings, run_id, slot_id=None)


def resume_request(session_factory: sessionmaker[Session], settings: Settings, run_id: int, slot_id: int) -> None:
    """Carry on a run that paused for the patient's pick, with the time they picked: the appointment agent books it.

    Runs as a background task after the pick, so it opens its own database session.
    """
    _run_safely(session_factory, settings, run_id, slot_id=slot_id)


def _run_safely(session_factory: sessionmaker[Session], settings: Settings, run_id: int, slot_id: int | None) -> None:
    """Run the graph, from the start or resumed with a pick, and mark the run FAILED if anything unexpected goes wrong."""
    with session_factory() as db:
        steps_done = []
        try:
            _run(db, settings, run_id, slot_id, steps_done)
        except Exception as error:  # a bug, the database dropping out, anything the agents did not handle
            log.exception("Run %s failed", run_id)
            db.rollback()
            # Only the error's type and the last step that finished: an error's text can hold patient data.
            after = steps_done[-1] if steps_done else "the start"
            failure = {"code": type(error).__name__, "message": f"Stopped unexpectedly after {after}."}
            workflow.mark_failed(db, workflow.get_run(db, run_id), failure)
            db.commit()


def _run(db: Session, settings: Settings, run_id: int, slot_id: int | None, steps_done: list[str]) -> None:
    """Run the graph, saving each step as it finishes and adding its node to `steps_done`, then save the outcome.

    With `slot_id`, resume the run's saved pause with that pick; otherwise start from the beginning.
    """
    run = workflow.get_run(db, run_id)
    # Counts only, never the text. The attempt tells a retry's steps apart from earlier ones.
    input_summary = {"text_chars": len(run["request_text"]), "attempt": run["attempt"]}
    context = WorkflowContext(settings=settings, db=db)
    first_seq = workflow.next_seq(db, run_id)  # a retry or a resume carries on after the earlier steps
    thread_id = f"{run_id}:{run['attempt']}"  # each attempt saves its own state, so a retry starts over
    # How the run shows up in LangSmith: traces found by the run id the staff console shows, and the attempt.
    config = {
        "configurable": {"thread_id": thread_id},
        "run_name": "workflow",
        "metadata": {"run_id": run_id, "attempt": run["attempt"]},
    }

    with open_checkpointer(settings.database_url) as checkpointer:
        graph = build_graph(checkpointer)
        if slot_id is None:
            graph_input = {
                "run_id": run_id,
                "request_text": run["request_text"],
                "patient_id": run["patient_id"],
                "patient_name": run["patient"],
            }
        elif graph.get_state(config).next == ("book_slot",):
            graph_input = Command(resume=slot_id)
        else:
            raise NothingToResume

        started = time.perf_counter()
        # "updates" yields {node: what it returned} as each node finishes, and {"__interrupt__": ...} on a pause.
        # The state is saved only when the run stops: only a pause needs it, and a retry starts over anyway.
        updates = graph.stream(graph_input, config, context=context, stream_mode="updates", durability="exit")
        for seq, update in enumerate(updates, start=first_seq):
            [(node, output)] = update.items()
            latency_ms = round((time.perf_counter() - started) * 1000)
            if node == "__interrupt__":  # the booking step waits for the patient's pick
                node, outcome, step_output, llm_meta, tool_calls = "book_slot", "INTERRUPTED", output[0].value, None, []
            else:
                # The LLM details and tool calls have their own columns; the rest is the step's output.
                step_output = {key: value for key, value in output.items() if key not in ("llm_meta", "tool_calls")}
                llm_meta = output.get("llm_meta")
                outcome = "FAILED" if llm_meta and "error" in llm_meta else "OK"
                tool_calls = output.get("tool_calls", [])
            workflow.add_step(
                db, run_id, seq=seq, agent=AGENTS[node], node=node, outcome=outcome,
                input_summary=input_summary, output=step_output,
                tool_calls=tool_calls, llm_meta=llm_meta, latency_ms=latency_ms,
            )
            steps_done.append(node)
            started = time.perf_counter()

        # The whole state, saved by the checkpointer: on a resume, more than this pass's updates.
        _save_outcome(db, run, graph.get_state(config).values, settings, resumed=slot_id is not None)
        if workflow.get_run(db, run_id)["status"] != "WAITING_PATIENT_INPUT":
            checkpointer.delete_thread(thread_id)  # only a run waiting for the patient needs its saved state


def _save_outcome(db: Session, run: RowMapping, state: dict, settings: Settings, resumed: bool) -> None:
    """Emergency or not checked: hand to staff. Clinical question: decline. Status question: save what the status
    agent found. Any other request: save the plan's results."""
    safety = state["safety"]
    category = safety["category"]
    if category in ("EMERGENCY", "UNCHECKED"):
        # An unchecked request might be an emergency too, so a person looks at it soon.
        escalation_type, priority = ("EMERGENCY", "URGENT") if category == "EMERGENCY" else ("SYSTEM_FAILURE", "HIGH")
        _escalate(db, run, escalation_type, priority, safety["reason"], agent="safety", snapshot={"safety": category})
    elif category == "CLINICAL_ADVICE":
        # Declined: the patient is asked to book a visit instead. Nobody needs to follow up.
        audit.record(
            db,
            actor_user_id=run["created_by"],
            actor_agent="safety",
            action="safety.blocked_input",
            entity_type="workflow_run",
            entity_id=run["id"],
            workflow_run_id=run["id"],
            metadata={"source": safety["source"], "rule_id": safety["rule_id"]},
        )
        workflow.set_status(
            db, run, "COMPLETED", current_step="declined", agent="safety",
            snapshot={"safety": category, "rule_id": safety["rule_id"]},
        )
    elif state["coordinator"]["result"] == "FAILED":
        reason = state["coordinator"]["reason"]
        _escalate(db, run, "SYSTEM_FAILURE", "NORMAL", reason, agent="coordinator", snapshot={"safety": "ADMIN"})
    else:
        workflow.set_intent(db, run["id"], state["coordinator"]["intent"])
        if state["coordinator"]["intent"] == "STATUS":
            _save_status(db, run, state["status"])
        else:
            _save_routing(db, run, state, settings, resumed)
    db.commit()


def _save_status(db: Session, run: RowMapping, status: dict) -> None:
    """Found or not: finish, with the visits and requests to show. Failed: a person answers the question."""
    if status["result"] == "FAILED":
        _escalate(db, run, "SYSTEM_FAILURE", "NORMAL", status["reason"], agent="status", snapshot={"safety": "ADMIN"})
        return
    snapshot = {
        "safety": "ADMIN",
        "status_visit_ids": status["visit_ids"],
        "status_request_ids": status["request_ids"],
        "nothing_matched": status["result"] == "NOTHING_MATCHED",
    }
    workflow.set_status(db, run, "COMPLETED", current_step="answered", agent="status", snapshot=snapshot)


def _save_routing(db: Session, run: RowMapping, state: dict, settings: Settings, resumed: bool) -> None:
    """Routed: save the department, the documents still needed and the times offered or booked, if the agents
    looked for them. Unsure or failed: a person routes it by hand."""
    routing = state["routing"]
    if routing["result"] == "ROUTED":
        workflow.set_department(db, run["id"], routing["department_id"])
        snapshot = {
            "safety": "ADMIN",
            "department": routing["department_name"],
            "visit_type": routing["visit_type"],
            "changed_to_new": routing["changed_to_new"],
        }
        if "documents" in state:
            snapshot["missing_documents"] = state["documents"]["missing"]
        if "appointment" in state:
            _save_offer(db, run, state["appointment"], snapshot, settings, resumed)
        else:
            workflow.set_status(db, run, "COMPLETED", current_step="routed", agent="routing", snapshot=snapshot)
    elif routing["result"] == "LOW_CONFIDENCE":
        reason = f"Not sure which department. Best guess: {routing['department']} ({routing['confidence']:.0%})."
        _escalate(db, run, "LOW_CONFIDENCE", "NORMAL", reason, agent="routing", snapshot={"safety": "ADMIN"})
    else:
        _escalate(db, run, "SYSTEM_FAILURE", "NORMAL", routing["reason"], agent="routing", snapshot={"safety": "ADMIN"})


def _save_offer(db: Session, run: RowMapping, offer: dict, snapshot: dict, settings: Settings, resumed: bool) -> None:
    """Times found: hold them and wait for the patient to pick one. Booked: finish. The time picked was taken
    since (`resumed` with times still offered): wait for another pick. None free: finish and say so.
    Failed: a person books it by hand."""
    if offer["result"] == "FAILED":
        _escalate(db, run, "SYSTEM_FAILURE", "NORMAL", offer["reason"], agent="appointment", snapshot=snapshot)
        return
    if offer["result"] == "BOOKED":
        workflow.set_status(
            db, run, "COMPLETED", current_step="booked", agent="appointment",
            snapshot=run["snapshot"] | snapshot | {"appointment_id": offer["appointment_id"]},
        )
        return
    if offer["result"] == "OFFERED" and resumed:
        # The other times stay held as they are, and the page shows those still open.
        workflow.set_status(
            db, run, "WAITING_PATIENT_INPUT", current_step="choose_slot", agent="appointment", snapshot=run["snapshot"]
        )
        return

    held = []
    if offer["result"] == "OFFERED":
        # Saved with the new status below, in one commit. A time taken since the search is not held.
        held = appointment.hold_slots(db, run, offer["slot_ids"], settings.slot_hold_minutes)
    if held:
        workflow.set_status(
            db, run, "WAITING_PATIENT_INPUT", current_step="choose_slot", agent="appointment",
            snapshot=snapshot | {
                "offered_slot_ids": held,
                "asked_from": offer["asked_from"],
                "asked_to": offer["asked_to"],
                "exact_match": offer["exact_match"],
            },
        )
    else:
        workflow.set_status(
            db, run, "COMPLETED", current_step="no_slots", agent="appointment", snapshot=snapshot | {"no_slots": True}
        )


def _escalate(
    db: Session, run: RowMapping, escalation_type: str, priority: str, reason: str, *, agent: str, snapshot: dict
) -> None:
    """Hand the run to staff: open a case and mark the run ESCALATED."""
    escalation_id = escalation.open_escalation(
        db, run, escalation_type=escalation_type, priority=priority, reason=reason, agent=agent
    )
    workflow.set_status(
        db, run, "ESCALATED", current_step="escalate", agent=agent, snapshot=snapshot | {"escalation_id": escalation_id}
    )
