from collections.abc import Callable
from threading import Event

from anthropic.types import Message

from agent_runtime import DEFAULT_MAX_TOKENS, MODEL, client


class AgentEngine:
    """Session-independent text response engine; executable tools are disabled."""

    def __init__(self, model_client=None, model: str | None = None):
        self.client = model_client or client
        self.model = model or MODEL

    def run_turn(self, messages: list[dict], prompt: str,
                 emit: Callable[[str, dict], None],
                 cancel_event: Event | None = None) -> str:
        if cancel_event and cancel_event.is_set():
            raise TurnCancelled
        messages.append({"role": "user", "content": prompt})
        emit("user.message", {"content": prompt})
        if cancel_event and cancel_event.is_set():
            raise TurnCancelled
        response: Message = self.client.messages.create(
            model=self.model,
            system="You are a helpful AI assistant.",
            messages=messages[-50:],
            max_tokens=DEFAULT_MAX_TOKENS,
        )
        if cancel_event and cancel_event.is_set():
            raise TurnCancelled
        answer = "\n".join(
            block.text for block in response.content
            if getattr(block, "type", None) == "text")
        if not answer:
            raise RuntimeError("The model returned no text response")
        messages.append({"role": "assistant", "content": answer})
        emit("assistant.message", {"content": answer})
        return answer


class TurnCancelled(Exception):
    pass
