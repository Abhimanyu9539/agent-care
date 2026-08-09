"""The workflow: after a request is saved, the safety step decides what happens next, and an ordinary
request then goes to the routing step, which picks the department and visit type.

Needs the database running with the tables created (see README). The real LLM is never called:
`fake_llm` stands in for it, and without it the test settings have no API key, so the LLM step fails.
The fixtures and the test-account cleanup are in conftest.py.
The test client waits for background tasks, so each workflow has finished when `submit` returns.
"""

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.tracers.context import collect_runs
from langgraph.runtime import Runtime
from pydantic import ValidationError
from sqlalchemy import text

from app.agents.coordinator.agent import check_turn, coordinate, progress
from app.agents.coordinator.schema import CoordinatorTurn
from app.agents.routing.schema import RoutingVerdict
from app.agents.safety.agent import safety_intake
from app.api import patient as patient_api
from app.graph.checkpointer import open_checkpointer
from app.graph.state import WorkflowContext
from app.services import department as department_service
from app.services.appointment import book_offered_slot
from app.services.workflow import resume_waiting
from app.tools.routing import make_routing_tools


def _sign_up(app: FastAPI, role: str = "PATIENT") -> TestClient:
    """A client signed in as a new test user with this role."""
    client = TestClient(app)
    user = client.post(
        "/api/auth/register",
        json={
            "full_name": "Test Patient",
            "email": f"test-{uuid.uuid4().hex[:12]}@example.com",
            "password": "password123",
            "date_of_birth": "1990-05-01",
            "phone": "+91 90000 99999",
        },
    ).json()
    with app.state.engine.begin() as connection:
        connection.execute(text("UPDATE users SET role = :role WHERE id = :id"), {"role": role, "id": user["id"]})
    return client


def _submit(patient: TestClient, request_text: str) -> dict:
    """Submit a request and return how the patient sees it once the workflow has run."""
    run_id = patient.post("/api/patient/requests", json={"request_text": request_text}).json()["id"]
    return patient.get(f"/api/patient/requests/{run_id}").json()


def _rows(app: FastAPI, sql: str, run_id: int) -> list:
    with app.state.engine.connect() as connection:
        return connection.execute(text(sql), {"id": run_id}).all()


def _add_completed_visit(app: FastAPI, patient: TestClient, department_code: str) -> int:
    """Give a test patient an earlier, completed visit in this department. Returns their patient id."""
    user_id = patient.get("/api/auth/me").json()["id"]
    with app.state.engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO appointments (patient_id, department_id, doctor_id, slot_id, status, visit_type, reason) "
                "SELECT p.id, dep.id, doc.id, (SELECT min(id) FROM appointment_slots), 'COMPLETED', 'NEW', 'Test visit' "
                "FROM patient_profiles p, departments dep JOIN doctors doc ON doc.department_id = dep.id "
                "WHERE p.user_id = :user_id AND dep.code = :code LIMIT 1 "
                "RETURNING patient_id"
            ),
            {"user_id": user_id, "code": department_code},
        ).scalar_one()


def test_rules_decide_obvious_cases_without_the_llm(app: FastAPI, fake_llm) -> None:
    def safety(request_text: str) -> dict:
        state = {"run_id": 1, "request_text": request_text, "patient_name": "Test Patient"}
        return safety_intake(state, Runtime(context=WorkflowContext(settings=app.state.settings, db=None)))["safety"]

    assert safety("I have crushing chest pain right now")["category"] == "EMERGENCY"
    assert safety("What dose should I take?")["category"] == "CLINICAL_ADVICE"
    assert fake_llm.sent == []

    assert safety("Book a cardiology follow-up") == {
        "category": "ADMIN", "rule_id": None, "reason": "The fake LLM says so.", "source": "llm"
    }
    assert fake_llm.sent == ["Book a cardiology follow-up"]


def test_emergency_opens_an_urgent_case_for_staff(app: FastAPI) -> None:
    run = _submit(_sign_up(app), "I have crushing chest pain right now")

    assert run["status"] == "ESCALATED"
    assert run["safety"] == "EMERGENCY"
    cases = _rows(app, "SELECT type, priority, status FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("EMERGENCY", "URGENT", "OPEN")]
    steps = _rows(app, "SELECT seq, agent, node, outcome FROM workflow_steps WHERE run_id = :id", run["id"])
    assert steps == [(1, "safety", "safety_intake", "OK")]
    events = _rows(app, "SELECT action, actor_agent FROM audit_events WHERE workflow_run_id = :id ORDER BY id", run["id"])
    assert events == [("request.create", None), ("escalation.open", "safety"), ("workflow.status_change", "safety")]

    inbox = _sign_up(app, "STAFF").get("/api/staff/escalations").json()
    assert any(case["workflow_run_id"] == run["id"] and case["priority"] == "URGENT" for case in inbox)


def test_clinical_question_is_declined_without_a_case(app: FastAPI) -> None:
    run = _submit(_sign_up(app), "What dose of my BP tablets should I take?")

    assert run["status"] == "COMPLETED"
    assert run["safety"] == "CLINICAL_ADVICE"
    assert _rows(app, "SELECT id FROM escalations WHERE workflow_run_id = :id", run["id"]) == []
    blocked = _rows(
        app, "SELECT metadata FROM audit_events WHERE workflow_run_id = :id AND action = 'safety.blocked_input'", run["id"]
    )
    assert blocked == [({"source": "rules", "rule_id": "clinical_advice.dose"},)]


@pytest.mark.parametrize(
    ("category", "status", "cases"),
    [
        ("EMERGENCY", "ESCALATED", [("EMERGENCY", "URGENT")]),
        ("CLINICAL_ADVICE", "COMPLETED", []),
        ("ADMIN", "COMPLETED", []),
    ],
)
def test_the_llm_decides_when_no_rule_matches(app: FastAPI, fake_llm, category, status, cases) -> None:
    fake_llm.category = category

    run = _submit(_sign_up(app), "Please help me with my dad")

    assert (run["status"], run["safety"]) == (status, category)
    assert _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run["id"]) == cases
    [(outcome, llm_meta)] = _rows(
        app, "SELECT outcome, llm_meta FROM workflow_steps WHERE run_id = :id AND seq = 1", run["id"]
    )
    assert outcome == "OK"
    assert llm_meta == {
        "model": app.state.settings.llm_model, "prompt_version": "safety-v1", "tokens_in": 10, "tokens_out": 5
    }


def test_the_llm_never_sees_personal_details(app: FastAPI, fake_llm) -> None:
    _submit(_sign_up(app), "I am Test Patient, call me on +91 98765 43210 or write to me at tp@mail.com")

    # Once each for safety and routing, and the coordinator before and after routing: all masked.
    masked = "I am [NAME] [NAME], call me on [NUMBER] or write to me at [EMAIL]"
    assert fake_llm.sent == [masked, masked, masked, masked]


def test_without_an_api_key_the_request_goes_to_staff(app: FastAPI) -> None:
    # No fake_llm and no API key, so the LLM call fails: the same path as a timeout or OpenRouter being down.
    run = _submit(_sign_up(app), "Please help me with my dad")

    assert (run["status"], run["safety"]) == ("ESCALATED", "UNCHECKED")
    cases = _rows(app, "SELECT type, priority, status FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("SYSTEM_FAILURE", "HIGH", "OPEN")]
    [(outcome, llm_meta)] = _rows(app, "SELECT outcome, llm_meta FROM workflow_steps WHERE run_id = :id", run["id"])
    assert outcome == "FAILED"
    assert llm_meta["error"] == "LLMNotConfigured"


def test_staff_see_the_timeline_and_patients_do_not(app: FastAPI) -> None:
    patient = _sign_up(app)
    run_id = _submit(patient, "I can't breathe")["id"]
    staff = _sign_up(app, "STAFF")

    shown = staff.get(f"/api/staff/runs/{run_id}").json()

    assert shown["run"]["status"] == "ESCALATED"
    assert shown["run"]["patient"] == "Test Patient"
    [step] = shown["steps"]
    assert (step["agent"], step["node"], step["outcome"]) == ("safety", "safety_intake", "OK")
    assert step["output"]["safety"]["rule_id"] == "emergency.breathing"
    assert step["llm_meta"] is None  # a rule decided, so the LLM was not asked
    # The timeline stores counts, never the patient's words.
    assert _rows(app, "SELECT input_summary FROM workflow_steps WHERE run_id = :id", run_id) == [
        ({"text_chars": 15, "attempt": 1},)
    ]
    assert staff.get("/api/staff/runs/999999999").status_code == 404
    assert patient.get(f"/api/staff/runs/{run_id}").status_code == 403


def test_staff_list_requests_with_how_each_was_decided(app: FastAPI, fake_llm) -> None:
    patient = _sign_up(app)
    routed = _submit(patient, "Book a cardiology visit")  # no rule matches: the (fake) LLM decides both steps
    emergency = _submit(patient, "I can't breathe")  # a rule decides, and routing never runs

    listed = {run["id"]: run for run in _sign_up(app, "STAFF").get("/api/staff/runs").json()}

    assert listed[routed["id"]]["safety"] == "ADMIN" and listed[routed["id"]]["safety_source"] == "llm"
    assert listed[routed["id"]]["intent"] == "BOOK"
    assert listed[routed["id"]]["department"] == "Cardiology"
    assert listed[routed["id"]]["routing"]["result"] == "ROUTED"
    assert (listed[emergency["id"]]["safety_source"], listed[emergency["id"]]["routing"]) == ("rules", None)
    assert patient.get("/api/staff/runs").status_code == 403


# Coordinator


def test_the_coordinator_hands_the_request_to_routing_and_finishes(app: FastAPI, fake_llm) -> None:
    fake_llm.intent, fake_llm.plan = "RESCHEDULE", ["routing", "routing"]

    run = _submit(_sign_up(app), "Please move my cardiology visit to Friday")

    assert run["status"] == "COMPLETED"
    steps = _rows(app, "SELECT agent, node, output, llm_meta FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"])
    # The LLM named routing twice, but each agent runs once.
    assert [step[:2] for step in steps] == [
        ("safety", "safety_intake"), ("coordinator", "coordinator"), ("routing", "route_request"), ("coordinator", "coordinator")
    ]
    first_turn, last_turn = steps[1], steps[3]
    decided = {"result": "DECIDED", "intent": "RESCHEDULE", "picked": "routing", "reason": "The fake LLM says so."}
    assert first_turn[2] == {"coordinator": decided, "next_agent": "routing"}
    # The last turn asks the LLM too, after seeing what routing reported; code turns its repeat pick into finish.
    assert last_turn[2] == {"coordinator": decided, "next_agent": "finish"}
    assert first_turn[3]["prompt_version"] == last_turn[3]["prompt_version"] == "coordinator-v7"
    assert fake_llm.reported == ["", "routing: ROUTED to Cardiology, NEW visit"]
    assert _rows(app, "SELECT intent FROM workflow_runs WHERE id = :id", run["id"]) == [("RESCHEDULE",)]


@pytest.mark.parametrize(
    ("intent", "picked", "done", "runs"),
    [
        ("BOOK", "appointment", {"routing"}, "appointment"),
        ("BOOK", "appointment", set(), "routing"),  # routing always comes first
        ("STATUS", "finish", set(), "status"),  # a status question goes to the status agent first
        ("BOOK", "routing", {"routing"}, "finish"),  # each agent once
        ("BOOK", "appointment", {"routing", "appointment"}, "finish"),  # each agent once
        ("STATUS", "appointment", {"status"}, "finish"),  # only a booking needs free times
        ("BOOK", "finish", {"routing"}, "finish"),
    ],
)
def test_code_checks_each_turn(intent: str, picked: str, done: set[str], runs: str) -> None:
    assert check_turn(intent, picked, done) == runs


@pytest.mark.parametrize(
    ("intent", "picked", "done", "runs"),
    [
        ("BOOK", "documents", {"routing"}, "documents"),
        ("BOOK", "documents", {"routing", "appointment"}, "documents"),  # the LLM decides the order
        ("BOOK", "documents", set(), "routing"),  # documents need a department
        ("DOCUMENTS_ONLY", "documents", {"routing"}, "documents"),
        ("DOCUMENTS_ONLY", "appointment", {"routing"}, "finish"),  # nothing to book
        ("CANCEL", "documents", {"routing"}, "finish"),  # a cancelled visit needs no documents
    ],
)
def test_code_checks_when_the_documents_step_can_run(intent: str, picked: str, done: set[str], runs: str) -> None:
    assert check_turn(intent, picked, done) == runs


@pytest.mark.parametrize(
    ("intent", "picked", "done", "runs"),
    [
        ("STATUS", "routing", set(), "status"),  # never routed
        ("STATUS", "routing", {"status"}, "finish"),  # and needs nothing else
        ("STATUS", "status", {"status"}, "finish"),  # once
        ("BOOK", "status", {"routing"}, "finish"),  # only a status question uses it
        ("DOCUMENTS_ONLY", "status", {"routing"}, "finish"),
    ],
)
def test_code_checks_each_status_turn(intent: str, picked: str, done: set[str], runs: str) -> None:
    assert check_turn(intent, picked, done) == runs


def test_the_coordinator_sees_what_the_agents_reported_as_codes_only() -> None:
    state = {
        "run_id": 1, "request_text": "Book me in, I am Test Patient", "patient_id": 7, "patient_name": "Test Patient",
        "routing": {
            "result": "ROUTED", "department_name": "Cardiology", "visit_type": "FOLLOW_UP",
            "reason": "Free text from the routing LLM.",
        },
        "documents": {"missing": [
            {"document_type": "LIPID_PROFILE", "max_age_days": 180}, {"document_type": "ECG", "max_age_days": None},
        ]},
        "appointment": {"result": "OFFERED", "slot_ids": [11, 12, 13], "reason": "Free text from the appointment LLM."},
    }
    # Codes only: never the request, the name, an id or an LLM's free text.
    assert progress(state) == (
        "routing: ROUTED to Cardiology, FOLLOW_UP visit\n"
        "documents: missing LIPID_PROFILE, ECG\n"
        "appointment: OFFERED 3 times"
    )


@pytest.mark.parametrize(
    ("reported", "summary"),
    [
        ({}, ""),  # the first turn: nothing yet
        ({"documents": {"missing": []}}, "documents: nothing missing"),
        ({"appointment": {"result": "NO_SLOTS", "reason": "Free text."}}, "appointment: NO_SLOTS"),
        ({"appointment": {"result": "FAILED", "reason": "Free text."}}, "appointment: FAILED"),
    ],
)
def test_the_coordinator_sees_each_outcome(reported: dict, summary: str) -> None:
    assert progress(reported) == summary


def test_the_coordinator_hears_that_the_time_was_booked() -> None:
    reported = {
        "routing": {"result": "ROUTED", "department_name": "Cardiology", "visit_type": "NEW"},
        "appointment": {"result": "BOOKED", "slot_ids": [11], "appointment_id": 7, "visit_date": "2026-12-20", "reason": "Free text."},
    }
    assert progress(reported) == "routing: ROUTED to Cardiology, NEW visit\nappointment: BOOKED"


@pytest.mark.parametrize(
    ("status", "summary"),
    [
        ({"result": "FOUND", "visit_ids": [1, 2], "request_ids": [3], "reason": "Free text."}, "status: FOUND 2 visits, 1 request"),
        ({"result": "FOUND", "visit_ids": [1], "request_ids": [], "reason": "Free text."}, "status: FOUND 1 visit, 0 requests"),
        ({"result": "NOTHING_MATCHED", "visit_ids": [1], "request_ids": [], "reason": "Free text."}, "status: NOTHING_MATCHED"),
        ({"result": "FAILED", "reason": "Free text."}, "status: FAILED"),
    ],
)
def test_the_coordinator_sees_what_the_status_agent_found(status: dict, summary: str) -> None:
    assert progress({"status": status}) == summary


def test_the_coordinator_can_name_the_status_agent() -> None:
    assert CoordinatorTurn(intent="STATUS", next_agent="status", reason="Asks about a visit.").next_agent == "status"


def test_the_coordinator_can_only_name_agents_that_exist() -> None:
    assert CoordinatorTurn(intent="BOOK", next_agent="finish", reason="Done.").next_agent == "finish"
    with pytest.raises(ValidationError):
        CoordinatorTurn(intent="BOOK", next_agent="billing", reason="No such agent.")
    with pytest.raises(ValidationError):
        CoordinatorTurn(intent="REFUND", next_agent="routing", reason="No such intent.")


def test_the_documents_step_runs_after_routing(app: FastAPI, fake_llm) -> None:
    # Seed data: a new physiotherapy visit needs a referral, and a new test patient has none.
    fake_llm.plan = ["routing", "documents"]
    fake_llm.route = RoutingVerdict(department="physiotherapy", visit_type="NEW", confidence=0.9, reason="Test.")

    run = _submit(_sign_up(app), "I'd like to book physiotherapy sessions")

    steps = _rows(app, "SELECT agent, node, output FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"])
    assert [step[:2] for step in steps] == [
        ("safety", "safety_intake"), ("coordinator", "coordinator"), ("routing", "route_request"),
        ("coordinator", "coordinator"), ("documents", "check_documents"), ("coordinator", "coordinator"),
    ]
    assert steps[4][2] == {"documents": {"missing": [{"document_type": "REFERRAL", "max_age_days": None}]}}


def test_the_patient_sees_the_documents_still_needed(app: FastAPI, fake_llm) -> None:
    fake_llm.plan = ["routing", "documents"]
    fake_llm.route = RoutingVerdict(department="physiotherapy", visit_type="NEW", confidence=0.9, reason="Test.")

    run = _submit(_sign_up(app), "I'd like to book physiotherapy sessions")

    assert run["status"] == "COMPLETED"
    assert run["missing_documents"] == [{"document_type": "REFERRAL", "max_age_days": None}]


def test_without_the_documents_step_there_is_no_list(app: FastAPI, fake_llm) -> None:
    run = _submit(_sign_up(app), "Where is my letter?")  # the fake plan is routing only
    assert run["missing_documents"] is None


def test_the_documents_list_stays_after_booking(app: FastAPI, fake_llm, bookable_department) -> None:
    code, slot_ids, _ = bookable_department
    fake_llm.plan = ["routing", "documents", "appointment"]
    fake_llm.route = RoutingVerdict(department=code, visit_type="NEW", confidence=0.9, reason="Test.")
    patient = _sign_up(app)
    run_id = patient.post("/api/patient/requests", json={"request_text": "I want a visit next week"}).json()["id"]

    patient.post(f"/api/patient/requests/{run_id}/reply", json={"slot_id": slot_ids[0]})

    run = patient.get(f"/api/patient/requests/{run_id}").json()
    assert run["appointment"] is not None
    assert run["missing_documents"] == []  # the test clinic needs nothing; the list is kept, not dropped


def test_when_the_coordinator_llm_fails_the_request_goes_to_staff(app: FastAPI, fake_llm) -> None:
    fake_llm.plan = TimeoutError()

    run = _submit(_sign_up(app), "Please help me with my dad")

    assert run["status"] == "ESCALATED"
    cases = _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("SYSTEM_FAILURE", "NORMAL")]
    steps = _rows(app, "SELECT node, outcome FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"])
    assert steps == [("safety_intake", "OK"), ("coordinator", "FAILED")]  # routing never ran


def _later_turn(routing: dict) -> dict:
    """A coordinator turn after routing has reported, for a request the first turn understood as a booking."""
    return {
        "run_id": 1, "request_text": "Book a visit", "patient_id": 1, "patient_name": "Test Patient",
        "coordinator": {"result": "DECIDED", "intent": "BOOK", "picked": "routing", "reason": "Test."},
        "routing": routing,
    }


def test_the_first_turns_intent_is_kept(app: FastAPI, fake_llm) -> None:
    fake_llm.intent, fake_llm.plan = "STATUS", ["routing", "appointment"]  # the LLM changes its mind later
    state = _later_turn({"result": "ROUTED", "department_name": "Cardiology", "visit_type": "NEW"})

    update = coordinate(state, Runtime(context=WorkflowContext(settings=app.state.settings, db=None)))

    assert update["coordinator"]["intent"] == "BOOK"
    assert update["next_agent"] == "appointment"  # allowed for BOOK; STATUS would have finished


def test_on_later_turns_the_llm_is_told_the_first_turns_intent(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    messages = []

    def ask_structured(settings, schema, system_prompt, text):
        messages.append(text)
        return CoordinatorTurn(intent="BOOK", next_agent="finish", reason="Test."), {"tokens_in": 1, "tokens_out": 1}

    monkeypatch.setattr("app.agents.coordinator.agent.ask_structured", ask_structured)
    runtime = Runtime(context=WorkflowContext(settings=app.state.settings, db=None))
    first_turn = {"run_id": 1, "request_text": "Book a visit", "patient_id": 1, "patient_name": "Test Patient"}

    coordinate(first_turn, runtime)
    coordinate(_later_turn({"result": "ROUTED", "department_name": "Cardiology", "visit_type": "NEW"}), runtime)

    # So a later turn can't read a booking as something else and finish before its times are found.
    assert messages == [
        "Patient request:\nBook a visit\n\nWhat the agents have reported so far:\nnothing yet",
        "Patient request:\nBook a visit\n\nWhat the agents have reported so far:\nrouting: ROUTED to Cardiology, NEW visit"
        "\n\nIntent decided on the first turn: BOOK",
    ]


def test_when_routing_hands_the_request_to_staff_the_coordinator_finishes_without_the_llm(app: FastAPI, fake_llm) -> None:
    state = _later_turn({"result": "LOW_CONFIDENCE"})

    update = coordinate(state, Runtime(context=WorkflowContext(settings=app.state.settings, db=None)))

    assert update == {"next_agent": "finish"}
    assert fake_llm.sent == []


# Routing


def test_routing_tools_take_no_patient_id_and_see_only_this_patient(app: FastAPI) -> None:
    patient_id = _add_completed_visit(app, _sign_up(app), "cardiology")
    _add_completed_visit(app, _sign_up(app), "dermatology")  # someone else's visit

    with app.state.session_factory() as db:
        list_departments, get_patient_history = make_routing_tools(db, patient_id)

        assert list_departments.args == {} and get_patient_history.args == {}  # nothing for the LLM to fill in
        assert {"cardiology", "dermatology"} <= {d["code"] for d in list_departments.invoke({})}
        [visit] = get_patient_history.invoke({})
    assert (visit["department"], visit["visit_type"], visit["status"]) == ("cardiology", "NEW", "COMPLETED")


def test_a_follow_up_goes_to_the_department_the_patient_visited(app: FastAPI, fake_llm) -> None:
    patient = _sign_up(app)
    _add_completed_visit(app, patient, "cardiology")
    fake_llm.route = RoutingVerdict(department="cardiology", visit_type="FOLLOW_UP", confidence=0.9, reason="Seen before.")

    run = _submit(patient, "Book my follow-up next week")

    assert (run["status"], run["department"], run["visit_type"], run["changed_to_new"]) == (
        "COMPLETED", "Cardiology", "FOLLOW_UP", False
    )
    [(department,)] = _rows(
        app, "SELECT d.code FROM workflow_runs r JOIN departments d ON d.id = r.department_id WHERE r.id = :id", run["id"]
    )
    assert department == "cardiology"
    [(outcome, tool_calls)] = _rows(
        app, "SELECT outcome, tool_calls FROM workflow_steps WHERE run_id = :id AND node = 'route_request'", run["id"]
    )
    assert (outcome, tool_calls) == ("OK", fake_llm.TOOL_CALLS)


def test_a_follow_up_without_an_earlier_visit_becomes_a_new_visit(app: FastAPI, fake_llm) -> None:
    fake_llm.route = RoutingVerdict(department="cardiology", visit_type="FOLLOW_UP", confidence=0.9, reason="Asked.")

    run = _submit(_sign_up(app), "Book a cardiology follow-up")

    assert (run["status"], run["department"], run["visit_type"], run["changed_to_new"]) == (
        "COMPLETED", "Cardiology", "NEW", True
    )


@pytest.mark.parametrize(("department", "confidence"), [("neurology", 0.9), ("cardiology", 0.3)])
def test_an_unknown_department_or_low_confidence_goes_to_staff(app: FastAPI, fake_llm, department, confidence) -> None:
    fake_llm.route = RoutingVerdict(department=department, visit_type="NEW", confidence=confidence, reason="Unsure.")

    run = _submit(_sign_up(app), "Please help me with my dad")

    assert (run["status"], run["department"]) == ("ESCALATED", None)
    cases = _rows(app, "SELECT type, priority, reason FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("LOW_CONFIDENCE", "NORMAL", f"Not sure which department. Best guess: {department} ({confidence:.0%}).")]


def test_when_the_routing_llm_fails_the_request_goes_to_staff(app: FastAPI, fake_llm) -> None:
    fake_llm.route = TimeoutError()

    run = _submit(_sign_up(app), "Please help me with my dad")

    assert run["status"] == "ESCALATED"
    cases = _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("SYSTEM_FAILURE", "NORMAL")]
    [(outcome, llm_meta)] = _rows(
        app, "SELECT outcome, llm_meta FROM workflow_steps WHERE run_id = :id AND node = 'route_request'", run["id"]
    )
    assert (outcome, llm_meta["error"]) == ("FAILED", "TimeoutError")


# Appointment


@pytest.fixture
def bookable_department(app: FastAPI) -> tuple[str, list[int], date]:
    """A department of its own, with one doctor and three free times a week ahead (09:00, 10:00 and 11:00,
    hospital time): its code, the slot ids and the day.

    So these tests never depend on when the seed data was loaded. It is saved for real, because the
    workflow commits; conftest deletes it afterwards.
    """
    code = f"test-{uuid.uuid4().hex[:8]}"
    week_ahead = datetime.now(ZoneInfo(app.state.settings.hospital_tz)).date() + timedelta(days=7)
    with app.state.engine.begin() as connection:
        department_id = connection.execute(
            text("INSERT INTO departments (code, name, description) VALUES (:code, 'Test Clinic', 'Test') RETURNING id"),
            {"code": code},
        ).scalar_one()
        doctor_id = connection.execute(
            text("INSERT INTO doctors (department_id, full_name) VALUES (:id, 'Dr. Test') RETURNING id"),
            {"id": department_id},
        ).scalar_one()
        slot_ids = [
            connection.execute(
                text(
                    "INSERT INTO appointment_slots (doctor_id, start_time, end_time) "
                    "VALUES (:doctor_id, (CAST(:day AS date) + CAST(:at AS time)) AT TIME ZONE :tz, "
                    "        (CAST(:day AS date) + CAST(:at AS time) + interval '30 minutes') AT TIME ZONE :tz) "
                    "RETURNING id"
                ),
                {"doctor_id": doctor_id, "day": week_ahead, "at": at, "tz": app.state.settings.hospital_tz},
            ).scalar_one()
            for at in ("09:00", "10:00", "11:00")
        ]
    return code, slot_ids, week_ahead


def _book_in(fake_llm, department_code: str) -> None:
    """Make the fake LLMs plan a booking and route it to this department."""
    fake_llm.plan = ["routing", "appointment"]
    fake_llm.route = RoutingVerdict(department=department_code, visit_type="NEW", confidence=0.9, reason="Test.")


def _held(app: FastAPI, run_id: int) -> list[int]:
    """The slots held for this request."""
    rows = _rows(app, "SELECT id FROM appointment_slots WHERE status = 'HELD' AND held_by_run_id = :id ORDER BY id", run_id)
    return [slot_id for (slot_id,) in rows]


def _saved(app: FastAPI, run_id: int, attempt: int = 1) -> bool:
    """Whether the checkpointer holds state for this attempt at the request."""
    with open_checkpointer(app.state.settings.database_url) as checkpointer:
        return checkpointer.get_tuple({"configurable": {"thread_id": f"{run_id}:{attempt}"}}) is not None


def test_a_booking_request_holds_three_times_for_the_patient(app: FastAPI, fake_llm, bookable_department) -> None:
    code, slot_ids, _ = bookable_department
    _book_in(fake_llm, code)

    run = _submit(_sign_up(app), "I want a visit next week")

    assert run["status"] == "WAITING_PATIENT_INPUT"
    assert _held(app, run["id"]) == slot_ids
    [(current_step, snapshot)] = _rows(app, "SELECT current_step, snapshot FROM workflow_runs WHERE id = :id", run["id"])
    assert current_step == "choose_slot"
    assert snapshot == {
        "safety": "ADMIN",
        "department": "Test Clinic",
        "visit_type": "NEW",
        "changed_to_new": False,
        "offered_slot_ids": slot_ids,
        "asked_from": None,
        "asked_to": None,
        "exact_match": True,
    }
    steps = _rows(
        app, "SELECT agent, node, outcome, tool_calls, output FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"]
    )
    assert [step[1] for step in steps] == [
        "safety_intake", "coordinator", "route_request", "coordinator", "offer_slots", "book_slot"
    ]
    agent, _, outcome, tool_calls, _ = steps[4]
    assert (agent, outcome, [call["tool"] for call in tool_calls]) == ("appointment", "OK", ["search_slots"])
    # Then the request pauses, waiting for the patient to pick one.
    assert tuple(steps[5]) == ("appointment", "book_slot", "INTERRUPTED", [], {"offered_slot_ids": slot_ids})


def test_the_patient_sees_the_times_held_for_them(app: FastAPI, fake_llm, bookable_department) -> None:
    code, slot_ids, day = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)

    run = _submit(patient, "I want a visit next week")

    # Best first, in hospital time, as the agent offered them.
    assert run["offered_slots"] == [
        {"id": slot_ids[0], "starts_at": f"{day}T09:00:00", "doctor": "Dr. Test"},
        {"id": slot_ids[1], "starts_at": f"{day}T10:00:00", "doctor": "Dr. Test"},
        {"id": slot_ids[2], "starts_at": f"{day}T11:00:00", "doctor": "Dr. Test"},
    ]
    assert (run["asked_from"], run["asked_to"], run["exact_match"], run["no_slots"]) == (None, None, True, None)
    assert _sign_up(app).get(f"/api/patient/requests/{run['id']}").status_code == 404  # another patient


def test_a_time_taken_since_it_was_offered_is_no_longer_shown(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, ten, eleven), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    fake_llm.intent, fake_llm.plan = "STATUS", ["routing"]
    someone_else = _submit(_sign_up(app), "Where is my letter?")["id"]  # holds nothing itself
    with app.state.engine.begin() as connection:
        # 09:00 was offered to someone else after this hold ran out, but theirs ran out too: free again.
        connection.execute(
            text("UPDATE appointment_slots SET held_by_run_id = :run_id, held_until = now() - interval '1 minute' WHERE id = :id"),
            {"id": nine, "run_id": someone_else},
        )
        # 10:00 has been offered to someone else since.
        connection.execute(
            text("UPDATE appointment_slots SET held_by_run_id = :run_id, held_until = now() + interval '15 minutes' WHERE id = :id"),
            {"id": ten, "run_id": someone_else},
        )
        # 11:00 has started (as if the patient waited for days).
        connection.execute(
            text("UPDATE appointment_slots SET start_time = now() - interval '1 hour', end_time = now() WHERE id = :id"),
            {"id": eleven},
        )

    shown = patient.get(f"/api/patient/requests/{run_id}").json()["offered_slots"]

    assert [slot["id"] for slot in shown] == [nine]


def test_no_times_are_shown_once_the_request_stops_waiting(app: FastAPI, fake_llm, bookable_department) -> None:
    code, _, _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    with app.state.engine.begin() as connection:
        connection.execute(text("UPDATE workflow_runs SET status = 'ESCALATED' WHERE id = :id"), {"id": run_id})

    assert patient.get(f"/api/patient/requests/{run_id}").json()["offered_slots"] == []


def test_no_free_times_finishes_the_request_without_holding_any(app: FastAPI, fake_llm, bookable_department) -> None:
    code, _, _ = bookable_department
    _book_in(fake_llm, code)
    fake_llm.offer = []  # the LLM found nothing to offer

    run = _submit(_sign_up(app), "I want a visit next week")

    assert run["status"] == "COMPLETED"
    assert (run["no_slots"], run["offered_slots"]) == (True, [])
    [(current_step, no_slots)] = _rows(
        app, "SELECT current_step, snapshot->'no_slots' FROM workflow_runs WHERE id = :id", run["id"]
    )
    assert (current_step, no_slots) == ("no_slots", True)
    assert _held(app, run["id"]) == []


def test_when_the_appointment_llm_fails_the_request_goes_to_staff(app: FastAPI, fake_llm, bookable_department) -> None:
    code, _, _ = bookable_department
    _book_in(fake_llm, code)
    fake_llm.offer = TimeoutError()

    run = _submit(_sign_up(app), "I want a visit next week")

    assert run["status"] == "ESCALATED"
    cases = _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("SYSTEM_FAILURE", "NORMAL")]
    assert _held(app, run["id"]) == []
    [(outcome,)] = _rows(app, "SELECT outcome FROM workflow_steps WHERE run_id = :id AND node = 'offer_slots'", run["id"])
    assert outcome == "FAILED"


def test_when_the_coordinator_llm_fails_after_the_booking_the_request_goes_to_staff_and_keeps_it(
    app: FastAPI, fake_llm, bookable_department
) -> None:
    code, (nine, _, _), _ = bookable_department
    _book_in(fake_llm, code)
    fake_llm.plan = ["routing", "appointment", TimeoutError()]
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]

    assert _reply(patient, run_id, nine).status_code == 200

    run = patient.get(f"/api/patient/requests/{run_id}").json()
    assert run["status"] == "ESCALATED"
    assert run["appointment"]["starts_at"].endswith("T09:00:00")  # the booking stays, and shows
    cases = _rows(app, "SELECT type, priority FROM escalations WHERE workflow_run_id = :id", run_id)
    assert cases == [("SYSTEM_FAILURE", "NORMAL")]
    assert _slots(app, [nine]) == [(nine, "BOOKED", None)]
    steps = _rows(app, "SELECT node, outcome FROM workflow_steps WHERE run_id = :id ORDER BY seq", run_id)
    assert steps[-3:] == [("book_slot", "INTERRUPTED"), ("book_slot", "OK"), ("coordinator", "FAILED")]


def test_no_times_are_looked_for_when_routing_is_unsure(app: FastAPI, fake_llm, bookable_department) -> None:
    code, _, _ = bookable_department
    _book_in(fake_llm, code)
    fake_llm.route = RoutingVerdict(department=code, visit_type="NEW", confidence=0.3, reason="Unsure.")

    run = _submit(_sign_up(app), "Please help me with my dad")

    assert run["status"] == "ESCALATED"
    cases = _rows(app, "SELECT type FROM escalations WHERE workflow_run_id = :id", run["id"])
    assert cases == [("LOW_CONFIDENCE",)]
    nodes = _rows(app, "SELECT node FROM workflow_steps WHERE run_id = :id ORDER BY seq", run["id"])
    assert [node for (node,) in nodes] == ["safety_intake", "coordinator", "route_request", "coordinator"]


# Booking


def _reply(patient: TestClient, run_id: int, slot_id: int):
    """The patient picks this time for their request."""
    return patient.post(f"/api/patient/requests/{run_id}/reply", json={"slot_id": slot_id})


def _slots(app: FastAPI, slot_ids: list[int]) -> list[tuple]:
    """(id, status, held_by_run_id) for these slots, by id."""
    with app.state.engine.connect() as connection:
        rows = connection.execute(
            text("SELECT id, status, held_by_run_id FROM appointment_slots WHERE id = ANY(:ids) ORDER BY id"),
            {"ids": slot_ids},
        ).all()
    return [tuple(row) for row in rows]


def test_the_patient_books_one_of_the_times(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, ten, eleven), day = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]

    response = _reply(patient, run_id, ten)

    assert response.status_code == 200
    [(appointment_id,)] = _rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id)
    [appointment] = _rows(
        app,
        "SELECT a.id, a.status, a.slot_id, d.full_name, dep.code, a.visit_type, a.reason, a.idempotency_key "
        "FROM appointments a JOIN doctors d ON d.id = a.doctor_id JOIN departments dep ON dep.id = a.department_id "
        "WHERE a.workflow_run_id = :id",
        run_id,
    )
    assert tuple(appointment) == (
        appointment_id, "CONFIRMED", ten, "Dr. Test", code, "NEW", f"Booked from request WR-{run_id}", f"{run_id}:book"
    )
    # The chosen time is booked; the other two are free again at once, for anyone.
    assert _slots(app, [nine, ten, eleven]) == [(nine, "AVAILABLE", None), (ten, "BOOKED", None), (eleven, "AVAILABLE", None)]
    [(status, current_step, booked)] = _rows(
        app, "SELECT status, current_step, (snapshot->>'appointment_id')::bigint FROM workflow_runs WHERE id = :id", run_id
    )
    assert (status, current_step, booked) == ("COMPLETED", "booked", appointment_id)
    # The patient acted, not an agent.
    events = _rows(
        app,
        "SELECT action, entity_id, actor_agent FROM audit_events "
        "WHERE workflow_run_id = :id AND action IN ('appointment.book', 'slot.release') ORDER BY action, entity_id",
        run_id,
    )
    assert events == [("appointment.book", appointment_id, None), ("slot.release", nine, None), ("slot.release", eleven, None)]
    # The patient's pick hands the request back to the workflow; the appointment agent finishes it.
    changes = _rows(
        app,
        "SELECT metadata, actor_agent FROM audit_events WHERE workflow_run_id = :id "
        "AND action = 'workflow.status_change' ORDER BY id",
        run_id,
    )
    assert [tuple(change) for change in changes[-2:]] == [
        ({"from": "WAITING_PATIENT_INPUT", "to": "RUNNING"}, None), ({"from": "RUNNING", "to": "COMPLETED"}, "appointment")
    ]

    # The page shows the booking, read back from the database, and no times to pick any more.
    shown = patient.get(f"/api/patient/requests/{run_id}").json()
    assert shown["offered_slots"] == []
    saved = shown["appointment"]
    assert {key: saved[key] for key in ("id", "starts_at", "doctor", "department")} == {
        "id": appointment_id, "starts_at": f"{day}T10:00:00", "doctor": "Dr. Test", "department": "Test Clinic"
    }
    assert saved["created_at"]


def test_a_time_taken_since_cannot_be_booked(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, ten, eleven), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    fake_llm.intent, fake_llm.plan = "STATUS", ["routing"]
    someone_else = _submit(_sign_up(app), "Where is my letter?")["id"]  # holds nothing itself
    with app.state.engine.begin() as connection:
        # This hold ran out, and 10:00 has been offered to someone else since.
        connection.execute(
            text("UPDATE appointment_slots SET held_by_run_id = :run_id, held_until = now() + interval '15 minutes' WHERE id = :id"),
            {"id": ten, "run_id": someone_else},
        )

    response = _reply(patient, run_id, ten)

    assert response.status_code == 409
    assert _rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id) == []
    assert patient.get(f"/api/patient/requests/{run_id}").json()["status"] == "WAITING_PATIENT_INPUT"
    assert _held(app, run_id) == [nine, eleven]  # the patient can still pick one of these


def test_a_time_that_clashes_with_another_visit_cannot_be_booked(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (_, ten, _), day = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    # Since the times were offered, the patient was booked from 10:15 to 10:45 another way.
    with app.state.engine.begin() as connection:
        connection.execute(
            text(
                "WITH other AS ("
                "  INSERT INTO appointment_slots (doctor_id, start_time, end_time, status) "
                "  SELECT doctor_id, start_time + interval '15 minutes', end_time + interval '15 minutes', 'BOOKED' "
                "  FROM appointment_slots WHERE id = :ten RETURNING id, doctor_id) "
                "INSERT INTO appointments (patient_id, department_id, doctor_id, slot_id, visit_type, reason) "
                "SELECT r.patient_id, d.department_id, other.doctor_id, other.id, 'NEW', 'Test visit' "
                "FROM other JOIN doctors d ON d.id = other.doctor_id, workflow_runs r WHERE r.id = :run_id"
            ),
            {"ten": ten, "run_id": run_id},
        )

    assert _reply(patient, run_id, ten).status_code == 409
    assert _rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id) == []


def test_a_time_that_has_started_cannot_be_booked(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, _, _), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    with app.state.engine.begin() as connection:  # as if the patient left the page open for days
        connection.execute(
            text("UPDATE appointment_slots SET start_time = now() - interval '1 hour', end_time = now() WHERE id = :id"),
            {"id": nine},
        )

    assert _reply(patient, run_id, nine).status_code == 409
    assert _rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id) == []


def test_only_the_patients_own_offered_times_can_be_booked_once(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, ten, _), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]

    assert _reply(patient, run_id, 999999999).status_code == 400  # not one of the times offered
    assert _reply(_sign_up(app), run_id, nine).status_code == 404  # someone else's request
    assert _reply(patient, run_id, nine).status_code == 200
    assert _reply(patient, run_id, ten).status_code == 409  # already booked: not waiting any more
    assert len(_rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id)) == 1


def test_booking_the_same_request_twice_gives_back_the_first_booking(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, ten, _), _ = bookable_department
    _book_in(fake_llm, code)
    run_id = _submit(_sign_up(app), "I want a visit next week")["id"]

    with app.state.session_factory() as db:
        first = book_offered_slot(db, run_id, nine)
        second = book_offered_slot(db, run_id, ten)  # a second click, even on another time

    assert first == second
    assert _rows(app, "SELECT slot_id FROM appointments WHERE workflow_run_id = :id", run_id) == [(nine,)]
    assert _slots(app, [ten]) == [(ten, "AVAILABLE", None)]


def test_two_patients_booking_the_same_time_at_once_only_one_gets_it(
    app: FastAPI, fake_llm, bookable_department
) -> None:
    code, (nine, _, _), _ = bookable_department
    # Routed to the test department, but nothing held, so 09:00 is free for both.
    fake_llm.route = RoutingVerdict(department=code, visit_type="NEW", confidence=0.9, reason="Test.")
    run_ids = [_submit(_sign_up(app), "Book a visit")["id"] for _ in range(2)]
    start = threading.Barrier(2, timeout=10)  # fails the test instead of hanging if one thread never gets there

    def book(run_id: int) -> int | None:
        with app.state.session_factory() as db:
            start.wait()  # both try at the same moment
            return book_offered_slot(db, run_id, nine)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(book, run_ids))

    winners = [run_id for run_id, result in zip(run_ids, results) if result is not None]
    assert len(winners) == 1 and None in results
    assert _rows(app, "SELECT workflow_run_id FROM appointments WHERE slot_id = :id", nine) == [(winners[0],)]


# Pausing for the pick, and resuming


def test_the_booking_goes_back_to_the_coordinator_and_on_to_documents(
    app: FastAPI, fake_llm, bookable_department
) -> None:
    code, (nine, _, _), _ = bookable_department
    _book_in(fake_llm, code)
    fake_llm.plan = ["routing", "appointment", "documents"]
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    assert _saved(app, run_id)  # paused, waiting for the pick

    _reply(patient, run_id, nine)

    run = patient.get(f"/api/patient/requests/{run_id}").json()
    assert (run["status"], run["missing_documents"]) == ("COMPLETED", [])
    steps = _rows(app, "SELECT seq, agent, node, outcome FROM workflow_steps WHERE run_id = :id ORDER BY seq", run_id)
    assert [tuple(step[1:]) for step in steps] == [
        ("safety", "safety_intake", "OK"), ("coordinator", "coordinator", "OK"), ("routing", "route_request", "OK"),
        ("coordinator", "coordinator", "OK"), ("appointment", "offer_slots", "OK"),
        ("appointment", "book_slot", "INTERRUPTED"), ("appointment", "book_slot", "OK"),
        ("coordinator", "coordinator", "OK"), ("documents", "check_documents", "OK"), ("coordinator", "coordinator", "OK"),
    ]
    assert [step[0] for step in steps] == list(range(1, 11))
    assert "appointment: BOOKED" in fake_llm.reported[-2]
    assert not _saved(app, run_id)  # finished: the saved state is gone


def test_a_second_pick_while_the_first_is_being_booked_is_turned_away(
    app: FastAPI, fake_llm, bookable_department, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, (nine, ten, _), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    monkeypatch.setattr(patient_api, "resume_request", lambda *args: None)  # the booking hasn't run yet

    assert _reply(patient, run_id, nine).status_code == 200
    second = _reply(patient, run_id, ten)

    assert (second.status_code, second.json()["detail"]) == (409, "This request isn't waiting for a time any more.")
    [(status, current_step)] = _rows(app, "SELECT status, current_step FROM workflow_runs WHERE id = :id", run_id)
    assert (status, current_step) == ("RUNNING", "book_slot")
    [(change, agent)] = _rows(
        app,
        "SELECT metadata, actor_agent FROM audit_events WHERE workflow_run_id = :id "
        "AND action = 'workflow.status_change' ORDER BY id DESC LIMIT 1",
        run_id,
    )
    assert (change, agent) == ({"from": "WAITING_PATIENT_INPUT", "to": "RUNNING"}, None)  # the patient acted
    with app.state.session_factory() as db:
        assert resume_waiting(db, run_id, user_id=0) is False  # not waiting: nothing changes


def test_a_time_taken_after_the_check_sends_the_request_back_to_waiting(
    app: FastAPI, fake_llm, bookable_department, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, (nine, ten, eleven), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    fake_llm.intent, fake_llm.plan = "STATUS", ["routing"]
    someone_else = _submit(_sign_up(app), "Where is my letter?")["id"]  # holds nothing itself
    with app.state.engine.begin() as connection:  # 10:00 goes to someone else just after the check
        connection.execute(
            text("UPDATE appointment_slots SET held_by_run_id = :run_id, held_until = now() + interval '15 minutes' WHERE id = :id"),
            {"id": ten, "run_id": someone_else},
        )
    monkeypatch.setattr(patient_api, "can_book", lambda *args: True)  # as if the check ran just before that
    fake_llm.intent, fake_llm.plan = "BOOK", ["routing", "appointment"]

    assert _reply(patient, run_id, ten).status_code == 200

    run = patient.get(f"/api/patient/requests/{run_id}").json()
    assert (run["status"], run["appointment"]) == ("WAITING_PATIENT_INPUT", None)
    assert [slot["id"] for slot in run["offered_slots"]] == [nine, eleven]
    nodes = _rows(app, "SELECT node, outcome FROM workflow_steps WHERE run_id = :id ORDER BY seq", run_id)
    assert nodes[-3:] == [("book_slot", "INTERRUPTED"), ("book_slot", "OK"), ("book_slot", "INTERRUPTED")]

    assert _reply(patient, run_id, nine).status_code == 200  # another pick books
    assert patient.get(f"/api/patient/requests/{run_id}").json()["status"] == "COMPLETED"


def test_a_waiting_request_with_no_saved_pause_fails_when_picked(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, _, _), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]
    with open_checkpointer(app.state.settings.database_url) as checkpointer:  # as if it waited from before step 2
        checkpointer.delete_thread(f"{run_id}:1")

    assert _reply(patient, run_id, nine).status_code == 200

    [(status, error)] = _rows(app, "SELECT status, error FROM workflow_runs WHERE id = :id", run_id)
    assert (status, error) == ("FAILED", {"code": "NothingToResume", "message": "Stopped unexpectedly after the start."})
    assert _rows(app, "SELECT id FROM appointments WHERE workflow_run_id = :id", run_id) == []


def test_the_resumed_run_is_traced_as_the_same_request_and_attempt(app: FastAPI, fake_llm, bookable_department) -> None:
    code, (nine, _, _), _ = bookable_department
    _book_in(fake_llm, code)
    patient = _sign_up(app)
    run_id = _submit(patient, "I want a visit next week")["id"]

    with collect_runs() as traces:
        _reply(patient, run_id, nine)

    [trace] = traces.traced_runs
    assert trace.name == "workflow"
    assert (trace.extra["metadata"]["run_id"], trace.extra["metadata"]["attempt"]) == (run_id, 1)


# Failures and retry


def test_an_unexpected_error_marks_the_request_failed_and_staff_can_retry_it(
    app: FastAPI, fake_llm, monkeypatch: pytest.MonkeyPatch
) -> None:
    def database_gone(db):
        raise RuntimeError("the database went away, with patient text in the message")

    # Breaks the routing step outside its LLM call, which the agents do not handle themselves.
    list_departments = department_service.list_departments
    monkeypatch.setattr(department_service, "list_departments", database_gone)
    patient = _sign_up(app)

    run = _submit(patient, "Book a cardiology visit")

    assert run["status"] == "FAILED"
    [(error, attempt)] = _rows(app, "SELECT error, attempt FROM workflow_runs WHERE id = :id", run["id"])
    # The error's type only: its text could hold patient data.
    assert (error, attempt) == ({"code": "RuntimeError", "message": "Stopped unexpectedly after coordinator."}, 1)
    events = _rows(
        app, "SELECT metadata FROM audit_events WHERE workflow_run_id = :id AND action = 'workflow.status_change'", run["id"]
    )
    assert events == [({"from": "RUNNING", "to": "FAILED", "error": "RuntimeError"},)]

    monkeypatch.setattr(department_service, "list_departments", list_departments)  # the database is back
    fake_llm.route = RoutingVerdict(department="cardiology", visit_type="NEW", confidence=0.9, reason="Back up.")
    staff = _sign_up(app, "STAFF")

    response = staff.post(f"/api/staff/runs/{run['id']}/retry")

    assert (response.status_code, response.json()) == (202, {"attempt": 2})
    assert patient.get(f"/api/patient/requests/{run['id']}").json()["status"] == "COMPLETED"
    steps = staff.get(f"/api/staff/runs/{run['id']}").json()["steps"]
    # The first attempt's steps stay as history; the retry's steps follow them, from the start.
    assert [(s["seq"], s["node"], s["attempt"]) for s in steps] == [
        (1, "safety_intake", 1), (2, "coordinator", 1),
        (3, "safety_intake", 2), (4, "coordinator", 2), (5, "route_request", 2), (6, "coordinator", 2),
    ]
    retried = _rows(app, "SELECT metadata FROM audit_events WHERE workflow_run_id = :id AND action = 'workflow.retry'", run["id"])
    assert retried == [({"from": "FAILED", "attempt": 2},)]
    # The requests list shows it once, decided by the latest attempt.
    listed = [r for r in staff.get("/api/staff/runs").json() if r["id"] == run["id"]]
    assert [(r["status"], r["routing"]["result"]) for r in listed] == [("COMPLETED", "ROUTED")]


def test_a_stuck_request_can_be_retried(app: FastAPI, fake_llm) -> None:
    patient = _sign_up(app)
    run_id = _submit(patient, "Book a cardiology visit")["id"]
    # As if the server restarted mid-run: still RUNNING, and no progress for 11 minutes.
    with app.state.engine.begin() as connection:
        connection.execute(
            text("UPDATE workflow_runs SET status = 'RUNNING', updated_at = now() - interval '11 minutes' WHERE id = :id"),
            {"id": run_id},
        )
    staff = _sign_up(app, "STAFF")

    assert staff.get(f"/api/staff/runs/{run_id}").json()["run"]["stuck"] is True
    assert patient.get(f"/api/patient/requests/{run_id}").json()["stuck"] is True

    assert staff.post(f"/api/staff/runs/{run_id}/retry").status_code == 202
    assert patient.get(f"/api/patient/requests/{run_id}").json()["status"] == "COMPLETED"


def test_only_failed_or_stuck_requests_can_be_retried(app: FastAPI, fake_llm) -> None:
    patient = _sign_up(app)
    completed = _submit(patient, "Book a cardiology visit")["id"]
    staff = _sign_up(app, "STAFF")

    response = staff.post(f"/api/staff/runs/{completed}/retry")

    assert (response.status_code, response.json()["detail"]) == (409, "Only a failed or stuck request can be retried.")
    assert staff.post("/api/staff/runs/999999999/retry").status_code == 404
    assert patient.post(f"/api/staff/runs/{completed}/retry").status_code == 403


# Tracing


def test_the_trace_names_the_request_and_attempt(app: FastAPI, fake_llm) -> None:
    patient = _sign_up(app)

    with collect_runs() as traces:  # collects what LangSmith would be sent
        run_id = _submit(patient, "Book a cardiology visit")["id"]

    [trace] = traces.traced_runs
    assert trace.name == "workflow"
    assert (trace.extra["metadata"]["run_id"], trace.extra["metadata"]["attempt"]) == (run_id, 1)
