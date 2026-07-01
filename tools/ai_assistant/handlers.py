"""HTTP handlers for the AI assistant.

Mirrors the dispatch pattern in ``tools/loadrunner/handlers.py``:
``server.AppHandler`` calls :func:`handle_get` / :func:`handle_post`
with a parsed URL path; each returns ``True`` if it owns the route.

Endpoints
---------
``GET  /ai/health``      → liveness + which model is active. Used by
                           every tool's UI to render an "AI ready" pill.
``POST /ai/assist``      → ``{task, context, model?}`` → unified
                           response envelope (see ``client.run_task``).
"""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Callable

from . import client


# ── Helpers ────────────────────────────────────────────────────────────────
def _parse_json_body(raw_body_text: str) -> tuple[bool, dict | str]:
    """Same shape as the other handlers' parsers — returns
    ``(ok, doc_or_error_string)`` so callers can route to a 400 with
    one branch."""
    if not raw_body_text or not raw_body_text.strip():
        return True, {}
    try:
        doc = json.loads(raw_body_text)
    except Exception as exc:
        return False, f"Invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return False, "Body must be a JSON object."
    return True, doc


# ── Route handlers ─────────────────────────────────────────────────────────
def _handle_health(send_json: Callable[..., None]) -> None:
    """Returns 200 with ``{ok, version, model_loaded, models}`` whether
    or not Ollama is up. The UI uses the ``ok`` flag (not the HTTP
    status) to decide pill colour — that way we never have to handle a
    non-2xx response just for a "service down" state."""
    send_json(client.health())


def _handle_assist(raw_body_text: str,
                   send_json: Callable[..., None]) -> None:
    """Run one task. Required body shape::

        { "task": "<task_id>", "context": { ... }, "model"?: "<name>" }

    The handler delegates to :func:`client.run_task` which validates the
    task ID, enforces required context fields, calls Ollama, and parses
    the JSON reply. We just bridge HTTP semantics on top of that."""
    ok, doc = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc}, HTTPStatus.BAD_REQUEST)
        return
    task    = (doc or {}).get("task")
    ctx     = (doc or {}).get("context") or {}
    model   = (doc or {}).get("model")
    if not task or not isinstance(task, str):
        send_json({"ok": False, "error": "Body must include a 'task' string."},
                  HTTPStatus.BAD_REQUEST)
        return
    if not isinstance(ctx, dict):
        send_json({"ok": False, "error": "'context' must be an object."},
                  HTTPStatus.BAD_REQUEST)
        return

    result = client.run_task(task, ctx, model=model)
    if not result.get("ok"):
        # 502 because the upstream (Ollama) is the failure surface most
        # of the time — networking, missing model, or invalid prompt.
        # ``client.run_task`` puts the precise reason into ``error``.
        status = HTTPStatus.BAD_GATEWAY
        # Distinguish bad request (unknown task / missing fields) so the
        # UI can show a different error vs. "Ollama is down".
        err = (result.get("error") or "").lower()
        if "unknown task" in err or "missing required" in err:
            status = HTTPStatus.BAD_REQUEST
        send_json(result, status)
        return
    send_json(result)


# ── Dispatchers (called from server.AppHandler) ────────────────────────────
def handle_get(path: str, send_json: Callable[..., None], **_unused) -> bool:
    """Return True if ``path`` is an AI assistant GET route we handled."""
    if path == "/ai/health":
        _handle_health(send_json)
        return True
    return False


def handle_post(path: str,
                raw_body_bytes: bytes,
                raw_body_text:  str,
                send_json:      Callable[..., None]) -> bool:
    """Return True if ``path`` is an AI assistant POST route we handled."""
    if path == "/ai/assist":
        _handle_assist(raw_body_text, send_json)
        return True
    return False
