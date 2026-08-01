"""Patient API. Every route here needs the PATIENT role."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import RowMapping
from sqlalchemy.orm import Session

from app.auth.deps import require_role
from app.db.session import get_db
from app.graph.runner import run_request
from app.services.appointment import book_offered_slot, get_booking, list_offered_slots, list_patient_appointments
from app.services.patient import create_request, get_request

patient_user = require_role("PATIENT")

router = APIRouter(prefix="/api/patient", dependencies=[Depends(patient_user)])

User = Annotated[RowMapping, Depends(patient_user)]
Db = Annotated[Session, Depends(get_db)]

MAX_REQUEST_CHARS = 2000


class NewRequest(BaseModel):
    request_text: str = ""


class SlotChoice(BaseModel):
    slot_id: int


@router.post("/requests", status_code=201)
def submit(request: Request, user: User, db: Db, body: NewRequest, background: BackgroundTasks) -> dict:
    """Save the request and start its workflow in the background. Returns its id at once."""
    request_text = body.request_text.strip()
    if not request_text:
        raise HTTPException(status_code=400, detail="Please describe what you need.")
    if len(request_text) > MAX_REQUEST_CHARS:
        raise HTTPException(
            status_code=400, detail=f"Please keep your request to at most {MAX_REQUEST_CHARS} characters."
        )
    run_id = create_request(db, user["id"], request_text)
    background.add_task(run_request, request.app.state.session_factory, request.app.state.settings, run_id)
    return {"id": run_id}


@router.get("/requests/{run_id}")
def show(run_id: int, request: Request, user: User, db: Db) -> dict:
    """One request and its status, with `offered_slots` (id, starts_at in hospital time, doctor): the times
    the patient can still pick, best first, while the request waits for them. Empty otherwise.
    `appointment` is the booking it made (id, starts_at, doctor, department, created_at), or None.

    Another patient's request gets the same 404 as a missing one, so the API never reveals which ids exist.
    """
    run = get_request(db, run_id, user["id"])
    if run is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    time_zone = request.app.state.settings.hospital_tz
    shown = dict(run)
    slot_ids = shown.pop("offered_slot_ids") or []
    offered = []
    if run["status"] == "WAITING_PATIENT_INPUT":
        offered = list_offered_slots(db, run_id, slot_ids, time_zone)
    booking = get_booking(db, run_id, time_zone)
    return shown | {
        "offered_slots": [dict(slot) for slot in offered],
        "appointment": dict(booking) if booking else None,
    }


@router.get("/appointments")
def appointments(request: Request, user: User, db: Db) -> dict:
    """The patient's appointments: `upcoming` (soonest first) and `past` (latest first). Each has id,
    starts_at (hospital time), status, visit_type, department and doctor. Cancelled visits and the old
    times of moved ones are left out.
    """
    upcoming, past = [], []
    for row in list_patient_appointments(db, user["id"], request.app.state.settings.hospital_tz):
        visit = dict(row)
        if visit.pop("upcoming"):
            upcoming.append(visit)
        else:
            past.insert(0, visit)  # latest first
    return {"upcoming": upcoming, "past": past}


@router.post("/requests/{run_id}/reply")
def reply(run_id: int, user: User, db: Db, body: SlotChoice) -> dict:
    """Book the time the patient picked from those offered, and finish the request. Returns the appointment id.

    404 for someone else's request, 409 when the request isn't waiting for a time or the time was just
    taken, 400 when the time wasn't one of those offered.
    """
    run = get_request(db, run_id, user["id"])
    if run is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    if run["status"] != "WAITING_PATIENT_INPUT":
        raise HTTPException(status_code=409, detail="This request isn't waiting for a time any more.")
    if body.slot_id not in (run["offered_slot_ids"] or []):
        raise HTTPException(status_code=400, detail="Please pick one of the times offered.")
    appointment_id = book_offered_slot(db, run_id, body.slot_id)
    if appointment_id is None:
        raise HTTPException(status_code=409, detail="That time was just taken. Please pick another.")
    return {"appointment_id": appointment_id}
