"""Smoke test: ``import_zip_for_scenario_builder`` (added 2026-06)
auto-promotes an enhance-library export zip into the LR Runner's
script library so the scenario builder can pick it up immediately.

Why this exists
---------------
The user reported: "need library option for enhance step also.
we can use enhanced script and record scenario". The "Save to
library" button on the enhance page already snapshotted the run
to its own library, but the scenario builder reads from a SEPARATE
library (state.scripts) so the saved entries weren't selectable
when the user wanted to wire them into a run group. The auto-
promote helper bridges the two with a single import.
"""
import json
import os
import shutil
import sys
import tempfile
import zipfile

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)


def _build_export_zip(tmp_dir: str) -> str:
    """Build a minimal-but-valid VuGen export zip the helper will
    accept (Action.c at the script root, plus a default.cfg sibling
    so the on-disk shape resembles a real recorded script)."""
    src_root = os.path.join(tmp_dir, "TestScript")
    os.makedirs(src_root, exist_ok=True)
    with open(os.path.join(src_root, "Action.c"), "w", encoding="utf-8") as fh:
        fh.write('Action() {\n\treturn 0;\n}\n')
    with open(os.path.join(src_root, "default.cfg"), "w", encoding="utf-8") as fh:
        fh.write("[General]\nDefaultRunLogic=1\n")
    zip_path = os.path.join(tmp_dir, "loadrunner_export.zip")
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(os.path.join(src_root, "Action.c"),
                 "TestScript/Action.c")
        zf.write(os.path.join(src_root, "default.cfg"),
                 "TestScript/default.cfg")
    return zip_path


def _redirect_lr_runner_to_sandbox(sandbox_dir: str) -> dict:
    """Point every LR Runner workspace path at ``sandbox_dir`` so the
    test never touches the live workspace. Must be called BEFORE
    importing ``stage0_prepare`` (so the stage module captures the
    sandboxed paths). Returns the redirected paths for assertions."""
    if "tools.lr_runner.shared" in sys.modules:
        del sys.modules["tools.lr_runner.shared"]
    if "tools.lr_runner.steps.stage0_prepare" in sys.modules:
        del sys.modules["tools.lr_runner.steps.stage0_prepare"]

    import tools.lr_runner.shared as rs
    ws = os.path.join(sandbox_dir, "ws")
    rs.LR_RUNNER_WORKSPACE        = ws
    rs.LR_RUNNER_SCRIPTS_ROOT     = os.path.join(ws, "scripts")
    rs.LR_RUNNER_SCRIPT_DIR       = os.path.join(ws, "script")
    rs.LR_RUNNER_STATE_FILE       = os.path.join(ws, "state.json")
    rs.LR_RUNNER_SCRIPTS_MANIFEST = os.path.join(ws, "scripts.json")
    os.makedirs(rs.LR_RUNNER_SCRIPTS_ROOT, exist_ok=True)
    os.makedirs(rs.LR_RUNNER_SCRIPT_DIR, exist_ok=True)

    import tools.lr_runner.steps.stage0_prepare as s0
    s0.LR_RUNNER_SCRIPTS_ROOT  = rs.LR_RUNNER_SCRIPTS_ROOT
    s0.LR_RUNNER_SCRIPT_DIR    = rs.LR_RUNNER_SCRIPT_DIR
    return {"shared": rs, "stage0": s0}


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def t_promote_creates_runner_library_entry() -> None:
    """End-to-end: a valid export zip → a fresh state.scripts entry
    tagged as ``source=enhance_library``."""
    print("[1] Promote export zip -> state.scripts entry "
          "(source=enhance_library)")
    sandbox = tempfile.mkdtemp(prefix="lr_promote_")
    try:
        zip_path = _build_export_zip(sandbox)
        mods = _redirect_lr_runner_to_sandbox(sandbox)
        s0 = mods["stage0"]
        rs = mods["shared"]

        result = s0.import_zip_for_scenario_builder(
            zip_path, name="my_enhanced_script", source="enhance_library")
        _assert(result.get("ok") is True,
                "helper returns ok=True for a valid zip")
        _assert(result.get("script_id", "").startswith("scr_"),
                "helper returns a fresh scr_* id")

        state = rs.load_state()
        scripts = state.get("scripts") or []
        promoted = [s for s in scripts if s.get("source") == "enhance_library"]
        _assert(len(promoted) == 1,
                "exactly one enhance-promoted entry written to state.scripts")
        entry = promoted[0]
        _assert(entry.get("name") == "my_enhanced_script",
                "entry preserves the friendly name passed by the caller")
        _assert(os.path.isdir(entry.get("script_dir") or ""),
                "entry's script_dir exists on disk")
        _assert(os.path.isfile(os.path.join(entry["script_dir"], "Action.c")),
                "Action.c was extracted to the script_dir root")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def t_promote_rejects_missing_zip() -> None:
    """A zip path that doesn't exist returns ok=False without
    polluting state.scripts."""
    print("[2] Missing zip path -> ok=False, no state mutation")
    sandbox = tempfile.mkdtemp(prefix="lr_promote_")
    try:
        mods = _redirect_lr_runner_to_sandbox(sandbox)
        s0 = mods["stage0"]
        rs = mods["shared"]
        before = len(rs.load_state().get("scripts") or [])
        result = s0.import_zip_for_scenario_builder(
            os.path.join(sandbox, "nope.zip"),
            name="absent",
            source="enhance_library")
        _assert(result.get("ok") is False,
                "helper returns ok=False for a missing zip")
        _assert("not found" in (result.get("error") or "").lower(),
                "error text mentions the file is missing")
        after = len(rs.load_state().get("scripts") or [])
        _assert(before == after,
                "state.scripts is untouched on failure")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def t_promote_rejects_zip_without_action_c() -> None:
    """A zip that's structurally valid but missing Action.c is
    rejected with a clear error and the half-extracted slot is
    cleaned up."""
    print("[3] Zip without Action.c -> ok=False, slot cleaned up")
    sandbox = tempfile.mkdtemp(prefix="lr_promote_")
    try:
        zip_path = os.path.join(sandbox, "no_action.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("readme.txt", "no Action.c in here")

        mods = _redirect_lr_runner_to_sandbox(sandbox)
        s0 = mods["stage0"]
        rs = mods["shared"]
        before_count = len(os.listdir(rs.LR_RUNNER_SCRIPTS_ROOT))

        result = s0.import_zip_for_scenario_builder(
            zip_path, name="bad", source="enhance_library")
        _assert(result.get("ok") is False,
                "helper returns ok=False for a zip without Action.c")
        _assert("action.c" in (result.get("error") or "").lower(),
                "error text names the missing Action.c")
        after_count = len(os.listdir(rs.LR_RUNNER_SCRIPTS_ROOT))
        _assert(before_count == after_count,
                "no orphan slot left behind in scripts root after failure")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def main() -> int:
    tests = (
        t_promote_creates_runner_library_entry,
        t_promote_rejects_missing_zip,
        t_promote_rejects_zip_without_action_c,
    )
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"[FAIL] {exc}")
            failures += 1
        except Exception as exc:
            print(f"[ERROR] {type(exc).__name__}: {exc}")
            failures += 1
    print()
    print(f"== {len(tests) - failures}/{len(tests)} passed, {failures} failed ==")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
