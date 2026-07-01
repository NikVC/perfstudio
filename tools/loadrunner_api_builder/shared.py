"""Shared paths and constants for the LoadRunner API Builder tool.

Every artefact this tool writes lives under ``tools/loadrunner_api_builder/``
— the workspace (current session state) under ``workspace/``, the generated
``Action.c`` under ``outputs/``, and the UI under ``static/``. There is NO
overlap with the recording-based ``tools/loadrunner`` package; the two
tools can be reset independently.

State machine
-------------
``LR_API_STATE_FILE`` is a single JSON document that holds the user's
in-progress request *sequence*. Each request entry carries everything the
builder needs to render it later (URL, method, headers, auth, payload).
The UI never assembles raw VuGen syntax client-side — it always round-
trips through this state document so the canonical source of truth lives
on the server."""

from __future__ import annotations

import os

# ── Filesystem layout (per-tool, fully isolated) ───────────────────────────
LR_API_PKG_DIR    = os.path.dirname(os.path.abspath(__file__))
LR_API_WORKSPACE  = os.path.join(LR_API_PKG_DIR, "workspace")
LR_API_OUTPUTS    = os.path.join(LR_API_PKG_DIR, "outputs")
LR_API_STATIC     = os.path.join(LR_API_PKG_DIR, "static")

# Current session state. One file holds the entire request sequence — no
# per-request files, because the sequence is conceptually a single edit
# unit and we never need to query "just request #4 standalone".
LR_API_STATE_FILE = os.path.join(LR_API_WORKSPACE, "state.json")

# Generated artefacts. ACTION_C_FILE is the export the user downloads;
# everything else (per-request preview, validation errors) is in-memory.
LR_API_ACTION_C   = os.path.join(LR_API_OUTPUTS,  "Action.c")

# ── Whitelisted vocabulary ─────────────────────────────────────────────────
# The UI's <select> options must match this set exactly. Keeping it as a
# server-side constant means we can reject malformed payloads (e.g. an
# attacker POSTing method="ROGUE") with a clean 400 rather than letting
# bad input flow into the builder.
ALLOWED_METHODS  = ("GET", "POST", "PUT", "PATCH", "DELETE")
ALLOWED_PAYLOADS = ("none", "json", "xml", "raw", "form")
ALLOWED_AUTH     = ("none", "bearer", "basic")


def ensure_lr_api_dirs() -> None:
    """Create workspace + outputs dirs if missing. Cheap; called from the
    server's startup hook and from every state-mutating endpoint so a
    manually-deleted directory doesn't break the next request."""
    for d in (LR_API_WORKSPACE, LR_API_OUTPUTS):
        os.makedirs(d, exist_ok=True)


def default_state() -> dict:
    """Initial empty state — no requests, but a valid schema document so
    callers can rely on ``state['requests']`` always being a list."""
    return {
        "schema":   1,
        "requests": [],
    }
