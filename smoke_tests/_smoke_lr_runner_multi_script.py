"""Smoke tests for the multi-script LR Runner foundation.

What this suite pins:

* ``shared.resolve_scenario_groups`` returns the correct list for every
  scenario shape we ship: explicit groups, single library fallback,
  legacy ``state.script`` fallback, and the no-script edge case (which
  must return an empty list, not raise).
* The script library helpers (``library_add_script`` /
  ``library_remove_script``) round-trip via state AND via the on-disk
  manifest, and ``library_remove_script`` prunes any
  ``scenario.groups`` row that referenced the removed script — the
  invariant that prevents the UI from showing a phantom group after a
  delete.
* ``stage0_prepare.run`` with ``mode="replace"`` wipes everything and
  mirrors the new entry to the legacy slot. With ``mode="add"`` AND
  a non-empty library, the legacy slot is left alone. With
  ``mode="add"`` AND an empty library, the new entry is also mirrored
  (so the very first ``add`` still works for legacy code paths).
  With ``mode="add"`` + ``make_primary=True``, the legacy slot is
  force-remirrored even with a non-empty library — this is the
  agent's recorder→enhance bridge: the freshly-imported recording
  must drive the next stage, not whatever happened to be primary
  before. (Regression guard for the user-reported "I just recorded
  the flow how come there is no data" bug.)
* ``stage1_scenario._render_lrs`` (modern Controller-loadable format,
  switched 2026-06-15 in response to the user's "no scenario is
  loaded" report) emits per-group ``[Group_N]`` sections, ``ScriptPath``
  pointing at the .usr FILE (not the directory), and per-group
  ``[Group_N_RTS]`` + ``[ScheduleByGroup_N]`` blocks alongside the
  scenario-wide schedule. The legacy indexed-key style
  (``ScriptName1=`` inside ``[Group]``) is gone — that's the format
  Controller silently dropped on File→Open.
* ``stage1_scenario._build_bundle`` keeps the flat ``Script/`` layout
  for single-group scenarios (Controller / mdrv backward compat) and
  switches to per-script ``Script/<basename>/`` for multi-group.
* ``handlers._validate_group_payload`` rejects malformed inputs (bad
  vusers, unknown script_id, duplicated group ids, invalid
  think_time_mode / log_level / run_mode) and accepts correctly-formed
  payloads.

The suite uses a TEMPORARY workspace by monkey-patching every
``LR_RUNNER_*`` path constant on ``shared`` so it never touches the
real ``har2locust/tools/lr_runner/workspace/``. This means it can be
run without disturbing the user's in-flight scenarios."""

from __future__ import annotations

import io
import os
import re
import shutil
import sys
import tempfile
import zipfile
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

# ── Failure tracking ─────────────────────────────────────────────────────
_TESTS_RUN  = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why or "assertion failed")


# ── Workspace plumbing ────────────────────────────────────────────────────

def _redirect_workspace_to(tmp: Path) -> dict:
    """Redirect every shared.LR_RUNNER_* path constant into ``tmp`` so
    each test file lives in a sandbox. Returns a dict of the originals
    so a teardown can restore them (nice for interactive use; the
    standalone script just exits the process)."""
    from tools.lr_runner import shared
    originals: dict = {}
    overrides = {
        "LR_RUNNER_WORKSPACE":         str(tmp),
        "LR_RUNNER_OUTPUTS":           str(tmp / "outputs"),
        "LR_RUNNER_SCRIPT_DIR":        str(tmp / "script"),
        "LR_RUNNER_SCRIPTS_ROOT":      str(tmp / "scripts"),
        "LR_RUNNER_SCRIPTS_MANIFEST":  str(tmp / "scripts.json"),
        "LR_RUNNER_RESULTS_DIR":       str(tmp / "results"),
        "LR_RUNNER_REPLAY_LOG_DIR":    str(tmp / "replay_logs"),
        "LR_RUNNER_RUN_LOG_DIR":       str(tmp / "run_logs"),
        "LR_RUNNER_REPORT_LOG_DIR":    str(tmp / "report_logs"),
        "LR_RUNNER_LIBRARY_DIR":       str(tmp / "library"),
        "LR_RUNNER_STATE_FILE":        str(tmp / "state.json"),
        "LR_RUNNER_SCRIPT_ZIP":        str(tmp / "script.zip"),
        "LR_RUNNER_SCENARIO_LRS":      str(tmp / "outputs" / "scenario.lrs"),
        "LR_RUNNER_RUN_README":        str(tmp / "outputs" / "RUN_INSTRUCTIONS.txt"),
        "LR_RUNNER_BUNDLE_ZIP":        str(tmp / "outputs" / "lr_runner_bundle.zip"),
        "LR_RUNNER_REPORT_HTML":       str(tmp / "outputs" / "report.html"),
    }
    for k, v in overrides.items():
        originals[k] = getattr(shared, k)
        setattr(shared, k, v)
    # Stage modules import these constants by name; re-bind their
    # references too so a stage running under the redirected paths
    # writes to the sandbox.
    from tools.lr_runner.steps import stage0_prepare, stage1_scenario
    for mod in (stage0_prepare, stage1_scenario):
        for k in overrides:
            if hasattr(mod, k):
                setattr(mod, k, overrides[k])
    shared.ensure_lr_runner_dirs()
    return originals


def _make_fake_vugen_script_zip(target_zip: Path, basename: str = "test_script") -> None:
    """Build a minimal-but-realistic VuGen script zip that Stage 0
    will accept (Action.c + default.cfg + default.usp + default.usr)."""
    target_zip.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        prefix = f"{basename}/"
        zf.writestr(prefix + "Action.c", "Action() { return 0; }\n")
        zf.writestr(prefix + "default.cfg",
                    "[Iterations]\nNumOfIterations=1\n"
                    "[Log]\nLogOptions=LogBrief\nMsgClassData=0\n"
                    "MsgClassParameters=0\nMsgClassFull=0\n"
                    "[ThinkTime]\nPacingMillis=1000\n")
        zf.writestr(prefix + "default.usp",
                    '[RunLogicInitRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicRunRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicEndRoot]\nRunLogicNumOfIterations="1"\n')
        zf.writestr(prefix + "default.usr",
                    "[General]\nName=test\nProtocol=Web\n")
    target_zip.write_bytes(buf.getvalue())


# ── Tests: shared.py ──────────────────────────────────────────────────────

def t_resolve_groups_explicit(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    state = shared.default_state()
    # Set up two scripts manually (skip Stage 0 for this unit test).
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "scripts" / "scr_xxx" / "Action.c"),
        script_dir=str(tmp / "scripts" / "scr_xxx"),
        file_count=1, size_bytes=10)
    s2 = shared.library_add_script(state, name="checkout",
        source="upload", zip_path=None,
        action_c=str(tmp / "scripts" / "scr_yyy" / "Action.c"),
        script_dir=str(tmp / "scripts" / "scr_yyy"),
        file_count=1, size_bytes=10)
    state["scenario"]["groups"] = [
        {"id": "grp_login",    "script_id": s1["id"], "vusers": 5,
         "pacing_sec": 2, "iterations": 3, "think_time_mode": "ignore"},
        {"id": "grp_checkout", "script_id": s2["id"], "vusers": 10,
         "log_level": "extended"},
    ]
    resolved = shared.resolve_scenario_groups(state)
    _assert(len(resolved) == 2,
            "explicit groups → 2 resolved",
            f"got {len(resolved)}")
    _assert(resolved[0]["script_id"] == s1["id"]
            and resolved[1]["script_id"] == s2["id"],
            "explicit groups preserve order")
    _assert(resolved[0]["vusers"] == 5 and resolved[1]["vusers"] == 10,
            "explicit groups carry per-group vusers",
            f"got {resolved[0]['vusers']}, {resolved[1]['vusers']}")
    _assert(resolved[0]["iterations"] == 3,
            "per-group iterations override scenario default")
    _assert(resolved[0]["think_time_mode"] == "ignore",
            "per-group think_time_mode override applies")
    _assert(resolved[1]["log_level"] == "extended",
            "per-group log_level override applies")
    _assert(resolved[0]["pacing_sec"] == 2,
            "per-group pacing_sec override applies")


def t_resolve_groups_single_library_fallback(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    state = shared.default_state()
    # No groups configured, but one library entry exists. Should
    # synthesize a single-group fallback from legacy fields.
    s1 = shared.library_add_script(state, name="only",
        source="upload", zip_path=None,
        action_c=str(tmp / "scripts" / "scr_xxx" / "Action.c"),
        script_dir=str(tmp / "scripts" / "scr_xxx"),
        file_count=1, size_bytes=10)
    state["scenario"]["vusers"]      = 7
    state["scenario"]["pacing_sec"]  = 4
    state["scenario"]["iterations"]  = 2
    resolved = shared.resolve_scenario_groups(state)
    _assert(len(resolved) == 1, "single library → 1 resolved group",
            f"got {len(resolved)}")
    _assert(resolved[0]["script_id"] == s1["id"],
            "synthesised group points at library[0]")
    _assert(resolved[0]["vusers"] == 7,
            "synthesised group inherits scenario.vusers")
    _assert(resolved[0]["pacing_sec"] == 4,
            "synthesised group inherits scenario.pacing_sec")
    _assert(resolved[0]["iterations"] == 2,
            "synthesised group inherits scenario.iterations")


def t_resolve_groups_legacy_only(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    state = shared.default_state()
    state["scripts"] = []   # explicitly no library
    # Legacy state.script populated (this is what a v2 state.json
    # looks like before the multi-script migration).
    legacy_dir = tmp / "script"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_action_c = legacy_dir / "Action.c"
    legacy_action_c.write_text("Action() { return 0; }\n")
    state["script"] = {
        "source": "upload", "zip_path": None,
        "name": "legacy.zip", "size": 10, "file_count": 1,
        "action_c": str(legacy_action_c),
        "imported_at": "2026-06-01T00:00:00Z",
    }
    state["scenario"]["vusers"] = 12
    resolved = shared.resolve_scenario_groups(state)
    _assert(len(resolved) == 1, "legacy state.script → 1 resolved",
            f"got {len(resolved)}")
    _assert(resolved[0]["script_id"] == "scr_legacy",
            "legacy fallback uses synthetic id 'scr_legacy'",
            f"got id={resolved[0]['script_id']!r}")
    _assert(resolved[0]["vusers"] == 12,
            "legacy fallback inherits scenario.vusers")
    _assert(resolved[0]["script_dir"] == str(legacy_dir),
            "legacy fallback points at LR_RUNNER_SCRIPT_DIR")


def t_resolve_groups_no_script(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    state = shared.default_state()
    state["scripts"] = []
    state["script"]["action_c"] = None
    resolved = shared.resolve_scenario_groups(state)
    _assert(resolved == [],
            "no scripts available → empty resolved list (no exception)",
            f"got {resolved!r}")


def t_library_add_remove_roundtrip(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    state = shared.default_state()

    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake1" / "Action.c"),
        script_dir=str(tmp / "fake1"),
        file_count=2, size_bytes=99)
    s2 = shared.library_add_script(state, name="checkout",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake2" / "Action.c"),
        script_dir=str(tmp / "fake2"),
        file_count=3, size_bytes=88)
    _assert(re.match(r"^scr_[0-9a-f]{8}$", s1["id"]) is not None,
            "minted script id matches scr_<8 hex> pattern",
            f"got {s1['id']!r}")
    _assert(s1["id"] != s2["id"],
            "two minted ids are unique")
    _assert(len(state["scripts"]) == 2,
            "state.scripts holds both entries")
    _assert(os.path.isfile(shared.LR_RUNNER_SCRIPTS_MANIFEST),
            "manifest written to disk")

    # Reference s1 from a group; remove s1 — the group should be
    # pruned automatically.
    state["scenario"]["groups"] = [
        {"id": "grp_a", "script_id": s1["id"], "vusers": 5},
        {"id": "grp_b", "script_id": s2["id"], "vusers": 5},
    ]
    out = shared.library_remove_script(state, s1["id"])
    _assert(out["removed"] is True, "remove → removed=True")
    _assert(out["groups_pruned"] == 1,
            "remove pruned the referencing group",
            f"groups_pruned={out['groups_pruned']}")
    _assert(len(state["scripts"]) == 1,
            "state.scripts shrunk to 1 after remove")
    remaining = state["scenario"]["groups"]
    _assert(len(remaining) == 1 and remaining[0]["script_id"] == s2["id"],
            "remaining group still references s2",
            f"got {remaining!r}")

    # Idempotent delete.
    out2 = shared.library_remove_script(state, s1["id"])
    _assert(out2["removed"] is False,
            "double-remove is idempotent (removed=False)")


# ── Tests: stage0_prepare ────────────────────────────────────────────────

def t_stage0_replace_wipes_and_mirrors(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage0_prepare

    fake_zip = tmp / "input1.zip"
    _make_fake_vugen_script_zip(fake_zip, basename="login")
    state = shared.default_state()
    out = stage0_prepare.run(state, source="upload",
                             raw_body_bytes=fake_zip.read_bytes(),
                             original_filename="login.zip",
                             mode="replace",
                             script_name="login")
    _assert(out["ok"] is True, "stage0 mode=replace returns ok=True",
            f"err: {out.get('message')}")
    _assert(len(state["scripts"]) == 1,
            "library has exactly one entry after replace")
    _assert(os.path.isfile(state["script"]["action_c"]),
            "legacy state.script.action_c points at a real file")
    _assert(os.path.isdir(shared.LR_RUNNER_SCRIPT_DIR)
            and os.listdir(shared.LR_RUNNER_SCRIPT_DIR),
            "legacy slot mirrored from library entry")


def t_stage0_add_preserves_legacy(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage0_prepare

    state = shared.default_state()
    # Seed with a primary via mode=replace.
    z1 = tmp / "z1.zip"
    _make_fake_vugen_script_zip(z1, basename="login")
    r1 = stage0_prepare.run(state, source="upload",
                            raw_body_bytes=z1.read_bytes(),
                            original_filename="login.zip",
                            mode="replace", script_name="login")
    legacy_action_c_after_replace = state["script"]["action_c"]
    legacy_mtime_after_replace = os.path.getmtime(legacy_action_c_after_replace)

    # Add a second script via mode=add.
    z2 = tmp / "z2.zip"
    _make_fake_vugen_script_zip(z2, basename="checkout")
    r2 = stage0_prepare.run(state, source="upload",
                            raw_body_bytes=z2.read_bytes(),
                            original_filename="checkout.zip",
                            mode="add", script_name="checkout")
    _assert(r2["ok"] is True, "stage0 mode=add returns ok=True",
            f"err: {r2.get('message')}")
    _assert(len(state["scripts"]) == 2,
            "library has 2 entries after add",
            f"got {len(state['scripts'])}")
    _assert(state["script"]["action_c"] == legacy_action_c_after_replace,
            "mode=add did NOT change legacy state.script.action_c",
            f"changed to {state['script']['action_c']!r}")
    _assert(os.path.getmtime(legacy_action_c_after_replace)
            == legacy_mtime_after_replace,
            "mode=add did not touch legacy slot files on disk")


def t_stage0_add_when_empty_mirrors(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage0_prepare

    state = shared.default_state()
    z1 = tmp / "z1.zip"
    _make_fake_vugen_script_zip(z1, basename="login")
    out = stage0_prepare.run(state, source="upload",
                             raw_body_bytes=z1.read_bytes(),
                             original_filename="login.zip",
                             mode="add", script_name="login")
    _assert(out["ok"] is True, "stage0 mode=add (empty library) ok",
            f"err: {out.get('message')}")
    _assert(state["script"].get("action_c") is not None,
            "first add into empty library still mirrors to legacy slot",
            f"state.script.action_c={state['script'].get('action_c')!r}")


def t_stage0_add_make_primary_remirrors_to_legacy(tmp: Path) -> None:
    """Regression guard: agent's recorder→enhance bridge.

    Before the fix:
      * User uploads a script (any source) → library has 1 entry, legacy
        slot mirrors it.
      * User records a fresh flow → agent calls stage0_prepare in mode=add.
      * Library was non-empty, so legacy slot was NOT updated. Enhance
        scanned the legacy slot, missed the new ``data/`` snapshots, and
        skipped — even though the freshly recorded zip had perfect input.

    After the fix:
      * Same flow with ``make_primary=True`` → legacy slot is force-mirrored
        to the new entry. Enhance now sees the just-recorded ``data/``
        folder and runs correlation as expected.
    """
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage0_prepare

    state = shared.default_state()

    # Seed: prior upload with NO data/ folder (simulates the user's
    # stale 6/5 WebSocket VuGen upload that started this whole bug
    # report). Use a unique Action.c marker so we can tell stale vs
    # fresh apart on disk after the legacy slot's wrapper folder has
    # been flattened away.
    z1 = tmp / "stale.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("stale_websocket/Action.c",
                    "/* MARKER: stale-no-snapshots */\n"
                    "Action() { return 0; }\n")
        zf.writestr("stale_websocket/default.cfg", "[Iterations]\nNumOfIterations=1\n")
        zf.writestr("stale_websocket/default.usp",
                    '[RunLogicInitRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicRunRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicEndRoot]\nRunLogicNumOfIterations="1"\n')
        zf.writestr("stale_websocket/default.usr",
                    "[General]\nName=stale\nProtocol=Web\n")
    z1.write_bytes(buf.getvalue())

    r1 = stage0_prepare.run(state, source="upload",
                            raw_body_bytes=z1.read_bytes(),
                            original_filename="stale.zip",
                            mode="replace", script_name="stale")
    _assert(r1["ok"] is True, "seed: stale primary imported",
            f"err: {r1.get('message')}")
    legacy_action_c = state["script"]["action_c"]
    with open(legacy_action_c, "r") as fh:
        seeded_content = fh.read()
    _assert("MARKER: stale-no-snapshots" in seeded_content,
            "seed: legacy slot mirrors the stale upload",
            f"content: {seeded_content!r}")
    _assert(not os.path.isdir(os.path.join(shared.LR_RUNNER_SCRIPT_DIR, "data")),
            "seed: legacy slot has no data/ folder (stale upload had none)",
            "but data/ exists in legacy slot")

    # Build a "fresh recording" zip that includes a data/ snapshots
    # folder — exactly what the recorder produces and what enhance
    # needs to perform correlation. Different MARKER in Action.c so
    # we can tell stale vs fresh apart even after the flatten step.
    z2 = tmp / "fresh_recording.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("recorded_script/Action.c",
                    "/* MARKER: fresh-with-snapshots */\n"
                    "Action() { return 0; }\n")
        zf.writestr("recorded_script/default.cfg", "[Iterations]\nNumOfIterations=1\n")
        zf.writestr("recorded_script/default.usp",
                    '[RunLogicInitRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicRunRoot]\nRunLogicNumOfIterations="1"\n'
                    '[RunLogicEndRoot]\nRunLogicNumOfIterations="1"\n')
        zf.writestr("recorded_script/recorded_script.usr",
                    "[General]\nName=fresh\nProtocol=Web\n")
        zf.writestr("recorded_script/data/t1.inf", "[WebRequest]\nMethod=GET\n")
        zf.writestr("recorded_script/data/t1.txt", "<html>response body 1</html>")
        zf.writestr("recorded_script/data/t2.inf", "[WebRequest]\nMethod=POST\n")
        zf.writestr("recorded_script/data/t2.txt", '{"ok":true}')
    z2.write_bytes(buf.getvalue())

    # Agent-style import: mode="add" + make_primary=True. Library is
    # already non-empty, so without make_primary the legacy slot would
    # stay pointed at the stale upload.
    r2 = stage0_prepare.run(state, source="upload",
                            raw_body_bytes=z2.read_bytes(),
                            original_filename="recorded_script.zip",
                            mode="add", make_primary=True,
                            script_name="recorded_script")
    _assert(r2["ok"] is True, "stage0 add+make_primary returns ok",
            f"err: {r2.get('message')}")
    _assert(len(state["scripts"]) == 2,
            "library now has 2 entries (stale + fresh)",
            f"got {len(state['scripts'])}")

    # CRITICAL invariant 1: legacy Action.c must now contain the FRESH
    # marker, not the stale one. _flatten_single_top_level_dir strips
    # the wrapper folder so we discriminate by file content, not path.
    new_legacy_action_c = state["script"]["action_c"]
    with open(new_legacy_action_c, "r") as fh:
        new_content = fh.read()
    _assert("MARKER: fresh-with-snapshots" in new_content,
            "make_primary=True remirrored FRESH Action.c into legacy slot",
            f"content: {new_content!r}")
    _assert("MARKER: stale-no-snapshots" not in new_content,
            "stale Action.c was overwritten by the fresh import",
            "found the stale marker — old content survived the remirror")

    # CRITICAL invariant 2: the data/ snapshots must be visible in the
    # legacy slot — this is what enhance scans for. Without the fix,
    # this folder would not exist in the legacy slot.
    legacy_data_dir = os.path.join(shared.LR_RUNNER_SCRIPT_DIR, "data")
    _assert(os.path.isdir(legacy_data_dir),
            "legacy slot has the data/ folder from the new recording",
            f"missing dir: {legacy_data_dir}")
    inf_files = [f for f in os.listdir(legacy_data_dir) if f.endswith(".inf")]
    body_files = [f for f in os.listdir(legacy_data_dir) if f.endswith(".txt")]
    _assert(len(inf_files) >= 2 and len(body_files) >= 2,
            "legacy slot has both .inf manifests and response bodies",
            f"inf={inf_files!r}, body={body_files!r}")


def t_stage0_add_make_primary_default_false_preserves_old_behavior(tmp: Path) -> None:
    """Sibling guard: ``make_primary`` defaults to False so the existing
    "+ Add another script" UI flow keeps its non-disruptive behaviour
    (the user explicitly wanted to keep the old primary)."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage0_prepare

    state = shared.default_state()
    z1 = tmp / "z1.zip"
    _make_fake_vugen_script_zip(z1, basename="primary")
    stage0_prepare.run(state, source="upload",
                       raw_body_bytes=z1.read_bytes(),
                       original_filename="primary.zip",
                       mode="replace", script_name="primary")
    legacy_before = state["script"]["action_c"]

    z2 = tmp / "z2.zip"
    _make_fake_vugen_script_zip(z2, basename="secondary")
    stage0_prepare.run(state, source="upload",
                       raw_body_bytes=z2.read_bytes(),
                       original_filename="secondary.zip",
                       mode="add", script_name="secondary")
    _assert(state["script"]["action_c"] == legacy_before,
            "mode=add without make_primary leaves legacy slot alone",
            f"changed to {state['script']['action_c']!r}")


# ── Tests: stage1_scenario._render_lrs ────────────────────────────────────

def t_render_lrs_single_group_controller_format(tmp: Path) -> None:
    """Single-group .lrs uses the modern Controller-loadable format:
    per-group ``[Group_0]`` section, ``ScriptPath`` resolves to the
    .usr FILE (not a directory), and the schedule lives in both the
    scenario-wide ``[Schedule]`` and a per-group
    ``[ScheduleByGroup_0]``. Pinned 2026-06-15 in response to the
    user reporting "I have opened scenario.lrs but no scenario is
    loaded" — the old indexed-key format silently failed Controller's
    INI loader."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps.stage1_scenario import _render_lrs

    # Stage a real .usr file so _resolve_usr_path picks it up rather
    # than the synthesised fallback path.
    script_dir = tmp / "single_script"
    script_dir.mkdir()
    (script_dir / "login_flow.usr").write_text("[General]\nType=Multi\n")

    text = _render_lrs(
        scenario_name="MyScenario",
        groups=[{
            "group_name": None,
            "script_name": "login_flow",
            "script_dir":  str(script_dir),
            "vusers":      10,
            "pacing_sec":  1,
            "think_time_mode": "as_recorded",
            "log_level":   "brief",
            "run_mode":    "Continuous",
        }],
        results_dir=r"C:\Path\To\Results",
        ramp_up_sec=60, duration_sec=600, ramp_down_sec=30,
        load_generator="localhost",
        pacing_sec=1, think_time_mode="as_recorded",
        log_level="brief",
    )
    _assert("GroupCount=1" in text,
            "single-group .lrs has GroupCount=1")
    _assert("[Vuser]" in text and "ResetVusersAtNewIteration=" in text,
            "[Vuser] section present (required by Controller loader)")
    _assert("[Group_0]" in text,
            "single-group .lrs uses per-group section [Group_0]")
    _assert("[Group_1]" not in text,
            "single-group .lrs does NOT emit [Group_1]")
    # Legacy indexed-key style must not appear — that's the format
    # Controller silently dropped.
    _assert("ScriptName1=" not in text and "GroupName1=" not in text,
            "legacy indexed keys (ScriptName1=, GroupName1=) are gone")
    _assert("ScriptName=login_flow" in text,
            "per-group ScriptName key present in [Group_0]")
    _assert(".usr" in text and "ScriptPath=" in text,
            "ScriptPath points at a .usr FILE, not a directory")
    _assert("Quantity=10" in text,
            "per-group Quantity present")
    _assert("[Group_0_RTS]" in text and "PacingMillis=1000" in text,
            "per-group RTS block always emitted (round-trip safe)")
    _assert("[ScheduleByGroup_0]" in text and "Action2Count=10" in text,
            "per-group schedule block emitted")
    _assert("[Schedule]" in text and "ScheduleByGroup=1" in text,
            "scenario-wide schedule keeps ScheduleByGroup=1 hint")


def t_render_lrs_multi_group(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps.stage1_scenario import _render_lrs

    # Stage real .usr files so ScriptPath resolves cleanly.
    login_dir = tmp / "login_dir"; login_dir.mkdir()
    (login_dir / "login.usr").write_text("[General]\nType=Multi\n")
    chk_dir = tmp / "checkout_dir"; chk_dir.mkdir()
    (chk_dir / "checkout.usr").write_text("[General]\nType=Multi\n")

    text = _render_lrs(
        scenario_name="Mixed",
        groups=[
            {"group_name": None, "script_name": "login",
             "script_dir":  str(login_dir),
             "vusers": 10, "pacing_sec": 1, "think_time_mode": "as_recorded",
             "log_level": "brief", "run_mode": "Continuous"},
            {"group_name": None, "script_name": "checkout",
             "script_dir":  str(chk_dir),
             "vusers": 50, "pacing_sec": 5, "think_time_mode": "ignore",
             "log_level": "extended", "run_mode": "Continuous"},
        ],
        results_dir=r"C:\Path\To\Results",
        ramp_up_sec=120, duration_sec=900, ramp_down_sec=60,
        load_generator="localhost",
        pacing_sec=1, think_time_mode="as_recorded",
        log_level="brief",
    )
    _assert("GroupCount=2" in text, "multi-group .lrs has GroupCount=2")
    _assert("[Group_0]" in text and "[Group_1]" in text,
            "both per-group sections present")
    _assert("ScriptName=login" in text and "ScriptName=checkout" in text,
            "both ScriptName entries present in their group sections")
    _assert("Quantity=10" in text and "Quantity=50" in text,
            "per-group Quantity values present")
    _assert(text.count("[ScheduleByGroup_") == 2,
            "two per-group schedule sections emitted",
            f"found {text.count('[ScheduleByGroup_')}")
    # Scenario-wide [Schedule] still totals all groups — that's the
    # fallback for Controller versions that ignore ScheduleByGroup=1.
    _assert("Action2Count=60" in text and "Action4Count=60" in text,
            "scenario-wide schedule sums all group vusers (10+50=60)",
            f"text={text!r}")
    # Per-group RTS — group 2 has divergent values; group 1 matches
    # the scenario default but we still emit its block (always-on
    # round-trip safety).
    _assert("[Group_0_RTS]" in text and "[Group_1_RTS]" in text,
            "per-group RTS blocks emitted for every group")
    _assert("PacingMillis=5000" in text,
            "group 2 RTS override carries the larger pacing (5000ms)")
    _assert("LogLevel=Extended" in text,
            "group 2 RTS override carries Extended log level")
    # Legacy keys must not slip back in.
    _assert("ScriptName1=" not in text and "GroupName2=" not in text,
            "no legacy indexed keys")


# ── Tests: stage1_scenario._build_bundle ─────────────────────────────────

def t_build_bundle_single_group_flat(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps.stage1_scenario import _build_bundle

    src = tmp / "src_single"
    src.mkdir()
    (src / "Action.c").write_text("x")
    (src / "default.cfg").write_text("y")

    lrs = tmp / "scenario.lrs"
    readme = tmp / "RUN_INSTRUCTIONS.txt"
    bundle = tmp / "bundle.zip"
    lrs.write_text("seed")
    readme.write_text("readme")

    n = _build_bundle(lrs_path=str(lrs), readme_path=str(readme),
                      bundle_path=str(bundle),
                      script_dirs=[("", str(src))])
    _assert(n == 2, "single-group bundle counts both source files",
            f"got {n}")
    with zipfile.ZipFile(bundle) as zf:
        names = sorted(zf.namelist())
    _assert("Script/Action.c" in names and "Script/default.cfg" in names,
            "single-group bundle has flat Script/ layout",
            f"names={names}")
    _assert(not any(n.startswith("Script/src_single/") for n in names),
            "single-group bundle does NOT nest under per-script subfolder")


def t_build_bundle_multi_group_subfolders(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps.stage1_scenario import _build_bundle

    src1 = tmp / "src_login"
    src2 = tmp / "src_checkout"
    src1.mkdir(); src2.mkdir()
    (src1 / "Action.c").write_text("a")
    (src2 / "Action.c").write_text("b")

    lrs = tmp / "scenario.lrs"
    readme = tmp / "RUN_INSTRUCTIONS.txt"
    bundle = tmp / "bundle.zip"
    lrs.write_text("seed")
    readme.write_text("readme")

    n = _build_bundle(lrs_path=str(lrs), readme_path=str(readme),
                      bundle_path=str(bundle),
                      script_dirs=[("login", str(src1)),
                                   ("checkout", str(src2))])
    _assert(n == 2, "multi-group bundle counts files across all groups",
            f"got {n}")
    with zipfile.ZipFile(bundle) as zf:
        names = sorted(zf.namelist())
    _assert("Script/login/Action.c" in names
            and "Script/checkout/Action.c" in names,
            "multi-group bundle has Script/<basename>/ layout per group",
            f"names={names}")


# ── Tests: handlers._validate_group_payload ──────────────────────────────

def t_validate_groups_happy_path(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared, handlers
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake1" / "Action.c"),
        script_dir=str(tmp / "fake1"),
        file_count=1, size_bytes=10)
    raw = [
        {"id": "grp_a", "script_id": s1["id"], "vusers": 10,
         "pacing_sec": 2, "iterations": 5,
         "think_time_mode": "ignore", "log_level": "extended",
         "run_mode": "Continuous"},
    ]
    ok, err, clean = handlers._validate_group_payload(state, raw)
    _assert(ok, "happy-path groups payload validates",
            f"err={err!r}")
    _assert(clean[0]["script_id"] == s1["id"],
            "validated group preserves script_id")
    _assert(clean[0]["pacing_sec"] == 2,
            "validated group preserves pacing_sec")


def t_validate_groups_rejects_unknown_script(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared, handlers
    state = shared.default_state()
    raw = [{"id": "grp_a", "script_id": "scr_doesnotexist", "vusers": 10}]
    ok, err, _ = handlers._validate_group_payload(state, raw)
    _assert(not ok, "unknown script_id rejected")
    _assert("library" in err.lower(),
            "error message mentions the library",
            f"err={err!r}")


def t_validate_groups_rejects_bad_vusers(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared, handlers
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake1" / "Action.c"),
        script_dir=str(tmp / "fake1"),
        file_count=1, size_bytes=10)
    for bad in (0, -1, 50_001, "ten", None):
        raw = [{"id": "grp_a", "script_id": s1["id"], "vusers": bad}]
        ok, err, _ = handlers._validate_group_payload(state, raw)
        _assert(not ok, f"bad vusers={bad!r} rejected",
                f"err={err!r}")


def t_validate_groups_rejects_duplicate_id(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared, handlers
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake1" / "Action.c"),
        script_dir=str(tmp / "fake1"),
        file_count=1, size_bytes=10)
    raw = [
        {"id": "grp_x", "script_id": s1["id"], "vusers": 5},
        {"id": "grp_x", "script_id": s1["id"], "vusers": 7},
    ]
    ok, err, _ = handlers._validate_group_payload(state, raw)
    _assert(not ok, "duplicate group id rejected")
    _assert("dup" in err.lower() or "unique" in err.lower(),
            "duplicate-id error message is descriptive",
            f"err={err!r}")


def t_validate_groups_empty_list_is_ok(tmp: Path) -> None:
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared, handlers
    state = shared.default_state()
    ok, err, clean = handlers._validate_group_payload(state, [])
    _assert(ok and clean == [],
            "empty groups[] accepted (legacy fallback)",
            f"err={err!r}, clean={clean!r}")


# ── Tests: legacy guard helper (back-compat) ──────────────────────────
#
# The Checkpoint A guard ``_multi_group_blocks_headless`` was a
# temporary block to stop multi-group scenarios from silently running
# only group 1. Now that Checkpoint B's per-group fan-out is in place
# the guard is a no-op: it always returns ``(False, "")`` so external
# callers that imported it for early-fail integration testing still
# see a stable signature, but every code path now allows multi-group
# headless. These two tests pin that "no-op" contract so a future
# refactor that re-introduces blocking would fail fast here.

def t_headless_guard_is_now_a_noop_for_multi_group(tmp: Path) -> None:
    """Checkpoint B: multi-group scenarios MUST pass the guard.
    Pre-Checkpoint-B this test asserted the opposite; the inversion
    documents the behaviour change."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake1" / "Action.c"),
        script_dir=str(tmp / "fake1"),
        file_count=1, size_bytes=10)
    s2 = shared.library_add_script(state, name="checkout",
        source="upload", zip_path=None,
        action_c=str(tmp / "fake2" / "Action.c"),
        script_dir=str(tmp / "fake2"),
        file_count=1, size_bytes=10)
    state["scenario"]["groups"] = [
        {"id": "grp_a", "script_id": s1["id"], "vusers": 5},
        {"id": "grp_b", "script_id": s2["id"], "vusers": 5},
    ]
    blocked, msg = stage3_execute._multi_group_blocks_headless(state)
    _assert(blocked is False,
            "multi-group no longer blocks headless after Checkpoint B",
            f"blocked={blocked}, msg={msg!r}")
    _assert(msg == "",
            "guard message is empty in the no-op state",
            f"msg={msg!r}")


def t_headless_guard_is_a_noop_for_single_group(tmp: Path) -> None:
    """Single-group scenarios obviously must also pass — this is the
    regression guard for the legacy single-script case."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    state = shared.default_state()
    legacy_dir = tmp / "script"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_action_c = legacy_dir / "Action.c"
    legacy_action_c.write_text("Action() { return 0; }\n")
    state["script"] = {
        "source": "upload", "zip_path": None, "name": "legacy.zip",
        "size": 10, "file_count": 1,
        "action_c": str(legacy_action_c),
        "imported_at": "2026-06-01T00:00:00Z",
    }
    blocked, _ = stage3_execute._multi_group_blocks_headless(state)
    _assert(not blocked,
            "single-script (legacy) scenario does NOT block headless")


# ── Tests: per-group execution resolution ──────────────────────────────

def t_resolve_execution_groups_legacy_synth(tmp: Path) -> None:
    """No scenario.groups[] + a legacy state.script must still resolve
    to a 1-element exec list — the migration path for users who never
    touched the multi-group editor."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    # Materialise a real Action.c + .usr in the legacy slot so the
    # synthesise paths can land somewhere.
    sdir = Path(shared.LR_RUNNER_SCRIPT_DIR)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "Action.c").write_text("Action() { return 0; }\n")
    (sdir / "default.usr").write_text("[General]\r\nType=Multi\r\n")
    state = shared.default_state()
    state["script"]["action_c"] = str(sdir / "Action.c")
    state["scenario"]["vusers"]      = 7
    state["scenario"]["iterations"]  = 3
    state["scenario"]["duration_sec"] = 0   # iteration mode
    groups, err = stage3_execute._resolve_execution_groups(state)
    _assert(err == "", "no error on legacy fallback", f"err={err!r}")
    _assert(len(groups) == 1,
            "exactly one synthetic group from legacy fields",
            f"got {len(groups)}")
    g = groups[0]
    _assert(g["vusers"] == 7,
            "legacy scenario.vusers carried into the group",
            f"got {g['vusers']}")
    _assert(g["iteration_mode"] == "iterations",
            "iteration mode set when duration_sec=0",
            f"got {g['iteration_mode']}")
    _assert(g["iterations"] == 3,
            "iterations honoured in iteration mode",
            f"got {g['iterations']}")


def t_resolve_execution_groups_duration_inflates_iterations(tmp: Path) -> None:
    """Duration mode must inflate every group's mdrv -iterations to
    INFINITE_ITERATIONS so mdrv keeps looping until the cap fires.
    Pre-existing single-script logic — pinned here so the multi-
    group rewrite can't regress it."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    sdir = Path(shared.LR_RUNNER_SCRIPT_DIR)
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "Action.c").write_text("Action() { return 0; }\n")
    (sdir / "default.usr").write_text("[General]\r\nType=Multi\r\n")
    state = shared.default_state()
    state["script"]["action_c"] = str(sdir / "Action.c")
    state["scenario"]["vusers"]       = 5
    state["scenario"]["iterations"]   = 4
    state["scenario"]["duration_sec"] = 60   # duration mode
    groups, err = stage3_execute._resolve_execution_groups(state)
    _assert(err == "", "no error", f"err={err!r}")
    _assert(groups[0]["iteration_mode"] == "duration",
            "iteration_mode flips to 'duration' when duration_sec>0",
            f"got {groups[0]['iteration_mode']}")
    _assert(groups[0]["iterations"] >= stage3_execute.INFINITE_ITERATIONS,
            "iterations inflated to INFINITE_ITERATIONS in duration mode",
            f"got {groups[0]['iterations']}")


def t_resolve_execution_groups_multi(tmp: Path) -> None:
    """Multi-group resolution: each entry in scenario.groups[] gets
    its own resolved exec dict with the right .usr path, vuser count
    and iteration override."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    # Two real script dirs with their own .usr + Action.c.
    for name in ("login", "checkout"):
        d = tmp / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "Action.c").write_text("Action() { return 0; }\n")
        (d / "default.usr").write_text("[General]\r\nType=Multi\r\n")
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="login",
        source="upload", zip_path=None,
        action_c=str(tmp / "login" / "Action.c"),
        script_dir=str(tmp / "login"),
        file_count=2, size_bytes=20)
    s2 = shared.library_add_script(state, name="checkout",
        source="upload", zip_path=None,
        action_c=str(tmp / "checkout" / "Action.c"),
        script_dir=str(tmp / "checkout"),
        file_count=2, size_bytes=20)
    state["scenario"]["groups"] = [
        {"id": "grp_a", "script_id": s1["id"], "vusers": 5,
         "iterations": 2},
        {"id": "grp_b", "script_id": s2["id"], "vusers": 8,
         "iterations": 4},
    ]
    state["scenario"]["duration_sec"] = 0   # iteration mode
    groups, err = stage3_execute._resolve_execution_groups(state)
    _assert(err == "", "no error", f"err={err!r}")
    _assert(len(groups) == 2, "exactly 2 groups resolved",
            f"got {len(groups)}")
    _assert(groups[0]["script_name"] == "login"
            and groups[1]["script_name"] == "checkout",
            "group order preserved from scenario.groups",
            f"got {[g['script_name'] for g in groups]}")
    _assert(groups[0]["vusers"] == 5 and groups[1]["vusers"] == 8,
            "per-group vuser counts",
            f"got {[g['vusers'] for g in groups]}")
    _assert(groups[0]["iterations"] == 2 and groups[1]["iterations"] == 4,
            "per-group iterations honoured in iteration mode",
            f"got {[g['iterations'] for g in groups]}")
    _assert(groups[0]["script_dir"].endswith("login")
            and groups[1]["script_dir"].endswith("checkout"),
            "per-group script_dir routing",
            f"got {[g['script_dir'] for g in groups]}")


def t_resolve_execution_groups_missing_usr_errors(tmp: Path) -> None:
    """A group whose script_dir has neither a .usr nor an Action.c to
    synthesise from must surface a clear error rather than silently
    spawning nothing."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner import shared
    from tools.lr_runner.steps import stage3_execute
    bad_dir = tmp / "broken"
    bad_dir.mkdir(parents=True, exist_ok=True)
    state = shared.default_state()
    s1 = shared.library_add_script(state, name="broken",
        source="upload", zip_path=None,
        action_c=str(bad_dir / "Action.c"),   # we never write this
        script_dir=str(bad_dir),
        file_count=0, size_bytes=0)
    state["scenario"]["groups"] = [
        {"id": "grp_a", "script_id": s1["id"], "vusers": 1},
    ]
    groups, err = stage3_execute._resolve_execution_groups(state)
    _assert(groups == [], "no groups returned on resolution error",
            f"got {groups!r}")
    _assert("broken" in err and ".usr" in err,
            "error names the offending group + the missing .usr",
            f"err={err!r}")


def t_build_execution_state_legacy_compat(tmp: Path) -> None:
    """A 1-element groups list must produce the same flat fields the
    pre-Checkpoint-B path produced. Critical for keeping every
    existing single-script smoke test passing without changes."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    g0 = {
        "group_id":       "grp_legacy",
        "script_id":      "scr_legacy",
        "script_name":    "script",
        "script_dir":     "/tmp/script",
        "usr_path":       "/tmp/script/default.usr",
        "vusers_planned": 5,
        "vusers_spawned": 1,
        "vusers_done":    0,
        "vusers":         [{"vuser_id": 1, "pid": 12345,
                            "log_path": "/tmp/vu1.log",
                            "out_dir": "/tmp/vu1"}],
        "schedule":       [0.0, 1.0, 2.0, 3.0, 4.0],
        "iterations":     999_999,
        "iteration_mode": "duration",
        "pacing_sec":     0,
        "log_level":      "brief",
    }
    ex = stage3_execute._build_execution_state(
        mdrv="/tmp/mdrv.exe", run_id="run_x",
        results_dir="/tmp/results", log_path="/tmp/agg.log",
        status="running", started_at="2026-06-04T00:00:00+00:00",
        ended_at=None, exit_code=None,
        ramp_up_sec=4, duration_sec=60,
        iter_mode="duration",
        group_states=[g0],
    )
    # Flat fields mirror groups[0] for single-group runs.
    _assert(ex["vusers_planned"] == 5,
            "flat vusers_planned mirrors the 1 group")
    _assert(ex["vusers"] == g0["vusers"],
            "flat vusers list IS groups[0].vusers (identity)")
    _assert(ex["schedule"] == g0["schedule"],
            "flat schedule mirrors groups[0].schedule")
    _assert(ex["usr_path"] == g0["usr_path"],
            "flat usr_path mirrors groups[0].usr_path")
    _assert(ex["iterations"] == 999_999,
            "flat iterations mirrors groups[0]")
    _assert(len(ex["groups"]) == 1,
            "groups[] always present for stage4 / UI consumers")


def t_build_execution_state_multi_group_sums(tmp: Path) -> None:
    """Multi-group runs: flat fields are SUMS / UNIONS across groups,
    not just groups[0]. Critical for legacy consumers that only read
    flat fields (e.g. the headless cap check)."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    g_a = {
        "group_id": "grp_a", "script_id": "s1", "script_name": "login",
        "script_dir": "/tmp/login", "usr_path": "/tmp/login/u.usr",
        "vusers_planned": 5, "vusers_spawned": 5, "vusers_done": 2,
        "vusers": [{"vuser_id": i, "group_id": "grp_a"} for i in range(1, 6)],
        "schedule": [0, 1, 2, 3, 4], "iterations": 999_999,
        "iteration_mode": "duration", "pacing_sec": 0, "log_level": "brief",
    }
    g_b = {
        "group_id": "grp_b", "script_id": "s2", "script_name": "checkout",
        "script_dir": "/tmp/checkout", "usr_path": "/tmp/checkout/u.usr",
        "vusers_planned": 8, "vusers_spawned": 8, "vusers_done": 1,
        "vusers": [{"vuser_id": i, "group_id": "grp_b"} for i in range(1, 9)],
        "schedule": [0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5],
        "iterations": 999_999, "iteration_mode": "duration",
        "pacing_sec": 0, "log_level": "brief",
    }
    ex = stage3_execute._build_execution_state(
        mdrv="/tmp/mdrv.exe", run_id="run_x",
        results_dir="/tmp/results", log_path="/tmp/agg.log",
        status="running", started_at="2026-06-04T00:00:00+00:00",
        ended_at=None, exit_code=None,
        ramp_up_sec=4, duration_sec=60,
        iter_mode="duration",
        group_states=[g_a, g_b],
    )
    _assert(ex["vusers_planned"] == 13,
            "flat vusers_planned = 5 + 8 across groups",
            f"got {ex['vusers_planned']}")
    _assert(ex["vusers_spawned"] == 13,
            "flat vusers_spawned = sum of per-group spawned",
            f"got {ex['vusers_spawned']}")
    _assert(ex["vusers_done"] == 3,
            "flat vusers_done = 2 + 1",
            f"got {ex['vusers_done']}")
    _assert(len(ex["vusers"]) == 13,
            "flat vusers = union of all groups' vusers",
            f"got {len(ex['vusers'])}")
    # Tagging — every vuser carries its group_id so live tx + report
    # can attribute events to the right group later.
    a_count = sum(1 for v in ex["vusers"] if v.get("group_id") == "grp_a")
    b_count = sum(1 for v in ex["vusers"] if v.get("group_id") == "grp_b")
    _assert(a_count == 5 and b_count == 8,
            "every vuser tagged with its group_id (5 in grp_a, 8 in grp_b)",
            f"got a={a_count}, b={b_count}")
    _assert(len(ex["groups"]) == 2,
            "groups[] preserves per-group structure")


def t_legacy_execution_migration(tmp: Path) -> None:
    """A pre-Checkpoint-B execution dict (no groups[], flat fields
    only) must migrate cleanly so a resumed poll() doesn't stall."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    ex = {
        "mode": "headless", "run_id": "run_legacy", "status": "running",
        "started_at": "2026-06-04T00:00:00+00:00",
        "vusers_planned": 5, "vusers_spawned": 2, "vusers_done": 0,
        "vusers": [{"vuser_id": 1, "pid": 100, "out_dir": "/tmp/vu1"},
                   {"vuser_id": 2, "pid": 200, "out_dir": "/tmp/vu2"}],
        "schedule": [0.0, 0.5, 1.0, 1.5, 2.0],
        "iterations": 999_999, "iteration_mode": "duration",
        "usr_path": "/tmp/legacy.usr",
    }
    stage3_execute._migrate_legacy_execution_to_groups(ex)
    _assert("groups" in ex and len(ex["groups"]) == 1,
            "migration produces a 1-element groups list",
            f"groups={ex.get('groups')!r}")
    g = ex["groups"][0]
    _assert(g["group_id"] == "grp_legacy",
            "migrated group has stable id 'grp_legacy'")
    _assert(g["vusers_planned"] == 5
            and len(g["vusers"]) == 2
            and g["schedule"] == [0.0, 0.5, 1.0, 1.5, 2.0],
            "migrated group carries the legacy flat fields")
    # Idempotent — calling again must not duplicate.
    stage3_execute._migrate_legacy_execution_to_groups(ex)
    _assert(len(ex["groups"]) == 1,
            "migration is idempotent (no duplicate groups[])")


# ── Tests: per-group live tx (Phase B2) ───────────────────────────────

def t_add_rt_sample_writes_per_group_buckets(tmp: Path) -> None:
    """``_add_rt_sample`` must populate three series at once for a
    multi-group run: overall, per-name, AND per-group. Without the
    third, the UI has no way to render coloured lines per script."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    live = {
        "rt_buckets":          [],
        "rt_buckets_by_name":  {},
        "rt_buckets_by_group": {},
        "rt_history_sec":      stage3_execute.RT_BUCKET_HISTORY_SEC,
    }
    # Two groups, two events each — enough to confirm both buckets
    # accumulate without spilling into each other.
    t0 = 1_000_000.0
    stage3_execute._add_rt_sample(live, t0,     0.5, "T0_login",   group_id="grp_a")
    stage3_execute._add_rt_sample(live, t0,     0.7, "T1_search",  group_id="grp_a")
    stage3_execute._add_rt_sample(live, t0,     1.2, "T0_pay",     group_id="grp_b")
    stage3_execute._add_rt_sample(live, t0,     1.4, "T1_confirm", group_id="grp_b")
    by_group = live["rt_buckets_by_group"]
    _assert(set(by_group.keys()) == {"grp_a", "grp_b"},
            "per-group dict has exactly the two groups we fed",
            f"keys={list(by_group.keys())!r}")
    _assert(by_group["grp_a"][-1]["count"] == 2,
            "grp_a bucket counted 2 events",
            f"grp_a={by_group['grp_a']}")
    _assert(by_group["grp_b"][-1]["count"] == 2,
            "grp_b bucket counted 2 events",
            f"grp_b={by_group['grp_b']}")
    # Independence — sums must not bleed across groups.
    sum_a = by_group["grp_a"][-1]["sum_ms"]
    sum_b = by_group["grp_b"][-1]["sum_ms"]
    _assert(abs(sum_a - 1200.0) < 0.001,
            "grp_a sum_ms = 500+700 ms (independent of grp_b)",
            f"got {sum_a}")
    _assert(abs(sum_b - 2600.0) < 0.001,
            "grp_b sum_ms = 1200+1400 ms (independent of grp_a)",
            f"got {sum_b}")
    # Overall series still includes everything.
    _assert(live["rt_buckets"][-1]["count"] == 4,
            "overall series accumulates all 4 events across groups",
            f"got {live['rt_buckets']}")


def t_add_rt_sample_no_group_id_skips_group_view(tmp: Path) -> None:
    """Legacy callers (no group_id) must NOT spill into the per-
    group view. Otherwise a single-script run from older state
    would acquire phantom 'undefined' groups."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    live = {
        "rt_buckets":          [],
        "rt_buckets_by_name":  {},
        "rt_buckets_by_group": {},
        "rt_history_sec":      stage3_execute.RT_BUCKET_HISTORY_SEC,
    }
    stage3_execute._add_rt_sample(live, 1_000_000.0, 0.5, "T0_login")
    _assert(live["rt_buckets_by_group"] == {},
            "per-group dict stays empty when no group_id is provided",
            f"got {live['rt_buckets_by_group']!r}")
    # The overall and per-name views still see the event.
    _assert(live["rt_buckets"][-1]["count"] == 1,
            "overall view still counts the no-group event")
    _assert("T0_login" in live["rt_buckets_by_name"],
            "per-name view still indexes the event")


def t_update_live_tx_buckets_events_per_group(tmp: Path) -> None:
    """Integration: synthesise vusers from two groups, drop fake
    drv.log lines into each, and verify ``_update_live_tx`` produces
    a complete per-group ``by_group`` payload (counts, recent, tps,
    rt_buckets_by_group)."""
    _redirect_workspace_to(tmp)
    import time as _t
    from datetime import datetime, timezone
    from tools.lr_runner.steps import stage3_execute
    # Use a recent ``started_at`` so events land inside the rolling
    # RT history window (10 min) — a hardcoded date trips the trim.
    started_iso = (datetime.now(timezone.utc)
                   .replace(microsecond=0).isoformat()
                   .replace("+00:00", "+00:00"))

    # Two per-vuser drv.log files with two transaction-end lines each.
    # Lines must match the ``_RE_LIVE_TX_END`` shape exactly (the same
    # regex stage4 uses for the final report).
    def _vuser(group_id, lines):
        d = tmp / f"vu_{group_id}"
        d.mkdir(parents=True, exist_ok=True)
        log = d / "drv.log"
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {
            "vuser_id": 1, "group_id": group_id,
            "out_dir":  str(d),
            "started_at": started_iso,
            "ended_at":   None,
        }
    line_a1 = ('Action.c(10): Notify: Transaction "T0_login" '
               'ended with a "Pass" status (Duration: 0.250).')
    line_a2 = ('Action.c(20): Notify: Transaction "T1_search" '
               'ended with a "Pass" status (Duration: 0.500).')
    line_b1 = ('Action.c(10): Notify: Transaction "T0_pay" '
               'ended with a "Pass" status (Duration: 1.200).')
    line_b2 = ('Action.c(20): Notify: Transaction "T1_confirm" '
               'ended with a "Fail" status (Duration: 0.800).')
    ex = {
        "mode": "headless", "run_id": "run_x",
        "started_at": started_iso,
        "vusers": [
            _vuser("grp_a", [line_a1, line_a2]),
            _vuser("grp_b", [line_b1, line_b2]),
        ],
    }
    stage3_execute._update_live_tx(ex)
    live = ex["live_tx"]
    _assert(set(live["by_group"].keys()) == {"grp_a", "grp_b"},
            "by_group dict has exactly the 2 groups fed",
            f"got {set(live['by_group'].keys())!r}")
    grp_a = live["by_group"]["grp_a"]
    grp_b = live["by_group"]["grp_b"]
    _assert(grp_a["total"] == 2 and grp_b["total"] == 2,
            "per-group totals split events correctly (2 + 2)",
            f"a={grp_a['total']}, b={grp_b['total']}")
    # Per-name dict inside each group keeps the right events.
    _assert("T0_login" in grp_a["by_name"]
            and "T1_search" in grp_a["by_name"]
            and "T0_login" not in grp_b["by_name"],
            "grp_a's by_name only has its own transaction names",
            f"a={list(grp_a['by_name'])!r}, b={list(grp_b['by_name'])!r}")
    _assert(grp_b["by_name"]["T1_confirm"]["fail"] == 1
            and grp_b["by_name"]["T1_confirm"]["pass"] == 0,
            "fail status routed into per-group counter for grp_b",
            f"b T1_confirm={grp_b['by_name'].get('T1_confirm')}")
    # Overall view still aggregates everything.
    _assert(live["total"] == 4,
            "overall live_tx.total counts all 4 events",
            f"got {live['total']}")
    # Per-group RT chart series populated.
    rt_by_group = live["rt_buckets_by_group"]
    _assert(set(rt_by_group.keys()) == {"grp_a", "grp_b"},
            "rt_buckets_by_group keyed by group_id",
            f"got {set(rt_by_group.keys())!r}")
    _assert(rt_by_group["grp_a"][-1]["count"] == 2,
            "grp_a's RT bucket has 2 samples",
            f"got {rt_by_group['grp_a']!r}")


def t_update_live_tx_backfills_pre_ckpt_b_state(tmp: Path) -> None:
    """A live_tx dict written by a pre-Checkpoint-B build (no
    by_group / rt_buckets_by_group keys) must NOT KeyError when the
    new code polls it — instead the fields are materialised lazily
    so the next event lands cleanly."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    ex = {
        "mode": "headless", "run_id": "run_old",
        "started_at": "2026-06-04T00:00:00+00:00",
        "vusers": [],
        # Pre-Checkpoint-B live_tx (no by_group, no rt_buckets_by_group).
        "live_tx": {
            "by_name": {}, "recent": [], "tps": 0.0,
            "tps_window_sec": 30, "total": 0,
            "current_per_vuser": {}, "rt_buckets": [],
            "rt_buckets_by_name": {}, "rt_history_sec": 600,
            "updated_at": "",
        },
    }
    stage3_execute._update_live_tx(ex)
    _assert("by_group" in ex["live_tx"]
            and ex["live_tx"]["by_group"] == {},
            "by_group materialised on the first poll after upgrade")
    _assert("rt_buckets_by_group" in ex["live_tx"]
            and ex["live_tx"]["rt_buckets_by_group"] == {},
            "rt_buckets_by_group materialised on the first poll after upgrade")


# ── Tests: stage4 per-group reporting (Phase B3) ──────────────────────

def _make_drv_log(out_dir: Path, lines: list[str]) -> str:
    """Materialise a drv.log with the given lines under ``out_dir``.
    Returns the log path. Used by the stage4 per-group tests so they
    can drive the real :func:`_aggregate_vuser_stats` parser."""
    out_dir.mkdir(parents=True, exist_ok=True)
    log = out_dir / "drv.log"
    log.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return str(log)


def t_aggregate_per_group_stats_splits_transactions(tmp: Path) -> None:
    """Two groups, each with distinctly-named transactions in its
    drv.log: per-group aggregation must surface ONLY that group's
    transactions in its block, while the scenario rollup still sees
    everything."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage4_report
    started = "2026-06-04T00:00:00+00:00"
    ended   = "2026-06-04T00:00:30+00:00"
    log_a = _make_drv_log(tmp / "vu_a", [
        'Action.c(10): Notify: Transaction "T0_login" ended with a "Pass" status (Duration: 0.250).',
        'Action.c(20): Notify: Transaction "T1_search" ended with a "Pass" status (Duration: 0.500).',
    ])
    log_b = _make_drv_log(tmp / "vu_b", [
        'Action.c(10): Notify: Transaction "T0_pay" ended with a "Pass" status (Duration: 1.200).',
        'Action.c(20): Notify: Transaction "T1_confirm" ended with a "Fail" status (Duration: 0.800).',
    ])
    v_a = {"vuser_id": 1, "group_id": "grp_a", "exit_code": 0,
           "started_at": started, "ended_at": ended,
           "log_path": log_a, "out_dir": str(tmp / "vu_a")}
    v_b = {"vuser_id": 1, "group_id": "grp_b", "exit_code": 0,
           "started_at": started, "ended_at": ended,
           "log_path": log_b, "out_dir": str(tmp / "vu_b")}
    execution = {
        "started_at": started, "ramp_up_sec": 0,
        "vusers": [v_a, v_b],
        "groups": [
            {"group_id": "grp_a", "script_id": "s1",
             "script_name": "login", "vusers_planned": 1,
             "vusers": [v_a]},
            {"group_id": "grp_b", "script_id": "s2",
             "script_name": "checkout", "vusers_planned": 1,
             "vusers": [v_b]},
        ],
    }
    per_group = stage4_report._aggregate_per_group_stats(execution, sla_input={})
    _assert(len(per_group) == 2,
            "two per-group blocks for two groups",
            f"got {len(per_group)}")
    grp_a = next(g for g in per_group if g["group_id"] == "grp_a")
    grp_b = next(g for g in per_group if g["group_id"] == "grp_b")
    a_names = {r["name"] for r in grp_a["transactions"]}
    b_names = {r["name"] for r in grp_b["transactions"]}
    _assert(a_names == {"T0_login", "T1_search"},
            "grp_a transactions table has only login/search",
            f"got {a_names}")
    _assert(b_names == {"T0_pay", "T1_confirm"},
            "grp_b transactions table has only pay/confirm",
            f"got {b_names}")
    _assert(grp_a["passed"] == 2 and grp_a["failed"] == 0,
            "grp_a counts: 2 pass / 0 fail",
            f"a passed={grp_a['passed']}, failed={grp_a['failed']}")
    _assert(grp_b["passed"] == 1 and grp_b["failed"] == 1,
            "grp_b counts: 1 pass / 1 fail",
            f"b passed={grp_b['passed']}, failed={grp_b['failed']}")
    _assert(grp_a["script_name"] == "login"
            and grp_b["script_name"] == "checkout",
            "per-group block carries script_name for the report",
            f"a={grp_a['script_name']}, b={grp_b['script_name']}")

    # Scenario rollup must see EVERY transaction across groups.
    overall = stage4_report._aggregate_vuser_stats(execution)
    overall_names = {r["name"] for r in overall["transactions"]}
    _assert(overall_names == {"T0_login", "T1_search",
                              "T0_pay", "T1_confirm"},
            "scenario rollup transactions = union across groups",
            f"got {overall_names}")


def t_aggregate_per_group_stats_empty_for_legacy(tmp: Path) -> None:
    """Single-script (no execution.groups) must still work — the
    helper returns an empty list and the report falls back to
    rendering only the scenario rollup. Critical regression guard
    so existing single-script reports don't gain a phantom Per-
    Group section."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage4_report
    execution = {
        "started_at": "2026-06-04T00:00:00+00:00",
        "ramp_up_sec": 0,
        "vusers": [],
        # NO 'groups' key — pre-Checkpoint-B execution dict.
    }
    per_group = stage4_report._aggregate_per_group_stats(execution, {})
    _assert(per_group == [],
            "per-group stats empty for legacy execution dict",
            f"got {per_group!r}")


def t_aggregate_per_group_stats_independent_sla(tmp: Path) -> None:
    """Same scenario-wide SLA must be evaluated independently per
    group. A breach in group_b must not flip group_a's verdict, and
    vice versa."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage4_report
    started = "2026-06-04T00:00:00+00:00"
    ended   = "2026-06-04T00:00:30+00:00"
    # grp_a is fast (under 1s p95). grp_b has a 5s response — would
    # blow a 1s p95 SLA.
    log_a = _make_drv_log(tmp / "vu_a", [
        'Action.c(10): Notify: Transaction "T0_login" ended with a "Pass" status (Duration: 0.300).',
        'Action.c(11): Notify: Transaction "T0_login" ended with a "Pass" status (Duration: 0.350).',
    ])
    log_b = _make_drv_log(tmp / "vu_b", [
        'Action.c(10): Notify: Transaction "T0_pay" ended with a "Pass" status (Duration: 5.000).',
        'Action.c(11): Notify: Transaction "T0_pay" ended with a "Pass" status (Duration: 5.500).',
    ])
    v_a = {"vuser_id": 1, "group_id": "grp_a", "exit_code": 0,
           "started_at": started, "ended_at": ended,
           "log_path": log_a, "out_dir": str(tmp / "vu_a")}
    v_b = {"vuser_id": 1, "group_id": "grp_b", "exit_code": 0,
           "started_at": started, "ended_at": ended,
           "log_path": log_b, "out_dir": str(tmp / "vu_b")}
    execution = {
        "started_at": started, "ramp_up_sec": 0,
        "vusers": [v_a, v_b],
        "groups": [
            {"group_id": "grp_a", "script_name": "login",
             "vusers_planned": 1, "vusers": [v_a]},
            {"group_id": "grp_b", "script_name": "checkout",
             "vusers_planned": 1, "vusers": [v_b]},
        ],
    }
    sla = {"p95_max_sec": 1.0}
    per_group = stage4_report._aggregate_per_group_stats(execution, sla)
    grp_a = next(g for g in per_group if g["group_id"] == "grp_a")
    grp_b = next(g for g in per_group if g["group_id"] == "grp_b")
    _assert(grp_a["sla"]["overall"] == "pass",
            "grp_a passes 1s p95 SLA (300/350ms)",
            f"got {grp_a['sla']}")
    _assert(grp_b["sla"]["overall"] == "fail",
            "grp_b fails 1s p95 SLA (5000/5500ms)",
            f"got {grp_b['sla']}")


def t_render_headless_html_omits_per_group_for_single(tmp: Path) -> None:
    """Single-group report must NOT contain the 'Per-group breakdown'
    section. Pinning byte-compatibility for legacy single-script
    consumers."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage4_report
    html_str = stage4_report._render_headless_html(
        execution={"run_id": "run_1",
                   "started_at": "2026-06-04T00:00:00+00:00",
                   "ended_at":   "2026-06-04T00:00:30+00:00"},
        summary={"vusers_planned": 1, "ok_vusers": 1, "error_vusers": 0,
                 "total_errors": 0},
        tx_stats={"transactions": [], "transactions_full_run": [],
                  "errors_by_code": [], "window": {"ramp_up_sec": 0,
                  "windows_identical": True, "steady_state_events": 0,
                  "ramp_events": 0}, "total_passed": 0, "total_failed": 0,
                  "sla": {"configured": False, "overall": "pass"}},
        per_group_stats=[{"group_id": "grp_legacy",
                          "script_name": "script", "vusers": 1}],
    )
    _assert("Per-group breakdown" not in html_str,
            "single-group report has no 'Per-group breakdown' section")


def t_render_headless_html_emits_per_group_for_multi(tmp: Path) -> None:
    """Multi-group report MUST contain a 'Per-group breakdown'
    section with one ``<details>`` block per group, each showing
    the script_name and a transaction table."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage4_report
    per_group = [
        {"group_id": "grp_a", "script_name": "login", "vusers": 5,
         "passed": 10, "failed": 0,
         "transactions": [{"name": "T0_login", "count": 10,
                          "pass": 10, "fail": 0, "fail_pct": 0.0,
                          "avg_sec": 0.3, "min_sec": 0.2, "max_sec": 0.4,
                          "p50_sec": 0.3, "p90_sec": 0.4, "p95_sec": 0.4,
                          "p99_sec": 0.4, "stddev_sec": 0.05,
                          "stats_basis": "pass"}],
         "errors_by_code": [], "sla": {"configured": False,
                                       "overall": "pass"}},
        {"group_id": "grp_b", "script_name": "checkout", "vusers": 5,
         "passed": 8, "failed": 2,
         "transactions": [{"name": "T0_pay", "count": 10,
                          "pass": 8, "fail": 2, "fail_pct": 20.0,
                          "avg_sec": 1.5, "min_sec": 1.2, "max_sec": 2.0,
                          "p50_sec": 1.5, "p90_sec": 1.9, "p95_sec": 2.0,
                          "p99_sec": 2.0, "stddev_sec": 0.2,
                          "stats_basis": "pass"}],
         "errors_by_code": [{"code": "27728", "count": 2,
                             "top_messages": []}],
         "sla": {"configured": False, "overall": "pass"}},
    ]
    html_str = stage4_report._render_headless_html(
        execution={"run_id": "run_1",
                   "started_at": "2026-06-04T00:00:00+00:00",
                   "ended_at":   "2026-06-04T00:00:30+00:00"},
        summary={"vusers_planned": 10, "ok_vusers": 10, "error_vusers": 0,
                 "total_errors": 2},
        tx_stats={"transactions": [], "transactions_full_run": [],
                  "errors_by_code": [], "window": {"ramp_up_sec": 0,
                  "windows_identical": True, "steady_state_events": 18,
                  "ramp_events": 0}, "total_passed": 18,
                  "total_failed": 2,
                  "sla": {"configured": False, "overall": "pass"}},
        per_group_stats=per_group,
    )
    _assert("Per-group breakdown" in html_str,
            "multi-group report has a 'Per-group breakdown' section")
    _assert("Group: login" in html_str
            and "Group: checkout" in html_str,
            "section names every group's script",
            f"login in html: {'login' in html_str}, "
            f"checkout in html: {'checkout' in html_str}")
    _assert("T0_login" in html_str and "T0_pay" in html_str,
            "every group's transactions are rendered")
    _assert(html_str.count("<details") >= 2,
            "at least 2 <details> blocks (one per group)",
            f"got {html_str.count('<details')}")


def t_aggregate_headless_results_per_group(tmp: Path) -> None:
    """The aggregator must produce both a scenario rollup (flat
    fields) AND a per-group breakdown so stage4 can render per-
    group sections without re-walking logs."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage3_execute
    # Fake vusers with timestamps so elapsed math returns non-zero.
    def _v(vuser_id, group_id, exit_code, started, ended, log):
        return {"vuser_id": vuser_id, "group_id": group_id,
                "pid": 1000 + vuser_id, "exit_code": exit_code,
                "started_at": started, "ended_at": ended,
                "log_path": log,
                "out_dir": os.path.dirname(log) if log else ""}
    ex = {
        "run_id": "run_x", "mode": "headless",
        "vusers_planned": 4, "vusers_spawned": 4, "vusers_done": 4,
        "vusers": [
            _v(1, "grp_a", 0,
               "2026-06-04T00:00:00+00:00",
               "2026-06-04T00:00:10+00:00", ""),
            _v(2, "grp_a", 0,
               "2026-06-04T00:00:00+00:00",
               "2026-06-04T00:00:12+00:00", ""),
            _v(1, "grp_b", 1,
               "2026-06-04T00:00:00+00:00",
               "2026-06-04T00:00:08+00:00", ""),
            _v(2, "grp_b", 0,
               "2026-06-04T00:00:00+00:00",
               "2026-06-04T00:00:09+00:00", ""),
        ],
        "groups": [
            {"group_id": "grp_a", "script_id": "s1",
             "script_name": "login",
             "vusers_planned": 2, "vusers_spawned": 2, "vusers_done": 2,
             "vusers": []},
            {"group_id": "grp_b", "script_id": "s2",
             "script_name": "checkout",
             "vusers_planned": 2, "vusers_spawned": 2, "vusers_done": 2,
             "vusers": []},
        ],
    }
    # Wire each group's vusers list to the matching subset of the flat
    # list — that's what _run_headless / _poll_headless do in real life.
    ex["groups"][0]["vusers"] = [v for v in ex["vusers"]
                                 if v["group_id"] == "grp_a"]
    ex["groups"][1]["vusers"] = [v for v in ex["vusers"]
                                 if v["group_id"] == "grp_b"]
    summary = stage3_execute._aggregate_headless_results(ex)
    _assert(summary["ok_vusers"] == 3 and summary["error_vusers"] == 1,
            "scenario rollup: 3 OK + 1 error across both groups",
            f"summary={summary}")
    _assert("groups" in summary and len(summary["groups"]) == 2,
            "per-group breakdown present with 2 entries")
    grp_a = next(g for g in summary["groups"] if g["group_id"] == "grp_a")
    grp_b = next(g for g in summary["groups"] if g["group_id"] == "grp_b")
    _assert(grp_a["ok_vusers"] == 2 and grp_a["error_vusers"] == 0,
            "grp_a: 2 OK / 0 error",
            f"grp_a={grp_a}")
    _assert(grp_b["ok_vusers"] == 1 and grp_b["error_vusers"] == 1,
            "grp_b: 1 OK / 1 error",
            f"grp_b={grp_b}")
    _assert(grp_a["script_name"] == "login"
            and grp_b["script_name"] == "checkout",
            "per-group block carries script_name for the report")


# ── Checkpoint B (Phase 5) — stage2_validate multi-group ────────────────
#
# We test the per-group orchestration in :func:`stage2_validate.run` by
# monkey-patching :func:`stage2_validate._replay_one_group` to a stub
# that returns a preset result dict. That isolates the orchestration
# logic — which is what Phase 5 changed — from the actual mdrv.exe
# invocation, which is already tested by the legacy single-group
# tier-2 smoke and is hard to exercise without a real LR install.
# A separate test exercises the genuine helper for the "no inputs"
# skipped path because that doesn't need mdrv at all.

def t_validate_replay_one_group_skipped_when_no_inputs(tmp: Path) -> None:
    """Real :func:`_replay_one_group` (no mocks) must return
    ``skipped=True`` with a labelled message when the group has no
    .usr file on disk AND no Action.c to synthesise from. This is
    the only path that doesn't need mdrv.exe — every other branch
    in the helper is exercised by the mocked orchestration tests."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2

    empty = tmp / "no_such_dir"  # deliberately doesn't exist
    res = s2._replay_one_group(
        mdrv="C:/fake/mdrv.exe",
        group_label="LoginGrp",
        script_dir=str(empty),
        action_c=None,
        replay_timeout=5,
    )
    _assert(res["skipped"] is True,
            "missing inputs → skipped=True",
            f"got {res!r}")
    _assert(res["ok"] is False,
            "skipped path is not 'ok' (overall stage must fail)")
    _assert("LoginGrp" in res.get("message", ""),
            "skipped message carries the group label so multi-group "
            "users can tell which group is broken",
            f"msg={res.get('message')!r}")


def _patch_replay_one_group(s2_mod, fake_results: list[dict]):
    """Install a stub for ``_replay_one_group`` that hands out the
    preset ``fake_results`` in order. Returns the original so the
    caller can restore it. Each call pops one entry; a missing entry
    raises so a buggy test that exhausts the queue fails loudly."""
    original = s2_mod._replay_one_group
    queue = list(fake_results)

    def stub(*, mdrv, group_label, script_dir, action_c, replay_timeout):
        if not queue:
            raise AssertionError(
                f"_replay_one_group called more times than the test "
                f"primed (label={group_label!r})")
        return queue.pop(0)
    s2_mod._replay_one_group = stub
    return original


def _make_validate_state_with_groups(tmp: Path, n: int) -> dict:
    """Build a state.json that resolves to ``n`` groups, all with
    real on-disk script dirs (so any pre-orchestration sanity checks
    pass). Returns the state ready to feed into :func:`run`."""
    from tools.lr_runner import shared
    state = shared.default_state()
    state["lr_install"] = {
        "detected":   True,
        # Path doesn't need to exist when _replay_one_group is mocked,
        # but the mdrv-not-found guard checks os.path.isfile so we
        # write a 0-byte file at the path to satisfy it.
        "mdrv":       str(tmp / "mdrv.exe"),
        "version":    "25.3",
    }
    Path(state["lr_install"]["mdrv"]).write_bytes(b"")
    state["stages"]["scenario"]["status"] = "ok"
    state["scenario"]["groups"] = []
    for i in range(n):
        # Build the script dir under a stable subfolder name; the
        # actual library id is minted by library_add_script (random
        # hex), so we capture the returned id and use IT in the
        # scenario.groups entry — using a hardcoded id here would
        # silently desync from the library and resolve_scenario_groups
        # would return an empty list (the bug Phase B5 caught).
        sdir = tmp / "scripts" / f"grp{i}"
        sdir.mkdir(parents=True, exist_ok=True)
        Path(sdir, "Action.c").write_text("Action(){return 0;}\n")
        Path(sdir, "default.usr").write_text("[General]\nProtocol=Web\n")
        entry = shared.library_add_script(
            state, name=f"grp{i}", source="upload", zip_path=None,
            action_c=str(sdir / "Action.c"), script_dir=str(sdir),
            file_count=1, size_bytes=20)
        state["scenario"]["groups"].append(
            {"id": f"grp_{i}", "name": f"Group{i + 1}",
             "script_id": entry["id"], "vusers": 1})
    return state


def t_validate_run_aggregates_per_group_findings(tmp: Path) -> None:
    """When 3 groups all replay clean, ``state['validation']['groups']``
    must hold all 3 results in scenario order, and the stage must be
    marked ``ok`` with a message that mentions the count."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=3)

    fake = [
        {"ok": True, "skipped": False, "message": "g0 clean",
         "log_path": "/tmp/g0.log", "exit_code": 0,
         "elapsed_sec": 1.5, "timed_out": False,
         "error_count": 0, "warn_count": 1, "findings": [],
         "out_dir": "/tmp/g0", "iter_pin": {}},
        {"ok": True, "skipped": False, "message": "g1 clean",
         "log_path": "/tmp/g1.log", "exit_code": 0,
         "elapsed_sec": 2.0, "timed_out": False,
         "error_count": 0, "warn_count": 0, "findings": [],
         "out_dir": "/tmp/g1", "iter_pin": {}},
        {"ok": True, "skipped": False, "message": "g2 clean",
         "log_path": "/tmp/g2.log", "exit_code": 0,
         "elapsed_sec": 0.5, "timed_out": False,
         "error_count": 0, "warn_count": 2, "findings": [],
         "out_dir": "/tmp/g2", "iter_pin": {}},
    ]
    orig = _patch_replay_one_group(s2, fake)
    try:
        ret = s2.run(state)
    finally:
        s2._replay_one_group = orig

    _assert(ret["ok"] is True, "all 3 groups clean → run.ok",
            f"ret={ret}")
    val = state["validation"]
    _assert(isinstance(val.get("groups"), list)
            and len(val["groups"]) == 3,
            "state['validation']['groups'] holds all 3 entries",
            f"got {val.get('groups')!r}")
    _assert(val["groups"][0]["group_name"] == "Group1"
            and val["groups"][1]["group_name"] == "Group2"
            and val["groups"][2]["group_name"] == "Group3",
            "per-group entries carry group_name in scenario order")
    _assert(val["error_count"] == 0,
            "aggregate error_count == sum of per-group errors")
    _assert(val["warn_count"] == 3,
            "aggregate warn_count == sum of per-group warnings",
            f"got {val['warn_count']}")
    _assert(abs(val["elapsed_sec"] - 4.0) < 0.01,
            "elapsed_sec is the SUM across groups (validate is sequential)",
            f"got {val['elapsed_sec']}")
    _assert(state["stages"]["validate"]["status"] == "ok",
            "stage marked ok when every group is clean")
    _assert("3 groups replayed clean" in state["stages"]["validate"]["message"]
            or "All 3 groups" in state["stages"]["validate"]["message"],
            "stage banner mentions the group count for multi-group runs",
            f"msg={state['stages']['validate']['message']!r}")


def t_validate_run_legacy_single_group_mirrors_flat(tmp: Path) -> None:
    """Single-group runs must keep the legacy ``state['validation']``
    flat fields byte-compatible — the new ``groups`` array has length
    1 and all top-level keys mirror it."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=1)

    fake = [{"ok": True, "skipped": False, "message": "solo clean",
             "log_path": "/tmp/solo.log", "exit_code": 0,
             "elapsed_sec": 3.7, "timed_out": False,
             "error_count": 0, "warn_count": 4,
             "findings": [{"severity": "warning", "code": "",
                           "line": 0, "text": "x", "count": 4,
                           "first_seen": "x"}],
             "out_dir": "/tmp/solo", "iter_pin": {"ok": True}}]
    orig = _patch_replay_one_group(s2, fake)
    try:
        ret = s2.run(state)
    finally:
        s2._replay_one_group = orig

    val = state["validation"]
    _assert(len(val["groups"]) == 1,
            "single-group run still produces a 1-element groups[]")
    _assert(val["log_path"] == "/tmp/solo.log",
            "flat log_path mirrors groups[0]")
    _assert(val["exit_code"] == 0,
            "flat exit_code mirrors groups[0]")
    _assert(len(val["findings"]) == 1
            and val["findings"][0]["count"] == 4,
            "flat findings mirror groups[0] (legacy consumers see "
            "the same shape they always did)")
    _assert(ret["ok"] is True,
            "single-group clean run returns ok=True")
    _assert(state["stages"]["validate"]["status"] == "ok",
            "single-group run still marks stage ok")


def t_validate_run_fails_when_any_group_fails(tmp: Path) -> None:
    """Stage 2 status is ``error`` if even ONE group's replay surfaced
    errors. The banner names the failing group(s) so a perf engineer
    knows which script to fix without trawling the JSON."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=3)

    fake = [
        {"ok": True,  "skipped": False, "message": "g0 clean",
         "log_path": "/tmp/g0.log", "exit_code": 0,
         "elapsed_sec": 1.0, "timed_out": False,
         "error_count": 0, "warn_count": 0, "findings": [],
         "out_dir": "/tmp/g0", "iter_pin": {}},
        {"ok": False, "skipped": False,
         "message": "Group Group2: replay surfaced 5 error(s) (-27728). "
                    "Exit code 1. Log: /tmp/g1.log",
         "log_path": "/tmp/g1.log", "exit_code": 1,
         "elapsed_sec": 12.3, "timed_out": False,
         "error_count": 5, "warn_count": 1,
         "findings": [{"severity": "error", "code": "27728",
                       "line": 5, "text": "timeout", "count": 5,
                       "first_seen": "x"}],
         "out_dir": "/tmp/g1", "iter_pin": {}},
        {"ok": True,  "skipped": False, "message": "g2 clean",
         "log_path": "/tmp/g2.log", "exit_code": 0,
         "elapsed_sec": 1.0, "timed_out": False,
         "error_count": 0, "warn_count": 0, "findings": [],
         "out_dir": "/tmp/g2", "iter_pin": {}},
    ]
    orig = _patch_replay_one_group(s2, fake)
    try:
        ret = s2.run(state)
    finally:
        s2._replay_one_group = orig

    _assert(ret["ok"] is False,
            "1 of 3 groups failing → run.ok is False",
            f"ret={ret}")
    _assert(state["stages"]["validate"]["status"] == "error",
            "stage marked error when any group fails")
    msg = state["stages"]["validate"]["message"]
    _assert("1 of 3 groups failed" in msg,
            "stage banner says how many groups failed",
            f"msg={msg!r}")
    _assert("Group2" in msg or "27728" in msg,
            "banner surfaces something identifiable about the FIRST "
            "failure so triage starts there",
            f"msg={msg!r}")
    _assert(state["validation"]["error_count"] == 5,
            "aggregate error_count carries the failing group's count",
            f"got {state['validation']['error_count']}")


def t_validate_run_skipped_when_lr_not_detected(tmp: Path) -> None:
    """If LoadRunner isn't installed (the agent runs on a Linux CI
    box for example) the stage must be marked ``skipped`` with a
    message telling the user to move to a Windows host. We must NOT
    crash trying to invoke mdrv.exe."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=2)
    state["lr_install"]["detected"] = False

    ret = s2.run(state)
    _assert(ret["ok"] is False,
            "no LR install → run.ok is False")
    _assert(ret.get("skipped") is True,
            "no LR install → run reports skipped=True",
            f"ret={ret}")
    _assert(state["stages"]["validate"]["status"] == "skipped",
            "stage status is 'skipped' (not 'error')")
    _assert("LoadRunner not detected" in state["stages"]["validate"]["message"],
            "skipped banner explains the host-OS problem")


def t_validate_run_skipped_when_no_inputs_anywhere(tmp: Path) -> None:
    """If every group's _replay_one_group returns skipped=True the
    overall stage must be ``skipped`` (not error) — the user just
    needs to re-run Prepare with a complete bundle."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=2)

    fake = [
        {"ok": False, "skipped": True, "message": "g0 missing",
         "log_path": "", "exit_code": None, "elapsed_sec": 0.0,
         "timed_out": False, "error_count": 0, "warn_count": 0,
         "findings": [], "out_dir": "", "iter_pin": {}},
        {"ok": False, "skipped": True, "message": "g1 missing",
         "log_path": "", "exit_code": None, "elapsed_sec": 0.0,
         "timed_out": False, "error_count": 0, "warn_count": 0,
         "findings": [], "out_dir": "", "iter_pin": {}},
    ]
    orig = _patch_replay_one_group(s2, fake)
    try:
        ret = s2.run(state)
    finally:
        s2._replay_one_group = orig

    _assert(ret["ok"] is False,
            "all-skipped → run.ok is False")
    _assert(ret.get("skipped") is True,
            "all-skipped → run reports skipped=True (NOT error)",
            f"ret={ret}")
    _assert(state["stages"]["validate"]["status"] == "skipped",
            "stage status is 'skipped' when every group was skipped")


def t_validate_run_blocks_when_scenario_not_built(tmp: Path) -> None:
    """Stage 2 depends on Stage 1 — if scenario.status != 'ok' the
    stage must error out with a message pointing at Stage 1, BEFORE
    we waste time spinning up mdrv on an incomplete bundle."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=1)
    state["stages"]["scenario"]["status"] = "pending"

    # _replay_one_group must NOT be called; install a fail-fast stub.
    sentinel: list[bool] = []
    orig = s2._replay_one_group
    s2._replay_one_group = lambda **_: sentinel.append(True) or {}
    try:
        ret = s2.run(state)
    finally:
        s2._replay_one_group = orig

    _assert(not sentinel,
            "Stage 1 not ok → Stage 2 short-circuits BEFORE replay",
            f"sentinel={sentinel!r}")
    _assert(ret["ok"] is False,
            "Stage 2 returns ok=False when Stage 1 isn't done")
    _assert("Stage 1" in state["stages"]["validate"]["message"]
            or "scenario" in state["stages"]["validate"]["message"].lower(),
            "banner points the user back at Stage 1",
            f"msg={state['stages']['validate']['message']!r}")


def t_validate_run_passes_timeout_override_to_replay(tmp: Path) -> None:
    """The retry path in agent's validate node passes a longer
    ``timeout_sec_override``; that value must reach the per-group
    replay helper unchanged so groups actually get the extended
    budget instead of a UI-level lie."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=2)

    captured: list[int] = []
    orig = s2._replay_one_group

    def capture_stub(*, mdrv, group_label, script_dir, action_c, replay_timeout):
        captured.append(replay_timeout)
        return {"ok": True, "skipped": False, "message": "ok",
                "log_path": "", "exit_code": 0, "elapsed_sec": 0.0,
                "timed_out": False, "error_count": 0, "warn_count": 0,
                "findings": [], "out_dir": "", "iter_pin": {}}
    s2._replay_one_group = capture_stub
    try:
        s2.run(state, timeout_sec_override=900)
    finally:
        s2._replay_one_group = orig

    _assert(captured == [900, 900],
            "every group got the override timeout (900s, not 600s)",
            f"got {captured!r}")


def t_validate_run_default_timeout_when_override_is_garbage(tmp: Path) -> None:
    """Garbage ``timeout_sec_override`` (negative, None, non-int)
    must fall back to the default — never propagate a 0 or negative
    timeout that would either return immediately or wait forever."""
    _redirect_workspace_to(tmp)
    from tools.lr_runner.steps import stage2_validate as s2
    state = _make_validate_state_with_groups(tmp, n=1)

    captured: list[int] = []

    def capture_stub(*, mdrv, group_label, script_dir, action_c, replay_timeout):
        captured.append(replay_timeout)
        return {"ok": True, "skipped": False, "message": "ok",
                "log_path": "", "exit_code": 0, "elapsed_sec": 0.0,
                "timed_out": False, "error_count": 0, "warn_count": 0,
                "findings": [], "out_dir": "", "iter_pin": {}}
    orig = s2._replay_one_group
    s2._replay_one_group = capture_stub
    try:
        s2.run(state, timeout_sec_override=-5)
        s2.run(state, timeout_sec_override="not-a-number")  # type: ignore[arg-type]
        s2.run(state, timeout_sec_override=None)
    finally:
        s2._replay_one_group = orig

    _assert(all(t == s2.REPLAY_TIMEOUT_SEC for t in captured),
            "every garbage override fell back to REPLAY_TIMEOUT_SEC",
            f"got {captured!r}")


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("resolve_groups: explicit groups",                 t_resolve_groups_explicit),
    ("resolve_groups: single library fallback",         t_resolve_groups_single_library_fallback),
    ("resolve_groups: legacy state.script fallback",    t_resolve_groups_legacy_only),
    ("resolve_groups: no script available",             t_resolve_groups_no_script),
    ("library: add/remove round-trip + group prune",    t_library_add_remove_roundtrip),
    ("stage0 mode=replace wipes + mirrors",             t_stage0_replace_wipes_and_mirrors),
    ("stage0 mode=add preserves legacy slot",           t_stage0_add_preserves_legacy),
    ("stage0 mode=add (empty lib) mirrors first entry", t_stage0_add_when_empty_mirrors),
    ("stage0 add+make_primary remirrors legacy (agent)", t_stage0_add_make_primary_remirrors_to_legacy),
    ("stage0 make_primary defaults False (preserves)",  t_stage0_add_make_primary_default_false_preserves_old_behavior),
    ("render_lrs: single group Controller-loadable format", t_render_lrs_single_group_controller_format),
    ("render_lrs: multi-group + per-group RTS",         t_render_lrs_multi_group),
    ("build_bundle: single group flat layout",          t_build_bundle_single_group_flat),
    ("build_bundle: multi-group subfolder layout",      t_build_bundle_multi_group_subfolders),
    ("validate_groups: happy path",                     t_validate_groups_happy_path),
    ("validate_groups: unknown script_id",              t_validate_groups_rejects_unknown_script),
    ("validate_groups: bad vusers",                     t_validate_groups_rejects_bad_vusers),
    ("validate_groups: duplicate group id",             t_validate_groups_rejects_duplicate_id),
    ("validate_groups: empty list is ok",               t_validate_groups_empty_list_is_ok),
    # Checkpoint B — guard helper is now a no-op.
    ("guard helper: noop on multi-group post-CkptB",    t_headless_guard_is_now_a_noop_for_multi_group),
    ("guard helper: noop on single-group/legacy",       t_headless_guard_is_a_noop_for_single_group),
    # Checkpoint B — per-group execution resolution.
    ("resolve_execution_groups: legacy synth",          t_resolve_execution_groups_legacy_synth),
    ("resolve_execution_groups: duration mode",         t_resolve_execution_groups_duration_inflates_iterations),
    ("resolve_execution_groups: multi-group",           t_resolve_execution_groups_multi),
    ("resolve_execution_groups: missing usr errors",    t_resolve_execution_groups_missing_usr_errors),
    # Checkpoint B — execution state assembly.
    ("build_execution_state: legacy 1-group flat compat", t_build_execution_state_legacy_compat),
    ("build_execution_state: multi-group sums + tagging", t_build_execution_state_multi_group_sums),
    # Checkpoint B — legacy state migration.
    ("legacy execution dict migrates to groups[]",      t_legacy_execution_migration),
    # Checkpoint B — per-group aggregation.
    ("aggregate_headless_results: per-group breakdown", t_aggregate_headless_results_per_group),
    # Checkpoint B (Phase 2) — per-group live tx.
    ("_add_rt_sample writes per-group buckets",         t_add_rt_sample_writes_per_group_buckets),
    ("_add_rt_sample no group_id => no by_group spill", t_add_rt_sample_no_group_id_skips_group_view),
    ("_update_live_tx splits events per group",         t_update_live_tx_buckets_events_per_group),
    ("_update_live_tx backfills pre-CkptB state",       t_update_live_tx_backfills_pre_ckpt_b_state),
    # Checkpoint B (Phase 3) — stage4 per-group reporting.
    ("stage4 per-group: tx tables split by group",      t_aggregate_per_group_stats_splits_transactions),
    ("stage4 per-group: empty for legacy execution",    t_aggregate_per_group_stats_empty_for_legacy),
    ("stage4 per-group: independent SLA per group",     t_aggregate_per_group_stats_independent_sla),
    ("stage4 HTML: no breakdown for single group",      t_render_headless_html_omits_per_group_for_single),
    ("stage4 HTML: breakdown rendered for multi-group", t_render_headless_html_emits_per_group_for_multi),
    # Checkpoint B (Phase 5) — stage2_validate multi-group orchestration.
    ("stage2 _replay_one_group skipped on no inputs",   t_validate_replay_one_group_skipped_when_no_inputs),
    ("stage2 run aggregates per-group findings",        t_validate_run_aggregates_per_group_findings),
    ("stage2 run mirrors flat fields for single group", t_validate_run_legacy_single_group_mirrors_flat),
    ("stage2 run errors when any group fails",          t_validate_run_fails_when_any_group_fails),
    ("stage2 run skipped when LR not detected",         t_validate_run_skipped_when_lr_not_detected),
    ("stage2 run skipped when every group is skipped",  t_validate_run_skipped_when_no_inputs_anywhere),
    ("stage2 run blocks if scenario stage isn't ok",    t_validate_run_blocks_when_scenario_not_built),
    ("stage2 run forwards timeout_sec_override",        t_validate_run_passes_timeout_override_to_replay),
    ("stage2 run defaults garbage overrides",           t_validate_run_default_timeout_when_override_is_garbage),
]


def main() -> int:
    print(f"== LR Runner multi-script foundation smoke ==")
    print(f"   ({len(TESTS)} tests)\n")
    for label, fn in TESTS:
        with tempfile.TemporaryDirectory(prefix="lrr_smoke_") as td:
            try:
                fn(Path(td))
            except Exception as exc:  # noqa: BLE001
                _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
