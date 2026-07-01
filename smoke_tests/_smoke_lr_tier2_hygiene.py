"""Tier 2 smoke — operational hygiene.

Pins three behaviours:

1. **UI poll backpressure.** Both `lr_pipeline.html` and
   `lr_runner.html` debounce overlapping fetches and pause polling
   when the tab is hidden. We assert the JS markers exist; this is
   a static-source check (the fastest way to pin presence without
   bringing up a browser).

2. **drv.log size watchdog.** When a vuser's driver log crosses
   100 MB, ``_update_live_tx`` adds a single warning to
   ``ex['warnings']`` (one-shot per vuser, not per poll). User-
   actionable advice text is included so the UI can render the
   warning verbatim.

3. **State-write coalescing on /lrr/execute_status.** Idle polls
   skip the disk write — only "material" changes (stage status,
   tx total, tps, warning count, etc.) trigger a save. We exercise
   the fingerprint helper directly and assert the equality
   semantics it must guarantee.

Run::

    python _smoke_lr_tier2_hygiene.py
"""

from __future__ import annotations

import os
import sys
import shutil
import tempfile
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# UTF-8 stdout/stderr shim — see _smoke_io_utf8.py.
import _smoke_io_utf8  # noqa: F401,E402 — side-effect import

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[tier2-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: backpressure markers in pipeline UI ───────────────────────
def test_pipeline_html_has_poll_backpressure() -> None:
    _say("test_pipeline_html_has_poll_backpressure …")
    src = Path(os.path.join(HERE, "static", "lr_pipeline.html")
              ).read_text(encoding="utf-8")
    needles = [
        ("let _refreshInFlight",
         "in-flight guard variable"),
        ("if (_refreshInFlight) return;",
         "skip-tick when previous still pending"),
        ("document.visibilityState === 'hidden'",
         "skip-tick when tab is hidden"),
        ("'visibilitychange'",
         "resume on visibilitychange"),
        ("async function _refreshOnce",
         "extracted real-fetch function (separates from gating)"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


def test_runner_html_has_execute_poll_backpressure() -> None:
    _say("test_runner_html_has_execute_poll_backpressure …")
    src = Path(os.path.join(
        HERE, "tools", "lr_runner", "static", "lr_runner.html")
    ).read_text(encoding="utf-8")
    needles = [
        ("_executePollInFlight",
         "execute-poll in-flight guard variable"),
        ("if (_executePollInFlight) return;",
         "skip-tick when execute poll still pending"),
        ("document.visibilityState === 'hidden'",
         "skip-tick when tab hidden in execute poller"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


# ── Test 2: drv.log size watchdog ─────────────────────────────────────
def test_drv_log_size_warning_fires_once_per_vuser() -> None:
    _say("test_drv_log_size_warning_fires_once_per_vuser …")
    from tools.lr_runner.steps.stage3_execute import (
        _update_live_tx, DRV_LOG_WARN_BYTES)

    tmp = tempfile.mkdtemp(prefix="lr_drv_size_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        log_path = os.path.join(v_dir, "drv.log")
        # Write JUST OVER the threshold using sparse writes so we
        # don't hammer the disk with 100 MB. ``os.truncate`` makes
        # a file of exactly the requested size; getsize() reports it.
        # We append a tiny non-empty bit at the end so the parser
        # doesn't think the file is all-zeros.
        with open(log_path, "wb") as fh:
            fh.write(b'Action.c(1): Notify: Transaction "T0" '
                     b'ended with "Pass" status (Duration: 0.1).\n')
        os.truncate(log_path, DRV_LOG_WARN_BYTES + 1024)

        ex = {"vusers": [{"vuser_id": 1, "out_dir": v_dir}]}
        _update_live_tx(ex)
        warnings = ex.get("warnings") or []
        _check(len(warnings) == 1,
               f"first poll above threshold emits 1 warning "
               f"(got {len(warnings)})")
        w = warnings[0]
        _check(w.get("kind") == "drv_log_size",
               f"warning has kind=drv_log_size (got {w.get('kind')!r})")
        _check(w.get("vuser_id") == "1",
               f"warning carries vuser_id (got {w.get('vuser_id')!r})")
        _check(w.get("size_mb") >= 100,
               f"size_mb >= 100 (got {w.get('size_mb')})")
        _check("brief" in (w.get("advice") or "").lower(),
               "advice text mentions Brief log_level remediation")
        _check("issued_at" in w,
               "warning carries an issued_at timestamp")

        # Second poll on the same vuser must NOT emit a duplicate
        # warning (avoids spamming the UI banner once a noisy log
        # is already flagged).
        _update_live_tx(ex)
        _check(len(ex["warnings"]) == 1,
               f"second poll does NOT duplicate the warning "
               f"(got {len(ex['warnings'])})")
        _check(ex.get("_log_size_warned", {}).get("1") is True,
               "_log_size_warned flag persists across polls")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_drv_log_under_threshold_does_not_warn() -> None:
    _say("test_drv_log_under_threshold_does_not_warn …")
    from tools.lr_runner.steps.stage3_execute import _update_live_tx

    tmp = tempfile.mkdtemp(prefix="lr_drv_size_")
    try:
        v_dir = os.path.join(tmp, "vu_1")
        os.makedirs(v_dir, exist_ok=True)
        log_path = os.path.join(v_dir, "drv.log")
        # Tiny log (a few hundred bytes).
        with open(log_path, "w", encoding="utf-8") as fh:
            for i in range(3):
                fh.write(f'Action.c({i}): Notify: Transaction "Tx" '
                         f'ended with "Pass" status (Duration: 0.1).\n')

        ex = {"vusers": [{"vuser_id": 1, "out_dir": v_dir}]}
        _update_live_tx(ex)
        warnings = ex.get("warnings") or []
        _check(not warnings,
               f"no warning for a tiny log (got {len(warnings)})")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 3: state-fingerprint coalescing ──────────────────────────────
def test_execute_state_fingerprint_changes_on_material_diff() -> None:
    _say("test_execute_state_fingerprint_changes_on_material_diff …")
    from tools.lr_runner.handlers import _execute_state_fingerprint

    base = {
        "stages": {"execute": {"status": "running", "message": "go"}},
        "execution": {
            "run_id": "abc",
            "status": "running",
            "live_tx": {"total": 10, "tps": 0.5},
            "warnings": [],
            "vusers": [{"vuser_id": 1}],
        },
    }
    fp0 = _execute_state_fingerprint(base)

    # Same state ⇒ same fingerprint (idle poll without changes
    # must produce a no-op for save_state coalescing).
    same = {
        "stages": {"execute": {"status": "running", "message": "go"}},
        "execution": {
            "run_id": "abc",
            "status": "running",
            "live_tx": {"total": 10, "tps": 0.5},
            "warnings": [],
            "vusers": [{"vuser_id": 1}],
        },
    }
    _check(_execute_state_fingerprint(same) == fp0,
           "identical state ⇒ identical fingerprint (save_state skip)")

    # tx count moves up ⇒ fingerprint changes.
    moved = {**base}
    moved["execution"] = dict(base["execution"])
    moved["execution"]["live_tx"] = {"total": 11, "tps": 0.5}
    _check(_execute_state_fingerprint(moved) != fp0,
           "tx total change ⇒ fingerprint change (save_state fires)")

    # Stage status flip ⇒ fingerprint changes.
    flipped = {**base}
    flipped["stages"] = {"execute": {"status": "ok", "message": "done"}}
    _check(_execute_state_fingerprint(flipped) != fp0,
           "stage status change ⇒ fingerprint change")

    # New warning added ⇒ fingerprint changes.
    warned = {**base}
    warned["execution"] = dict(base["execution"])
    warned["execution"]["warnings"] = [{"kind": "drv_log_size"}]
    _check(_execute_state_fingerprint(warned) != fp0,
           "new warning ⇒ fingerprint change")


def test_handle_execute_status_uses_fingerprint() -> None:
    """Static-source check that the handler actually consults the
    fingerprint helper. If a refactor accidentally drops it, every
    poll goes back to writing 50 KB to disk."""
    _say("test_handle_execute_status_uses_fingerprint …")
    src = Path(os.path.join(HERE, "tools", "lr_runner", "handlers.py")
              ).read_text(encoding="utf-8")
    _check("_execute_state_fingerprint(state)" in src,
           "handler computes the fingerprint")
    _check("if before != after:" in src,
           "handler skips save_state when fingerprint unchanged")


# ── Driver ────────────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_pipeline_html_has_poll_backpressure,
        test_runner_html_has_execute_poll_backpressure,
        test_drv_log_size_warning_fires_once_per_vuser,
        test_drv_log_under_threshold_does_not_warn,
        test_execute_state_fingerprint_changes_on_material_diff,
        test_handle_execute_status_uses_fingerprint,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[tier2-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[tier2-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
