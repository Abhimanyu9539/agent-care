"""Status questions: the status agent finds the visits and requests a patient asks about, and the page lists them.

Needs the database running with the tables created (see README). Each test adds its own department,
doctor and slots (code test-<random>), which the `app` fixture in conftest.py deletes afterwards,
with the test patients, their appointments and their requests.
"""

import json
import uuid
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langgraph.runtime import Runtime
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.agents.status.agent import candidate_lines, check_matches, check_status
from app.agents.status.prompt import build_prompt
from app.agents.status.schema import StatusMatches
from app.graph.state import WorkflowContext
from app.services.status import list_open_requests, list_requests_by_ids, list_upcoming_visits, list_visits_by_ids

TZ = "Asia/Kolkata"
TODAY = datetime.now(ZoneInfo(TZ)).date()


def _patient(app: FastAPI) -> tuple[TestClient, int, int]:
    """A client signed in as a newly registered test patient, the user's id and the patient's profile id."""
    email = f"test-{uuid.uuid4().hex[:12]}@example.com"
    client = TestClient(app)
    user = client.post(
        "/api/auth/register",
        json={
            "full_name": "Test Patient",
            "email": email,
            "password": "password123",
            "date_of_birth": "1990-05-01",
            "phone": "+91 90000 99999",
        },
    ).json()
    with app.state.engine.connect() as connection:
        patient_id = connection.execute(
            text("SELECT id FROM patient_profiles WHERE user_id = :id"), {"id": user["id"]}
        ).scalar_one()
    return client, user["id"], patient_id


def _doctor(app: FastAPI) -> int:
    """"Dr. Test", in a new test department named "Test Clinic"."""
    with app.state.engine.begin() as connection:
        department_id = connection.execute(
            text("INSERT INTO departments (code, name, description) VALUES (:code, 'Test Clinic', 'Test') RETURNING id"),
            {"code": f"test-{uuid.uuid4().hex[:12]}"},
        ).scalar_one()
        return connection.execute(
            text("INSERT INTO doctors (department_id, full_name) VALUES (:dep, 'Dr. Test') RETURNING id"),
            {"dep": department_id},
        ).scalar_one()


def _slot(app: FastAPI, doctor_id: int, day: date, at: str = "09:00", status: str = "AVAILABLE") -> int:
    """A 30-minute slot starting at `at`, hospital time, on `day`. Returns its id."""
    with app.state.engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO appointment_slots (doctor_id, start_time, end_time, status) "
                "VALUES (:doctor_id, (CAST(:day AS date) + CAST(:at AS time)) AT TIME ZONE :tz, "
                "        (CAST(:day AS date) + CAST(:at AS time) + interval '30 minutes') AT TIME ZONE :tz, :status) "
                "RETURNING id"
            ),
            {"doctor_id": doctor_id, "day": day, "at": at, "tz": TZ, "status": status},
        ).scalar_one()


def _visit(app: FastAPI, patient_id: int, doctor_id: int, day: date, status: str = "CONFIRMED", at: str = "09:00") -> int:
    """A NEW visit at `at`, hospital time, on `day`, in a new booked slot. Returns its id."""
    slot_id = _slot(app, doctor_id, day, at, status="BOOKED")
    with app.state.engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO appointments (patient_id, department_id, doctor_id, slot_id, status, visit_type, reason) "
                "SELECT :patient_id, department_id, id, :slot_id, :status, 'NEW', 'Test visit' "
                "FROM doctors WHERE id = :doctor_id RETURNING id"
            ),
            {"patient_id": patient_id, "doctor_id": doctor_id, "slot_id": slot_id, "status": status},
        ).scalar_one()


def _request(app: FastAPI, user_id: int, patient_id: int, status: str, snapshot: dict | None = None) -> int:
    """A booking request saved directly with this status, and no department. Returns its id."""
    with app.state.engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO workflow_runs (patient_id, created_by, request_text, intent, status, snapshot) "
                "VALUES (:patient_id, :user_id, 'Test request', 'BOOK', :status, CAST(:snapshot AS jsonb)) RETURNING id"
            ),
            {"patient_id": patient_id, "user_id": user_id, "status": status, "snapshot": json.dumps(snapshot or {})},
        ).scalar_one()


def _submit(client: TestClient, request_text: str) -> dict:
    """Submit a request and return how the patient sees it once the workflow has run."""
    run_id = client.post("/api/patient/requests", json={"request_text": request_text}).json()["id"]
    return client.get(f"/api/patient/requests/{run_id}").json()


def _rows(app: FastAPI, sql: str, run_id: int) -> list:
    with app.state.engine.connect() as connection:
        return connection.execute(text(sql), {"id": run_id}).all()


def _runtime(app: FastAPI, db: Session) -> Runtime:
    return Runtime(context=WorkflowContext(settings=app.state.settings, db=db))


def _state(patient_id: int) -> dict:
    """A status question from this patient, as the status agent gets it (run 0: no real request is asking)."""
    return {"run_id": 0, "request_text": "Is my visit confirmed?", "patient_id": patient_id, "patient_name": "Test Patient"}


def _escalation(app: FastAPI, run_id: int, patient_id: int, status: str) -> None:
    """A staff case for this request, with this status."""
    with app.state.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO escalations (workflow_run_id, patient_id, type, priority, reason, status) "
                "VALUES (:run_id, :patient_id, 'LOW_CONFIDENCE', 'NORMAL', 'Test case', :status)"
            ),
            {"run_id": run_id, "patient_id": patient_id, "status": status},
        )


# Queries


def test_candidate_visits_are_her_soonest_upcoming_ones(app: FastAPI) -> None:
    _, _, patient_id = _patient(app)
    doctor = _doctor(app)
    later = _visit(app, patient_id, doctor, TODAY + timedelta(days=9))
    sooner = _visit(app, patient_id, doctor, TODAY + timedelta(days=2), at="00:30")  # the day before, in UTC
    _visit(app, patient_id, doctor, TODAY - timedelta(days=3))  # past
    _visit(app, patient_id, doctor, TODAY + timedelta(days=4), status="CANCELLED")
    _visit(app, patient_id, doctor, TODAY + timedelta(days=5), status="RESCHEDULED")
    _visit(app, _patient(app)[2], doctor, TODAY + timedelta(days=1))  # someone else's
    with app.state.session_factory() as db:
        visits = list_upcoming_visits(db, patient_id, TZ, limit=20)
        assert [v["id"] for v in visits] == [sooner, later]
        assert visits[0]["starts_at"] == datetime.combine(TODAY + timedelta(days=2), time(0, 30))  # hospital time
        assert set(visits[0]) == {"id", "starts_at", "department", "visit_type", "doctor", "status"}
        assert [v["id"] for v in list_upcoming_visits(db, patient_id, TZ, limit=1)] == [sooner]


def test_candidate_requests_are_the_ones_still_waiting_on_someone(app: FastAPI) -> None:
    _, user_id, patient_id = _patient(app)
    doctor = _doctor(app)
    free = _slot(app, doctor, TODAY + timedelta(days=3))
    started = _slot(app, doctor, TODAY - timedelta(days=1))  # free, but already started
    running = _request(app, user_id, patient_id, "RUNNING")
    failed = _request(app, user_id, patient_id, "FAILED")
    escalated = _request(app, user_id, patient_id, "ESCALATED")
    _escalation(app, escalated, patient_id, "OPEN")
    resolved = _request(app, user_id, patient_id, "ESCALATED")
    _escalation(app, resolved, patient_id, "RESOLVED")  # dealt with: finished
    _request(app, user_id, patient_id, "WAITING_PATIENT_INPUT", {"offered_slot_ids": [started]})  # times gone
    waiting = _request(app, user_id, patient_id, "WAITING_PATIENT_INPUT", {"offered_slot_ids": [free]})
    _request(app, user_id, patient_id, "COMPLETED")
    asking = _request(app, user_id, patient_id, "RUNNING")  # the status question itself
    with app.state.session_factory() as db:
        requests = list_open_requests(db, patient_id, asking, TZ, limit=20)
        assert [r["id"] for r in requests] == [waiting, escalated, failed, running]  # newest first
        assert set(requests[0]) == {"id", "intent", "department", "status", "sent_on"}
        assert [r["id"] for r in list_open_requests(db, patient_id, asking, TZ, limit=1)] == [waiting]


def test_the_page_reads_only_her_own_visits_and_requests_in_the_order_given(app: FastAPI) -> None:
    _, user_id, patient_id = _patient(app)
    _, other_user, other_patient = _patient(app)
    doctor = _doctor(app)
    mine = _visit(app, patient_id, doctor, TODAY + timedelta(days=2))
    cancelled_since = _visit(app, patient_id, doctor, TODAY + timedelta(days=3), status="CANCELLED")
    theirs = _visit(app, other_patient, doctor, TODAY + timedelta(days=2), at="10:00")
    my_request = _request(app, user_id, patient_id, "FAILED")
    their_request = _request(app, other_user, other_patient, "FAILED")
    with app.state.session_factory() as db:
        visits = list_visits_by_ids(db, user_id, [cancelled_since, theirs, mine], TZ)
        assert [(v["id"], v["status"]) for v in visits] == [(cancelled_since, "CANCELLED"), (mine, "CONFIRMED")]
        assert [r["id"] for r in list_requests_by_ids(db, user_id, [their_request, my_request])] == [my_request]


def test_the_page_reads_whether_each_request_is_still_open(app: FastAPI) -> None:
    _, user_id, patient_id = _patient(app)
    doctor = _doctor(app)
    started = _slot(app, doctor, TODAY - timedelta(days=1))  # free, but already started
    free = _slot(app, doctor, TODAY + timedelta(days=3))
    gone = _request(app, user_id, patient_id, "WAITING_PATIENT_INPUT", {"offered_slot_ids": [started]})
    waiting = _request(app, user_id, patient_id, "WAITING_PATIENT_INPUT", {"offered_slot_ids": [free]})
    with app.state.session_factory() as db:
        requests = list_requests_by_ids(db, user_id, [gone, waiting])
    assert [(r["id"], r["still_open"]) for r in requests] == [(gone, False), (waiting, True)]


# The status agent


def test_the_status_llm_sees_visits_and_requests_as_codes_only() -> None:
    visits = [{"id": 2716, "starts_at": datetime(2026, 12, 16, 9, 0), "department": "Cardiology",
               "visit_type": "FOLLOW_UP", "doctor": "Dr. Meera Iyer", "status": "CONFIRMED"}]
    requests = [
        {"id": 9634, "intent": "BOOK", "department": "Cardiology", "status": "WAITING_PATIENT_INPUT", "sent_on": date(2026, 12, 6)},
        {"id": 9635, "intent": None, "department": None, "status": "ESCALATED", "sent_on": date(2026, 12, 6)},
    ]
    assert candidate_lines(visits, requests) == (
        "visit 2716: Wed 2026-12-16 09:00, Cardiology, FOLLOW_UP, Dr. Meera Iyer, CONFIRMED\n"
        "request 9634: BOOK, Cardiology, WAITING_PATIENT_INPUT, sent Sun 2026-12-06\n"
        "request 9635: none, none, ESCALATED, sent Sun 2026-12-06"
    )


def test_the_status_llm_is_told_which_days_next_week_is() -> None:
    prompt = build_prompt(date(2026, 12, 13))  # a Sunday: next week starts tomorrow
    assert '"Next week" is Monday 2026-12-14 to Friday 2026-12-18.' in prompt


def test_the_status_llm_is_told_how_the_lists_are_ordered() -> None:
    assert "Visits are listed soonest first, and requests newest first." in build_prompt(date(2026, 12, 13))


@pytest.mark.parametrize(
    ("visit_ids", "request_ids", "expected"),
    [
        ([12, 11, 11], [21], {"result": "FOUND", "visit_ids": [11, 12], "request_ids": [21]}),  # candidates' order, no repeats
        ([], [22, 98], {"result": "FOUND", "visit_ids": [], "request_ids": [22]}),  # 98 was never sent
        ([99], [], {"result": "NOTHING_MATCHED", "visit_ids": [11, 12], "request_ids": [21, 22]}),  # so: everything
        ([], [], {"result": "NOTHING_MATCHED", "visit_ids": [11, 12], "request_ids": [21, 22]}),
    ],
)
def test_code_keeps_only_the_visits_and_requests_it_sent(visit_ids: list[int], request_ids: list[int], expected: dict) -> None:
    answer = StatusMatches(visit_ids=visit_ids, request_ids=request_ids, reason="Test.")
    found = check_matches(answer, [{"id": 11}, {"id": 12}], [{"id": 21}, {"id": 22}])
    assert found == expected | {"reason": "Test."}


def test_the_status_agent_reports_what_matched(app: FastAPI, fake_llm) -> None:
    _, _, patient_id = _patient(app)
    visit = _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.matches = StatusMatches(visit_ids=[visit], request_ids=[], reason="Test.")
    with app.state.session_factory() as db:
        update = check_status(_state(patient_id), _runtime(app, db))
    assert update["status"] == {"result": "FOUND", "visit_ids": [visit], "request_ids": [], "reason": "Test."}
    assert update["llm_meta"]["prompt_version"] == "status-v3"
    assert fake_llm.candidates[0].startswith(f"visit {visit}: ")


def test_with_nothing_to_match_the_llm_is_not_asked(app: FastAPI, fake_llm) -> None:
    _, _, patient_id = _patient(app)
    with app.state.session_factory() as db:
        update = check_status(_state(patient_id), _runtime(app, db))
    assert update == {"status": {"result": "NOTHING_MATCHED", "visit_ids": [], "request_ids": [],
                                 "reason": "The patient has no upcoming visits or open requests."}}
    assert fake_llm.candidates == []


def test_when_the_status_llm_fails_it_says_so(app: FastAPI, fake_llm) -> None:
    _, _, patient_id = _patient(app)
    _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.matches = TimeoutError()
    with app.state.session_factory() as db:
        update = check_status(_state(patient_id), _runtime(app, db))
    assert update["status"] == {"result": "FAILED", "reason": "The status agent could not run, so a person needs to answer this question."}
    assert update["llm_meta"]["error"] == "TimeoutError"


# Through the workflow


def test_a_status_question_ends_with_what_matched_without_routing(app: FastAPI, fake_llm) -> None:
    client, _, patient_id = _patient(app)
    visit = _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.intent, fake_llm.plan = "STATUS", ["status"]
    fake_llm.matches = StatusMatches(visit_ids=[visit], request_ids=[], reason="Test.")

    run = _submit(client, "I am Test Patient, is my visit on Monday confirmed?")

    assert run["status"] == "COMPLETED"
    steps = _rows(app, "SELECT agent, node FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"])
    assert steps == [("safety", "safety_intake"), ("coordinator", "coordinator"), ("status", "check_status"), ("coordinator", "coordinator")]
    [(intent, step, snapshot)] = _rows(app, "SELECT intent, current_step, snapshot FROM workflow_runs WHERE id = :id", run["id"])
    assert (intent, step) == ("STATUS", "answered")
    assert (snapshot["status_visit_ids"], snapshot["status_request_ids"], snapshot["nothing_matched"]) == ([visit], [], False)
    assert _rows(app, "SELECT id FROM escalations WHERE workflow_run_id = :id", run["id"]) == []
    assert "Test Patient" not in fake_llm.candidates[0] and "Monday" not in fake_llm.candidates[0]
    assert fake_llm.reported[-1] == "status: FOUND 1 visit, 0 requests"


def test_a_status_question_that_matches_nothing_opens_no_case(app: FastAPI, fake_llm) -> None:
    client, _, patient_id = _patient(app)
    visit = _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.intent, fake_llm.plan = "STATUS", ["status"]  # the fake picks nothing by default

    run = _submit(client, "Is my dentist visit confirmed?")

    assert run["status"] == "COMPLETED"
    [(snapshot,)] = _rows(app, "SELECT snapshot FROM workflow_runs WHERE id = :id", run["id"])
    assert (snapshot["status_visit_ids"], snapshot["nothing_matched"]) == ([visit], True)
    assert snapshot["status_request_ids"] == []  # the question itself is never one of its own answers
    assert _rows(app, "SELECT id FROM escalations WHERE workflow_run_id = :id", run["id"]) == []


def test_when_the_status_agent_fails_the_question_goes_to_staff(app: FastAPI, fake_llm) -> None:
    client, _, patient_id = _patient(app)
    _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.intent, fake_llm.plan, fake_llm.matches = "STATUS", ["status"], TimeoutError()

    run = _submit(client, "Is my visit confirmed?")

    assert run["status"] == "ESCALATED"
    assert _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run["id"]) == [("SYSTEM_FAILURE", "NORMAL")]
    assert _rows(app, "SELECT outcome FROM workflow_steps WHERE run_id = :id AND node = 'check_status'", run["id"]) == [("FAILED",)]


# What the patient sees


def test_the_patient_sees_what_matched(app: FastAPI, fake_llm) -> None:
    client, user_id, patient_id = _patient(app)
    visit = _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    failed = _request(app, user_id, patient_id, "FAILED")
    fake_llm.intent, fake_llm.plan = "STATUS", ["status"]
    fake_llm.matches = StatusMatches(visit_ids=[visit], request_ids=[failed], reason="Test.")

    answer = _submit(client, "Where are things with my visit?")["status_answer"]

    assert answer["nothing_matched"] is False
    assert answer["visits"] == [{"id": visit, "starts_at": f"{TODAY + timedelta(days=2)}T09:00:00", "department": "Test Clinic",
                                 "visit_type": "NEW", "doctor": "Dr. Test", "status": "CONFIRMED"}]
    assert [(r["id"], r["intent"], r["department"], r["status"]) for r in answer["requests"]] == [(failed, "BOOK", None, "FAILED")]


def test_a_visit_cancelled_since_shows_as_cancelled(app: FastAPI, fake_llm) -> None:
    client, _, patient_id = _patient(app)
    visit = _visit(app, patient_id, _doctor(app), TODAY + timedelta(days=2))
    fake_llm.intent, fake_llm.plan = "STATUS", ["status"]
    fake_llm.matches = StatusMatches(visit_ids=[visit], request_ids=[], reason="Test.")
    run_id = _submit(client, "Is my visit confirmed?")["id"]
    with app.state.engine.begin() as connection:
        connection.execute(text("UPDATE appointments SET status = 'CANCELLED' WHERE id = :id"), {"id": visit})

    answer = client.get(f"/api/patient/requests/{run_id}").json()["status_answer"]

    assert [(v["id"], v["status"]) for v in answer["visits"]] == [(visit, "CANCELLED")]


def test_the_page_never_shows_another_patients_visit(app: FastAPI, fake_llm) -> None:
    client, _, patient_id = _patient(app)
    _, _, other_patient = _patient(app)
    doctor = _doctor(app)
    mine = _visit(app, patient_id, doctor, TODAY + timedelta(days=2))
    theirs = _visit(app, other_patient, doctor, TODAY + timedelta(days=2), at="10:00")
    fake_llm.intent, fake_llm.plan = "STATUS", ["status"]
    run_id = _submit(client, "What is coming up?")["id"]
    with app.state.engine.begin() as connection:  # as if the saved ids were tampered with
        connection.execute(
            text("UPDATE workflow_runs SET snapshot = jsonb_set(snapshot, '{status_visit_ids}', CAST(:ids AS jsonb)) WHERE id = :id"),
            {"id": run_id, "ids": json.dumps([theirs, mine])},
        )

    answer = client.get(f"/api/patient/requests/{run_id}").json()["status_answer"]

    assert [v["id"] for v in answer["visits"]] == [mine]


def test_other_requests_have_no_status_answer(app: FastAPI, fake_llm) -> None:
    client, _, _ = _patient(app)
    assert _submit(client, "I'd like a cardiology visit")["status_answer"] is None  # the fake routes it as a booking
