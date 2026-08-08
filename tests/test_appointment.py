"""Finding free appointment times: the SQL search (app/services/appointment.py), the search_slots tool
(app/tools/appointment.py) and the appointment agent that offers times (app/agents/appointment/).

Needs the database running with the tables created (see README). Each test adds its own departments,
doctors, slots and patients in one session that is rolled back afterwards, so nothing it adds is saved,
and the results never depend on the day the seed data was loaded. The real LLM is never called.
"""

import uuid
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from langgraph.runtime import Runtime
from sqlalchemy import RowMapping, text
from sqlalchemy.orm import Session

from app.agents.appointment import agent as appointment_agent
from app.agents.appointment.agent import check_offer, offer_slots
from app.agents.appointment.prompt import build_prompt
from app.agents.appointment.schema import SlotOffer
from app.graph.state import WorkflowContext
from app.services import workflow
from app.services.appointment import can_book, hold_slots, search_free_slots
from app.tools.appointment import check_dates, make_appointment_tools, spread_over_days
from tests.fakes import ScriptedModel, calls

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


def _run(db: Session) -> RowMapping:
    """A request from a new patient user, as workflow.get_run returns it."""
    user_id = db.execute(
        text(
            "INSERT INTO users (email, full_name, password_hash, role) "
            "VALUES (:email, 'Test Patient', 'not-a-hash', 'PATIENT') RETURNING id"
        ),
        {"email": f"test-{uuid.uuid4().hex[:12]}@example.com"},
    ).scalar_one()
    run_id = db.execute(
        text(
            "INSERT INTO workflow_runs (patient_id, created_by, request_text) "
            "VALUES (:patient_id, :user_id, 'A visit, please') RETURNING id"
        ),
        {"patient_id": _patient(db), "user_id": user_id},
    ).scalar_one()
    return workflow.get_run(db, run_id)


def _hold(db: Session, slot_id: int, run_id: int, minutes_left: int) -> None:
    """Mark a slot HELD by a run, with this many minutes of the hold left (below 0: run out)."""
    db.execute(
        text(
            "UPDATE appointment_slots SET status = 'HELD', held_by_run_id = :run_id, "
            "  held_until = now() + :minutes * interval '1 minute' WHERE id = :id"
        ),
        {"id": slot_id, "run_id": run_id, "minutes": minutes_left},
    )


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
    _hold(db, _slot(db, doctor, DAY, "13:00"), _run(db)["id"], minutes_left=10)  # offered to someone else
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


def test_a_hold_that_has_run_out_is_free_again(db: Session) -> None:
    department = _department(db, "test-a")
    slot = _slot(db, _doctor(db, department, "Dr. Test"), DAY, "09:00")
    _hold(db, slot, _run(db)["id"], minutes_left=-1)

    assert _ids(db, department, _patient(db)) == [slot]


def test_holds_the_offered_slots_for_the_run(db: Session) -> None:
    department = _department(db, "test-a")
    doctor = _doctor(db, department, "Dr. Test")
    nine, ten, eleven = (_slot(db, doctor, DAY, at) for at in ("09:00", "10:00", "11:00"))
    run = _run(db)

    assert hold_slots(db, run, [eleven, nine, ten], minutes=15) == [eleven, nine, ten]  # in the order offered

    # now() is the same all through one transaction, so the hold ends exactly 15 minutes from it.
    rows = db.execute(
        text(
            "SELECT status, held_by_run_id, held_until = now() + interval '15 minutes' AS for_15_minutes "
            "FROM appointment_slots WHERE id = ANY(:ids)"
        ),
        {"ids": [nine, ten, eleven]},
    ).all()
    assert [tuple(row) for row in rows] == [("HELD", run["id"], True)] * 3
    assert _ids(db, department, _patient(db)) == []  # nobody else is offered them now
    events = db.execute(
        text("SELECT entity_id FROM audit_events WHERE action = 'slot.hold' AND workflow_run_id = :run_id"),
        {"run_id": run["id"]},
    ).scalars().all()
    assert sorted(events) == sorted([nine, ten, eleven])


def test_only_free_slots_are_held(db: Session) -> None:
    department = _department(db, "test-a")
    doctor = _doctor(db, department, "Dr. Test")
    run, other_run = _run(db), _run(db)
    free = _slot(db, doctor, DAY, "09:00")
    booked = _slot(db, doctor, DAY, "10:00", status="BOOKED")
    taken = _slot(db, doctor, DAY, "11:00")  # offered to another request since the search
    _hold(db, taken, other_run["id"], minutes_left=10)
    run_out = _slot(db, doctor, DAY, "12:00")
    _hold(db, run_out, other_run["id"], minutes_left=-1)

    assert hold_slots(db, run, [free, booked, taken, run_out], minutes=15) == [free, run_out]

    rows = db.execute(
        text("SELECT id, status, held_by_run_id FROM appointment_slots WHERE id = ANY(:ids)"),
        {"ids": [booked, taken]},
    ).all()
    assert sorted(tuple(row) for row in rows) == sorted([(booked, "BOOKED", None), (taken, "HELD", other_run["id"])])


def test_a_request_can_book_only_a_time_it_could_still_claim(db: Session) -> None:
    department = _department(db, "test-a")
    doctor = _doctor(db, department, "Dr. Test")
    run, other_run = _run(db), _run(db)
    free = _slot(db, doctor, DAY, "09:00")
    held_for_it = _slot(db, doctor, DAY, "10:00")
    _hold(db, held_for_it, run["id"], minutes_left=10)
    its_hold_ran_out = _slot(db, doctor, DAY, "11:00")  # the patient took longer than the hold
    _hold(db, its_hold_ran_out, run["id"], minutes_left=-1)
    taken = _slot(db, doctor, DAY, "12:00")  # offered to someone else since
    _hold(db, taken, other_run["id"], minutes_left=10)
    booked = _slot(db, doctor, DAY, "13:00", status="BOOKED")
    started = _slot(db, doctor, date.today() - timedelta(days=1), "09:00")

    assert [can_book(db, run["id"], slot) for slot in (free, held_for_it, its_hold_ran_out)] == [True] * 3
    assert [can_book(db, run["id"], slot) for slot in (taken, booked, started)] == [False] * 3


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
    found = {}
    [search_slots] = make_appointment_tools(
        db, app.state.settings, patient_id=_patient(db), department_id=department, today=date.today(), found=found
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
    # Everything it found is noted, so the agent can check what the LLM offers.
    assert set(found) == {nine, three}


def test_search_slots_tool_tells_the_llm_what_to_fix(app: FastAPI, db: Session) -> None:
    [search_slots] = make_appointment_tools(
        db, app.state.settings, patient_id=_patient(db), department_id=_department(db, "test-a"), today=TODAY, found={}
    )

    # A message back to the LLM instead of an error, so it can try again with better dates.
    assert "2026-11-20" in search_slots.invoke({"date_from": "2026-11-19", "date_to": "2026-11-20"})


def test_the_prompt_gives_the_llm_a_calendar() -> None:
    prompt = build_prompt(TODAY, horizon_days=30)

    assert "Friday 2026-11-20 (today)" in prompt
    assert "Saturday 2026-11-21 (tomorrow)" in prompt
    assert "Sunday 2026-12-20" in prompt  # the last bookable day
    assert "2026-12-21" not in prompt


@pytest.mark.parametrize(
    ("today", "sunday", "monday", "friday"),
    [
        (date(2026, 12, 13), "2026-12-13", "2026-12-14", "2026-12-18"),  # a Sunday: next week starts tomorrow
        (date(2026, 12, 9), "2026-12-13", "2026-12-14", "2026-12-18"),  # a Wednesday
        (date(2026, 12, 14), "2026-12-20", "2026-12-21", "2026-12-25"),  # a Monday
    ],
)
def test_the_prompt_says_which_days_this_week_and_next_week_are(today: date, sunday: str, monday: str, friday: str) -> None:
    prompt = build_prompt(today, horizon_days=30)

    assert f'"This week" is today until Sunday {sunday}.' in prompt
    assert f'"Next week" is Monday {monday} to Friday {friday}.' in prompt


SATURDAY, MONDAY, TUESDAY = date(2026, 11, 21), date(2026, 11, 23), date(2026, 11, 24)


def _found(*slots: tuple[int, date]) -> dict[int, dict]:
    """What search_slots found, by slot_id, from (slot_id, day) pairs."""
    return {
        slot_id: {"slot_id": slot_id, "date": day.isoformat(), "day": day.strftime("%A"), "time": "09:00", "doctor": "Dr. A"}
        for slot_id, day in slots
    }


FOUND = _found((1, MONDAY), (2, MONDAY), (3, TUESDAY), (4, TUESDAY))


def _offer(slot_ids: list[int], asked_from: date | None = None, asked_to: date | None = None) -> SlotOffer:
    return SlotOffer(slot_ids=slot_ids, asked_from=asked_from, asked_to=asked_to, reason="Test.")


def test_only_times_the_tool_found_are_offered() -> None:
    assert check_offer(_offer([1, 99, 1, 3]), FOUND)["slot_ids"] == [1, 3]  # 99 was never found; 1 only once
    assert check_offer(_offer([1, 2, 3, 4]), FOUND)["slot_ids"] == [1, 2, 3]  # 3 at most


def test_no_slots_when_nothing_offered_was_found() -> None:
    assert check_offer(_offer([99]), FOUND) == {"result": "NO_SLOTS", "reason": "Test."}
    assert check_offer(_offer([]), FOUND) == {"result": "NO_SLOTS", "reason": "Test."}


def test_an_offer_carries_the_days_asked_for() -> None:
    assert check_offer(_offer([1, 3], MONDAY, TUESDAY), FOUND) == {
        "result": "OFFERED",
        "slot_ids": [1, 3],
        "asked_from": "2026-11-23",
        "asked_to": "2026-11-24",
        "exact_match": True,
        "reason": "Test.",
    }


@pytest.mark.parametrize(
    ("asked_from", "asked_to", "exact"),
    [
        (SATURDAY, SATURDAY, False),  # asked for Saturday, offered Monday and Tuesday
        (MONDAY, TUESDAY, True),
        (MONDAY, None, False),  # one day asked for: Monday only, so Tuesday doesn't match
        (None, None, True),  # no day asked for: any day matches
    ],
)
def test_code_decides_whether_the_times_match_the_days_asked_for(
    asked_from: date | None, asked_to: date | None, exact: bool
) -> None:
    assert check_offer(_offer([1, 3], asked_from, asked_to), FOUND)["exact_match"] is exact  # Monday and Tuesday


def _state(db: Session, department_id: int) -> dict:
    """A request that the safety and routing steps have passed, routed to this department."""
    return {
        "run_id": 1,
        "request_text": "I want to schedule a visit for tomorrow",
        "patient_id": _patient(db),
        "patient_name": "Test Patient",
        "routing": {"result": "ROUTED", "department_id": department_id},
    }


def test_offers_the_nearest_times_when_the_day_asked_for_is_full(
    app: FastAPI, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = datetime.now(ZoneInfo(TZ)).date()
    tomorrow, after_tomorrow, week_ahead = (today + timedelta(days=n) for n in (1, 2, 7))
    department = _department(db, "test-a")
    nine = _slot(db, _doctor(db, department, "Dr. Test"), week_ahead, "09:00")  # nothing free tomorrow
    # What an LLM should do: search tomorrow, find nothing, search the next days, then offer what it found.
    # It also offers an id it made up, which code must drop.
    model = ScriptedModel(
        calls(("search_slots", {"date_from": tomorrow.isoformat(), "date_to": tomorrow.isoformat()})),
        calls(("search_slots", {"date_from": after_tomorrow.isoformat(), "date_to": week_ahead.isoformat()})),
        calls(("SlotOffer", {
            "slot_ids": [nine, 999999],
            "asked_from": tomorrow.isoformat(),
            "asked_to": tomorrow.isoformat(),
            "reason": "Nothing is free tomorrow.",
        })),
    )
    monkeypatch.setattr(appointment_agent, "make_model", lambda settings: model)

    update = offer_slots(_state(db, department), Runtime(context=WorkflowContext(settings=app.state.settings, db=db)))

    assert update["appointment"] == {
        "result": "OFFERED",
        "slot_ids": [nine],
        "asked_from": tomorrow.isoformat(),
        "asked_to": tomorrow.isoformat(),
        "exact_match": False,
        "reason": "Nothing is free tomorrow.",
    }
    assert [(c["tool"], c["result_ref"]) for c in update["tool_calls"]] == [
        ("search_slots", "0 found"), ("search_slots", "1 found")
    ]
    # The LLM was told what today is, in the hospital's time zone.
    assert f"{today:%A} {today.isoformat()} (today)" in model.sent[0][0].content


def test_fails_when_the_llm_cannot_run(app: FastAPI, db: Session) -> None:
    # The test settings have no API key, as if it had been removed.
    department = _department(db, "test-a")

    update = offer_slots(_state(db, department), Runtime(context=WorkflowContext(settings=app.state.settings, db=db)))

    assert update["appointment"]["result"] == "FAILED"
    assert update["llm_meta"]["error"] == "LLMNotConfigured"
