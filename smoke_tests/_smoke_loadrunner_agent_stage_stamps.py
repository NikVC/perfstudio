"""Smoke tests for non-HTTP stamping of the LoadRunner state.json.

Why this suite exists
---------------------
The user reported: "if i auto apply, when i open controller [/tools/loadrunner]
i do not see latest timings on each step". Diagnosis: the agent's
``enhance`` node calls ``stage1_preprocess_snapshots.run()`` etc. directly
(bypassing ``handlers._run_stage``) and never updated
``tools/loadrunner/workspace/state.json``, so the legacy correlator UI
kept rendering stale ``stages.<sid>.ts`` from the user's last manual click.

What this suite pins
--------------------
* ``loadrunner.shared.record_stage_run`` is callable WITHOUT going through
  the HTTP loop, writes the canonical ``{status, message, ts}`` shape,
  and matches what ``handlers._mark_stage`` writes — the legacy UI
  cannot tell agent-written entries from handler-written ones.
* Every call refreshes the timestamp (so "Run again 2 seconds later"
  produces a strictly later ``ts`` — not the cached one from the
  previous call).
* The execution_log is appended (capped at 500 entries) so the agent's
  auto-apply leaves a chronological audit trail next to the user's
  manual clicks.
* Persist failures are swallowed — the function returns ``False`` rather
  than raising, so a busy auto-apply doesn't abort because state.json
  is locked or the disk is full.
* The agent's ``enhance`` node calls ``record_stage_run`` for every
  correlator stage it runs (Stages 0/1/2/3 always; Stages 4 & 5 in
  ``auto_apply`` / ``auto_apply_safe``).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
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


# ── Helper: write_through behaviour ────────────────────────────────────────
def _isolated_workspace():
    """Return a (tmpdir, restore_fn) pair that points the loadrunner
    workspace at a fresh tmp dir for the test, and restores the original
    paths afterwards. Deliberately NOT a fixture — keeps the suite
    runnable as plain ``python _smoke_*.py``."""
    from tools.loadrunner import shared as lr_shared
    orig = {
        "LR_WORKSPACE":  lr_shared.LR_WORKSPACE,
        "LR_OUTPUTS":    lr_shared.LR_OUTPUTS,
        "LR_STATE_FILE": lr_shared.LR_STATE_FILE,
        "SNAPSHOTS_DIR": lr_shared.SNAPSHOTS_DIR,
    }
    tmp = tempfile.mkdtemp(prefix="lr_stamp_smoke_")
    lr_shared.LR_WORKSPACE  = tmp
    lr_shared.LR_OUTPUTS    = os.path.join(tmp, "outputs")
    lr_shared.LR_STATE_FILE = os.path.join(tmp, "state.json")
    lr_shared.SNAPSHOTS_DIR = os.path.join(tmp, "snapshots")
    def restore():
        for k, v in orig.items():
            setattr(lr_shared, k, v)
        shutil.rmtree(tmp, ignore_errors=True)
    return tmp, restore


def test_record_stage_run_creates_state_json_when_missing():
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        # First call must succeed even though state.json doesn't exist
        # yet — the helper has to materialise a default state on its own.
        ok = lr_shared.record_stage_run(
            "validate", "ok", "agent auto-apply test")
        assert ok is True
        assert os.path.exists(lr_shared.LR_STATE_FILE)
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        assert doc["stages"]["validate"]["status"]  == "ok"
        assert doc["stages"]["validate"]["message"] == "agent auto-apply test"
        assert doc["stages"]["validate"]["ts"], "ts must be set"
    finally:
        restore()


def test_record_stage_run_overwrites_just_the_target_stage():
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        # Pre-seed unrelated stages so we can verify they survive untouched.
        lr_shared.record_stage_run("validate", "ok", "first run")
        lr_shared.record_stage_run("filter",   "ok", "user-applied 5 hosts")
        # Now do the auto-apply-style call: stage1 only.
        lr_shared.record_stage_run("stage1", "ok", "agent: 11 snapshots")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        # filter must be untouched — auto-apply doesn't run filter, so the
        # user's manual filter result should still be on the page.
        assert doc["stages"]["filter"]["message"] == "user-applied 5 hosts"
        assert doc["stages"]["stage1"]["message"] == "agent: 11 snapshots"
        # validate stays as-is too.
        assert doc["stages"]["validate"]["message"] == "first run"
    finally:
        restore()


def test_record_stage_run_advances_ts_on_repeat_call():
    """Running the same stage twice must produce a STRICTLY later ts.
    Without this, the user's "Last run X ago" pill freezes at the first
    timestamp and the whole feature is pointless on a re-run."""
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        lr_shared.record_stage_run("stage1", "ok", "first")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            ts1 = json.load(f)["stages"]["stage1"]["ts"]
        # Sleep just over the resolution of stamp_now() (whole seconds) so
        # the second call is guaranteed to land in a later second bucket.
        time.sleep(1.05)
        lr_shared.record_stage_run("stage1", "ok", "second")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        assert doc["stages"]["stage1"]["message"] == "second"
        assert doc["stages"]["stage1"]["ts"] > ts1, \
            f"ts must advance on re-run; got {doc['stages']['stage1']['ts']!r} vs {ts1!r}"
    finally:
        restore()


def test_execution_log_appended_with_agent_source_marker():
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        lr_shared.record_stage_run("stage5", "ok", "agent: rewrote Action.c")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        assert doc["execution_log"], "execution_log must have at least one entry"
        latest = doc["execution_log"][-1]
        assert latest["stage"]   == "stage5"
        assert latest["level"]   == "ok"
        assert latest["message"] == "agent: rewrote Action.c"
        assert latest["source"]  == "agent", \
            "source marker lets the UI distinguish agent vs handler writes"
    finally:
        restore()


def test_execution_log_capped_so_state_json_doesnt_grow_unbounded():
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        # Hammer well past the cap to confirm the trim fires.
        for i in range(550):
            lr_shared.record_stage_run("stage1", "ok", f"run {i}")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        assert len(doc["execution_log"]) == 500, \
            f"execution_log not capped at 500 — got {len(doc['execution_log'])}"
        # The OLDEST entries are dropped (FIFO trim) — last entry must be
        # the most recent one we just wrote.
        assert doc["execution_log"][-1]["message"] == "run 549"
    finally:
        restore()


def test_record_stage_run_returns_false_on_disk_failure():
    """Permission / disk-full / locked-file failures must NOT raise — a
    busy auto-apply should not abort because state.json is unwritable."""
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        # Point the state file at a directory that cannot be opened for
        # writing. Use a path WITH a non-existent parent that we then
        # also chmod-block — but on Windows chmod is unreliable, so
        # simulate with a path whose tmp side-file collides with a dir.
        bad_dir = os.path.join(tmp, "block")
        os.makedirs(bad_dir, exist_ok=True)
        # state.json.tmp would conflict with a directory of the same name
        lr_shared.LR_STATE_FILE = os.path.join(tmp, "state.json")
        os.makedirs(lr_shared.LR_STATE_FILE + ".tmp", exist_ok=True)
        ok = lr_shared.record_stage_run("stage1", "ok", "should fail")
        assert ok is False, \
            "record_stage_run must return False on write failure, not raise"
    finally:
        restore()


# ── Wire-up: the agent enhance node calls record_stage_run ────────────────
def test_enhance_node_propose_path_calls_record_stage_run_for_0_to_3():
    """Pin the static call-graph: every stage in the propose-path loop
    must end with a record_stage_run call so the LR correlator page
    reflects the agent's run, even when the user only clicked Propose."""
    enhance_src = (HERE / "tools" / "lr_agent" / "nodes" / "enhance.py"
                   ).read_text(encoding="utf-8")
    # The third tuple element is the lr_stage_id we pass to
    # record_stage_run. Pin all four so a future refactor that
    # collapses the loop has to update this test too.
    for tup in (
        '("validate",  stage0_validate.run,                "validate"),',
        '("snapshots", stage1_preprocess_snapshots.run,    "stage1"),',
        '("parse",     stage2_parse_action.run,            "stage2"),',
        '("deps",      stage3_dependency_analysis.run,     "stage3"),',
    ):
        assert tup in enhance_src, \
            f"propose-path stage tuple no longer present: {tup}"
    assert "lr_shared.record_stage_run(" in enhance_src
    # The success-and-failure branches inside the for-loop each invoke
    # record_stage_run. Cheap proof: the call appears at least 3 times
    # in the file (once on crash, once on each iteration, once each in
    # stage 4 + stage 5). 6 is the floor for a healthy file.
    count = enhance_src.count("lr_shared.record_stage_run(")
    assert count >= 6, \
        f"expected ≥6 record_stage_run calls in enhance.py; found {count}"


def test_enhance_node_auto_apply_path_stamps_stage4_and_stage5():
    enhance_src = (HERE / "tools" / "lr_agent" / "nodes" / "enhance.py"
                   ).read_text(encoding="utf-8")
    # Stage 4 success + Stage 5 success have explicit stamping calls
    # right after the result-ok check. We pin the literal stage-id
    # strings so a future refactor that renames them in the LR shared
    # layer can't silently drift away from the UI's expected ids.
    assert 'lr_shared.record_stage_run(\n        "stage4", "ok",' in enhance_src \
        or '"stage4", "ok",' in enhance_src, \
        "stage4 success branch no longer stamps the LR correlator state"
    assert '"stage5", "ok",' in enhance_src, \
        "stage5 success branch no longer stamps the LR correlator state"
    # Failure branches must stamp too — a stamped error tells the user
    # "the agent tried this 30 sec ago and it failed" instead of "no
    # idea what's going on, the page is frozen".
    assert '"stage4", "error",' in enhance_src
    assert '"stage5", "error",' in enhance_src


def test_record_stage_run_shape_matches_handler_mark_stage():
    """The LR correlator UI doesn't know which writer produced an entry
    — it only knows the shape. Confirm the shape we write exactly
    matches what handlers._mark_stage writes."""
    tmp, restore = _isolated_workspace()
    try:
        from tools.loadrunner import shared as lr_shared
        lr_shared.record_stage_run("stage2", "ok", "agent: parsed")
        with open(lr_shared.LR_STATE_FILE, "r", encoding="utf-8") as f:
            entry = json.load(f)["stages"]["stage2"]
        # Exactly the three keys handlers._mark_stage writes — adding
        # a new one here without updating the UI's reader would break
        # the round-trip silently.
        assert set(entry.keys()) == {"status", "message", "ts"}, \
            f"shape drifted from handlers._mark_stage: {sorted(entry.keys())}"
    finally:
        restore()


# ── Test runner ──────────────────────────────────────────────────────────
def _run():
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"OK   {name}")
            except Exception as e:
                failed.append((name, e))
                print(f"FAIL {name}: {e!r}")
    print()
    if failed:
        print(f"{len(failed)} failure(s).")
        sys.exit(1)
    print("All loadrunner agent-stage-stamp smoke tests passed.")


if __name__ == "__main__":
    _run()
