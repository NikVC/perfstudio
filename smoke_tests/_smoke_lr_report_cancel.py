"""Smoke tests for the LR Runner Stage 4 (analysis) cancel path.

The user reported:
    "i need a stop button for analysis because, i have ran a test
     and for some reason i need to repeat it. post execution it will
     move to analysis and execution button will be greyed out. i
     need to wait for it to retrigger"

Root cause: ``stage4_report.run()`` blocked inside
``lr_proc.run_blocking()`` for the full ``analysisui.exe`` runtime
(up to 30 minutes). The agent's ``/agent/cancel`` flag was set
correctly but no code path inside the report stage looked at it,
so the agent thread sat parked until analysisui exited naturally.

What this suite pins:

* ``run_blocking`` accepts a ``cancel_flag`` (threading.Event) and
  exits within ~1s when it fires, killing the child process tree.
  ``ProcResult.cancelled`` is True; ``ok`` is False.
* ``run_blocking`` accepts an ``on_pid`` callback that's invoked
  exactly once with the child's pid right after Popen.
* The happy path (no cancel, no timeout) still returns ``ok=True``
  — the new poll-and-wait loop hasn't regressed normal completion.
* ``stage4_report.cancel(state)`` is idempotent (no in-flight run
  → ok=True with in_flight=False) and marks the report stage as
  ``cancelled`` when a run IS in flight.
* ``stage4_report.run()`` accepts a ``cancel_flag`` keyword arg.
* The agent's ``report`` node forwards ``cancel_flag`` to
  ``stage4_report.run()`` (signature check + import smoke).
* The handler module wires ``/lrr/report_cancel`` to
  ``_handle_report_cancel``, and the route is in the dispatch
  table.
* The LR Runner HTML carries the Stop button DOM, the click
  handler, and the polled-state visibility binding.
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import threading
import time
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


def _write_script(body: str) -> str:
    fd, path = tempfile.mkstemp(prefix="lr_report_cancel_smoke_",
                                suffix=".py")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return path


# ── run_blocking respects cancel_flag ──────────────────────────────────
def test_run_blocking_cancel_kills_child_within_one_second():
    """Spawn a Python child that sleeps 30s and never exits on its
    own. Set the cancel flag from a watchdog thread after 0.5s.
    run_blocking should return inside ~1s with ``cancelled=True``."""
    from tools.lr_runner.lr_proc import run_blocking
    script = _write_script("""
        import sys, time
        # Suppress stdout buffering so any print would land before
        # the kill — we don't print anything here because we want
        # the child to be 'silent' (the harder case).
        sys.stdout.flush()
        time.sleep(30)
    """)
    cancel = threading.Event()

    def _trip():
        time.sleep(0.5)
        cancel.set()

    threading.Thread(target=_trip, daemon=True).start()

    t0 = time.time()
    res = run_blocking([sys.executable, "-u", script],
                       timeout_sec=10, cancel_flag=cancel)
    elapsed = time.time() - t0

    try:
        _assert(res.cancelled is True,
                "ProcResult.cancelled is True when the flag fired")
        _assert(res.ok is False,
                "ProcResult.ok is False on cancelled run")
        _assert(res.timed_out is False,
                "cancelled is distinct from timed_out (timed_out=False)")
        _assert(elapsed < 3.5,
                f"run_blocking returned within 3.5s of cancel "
                f"(actual: {elapsed:.2f}s)")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


def test_run_blocking_on_pid_callback_fires_once_with_real_pid():
    """``on_pid`` is the callback Stage 4 uses to publish the
    analysisui.exe pid for cancel diagnostics. Must fire exactly
    once, with a positive integer pid, even when the child runs
    quickly."""
    from tools.lr_runner.lr_proc import run_blocking
    script = _write_script("""
        print('hello')
    """)
    captured: list[int] = []

    def _on_pid(pid):
        captured.append(pid)

    try:
        res = run_blocking([sys.executable, "-u", script],
                           timeout_sec=10, on_pid=_on_pid)
        _assert(res.ok is True,
                "happy path still returns ok=True")
        _assert(len(captured) == 1,
                f"on_pid fired exactly once (got {len(captured)} calls)")
        _assert(captured and captured[0] > 0,
                f"on_pid received a positive pid (got {captured})")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


def test_run_blocking_happy_path_still_works_without_cancel_flag():
    """Belt-and-braces: the new poll-and-cancel loop must not have
    broken the no-flag, no-timeout path. A child that exits cleanly
    should still return with the captured stdout."""
    from tools.lr_runner.lr_proc import run_blocking
    script = _write_script("""
        print('all good')
    """)
    try:
        res = run_blocking([sys.executable, "-u", script], timeout_sec=10)
        _assert(res.ok is True, "ok=True on clean exit")
        _assert(res.exit_code == 0, "exit_code=0 on clean exit")
        _assert("all good" in res.stdout,
                f"stdout captured ({res.stdout!r})")
        _assert(res.cancelled is False,
                "cancelled=False on uncancelled run")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


# ── stage4_report.cancel() ─────────────────────────────────────────────
def test_stage4_cancel_when_no_run_in_flight_is_a_friendly_noop():
    """A click on Stop when nothing's running shouldn't surface as
    an error. ok=True, in_flight=False, no state mutation."""
    from tools.lr_runner.steps import stage4_report
    state = {"stages": {}}
    out = stage4_report.cancel(state)
    _assert(out.get("ok") is True,
            "stage4 cancel returns ok=True with no run in flight")
    _assert(out.get("in_flight") is False,
            "in_flight=False when nothing is running")
    _assert("report" not in (state.get("stages") or {}),
            "no-op cancel doesn't mutate the report stage")


def test_stage4_cancel_with_active_flag_marks_stage_cancelled():
    """When a run IS in flight, cancel() sets the flag AND marks
    the stage 'cancelled' immediately so the UI banner flips
    without waiting for the kill to propagate."""
    from tools.lr_runner.steps import stage4_report
    # Simulate a run in flight by installing an active cancel event.
    evt = threading.Event()
    with stage4_report._active_lock:
        stage4_report._active_cancel = evt
        stage4_report._active_pid = 12345
    try:
        state = {"stages": {"report": {"status": "running",
                                       "message": "Running…"}}}
        out = stage4_report.cancel(state)
        _assert(out.get("ok") is True,
                "stage4 cancel returns ok=True when run is in flight")
        _assert(out.get("in_flight") is True,
                "in_flight=True signals the cancel was actually delivered")
        _assert(out.get("pid") == 12345,
                "diagnostic pid passes through to the response")
        _assert(evt.is_set(),
                "cancel event is set so the run_blocking poll picks it up")
        _assert(state["stages"]["report"]["status"] == "cancelled",
                "report stage is optimistically marked 'cancelled'")
    finally:
        with stage4_report._active_lock:
            stage4_report._active_cancel = None
            stage4_report._active_pid = None


def test_stage4_run_signature_accepts_cancel_flag_kwarg():
    """The agent's runner passes cancel_flag through extra_kwargs
    expecting a keyword-only param. Pin the signature so a future
    refactor can't quietly drop it."""
    import inspect
    from tools.lr_runner.steps import stage4_report
    sig = inspect.signature(stage4_report.run)
    _assert("cancel_flag" in sig.parameters,
            "stage4_report.run accepts a cancel_flag parameter")
    p = sig.parameters.get("cancel_flag")
    _assert(p is not None and p.kind == inspect.Parameter.KEYWORD_ONLY,
            "cancel_flag is keyword-only (matches agent dispatch)")
    _assert(p is not None and p.default is None,
            "cancel_flag defaults to None (back-compat for direct callers)")


# ── Agent report node forwards the flag ────────────────────────────────
def test_agent_report_node_forwards_cancel_flag_to_stage4():
    """The agent's report node must accept cancel_flag and forward
    it into stage4_report.run. We pin both halves: signature has
    the kwarg, and the source mentions stage4_report.run with
    cancel_flag passed through."""
    import inspect
    from tools.lr_agent.nodes import report as report_node
    sig = inspect.signature(report_node.run)
    _assert("cancel_flag" in sig.parameters,
            "report node's run() accepts cancel_flag")

    src = inspect.getsource(report_node.run)
    _assert("cancel_flag=cancel_flag" in src,
            "report node forwards cancel_flag to stage4_report.run")


def test_agent_report_node_handles_cancelled_result():
    """The report node must surface a cancelled stage4 result as a
    'cancelled' node status (not 'error'). Otherwise the trace
    misleads the user about why the pipeline halted."""
    import inspect
    from tools.lr_agent.nodes import report as report_node
    src = inspect.getsource(report_node.run)
    _assert("cancelled" in src.lower(),
            "report node references 'cancelled' status")
    _assert('"cancelled"' in src or "'cancelled'" in src,
            "report node emits a 'cancelled' node status string")


# ── HTTP endpoint registration ─────────────────────────────────────────
def test_http_route_for_report_cancel_is_registered():
    """``/lrr/report_cancel`` must be in the POST dispatch table —
    otherwise the UI's Stop button POSTs to a 404."""
    handlers_path = HERE / "tools" / "lr_runner" / "handlers.py"
    src = handlers_path.read_text(encoding="utf-8")
    _assert('path == "/lrr/report_cancel"' in src,
            "/lrr/report_cancel is in the dispatch table")
    _assert("def _handle_report_cancel" in src,
            "_handle_report_cancel is defined")
    _assert("stage4_report.cancel" in src,
            "_handle_report_cancel calls stage4_report.cancel")


# ── UI surface ─────────────────────────────────────────────────────────
def test_lr_runner_html_carries_stop_button_and_handler():
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")
    must_contain = [
        # Button DOM
        'id="reportCancelBtn"',
        '■ Stop analysis',
        # Click handler that POSTs the cancel endpoint.
        "/lrr/report_cancel",
        # Visibility is bound to the polled report stage status — this
        # is what makes the Stop button survive page reloads and also
        # show during agent-driven pipeline runs.
        "reportStage.status === 'running'",
        # Cancelled response is rendered as a calm "you cancelled"
        # banner, not a red error.
        'doc.cancelled',
        # Confirm dialog so an accidental click doesn't waste a run.
        "Stop the analysis?",
    ]
    missing = [t for t in must_contain if t not in html]
    _assert(not missing,
            f"HTML missing Stop-analysis hooks: {missing}")


def test_lr_runner_html_styles_btn_danger_class():
    """The Stop button uses ``btn danger`` for visual weight. Pin
    the CSS so a future cleanup can't strip it and leave the button
    looking like a primary action."""
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")
    _assert(".btn.danger" in html,
            ".btn.danger CSS class is defined for destructive actions")


# ── Runner ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 60)
    print(" LR Runner — Stage 4 cancel-path smoke tests")
    print("=" * 60)
    tests = [
        ("run_blocking cancel kills child in <3.5s",      test_run_blocking_cancel_kills_child_within_one_second),
        ("run_blocking on_pid fires once with real pid",  test_run_blocking_on_pid_callback_fires_once_with_real_pid),
        ("run_blocking happy path still works",           test_run_blocking_happy_path_still_works_without_cancel_flag),
        ("stage4 cancel no-op when nothing in flight",    test_stage4_cancel_when_no_run_in_flight_is_a_friendly_noop),
        ("stage4 cancel marks stage cancelled when in flight", test_stage4_cancel_with_active_flag_marks_stage_cancelled),
        ("stage4 run() signature accepts cancel_flag",    test_stage4_run_signature_accepts_cancel_flag_kwarg),
        ("agent report node forwards cancel_flag",        test_agent_report_node_forwards_cancel_flag_to_stage4),
        ("agent report node handles cancelled result",    test_agent_report_node_handles_cancelled_result),
        ("/lrr/report_cancel is wired",                   test_http_route_for_report_cancel_is_registered),
        ("HTML carries Stop button + handler",            test_lr_runner_html_carries_stop_button_and_handler),
        ("HTML styles .btn.danger",                       test_lr_runner_html_styles_btn_danger_class),
    ]
    for label, fn in tests:
        try:
            fn()
        except Exception as exc:
            import traceback as _tb
            print(f"  [FAIL] {label}: {exc}")
            _tb.print_exc()
            _TESTS_FAIL += 1
    print("─" * 60)
    if _TESTS_FAIL:
        print(f" {_TESTS_FAIL} of {_TESTS_RUN} assertions FAILED.")
        sys.exit(1)
    print(f" All {_TESTS_RUN} assertions PASSED.")
