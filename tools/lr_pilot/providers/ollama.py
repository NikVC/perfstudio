"""Ollama provider — talks to a local Ollama daemon over HTTP.

Why this is separate from ``tools/ai_assistant/client.py``
----------------------------------------------------------
The existing assistant client uses ``/api/generate`` (one-shot, no
tool-calling). Pilot needs ``/api/chat`` because that's the endpoint
that supports OpenAI-style ``tools=[...]`` and emits ``tool_calls``
in the assistant response. We deliberately keep this code in its own
module so:

* The existing assistant keeps working unchanged for the verdict node
  and the variable-naming flow.
* If we ever want to upgrade to streaming or change the chat schema,
  we touch only this file — the planner / skills are insulated.

Tool-calling reference: https://github.com/ollama/ollama/blob/main/docs/api.md#chat-request
(supports the OpenAI-style ``tools`` array since Ollama 0.3.6).
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .. import shared as pilot_shared
from .base import ChatMessage, ChatProvider, ChatResponse, ToolCall, ToolSpec


# Sentinel returned by the transport helpers when urlopen times out.
# The chat() method recognises this prefix and produces a
# user-actionable error instead of a generic stack trace.
_TIMEOUT_MARKER = "__lr_pilot_timeout__:"

# Two distinct streaming-mode error classes so the error message can be
# specific (and the smoke tests can assert exact behaviour):
#
#   STALL  = the daemon went silent mid-generation (no bytes for N seconds).
#            Almost always one of: Ollama daemon hung, model OOM, an
#            intermediate proxy / VPN / AV layer killed the idle connection.
#   BUDGET = the daemon is happily streaming but the OVERALL generation
#            time exceeded the user's turn_timeout_sec budget. Usually
#            means "model is too slow for this prompt size".
#
# Phase-3d note: with stream=False (the legacy mode this module used to
# run in) you couldn't tell these apart — both presented as "urlopen
# timed out after N seconds" and a higher turn_timeout_sec didn't help.
# Streaming + per-recv stall window + total budget separates them.
_STALL_MARKER  = "__lr_pilot_stall__:"
_BUDGET_MARKER = "__lr_pilot_budget__:"


def _is_timeout(exc: BaseException) -> bool:
    """Return True if ``exc`` is a network read/connect timeout.

    On Python 3.10+, ``socket.timeout`` is an alias for ``TimeoutError``;
    urlopen also wraps these in ``URLError`` whose ``.reason`` is the
    underlying TimeoutError instance. We sniff both shapes so the
    classification works regardless of which layer fired first.
    """
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if isinstance(reason, str) and "timed out" in reason.lower():
            return True
    return False


def _post_json(host: str, path: str, payload: dict, *,
               timeout: float | None = None) -> tuple[int, dict | str]:
    """POST ``payload`` to ``host + path`` and return ``(status, body)``.

    Mirrors the helper in ``tools/ai_assistant/client.py`` — we don't
    import that helper directly because we want this module to stay
    independent (so a broken ai_assistant package can't take pilot
    down). The shape is intentionally identical.

    On timeout we return ``(0, _TIMEOUT_MARKER + "<actual seconds>")``
    so the caller can produce a user-actionable error (vs. the generic
    "unexpected error: timed out" the catch-all path used to emit).
    """
    data = json.dumps(payload).encode("utf-8")
    url  = host.rstrip("/") + path
    req  = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    eff_timeout = float(timeout if timeout is not None
                        else pilot_shared.DEFAULT_TURN_TIMEOUT_SEC)
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as r:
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
        if _is_timeout(exc):
            return 0, f"{_TIMEOUT_MARKER}{eff_timeout:.0f}"
        return 0, f"connection error: {exc.reason}"
    except (TimeoutError, socket.timeout):
        return 0, f"{_TIMEOUT_MARKER}{eff_timeout:.0f}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"


def _chat_stream(
    host: str,
    payload: dict,
    *,
    stall_timeout_sec: float,
    budget_sec: float,
    on_chunk: Callable[[str], None] | None = None,
) -> tuple[int, dict | str]:
    """POST ``/api/chat`` with ``stream:true`` and assemble the result.

    Why this exists
    ---------------
    With ``stream:false`` the daemon buffers the full response server-side
    and ships zero bytes until generation is complete. urllib's
    ``timeout=`` is a per-``recv()`` socket timeout — and with one
    huge recv that has to last the whole generation, ANY layer in the
    path (corporate proxy, AV, VPN, browser idle, the daemon's own
    process boundary) can close the idle connection long before
    generation finishes. Bumping ``turn_timeout_sec`` higher doesn't
    help: it's not the layer doing the killing.

    With ``stream:true`` Ollama emits one NDJSON chunk per token. Each
    ``recv()`` returns within milliseconds, so per-recv timeouts and
    intermediate idle-connection killers are both naturally satisfied.
    We can also tell the difference between a STALL (no chunks for
    ``stall_timeout_sec`` seconds — daemon hung / network broken) and a
    BUDGET overrun (chunks are flowing but the total run took longer
    than ``budget_sec`` — model too slow for this prompt size).

    Returns ``(status, body)`` matching ``_post_json`` so the caller
    can drop in. On success, ``body`` is a dict shaped to match what
    ``/api/chat`` returns with ``stream:false`` (so the existing
    parser in ``_chat_once`` works unchanged):

        {"message": {"role":"assistant", "content":"...",
                     "tool_calls":[...]},
         "done_reason": "stop",
         "prompt_eval_count": ..., "eval_count": ...,
         "prompt_eval_duration": ..., "eval_duration": ...,
         "total_duration": ...}
    """
    payload = {**payload, "stream": True}
    data = json.dumps(payload).encode("utf-8")
    url  = host.rstrip("/") + "/api/chat"
    req  = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")

    started_at      = time.monotonic()
    accumulated     = ""           # rolling assistant text
    last_tool_calls: list[Any] = []  # latest tool_calls payload (replace, don't merge)
    final_meta: dict[str, Any] = {}
    final_role      = "assistant"

    try:
        # urllib's `timeout` is per-recv, not total. Use the stall window.
        with urllib.request.urlopen(req, timeout=stall_timeout_sec) as r:
            for raw_line in r:
                # Budget cap: even if chunks flow forever, give up at
                # the configured turn budget so a runaway slow model
                # doesn't hold the agent loop forever.
                if time.monotonic() - started_at > budget_sec:
                    return 0, f"{_BUDGET_MARKER}{int(budget_sec)}"

                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except Exception:
                    # Ollama always emits one JSON object per line. A
                    # parse failure means the daemon is buggy or
                    # behind a transformer that broke the framing —
                    # skip and hope the next line is intact.
                    continue
                if not isinstance(chunk, dict):
                    continue

                msg = chunk.get("message") or {}
                if msg.get("role"):
                    final_role = msg["role"]
                content_delta = msg.get("content") or ""
                if content_delta:
                    accumulated += content_delta
                    if on_chunk:
                        try:
                            on_chunk(accumulated)
                        except Exception:
                            # The progress callback is best-effort — a
                            # caller bug must not break inference.
                            pass

                # Tool calls usually arrive in a single chunk near the
                # end of generation (most ollama versions emit them
                # whole, not delta-style). Capture the latest payload —
                # we're not merging because Ollama doesn't stream tool
                # arguments token-by-token in chat mode.
                tcs = msg.get("tool_calls")
                if isinstance(tcs, list) and tcs:
                    last_tool_calls = tcs

                if chunk.get("done"):
                    final_meta = {
                        "done":                  True,
                        "done_reason":           chunk.get("done_reason"),
                        "prompt_eval_count":     chunk.get("prompt_eval_count"),
                        "prompt_eval_duration":  chunk.get("prompt_eval_duration"),
                        "eval_count":            chunk.get("eval_count"),
                        "eval_duration":         chunk.get("eval_duration"),
                        "total_duration":        chunk.get("total_duration"),
                    }
                    break
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8", errors="replace")
        finally:
            try: exc.close()
            except Exception: pass
        try:
            return exc.code, json.loads(txt)
        except Exception:
            return exc.code, txt
    except urllib.error.URLError as exc:
        if _is_timeout(exc):
            # urllib's per-recv timeout fired = nothing arrived for
            # stall_timeout_sec seconds. Distinct from a budget overrun.
            return 0, f"{_STALL_MARKER}{int(stall_timeout_sec)}"
        return 0, f"connection error: {exc.reason}"
    except (TimeoutError, socket.timeout):
        return 0, f"{_STALL_MARKER}{int(stall_timeout_sec)}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"

    # Build the response shape ``_chat_once`` already knows how to parse.
    body: dict[str, Any] = {
        "message": {
            "role":       final_role,
            "content":    accumulated,
            "tool_calls": last_tool_calls,
        },
        **final_meta,
    }
    return 200, body


def _get(host: str, path: str, *, timeout: float = 5.0) -> tuple[int, dict | str]:
    url = host.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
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
        if _is_timeout(exc):
            return 0, f"{_TIMEOUT_MARKER}{timeout:.0f}"
        return 0, f"connection error: {exc.reason}"
    except (TimeoutError, socket.timeout):
        return 0, f"{_TIMEOUT_MARKER}{timeout:.0f}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"


class OllamaProvider(ChatProvider):
    """Ollama-backed :class:`ChatProvider`.

    Uses ``/api/chat`` with the OpenAI-style ``tools`` parameter. The
    daemon must be Ollama 0.3.6 or newer for native tool-calling.
    Older daemons still answer plain chat — they just ignore the
    ``tools`` field, in which case the model is unlikely to emit any
    ``tool_calls`` and the planner falls through to a plain answer.
    """

    name = "ollama"

    def __init__(
        self,
        *,
        host:    str | None = None,
        model:   str | None = None,
        timeout: float | None = None,
        # Cloud-only kwargs that ``handlers.py`` forwards uniformly
        # across providers. Accept-and-ignore so callers never need
        # to special-case provider name when constructing.
        api_base: str | None = None,                  # noqa: ARG002
        api_key:  str | None = None,                  # noqa: ARG002
    ) -> None:
        self.host    = host    or pilot_shared.DEFAULT_OLLAMA_HOST
        self.model   = model   or pilot_shared.DEFAULT_MODEL
        self.timeout = timeout or pilot_shared.DEFAULT_TURN_TIMEOUT_SEC

    def health(self) -> dict[str, Any]:
        status, version = _get(self.host, "/api/version", timeout=4.0)
        if status != 200 or not isinstance(version, dict):
            return {
                "ok":            False,
                "provider":      "ollama",
                "host":          self.host,
                "default_model": self.model,
                "model_loaded":  False,
                "error":         (version if isinstance(version, str)
                                  else "Ollama unreachable."),
            }
        st2, body = _get(self.host, "/api/tags", timeout=4.0)
        models = []
        if st2 == 200 and isinstance(body, dict):
            models = [m.get("name") for m in (body.get("models") or [])]
        return {
            "ok":            True,
            "provider":      "ollama",
            "host":          self.host,
            "version":       version.get("version", "unknown"),
            "default_model": self.model,
            "model_loaded":  self.model in models,
            "models":        models,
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
        on_chunk: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        used_model = model or self.model
        # First attempt with the configured model.
        result = self._chat_once(
            used_model, messages, tools=tools,
            temperature=temperature, max_tokens=max_tokens, timeout=timeout,
            on_chunk=on_chunk,
        )
        if result.ok:
            return result

        # ── Auto-fallback on "model not found" ────────────────────────
        # Ollama returns HTTP 404/500 with body {"error": "model 'X' not
        # found, try pulling it first"}. Don't punish the user for not
        # having pulled our exact default — pick the best installed
        # alternative, persist the choice, and retry once.
        err = (result.error or "").lower()
        if "not found" in err and ("model" in err or "try pulling" in err):
            picked = self._pick_installed_fallback(exclude=used_model)
            if picked and picked != used_model:
                fallback = self._chat_once(
                    picked, messages, tools=tools,
                    temperature=temperature, max_tokens=max_tokens,
                    timeout=timeout, on_chunk=on_chunk,
                )
                if fallback.ok:
                    # Remember the working model so the next turn doesn't
                    # repeat the round-trip; also nudge the in-process
                    # provider to use it.
                    self.model = picked
                    self._persist_model_change(picked, original=used_model)
                    fallback.model = picked
                    # Annotate the response so the UI can show "auto-switched
                    # from llama3.1:8b to qwen2.5-coder:7b" without the
                    # planner needing extra plumbing.
                    fallback.usage = {**(fallback.usage or {}),
                                      "auto_switched_from": used_model}
                    return fallback
                # Retried and still failed — surface a richer error so
                # the user knows exactly which models we tried.
                return ChatResponse(
                    ok=False, model=used_model,
                    elapsed_ms=result.elapsed_ms + fallback.elapsed_ms,
                    finish_reason="error",
                    error=(
                        f"Model '{used_model}' is not installed and "
                        f"the auto-picked fallback '{picked}' also "
                        f"failed: {fallback.error}. Open Settings and "
                        f"pick a model you've already pulled."
                    ),
                )
            # Nothing installed at all → friendly hint with the pull command.
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=result.elapsed_ms,
                finish_reason="error",
                error=(
                    f"Model '{used_model}' is not installed in your "
                    "Ollama daemon, and no other models are available "
                    "to fall back to. Run "
                    f"`ollama pull {used_model}` (or any tool-calling "
                    "model like `qwen2.5-coder:7b`), then click "
                    "Refresh in the Pilot."
                ),
            )
        return result

    def _chat_once(
        self,
        used_model: str,
        messages: list[ChatMessage],
        *,
        tools: list[ToolSpec] | None,
        temperature: float,
        max_tokens: int | None,
        timeout: float | None,
        on_chunk: Callable[[str], None] | None = None,
    ) -> ChatResponse:
        payload: dict[str, Any] = {
            "model":    used_model,
            "messages": [m.to_openai_dict() for m in messages],
            # NOTE: we DO NOT set "stream" here — _chat_stream owns the
            # mode flag. Setting it here would shadow the helper's setting.
            "options":  {
                "temperature": float(temperature),
            },
        }
        if max_tokens is not None:
            payload["options"]["num_predict"] = int(max_tokens)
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

        # Two timeouts split the previous one knob into the right shape:
        #   stall_timeout_sec — how long we tolerate ZERO bytes from the
        #                       daemon. Default 120 s is generous enough
        #                       for a cold-load first chunk; once
        #                       streaming is healthy chunks arrive every
        #                       <100 ms, so this only fires on a real
        #                       hang or a closed connection.
        #   turn_timeout_sec  — overall budget for the entire turn. A
        #                       healthy stream that just keeps going for
        #                       too long (e.g. the model is genuinely
        #                       too slow for the prompt) is cut here
        #                       with a different, actionable message.
        live_settings   = pilot_shared.load_settings()
        stall_timeout   = float(live_settings.get("stall_timeout_sec")
                                or pilot_shared.DEFAULT_STALL_TIMEOUT_SEC)
        budget_sec      = float(timeout or self.timeout
                                or pilot_shared.DEFAULT_TURN_TIMEOUT_SEC)
        # The budget must always be at least as large as the stall window,
        # otherwise the budget would fire before the stall could meaningfully
        # protect us. Coerce defensively.
        if budget_sec < stall_timeout:
            budget_sec = stall_timeout

        started = time.monotonic()
        status, body = _chat_stream(
            self.host, payload,
            stall_timeout_sec=stall_timeout,
            budget_sec=budget_sec,
            on_chunk=on_chunk,
        )
        elapsed = int((time.monotonic() - started) * 1000)

        if status == 0:
            # Distinct messaging for the three failure shapes — the
            # stall vs budget distinction is the whole point of this
            # refactor, so treat them as first-class outcomes.
            if isinstance(body, str) and body.startswith(_STALL_MARKER):
                stalled_for = body[len(_STALL_MARKER):]
                msg = (
                    f"Ollama stopped sending tokens for {stalled_for}s "
                    f"(model '{used_model}'). This usually means the "
                    f"daemon hung, the model OOM'd, or an intermediate "
                    f"network layer (proxy / VPN / antivirus) closed "
                    f"the idle connection. Check 'ollama serve' is "
                    f"healthy, run the warmup, and retry. Raising "
                    f"'Turn timeout' will NOT help here — it's the "
                    f"per-chunk silence window, not the overall budget."
                )
                return ChatResponse(
                    ok=False, model=used_model, elapsed_ms=elapsed,
                    finish_reason="timeout", error=msg,
                )
            if isinstance(body, str) and body.startswith(_BUDGET_MARKER):
                cap = body[len(_BUDGET_MARKER):]
                msg = (
                    f"Generation streamed for the full {cap}s budget "
                    f"without finishing (model '{used_model}'). The "
                    f"model is producing tokens but is too slow for "
                    f"this prompt size. Try a smaller / quantised "
                    f"model, shrink the conversation history (start "
                    f"a fresh chat), or raise 'Turn timeout' in "
                    f"Settings — that knob actually applies here."
                )
                return ChatResponse(
                    ok=False, model=used_model, elapsed_ms=elapsed,
                    finish_reason="timeout", error=msg,
                )
            # Legacy timeout marker (still emitted by warmup / version
            # probes via the non-streaming _post_json helper).
            if isinstance(body, str) and body.startswith(_TIMEOUT_MARKER):
                waited = body[len(_TIMEOUT_MARKER):]
                return ChatResponse(
                    ok=False, model=used_model, elapsed_ms=elapsed,
                    finish_reason="timeout",
                    error=(f"Ollama did not respond within {waited}s for "
                           f"model '{used_model}'. Run warmup and retry."),
                )
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed,
                finish_reason="error",
                error=body if isinstance(body, str) else "Ollama unreachable.",
            )
        if status >= 400 or not isinstance(body, dict):
            return ChatResponse(
                ok=False, model=used_model, elapsed_ms=elapsed,
                finish_reason="error",
                error=(body.get("error") if isinstance(body, dict) else None)
                      or (body if isinstance(body, str) else f"HTTP {status}"),
            )

        # Ollama wraps the assistant message in {"message": {...}}
        msg = body.get("message") or {}
        content     = (msg.get("content") or "").strip()
        raw_calls   = msg.get("tool_calls") or []
        tool_calls  = self._parse_tool_calls(raw_calls)

        finish_reason = "tool_calls" if tool_calls else (
            "length" if body.get("done_reason") == "length" else "stop"
        )
        usage = {
            "prompt_tokens":     int(body.get("prompt_eval_count")    or 0),
            "completion_tokens": int(body.get("eval_count")           or 0),
            "prompt_ms":         int((body.get("prompt_eval_duration") or 0) / 1e6),
            "completion_ms":     int((body.get("eval_duration")        or 0) / 1e6),
        }
        return ChatResponse(
            ok=True,
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            elapsed_ms=elapsed,
            model=used_model,
            usage=usage,
        )

    # ── warmup ─────────────────────────────────────────────────────────
    def warmup(self, *, timeout: float = 90.0) -> dict[str, Any]:
        """Pre-load the configured model so the next chat turn is fast.

        Why this exists
        ---------------
        Ollama lazy-loads model weights on the first inference call after
        an idle period (default 5 minutes). That cold-load costs 20–60 s
        on consumer hardware, on top of the actual inference, and is
        what makes the user's *first* real turn time out.

        We sidestep the user-facing pause by issuing a tiny
        ``/api/generate`` call with ``keep_alive=10m`` so the model gets
        loaded NOW (under our control, with our error handling) instead
        of inside the user's chat. Subsequent /api/chat calls reuse the
        loaded weights and respond in seconds.

        Returns ``{ok, model, elapsed_ms, error?}``. Idempotent — safe
        to call repeatedly; if the model is already resident, the daemon
        replies in milliseconds.
        """
        started = time.monotonic()
        payload = {
            "model":      self.model,
            "prompt":     "ok",          # smallest legal prompt
            "stream":     False,
            "keep_alive": "10m",         # pin in VRAM for ~10 min
            "options":    {"num_predict": 1},
        }
        status, body = _post_json(
            self.host, "/api/generate", payload, timeout=timeout,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if status == 0:
            err = (
                f"Warmup did not complete within {timeout:.0f}s — model "
                f"may still be loading in the background; try chatting "
                f"again in 30–60s."
                if isinstance(body, str) and body.startswith(_TIMEOUT_MARKER)
                else (body if isinstance(body, str) else "Ollama unreachable.")
            )
            return {"ok": False, "model": self.model,
                    "elapsed_ms": elapsed_ms, "error": err}
        if status >= 400:
            err = (body.get("error") if isinstance(body, dict) else None) \
                  or (body if isinstance(body, str) else f"HTTP {status}")
            return {"ok": False, "model": self.model,
                    "elapsed_ms": elapsed_ms, "error": err}
        return {"ok": True, "model": self.model,
                "elapsed_ms": elapsed_ms,
                "message": (
                    f"Model '{self.model}' is now loaded and pinned "
                    f"for ~10 minutes. Next chat turn will be fast."
                )}

    # ── helpers ────────────────────────────────────────────────────────
    def _list_installed_models(self) -> list[str]:
        """Return the names of models currently pulled by the daemon, or
        an empty list when Ollama is unreachable / answers garbage."""
        st, body = _get(self.host, "/api/tags", timeout=4.0)
        if st != 200 or not isinstance(body, dict):
            return []
        out = []
        for m in (body.get("models") or []):
            name = (m or {}).get("name") if isinstance(m, dict) else None
            if name:
                out.append(name)
        return out

    def _pick_installed_fallback(self, *, exclude: str | None = None) -> str | None:
        """Pick the best alternative model installed in this daemon.

        Excludes ``exclude`` (the failed model) so we don't loop on the
        same name. Returns ``None`` when nothing else is installed.
        """
        installed = [m for m in self._list_installed_models()
                     if m and m != exclude]
        return pilot_shared.pick_best_installed_model(installed, prefer=None)

    @staticmethod
    def _persist_model_change(new_model: str, *, original: str) -> None:
        """Update settings.json so future turns skip the round-trip.

        We only flip the ``model`` key — host/provider/etc. stay
        whatever the user had. We log the change so the audit trail
        explains why the active model differs from what's persisted.
        """
        try:
            cur = pilot_shared.load_settings()
            cur["model"] = new_model
            cur.setdefault("auto_switched_log", []).append({
                "from":  original,
                "to":    new_model,
                "ts":    pilot_shared.now_iso(),
                "why":   "configured model not installed in Ollama",
            })
            # Cap the audit log so it doesn't grow forever.
            log = cur["auto_switched_log"]
            if len(log) > 20:
                cur["auto_switched_log"] = log[-20:]
            pilot_shared.save_settings(cur)
        except Exception:                                          # pragma: no cover
            # Persistence is best-effort — if it fails, the in-process
            # ``self.model = picked`` still keeps this session unstuck.
            pass

    @staticmethod
    def _parse_tool_calls(raw: list[Any]) -> list[ToolCall]:
        """Turn Ollama's ``tool_calls`` payload into our ``ToolCall``s.

        Ollama emits the OpenAI shape::

            { "id": "call_abc", "type": "function",
              "function": { "name": "...", "arguments": {...} } }

        but older / quantised models sometimes emit ``arguments`` as a
        JSON-encoded string. We accept both — anything we can't parse
        is replaced with an empty dict so the planner can still see
        the call name and respond with a clean error message.
        """
        out: list[ToolCall] = []
        for i, item in enumerate(raw or []):
            if not isinstance(item, dict):
                continue
            fn = item.get("function") or {}
            name = (fn.get("name") or item.get("name") or "").strip()
            if not name:
                continue
            args_raw = fn.get("arguments")
            if args_raw is None:
                args_raw = item.get("arguments")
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
