"""Smoke test for the cancel-before-wipe guard on ``/lrr/reset``.

Pins the regression that left silent zombie ``mdrv.exe`` processes
running after the user clicked "Full reset" while a load test was
in flight. Two layers of defense:

  1. **Backend** (this file): ``_handle_reset`` checks the disk
     state for ``execution.status="running"`` and, if found, calls
     ``stage3_execute.cancel`` BEFORE the wipe. The response now
     carries a ``cancelled_run`` summary with ``killed_pids`` so
     the UI can surface "we cancelled N vusers".
  2. **Frontend** (smoke_lr_chrome): the Full-reset modal probes
     ``/agent/state`` + ``/lrr/state`` on open and adapts copy /
     button label when a run is in flight, then issues the
     cancels BEFORE the resets in its confirm handler.

What we pin here
----------------
  * Idle reset: backend reports ``cancelled_run.cancelled=False``,
    no cancel side-effects.
  * Running reset: backend calls ``stage3_execute.cancel`` exactly
    once with the loaded state, the response surfaces the
    ``killed_pids`` count, and the post-wipe state is back to
    defaults.
  * Cancel failure doesn't block the wipe (so a user who clicks
    reset can always recover, even if the engine misbehaves).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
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


def _isolated_workspace():
    """Return ``(tmp_root, restore)`` so each test runs in its own
    workspace. Patches the lr_runner shared paths so ``load_state``
    / ``save_state`` don't touch the real workspace and thus don't
    interfere with the user's actual state.json."""
    tmp = tempfile.mkdtemp(prefix="lr_reset_smoke_")
    workspace = os.path.join(tmp, "workspace")
    outputs   = os.path.join(tmp, "outputs")
    state     = os.path.join(workspace, "state.json")
    os.makedirs(workspace, exist_ok=True)
    os.makedirs(outputs, exist_ok=True)
    return tmp, workspace, outputs, state


def _captured_send_json():
    """Return ``(send_json_callable, captured_list)`` so tests can
    assert exactly what the handler tried to write back to the
    HTTP client."""
    captured = []

    def send(obj, status=None):
        # Match the real signature in handlers (status is sometimes
        # passed positionally, sometimes left at default 200).
        captured.append((obj, status))
    return send, captured


def test_idle_reset_does_not_invoke_cancel() -> None:
    """When no run is in flight, the cancel branch is a no-op."""
    print("[idle reset: no cancel side-effects]")
    tmp, workspace, outputs, state_file = _isolated_workspace()
    try:
        # Pre-seed an idle state file (the default lr_runner state
        # shape with execution.status=idle).
        from tools.lr_runner.shared import default_state
        idle = default_state()
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(idle, fh)

        cancel_calls = []

        with mock.patch("tools.lr_runner.handlers.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.handlers.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_STATE_FILE",
                        state_file), \
             mock.patch("tools.lr_runner.handlers.stage3_execute") as m_st3:
            m_st3.cancel = lambda s: cancel_calls.append(s)

            from tools.lr_runner import handlers as h
            send, captured = _captured_send_json()
            h._handle_reset(send)

        _assert(len(cancel_calls) == 0,
                f"cancel was NOT called (got {len(cancel_calls)} call(s)) "
                f"— idle path must not pay for the engine round-trip")
        _assert(len(captured) == 1,
                f"handler sent exactly one response (got {len(captured)})")
        body = (captured[0][0] if captured else {}) or {}
        _assert(body.get("ok") is True,
                f"response is ok=True (got {body.get('ok')!r})")
        cs = body.get("cancelled_run") or {}
        _assert(cs.get("cancelled") is False,
                f"cancelled_run.cancelled=False on idle reset "
                f"(got {cs.get('cancelled')!r})")
        _assert(cs.get("killed_pids") == 0,
                f"cancelled_run.killed_pids=0 on idle reset "
                f"(got {cs.get('killed_pids')!r})")
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)


def test_running_reset_cancels_first_then_wipes() -> None:
    """The whole reason this guard exists. Running execution +
    reset click must call cancel before wiping, surface the
    killed-pid count, and end with the workspace cleared."""
    print("[running reset: cancel fires first, killed_pids surfaced]")
    tmp, workspace, outputs, state_file = _isolated_workspace()
    try:
        # Pre-seed a state file as if execute is mid-flight: 5
        # vusers, 3 of them with live pids the cancel branch
        # should report as "killed".
        from tools.lr_runner.shared import default_state
        running = default_state()
        running["execution"] = {
            "run_id":           "run_smoke_running",
            "status":           "running",
            "mode":             "headless",
            "vusers_planned":   5,
            "vusers_spawned":   5,
            "vusers_done":      0,
            "duration_sec":     60,
            "vusers": [
                {"vuser_id": 1, "pid": 99001, "ended_at": None},
                {"vuser_id": 2, "pid": 99002, "ended_at": None},
                {"vuser_id": 3, "pid": 99003, "ended_at": None},
                {"vuser_id": 4, "pid": None,
                 "ended_at": "2026-05-29T12:00:00Z"},  # already done
                {"vuser_id": 5, "pid": None,
                 "ended_at": "2026-05-29T12:00:01Z"},  # already done
            ],
        }
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(running, fh)

        cancel_calls = []

        def fake_cancel(state):
            cancel_calls.append(state)
            ex = state.get("execution") or {}
            ex["status"] = "cancelled"
            return {"ok": True, "message": "Cancelled."}

        # poll_pid is called in the post-cancel wait loop — return
        # "not alive" immediately so the wait short-circuits and the
        # smoke test doesn't take 3 real seconds.
        def fake_poll_pid(p):
            return {"alive": False, "exit_code": -1}

        with mock.patch("tools.lr_runner.handlers.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.handlers.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_STATE_FILE",
                        state_file), \
             mock.patch("tools.lr_runner.handlers.stage3_execute") as m_st3, \
             mock.patch("tools.lr_runner.lr_proc.poll_pid",
                        side_effect=fake_poll_pid):
            m_st3.cancel = fake_cancel

            from tools.lr_runner import handlers as h
            send, captured = _captured_send_json()
            h._handle_reset(send)

        # ── Cancel side-effects ─────────────────────────────────────
        _assert(len(cancel_calls) == 1,
                f"cancel was called exactly once before the wipe "
                f"(got {len(cancel_calls)} call(s))")
        if cancel_calls:
            cancelled_state = cancel_calls[0] or {}
            ex = cancelled_state.get("execution") or {}
            _assert(ex.get("run_id") == "run_smoke_running",
                    f"cancel was passed our run_id "
                    f"(got {ex.get('run_id')!r})")
            live_vusers = [v for v in (ex.get("vusers") or [])
                           if v.get("pid") and not v.get("ended_at")]
            _assert(len(live_vusers) == 3,
                    f"cancel saw the 3 still-alive vusers "
                    f"(got {len(live_vusers)})")

        # ── Response shape ─────────────────────────────────────────
        _assert(len(captured) == 1,
                f"handler sent one response (got {len(captured)})")
        body = (captured[0][0] if captured else {}) or {}
        _assert(body.get("ok") is True,
                f"response is ok=True even on the running path "
                f"(got {body.get('ok')!r}) — reset must always succeed "
                f"so the user can always recover")
        cs = body.get("cancelled_run") or {}
        _assert(cs.get("cancelled") is True,
                f"cancelled_run.cancelled=True surfaces what we did "
                f"(got {cs.get('cancelled')!r})")
        _assert(cs.get("killed_pids") == 3,
                f"cancelled_run.killed_pids=3 reports the count of live "
                f"vuser pids we asked the engine to terminate "
                f"(got {cs.get('killed_pids')!r})")
        _assert("Cancelled in-flight run" in (body.get("message") or ""),
                f"message tells the user we cancelled before wiping "
                f"(got {body.get('message')!r})")

        # ── Post-wipe state ────────────────────────────────────────
        # state.json must now be the default shape so the next run
        # starts clean. This is the "wipe" half of the transaction.
        with open(state_file, encoding="utf-8") as fh:
            after = json.load(fh)
        _assert((after.get("execution") or {}).get("status") == "idle",
                f"state.json's execution.status is back to idle "
                f"(got {(after.get('execution') or {}).get('status')!r})")
        _assert((after.get("execution") or {}).get("run_id") is None,
                f"run_id wiped (got "
                f"{(after.get('execution') or {}).get('run_id')!r})")
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)


def test_cancel_failure_does_not_block_wipe() -> None:
    """If the engine's cancel branch raises (e.g. mdrv.exe is
    already gone but we still THINK status=running), the reset
    must still complete so the user can always recover. We
    surface ``cancelled=False`` to record that the cancel
    didn't actually run."""
    print("[cancel raises: wipe still completes, response is ok=True]")
    tmp, workspace, outputs, state_file = _isolated_workspace()
    try:
        from tools.lr_runner.shared import default_state
        running = default_state()
        running["execution"]["status"] = "running"
        running["execution"]["run_id"] = "run_smoke_failing"
        running["execution"]["vusers"] = [
            {"vuser_id": 1, "pid": 88000, "ended_at": None},
        ]
        with open(state_file, "w", encoding="utf-8") as fh:
            json.dump(running, fh)

        def boom_cancel(state):
            raise RuntimeError("simulated engine crash on cancel")

        with mock.patch("tools.lr_runner.handlers.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.handlers.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_WORKSPACE",
                        workspace), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_OUTPUTS",
                        outputs), \
             mock.patch("tools.lr_runner.shared.LR_RUNNER_STATE_FILE",
                        state_file), \
             mock.patch("tools.lr_runner.handlers.stage3_execute") as m_st3:
            m_st3.cancel = boom_cancel

            from tools.lr_runner import handlers as h
            send, captured = _captured_send_json()
            h._handle_reset(send)

        body = (captured[0][0] if captured else {}) or {}
        _assert(body.get("ok") is True,
                f"response stays ok=True so the user can always "
                f"recover (got {body.get('ok')!r})")
        cs = body.get("cancelled_run") or {}
        _assert(cs.get("cancelled") is False,
                f"cancelled_run.cancelled=False records that the "
                f"cancel branch failed (got {cs.get('cancelled')!r})")
        # state.json was wiped despite the cancel failing.
        with open(state_file, encoding="utf-8") as fh:
            after = json.load(fh)
        _assert((after.get("execution") or {}).get("status") == "idle",
                f"wipe still completed (status=idle), got "
                f"{(after.get('execution') or {}).get('status')!r}")
    finally:
        import shutil as _sh
        _sh.rmtree(tmp, ignore_errors=True)


def _main() -> int:
    test_idle_reset_does_not_invoke_cancel()
    test_running_reset_cancels_first_then_wipes()
    test_cancel_failure_does_not_block_wipe()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
