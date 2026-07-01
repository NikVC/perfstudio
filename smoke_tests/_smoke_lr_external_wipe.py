"""Smoke test for the agent's external-wipe detection in the execute node.

Pins the regression that confused the user with the message
``Execution ended without success (status=idle, exit_code=None)``.

Background
----------
The agent's execute node poll loop reloads the LR Runner state from
disk on every tick so a UI-driven cancel (POST ``/lrr/execute_cancel``)
isn't clobbered by the agent's in-memory copy. That's correct in
isolation, but it doesn't distinguish between two very different
events that BOTH leave the disk state in a non-running shape:

  1. User clicked **Cancel run** -> ``execution.status = "cancelled"``,
     ``run_id`` preserved, vuser pids killed.
  2. User clicked **Full reset** -> ``execution`` wiped to defaults,
     ``run_id = None``, ``status = "idle"``, vuser pids LEFT RUNNING.

Pre-fix, the loop saw ``status = "idle"`` for case #2 and exited with
the bare error message above. The 5 mdrv.exe processes the agent
spawned kept running on the user's box as zombies.

The fix: snapshot ``run_id`` when ``stage3_execute.run`` returns; on
each tick, if the disk state's ``execution.run_id`` no longer matches
ours, treat it as an external wipe -> kill our in-flight vusers via
``stage3_execute.cancel`` (using OUR last-known good in-memory state)
-> mark the node cancelled with a clear "Full reset clicked while
running" message.

What we pin here
----------------
  * The wipe-detection branch in ``execute.run`` fires when
    ``run_id`` disappears mid-loop.
  * It calls ``stage3_execute.cancel`` so the in-flight vusers are
    stopped (no zombies).
  * The node ends in ``cancelled`` (not ``error``) and the trace
    carries an ``execute.external_wipe`` event with both run_ids.
  * The non-wiped case (run_id stays the same) is unaffected.
"""

from __future__ import annotations

import os
import sys
import threading
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# Force UTF-8 console so trace arrows render on Windows.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from unittest import mock  # noqa: E402

from tools.lr_agent.nodes import execute as exec_node  # noqa: E402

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


def _agent_state(run_id_we_started: str = "agent_test") -> dict:
    """Minimal agent state shape the execute node expects. Mirrors
    what the runner thread builds in production but trimmed to just
    the keys the node touches, so the test stays focused on the
    wipe-detection branch and doesn't drag in the full graph."""
    return {
        "schema": 1,
        "run_id": run_id_we_started,
        "status": "running",
        "current_node": None,
        "nodes": {
            "execute": {
                "status": "pending",
                "message": "",
                "started_at": None,
                "ended_at": None,
                "attempts": 0,
                "details": {},
            },
        },
        "trace": [],
        "inputs": {"scenario": {"vusers": 5, "duration_sec": 60}},
    }


def _running_runner_state(run_id: str) -> dict:
    """Shape ``stage3_execute.run`` would have left in-memory after
    spawning vusers — status=running, a populated vusers list, etc.
    The poll-time wipe-detection branch needs ``vusers`` to have
    fake pids it can call ``cancel`` on without raising."""
    return {
        "execution": {
            "run_id":           run_id,
            "status":           "running",
            "mode":             "headless",
            "vusers_planned":   5,
            "vusers_spawned":   5,
            "vusers_done":      0,
            "duration_sec":     60,
            "started_at":       "2026-05-29T12:54:33+00:00",
            "vusers": [
                # Fake vusers with pids the cancel branch will try to
                # kill via kill_pid; we mock kill_pid below so these
                # don't have to be real.
                {"vuser_id": i + 1, "pid": 90000 + i,
                 "out_dir": f"/tmp/vu_{i + 1}",
                 "log_path": f"/tmp/vu_{i + 1}/drv.log",
                 "ended_at": None}
                for i in range(5)
            ],
        },
        "stages": {"execute": {"status": "running",
                               "message": "Running…",
                               "ts": ""}},
    }


def _wiped_runner_state() -> dict:
    """Shape the LR Runner state.json takes after ``/lrr/reset``:
    everything reset to default, run_id None, status idle."""
    return {
        "execution": {
            "run_id":           None,
            "status":           "idle",
            "mode":             "headless",
            "vusers_planned":   0,
            "vusers_spawned":   0,
            "vusers_done":      0,
            "vusers":           [],
        },
        "stages": {"execute": {"status": "pending",
                               "message": "",
                               "ts": None}},
    }


def test_external_wipe_kills_vusers_and_marks_cancelled() -> None:
    """The exact scenario the user hit: Full reset clicked mid-run.

    We let the FIRST poll see the wiped state (run_id=None) so the
    branch fires immediately instead of dragging the test through 60s
    of live polling. Pins:
      * ``execute.external_wipe`` trace event was emitted
      * ``stage3_execute.cancel`` was called with OUR run_id's vusers
      * the node ends in ``cancelled``, not ``error``
      * the node message tells the user what happened (mentions
        "Full reset" / "external") so they aren't left guessing
    """
    print("[Full-reset-while-running -> wipe detected, vusers killed, "
          "node cancelled]")

    our_run_id = "run_smoke_wipe"
    state_agent = _agent_state(run_id_we_started="agent_smoke")

    # ── Mocks ────────────────────────────────────────────────────────────
    # ``stage3_execute.run`` should leave a populated in-memory copy
    # so the wipe branch has vusers to kill. ``stage3_execute.cancel``
    # is the spy we assert on. ``stage3_execute.poll`` shouldn't run
    # in the wipe branch but we wire it anyway so any test that
    # exercises the non-wipe path doesn't blow up.
    cancel_calls = []

    def fake_run(state):
        state.update(_running_runner_state(our_run_id))
        return {"ok": True, "blocked": False}

    def fake_cancel(state):
        cancel_calls.append(state)
        ex = state.get("execution") or {}
        ex["status"] = "cancelled"
        return {"ok": True}

    def fake_poll(state):
        return {}

    # ``shared.load_state`` returns the WIPED state on every call —
    # the test's whole point is that even the FIRST tick sees the
    # wipe and the loop bails immediately.
    def fake_load_state():
        return _wiped_runner_state()

    saved_runner_states: list[dict] = []
    def fake_save_state(state):
        # Capture so we can assert the agent stamped a ``cancelled``
        # execution back on the runner state after the wipe (Fix 3).
        saved_runner_states.append(state)
        return None

    save_state_calls = []

    def fake_persist_agent(state):
        save_state_calls.append(state)

    # ``now_iso`` is read off the ``lrr_shared`` mock — since the
    # test patches the whole module, give the mock a real callable
    # so the cancellation write-back actually emits a string.
    def fake_now_iso():
        return "2026-06-02T06:07:43Z"

    with mock.patch.object(exec_node, "stage3_execute") as m_stage3, \
         mock.patch.object(exec_node, "lrr_shared") as m_lrr, \
         mock.patch.object(exec_node, "_persist_agent",
                           side_effect=fake_persist_agent), \
         mock.patch.object(exec_node, "save_state",
                           side_effect=lambda s: None):
        m_stage3.run = fake_run
        m_stage3.cancel = fake_cancel
        m_stage3.poll = fake_poll
        m_lrr.load_state = fake_load_state
        m_lrr.save_state = fake_save_state
        m_lrr.now_iso    = fake_now_iso

        cancel_evt = threading.Event()
        result = exec_node.run(state_agent, cancel_flag=cancel_evt)

    # ── Assertions ───────────────────────────────────────────────────────
    _assert(result.get("_halt") is True,
            "node returns _halt=True so the graph stops cleanly "
            "(it's not a soft pass)")
    _assert(len(cancel_calls) == 1,
            f"stage3_execute.cancel called exactly once (got "
            f"{len(cancel_calls)})")
    if cancel_calls:
        cancelled = cancel_calls[0].get("execution") or {}
        _assert(cancelled.get("run_id") == our_run_id,
                f"cancel was passed OUR last-known good state with "
                f"run_id={our_run_id!r} (got {cancelled.get('run_id')!r}) — "
                f"cancelling against the wiped state would have a "
                f"vusers list of [] and leave the real mdrv pids "
                f"running")
        live_vusers = [v for v in (cancelled.get("vusers") or [])
                       if v.get("pid")]
        _assert(len(live_vusers) == 5,
                f"cancel saw 5 vusers from our in-memory state (got "
                f"{len(live_vusers)})")

    node = state_agent["nodes"]["execute"]
    _assert(node.get("status") == "cancelled",
            f"node status is 'cancelled' (got {node.get('status')!r}) — "
            f"NOT 'error'; the run was reset, not crashed")
    msg = node.get("message") or ""
    _assert("Full reset" in msg or "reset externally" in msg,
            f"node message tells the user what happened, got: {msg!r}")

    # Trace event for the wipe — what an SRE would grep for if this
    # ever happened again.
    wipe_traces = [t for t in state_agent.get("trace") or []
                   if t.get("event") == "execute.external_wipe"]
    _assert(len(wipe_traces) == 1,
            f"exactly one execute.external_wipe trace event "
            f"(got {len(wipe_traces)})")
    if wipe_traces:
        details = wipe_traces[0].get("details") or {}
        _assert(details.get("our_run_id") == our_run_id,
                f"trace records our run_id={our_run_id!r} "
                f"(got {details.get('our_run_id')!r}) so post-mortem "
                f"can correlate with the run logs")
        _assert(details.get("disk_run_id") is None,
                f"trace records disk_run_id was None at the wipe "
                f"(got {details.get('disk_run_id')!r})")

    # ── Fix 3 assertions: cancellation is written back to disk ────────
    #
    # Pre-fix the agent only called ``cancel`` on its in-memory copy
    # of the runner state — the on-disk runner state.json was never
    # updated. The LR Runner page would then poll forever showing
    # ``stages.execute.status = 'running'`` even though the vusers
    # were dead, because nothing on disk had told the runner it was
    # over. We now explicitly stamp a ``cancelled`` execution onto
    # the freshly-loaded disk state and save it back.
    persisted = [s for s in saved_runner_states
                 if (s.get("execution") or {}).get("status") == "cancelled"]
    _assert(len(persisted) >= 1,
            f"cancellation was persisted back to the LR Runner state "
            f"(got {len(persisted)} save calls with status=cancelled out "
            f"of {len(saved_runner_states)} total) — without this fix "
            f"the runner UI would show Stage 4 stuck on 'running' forever")
    if persisted:
        ex = persisted[-1].get("execution") or {}
        _assert(ex.get("run_id") == our_run_id,
                f"persisted execution carries OUR run_id={our_run_id!r} "
                f"(got {ex.get('run_id')!r}) — runner UI can now correlate "
                f"its log/results path back to the cancelled run")
        _assert(ex.get("cancelled_by") == "external_state_wipe",
                f"persisted execution tags cancelled_by=external_state_wipe "
                f"(got {ex.get('cancelled_by')!r}) so the runner UI / a "
                f"future operator log-grep can tell apart 'user clicked "
                f"Cancel' from 'Full reset clicked while running'")
        stages = persisted[-1].get("stages") or {}
        _assert((stages.get("execute") or {}).get("status") == "cancelled",
                f"stages.execute.status flipped to 'cancelled' on disk "
                f"(got {(stages.get('execute') or {}).get('status')!r}) — "
                f"the LR Runner page reads stages.execute, not just "
                f"execution.status, so both must update in lock-step")


def test_normal_finished_run_unaffected_by_wipe_check() -> None:
    """Sanity: a happy-path run where ``run_id`` stays the same
    must NOT take the wipe branch. This pins that the new check
    didn't accidentally trigger on a finished run."""
    print("[happy path: run_id matches, wipe branch is skipped]")

    our_run_id = "run_smoke_happy"
    state_agent = _agent_state(run_id_we_started="agent_happy")

    cancel_calls = []

    def fake_run(state):
        state.update(_running_runner_state(our_run_id))
        return {"ok": True, "blocked": False}

    # First poll: still running, same run_id. Second poll: finished.
    poll_count = {"n": 0}
    finished_state = {
        "execution": {
            "run_id":         our_run_id,
            "status":         "finished",
            "mode":           "headless",
            "vusers_planned": 5,
            "vusers_spawned": 5,
            "vusers_done":    5,
            "exit_code":      0,
            "summary": {
                "vusers_planned":   5,
                "ok_vusers":        5,
                "vusers_spawned":   5,
                "vusers_done":      5,
                "total_errors":     0,
                "avg_elapsed_sec":  0.5,
            },
        },
        "stages": {"execute": {"status": "ok",
                               "message": "done",
                               "ts": ""}},
    }

    def fake_load_state():
        poll_count["n"] += 1
        # Tick 1 — still running, our run_id (no wipe).
        # Tick 2 — finished cleanly.
        if poll_count["n"] >= 2:
            return finished_state
        return _running_runner_state(our_run_id)

    def fake_cancel(state):
        cancel_calls.append(state)
        return {"ok": True}

    def fake_poll(state):
        return {}

    # Patch the in-loop sleep so the test runs in <1s.
    with mock.patch.object(exec_node, "stage3_execute") as m_stage3, \
         mock.patch.object(exec_node, "lrr_shared") as m_lrr, \
         mock.patch.object(exec_node, "time") as m_time, \
         mock.patch.object(exec_node, "save_state",
                           side_effect=lambda s: None):
        m_stage3.run = fake_run
        m_stage3.cancel = fake_cancel
        m_stage3.poll = fake_poll
        m_lrr.load_state = fake_load_state
        m_lrr.save_state = lambda _s: None
        # Real time.time so elapsed math works; just kill sleep.
        import time as real_time
        m_time.time = real_time.time
        m_time.sleep = lambda _s: None

        cancel_evt = threading.Event()
        result = exec_node.run(state_agent, cancel_flag=cancel_evt)

    _assert(len(cancel_calls) == 0,
            f"happy path NEVER calls cancel (got {len(cancel_calls)} "
            f"call(s)) — wipe branch must not fire when run_id matches")
    node = state_agent["nodes"]["execute"]
    _assert(node.get("status") == "ok",
            f"node ends in 'ok' (got {node.get('status')!r}) — wipe "
            f"detection didn't false-trigger and abort the happy path")
    _assert(result == {} or result is None,
            f"happy path returns empty delta, no _halt (got {result!r})")
    wipe_traces = [t for t in state_agent.get("trace") or []
                   if t.get("event") == "execute.external_wipe"]
    _assert(len(wipe_traces) == 0,
            f"no execute.external_wipe trace on happy path "
            f"(got {len(wipe_traces)})")


def _main() -> int:
    test_external_wipe_kills_vusers_and_marks_cancelled()
    test_normal_finished_run_unaffected_by_wipe_check()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
