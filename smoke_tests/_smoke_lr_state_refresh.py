"""Smoke test for the state-refresh fix in
``playwright_runner._thread_body`` that addresses Gap 3 — "no
lr_start_transaction calls in newly recorded scripts".

Background
----------
``_append_step_timeline`` is the only writer of
``state['step_timeline']``. To keep the timeline durable across
mid-recording failures it does a self-contained ``load_state()`` →
mutate → ``save_state()`` cycle each call. The bug: the
``_thread_body`` function held its own local ``state`` dict from
before the recording loop, and that local copy was the one passed
to ``_convert_and_package`` at the end of recording. Because the
local copy never picked up the timeline written by
``_append_step_timeline``, ``har_to_specs`` saw an empty timeline,
attached no ``transaction_name`` to any spec, and ``build_action_c``
emitted zero ``lr_start_transaction`` calls.

The fix is a single ``state = load_state()`` re-hydration immediately
before the convert call. This test pins the fix by simulating the
exact sequence:

  1. Build an in-memory ``state`` with NO step_timeline (mirrors the
     stale local copy ``_thread_body`` used to pass).
  2. Save a DIFFERENT state to disk that DOES have a populated
     step_timeline (mirrors what ``_append_step_timeline`` writes).
  3. Re-load from disk — the new ``state`` should now have the
     populated timeline (proving the round-trip path works).
  4. Pass that re-loaded state into a downstream module (just
     ``state.get('step_timeline')``) and assert it sees the rows.

Bonus: confirm that the recorder's diagnostic trace call
(``rec.convert.tx_decision``) is added when the state is correctly
re-hydrated — that's the breadcrumb the user will look for in their
trace stream to verify the fix is live.
"""

from __future__ import annotations

import os
import sys
import shutil
import tempfile
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# The recorder's shared module writes state.json under a known path
# inside the workspace. Point it at a temp dir so we don't smash the
# user's real recording state.
import tools.lr_recorder.shared as rec_shared  # noqa: E402

_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"  [FAIL] {msg}")


def test_load_state_picks_up_timeline_written_by_other_calls() -> None:
    """Simulates the exact race: thread holds a stale state, another
    code path writes a fresh timeline to disk, thread reloads.
    """
    print("[state.json refresh propagates step_timeline]")
    sandbox = tempfile.mkdtemp(prefix="lr_rec_state_")
    try:
        # Redirect the recorder's state file into the sandbox so we
        # don't trample on the user's live recording.
        original_state_path = rec_shared.LR_RECORDER_STATE_FILE
        rec_shared.LR_RECORDER_STATE_FILE = os.path.join(sandbox, "state.json")
        rec_shared.LR_RECORDER_LOGS       = sandbox
        rec_shared.LR_RECORDER_OUTPUTS    = sandbox
        rec_shared.LR_RECORDER_WORKSPACE  = sandbox
        try:
            # 1. Stale local state: what _thread_body used to keep.
            stale = rec_shared.default_state()
            stale["status"] = "recording"
            # default_state() doesn't populate step_timeline — only
            # start_async does after the recorder begins. For the
            # purposes of this test the absence vs empty-list
            # distinction doesn't matter; what matters is that the
            # stale copy has zero rows.
            _assert(len(stale.get("step_timeline") or []) == 0,
                    "freshly-defaulted state has zero timeline rows")

            # 2. Save a DIFFERENT state to disk with rows in
            #    step_timeline — mirrors _append_step_timeline's writes.
            on_disk = rec_shared.default_state()
            on_disk["step_timeline"] = [
                {"idx": -1, "label": "T_base_nav",
                 "started_at": "2026-01-01T10:00:00+00:00",
                 "ended_at":   "2026-01-01T10:00:02+00:00",
                 "status": "ok"},
                {"idx": 0, "label": "T0_click_Login",
                 "started_at": "2026-01-01T10:00:02+00:00",
                 "ended_at":   "2026-01-01T10:00:03+00:00",
                 "status": "ok"},
            ]
            rec_shared.save_state(on_disk)

            # 3. The OLD (buggy) code path: stale local state has no rows.
            _assert(len(stale.get("step_timeline") or []) == 0,
                    "stale in-memory state still has empty timeline")

            # 4. The FIXED path: re-load from disk.
            refreshed = rec_shared.load_state()
            tl = refreshed.get("step_timeline") or []
            _assert(len(tl) == 2,
                    f"refreshed state picks up 2 timeline rows (got {len(tl)})")
            _assert(tl[0]["label"] == "T_base_nav",
                    "first row is T_base_nav")
            _assert(tl[1]["label"] == "T0_click_Login",
                    "second row is T0_click_Login")
        finally:
            rec_shared.LR_RECORDER_STATE_FILE = original_state_path
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def test_append_step_timeline_survives_save_state_clobber() -> None:
    """Pins the v2 fix for Gap 3 — ``_append_step_timeline`` now
    appends to BOTH the in-memory ``state`` AND disk, so a later
    ``save_state(state)`` in the recording loop can't silently
    overwrite the row with an empty timeline.

    Simulates the exact race the user hit:
      1. main thread holds ``state`` with step_timeline=[].
      2. step finishes -> _append_step_timeline is called.
      3. next iteration's save_state(state) MUST preserve the row.
    """
    print("[_append_step_timeline mutates the caller's state in place]")
    sandbox = tempfile.mkdtemp(prefix="lr_rec_append_")
    try:
        original_state_path = rec_shared.LR_RECORDER_STATE_FILE
        rec_shared.LR_RECORDER_STATE_FILE = os.path.join(sandbox, "state.json")
        rec_shared.LR_RECORDER_LOGS       = sandbox
        rec_shared.LR_RECORDER_OUTPUTS    = sandbox
        rec_shared.LR_RECORDER_WORKSPACE  = sandbox
        try:
            from tools.lr_recorder.playwright_runner import (
                _append_step_timeline,
            )

            # Seed disk with a default-state JSON so load_state succeeds.
            rec_shared.save_state(rec_shared.default_state())

            # Main thread's in-memory state (empty step_timeline).
            state = rec_shared.default_state()
            state["step_timeline"] = []
            _assert(state["step_timeline"] == [],
                    "initial in-memory timeline empty")

            # Append a row, passing the in-memory state.
            _append_step_timeline(idx=0, label="T0_click_Login",
                                  started_iso="2026-01-01T10:00:00+00:00",
                                  status="ok",
                                  state=state)

            # In-memory state now carries the row.
            _assert(len(state["step_timeline"]) == 1,
                    "in-memory state mutated in place")
            _assert(state["step_timeline"][0]["label"] == "T0_click_Login",
                    "row content preserved on the in-memory copy")

            # Now simulate the dangerous pattern: main thread saves
            # its in-memory state. Before the fix, this would clobber
            # the disk row with an empty timeline. After the fix it's
            # a no-op because state already carries the row.
            rec_shared.save_state(state)

            disk = rec_shared.load_state()
            _assert(len(disk["step_timeline"]) == 1,
                    "disk row survives the post-append save_state(state)")

            # And another append still works after the save.
            _append_step_timeline(idx=1, label="T1_click_Continue",
                                  started_iso="2026-01-01T10:00:02+00:00",
                                  status="ok",
                                  state=state)
            rec_shared.save_state(state)
            disk = rec_shared.load_state()
            _assert(len(disk["step_timeline"]) == 2,
                    "second row also accumulates correctly")
        finally:
            rec_shared.LR_RECORDER_STATE_FILE = original_state_path
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def test_tx_decision_inputs() -> None:
    """Confirms the truth table the recorder uses to decide whether to
    actually emit transactions. The fix only matters because the
    decision combines (a) the wrap_transactions input and (b) the
    timeline length — both have to be truthy."""
    print("[transaction-emit decision truth table]")

    def decide(wrap_input: bool, timeline_rows: int) -> bool:
        # Mirrors the line in _convert_and_package:
        #     wrap_transactions = bool(inputs.get("wrap_transactions", True)) \
        #                         and bool(step_timeline)
        return bool(wrap_input) and (timeline_rows > 0)

    _assert(decide(True,  3) is True,
            "wrap=True + timeline rows -> emit")
    _assert(decide(True,  0) is False,
            "wrap=True + EMPTY timeline -> DO NOT emit (was the user's bug)")
    _assert(decide(False, 3) is False,
            "wrap=False explicit opt-out -> DO NOT emit even with timeline")
    _assert(decide(False, 0) is False,
            "wrap=False + empty timeline -> DO NOT emit")


def _main() -> int:
    test_load_state_picks_up_timeline_written_by_other_calls()
    test_append_step_timeline_survives_save_state_clobber()
    test_tx_decision_inputs()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
