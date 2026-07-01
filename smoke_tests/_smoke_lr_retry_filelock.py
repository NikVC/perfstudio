"""Smoke test: the recorder's file-lock retry helper must:

  1. Retry on Windows sharing-violation / access-denied (the
     ``WinError 32`` family the user kept hitting during conversion).
  2. Give up after a bounded number of attempts and re-raise the LAST
     transient error so the caller can surface a diagnostic.
  3. NOT retry on non-transient errors (disk full, file-not-found,
     permission errors that aren't lock-related, …) — those
     propagate immediately so real bugs aren't masked behind
     silent retry loops.
  4. ``diagnose_locked_path`` should produce an actionable hint
     (the failing path + a checklist of likely culprits) for the
     UI's failure modal.

We exercise the helpers directly (no real Windows lock needed) by
constructing the exact exception type Windows raises.
"""
from __future__ import annotations

import sys
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.lr_recorder.shared import (
    diagnose_locked_path,
    is_transient_lock_error,
    retry_on_file_lock,
)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def _make_winerror_32(filename: str = "C:\\path\\to\\some.zip") -> OSError:
    """Synthesise the exact OSError shape Windows raises for
    'sharing violation'. ``winerror`` is what the helpers check —
    setting it explicitly makes the test platform-independent."""
    e = OSError(13, "The process cannot access the file because it is being "
                    "used by another process", filename)
    e.winerror = 32
    return e


def _make_winerror_5(filename: str = "C:\\path\\to\\state.json") -> OSError:
    e = OSError(13, "Access is denied", filename)
    e.winerror = 5
    return e


def test_is_transient_lock_error_classification() -> None:
    print("[1] is_transient_lock_error: classification")
    _assert(is_transient_lock_error(_make_winerror_32()),
            "WinError 32 -> retryable")
    _assert(is_transient_lock_error(_make_winerror_5()),
            "WinError 5 -> retryable")
    _assert(is_transient_lock_error(PermissionError("locked")),
            "PermissionError -> retryable")
    _assert(not is_transient_lock_error(FileNotFoundError("nope")),
            "FileNotFoundError -> NOT retryable")
    _assert(not is_transient_lock_error(ValueError("garbage")),
            "ValueError -> NOT retryable")
    other_oserror = OSError(28, "No space left on device", "/tmp/x")
    _assert(not is_transient_lock_error(other_oserror),
            "OSError without winerror=5/32 -> NOT retryable")


def test_retry_succeeds_after_a_few_lock_errors() -> None:
    print("[2] retry_on_file_lock: succeeds after transient hits")
    attempts = {"n": 0}
    def flaky() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _make_winerror_32()
        return "ok"
    result = retry_on_file_lock(flaky,
                                attempts=6, initial_delay=0.001,
                                max_delay=0.005)
    _assert(result == "ok",
            f"final call returns ok (got {result!r})")
    _assert(attempts["n"] == 3,
            f"flaky function was retried until it succeeded (calls={attempts['n']})")


def test_retry_gives_up_and_reraises_lock_error() -> None:
    print("[3] retry_on_file_lock: gives up and re-raises the LAST lock error")
    attempts = {"n": 0}
    def always_locked() -> None:
        attempts["n"] += 1
        raise _make_winerror_32()
    try:
        retry_on_file_lock(always_locked, attempts=4,
                           initial_delay=0.001, max_delay=0.005)
    except OSError as exc:
        _assert(getattr(exc, "winerror", None) == 32,
                "re-raised exception is the transient lock error")
        _assert(attempts["n"] == 4,
                f"retried the requested number of times (calls={attempts['n']})")
    else:
        raise AssertionError("retry_on_file_lock did not raise after budget exhausted")


def test_non_transient_errors_skip_retry() -> None:
    print("[4] retry_on_file_lock: non-transient errors propagate immediately")
    attempts = {"n": 0}
    def disk_full() -> None:
        attempts["n"] += 1
        raise OSError(28, "No space left on device")
    try:
        retry_on_file_lock(disk_full, attempts=6,
                           initial_delay=0.001, max_delay=0.005)
    except OSError as exc:
        _assert(exc.errno == 28,
                "non-transient OSError propagates unchanged")
        _assert(attempts["n"] == 1,
                f"no retries attempted for non-transient error "
                f"(calls={attempts['n']})")
    else:
        raise AssertionError("disk-full error was retried; it should have propagated")


def test_diagnose_locked_path_zip_culprits() -> None:
    print("[5] diagnose_locked_path: surfaces zip-specific culprits")
    exc  = _make_winerror_32("C:\\users\\me\\recorded_script.zip")
    info = diagnose_locked_path(exc)
    _assert(info["path"].endswith("recorded_script.zip"),
            "path captured")
    _assert(info["basename"] == "recorded_script.zip",
            "basename extracted")
    hints = " ".join(info["candidates"]).lower()
    _assert("explorer" in hints or "preview" in hints or "archive" in hints,
            "zip culprits include Explorer/archive-viewer/antivirus hints")


def test_diagnose_locked_path_action_c_culprits() -> None:
    print("[6] diagnose_locked_path: surfaces Action.c-specific culprits")
    exc  = _make_winerror_32("C:\\users\\me\\Action.c")
    info = diagnose_locked_path(exc)
    hints = " ".join(info["candidates"]).lower()
    _assert("vugen" in hints or "editor" in hints,
            "Action.c culprits mention VuGen / editor")


def test_diagnose_locked_path_unknown_falls_back() -> None:
    print("[7] diagnose_locked_path: returns a generic checklist when path is unknown")
    exc  = OSError(13, "weird message")
    exc.winerror = 32
    info = diagnose_locked_path(exc)
    _assert(info["candidates"],
            "always returns at least one candidate hint")


def main() -> int:
    tests = (
        test_is_transient_lock_error_classification,
        test_retry_succeeds_after_a_few_lock_errors,
        test_retry_gives_up_and_reraises_lock_error,
        test_non_transient_errors_skip_retry,
        test_diagnose_locked_path_zip_culprits,
        test_diagnose_locked_path_action_c_culprits,
        test_diagnose_locked_path_unknown_falls_back,
    )
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"  FAIL: {exc}")
            failures += 1
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            failures += 1
    print()
    print(f"== {len(tests) - failures}/{len(tests)} test groups passed ==")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
