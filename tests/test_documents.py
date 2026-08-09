"""Which documents a visit still needs: the SQL check (app/services/document.py) and the documents step
(app/agents/document/agent.py).

Needs the database running with the tables created (see README). Each test adds its own department,
requirements, patients and documents in one session that is rolled back afterwards, so nothing it adds
is saved. The checks run on a fixed day, so the age limits never depend on the real date.
"""

import uuid
from collections.abc import Iterator
from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from langgraph.runtime import Runtime
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.agents.document.agent import check_documents
from app.graph.state import WorkflowContext
from app.services.document import list_missing_documents

# The day the documents are needed on.
TODAY = date(2026, 11, 20)


@pytest.fixture
def db(app: FastAPI) -> Iterator[Session]:
    """A session whose changes are all rolled back after the test."""
    session = app.state.session_factory()
    yield session
    session.rollback()
    session.close()


def _department(db: Session) -> int:
    code = f"test-{uuid.uuid4().hex[:12]}"
    return db.execute(
        text("INSERT INTO departments (code, name, description) VALUES (:code, :code, 'Test') RETURNING id"),
        {"code": code},
    ).scalar_one()


def _requires(
    db: Session,
    department_id: int,
    document_type: str,
    *,
    visit_type: str = "NEW",
    max_age_days: int | None = None,
    mandatory: bool = True,
) -> None:
    db.execute(
        text(
            "INSERT INTO department_document_requirements (department_id, visit_type, document_type, max_age_days, mandatory) "
            "VALUES (:department_id, :visit_type, :document_type, :max_age_days, :mandatory)"
        ),
        {
            "department_id": department_id,
            "visit_type": visit_type,
            "document_type": document_type,
            "max_age_days": max_age_days,
            "mandatory": mandatory,
        },
    )


def _patient(db: Session) -> tuple[int, int]:
    """A new patient user and their profile. Returns (patient_id, user_id)."""
    user_id = db.execute(
        text(
            "INSERT INTO users (email, full_name, password_hash, role) "
            "VALUES (:email, 'Test Patient', 'not-a-hash', 'PATIENT') RETURNING id"
        ),
        {"email": f"test-{uuid.uuid4().hex[:12]}@example.com"},
    ).scalar_one()
    patient_id = db.execute(
        text(
            "INSERT INTO patient_profiles (user_id, full_name, date_of_birth, phone) "
            "VALUES (:user_id, 'Test Patient', '1990-05-01', '+91 90000 99999') RETURNING id"
        ),
        {"user_id": user_id},
    ).scalar_one()
    return patient_id, user_id


def _document(
    db: Session, patient_id: int, user_id: int, document_type: str, *, status: str = "CLASSIFIED", days_old: int | None = 0
) -> None:
    """A document of this type, dated `days_old` days before TODAY, or undated when days_old is None."""
    db.execute(
        text(
            "INSERT INTO patient_documents "
            "  (patient_id, uploaded_by, original_filename, mime_type, size_bytes, checksum_sha256, "
            "   document_type, document_date, status) "
            "VALUES (:patient_id, :user_id, 'test.pdf', 'application/pdf', 1000, :checksum, "
            "        :document_type, :document_date, :status)"
        ),
        {
            "patient_id": patient_id,
            "user_id": user_id,
            "checksum": uuid.uuid4().hex * 2,  # 64 hex characters, different every time
            "document_type": document_type,
            "document_date": None if days_old is None else TODAY - timedelta(days=days_old),
            "status": status,
        },
    )


def _missing(db: Session, patient_id: int, department_id: int, visit_type: str = "NEW") -> list[dict]:
    return list_missing_documents(
        db, patient_id=patient_id, department_id=department_id, visit_type=visit_type, on_date=TODAY
    )


def test_lists_the_mandatory_documents_the_patient_has_not_sent(db: Session) -> None:
    department = _department(db)
    patient, _ = _patient(db)
    _requires(db, department, "LIPID_PROFILE", max_age_days=180)
    _requires(db, department, "REFERRAL", mandatory=False)  # optional: never missing
    assert _missing(db, patient, department) == [{"document_type": "LIPID_PROFILE", "max_age_days": 180}]


def test_nothing_is_missing_when_the_visit_needs_nothing(db: Session) -> None:
    patient, _ = _patient(db)
    assert _missing(db, patient, _department(db)) == []


@pytest.mark.parametrize("status", ["CLASSIFIED", "ATTACHED"])
def test_a_usable_document_is_not_missing(db: Session, status: str) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "REFERRAL")
    _document(db, patient, user, "REFERRAL", status=status)
    assert _missing(db, patient, department) == []


@pytest.mark.parametrize("status", ["RECEIVED", "NEEDS_REVIEW", "REJECTED", "DUPLICATE"])
def test_a_document_not_checked_or_turned_down_is_still_missing(db: Session, status: str) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "REFERRAL")
    _document(db, patient, user, "REFERRAL", status=status)
    assert _missing(db, patient, department) == [{"document_type": "REFERRAL", "max_age_days": None}]


def test_one_usable_copy_is_enough(db: Session) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "REFERRAL")
    _document(db, patient, user, "REFERRAL", status="NEEDS_REVIEW")
    _document(db, patient, user, "REFERRAL", status="CLASSIFIED")
    assert _missing(db, patient, department) == []


@pytest.mark.parametrize(("days_old", "missing"), [(180, False), (181, True), (None, True)])
def test_a_document_must_be_recent_enough(db: Session, days_old: int | None, missing: bool) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "LIPID_PROFILE", max_age_days=180)
    _document(db, patient, user, "LIPID_PROFILE", days_old=days_old)
    assert bool(_missing(db, patient, department)) == missing


def test_any_date_will_do_when_there_is_no_age_limit(db: Session) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "REFERRAL")
    _document(db, patient, user, "REFERRAL", days_old=3000)
    assert _missing(db, patient, department) == []


def test_only_the_visit_types_requirements_count(db: Session) -> None:
    department = _department(db)
    patient, _ = _patient(db)
    _requires(db, department, "ECG", visit_type="FOLLOW_UP")
    assert _missing(db, patient, department, visit_type="NEW") == []


def test_another_patients_document_does_not_count(db: Session) -> None:
    department = _department(db)
    patient, _ = _patient(db)
    someone_else, their_user = _patient(db)
    _requires(db, department, "REFERRAL")
    _document(db, someone_else, their_user, "REFERRAL")
    assert _missing(db, patient, department) == [{"document_type": "REFERRAL", "max_age_days": None}]


def test_the_documents_step_checks_the_routed_department_and_visit_type(app: FastAPI, db: Session) -> None:
    department = _department(db)
    patient, _ = _patient(db)
    _requires(db, department, "REFERRAL")
    _requires(db, department, "ECG", visit_type="FOLLOW_UP")
    state = {
        "run_id": 1,
        "patient_id": patient,
        "routing": {"result": "ROUTED", "department_id": department, "visit_type": "NEW"},
    }

    update = check_documents(state, Runtime(context=WorkflowContext(settings=app.state.settings, db=db)))

    assert update == {"documents": {"missing": [{"document_type": "REFERRAL", "max_age_days": None}]}}


@pytest.mark.parametrize(
    ("visit_in_days", "missing"), [(10, []), (200, [{"document_type": "LIPID_PROFILE", "max_age_days": 180}])]
)
def test_after_a_booking_age_limits_count_from_the_visit_date(
    app: FastAPI, db: Session, visit_in_days: int, missing: list
) -> None:
    department = _department(db)
    patient, user = _patient(db)
    _requires(db, department, "LIPID_PROFILE", max_age_days=180)
    _document(db, patient, user, "LIPID_PROFILE")  # dated TODAY
    state = {
        "run_id": 1,
        "patient_id": patient,
        "routing": {"result": "ROUTED", "department_id": department, "visit_type": "NEW"},
        "appointment": {"result": "BOOKED", "visit_date": (TODAY + timedelta(days=visit_in_days)).isoformat()},
    }

    update = check_documents(state, Runtime(context=WorkflowContext(settings=app.state.settings, db=db)))

    assert update["documents"]["missing"] == missing
