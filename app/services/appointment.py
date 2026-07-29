"""Plain-SQL queries for slots and appointments."""

from collections.abc import Sequence
from datetime import date, time

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.services import audit

# A slot is free when it is AVAILABLE, or HELD for a request whose hold has run out.
# Nothing clears run-out holds; every query treats them as free instead, so no background job is needed.
FREE = "(s.status = 'AVAILABLE' OR (s.status = 'HELD' AND s.held_until <= now()))"


def list_upcoming_slots(db: Session, time_zone: str, limit: int = 200) -> Sequence[RowMapping]:
    """Slots that have not started yet, soonest first, with start times in the hospital time zone."""
    return db.execute(
        text(
            "SELECT s.id, s.status, s.start_time AT TIME ZONE :tz AS starts_at, "
            "       d.full_name AS doctor, dep.name AS department "
            "FROM appointment_slots s "
            "JOIN doctors d ON d.id = s.doctor_id "
            "JOIN departments dep ON dep.id = d.department_id "
            "WHERE s.start_time >= now() "
            "ORDER BY s.start_time, s.id LIMIT :limit"
        ),
        {"tz": time_zone, "limit": limit},
    ).mappings().all()


def search_free_slots(
    db: Session,
    *,
    department_id: int,
    patient_id: int,
    date_from: date,
    date_to: date,
    time_zone: str,
    earliest: time = time.min,
    latest: time = time.max,
    limit: int = 10,
) -> Sequence[RowMapping]:
    """Free slots in a department from date_from to date_to (hospital time, both days included), soonest first.

    A slot is found when it is free (see FREE), has not started, its doctor is active, and it leaves at
    least 15 minutes between it and every confirmed visit this patient already has.
    Only slots starting at or after `earliest` and before `latest` (hospital time) are found:
    a morning is latest=12:00, an afternoon earliest=12:00.
    `starts_at` is in the hospital time zone. The dates are not checked here; the caller does that.
    """
    return db.execute(
        text(
            "SELECT s.id, s.start_time AT TIME ZONE :tz AS starts_at, d.full_name AS doctor "
            "FROM appointment_slots s "
            "JOIN doctors d ON d.id = s.doctor_id "
            "WHERE d.department_id = :department_id AND d.active "
            f"  AND {FREE} AND s.start_time > now() "
            "  AND (s.start_time AT TIME ZONE :tz)::date BETWEEN :date_from AND :date_to "
            "  AND (s.start_time AT TIME ZONE :tz)::time >= :earliest "
            "  AND (s.start_time AT TIME ZONE :tz)::time < :latest "
            "  AND NOT EXISTS ( "
            "    SELECT 1 FROM appointments a "
            "    JOIN appointment_slots taken ON taken.id = a.slot_id "
            "    WHERE a.patient_id = :patient_id AND a.status = 'CONFIRMED' "
            "      AND taken.start_time < s.end_time + interval '15 minutes' "
            "      AND taken.end_time > s.start_time - interval '15 minutes'"
            "  ) "
            "ORDER BY s.start_time, s.id LIMIT :limit"
        ),
        {
            "tz": time_zone,
            "department_id": department_id,
            "patient_id": patient_id,
            "date_from": date_from,
            "date_to": date_to,
            "earliest": earliest,
            "latest": latest,
            "limit": limit,
        },
    ).mappings().all()


def hold_slots(db: Session, run: RowMapping, slot_ids: list[int], minutes: int) -> list[int]:
    """Hold these slots for the run for `minutes`, so nobody else is offered them meanwhile. Does not commit.

    Only slots that are still free are held: one taken since the search is skipped. Returns the ids
    held, in the order given. Each held slot gets a slot.hold audit event.
    """
    rows = db.execute(
        text(
            "UPDATE appointment_slots s SET status = 'HELD', held_by_run_id = :run_id, "
            "  held_until = now() + :minutes * interval '1 minute' "
            f"WHERE s.id = ANY(:slot_ids) AND {FREE} "
            "RETURNING s.id, s.held_until"
        ),
        {"run_id": run["id"], "minutes": minutes, "slot_ids": slot_ids},
    ).all()
    held_until = {row.id: row.held_until for row in rows}
    held = [slot_id for slot_id in slot_ids if slot_id in held_until]
    for slot_id in held:
        audit.record(
            db,
            actor_user_id=run["created_by"],
            actor_agent="appointment",
            action="slot.hold",
            entity_type="slot",
            entity_id=slot_id,
            workflow_run_id=run["id"],
            metadata={"held_until": held_until[slot_id].isoformat()},
        )
    return held


def list_offered_slots(db: Session, run_id: int, slot_ids: list[int], time_zone: str) -> list[RowMapping]:
    """Of the slots offered to a request, those it can still book, in the order offered.

    A slot counts when it is still held for this request, or free again because its hold ran out and
    nobody took it. One booked or held for someone else since, or already started, is left out.
    `starts_at` is in the hospital time zone.
    """
    rows = db.execute(
        text(
            "SELECT s.id, s.start_time AT TIME ZONE :tz AS starts_at, d.full_name AS doctor "
            "FROM appointment_slots s "
            "JOIN doctors d ON d.id = s.doctor_id "
            "WHERE s.id = ANY(:slot_ids) AND s.start_time > now() "
            f"  AND ((s.status = 'HELD' AND s.held_by_run_id = :run_id) OR {FREE})"
        ),
        {"tz": time_zone, "slot_ids": slot_ids, "run_id": run_id},
    ).mappings().all()
    by_id = {row["id"]: row for row in rows}
    return [by_id[slot_id] for slot_id in slot_ids if slot_id in by_id]


def list_patient_visits(db: Session, patient_id: int) -> Sequence[RowMapping]:
    """One patient's appointments, oldest first: department, visit type, status and date. No free text."""
    return db.execute(
        text(
            "SELECT dep.code AS department, a.visit_type, a.status, s.start_time::date AS date "
            "FROM appointments a "
            "JOIN departments dep ON dep.id = a.department_id "
            "JOIN appointment_slots s ON s.id = a.slot_id "
            "WHERE a.patient_id = :patient_id "
            "ORDER BY s.start_time, a.id"
        ),
        {"patient_id": patient_id},
    ).mappings().all()
