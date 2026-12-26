"""Test doubles shared across test files."""

import asyncio
from collections.abc import Callable
from decimal import Decimal
from uuid import uuid4

from anthropic.types import Message

from app.models.triage import Candidate, MatchResult


class FakeProvider:
    """Scores every candidate with one value, unless told to raise, hang or wait at a barrier."""

    def __init__(
        self,
        name: str,
        confidence: str = "0.90",
        error: Exception | None = None,
        hang: bool = False,
        barrier: asyncio.Barrier | None = None,
        results: list[MatchResult] | None = None,
    ) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.confidence = Decimal(confidence)
        self.error = error
        self.hang = hang
        self.barrier = barrier
        self.results = results
        self.calls: list[tuple[str, list[Candidate]]] = []
        self.cancelled = False

    async def score(self, request: str, candidates: list[Candidate]) -> list[MatchResult]:
        self.calls.append((request, candidates))
        try:
            if self.barrier is not None:
                await self.barrier.wait()
            if self.hang:
                await asyncio.Event().wait()
            if self.error is not None:
                # Yield first, so the other provider is mid-call when this one fails.
                await asyncio.sleep(0)
                raise self.error
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.results is not None:
            return self.results
        return [
            MatchResult(version_id=c.version_id, match_confidence=self.confidence)
            for c in candidates
        ]


def tool_call(name: str, **tool_input: object) -> dict:
    return {"type": "tool_use", "id": f"toolu_{uuid4().hex}", "name": name, "input": tool_input}


def model_response(
    *blocks: str | dict, stop_reason: str | None = None, thinking: bool = False
) -> Message:
    """A response as the API sends it, validated into the SDK's own type; a string is a text block.

    The stop reason follows from the blocks unless it's given.
    """
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    if stop_reason is None:
        calls_tool = any(block["type"] == "tool_use" for block in content)
        stop_reason = "tool_use" if calls_tool else "end_turn"
    if thinking:
        content.insert(0, {"type": "thinking", "thinking": "", "signature": "sig"})
    return Message.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "fake-model",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )


class FakeAnthropicClient:
    """Stands in for the sync Anthropic client: replays a script, one entry per messages.create.

    An entry is a response, an exception to raise, or a function of the call's arguments that
    returns a response.
    """

    def __init__(self, script: list[Message | Exception | Callable[[dict], Message]]) -> None:
        self.script = script
        self.calls: list[dict] = []

    @property
    def messages(self) -> "FakeAnthropicClient":
        return self

    def create(self, **kwargs: object) -> Message:
        # The list is copied, so a caller that appended to it in place would be caught.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        entry = self.script[len(self.calls) - 1]
        if isinstance(entry, Exception):
            raise entry
        return entry(kwargs) if callable(entry) else entry
