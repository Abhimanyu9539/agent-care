"""The tool loop the agents share (app/llm/tools.py), with a scripted model in place of the LLM. No database or LLM needed."""

import json
from datetime import date

import pytest
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel

from app.agents.routing.schema import RoutingVerdict
from app.llm.tools import call_with_tools
from tests.fakes import ScriptedModel, calls


@tool
def list_departments() -> list[dict]:
    """Departments."""
    return [{"code": "cardiology"}, {"code": "ent"}]


@tool
def get_patient_history() -> list[dict]:
    """Visits."""
    return [{"department": "cardiology", "status": "COMPLETED"}]


@tool
def days_until(day: date) -> list[int] | str:
    """Days from 2026-11-20 until `day`, or a message when the day is in the past."""
    days = (day - date(2026, 11, 20)).days
    return [days] if days >= 0 else "That day is in the past."


class Answer(BaseModel):
    """The final answer."""

    days: int


def _tool_results(messages: list) -> list:
    return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage)]


def test_runs_the_tools_the_llm_asks_for_until_it_answers() -> None:
    verdict_args = {"department": "cardiology", "visit_type": "FOLLOW_UP", "confidence": 0.9, "reason": "Seen before."}
    model = ScriptedModel(
        calls(("list_departments", {}), ("get_patient_history", {})),  # both tools in one reply
        calls(("RoutingVerdict", verdict_args)),
    )

    verdict, tool_calls, tokens = call_with_tools(
        model, "You route requests.", "Book my follow-up", [list_departments, get_patient_history], RoutingVerdict
    )

    assert verdict.model_dump() == verdict_args
    assert [(c["tool"], c["result_ref"], c["ok"]) for c in tool_calls] == [
        ("list_departments", "2 found", True), ("get_patient_history", "1 found", True)
    ]
    assert tokens == {"tokens_in": 200, "tokens_out": 20}
    assert model.sent[0][0] == SystemMessage("You route requests.")
    # The second time, the LLM was handed both tool results.
    assert _tool_results(model.sent[1]) == [list_departments.invoke({}), get_patient_history.invoke({})]


def test_a_reply_without_a_tool_call_is_an_error() -> None:
    model = ScriptedModel(AIMessage(content="I think cardiology."))

    with pytest.raises(ValueError, match="without calling a tool"):
        call_with_tools(model, "You route requests.", "Book my follow-up", [list_departments], RoutingVerdict)


def test_a_message_from_a_tool_goes_back_to_the_llm() -> None:
    model = ScriptedModel(
        calls(("days_until", {"day": "2026-11-19"})),
        calls(("days_until", {"day": "2026-11-23"})),
        calls(("Answer", {"days": 3})),
    )

    answer, tool_calls, _ = call_with_tools(model, "Count days.", "How long until Monday?", [days_until], Answer)

    assert answer == Answer(days=3)
    assert [(c["ok"], c["result_ref"]) for c in tool_calls] == [(False, "message"), (True, "1 found")]
    assert _tool_results(model.sent[1]) == ["That day is in the past."]


def test_arguments_that_dont_fit_go_back_to_the_llm() -> None:
    model = ScriptedModel(
        calls(("days_until", {"day": "tomorrow"})),  # not a date
        calls(("Answer", {"days": 1})),
    )

    answer, tool_calls, _ = call_with_tools(model, "Count days.", "How long until tomorrow?", [days_until], Answer)

    assert answer == Answer(days=1)
    assert [(c["ok"], c["result_ref"]) for c in tool_calls] == [(False, "message")]
    [message] = _tool_results(model.sent[1])
    assert "days_until" in message and "day" in message
