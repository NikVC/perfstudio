"""In-process action driver — runs other tools' write actions safely.

Why this exists
---------------
The hub's HTTP server is single-threaded ``HTTPServer``: if a Pilot
skill made a self-loopback HTTP call (POST localhost:8000/rec/start),
the second request would block waiting for the first to finish, and
the first request is the one that fired the second. **Deadlock.**

So we never go through HTTP. Each tool's ``handlers`` module exposes a
public ``handle_post(path, raw_bytes, raw_text, send_json) -> bool``
function — the very same one ``server.py`` calls during normal HTTP
dispatch. We invoke it in-process with a *captured* ``send_json``
that records what the handler would have replied. Result: every
validation, state check, and prerequisite the existing handler
already performs runs unchanged — we just get the JSON payload
returned to us instead of going out the wire.

Two execution shapes are supported:

* :func:`call_now` — fire the handler synchronously, return its
  payload. Use for fast actions (build_scenario, kill_pid, cancel,
  etc.) that finish in seconds.
* :func:`call_in_background` — same, but on a daemon thread. The
  Pilot skill returns immediately with ``{ok, started: true,
  message: "..."}`` and the agent's read skills (get_runner_state,
  get_agent_state) pick up progress from the underlying state.json.
  Use for handlers that block for minutes (run_validate, run_report
  in wlrun mode, rerun_verdict).
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable


# ── Defensive imports of the tool handler modules ────────────────────────
def _safe_import(modpath: str):
    try:
        return __import__(modpath, fromlist=["*"])
    except Exception:
        return None


_lr_runner_handlers   = _safe_import("tools.lr_runner.handlers")
_lr_agent_handlers    = _safe_import("tools.lr_agent.handlers")
_lr_recorder_handlers = _safe_import("tools.lr_recorder.handlers")
# Phase 3b: Locust adapter. Same handle_post/handle_get shape as the
# LR handler modules, so call_now / call_in_background work without
# any backend-specific code paths.
_locust_handlers      = _safe_import("tools.locust.handlers")


# ── Public helpers ───────────────────────────────────────────────────────
def call_now(
    handlers_module,
    path: str,
    body: dict | None = None,
) -> dict[str, Any]:
    """Drive ``handlers_module.handle_post`` in-process and return its
    JSON payload.

    Returns a dict shaped like the corresponding HTTP response would
    be. If the handler is missing or refuses the path, we return a
    clean error envelope (never raise).
    """
    if handlers_module is None:
        return {"ok": False, "error": "Target tool is not loaded on this server."}
    if not hasattr(handlers_module, "handle_post"):
        return {"ok": False, "error": f"{handlers_module.__name__} has no handle_post()."}

    body = body or {}
    raw_text  = json.dumps(body)
    raw_bytes = raw_text.encode("utf-8")

    captured: dict[str, Any] = {}
    def _capture(payload, status: int = 200):
        captured["payload"] = payload
        captured["status"]  = status

    try:
        handled = handlers_module.handle_post(
            path, raw_bytes, raw_text, _capture,
        )
    except Exception as exc:                                       # pragma: no cover
        return {"ok": False, "error": f"{path}: handler crashed: {exc}"}

    if not handled:
        return {"ok": False, "error": f"{path}: route not handled by this tool."}
    payload = captured.get("payload")
    status  = captured.get("status", 200)
    if not isinstance(payload, dict):
        # Some endpoints stream binary (e.g. /rec/download) — Pilot doesn't
        # need those, but degrade gracefully.
        return {"ok": False, "error": f"{path} returned non-JSON payload."}
    # A handler can answer with HTTP 4xx/5xx and still echo a friendly
    # error in the body — surface that cleanly to the LLM.
    if status >= 400:
        payload = {**payload, "_status": status, "ok": False}
    return payload


def call_in_background(
    handlers_module,
    path: str,
    body: dict | None = None,
    *,
    label: str = "",
    settle_ms: int = 200,
) -> dict[str, Any]:
    """Spawn a daemon thread that runs the handler, return immediately.

    A short ``settle_ms`` window lets the handler do its initial
    bookkeeping (state.json updates, child process spawn, etc.) so
    the user's next read-skill call sees the new running status.

    The thread's payload is *not* surfaced — by the time the user
    asks "is it done?", the handler has already updated state.json
    and the agent's :func:`skills._skill_get_runner_state` picks it
    up. If we wanted, we could attach a callback for fancier
    integrations later.
    """
    if handlers_module is None:
        return {"ok": False, "error": "Target tool is not loaded on this server."}

    state: dict[str, Any] = {"finished": False, "payload": None, "status": 0}

    def _runner():
        try:
            r = call_now(handlers_module, path, body)
            state["payload"] = r
            state["status"]  = 200
        except Exception as exc:                                   # pragma: no cover
            state["payload"] = {"ok": False, "error": f"{exc}"}
            state["status"]  = 500
        finally:
            state["finished"] = True

    th = threading.Thread(target=_runner, daemon=True,
                          name=f"pilot-bg-{label or path}")
    th.start()
    if settle_ms > 0:
        # Wait up to settle_ms — if the handler errors out fast (e.g. 409
        # "already running"), we want to surface that immediately
        # instead of pretending we kicked something off.
        t0 = time.monotonic()
        while not state["finished"] and (time.monotonic() - t0) * 1000 < settle_ms:
            time.sleep(0.01)
    if state["finished"]:
        # Fast-fail: return whatever the handler said, but flag we tried bg.
        payload = state["payload"] or {"ok": False, "error": "no payload"}
        if isinstance(payload, dict):
            payload = {**payload, "_background_fast_finish": True}
        return payload
    return {
        "ok":            True,
        "started":       True,
        "_background":   True,
        "thread_name":   th.name,
        "message":       (
            f"{label or path} started in background. "
            "Use a read skill (get_runner_state / get_agent_state / "
            "list_processes) to monitor progress."
        ),
    }


# ── Module accessors (used by skills.py) ─────────────────────────────────
def runner_handlers():
    return _lr_runner_handlers


def agent_handlers():
    return _lr_agent_handlers


def recorder_handlers():
    return _lr_recorder_handlers


def locust_handlers():
    """Return ``tools.locust.handlers`` if importable, else None.

    Pilot's Locust skills use this accessor (instead of the module
    global) so unit tests can monkey-patch in a fake handler.
    """
    return _locust_handlers


# ── Recording helper: input coercion ─────────────────────────────────────
# The recorder's ``_coerce_steps`` accepts three shapes:
#   * JSON list of ``{action, ...}`` dicts (used as-is),
#   * Multi-line string of http(s) URLs (one ``goto`` per line),
#   * Keyword DSL string (``goto ...``, ``click ...``, ``fill ...``, etc).
#
# The LLM, however, almost always emits clean structured arguments. We
# normalise three convenience shapes the model is most likely to pick:
#
#   * ``{"steps": [...]}``   — JSON list, passed straight through
#   * ``{"steps": "..."}``   — string, passed straight through
#   * ``{"goto_url": "...", "extra_dsl": "..."}`` — synthesised into a
#     keyword DSL string. ``extra_dsl`` lines are concatenated under a
#     leading ``goto <goto_url>`` line. This way the recorder routes
#     the whole thing through ``parse_keyword_steps`` which understands
#     verbs like ``click``, ``fill``, ``wait``, etc.
def normalise_recording_steps(args: dict) -> list[dict] | str | None:
    """Return a value the recorder's ``_coerce_steps`` can ingest, or
    None if the args don't supply enough info (the handler will then
    surface the "Provide at least a base_url OR one step." error
    verbatim, which is the right thing — the LLM sees it and asks the
    user for clarification)."""
    if isinstance(args.get("steps"), (list, str)):
        return args["steps"]
    goto_url = (args.get("goto_url") or "").strip()
    extra    = (args.get("extra_dsl") or "").strip()
    parts: list[str] = []
    if goto_url:
        parts.append(f"goto {goto_url}")
    if extra:
        parts.append(extra)
    return "\n".join(parts) if parts else None
