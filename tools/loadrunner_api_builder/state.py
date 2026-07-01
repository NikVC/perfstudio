"""Persistence layer for the LoadRunner API Builder.

Owns the read/write of ``workspace/state.json`` and the small CRUD
helpers the handlers call (``add_request``, ``update_request``,
``remove_request``, ``reorder``, ``clear``). Every mutation goes through
this module so we can keep schema validation in one place and never
write malformed state from a stray endpoint.

Each helper returns the updated state dict so handlers can immediately
respond with the fresh document — no follow-up read round-trip needed."""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from .shared import (
    ALLOWED_AUTH,
    ALLOWED_METHODS,
    ALLOWED_PAYLOADS,
    LR_API_STATE_FILE,
    default_state,
    ensure_lr_api_dirs,
)


# ── I/O ────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    """Read state.json, falling back to a fresh default when the file is
    missing or malformed. UI must never see a 500 on first visit."""
    if not os.path.exists(LR_API_STATE_FILE):
        return default_state()
    try:
        with open(LR_API_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return default_state()
    # Defensive normalisation — older docs may be missing fields.
    if not isinstance(doc, dict):
        return default_state()
    doc.setdefault("schema",   1)
    doc.setdefault("requests", [])
    if not isinstance(doc["requests"], list):
        doc["requests"] = []
    return doc


def save_state(state: dict) -> None:
    """Atomic write — write to ``state.json.tmp`` then rename so a crash
    mid-write can't corrupt the canonical file."""
    ensure_lr_api_dirs()
    tmp = LR_API_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, LR_API_STATE_FILE)


# ── Schema validation (single source of truth for what a request looks like)
def _coerce_headers(raw: Any) -> list[dict]:
    """Filter a header list down to ``[{name, value}, ...]`` with both
    fields stringified and stripped. Drops rows with empty names so the
    UI's "blank scratch row" never makes it into the saved doc."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for h in raw:
        if not isinstance(h, dict):
            continue
        name  = str(h.get("name")  or "").strip()
        value = str(h.get("value") or "")
        if not name:
            continue
        out.append({"name": name, "value": value})
    return out


def _coerce_auth(raw: Any) -> dict:
    """Validate the auth picker payload and drop unused fields so the
    saved state is minimal. Unknown auth kinds collapse to ``none``."""
    if not isinstance(raw, dict):
        return {"kind": "none"}
    kind = str(raw.get("kind") or "none").lower()
    if kind not in ALLOWED_AUTH:
        kind = "none"
    if kind == "bearer":
        return {"kind": "bearer", "token": str(raw.get("token") or "")}
    if kind == "basic":
        return {
            "kind":     "basic",
            "username": str(raw.get("username") or ""),
            "password": str(raw.get("password") or ""),
        }
    return {"kind": "none"}


def validate_request_payload(req: Any) -> tuple[bool, str, dict]:
    """Return ``(ok, error, cleaned_request)``.

    Performs the bare minimum validation needed to keep the saved doc
    sane (method/payload_kind in vocab, URL non-empty). Deeper rules
    (e.g. JSON parse errors) are the builder's job — handlers call the
    builder separately when the user clicks Preview/Export."""
    if not isinstance(req, dict):
        return False, "Request payload must be an object.", {}

    method = str(req.get("method") or "").upper()
    if method not in ALLOWED_METHODS:
        return False, f"Method must be one of {ALLOWED_METHODS} (got '{method}').", {}

    url = str(req.get("url") or "").strip()
    if not url:
        return False, "URL is required.", {}

    kind = str(req.get("payload_kind") or "none").lower()
    if kind not in ALLOWED_PAYLOADS:
        return False, f"Payload kind must be one of {ALLOWED_PAYLOADS}.", {}

    cleaned = {
        "id":           str(req.get("id") or "") or _new_id(),
        "step_name":    str(req.get("step_name") or "").strip(),
        "url":          url,
        "method":       method,
        "payload_kind": kind,
        "payload_body": str(req.get("payload_body") or ""),
        "headers":      _coerce_headers(req.get("headers")),
        "auth":         _coerce_auth(req.get("auth")),
    }
    return True, "", cleaned


def _new_id() -> str:
    """Short, URL-safe identifier. We don't need cryptographic
    randomness — collision resistance across a single sequence is
    enough, and short IDs read better in error messages."""
    return "r-" + uuid.uuid4().hex[:10]


# ── CRUD helpers ───────────────────────────────────────────────────────────
def add_request(req: dict) -> tuple[bool, str, dict]:
    """Append a request to the sequence. Returns (ok, error, state)."""
    ok, err, cleaned = validate_request_payload(req)
    if not ok:
        return False, err, load_state()
    state = load_state()
    # Fresh ID even when caller supplied one — collisions on add are
    # the most common UI bug and silently re-using an existing ID
    # would let "add" act as a stealth "update".
    cleaned["id"] = _new_id()
    state["requests"].append(cleaned)
    save_state(state)
    return True, "", state


def update_request(req_id: str, req: dict) -> tuple[bool, str, dict]:
    """Replace the request whose ID matches ``req_id``. Preserves the
    ID itself so the UI's selection survives the round-trip."""
    state = load_state()
    idx = _find_index(state, req_id)
    if idx < 0:
        return False, f"No request with id '{req_id}'.", state
    ok, err, cleaned = validate_request_payload(req)
    if not ok:
        return False, err, state
    cleaned["id"] = req_id
    state["requests"][idx] = cleaned
    save_state(state)
    return True, "", state


def remove_request(req_id: str) -> tuple[bool, str, dict]:
    """Remove the request whose ID matches ``req_id``."""
    state = load_state()
    idx = _find_index(state, req_id)
    if idx < 0:
        return False, f"No request with id '{req_id}'.", state
    state["requests"].pop(idx)
    save_state(state)
    return True, "", state


def reorder(order: list[str]) -> tuple[bool, str, dict]:
    """Reorder requests to match ``order`` (a list of request IDs).

    Strict: every ID in ``order`` must exist, and every existing request
    must be referenced exactly once. Anything else returns an error
    without mutating state — partial reorders are rarely what the user
    actually wanted."""
    state = load_state()
    if not isinstance(order, list):
        return False, "Order must be a list of request IDs.", state

    by_id = {r.get("id"): r for r in state["requests"]}
    if len(order) != len(by_id):
        return (
            False,
            f"Reorder length mismatch — got {len(order)} IDs, "
            f"sequence has {len(by_id)} requests.",
            state,
        )
    if set(order) != set(by_id.keys()):
        missing = set(by_id) - set(order)
        extra   = set(order) - set(by_id)
        return (
            False,
            f"Reorder IDs don't match. Missing: {sorted(missing)}; "
            f"Unknown: {sorted(extra)}.",
            state,
        )
    state["requests"] = [by_id[i] for i in order]
    save_state(state)
    return True, "", state


def clear() -> dict:
    """Wipe the whole sequence (back to schema default). Persists
    immediately so the caller's response shows the cleared state."""
    state = default_state()
    save_state(state)
    return state


def _find_index(state: dict, req_id: str) -> int:
    """Linear scan — sequences rarely exceed a couple of dozen
    requests, so a hash-map is overkill."""
    for i, r in enumerate(state.get("requests") or []):
        if r.get("id") == req_id:
            return i
    return -1
