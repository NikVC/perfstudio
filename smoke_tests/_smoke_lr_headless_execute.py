"""Smoke test for the headless execute backend.

Covers the new default execution path that bypasses Wlrun.exe + the
"open Controller, save scenario, click Start" manual step. We exercise
the public ``run`` / ``poll`` / ``cancel`` dispatchers in headless mode
plus the headless report generator.

No actual ``mdrv.exe`` / ``analysisui.exe`` / network — we monkey-patch
``spawn_background`` / ``poll_pid`` / ``kill_pid`` so the smoke runs in
well under a second.

What's covered:

  1. Schedule math is correct (ramp-up distributes vusers linearly).
  2. The dispatcher picks ``headless`` by default; opt-in switches to
     ``wlrun``.
  3. ``run()`` spawns vuser 1 only; ``poll()`` spawns the rest as
     their offsets elapse.
  4. ``poll()`` kills any still-alive vusers when ``duration_sec``
     is reached.
  5. ``cancel()`` kills every live vuser and marks the run cancelled.
  6. The results aggregator correctly counts ok / error vusers from
     simulated exit codes + log content.
  7. The headless report path produces an HTML file under the
     canonical path and exposes structured metrics in ``state['report']``.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"[FAIL] {msg}")


# Per-vuser state in our mock world. spawn_background returns a fresh
# pid; poll_pid checks if the pid is still in _ALIVE; kill_pid drains
# it. Tests advance "fake time" by calling _kill_alive(pid).
_ALIVE: dict[int, dict] = {}     # pid -> {"log_path": str}
_NEXT_PID = [1000]


def _mock_spawn_background(cmd, *, cwd=None, log_path, env=None):
    """Pretend to launch a process. Writes a header to log_path so the
    "log grew" watchdog can be tested, and registers the pid as alive.
    Returns (pid, '')."""
    pid = _NEXT_PID[0]; _NEXT_PID[0] += 1
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write("# fake mdrv.exe header\n")
    _ALIVE[pid] = {"log_path": log_path}
    return pid, ""


def _mock_poll_pid(pid):
    if pid in _ALIVE:
        return {"alive": True, "exit_code": None}
    # exited
    return {"alive": False, "exit_code": _EXIT_CODES.get(pid, 0)}


def _mock_kill_pid(pid):
    if pid in _ALIVE:
        _ALIVE.pop(pid, None)
        _EXIT_CODES.setdefault(pid, -1)
        return {"ok": True, "message": f"killed {pid}"}
    return {"ok": True, "message": "already exited"}


_EXIT_CODES: dict[int, int] = {}    # pid -> exit_code once finished


def _finish_pid(pid: int, exit_code: int = 0, *, log_append: str = "") -> None:
    """Helper: simulate a vuser exiting with ``exit_code``."""
    info = _ALIVE.pop(pid, None)
    _EXIT_CODES[pid] = exit_code
    if info and log_append:
        try:
            with open(info["log_path"], "a", encoding="utf-8") as fh:
                fh.write(log_append)
        except OSError:
            pass


def _reset_mocks():
    _ALIVE.clear()
    _EXIT_CODES.clear()
    _NEXT_PID[0] = 1000


# ── 1. Schedule math ──────────────────────────────────────────────────────

def test_compute_schedule():
    from tools.lr_runner.steps.stage3_execute import _compute_schedule

    _assert(_compute_schedule(0, 10) == [],
            "0 vusers -> empty schedule")
    _assert(_compute_schedule(1, 60) == [0.0],
            "1 vuser -> [0.0] regardless of ramp_up")
    _assert(_compute_schedule(3, 0) == [0.0, 0.0, 0.0],
            "ramp_up=0 collapses to a load spike")
    sched = _compute_schedule(5, 40)
    # 5 vusers over 40s ramp -> 0, 10, 20, 30, 40
    _assert(sched == [0.0, 10.0, 20.0, 30.0, 40.0],
            f"5 vusers over 40s ramp distributes evenly (got {sched})")


# ── 2. Mode dispatch ──────────────────────────────────────────────────────

def test_mode_dispatch():
    from tools.lr_runner.steps.stage3_execute import _pick_mode

    _assert(_pick_mode({}) == "headless",
            "default mode is 'headless' (no manual Controller steps)")
    _assert(_pick_mode({"inputs": {"execution_mode": "wlrun"}}) == "wlrun",
            "explicit 'wlrun' mode is honoured")
    _assert(_pick_mode({"inputs": {"execution_mode": "garbage"}}) == "headless",
            "unknown mode falls back to 'headless'")
    _assert(_pick_mode({"inputs": {"execution_mode": "HEADLESS"}}) == "headless",
            "case-insensitive mode match")


# ── 3. run() spawns vuser 1 only ──────────────────────────────────────────

def test_run_headless_spawns_first_vuser_only():
    from tools.lr_runner.steps import stage3_execute as s3

    _reset_mocks()
    with tempfile.TemporaryDirectory() as td:
        # Build a fake script dir with an Action.c so .usr synthesis works.
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        # Patch all the things.
        orig = {
            "spawn":      s3.spawn_background,
            "poll":       s3.poll_pid,
            "kill":       s3.kill_pid,
            "logdir":     s3.LR_RUNNER_RUN_LOG_DIR,
            "scriptdir":  s3.LR_RUNNER_SCRIPT_DIR,
            "grace":      s3.LAUNCH_GRACE_SEC,
        }
        s3.spawn_background = _mock_spawn_background
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05    # speed up the fail-fast wait

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                "scenario":   {"vusers": 5, "ramp_up_sec": 40,
                               "duration_sec": 300},
                "execution":  {},
            }
            result = s3.run(state)
        finally:
            s3.spawn_background = orig["spawn"]
            s3.poll_pid         = orig["poll"]
            s3.kill_pid         = orig["kill"]
            s3.LR_RUNNER_RUN_LOG_DIR = orig["logdir"]
            s3.LR_RUNNER_SCRIPT_DIR  = orig["scriptdir"]
            s3.LAUNCH_GRACE_SEC      = orig["grace"]

    ex = state["execution"]
    _assert(result.get("ok") is True, f"run() returned ok (got {result})")
    _assert(ex["mode"] == "headless", "execution.mode is 'headless'")
    _assert(ex["vusers_planned"] == 5, "vusers_planned == 5")
    _assert(ex["vusers_spawned"] == 1,
            f"only the first vuser spawned (got {ex['vusers_spawned']})")
    _assert(len(ex["vusers"]) == 1, "vusers list has 1 entry")
    _assert(ex["vusers"][0]["vuser_id"] == 1,
            f"first vuser_id is 1 (got {ex['vusers'][0]['vuser_id']})")
    _assert(ex["status"] == "running", "status is 'running'")
    _assert(state["stages"]["execute"]["status"] == "running",
            "stages.execute.status is 'running'")


# ── 4. poll() spawns ramped-up vusers as time elapses ────────────────────

def test_poll_spawns_ramped_vusers_over_time():
    """Use a small ramp-up window so the test runs fast (we sleep real
    seconds between polls, not weeks). 5 vusers, 0.5s ramp-up -> 0.125s
    between spawns -> all spawned by ~0.6s elapsed."""
    from tools.lr_runner.steps import stage3_execute as s3

    _reset_mocks()
    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = {
            "spawn":     s3.spawn_background,
            "poll":      s3.poll_pid,
            "kill":      s3.kill_pid,
            "logdir":    s3.LR_RUNNER_RUN_LOG_DIR,
            "scriptdir": s3.LR_RUNNER_SCRIPT_DIR,
            "grace":     s3.LAUNCH_GRACE_SEC,
        }
        s3.spawn_background = _mock_spawn_background
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                "scenario":   {"vusers": 5, "ramp_up_sec": 1,
                               "duration_sec": 30},
                "execution":  {},
            }
            r = s3.run(state)
            _assert(r.get("ok"), "headless run() succeeded")
            _assert(state["execution"]["vusers_spawned"] == 1,
                    "1 vuser spawned at t=0")

            # Sleep enough that all 5 vusers' offsets have elapsed.
            time.sleep(1.2)
            s3.poll(state)
            spawned = state["execution"]["vusers_spawned"]
            _assert(spawned == 5,
                    f"5 vusers spawned after 1.2s elapsed (got {spawned})")
            _assert(len(state["execution"]["vusers"]) == 5,
                    "vusers list has 5 entries")
            ids = sorted(v["vuser_id"] for v in state["execution"]["vusers"])
            _assert(ids == [1, 2, 3, 4, 5],
                    f"vuser_ids are sequential 1..5 (got {ids})")
        finally:
            s3.spawn_background = orig["spawn"]
            s3.poll_pid         = orig["poll"]
            s3.kill_pid         = orig["kill"]
            s3.LR_RUNNER_RUN_LOG_DIR = orig["logdir"]
            s3.LR_RUNNER_SCRIPT_DIR  = orig["scriptdir"]
            s3.LAUNCH_GRACE_SEC      = orig["grace"]
            # Clean up alive pids from the mock.
            for v in state["execution"].get("vusers", []):
                if v.get("pid"):
                    _ALIVE.pop(v["pid"], None)


# ── 5. poll() kills survivors when duration cap is reached ────────────────

def test_poll_kills_at_duration_cap():
    from tools.lr_runner.steps import stage3_execute as s3

    _reset_mocks()
    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = (s3.spawn_background, s3.poll_pid, s3.kill_pid,
                s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
                s3.LAUNCH_GRACE_SEC)
        s3.spawn_background = _mock_spawn_background
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                "scenario":   {"vusers": 3, "ramp_up_sec": 0,
                               "duration_sec": 1},     # 1s duration cap
                "execution":  {},
            }
            s3.run(state)
            time.sleep(0.3)
            # All 3 vusers are still alive at this point. poll() should
            # advance the spawn schedule but not kill them yet.
            s3.poll(state)
            ex = state["execution"]
            _assert(ex["vusers_spawned"] == 3,
                    "all 3 vusers spawned with ramp_up_sec=0")
            alive_before = sum(1 for v in ex["vusers"]
                               if not v.get("ended_at"))
            _assert(alive_before == 3,
                    f"3 vusers alive before duration cap (got {alive_before})")
            # Now wait for the duration cap to elapse and re-poll.
            time.sleep(1.0)
            s3.poll(state)
            ex = state["execution"]
            killed = [v for v in ex["vusers"]
                      if v.get("killed_by") == "duration_reached"]
            _assert(len(killed) == 3,
                    f"all 3 vusers marked killed_by=duration_reached "
                    f"(got {len(killed)})")
            _assert(ex["status"] in ("finished", "failed"),
                    f"status finalised after duration cap "
                    f"(got {ex['status']!r})")
        finally:
            (s3.spawn_background, s3.poll_pid, s3.kill_pid,
             s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
             s3.LAUNCH_GRACE_SEC) = orig
            for v in state["execution"].get("vusers", []):
                if v.get("pid"):
                    _ALIVE.pop(v["pid"], None)


# ── 6. cancel() kills every live vuser ────────────────────────────────────

def test_cancel_kills_all_vusers():
    from tools.lr_runner.steps import stage3_execute as s3

    _reset_mocks()
    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = (s3.spawn_background, s3.poll_pid, s3.kill_pid,
                s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
                s3.LAUNCH_GRACE_SEC)
        s3.spawn_background = _mock_spawn_background
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                "scenario":   {"vusers": 4, "ramp_up_sec": 0,
                               "duration_sec": 300},
                "execution":  {},
            }
            s3.run(state)
            # cancel before duration cap fires.
            r = s3.cancel(state)
            _assert(r.get("ok") is True, "cancel returned ok=True")
            ex = state["execution"]
            _assert(ex["status"] == "cancelled",
                    f"status set to 'cancelled' (got {ex['status']!r})")
            killed = [v for v in ex["vusers"]
                      if v.get("killed_by") == "user_cancel"]
            # At least the first vuser was alive when we cancelled. The
            # poll-driven vusers won't have been spawned yet.
            _assert(len(killed) >= 1,
                    f"at least one vuser killed by user_cancel "
                    f"(got {len(killed)})")
            _assert(_ALIVE == {},
                    f"no vusers remain alive after cancel (got {_ALIVE})")
        finally:
            (s3.spawn_background, s3.poll_pid, s3.kill_pid,
             s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
             s3.LAUNCH_GRACE_SEC) = orig


# ── 7. Aggregator correctly classifies ok / error vusers ──────────────────

def test_aggregator_classifies_results():
    from tools.lr_runner.steps.stage3_execute import _aggregate_headless_results

    with tempfile.TemporaryDirectory() as td:
        # Build 3 fake vuser logs: 1 clean, 1 with errors, 1 with non-zero exit.
        good_log = os.path.join(td, "vu_1.log")
        with open(good_log, "w") as fh:
            fh.write('Notify: Transaction "HomePage" ended with "Pass" status (Duration: 1.234)\n')
        bad_log = os.path.join(td, "vu_2.log")
        with open(bad_log, "w") as fh:
            fh.write('Action.c(42): Error -27728: Step download timeout\n')
            fh.write('Action.c(99): Error -26611: HTTP Status-Code=500\n')
        crash_log = os.path.join(td, "vu_3.log")
        with open(crash_log, "w") as fh:
            fh.write('Notify: Transaction "HomePage" ended with "Pass" status (Duration: 0.5)\n')

        ex = {
            "run_id":         "run_test",
            "vusers_planned": 3,
            "vusers_spawned": 3,
            "vusers_done":    3,
            "vusers": [
                {"vuser_id": 1, "exit_code": 0,  "log_path": good_log,
                 "started_at": "2024-01-01T00:00:00+00:00",
                 "ended_at":   "2024-01-01T00:00:30+00:00"},
                {"vuser_id": 2, "exit_code": 0,  "log_path": bad_log,
                 "started_at": "2024-01-01T00:00:01+00:00",
                 "ended_at":   "2024-01-01T00:00:31+00:00"},
                {"vuser_id": 3, "exit_code": -1, "log_path": crash_log,
                 "started_at": "2024-01-01T00:00:02+00:00",
                 "ended_at":   "2024-01-01T00:00:10+00:00"},
            ],
        }
        s = _aggregate_headless_results(ex)
    _assert(s["ok_vusers"] == 1,
            f"ok_vusers == 1 (got {s['ok_vusers']})")
    _assert(s["error_vusers"] == 2,
            f"error_vusers == 2 (got {s['error_vusers']})")
    _assert(s["total_errors"] == 2,
            f"total_errors == 2 (got {s['total_errors']})")
    _assert(s["vusers_planned"] == 3, "vusers_planned passed through")
    _assert(s["avg_elapsed_sec"] > 0,
            f"avg_elapsed_sec computed (got {s['avg_elapsed_sec']})")


# ── 8. Headless report path produces an HTML + metrics ────────────────────

def test_headless_report_renders_html():
    from tools.lr_runner.steps import stage4_report as s4
    from tools.lr_runner import shared as lrr_sh

    with tempfile.TemporaryDirectory() as td:
        vu_log = os.path.join(td, "vu_1.log")
        with open(vu_log, "w") as fh:
            fh.write('Notify: Transaction "HomePage" ended with "Pass" status (Duration: 1.234)\n')
            fh.write('Notify: Transaction "HomePage" ended with "Pass" status (Duration: 1.500)\n')
            fh.write('Notify: Transaction "Login"    ended with "Fail" status (Duration: 0.800)\n')

        # Mix the two real-world log shapes within the same file. The
        # modern LR 2025 / Web Turbo Replay format uses ``ended with a
        # "Pass" status`` (note the article ``a``); the older Web Tour
        # samples use ``ended with "Pass" status``. The parser regex
        # was missing the modern shape entirely, which is why a real
        # 5-vuser × 11-transaction run reported "0 unique transactions"
        # in the headless HTML report. Asserting both lines here pins
        # the fix so the regex can't regress to one-shape-only again.
        with open(vu_log, "a") as fh:
            fh.write('Action.c(38): Notify: Transaction "HomePage" '
                     'ended with a "Pass" status (Duration: 0.6653 '
                     'Wasted Time: 0.0025).\t[MsgId: MMSG-16871]\n')
            fh.write('Action.c(42): Notify: Transaction "Checkout" '
                     'ended with a "Pass" status (Duration: 2.100 '
                     'Wasted Time: 0.0000).\t[MsgId: MMSG-16871]\n')

        report_html = os.path.join(td, "report.html")
        report_dir  = os.path.join(td, "report_logs")
        os.makedirs(report_dir, exist_ok=True)

        orig = (s4.LR_RUNNER_REPORT_HTML, s4.LR_RUNNER_REPORT_LOG_DIR,
                lrr_sh.ensure_lr_runner_dirs)
        s4.LR_RUNNER_REPORT_HTML    = report_html
        s4.LR_RUNNER_REPORT_LOG_DIR = report_dir
        lrr_sh.ensure_lr_runner_dirs = lambda: None
        # ensure_lr_runner_dirs is also imported into the stage module
        # directly; patch there too.
        orig_ensure = s4.ensure_lr_runner_dirs
        s4.ensure_lr_runner_dirs = lambda: None

        try:
            state = {
                "stages": {
                    "execute": {"status": "ok"},
                    "report":  {"status": "pending"},
                },
                "execution": {
                    "mode":           "headless",
                    "run_id":         "run_test",
                    "started_at":     "2024-01-01T00:00:00+00:00",
                    "ended_at":       "2024-01-01T00:00:30+00:00",
                    "vusers_planned": 1,
                    "vusers": [{
                        "vuser_id":   1,
                        "exit_code":  0,
                        "log_path":   vu_log,
                        "started_at": "2024-01-01T00:00:00+00:00",
                        "ended_at":   "2024-01-01T00:00:30+00:00",
                    }],
                    "summary": {
                        "vusers_planned": 1,
                        "ok_vusers":      1,
                        "error_vusers":   0,
                        "total_errors":   0,
                        "avg_elapsed_sec": 30.0,
                        "max_elapsed_sec": 30.0,
                        "min_elapsed_sec": 30.0,
                    },
                },
            }
            r = s4.run(state)
            # IMPORTANT: assert while the temp dir still exists.
            _assert(r.get("ok") is True,
                    f"headless report returned ok (got {r})")
            _assert(os.path.isfile(report_html),
                    f"report HTML written at canonical path")
            with open(report_html, "r", encoding="utf-8") as fh:
                body = fh.read()
            _assert("HomePage" in body, "report HTML mentions 'HomePage' transaction")
            _assert("Login" in body, "report HTML mentions 'Login' transaction")
            _assert("Checkout" in body,
                    "report HTML mentions 'Checkout' transaction "
                    "(parsed from the modern 'ended with a \"Pass\"' "
                    "log shape — regression test for the bug where "
                    "this format was silently dropped)")
            metrics = state["report"]["metrics"]
            # Now: HomePage × 3 pass (2 old-shape + 1 modern-shape),
            # Checkout × 1 pass (modern-shape), Login × 1 fail.
            _assert(metrics["passed"] == 4,
                    f"metrics.passed == 4 across both shapes "
                    f"(got {metrics['passed']})")
            _assert(metrics["failed"] == 1,
                    f"metrics.failed == 1 (got {metrics['failed']})")
            tx_names = sorted(t["name"] for t in metrics["transactions"])
            _assert(tx_names == ["Checkout", "HomePage", "Login"],
                    f"metrics.transactions names sorted (got {tx_names})")
            home = next(t for t in metrics["transactions"]
                        if t["name"] == "HomePage")
            _assert(home["count"] == 3 and home["pass"] == 3 and home["fail"] == 0,
                    f"HomePage counts include modern-shape line "
                    f"(got {home})")
            checkout = next(t for t in metrics["transactions"]
                            if t["name"] == "Checkout")
            _assert(checkout["count"] == 1 and checkout["pass"] == 1,
                    f"Checkout (modern-shape only) parsed (got {checkout})")
            _assert(state["stages"]["report"]["status"] == "ok",
                    "stages.report.status is 'ok' after headless report")
        finally:
            (s4.LR_RUNNER_REPORT_HTML, s4.LR_RUNNER_REPORT_LOG_DIR, _) = orig
            s4.ensure_lr_runner_dirs = orig_ensure


# ── 9. False-failure regression: exit_code=0 in grace window is NOT a fail ─

def test_clean_fast_exit_is_not_a_failure():
    """User-reported bug: mdrv.exe ran ``iterations=1`` (the default for
    a freshly-created scenario), finished cleanly in <1s, and the agent
    reported "First mdrv.exe vuser exited immediately (code 0)" as if
    the script had crashed. Exit-code-0 + clean log = success, even if
    the run was very short.

    Sister bug: we now ALSO pass ``-iterations 999999`` on the mdrv
    command line when ``duration_sec > 0`` so mdrv keeps looping for
    the whole window. We assert the cmd contains that switch."""
    from tools.lr_runner.steps import stage3_execute as s3

    # Custom spawn that lets us inspect the issued cmd, returns a pid
    # that "exits in 0 ms with code 0 and a healthy log" — mimicking
    # the user's actual stack trace where mdrv ran drv_run -> ... ->
    # CallVuserActionByName and exited cleanly.
    issued_cmds: list[list[str]] = []
    _reset_mocks()

    def _fast_clean_spawn(cmd, *, cwd=None, log_path, env=None):
        issued_cmds.append(list(cmd))
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            # A "healthy" mdrv log: header + a couple of routine driver
            # lines + the expected Vuser-end marker. NO Error -NNN
            # lines. This is what the user actually had.
            fh.write("# fake mdrv.exe header\n")
            fh.write("Notify: driver started\n")
            fh.write("Notify: Vuser script started\n")
            fh.write("Notify: Iteration 1 done\n")
            fh.write("Notify: Vuser script ended\n")
        # Mark the pid as already exited cleanly.
        pid = _NEXT_PID[0]; _NEXT_PID[0] += 1
        _EXIT_CODES[pid] = 0   # exit code 0 (success)
        # NOT added to _ALIVE — so _mock_poll_pid will say alive=False.
        return pid, ""

    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = (s3.spawn_background, s3.poll_pid, s3.kill_pid,
                s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
                s3.LAUNCH_GRACE_SEC)
        s3.spawn_background = _fast_clean_spawn
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                # Exactly the user's reported state: 1 vuser, 300s duration,
                # iterations=1 (from form default).
                "scenario":   {"vusers": 1, "ramp_up_sec": 30,
                               "duration_sec": 300, "iterations": 1},
                "execution":  {},
            }
            r = s3.run(state)
        finally:
            (s3.spawn_background, s3.poll_pid, s3.kill_pid,
             s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
             s3.LAUNCH_GRACE_SEC) = orig

    _assert(r.get("ok") is True,
            f"clean exit_code=0 NOT mistaken for failure (got {r})")
    _assert(state["execution"]["status"] == "running",
            f"status remains 'running' even though vuser exited fast "
            f"(got {state['execution']['status']!r})")
    _assert(state["execution"]["vusers_done"] == 1,
            f"clean-exit vuser counted as 'done' (got "
            f"{state['execution']['vusers_done']})")
    # The mdrv command line MUST contain the iterations override for
    # duration-based runs — without it mdrv exits after iterations=1
    # and we never get the sustained load the user asked for.
    _assert(any("-iterations" in c for c in issued_cmds),
            f"mdrv command includes '-iterations' override "
            f"(issued: {issued_cmds})")
    _assert(any("999999" in " ".join(c) for c in issued_cmds),
            f"iterations value is the INFINITE_ITERATIONS sentinel "
            f"(issued: {issued_cmds})")
    _assert(r.get("iteration_mode") == "duration",
            f"iteration_mode == 'duration' for duration-based runs "
            f"(got {r.get('iteration_mode')!r})")


def test_genuine_launch_failure_still_flagged():
    """The complement of test_clean_fast_exit_is_not_a_failure — if
    mdrv DOES die with a non-zero exit OR writes Error lines, we
    must surface that as a clear failure, not let it slide."""
    from tools.lr_runner.steps import stage3_execute as s3

    def _crash_spawn(cmd, *, cwd=None, log_path, env=None):
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write("# fake mdrv.exe header\n")
            fh.write("Action.c(42): Error -10176: Thread context wasn't initialized\n")
        pid = _NEXT_PID[0]; _NEXT_PID[0] += 1
        _EXIT_CODES[pid] = 1
        return pid, ""

    _reset_mocks()

    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = (s3.spawn_background, s3.poll_pid, s3.kill_pid,
                s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
                s3.LAUNCH_GRACE_SEC)
        s3.spawn_background = _crash_spawn
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                "scenario":   {"vusers": 1, "ramp_up_sec": 0,
                               "duration_sec": 60, "iterations": 1},
                "execution":  {},
            }
            r = s3.run(state)
        finally:
            (s3.spawn_background, s3.poll_pid, s3.kill_pid,
             s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
             s3.LAUNCH_GRACE_SEC) = orig

    _assert(r.get("ok") is False,
            f"genuine launch failure (exit_code=1) is flagged "
            f"(got {r})")
    _assert(state["execution"]["status"] == "failed",
            f"status is 'failed' (got {state['execution']['status']!r})")
    _assert("immediately" in (r.get("message") or "").lower(),
            f"message mentions immediate exit (got {r.get('message')!r})")


def test_iterations_only_run_uses_user_count():
    """When duration_sec=0 the user wants exactly N iterations, not a
    duration cap. mdrv should be invoked with -iterations <user value>,
    not the 999999 sentinel."""
    from tools.lr_runner.steps import stage3_execute as s3

    issued_cmds: list[list[str]] = []

    def _capture_spawn(cmd, *, cwd=None, log_path, env=None):
        issued_cmds.append(list(cmd))
        return _mock_spawn_background(cmd, cwd=cwd, log_path=log_path, env=env)

    _reset_mocks()

    with tempfile.TemporaryDirectory() as td:
        script_dir = os.path.join(td, "script")
        os.makedirs(script_dir)
        with open(os.path.join(script_dir, "Action.c"), "w") as fh:
            fh.write("Action() { return 0; }\n")
        fake_mdrv = os.path.join(td, "mdrv.exe")
        open(fake_mdrv, "w").close()

        orig = (s3.spawn_background, s3.poll_pid, s3.kill_pid,
                s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
                s3.LAUNCH_GRACE_SEC)
        s3.spawn_background = _capture_spawn
        s3.poll_pid         = _mock_poll_pid
        s3.kill_pid         = _mock_kill_pid
        s3.LR_RUNNER_RUN_LOG_DIR = os.path.join(td, "run_logs")
        s3.LR_RUNNER_SCRIPT_DIR  = script_dir
        s3.LAUNCH_GRACE_SEC      = 0.05

        try:
            state = {
                "stages": {
                    "scenario": {"status": "ok"},
                    "validate": {"status": "ok"},
                    "execute":  {"status": "pending"},
                },
                "lr_install": {"detected": True, "mdrv": fake_mdrv},
                # duration_sec=0 -> iteration-bounded run
                "scenario":   {"vusers": 1, "ramp_up_sec": 0,
                               "duration_sec": 0, "iterations": 7},
                "execution":  {},
            }
            r = s3.run(state)
        finally:
            (s3.spawn_background, s3.poll_pid, s3.kill_pid,
             s3.LR_RUNNER_RUN_LOG_DIR, s3.LR_RUNNER_SCRIPT_DIR,
             s3.LAUNCH_GRACE_SEC) = orig
            # Drain alive pids from the mock.
            for v in state["execution"].get("vusers", []):
                if v.get("pid"):
                    _ALIVE.pop(v["pid"], None)

    _assert(r.get("iteration_mode") == "iterations",
            f"iteration_mode == 'iterations' when duration_sec=0 "
            f"(got {r.get('iteration_mode')!r})")
    _assert(r.get("iterations") == 7,
            f"iterations == 7 (user's value, not the sentinel) "
            f"(got {r.get('iterations')!r})")
    _assert(any("7" in c for cmd in issued_cmds for c in cmd
                if c == "7" or c == "-iterations"),
            f"cmd contains '-iterations 7' (issued: {issued_cmds})")


# ── 12. Silent-crash detection: MERR in drv.log with exit_code=0 ──────────

def test_silent_cci_crash_in_drv_log_is_detected():
    """User-reported bug: mdrv.exe ran ``vuser_init`` cleanly, then the
    script hit ``Action.c(16): Error: C interpreter run time error:
    Unresolved symbol : web_cleanup_auto_cookies. [MsgId: MERR-19890]``
    and exited with code 0. Our previous heuristic only looked at
    ``mdrv.stdout.log`` and used ``Error -NNNNN:`` patterns, so the
    error was invisible and the run was marked successful.

    The fix scans drv.log/output.txt too AND recognises [MsgId: MERR-NN]
    + 'Unresolved symbol' / 'C interpreter run time error' markers."""
    from tools.lr_runner.steps import stage3_execute as s3

    with tempfile.TemporaryDirectory() as td:
        out_dir = os.path.join(td, "vu_1")
        os.makedirs(out_dir)
        # Stdout: header only (mdrv printed a header then a stack trace
        # but no MERR line — exactly what the user saw).
        stdout_log = os.path.join(out_dir, "mdrv.stdout.log")
        with open(stdout_log, "w", encoding="utf-8") as fh:
            fh.write("# LR Runner: mdrv.exe ...\n")
            fh.write("# pid: 19756\n")
            fh.write("# ── ── ── ── ── ── ── ── ── ── ── ──\n")
            fh.write("KERNELBASE!RaiseException+0x62\n")
            fh.write("vm!ci_evalfun+0x696c\n")
        # drv.log: the actual LR error lives HERE, not in stdout.
        drv_log = os.path.join(out_dir, "drv.log")
        with open(drv_log, "w", encoding="utf-8") as fh:
            fh.write("Virtual User Script started at: 5/27/2026 12:19:26 PM\t[MsgId: MMSG-15967]\n")
            fh.write("Starting action vuser_init.\t[MsgId: MMSG-15919]\n")
            fh.write("Ending action vuser_init.\t[MsgId: MMSG-15918]\n")
            fh.write("Starting iteration 1.\t[MsgId: MMSG-15968]\n")
            fh.write("Action.c(13): web_cleanup_cookies started\t[MsgId: MMSG-26355]\n")
            fh.write("Action.c(13): web_cleanup_cookies was successful\t[MsgId: MMSG-26392]\n")
            fh.write("Action.c(16): Error: C interpreter run time error: "
                     "Action.c (16):  Error -- Unresolved symbol : "
                     "web_cleanup_auto_cookies.\t[MsgId: MERR-19890]\n")
            fh.write("Vuser Terminated.\t[MsgId: MMSG-15963]\n")

        # ── 12a. _count_errors_in_log surfaces the MERR error ──
        n = s3._count_errors_in_log(stdout_log)
        _assert(n >= 1,
                f"_count_errors_in_log surfaces drv.log MERR (got {n})")

        # ── 12b. _looks_like_launch_failure flags exit_code=0 + MERR ──
        flagged = s3._looks_like_launch_failure(0, stdout_log)
        _assert(flagged,
                "exit_code=0 + MERR in drv.log is flagged as launch "
                "failure (the original silent-crash bug)")

        # ── 12c. _all_log_paths picks up drv.log ──
        paths = s3._all_log_paths(stdout_log)
        _assert(any(p.endswith("drv.log") for p in paths),
                f"_all_log_paths includes drv.log (got {paths})")
        _assert(any(p.endswith("mdrv.stdout.log") for p in paths),
                f"_all_log_paths includes the stdout log (got {paths})")


# ── 13. Parser side: report stage finds MERR + counts unresolved-symbol ──

def test_report_parser_picks_up_drv_log_errors():
    """stage4_report._parse_vuser_log must walk the full log family
    and recognise MERR-format errors. Without this, the headless
    report shows ``0 errors`` for a script that crashed."""
    from tools.lr_runner.steps import stage4_report as s4

    with tempfile.TemporaryDirectory() as td:
        out_dir = os.path.join(td, "vu_1")
        os.makedirs(out_dir)
        # Mimic the user's actual silent-crash run.
        stdout_log = os.path.join(out_dir, "mdrv.stdout.log")
        with open(stdout_log, "w", encoding="utf-8") as fh:
            fh.write("# header only\n")
        with open(os.path.join(out_dir, "drv.log"), "w", encoding="utf-8") as fh:
            fh.write("Starting iteration 1.\t[MsgId: MMSG-15968]\n")
            fh.write("Action.c(16): Error: C interpreter run time error: "
                     "Action.c (16):  Error -- Unresolved symbol : "
                     "web_cleanup_auto_cookies.\t[MsgId: MERR-19890]\n")

        parsed = s4._parse_vuser_log(stdout_log, out_dir=out_dir)
    _assert(len(parsed["errors"]) >= 1,
            f"parser surfaces at least one error from drv.log "
            f"(got {parsed['errors']})")
    # The error tuple should include the MERR code (19890) somewhere.
    error_blob = " | ".join(f"{c}::{t}" for c, t in parsed["errors"])
    _assert("19890" in error_blob,
            f"MERR-19890 code captured (got {error_blob})")
    _assert("unresolved" in error_blob.lower(),
            f"'Unresolved symbol' text captured (got {error_blob})")


# ── 14. End-to-end: silent crash flips a run to error_vusers, not ok ──────

def test_silent_crash_run_classified_as_error_vuser():
    """The full chain: a vuser with exit_code=0 but MERR in drv.log
    must end up in error_vusers (not ok_vusers) when the headless
    aggregator rolls things up — otherwise the report shows
    "1/1 vusers OK" for a run that actually crashed."""
    from tools.lr_runner.steps.stage3_execute import (
        _aggregate_headless_results,
    )

    with tempfile.TemporaryDirectory() as td:
        out_dir = os.path.join(td, "vu_1")
        os.makedirs(out_dir)
        stdout_log = os.path.join(out_dir, "mdrv.stdout.log")
        with open(stdout_log, "w", encoding="utf-8") as fh:
            fh.write("# header only\n")
        with open(os.path.join(out_dir, "drv.log"), "w", encoding="utf-8") as fh:
            fh.write("Action.c(16): Error: C interpreter run time error: "
                     "Action.c (16):  Error -- Unresolved symbol : "
                     "web_cleanup_auto_cookies.\t[MsgId: MERR-19890]\n")

        ex = {
            "run_id":         "run_test",
            "vusers_planned": 1,
            "vusers_spawned": 1,
            "vusers_done":    1,
            "vusers": [{
                "vuser_id":   1,
                "exit_code":  0,
                "log_path":   stdout_log,
                "out_dir":    out_dir,
                "started_at": "2024-01-01T00:00:00+00:00",
                "ended_at":   "2024-01-01T00:00:03+00:00",
            }],
        }
        s = _aggregate_headless_results(ex)

    _assert(s["error_vusers"] == 1,
            f"silent-crash vuser counted as error (got "
            f"error_vusers={s['error_vusers']})")
    _assert(s["ok_vusers"] == 0,
            f"silent-crash vuser NOT counted as ok (got "
            f"ok_vusers={s['ok_vusers']})")
    _assert(s["total_errors"] >= 1,
            f"total_errors >= 1 (got {s['total_errors']})")


# ── 14b. Transaction-end regex matches both legacy and modern shapes ─────

def test_tx_end_regex_matches_modern_vugen_format():
    """Regression guard for the "0 unique transactions" headless-report
    bug.

    Real-world story:

      * A 5-vuser headless run produced clean drv.logs with ~11
        transactions each (55 transaction events total).
      * The headless report still said ``0 unique transactions`` and
        the LLM verdict prompt had nothing to score against.
      * Root cause: ``_RE_TX_END`` only matched ``ended with "Pass"``
        but LR 2025 / Web Turbo Replay writes ``ended with a "Pass"``
        (note the article ``a``).
      * Symptom in the wild: the verdict UI hallucinated "no .lrr file
        generated" because the prompt had zero metrics — the LLM
        invented an explanation for the empty digest.

    Pin every realistic line shape we've actually seen so the regex
    can't regress in the future.
    """
    from tools.lr_runner.steps.stage4_report import _RE_TX_END

    cases = [
        # 1. Real drv.log line copy-pasted from the user's actual run
        #    (LR 2025.3.0 / Web Turbo Replay).
        ('Action.c(38): Notify: Transaction "T0_goto_actions_Catalog_action" '
         'ended with a "Pass" status (Duration: 0.6653 Wasted Time: 0.0025).'
         '\t[MsgId: MMSG-16871]',
         "T0_goto_actions_Catalog_action", "pass", 0.6653),

        # 2. Modern shape with a "Fail" status.
        ('Action.c(143): Notify: Transaction "T16_click_FI_SW_01" '
         'ended with a "Fail" status (Duration: 0.2025).',
         "T16_click_FI_SW_01", "fail", 0.2025),

        # 3. Modern shape with a "Stop" status (e.g. duration cap hit).
        ('Action.c(99): Notify: Transaction "Checkout" '
         'ended with a "Stop" status (Duration: 1.5).',
         "Checkout", "stop", 1.5),

        # 4. Legacy Web Tour shape (no article). MUST still match —
        #    older fixture logs and some LR builds still emit this.
        ('Notify: Transaction "HomePage" ended with "Pass" status '
         '(Duration: 1.234)',
         "HomePage", "pass", 1.234),

        # 5. Mixed-case spelling is matched too (regex is IGNORECASE).
        ('Notify: TRANSACTION "Login" ended WITH A "PASS" STATUS '
         '(Duration: 0.500)',
         "Login", "pass", 0.500),
    ]
    for line, want_name, want_status, want_duration in cases:
        m = _RE_TX_END.search(line)
        _assert(m is not None,
                f"_RE_TX_END matches line shape: {line[:80]!r}…")
        _assert(m.group("name") == want_name,
                f"name captured (got {m.group('name')!r}, "
                f"want {want_name!r}) for line: {line[:80]!r}")
        _assert(m.group("status").lower() == want_status,
                f"status captured (got {m.group('status')!r}, "
                f"want {want_status!r}) for line: {line[:80]!r}")
        _assert(float(m.group("duration")) == want_duration,
                f"duration captured (got {m.group('duration')}, "
                f"want {want_duration}) for line: {line[:80]!r}")

    # Negative cases: lines that look transaction-y but aren't a tx-end.
    # The regex must NOT match these or we'd inflate the transaction
    # counts with noise.
    negatives = [
        # Tx-start, not tx-end.
        ('Action.c(23): Notify: Transaction "T0_goto" started.'
         '\t[MsgId: MMSG-16999]'),
        # Generic info line.
        'Action.c(13): web_cleanup_cookies started\t[MsgId: MMSG-26355]',
        # Error line.
        'Action.c(42): Error -27728: Step download timeout',
    ]
    for line in negatives:
        m = _RE_TX_END.search(line)
        _assert(m is None,
                f"_RE_TX_END must NOT match non-end line: {line[:80]!r} "
                f"(got match {m.group(0) if m else None!r})")


# ── 14c. Verdict prompt surfaces headless metrics + file-existence flags ─

def test_verdict_prompt_includes_headless_metrics_and_artifacts():
    """The verdict prompt must hand the LLM enough context to avoid
    hallucinating ``no .lrr generated`` on a clean headless run.

    Before the fix, ``build_user_prompt`` only branched on
    ``metrics.get("ok")`` (which is set by the wlrun-mode parser). In
    headless mode the metrics dict has ``mode: headless`` instead — so
    the prompt fell into the "could not parse" branch and the LLM
    invented findings from thin air. We now have:

      1. An ``## Artifacts`` section with explicit
         ``report_html_exists: true/false`` and
         ``lrr_exists: true/false`` booleans the system prompt is
         locked against contradicting.

      2. A headless-specific ``## Headline metrics`` section sourcing
         the right keys (``ok_vusers``, ``error_vusers``,
         ``transactions``, ``errors_by_code``).

    This test pins both so the verdict can't regress to hallucinating.
    """
    from tools.lr_agent import verdict_prompt as vp

    with tempfile.TemporaryDirectory() as td:
        report_html = os.path.join(td, "report.html")
        with open(report_html, "w") as fh:
            fh.write("<html>ok</html>")

        scenario = {
            "scenario_name": "JPetStoreFlow",
            "vusers": 5,
            "ramp_up_sec": 30, "duration_sec": 300, "ramp_down_sec": 30,
            "pacing_sec": 30, "think_time_mode": "as_recorded",
        }
        validation = {"exit_code": 0, "error_count": 0,
                      "warn_count": 0, "elapsed_sec": 13.0,
                      "findings": []}
        execution = {
            "mode": "headless",
            "status": "finished",
            "exit_code": 1,             # soft-fail (some HTTP errors)
            "softfail_kind": "vuser_http_errors",
            "lrr_path": None,           # NORMAL for headless
            "vusers_planned": 5, "vusers_spawned": 5, "vusers_done": 5,
            "started_at": "2026-05-27T13:22:19+00:00",
            "ended_at":   "2026-05-27T13:22:56+00:00",
            "summary": {
                "ok_vusers": 4, "error_vusers": 1, "total_errors": 0,
                "avg_elapsed_sec": 6.11,
                "min_elapsed_sec": 6.09, "max_elapsed_sec": 6.15,
            },
        }
        report = {
            "html_path": report_html,
            "mode": "headless",
            "elapsed_sec": 0.0,
            "exit_code": 0,
            "metrics": {
                "mode": "headless",
                "vusers_planned": 5,
                "ok_vusers": 4,
                "error_vusers": 1,
                "total_errors": 0,
                "avg_elapsed_sec": 6.11,
                "transactions": [
                    {"name": "T0_goto", "count": 5, "pass": 5, "fail": 0,
                     "avg_sec": 0.665, "p90_sec": 0.700, "max_sec": 0.715},
                    {"name": "T12_Login", "count": 5, "pass": 5, "fail": 0,
                     "avg_sec": 0.488, "p90_sec": 0.500, "max_sec": 0.512},
                ],
                "errors_by_code": [],
                "passed": 10, "failed": 0,
            },
        }

        prompt = vp.build_user_prompt(
            scenario=scenario, validation=validation,
            execution=execution, report=report,
        )

    # ── Artifacts section: file-existence booleans MUST be present ──
    _assert("## Artifacts" in prompt,
            "prompt includes the Artifacts section")
    _assert("report_html_exists: true" in prompt,
            "report.html on disk is flagged as exists=true "
            "(prevents the LLM from claiming the report is missing)")
    _assert("lrr_exists: false" in prompt,
            "missing .lrr is flagged as exists=false")
    _assert("NORMAL: headless mode does not produce .lrr files" in prompt,
            "headless mode is explicitly framed as .lrr-free so the "
            "LLM doesn't penalise the run for it")

    # ── Headless metrics block surfaces actual numbers ──
    _assert("Headline metrics (headless mode" in prompt,
            "headless-mode metrics section emitted (was missing entirely "
            "in the previous version of build_user_prompt)")
    _assert("OK vusers: 4 of 5" in prompt,
            "ok/total vusers visible to the LLM")
    _assert("Error vusers: 1" in prompt,
            "error_vusers count surfaced")
    _assert("T0_goto" in prompt and "T12_Login" in prompt,
            "actual transaction names are passed to the LLM "
            "(so the verdict can reference them)")

    # ── Softfail framing surfaces ──
    _assert("Softfail kind: vuser_http_errors" in prompt,
            "softfail_kind is surfaced so the LLM treats exit_code=1 "
            "as a soft-fail rather than a crash")
    _assert("the run COMPLETED" in prompt,
            "softfail framing tells the LLM the run completed")

    # ── System prompt locks in the HARD RULES ──
    _assert("HARD RULES" in vp.SYSTEM_PROMPT,
            "system prompt has explicit HARD RULES section")
    _assert("NEVER claim a file is missing" in vp.SYSTEM_PROMPT,
            "system prompt forbids fabricating missing-file claims")
    _assert("headless mode" in vp.SYSTEM_PROMPT.lower(),
            "system prompt acknowledges headless mode semantics")


def test_verdict_prompt_handles_missing_report():
    """The flip-side: when report.html really isn't on disk, the prompt
    must flag it false so the LLM can downgrade the verdict honestly."""
    from tools.lr_agent import verdict_prompt as vp

    prompt = vp.build_user_prompt(
        scenario={"scenario_name": "Flow", "vusers": 1},
        validation={"exit_code": 0},
        execution={"mode": "headless", "status": "crashed",
                   "exit_code": -1,
                   "lrr_path": None,
                   "summary": {"ok_vusers": 0, "error_vusers": 1}},
        report={"html_path": "/no/such/path/report.html",
                "mode": "headless", "metrics": {}},
    )
    _assert("report_html_exists: false" in prompt,
            "non-existent report path is flagged false (lets the LLM "
            "drop the verdict into 0-19 hard-fail range)")
    _assert("Headline metrics" in prompt,
            "we still emit a metrics section, even if it's the "
            "fallback 'do NOT invent numbers' guidance")


# ── 15. Bad helper removal: web_cleanup_auto_cookies is gone ──────────────

def test_no_bogus_web_cleanup_auto_cookies_in_helpers():
    """Regression guard: ``web_cleanup_auto_cookies()`` is NOT a real
    LR API and the CCI interpreter raises an unresolved-symbol error
    when scripts call it. We removed the helper that emitted it and
    added a scrubber for already-injected scripts. Never let it back
    into the recommended helpers list."""
    from tools.loadrunner.steps import stage5_apply

    helpers = stage5_apply.RECOMMENDED_HELPERS
    snippets = " ".join(h.get("snippet", "") for h in helpers)
    _assert("web_cleanup_auto_cookies" not in snippets,
            f"web_cleanup_auto_cookies is NOT in RECOMMENDED_HELPERS "
            f"(found in snippets: {snippets[:200]})")

    # And the scrubber must actually strip the bad call when given a
    # pre-existing Action.c that already has it injected.
    legacy = (
        "Action()\n{\n"
        "\t/* -- Recommended boilerplate (added by har2locust) -- */\n"
        "\tweb_cleanup_cookies();\n"
        "\tweb_cache_cleanup();\n"
        "\tweb_set_max_html_param_len(\"65536\");\n"
        "\tweb_cleanup_auto_cookies();\n"
        "\n"
        "\t/* -- Auto-headers -- */\n"
        "\tweb_add_auto_header(\"User-Agent\", \"foo\");\n"
        "}\n"
    )
    new, n = stage5_apply.scrub_bad_auto_cookie_call(legacy)
    _assert(n == 1, f"scrubber removed exactly one bad call (got {n})")
    _assert("web_cleanup_auto_cookies" not in new,
            "scrubbed text no longer contains the bad call")
    _assert("web_cleanup_cookies();" in new,
            "scrubber preserved the good web_cleanup_cookies() call")
    # Idempotent.
    new2, n2 = stage5_apply.scrub_bad_auto_cookie_call(new)
    _assert(n2 == 0 and new2 == new,
            "scrubber is idempotent (no-op on already-clean text)")


# ── Driver ────────────────────────────────────────────────────────────────

def main() -> int:
    for fn in (
        test_compute_schedule,
        test_mode_dispatch,
        test_run_headless_spawns_first_vuser_only,
        test_poll_spawns_ramped_vusers_over_time,
        test_poll_kills_at_duration_cap,
        test_cancel_kills_all_vusers,
        test_aggregator_classifies_results,
        test_headless_report_renders_html,
        test_clean_fast_exit_is_not_a_failure,
        test_genuine_launch_failure_still_flagged,
        test_iterations_only_run_uses_user_count,
        test_silent_cci_crash_in_drv_log_is_detected,
        test_report_parser_picks_up_drv_log_errors,
        test_silent_crash_run_classified_as_error_vuser,
        test_tx_end_regex_matches_modern_vugen_format,
        test_verdict_prompt_includes_headless_metrics_and_artifacts,
        test_verdict_prompt_handles_missing_report,
        test_no_bogus_web_cleanup_auto_cookies_in_helpers,
    ):
        print(f"\n== {fn.__name__} ==")
        fn()
    print(f"\n{_TESTS_RUN} test(s) ran, {_TESTS_FAIL} failed")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
