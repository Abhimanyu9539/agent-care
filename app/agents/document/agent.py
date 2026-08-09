"""The documents agent: lists the documents a routed request's visit still needs.

For now this step is plain code, with no LLM: code decides what is missing, by comparing what the
department needs for this visit type with the documents the patient already has. Reading uploaded
files with the LLM comes later.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from langgraph.runtime import Runtime

from app.graph.state import RequestState, WorkflowContext
from app.services.document import list_missing_documents


def check_documents(state: RequestState, runtime: Runtime[WorkflowContext]) -> dict:
    """The mandatory documents the patient has no usable copy of, for the department and visit type routing chose.

    Once the visit is booked, age limits are counted back from the visit date; before that, from today.
    """
    db, settings = runtime.context.db, runtime.context.settings
    appointment = state.get("appointment", {})
    if appointment.get("result") == "BOOKED":
        on_date = date.fromisoformat(appointment["visit_date"])
    else:
        on_date = datetime.now(ZoneInfo(settings.hospital_tz)).date()  # the hospital's date, wherever the server is
    routing = state["routing"]
    missing = list_missing_documents(
        db,
        patient_id=state["patient_id"],
        department_id=routing["department_id"],
        visit_type=routing["visit_type"],
        on_date=on_date,
    )
    return {"documents": {"missing": missing}}
