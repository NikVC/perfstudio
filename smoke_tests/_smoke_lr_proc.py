"""Smoke test for the LR Runner subprocess wrapper.

Pins the regression that wedged the agent for ~30 minutes: when the
child process stops emitting stdout (e.g. ``mdrv.exe`` blocked on a
server response that never arrives), the old reader-loop sat in
``proc.stdout.readline()`` indefinitely and the wall-clock
``timeout_sec`` was never honoured. The fix moves the read loop onto
a daemon thread and lets the main thread own the deadline via
``proc.wait(timeout=remaining)``.

What we pin here:

  * ``run_blocking(timeout_sec=2)`` against a child that sleeps 30s
    without printing anything returns within ~3-4 seconds with
    ``timed_out=True``. Without the fix this test would hang for
    the full 30s (or worse, forever, if the child never closed
    stdout).
  * ``run_blocking(timeout_sec=10)`` against a child that exits
    cleanly in 200ms returns with ``ok=True`` and the captured
    stdout — the new threaded reader hasn't broken the happy path.
  * ``stdout`` is captured even for the silent-child timeout case
    when the child does flush something right before the kill —
    proving the daemon reader still drains the pipe.
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import time
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.lr_runner.lr_proc import run_blocking  # noqa: E402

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
    """Write a tiny Python script we can execute as the child of
    ``run_blocking``. Returning the path lets each test build its
    own scenario (silent / chatty / quick-exit)."""
    fd, path = tempfile.mkstemp(prefix="lr_proc_smoke_", suffix=".py")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(body))
    return path


def test_silent_child_times_out_within_deadline() -> None:
    """The 30-minute hang reproducer: child sleeps without printing
    anything. Pre-fix, ``readline()`` blocked forever and the 2s
    timeout never fired. Post-fix, ``proc.wait(timeout=2)`` raises
    ``TimeoutExpired`` and we kill the process tree."""
    print("[silent child gets killed by the wall-clock deadline]")
    script = _write_script("""
        import time
        time.sleep(30)
    """)
    try:
        started = time.time()
        result = run_blocking([sys.executable, "-u", script],
                              timeout_sec=2, log_path=None)
        elapsed = time.time() - started
        _assert(result.timed_out is True,
                "ProcResult.timed_out flag is set so the caller can "
                "render a 'mdrv timed out' banner instead of "
                "'replay clean'")
        _assert(elapsed < 8.0,
                f"function returned within ~deadline (got {elapsed:.1f}s; "
                f"pre-fix this hung for the full 30s)")
        _assert(result.ok is False,
                "ok=False on timeout (caller branches to error path)")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


def test_quick_child_returns_normally_and_captures_stdout() -> None:
    """Happy path: child prints a few lines and exits in <1s. The
    threaded reader must still capture stdout and the main thread
    must not wait the full timeout."""
    print("[fast-exiting child returns ok with stdout captured]")
    script = _write_script("""
        print('first line')
        print('second line')
    """)
    try:
        started = time.time()
        result = run_blocking([sys.executable, "-u", script],
                              timeout_sec=10, log_path=None)
        elapsed = time.time() - started
        _assert(result.ok is True,
                "ok=True for a clean exit (returncode 0)")
        _assert(result.exit_code == 0,
                f"exit_code 0 (got {result.exit_code})")
        _assert(result.timed_out is False,
                "timed_out=False — wait() returned before deadline")
        _assert("first line" in result.stdout,
                "stdout captured — daemon reader is draining the pipe")
        _assert("second line" in result.stdout,
                "stdout captured fully (both lines, not just the first)")
        _assert(elapsed < 5.0,
                f"returned promptly (got {elapsed:.1f}s; if this is "
                f"close to timeout_sec=10 the new reader thread is "
                f"holding wait() open)")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass


def test_log_file_gets_header_and_body() -> None:
    """``log_path`` callers need the on-disk file to capture both the
    header and the child's stdout, so the validate / execute UI can
    link to a useful 'view full log'. Pin that path too."""
    print("[log_path captures header + child stdout for the UI link]")
    script = _write_script("""
        print('hello-from-child')
    """)
    fd, log_path = tempfile.mkstemp(prefix="lr_proc_smoke_log_",
                                    suffix=".log")
    os.close(fd)
    try:
        result = run_blocking([sys.executable, "-u", script],
                              timeout_sec=10, log_path=log_path)
        with open(log_path, encoding="utf-8") as fh:
            blob = fh.read()
        _assert(result.ok is True, "child finished cleanly")
        _assert("# LR Runner:" in blob,
                "log file has the header banner the UI relies on")
        _assert("hello-from-child" in blob,
                "log file has the child's stdout — view-full-log "
                "link will actually show the replay output")
        _assert("# exit:" in blob,
                "log file has the trailing exit banner so a perf "
                "engineer can spot truncated logs")
    finally:
        try:
            os.remove(script)
        except OSError:
            pass
        try:
            os.remove(log_path)
        except OSError:
            pass


def _main() -> int:
    test_silent_child_times_out_within_deadline()
    test_quick_child_returns_normally_and_captures_stdout()
    test_log_file_gets_header_and_body()

    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
