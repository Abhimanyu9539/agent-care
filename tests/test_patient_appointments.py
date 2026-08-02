"""A patient's own appointments: upcoming and past, for the appointments page.

Needs the database running with the tables created (see README). Each test adds its own department,
doctor and slots (code test-<random>), which the `app` fixture in conftest.py deletes afterwards,
with the test patients and their appointments.
"""

import uuid
from datetime import date, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

TZ = "Asia/Kolkata"


def _new_patient(app: FastAPI) -> tuple[TestClient, int]:
    """A client signed in as a newly registered test patient, and that patient's profile id."""
    email = f"test-{uuid.uuid4().hex[:12]}@example.com"
    client = TestClient(app)
    client.post(
        "/api/auth/register",
        json={
            "full_name": "Test Patient",
            "email": email,
            "password": "password123",
            "date_of_birth": "1990-05-01",
            "phone": "+91 90000 99999",
        },
    )
    with app.state.engine.connect() as connection:
        patient_id = connection.execute(
            text("SELECT p.id FROM patient_profiles p JOIN users u ON u.id = p.user_id WHERE u.email = :email"),
            {"email": email},
        ).scalar_one()
    return client, patient_id


def _doctor(app: FastAPI) -> int:
    """A doctor in a new test department named "Test Clinic"."""
    with app.state.engine.begin() as connection:
        department_id = connection.execute(
            text("INSERT INTO departments (code, name, description) VALUES (:code, 'Test Clinic', 'Test') RETURNING id"),
            {"code": f"test-{uuid.uuid4().hex[:12]}"},
        ).scalar_one()
        return connection.execute(
            text("INSERT INTO doctors (department_id, full_name) VALUES (:dep, 'Dr. Test') RETURNING id"),
            {"dep": department_id},
        ).scalar_one()


def _appointment(app: FastAPI, patient_id: int, doctor_id: int, day: date, status: str) -> int:
    """An appointment at 09:00 hospital time on `day`, in a new slot. Returns its id."""
    with app.state.engine.begin() as connection:
        slot_id = connection.execute(
            text(
                "INSERT INTO appointment_slots (doctor_id, start_time, end_time, status) "
                "VALUES (:doctor_id, (CAST(:day AS date) + time '09:00') AT TIME ZONE :tz, "
                "        (CAST(:day AS date) + time '09:30') AT TIME ZONE :tz, 'BOOKED') "
                "RETURNING id"
            ),
            {"doctor_id": doctor_id, "day": day, "tz": TZ},
        ).scalar_one()
        return connection.execute(
            text(
                "INSERT INTO appointments (patient_id, department_id, doctor_id, slot_id, status, visit_type, reason) "
                "SELECT :patient_id, department_id, id, :slot_id, :status, 'NEW', 'Test visit' "
                "FROM doctors WHERE id = :doctor_id RETURNING id"
            ),
            {"patient_id": patient_id, "doctor_id": doctor_id, "slot_id": slot_id, "status": status},
        ).scalar_one()


def _ids(visits: list[dict]) -> list[int]:
    return [visit["id"] for visit in visits]


def test_upcoming_visits_come_soonest_first_and_past_ones_latest_first(app: FastAPI) -> None:
    client, patient_id = _new_patient(app)
    doctor_id = _doctor(app)
    today = date.today()
    in_a_week = _appointment(app, patient_id, doctor_id, today + timedelta(days=7), "CONFIRMED")
    in_3_days = _appointment(app, patient_id, doctor_id, today + timedelta(days=3), "CONFIRMED")
    month_ago = _appointment(app, patient_id, doctor_id, today - timedelta(days=30), "COMPLETED")
    # Its time has passed, though nobody has marked it done yet: it is past all the same.
    days_ago = _appointment(app, patient_id, doctor_id, today - timedelta(days=2), "CONFIRMED")
    week_ago = _appointment(app, patient_id, doctor_id, today - timedelta(days=7), "NO_SHOW")

    response = client.get("/api/patient/appointments")

    assert response.status_code == 200
    shown = response.json()
    assert _ids(shown["upcoming"]) == [in_3_days, in_a_week]
    assert _ids(shown["past"]) == [days_ago, week_ago, month_ago]
    assert shown["upcoming"][0] == {
        "id": in_3_days,
        "starts_at": f"{today + timedelta(days=3)}T09:00:00",  # hospital time
        "status": "CONFIRMED",
        "visit_type": "NEW",
        "department": "Test Clinic",
        "doctor": "Dr. Test",
    }


def test_cancelled_and_moved_visits_are_left_out(app: FastAPI) -> None:
    client, patient_id = _new_patient(app)
    doctor_id = _doctor(app)
    today = date.today()
    _appointment(app, patient_id, doctor_id, today + timedelta(days=5), "CANCELLED")
    _appointment(app, patient_id, doctor_id, today + timedelta(days=6), "RESCHEDULED")
    _appointment(app, patient_id, doctor_id, today - timedelta(days=5), "CANCELLED")

    shown = client.get("/api/patient/appointments").json()

    assert shown == {"upcoming": [], "past": []}


def test_another_patients_visits_are_not_shown(app: FastAPI) -> None:
    _, owner_id = _new_patient(app)
    _appointment(app, owner_id, _doctor(app), date.today() + timedelta(days=3), "CONFIRMED")
    other, _ = _new_patient(app)

    shown = other.get("/api/patient/appointments").json()

    assert shown == {"upcoming": [], "past": []}
