"""The Claude adapter, against a fake SDK client (no network, no key)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import anthropic
import httpx2 as httpx
import pytest

from baskd.agent.model import ClaudeModel, ModelUnavailable, to_claude_messages
from baskd.agent.tools import TOOL_SPECS


class Block(SimpleNamespace):
    def model_dump(self, **_: Any) -> dict[str, Any]:
        return dict(self.__dict__)


class FakeClient:
    def __init__(self, response: Any = None, error: Exception | None = None) -> None:
        self.kwargs: dict[str, Any] = {}
        self._response, self._error = response, error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if self._error:
            raise self._error
        return self._response


def response(*blocks: Block, stop: str = "end_turn") -> Any:
    usage = SimpleNamespace(input_tokens=10, output_tokens=5)
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=usage)


def model(client: FakeClient) -> ClaudeModel:
    return ClaudeModel(cast(anthropic.Anthropic, client))


def test_tool_use_reply_and_request_shape() -> None:
    client = FakeClient(
        response(
            Block(type="text", text="Looking."),
            Block(type="tool_use", id="t1", name="list_events", input={"a": 1}),
            stop="tool_use",
        )
    )
    reply = model(client).respond("sys", [{"role": "user", "text": "hi"}], TOOL_SPECS)
    assert reply.stop == "tool_use"
    assert reply.text == "Looking."
    assert reply.tool_calls[0].name == "list_events"
    assert reply.input_tokens == 10
    assert all(tool["strict"] for tool in client.kwargs["tools"])
    assert client.kwargs["model"] == "claude-opus-5-5"
    assert client.kwargs["fallbacks"] == "default"


@pytest.mark.parametrize(
    ("stop", "expected"),
    [("refusal", "refusal"), ("max_tokens", "max_tokens"), ("end_turn", "end")],
)
def test_stop_reasons(stop: str, expected: str) -> None:
    client = FakeClient(response(Block(type="text", text="x"), stop=stop))
    assert model(client).respond("s", [], []).stop == expected


def test_api_failures_become_model_unavailable() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com")
    errors: list[Exception] = [
        anthropic.APIConnectionError(request=request),
        anthropic.InternalServerError(
            "boom", response=httpx.Response(500, request=request), body=None
        ),
    ]
    for error in errors:
        with pytest.raises(ModelUnavailable):
            model(FakeClient(error=error)).respond("s", [], [])


def test_history_conversion_replays_raw_blocks() -> None:
    raw = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    history = [
        {"role": "user", "text": "hi"},
        {"role": "assistant", "text": "a", "tool_calls": [], "raw": raw},
        {
            "role": "assistant",
            "text": "b",
            "tool_calls": [{"id": "t", "name": "ask_user", "arguments": {}}],
        },
        {"role": "tool_results", "results": [{"id": "t", "content": "ok", "is_error": False}]},
    ]
    out = to_claude_messages(history)
    assert out[1]["content"] == raw
    assert [b["type"] for b in out[2]["content"]] == ["text", "tool_use"]
    assert out[3]["content"][0]["tool_use_id"] == "t"
