"""HTTP handlers for the LoadRunner API Builder.

Mirrors the dispatch pattern in ``tools/loadrunner/handlers.py``:
``server.AppHandler`` calls :func:`handle_get` / :func:`handle_post` with
the parsed URL path; each returns ``True`` if it owns the route.

Endpoints
---------
``GET  /lr_api/state``                      → current sequence document.
``GET  /lr_api/preview_action``             → render the full Action.c into a string.
``GET  /lr_api/download_action``            → stream Action.c as an attachment.
``POST /lr_api/requests``                   → append a new request.
``POST /lr_api/requests/<id>``              → update an existing request (PUT-ish via POST so the simple form-only dispatcher works).
``POST /lr_api/requests/<id>/delete``       → remove a request (POST-only path keeps the dispatcher minimal).
``POST /lr_api/requests/<id>/preview``      → render snippet for one request only.
``POST /lr_api/reorder``                    → reorder the whole sequence.
``POST /lr_api/validate_payload``           → run JSON/XML/form validation server-side (so the UI can show a clear error before saving).
``POST /lr_api/reset``                      → wipe the workspace.
"""

from __future__ import annotations

import json
import os
import shutil
from http import HTTPStatus
from typing import Callable

from . import state as state_mod
from .builder import build_action_c, build_request_snippet, validate_payload
from .shared import (
    LR_API_ACTION_C,
    LR_API_OUTPUTS,
    LR_API_WORKSPACE,
    ensure_lr_api_dirs,
)


# ── GET handlers ──────────────────────────────────────────────────────────
def _handle_state(send_json: Callable[..., None]) -> None:
    send_json({"ok": True, "state": state_mod.load_state()})


def _handle_preview_action(send_json: Callable[..., None]) -> None:
    """Render the *current* Action.c as a string and return it inline
    (no file write). Same data the download endpoint streams, so the UI
    can show a live preview without round-tripping a download."""
    result = build_action_c(state_mod.load_state())
    if not result.get("ok"):
        send_json(result, HTTPStatus.BAD_REQUEST)
        return
    send_json({
        "ok":             True,
        "action_c":       result["action_c"],
        "request_count":  result["request_count"],
        "warnings":       result.get("warnings", []),
    })


def _handle_download_action(handler) -> None:
    """Stream the rendered Action.c as a ``.c`` attachment. Generated
    on-the-fly (no on-disk cache to keep stale) and persisted to
    ``outputs/Action.c`` so users can also grab the file directly off
    disk if they prefer."""
    result = build_action_c(state_mod.load_state())
    if not result.get("ok"):
        body = json.dumps(result).encode("utf-8")
        handler.send_response(HTTPStatus.BAD_REQUEST)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return
    text = result["action_c"]
    # Persist a copy too so the user can find it on disk.
    try:
        ensure_lr_api_dirs()
        with open(LR_API_ACTION_C, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    except Exception:
        # Best-effort — the download still works even if the disk
        # write fails (read-only filesystem, etc.).
        pass

    data = text.encode("utf-8")
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Content-Disposition", 'attachment; filename="Action.c"')
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(data)


# ── POST handlers ─────────────────────────────────────────────────────────
def _parse_json_body(raw_body_text: str) -> tuple[bool, dict | str]:
    """Tiny helper — try to parse JSON, return (ok, doc-or-error-string).
    The handlers each have a slightly different error envelope, so we
    keep parsing separate to avoid duplicating the try/except."""
    if not raw_body_text or not raw_body_text.strip():
        return True, {}
    try:
        doc = json.loads(raw_body_text)
    except Exception as exc:
        return False, f"Invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return False, "Body must be a JSON object."
    return True, doc


def _handle_add_request(raw_body_text: str,
                        send_json: Callable[..., None]) -> None:
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    ok, err, state = state_mod.add_request(doc_or_err)
    if not ok:
        send_json({"ok": False, "error": err}, HTTPStatus.BAD_REQUEST)
        return
    send_json({"ok": True, "state": state, "message": "Request added."})


def _handle_update_request(req_id: str,
                           raw_body_text: str,
                           send_json: Callable[..., None]) -> None:
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    ok, err, state = state_mod.update_request(req_id, doc_or_err)
    if not ok:
        # Differentiate "not found" so the UI can refresh the list and
        # warn the user without showing a generic "save failed".
        status = HTTPStatus.NOT_FOUND if "No request with id" in err else HTTPStatus.BAD_REQUEST
        send_json({"ok": False, "error": err}, status)
        return
    send_json({"ok": True, "state": state, "message": "Request updated."})


def _handle_delete_request(req_id: str,
                           send_json: Callable[..., None]) -> None:
    ok, err, state = state_mod.remove_request(req_id)
    if not ok:
        send_json({"ok": False, "error": err}, HTTPStatus.NOT_FOUND)
        return
    send_json({"ok": True, "state": state, "message": "Request removed."})


def _handle_preview_one(req_id: str,
                        raw_body_text: str,
                        send_json: Callable[..., None]) -> None:
    """Render a single request's snippet. Body may contain an
    *override* request payload (the form's current value) so the user
    sees their unsaved edits in the preview; if no body is provided we
    fall back to the saved version of the request."""
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    overrides = doc_or_err if isinstance(doc_or_err, dict) else {}
    state = state_mod.load_state()
    target = next((r for r in state["requests"] if r.get("id") == req_id), None)
    # Order: overrides win if present, else use the saved request, else
    # the overrides alone (caller wants a one-shot preview for an
    # unsaved request).
    if target is None and not overrides:
        send_json({"ok": False, "error": f"No request with id '{req_id}'."},
                  HTTPStatus.NOT_FOUND)
        return
    merged = dict(target or {})
    merged.update(overrides or {})
    result = build_request_snippet(merged)
    if not result.get("ok"):
        send_json(result, HTTPStatus.BAD_REQUEST)
        return
    send_json(result)


def _handle_preview_ephemeral(raw_body_text: str,
                              send_json: Callable[..., None]) -> None:
    """Render a snippet from a request payload that hasn't been saved
    yet. Used by the "Add new" form's live preview pane so the user can
    see their work before committing."""
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    result = build_request_snippet(doc_or_err)
    if not result.get("ok"):
        send_json(result, HTTPStatus.BAD_REQUEST)
        return
    send_json(result)


def _handle_reorder(raw_body_text: str,
                    send_json: Callable[..., None]) -> None:
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    order = doc_or_err.get("order") if isinstance(doc_or_err, dict) else None
    if not isinstance(order, list):
        send_json({"ok": False, "error": "Body must include an 'order' list."},
                  HTTPStatus.BAD_REQUEST)
        return
    ok, err, state = state_mod.reorder([str(x) for x in order])
    if not ok:
        send_json({"ok": False, "error": err}, HTTPStatus.BAD_REQUEST)
        return
    send_json({"ok": True, "state": state, "message": "Sequence reordered."})


def _handle_validate_payload(raw_body_text: str,
                             send_json: Callable[..., None]) -> None:
    """Stand-alone JSON/XML/form validation. Used by the "Format /
    Validate" button on the body editor — gives the user a precise
    line:column error message without saving anything."""
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    kind = (doc_or_err.get("kind") or "none") if isinstance(doc_or_err, dict) else "none"
    body = (doc_or_err.get("body") or "") if isinstance(doc_or_err, dict) else ""
    send_json(validate_payload(str(kind).lower(), str(body)))


def _handle_reset(send_json: Callable[..., None]) -> None:
    """Wipe ``workspace`` + ``outputs`` and recreate empty dirs.

    This tool is fully self-contained — its reset does NOT touch any
    other tool's workspace, the Locust hub state, etc."""
    try:
        for d in (LR_API_WORKSPACE, LR_API_OUTPUTS):
            shutil.rmtree(d, ignore_errors=True)
        ensure_lr_api_dirs()
        state_mod.save_state(state_mod.load_state())  # write a fresh default state.json
        send_json({"ok": True, "message": "LoadRunner API Builder reset."})
    except Exception as exc:
        # Best-effort recover so the UI doesn't get stuck with no state file.
        try:
            ensure_lr_api_dirs()
            state_mod.save_state(state_mod.load_state())
        except Exception:
            pass
        send_json({"ok": False, "error": f"Reset failed: {exc}"})


# ── Dispatchers (called from server.AppHandler) ────────────────────────────
_REQUESTS_PREFIX = "/lr_api/requests/"


def handle_get(path: str,
               send_json: Callable[..., None],
               raw_handler=None) -> bool:
    """Return True if ``path`` is a LR API Builder GET route we handled."""
    if path == "/lr_api/state":
        _handle_state(send_json)
        return True
    if path == "/lr_api/preview_action":
        _handle_preview_action(send_json)
        return True
    if path == "/lr_api/download_action":
        if raw_handler is not None:
            _handle_download_action(raw_handler)
        else:
            send_json({"ok": False,
                       "error": "download_action requires raw handler."},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        return True
    return False


def handle_post(path: str,
                raw_body_bytes: bytes,
                raw_body_text:  str,
                send_json:      Callable[..., None]) -> bool:
    """Return True if ``path`` is a LR API Builder POST route we handled."""
    if path == "/lr_api/requests":
        _handle_add_request(raw_body_text, send_json)
        return True
    if path == "/lr_api/reorder":
        _handle_reorder(raw_body_text, send_json)
        return True
    if path == "/lr_api/validate_payload":
        _handle_validate_payload(raw_body_text, send_json)
        return True
    if path == "/lr_api/preview_request":
        # Ephemeral preview — request payload is in the body, no
        # ``state.json`` mutation. Used by the "new request" form.
        _handle_preview_ephemeral(raw_body_text, send_json)
        return True
    if path == "/lr_api/reset":
        _handle_reset(send_json)
        return True

    # Parametric routes: /lr_api/requests/<id>/<action> and /lr_api/requests/<id>
    if path.startswith(_REQUESTS_PREFIX):
        tail = path[len(_REQUESTS_PREFIX):].strip("/")
        parts = tail.split("/")
        if len(parts) == 1 and parts[0]:
            # /lr_api/requests/<id>  → update
            _handle_update_request(parts[0], raw_body_text, send_json)
            return True
        if len(parts) == 2 and parts[1] == "delete":
            _handle_delete_request(parts[0], send_json)
            return True
        if len(parts) == 2 and parts[1] == "preview":
            _handle_preview_one(parts[0], raw_body_text, send_json)
            return True

    return False
