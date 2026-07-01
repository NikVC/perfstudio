"""Tier 1.1 smoke — steady-state windowing + pass-only percentiles +
p99/stddev in the headless transaction report.

Pins three behaviours that the audit flagged as "numbers that lie":

1. **Steady-state windowing.** Stats reported under
   ``metrics["transactions"]`` exclude events that completed during
   the ramp-up phase. The full-run view is still available under
   ``metrics["transactions_full_run"]`` and surfaces in the report
   as a collapsed ``<details>`` block.

2. **Pass-only percentiles.** Failed-transaction durations are kept
   out of the avg / p50..p99 / stddev figures. The Pass / Fail / Fail %
   columns are computed from the full set so failure information
   isn't lost.

3. **p99 + stddev** show up in the per-transaction stat block (LR
   Analysis parity).

Run::

    python _smoke_lr_steady_state.py
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[steady-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: percentile + stddev helper math ──────────────────────────
def test_compute_tx_stat_block_uses_pass_only_durations() -> None:
    _say("test_compute_tx_stat_block_uses_pass_only_durations …")
    from tools.lr_runner.steps.stage4_report import _compute_tx_stat_block

    # 9 pass durations clustered around 0.3-0.5s, plus 1 failure that
    # "lasted" 30s (typical of a timeout). If we mix the failure into
    # the percentile array, p95 jumps to 30s — the canonical bug we're
    # fixing. With the fix, p95 stays around 0.5s.
    pass_durs = [0.30, 0.32, 0.35, 0.38, 0.40, 0.42, 0.45, 0.48, 0.50]
    fail_durs = [30.00]
    all_durs  = pass_durs + fail_durs
    block = _compute_tx_stat_block(
        durations_all  = all_durs,
        durations_pass = pass_durs,
        pass_count     = 9,
        fail_count     = 1,
    )
    _check(block["count"] == 10, "count = pass + fail")
    _check(block["pass"] == 9 and block["fail"] == 1,
           "pass / fail counts preserved")
    _check(abs(block["fail_pct"] - 10.0) < 0.01,
           f"fail_pct = 10.00% (got {block['fail_pct']:.2f}%)")
    _check(block["stats_basis"] == "pass",
           "stats_basis = 'pass' when there are pass durations")
    _check(block["max_sec"] < 1.0, (
        f"max_sec={block['max_sec']:.3f} — must be from PASS durations "
        f"(would be 30.0 if the failure leaked in)"
    ))
    _check(0.45 < block["p95_sec"] < 0.55, (
        f"p95_sec={block['p95_sec']:.3f} — must be ~0.5s on pass-only "
        f"data (would be 30.0 if percentiles included the failure)"
    ))
    _check(block["p99_sec"] > 0,
           "p99_sec is computed (LR Analysis parity)")
    _check(block["stddev_sec"] > 0 and block["stddev_sec"] < 0.1,
           f"stddev_sec={block['stddev_sec']:.4f} — small spread on "
           f"pass-only data; would be huge if failures leaked in")


def test_compute_tx_stat_block_falls_back_to_all_when_no_passes() -> None:
    """If every event of a transaction failed, percentiles fall back
    to all-event durations and the row is flagged with
    ``stats_basis = 'all'`` so the renderer can mark it. Better than
    showing zeros (which a perf engineer might misread as "fast")."""
    _say("test_compute_tx_stat_block_falls_back_to_all_when_no_passes …")
    from tools.lr_runner.steps.stage4_report import _compute_tx_stat_block

    block = _compute_tx_stat_block(
        durations_all  = [5.0, 6.0, 7.0],
        durations_pass = [],
        pass_count     = 0,
        fail_count     = 3,
    )
    _check(block["stats_basis"] == "all",
           "stats_basis flagged 'all' so UI can mark the row")
    _check(block["avg_sec"] == 6.0,
           "avg falls back to all-event mean")
    _check(block["fail_pct"] == 100.0,
           "fail_pct = 100% when every event failed")


def test_compute_tx_stat_block_handles_empty_durations() -> None:
    _say("test_compute_tx_stat_block_handles_empty_durations …")
    from tools.lr_runner.steps.stage4_report import _compute_tx_stat_block

    block = _compute_tx_stat_block([], [], 0, 0)
    _check(block["stats_basis"] == "none",
           "stats_basis = 'none' when no durations exist at all")
    for k in ("avg_sec", "min_sec", "max_sec",
              "p50_sec", "p90_sec", "p95_sec", "p99_sec", "stddev_sec"):
        _check(block[k] == 0.0, f"{k} = 0.0 on empty input")


# ── Test 2: steady-state windowing in _aggregate_vuser_stats ─────────
def test_aggregate_splits_ramp_up_and_steady_state() -> None:
    """A vuser ran from t=0 to t=100s, with ramp_up_sec=20. Its 10
    events are uniformly distributed across that window — so events
    0 and 1 land in [0,20s] (ramp-up) and events 2..9 land in
    [20,100s] (steady-state).

    The aggregator must:
      - count 10 in transactions_full_run
      - count 8 in transactions (steady)
      - return a window descriptor with the right ramp/steady counts
    """
    _say("test_aggregate_splits_ramp_up_and_steady_state …")
    from tools.lr_runner.steps.stage4_report import (
        _aggregate_vuser_stats, _parse_vuser_log)
    import tempfile

    tmp = tempfile.mkdtemp(prefix="lr_steady_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        # 10 transaction-end lines for "T0_warm" — all pass, all 0.5s.
        line = ('Action.c({i}): Notify: Transaction "T0_warm" ended '
                'with a "Pass" status (Duration: 0.5).\n')
        with open(os.path.join(v_dir, "drv.log"), "w",
                  encoding="utf-8") as fh:
            for i in range(10):
                fh.write(line.format(i=i))

        # Sanity: parser gives us 10 events with ordinals 0..9.
        per = _parse_vuser_log("", out_dir=v_dir)
        assert per["total_events"] == 10
        assert len(per["transactions"]["T0_warm"]["ordinals"]) == 10

        # Now drive the aggregator through a synthetic execution dict
        # — vuser ran for 100s, ramp_up=20s.
        run_t0  = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        v_t0    = run_t0
        v_t1    = run_t0 + timedelta(seconds=100)
        execution = {
            "ramp_up_sec": 20,
            "started_at":  run_t0.isoformat(),
            "vusers": [{
                "vuser_id":   1,
                "out_dir":    v_dir,
                "log_path":   os.path.join(v_dir, "drv.log"),
                "started_at": v_t0.isoformat(),
                "ended_at":   v_t1.isoformat(),
            }],
        }
        agg = _aggregate_vuser_stats(execution)
        full = agg["transactions_full_run"]
        steady = agg["transactions"]
        win = agg["window"]

        _check(len(full) == 1 and full[0]["count"] == 10,
               f"full-run keeps all 10 events "
               f"(got {full[0]['count'] if full else 'no rows'})")
        _check(len(steady) == 1 and steady[0]["count"] == 8, (
            f"steady-state keeps 8 events (events 2..9 — the first 2 "
            f"land in the 20s ramp-up window). "
            f"got count={steady[0]['count'] if steady else 'no rows'}"
        ))
        _check(win["ramp_up_sec"] == 20.0,
               "window.ramp_up_sec preserved on output")
        _check(win["steady_state_events"] == 8 and win["ramp_events"] == 2,
               f"window counts: steady={win['steady_state_events']}, "
               f"ramp={win['ramp_events']} (expected 8 / 2)")
        _check(not win["windows_identical"],
               "windows_identical = False when ramp_up > 0")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_aggregate_zero_rampup_marks_windows_identical() -> None:
    """When ramp_up_sec=0 we don't render two redundant tables —
    windows_identical=True signals to the renderer to skip the
    'Full run' details block. Same numbers in both arrays."""
    _say("test_aggregate_zero_rampup_marks_windows_identical …")
    from tools.lr_runner.steps.stage4_report import _aggregate_vuser_stats
    import tempfile

    tmp = tempfile.mkdtemp(prefix="lr_steady_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        with open(os.path.join(v_dir, "drv.log"), "w",
                  encoding="utf-8") as fh:
            for i in range(3):
                fh.write(f'Action.c({i}): Notify: Transaction "Tx" '
                         f'ended with a "Pass" status (Duration: 0.1).\n')
        execution = {
            "ramp_up_sec": 0,
            "started_at":  "2026-06-01T12:00:00+00:00",
            "vusers": [{
                "vuser_id":   1,
                "out_dir":    v_dir,
                "log_path":   "",
                "started_at": "2026-06-01T12:00:00+00:00",
                "ended_at":   "2026-06-01T12:00:30+00:00",
            }],
        }
        agg = _aggregate_vuser_stats(execution)
        _check(agg["window"]["windows_identical"] is True,
               "windows_identical = True when ramp_up = 0")
        _check(len(agg["transactions"]) == len(agg["transactions_full_run"]),
               "both arrays have the same row count")
        _check(agg["total_passed"] == agg["total_passed_full"],
               "totals match across the two windows")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 3: report HTML surfaces both windows ────────────────────────
def test_render_headless_html_shows_steady_state_section() -> None:
    _say("test_render_headless_html_shows_steady_state_section …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {
        "run_id":     "smoke-steady",
        "started_at": "2026-06-01T12:00:00+00:00",
        "ended_at":   "2026-06-01T12:02:00+00:00",
        "ramp_up_sec": 30,
    }
    summary = {"vusers_planned": 5, "ok_vusers": 5,
               "error_vusers": 0, "total_errors": 0}
    tx_stats = {
        "transactions": [{
            "name": "T0", "count": 80, "pass": 78, "fail": 2,
            "fail_pct": 2.5,
            "avg_sec": 0.45, "min_sec": 0.20, "max_sec": 1.20,
            "p50_sec": 0.42, "p90_sec": 0.65, "p95_sec": 0.80,
            "p99_sec": 1.10, "stddev_sec": 0.15,
            "stats_basis": "pass",
        }],
        "transactions_full_run": [{
            "name": "T0", "count": 100, "pass": 95, "fail": 5,
            "fail_pct": 5.0,
            "avg_sec": 0.55, "min_sec": 0.20, "max_sec": 5.00,
            "p50_sec": 0.45, "p90_sec": 0.80, "p95_sec": 1.50,
            "p99_sec": 4.20, "stddev_sec": 0.65,
            "stats_basis": "pass",
        }],
        "errors_by_code":   [],
        "total_passed":     78,
        "total_failed":     2,
        "total_passed_full": 95,
        "total_failed_full": 5,
        "window": {
            "ramp_up_sec":         30,
            "steady_state_events": 80,
            "ramp_events":         20,
            "windows_identical":   False,
            "method":              "uniform-time interpolation per vuser",
        },
    }
    out = _render_headless_html(execution, summary, tx_stats)

    _check("peak load — steady state" in out,
           "headline table label uses the new 'peak load — steady state' wording")
    _check("first <strong>30s</strong> of ramp-up" in out,
           "window banner names the ramp-up duration in seconds")
    _check("80</strong> steady-state events" in out,
           "window banner shows the steady event count")
    # Full-run section is now toggle-driven: a <table id="lr-tx-table-full">
    # rendered alongside the steady-state table, swapped via a radio.
    # Assert on the structural marker (id + display:none) so the
    # smoke catches a regression in the toggle plumbing rather than
    # the exact heading text.
    _check('id="lr-tx-table-full"' in out,
           "diagnostic full-run table is present (toggle-controlled)")
    _check('name="rt-window"' in out,
           "Peak/Full radio toggle is rendered")
    _check("Peak load (steady state)" in out and "Full run" in out,
           "toggle has both option labels")
    _check(">P99<" in out and "Std&nbsp;Dev" in out,
           "table has new P99 + Std Dev columns")
    _check(">Fail %<" in out,
           "table has new Fail % column")
    _check("2.50%" in out,
           "steady fail_pct rendered as '2.50%'")


def test_render_headless_html_skips_full_section_when_no_rampup() -> None:
    _say("test_render_headless_html_skips_full_section_when_no_rampup …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {"run_id": "x", "ramp_up_sec": 0,
                 "started_at": "2026-06-01T12:00:00+00:00",
                 "ended_at":   "2026-06-01T12:01:00+00:00"}
    summary = {"vusers_planned": 1, "ok_vusers": 1,
               "error_vusers": 0, "total_errors": 0}
    tx_stats = {
        "transactions": [],
        "transactions_full_run": [],
        "errors_by_code": [], "total_passed": 0, "total_failed": 0,
        "window": {"ramp_up_sec": 0, "steady_state_events": 0,
                   "ramp_events": 0, "windows_identical": True,
                   "method": "n/a"},
    }
    out = _render_headless_html(execution, summary, tx_stats)
    # When the two windows are identical, neither the toggle nor the
    # full-run table should render — keeps the simple-test report tidy.
    _check('id="lr-tx-table-full"' not in out,
           "no diagnostic full-run table when windows_identical=True")
    _check('name="rt-window"' not in out,
           "Peak/Full radio toggle is suppressed when windows are identical")
    _check("treated as steady-state" in out,
           "muted note acknowledges full-run-as-steady-state")


# ── Test 4: peak-load filter (excludes ramp-DOWN) ───────────────────
def test_aggregate_excludes_ramp_down_when_duration_set() -> None:
    """Verifies the new peak-load filter: a 100s vuser run with
    ramp_up=20s, duration=60s should keep ONLY events that completed
    inside [20s, 80s]. Events 0-1 (ramp-up) and events 9 (ramp-down)
    must be excluded from the steady-state numbers.

    This is the headline behaviour the user requested: "filter only
    for steady step like sort with peak load not with rampup and
    rampdown".
    """
    _say("test_aggregate_excludes_ramp_down_when_duration_set …")
    from tools.lr_runner.steps.stage4_report import _aggregate_vuser_stats
    import tempfile

    tmp = tempfile.mkdtemp(prefix="lr_steady_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        line = ('Action.c({i}): Notify: Transaction "Tx" ended '
                'with a "Pass" status (Duration: 0.5).\n')
        with open(os.path.join(v_dir, "drv.log"), "w",
                  encoding="utf-8") as fh:
            for i in range(10):
                fh.write(line.format(i=i))

        # 10 events evenly distributed across 100s. With the
        # uniform-time interpolation the renderer uses:
        #   event k completes at (k + 0.5) / 10 * 100  =  5, 15, 25,
        #   35, 45, 55, 65, 75, 85, 95
        # ramp_up=20  → events 0..1 (5s,15s)        excluded as ramp-up
        # duration=60 → ramp_up+duration = 80       events 8..9 (85s,95s)
        #                                            excluded as ramp-down
        # Steady window: 20 <= offset < 80          events 2..7 = 6 events
        run_t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        execution = {
            "ramp_up_sec":  20,
            "duration_sec": 60,
            "started_at":   run_t0.isoformat(),
            "vusers": [{
                "vuser_id":   1,
                "out_dir":    v_dir,
                "log_path":   os.path.join(v_dir, "drv.log"),
                "started_at": run_t0.isoformat(),
                "ended_at":   (run_t0 + timedelta(seconds=100)).isoformat(),
            }],
        }
        agg = _aggregate_vuser_stats(execution,
                                      scenario={"ramp_down_sec": 20})
        steady = agg["transactions"]
        full = agg["transactions_full_run"]
        win = agg["window"]
        _check(full[0]["count"] == 10,
               f"full-run keeps all 10 events (got {full[0]['count']})")
        _check(steady[0]["count"] == 6, (
            f"peak-load window excludes ramp-up (2 events) AND "
            f"ramp-down (2 events), leaving 6. "
            f"got count={steady[0]['count']}"
        ))
        _check(win["duration_sec"] == 60.0,
               f"window.duration_sec round-trips (got {win['duration_sec']})")
        _check(win["ramp_down_sec"] == 20.0,
               f"window.ramp_down_sec read from scenario kwarg "
               f"(got {win['ramp_down_sec']})")
        _check(win["steady_end_sec"] == 80.0,
               f"steady_end_sec = ramp_up + duration "
               f"(got {win['steady_end_sec']})")
        _check(win["steady_state_events"] == 6,
               f"window counts: steady=6 expected; got "
               f"{win['steady_state_events']}")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_aggregate_iteration_bounded_keeps_legacy_steady_window() -> None:
    """When ``duration_sec == 0`` the run is iteration-bounded and
    there's no meaningful ramp-down boundary — the upper bound stays
    at +infinity (legacy behaviour). This is critical for tests that
    were configured before the peak-load filter shipped: their
    saved scenario has duration_sec=0 and the steady stats must
    keep the same shape they had before."""
    _say("test_aggregate_iteration_bounded_keeps_legacy_steady_window …")
    from tools.lr_runner.steps.stage4_report import _aggregate_vuser_stats
    import tempfile

    tmp = tempfile.mkdtemp(prefix="lr_steady_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        with open(os.path.join(v_dir, "drv.log"), "w",
                  encoding="utf-8") as fh:
            for i in range(10):
                fh.write(f'Action.c({i}): Notify: Transaction "Tx" '
                         f'ended with a "Pass" status (Duration: 0.1).\n')

        run_t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        execution = {
            "ramp_up_sec":  20,
            "duration_sec": 0,                       # iteration-bounded
            "started_at":   run_t0.isoformat(),
            "vusers": [{
                "vuser_id":   1,
                "out_dir":    v_dir,
                "log_path":   "",
                "started_at": run_t0.isoformat(),
                "ended_at":   (run_t0 + timedelta(seconds=100)).isoformat(),
            }],
        }
        agg = _aggregate_vuser_stats(execution)
        steady = agg["transactions"]
        win = agg["window"]
        # Same as the original "after ramp-up" cut: events 2..9 = 8.
        _check(steady[0]["count"] == 8, (
            f"iteration-bounded run keeps legacy 'after ramp-up' "
            f"steady window (8 events expected); got {steady[0]['count']}"
        ))
        _check(win["steady_end_sec"] is None,
               f"steady_end_sec is None when duration_sec=0 "
               f"(got {win['steady_end_sec']!r})")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_render_banner_mentions_ramp_down_when_configured() -> None:
    """The window banner in the report should call out the
    ramp-down exclusion when the user configured one — otherwise a
    perf engineer reading the report can't tell the steady-state
    numbers exclude cool-down (they'd just see "after ramp-up" and
    assume the rest of the run counted)."""
    _say("test_render_banner_mentions_ramp_down_when_configured …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    tx_stats = {
        "transactions": [],
        "transactions_full_run": [],
        "errors_by_code": [], "total_passed": 0, "total_failed": 0,
        "window": {
            "ramp_up_sec":         30,
            "duration_sec":        120,
            "ramp_down_sec":       30,
            "steady_state_events": 100,
            "ramp_events":         20,
            "windows_identical":   False,
            "method":              "uniform",
        },
    }
    summary = {"vusers_planned": 1, "ok_vusers": 1,
               "error_vusers": 0, "total_errors": 0}
    out = _render_headless_html(
        {"run_id": "x", "started_at": "2026-06-01T12:00:00+00:00",
         "ended_at": "2026-06-01T12:03:00+00:00"},
        summary, tx_stats)
    _check("ramp-up" in out and "ramp-down" in out,
           "banner mentions BOTH ramp-up AND ramp-down exclusions")
    _check("Peak-load filter" in out,
           "banner uses the 'Peak-load filter' framing")
    _check("120s</strong> steady-state cap" in out,
           "banner names the configured duration cap")


# ── Driver ──────────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_compute_tx_stat_block_uses_pass_only_durations,
        test_compute_tx_stat_block_falls_back_to_all_when_no_passes,
        test_compute_tx_stat_block_handles_empty_durations,
        test_aggregate_splits_ramp_up_and_steady_state,
        test_aggregate_zero_rampup_marks_windows_identical,
        test_render_headless_html_shows_steady_state_section,
        test_render_headless_html_skips_full_section_when_no_rampup,
        test_aggregate_excludes_ramp_down_when_duration_set,
        test_aggregate_iteration_bounded_keeps_legacy_steady_window,
        test_render_banner_mentions_ramp_down_when_configured,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[steady-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[steady-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
