"""Provider-agnostic chat / tool-calling interface.

The planner talks to *this* surface; concrete providers (Ollama in
Phase 1, OpenAI / Anthropic / Gemini later) implement it. Keeping the
shape minimal means adding a backend is mechanical: parse the
provider's wire format into our ``ChatResponse`` and we're done.

Wire-format philosophy
----------------------
We mirror the OpenAI tool-calling schema (most providers either use it
natively or have a near-identical shape) so users coming from any
modern LLM API recognise the fields:

* :class:`ToolSpec`     — the schema the planner exposes to the model.
* :class:`ToolCall`     — a function the model wants the planner to run.
* :class:`ChatMessage`  — one message in the conversation history.
* :class:`ChatResponse` — what a single ``chat()`` call returns.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class ToolSpec:
    """JSON-schema-style tool definition fed to the model.

    ``parameters`` is an OpenAPI-style JSON schema with at minimum
    ``type: 'object'``, ``properties: {...}``, ``required: [...]``.
    Every provider we support understands this shape directly.
    """
    name:        str
    description: str
    parameters:  dict[str, Any]


@dataclass
class ToolCall:
    """A single tool invocation the model has emitted.

    ``call_id`` is provider-supplied (used to thread the tool result
    back into the next turn). When a provider doesn't supply one we
    synthesise ``"tc_<n>"`` so the planner has something stable.
    """
    call_id:   str
    name:      str
    arguments: dict[str, Any]


@dataclass
class ChatMessage:
    """One message in the running chat history.

    ``role`` is one of ``"system" | "user" | "assistant" | "tool"``.
    For ``"tool"`` messages, ``tool_call_id`` and ``name`` echo the
    matching :class:`ToolCall` so the model can correlate.
    """
    role:         str
    content:      str = ""
    tool_calls:   list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name:         str | None = None        # tool / function name

    def to_openai_dict(self) -> dict[str, Any]:
        """Serialise to the OpenAI-style message shape that Ollama's
        ``/api/chat`` and most other providers understand."""
        out: dict[str, Any] = {"role": self.role}
        if self.role == "tool":
            out["content"] = self.content
            if self.tool_call_id:
                out["tool_call_id"] = self.tool_call_id
            if self.name:
                out["name"] = self.name
            return out
        if self.content:
            out["content"] = self.content
        if self.tool_calls:
            out["tool_calls"] = [
                {
                    "id":   tc.call_id,
                    "type": "function",
                    "function": {
                        "name":      tc.name,
                        "arguments": tc.arguments,
                    },
                }
                for tc in self.tool_calls
            ]
        return out


@dataclass
class ChatResponse:
    """Return shape of :meth:`ChatProvider.chat`.

    * ``content``       — the assistant's free-text reply (may be empty
      when the model only emitted tool calls).
    * ``tool_calls``    — zero or more :class:`ToolCall`. The planner
      runs them and feeds the results back as ``role="tool"`` messages.
    * ``finish_reason`` — provider-supplied stop reason (``"stop"``,
      ``"tool_calls"``, ``"length"``, ``"timeout"``, ``"error"``).
    * ``elapsed_ms``    — wall-clock time for the call (UI surfaces it).
    * ``model``         — the model that actually answered.
    * ``usage``         — token-counting metadata (``prompt_tokens`` /
      ``completion_tokens``) when the provider reports it.
    * ``error``         — non-empty string when ``ok`` is False.
    """
    ok:            bool
    content:       str = ""
    tool_calls:    list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    elapsed_ms:    int = 0
    model:         str = ""
    usage:         dict[str, Any] = field(default_factory=dict)
    error:         str = ""


class ChatProvider(ABC):
    """Minimal surface every provider implements."""

    name: str = "abstract"

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Liveness probe. Never raises; returns a dict the UI can show."""
        raise NotImplementedError

    @abstractmethod
    def chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[ToolSpec] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float | None = None,
        on_chunk: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        """One-shot chat completion with optional tool-calling.

        ``messages`` is the running conversation including any prior
        tool-call results. ``tools`` is the registry the model is
        allowed to pick from; pass ``None`` for plain chat.

        ``on_chunk`` is an optional progress callback invoked with the
        running accumulated assistant text every time a streaming
        provider emits a token. Used by the planner to surface live
        partial output to the UI without waiting for the full
        response. Providers that don't stream (or callers that don't
        care) should ignore it. The callback MUST NOT raise — buggy
        callbacks are caught at the provider level so they cannot
        break inference.

        Implementations MUST NOT raise on transport / model errors —
        wrap them in a ``ChatResponse(ok=False, error="...", ...)``.
        """
        raise NotImplementedError
