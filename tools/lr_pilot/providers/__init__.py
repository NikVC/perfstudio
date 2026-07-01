"""Provider abstraction for LR Pilot.

The planner does **not** talk to Ollama directly — it talks to a
``ChatProvider`` instance returned by :func:`get_provider`. Phase 1
ships an Ollama provider; future phases can drop in OpenAI /
Anthropic / Gemini behind the same interface without touching the
planner or the skills registry.
"""

from __future__ import annotations

from .base import ChatMessage, ChatProvider, ChatResponse, ToolCall, ToolSpec


def get_provider(name: str = "ollama", **opts) -> ChatProvider:
    """Return a :class:`ChatProvider` for the given backend name.

    Supported names
    ---------------
    * ``"ollama"`` (default)  — local Ollama daemon at ``host``.
    * ``"openai"``            — OpenAI Chat Completions API or any
                                OpenAI-compatible endpoint (OpenRouter,
                                Groq, Together AI, vLLM, LM Studio, …).
                                Configured via ``api_base`` + ``api_key``
                                in settings.

    The cloud provider exists so PerfStudio's distributable .exe can
    drive the LR Pilot agent without forcing the recipient to install
    Ollama and pull a 4-7 GB model. Privacy-conscious users keep using
    Ollama; demo / evaluation users paste an API key.

    All extra kwargs (``host``, ``model``, ``api_base``, ``api_key``,
    ``timeout``) are forwarded as-is. Each provider accepts and
    ignores kwargs it doesn't use, so the calling code in
    ``handlers.py`` doesn't need to special-case provider names.
    """
    name = (name or "ollama").lower().strip()
    if name == "ollama":
        from .ollama import OllamaProvider
        return OllamaProvider(**opts)
    if name == "openai":
        from .openai import OpenAIProvider
        return OpenAIProvider(**opts)
    raise ValueError(
        f"Unknown LR Pilot provider {name!r}. "
        f"Supported: ['ollama', 'openai']."
    )


__all__ = [
    "ChatMessage",
    "ChatProvider",
    "ChatResponse",
    "ToolCall",
    "ToolSpec",
    "get_provider",
]
