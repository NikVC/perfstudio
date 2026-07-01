"""Smoke tests for concurrent-group detection + emission (Case 7).

Background
----------
A browser waterfall typically shows one anchor request (the user's click
or form submit) followed by a burst of resource fetches that the browser
fires in parallel up to its connection-pool limit. Replaying that burst
sequentially in LoadRunner inflates the elapsed time and misrepresents
the load profile on the server.

LoadRunner provides ``web_concurrent_start(NULL); ... web_concurrent_end(NULL);``
to mirror that behaviour. This smoke locks in:

1.  Stage 3 detector emits a ``concurrent_groups`` row when:
       - >= 3 contiguous-by-recording-order requests have overlapping
         start/end timestamps,
       - mutual overlap is at least the noise threshold,
       - they don't intersect a polling-loop range.
2.  Producer/consumer dependencies inside a window split it into waves
    so a request that depends on an in-window producer never ends up in
    the same concurrent block as the producer.
3.  Polling-loop members are excluded automatically.
4.  Stage 4 forwards every detected group by default (auto-accept UX),
    and honours an explicit ``accept=False`` toggle to opt out.
5.  Stage 5 wraps each accepted group with web_concurrent_start /
    web_concurrent_end at the correct insertion points (before the
    first request, after the last request) and lists the wrapped
    groups in the manifest.

Run from the project root::

    python smoke_tests/_smoke_lr_concurrency.py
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


_TESTS_RUN = 0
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


def _snap(order: int, snapshot_id: str, url: str, started_ms: int,
          duration_ms: int, body: str = "") -> dict:
    """Build a synthetic snapshot record with a timing block, matching
    the shape Stage 1 produces for snapshots_merged.json."""
    return {
        "snapshot_id":  snapshot_id,
        "order":        order,
        "source_file":  f"{snapshot_id}.inf",
        "kept_body":    bool(body),
        "request":  {
            "url": url,
            "method": "GET",
            "host": "example.com",
            "headers": {},
            "body": "",
        },
        "response": {
            "status_code": 200,
            "headers": {"Content-Type": "application/json"},
            "body": body,
        },
        "timing": {
            "started_ts_ms": started_ms,
            "duration_ms":   duration_ms,
        },
    }


def _req(idx: int, url: str, span_start: int, span_end: int) -> dict:
    return {
        "step_name":      f"req_{idx}",
        "method":         "GET",
        "url":            url,
        "snap_token":     str(idx + 1),
        "raw_span":       [span_start, span_end],
        "headers":        {},
        "query":          "",
        "path":           f"/r/{idx}",
        "body":           "",
        "body_kind":      "raw",
        "body_json":      None,
        "existing_params": [],
    }


def _scratch_workspace(parsed_doc: dict, snap_doc: dict) -> str:
    tmp = tempfile.mkdtemp(prefix="lr_concurrent_smoke_")
    with open(os.path.join(tmp, "parsed_action.json"), "w", encoding="utf-8") as f:
        json.dump(parsed_doc, f)
    with open(os.path.join(tmp, "snapshots_merged.json"), "w", encoding="utf-8") as f:
        json.dump(snap_doc, f)
    return tmp


def _run_stage3(workspace: str) -> dict:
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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _burst_fixture(n: int, overlap_ms: int = 200,
                   include_anchor: bool = True) -> tuple[dict, dict]:
    """Build a fixture with one anchor request followed by ``n`` parallel
    requests that all overlap by at least ``overlap_ms``."""
    snapshots: list[dict] = []
    requests: list[dict] = []
    base_url = "https://example.com/static/"
    span_offset = 200

    if include_anchor:
        snapshots.append(_snap(
            order=1, snapshot_id="t1",
            url="https://example.com/page",
            started_ms=1_000_000, duration_ms=120,
            body=""))
        requests.append(_req(0, "https://example.com/page", 0, 80))
        anchor_offset = 100
    else:
        anchor_offset = 0

    base_started = 1_000_500
    for i in range(n):
        started = base_started + i * 5
        duration = max(overlap_ms + 50, 200)
        sid = f"t{i + 2}"
        url = f"{base_url}r{i}.png"
        snapshots.append(_snap(
            order=i + 2, snapshot_id=sid, url=url,
            started_ms=started, duration_ms=duration))
        sstart = anchor_offset + i * span_offset
        send = sstart + 80
        requests.append(_req(i + 1, url, sstart, send))

    return ({"requests": requests, "auto_headers": []},
            {"snapshots": snapshots})


# ---------------------------------------------------------------------------
# Detector tests
# ---------------------------------------------------------------------------

def t_detector_finds_overlap_burst() -> None:
    parsed, snap = _burst_fixture(n=4)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)

    cgs = cdoc.get("concurrent_groups") or []
    _assert(len(cgs) == 1,
            "exactly one concurrent group emitted for a 4-request burst",
            f"got {len(cgs)}: {cgs!r}")
    if not cgs:
        return
    g = cgs[0]
    _assert(g["id"].startswith("cg"),
            "concurrent_group id is stamped (cg0001)",
            f"got id={g.get('id')!r}")
    _assert(sorted(g["request_indexes"]) == [1, 2, 3, 4],
            "request_indexes covers the four parallel calls (anchor at 0 excluded)",
            f"got {g.get('request_indexes')!r}")
    _assert(g["size"] == 4,
            "size matches request_indexes length",
            f"got size={g.get('size')}")
    _assert(g["had_dependency_split"] is False,
            "no producer/consumer pairs in the burst -> no split",
            f"got had_dependency_split={g.get('had_dependency_split')}")

    # ── Evidence chain (the proof users asked for) ───────────────────
    # Each group must carry a per-request waterfall + window envelope +
    # pairwise overlap stats. Without these the UI's "Why?" panel and
    # the export bundle's concurrent_groups_evidence.json have nothing
    # to show, and the user can't audit our parallel-grouping decisions.
    win = g.get("window") or {}
    _assert(isinstance(win.get("started_ts_ms"), int)
            and isinstance(win.get("end_ts_ms"), int),
            "group carries a window {started_ts_ms, end_ts_ms}",
            f"got window={win!r}")
    _assert(win.get("span_ms") == g.get("span_ms"),
            "window.span_ms agrees with group.span_ms",
            f"window={win!r} group_span={g.get('span_ms')}")
    members = g.get("members") or []
    _assert(len(members) == 4,
            "members[] carries one entry per parallel request",
            f"got {len(members)}: {[m.get('step_name') for m in members]!r}")
    if members:
        m0 = members[0]
        for k in ("request_index", "started_ts_ms",
                  "duration_ms", "end_ts_ms", "started_offset_ms",
                  "step_name", "url"):
            _assert(k in m0,
                    f"member exposes {k} (waterfall column)",
                    f"got keys={sorted(m0)!r}")
        _assert(all(m.get("started_offset_ms", -1) >= 0 for m in members),
                "every member's started_offset_ms is >= 0 "
                "(window is anchored at the earliest start)")
        _assert(all(m.get("duration_ms", 0) > 0 for m in members),
                "every member has a positive duration_ms",
                f"durations={[m.get('duration_ms') for m in members]!r}")
    _assert(isinstance(g.get("min_overlap_ms"), int)
            and g["min_overlap_ms"] > 0,
            "min_overlap_ms surfaces the smallest pairwise overlap "
            "(>0 -> wrap is provably safe)",
            f"got min_overlap_ms={g.get('min_overlap_ms')!r}")
    _assert(g.get("max_overlap_ms", 0) >= g.get("min_overlap_ms", 0),
            "max_overlap_ms >= min_overlap_ms",
            f"got min={g.get('min_overlap_ms')} max={g.get('max_overlap_ms')}")


def t_detector_skips_non_overlapping_sequence() -> None:
    snapshots = []
    requests = []
    started = 1_000_000
    for i in range(4):
        snapshots.append(_snap(
            order=i + 1, snapshot_id=f"t{i + 1}",
            url=f"https://example.com/seq{i}",
            started_ms=started, duration_ms=50))
        requests.append(_req(i, f"https://example.com/seq{i}",
                             i * 200, i * 200 + 80))
        started += 200
    ws = _scratch_workspace(
        {"requests": requests, "auto_headers": []},
        {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    _assert((cdoc.get("concurrent_groups") or []) == [],
            "purely sequential calls do not produce a concurrent group",
            f"got {cdoc.get('concurrent_groups')!r}")


def t_detector_rejects_window_below_min_group_size() -> None:
    parsed, snap = _burst_fixture(n=2)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)
    _assert((cdoc.get("concurrent_groups") or []) == [],
            "a 2-request overlap is below the 3-request minimum group size",
            f"got {cdoc.get('concurrent_groups')!r}")


def t_detector_skips_when_timing_missing() -> None:
    parsed, snap = _burst_fixture(n=4)
    for s in snap["snapshots"]:
        s.pop("timing", None)
    ws = _scratch_workspace(parsed, snap)
    cdoc = _run_stage3(ws)
    _assert((cdoc.get("concurrent_groups") or []) == [],
            "no timing data -> detector silently no-ops",
            f"got {cdoc.get('concurrent_groups')!r}")


def t_detector_dependency_aware_wave_split() -> None:
    """All four parallel requests R2..R5 share a real time window
    (mutual overlap ≥ 50 ms — i.e. they would survive the clique trim
    on time-overlap grounds alone). HOWEVER the candidate DAG carries
    R2 → R5 (R2's body produces a token that R5 consumes in its URL),
    which means we MUST NOT wrap them together: at replay time R5
    would race R2 even though the recording captured them concurrent.

    Expected split:
      • wave 0 = {R2, R3, R4} — no in-window dependency, safe to wrap
      • wave 1 = {R5}        — depends on R2; below min group size so
                                it drops out and stays sequential.
    """
    snapshots = []
    requests = []
    snapshots.append(_snap(
        order=1, snapshot_id="t1", url="https://example.com/anchor",
        started_ms=1_000_000, duration_ms=100))
    requests.append(_req(0, "https://example.com/anchor", 0, 80))

    # All four overlap heavily — clique trim keeps {R2..R5} intact;
    # Pass 4 then has to use the dependency DAG to break R5 out.
    snapshots.append(_snap(
        order=2, snapshot_id="t2", url="https://example.com/r2",
        started_ms=1_000_120, duration_ms=400,
        body=json.dumps({"token": "ABC123XYZ"})))
    snapshots.append(_snap(
        order=3, snapshot_id="t3", url="https://example.com/r3",
        started_ms=1_000_125, duration_ms=400))
    snapshots.append(_snap(
        order=4, snapshot_id="t4", url="https://example.com/r4",
        started_ms=1_000_130, duration_ms=500))
    snapshots.append(_snap(
        order=5, snapshot_id="t5",
        url="https://example.com/r5?token=ABC123XYZ",
        started_ms=1_000_140, duration_ms=400))

    requests.append(_req(1, "https://example.com/r2", 100, 180))
    requests.append(_req(2, "https://example.com/r3", 200, 280))
    requests.append(_req(3, "https://example.com/r4", 300, 380))
    requests.append({
        "step_name":      "req_4",
        "method":         "GET",
        "url":            "https://example.com/r5?token=ABC123XYZ",
        "snap_token":     "5",
        "raw_span":       [400, 500],
        "headers":        {},
        "query":          "token=ABC123XYZ",
        "path":           "/r5",
        "body":           "",
        "body_kind":      "raw",
        "body_json":      None,
        "existing_params": [],
    })

    ws = _scratch_workspace(
        {"requests": requests, "auto_headers": []},
        {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    cgs = cdoc.get("concurrent_groups") or []

    _assert(len(cgs) == 1,
            "after wave split, exactly one concurrent group survives",
            f"got {len(cgs)}: {[g.get('request_indexes') for g in cgs]}")
    if not cgs:
        return
    g = cgs[0]
    _assert(sorted(g["request_indexes"]) == [1, 2, 3],
            "wave 0 contains R2..R4 - the dependent R5 was split into "
            "wave 1 (which is below min group size, so it drops out)",
            f"got request_indexes={g.get('request_indexes')!r}")
    _assert(bool(g.get("had_dependency_split")),
            "had_dependency_split flag set when wave split actually occurred",
            f"got had_dependency_split={g.get('had_dependency_split')}")


def t_detector_excludes_polling_loop_members() -> None:
    """A 5-call polling run that happens to overlap (e.g. fast polling
    interval) must not be promoted to a concurrent group: that would
    collide with Stage 5's polling-loop wrap."""
    snapshots = []
    requests = []
    snapshots.append(_snap(
        order=1, snapshot_id="t1", url="https://example.com/submit",
        started_ms=1_000_000, duration_ms=80,
        body='{"jobId": "abc"}'))
    requests.append(_req(0, "https://example.com/submit", 0, 80))

    poll_url = "https://example.com/poll"
    for i in range(5):
        is_last = (i == 4)
        body = json.dumps({"data": {"creditCheck": [{
            "status": "Approved" if is_last else None,
        }]}})
        snapshots.append(_snap(
            order=i + 2, snapshot_id=f"t{i + 2}",
            url=poll_url,
            started_ms=1_000_100 + i * 50, duration_ms=200,
            body=body))
        if i == 0:
            requests.append(_req(1, poll_url, 100, 180))

    ws = _scratch_workspace(
        {"requests": requests, "auto_headers": []},
        {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    pls = cdoc.get("polling_loops") or []
    cgs = cdoc.get("concurrent_groups") or []
    _assert(len(pls) == 1,
            "polling-loop detector recognises the run",
            f"got {len(pls)}")
    _assert(len(cgs) == 0,
            "concurrent-group detector excludes polling-loop members",
            f"got cgs={cgs!r}")


def t_detector_rejects_transitive_overlap_chain() -> None:
    """User's reported scenario (screenshot, June 2026):
        R1: 0..293 ms
        R2: 15..965 ms
        R3: 929..1186 ms
    R1↔R2 overlap by 278 ms; R2↔R3 overlap by 36 ms; **R1 and R3
    do NOT overlap at all** (R1 finishes 636 ms before R3 begins).

    Pre-fix behaviour: the detector saw "max pairwise overlap = 278 ms,
    that's ≥ 50 ms threshold, ship it!" and bundled all three into one
    concurrent group. The waterfall evidence even showed ``min 0 ms``
    while the same panel claimed "the wrap is safe" — logically
    inconsistent, and dangerous if R1 produces a value R3 depends on
    (auto-correlator may not have surfaced the candidate yet).

    Post-fix behaviour: Pass 3 trims windows to the largest mutual-
    overlap clique. Here the only valid clique is {R1, R2} (size 2),
    which is below ``_CONCUR_MIN_GROUP_SIZE``, so NO group is emitted.
    R1, R2, R3 stay sequential — exactly what the recorded trace did.
    """
    snapshots = []
    requests = []
    # R1 — short request, finishes quickly.
    snapshots.append(_snap(
        order=1, snapshot_id="t1",
        url="https://example.com/get_user",
        started_ms=1_000_000, duration_ms=293))
    requests.append(_req(0, "https://example.com/get_user", 0, 80))
    # R2 — long request, overlaps R1 for 278 ms but extends past R1.
    snapshots.append(_snap(
        order=2, snapshot_id="t2",
        url="https://example.com/get_long",
        started_ms=1_000_015, duration_ms=950))
    requests.append(_req(1, "https://example.com/get_long", 100, 180))
    # R3 — fires AFTER R1 has already ended; only barely catches R2.
    snapshots.append(_snap(
        order=3, snapshot_id="t3",
        url="https://example.com/get_policy",
        started_ms=1_000_929, duration_ms=257))
    requests.append(_req(2, "https://example.com/get_policy", 200, 280))

    ws = _scratch_workspace(
        {"requests": requests, "auto_headers": []},
        {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    cgs = cdoc.get("concurrent_groups") or []
    _assert(cgs == [],
            "transitive-overlap chain (1↔2↔3 but 1↮3) does NOT form "
            "a concurrent group — wrapping it would race R1 against "
            "R3 even though they ran sequentially during recording",
            f"got cgs={cgs!r}")


def t_detector_trims_loose_window_to_clique() -> None:
    """4 requests where {A, B, C, D} would-have grouped under the old
    detector (because at least one pair overlaps by ≥ 50 ms) but D
    doesn't overlap A. Expected: trim to the largest mutual-overlap
    clique {A, B, C} (size 3 ≥ min group size) and ship that. D stays
    sequential.

    Layout (ms):
        A: 0..400
        B: 100..500
        C: 200..600
        D: 500..900   ← overlaps C but NOT A or B
    """
    snapshots = []
    requests = []
    # Index 0 is the anchor (sequential, never wrapped).
    snapshots.append(_snap(
        order=1, snapshot_id="t0", url="https://example.com/anchor",
        started_ms=1_000_000, duration_ms=80))
    requests.append(_req(0, "https://example.com/anchor", 0, 80))
    layout = [
        ("a", 1_000_100, 400),
        ("b", 1_000_200, 400),
        ("c", 1_000_300, 400),
        ("d", 1_000_600, 400),
    ]
    for i, (tag, started, dur) in enumerate(layout):
        url = f"https://example.com/{tag}"
        snapshots.append(_snap(
            order=i + 2, snapshot_id=f"t{i+1}",
            url=url, started_ms=started, duration_ms=dur))
        sstart = 100 + i * 100
        requests.append(_req(i + 1, url, sstart, sstart + 80))

    ws = _scratch_workspace(
        {"requests": requests, "auto_headers": []},
        {"snapshots": snapshots})
    cdoc = _run_stage3(ws)
    cgs = cdoc.get("concurrent_groups") or []

    _assert(len(cgs) == 1,
            "loose 4-request window trims to one valid clique",
            f"got {len(cgs)} group(s): {cgs!r}")
    if not cgs:
        return
    g = cgs[0]
    _assert(sorted(g["request_indexes"]) == [1, 2, 3],
            "clique is {A, B, C} (D excluded — does not overlap A or B)",
            f"got request_indexes={g.get('request_indexes')!r}")
    _assert(g.get("min_overlap_ms", 0) >= 50,
            "trimmed clique satisfies the ≥50 ms mutual-overlap floor",
            f"got min_overlap_ms={g.get('min_overlap_ms')}")


# ---------------------------------------------------------------------------
# Stage 4 + Stage 5
# ---------------------------------------------------------------------------

def t_stage4_auto_accepts_when_no_explicit_selection() -> None:
    parsed, snap = _burst_fixture(n=4)
    ws = _scratch_workspace(parsed, snap)
    _run_stage3(ws)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE  = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE     = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE   = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs      = lambda: None

    result = s4.save_allowed_vars(selections=[])
    _assert(bool(result.get("ok")),
            "save_allowed_vars succeeds with no explicit selections",
            f"got {result!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    cgs = av.get("concurrent_groups") or []
    _assert(len(cgs) == 1,
            "concurrent_group_selections=None -> auto-accept all detected",
            f"got {len(cgs)}: {cgs!r}")
    if cgs:
        cg0 = cgs[0]
        _assert(len(cg0.get("members") or []) == 4,
                "Stage 4 forwards members[] (waterfall) into allowed_vars.json",
                f"got members={cg0.get('members')!r}")
        _assert(isinstance(cg0.get("min_overlap_ms"), int)
                and cg0["min_overlap_ms"] > 0,
                "Stage 4 forwards min_overlap_ms (proof-strength signal)",
                f"got min_overlap_ms={cg0.get('min_overlap_ms')!r}")
        _assert((cg0.get("window") or {}).get("span_ms") == cg0.get("span_ms"),
                "Stage 4 forwards window envelope (waterfall axis)",
                f"got window={cg0.get('window')!r}")


def t_stage4_ui_shape_explicit_accept_true_keeps_group() -> None:
    """The UI sends one row per detected group with ``accept: true|false``
    (instead of relying on the auto-pull fallback that fires when the key
    is omitted). Locks in that explicit accept=True still wraps the group."""
    parsed, snap = _burst_fixture(n=4)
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
    cgid = (cdoc.get("concurrent_groups") or [{}])[0].get("id")
    result = s4.save_allowed_vars(
        selections=[],
        concurrent_group_selections=[
            {"concurrent_group_id": cgid, "accept": True},
        ],
    )
    _assert(bool(result.get("ok")),
            "save_allowed_vars succeeds with UI-style explicit accept=True row",
            f"got {result!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    cgs = av.get("concurrent_groups") or []
    _assert(len(cgs) == 1 and cgs[0]["concurrent_group_id"] == cgid,
            "explicit accept=True row keeps the group in allowed_vars",
            f"got {cgs!r}")


def t_stage4_honors_explicit_opt_out() -> None:
    parsed, snap = _burst_fixture(n=4)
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
    cgid = (cdoc.get("concurrent_groups") or [{}])[0].get("id")
    result = s4.save_allowed_vars(
        selections=[],
        concurrent_group_selections=[
            {"concurrent_group_id": cgid, "accept": False},
        ],
    )
    _assert(bool(result.get("ok")),
            "save_allowed_vars succeeds with explicit opt-out",
            f"got {result!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    _assert((av.get("concurrent_groups") or []) == [],
            "accept=False removes the group from allowed_vars",
            f"got {av.get('concurrent_groups')!r}")


def t_stage5_wraps_burst_in_concurrent_block() -> None:
    parsed, snap = _burst_fixture(n=4)

    action_c_lines = ["Action() {\n"]
    new_spans: list[tuple[int, int]] = []
    cursor = len(action_c_lines[0])
    for r in parsed["requests"]:
        line = (
            f"    web_url(\"{r['step_name']}\",\n"
            f"        \"URL={r['url']}\",\n"
            f"        LAST);\n"
        )
        span_start = cursor + line.find("web_url(")
        span_end_inclusive = cursor + len(line) - 2  # before final \n
        new_spans.append((span_start, span_end_inclusive))
        action_c_lines.append(line)
        cursor += len(line)
    action_c_lines.append("    return 0;\n")
    action_c_lines.append("}\n")
    action_c = "".join(action_c_lines)

    for r, (s_start, s_end) in zip(parsed["requests"], new_spans):
        r["raw_span"] = [s_start, s_end]

    ws = _scratch_workspace(parsed, snap)
    with open(os.path.join(ws, "Action.c"), "w", encoding="utf-8") as f:
        f.write(action_c)
    with open(os.path.join(ws, "Action.filtered.c"), "w", encoding="utf-8") as f:
        f.write(action_c)

    _run_stage3(ws)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE  = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE     = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE   = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs      = lambda: None
    s4.save_allowed_vars(selections=[])

    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply as s5
    lr_shared.ACTION_FILE          = os.path.join(ws, "Action.c")
    lr_shared.ACTION_FILTERED_FILE = os.path.join(ws, "Action.filtered.c")
    s5.ACTION_FILTERED_FILE        = lr_shared.ACTION_FILTERED_FILE
    s5.ALLOWED_VARS_FILE  = s4.ALLOWED_VARS_FILE
    s5.PARSED_ACTION_FILE = s4.PARSED_ACTION_FILE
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
            "stage5.run succeeded with one concurrent group",
            f"got result={result!r}")

    with open(s5.ACTION_CORRELATED_FILE, "r", encoding="utf-8") as f:
        out = f.read()

    _assert("web_concurrent_start(NULL);" in out,
            "web_concurrent_start emitted",
            "marker not found in output")
    _assert("web_concurrent_end(NULL);" in out,
            "web_concurrent_end emitted",
            "marker not found in output")

    start_idx = out.find("web_concurrent_start(NULL);")
    end_idx   = out.find("web_concurrent_end(NULL);")
    _assert(start_idx != -1 and end_idx != -1 and start_idx < end_idx,
            "start marker precedes end marker in the output",
            f"start={start_idx} end={end_idx}")
    if start_idx != -1 and end_idx != -1:
        block = out[start_idx:end_idx]
        for i in range(1, 5):
            _assert(f"req_{i}" in block,
                    f"request req_{i} sits inside the wrapped block",
                    f"req_{i} not found inside concurrent block")
        _assert("req_0" not in block,
                "anchor req_0 stays OUTSIDE the wrapped block",
                "anchor leaked into concurrent block")

    manifest_path = s5.LR_MANIFEST_FILE
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    _assert(manifest.get("concurrent_group_count") == 1,
            "manifest.concurrent_group_count == 1",
            f"got {manifest.get('concurrent_group_count')}")
    cg_entries = manifest.get("concurrent_groups") or []
    _assert(len(cg_entries) == 1 and cg_entries[0]["size"] == 4,
            "manifest.concurrent_groups carries the wrapped group with size=4",
            f"got {cg_entries!r}")

    # ── Evidence sidecar (Stage 5 output) ─────────────────────────────
    # The downloadable concurrent_groups_evidence.json is the proof
    # artifact analysts open to verify the grouping is correct.
    evidence_path = os.path.join(outputs, "concurrent_groups_evidence.json")
    _assert(os.path.exists(evidence_path),
            "Stage 5 wrote concurrent_groups_evidence.json",
            f"missing at {evidence_path}")
    if os.path.exists(evidence_path):
        with open(evidence_path, "r", encoding="utf-8") as f:
            ev = json.load(f)
        _assert(len(ev.get("groups") or []) == 1,
                "evidence file carries the same number of groups as the manifest",
                f"got {len(ev.get('groups') or [])}")
        if ev.get("groups"):
            ev0 = ev["groups"][0]
            _assert(len(ev0.get("members") or []) == 4,
                    "evidence file member count matches the wrapped group",
                    f"got {len(ev0.get('members') or [])}")
            _assert(isinstance(ev0.get("min_overlap_ms"), int)
                    and ev0["min_overlap_ms"] > 0,
                    "evidence carries min_overlap_ms (proof-strength)")
            for m in ev0.get("members") or []:
                _assert("started_ts_ms" in m and "duration_ms" in m
                        and "end_ts_ms" in m,
                        f"member ({m.get('step_name')}) "
                        f"carries the full waterfall row",
                        f"got keys={sorted(m)!r}")

    # The export zip must ship the evidence file under _correlator/ so
    # users get the proof in their download, not just by browsing the
    # outputs/ folder on the server.
    import zipfile as _zipfile
    with _zipfile.ZipFile(s5.LR_EXPORT_ZIP, "r") as zf:
        names = set(zf.namelist())
    _assert(any(n.endswith("/concurrent_groups_evidence.json")
                for n in names),
            "export zip ships concurrent_groups_evidence.json under _correlator/",
            f"export namelist: {sorted(names)[:8]}")


def t_stage5_refuses_unsafe_concurrent_group_in_allowed_vars() -> None:
    """Stage 5 defensive gate: if a stale ``allowed_vars.json`` carries
    a concurrent group whose ``min_overlap_ms < 50`` (e.g. produced by
    a pre-schema-14 detector that admitted transitive-overlap chains),
    Stage 5 must REFUSE to wrap it — otherwise we'd ship code that
    introduces a race never present during recording. The group lands
    in ``concurrent_groups_skipped[]`` with an explanatory reason, and
    the script keeps running sequentially."""
    parsed, snap = _burst_fixture(n=4)

    action_c_lines = ["Action() {\n"]
    new_spans: list[tuple[int, int]] = []
    cursor = len(action_c_lines[0])
    for r in parsed["requests"]:
        line = (
            f"    web_url(\"{r['step_name']}\",\n"
            f"        \"URL={r['url']}\",\n"
            f"        LAST);\n"
        )
        span_start = cursor + line.find("web_url(")
        span_end_inclusive = cursor + len(line) - 2
        new_spans.append((span_start, span_end_inclusive))
        action_c_lines.append(line)
        cursor += len(line)
    action_c_lines.append("    return 0;\n")
    action_c_lines.append("}\n")
    action_c = "".join(action_c_lines)

    for r, (s_start, s_end) in zip(parsed["requests"], new_spans):
        r["raw_span"] = [s_start, s_end]

    ws = _scratch_workspace(parsed, snap)
    with open(os.path.join(ws, "Action.c"), "w", encoding="utf-8") as f:
        f.write(action_c)
    with open(os.path.join(ws, "Action.filtered.c"), "w", encoding="utf-8") as f:
        f.write(action_c)
    _run_stage3(ws)

    # Hand-craft an allowed_vars.json that LOOKS like a valid concurrent
    # group but reports min_overlap_ms = 0 (= one pair was sequential
    # during recording). Stage 5 must skip this.
    av = {
        "allowed_vars":     [],
        "polling_loops":    [],
        "concurrent_groups": [{
            "concurrent_group_id": "cg9999",
            "request_indexes":     [1, 2, 3],
            "size":                3,
            "span_ms":             1000,
            "host":                "example.com",
            "first_step_name":     "req_1",
            "had_dependency_split": False,
            "min_overlap_ms":      0,    # ← the unsafe signal
            "max_overlap_ms":      278,
            "members":             [],
            "window":              {"started_ts_ms": 0, "end_ts_ms": 1000,
                                    "span_ms": 1000},
        }],
    }
    with open(os.path.join(ws, "allowed_vars.json"), "w", encoding="utf-8") as f:
        json.dump(av, f, indent=2)

    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply as s5
    lr_shared.ACTION_FILE          = os.path.join(ws, "Action.c")
    lr_shared.ACTION_FILTERED_FILE = os.path.join(ws, "Action.filtered.c")
    s5.ACTION_FILTERED_FILE        = lr_shared.ACTION_FILTERED_FILE
    s5.ALLOWED_VARS_FILE  = os.path.join(ws, "allowed_vars.json")
    s5.PARSED_ACTION_FILE = os.path.join(ws, "parsed_action.json")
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
            "stage5.run still succeeds — it just refuses the unsafe group",
            f"got result={result!r}")

    with open(s5.ACTION_CORRELATED_FILE, "r", encoding="utf-8") as f:
        out = f.read()
    _assert("web_concurrent_start(NULL);" not in out,
            "no web_concurrent_start emitted for an unsafe group",
            "marker leaked into output despite min_overlap_ms=0")
    _assert("web_concurrent_end(NULL);" not in out,
            "no web_concurrent_end emitted for an unsafe group")

    with open(s5.LR_MANIFEST_FILE, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    _assert(manifest.get("concurrent_group_count") == 0,
            "manifest reports zero wrapped groups",
            f"got {manifest.get('concurrent_group_count')}")
    skipped = manifest.get("concurrent_groups_skipped") or []
    _assert(len(skipped) == 1,
            "the unsafe group lands in concurrent_groups_skipped[]",
            f"got skipped={skipped!r}")
    if skipped:
        reason = (skipped[0].get("reason") or "").lower()
        _assert("min pairwise overlap" in reason,
                "skip reason calls out the safety violation explicitly",
                f"got reason={skipped[0].get('reason')!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    ("detector finds overlap burst",                 t_detector_finds_overlap_burst),
    ("detector skips non-overlapping sequence",      t_detector_skips_non_overlapping_sequence),
    ("detector rejects window below min group size", t_detector_rejects_window_below_min_group_size),
    ("detector skips when timing data missing",      t_detector_skips_when_timing_missing),
    ("detector dependency-aware wave split",         t_detector_dependency_aware_wave_split),
    ("detector excludes polling-loop members",       t_detector_excludes_polling_loop_members),
    ("detector rejects transitive-overlap chain",    t_detector_rejects_transitive_overlap_chain),
    ("detector trims loose window to clique",        t_detector_trims_loose_window_to_clique),
    ("stage4 auto-accepts when no explicit pick",    t_stage4_auto_accepts_when_no_explicit_selection),
    ("stage4 UI shape: explicit accept=True keeps",  t_stage4_ui_shape_explicit_accept_true_keeps_group),
    ("stage4 honors explicit opt-out",               t_stage4_honors_explicit_opt_out),
    ("stage5 wraps burst in concurrent block",       t_stage5_wraps_burst_in_concurrent_block),
    ("stage5 refuses unsafe (min_overlap<50) group", t_stage5_refuses_unsafe_concurrent_group_in_allowed_vars),
]


def main() -> int:
    print(f"== LR concurrent-group smoke ({len(TESTS)} tests) ==\n")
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
