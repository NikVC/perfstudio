"""Pilot-facing handler adapter for the Locust pipeline.

Why this module exists
----------------------
The existing Locust pipeline is driven by ``server.py``: the user
clicks a step button in the UI, the server calls
``step1_health_check.run()`` etc. directly. There's no
``handle_post(path, ...)`` entry point like the LR side has.

LR Pilot needs one: ``actions.call_now`` invokes the matching
backend's ``handle_post`` IN-PROCESS (no HTTP loopback) so the agent
can drive any tool without deadlocking the single-threaded server.
This file provides exactly that shape for Locust — it calls the
same ``step*`` modules ``server.py`` already uses, plus a small
headless-launch helper that ``server.py``'s UI flow doesn't need.

Routes (all under ``/lc/*``)
---------------------------
GET routes:
* ``/lc/state``       — read tools/locust/workspace/state.json
* ``/lc/script_info`` — basic facts about final_locust.py if it exists
                         (size, mtime, top-level transaction names)
* ``/lc/metrics``     — fetch /stats/requests from a RUNNING Locust
                         web UI on localhost:8089. Returns clean
                         {ok: False} when nothing's running.
* ``/lc/log_tail?n=N`` — last N lines of locust.stdout.log /
                         locust.stderr.log

POST routes:
* ``/lc/run_step``       — body {step: 1..5} drives one step
* ``/lc/start_headless`` — body {vusers, spawn_rate, duration_sec[, host]}
                            launches Locust in headless mode (no web UI)
                            with --html / --csv outputs so the agent
                            can analyse a finished run programmatically
* ``/lc/start_ui``        — runs step6 (UI mode, port 8089)
* ``/lc/stop``            — kills the tracked Locust PID + anything on 8089
* ``/lc/reset``           — wipes workspace state + outputs to defaults

Isolation
---------
This module never imports from ``tools.lr_*``. The only Pilot piece
that touches both backends is ``lr_pilot/skills.py``, which is
allowed to import either side.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, parse_qs

# Step modules — same ones server.py orchestrates.
from .steps import (
    step1_health_check,
    step2_upload_validate_har,
    step3_analyze_har,
    step4_generate_final,
    step5_validate_locust,
    step6_launch_locust,
)
from . import shared as locust_shared


# ── Constants ────────────────────────────────────────────────────────────
LOCUST_WEB_HOST = "localhost"
LOCUST_WEB_PORT = 8089
LOCUST_WEB_BASE = f"http://{LOCUST_WEB_HOST}:{LOCUST_WEB_PORT}"

# Headless-mode artefact files. Written next to the existing UI-mode
# logs so the user can inspect both. The CSV prefix is consumed by
# Locust's --csv flag and produces stats / failures / exceptions /
# stats_history files.
HEADLESS_HTML_REPORT = os.path.join(locust_shared.OUTPUTS_DIR,
                                    "locust_headless_report.html")
HEADLESS_CSV_PREFIX  = os.path.join(locust_shared.OUTPUTS_DIR,
                                    "locust_headless_stats")
HEADLESS_STDOUT_LOG  = os.path.join(locust_shared.OUTPUTS_DIR,
                                    "locust_headless.stdout.log")
HEADLESS_STDERR_LOG  = os.path.join(locust_shared.OUTPUTS_DIR,
                                    "locust_headless.stderr.log")


# ── Helpers ──────────────────────────────────────────────────────────────
def _send(send_json: Callable, payload: dict, status: int = 200) -> None:
    send_json(payload, status)


def _err(send_json: Callable, msg: str,
         status: int = HTTPStatus.BAD_REQUEST) -> None:
    send_json({"ok": False, "error": msg}, status)


def _read_json_body(raw_text: str) -> dict:
    try:
        body = json.loads(raw_text or "{}")
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


def _read_state() -> dict:
    """Return the current Locust workspace state, or a stub when missing."""
    p = locust_shared.STATE_FILE
    if not os.path.exists(p):
        return {
            "current_step":      0,
            "health_check":      False,
            "har_valid":         False,
            "har_analyzed":      False,
            "locust_generated":  False,
            "locust_validated":  False,
            "execution_log":     [],
        }
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    locust_shared.ensure_step_dirs()
    p = locust_shared.STATE_FILE
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, default=str)
    os.replace(tmp, p)


def _running_locust_pid() -> int | None:
    """Return the PID of the Locust child we previously launched, or None."""
    p = locust_shared.LOCUST_PID_FILE
    if not os.path.exists(p):
        return None
    try:
        return int(open(p, encoding="utf-8").read().strip())
    except Exception:
        return None


def _terminate_pid(pid: int) -> bool:
    """Best-effort kill. Returns True if the kill command exited cleanly."""
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True, text=True, check=False,
            )
            return r.returncode == 0
        os.kill(pid, signal.SIGTERM)
        return True
    except Exception:
        return False


# ── GET handlers ─────────────────────────────────────────────────────────
def _handle_state(send_json: Callable) -> None:
    state = _read_state()
    pid = _running_locust_pid()
    # Surface a small "summary" alongside raw state so the LLM doesn't
    # have to crawl execution_log every time.
    last_step = state.get("current_step")
    last_log  = (state.get("execution_log") or [])[-1:] or [{}]
    last_log  = last_log[0] if isinstance(last_log[0], dict) else {}
    summary = {
        "current_step":     last_step,
        "health_check":     bool(state.get("health_check")),
        "har_valid":        bool(state.get("har_valid")),
        "har_analyzed":     bool(state.get("har_analyzed")),
        "script_generated": bool(state.get("locust_generated")),
        "script_validated": bool(state.get("locust_validated")),
        "last_step_id":     last_log.get("step_id"),
        "last_step_ok":     last_log.get("ok"),
        "last_step_msg":    last_log.get("message"),
        "locust_pid":       pid,
        "running":          bool(pid),
    }
    _send(send_json, {
        "ok":      True,
        "summary": summary,
        "paths":   {
            "har":            locust_shared.PRIMARY_HAR_FILE,
            "state":          locust_shared.STATE_FILE,
            "final_script":   locust_shared.FINAL_LOCUST_FILE,
            "stdout_log":     locust_shared.LOCUST_STDOUT_LOG,
            "stderr_log":     locust_shared.LOCUST_STDERR_LOG,
            "headless_report": HEADLESS_HTML_REPORT,
            "headless_csv":    HEADLESS_CSV_PREFIX + "_stats.csv",
        },
    })


def _handle_script_info(send_json: Callable) -> None:
    fp = locust_shared.FINAL_LOCUST_FILE
    if not os.path.exists(fp):
        _send(send_json, {
            "ok":           False,
            "error":        "final_locust.py has not been generated yet.",
            "next_step":    "Run generate_locust_script (step 4) first.",
        })
        return
    try:
        st = os.stat(fp)
        text = open(fp, encoding="utf-8", errors="replace").read()
    except Exception as exc:                                   # pragma: no cover
        return _err(send_json, f"Could not read final_locust.py: {exc}")
    # Extract a tiny digest of @task names and class names — handy for
    # "what does my script test?" answers without reading the whole file.
    tasks = []
    classes = []
    for line in text.splitlines()[:1000]:
        s = line.strip()
        if s.startswith("class ") and "(" in s:
            classes.append(s.split("class ", 1)[1].split("(", 1)[0].strip())
        elif s.startswith("def ") and "(self" in s:
            name = s.split("def ", 1)[1].split("(", 1)[0].strip()
            if name and not name.startswith("_") and name != "on_start":
                tasks.append(name)
    _send(send_json, {
        "ok":            True,
        "path":          fp,
        "size_bytes":    int(st.st_size),
        "mtime":         time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(st.st_mtime)),
        "classes":       classes[:20],
        "task_methods":  tasks[:50],
        "line_count":    text.count("\n") + 1,
    })


def _handle_metrics(send_json: Callable) -> None:
    """Fetch /stats/requests from a running Locust web UI.

    Returns a small digest the LLM can reason about (avg, p95, p99,
    error count, RPS) instead of dumping Locust's full payload (which
    can be 10s of KB on a long run).
    """
    pid = _running_locust_pid()
    if not pid:
        _send(send_json, {
            "ok":    False,
            "error": "No Locust process is currently running. "
                     "Start one with start_ui or start_headless first.",
        })
        return
    try:
        with urllib.request.urlopen(
            LOCUST_WEB_BASE + "/stats/requests", timeout=4.0,
        ) as r:
            body = r.read().decode("utf-8")
        data = json.loads(body)
    except urllib.error.URLError as exc:
        _send(send_json, {
            "ok":    False,
            "error": (f"Locust web UI on {LOCUST_WEB_BASE} is not "
                      f"reachable yet (PID {pid}). It may still be "
                      f"starting up. Underlying error: {exc.reason}."),
        })
        return
    except Exception as exc:                                   # pragma: no cover
        _send(send_json, {
            "ok":    False,
            "error": f"Failed to read Locust metrics: {exc}",
        })
        return

    aggregated = None
    rows: list[dict] = []
    for r in (data.get("stats") or []):
        if not isinstance(r, dict):
            continue
        if r.get("name") in ("Aggregated", ""):
            aggregated = r
            continue
        rows.append({
            "name":         r.get("name"),
            "method":       r.get("method"),
            "num_requests": int(r.get("num_requests") or 0),
            "num_failures": int(r.get("num_failures") or 0),
            "avg_ms":       int(r.get("avg_response_time") or 0),
            "p95_ms":       int(r.get("response_time_percentile_0.95")
                                or r.get("ninety_fifth_response_time") or 0),
            "current_rps":  float(r.get("current_rps") or 0),
        })

    summary = {}
    if aggregated:
        summary = {
            "num_requests":   int(aggregated.get("num_requests") or 0),
            "num_failures":   int(aggregated.get("num_failures") or 0),
            "fail_pct":       (
                100.0 * (aggregated.get("num_failures") or 0)
                / max(1, aggregated.get("num_requests") or 0)
            ),
            "avg_ms":         int(aggregated.get("avg_response_time") or 0),
            "median_ms":      int(aggregated.get("median_response_time") or 0),
            "p95_ms":         int(aggregated.get("response_time_percentile_0.95")
                                  or aggregated.get("ninety_fifth_response_time")
                                  or 0),
            "p99_ms":         int(aggregated.get("response_time_percentile_0.99")
                                  or aggregated.get("ninety_ninth_response_time")
                                  or 0),
            "current_rps":    float(aggregated.get("current_rps") or 0),
            "total_rps":      float(data.get("total_rps") or 0),
            "user_count":     int(data.get("user_count") or 0),
            "state":          data.get("state"),
            "fail_ratio":     float(data.get("fail_ratio") or 0),
        }

    _send(send_json, {
        "ok":         True,
        "pid":        pid,
        "summary":    summary,
        "endpoints":  rows[:50],     # cap to keep prompt size sane
        "endpoint_count": len(rows),
    })


def _handle_log_tail(send_json: Callable, query: dict) -> None:
    try:
        n = int((query.get("n") or query.get("lines") or ["100"])[0])
    except Exception:
        n = 100
    n = max(10, min(n, 500))
    out_lines: list[str] = []
    for label, path in (
        ("STDOUT", locust_shared.LOCUST_STDOUT_LOG),
        ("STDERR", locust_shared.LOCUST_STDERR_LOG),
        ("HEADLESS_STDOUT", HEADLESS_STDOUT_LOG),
        ("HEADLESS_STDERR", HEADLESS_STDERR_LOG),
    ):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                tail = fh.readlines()[-n:]
        except Exception:
            continue
        if tail:
            out_lines.append(f"=== {label} ({path}) ===")
            out_lines.extend(t.rstrip() for t in tail)
    if not out_lines:
        _send(send_json, {
            "ok":      True,
            "message": "No Locust log files exist yet.",
            "tail":    "",
        })
        return
    _send(send_json, {
        "ok":            True,
        "lines_returned": len(out_lines),
        "tail":          "\n".join(out_lines[-n*2:]),
    })


# ── POST handlers ────────────────────────────────────────────────────────
_VALID_STEPS = (1, 2, 3, 4, 5)         # step6 has its own /lc/start_ui route


def _handle_run_step(raw_text: str, send_json: Callable) -> None:
    body = _read_json_body(raw_text)
    try:
        step = int(body.get("step"))
    except Exception:
        return _err(send_json, "'step' is required (an integer 1..5).")
    if step not in _VALID_STEPS:
        return _err(send_json,
                    f"step must be one of {list(_VALID_STEPS)}; "
                    f"step 6 (launch) has its own /lc/start_ui route, "
                    f"step 7 (headless) has /lc/start_headless.")
    state = _read_state()
    started = time.time()
    try:
        if step == 1:
            result = step1_health_check.run()
            state["health_check"] = bool(result.get("ok"))
        elif step == 2:
            result = step2_upload_validate_har.run(locust_shared.PRIMARY_HAR_FILE)
            state["har_valid"] = bool(result.get("ok"))
        elif step == 3:
            result = step3_analyze_har.run(locust_shared.PRIMARY_HAR_FILE)
            state["har_analyzed"] = bool(result.get("ok"))
        elif step == 4:
            result = step4_generate_final.run(
                locust_shared.PRIMARY_HAR_FILE,
                selected_candidate_ids=state.get("selected_candidate_ids"),
                selected_param_ids=state.get("selected_param_ids"),
            )
            state["locust_generated"] = bool(result.get("ok"))
        else:                                                         # step == 5
            result = step5_validate_locust.run()
            state["locust_validated"] = bool(result.get("ok"))
    except Exception as exc:
        result = {"ok": False, "error": f"Step {step} crashed: {exc}"}
    duration_ms = int((time.time() - started) * 1000)
    state["current_step"] = step
    state.setdefault("execution_log", []).append({
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%S+00:00",
                                       time.gmtime()),
        "step_id":       step,
        "ok":            bool(result.get("ok")),
        "message":       result.get("message") or "",
        "error":         result.get("error") or "",
        "details":       result.get("details") or {},
        "duration_ms":   duration_ms,
    })
    _save_state(state)
    _send(send_json, {**result, "step": step,
                       "duration_ms": duration_ms})


def _handle_start_ui(send_json: Callable) -> None:
    """UI mode — same as clicking step 6 in the existing UI."""
    if not os.path.exists(locust_shared.FINAL_LOCUST_FILE):
        return _err(send_json,
                    "final_locust.py not found. Run generate_locust_script "
                    "(step 4) and validate_locust_script (step 5) first.",
                    HTTPStatus.CONFLICT)
    try:
        result = step6_launch_locust.run()
    except Exception as exc:
        return _err(send_json, f"start_ui crashed: {exc}",
                    HTTPStatus.INTERNAL_SERVER_ERROR)
    _send(send_json, result, 200 if result.get("ok") else 502)


def _handle_start_headless(raw_text: str, send_json: Callable) -> None:
    """Headless mode — runs Locust without the web UI, writes a CSV +
    HTML report, and exits when the duration completes. This is what
    LR Pilot's run_full_locust_pipeline actually drives, because it's
    the only mode where the agent can definitively say "the test
    finished, here's the verdict".

    Body:
      vusers       — int, required (1..1000)
      spawn_rate   — int, optional (defaults to vusers, i.e. all-at-once)
      duration_sec — int, required (5..86400)
      host         — str, optional (defaults to http://localhost)
    """
    body = _read_json_body(raw_text)
    if not os.path.exists(locust_shared.FINAL_LOCUST_FILE):
        return _err(send_json,
                    "final_locust.py not found. Run generate_locust_script "
                    "(step 4) and validate_locust_script (step 5) first.",
                    HTTPStatus.CONFLICT)
    try:
        vusers       = int(body.get("vusers"))
        duration_sec = int(body.get("duration_sec"))
    except Exception:
        return _err(send_json,
                    "'vusers' and 'duration_sec' are required integers.")
    if not (1 <= vusers <= 1000):
        return _err(send_json, f"vusers must be 1..1000, got {vusers}.")
    if not (5 <= duration_sec <= 86_400):
        return _err(send_json,
                    f"duration_sec must be 5..86400, got {duration_sec}.")
    spawn_rate = int(body.get("spawn_rate") or vusers)
    if not (1 <= spawn_rate <= max(vusers, 1)):
        return _err(send_json,
                    f"spawn_rate must be 1..{vusers}, got {spawn_rate}.")
    host = (body.get("host") or "http://localhost").strip() or "http://localhost"

    # Refuse if anything is already running on the Locust port — the
    # PID file may be stale, but a real listener still wins.
    existing_pid = _running_locust_pid()
    if existing_pid:
        return _err(send_json,
                    f"A Locust process (pid={existing_pid}) is already "
                    f"running. Stop it with stop_locust_run first.",
                    HTTPStatus.CONFLICT)

    cmd = [
        sys.executable, "-m", "locust",
        "-f",          locust_shared.FINAL_LOCUST_FILE,
        "--host",      host,
        "--headless",
        "-u",          str(vusers),
        "-r",          str(spawn_rate),
        "-t",          f"{duration_sec}s",
        "--html",      HEADLESS_HTML_REPORT,
        "--csv",       HEADLESS_CSV_PREFIX,
        "--csv-full-history",
        "--loglevel",  "INFO",
    ]
    try:
        os.makedirs(locust_shared.OUTPUTS_DIR, exist_ok=True)
        stdout_fp = open(HEADLESS_STDOUT_LOG, "a", buffering=1, encoding="utf-8")
        stderr_fp = open(HEADLESS_STDERR_LOG, "a", buffering=1, encoding="utf-8")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        stdout_fp.write(f"\n===== {stamp} headless launch ({' '.join(cmd)}) =====\n")
        stderr_fp.write(f"\n===== {stamp} headless launch =====\n")
        stdout_fp.flush(); stderr_fp.flush()
        env = os.environ.copy()
        env.setdefault("PYTHONUNBUFFERED", "1")
        proc = subprocess.Popen(
            cmd, stdout=stdout_fp, stderr=stderr_fp, env=env,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                if os.name == "nt" else 0,
        )
        os.makedirs(locust_shared.WORKSPACE_DIR, exist_ok=True)
        open(locust_shared.LOCUST_PID_FILE, "w").write(str(proc.pid))
    except FileNotFoundError:
        return _err(send_json,
                    "Locust is not installed in this Python environment. "
                    "Run: pip install locust",
                    HTTPStatus.PRECONDITION_FAILED)
    except Exception as exc:
        return _err(send_json, f"Failed to launch headless Locust: {exc}",
                    HTTPStatus.INTERNAL_SERVER_ERROR)

    _send(send_json, {
        "ok":             True,
        "started":        True,
        "mode":           "headless",
        "pid":            proc.pid,
        "vusers":         vusers,
        "spawn_rate":     spawn_rate,
        "duration_sec":   duration_sec,
        "host":           host,
        "expected_done_after_sec": duration_sec + 10,
        "report_html":    HEADLESS_HTML_REPORT,
        "csv_prefix":     HEADLESS_CSV_PREFIX,
        "stdout_log":     HEADLESS_STDOUT_LOG,
        "stderr_log":     HEADLESS_STDERR_LOG,
        "command":        " ".join(cmd),
        "message":        (
            f"Headless Locust started (pid={proc.pid}, {vusers} "
            f"vusers, {duration_sec}s). Report will land at "
            f"{HEADLESS_HTML_REPORT}. Use get_locust_metrics to "
            f"watch progress, or get_locust_state to confirm completion."
        ),
    })


def _handle_stop(send_json: Callable) -> None:
    pid = _running_locust_pid()
    killed: list[int] = []
    if pid:
        if _terminate_pid(pid):
            killed.append(pid)
        try:
            os.remove(locust_shared.LOCUST_PID_FILE)
        except OSError:
            pass
    # Belt-and-braces: kill anything still listening on the Locust port.
    extra = list(step6_launch_locust._pids_on_locust_port())
    for p in extra:
        if p in killed:
            continue
        if _terminate_pid(p):
            killed.append(p)
    _send(send_json, {
        "ok":      True,
        "killed":  killed,
        "message": (
            f"Stopped {len(killed)} Locust process(es)."
            if killed else
            "No Locust process was running."
        ),
    })


def _handle_reset(send_json: Callable) -> None:
    """Wipe the Locust workspace + outputs and stop any running process."""
    _handle_stop(lambda *_a, **_k: None)        # ignore the inner payload
    paths_removed: list[str] = []
    for p in (
        locust_shared.STATE_FILE,
        locust_shared.CANDIDATES_FILE,
        locust_shared.LOW_CONFIDENCE_FILE,
        locust_shared.PARAMETERS_FILE,
        locust_shared.PRIMARY_HAR_FILE,
        locust_shared.FINAL_LOCUST_FILE,
        locust_shared.FINAL_MANIFEST_FILE,
        locust_shared.LOCUST_STDOUT_LOG,
        locust_shared.LOCUST_STDERR_LOG,
        HEADLESS_HTML_REPORT,
        HEADLESS_STDOUT_LOG,
        HEADLESS_STDERR_LOG,
    ):
        if os.path.exists(p):
            try:
                os.remove(p)
                paths_removed.append(p)
            except OSError:
                pass
    # Also wipe the param-files folder (full reset semantics).
    pf = locust_shared.PARAM_FILES_DIR
    if os.path.isdir(pf):
        try:
            shutil.rmtree(pf, ignore_errors=True)
            paths_removed.append(pf)
        except Exception:
            pass
    locust_shared.ensure_step_dirs()
    _send(send_json, {
        "ok":             True,
        "removed":        paths_removed,
        "removed_count":  len(paths_removed),
        "message":        f"Locust workspace reset ({len(paths_removed)} paths cleared).",
    })


# ── Public dispatch (mirrors lr_recorder.handlers shape) ─────────────────
def handle_get(path: str, send_json: Callable, raw_handler=None) -> bool:
    if path == "/lc/state":
        _handle_state(send_json); return True
    if path == "/lc/script_info":
        _handle_script_info(send_json); return True
    if path == "/lc/metrics":
        _handle_metrics(send_json); return True
    if path == "/lc/log_tail" or path.startswith("/lc/log_tail?"):
        query = {}
        if "?" in path:
            try:
                query = parse_qs(urlparse(path).query)
            except Exception:
                query = {}
        elif raw_handler is not None:
            try:
                query = parse_qs(urlparse(raw_handler.path).query)
            except Exception:
                query = {}
        _handle_log_tail(send_json, query); return True
    return False


def handle_post(path: str, raw_body_bytes: bytes, raw_body_text: str,
                send_json: Callable, raw_handler=None) -> bool:
    if path == "/lc/run_step":
        _handle_run_step(raw_body_text, send_json); return True
    if path == "/lc/start_ui":
        _handle_start_ui(send_json); return True
    if path == "/lc/start_headless":
        _handle_start_headless(raw_body_text, send_json); return True
    if path == "/lc/stop":
        _handle_stop(send_json); return True
    if path == "/lc/reset":
        _handle_reset(send_json); return True
    return False
