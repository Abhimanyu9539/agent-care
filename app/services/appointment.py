"""Plain-SQL queries for slots and appointments."""

from collections.abc import Sequence
from datetime import date, time

from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session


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

    A slot is free when it is AVAILABLE, has not started, its doctor is active, and it leaves at least
    15 minutes between it and every confirmed visit this patient already has.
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
            "  AND s.status = 'AVAILABLE' AND s.start_time > now() "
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
