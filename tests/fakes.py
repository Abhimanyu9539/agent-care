"""A stand-in for the LLM. It lives under tests/ only, so nobody mistakes it for the real thing."""

from langchain_core.messages import AIMessage


class ScriptedModel:
    """Replies with the given messages in turn, and keeps what it was sent each time."""

    def __init__(self, *replies: AIMessage) -> None:
        self.replies = list(replies)
        self.sent: list[list] = []

    def bind_tools(self, tools: list, **kwargs) -> "ScriptedModel":
        """Like a real model's bind_tools, so agent code can use this in its place. The tools are ignored."""
        return self

    def invoke(self, messages: list) -> AIMessage:
        self.sent.append(list(messages))
        return self.replies.pop(0)


def calls(*names_and_args: tuple[str, dict]) -> AIMessage:
    """A reply calling these tools, given as ("tool name", {arguments}) pairs."""
    tool_calls = [
        {"name": name, "args": args, "id": f"call-{i}-{name}"} for i, (name, args) in enumerate(names_and_args)
    ]
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    return AIMessage(content="", tool_calls=tool_calls, usage_metadata=usage)
