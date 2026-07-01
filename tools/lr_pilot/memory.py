"""Session-level memory for LR Pilot.

A "session" is one chat thread between the user and the agent. We
persist each session to its own JSON file (``sessions/<id>.json``)
so:

* The UI can show a sidebar of past chats.
* The agent can recall earlier conversations via the
  ``list_my_sessions`` / ``recall_session`` skills.
* Crashes don't lose context — every turn appends to disk.

Phase 1 deliberately keeps this as flat-file JSON (no SQLite, no
embeddings). It's plenty for the volumes a local user generates,
keeps the dependency surface zero, and makes debugging trivial
(``cat sessions/<id>.json``). Phase 3 can swap this out for SQLite +
sentence-transformers if cross-run semantic recall becomes useful.

File shape (keys are stable; UI / skills depend on them)::

    {
      "session_id":   "<unix>-<hex>",
      "created_at":   "<ISO-8601>",
      "updated_at":   "<ISO-8601>",
      "goal":         "<first user message>",
      "model":        "<model used>",
      "provider":     "ollama",
      "messages":     [ {role, content, tool_calls?, tool_call_id?, name?, ts} ],
      "tool_calls":   [ {turn, name, arguments, result, ok, elapsed_ms, ts} ],
      "final_answer": "<last assistant text>",
      "status":       "running" | "ok" | "error" | "cancelled" | "halt_max_turns",
      "turns_used":   <int>,
      "elapsed_ms":   <int>      # cumulative LLM call time
    }
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import shared


# ── Low-level file IO ────────────────────────────────────────────────────
def _session_path(session_id: str) -> Path:
    """Return the on-disk path for ``session_id``.

    We sanitise aggressively — only ``A-Za-z0-9._-`` are allowed in the
    id so a malicious caller can't traverse out of the sessions dir
    via ``../etc/passwd``-style payloads.
    """
    safe = "".join(
        c if (c.isalnum() or c in "._-") else "_"
        for c in (session_id or "")
    )
    return shared.LR_PILOT_SESSIONS / f"{safe}.json"


def new_session(goal: str, *, model: str, provider: str = "ollama") -> dict:
    """Create a fresh session dict (not yet written to disk)."""
    sid = shared.new_session_id()
    now = shared.now_iso()
    return {
        "session_id":   sid,
        "created_at":   now,
        "updated_at":   now,
        "goal":         goal,
        "model":        model,
        "provider":     provider,
        "messages":     [],
        "tool_calls":   [],
        "final_answer": "",
        "status":       "running",
        "turns_used":   0,
        "elapsed_ms":   0,
    }


def save_session(session: dict) -> None:
    """Atomically write a session to disk (write-temp, rename)."""
    shared.ensure_lr_pilot_dirs()
    sid = session.get("session_id") or shared.new_session_id()
    path = _session_path(sid)
    session["session_id"] = sid
    session["updated_at"] = shared.now_iso()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(session, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


def load_session(session_id: str) -> dict | None:
    """Return a stored session, or ``None`` if it doesn't exist."""
    path = _session_path(session_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def delete_session(session_id: str) -> bool:
    """Remove a session file. Returns True if a file was deleted."""
    path = _session_path(session_id)
    if not path.exists():
        return False
    try:
        path.unlink()
        return True
    except Exception:
        return False


# ── Listing / summarisation ──────────────────────────────────────────────
def list_sessions(*, limit: int = 25) -> list[dict]:
    """Return the most recent ``limit`` sessions as small headline dicts.

    Sorted newest-first by file mtime. Each entry is small enough to
    drop into a chat-history sidebar without further trimming.
    """
    shared.ensure_lr_pilot_dirs()
    rows: list[tuple[float, dict]] = []
    for fpath in shared.LR_PILOT_SESSIONS.glob("*.json"):
        try:
            mtime = fpath.stat().st_mtime
            blob  = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(blob, dict):
            continue
        rows.append((mtime, {
            "session_id":  blob.get("session_id"),
            "goal":        _short(blob.get("goal"), 160),
            "status":      blob.get("status"),
            "model":       blob.get("model"),
            "created_at":  blob.get("created_at"),
            "updated_at":  blob.get("updated_at"),
            "turns_used":  blob.get("turns_used", 0),
            "tool_calls":  len(blob.get("tool_calls") or []),
        }))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [r[1] for r in rows[:limit]]


def summarise_session(sess: dict) -> dict:
    """Compact view fed back into the LLM via ``recall_session`` skill.

    We strip the message-by-message transcript (too noisy for recall)
    and keep the goal, the names of tools called, and the final answer.
    """
    if not isinstance(sess, dict):
        return {}
    return {
        "session_id":   sess.get("session_id"),
        "created_at":   sess.get("created_at"),
        "goal":         _short(sess.get("goal"), 320),
        "model":        sess.get("model"),
        "status":       sess.get("status"),
        "turns_used":   sess.get("turns_used", 0),
        "tool_calls": [
            {
                "name":      tc.get("name"),
                "arguments": tc.get("arguments"),
                "ok":        tc.get("ok"),
            }
            for tc in (sess.get("tool_calls") or [])[-10:]
            if isinstance(tc, dict)
        ],
        "final_answer": _short(sess.get("final_answer"), 600),
    }


# ── Helpers ──────────────────────────────────────────────────────────────
def _short(s: Any, n: int) -> str:
    if s is None:
        return ""
    s2 = s if isinstance(s, str) else str(s)
    return s2 if len(s2) <= n else s2[: n - 1] + "…"
