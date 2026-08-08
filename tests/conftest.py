"""Shared test setup.

Environment defaults are set before any test imports `app.main`,
which builds the app at import time and needs `SECRET_KEY`.

Tests run against the real database. Test accounts use emails like test-<random>@example.com,
and they and everything they created are deleted after each test, so the seed data is never touched.
"""

import os

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("APP_ENV", "test")
os.environ["LANGSMITH_TRACING"] = "false"  # tests never send traces, even when .env turns tracing on

from collections.abc import Iterator  # noqa: E402 (imports after the environment defaults)
from datetime import date, timedelta  # noqa: E402

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.agents.appointment import agent as appointment_agent  # noqa: E402
from app.agents.appointment.schema import SlotOffer  # noqa: E402
from app.agents.coordinator import agent as coordinator_agent  # noqa: E402
from app.agents.coordinator.schema import CoordinatorTurn  # noqa: E402
from app.agents.routing import agent as routing_agent  # noqa: E402
from app.agents.routing.schema import RoutingVerdict  # noqa: E402
from app.agents.safety import agent as safety_agent  # noqa: E402
from app.agents.safety.schema import SafetyVerdict  # noqa: E402
from app.agents.status import agent as status_agent  # noqa: E402
from app.agents.status.schema import StatusMatches  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

TEST_USERS = "SELECT id FROM users WHERE email LIKE 'test-%@example.com'"


@pytest.fixture
def app() -> Iterator[FastAPI]:
    # No API key: unless a test uses `fake_llm`, the LLM step fails, as it would with the key removed.
    app = create_app(Settings(_env_file=None, secret_key="test-secret", open_router_api_key=None))
    yield app
    # Children first, so no foreign key blocks a delete.
    with app.state.engine.begin() as connection:
        connection.execute(text(f"DELETE FROM audit_events WHERE actor_user_id IN ({TEST_USERS})"))
        connection.execute(
            text(
                "DELETE FROM patient_documents WHERE patient_id IN "
                f"(SELECT id FROM patient_profiles WHERE user_id IN ({TEST_USERS}))"
            )
        )
        connection.execute(
            text(
                "DELETE FROM escalations WHERE patient_id IN "
                f"(SELECT id FROM patient_profiles WHERE user_id IN ({TEST_USERS}))"
            )
        )
        connection.execute(
            text(
                "DELETE FROM appointments WHERE patient_id IN "
                f"(SELECT id FROM patient_profiles WHERE user_id IN ({TEST_USERS}))"
            )
        )
        test_runs = f"SELECT id FROM workflow_runs WHERE created_by IN ({TEST_USERS})"
        connection.execute(
            text(
                "UPDATE appointment_slots SET status = 'AVAILABLE', held_by_run_id = NULL, held_until = NULL "
                f"WHERE held_by_run_id IN ({test_runs})"
            )
        )
        # What the checkpointer saved for test runs (thread ids "<run id>:<attempt>").
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            connection.execute(
                text(f"DELETE FROM {table} WHERE split_part(thread_id, ':', 1) IN (SELECT id::text FROM ({test_runs}) t)")
            )
        connection.execute(text(f"DELETE FROM workflow_steps WHERE run_id IN ({test_runs})"))
        connection.execute(text(f"DELETE FROM workflow_runs WHERE created_by IN ({TEST_USERS})"))
        connection.execute(text(f"DELETE FROM patient_profiles WHERE user_id IN ({TEST_USERS})"))
        connection.execute(text(f"DELETE FROM users WHERE id IN ({TEST_USERS})"))
        # Departments a test added, with their doctors and slots (codes like test-<random>).
        test_departments = "SELECT id FROM departments WHERE code LIKE 'test-%'"
        connection.execute(
            text(
                "DELETE FROM appointment_slots WHERE doctor_id IN "
                f"(SELECT id FROM doctors WHERE department_id IN ({test_departments}))"
            )
        )
        connection.execute(text(f"DELETE FROM doctors WHERE department_id IN ({test_departments})"))
        connection.execute(text(f"DELETE FROM departments WHERE id IN ({test_departments})"))
    app.state.engine.dispose()


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


class FakeLLM:
    """Stands in for the safety, coordinator, routing, appointment and status LLMs, and remembers every text it was sent.

    Safety answers `category`. The coordinator answers `intent`, and on each turn the agent at that turn's
    place in `plan` (turn 0 before any agent has reported), or finish once `plan` runs out. It raises `plan`,
    or that turn's entry, when it is an exception. Routing answers `route`, or raises it when it is an
    exception. The appointment LLM really calls search_slots for the next 14 days, then offers `offer`:
    the first 3 times found when it is None, these slot ids when it is a list, or raises it when it is
    an exception. The status LLM answers `matches`, picks nothing when it is None, or raises it when it is
    an exception; it remembers the lines it was sent in `candidates`.
    """

    TOOL_CALLS = [{"tool": "list_departments", "args": {}, "ok": True, "ms": 1, "result_ref": "6 found"}]

    def __init__(self) -> None:
        self.category = "ADMIN"
        self.intent = "BOOK"
        self.plan: list[str | Exception] | Exception = ["routing"]
        self.route: RoutingVerdict | Exception = RoutingVerdict(
            department="cardiology", visit_type="NEW", confidence=0.9, reason="The fake LLM says so."
        )
        self.offer: list[int] | Exception | None = None
        self.matches: StatusMatches | Exception | None = None
        self.sent: list[str] = []
        self.reported: list[str] = []
        self.candidates: list[str] = []

    def safety(self, masked_text: str, settings: Settings) -> tuple[SafetyVerdict, dict]:
        self.sent.append(masked_text)
        return SafetyVerdict(category=self.category, reason="The fake LLM says so."), {"tokens_in": 10, "tokens_out": 5}

    def coordinator(self, masked_text: str, reported: str, first_intent: str | None, settings: Settings) -> tuple[CoordinatorTurn, dict]:
        self.sent.append(masked_text)
        self.reported.append(reported)
        if isinstance(self.plan, Exception):
            raise self.plan
        turn = len(reported.splitlines())  # one line per agent that has reported
        picked = self.plan[turn] if turn < len(self.plan) else "finish"
        if isinstance(picked, Exception):
            raise picked
        return CoordinatorTurn(intent=self.intent, next_agent=picked, reason="The fake LLM says so."), {"tokens_in": 15, "tokens_out": 6}

    def routing(self, masked_text: str, tools: list, settings: Settings) -> tuple[RoutingVerdict, list, dict]:
        self.sent.append(masked_text)
        if isinstance(self.route, Exception):
            raise self.route
        return self.route, self.TOOL_CALLS, {"tokens_in": 20, "tokens_out": 8}

    def appointment(self, masked_text: str, tools: list, settings: Settings, today: date) -> tuple[SlotOffer, list, dict]:
        self.sent.append(masked_text)
        if isinstance(self.offer, Exception):
            raise self.offer
        [search_slots] = tools
        args = {"date_from": today.isoformat(), "date_to": (today + timedelta(days=14)).isoformat()}
        found = search_slots.invoke(args)
        slot_ids = [slot["slot_id"] for slot in found[:3]] if self.offer is None else self.offer
        offer = SlotOffer(slot_ids=slot_ids, asked_from=None, asked_to=None, reason="The fake LLM says so.")
        tool_calls = [{"tool": "search_slots", "args": args, "ok": True, "ms": 1, "result_ref": f"{len(found)} found"}]
        return offer, tool_calls, {"tokens_in": 30, "tokens_out": 9}

    def status(self, masked_text: str, candidates: str, today: date, settings: Settings) -> tuple[StatusMatches, dict]:
        self.sent.append(masked_text)
        self.candidates.append(candidates)
        if isinstance(self.matches, Exception):
            raise self.matches
        matches = self.matches or StatusMatches(visit_ids=[], request_ids=[], reason="The fake LLM says so.")
        return matches, {"tokens_in": 25, "tokens_out": 7}


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    """Replace the real LLM calls, so tests never reach OpenRouter."""
    fake = FakeLLM()
    monkeypatch.setattr(safety_agent, "ask_llm", fake.safety)
    monkeypatch.setattr(coordinator_agent, "ask_llm", fake.coordinator)
    monkeypatch.setattr(routing_agent, "ask_llm", fake.routing)
    monkeypatch.setattr(appointment_agent, "ask_llm", fake.appointment)
    monkeypatch.setattr(status_agent, "ask_llm", fake.status)
    return fake
