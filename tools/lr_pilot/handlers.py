"""HTTP handlers for LR Pilot — owns the ``/pilot/*`` namespace.

Routes
------
GET  /pilot/health                — provider liveness, model loaded?
GET  /pilot/skills                — registry of skills the model can call
GET  /pilot/sessions              — recent past chat sessions (sidebar)
GET  /pilot/session/<id>          — full transcript for one session
GET  /pilot/settings              — current settings (provider, model, …)

POST /pilot/chat                  — start or continue a chat session
POST /pilot/confirm               — approve a parked mutating tool call
POST /pilot/cancel                — cancel a session (mark cancelled)
POST /pilot/delete_session        — remove a session file
POST /pilot/settings              — update provider / model / max_turns
POST /pilot/tool_call             — debug only: run a single skill (no LLM)

Dispatch contract matches the rest of the hub: ``handle_get`` /
``handle_post`` return ``True`` if they handled the route, ``False``
otherwise so the server falls through.
"""

from __future__ import annotations

import json
import threading
import time
import traceback
from typing import Callable

from . import memory, planner, shared, skills as skills_module
from .providers import get_provider


# ── In-process run lock ──────────────────────────────────────────────────
# The planner is synchronous and can take 10–60s per turn — sometimes
# longer with cold-loading models. We never want two parallel chat
# calls clobbering each other's session file, so a coarse lock per
# session_id serialises them.
_SESSION_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(session_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lk = _SESSION_LOCKS.get(session_id)
        if lk is None:
            lk = threading.Lock()
            _SESSION_LOCKS[session_id] = lk
        return lk


# ── Background runner for chat / confirm ─────────────────────────────────
# Phase 3c fix: long-running planner turns must not block the HTTP
# request from the browser. With Ollama on a busy / underprovisioned
# machine a single turn can take many minutes, and ANY layer in the
# path (browser idle timeout, Windows TCP, intermediate proxies, the
# Ollama daemon's own request lifecycle) may close the connection
# before the response arrives.
#
# Solution: spawn a daemon thread that drives ``planner.run_chat``,
# return ``{ok, session}`` to the browser IMMEDIATELY, and let the
# existing UI polling loop (``startPollingIfRunning`` in the chat
# panel) pick up turns as they're persisted to disk by the planner.
# The browser holds an HTTP request open for ~50ms instead of 9 min.
def _run_planner_in_background(
    *,
    session_id: str,
    goal: str | None,
    settings: dict,
    confirmed_call_id: str | None = None,
) -> threading.Thread:
    """Drive ``planner.run_chat`` on a daemon thread.

    The planner persists the session after every turn, so the UI's
    poller sees progress even though we returned to the browser
    long before the planner finished. If anything blows up inside
    the planner we mark the session as ``error`` so the UI's
    "running…" state doesn't hang forever.
    """
    lk = _lock_for(session_id)

    def _runner():
        # acquire the per-session lock — protects against double-fire
        # (browser retried, user double-clicked Send, etc.).
        if not lk.acquire(blocking=False):
            sess = memory.load_session(session_id) or {}
            sess["status"] = "error"
            sess["final_answer"] = (
                "Another planner turn is already running for this "
                "session. Wait for it to finish or use Cancel."
            )
            try:
                memory.save_session(sess)
            except Exception:
                pass
            return
        try:
            try:
                planner.run_chat(
                    goal=goal,
                    session_id=session_id,
                    settings=settings,
                    confirmed_call_id=confirmed_call_id,
                )
            except Exception as exc:
                tb = traceback.format_exc()
                sess = memory.load_session(session_id) or {}
                sess["status"] = "error"
                sess["final_answer"] = f"Planner crashed: {exc}"
                sess.setdefault("trace_lines", []).extend(
                    tb.strip().splitlines()[-30:]
                )
                try:
                    memory.save_session(sess)
                except Exception:
                    pass
        finally:
            lk.release()

    th = threading.Thread(
        target=_runner, daemon=True,
        name=f"pilot-planner-{session_id}",
    )
    th.start()
    return th


# ── Helpers ──────────────────────────────────────────────────────────────
def _read_json(text: str) -> dict:
    try:
        body = json.loads(text or "{}")
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _err(send_json, msg: str, status: int = 400):
    send_json({"ok": False, "error": msg}, status)


def _provider_from_settings(settings: dict):
    """Build a :class:`ChatProvider` from the persisted settings dict.

    Centralises the kwargs we forward across providers so the cloud
    BYOK fields (``api_base``, ``api_key``, ``cloud_model``) plumb
    through every call site uniformly. Both providers tolerate
    extraneous kwargs via accept-and-ignore in their __init__, so
    the same call works for ``provider="ollama"`` and
    ``provider="openai"``.

    Model selection rule: when the active provider is ``"openai"``
    we pass ``cloud_model`` (so the user can have a different model
    selected for cloud vs. local without trampling either choice).
    Local Ollama keeps using ``model``.
    """
    name  = (settings.get("provider") or "ollama").lower().strip()
    model = (settings.get("cloud_model") if name == "openai"
             else settings.get("model"))
    return get_provider(
        name,
        host=settings.get("host"),
        model=model,
        api_base=settings.get("api_base"),
        api_key=settings.get("api_key"),
    )


# ── GET handlers ─────────────────────────────────────────────────────────
def _handle_health(send_json: Callable):
    settings = shared.load_settings()
    try:
        provider = _provider_from_settings(settings)
        h = provider.health()
    except Exception as exc:
        h = {"ok": False, "error": f"{exc}"}
    # Surface the auto-switch audit so the UI can show "we switched
    # away from the configured model because it wasn't pulled".
    auto_log = settings.get("auto_switched_log") or []
    send_json({
        "ok":         bool(h.get("ok")),
        "provider":   h,
        "settings":   _public_settings(settings),
        "skill_count": len(skills_module.list_skill_summaries()),
        "last_auto_switch": auto_log[-1] if auto_log else None,
    })


def _handle_list_models(send_json: Callable):
    """Return the models this provider has installed plus the
    currently-configured choice. Powers the model picker in the UI."""
    settings = shared.load_settings()
    try:
        provider = _provider_from_settings(settings)
        h = provider.health()
    except Exception as exc:
        return _err(send_json, f"Provider unreachable: {exc}", 502)
    installed: list[str] = list(h.get("models") or [])
    current_model = settings.get("model") or shared.DEFAULT_MODEL
    current_installed = current_model in installed
    suggested = (
        shared.pick_best_installed_model(installed, prefer=current_model)
        if installed else None
    )
    send_json({
        "ok":                 bool(h.get("ok")),
        "host":               settings.get("host"),
        "provider":           settings.get("provider") or "ollama",
        "current_model":      current_model,
        "current_installed":  current_installed,
        "suggested_model":    suggested,
        "installed_models":   installed,
        "provider_error":     h.get("error"),
    })


def _handle_skills(send_json: Callable):
    send_json({
        "ok":     True,
        "skills": skills_module.list_skill_summaries(),
    })


def _handle_sessions(send_json: Callable, query: dict):
    try:
        limit = int(query.get("limit", ["25"])[0])
    except Exception:
        limit = 25
    limit = max(1, min(limit, 100))
    send_json({"ok": True, "sessions": memory.list_sessions(limit=limit)})


def _handle_session_detail(send_json: Callable, session_id: str):
    if not session_id:
        return _err(send_json, "Missing session id.", 400)
    sess = memory.load_session(session_id)
    if sess is None:
        return _err(send_json, f"Session {session_id!r} not found.", 404)
    send_json({"ok": True, "session": sess})


def _handle_get_settings(send_json: Callable):
    send_json({"ok": True, "settings": _public_settings(shared.load_settings())})


def _public_settings(s: dict) -> dict:
    """Return a settings dict safe to expose to the UI (no secrets).

    Critical privacy/security note about ``api_key``
    -----------------------------------------------
    We NEVER return the raw key — only a presence flag (``api_key_set``)
    and a short hint (last 4 chars, ``…sk-…abcd``) so the user can
    recognise WHICH of their keys is configured without ever shipping
    the full secret to the browser's JS heap or network tab. The
    cleartext key stays on disk in ``state/settings.json`` and only
    flows back to OpenAI / OpenRouter / Groq / etc. via the provider.
    """
    log = s.get("auto_switched_log") or []
    raw_key = s.get("api_key") or ""
    api_key_hint = ""
    if raw_key:
        # Show the last 4 chars to help users distinguish multiple keys
        # in their password manager. Anything shorter than 8 chars is
        # almost certainly a typo, not a real key — show "…" instead.
        api_key_hint = (raw_key[-4:] if len(raw_key) >= 8 else "…")
    return {
        "provider":         s.get("provider"),
        "model":            s.get("model"),
        "host":             s.get("host"),
        # Cloud / BYOK fields. ``api_key`` itself is NEVER exposed —
        # only ``api_key_set`` (bool) + a 4-char hint.
        "api_base":         s.get("api_base"),
        "cloud_model":      s.get("cloud_model"),
        "api_key_set":      bool(raw_key),
        "api_key_hint":     api_key_hint,
        "max_turns":         s.get("max_turns"),
        "turn_timeout_sec":  s.get("turn_timeout_sec"),
        "stall_timeout_sec": s.get("stall_timeout_sec") or shared.DEFAULT_STALL_TIMEOUT_SEC,
        "require_confirm_for_writes": bool(s.get("require_confirm_for_writes")),
        "persona":          s.get("persona") or "performance_expert",
        "last_auto_switch": log[-1] if log else None,
    }


# ── POST handlers ────────────────────────────────────────────────────────
def _handle_chat(raw_text: str, send_json: Callable):
    """Start (or continue) a chat session — IN THE BACKGROUND.

    Returns within milliseconds with the seed session payload. The
    planner runs on a daemon thread and persists each turn to
    ``sessions/<id>.json`` so the browser's existing poller picks
    them up. This eliminates HTTP-level timeouts entirely (browser
    idle, Windows TCP, proxies, Ollama daemon) — those all surfaced
    as "the chat times out at 9 minutes" symptoms with no fix from
    bumping turn_timeout_sec.
    """
    body       = _read_json(raw_text)
    goal       = (body.get("goal") or "").strip()
    session_id = (body.get("session_id") or "").strip() or None
    if not goal and not session_id:
        return _err(send_json, "Provide a 'goal' (new chat) or 'session_id' (continue).")

    settings = shared.load_settings()

    # ── Seed the session SYNCHRONOUSLY so we have an id to return ─────
    # We do exactly the bookkeeping ``planner.run_chat`` would do at
    # the top of its function (create / load session, append the
    # user's message, mark running) — that way the browser's first
    # render is correct and identical to the old synchronous path.
    if session_id:
        sess = memory.load_session(session_id)
        if sess is None:
            sess = memory.new_session(
                goal or "(resumed)",
                model=settings.get("model") or shared.DEFAULT_MODEL,
                provider=settings.get("provider") or "ollama",
            )
        # Refuse a second concurrent Send for the same session. The
        # background planner already has the per-session lock; if we
        # spawned a second runner here it would mark the session as
        # 'error' and overwrite the legitimate in-flight one. Instead
        # tell the user to wait or cancel — the UI's poller will
        # still pick up the in-flight turns.
        if sess.get("status") == "running":
            return _err(send_json,
                        "This session is already processing a turn. "
                        "Wait for it to finish or click Cancel first.",
                        409)
        # Treat a session that's already pending_confirmation specially:
        # if the user is just submitting another message, append it but
        # don't reset the pending flag — the planner will pick it up.
        if goal:
            sess.setdefault("messages", []).append({
                "role": "user", "content": goal, "ts": shared.now_iso(),
            })
            sess["status"]       = "running"
            sess["final_answer"] = ""
        memory.save_session(sess)
    else:
        if not goal:
            return _err(send_json, "A goal is required to start a new session.")
        sess = memory.new_session(
            goal,
            model=settings.get("model") or shared.DEFAULT_MODEL,
            provider=settings.get("provider") or "ollama",
        )
        sess.setdefault("messages", []).append({
            "role": "user", "content": goal, "ts": shared.now_iso(),
        })
        sess["status"] = "running"
        memory.save_session(sess)

    # ── Kick off the planner on a daemon thread + return now ──────────
    # We pass goal=None when continuing an existing session because the
    # user message has ALREADY been appended above; otherwise the
    # planner would append a second copy.
    _run_planner_in_background(
        session_id=sess["session_id"],
        goal=None if session_id else None,    # always None — message already appended
        settings=settings,
    )
    send_json({
        "ok":          True,
        "session":     sess,
        "_async":      True,
        "running":     True,
        "message":     "Planner started in background; poll the session for progress.",
    })


def _handle_confirm(raw_text: str, send_json: Callable):
    """Approve a parked mutating skill — IN THE BACKGROUND.

    Same async pattern as ``_handle_chat``: clear the pending flag
    so the UI immediately reflects "running again", spawn the
    planner with the confirmed call_id, return.
    """
    body = _read_json(raw_text)
    sid  = (body.get("session_id") or "").strip()
    cid  = (body.get("call_id")    or "").strip()
    if not sid or not cid:
        return _err(send_json, "session_id and call_id are required.")
    settings = shared.load_settings()
    sess = memory.load_session(sid)
    if sess is None:
        return _err(send_json, f"Session {sid!r} not found.", 404)
    # Idempotency note: if the user clicks Approve twice, both calls
    # come through here. The planner's confirmed-id log (T1.A3 fix in
    # planner.py) guarantees the skill itself fires only once. We just
    # need to make the second confirm not start a *second* background
    # thread — the per-session lock handles that.
    sess["status"] = "running"
    sess.pop("pending", None)
    memory.save_session(sess)
    _run_planner_in_background(
        session_id=sid,
        goal=None,
        settings=settings,
        confirmed_call_id=cid,
    )
    send_json({
        "ok":      True,
        "session": sess,
        "_async":  True,
        "running": True,
        "message": (f"Approved {cid}; planner resumed in background. "
                    f"Poll the session for the result."),
    })


def _handle_cancel(raw_text: str, send_json: Callable):
    body = _read_json(raw_text)
    sid  = (body.get("session_id") or "").strip()
    if not sid:
        return _err(send_json, "session_id is required.")
    sess = memory.load_session(sid)
    if sess is None:
        return _err(send_json, f"Session {sid!r} not found.", 404)
    sess["status"] = "cancelled"
    sess.pop("pending", None)
    memory.save_session(sess)
    send_json({"ok": True, "session": sess})


def _handle_delete_session(raw_text: str, send_json: Callable):
    body = _read_json(raw_text)
    sid  = (body.get("session_id") or "").strip()
    if not sid:
        return _err(send_json, "session_id is required.")
    deleted = memory.delete_session(sid)
    send_json({"ok": True, "deleted": deleted})


def _handle_set_settings(raw_text: str, send_json: Callable):
    from . import personas as _personas
    body = _read_json(raw_text)
    cur  = shared.load_settings()
    # Accept only known keys; silently drop anything else so a
    # malicious / sloppy client can't sneak unexpected fields in.
    # ``api_key`` / ``api_base`` / ``cloud_model`` are the cloud-mode
    # BYOK fields. ``api_key`` is NEVER returned via _public_settings;
    # only saved to disk under ``state/settings.json``.
    allowed = ("provider", "model", "host",
               "api_key", "api_base", "cloud_model",
               "max_turns",
               "turn_timeout_sec", "stall_timeout_sec",
               "require_confirm_for_writes", "persona")
    for k in allowed:
        if k in body:
            cur[k] = body[k]
    # Provider sanity. We accept "ollama" and "openai" today; an
    # unknown value would only fail later with an obscure
    # ``Unknown LR Pilot provider`` error inside ``get_provider``.
    # Surface it now so the UI can show a clean validation message.
    if "provider" in body:
        prov = (body["provider"] or "").lower().strip()
        if prov not in ("ollama", "openai"):
            return _err(send_json,
                        f"Unknown provider {prov!r}. "
                        f"Supported: ['ollama', 'openai'].",
                        400)
        cur["provider"] = prov
    # API key handling: an empty string is a SIGNAL to clear the saved
    # key (user wants to revoke). A missing key field leaves the
    # existing value intact (so a UI sending only ``provider`` doesn't
    # accidentally erase the key). The trim guards against keys
    # accidentally pasted with surrounding whitespace.
    if "api_key" in body:
        cur["api_key"] = (body["api_key"] or "").strip()
    # api_base normalisation — strip trailing slash so "/chat/completions"
    # joins cleanly. Empty string falls back to the OpenAI default at
    # provider construction time.
    if "api_base" in body:
        cur["api_base"] = (body["api_base"] or "").strip().rstrip("/")
    # Validate the persona BEFORE we save — an unknown key is rejected
    # outright so the dropdown can't accidentally lock the agent into
    # a value the planner doesn't recognise. (The planner falls back
    # silently anyway, but failing fast at save-time is the better UX.)
    if "persona" in body and cur.get("persona") not in _personas.PERSONAS:
        return _err(send_json,
                    f"Unknown persona {cur.get('persona')!r}. "
                    f"Known: {sorted(_personas.PERSONAS.keys())}",
                    400)
    shared.save_settings(cur)
    send_json({"ok": True, "settings": _public_settings(cur)})


def _handle_list_personas(send_json: Callable):
    """Return the personas the user can pick from in the settings modal.

    Read-only metadata only — the full prompt text never leaves the
    server. Keeps the prompt out of the browser's network log and
    out of the JS heap (small models trained on web data have a
    nasty habit of regurgitating system prompts they were exposed
    to elsewhere).
    """
    from . import personas as _personas
    cur = shared.load_settings()
    send_json({
        "ok":       True,
        "personas": _personas.list_personas(),
        "current":  cur.get("persona") or _personas.DEFAULT_PERSONA,
        "default":  _personas.DEFAULT_PERSONA,
    })


def _handle_warmup(send_json: Callable):
    """Pre-load the configured model into the daemon's VRAM/RAM so the
    next chat turn doesn't pay the cold-start cost.

    Idempotent. Blocks for up to 90 s while the daemon loads the model
    weights — that's expected. The UI shows a spinner during the call.
    """
    settings = shared.load_settings()
    try:
        provider = _provider_from_settings(settings)
    except Exception as exc:
        return _err(send_json, f"Provider unavailable: {exc}", 502)
    if not hasattr(provider, "warmup"):
        return _err(send_json,
                    f"Provider {provider.name!r} does not support warmup.",
                    501)
    result = provider.warmup()
    send_json(result, 200 if result.get("ok") else 502)


def _handle_tool_call(raw_text: str, send_json: Callable):
    """Debug-only: run a single skill without invoking the LLM.

    Useful for the UI's "test a skill" panel and for smoke tests, so
    we can verify every skill produces a clean payload independent of
    whether Ollama is available.
    """
    body = _read_json(raw_text)
    name = (body.get("name") or "").strip()
    args = body.get("arguments") or {}
    if not name:
        return _err(send_json, "'name' (skill name) is required.")
    if not isinstance(args, dict):
        return _err(send_json, "'arguments' must be an object.")
    skill = skills_module.get_registry().get(name)
    if skill is None:
        return _err(send_json, f"Unknown skill {name!r}.", 404)
    settings = shared.load_settings()
    if skill.mutating and settings.get("require_confirm_for_writes", True):
        if not body.get("force"):
            return send_json({
                "ok":              False,
                "error":           "Mutating skill requires 'force: true' on direct call.",
                "mutating":        True,
                "needs_confirm":   True,
            })
    t0 = time.monotonic()
    result = skills_module.execute_skill(name, args)
    dt = int((time.monotonic() - t0) * 1000)
    send_json({
        "ok":         bool(result.get("ok", True)),
        "skill":      name,
        "arguments":  args,
        "result":     result,
        "elapsed_ms": dt,
    })


# ── Public dispatch (called by server.py) ────────────────────────────────
def handle_get(path: str, send_json: Callable, raw_handler=None) -> bool:
    """Return True if this module handled the GET path."""
    # Static routes first.
    if path == "/pilot/health":
        _handle_health(send_json); return True
    if path == "/pilot/skills":
        _handle_skills(send_json); return True
    if path == "/pilot/models":
        _handle_list_models(send_json); return True
    if path == "/pilot/settings":
        _handle_get_settings(send_json); return True
    if path == "/pilot/personas":
        _handle_list_personas(send_json); return True
    if path == "/pilot/sessions":
        # Try to read query string off raw_handler if provided.
        query = {}
        try:
            from urllib.parse import urlparse, parse_qs
            if raw_handler is not None:
                query = parse_qs(urlparse(raw_handler.path).query)
        except Exception:
            query = {}
        _handle_sessions(send_json, query); return True
    if path.startswith("/pilot/session/"):
        sid = path[len("/pilot/session/"):].strip("/")
        _handle_session_detail(send_json, sid); return True
    return False


def handle_post(path: str, raw_body_bytes: bytes, raw_body_text: str,
                send_json: Callable, raw_handler=None) -> bool:
    """Return True if this module handled the POST path."""
    if path == "/pilot/chat":
        _handle_chat(raw_body_text, send_json); return True
    if path == "/pilot/confirm":
        _handle_confirm(raw_body_text, send_json); return True
    if path == "/pilot/cancel":
        _handle_cancel(raw_body_text, send_json); return True
    if path == "/pilot/delete_session":
        _handle_delete_session(raw_body_text, send_json); return True
    if path == "/pilot/settings":
        _handle_set_settings(raw_body_text, send_json); return True
    if path == "/pilot/warmup":
        _handle_warmup(send_json); return True
    if path == "/pilot/tool_call":
        _handle_tool_call(raw_body_text, send_json); return True
    return False
