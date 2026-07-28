"""The tool the appointment agent's LLM may call to find free times.

It is made fresh for each run, tied to that run's patient and department, so the LLM only chooses dates
and times: it can never search another department or see another patient's visits. Code checks the
dates first, and a range it can't search goes back to the LLM as a message saying what to fix.
"""

from collections import Counter
from datetime import date, time, timedelta

from langchain_core.tools import BaseTool, tool
from sqlalchemy.orm import Session

from app.config import Settings
from app.services import appointment

PER_DAY = 3  # distinct times kept for each day, so a search over several days shows them all
MAX_SLOTS = 15  # times returned in all
# Rows read before spreading them over the days. The times kept come from the first few days,
# which 500 rows easily cover.
FETCH_LIMIT = 500


def check_dates(date_from: date, date_to: date, today: date, horizon_days: int) -> str | None:
    """None when the range can be searched, otherwise a message telling the LLM what to fix."""
    last_day = today + timedelta(days=horizon_days)
    if date_from < today:
        return f"date_from {date_from} is in the past. Today is {today}."
    if date_to < date_from:
        return f"date_to {date_to} is before date_from {date_from}."
    if date_to > last_day:
        return f"Appointments can only be booked up to {last_day}, {horizon_days} days from today."
    return None


def spread_over_days(rows, per_day: int = PER_DAY, total: int = MAX_SLOTS) -> list:
    """Of rows sorted soonest first: the first `per_day` distinct start times of each day, `total` at most.

    When two doctors are free at the same time only the first is kept, so a time never shows twice.
    """
    kept, seen, count_by_day = [], set(), Counter()
    for row in rows:
        starts_at = row["starts_at"]
        if starts_at in seen or count_by_day[starts_at.date()] == per_day:
            continue
        seen.add(starts_at)
        count_by_day[starts_at.date()] += 1
        kept.append(row)
        if len(kept) == total:
            break
    return kept


def make_appointment_tools(
    db: Session, settings: Settings, *, patient_id: int, department_id: int, today: date, found: dict[int, dict]
) -> list[BaseTool]:
    """The appointment agent's tools for one run. `today` is the hospital's date, the same one the LLM is told.

    Every slot search_slots returns is also added to `found`, by slot_id, so the agent can check that the
    LLM only offers times the tool really found.
    """

    @tool
    def search_slots(
        date_from: date, date_to: date, earliest: time | None = None, latest: time | None = None
    ) -> list[dict] | str:
        """Free appointment times in this patient's department, soonest first: up to 3 a day, at most 15.

        date_from and date_to are the first and last day to search, as YYYY-MM-DD; both are included.
        earliest and latest are optional, as HH:MM: only times starting at or after earliest, and before latest.
        For a morning use latest 12:00; for an afternoon use earliest 12:00.
        Returns a message instead when the dates can't be searched.
        """
        problem = check_dates(date_from, date_to, today, settings.booking_horizon_days)
        if problem:
            return problem
        rows = appointment.search_free_slots(
            db,
            department_id=department_id,
            patient_id=patient_id,
            date_from=date_from,
            date_to=date_to,
            time_zone=settings.hospital_tz,
            earliest=time.min if earliest is None else earliest,
            latest=time.max if latest is None else latest,
            limit=FETCH_LIMIT,
        )
        slots = [
            {
                "slot_id": row["id"],
                "date": row["starts_at"].date().isoformat(),
                "day": row["starts_at"].strftime("%A"),
                "time": row["starts_at"].strftime("%H:%M"),
                "doctor": row["doctor"],
            }
            for row in spread_over_days(rows)
        ]
        found.update((slot["slot_id"], slot) for slot in slots)
        return slots

    return [search_slots]
