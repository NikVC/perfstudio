"""Node: import_script — bring a VuGen script into the LR Runner workspace.

Four source modes:

  * ``last_correlated`` — pulls from ``tools/loadrunner/outputs/
    loadrunner_export.zip`` (the correlation tool's export). Useful
    when the user just finished /tools/loadrunner and wants the
    agent to pick up from there.
  * ``recorded`` — pulls from ``tools/lr_recorder/outputs/
    recorded_script.zip`` (the auto recorder's bundle). This is the
    "no manual click" path between Step 1 (Record) and Step 2
    (Enhance/Run) — the agent finds the freshest recording on disk
    and feeds it straight through stage0_prepare(source='upload').
  * ``uploaded`` — the user already POSTed a zip to
    ``/agent/upload_script`` before clicking Run. The actual extract
    happened at upload time, so this mode runs in *verify-only*
    mode: confirm the script is in the workspace and re-detect the
    LR install. Letting the user catch upload errors on the page
    instead of mid-run is the whole reason we do it that way.
  * ``upload`` — kept for backwards-compat but treated as an alias
    of ``uploaded``. Real raw-body uploads only happen via
    ``/agent/upload_script``; passing ``upload`` here means "use
    whatever's already in the workspace from a previous upload."

This node also caches LR install detection into the LR Runner state
so downstream validate/execute/report nodes don't have to re-detect."""

from __future__ import annotations

import os

from tools.lr_runner import shared as lrr_shared
from tools.lr_runner.steps import stage0_prepare

from ..shared import append_trace, mark_node


def _scrub_imported_action_c(state: dict) -> int:
    """Walk the freshly-imported script folder and idempotently strip any
    LoadRunner-syntax mistakes that earlier recorder / correlator
    versions baked into Action.c. Without this, every legacy
    ``recorded_script.zip`` on disk would crash mdrv.exe at replay time
    even though the current emitter no longer produces these calls.

    Currently scrubs:
      * ``web_cleanup_auto_cookies();``  (Unresolved symbol)
      * ``SEARCH_FILTERS,`` inside ``web_reg_save_param_json(...)``
        (MERR-26396 — argument unrecognized or misplaced)
      * ``JsonPath=…`` → ``QueryString=…`` inside
        ``web_reg_save_param_json(...)``
        (also MERR-26396 — wrong attribute name)
      * ``Scope=…`` after ``NotFound=…`` inside
        ``web_reg_save_param_json(...)``
        (also MERR-26396 — wrong argument order)

    Returns the number of Action.c files that were modified (0 means the
    bundle was already clean). Failure here is intentionally swallowed —
    if we can't import the scrubbers or the script dir disappeared, we
    just skip and let the downstream stages report the real error.
    """
    try:
        from tools.loadrunner.steps.stage5_apply import (
            scrub_bad_auto_cookie_call,
            scrub_bad_search_filters_in_json,
            scrub_bad_jsonpath_attr_in_json,
            scrub_bad_scope_order_in_json,
        )
    except Exception:
        return 0

    script_dir = lrr_shared.LR_RUNNER_SCRIPT_DIR
    if not os.path.isdir(script_dir):
        return 0

    modified = 0
    for root, _dirs, files in os.walk(script_dir):
        for name in files:
            if name.lower() != "action.c":
                continue
            path = os.path.join(root, name)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            new_text = text
            total_removed = 0
            for scrubber in (scrub_bad_auto_cookie_call,
                             scrub_bad_search_filters_in_json,
                             scrub_bad_jsonpath_attr_in_json,
                             scrub_bad_scope_order_in_json):
                try:
                    new_text, n_removed = scrubber(new_text)
                except Exception:
                    continue
                if isinstance(n_removed, int):
                    total_removed += n_removed
            if total_removed and isinstance(new_text, str) and new_text != text:
                try:
                    with open(path, "w", encoding="utf-8", newline="") as fh:
                        fh.write(new_text)
                    modified += 1
                except OSError:
                    pass
    return modified


def run(state: dict) -> dict:
    inputs = state.get("inputs") or {}
    source = (inputs.get("script_source") or "last_correlated").lower()

    if source == "recorded":
        return _import_from_recorder(state)
    # "upload" and "uploaded" both mean "use the previously-uploaded zip"
    # at agent-run time. The actual upload happens via /agent/upload_script.
    if source in ("upload", "uploaded"):
        return _verify_already_uploaded(state, inputs)
    return _import_last_correlated(state)


# ── Verify-only path: a previous upload populated the workspace ────────────

def _verify_already_uploaded(state: dict, inputs: dict) -> dict:
    """Confirm the workspace already has an extracted VuGen script and
    refresh the LR install cache. Does NOT touch the zip — the upload
    handler already extracted it."""
    expected_name = inputs.get("uploaded_script_name") or "(unnamed upload)"
    mark_node(state, "import_script", "running",
              f"Using previously uploaded script: {expected_name}…")

    lrr_state = lrr_shared.load_state()
    script = lrr_state.get("script") or {}

    # Sanity: did the upload actually populate the workspace? Things
    # that can invalidate this: lr_runner reset, manual file cleanup,
    # browser tab leftover from days ago.
    if not script.get("name") or not script.get("file_count"):
        msg = ("No uploaded script found in the LR Runner workspace. "
               "Pick a zip via the upload button and try again, or "
               "switch the source to 'Last correlated'.")
        mark_node(state, "import_script", "error", msg)
        return {"_halt": True}

    # Re-detect LR install — cheap, and the user may have installed/
    # updated LoadRunner between upload and Run-pipeline clicks.
    install = lrr_shared.detect_lr_install()
    lrr_state["lr_install"] = install
    lrr_shared.save_state(lrr_state)

    scrubbed = _scrub_imported_action_c(state)
    if scrubbed:
        append_trace(state, "import_script.scrub_legacy",
                     f"Removed bogus web_cleanup_auto_cookies() from "
                     f"{scrubbed} Action.c file(s) in the uploaded bundle.",
                     node="import_script")

    mark_node(state, "import_script", "ok",
              f"Verified upload: {script.get('name')} "
              f"({script.get('file_count')} files, "
              f"{script.get('size', 0):,} bytes).",
              script_name=script.get("name"),
              file_count=script.get("file_count"),
              size_bytes=script.get("size"),
              lr_detected=install.get("detected"),
              lr_version=install.get("version"),
              source="uploaded")

    append_trace(state, "agent.input_decided",
                 f"Using uploaded script ({script.get('name')}); "
                 f"LR install detected: {install.get('detected')}.",
                 node="import_script")
    return {}


# ── Import path: pull from the auto recorder's output ─────────────────────

def _import_from_recorder(state: dict) -> dict:
    """Copy ``tools/lr_recorder/outputs/recorded_script.zip`` into the
    LR Runner workspace and run it through the same stage0_prepare flow
    a manual upload uses.

    This is the bridge that lets the pipeline page hand off from
    Step 1 (Record) to Step 2 (Enhance/Run) WITHOUT requiring the user
    to click "Send to LR Agent" first.

    Failure modes (each returns ``_halt`` with a user-actionable msg):
        * Recorder package not importable    → stale install / bad deploy
        * No recorded_script.zip on disk     → user hasn't recorded yet
        * Zip is empty / corrupted           → recorder failed mid-run
    """
    mark_node(state, "import_script", "running",
              "Importing latest auto-recording…")

    # Defer the recorder import so the agent stays usable even if the
    # recorder package is missing (e.g. Playwright not installed).
    try:
        from tools.lr_recorder.shared import LR_RECORDER_BUNDLE_ZIP
    except Exception as exc:
        msg = (f"LR Recorder unavailable: {type(exc).__name__}: {exc}. "
               f"Pick 'Upload my script' or 'Last correlated' instead.")
        mark_node(state, "import_script", "error", msg)
        return {"_halt": True}

    if not os.path.isfile(LR_RECORDER_BUNDLE_ZIP):
        msg = ("No recorded script found. Click 'Start Recording' on the "
               "Auto Recorder first, then come back and Run.")
        mark_node(state, "import_script", "error", msg)
        return {"_halt": True}

    try:
        with open(LR_RECORDER_BUNDLE_ZIP, "rb") as fh:
            zip_bytes = fh.read()
    except OSError as exc:
        msg = f"Could not read recorded bundle: {exc}"
        mark_node(state, "import_script", "error", msg)
        return {"_halt": True}

    if not zip_bytes:
        msg = "Recorded bundle is empty — recording probably failed."
        mark_node(state, "import_script", "error", msg)
        return {"_halt": True}

    # Same call path as the manual /agent/upload_script flow uses, so
    # the workspace ends up in EXACTLY the same shape — downstream
    # nodes don't need to special-case the recorded source.
    #
    # ``make_primary=True`` is the difference vs. a manual upload: the
    # agent flow semantically means "this fresh recording is the
    # script the next node (enhance) should consume". Without it,
    # stage0_prepare's default ``add`` mode keeps the legacy slot
    # pointing at the previous primary — which is fine for the
    # "+ Add another script" UI flow but breaks the agent because
    # ``enhance`` scans the legacy slot for the ``data/`` snapshots
    # folder and silently misses the just-recorded one.
    lrr_state = lrr_shared.load_state()
    result = stage0_prepare.run(lrr_state,
                                source="upload",
                                raw_body_bytes=zip_bytes,
                                original_filename="recorded_script.zip",
                                make_primary=True)
    lrr_shared.save_state(lrr_state)

    if not result.get("ok"):
        mark_node(state, "import_script", "error",
                  result.get("message", "import failed"))
        return {"_halt": True}

    scrubbed = _scrub_imported_action_c(state)
    if scrubbed:
        append_trace(state, "import_script.scrub_legacy",
                     f"Removed bogus web_cleanup_auto_cookies() from "
                     f"{scrubbed} Action.c file(s) in the imported bundle.",
                     node="import_script")

    script  = lrr_state.get("script")  or {}
    install = lrr_state.get("lr_install") or {}
    mark_node(state, "import_script", "ok",
              f"Imported from Auto Recorder: {script.get('name')} "
              f"({script.get('file_count')} files, "
              f"{script.get('size', 0):,} bytes).",
              script_name=script.get("name"),
              file_count=script.get("file_count"),
              size_bytes=script.get("size"),
              lr_detected=install.get("detected"),
              lr_version=install.get("version"),
              source="recorded")

    append_trace(state, "agent.input_decided",
                 f"Using source=recorded ({script.get('name')}); "
                 f"LR install detected: {install.get('detected')}.",
                 node="import_script")
    return {}


# ── Import path: pull from the correlation tool's export ───────────────────

def _import_last_correlated(state: dict) -> dict:
    """Copy ``loadrunner_export.zip`` from the correlation tool's output
    folder, extract, detect Action.c, refresh LR install. Same flow as
    the LR Runner's own 'Use last correlated' button."""
    mark_node(state, "import_script", "running",
              "Importing script (source=last_correlated)…")

    # ``make_primary=True`` — see the equivalent comment in
    # _import_from_recorder. The agent path explicitly wants the
    # fresh import to drive the next node, so the legacy slot has to
    # mirror this entry instead of pointing at whatever was primary
    # before.
    lrr_state = lrr_shared.load_state()
    result = stage0_prepare.run(lrr_state,
                                source="last_correlated",
                                make_primary=True)
    lrr_shared.save_state(lrr_state)

    if not result.get("ok"):
        mark_node(state, "import_script", "error",
                  result.get("message", "import failed"))
        return {"_halt": True}

    scrubbed = _scrub_imported_action_c(state)
    if scrubbed:
        append_trace(state, "import_script.scrub_legacy",
                     f"Removed bogus web_cleanup_auto_cookies() from "
                     f"{scrubbed} Action.c file(s) in the imported bundle.",
                     node="import_script")

    script = lrr_state.get("script") or {}
    install = lrr_state.get("lr_install") or {}
    mark_node(state, "import_script", "ok",
              result.get("message") or "Imported.",
              script_name=script.get("name"),
              file_count=script.get("file_count"),
              size_bytes=script.get("size"),
              lr_detected=install.get("detected"),
              lr_version=install.get("version"),
              source="last_correlated")

    append_trace(state, "agent.input_decided",
                 f"Using source=last_correlated; "
                 f"LR install detected: {install.get('detected')}.",
                 node="import_script")
    return {}
