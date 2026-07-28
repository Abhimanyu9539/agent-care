"""Searching for free appointment slots (app/services/appointment.py).

Needs the database running with the tables created (see README). Each test adds its own departments,
doctors, slots and patients in one session that is rolled back afterwards, so nothing it adds is saved,
and the results never depend on the day the seed data was loaded.
"""

from collections.abc import Iterator
from datetime import date, datetime, time, timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.appointment import search_free_slots
from app.tools.appointment import check_dates, make_appointment_tools, spread_over_days

TZ = "Asia/Kolkata"
# A week ahead, so every test slot is in the future whatever the time of day.
DAY = date.today() + timedelta(days=7)
NEXT_DAY = DAY + timedelta(days=1)
# A fixed "today" for the tests that never reach the database.
TODAY = date(2026, 11, 20)


@pytest.fixture
def db(app: FastAPI) -> Iterator[Session]:
    """A session whose changes are all rolled back after the test."""
    session = app.state.session_factory()
    yield session
    session.rollback()
    session.close()


def _department(db: Session, code: str) -> int:
    return db.execute(
        text("INSERT INTO departments (code, name, description) VALUES (:code, :code, 'Test') RETURNING id"),
        {"code": code},
    ).scalar_one()


def _doctor(db: Session, department_id: int, name: str, active: bool = True) -> int:
    return db.execute(
        text("INSERT INTO doctors (department_id, full_name, active) VALUES (:dep, :name, :active) RETURNING id"),
        {"dep": department_id, "name": name, "active": active},
    ).scalar_one()


def _slot(db: Session, doctor_id: int, day: date, at: str, status: str = "AVAILABLE") -> int:
    """A 30-minute slot starting at `at` (such as "09:00"), hospital time, on `day`."""
    return db.execute(
        text(
            "INSERT INTO appointment_slots (doctor_id, start_time, end_time, status) "
            "VALUES (:doctor_id, (CAST(:day AS date) + CAST(:at AS time)) AT TIME ZONE :tz, "
            "        (CAST(:day AS date) + CAST(:at AS time) + interval '30 minutes') AT TIME ZONE :tz, :status) "
            "RETURNING id"
        ),
        {"doctor_id": doctor_id, "day": day, "at": at, "tz": TZ, "status": status},
    ).scalar_one()


def _patient(db: Session) -> int:
    """A walk-in patient: a profile with no user account."""
    return db.execute(
        text(
            "INSERT INTO patient_profiles (full_name, date_of_birth, phone) "
            "VALUES ('Test Patient', '1990-05-01', '+91 90000 99999') RETURNING id"
        )
    ).scalar_one()


def _appointment(db: Session, patient_id: int, doctor_id: int, slot_id: int, status: str) -> None:
    db.execute(
        text(
            "INSERT INTO appointments (patient_id, department_id, doctor_id, slot_id, status, visit_type, reason) "
            "SELECT :patient_id, department_id, id, :slot_id, :status, 'NEW', 'Test visit' "
            "FROM doctors WHERE id = :doctor_id"
        ),
        {"patient_id": patient_id, "doctor_id": doctor_id, "slot_id": slot_id, "status": status},
    )


def _ids(db: Session, department_id: int, patient_id: int, date_from: date = DAY, date_to: date = DAY, **options) -> list[int]:
    """The ids of the free slots found, in the order they came back."""
    rows = search_free_slots(
        db, department_id=department_id, patient_id=patient_id,
        date_from=date_from, date_to=date_to, time_zone=TZ, **options,
    )
    return [row["id"] for row in rows]


def test_finds_the_departments_free_slots_soonest_first(db: Session) -> None:
    department, other_department = _department(db, "test-a"), _department(db, "test-b")
    doctor = _doctor(db, department, "Dr. Test")
    ten = _slot(db, doctor, DAY, "10:00")
    nine = _slot(db, doctor, DAY, "09:00")
    _slot(db, _doctor(db, other_department, "Dr. Elsewhere"), DAY, "09:00")
    patient = _patient(db)

    rows = search_free_slots(
        db, department_id=department, patient_id=patient, date_from=DAY, date_to=DAY, time_zone=TZ
    )

    assert [row["id"] for row in rows] == [nine, ten]
    assert rows[0]["starts_at"] == datetime(DAY.year, DAY.month, DAY.day, 9, 0)  # hospital time, not UTC
    assert rows[0]["doctor"] == "Dr. Test"
    assert _ids(db, department, patient, limit=1) == [nine]


def test_skips_slots_that_cannot_be_booked(db: Session) -> None:
    department = _department(db, "test-a")
    doctor = _doctor(db, department, "Dr. Test")
    free = _slot(db, doctor, DAY, "11:00")
    _slot(db, doctor, DAY, "09:00", status="BOOKED")
    _slot(db, doctor, DAY, "10:00", status="BLOCKED")
    _slot(db, _doctor(db, department, "Dr. Gone", active=False), DAY, "12:00")
    # Started an hour ago.
    db.execute(
        text(
            "INSERT INTO appointment_slots (doctor_id, start_time, end_time) "
            "VALUES (:doctor_id, now() - interval '1 hour', now() - interval '30 minutes')"
        ),
        {"doctor_id": doctor},
    )

    assert _ids(db, department, _patient(db), date_from=date.today() - timedelta(days=1)) == [free]


def test_keeps_to_the_dates_and_the_times(db: Session) -> None:
    department = _department(db, "test-a")
    doctor = _doctor(db, department, "Dr. Test")
    late_morning = _slot(db, doctor, DAY, "11:30")
    noon = _slot(db, doctor, DAY, "12:00")
    next_day = _slot(db, doctor, NEXT_DAY, "09:00")
    patient = _patient(db)

    assert _ids(db, department, patient) == [late_morning, noon]
    assert _ids(db, department, patient, date_to=NEXT_DAY) == [late_morning, noon, next_day]  # both days included
    # Times from `earliest` up to just before `latest`: a morning ends before 12:00, an afternoon starts at it.
    assert _ids(db, department, patient, latest=time(12, 0)) == [late_morning]
    assert _ids(db, department, patient, earliest=time(12, 0)) == [noon]
    empty_day = NEXT_DAY + timedelta(days=1)
    assert _ids(db, department, patient, date_from=empty_day, date_to=empty_day) == []


def test_skips_times_that_clash_with_the_patients_own_visits(db: Session) -> None:
    department = _department(db, "test-a")
    doctor_a, doctor_b = _doctor(db, department, "Dr. A"), _doctor(db, department, "Dr. B")
    patient, other_patient = _patient(db), _patient(db)
    # The patient already sees Dr. B from 09:00 to 09:30. The other patient cancelled theirs.
    taken = _slot(db, doctor_b, DAY, "09:00", status="BOOKED")
    _appointment(db, patient, doctor_b, taken, "CONFIRMED")
    _appointment(db, other_patient, doctor_b, taken, "CANCELLED")
    same_time = _slot(db, doctor_a, DAY, "09:00")
    too_close = _slot(db, doctor_a, DAY, "09:30")  # starts as the visit ends: inside the 15-minute gap
    far_enough = _slot(db, doctor_a, DAY, "10:00")

    assert _ids(db, department, patient) == [far_enough]
    # Another patient's visits, and cancelled ones, don't get in the way.
    assert _ids(db, department, other_patient) == [same_time, too_close, far_enough]


@pytest.mark.parametrize(
    ("date_from", "date_to"),
    [
        (TODAY, TODAY),
        (TODAY, date(2026, 12, 20)),
        (date(2026, 12, 20), date(2026, 12, 20)),  # the last bookable day, 30 days ahead
    ],
)
def test_dates_that_can_be_searched(date_from: date, date_to: date) -> None:
    assert check_dates(date_from, date_to, today=TODAY, horizon_days=30) is None


@pytest.mark.parametrize(
    ("date_from", "date_to", "named"),
    [
        (date(2026, 11, 19), TODAY, "2026-11-20"),  # starts yesterday: says what today is
        (date(2026, 11, 25), date(2026, 11, 24), "2026-11-24"),  # ends before it starts
        (TODAY, date(2026, 12, 21), "2026-12-20"),  # too far ahead: says the last bookable day
    ],
)
def test_dates_that_cannot_be_searched_say_what_to_fix(date_from: date, date_to: date, named: str) -> None:
    assert named in check_dates(date_from, date_to, today=TODAY, horizon_days=30)


def _row(slot_id: int, day: date, at: str, doctor: str = "Dr. A") -> dict:
    """A row as search_free_slots returns it."""
    return {"id": slot_id, "starts_at": datetime.combine(day, time.fromisoformat(at)), "doctor": doctor}


def test_spreads_the_times_over_the_days() -> None:
    monday, tuesday = date(2026, 11, 23), date(2026, 11, 24)
    rows = [
        _row(1, monday, "09:00"),
        _row(2, monday, "09:00", doctor="Dr. B"),  # the same time with another doctor
        _row(3, monday, "09:30"),
        _row(4, monday, "10:00"),
        _row(5, monday, "10:30"),
        _row(6, tuesday, "09:00"),
    ]

    assert [row["id"] for row in spread_over_days(rows, per_day=3)] == [1, 3, 4, 6]
    assert [row["id"] for row in spread_over_days(rows, per_day=3, total=2)] == [1, 3]


def test_search_slots_tool_searches_the_runs_department(app: FastAPI, db: Session) -> None:
    department, other_department = _department(db, "test-a"), _department(db, "test-b")
    doctor = _doctor(db, department, "Dr. Test")
    nine = _slot(db, doctor, DAY, "09:00")
    three = _slot(db, doctor, DAY, "15:00")
    _slot(db, _doctor(db, other_department, "Dr. Elsewhere"), DAY, "10:00")
    [search_slots] = make_appointment_tools(
        db, app.state.settings, patient_id=_patient(db), department_id=department, today=date.today()
    )
    day, weekday = DAY.isoformat(), DAY.strftime("%A")

    # The LLM picks the dates and times only, never the patient or the department.
    assert set(search_slots.args) == {"date_from", "date_to", "earliest", "latest"}
    assert search_slots.invoke({"date_from": day, "date_to": day}) == [
        {"slot_id": nine, "date": day, "day": weekday, "time": "09:00", "doctor": "Dr. Test"},
        {"slot_id": three, "date": day, "day": weekday, "time": "15:00", "doctor": "Dr. Test"},
    ]
    after_three = search_slots.invoke({"date_from": day, "date_to": day, "earliest": "15:00"})
    assert [slot["slot_id"] for slot in after_three] == [three]


def test_search_slots_tool_tells_the_llm_what_to_fix(app: FastAPI, db: Session) -> None:
    [search_slots] = make_appointment_tools(
        db, app.state.settings, patient_id=_patient(db), department_id=_department(db, "test-a"), today=TODAY
    )

    # A message back to the LLM instead of an error, so it can try again with better dates.
    assert "2026-11-20" in search_slots.invoke({"date_from": "2026-11-19", "date_to": "2026-11-20"})
