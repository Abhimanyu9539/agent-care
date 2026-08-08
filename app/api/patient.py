"""Patient API. Every route here needs the PATIENT role."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import RowMapping
from sqlalchemy.orm import Session

from app.auth.deps import require_role
from app.db.session import get_db
from app.graph.runner import resume_request, run_request
from app.services.appointment import can_book, get_booking, list_offered_slots, list_patient_appointments
from app.services.document import FileTooLarge, UnsupportedFileType, check_file, list_request_documents, save_upload
from app.services.patient import create_request, get_request
from app.services.status import list_requests_by_ids, list_visits_by_ids
from app.services.workflow import resume_waiting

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
    `documents` are the files sent with it (id, filename, status, created_at), oldest first.
    `status_answer` is what an answered status question found, as it is now: `nothing_matched`, `visits`
    (id, starts_at in hospital time, department, visit_type, doctor, status) and `requests` (id, intent,
    department, status, created_at, still_open). None for any other request.

    Another patient's request gets the same 404 as a missing one, so the API never reveals which ids exist.
    """
    run = get_request(db, run_id, user["id"])
    if run is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    time_zone = request.app.state.settings.hospital_tz
    shown = dict(run)
    slot_ids = shown.pop("offered_slot_ids") or []
    visit_ids, request_ids = shown.pop("status_visit_ids"), shown.pop("status_request_ids")
    nothing_matched = shown.pop("nothing_matched")
    offered = []
    if run["status"] == "WAITING_PATIENT_INPUT":
        offered = list_offered_slots(db, run_id, slot_ids, time_zone)
    booking = get_booking(db, run_id, time_zone)
    status_answer = None
    if visit_ids is not None:  # read fresh, and only this patient's own
        status_answer = {
            "nothing_matched": nothing_matched,
            "visits": [dict(visit) for visit in list_visits_by_ids(db, user["id"], visit_ids, time_zone)],
            "requests": [dict(found) for found in list_requests_by_ids(db, user["id"], request_ids)],
        }
    return shown | {
        "offered_slots": [dict(slot) for slot in offered],
        "appointment": dict(booking) if booking else None,
        "documents": list_request_documents(db, run_id),
        "status_answer": status_answer,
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
def reply(run_id: int, request: Request, user: User, db: Db, body: SlotChoice, background: BackgroundTasks) -> dict:
    """Hand the time the patient picked to the paused workflow, whose appointment agent books it in the background.

    Returns at once, with the request RUNNING; the page shows the booking once it is saved.
    404 for someone else's request, 409 when the request isn't waiting for a time or the time can't be
    booked any more, 400 when the time wasn't one of those offered.
    """
    run = get_request(db, run_id, user["id"])
    if run is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    if run["status"] != "WAITING_PATIENT_INPUT":
        raise HTTPException(status_code=409, detail="This request isn't waiting for a time any more.")
    if body.slot_id not in (run["offered_slot_ids"] or []):
        raise HTTPException(status_code=400, detail="Please pick one of the times offered.")
    # Checked here, so the patient hears at once; the booking itself claims the time.
    if not can_book(db, run_id, body.slot_id):
        raise HTTPException(status_code=409, detail="That time was just taken. Please pick another.")
    if not resume_waiting(db, run_id, user["id"]):  # a second click got here first
        raise HTTPException(status_code=409, detail="This request isn't waiting for a time any more.")
    db.commit()
    settings = request.app.state.settings
    background.add_task(resume_request, request.app.state.session_factory, settings, run_id, body.slot_id)
    return {}


@router.post("/requests/{run_id}/documents", status_code=201)
def upload_document(run_id: int, request: Request, user: User, db: Db, file: UploadFile) -> dict:
    """Save a file the patient sent with this request. Returns {"id", "status"}: RECEIVED, or DUPLICATE when
    the patient already sent the same file.

    404 for someone else's request, 400 when the file is not a PDF, PNG or JPEG, 413 when it is over the limit.
    """
    if get_request(db, run_id, user["id"]) is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    settings = request.app.state.settings
    # At most one byte past the limit: enough to tell a file is too big without reading all of it.
    content = file.file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    try:
        mime_type = check_file(content, max_upload_mb=settings.max_upload_mb)
    except FileTooLarge:
        raise HTTPException(
            status_code=413, detail=f"Please send a file of at most {settings.max_upload_mb} MB."
        ) from None
    except UnsupportedFileType:
        raise HTTPException(status_code=400, detail="Please send a PDF, PNG or JPEG file.") from None
    document = save_upload(
        db,
        run_id=run_id,
        user_id=user["id"],
        filename=file.filename or "upload",
        content=content,
        mime_type=mime_type,
        upload_dir=settings.upload_dir,
    )
    db.commit()
    return document
