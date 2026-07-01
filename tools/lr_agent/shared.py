"""Paths, state schema, and tiny helpers for the LR Agent tool.

The agent's state is intentionally *separate* from the LR Runner's
state.json: the agent records its own run id, current node, traces,
and LLM verdict. The LR Runner state is loaded/saved by the node
implementations so the user can switch to /tools/lr-runner at any
time and see the same artefacts the agent produced."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone

# ── Filesystem layout (per-tool, fully isolated) ───────────────────────────
LR_AGENT_PKG_DIR   = os.path.dirname(os.path.abspath(__file__))
LR_AGENT_WORKSPACE = os.path.join(LR_AGENT_PKG_DIR, "workspace")
LR_AGENT_STATIC    = os.path.join(LR_AGENT_PKG_DIR, "static")
LR_AGENT_TRACES    = os.path.join(LR_AGENT_WORKSPACE, "traces")

LR_AGENT_STATE_FILE = os.path.join(LR_AGENT_WORKSPACE, "state.json")
# Per-run log files (one per agent invocation). Lives under traces/ so
# the LangGraph checkpointer can also drop its sqlite db next to them
# without polluting the workspace root.
def trace_log_path(run_id: str) -> str:
    return os.path.join(LR_AGENT_TRACES, f"{run_id}.log")


# ── Pipeline node IDs ──────────────────────────────────────────────────────
# Ordering matters: the UI renders them in this order; the LangGraph
# entry/exit + edges are wired to match.
NODE_IDS = (
    "import_script",
    "enhance",
    "scenario",
    "validate",
    "execute",
    "report",
    "verdict",
)

NODE_LABELS = {
    "import_script": "Import script",
    "enhance":       "Enhance (correlate)",
    "scenario":      "Build scenario",
    "validate":      "Validate (replay)",
    "execute":       "Execute load test",
    "report":        "Generate report",
    "verdict":       "LLM verdict",
}

# Statuses we use for each node. Mirrors lr_runner conventions so the
# UI rendering pattern is consistent.
NODE_STATUSES = ("pending", "running", "ok", "error", "skipped", "cancelled")


# Apply-mode controls what the enhance node does with the candidates
# Stage 3 produces:
#
#   * ``propose`` (default)     — surface candidates in the UI, leave
#                                  Action.c untouched. The user reviews
#                                  + applies at /tools/loadrunner, then
#                                  re-runs the agent with
#                                  script_source='last_correlated'.
#
#   * ``auto_apply_safe``       — only auto-pick candidates that have
#                                  deterministic save_args we trust
#                                  (kind in {json, header}). Risky text/
#                                  regex candidates are still left for
#                                  manual review. Recommended once the
#                                  user has done one propose-mode run
#                                  and verified the candidate list.
#
#   * ``auto_apply``            — pick EVERY candidate Stage 3 emits.
#                                  Most aggressive — closes the loop in
#                                  one click but may overcorrelate.
#
# When apply_mode != 'propose' and at least one candidate qualifies,
# the enhance node also runs Stage 4 (save_allowed_vars) + Stage 5
# (apply) + a re-import via stage0_prepare(source='last_correlated')
# so the rest of the pipeline (scenario / validate / execute) sees
# the CORRECTED Action_correlated.c, not the original recording.
APPLY_MODES = ("propose", "auto_apply_safe", "auto_apply")


SCHEMA_VERSION = 1


def ensure_lr_agent_dirs() -> None:
    """Create workspace + traces dirs if missing."""
    for d in (LR_AGENT_WORKSPACE, LR_AGENT_TRACES):
        os.makedirs(d, exist_ok=True)


def default_state() -> dict:
    """Initial empty state. ``run_id == None`` means "no run yet" which
    the UI uses to render the empty-start view (just the Run button)."""
    return {
        "schema":       SCHEMA_VERSION,
        "run_id":       None,
        "status":       "idle",      # idle | running | finished | failed | cancelled
        "started_at":   None,
        "ended_at":     None,
        "current_node": None,
        "nodes": {nid: {
            "status":   "pending",
            "message":  "",
            "started_at": None,
            "ended_at":   None,
            "attempts":   0,
            "details":  {},
        } for nid in NODE_IDS},
        "verdict": {
            "text":         "",       # LLM-written paragraph
            "score":        None,     # 0-100 the LLM picks (subjective)
            "verdict":      None,     # "pass" | "warn" | "fail"
            "model":        None,
            "elapsed_ms":   0,
            "tokens_per_sec": 0,
        },
        # Inputs the user / agent committed to for this run. Persisted
        # so a page refresh mid-run can re-render the same panel.
        "inputs": {
            "script_source":  "last_correlated",   # | "upload" (Phase B)
            # See APPLY_MODES above. Default: 'propose' — explicit user
            # choice; auto-apply requires an opt-in dropdown in the UI.
            "apply_mode":     "propose",
            "scenario": {
                "scenario_name":   "AgentScenario",
                "load_generator":  "localhost",
                "vusers":          10,
                "ramp_up_sec":     60,
                "duration_sec":    300,
                "ramp_down_sec":   30,
                "pacing_sec":      1,
                "think_time_mode": "as_recorded",
            },
            "auto_retry_validate": True,
            "ollama_model":        None,            # None = use ai_assistant default
        },
        # Trace = append-only event log for the run. Bounded so a long
        # run doesn't bloat state.json indefinitely.
        "trace": [],
    }


def load_state() -> dict:
    """Read the persisted state, merging with default_state() so any
    missing keys (older schema) come back filled in."""
    if not os.path.isfile(LR_AGENT_STATE_FILE):
        return default_state()
    try:
        with open(LR_AGENT_STATE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except Exception:
        return default_state()
    base = default_state()
    # Shallow merge — same forgiving pattern as tools/lr_runner.
    for key, default_val in base.items():
        if key not in stored:
            stored[key] = default_val
        elif isinstance(default_val, dict) and isinstance(stored[key], dict):
            merged = dict(default_val)
            merged.update(stored[key])
            stored[key] = merged
    return stored


def save_state(state: dict) -> None:
    """Atomic write — tempfile then replace, so a crash mid-write can
    never leave the agent without a readable state file.

    On Windows ``os.replace`` occasionally raises ``PermissionError:
    [WinError 5] Access is denied`` when the antivirus / file indexer /
    a concurrent reader (e.g. the UI polling ``/agent/state``) is
    holding the destination file open at the *exact* microsecond of
    the rename. Without a retry, that single hiccup propagates up out
    of the runner thread and ends the entire pipeline. We retry a
    handful of times with a short backoff — total worst-case stall is
    well under a second, which is invisible to the UI and far cheaper
    than aborting a multi-minute load test.
    """
    ensure_lr_agent_dirs()
    tmp = LR_AGENT_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    last_err: Exception | None = None
    for attempt in range(8):
        try:
            os.replace(tmp, LR_AGENT_STATE_FILE)
            return
        except PermissionError as exc:
            last_err = exc
            # ~10ms, 20ms, 40ms, 80ms, 160ms, 320ms, 640ms, 1280ms
            time.sleep(0.01 * (2 ** attempt))
    # Final attempt — if this also fails we let the exception escape so
    # the caller can decide. (Callers in execute/poll loops already wrap
    # this in try/except and swallow per ``_persist_agent``.)
    if last_err is not None:
        raise last_err
    os.replace(tmp, LR_AGENT_STATE_FILE)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Trace helper ───────────────────────────────────────────────────────────
# Every interesting event the agent does (entered node, finished node,
# LLM call, retry, cancel) goes through here. Keeps the trace bounded
# so state.json stays small even on long runs.

MAX_TRACE_EVENTS = 500


def append_trace(state: dict, event: str, message: str = "",
                 node: str | None = None, details: dict | None = None) -> None:
    """Mutate ``state`` to add a trace event. Caller still has to
    ``save_state(state)`` afterwards."""
    trace = state.setdefault("trace", [])
    trace.append({
        "ts":      now_iso(),
        "event":   event,
        "message": message,
        "node":    node,
        "details": details or {},
    })
    # Bound the trace — keep the last MAX_TRACE_EVENTS only.
    if len(trace) > MAX_TRACE_EVENTS:
        state["trace"] = trace[-MAX_TRACE_EVENTS:]


def mark_node(state: dict, node_id: str, status: str,
              message: str = "", **extra) -> None:
    """Update one node's status + message + extras. Adds a trace event
    automatically so callers don't have to remember both steps."""
    if node_id not in state["nodes"]:
        raise ValueError(f"Unknown node_id: {node_id!r}")
    node = state["nodes"][node_id]
    node["status"]  = status
    node["message"] = message
    if status == "running" and not node.get("started_at"):
        node["started_at"] = now_iso()
        node["attempts"] = node.get("attempts", 0) + 1
    # ``blocked`` is "the node has stopped but needs user action" —
    # treated like a terminal-for-this-run status so the UI shows
    # ended_at; the user can resolve and re-run.
    if status in ("ok", "error", "skipped", "cancelled", "blocked"):
        node["ended_at"] = now_iso()
    for k, v in extra.items():
        node["details"][k] = v
    append_trace(state, f"node.{status}", message, node=node_id)
