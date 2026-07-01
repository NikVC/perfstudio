"""Tier 3.2 smoke — runner cooperative-cleanup token + stop_after status.

Two behaviours pinned:

1. **`stop_after` produces status ``stopped``, not ``finished``.**
   Static-source check that the runner emits the new terminal
   status so the UI / verdict prompt / monitor can distinguish a
   true end-of-pipeline from a user-requested partial halt.

2. **Cooperative cleanup token survives ``force_release`` +
   ``start``.** When ``force_release()`` is followed by a fresh
   ``start()``, an orphaned thread that wakes up later and tries
   to ``_maybe_save`` finds a different token on disk and bails.
   This is the race the audit flagged.

Run::

    python _smoke_lr_runner_tokens.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[runner-token-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


def test_runner_emits_stopped_status_after_stop_after() -> None:
    _say("test_runner_emits_stopped_status_after_stop_after …")
    src = Path(os.path.join(
        HERE, "tools", "lr_agent", "runner.py")
    ).read_text(encoding="utf-8")
    needles = [
        ('halted_via_stop_after = False',
         "stop_after sentinel initialised"),
        ('halted_via_stop_after = True',
         "sentinel set when stop_after fires"),
        ('elif halted_via_stop_after:',
         "terminal-status branch reads the sentinel"),
        ('state["status"] = "stopped"',
         "new 'stopped' status assigned"),
        ('user-requested partial run',
         "trace text explains the partial-run intent"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


def test_runner_has_run_token_machinery() -> None:
    _say("test_runner_has_run_token_machinery …")
    src = Path(os.path.join(
        HERE, "tools", "lr_agent", "runner.py")
    ).read_text(encoding="utf-8")
    needles = [
        ('_active_token: str | None = None',
         "module-level token slot"),
        ('new_token = uuid.uuid4().hex',
         "fresh token minted per start()"),
        ('state["_run_token"] = new_token',
         "token stamped onto the new state"),
        ('def _disk_token() -> str | None:',
         "helper that reads the disk token cheaply"),
        ('def _maybe_save(state: dict, my_token',
         "helper that gates save_state on token match"),
        ('if disk is not None and disk != my_token:',
         "save bails when disk token diverged"),
        ('my_token = state.get("_run_token")',
         "_run_thread captures its token at start"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


def test_maybe_save_blocks_orphan_clobber() -> None:
    """End-to-end check of the helper: an orphaned thread holding
    an OLD token must NOT overwrite the disk state when a new run
    has stamped a fresh token onto it."""
    _say("test_maybe_save_blocks_orphan_clobber …")
    from tools.lr_agent import runner as agent_runner
    from tools.lr_agent.shared import LR_AGENT_STATE_FILE

    # Snapshot the on-disk state so we can restore it at the end —
    # we don't want this test to leave the workspace in an unusual
    # configuration if it fails partway through.
    if os.path.exists(LR_AGENT_STATE_FILE):
        original = Path(LR_AGENT_STATE_FILE).read_bytes()
    else:
        original = None

    try:
        # Step 1: write an "old run" state with token A.
        old_state = {"_run_token": "TOKEN-OLD",
                     "status": "running",
                     "nodes": {}, "trace": []}
        with open(LR_AGENT_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(old_state, fh)

        # Step 2: simulate a fresh start() that has written a NEW
        # token to disk (we just write directly to bypass the lock).
        fresh_state = {"_run_token": "TOKEN-NEW",
                       "status": "running",
                       "nodes": {}, "trace": []}
        with open(LR_AGENT_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(fresh_state, fh)

        # Step 3: an orphan thread holding the OLD token tries to
        # _maybe_save its own snapshot. The helper must REFUSE.
        orphan_snapshot = {"_run_token": "TOKEN-OLD",
                           "status": "running",
                           "nodes": {"orphan": {"status": "ok"}},
                           "trace": [{"event": "orphan-save"}]}
        wrote = agent_runner._maybe_save(orphan_snapshot, "TOKEN-OLD")
        _check(wrote is False,
               "_maybe_save returned False on orphan clobber attempt")

        # On-disk state must STILL be the new run's state — the
        # orphan's write did not land.
        with open(LR_AGENT_STATE_FILE, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        _check(on_disk.get("_run_token") == "TOKEN-NEW",
               f"on-disk token unchanged "
               f"(got {on_disk.get('_run_token')!r})")
        _check("orphan" not in (on_disk.get("nodes") or {}),
               "orphan's nodes did NOT leak into the new run's state")

        # Sanity: a thread holding the CURRENT token still saves.
        new_snapshot = {"_run_token": "TOKEN-NEW",
                        "status": "running",
                        "nodes": {"current": {"status": "ok"}},
                        "trace": [{"event": "current-save"}]}
        wrote = agent_runner._maybe_save(new_snapshot, "TOKEN-NEW")
        _check(wrote is True,
               "_maybe_save returned True for the current owner")
        with open(LR_AGENT_STATE_FILE, "r", encoding="utf-8") as fh:
            on_disk = json.load(fh)
        _check("current" in (on_disk.get("nodes") or {}),
               "current owner's save landed on disk")
    finally:
        # Restore the workspace state so other tests aren't perturbed.
        if original is not None:
            Path(LR_AGENT_STATE_FILE).write_bytes(original)
        elif os.path.exists(LR_AGENT_STATE_FILE):
            os.remove(LR_AGENT_STATE_FILE)


def main() -> int:
    tests = (
        test_runner_emits_stopped_status_after_stop_after,
        test_runner_has_run_token_machinery,
        test_maybe_save_blocks_orphan_clobber,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[runner-token-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[runner-token-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
