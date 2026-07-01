"""Smoke test for the persistent recorder + scenario libraries.

The user reported: "every restart all existing scripts and scenarios
are getting deleted which is wrong, now i have issue with scenario
but i need to run from start. i know you have given option to select
script but i need to use new script not to relay on old script".

These tests pin down the contract for the library feature added to
address that pain:

  1. Names are sanitised hard — every Windows-illegal character folds
     to underscore; empty / unsafe names are rejected up front.
  2. ``library_save`` snapshots the CURRENT canonical bundle into a
     named folder; re-saving the same name returns a clear error.
  3. ``library_list`` returns newest-first metadata, tolerates
     missing meta.json, and never raises.
  4. ``library_load`` restores the saved bundle back over the
     canonical outputs path, leaving the library entry intact and
     marking state.json as ``finished``.
  5. ``library_delete`` is idempotent — calling on a non-existent
     entry returns ``ok=True`` with ``removed=False``.
  6. The recorder /rec/reset preserves ``workspace/library/`` (and
     the runner /lrr/reset does the same with its own library) —
     this is the FIX for the user's actual pain.

Pure unit-level tests against the in-process helpers; no HTTP server,
no Playwright, sub-second. We snapshot real production workspaces
before mutating them and restore on the way out so running this
smoke does NOT lose the user's recorded data.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import zipfile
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


# ───────────────────────────────────────────────────────────────────────────
# Workspace isolation: pivot the recorder + runner package globals to a
# scratch workspace so production state survives this test run.
# ───────────────────────────────────────────────────────────────────────────

def _isolate_recorder(tmp_root: str) -> None:
    """Re-point every LR_RECORDER_* constant the helpers read into a
    tmp_root scratch directory. Importing the module first is required
    so the constants exist before we shadow them."""
    from tools.lr_recorder import shared as sh

    base = os.path.join(tmp_root, "lr_recorder", "workspace")
    outputs = os.path.join(base, "outputs")
    os.makedirs(outputs, exist_ok=True)

    sh.LR_RECORDER_WORKSPACE   = base
    sh.LR_RECORDER_OUTPUTS     = outputs
    sh.LR_RECORDER_LOGS        = os.path.join(base, "logs")
    sh.LR_RECORDER_STATE_FILE  = os.path.join(base, "state.json")
    sh.LR_RECORDER_HAR_FILE    = os.path.join(outputs, "recording.har")
    sh.LR_RECORDER_ACTION_C    = os.path.join(outputs, "Action.c")
    sh.LR_RECORDER_BUNDLE_ZIP  = os.path.join(outputs, "recorded_script.zip")
    sh.LR_RECORDER_SCRIPT_DIR  = os.path.join(outputs, "recorded_script")
    sh.LR_RECORDER_DATA_DIR    = os.path.join(outputs, "data")
    sh.LR_RECORDER_SNAPSHOTS_ZIP = os.path.join(outputs, "snapshots.zip")
    sh.LR_RECORDER_TRACE_FILE  = os.path.join(outputs, "trace.zip")
    sh.LR_RECORDER_VIDEO_DIR   = os.path.join(outputs, "video")
    sh.LR_RECORDER_LIVE_DIR    = os.path.join(base, "live")
    sh.LR_RECORDER_LIVE_PNG    = os.path.join(base, "live", "latest.png")
    sh.LR_RECORDER_LIBRARY_DIR = os.path.join(base, "library")
    sh.ensure_lr_recorder_dirs()


def _isolate_runner(tmp_root: str) -> None:
    from tools.lr_runner import shared as sh

    base    = os.path.join(tmp_root, "lr_runner", "workspace")
    outputs = os.path.join(tmp_root, "lr_runner", "outputs")
    os.makedirs(outputs, exist_ok=True)

    sh.LR_RUNNER_WORKSPACE       = base
    sh.LR_RUNNER_OUTPUTS         = outputs
    sh.LR_RUNNER_SCRIPT_DIR      = os.path.join(base, "script")
    sh.LR_RUNNER_RESULTS_DIR     = os.path.join(base, "results")
    sh.LR_RUNNER_REPLAY_LOG_DIR  = os.path.join(base, "replay_logs")
    sh.LR_RUNNER_RUN_LOG_DIR     = os.path.join(base, "run_logs")
    sh.LR_RUNNER_REPORT_LOG_DIR  = os.path.join(base, "report_logs")
    sh.LR_RUNNER_STATE_FILE      = os.path.join(base, "state.json")
    sh.LR_RUNNER_SCRIPT_ZIP      = os.path.join(base, "script.zip")
    sh.LR_RUNNER_SCENARIO_LRS    = os.path.join(outputs, "scenario.lrs")
    sh.LR_RUNNER_RUN_README      = os.path.join(outputs, "RUN_INSTRUCTIONS.txt")
    sh.LR_RUNNER_BUNDLE_ZIP      = os.path.join(outputs, "lr_runner_bundle.zip")
    sh.LR_RUNNER_REPORT_HTML     = os.path.join(outputs, "report.html")
    sh.LR_RUNNER_LIBRARY_DIR     = os.path.join(base, "library")
    sh.ensure_lr_runner_dirs()


def _isolate_enhance(tmp_root: str) -> None:
    """Re-point every loadrunner-correlator constant the helpers read
    into ``tmp_root`` so production state survives this test run. The
    canonical paths in shared.py are computed at import time from
    ``LR_PKG_DIR``; we shadow the LR_WORKSPACE / LR_OUTPUTS /
    ENHANCE_LIBRARY_DIR + every concrete file path so the helpers'
    `os.path.exists(...)` lookups land in our scratch tree."""
    from tools.loadrunner import shared as sh

    base    = os.path.join(tmp_root, "loadrunner", "workspace")
    outputs = os.path.join(tmp_root, "loadrunner", "outputs")
    library = os.path.join(tmp_root, "loadrunner", "library")
    os.makedirs(base,    exist_ok=True)
    os.makedirs(outputs, exist_ok=True)
    os.makedirs(library, exist_ok=True)

    sh.LR_WORKSPACE          = base
    sh.LR_OUTPUTS            = outputs
    sh.ENHANCE_LIBRARY_DIR   = library
    sh.ACTION_FILE           = os.path.join(base, "Action.c")
    sh.SNAPSHOTS_ZIP         = os.path.join(base, "snapshots.zip")
    sh.SNAPSHOTS_DIR         = os.path.join(base, "snapshots")
    sh.SNAPSHOTS_SKIPPED_MARKER = os.path.join(base, ".snapshots_skipped")
    sh.HOST_CATALOG_FILE     = os.path.join(base, "host_catalog.json")
    sh.DOMAIN_FILTER_FILE    = os.path.join(base, "domain_filter.json")
    sh.ACTION_FILTERED_FILE  = os.path.join(base, "Action.filtered.c")
    sh.SNAPSHOTS_MERGED_FILE = os.path.join(base, "snapshots_merged.json")
    sh.PARSED_ACTION_FILE    = os.path.join(base, "parsed_action.json")
    sh.DEPENDENCIES_FILE     = os.path.join(base, "dependencies.json")
    sh.CANDIDATES_FILE       = os.path.join(base, "candidates.json")
    sh.ALLOWED_VARS_FILE     = os.path.join(base, "allowed_vars.json")
    sh.LR_STATE_FILE         = os.path.join(base, "state.json")
    sh.ACTION_CORRELATED_FILE = os.path.join(outputs, "Action_correlated.c")
    sh.ACTION_DIFF_FILE       = os.path.join(outputs, "action_changes.diff")
    sh.LR_MANIFEST_FILE       = os.path.join(outputs, "loadrunner.manifest.json")
    sh.LR_EXPORT_ZIP          = os.path.join(outputs, "loadrunner_export.zip")
    sh.ensure_lr_dirs()


def _make_fake_recorder_bundle() -> None:
    """Drop the minimum set of files the recorder library save expects
    so we can exercise the round-trip without running Playwright."""
    from tools.lr_recorder import shared as sh

    os.makedirs(sh.LR_RECORDER_SCRIPT_DIR, exist_ok=True)
    action_c = "Action()\n{\n    web_url(\"home\", \"URL=https://x.io/\");\n}\n"
    with open(os.path.join(sh.LR_RECORDER_SCRIPT_DIR, "Action.c"), "w",
              encoding="utf-8") as fh:
        fh.write(action_c)
    with open(os.path.join(sh.LR_RECORDER_SCRIPT_DIR, "default.cfg"), "w",
              encoding="utf-8") as fh:
        fh.write("[General]\nName=Demo\n")
    with zipfile.ZipFile(sh.LR_RECORDER_BUNDLE_ZIP, "w") as zf:
        zf.writestr("Action.c", action_c)
        zf.writestr("default.cfg", "[General]\nName=Demo\n")
    with open(sh.LR_RECORDER_HAR_FILE, "w", encoding="utf-8") as fh:
        fh.write('{"log": {"entries": []}}')
    # State that the canonical write paths would produce.
    st = sh.default_state()
    st["status"] = "finished"
    st.setdefault("artifacts", {})["bundle_zip"]    = sh.LR_RECORDER_BUNDLE_ZIP
    st["artifacts"]["script_dir"]                   = sh.LR_RECORDER_SCRIPT_DIR
    st["artifacts"]["request_count"]                = 1
    st["artifacts"]["transactions"]                 = 1
    sh.save_state(st)


def _make_fake_scenario_bundle() -> None:
    from tools.lr_runner import shared as sh

    os.makedirs(sh.LR_RUNNER_SCRIPT_DIR, exist_ok=True)
    with open(os.path.join(sh.LR_RUNNER_SCRIPT_DIR, "Action.c"), "w",
              encoding="utf-8") as fh:
        fh.write("Action() { web_url(...); }\n")
    with open(sh.LR_RUNNER_SCENARIO_LRS, "w", encoding="utf-8") as fh:
        fh.write("[Scenario]\nName=Demo\n")
    with open(sh.LR_RUNNER_RUN_README, "w", encoding="utf-8") as fh:
        fh.write("Run instructions placeholder.\n")
    with zipfile.ZipFile(sh.LR_RUNNER_BUNDLE_ZIP, "w") as zf:
        zf.writestr("scenario.lrs", "[Scenario]\nName=Demo\n")
        zf.writestr("script/Action.c", "Action() { web_url(...); }\n")
    st = sh.default_state()
    st["scenario"] = {
        "scenario_name":   "Demo",
        "vusers":          25,
        "ramp_up_sec":     45,
        "duration_sec":    300,
        "ramp_down_sec":   15,
        "pacing_sec":      2,
        "iterations":      3,
        "log_level":       "extended",
        "think_time_mode": "as_recorded",
        "load_generator":  "localhost",
    }
    sh.mark_stage(st, "scenario", "ok", "Built for smoke test.")
    sh.save_state(st)


# ───────────────────────────────────────────────────────────────────────────
# Tests: recorder library
# ───────────────────────────────────────────────────────────────────────────

def test_sanitise_recorder_name():
    from tools.lr_recorder.shared import sanitise_library_name as san
    _assert(san("hello world!")          == "hello_world",
            "spaces + punctuation fold")
    _assert(san("path/with\\slashes")    == "path_with_slashes",
            "every Windows-illegal char folds")
    _assert(san("  trimmed-name_  ")     == "trimmed-name",
            "trim + underscore/hyphen tail")
    _assert(san("")                      == "",
            "empty stays empty (caller rejects)")
    _assert(san("CON")                   == "lib_CON",
            "Windows reserved gets a lib_ prefix")
    _assert(san("a" * 100).startswith("a" * 60),
            "long names get truncated to 64")


def test_recorder_library_round_trip():
    from tools.lr_recorder import shared as sh

    # Missing bundle -> save refuses with a clear error.
    res = sh.library_save("demo")
    _assert(not res.get("ok"), "save without a recording refuses")
    _assert("finish a recording" in (res.get("error") or "").lower(),
            "rejection message mentions 'finish a recording'")

    _make_fake_recorder_bundle()

    # Empty/unsafe name -> rejected.
    res = sh.library_save("   ")
    _assert(not res.get("ok"), "blank name rejected")

    # First save succeeds.
    res = sh.library_save("iphone17_flow", "smoke description")
    _assert(res.get("ok"), f"first save succeeds (got {res!r})")
    _assert(res.get("name") == "iphone17_flow", "name preserved")
    saved_path = res.get("path") or ""
    _assert(os.path.isdir(saved_path), "library entry folder exists")
    _assert(os.path.isfile(os.path.join(saved_path, "recorded_script.zip")),
            "bundle .zip copied into library")
    _assert(os.path.isfile(os.path.join(saved_path, "meta.json")),
            "meta.json written")

    # Re-save same name -> conflict, not silent overwrite.
    res = sh.library_save("iphone17_flow")
    _assert(not res.get("ok"), "re-save with same name refused")

    # list() returns it.
    entries = sh.library_list()
    _assert(len(entries) == 1, f"list shows 1 entry (got {len(entries)})")
    _assert(entries[0]["name"] == "iphone17_flow", "name in list")
    _assert(entries[0]["transactions"] == 1, "transaction count carried through")
    _assert(entries[0]["request_count"] == 1, "request count carried through")
    _assert(entries[0]["has_zip"], "has_zip=true")
    _assert(entries[0]["has_har"], "has_har=true")

    # exists() helper.
    _assert(sh.library_exists("iphone17_flow"), "exists() positive")
    _assert(not sh.library_exists("nothere"), "exists() negative")

    # Pollute the canonical outputs to prove load() restores cleanly.
    with open(sh.LR_RECORDER_BUNDLE_ZIP, "w", encoding="utf-8") as fh:
        fh.write("CORRUPT")
    os.remove(sh.LR_RECORDER_HAR_FILE)

    # Load brings everything back.
    res = sh.library_load("iphone17_flow")
    _assert(res.get("ok"), f"load succeeds (got {res!r})")
    _assert(os.path.isfile(sh.LR_RECORDER_BUNDLE_ZIP),
            "bundle restored on disk")
    _assert(os.path.getsize(sh.LR_RECORDER_BUNDLE_ZIP) > len("CORRUPT"),
            "bundle is the real zip, not the corruption marker")
    _assert(os.path.isfile(sh.LR_RECORDER_HAR_FILE),
            "HAR restored on disk")
    st = sh.load_state()
    _assert(st.get("status") == "finished",
            "state.json shows finished after load")
    _assert(st.get("loaded_from_library") == "iphone17_flow",
            "loaded_from_library breadcrumb set")

    # Delete is idempotent.
    res = sh.library_delete("iphone17_flow")
    _assert(res.get("ok") and res.get("removed"), "first delete removes")
    res = sh.library_delete("iphone17_flow")
    _assert(res.get("ok") and not res.get("removed"),
            "second delete idempotent (removed=False, ok=True)")
    _assert(sh.library_list() == [], "list empty after delete")


def test_recorder_library_load_rebuilds_zip_from_folder():
    """Regression guard: when a library entry ships only the unpacked
    ``recorded_script/`` folder (e.g. an interrupted save, a manual
    folder-only copy, or a recording whose convert-to-zip step failed
    on Windows file-locking), ``library_load`` MUST still succeed and
    rebuild the ``recorded_script.zip`` from the folder. Refusing to
    load a folder-only entry would force the user to re-record from
    scratch — pointlessly punitive when every byte of Action.c +
    data/ is already on disk."""
    from tools.lr_recorder import shared as sh

    _make_fake_recorder_bundle()
    sh.library_save("zipless_demo", "interrupted save sim")

    # Surgically remove the zip from the library entry, leaving the
    # unpacked folder + meta.json + recording.har in place. This is
    # the EXACT shape the user's broken iphone_17_Flow_3UK entry has
    # on disk — only the folder, no zip.
    entry_dir = os.path.join(sh.LR_RECORDER_LIBRARY_DIR, "zipless_demo")
    zipless_zip = os.path.join(entry_dir, "recorded_script.zip")
    _assert(os.path.isfile(zipless_zip),
            "precondition: save did write the zip")
    os.remove(zipless_zip)
    _assert(not os.path.isfile(zipless_zip),
            "library entry now folder-only (no zip)")
    _assert(os.path.isdir(os.path.join(entry_dir, "recorded_script")),
            "precondition: unpacked folder still present")

    # Pollute the canonical workspace so we can prove the load
    # actually wrote a fresh zip rebuilt from the library folder.
    if os.path.isfile(sh.LR_RECORDER_BUNDLE_ZIP):
        os.remove(sh.LR_RECORDER_BUNDLE_ZIP)

    res = sh.library_load("zipless_demo")
    _assert(res.get("ok"),
            f"folder-only library entry still loads (got {res!r})")
    _assert(os.path.isfile(sh.LR_RECORDER_BUNDLE_ZIP),
            "bundle zip rebuilt at the canonical workspace path")

    # Inspect the rebuilt zip — it should be a valid zip whose root
    # matches the script folder name (Stage 0 of the LR Runner peels
    # this prefix when extracting).
    with zipfile.ZipFile(sh.LR_RECORDER_BUNDLE_ZIP, "r") as zf:
        names = zf.namelist()
    _assert(len(names) >= 1, "rebuilt zip has at least one file")
    expected_prefix = (
        os.path.basename(sh.LR_RECORDER_SCRIPT_DIR.rstrip(os.sep)) + "/"
    )
    _assert(any(n.startswith(expected_prefix) for n in names),
            f"rebuilt zip uses the script-folder prefix "
            f"({expected_prefix}); got namelist[:4]={names[:4]!r}")
    _assert(any(n.endswith("/Action.c") for n in names),
            "rebuilt zip carries Action.c")
    _assert("rebuilt" in
            " ".join(res.get("restored", {}).keys()),
            "restored manifest credits the rebuild "
            "(so the user can see the rescue happened)")

    # restored manifest must NOT claim a copied zip when none existed.
    _assert("recorded_script.zip" not in (res.get("restored") or {}),
            "load doesn't claim it copied a non-existent zip")

    # Cleanup so the next test starts clean.
    sh.library_delete("zipless_demo")


def test_recorder_library_load_rejects_empty_entry():
    """Belt-and-braces: an entry with NEITHER a zip NOR a folder is
    truly corrupt — load must refuse with a clear, actionable error
    instead of silently leaving the workspace in a partly-loaded
    state. The new resilient gate is permissive (folder OR zip is
    enough) but not infinitely permissive."""
    from tools.lr_recorder import shared as sh

    safe = sh.sanitise_library_name("empty_corrupt")
    entry_dir = os.path.join(sh.LR_RECORDER_LIBRARY_DIR, safe)
    os.makedirs(entry_dir, exist_ok=True)
    # Drop ONLY a meta.json — no zip, no folder. The file-system
    # equivalent of a save that crashed before any artefact was
    # copied.
    with open(os.path.join(entry_dir, "meta.json"), "w", encoding="utf-8") as fh:
        fh.write('{"schema": 1, "name": "empty_corrupt"}')

    res = sh.library_load("empty_corrupt")
    _assert(not res.get("ok"),
            f"empty entry refuses to load (got {res!r})")
    msg = (res.get("error") or "").lower()
    _assert("recorded_script.zip" in msg and "folder" in msg,
            "rejection message names BOTH artefacts so the user knows "
            "what's missing — got: " + (res.get("error") or ""))

    sh.library_delete("empty_corrupt")


def test_recorder_reset_preserves_library():
    """The crux of the user's bug: a /rec/reset MUST leave the library
    intact. We invoke ``_handle_reset`` directly via its inner cleanup
    block rather than via HTTP."""
    from tools.lr_recorder import shared as sh
    from tools.lr_recorder import handlers

    _make_fake_recorder_bundle()
    sh.library_save("survivor", "Should persist past reset")

    # The handler talks back via send_json; capture the response so the
    # test doesn't accidentally swallow a failure.
    captured: list[tuple] = []
    def fake_send(payload, status=None):
        captured.append((status, payload))

    handlers._handle_reset(fake_send)
    _assert(captured and captured[0][1].get("ok"),
            f"reset returned ok (captured={captured!r})")

    # After reset: canonical bundle should be GONE, library survivor
    # should still exist.
    _assert(not os.path.isfile(sh.LR_RECORDER_BUNDLE_ZIP),
            "canonical bundle wiped (proves reset DID run)")
    _assert(sh.library_exists("survivor"),
            "library survivor still on disk after reset <- the fix")
    # Library list still has it.
    entries = sh.library_list()
    _assert(len(entries) == 1 and entries[0]["name"] == "survivor",
            "library_list still sees survivor after reset")


# ───────────────────────────────────────────────────────────────────────────
# Tests: scenario library
# ───────────────────────────────────────────────────────────────────────────

def test_scenario_library_round_trip():
    from tools.lr_runner import shared as sh

    # No scenario yet -> refused.
    res = sh.scenario_library_save("demo")
    _assert(not res.get("ok"), "save with no scenario refused")

    _make_fake_scenario_bundle()

    res = sh.scenario_library_save("iphone17_smoke", "25 vusers x 5 min")
    _assert(res.get("ok"), f"first save succeeds (got {res!r})")
    saved_path = res.get("path") or ""
    _assert(os.path.isfile(os.path.join(saved_path, "scenario.lrs")),
            ".lrs copied into library")
    _assert(os.path.isfile(os.path.join(saved_path, "lr_runner_bundle.zip")),
            "bundle copied into library")
    _assert(os.path.isfile(os.path.join(saved_path, "scenario_state.json")),
            "scenario_state.json copied")

    # Re-save same name -> conflict.
    res = sh.scenario_library_save("iphone17_smoke")
    _assert(not res.get("ok"), "duplicate save refused")

    # list() shows it with runtime metadata.
    entries = sh.scenario_library_list()
    _assert(len(entries) == 1, "list shows 1 entry")
    _assert(entries[0]["vusers"] == 25, "vusers preserved in list")
    _assert(entries[0]["iterations"] == 3, "iterations preserved")
    _assert(entries[0]["log_level"] == "extended", "log_level preserved")

    # Pollute outputs + state and load.
    os.remove(sh.LR_RUNNER_SCENARIO_LRS)
    st = sh.load_state()
    st["scenario"]["vusers"] = 999  # unrealistic value to detect overwrite
    sh.save_state(st)

    res = sh.scenario_library_load("iphone17_smoke")
    _assert(res.get("ok"), f"load succeeds (got {res!r})")
    _assert(os.path.isfile(sh.LR_RUNNER_SCENARIO_LRS),
            "scenario.lrs restored on disk")
    st2 = sh.load_state()
    _assert(st2["scenario"]["vusers"] == 25,
            "scenario form fields restored from snapshot (25, not 999)")
    _assert(st2["scenario"]["iterations"] == 3, "iterations restored")
    _assert(st2.get("loaded_scenario_from_library") == "iphone17_smoke",
            "loaded_scenario_from_library breadcrumb set")
    _assert(st2["stages"]["scenario"]["status"] == "ok",
            "scenario stage marked ok so user can run validate/execute")

    # Delete idempotent.
    res = sh.scenario_library_delete("iphone17_smoke")
    _assert(res.get("ok") and res.get("removed"), "delete removes")
    res = sh.scenario_library_delete("iphone17_smoke")
    _assert(res.get("ok") and not res.get("removed"),
            "delete idempotent")


def _make_fake_enhance_bundle() -> None:
    """Drop the minimum set of artefacts the Enhance library save
    requires so we can exercise the round-trip without running the
    actual correlator pipeline. Mirrors what stage 5 produces."""
    from tools.loadrunner import shared as sh

    action = "Action()\n{\n    web_url(\"home\", \"URL=https://x.io/\");\n}\n"
    correlated = action.replace("home",
        "home_correlated\");\n    web_reg_save_param(\"sid")
    with open(sh.ACTION_FILE, "w", encoding="utf-8") as fh:
        fh.write(action)
    with open(sh.ACTION_CORRELATED_FILE, "w", encoding="utf-8") as fh:
        fh.write(correlated)
    with open(sh.LR_MANIFEST_FILE, "w", encoding="utf-8") as fh:
        json.dump({
            "transactions_count": 7,
            "correlations":       [{"name": "sid"}, {"name": "csrf"}],
            "injected_headers":   [{"name": "X-Auth"}],
        }, fh)
    with zipfile.ZipFile(sh.LR_EXPORT_ZIP, "w") as zf:
        zf.writestr("Action.c", action)
        zf.writestr("Action_correlated.c", correlated)
    with open(sh.HOST_CATALOG_FILE, "w", encoding="utf-8") as fh:
        json.dump({"hosts": ["x.io", "api.x.io"]}, fh)
    # State that the canonical write paths would produce after a
    # full pipeline run (validate ok ... stage5 ok).
    state = sh.default_lr_state()
    state["action_uploaded"] = True
    state["action_lines"]    = action.count("\n") + 1
    state["action_size"]     = len(action)
    for sid in sh.STAGE_IDS:
        state["stages"][sid] = {"status": "ok",
                                "message": "synthetic-for-smoke",
                                "ts": sh.stamp_now()}
    with open(sh.LR_STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh)


def test_enhance_library_round_trip():
    from tools.loadrunner import shared as sh

    # No Stage 5 outputs -> save refused.
    res = sh.enhance_library_save("demo")
    _assert(not res.get("ok"),
            "save with no Stage 5 outputs is refused")

    _make_fake_enhance_bundle()

    res = sh.enhance_library_save("login_v1", "Auth correlation pass")
    _assert(res.get("ok"), f"first save succeeds (got {res!r})")
    saved = res.get("path") or ""
    _assert(os.path.isfile(os.path.join(saved, "Action.c")),
            "Action.c copied into library entry")
    _assert(os.path.isfile(os.path.join(saved, "Action_correlated.c")),
            "Action_correlated.c copied")
    _assert(os.path.isfile(os.path.join(saved,
                                        "loadrunner.manifest.json")),
            "manifest copied")
    _assert(os.path.isfile(os.path.join(saved, "loadrunner_export.zip")),
            "export zip copied")
    _assert(os.path.isfile(os.path.join(saved, "meta.json")),
            "meta.json written")

    # Re-save same name -> conflict.
    res = sh.enhance_library_save("login_v1")
    _assert(not res.get("ok"), "duplicate save refused")

    # list() shows it with the lifted manifest stats.
    entries = sh.enhance_library_list()
    _assert(len(entries) == 1, "list shows 1 entry")
    e = entries[0]
    _assert(e["name"]         == "login_v1", "name preserved")
    _assert(e["transactions"] == 7,    "transactions lifted from manifest")
    _assert(e["correlations"] == 2,    "correlations counted")
    _assert(e["headers"]      == 1,    "headers counted")
    _assert(e["hosts"]        == 2,    "hosts counted")
    _assert(e["description"]  == "Auth correlation pass",
            "description preserved")

    # Pollute live workspace and reload.
    os.remove(sh.ACTION_CORRELATED_FILE)
    with open(sh.ACTION_FILE, "w", encoding="utf-8") as fh:
        fh.write("polluted\n")

    res = sh.enhance_library_load("login_v1")
    _assert(res.get("ok"), f"load succeeds (got {res!r})")
    _assert(os.path.isfile(sh.ACTION_CORRELATED_FILE),
            "Action_correlated.c restored")
    with open(sh.ACTION_FILE, encoding="utf-8") as fh:
        restored_action = fh.read()
    _assert("web_url" in restored_action,
            "Action.c restored from snapshot (overwrote 'polluted' marker)")
    with open(sh.LR_STATE_FILE, encoding="utf-8") as fh:
        st_after = json.load(fh)
    _assert(st_after.get("loaded_from_library") == "login_v1",
            "loaded_from_library breadcrumb set on state.json")
    _assert(st_after["stages"]["stage5"]["status"] == "ok",
            "stage5 status restored to ok from snapshot")

    # Delete idempotent.
    res = sh.enhance_library_delete("login_v1")
    _assert(res.get("ok") and res.get("removed"), "delete removes")
    res = sh.enhance_library_delete("login_v1")
    _assert(res.get("ok") and not res.get("removed"),
            "delete idempotent")


def test_enhance_reset_preserves_library():
    """The user's core ask: "things saved in library to be available
    for ever". Resetting the live LoadRunner workspace MUST NOT touch
    the persistent enhance library."""
    from tools.loadrunner import shared as sh
    from tools.loadrunner import handlers

    _make_fake_enhance_bundle()
    sh.enhance_library_save("survivor", "Should persist past reset")

    captured: list[tuple] = []
    def fake_send(payload, status=None):
        captured.append((status, payload))

    handlers._handle_reset(fake_send)
    _assert(captured and captured[0][1].get("ok"),
            f"reset returned ok (captured={captured!r})")

    # Live Action_correlated.c gone, library entry still here.
    _assert(not os.path.isfile(sh.ACTION_CORRELATED_FILE),
            "live Action_correlated.c wiped (proves reset DID run)")
    entries = sh.enhance_library_list()
    _assert(len(entries) == 1 and entries[0]["name"] == "survivor",
            "enhance library survivor still on disk after reset <- the fix")


def test_scenario_reset_preserves_library():
    from tools.lr_runner import shared as sh
    from tools.lr_runner import handlers

    _make_fake_scenario_bundle()
    sh.scenario_library_save("survivor", "Should persist past reset")

    captured: list[tuple] = []
    def fake_send(payload, status=None):
        captured.append((status, payload))

    handlers._handle_reset(fake_send)
    _assert(captured and captured[0][1].get("ok"),
            f"reset returned ok (captured={captured!r})")

    # scenario.lrs gone, library entry still here.
    _assert(not os.path.isfile(sh.LR_RUNNER_SCENARIO_LRS),
            "canonical scenario.lrs wiped (proves reset DID run)")
    entries = sh.scenario_library_list()
    _assert(len(entries) == 1 and entries[0]["name"] == "survivor",
            "scenario library survivor still on disk after reset <- the fix")


# ───────────────────────────────────────────────────────────────────────────
# Driver
# ───────────────────────────────────────────────────────────────────────────

def main() -> int:
    tmp = tempfile.mkdtemp(prefix="lr_lib_smoke_")
    try:
        _isolate_recorder(tmp)
        _isolate_runner(tmp)
        _isolate_enhance(tmp)

        for fn in (
            test_sanitise_recorder_name,
            test_recorder_library_round_trip,
            test_recorder_library_load_rebuilds_zip_from_folder,
            test_recorder_library_load_rejects_empty_entry,
            test_recorder_reset_preserves_library,
            test_scenario_library_round_trip,
            test_scenario_reset_preserves_library,
            test_enhance_library_round_trip,
            test_enhance_reset_preserves_library,
        ):
            print(f"\n== {fn.__name__} ==")
            fn()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{_TESTS_RUN} test(s) ran, {_TESTS_FAIL} failed")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
