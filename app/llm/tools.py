"""The tool loop every agent shares: its LLM looks things up with tools, then gives its answer.

The LLM asks for a tool, we run it and hand back the result, until it answers by calling the answer form
(a Pydantic model the LLM is given as if it were one more tool).
"""

import json
import time

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError

MAX_ROUNDS = 5  # LLM replies per request: enough for a few tool calls and the answer, with room to spare


def call_with_tools(
    model, system_prompt: str, masked_text: str, tools: list[BaseTool], answer_form: type[BaseModel]
) -> tuple[BaseModel, list[dict], dict]:
    """Run the tools the LLM asks for until it calls `answer_form`. Returns the answer, the tool calls and the tokens.

    `model` already has the tools and the answer form bound to it. A tool returns a list of what it found,
    or a str message when it can't run, such as dates it can't search. Arguments that don't fit a tool
    also go back to the LLM as a message, so it can try again. Raises ValueError when a reply calls no
    tool, or no answer comes in MAX_ROUNDS replies.
    """
    by_name = {t.name: t for t in tools}
    messages = [SystemMessage(system_prompt), HumanMessage(masked_text)]
    tool_calls = []
    tokens = {"tokens_in": 0, "tokens_out": 0}

    for _ in range(MAX_ROUNDS):
        reply = model.invoke(messages)
        usage = reply.usage_metadata or {}
        tokens["tokens_in"] += usage.get("input_tokens", 0)
        tokens["tokens_out"] += usage.get("output_tokens", 0)
        if not reply.tool_calls:
            raise ValueError("The LLM replied without calling a tool.")
        messages.append(reply)

        for call in reply.tool_calls:
            if call["name"] == answer_form.__name__:
                return answer_form(**call["args"]), tool_calls, tokens
            started = time.perf_counter()
            try:
                result = by_name[call["name"]].invoke(call["args"])
            except ValidationError as error:
                result = f"Those arguments don't fit {call['name']}: {error}"
            found = not isinstance(result, str)
            tool_calls.append({
                "tool": call["name"],
                "args": call["args"],
                "ok": found,
                "ms": round((time.perf_counter() - started) * 1000),
                "result_ref": f"{len(result)} found" if found else "message",
            })
            messages.append(ToolMessage(json.dumps(result), tool_call_id=call["id"]))

    raise ValueError(f"The LLM gave no {answer_form.__name__} in {MAX_ROUNDS} replies.")
