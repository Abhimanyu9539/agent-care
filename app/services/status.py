"""Plain-SQL queries for status questions: what the status agent may pick from, and what the page shows.

The status agent picks from a patient's upcoming visits and the requests still waiting on someone. The
request page then reads the ones it picked, fresh, by id and only for the signed-in patient.
"""

from collections.abc import Sequence

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.services.appointment import FREE

# A visit with its time in the hospital time zone, its department, doctor and status.
VISITS = (
    "SELECT a.id, s.start_time AT TIME ZONE :tz AS starts_at, dep.name AS department, a.visit_type, "
    "       d.full_name AS doctor, a.status "
    "FROM appointments a "
    "JOIN patient_profiles p ON p.id = a.patient_id "
    "JOIN appointment_slots s ON s.id = a.slot_id "
    "JOIN doctors d ON d.id = a.doctor_id "
    "JOIN departments dep ON dep.id = a.department_id "
)

# A request still waiting on someone: running, failed (staff can retry it), with an open staff case,
# or offering times the patient can still book. A resolved case or times that have all gone mean it is
# finished, even though its status never changes.
STILL_OPEN = (
    "(r.status IN ('RUNNING', 'WAITING_APPROVAL', 'FAILED') "
    " OR (r.status = 'ESCALATED' AND EXISTS ( "
    "     SELECT 1 FROM escalations e WHERE e.workflow_run_id = r.id AND e.status = 'OPEN')) "
    " OR (r.status = 'WAITING_PATIENT_INPUT' AND EXISTS ( "
    "     SELECT 1 FROM appointment_slots s "
    "     WHERE s.id IN (SELECT jsonb_array_elements_text(r.snapshot->'offered_slot_ids')::bigint) "
    f"      AND s.start_time > now() AND ((s.status = 'HELD' AND s.held_by_run_id = r.id) OR {FREE}))))"
)


def list_upcoming_visits(db: Session, patient_id: int, time_zone: str, limit: int) -> Sequence[RowMapping]:
    """The patient's `limit` soonest upcoming visits. Cancelled ones and the old times of moved ones are left out."""
    return db.execute(
        text(
            f"{VISITS} WHERE a.patient_id = :patient_id AND a.status NOT IN ('CANCELLED', 'RESCHEDULED') "
            "AND s.start_time > now() ORDER BY s.start_time, a.id LIMIT :limit"
        ),
        {"tz": time_zone, "patient_id": patient_id, "limit": limit},
    ).mappings().all()


def list_open_requests(db: Session, patient_id: int, run_id: int, time_zone: str, limit: int) -> Sequence[RowMapping]:
    """The patient's `limit` newest requests still waiting on someone, except request `run_id` (the one asking).

    `department` is the department's name, or None before routing; `sent_on` is the day it was sent, in hospital time.
    """
    return db.execute(
        text(
            "SELECT r.id, r.intent, dep.name AS department, r.status, (r.created_at AT TIME ZONE :tz)::date AS sent_on "
            "FROM workflow_runs r LEFT JOIN departments dep ON dep.id = r.department_id "
            f"WHERE r.patient_id = :patient_id AND r.id <> :run_id AND {STILL_OPEN} "
            "ORDER BY r.created_at DESC, r.id DESC LIMIT :limit"
        ),
        {"tz": time_zone, "patient_id": patient_id, "run_id": run_id, "limit": limit},
    ).mappings().all()


def list_visits_by_ids(db: Session, user_id: int, visit_ids: list[int], time_zone: str) -> list[RowMapping]:
    """These visits, as they are now (any status), in the order given. Another patient's are left out."""
    rows = db.execute(
        text(f"{VISITS} WHERE a.id = ANY(:ids) AND p.user_id = :user_id"),
        {"tz": time_zone, "ids": visit_ids, "user_id": user_id},
    ).mappings().all()
    return _in_order(rows, visit_ids)


def list_requests_by_ids(db: Session, user_id: int, request_ids: list[int]) -> list[RowMapping]:
    """These requests, as they are now, in the order given, each with whether it is still open (`still_open`,
    the same rule as the candidates). Another patient's are left out."""
    rows = db.execute(
        text(
            f"SELECT r.id, r.intent, dep.name AS department, r.status, r.created_at, {STILL_OPEN} AS still_open "
            "FROM workflow_runs r "
            "JOIN patient_profiles p ON p.id = r.patient_id "
            "LEFT JOIN departments dep ON dep.id = r.department_id "
            "WHERE r.id = ANY(:ids) AND p.user_id = :user_id"
        ),
        {"ids": request_ids, "user_id": user_id},
    ).mappings().all()
    return _in_order(rows, request_ids)


def _in_order(rows: Sequence[RowMapping], ids: list[int]) -> list[RowMapping]:
    by_id = {row["id"]: row for row in rows}
    return [by_id[id_] for id_ in ids if id_ in by_id]
