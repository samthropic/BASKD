"""Model access for the agent service, behind one small interface.

The loop (:mod:`baskd.agent.loop`) sees only :class:`Model`. Tests use
:class:`ScriptedModel`; the deployed service uses :class:`ClaudeModel`. History is kept in a
provider-neutral shape (:data:`Message`) so it can be stored as JSON and replayed.

A history entry is one of::

    {"role": "user", "text": str}
    {"role": "assistant", "text": str, "tool_calls": [{"id", "name", "arguments"}], "raw": [...]}
    {"role": "tool_results", "results": [{"id": str, "content": str, "is_error": bool}]}

``raw`` holds the provider's own content blocks, replayed unchanged on the next request
(Claude requires its thinking blocks back exactly as it sent them).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, cast

import anthropic

Message = dict[str, Any]
Stop = Literal["end", "tool_use", "max_tokens", "refusal"]

#: Default model. Opus 5.5 always thinks; ``effort`` is the only depth control.
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class ToolSpec:
    """A tool as the model sees it: name, when to use it, and a JSON schema for arguments."""

    name: str
    description: str
    schema: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ModelReply:
    """One model response: text, the tools it asked for, and why it stopped."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop: Stop = "end"
    raw: list[dict[str, Any]] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0

    def as_message(self) -> Message:
        return {
            "role": "assistant",
            "text": self.text,
            "tool_calls": [
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in self.tool_calls
            ],
            "raw": self.raw,
        }


class ModelUnavailable(Exception):
    """The model could not answer (network, rate limit, provider error). Retrying may work."""


class Model(Protocol):
    name: str

    def respond(
        self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply: ...


Step = ModelReply | Callable[[Sequence[Message]], ModelReply]


class ScriptedModel:
    """Answers with a fixed script, in order. Each step is a reply or a function of history.

    Used by the deterministic tests: it can be made to call unknown tools, send malformed
    arguments or ask for a write, so the code around the model is tested without one.
    """

    name = "scripted"

    def __init__(self, script: Sequence[Step]) -> None:
        self._script = list(script)
        self.calls: list[list[Message]] = []

    def respond(
        self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        self.calls.append(list(history))
        if not self._script:
            return ModelReply(text="(script exhausted)")
        step = self._script.pop(0)
        return step(history) if callable(step) else step


class ClaudeModel:
    """Claude through the Anthropic Messages API, with the loop owned by our code.

    ``fallbacks="default"`` lets the API rerun a request on another model if this one
    declines it; a refusal that survives that is reported as ``stop="refusal"``.
    """

    def __init__(
        self,
        client: anthropic.Anthropic,
        model: str = DEFAULT_MODEL,
        effort: Literal["low", "medium", "high"] = "medium",
        max_tokens: int = 16000,
    ) -> None:
        self._client = client
        self.name = model
        self._effort = effort
        self._max_tokens = max_tokens

    def respond(
        self, system: str, history: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        try:
            response = self._client.beta.messages.create(
                model=self.name,
                max_tokens=self._max_tokens,
                system=system,
                messages=cast(Any, to_claude_messages(history)),
                tools=cast(Any, [_claude_tool(t) for t in tools]),
                output_config=cast(Any, {"effort": self._effort}),
                betas=["server-side-fallback-2026-07-01"],
                fallbacks=cast(Any, "default"),
            )
        except (anthropic.APIConnectionError, anthropic.RateLimitError) as error:
            raise ModelUnavailable(type(error).__name__) from error
        except anthropic.APIStatusError as error:
            raise ModelUnavailable(f"model API returned {error.status_code}") from error

        text = "".join(b.text for b in response.content if b.type == "text")
        calls = [
            ToolCall(id=b.id, name=b.name, arguments=dict(cast(dict[str, Any], b.input)))
            for b in response.content
            if b.type == "tool_use"
        ]
        stop: Stop
        if response.stop_reason == "refusal":
            stop = "refusal"
        elif response.stop_reason == "max_tokens":
            stop = "max_tokens"
        elif calls:
            stop = "tool_use"
        else:
            stop = "end"
        return ModelReply(
            text=text,
            tool_calls=calls,
            stop=stop,
            raw=[b.model_dump(mode="json", exclude_none=True) for b in response.content],
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


def to_claude_messages(history: Sequence[Message]) -> list[dict[str, Any]]:
    """Neutral history → Messages API ``messages``. Consecutive user turns are allowed."""
    out: list[dict[str, Any]] = []
    for entry in history:
        role = entry["role"]
        if role == "user":
            out.append({"role": "user", "content": entry["text"]})
        elif role == "assistant":
            content = entry.get("raw") or _blocks_from_neutral(entry)
            out.append({"role": "assistant", "content": content})
        elif role == "tool_results":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": r["id"],
                            "content": r["content"],
                            "is_error": r["is_error"],
                        }
                        for r in entry["results"]
                    ],
                }
            )
    return out


def _blocks_from_neutral(entry: Message) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if entry.get("text"):
        blocks.append({"type": "text", "text": entry["text"]})
    for call in entry.get("tool_calls", []):
        blocks.append(
            {"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]}
        )
    return blocks


def _claude_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": spec.schema,
        "strict": True,
    }
