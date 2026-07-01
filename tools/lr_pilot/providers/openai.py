"""OpenAI-compatible cloud provider — talks to anything that speaks
the OpenAI ``/v1/chat/completions`` schema.

Why one provider class for many vendors
---------------------------------------
The OpenAI Chat Completions API has become the de-facto standard for
LLM serving. The same wire format works against all of:

* **OpenAI** itself (``api.openai.com/v1``) — gpt-4o, gpt-4o-mini, o1
* **Azure OpenAI** (``<resource>.openai.azure.com``)
* **OpenRouter** (``openrouter.ai/api/v1``) — proxies 100+ models
* **Groq** (``api.groq.com/openai/v1``) — fast Llama / Qwen hosting
* **Together AI** (``api.together.xyz/v1``)
* **Anyscale Endpoints** (``api.endpoints.anyscale.com/v1``)
* **vLLM** / **LM Studio** / **text-generation-webui** running locally
  with the OpenAI-compat shim enabled

Users pick a vendor by setting two fields in PerfStudio settings:

* ``api_base`` — the vendor's base URL (default: ``https://api.openai.com/v1``)
* ``api_key``  — the bearer token for that vendor

This is the BYOK ("bring your own key") flow we ship so PerfStudio
can run the LR Pilot agent without requiring local Ollama. Bundle
size stays at ~411 MB; the cloud provider does the heavy lifting.

Compatibility caveats
---------------------
Tool-calling support varies slightly across vendors:

* OpenAI / Azure / OpenRouter / Groq → full ``tools=[]`` support.
* Some Together / Anyscale models → no tool-calling (returns plain
  content). Not fatal: the planner falls through to a chat reply.
* Local servers (vLLM, LM Studio) → depends on the model and the
  serving framework. Newer Llama / Qwen / Mistral models work; older
  ones don't emit ``tool_calls`` even when asked.

We don't try to detect which vendor we're hitting — the response
shape is uniform enough that the parser just handles "tool calls
present or absent" without caring who served them.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .. import shared as pilot_shared
from .base import ChatMessage, ChatProvider, ChatResponse, ToolCall, ToolSpec


def _post_chat(api_base: str, api_key: str, payload: dict, *,
               timeout: float) -> tuple[int, dict | str]:
    """POST ``payload`` to ``<api_base>/chat/completions`` and return
    ``(status, body)``. Mirrors the contract of Ollama's ``_post_json``
    so the calling code path stays uniform.

    We don't import ``requests`` to keep the runtime dep surface small
    — urllib's stdlib HTTPS handler does TLS just fine and the OpenAI
    surface is tiny (one POST per turn).
    """
    url = api_base.rstrip("/") + "/chat/completions"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type",  "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")
    # OpenAI-compat servers ignore unknown headers; this one helps
    # OpenRouter route requests and is harmless elsewhere.
    req.add_header("HTTP-Referer",  "https://perfstudio.local")
    req.add_header("X-Title",       "PerfStudio LR Pilot")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        try:
            return exc.code, json.loads(txt)
        except Exception:
            return exc.code, txt
    except urllib.error.URLError as exc:
        return 0, f"connection error: {exc.reason}"
    except (TimeoutError, OSError) as exc:
        return 0, f"timeout: {exc}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"


def _get_models(api_base: str, api_key: str, *,
                timeout: float = 6.0) -> tuple[int, dict | str]:
    """``GET /models`` — used by the health probe to enumerate what
    the configured key can call. Some endpoints (Azure, certain
    enterprise gateways) disable this; we treat that as "models
    list unavailable, but the key may still work" — not a hard fail.
    """
    url = api_base.rstrip("/") + "/models"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        return exc.code, txt
    except urllib.error.URLError as exc:
        return 0, f"connection error: {exc.reason}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"


class OpenAIProvider(ChatProvider):
    """OpenAI-compatible cloud :class:`ChatProvider`.

    Configuration comes from ``state/settings.json`` — see
    :func:`tools.lr_pilot.shared.load_settings` for the keys.

    Why a separate class from :class:`OllamaProvider`
    -------------------------------------------------
    The wire format is similar but not identical:
      * Ollama uses ``message.tool_calls[].function.arguments`` as a dict
        OR a string (model-dependent).
      * OpenAI consistently emits ``tool_calls[].function.arguments`` as
        a JSON-encoded **string**, and uses ``choices[]`` instead of a
        single top-level ``message``.
      * Streaming framing differs (Ollama: NDJSON of full deltas;
        OpenAI: SSE ``data: {chunk}``).

    Keeping the two providers separate (rather than one polymorphic
    class) lets each handle its quirks without a forest of conditionals.
    """

    name = "openai"

    def __init__(
        self,
        *,
        api_base: str | None = None,
        api_key:  str | None = None,
        model:    str | None = None,
        timeout:  float | None = None,
        # Ollama-specific kwargs that callers (handlers) pass blindly
        # via ``**opts``. Accept-and-ignore so a caller doesn't have
        # to special-case provider name when constructing.
        host:     str | None = None,        # noqa: ARG002 — Ollama-only
    ) -> None:
        settings = pilot_shared.load_settings()
        self.api_base = (api_base or settings.get("api_base")
                          or "https://api.openai.com/v1").rstrip("/")
        self.api_key  = api_key  or settings.get("api_key") or ""
        # ``model`` (used for Ollama) and ``cloud_model`` (used here)
        # are stored separately so switching provider doesn't lose
        # either selection. ``model`` arg from get_provider takes
        # precedence so callers can override per-call.
        self.model    = (model
                          or settings.get("cloud_model")
                          or "gpt-4o-mini")
        self.timeout  = float(timeout
                              or settings.get("turn_timeout_sec")
                              or pilot_shared.DEFAULT_TURN_TIMEOUT_SEC)

    # ── liveness ────────────────────────────────────────────────────────
    def health(self) -> dict[str, Any]:
        """Probe the configured endpoint and surface what we found.

        Three failure modes the UI should distinguish:
          * No API key configured → friendly "set your key" hint.
          * Key set but ``/models`` returns 401/403 → wrong / expired key.
          * Network error → endpoint unreachable (typo in api_base?).
        """
        if not self.api_key:
            return {
                "ok":            False,
                "provider":      "openai",
                "host":          self.api_base,
                "default_model": self.model,
                "model_loaded":  False,
                "error":         (
                    "No API key configured. Open Pilot settings and "
                    "paste a key from your provider (OpenAI, "
                    "OpenRouter, Groq, etc.) to enable cloud mode."
                ),
            }
        status, body = _get_models(self.api_base, self.api_key, timeout=6.0)
        if status == 0:
            return {
                "ok":            False,
                "provider":      "openai",
                "host":          self.api_base,
                "default_model": self.model,
                "model_loaded":  False,
                "error":         (body if isinstance(body, str)
                                  else f"Endpoint unreachable at {self.api_base}"),
            }
        if status in (401, 403):
            return {
                "ok":            False,
                "provider":      "openai",
                "host":          self.api_base,
                "default_model": self.model,
                "model_loaded":  False,
                "error":         (
                    f"API key rejected by {self.api_base} (HTTP "
                    f"{status}). Verify the key has chat-completion "
                    f"access and isn't expired."
                ),
            }
        # Some gateways disable /models but still serve /chat/completions.
        # Don't fail the health check on that; mark it as "list_unsupported"
        # so the UI can render a free-text model field instead of a picker.
        if status >= 400:
            return {
                "ok":             True,                  # key is probably fine
                "provider":       "openai",
                "host":           self.api_base,
                "default_model":  self.model,
                "model_loaded":   True,                  # assume true
                "models":         [],
                "list_unsupported": True,
                "warning":        (
                    f"Endpoint refused /models (HTTP {status}); chat "
                    f"completions may still work. Pick the model "
                    f"manually in settings."
                ),
            }
        models: list[str] = []
        if isinstance(body, dict):
            for m in (body.get("data") or []):
                if isinstance(m, dict) and m.get("id"):
                    models.append(m["id"])
        return {
            "ok":            True,
            "provider":      "openai",
            "host":          self.api_base,
            "default_model": self.model,
            "model_loaded":  bool(models) and self.model in models,
            "models":        models,
            "version":       "openai-compat",
        }

    # ── chat ────────────────────────────────────────────────────────────
    def chat(
        self,
        messages: list[ChatMessage],
        *,
        tools: list[ToolSpec] | None = None,
        model: str | None = None,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        timeout: float | None = None,
        on_chunk: Callable[[str], None] | None = None,  # noqa: ARG002 — TODO streaming
    ) -> ChatResponse:
        """Run one chat turn against the configured cloud endpoint.

        Streaming
        ---------
        We currently use ``stream=False`` for cloud mode. Reasons:

        * Cloud endpoints don't suffer the proxy-idle-kill problem
          local Ollama does (they're outside the corporate LAN
          perimeter and modern HTTPS keeps connections alive).
        * The SSE framing OpenAI uses is meaningfully different from
          Ollama's NDJSON, so doing it well needs a separate helper —
          we'll add it when there's user demand for live progress.
        * Cloud TTFT is typically <2 s and full responses arrive in
          5-15 s, so the user-facing wait is short enough that we
          don't need partial output.

        ``on_chunk`` is accepted for interface compatibility but
        currently never invoked.
        """
        if not self.api_key:
            return ChatResponse(
                ok=False, model=model or self.model,
                finish_reason="error",
                error=("No API key. Open Pilot settings and paste a "
                       "key from your provider."),
            )

        used_model  = model or self.model
        eff_timeout = float(timeout or self.timeout)

        # Build OpenAI-style messages. Our ChatMessage already serialises
        # cleanly for OpenAI via ``to_openai_dict``; the only quirk is
        # tool_calls[].function.arguments — OpenAI wants it as a STRING,
        # not a dict. Fix that here so the rest of our code keeps using
        # the dict shape.
        oai_messages: list[dict[str, Any]] = []
        for m in messages:
            d = m.to_openai_dict()
            if d.get("tool_calls"):
                for tc in d["tool_calls"]:
                    fn = tc.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, dict):
                        fn["arguments"] = json.dumps(args)
            oai_messages.append(d)

        payload: dict[str, Any] = {
            "model":       used_model,
            "messages":    oai_messages,
            "temperature": float(temperature),
            "stream":      False,
        }
        if max_tokens is not None:
            payload["max_tokens"] = int(max_tokens)
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name":        t.name,
                        "description": t.description,
                        "parameters":  t.parameters,
                    },
                }
                for t in tools
            ]
            # Let the model decide whether to call tools or answer.
            payload["tool_choice"] = "auto"

        started = time.monotonic()
        status, body = _post_chat(
            self.api_base, self.api_key, payload, timeout=eff_timeout,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)

        if status == 0:
            err = body if isinstance(body, str) else f"Cloud endpoint unreachable at {self.api_base}"
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed_ms,
                finish_reason="error", error=err,
            )
        if status >= 400:
            err = (body.get("error", {}).get("message")
                   if isinstance(body, dict) else None) \
                  or (body if isinstance(body, str) else f"HTTP {status}")
            # 401/403 = bad key; 404 = wrong model name; surface as-is.
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed_ms,
                finish_reason="error", error=str(err),
            )
        if not isinstance(body, dict):
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed_ms,
                finish_reason="error",
                error=f"Unexpected response shape: {type(body).__name__}",
            )

        # OpenAI: choices[0].message has the assistant's reply.
        choices = body.get("choices") or []
        if not choices:
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed_ms,
                finish_reason="error",
                error="Cloud endpoint returned no choices.",
            )
        choice = choices[0]
        msg    = choice.get("message") or {}
        content    = (msg.get("content") or "").strip()
        raw_calls  = msg.get("tool_calls") or []
        tool_calls = self._parse_tool_calls(raw_calls)

        # OpenAI emits ``finish_reason`` as ``stop``, ``length``,
        # ``tool_calls``, or ``content_filter``. Pass it through;
        # the planner already knows the canonical strings.
        finish_reason = choice.get("finish_reason") or (
            "tool_calls" if tool_calls else "stop"
        )

        usage_in  = body.get("usage") or {}
        usage_out = {
            "prompt_tokens":     int(usage_in.get("prompt_tokens")     or 0),
            "completion_tokens": int(usage_in.get("completion_tokens") or 0),
        }
        return ChatResponse(
            ok=True,
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            elapsed_ms=elapsed_ms,
            model=used_model,
            usage=usage_out,
        )

    # ── warmup ─────────────────────────────────────────────────────────
    def warmup(self, *, timeout: float = 30.0) -> dict[str, Any]:
        """Cloud endpoints don't have a "model load" cold-start the
        way local Ollama does (the provider's GPUs are always warm).
        We still expose the method for interface parity with
        :class:`OllamaProvider` — a single trivial chat call validates
        connectivity end-to-end and primes any DNS / TLS caches."""
        started = time.monotonic()
        result = self.chat(
            [ChatMessage(role="user", content="ok")],
            temperature=0.0, max_tokens=1, timeout=timeout,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not result.ok:
            return {"ok": False, "model": self.model,
                    "elapsed_ms": elapsed_ms, "error": result.error}
        return {"ok": True, "model": self.model,
                "elapsed_ms": elapsed_ms,
                "message": (
                    f"Cloud endpoint at {self.api_base} reachable. "
                    f"Model '{self.model}' answered the warmup ping in "
                    f"{elapsed_ms} ms."
                )}

    # ── helpers ────────────────────────────────────────────────────────
    @staticmethod
    def _parse_tool_calls(raw: list[Any]) -> list[ToolCall]:
        """Convert OpenAI ``tool_calls[]`` into our :class:`ToolCall`s.

        OpenAI's shape:
            { "id": "call_abc",
              "type": "function",
              "function": { "name": "...", "arguments": "<JSON-string>" } }

        Always serialises ``arguments`` as a JSON-encoded string (unlike
        Ollama which sometimes emits a dict). We parse it back into a
        dict so the planner sees a uniform shape regardless of provider.
        """
        out: list[ToolCall] = []
        for i, item in enumerate(raw or []):
            if not isinstance(item, dict):
                continue
            fn = item.get("function") or {}
            name = (fn.get("name") or "").strip()
            if not name:
                continue
            args_raw = fn.get("arguments")
            args: dict[str, Any]
            if isinstance(args_raw, dict):
                args = args_raw
            elif isinstance(args_raw, str):
                try:
                    parsed = json.loads(args_raw)
                    args = parsed if isinstance(parsed, dict) else {}
                except Exception:
                    args = {}
            else:
                args = {}
            call_id = item.get("id") or f"tc_{i}"
            out.append(ToolCall(call_id=str(call_id), name=name, arguments=args))
        return out
