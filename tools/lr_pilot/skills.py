"""Skills the LR Pilot LLM is allowed to call.

Each skill is a thin wrapper around an existing tool function. The
wrapper is responsible for THREE things:

1. Defining a small JSON schema (:class:`~providers.base.ToolSpec`)
   so the model knows the skill's name, purpose, and arguments.
2. Producing a **summarised** result — typically under 2 KB. The
   underlying state files can be 100+ KB; we never feed those raw
   into the prompt because (a) it wastes context, and (b) the model
   gets distracted by fields that are irrelevant to the question.
3. Catching every exception and returning ``{"ok": False, "error":
   "..."}`` so a bad skill cannot crash the planner loop.

Phase 1 policy
--------------
* All skills are READ-ONLY by default. The two exceptions
  (:func:`kill_pid`, :func:`kill_all_lr_processes`) are flagged
  ``mutating=True``; the planner gates them behind an explicit
  user confirmation when ``settings.require_confirm_for_writes``
  is True (the default).
* Skills NEVER write to other tools' state files. They only read
  via the published ``load_state()`` helpers in each tool's
  ``shared.py``.

Phase 2+ adds: ``run_validate``, ``run_execute``, ``apply_action_c_patch``
(all mutating, behind confirmation gates).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import actions
from .providers import ToolSpec
from .validation import (
    ArgError,
    check_smoke_first,
    coerce_enum,
    coerce_int,
    coerce_scenario,
    coerce_sla,
    EXECUTION_MODES,
)


# ── Defensive imports ─────────────────────────────────────────────────────
# Each tool we read from is imported defensively. If a tool package is
# unavailable (broken install, missing binary, etc.) the matching skill
# returns a clean error instead of crashing the planner.
def _safe_import(modpath: str):
    try:
        mod = __import__(modpath, fromlist=["*"])
        return mod
    except Exception:
        return None


_lrr_shared    = _safe_import("tools.lr_runner.shared")
_agent_shared  = _safe_import("tools.lr_agent.shared")
_rec_shared    = _safe_import("tools.lr_recorder.shared")
_lr_proc       = _safe_import("tools.lr_runner.lr_proc")
# Phase 3b: Locust shared module. Imported defensively so a broken
# Locust install can never bring the LR Pilot down — the LC skills
# return a clean error when this is None.
_locust_shared = _safe_import("tools.locust.shared")


# ── Smoke-first probe (LR side) ──────────────────────────────────────────
# Pilot refuses high-vuser runs on a never-validated script. The probe
# is intentionally tiny + side-effect-free so it can run inside the
# Pilot boundary without touching the Runner's lock or busy state.
# An identical-shaped probe (different import) will land for Locust
# in Phase 3b — both feed into ``validation.check_smoke_first``.
def _lr_has_clean_validation() -> bool:
    """Return True if the LR Runner workspace has a successful
    validate stage on record. Set by stage 2 only after mdrv.exe
    exits with code 0 on a 1-vuser replay. If the runner module
    isn't loaded we conservatively return False, forcing the user
    through a smoke run before scaling up.
    """
    if _lrr_shared is None:
        return False
    try:
        st = _lrr_shared.load_state() or {}
    except Exception:
        return False
    stages = st.get("stages") or {}
    val = stages.get("validate") or {}
    return val.get("status") == "ok"


def _locust_has_clean_validation() -> bool:
    """Locust counterpart of :func:`_lr_has_clean_validation`.

    Returns True when the Locust workspace state shows the script
    has been generated (step 4) AND validated (step 5) successfully
    AT LEAST ONCE. We can't run a single-vuser replay the way LR
    does, so step5 is the closest equivalent — it parses the
    generated script and verifies every correlation variable is
    initialised before use, which catches the most common HAR-
    conversion bugs.
    """
    if _locust_shared is None:
        return False
    try:
        import json as _json
        if not os.path.exists(_locust_shared.STATE_FILE):
            return False
        with open(_locust_shared.STATE_FILE, encoding="utf-8") as fh:
            st = _json.load(fh)
    except Exception:
        return False
    if not isinstance(st, dict):
        return False
    return bool(st.get("locust_generated")) and bool(st.get("locust_validated"))


# ── Skill registry shape ──────────────────────────────────────────────────
@dataclass
class Skill:
    """One callable tool exposed to the LLM.

    ``mutating`` flips on confirmation gating in the planner. ``run``
    receives the LLM-supplied arguments dict and returns the result
    payload (a small dict the planner re-serialises into the next
    turn's ``tool`` message).
    """
    spec:     ToolSpec
    run:      Callable[[dict[str, Any]], dict[str, Any]]
    mutating: bool = False
    category: str = "read"      # "read" | "write" | "memory"


# ── Helpers ───────────────────────────────────────────────────────────────
def _err(msg: str) -> dict[str, Any]:
    return {"ok": False, "error": msg}


def _ok(payload: dict[str, Any]) -> dict[str, Any]:
    out = {"ok": True}
    out.update(payload)
    return out


def _truncate(s: Any, n: int = 600) -> str:
    """Cap a long string so we never dump megabytes into the prompt."""
    if s is None:
        return ""
    s2 = s if isinstance(s, str) else str(s)
    return s2 if len(s2) <= n else s2[: n - 1] + "…"


# ── Skill: get_runner_state ──────────────────────────────────────────────
def _summarise_runner_state(st: dict) -> dict[str, Any]:
    """Reduce a (potentially large) lr_runner state.json to a digest.

    We pick the fields a performance engineer actually asks about:
    pipeline stage statuses, last execution outcome, headline metrics.
    Everything else stays on disk for users who want raw detail.
    """
    stages = st.get("stages") or {}
    ex     = st.get("execution") or {}
    rep    = st.get("report") or {}
    metrics = (rep.get("metrics") or {})
    sla    = (rep.get("sla") or {})
    return {
        "stages": {
            k: {
                "status":  (v or {}).get("status"),
                "ts":      (v or {}).get("ts"),
                "message": _truncate((v or {}).get("message"), 240),
            } for k, v in stages.items()
        },
        "execution": {
            "status":     ex.get("status"),
            "started_at": ex.get("started_at"),
            "ended_at":   ex.get("ended_at"),
            "exit_code":  ex.get("exit_code"),
            "mode":       ex.get("mode"),
            "run_id":     ex.get("run_id"),
        },
        "report": {
            "html_path":    rep.get("html_path"),
            "generated_at": rep.get("generated_at"),
            "metrics_summary": {
                "transactions":        metrics.get("transactions"),
                "passed":              metrics.get("passed"),
                "failed":              metrics.get("failed"),
                "p50_ms":              metrics.get("p50_ms"),
                "p95_ms":              metrics.get("p95_ms"),
                "p99_ms":              metrics.get("p99_ms"),
                "duration_sec":        metrics.get("duration_sec"),
                "vusers_max":          metrics.get("vusers_max"),
            },
            "sla": {
                "configured": bool(sla.get("configured")),
                "verdict":    sla.get("verdict"),
                "breaches":   (sla.get("breaches") or [])[:5],
            },
        },
        "inputs": {
            "scenario_name":   (st.get("inputs") or {}).get("scenario_name"),
            "vusers":          (st.get("inputs") or {}).get("vusers"),
            "duration_sec":    (st.get("inputs") or {}).get("duration_sec"),
            "execution_mode":  (st.get("inputs") or {}).get("execution_mode"),
            "log_level":       (st.get("inputs") or {}).get("log_level"),
        },
    }


def _skill_get_runner_state(_args: dict) -> dict:
    if _lrr_shared is None:
        return _err("LR Runner package is unavailable on this server.")
    try:
        st = _lrr_shared.load_state() or {}
    except Exception as exc:
        return _err(f"Could not read LR Runner state: {exc}")
    return _ok({"summary": _summarise_runner_state(st)})


# ── Skill: get_agent_state ───────────────────────────────────────────────
def _summarise_agent_state(st: dict) -> dict[str, Any]:
    nodes = st.get("nodes") or {}
    return {
        "current_node": st.get("current_node"),
        "status":       st.get("status"),
        "started_at":   st.get("started_at"),
        "ended_at":     st.get("ended_at"),
        "verdict":      _summarise_verdict(st.get("verdict") or {}),
        "nodes": {
            k: {
                "status":  (v or {}).get("status"),
                "message": _truncate((v or {}).get("message"), 240),
                "ts":      (v or {}).get("ts"),
            } for k, v in nodes.items()
        },
    }


def _summarise_verdict(v: dict) -> dict:
    if not isinstance(v, dict) or not v:
        return {}
    return {
        "verdict":   v.get("verdict"),
        "score":     v.get("score"),
        "headline":  _truncate(v.get("headline"), 240),
        "findings":  [_truncate(x, 220) for x in (v.get("findings") or [])[:5]],
        "next_test": _truncate(v.get("next_test"), 240),
        "status":    v.get("status"),
    }


def _skill_get_agent_state(_args: dict) -> dict:
    if _agent_shared is None:
        return _err("LR Agent package is unavailable on this server.")
    try:
        st = _agent_shared.load_state() or {}
    except Exception as exc:
        return _err(f"Could not read LR Agent state: {exc}")
    return _ok({"summary": _summarise_agent_state(st)})


def _skill_get_last_verdict(_args: dict) -> dict:
    if _agent_shared is None:
        return _err("LR Agent package is unavailable on this server.")
    try:
        st = _agent_shared.load_state() or {}
    except Exception as exc:
        return _err(f"Could not read LR Agent state: {exc}")
    return _ok({"verdict": _summarise_verdict(st.get("verdict") or {})})


def _skill_get_agent_trace(args: dict) -> dict:
    """Return the last N trace entries from the agent state."""
    n = int(args.get("limit") or 25)
    n = max(1, min(n, 200))
    if _agent_shared is None:
        return _err("LR Agent package is unavailable.")
    try:
        st = _agent_shared.load_state() or {}
    except Exception as exc:
        return _err(f"Could not read LR Agent state: {exc}")
    trace = st.get("trace") or []
    if not isinstance(trace, list):
        trace = []
    tail = trace[-n:]
    return _ok({
        "count_total":    len(trace),
        "count_returned": len(tail),
        "events":         [
            {
                "ts":      e.get("ts"),
                "node":    e.get("node"),
                "kind":    e.get("kind"),
                "message": _truncate(e.get("message"), 280),
            }
            for e in tail if isinstance(e, dict)
        ],
    })


# ── Skill: list_processes ────────────────────────────────────────────────
def _tracked_pids() -> set[int]:
    """Return the union of PIDs the LR Runner / LR Agent know about."""
    pids: set[int] = set()
    for mod in (_lrr_shared, _agent_shared):
        if mod is None:
            continue
        try:
            st = mod.load_state() or {}
        except Exception:
            continue
        for key in ("execution", "validate", "execute"):
            blk = st.get(key)
            if isinstance(blk, dict):
                pid = blk.get("pid") or blk.get("mdrv_pid") or blk.get("wlrun_pid")
                if isinstance(pid, int) and pid > 0:
                    pids.add(pid)
    return pids


def _skill_list_processes(_args: dict) -> dict:
    if _lr_proc is None or not hasattr(_lr_proc, "list_lr_processes"):
        return _err("Process listing helper is unavailable.")
    try:
        snap = _lr_proc.list_lr_processes(tracked_pids=_tracked_pids())
    except Exception as exc:
        return _err(f"Could not list processes: {exc}")
    if not isinstance(snap, dict):
        return _err("Process listing returned an unexpected payload.")
    procs = snap.get("processes") or []
    return _ok({
        "supported": bool(snap.get("supported")),
        "count":     len(procs),
        "processes": [
            {
                "pid":      p.get("pid"),
                "image":    p.get("image"),
                "tracked":  bool(p.get("tracked")),
                "memory_kb": p.get("memory_kb"),
                "session":  p.get("session"),
            } for p in procs[:30]
        ],
    })


# ── Skill: kill_pid (mutating) ───────────────────────────────────────────
def _skill_kill_pid(args: dict) -> dict:
    pid_raw = args.get("pid")
    try:
        pid = int(pid_raw)
    except Exception:
        return _err(f"'pid' must be an integer (got {pid_raw!r}).")
    if pid <= 0:
        return _err(f"Invalid PID {pid}.")
    if _lr_proc is None:
        return _err("Process kill helper is unavailable.")

    # Confirm the PID belongs to a known LR image before killing — we do
    # NOT trust the LLM to ask for a kill on an arbitrary PID.
    try:
        snap = _lr_proc.list_lr_processes(tracked_pids=_tracked_pids())
    except Exception as exc:
        return _err(f"Could not snapshot LR processes: {exc}")
    procs = (snap or {}).get("processes") or []
    match = next((p for p in procs if int(p.get("pid") or 0) == pid), None)
    if not match:
        return _err(f"PID {pid} is not a recognised LoadRunner process — refusing to kill.")
    try:
        result = _lr_proc.kill_pid(pid)  # type: ignore[attr-defined]
    except AttributeError:
        # Older lr_proc without kill_pid — fall back to taskkill.
        import subprocess
        rc = subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, text=True,
        )
        result = {"ok": rc.returncode == 0, "rc": rc.returncode,
                  "stdout": rc.stdout.strip(), "stderr": rc.stderr.strip()}
    except Exception as exc:
        return _err(f"Kill failed: {exc}")
    return _ok({
        "killed_pid": pid,
        "image":      match.get("image"),
        "result":     result,
    })


def _skill_kill_all_lr(_args: dict) -> dict:
    if _lr_proc is None or not hasattr(_lr_proc, "kill_all_by_image_name"):
        return _err("Sweep-kill helper is unavailable.")
    try:
        result = _lr_proc.kill_all_by_image_name()
    except Exception as exc:
        return _err(f"Sweep kill failed: {exc}")
    return _ok({"result": result})


# ── Skill: read_drv_log_tail ─────────────────────────────────────────────
def _find_drv_log() -> Path | None:
    """Best-effort locate a recent ``drv.log`` produced by mdrv/Wlrun.

    The exact path varies by run mode and version — we walk the LR
    Runner workspace looking for the freshest drv.log. Returns None
    if nothing is found within the workspace tree.
    """
    if _lrr_shared is None:
        return None
    workspace = getattr(_lrr_shared, "LR_RUNNER_WORKSPACE", None)
    if not workspace:
        return None
    root = Path(workspace)
    if not root.exists():
        return None
    candidates: list[tuple[float, Path]] = []
    try:
        for p in root.rglob("drv.log"):
            try:
                candidates.append((p.stat().st_mtime, p))
            except OSError:
                continue
    except Exception:
        return None
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


def _skill_read_drv_log_tail(args: dict) -> dict:
    n = int(args.get("lines") or 80)
    n = max(10, min(n, 500))
    log_path = _find_drv_log()
    if log_path is None:
        return _err("No recent drv.log found in the LR Runner workspace.")
    try:
        with open(log_path, "rb") as fh:
            try:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                read = min(size, 200_000)        # last ~200 KB max
                fh.seek(size - read, os.SEEK_SET)
                blob = fh.read().decode("utf-8", errors="replace")
            except OSError:
                blob = fh.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return _err(f"Could not read {log_path}: {exc}")
    lines = blob.splitlines()[-n:]
    return _ok({
        "path":          str(log_path),
        "lines_returned": len(lines),
        "tail":           "\n".join(_truncate(l, 400) for l in lines),
    })


# ── Skill: summarise_last_run (synthesises across runner+agent) ──────────
def _skill_summarise_last_run(_args: dict) -> dict:
    parts: dict[str, Any] = {}
    if _lrr_shared is not None:
        try:
            parts["runner"] = _summarise_runner_state(_lrr_shared.load_state() or {})
        except Exception as exc:
            parts["runner_error"] = str(exc)
    if _agent_shared is not None:
        try:
            parts["agent"] = _summarise_agent_state(_agent_shared.load_state() or {})
        except Exception as exc:
            parts["agent_error"] = str(exc)
    if not parts:
        return _err("Neither LR Runner nor LR Agent is available on this server.")
    return _ok({"summary": parts})


# ── Skill: get_recorder_state ────────────────────────────────────────────
def _skill_get_recorder_state(_args: dict) -> dict:
    if _rec_shared is None:
        return _err("LR Recorder package is unavailable.")
    try:
        st = _rec_shared.load_state() or {}
    except Exception as exc:
        return _err(f"Could not read recorder state: {exc}")
    return _ok({
        "summary": {
            "status":      st.get("status"),
            "started_at":  st.get("started_at"),
            "ended_at":    st.get("ended_at"),
            "har_path":    st.get("har_path"),
            "library":     (st.get("library") or {}).get("name"),
            "step_count":  len(st.get("steps") or []),
        }
    })


# ── Memory skills (sessions are imported lazily to avoid circulars) ─────
def _skill_list_sessions(args: dict) -> dict:
    from . import memory
    n = int(args.get("limit") or 10)
    n = max(1, min(n, 50))
    return _ok({"sessions": memory.list_sessions(limit=n)})


def _skill_recall_session(args: dict) -> dict:
    from . import memory
    sid = (args.get("session_id") or "").strip()
    if not sid:
        return _err("'session_id' is required.")
    sess = memory.load_session(sid)
    if sess is None:
        return _err(f"Session {sid!r} not found.")
    return _ok({"session": memory.summarise_session(sess)})


# ── Phase 2: write skills (all gated by confirmation) ────────────────────
# These wrap the existing ``handle_post`` entry points of each tool so
# every server-side validation, prerequisite check, and state.json
# update runs unchanged. No HTTP — see ``actions.py`` for why.

def _read_recorder_state() -> dict[str, Any]:
    """Drive the recorder's public ``handle_get('/rec/state')`` in-process.

    Returns the JSON payload the HTTP layer would have returned, or a
    clean error envelope if the recorder isn't loaded / crashes.
    """
    mod = actions.recorder_handlers()
    if mod is None or not hasattr(mod, "handle_get"):
        return {"ok": False, "error": "recorder module not available"}
    captured: dict[str, Any] = {}
    def _capture(payload, status: int = 200):
        captured["payload"] = payload
    try:
        mod.handle_get("/rec/state", _capture)
    except Exception as exc:                                       # pragma: no cover
        return {"ok": False, "error": f"recorder probe crashed: {exc}"}
    return captured.get("payload") or {"ok": False, "error": "no payload"}


# ── Recording status: polling helpers ────────────────────────────────────
# The recorder's terminal statuses (set by ``playwright_runner``):
#   "finished"  — Playwright steps + HAR conversion both succeeded
#   "failed"    — Playwright crash, HAR conversion error, or bundle build error
#   "cancelled" — user clicked Cancel mid-recording
# Anything else (``recording``, ``converting``, etc.) means the run is
# still in flight.
_RECORDING_TERMINAL = {"finished", "failed", "cancelled"}


def _skill_wait_for_recording(args: dict) -> dict:
    """Block until the recorder reaches a terminal state, or timeout."""
    import time as _time
    timeout_sec   = max(5, min(int(args.get("timeout_sec") or 120), 600))
    poll_interval = float(args.get("poll_interval_sec") or 1.5)
    poll_interval = max(0.5, min(poll_interval, 5.0))

    started_at = _time.monotonic()
    deadline   = started_at + timeout_sec
    last_state: dict[str, Any] = {}
    polls = 0
    while _time.monotonic() < deadline:
        polls += 1
        # /rec/state is a GET-only endpoint — drive it via the
        # recorder's public ``handle_get`` in-process so we never hit
        # the network or interleave with the chat HTTP server.
        snapshot = _read_recorder_state()
        last_state = snapshot
        st = (snapshot or {}).get("state") or {}
        status = (st.get("status") or "").lower()
        running = bool((snapshot or {}).get("running"))
        if status in _RECORDING_TERMINAL or (not running and status):
            return {
                "ok":             True,
                "done":           True,
                "status":         status or "unknown",
                "run_id":         st.get("run_id"),
                "requests_captured": st.get("requests_captured")
                                     or st.get("request_count")
                                     or len((st.get("requests") or [])),
                "har_size":       st.get("har_size"),
                "har_available":  bool(st.get("har_available")),
                "polls":          polls,
                "elapsed_sec":    int(_time.monotonic() - started_at),
                "summary": _summarise_recording_state(st),
            }
        _time.sleep(poll_interval)

    # Hit the timeout without reaching a terminal state.
    st = (last_state or {}).get("state") or {}
    return {
        "ok":              True,
        "done":            False,
        "timed_out":       True,
        "status":          (st.get("status") or "running"),
        "run_id":          st.get("run_id"),
        "polls":           polls,
        "elapsed_sec":     timeout_sec,
        "summary": (
            f"Recording is still {st.get('status') or 'in progress'} "
            f"after {timeout_sec}s. Tell the user to retry "
            f"wait_for_recording (or check the LR Recorder tool's UI)."
        ),
    }


def _summarise_recording_state(st: dict) -> str:
    """Build a one-paragraph summary the LLM can quote verbatim."""
    status = (st.get("status") or "?").lower()
    run_id = st.get("run_id") or "?"
    if status == "finished":
        reqs = st.get("requests_captured") or st.get("request_count") \
               or len((st.get("requests") or []))
        har_kb = (st.get("har_size") or 0) // 1024
        artifacts = st.get("artifacts") or {}
        zip_path = (artifacts.get("zip_path")
                    or st.get("zip_path") or "")
        bits = [f"Recording {run_id} finished successfully"]
        if reqs:    bits.append(f"{reqs} HTTP requests captured")
        if har_kb:  bits.append(f"HAR {har_kb} KB")
        if zip_path: bits.append(f"bundle: {zip_path}")
        return " · ".join(bits) + "."
    if status == "failed":
        err = st.get("error") or st.get("last_error") or "see recorder log"
        return f"Recording {run_id} FAILED: {err}"
    if status == "cancelled":
        return f"Recording {run_id} was cancelled by the user."
    return f"Recording {run_id} status={status}."


# ── Recording ────────────────────────────────────────────────────────────
def _skill_start_recording(args: dict) -> dict:
    steps = actions.normalise_recording_steps(args)
    base_url = (args.get("base_url") or "").strip()
    if not steps and not base_url:
        return _err(
            "Need either 'base_url' (for a one-page recording) "
            "or 'steps' / 'goto_url' / 'extra_dsl' (for a multi-step "
            "flow). Example: {'goto_url': 'https://example.com', "
            "'extra_dsl': 'click Login\\nfill username with foo'}."
        )
    body: dict[str, Any] = {}
    if base_url:
        body["base_url"] = base_url
    if steps:
        body["steps"] = steps
    # Pass through optional knobs the model can set if asked. Defaults
    # match the recorder UI so a "just record this URL" call behaves
    # identically to clicking Start in the recorder page.
    for key in (
        "headless", "viewport_w", "viewport_h",
        "wait_after_ms", "inter_step_wait_ms",
        "ignore_static", "auto_dismiss_consent",
        "record_trace", "record_video",
        "wrap_transactions", "script_name",
    ):
        if key in args and args[key] is not None:
            body[key] = args[key]
    return actions.call_now(actions.recorder_handlers(), "/rec/start", body)


def _skill_cancel_recording(_args: dict) -> dict:
    return actions.call_now(actions.recorder_handlers(), "/rec/cancel", {})


def _skill_send_recording_to_agent(_args: dict) -> dict:
    return actions.call_now(actions.recorder_handlers(),
                            "/rec/send_to_agent", {})


def _skill_save_recording_library(args: dict) -> dict:
    name = (args.get("name") or "").strip()
    if not name:
        return _err("'name' is required to save the current recording to the library.")
    body: dict[str, Any] = {"name": name}
    if args.get("description"):
        body["description"] = args["description"]
    return actions.call_now(actions.recorder_handlers(),
                            "/rec/library/save", body)


def _skill_reset_recording(_args: dict) -> dict:
    return actions.call_now(actions.recorder_handlers(), "/rec/reset", {})


# ── Recording library: list + load (read + write) ────────────────────────
def _skill_list_recording_library(_args: dict) -> dict:
    """Return the saved-recording library entries.

    GET /rec/library/list. Read-only — used to answer "which saved
    recordings do I have?" so the LLM can pick the right one to load
    before sending to the agent.
    """
    mod = actions.recorder_handlers()
    if mod is None or not hasattr(mod, "handle_get"):
        return {"ok": False, "error": "recorder module not available"}
    captured: dict[str, Any] = {}
    def _capture(payload, status: int = 200):
        captured["payload"] = payload
    try:
        mod.handle_get("/rec/library/list", _capture)
    except Exception as exc:                                       # pragma: no cover
        return {"ok": False, "error": f"library list crashed: {exc}"}
    payload = captured.get("payload") or {"ok": False, "error": "no payload"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "non-JSON payload from recorder"}
    # Trim each entry so the LLM sees a focused summary.
    entries = []
    for e in (payload.get("entries") or []):
        if not isinstance(e, dict):
            continue
        entries.append({
            "name":              e.get("name"),
            "description":       e.get("description"),
            "saved_at":          e.get("saved_at") or e.get("ts"),
            "request_count":     e.get("request_count")
                                  or e.get("requests_captured"),
            "size_bytes":        e.get("size") or e.get("size_bytes"),
        })
    return {"ok": True, "count": len(entries), "entries": entries}


def _skill_load_recording_library(args: dict) -> dict:
    """Load a saved-library recording into the active workspace.

    Required arg: ``name``. After this, ``send_recording_to_agent``
    will hand off the LOADED recording (not the most recent one).
    """
    name = (args.get("name") or "").strip()
    if not name:
        return _err("'name' is required to load a recording from the library.")
    return actions.call_now(actions.recorder_handlers(),
                            "/rec/library/load", {"name": name})


# ── LR Runner stages ────────────────────────────────────────────────────
def _skill_build_scenario(args: dict) -> dict:
    """Stage 1 of LR Runner — generate the scenario from the imported
    script. Validates load shape + SLA at the Pilot boundary so we
    never forward a malformed body into the runner.

    Also enforces the smoke-first rule: scenarios with vusers>1 are
    refused unless the script has at least one clean validate on
    record. The LLM gets a clear refusal it can recover from by
    proposing build_scenario(vusers=1) → run_validate → build_scenario
    at the user's real load shape.
    """
    try:
        body = coerce_scenario(args or {})
        sla = coerce_sla(args.get("sla")) if args else {}
    except ArgError as exc:
        return _err(str(exc))
    msg = check_smoke_first(
        vusers=body.get("vusers"),
        has_clean_validation=_lr_has_clean_validation(),
        backend_label="LR",
        validate_skill_name="run_validate",
        smoke_pipeline_hint="build_scenario then run_validate",
    )
    if msg:
        return _err(msg)
    if sla:
        body["sla"] = sla
    return actions.call_now(actions.runner_handlers(),
                            "/lrr/build_scenario", body)


def _skill_run_validate(_args: dict) -> dict:
    # Validate can take 5+ minutes — fire-and-forget so the chat keeps moving.
    return actions.call_in_background(
        actions.runner_handlers(), "/lrr/validate", {},
        label="lrr-validate",
    )


def _skill_run_execute(args: dict) -> dict:
    """Stage 3 of LR Runner — actually run the test. Validates the
    execution mode at the Pilot boundary so a typo like ``"HEADLESS"``
    or ``"head-less"`` doesn't reach mdrv/wlrun and surface as an
    opaque LoadRunner error.
    """
    body: dict[str, Any] = {}
    try:
        mode = coerce_enum(args.get("execution_mode"),
                           field="execution_mode",
                           choices=EXECUTION_MODES)
    except ArgError as exc:
        return _err(str(exc))
    if mode:
        body["execution_mode"] = mode
    # The runner's /lrr/execute handler is already async (spawns Wlrun /
    # mdrv in a child process). Calling it synchronously is fine — it
    # returns within ~1s with "started".
    return actions.call_now(actions.runner_handlers(),
                            "/lrr/execute", body)


def _skill_cancel_execute(_args: dict) -> dict:
    return actions.call_now(actions.runner_handlers(),
                            "/lrr/execute_cancel", {})


def _skill_run_report(_args: dict) -> dict:
    # Report (analysisui.exe in wlrun mode) can take minutes. Fire-and-forget.
    return actions.call_in_background(
        actions.runner_handlers(), "/lrr/report", {},
        label="lrr-report",
    )


def _skill_reset_runner(_args: dict) -> dict:
    return actions.call_now(actions.runner_handlers(), "/lrr/reset", {})


# ── LR Agent (full end-to-end pipeline) ─────────────────────────────────
# Node ids accepted by the agent for stop_after / start_from — pinned
# here so we can reject typos at the Pilot boundary instead of letting
# the agent silently stop at the wrong node.
_AGENT_NODE_IDS = (
    "import_script", "enhance", "scenario",
    "validate", "execute", "report", "verdict",
)


def _skill_run_full_pipeline(args: dict) -> dict:
    """Kick off the LR Agent's whole 7-node graph in one call.

    Validated args:
      * ``script_source``    — recorded | uploaded | upload | last_correlated
      * ``execution_mode``   — headless | wlrun
      * ``apply_mode``       — propose | auto_apply_safe | auto_apply
      * ``vusers``           — int 1..1000
      * ``ramp_up_sec``, ``duration_sec``, ``ramp_down_sec``,
        ``pacing_sec``, ``iterations`` — int, range-checked
      * ``think_time_mode``  — ignore | as_recorded | modify
      * ``scenario_name``, ``load_generator`` — non-empty strings
      * ``sla``              — dict {error_rate_pct, p95_ms, p99_ms,
                                      avg_response_ms, throughput_rps}
      * ``stop_after`` / ``start_from`` — one of the 7 node ids
      * ``auto_retry_validate`` — bool

    Backed by ``call_in_background`` so a stalled agent never freezes
    the chat loop. The user polls progress via get_agent_state.
    """
    args = args or {}

    # Coerce + range-check the scenario block. Errors come back as
    # plain English so the LLM can recover next turn.
    try:
        scen = coerce_scenario(args)
        sla  = coerce_sla(args.get("sla"))
        stop_after  = coerce_enum(args.get("stop_after"),
                                  field="stop_after",
                                  choices=_AGENT_NODE_IDS)
        start_from  = coerce_enum(args.get("start_from"),
                                  field="start_from",
                                  choices=_AGENT_NODE_IDS)
    except ArgError as exc:
        return _err(str(exc))

    # Cross-check: if the user gave both, start_from must come BEFORE
    # stop_after in the canonical pipeline order. Catching this here
    # avoids a confusing "ran zero nodes" outcome.
    if start_from and stop_after:
        if _AGENT_NODE_IDS.index(start_from) > _AGENT_NODE_IDS.index(stop_after):
            return _err(
                f"start_from={start_from!r} comes after "
                f"stop_after={stop_after!r}; the pipeline would run "
                f"no nodes. Pick a start_from that's earlier in the "
                f"order: {list(_AGENT_NODE_IDS)}."
            )

    # Smoke-first guardrail (T1.B2). The agent's own pipeline runs
    # validate as node 4 of 7, but a user that says "100 vusers for
    # 30 min" still risks burning cycles on a script that's never
    # been smoked at vuser=1. We refuse high-vuser runs unless EITHER:
    #   * the LR Runner has a clean validate on record, OR
    #   * the user EXPLICITLY asked the pipeline to start at-or-before
    #     the validate node (start_from in {import_script, enhance,
    #     scenario, validate}). An omitted start_from does NOT count
    #     — the default still implies "agent picks", which can skip
    #     validate via cached state.
    explicit_validates = start_from in ("import_script", "enhance",
                                        "scenario", "validate")
    msg = check_smoke_first(
        vusers=scen.get("vusers"),
        has_clean_validation=_lr_has_clean_validation() or explicit_validates,
        backend_label="LR",
        validate_skill_name="run_validate",
        smoke_pipeline_hint="run_full_pipeline",
    )
    if msg:
        return _err(msg)

    # Re-assemble the body the agent expects: scenario fields are
    # nested under "scenario", everything else lives flat.
    body: dict[str, Any] = {}
    flat_scen_keys = (
        "vusers", "ramp_up_sec", "duration_sec", "ramp_down_sec",
        "pacing_sec", "iterations", "think_time_mode",
        "scenario_name", "load_generator",
    )
    nested_scen: dict[str, Any] = {
        k: v for k, v in scen.items() if k in flat_scen_keys
    }
    if nested_scen:
        body["scenario"] = nested_scen

    # Top-level (non-scenario) validated fields.
    for k in ("execution_mode", "apply_mode", "script_source"):
        if k in scen:
            body[k] = scen[k]
    if start_from:
        body["start_from"] = start_from
    if stop_after:
        body["stop_after"] = stop_after
    if sla:
        body["sla"] = sla

    # Switched from call_now to call_in_background (T1.A2). The agent's
    # /agent/start handler is async today, but a stalled state.json
    # write or a slow disk could still freeze the synchronous path
    # for tens of seconds. Background execution costs nothing here —
    # the user polls progress via get_agent_state.
    return actions.call_in_background(
        actions.agent_handlers(), "/agent/start", body,
        label="agent-run-full-pipeline",
    )


def _skill_cancel_pipeline(_args: dict) -> dict:
    return actions.call_now(actions.agent_handlers(), "/agent/cancel", {})


def _skill_rerun_verdict(_args: dict) -> dict:
    # Verdict regeneration is one Ollama call, ≤ 240s. Fire-and-forget so the
    # chat stays responsive; the user can ask "is the verdict back yet?"
    # in the next turn.
    return actions.call_in_background(
        actions.agent_handlers(), "/agent/rerun_verdict", {},
        label="agent-rerun-verdict",
    )


def _skill_reset_pipeline(_args: dict) -> dict:
    return actions.call_now(actions.agent_handlers(), "/agent/reset", {})


# ── Phase 3b: Locust skills ─────────────────────────────────────────────
# Backend-isolated. Every Locust skill talks to ``actions.locust_handlers()``
# (which returns ``tools.locust.handlers`` when available) and reuses the
# same arg validators and smoke-first guard the LR skills use. So the
# rules added in Phase 3a (vuser ranges, SLA cross-field check, smoke-
# first) apply to Locust too without any duplication.


def _skill_get_locust_state(_args: dict) -> dict:
    """Read tools/locust/workspace/state.json + a quick run summary."""
    return _drive_get(actions.locust_handlers(), "/lc/state")


def _skill_get_locust_script_info(_args: dict) -> dict:
    """Top-level facts about final_locust.py — task names, classes,
    size. Use to answer 'what does my Locust script test?'."""
    return _drive_get(actions.locust_handlers(), "/lc/script_info")


def _skill_get_locust_metrics(_args: dict) -> dict:
    """Live metrics from a RUNNING Locust web UI (port 8089). Returns
    a small digest (avg, p95, p99, error %, RPS) suitable for the
    LLM's context — never the full /stats payload.
    """
    return _drive_get(actions.locust_handlers(), "/lc/metrics")


def _skill_read_locust_log_tail(args: dict) -> dict:
    """Tail of locust.stdout / locust.stderr / headless logs."""
    args = args or {}
    try:
        n = coerce_int(args.get("lines"), field="lines",
                       minimum=10, maximum=500)
    except ArgError as exc:
        return _err(str(exc))
    path = "/lc/log_tail"
    if n is not None:
        path = f"/lc/log_tail?n={int(n)}"
    return _drive_get(actions.locust_handlers(), path)


def _skill_run_locust_step(args: dict) -> dict:
    """Run one of the Locust pipeline steps 1..5. Step 6 (UI launch)
    has its own ``start_locust_ui`` skill; the headless launcher is
    ``start_locust_headless``.
    """
    try:
        step = coerce_int(args.get("step"), field="step",
                          minimum=1, maximum=5)
    except ArgError as exc:
        return _err(str(exc))
    if step is None:
        return _err("'step' is required (1..5).")
    return actions.call_now(actions.locust_handlers(),
                            "/lc/run_step", {"step": int(step)})


def _skill_generate_locust_script(_args: dict) -> dict:
    """Step 4 — generate final_locust.py from the imported HAR."""
    return actions.call_now(actions.locust_handlers(),
                            "/lc/run_step", {"step": 4})


def _skill_validate_locust_script(_args: dict) -> dict:
    """Step 5 — static-validate the generated final_locust.py."""
    return actions.call_now(actions.locust_handlers(),
                            "/lc/run_step", {"step": 5})


def _skill_start_locust_ui(_args: dict) -> dict:
    """Launch Locust in WEB-UI mode (port 8089). The user drives
    vusers / spawn-rate / duration from the browser UI; nothing
    finishes automatically. Use ``start_locust_headless`` instead
    when you want the agent to drive the run end-to-end.
    """
    return actions.call_now(actions.locust_handlers(), "/lc/start_ui", {})


def _skill_start_locust_headless(args: dict) -> dict:
    """Launch Locust in HEADLESS mode with explicit vusers + spawn-
    rate + duration. Writes a CSV + HTML report on completion. This
    is what ``run_full_locust_pipeline`` ends with.

    Smoke-first guard fires here too — refuses vusers>1 unless the
    Locust workspace has 'locust_generated' and 'locust_validated'
    flags set. Reuses the same ``check_smoke_first`` helper the LR
    skills use, just with backend_label='Locust'.
    """
    try:
        vusers       = coerce_int(args.get("vusers"),
                                  field="vusers", minimum=1, maximum=1000)
        duration_sec = coerce_int(args.get("duration_sec"),
                                  field="duration_sec",
                                  minimum=5, maximum=86_400)
        spawn_rate   = coerce_int(args.get("spawn_rate"),
                                  field="spawn_rate",
                                  minimum=1, maximum=1000)
    except ArgError as exc:
        return _err(str(exc))
    if vusers is None:
        return _err("'vusers' is required for start_locust_headless.")
    if duration_sec is None:
        return _err("'duration_sec' is required for start_locust_headless.")
    msg = check_smoke_first(
        vusers=vusers,
        has_clean_validation=_locust_has_clean_validation(),
        backend_label="Locust",
        validate_skill_name="validate_locust_script",
        smoke_pipeline_hint=("run_full_locust_pipeline with vusers=1, "
                             "or run validate_locust_script first"),
    )
    if msg:
        return _err(msg)
    body: dict[str, Any] = {
        "vusers":       int(vusers),
        "duration_sec": int(duration_sec),
    }
    if spawn_rate is not None:
        body["spawn_rate"] = int(spawn_rate)
    if args and args.get("host"):
        host = str(args["host"]).strip()
        if host:
            body["host"] = host
    return actions.call_now(actions.locust_handlers(),
                            "/lc/start_headless", body)


def _skill_stop_locust_run(_args: dict) -> dict:
    """Kill the launched Locust child process (UI or headless). Idempotent."""
    return actions.call_now(actions.locust_handlers(), "/lc/stop", {})


def _skill_reset_locust(_args: dict) -> dict:
    """Wipe the Locust workspace + outputs and stop any running run."""
    return actions.call_now(actions.locust_handlers(), "/lc/reset", {})


def _skill_run_full_locust_pipeline(args: dict) -> dict:
    """Drive the whole Locust pipeline end-to-end:
    health-check → HAR validate → analyze → generate → static-validate
    → headless run. Same input shape as run_full_pipeline (LR), so
    the LLM can reason about both with the same mental model.

    Smoke-first applies (vusers > 1 refused on a never-validated
    workspace). SLA arg is preserved for the verdict layer to use
    later — Locust today emits CSV that we'll parse in Phase 3c.
    Returns immediately with started=true; the agent polls
    get_locust_state / get_locust_metrics for progress.
    """
    args = args or {}
    try:
        scen = coerce_scenario(args)
        sla  = coerce_sla(args.get("sla"))
        spawn_rate = coerce_int(args.get("spawn_rate"),
                                field="spawn_rate",
                                minimum=1, maximum=1000)
        host = (args.get("host") or "").strip() or None
        skip_steps = bool(args.get("skip_pipeline_steps"))
    except ArgError as exc:
        return _err(str(exc))

    vusers       = scen.get("vusers")
    duration_sec = scen.get("duration_sec")
    if vusers is None:
        return _err("'vusers' is required for run_full_locust_pipeline.")
    if duration_sec is None:
        return _err("'duration_sec' is required for run_full_locust_pipeline.")

    msg = check_smoke_first(
        vusers=vusers,
        has_clean_validation=_locust_has_clean_validation(),
        backend_label="Locust",
        validate_skill_name="validate_locust_script",
        smoke_pipeline_hint=("run_full_locust_pipeline with vusers=1, "
                             "or call validate_locust_script first"),
    )
    if msg:
        return _err(msg)

    # Run steps 1..5 synchronously (each is a few seconds at most),
    # then start the headless run in the BACKGROUND so the chat stays
    # responsive while Locust runs for the full duration. Skipped
    # entirely when the user opted out (skip_pipeline_steps=true) and
    # the script is already on disk — useful for "rerun the same
    # script with different load shape" requests.
    timeline: list[dict] = []
    handlers = actions.locust_handlers()

    def _record(step_name: str, payload: dict):
        timeline.append({
            "step": step_name,
            "ok":   bool(payload.get("ok")),
            "error": payload.get("error"),
            "duration_ms": payload.get("duration_ms"),
        })

    if not skip_steps:
        for step_id in (1, 2, 3, 4, 5):
            r = actions.call_now(handlers, "/lc/run_step", {"step": step_id})
            _record(f"step{step_id}", r)
            if not r.get("ok"):
                return {
                    "ok":      False,
                    "error":   (f"Pipeline halted at step {step_id}: "
                                 f"{r.get('error') or r.get('message') or 'unknown failure'}"),
                    "timeline": timeline,
                }

    headless_body: dict[str, Any] = {
        "vusers":       int(vusers),
        "duration_sec": int(duration_sec),
    }
    if spawn_rate is not None:
        headless_body["spawn_rate"] = int(spawn_rate)
    if host:
        headless_body["host"] = host

    bg = actions.call_in_background(
        handlers, "/lc/start_headless", headless_body,
        label="locust-headless",
    )
    _record("start_headless", bg)
    if not bg.get("ok"):
        return {"ok": False, "error": bg.get("error"),
                "timeline": timeline}

    return {
        "ok":             True,
        "started":        True,
        "_background":    True,
        "vusers":         int(vusers),
        "duration_sec":   int(duration_sec),
        "spawn_rate":     int(spawn_rate) if spawn_rate is not None else int(vusers),
        "host":           host or "http://localhost",
        "sla":            sla or None,
        "timeline":       timeline,
        "message": (
            f"Locust pipeline started ({vusers} vusers, "
            f"{duration_sec}s headless). Steps 1-5 ran successfully; "
            f"the headless run is now executing in the background. "
            f"Use get_locust_metrics to watch live RPS / failures, or "
            f"get_locust_state once you expect it to be done. The HTML "
            f"report will land at locust_headless_report.html in the "
            f"Locust outputs folder."
        ),
    }


# ── Helper used by Locust read skills ────────────────────────────────────
def _drive_get(handlers_module, path: str) -> dict:
    """Drive ``handle_get`` in-process, capture the JSON payload, and
    return it. Mirrors :func:`actions.call_now` for the GET shape so
    Locust read skills don't need their own bespoke plumbing.
    """
    if handlers_module is None:
        return {"ok": False, "error": "Locust handler module is not loaded on this server."}
    if not hasattr(handlers_module, "handle_get"):
        return {"ok": False, "error": f"{handlers_module.__name__} has no handle_get()."}
    captured: dict[str, Any] = {}
    def _capture(payload, status: int = 200):
        captured["payload"] = payload
        captured["status"]  = status
    try:
        handled = handlers_module.handle_get(path, _capture)
    except Exception as exc:                                       # pragma: no cover
        return {"ok": False, "error": f"{path}: handler crashed: {exc}"}
    if not handled:
        return {"ok": False, "error": f"{path}: route not handled."}
    payload = captured.get("payload")
    status  = captured.get("status", 200)
    if not isinstance(payload, dict):
        return {"ok": False, "error": f"{path} returned non-JSON payload."}
    if status >= 400:
        payload = {**payload, "_status": status, "ok": False}
    return payload


# ── Public registry ──────────────────────────────────────────────────────
def build_registry() -> dict[str, Skill]:
    """Return the skill registry keyed by skill name.

    Built lazily so unit tests can stub modules before construction.
    """
    skills: dict[str, Skill] = {}

    def add(skill: Skill):
        skills[skill.spec.name] = skill

    # Read skills (no args)
    add(Skill(
        spec=ToolSpec(
            name="get_runner_state",
            description=(
                "Read the LR Runner pipeline state — current stage statuses, "
                "execution outcome, and a small report-metrics digest. "
                "Use this to answer 'what happened in the last LR Runner run?'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_runner_state,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_agent_state",
            description=(
                "Read the LR Agent (Pipeline) state — per-node statuses, "
                "current node, run lifecycle, and a small verdict digest."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_agent_state,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_last_verdict",
            description=(
                "Return only the most recent LLM verdict from the LR Agent "
                "(verdict band, score, headline, findings, next_test). "
                "Use when the user asks about 'the verdict' or 'score'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_last_verdict,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_agent_trace",
            description=(
                "Return the most recent N trace events from the LR Agent. "
                "Useful for diagnosing where a run got stuck or what each "
                "node decided. Default N is 25."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1, "maximum": 200,
                        "description": "Max number of trace events (default 25).",
                    },
                },
                "required": [],
            },
        ),
        run=_skill_get_agent_trace,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_recorder_state",
            description=(
                "Read the LR Recorder state — last recording status, HAR path, "
                "library name, step count. Use when the user asks about a "
                "browser recording or HAR capture."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_recorder_state,
    ))
    add(Skill(
        spec=ToolSpec(
            name="list_recording_library",
            description=(
                "List saved recordings in the LR Recorder library. Use when "
                "the user asks 'what recordings do I have saved?', or BEFORE "
                "calling load_recording_library so you can confirm the name "
                "exists. Returns name, description, saved_at, request_count "
                "for each entry."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_list_recording_library,
    ))
    add(Skill(
        spec=ToolSpec(
            name="summarise_last_run",
            description=(
                "Synthesise both LR Runner and LR Agent states into a single "
                "digest. Best one-call answer for 'what did the last run do?' "
                "or 'is anything currently running?'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_summarise_last_run,
    ))
    add(Skill(
        spec=ToolSpec(
            name="list_processes",
            description=(
                "List all running LoadRunner processes (mdrv.exe, Wlrun.exe, "
                "analysisui.exe, etc.) with their PIDs. Marks which ones the "
                "agent / runner is actively tracking. Read-only."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_list_processes,
    ))
    add(Skill(
        spec=ToolSpec(
            name="read_drv_log_tail",
            description=(
                "Return the tail (last N lines) of the most recent drv.log "
                "produced by mdrv.exe / Wlrun.exe. Use this to investigate "
                "validation or execution errors. Default N is 80."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "lines": {
                        "type": "integer",
                        "minimum": 10, "maximum": 500,
                        "description": "Number of trailing lines to return.",
                    },
                },
                "required": [],
            },
        ),
        run=_skill_read_drv_log_tail,
    ))

    # Memory skills
    add(Skill(
        spec=ToolSpec(
            name="list_my_sessions",
            description=(
                "List the LR Pilot's own past chat sessions (id, started_at, "
                "first user goal, turn count). Use to recall earlier "
                "conversations with this agent."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer", "minimum": 1, "maximum": 50,
                        "description": "How many recent sessions to return.",
                    },
                },
                "required": [],
            },
        ),
        run=_skill_list_sessions,
        category="memory",
    ))
    add(Skill(
        spec=ToolSpec(
            name="recall_session",
            description=(
                "Read a specific past LR Pilot session by id and return a "
                "compact summary (goal, key tool calls, final answer)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "session_id": {
                        "type": "string",
                        "description": "The session id from list_my_sessions.",
                    },
                },
                "required": ["session_id"],
            },
        ),
        run=_skill_recall_session,
        category="memory",
    ))

    # ── Phase 2: synchronisation skill (read-only) ─────────────────────
    # The recorder runs Playwright in a background thread and returns
    # immediately from start_recording. Without this skill, the LLM's
    # only tool is a one-shot read of get_recorder_state — it can't
    # naturally answer "tell me when the recording is done". The wait
    # skill plugs that gap with a deterministic poll-until-done loop
    # so the LLM can chain start_recording → wait_for_recording →
    # report-the-summary in a single chat turn.
    add(Skill(
        spec=ToolSpec(
            name="wait_for_recording",
            description=(
                "Block (poll the recorder's state) until the in-flight "
                "recording finishes (status == finished | failed | "
                "cancelled) or the supplied timeout expires. Returns "
                "the final state with status, run_id, requests "
                "captured, har size, and any failure details. CALL "
                "THIS RIGHT AFTER start_recording so you can give the "
                "user a one-shot summary instead of just 'started'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "timeout_sec": {
                        "type":    "integer",
                        "minimum": 5,
                        "maximum": 600,
                        "description": (
                            "How long to wait, in seconds. Recordings "
                            "with 5–20 keyword steps usually finish in "
                            "30–90 s; 120 is a sensible default. If the "
                            "wait expires without completion, the skill "
                            "returns the still-running state and the "
                            "LLM should tell the user to retry the "
                            "wait or check the recorder UI."
                        ),
                    },
                    "poll_interval_sec": {
                        "type":    "number",
                        "minimum": 0.5,
                        "maximum": 5.0,
                        "description": "Seconds between polls; default 1.5 s.",
                    },
                },
                "required": [],
            },
        ),
        run=_skill_wait_for_recording,
        # Read-only — no confirmation gate, no state changes.
    ))

    # ── Phase 2: action skills (all mutating, all confirm-gated) ──────
    # Recording
    add(Skill(
        spec=ToolSpec(
            name="start_recording",
            description=(
                "Start a Playwright browser recording so the user can capture "
                "a real flow and turn it into a LoadRunner Action.c. Use this "
                "when the user says 'record', 'capture a flow', 'record me "
                "logging in', etc. You MUST provide either base_url (for a "
                "single-page recording) or steps/goto_url+extra_dsl (for a "
                "multi-step keyword DSL flow with verbs like goto, click, "
                "fill, wait, press)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "base_url":   {"type": "string",
                                   "description": "Single landing URL to record."},
                    "goto_url":   {"type": "string",
                                   "description": "First-step URL when also passing extra_dsl."},
                    "extra_dsl":  {"type": "string",
                                   "description": "Multi-line keyword DSL: each line is a verb (click, fill, wait, press, goto)."},
                    "steps":      {"description": "Power-user shape: a JSON array of {action, ...} step dicts, OR a multi-line string the recorder will coerce."},
                    "headless":   {"type": "boolean",
                                   "description": "Run the browser headless (default true)."},
                    "viewport_w": {"type": "integer", "minimum": 320, "maximum": 4096},
                    "viewport_h": {"type": "integer", "minimum": 240, "maximum": 2160},
                    "wait_after_ms":      {"type": "integer", "minimum": 0, "maximum": 30000},
                    "inter_step_wait_ms": {"type": "integer", "minimum": 0, "maximum": 30000},
                    "ignore_static":       {"type": "boolean"},
                    "auto_dismiss_consent":{"type": "boolean"},
                    "record_trace":        {"type": "boolean"},
                    "record_video":        {"type": "boolean"},
                    "wrap_transactions":   {"type": "boolean"},
                    "script_name":         {"type": "string",
                                            "description": "Output script name; default 'recorded_script'."},
                },
                "required": [],
            },
        ),
        run=_skill_start_recording,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="cancel_recording",
            description=(
                "Cancel an in-flight recording. Use when the user says 'stop "
                "the recording', 'abort recording', or wants to start a "
                "different recording while one is running."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_cancel_recording,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="send_recording_to_agent",
            description=(
                "Hand the just-finished recording's Action.c bundle to the LR "
                "Agent so it can run correlation + scenario + execute + "
                "report. Use after a recording has succeeded and the user "
                "wants to 'send to agent', 'run the recording', or 'execute "
                "the recorded script'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_send_recording_to_agent,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="save_recording_library",
            description=(
                "Save the current recording (DSL + Action.c bundle) into the "
                "recorder's library under a friendly name so it can be "
                "replayed later. Required: 'name'. Optional: 'description'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name":        {"type": "string",
                                    "description": "Library entry name (e.g. 'login_smoke')."},
                    "description": {"type": "string"},
                },
                "required": ["name"],
            },
        ),
        run=_skill_save_recording_library,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="load_recording_library",
            description=(
                "Restore a saved recording from the library into the active "
                "recorder workspace. Use when the user says 'use my "
                "<name> recording' or 'replay the saved <name> flow'. "
                "Call list_recording_library first if you're unsure of the "
                "exact name. After this, send_recording_to_agent will hand "
                "the LOADED recording to the agent — not the most recent "
                "one. Required: 'name'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "Library entry name to load."},
                },
                "required": ["name"],
            },
        ),
        run=_skill_load_recording_library,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="reset_recording",
            description=(
                "Reset the recorder workspace — wipes the in-progress / last "
                "recording, keeps the saved library. Use when the user says "
                "'reset the recorder', 'clean recording state', etc."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_reset_recording,
        mutating=True, category="write",
    ))

    # LR Runner stages
    add(Skill(
        spec=ToolSpec(
            name="build_scenario",
            description=(
                "Stage 1 of the LR Runner pipeline: generate scenario.lrs + "
                "bundle from the imported script using the supplied scenario "
                "settings. All fields are optional — omitted ones reuse the "
                "user's last saved values. Pilot validates types + ranges "
                "before forwarding so the runner never sees garbage. Fast "
                "(≤ a few seconds)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "vusers":         {"type": "integer", "minimum": 1, "maximum": 1000},
                    "ramp_up_sec":    {"type": "integer", "minimum": 0},
                    "duration_sec":   {"type": "integer", "minimum": 5},
                    "ramp_down_sec":  {"type": "integer", "minimum": 0},
                    "pacing_sec":     {"type": "integer", "minimum": 0},
                    "iterations":     {"type": "integer", "minimum": 0},
                    "think_time_mode":{"type": "string",
                                       "enum": ["as_recorded", "ignore", "random"]},
                    "log_level":      {"type": "string",
                                       "enum": ["disabled", "brief", "extended"]},
                    "scenario_name":  {"type": "string"},
                    "load_generator": {"type": "string"},
                    "sla": {
                        "type": "object",
                        "description": (
                            "Target thresholds (same shape as run_full_pipeline). "
                            "p95_ms must be ≤ p99_ms."
                        ),
                        "properties": {
                            "error_rate_pct": {"type": "number", "minimum": 0, "maximum": 100},
                            "p95_ms":          {"type": "number", "minimum": 1},
                            "p99_ms":          {"type": "number", "minimum": 1},
                            "avg_response_ms": {"type": "number", "minimum": 1},
                            "throughput_rps":  {"type": "number", "minimum": 0},
                        },
                    },
                },
                "required": [],
            },
        ),
        run=_skill_build_scenario,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="run_validate",
            description=(
                "Stage 2: run a single-vuser mdrv.exe replay against the "
                "built scenario to catch script errors before the load "
                "test. RETURNS IMMEDIATELY (background); poll "
                "get_runner_state to see when it's done."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_run_validate,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="run_execute",
            description=(
                "Stage 3: kick off the actual load test. 'execution_mode' "
                "selects between headless (mdrv-only, no Wlrun) and "
                "wlrun (full LoadRunner Controller). Returns immediately; "
                "poll get_runner_state / list_processes for progress."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "execution_mode": {
                        "type": "string", "enum": ["headless", "wlrun"],
                        "description": "Which engine to drive the load test.",
                    },
                },
                "required": [],
            },
        ),
        run=_skill_run_execute,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="cancel_execute",
            description=(
                "Cancel an in-flight LR Runner execution (kills the running "
                "Wlrun.exe / mdrv.exe vusers). Use when the user says 'stop "
                "the run', 'abort the test', etc."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_cancel_execute,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="run_report",
            description=(
                "Stage 4: build the HTML report (analysisui.exe in wlrun mode "
                "can take a couple of minutes). RETURNS IMMEDIATELY "
                "(background); poll get_runner_state to see when the report "
                "is ready, then read the verdict separately."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_run_report,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="reset_runner",
            description=(
                "Wipe the LR Runner workspace and reset its pipeline state "
                "to defaults. Cancels any in-flight execution first. Use "
                "when the user wants a clean slate without re-recording."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_reset_runner,
        mutating=True, category="write",
    ))

    # LR Agent (the deterministic 7-node pipeline) — wraps the WHOLE flow
    add(Skill(
        spec=ToolSpec(
            name="run_full_pipeline",
            description=(
                "Kick off the LR Agent's full 7-node pipeline (import → "
                "enhance → scenario → validate → execute → report → "
                "verdict) in one call. The most direct way to honour 'run "
                "the whole thing' / 'execute the test end-to-end'. "
                "Use the 'sla' object to anchor the verdict to the user's "
                "actual targets — without it the verdict falls back to "
                "heuristics. Returns immediately (background); poll "
                "get_agent_state to monitor."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "script_source":  {"type": "string",
                                       "enum": ["recorded", "uploaded", "upload", "last_correlated"]},
                    "apply_mode":     {"type": "string",
                                       "enum": ["propose", "auto_apply_safe", "auto_apply"]},
                    "execution_mode": {"type": "string",
                                       "enum": ["headless", "wlrun"]},
                    "vusers":         {"type": "integer", "minimum": 1, "maximum": 1000,
                                       "description": "Concurrent virtual users."},
                    "ramp_up_sec":    {"type": "integer", "minimum": 0,
                                       "description": "Ramp-up duration in seconds."},
                    "duration_sec":   {"type": "integer", "minimum": 5,
                                       "description": "Steady-state load duration in seconds."},
                    "ramp_down_sec":  {"type": "integer", "minimum": 0,
                                       "description": "Ramp-down duration in seconds."},
                    "pacing_sec":     {"type": "integer", "minimum": 0,
                                       "description": "Pause between iterations per vuser; if pacing < avg transaction time you get queueing, not concurrency."},
                    "scenario_name":  {"type": "string"},
                    "load_generator": {"type": "string"},
                    "think_time_mode":{"type": "string",
                                       "enum": ["as_recorded", "ignore", "random"]},
                    "auto_retry_validate": {"type": "boolean"},
                    "stop_after":     {"type": "string",
                                       "enum": ["import_script", "enhance", "scenario", "validate", "execute", "report", "verdict"]},
                    "start_from":     {"type": "string",
                                       "enum": ["import_script", "enhance", "scenario", "validate", "execute", "report", "verdict"]},
                    "sla": {
                        "type": "object",
                        "description": (
                            "Target thresholds the verdict will pass/fail "
                            "against. Use whichever the user actually has — "
                            "you don't need all five. p95_ms must be ≤ p99_ms."
                        ),
                        "properties": {
                            "error_rate_pct": {"type": "number", "minimum": 0, "maximum": 100,
                                                "description": "Max acceptable failed-request percentage (e.g. 1 means ≤1%)."},
                            "p95_ms":          {"type": "number", "minimum": 1,
                                                "description": "Max acceptable 95th-percentile response time in ms."},
                            "p99_ms":          {"type": "number", "minimum": 1,
                                                "description": "Max acceptable 99th-percentile response time in ms."},
                            "avg_response_ms": {"type": "number", "minimum": 1,
                                                "description": "Max acceptable mean response time in ms."},
                            "throughput_rps":  {"type": "number", "minimum": 0,
                                                "description": "Min acceptable sustained throughput in requests/sec."},
                        },
                    },
                },
                "required": [],
            },
        ),
        run=_skill_run_full_pipeline,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="cancel_pipeline",
            description=(
                "Cancel the LR Agent run cooperatively. Use when the user "
                "wants to stop the whole pipeline mid-run."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_cancel_pipeline,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="rerun_verdict",
            description=(
                "Re-run only the LLM verdict node against the existing "
                "report — useful when the user asks 'try the verdict again' "
                "or wants a fresh narration without re-running the whole "
                "load test. Returns immediately (background)."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_rerun_verdict,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="reset_pipeline",
            description=(
                "Wipe the LR Agent workspace and reset its state to "
                "defaults. Refuses while the agent is running — cancel "
                "first."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_reset_pipeline,
        mutating=True, category="write",
    ))

    # ── Phase 3b: Locust skills ─────────────────────────────────────────
    # All names start with 'locust_' or contain '_locust_' so the LLM
    # can never confuse them with the LR Runner / LR Agent equivalents.
    add(Skill(
        spec=ToolSpec(
            name="get_locust_state",
            description=(
                "Read the Locust pipeline state — which steps have run, "
                "whether final_locust.py has been generated and validated, "
                "and whether a Locust process is currently running. Use "
                "for 'what's the Locust pipeline doing?' or 'is my Locust "
                "test running?'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_locust_state,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_locust_script_info",
            description=(
                "Top-level facts about the generated final_locust.py — "
                "size, last-modified time, the @task method names and "
                "Locust user classes it defines. Use to answer 'what does "
                "my Locust script test?'."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_locust_script_info,
    ))
    add(Skill(
        spec=ToolSpec(
            name="get_locust_metrics",
            description=(
                "Live metrics from a RUNNING Locust web UI on port 8089. "
                "Returns a small digest (avg_ms, p95_ms, p99_ms, "
                "current_rps, error %, user count, top endpoints). Errors "
                "cleanly when nothing's running. Safe to call repeatedly "
                "during a long headless run."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_get_locust_metrics,
    ))
    add(Skill(
        spec=ToolSpec(
            name="read_locust_log_tail",
            description=(
                "Tail of locust.stdout / locust.stderr / headless logs "
                "(both UI and headless modes). Useful when a run looks "
                "stuck or the user asks 'what's Locust complaining about?'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "lines": {"type": "integer", "minimum": 10, "maximum": 500,
                              "description": "How many lines to return (default 100)."},
                },
                "required": [],
            },
        ),
        run=_skill_read_locust_log_tail,
    ))
    add(Skill(
        spec=ToolSpec(
            name="run_locust_step",
            description=(
                "Run ONE step of the Locust pipeline (1..5). Step 1 = "
                "health-check, 2 = HAR validate, 3 = analyze, 4 = "
                "generate, 5 = static-validate. Step 6 (UI launch) and "
                "step 7 (headless run) have their own dedicated skills."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "step": {"type": "integer", "minimum": 1, "maximum": 5,
                             "description": "Pipeline step number (1..5)."},
                },
                "required": ["step"],
            },
        ),
        run=_skill_run_locust_step,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="generate_locust_script",
            description=(
                "Step 4: generate final_locust.py from the imported HAR. "
                "Quick (a few seconds). Reuses the user's last "
                "selected_candidate_ids / selected_param_ids."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_generate_locust_script,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="validate_locust_script",
            description=(
                "Step 5: static-validate final_locust.py. Verifies every "
                "correlation variable is initialised before use and the "
                "script imports cleanly. This is the Locust equivalent "
                "of run_validate (LR Runner) and is what the smoke-first "
                "guard looks for before allowing high-vuser runs."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_validate_locust_script,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="start_locust_ui",
            description=(
                "Launch Locust in WEB-UI mode (port 8089). The user "
                "drives vusers / spawn-rate / duration interactively in "
                "the browser; nothing finishes automatically. Prefer "
                "start_locust_headless or run_full_locust_pipeline when "
                "the user wants the agent to run the test end-to-end."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_start_locust_ui,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="start_locust_headless",
            description=(
                "Launch Locust in HEADLESS mode with explicit vusers + "
                "spawn-rate + duration. Writes a CSV + HTML report on "
                "completion. Smoke-first applies: refuses vusers>1 unless "
                "the script has been generated AND validated successfully. "
                "Returns immediately with started=true; poll get_locust_state "
                "to confirm completion."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "vusers":       {"type": "integer", "minimum": 1, "maximum": 1000,
                                     "description": "Concurrent simulated users."},
                    "spawn_rate":   {"type": "integer", "minimum": 1, "maximum": 1000,
                                     "description": "Vusers spawned per second (default = vusers, i.e. all-at-once)."},
                    "duration_sec": {"type": "integer", "minimum": 5, "maximum": 86400,
                                     "description": "How long the test runs once all vusers are up."},
                    "host":         {"type": "string",
                                     "description": "Override the --host CLI flag (defaults to http://localhost)."},
                },
                "required": ["vusers", "duration_sec"],
            },
        ),
        run=_skill_start_locust_headless,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="stop_locust_run",
            description=(
                "Kill the launched Locust child process (UI or headless). "
                "Idempotent — safe to call when nothing is running."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_stop_locust_run,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="reset_locust",
            description=(
                "Wipe the Locust workspace + outputs (HAR, candidates, "
                "final_locust.py, logs) and stop any running test. "
                "Use when the user wants a clean slate."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_reset_locust,
        mutating=True, category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="run_full_locust_pipeline",
            description=(
                "Drive the entire Locust pipeline end-to-end: "
                "health-check → HAR validate → analyze → generate → "
                "static-validate → headless run. Same input shape as "
                "run_full_pipeline (LR), just with a different backend. "
                "Smoke-first applies (vusers>1 refused on a never-validated "
                "workspace). Use 'sla' to anchor the verdict layer to "
                "real targets. Returns immediately; poll get_locust_state "
                "/ get_locust_metrics for progress."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "vusers":       {"type": "integer", "minimum": 1, "maximum": 1000},
                    "duration_sec": {"type": "integer", "minimum": 5, "maximum": 86400},
                    "spawn_rate":   {"type": "integer", "minimum": 1, "maximum": 1000,
                                     "description": "Defaults to vusers (all-at-once) when omitted."},
                    "host":         {"type": "string",
                                     "description": "Locust --host (defaults to http://localhost)."},
                    "skip_pipeline_steps": {"type": "boolean",
                                     "description": ("Skip steps 1-5 and just relaunch the existing "
                                                     "final_locust.py. Use for 'rerun with different "
                                                     "load shape'.")},
                    "sla": {
                        "type": "object",
                        "description": (
                            "Same shape as run_full_pipeline's sla "
                            "(error_rate_pct, p95_ms, p99_ms, "
                            "avg_response_ms, throughput_rps). "
                            "p95_ms must be ≤ p99_ms."
                        ),
                        "properties": {
                            "error_rate_pct": {"type": "number", "minimum": 0, "maximum": 100},
                            "p95_ms":          {"type": "number", "minimum": 1},
                            "p99_ms":          {"type": "number", "minimum": 1},
                            "avg_response_ms": {"type": "number", "minimum": 1},
                            "throughput_rps":  {"type": "number", "minimum": 0},
                        },
                    },
                },
                "required": ["vusers", "duration_sec"],
            },
        ),
        run=_skill_run_full_locust_pipeline,
        mutating=True, category="write",
    ))

    # Process-cleanup writes (Phase-1 originals — kept here for ordering)
    add(Skill(
        spec=ToolSpec(
            name="kill_pid",
            description=(
                "Kill a single LoadRunner process by PID. Refuses to kill "
                "any PID that is not a recognised LR image (mdrv.exe, "
                "Wlrun.exe, analysisui.exe, etc.). Requires user confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pid": {
                        "type": "integer", "minimum": 1,
                        "description": "Process id to terminate.",
                    },
                },
                "required": ["pid"],
            },
        ),
        run=_skill_kill_pid,
        mutating=True,
        category="write",
    ))
    add(Skill(
        spec=ToolSpec(
            name="kill_all_lr_processes",
            description=(
                "Sweep-kill every running LoadRunner process (mdrv, Wlrun, "
                "analysisui, etc.). Use only when the user explicitly asks "
                "to clean up stuck processes. Requires user confirmation."
            ),
            parameters={"type": "object", "properties": {}, "required": []},
        ),
        run=_skill_kill_all_lr,
        mutating=True,
        category="write",
    ))

    return skills


# Module-level cache so handlers can serve /pilot/skills without rebuilding.
_REGISTRY: dict[str, Skill] | None = None


def get_registry() -> dict[str, Skill]:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = build_registry()
    return _REGISTRY


def list_tool_specs() -> list[ToolSpec]:
    """Return the schemas to feed into the LLM's ``tools`` parameter."""
    return [s.spec for s in get_registry().values()]


def list_skill_summaries() -> list[dict[str, Any]]:
    """For the /pilot/skills HTTP endpoint — UI shows this in a panel."""
    out = []
    for s in get_registry().values():
        out.append({
            "name":        s.spec.name,
            "description": s.spec.description,
            "category":    s.category,
            "mutating":    s.mutating,
            "parameters":  s.spec.parameters,
        })
    return out


def execute_skill(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run a skill by name. Always returns a dict (never raises)."""
    skill = get_registry().get(name)
    if skill is None:
        return _err(f"Unknown skill {name!r}.")
    if not isinstance(arguments, dict):
        arguments = {}
    try:
        return skill.run(arguments)
    except Exception as exc:                                       # pragma: no cover
        return _err(f"Skill {name!r} crashed: {exc}")
