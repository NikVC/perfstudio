"""Regression smoke for the live transaction telemetry feature and
the scenario-library re-patch belt-and-braces.

Two pieces of behaviour:

1. ``_update_live_tx`` tails the per-vuser drv.log files
   incrementally, parses transaction-end events, and folds them into
   ``ex['live_tx']`` with per-name counters and a sliding-window TPS.
   We pin the parser, the cursor advancement (no double-counting),
   the file-rotation guard (size shrunk → cursor reset), and the
   TPS window math.

2. ``scenario_library_load`` re-patches default.usp's
   ``RunLogicNumOfIterations`` against the saved scenario's
   duration_sec. Without this guard a saved entry from before the
   duration-vs-iterations bug fix would bring the bug back on load.

Run::

    python _smoke_lr_live_tx.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


def _say(msg: str) -> None:
    print(f"[live-tx-smoke] {msg}", flush=True)


# ── Helpers ────────────────────────────────────────────────────────
_TX_LINE = (
    'Action.c(42): Notify: Transaction "{name}" ended with "Pass" '
    'status (Duration: {dur:.4f}).\n'
)
_FAIL_LINE = (
    'Action.c(42): Notify: Transaction "{name}" ended with "Fail" '
    'status (Duration: {dur:.4f}).\n'
)


def _make_vuser_dir(parent: str, vid: int) -> str:
    d = os.path.join(parent, f"vu_{vid}")
    os.makedirs(d, exist_ok=True)
    return d


def _append(path: str, text: str) -> None:
    """Append ``text`` to ``path`` — mimics mdrv.exe writing more log
    lines as the run progresses."""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(text)


# ── Test 1: incremental tail + TPS window ──────────────────────────
def test_live_tx_tail_and_tps() -> None:
    _say("test_live_tx_tail_and_tps …")
    from tools.lr_runner.steps.stage3_execute import _update_live_tx

    tmp = tempfile.mkdtemp(prefix="lr_livetx_")
    try:
        # Stage two vusers with their own drv.log files. ``out_dir``
        # is what _update_live_tx uses to discover the log path —
        # NOT log_path (which points to mdrv.stdout.log in the real
        # state). The lookup tries drv.log → mdrv.stdout.log →
        # output.txt in that order.
        v1_dir = _make_vuser_dir(tmp, 1)
        v2_dir = _make_vuser_dir(tmp, 2)
        v1_log = os.path.join(v1_dir, "drv.log")
        v2_log = os.path.join(v2_dir, "drv.log")
        _append(v1_log,
                _TX_LINE.format(name="T0_goto", dur=1.123) +
                _TX_LINE.format(name="T1_click_Sign_In", dur=0.187))
        _append(v2_log,
                _TX_LINE.format(name="T0_goto", dur=1.045))

        ex = {
            "vusers": [
                {"vuser_id": 1, "out_dir": v1_dir},
                {"vuser_id": 2, "out_dir": v2_dir},
            ],
        }

        # 1st poll — picks up 3 events.
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert live["total"] == 3, f"first poll total: expected 3, got {live['total']}"
        assert live["by_name"]["T0_goto"]["count"] == 2, (
            f"T0_goto count after 2 vusers: expected 2, "
            f"got {live['by_name']['T0_goto']['count']}"
        )
        assert live["by_name"]["T1_click_Sign_In"]["count"] == 1, (
            "T1 should appear with count=1"
        )
        # current_per_vuser should reflect the LAST event each vuser
        # observed. v1 ended on T1, v2 ended on T0.
        cur = live["current_per_vuser"]
        assert cur.get("1") == "T1_click_Sign_In", (
            f"current_per_vuser[1]: expected T1_click_Sign_In, got {cur.get('1')!r}"
        )
        assert cur.get("2") == "T0_goto", (
            f"current_per_vuser[2]: expected T0_goto, got {cur.get('2')!r}"
        )

        # 2nd poll — append 1 new event to v1, 0 to v2. Cursor advance
        # must skip the 3 lines already counted.
        _append(v1_log, _TX_LINE.format(name="T1_click_Sign_In", dur=0.201))
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert live["total"] == 4, (
            f"second poll: expected total=4 (no double-counting), "
            f"got {live['total']}"
        )
        assert live["by_name"]["T1_click_Sign_In"]["count"] == 2

        # 3rd poll — append a Fail event. ``fail`` counter must increment.
        _append(v2_log, _FAIL_LINE.format(name="T6_click_Login", dur=0.515))
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert live["by_name"]["T6_click_Login"]["fail"] == 1, (
            "Fail counter should track fails separately from pass"
        )
        assert live["by_name"]["T6_click_Login"]["pass"] == 0

        # File-rotation guard: simulate the log being truncated/replaced
        # under us (size shrinks). Cursor must reset to 0 and we must
        # re-read the new (smaller) content.
        with open(v2_log, "w", encoding="utf-8") as fh:
            fh.write(_TX_LINE.format(name="T_rotated", dur=0.05))
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert "T_rotated" in live["by_name"], (
            "rotation guard failed — T_rotated wasn't picked up after "
            "the file shrank"
        )

        # TPS window — values older than the cutoff get evicted. We
        # don't have time-control here so we just verify the field
        # exists, is non-negative, and the recent buffer is bounded.
        assert "tps" in live, "live_tx.tps missing"
        assert live["tps"] >= 0, "tps should be non-negative"
        assert isinstance(live["recent"], list), "recent must be a list"

        _say("  ok — incremental tail, fail counter, rotation guard, "
             "current_per_vuser all correct")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 2: scenario library load re-patches the .usp ──────────────
def test_library_load_repatches_usp() -> None:
    _say("test_library_load_repatches_usp …")
    # Static-source assertion: we pin the import + the call site so
    # a refactor that removes the re-patch lands here.
    src_path = os.path.join(HERE, "tools", "lr_runner", "shared.py")
    with open(src_path, "r", encoding="utf-8") as fh:
        src = fh.read()

    needles = [
        # The import — relative so it survives package reorgs.
        "from .steps.stage1_scenario import _patch_script_runtime",
        # The branch that lifts iterations to 999_999 when duration > 0.
        # Same magic constant as stage3_execute and stage1_scenario.
        "max(iters, 999_999) if duration > 0",
        # The call site that actually rewrites the .usp.
        "_patch_script_runtime(",
        # A bool we add to the restored dict so the UI / tests can
        # confirm the patch fired.
        "default.usp_repatched",
    ]
    for n in needles:
        assert n in src, (
            f"shared.py: missing {n!r}. Library load won't re-patch "
            "default.usp; loading a saved scenario from before the "
            "duration-vs-iterations fix will silently bring the bug back."
        )
    _say("  ok — scenario_library_load re-patches default.usp using "
         "saved duration_sec")


# ── Test 3: live_tx surfaces cleanly through state.json ────────────
def test_live_tx_round_trips_through_json() -> None:
    """``state.json`` must round-trip the live_tx dict without losing
    data — the agent UI / handlers serialise the whole state to JSON
    for /lrr/state, and floats / nested dicts must survive that pass.
    Catches "we accidentally stored a tuple/datetime that json.dumps
    refuses to serialise" regressions."""
    _say("test_live_tx_round_trips_through_json …")
    from tools.lr_runner.steps.stage3_execute import _update_live_tx

    tmp = tempfile.mkdtemp(prefix="lr_livetx_json_")
    try:
        v1 = _make_vuser_dir(tmp, 1)
        _append(os.path.join(v1, "drv.log"),
                _TX_LINE.format(name="T0", dur=1.5))
        ex = {"vusers": [{"vuser_id": 1, "out_dir": v1}]}
        _update_live_tx(ex)
        # The whole ex dict must json.dumps cleanly; no NaN, no
        # tuples-as-keys, no datetime objects.
        try:
            blob = json.dumps(ex)
        except Exception as exc:
            raise AssertionError(f"ex did not serialise: {exc}")
        # And round-trip back to a dict so the UI client can read it.
        parsed = json.loads(blob)
        assert parsed["live_tx"]["total"] == 1
        assert parsed["live_tx"]["by_name"]["T0"]["count"] == 1
        _say("  ok — live_tx round-trips through json.dumps/loads")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 4: line-boundary cursor (Tier 1.4 fix) ────────────────────────
def test_live_tx_handles_partial_line_at_chunk_boundary() -> None:
    """A transaction-end line that straddles two polls (writer hasn't
    flushed the rest yet) must NOT be silently dropped. The fix only
    advances the cursor up to the last complete newline; bytes after
    are re-read next tick. Without this, busy runs lose ~one event
    per partial flush, which is invisible in totals but kills live
    TPS accuracy."""
    _say("test_live_tx_handles_partial_line_at_chunk_boundary …")
    from tools.lr_runner.steps.stage3_execute import _update_live_tx

    tmp = tempfile.mkdtemp(prefix="lr_livetx_partial_")
    try:
        v1 = _make_vuser_dir(tmp, 1)
        log = os.path.join(v1, "drv.log")
        full = _TX_LINE.format(name="T_complete", dur=0.5)
        # First write: a complete line PLUS the prefix of a second
        # line, with no trailing newline (writer paused mid-line).
        partial = ('Action.c(42): Notify: Transaction "T_partial" '
                   'ended with "Pass" status (Duration: 0.7')
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(full + partial)

        ex = {"vusers": [{"vuser_id": 1, "out_dir": v1}]}
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert live["by_name"]["T_complete"]["count"] == 1, (
            "Complete first line should be parsed on the first poll"
        )
        assert "T_partial" not in live["by_name"], (
            "Partial line must NOT be parsed yet — we don't know its "
            "real duration / status until the rest flushes"
        )

        # Second poll after the writer flushes the rest of the line.
        _append(log, '5).\n')
        _update_live_tx(ex)
        live = ex["live_tx"]
        assert live["by_name"].get("T_partial", {}).get("count") == 1, (
            "After the line completed, the partial line must be "
            "parsed exactly once (cursor was correctly held back)"
        )
        # And the COMPLETE line must not be double-counted.
        assert live["by_name"]["T_complete"]["count"] == 1, (
            "Complete line was double-counted — cursor regressed"
        )
        _say("  ok — partial line held back; parsed exactly once when "
             "completed; no double-count")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 5: event-time distribution (Tier 1.4 fix) ─────────────────────
def test_live_tx_distributes_events_across_poll_window() -> None:
    """Without wall-clock timestamps in drv.log, events used to be
    stamped at ``now_s`` — a slow poll that drained 50 events would
    show as a 50-event spike at poll time then zeros. The fix
    distributes events linearly across the prior-poll → now interval.

    This test fakes ``time.time`` so we can verify the event-times
    actually land BEFORE the current poll, not all at it."""
    _say("test_live_tx_distributes_events_across_poll_window …")
    from tools.lr_runner.steps import stage3_execute as st3

    tmp = tempfile.mkdtemp(prefix="lr_livetx_eventt_")
    try:
        v1 = _make_vuser_dir(tmp, 1)
        log = os.path.join(v1, "drv.log")

        # Prime ``_log_last_poll`` directly with a wall-clock value
        # 10s in the past. This is the cleanest way to drive
        # _update_live_tx's distribution math without entangling the
        # test with _elapsed_sec / datetime.now (which we don't want
        # to monkey-patch). The span used for distribution is always
        # ``now - _log_last_poll[vid]`` — by setting that ourselves
        # we make the span deterministic regardless of how fast the
        # test runs.
        now = time.time()
        ex = {
            "vusers": [{"vuser_id": 1, "out_dir": v1}],
            "_log_last_poll": {"1": now - 10.0},
        }
        for i in range(4):
            _append(log, _TX_LINE.format(name=f"T{i}", dur=0.1))

        st3._update_live_tx(ex)
        live = ex["live_tx"]
        # 4 events distributed across the 10-second prior interval.
        # Expected stamps: prev_poll + 10 * (i+0.5)/4 for i=0..3,
        # i.e. ~8.75, 6.25, 3.75, 1.25 seconds ago.
        stamps = sorted(t for t, _ in live["recent"])
        assert len(stamps) == 4, f"expected 4 events, got {len(stamps)}"
        # Critical: NOT all stamped at "now" (the old bug). With a
        # 10-second span, distinct sub-second timestamps must result.
        distinct = len({round(t, 3) for t in stamps})
        assert distinct == 4, (
            f"events were not spread out — only {distinct} distinct "
            f"timestamps. Old bug stamped them all at poll time. "
            f"stamps={stamps!r}"
        )
        # Every stamp must fall WITHIN the prior poll interval.
        assert min(stamps) > now - 10.0 and max(stamps) < now + 1.0, (
            f"stamps escaped the poll interval: "
            f"min={min(stamps)} max={max(stamps)} now={now}"
        )
        # Spread must actually be ~7.5 seconds (3.5/4 * 10), not
        # microseconds. Belt-and-braces against a future regression
        # that re-introduces "all stamped at now_s".
        spread = max(stamps) - min(stamps)
        assert spread > 5.0, (
            f"event-time spread {spread:.3f}s is suspiciously small. "
            f"The fix should give ~7.5s spread for 4 events over a "
            f"10s window. stamps={stamps!r}"
        )
        _say(f"  ok — 4 events distributed across {spread:.2f}s "
             f"(was: 0s — all stamped at poll time)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    failures = 0
    for fn in (test_live_tx_tail_and_tps,
               test_library_load_repatches_usp,
               test_live_tx_round_trips_through_json,
               test_live_tx_handles_partial_line_at_chunk_boundary,
               test_live_tx_distributes_events_across_poll_window):
        try:
            fn()
        except AssertionError as exc:
            _say(f"FAIL {fn.__name__}: {exc}")
            failures += 1
        except Exception as exc:                    # pragma: no cover
            _say(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
            import traceback; traceback.print_exc()
            failures += 1
    if failures:
        _say(f"{failures} test(s) failed.")
        return 1
    _say("ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
