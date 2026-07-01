"""Smoke tests for polling-loop detection + emission (Case 6).

Background
----------
Many backend workflows model long-running operations (credit check,
order placement, payment authorisation) as: kick off the job, then
poll a status endpoint every ~1s until the response carries a terminal
value (Approved / Deferred / Error / Completed). VuGen records every
poll verbatim, but after the host filter only the FIRST call usually
survives in Action.c. A faithful replay needs to wrap that first call
in a polling loop with a save_param + lr_think_time + break-on-success
construction.

What this smoke locks in
------------------------
1.  Stage 3 detector emits a ``polling_loops`` row when a strictly-
    consecutive run of ≥3 same-(URL, method) snapshots has a JSON
    response leaf transitioning from in-progress (null / Pending) to
    a recognisable terminal value (Approved / Completed / etc.).
2.  Status-field heuristic prefers paths whose name matches a known
    status hint AND whose terminal value is non-numeric — so an ID
    like ``customerPAN: null -> 530693035`` doesn't outrank a real
    ``status: null -> "Approved"``.
3.  Runs of length 2 are rejected (could be a retry, not a poll).
4.  Non-consecutive same-URL calls are NOT fused into one loop (the
    user wanted strictly continuous sequences only).
5.  Stage 4 forwards user-edited ``success_terminals`` and
    ``max_iterations`` into ``allowed_vars.json``; rejects empty
    terminal lists (would loop forever).
6.  Stage 5 wraps the first recorded call in a ``for``-loop block:
    save_param_ex BEFORE the call, lr_think_time + strstr break AFTER,
    lr_exit on max-iter. Loop variables embed the polling_loop_id so
    two adjacent loops don't collide.

Run from the project root::

    python smoke_tests/_smoke_lr_polling_loops.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


_TESTS_RUN  = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ── Fixture builders ─────────────────────────────────────────────────────

def _polling_run_fixture(n_polls: int,
                         status_path_pending: str = "null",
                         status_path_terminal: str = "Approved",
                         interleave_other: bool = False,
                         order_step: int = 10) -> tuple[dict, dict]:
    """Build a synthetic parsed_action + snapshots_merged pair with a
    single polling-style run of ``n_polls`` consecutive same-URL
    snapshots. Returns (parsed_action_doc, snapshots_merged_doc).

    The status field lives at ``$.data.creditCheck[0].status``, which
    is the BlueMarble shape — deeply enough nested to also exercise
    the JSON walker."""
    URL = "https://example.com/api/orderStatus/12345"
    METHOD = "GET"

    snapshots: list[dict] = []
    requests: list[dict] = []

    # Order 1: a precursor "submit job" call so we have a real first
    # request_index to wrap. (The first poll call will be at
    # parsed_action index 1.)
    snapshots.append({
        "snapshot_id":  "t001",
        "order":        1,
        "source_file":  "t1.inf",
        "kept_body":    True,
        "request":  {"url": "https://example.com/api/submit",
                     "method": "POST", "headers": {}, "body": ""},
        "response": {"headers": {}, "body": '{"jobId":"12345"}'},
    })
    requests.append({
        "step_name":      "submit",
        "method":         "POST",
        "url":            "https://example.com/api/submit",
        "snap_token":     "1",
        "raw_span":       [0, 50],
        "headers":        {},
        "query":          "",
        "path":           "/api/submit",
        "body":           "",
        "body_kind":      "raw",
        "body_json":      None,
        "existing_params": [],
    })

    base_offset = 100
    # Use a generous order-step (10 by default) so we can wedge a break
    # snapshot at an order BETWEEN two polls without re-sorting them.
    for i in range(n_polls):
        order = (i + 1) * order_step  # polls at orders 10, 20, 30, …
        is_last = (i == n_polls - 1)
        if is_last:
            status_value = status_path_terminal
            body = json.dumps({
                "data": {"creditCheck": [{"status": status_value}]}
            })
        else:
            body = json.dumps({
                "data": {"creditCheck": [{"status": None}]}
            })
        snapshots.append({
            "snapshot_id":  f"t{order:03d}",
            "order":        order,
            "source_file":  f"t{order}.inf",
            "kept_body":    True,
            "request":  {"url": URL, "method": METHOD, "headers": {}, "body": ""},
            "response": {"headers": {"Content-Type": "application/json"},
                         "body": body},
        })
        # Only the FIRST poll request lands in parsed_action.requests —
        # this is the realistic "host filter dropped the rest" case
        # Stage 5 wraps in a loop. The other polls live only as
        # snapshots.
        if i == 0:
            requests.append({
                "step_name":      "orderStatus_12345",
                "method":         METHOD,
                "url":            URL,
                "snap_token":     str(order),
                "raw_span":       [base_offset, base_offset + 80],
                "headers":        {},
                "query":          "",
                "path":           "/api/orderStatus/12345",
                "body":           "",
                "body_kind":      "raw",
                "body_json":      None,
                "existing_params": [],
            })

        if interleave_other and i == 1:
            # Inject a different URL with an order BETWEEN this poll and
            # the next one (e.g. 25 between polls at order 20 and 30).
            # That breaks the consecutive-same-URL run in the time-
            # ordered scan — the detector must NOT lump them.
            snapshots.append({
                "snapshot_id":  "tBREAK",
                "order":        order + (order_step // 2),
                "source_file":  "tBREAK.inf",
                "kept_body":    True,
                "request":  {"url": "https://example.com/api/health",
                             "method": "GET", "headers": {}, "body": ""},
                "response": {"headers": {},
                             "body": '{"ok":true}'},
            })

    return ({"requests": requests, "auto_headers": []},
            {"snapshots": snapshots})


def _scratch_workspace(parsed_doc: dict, snap_doc: dict) -> str:
    """Materialise the docs in a fresh tmp dir and return its path."""
    tmp = tempfile.mkdtemp(prefix="lr_polling_smoke_")
    with open(os.path.join(tmp, "parsed_action.json"), "w", encoding="utf-8") as f:
        json.dump(parsed_doc, f)
    with open(os.path.join(tmp, "snapshots_merged.json"), "w", encoding="utf-8") as f:
        json.dump(snap_doc, f)
    return tmp


def _run_stage3(workspace: str) -> dict:
    """Run Stage 3 against the scratch workspace and return the parsed
    candidates.json document."""
    if "tools.loadrunner.steps.stage3_dependency_analysis" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage3_dependency_analysis"]
    from tools.loadrunner.steps import stage3_dependency_analysis as s3
    s3.PARSED_ACTION_FILE    = os.path.join(workspace, "parsed_action.json")
    s3.SNAPSHOTS_MERGED_FILE = os.path.join(workspace, "snapshots_merged.json")
    s3.CANDIDATES_FILE       = os.path.join(workspace, "candidates.json")
    s3.ensure_lr_dirs        = lambda: None
    s3.run()
    with open(s3.CANDIDATES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


# ── Detector tests ───────────────────────────────────────────────────────

def t_detector_finds_consecutive_polling_run() -> None:
    parsed, snap = _polling_run_fixture(n_polls=5)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)

    pls = cdoc.get("polling_loops") or []
    _assert(len(pls) == 1,
            "exactly one polling loop emitted for one run",
            f"got {len(pls)}")
    if not pls:
        return
    pl = pls[0]
    _assert(pl["id"].startswith("pl"),
            "polling_loop id is stamped (pl0001)",
            f"got id={pl.get('id')!r}")
    _assert(pl["poll_count"] == 5,
            "poll_count matches the snapshot run length",
            f"got poll_count={pl.get('poll_count')}")
    _assert(pl["first_request_index"] == 1,
            "first_request_index points to the first poll's parsed_action slot",
            f"got first_request_index={pl.get('first_request_index')}")
    _assert(pl["status_path"].endswith(".status"),
            "status_path ends in .status (real status field, not customerPAN)",
            f"got status_path={pl.get('status_path')!r}")
    _assert(pl["terminal_value"] == "Approved",
            "terminal_value picked up from the last response",
            f"got terminal_value={pl.get('terminal_value')!r}")
    _assert("Approved" in (pl.get("success_terminals") or []),
            "success_terminals seeded with terminal value",
            f"got success_terminals={pl.get('success_terminals')!r}")
    _assert(pl["max_iterations"] == 60,
            "max_iterations defaults to 60",
            f"got max_iterations={pl.get('max_iterations')}")


def t_detector_rejects_run_of_length_2() -> None:
    parsed, snap = _polling_run_fixture(n_polls=2)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)
    pls = cdoc.get("polling_loops") or []
    _assert(len(pls) == 0,
            "a run of length 2 is NOT promoted (could be a retry)",
            f"got {len(pls)} polling loop(s) — should be 0")


def t_detector_does_not_lump_non_consecutive_calls() -> None:
    parsed, snap = _polling_run_fixture(n_polls=4, interleave_other=True)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)
    pls = cdoc.get("polling_loops") or []
    # The break is order 1003 (way out of band), so the first two
    # polls live in their own group of size 2 (rejected) and the
    # remaining two also become a group of 2 (rejected). No polling
    # loops should be emitted because both halves are below the
    # ≥3 threshold once the unrelated URL breaks the sequence.
    _assert(len(pls) == 0,
            "non-consecutive same-URL calls are not fused into one loop",
            f"got {len(pls)} polling loop(s) — should be 0")


def t_detector_prefers_status_field_over_id_populate() -> None:
    """When multiple JSON paths transition from null → non-null on the
    last call, the picker prefers the one whose name matches a status
    hint AND whose terminal value is non-numeric. ``customerPAN:
    null -> 530693035`` should NEVER outrank
    ``creditCheck[0].status: null -> Approved``."""
    URL = "https://example.com/api/orderStatus/X"
    snapshots = [{
        "snapshot_id":  "t001", "order": 1, "source_file": "t1.inf",
        "kept_body":    True,
        "request":  {"url": "https://example.com/api/submit", "method": "POST",
                     "headers": {}, "body": ""},
        "response": {"headers": {}, "body": "{}"},
    }]
    requests = [{
        "step_name":      "submit", "method": "POST",
        "url":            "https://example.com/api/submit",
        "snap_token":     "1", "raw_span": [0, 50],
        "headers":        {}, "query": "", "path": "/api/submit",
        "body":           "", "body_kind": "raw", "body_json": None,
        "existing_params": [],
    }]
    for i in range(4):
        is_last = (i == 3)
        body_obj = {
            "data": {
                "customerPAN": (530693035 if is_last else None),
                "creditCheck": [{"status": ("Approved" if is_last else None)}],
            }
        }
        order = i + 2
        snapshots.append({
            "snapshot_id":  f"t{order:03d}", "order": order,
            "source_file":  f"t{order}.inf", "kept_body": True,
            "request":  {"url": URL, "method": "GET", "headers": {}, "body": ""},
            "response": {"headers": {}, "body": json.dumps(body_obj)},
        })
        if i == 0:
            requests.append({
                "step_name": "orderStatus", "method": "GET",
                "url": URL, "snap_token": str(order),
                "raw_span": [100, 200], "headers": {}, "query": "",
                "path": "/api/orderStatus/X",
                "body": "", "body_kind": "raw", "body_json": None,
                "existing_params": [],
            })
    ws = _scratch_workspace({"requests": requests, "auto_headers": []},
                             {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    pls = cdoc.get("polling_loops") or []
    _assert(len(pls) == 1,
            "exactly one polling loop emitted",
            f"got {len(pls)}")
    if pls:
        _assert(pls[0]["status_path"].endswith(".status"),
                "picker chose .status path, not .customerPAN",
                f"got status_path={pls[0].get('status_path')!r}")
        _assert(pls[0]["terminal_value"] == "Approved",
                "terminal value is the string status, not the numeric ID",
                f"got terminal_value={pls[0].get('terminal_value')!r}")


def t_detector_rejects_pure_id_populate() -> None:
    """A run where the ONLY null→non-null transition is a numeric ID
    being populated should NOT be promoted to a polling loop. Otherwise
    Stage 5 would wrap the call in an infinite-spin loop with no real
    success terminal."""
    URL = "https://example.com/api/getOrderId"
    snapshots = [{
        "snapshot_id":  "t001", "order": 1, "source_file": "t1.inf",
        "kept_body":    True,
        "request":  {"url": "https://example.com/api/seed", "method": "POST",
                     "headers": {}, "body": ""},
        "response": {"headers": {}, "body": "{}"},
    }]
    requests = [{
        "step_name":      "seed", "method": "POST",
        "url":            "https://example.com/api/seed",
        "snap_token":     "1", "raw_span": [0, 50],
        "headers":        {}, "query": "", "path": "/api/seed",
        "body":           "", "body_kind": "raw", "body_json": None,
        "existing_params": [],
    }]
    for i in range(4):
        is_last = (i == 3)
        body_obj = {"orderId": (123456789 if is_last else None)}
        order = i + 2
        snapshots.append({
            "snapshot_id":  f"t{order:03d}", "order": order,
            "source_file":  f"t{order}.inf", "kept_body": True,
            "request":  {"url": URL, "method": "GET", "headers": {}, "body": ""},
            "response": {"headers": {}, "body": json.dumps(body_obj)},
        })
        if i == 0:
            requests.append({
                "step_name": "getOrderId", "method": "GET",
                "url": URL, "snap_token": str(order),
                "raw_span": [100, 200], "headers": {}, "query": "",
                "path": "/api/getOrderId",
                "body": "", "body_kind": "raw", "body_json": None,
                "existing_params": [],
            })
    ws = _scratch_workspace({"requests": requests, "auto_headers": []},
                             {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    pls = cdoc.get("polling_loops") or []
    _assert(len(pls) == 0,
            "pure numeric ID populate is not promoted to a polling loop",
            f"got {len(pls)} — should be 0")


# ── Stage 4 forwarding tests ─────────────────────────────────────────────

def t_stage4_forwards_polling_loop_with_user_edits() -> None:
    parsed, snap = _polling_run_fixture(n_polls=4)
    ws = _scratch_workspace(parsed, snap)
    _run_stage3(ws)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE  = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE     = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE   = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs      = lambda: None

    with open(s4.CANDIDATES_FILE, "r", encoding="utf-8") as f:
        cdoc = json.load(f)
    pls = cdoc.get("polling_loops") or []
    _assert(len(pls) == 1, "Stage 3 produced 1 polling loop for Stage 4",
            f"got {len(pls)}")
    if not pls:
        return
    pid = pls[0]["id"]

    result = s4.save_allowed_vars(
        selections=[],
        polling_loop_selections=[{
            "polling_loop_id":   pid,
            "success_terminals": ["Approved", "Deferred"],
            "max_iterations":    30,
            "interval_seconds":  2,
        }],
    )
    _assert(bool(result.get("ok")),
            "stage4.save_allowed_vars succeeded",
            f"got result={result!r}")

    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    out = av.get("polling_loops") or []
    _assert(len(out) == 1, "allowed_vars.polling_loops has the row",
            f"got {len(out)}")
    if not out:
        return
    p = out[0]
    _assert(p["polling_loop_id"] == pid,
            "polling_loop_id round-trips",
            f"got {p.get('polling_loop_id')!r}")
    _assert(p["success_terminals"] == ["Approved", "Deferred"],
            "user-edited success_terminals forwarded verbatim",
            f"got {p.get('success_terminals')!r}")
    _assert(p["max_iterations"] == 30,
            "user-edited max_iterations forwarded",
            f"got {p.get('max_iterations')}")
    _assert(p["interval_seconds"] == 2.0,
            "user-edited interval_seconds forwarded (as float)",
            f"got {p.get('interval_seconds')}")
    _assert(p["param_name"].startswith("poll_status_"),
            "param_name is auto-suggested",
            f"got {p.get('param_name')!r}")


def t_stage4_rejects_empty_terminals() -> None:
    parsed, snap = _polling_run_fixture(n_polls=4)
    ws = _scratch_workspace(parsed, snap)
    _run_stage3(ws)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE  = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE     = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE   = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs      = lambda: None
    with open(s4.CANDIDATES_FILE, "r", encoding="utf-8") as f:
        cdoc = json.load(f)
    pid = (cdoc.get("polling_loops") or [{}])[0].get("id")
    result = s4.save_allowed_vars(
        selections=[],
        polling_loop_selections=[{
            "polling_loop_id":   pid,
            "success_terminals": [],          # <-- empty list
            "max_iterations":    30,
        }],
    )
    _assert(bool(result.get("ok")),
            "save_allowed_vars still returns ok=True (warning, not error)",
            f"got result={result!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    _assert((av.get("polling_loops") or []) == [],
            "row with empty success_terminals is rejected (would loop forever)",
            f"got {av.get('polling_loops')!r}")
    warnings = (result.get("details") or {}).get("warnings") or []
    _assert(any("success terminal" in w.lower() for w in warnings),
            "rejection reason surfaces in warnings",
            f"got warnings={warnings!r}")


# ── Stage 5 emission tests ───────────────────────────────────────────────

def t_stage5_wraps_call_in_for_loop() -> None:
    parsed, snap = _polling_run_fixture(n_polls=5)
    ws = _scratch_workspace(parsed, snap)
    _run_stage3(ws)

    # Build a tiny synthetic Action.c whose raw_span [100..180] points
    # at a single web_url call. The polling preamble inserts BEFORE
    # this span, the postlude AFTER.
    action_c = (
        "Action() {\n"
        "    web_url(\"submit\",\n"
        "        \"URL=https://example.com/api/submit\",\n"
        "        LAST);\n"                                # ~spans 0..70
        "    web_url(\"orderStatus_12345\",\n"
        "        \"URL=https://example.com/api/orderStatus/12345\",\n"
        "        LAST);\n"
        "    return 0;\n"
        "}\n"
    )
    # Find the actual byte range of the orderStatus call.
    needle = "    web_url(\"orderStatus_12345\","
    span_start = action_c.find(needle)
    span_end_exclusive = action_c.find("LAST);", span_start) + len("LAST);")
    span_end_inclusive = span_end_exclusive - 1
    parsed["requests"][1]["raw_span"] = [span_start, span_end_inclusive]
    with open(os.path.join(ws, "parsed_action.json"), "w", encoding="utf-8") as f:
        json.dump(parsed, f)
    with open(os.path.join(ws, "Action.c"), "w", encoding="utf-8") as f:
        f.write(action_c)
    with open(os.path.join(ws, "Action.filtered.c"), "w", encoding="utf-8") as f:
        f.write(action_c)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE  = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE     = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE   = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs      = lambda: None
    with open(s4.CANDIDATES_FILE, "r", encoding="utf-8") as f:
        cdoc = json.load(f)
    pid = (cdoc.get("polling_loops") or [{}])[0].get("id")
    s4.save_allowed_vars(
        selections=[],
        polling_loop_selections=[{
            "polling_loop_id":   pid,
            "success_terminals": ["Approved", "Deferred"],
            "max_iterations":    25,
            "interval_seconds":  1,
        }],
    )

    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply as s5
    lr_shared.ACTION_FILE          = os.path.join(ws, "Action.c")
    lr_shared.ACTION_FILTERED_FILE = os.path.join(ws, "Action.filtered.c")
    s5.ACTION_FILTERED_FILE        = lr_shared.ACTION_FILTERED_FILE
    s5.ALLOWED_VARS_FILE   = s4.ALLOWED_VARS_FILE
    s5.PARSED_ACTION_FILE  = s4.PARSED_ACTION_FILE
    outputs = os.path.join(ws, "outputs")
    os.makedirs(outputs, exist_ok=True)
    s5.LR_OUTPUTS              = outputs
    s5.ACTION_CORRELATED_FILE  = os.path.join(outputs, "Action_correlated.c")
    s5.ACTION_DIFF_FILE        = os.path.join(outputs, "Action_correlated.diff")
    s5.LR_MANIFEST_FILE        = os.path.join(outputs, "loadrunner.manifest.json")
    s5.LR_EXPORT_ZIP           = os.path.join(outputs, "loadrunner_export.zip")
    s5.ensure_lr_dirs          = lambda: None

    result = s5.run()
    _assert(bool(result.get("ok")),
            "stage5.run succeeded with one polling loop",
            f"got result={result!r}")

    with open(s5.ACTION_CORRELATED_FILE, "r", encoding="utf-8", errors="replace") as f:
        out = f.read()

    _assert("/* === PerfStudio polling loop:" in out,
            "polling preamble comment emitted",
            "preamble marker not found")
    _assert("/* === END polling loop:" in out,
            "polling postlude comment emitted",
            "postlude marker not found")
    _assert("for (__ps_pi_" in out,
            "for-loop with polling-id-suffixed counter emitted",
            "for-loop not found")
    _assert("__ps_pi_" in out and " < 25;" in out,
            "max_iterations 25 reflected in for-loop bound",
            "loop bound 25 not found")
    _assert("if (__ps_pi_" in out and "> 0) lr_think_time(1);" in out,
            "lr_think_time guarded by iteration index (skip on iter 0)",
            "lr_think_time guard not found")
    _assert("web_reg_save_param_ex(" in out,
            "web_reg_save_param_ex emitted inside loop body",
            "save_param_ex not found")
    # The emitter escapes the quote in the JSON key so the C string
    # literal stays valid: "LB=\"status\":" — match the post-escape form.
    _assert('"LB=\\"status\\":"' in out,
            "left boundary uses status JSON key (with escaped quotes)",
            f"LB not found")
    _assert('strstr(__ps_ps_' in out and 'Approved' in out,
            "strstr break check for 'Approved' terminal emitted",
            "Approved strstr break not found")
    _assert('Deferred' in out,
            "second terminal 'Deferred' included as separate strstr break",
            "Deferred not found")
    _assert("lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL);" in out,
            "post-loop fail-safe lr_exit emitted",
            "lr_exit not found")
    # The original recorded call must still be inside the wrapped block.
    pre_idx = out.find("PerfStudio polling loop")
    post_idx = out.find("END polling loop")
    _assert(pre_idx != -1 and post_idx != -1 and pre_idx < post_idx,
            "preamble appears before postlude in the output",
            f"pre_idx={pre_idx} post_idx={post_idx}")
    if pre_idx != -1 and post_idx != -1:
        block = out[pre_idx:post_idx]
        _assert("orderStatus_12345" in block,
                "the original recorded call sits inside the wrap",
                "recorded call name not found inside the wrapped block")

    manifest_path = s5.LR_MANIFEST_FILE
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    _assert(manifest.get("polling_loop_count") == 1,
            "manifest.polling_loop_count == 1",
            f"got {manifest.get('polling_loop_count')}")
    pl_entries = manifest.get("polling_loops") or []
    _assert(len(pl_entries) == 1 and pl_entries[0]["polling_loop_id"] == pid,
            "manifest.polling_loops has the same id",
            f"got {pl_entries!r}")


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("detector finds consecutive run",                   t_detector_finds_consecutive_polling_run),
    ("detector rejects run of length 2",                  t_detector_rejects_run_of_length_2),
    ("detector does not lump non-consecutive calls",      t_detector_does_not_lump_non_consecutive_calls),
    ("detector prefers status field over ID populate",    t_detector_prefers_status_field_over_id_populate),
    ("detector rejects pure ID-populate",                 t_detector_rejects_pure_id_populate),
    ("stage4 forwards polling loop with user edits",      t_stage4_forwards_polling_loop_with_user_edits),
    ("stage4 rejects empty success_terminals",            t_stage4_rejects_empty_terminals),
    ("stage5 wraps call in for-loop block",               t_stage5_wraps_call_in_for_loop),
]


def main() -> int:
    print(f"== LR polling-loop smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
