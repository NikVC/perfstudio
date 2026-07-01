"""Smoke tests for the LR execute response-time chart.

What this suite pins:
* ``stage3_execute._add_rt_sample`` correctly buckets transaction
  durations into one entry per epoch-second with running count /
  sum_ms / max_ms / min_ms.
* New events that land in the latest bucket take the O(1) fast path
  rather than re-scanning the list.
* Out-of-order events (a slow vuser flushing late) are folded into
  the right bucket OR inserted at the right index — never appended
  to the tail by mistake.
* The history window trim drops the oldest buckets when a sample
  arrives from far in the future, AND from the per-tick
  ``_update_live_tx`` cleanup when no new samples arrived but
  enough time has passed.
* ``live_tx`` initialisation always carries ``rt_buckets`` and
  ``rt_history_sec`` so the renderer never KeyErrors.
* The LR Runner HTML carries the chart container, the toggles,
  and the JS renderer hooks (data-rt-metric, _renderRtChart,
  _rtNiceMax) so the chart still ships as part of the bundle.
* No new HTTP endpoint is needed — ``rt_buckets`` rides on the
  existing ``execution.live_tx`` payload that
  ``/lrr/execute_status`` and ``/lrr/state`` already return.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


# ── Bucket aggregator: math correctness ─────────────────────────────────
def test_first_sample_creates_a_single_bucket():
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 600}
    st._add_rt_sample(live, event_t=1_000_000.5, duration_sec=0.250)
    assert live["rt_buckets"] == [{
        "t": 1_000_000, "count": 1,
        "sum_ms": 250.0, "max_ms": 250.0, "min_ms": 250.0,
    }]


def test_same_second_events_fold_into_one_bucket():
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 600}
    # Three events in the same second — last_dur, max_dur should track.
    st._add_rt_sample(live, event_t=100.1, duration_sec=0.100)
    st._add_rt_sample(live, event_t=100.4, duration_sec=0.500)
    st._add_rt_sample(live, event_t=100.9, duration_sec=0.250)
    assert len(live["rt_buckets"]) == 1, live["rt_buckets"]
    b = live["rt_buckets"][0]
    assert b["t"]      == 100
    assert b["count"]  == 3
    # sum_ms = 100 + 500 + 250 = 850
    assert abs(b["sum_ms"] - 850.0) < 0.001
    assert abs(b["max_ms"] - 500.0) < 0.001
    assert abs(b["min_ms"] - 100.0) < 0.001
    # avg derivation (UI-side math) = sum / count = 283.33ms
    assert abs((b["sum_ms"] / b["count"]) - 283.333) < 0.01


def test_advancing_seconds_appends_new_buckets():
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 600}
    for offset, dur in enumerate([0.1, 0.2, 0.3, 0.4]):
        st._add_rt_sample(live, event_t=1000 + offset + 0.5,
                          duration_sec=dur)
    assert [b["t"] for b in live["rt_buckets"]] == [1000, 1001, 1002, 1003]
    assert [b["count"] for b in live["rt_buckets"]] == [1, 1, 1, 1]
    assert [int(b["max_ms"]) for b in live["rt_buckets"]] == [100, 200, 300, 400]


def test_history_window_trims_when_sample_advances_far_into_future():
    """A 600-second history must drop the head buckets the moment a
    sample lands far enough in the future to push them out of the
    window. Otherwise the chart would grow forever on long runs.
    """
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 5}    # tiny window for the test
    for sec in range(0, 10):
        st._add_rt_sample(live, event_t=sec, duration_sec=0.1)
    # Window=5s, latest bucket=9 → cutoff is 9-5=4. So buckets 0,1,2,3
    # all fall out; we keep t=4..9 (6 entries) at most.
    ts = [b["t"] for b in live["rt_buckets"]]
    assert ts and ts[0] >= 4, ts
    assert ts[-1] == 9, ts


def test_out_of_order_event_lands_in_existing_bucket():
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 600}
    # Fill a few seconds in order.
    for sec in [100, 101, 102, 103]:
        st._add_rt_sample(live, event_t=sec + 0.5, duration_sec=0.1)
    # Now a late sample for second 101 (slow vuser flushed its log).
    st._add_rt_sample(live, event_t=101.7, duration_sec=0.500)
    # No new bucket; the existing 101 bucket grew.
    ts = [b["t"] for b in live["rt_buckets"]]
    assert ts == [100, 101, 102, 103], ts
    bucket_101 = next(b for b in live["rt_buckets"] if b["t"] == 101)
    assert bucket_101["count"] == 2
    assert abs(bucket_101["max_ms"] - 500.0) < 0.001
    assert abs(bucket_101["min_ms"] - 100.0) < 0.001


def test_out_of_order_event_inserts_in_chronological_order():
    """A late sample for a second that doesn't yet exist must INSERT
    at the right index, not append to the tail (which would corrupt
    the chronological ordering the chart relies on)."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 600}
    # Skip second 101 deliberately — say no transactions ended that
    # wall-clock second on any vuser.
    st._add_rt_sample(live, event_t=100.5, duration_sec=0.1)
    st._add_rt_sample(live, event_t=102.5, duration_sec=0.2)
    st._add_rt_sample(live, event_t=103.5, duration_sec=0.3)
    # Late sample for second 101 backfills.
    st._add_rt_sample(live, event_t=101.5, duration_sec=0.4)
    ts = [b["t"] for b in live["rt_buckets"]]
    assert ts == [100, 101, 102, 103], ts


def test_out_of_window_late_event_is_dropped_silently():
    from tools.lr_runner.steps import stage3_execute as st
    live = {"rt_buckets": [], "rt_history_sec": 5}
    st._add_rt_sample(live, event_t=100, duration_sec=0.1)
    st._add_rt_sample(live, event_t=110, duration_sec=0.1)   # forces trim
    # Late sample at t=99 is now well outside the window. Must not
    # create a stray bucket that would break chart axis math.
    st._add_rt_sample(live, event_t=99,  duration_sec=0.5)
    ts = [b["t"] for b in live["rt_buckets"]]
    assert all(t >= 105 for t in ts), \
        f"out-of-window sample leaked: {ts}"


# ── live_tx initialisation carries the new fields ───────────────────────
def test_update_live_tx_initialises_rt_buckets_field():
    """The renderer reads live.rt_buckets unconditionally — the
    initialisation path must always create it (and on existing
    on-disk state.json files that pre-date the upgrade, the
    backfill path must create it on first poll)."""
    from tools.lr_runner.steps import stage3_execute as st
    # Empty execution dict — simulates a fresh run.
    ex_fresh = {"vusers": []}
    st._update_live_tx(ex_fresh)
    assert "rt_buckets" in ex_fresh["live_tx"]
    assert isinstance(ex_fresh["live_tx"]["rt_buckets"], list)
    assert ex_fresh["live_tx"]["rt_history_sec"] == st.RT_BUCKET_HISTORY_SEC

    # Pre-existing live_tx WITHOUT rt_buckets — backfill path.
    ex_old = {
        "vusers": [],
        "live_tx": {
            "by_name": {}, "recent": [], "tps": 0.0, "total": 0,
            "tps_window_sec": 30, "current_per_vuser": {},
            "updated_at": "",
        },
    }
    st._update_live_tx(ex_old)
    assert "rt_buckets" in ex_old["live_tx"]
    assert ex_old["live_tx"]["rt_history_sec"] == st.RT_BUCKET_HISTORY_SEC


def test_per_tick_trim_drops_stale_buckets_even_with_no_new_events():
    """If a run goes idle (no transactions for a while) the head of
    rt_buckets can age out of the window even though _add_rt_sample
    isn't being called. The end-of-tick trim in _update_live_tx
    handles that — pin it.
    """
    from tools.lr_runner.steps import stage3_execute as st
    import time
    ex = {"vusers": []}
    st._update_live_tx(ex)
    live = ex["live_tx"]
    # Hand-craft a stale bucket as if it landed an hour ago.
    live["rt_history_sec"] = 5
    live["rt_buckets"] = [{
        "t":      int(time.time()) - 3600,
        "count":  1, "sum_ms": 100.0, "max_ms": 100.0, "min_ms": 100.0,
    }]
    # Run another tick (no vusers → no new events) — the trim should
    # drop the stale bucket.
    st._update_live_tx(ex)
    assert ex["live_tx"]["rt_buckets"] == [], ex["live_tx"]["rt_buckets"]


# ── HTML carries the chart bits ─────────────────────────────────────────
def test_html_contains_chart_dom_and_renderer_symbols():
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")
    must_contain = [
        # DOM container + svg the renderer paints into
        'id="emRtChart"',
        'id="emRtSvg"',
        # Per-metric toggles
        'data-rt-metric="avg"',
        'data-rt-metric="max"',
        'data-rt-metric="count"',
        # JS renderer + axis helpers the smoke test expects to ship
        '_renderRtChart',
        '_rtNiceMax',
        # And the wiring point — _renderLiveTx must invoke the chart
        # so the existing 4-second poll actually drives it.
        # Checkpoint B (Phase 4) extended the signature with the
        # execution dict so the chart can switch into per-group
        # multi-line mode for multi-script scenarios. Phase 5
        # (peak-load filter) added a 3rd arg ``state`` so the
        # renderer can read the scenario's ramp_down_sec for the
        # steady-state band.
        '_renderRtChart(live, ex, state)',
        # CSS plumbing
        '.exec-rt-svg',
        '.rt-toggle.is-active',
    ]
    missing = [t for t in must_contain if t not in html]
    assert not missing, f"HTML missing chart hooks: {missing}"


# ── No new endpoint required — rt_buckets rides on existing payload ────
def test_handle_state_serialises_rt_buckets_when_present():
    """Belt-and-braces: the existing ``/lrr/state`` handler already
    returns ``state`` as-is, so any new field on ``state.execution
    .live_tx`` automatically rides along. We pin the round-trip
    anyway so a future refactor that strips the payload (e.g.
    explicitly whitelisting fields for the wire) gets caught here.
    """
    from tools.lr_runner import handlers as h
    from tools.lr_runner.steps import stage3_execute as st
    # Build a state with an rt_buckets entry, save it, then read it
    # back through the handler.
    captured = {}
    def _send(payload, status=200):
        captured["payload"] = payload
        captured["status"]  = status
    state = {
        "execution": {
            "status":   "running",
            "live_tx": {
                "by_name": {}, "recent": [], "tps": 0.0,
                "tps_window_sec": 30, "total": 1,
                "current_per_vuser": {},
                "rt_buckets":      [{
                    "t":      9_999_999,
                    "count":  1, "sum_ms": 250.0,
                    "max_ms": 250.0, "min_ms": 250.0,
                }],
                "rt_history_sec": st.RT_BUCKET_HISTORY_SEC,
                "updated_at":     "",
            },
        },
    }
    # Persist via the runner's save path so the handler's read path
    # picks it up. ``shared.save_state`` / ``shared.load_state`` is
    # the canonical surface that the handler itself uses, so the
    # round-trip is end-to-end.
    from tools.lr_runner import shared as lrr_shared
    # Read the current state so the test doesn't trample whatever was
    # previously on disk (a real run, a half-finished session, etc.).
    prior = lrr_shared.load_state() if hasattr(lrr_shared, "load_state") else {}
    lrr_shared.save_state(state)
    try:
        h._handle_state(_send)
    finally:
        lrr_shared.save_state(prior)
    p = captured["payload"]
    assert p.get("ok") is True
    rt = (p.get("state") or {}).get("execution", {}) \
                                .get("live_tx", {}) \
                                .get("rt_buckets")
    assert rt and rt[0]["t"] == 9_999_999, rt


# ── Runner ──────────────────────────────────────────────────────────────
def _run(name, fn):
    try:
        fn()
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Runner — execute response-time chart smoke tests")
    print("=" * 60)
    tests = [
        ("first sample creates a single bucket",                test_first_sample_creates_a_single_bucket),
        ("same-second events fold into one bucket",             test_same_second_events_fold_into_one_bucket),
        ("advancing seconds append new buckets",                test_advancing_seconds_appends_new_buckets),
        ("history window trims on far-future sample",           test_history_window_trims_when_sample_advances_far_into_future),
        ("late event lands in the right existing bucket",       test_out_of_order_event_lands_in_existing_bucket),
        ("late event inserts in chronological order",           test_out_of_order_event_inserts_in_chronological_order),
        ("out-of-window late event dropped silently",           test_out_of_window_late_event_is_dropped_silently),
        ("_update_live_tx initialises rt_buckets fields",       test_update_live_tx_initialises_rt_buckets_field),
        ("per-tick trim drops stale buckets w/o new events",    test_per_tick_trim_drops_stale_buckets_even_with_no_new_events),
        ("HTML carries chart DOM + renderer symbols",           test_html_contains_chart_dom_and_renderer_symbols),
        ("/lrr/state serialises rt_buckets payload",            test_handle_state_serialises_rt_buckets_when_present),
    ]
    failures = 0
    for n, f in tests:
        if not _run(n, f):
            failures += 1
    print("-" * 60)
    if failures:
        print(f"  {failures} FAILED out of {len(tests)}")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
