"""Stage 0 — load the VuGen script + detect LoadRunner install.

Two input paths, both ending in the same in-workspace shape:

    A. "use_last_correlated"  → copy ``tools/loadrunner/outputs/
       loadrunner_export.zip`` into our workspace, unpack it under
       ``workspace/script/``.

    B. "upload_zip"           → take the raw bytes the user POSTed,
       write them to ``workspace/script.zip``, unpack.

After either path runs we:

    * locate ``Action.c`` in the unpacked tree (the script bundles
      from ``tools/loadrunner`` ship ``Action_correlated.c`` — we
      treat that as the canonical Action.c for the rest of the
      pipeline by renaming it).
    * tally file count and total size so the UI can show a "loaded:
      MyScript.zip, 47 files, 312 KB" line.
    * call :func:`shared.detect_lr_install` and stash the result in
      ``state['lr_install']``. Downstream stages re-check before
      shelling out, but caching here means the UI can render the
      install banner immediately after Prepare runs.

Note we keep the *original* zip around (``workspace/script.zip``) even
on the "use last correlated" path. That lets us re-extract on demand
if the unpacked dir gets corrupted, and it's the file we eventually
ship inside the downloadable bundle."""

from __future__ import annotations

import os
import shutil
import zipfile
from typing import Optional

from ..shared import (
    LR_CORRELATED_EXPORT_ZIP,
    LR_RUNNER_SCRIPT_DIR,
    LR_RUNNER_SCRIPT_ZIP,
    LR_RUNNER_SCRIPTS_ROOT,
    detect_lr_install,
    ensure_lr_runner_dirs,
    invalidate_stages_after,
    library_add_script,
    library_list_scripts,
    library_script_dir,
    mark_stage,
    now_iso,
)


# Max upload size we'll accept (bytes). VuGen script zips are tiny in
# practice (typically <5 MB after correlation); guard against the user
# pasting a 2 GB results bundle by mistake.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024   # 200 MB


def _clean_script_dir(target_dir: str = LR_RUNNER_SCRIPT_DIR) -> None:
    """Wipe ``target_dir`` and recreate it. Default targets the legacy
    single-script slot for backward compat; multi-script callers pass
    a per-script library slot. Re-importing never mixes files from a
    previous script — a stale Action.c would be a silent footgun."""
    if os.path.isdir(target_dir):
        shutil.rmtree(target_dir, ignore_errors=True)
    os.makedirs(target_dir, exist_ok=True)


def _extract_zip(zip_path: str,
                 target_dir: str = LR_RUNNER_SCRIPT_DIR) -> tuple[int, int]:
    """Safely extract ``zip_path`` into ``target_dir``. Default target
    is the legacy single-script slot; the multi-script flow passes a
    per-script library slot.

    Returns ``(file_count, total_bytes)``. Refuses path-traversal
    entries (``../`` or absolute paths) by silently skipping them —
    we don't want to fail the whole import over one bad entry, but
    we also won't write outside our sandbox.

    Tier 5.3: if the zip wraps everything in a single top-level
    folder (e.g. ``MyScript/Action.c`` instead of ``Action.c`` at
    the root), we flatten it after extraction. Real VuGen scripts
    ship that way, and the ``data/`` parameter folder mdrv resolves
    via relative paths breaks when the actual layout is one level
    deeper than expected."""
    file_count = 0
    total_bytes = 0
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            name = member.filename
            if member.is_dir():
                continue
            # Reject absolute paths + parent-dir escapes. zipfile's
            # ``extract`` does some sanitisation but we want the
            # belt-and-braces version because uploads are untrusted.
            if name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
                continue
            target = os.path.join(target_dir, name.replace("\\", "/"))
            target = os.path.normpath(target)
            # Final sanity check after normalisation.
            if not target.startswith(os.path.normpath(target_dir)):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(member) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            file_count += 1
            total_bytes += member.file_size

    # Tier 5.3: post-extraction wrapper flatten. If the zip was
    # produced by VuGen / our recorder / Windows "Send to →
    # Compressed (zipped) folder" on a script directory, every
    # entry will live under a single top-level subdir. mdrv.exe is
    # fine with deep paths *for the script files themselves*, but
    # the ``data/`` parameter folder that holds .dat files is
    # resolved relative to the .usr file. When the bundle on disk
    # ends up two levels deep (workspace/script/MyScript/data/...)
    # while the .usr is at the same depth as ``data/``, parameter
    # references like ``.\\data\\foo.dat`` resolve fine. The
    # problem is callers that walk the tree and want to know
    # "the script root" — they pick the deeper directory, which
    # confuses the importer. Flattening makes the script root
    # always == LR_RUNNER_SCRIPT_DIR.
    try:
        _flatten_single_top_level_dir(target_dir)
    except Exception:
        # Best effort — flattening is convenience, not correctness.
        # Anything tripping up the rename is left as-is and the
        # downstream walks pick up the deeper layout fine.
        pass

    return file_count, total_bytes


def _flatten_single_top_level_dir(
        root_dir: str = LR_RUNNER_SCRIPT_DIR) -> None:
    """Pull contents of a sole top-level subfolder up to ``root_dir``.
    No-op when the zip already extracted at the root or when the root
    holds multiple entries (mixed layouts are left intact — we'd rather
    have a slightly deeper tree than silently merge two siblings).

    Idempotent: a second run with no wrapper at the root is a no-op."""
    if not os.path.isdir(root_dir):
        return
    entries = os.listdir(root_dir)
    if len(entries) != 1:
        return
    only = os.path.join(root_dir, entries[0])
    if not os.path.isdir(only):
        return
    for child_name in os.listdir(only):
        src_path = os.path.join(only, child_name)
        dst_path = os.path.join(root_dir, child_name)
        if os.path.exists(dst_path):
            continue
        try:
            shutil.move(src_path, dst_path)
        except OSError:
            continue
    try:
        shutil.rmtree(only, ignore_errors=True)
    except OSError:
        pass


def _find_action_c(root_dir: str = LR_RUNNER_SCRIPT_DIR) -> Optional[str]:
    """Walk ``root_dir`` looking for the canonical Action.c.

    Preference order (first match wins):
      1. ``Action.c`` (any subdirectory)
      2. ``Action_correlated.c`` — the export from our correlation tool
         doesn't include a plain Action.c, only the correlated variant.
         We treat it as Action.c and *also* rename it on disk so LR's
         own tooling (mdrv, Wlrun) finds it in the conventional spot."""
    for fname_pref in ("Action.c", "Action_correlated.c"):
        for root, _dirs, files in os.walk(root_dir):
            if fname_pref in files:
                found = os.path.join(root, fname_pref)
                if fname_pref == "Action_correlated.c":
                    canonical = os.path.join(root, "Action.c")
                    if not os.path.isfile(canonical):
                        shutil.copyfile(found, canonical)
                    return canonical
                return found
    return None


def _import_from_last_correlated() -> tuple[bool, str, Optional[str]]:
    """Copy the sibling tool's export zip into our workspace. Returns
    ``(ok, error_or_message, src_zip_path)``."""
    if not os.path.isfile(LR_CORRELATED_EXPORT_ZIP):
        return False, (
            "No correlated script found. Run the LoadRunner correlation "
            "pipeline first (Tools → LoadRunner) and export the bundle, "
            "then come back here."
        ), None
    try:
        shutil.copyfile(LR_CORRELATED_EXPORT_ZIP, LR_RUNNER_SCRIPT_ZIP)
    except Exception as exc:
        return False, f"Failed to copy correlated export: {exc}", None
    return True, "Imported from last correlated export.", LR_RUNNER_SCRIPT_ZIP


def _import_from_upload(raw_body_bytes: bytes,
                        original_filename: Optional[str]) -> tuple[bool, str]:
    """Write the uploaded bytes to ``workspace/script.zip``. Returns
    ``(ok, error_or_message)``."""
    if not raw_body_bytes:
        return False, "Upload was empty — no bytes received."
    if len(raw_body_bytes) > MAX_UPLOAD_BYTES:
        return False, (
            f"Uploaded zip is {len(raw_body_bytes):,} bytes — exceeds "
            f"the {MAX_UPLOAD_BYTES:,}-byte limit. If this really is a "
            f"VuGen script, raise MAX_UPLOAD_BYTES in "
            f"steps/stage0_prepare.py; if it's a results bundle, you're "
            f"in the wrong place (results go to Stage 4)."
        )
    # Magic-byte check: a real zip starts with "PK\x03\x04". Reject any
    # other payload up-front with a helpful hint — easy to get this
    # wrong if you upload Action.c directly instead of zipping it.
    if not raw_body_bytes.startswith(b"PK\x03\x04"):
        return False, (
            "Uploaded file is not a zip. The LR Runner expects a "
            "VuGen script *folder* zipped at the root — e.g. select "
            "the folder containing Action.c, right-click → Send to → "
            "Compressed (zipped) folder."
        )
    with open(LR_RUNNER_SCRIPT_ZIP, "wb") as fh:
        fh.write(raw_body_bytes)
    label = original_filename or "uploaded-script.zip"
    return True, f"Saved upload ({label}, {len(raw_body_bytes):,} bytes)."


def import_zip_for_scenario_builder(zip_path: str, *,
                                    name: str,
                                    source: str = "enhance_library") -> dict:
    """Public helper: register a pre-built VuGen export zip as a new
    LR Runner library entry (so it appears in the scenario builder).

    Used by the Enhance step's "Save to library" auto-promote path —
    when the user saves an enhanced bundle to the enhance library, we
    ALSO push the same export zip through the LR Runner's import
    plumbing so the script becomes scenario-buildable in one click.

    Parameters
    ----------
    zip_path : str
        Absolute path to the ``loadrunner_export.zip`` to import.
        Must exist and be a valid VuGen-style zip (Action.c at the
        root, optional ``default.cfg`` / ``default.usp`` siblings).
    name : str
        Friendly label for the library entry — typically the same
        sanitised name the enhance-library entry was saved under.
    source : str
        Provenance tag stored in ``state.scripts[].source``. Defaults
        to ``"enhance_library"`` so listings can distinguish auto-
        promoted entries from manually uploaded ones.

    Returns
    -------
    dict
        ``{"ok": True, "entry": <library entry>, "script_id": "..."}``
        on success, or ``{"ok": False, "error": "..."}`` on failure.
        Failures are non-fatal at the call site — the enhance save
        still succeeded; we just couldn't bridge to the runner.
    """
    if not os.path.isfile(zip_path):
        return {"ok": False, "error":
                f"Zip not found at {zip_path}"}

    try:
        from ..shared import _new_script_id, load_state, save_state
    except Exception as exc:
        return {"ok": False, "error":
                f"Could not load runner shared module: {exc}"}

    ensure_lr_runner_dirs()
    script_id = _new_script_id()
    slot_dir = library_script_dir(script_id)
    _clean_script_dir(slot_dir)

    try:
        file_count, total_bytes = _extract_zip(zip_path, slot_dir)
    except zipfile.BadZipFile as exc:
        shutil.rmtree(slot_dir, ignore_errors=True)
        return {"ok": False,
                "error": f"Zip looks corrupted: {exc}"}
    except Exception as exc:
        shutil.rmtree(slot_dir, ignore_errors=True)
        return {"ok": False,
                "error": f"Extract failed: {exc}"}

    if file_count == 0:
        shutil.rmtree(slot_dir, ignore_errors=True)
        return {"ok": False,
                "error": "Zip contained no files after sanitisation."}

    action_c = _find_action_c(slot_dir)
    if action_c is None:
        shutil.rmtree(slot_dir, ignore_errors=True)
        return {"ok": False,
                "error": "No Action.c found inside the export zip."}

    # Idempotent .usp repair — same as the regular import flow. Older
    # enhance bundles may carry an outdated leaf-section .usp that
    # would otherwise grey-out the Action node when the runner replays
    # via mdrv → VuGen IDE introspection.
    try:
        from tools.lr_recorder.vugen_packager import repair_default_usp_in_dir
        repair_default_usp_in_dir(os.path.dirname(action_c))
    except Exception:
        pass

    state = load_state()
    entry = library_add_script(
        state,
        name=(name or "").strip() or "enhanced_script",
        source=source,
        zip_path=zip_path,
        action_c=action_c,
        script_dir=slot_dir,
        file_count=file_count,
        size_bytes=total_bytes,
        script_id=script_id,
    )
    try:
        save_state(state)
    except Exception as exc:
        # Roll back the on-disk slot so a partial state doesn't leave
        # an orphaned folder. The library_add_script in-memory mutation
        # is discarded by the caller (we never returned ok=True).
        shutil.rmtree(slot_dir, ignore_errors=True)
        return {"ok": False,
                "error": f"Could not persist runner state: {exc}"}
    return {"ok": True, "entry": entry, "script_id": script_id}


def _wipe_legacy_and_library() -> None:
    """Tear down the legacy single-script slot AND every library slot.
    Called when ``mode='replace'`` — we want a clean slate so the user
    isn't surprised by leftover entries from a prior session.

    State-side cleanup (state.scripts = []) is done by the caller right
    after this; we only handle the on-disk side here."""
    if os.path.isdir(LR_RUNNER_SCRIPT_DIR):
        shutil.rmtree(LR_RUNNER_SCRIPT_DIR, ignore_errors=True)
    if os.path.isdir(LR_RUNNER_SCRIPTS_ROOT):
        for entry in os.listdir(LR_RUNNER_SCRIPTS_ROOT):
            full = os.path.join(LR_RUNNER_SCRIPTS_ROOT, entry)
            if os.path.isdir(full):
                shutil.rmtree(full, ignore_errors=True)
    os.makedirs(LR_RUNNER_SCRIPT_DIR, exist_ok=True)
    os.makedirs(LR_RUNNER_SCRIPTS_ROOT, exist_ok=True)


def _mirror_library_slot_to_legacy(library_slot: str) -> None:
    """Copy ``library_slot``'s contents into ``LR_RUNNER_SCRIPT_DIR``
    so legacy callers (and Stage 1's existing single-script bundle
    layout) keep working unchanged. Wipes the legacy slot first to
    avoid mixing files from a previous primary."""
    if os.path.isdir(LR_RUNNER_SCRIPT_DIR):
        shutil.rmtree(LR_RUNNER_SCRIPT_DIR, ignore_errors=True)
    os.makedirs(LR_RUNNER_SCRIPT_DIR, exist_ok=True)
    for entry in os.listdir(library_slot):
        src = os.path.join(library_slot, entry)
        dst = os.path.join(LR_RUNNER_SCRIPT_DIR, entry)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)


def run(state: dict, *,
        source: str,
        raw_body_bytes: Optional[bytes] = None,
        original_filename: Optional[str] = None,
        mode: str = "add",
        make_primary: bool = False,
        script_name: Optional[str] = None) -> dict:
    """Execute Stage 0 — import a VuGen script into the workspace.

    Parameters
    ----------
    state : dict
        Mutated in place. Caller persists it with save_state(state).
    source : str
        Either "last_correlated" or "upload". Anything else is a 400.
    raw_body_bytes : bytes, optional
        Required when ``source == "upload"`` — the zip payload.
    original_filename : str, optional
        Hint for the success message; never trusted for path purposes.
    mode : "replace" | "add"
        * ``add`` (default since 2026-06-05) — append this script to the
          library WITHOUT touching the legacy slot or other library
          entries. Used by the multi-script scenario builder
          ("+ Add another script") AND now every default-path import
          (last correlated, upload, agent enhance). The legacy slot is
          mirrored only when the library was previously empty, so the
          very first script imported via ``add`` still works for legacy
          single-script callers.
        * ``replace`` (opt-in) — wipe the legacy slot AND every library
          slot, then import this script as the new primary. Mirrors
          the imported script into both the legacy ``workspace/script/``
          slot and a fresh library entry. Used by the explicit
          "Replace (wipe library — destructive)" UI option, which now
          requires a JS confirm() when the library is non-empty.

        Why the default changed
        -----------------------
        The previous default (``replace``) silently wiped every saved
        library entry on every import — the user's manual "Use last
        correlated" click, the agent's enhance handoff, the upload
        path, all of them. The user-reported "every restart all
        existing scripts and scenarios are getting deleted which is
        wrong" complaint boiled down to that gap. Flipping the
        default here makes "preserve user data" the safe path and
        forces destructive intent to be explicit at the call site.
    make_primary : bool, optional
        Only meaningful in ``add`` mode (replace mode always remirrors).
        When True, force-mirror the freshly-imported slot into the
        legacy single-script slot at ``LR_RUNNER_SCRIPT_DIR`` even if
        the library was non-empty. Used by callers that semantically
        mean "this is the script the next stage should consume" — in
        practice the agent's recorder→enhance bridge and the manual
        "Use last correlated" handoff. Without this, the legacy slot
        keeps the previous primary's content and downstream stages
        (notably ``enhance``, which scans ``LR_RUNNER_SCRIPT_DIR`` for
        a ``data/`` snapshots folder) would silently consume the wrong
        script. Default False preserves the old non-disruptive
        behaviour for the multi-script "+ Add another script" flow,
        where the user explicitly wants to keep the existing primary.
    script_name : str, optional
        Friendly name to show in the script library (e.g.
        "login_flow"). Falls back to a basename derived from the
        upload filename or the unpacked Action.c folder.

    Returns
    -------
    dict with ``ok``, ``message``, plus on success: ``script_name``,
    ``file_count``, ``size_bytes``, ``action_c_path``, ``script_id``,
    ``lr_install``. ``script_id`` is the new library entry's id."""
    ensure_lr_runner_dirs()
    mark_stage(state, "prepare", "running", "Importing script…")

    if source not in ("last_correlated", "upload"):
        msg = f"Unknown source '{source}'. Use 'last_correlated' or 'upload'."
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}

    if mode not in ("replace", "add"):
        msg = f"Unknown mode '{mode}'. Use 'replace' or 'add'."
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}

    # ── Step 1: get a zip on disk ───────────────────────────────────────
    if source == "last_correlated":
        ok, msg, _zp = _import_from_last_correlated()
        if not ok:
            mark_stage(state, "prepare", "error", msg)
            return {"ok": False, "message": msg}
        display_name = os.path.basename(LR_CORRELATED_EXPORT_ZIP)
    else:
        ok, msg = _import_from_upload(raw_body_bytes or b"", original_filename)
        if not ok:
            mark_stage(state, "prepare", "error", msg)
            return {"ok": False, "message": msg}
        display_name = original_filename or "uploaded-script.zip"

    # ── Step 2: pick a library slot to unpack into ──────────────────────
    # Replace mode wipes everything first so we start from a clean slate.
    # Add mode preserves prior entries — the new slot is just appended.
    library_was_empty = not bool(library_list_scripts(state))
    if mode == "replace":
        _wipe_legacy_and_library()
        state["scripts"] = []
        # Also clear the legacy ``state.script`` so a re-import after
        # replace doesn't leave a stale dict pointing at deleted files.
        state["script"] = {
            "source": None, "zip_path": None, "name": None,
            "size": 0, "file_count": 0,
            "action_c": None, "imported_at": None,
        }

    # Mint a fresh script_id and unpack ZIP into its slot. The id is
    # also the folder name, so LR_RUNNER_SCRIPTS_ROOT/<id>/ is the slot
    # path. We do NOT hand the slot to library_add_script() yet — we
    # need to verify it has a usable Action.c first, otherwise we'd be
    # stamping an entry into state for a broken import.
    from ..shared import _new_script_id  # noqa: PLC0415 — local import keeps shared.py's private helper out of the public surface
    script_id = _new_script_id()
    slot_dir = library_script_dir(script_id)
    _clean_script_dir(slot_dir)

    try:
        file_count, total_bytes = _extract_zip(LR_RUNNER_SCRIPT_ZIP, slot_dir)
    except zipfile.BadZipFile as exc:
        # Tear the half-extracted slot down — partial state is worse
        # than no state, because library_list_scripts walks both the
        # state field AND the on-disk manifest.
        shutil.rmtree(slot_dir, ignore_errors=True)
        msg = f"Could not read zip: {exc}. File may be corrupted or truncated."
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}
    except Exception as exc:
        shutil.rmtree(slot_dir, ignore_errors=True)
        msg = f"Unexpected error while extracting: {exc}"
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}

    if file_count == 0:
        shutil.rmtree(slot_dir, ignore_errors=True)
        msg = "Zip contained no files (after filtering unsafe entries)."
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}

    # ── Step 3: locate Action.c inside the new slot ─────────────────────
    action_c = _find_action_c(slot_dir)
    if action_c is None:
        shutil.rmtree(slot_dir, ignore_errors=True)
        msg = (
            "No Action.c (or Action_correlated.c) found in the unpacked "
            "script. The LR Runner needs the standard VuGen script "
            "layout — check that your zip contains the script folder "
            "with Action.c at its root."
        )
        mark_stage(state, "prepare", "error", msg)
        return {"ok": False, "message": msg}

    # ── Step 3b: repair broken default.usp from older imports ─────────
    # Scripts produced before the leaf-section .usp fix have empty
    # ``MercIniTreeSons`` on every root and no ``[Action]`` /
    # ``[vuser_init]`` / ``[vuser_end]`` leaf sections. VuGen renders
    # those scripts with the actions greyed-out. The repair function
    # is idempotent and a no-op for canonical or hand-edited files,
    # so we can call it on every import without surprising users
    # who maintain custom .usp files. Failures are non-fatal — the
    # rest of the pipeline (mdrv replay, stage2 validation) doesn't
    # depend on the leaf sections; only the VuGen IDE display does.
    try:
        from tools.lr_recorder.vugen_packager import repair_default_usp_in_dir
        action_dir = os.path.dirname(action_c)
        _usp_repair = repair_default_usp_in_dir(action_dir)
    except Exception:
        _usp_repair = {"repaired": False, "reason": "repair_skipped"}

    # ── Step 4: detect LR install (cheap; result cached in state) ───────
    lr_install = detect_lr_install()

    # ── Step 5: register the slot in the library ────────────────────────
    # Friendly name preference: explicit script_name > unpacked-folder
    # basename > display_name. The recorded scripts always unpack to a
    # ``recorded_script/`` (or similar) folder, which is more useful as
    # a label than ``loadrunner_export.zip``.
    if not script_name:
        action_parent = os.path.basename(os.path.dirname(action_c))
        script_name = (action_parent
                       or os.path.splitext(display_name)[0]
                       or "script")

    entry = library_add_script(
        state,
        name=script_name,
        source=source,
        zip_path=LR_RUNNER_SCRIPT_ZIP,
        action_c=action_c,
        script_dir=slot_dir,
        file_count=file_count,
        size_bytes=total_bytes,
        # Pin the library id to the folder name we already minted
        # above. Without this, library_add_script() would mint a
        # SECOND id and the entry would point at a folder whose
        # basename doesn't match it — resolve_scenario_groups (which
        # walks ``LR_RUNNER_SCRIPTS_ROOT/<id>/``) would then resolve
        # to a non-existent folder and Stage 1 scenario creation
        # would silently fail with "Action.c missing on disk".
        script_id=script_id,
    )

    # ── Step 6: keep the legacy slot in lockstep ────────────────────────
    # Replace mode → mirror the new entry (always).
    # Add mode → mirror when:
    #   * the library was empty before this import (new entry IS the
    #     new primary by definition), OR
    #   * the caller explicitly asked via ``make_primary=True`` (the
    #     agent's recorder→enhance bridge and the "Use last correlated"
    #     handoff both want THIS script to drive the next stage, even
    #     if the library has older entries from past sessions).
    # Without the make_primary case, ``enhance`` would scan a stale
    # legacy slot, miss the freshly-recorded ``data/`` snapshots, and
    # report "skipped — no snapshots" even though the recorder had
    # produced perfect input. See the user-reported "I just recorded
    # the flow how come there is no data" bug.
    legacy_mirrored = False
    legacy_action_c: Optional[str] = None
    if mode == "replace" or library_was_empty or make_primary:
        try:
            _mirror_library_slot_to_legacy(slot_dir)
            legacy_action_c = _find_action_c(LR_RUNNER_SCRIPT_DIR)
            legacy_mirrored = legacy_action_c is not None
        except Exception:
            # Mirror is convenience for legacy callers — failure here
            # doesn't invalidate the library entry we just created.
            legacy_mirrored = False

    if legacy_mirrored:
        # Legacy slot got the same files we just dropped into the
        # library slot — including the (possibly stale) .usp from the
        # zip. Repair it in place so the user's File→Open in VuGen
        # finds a script with the leaf sections wired up. Same
        # idempotent helper as Step 3b — safe to call twice on the
        # same content.
        try:
            from tools.lr_recorder.vugen_packager import repair_default_usp_in_dir
            if legacy_action_c:
                repair_default_usp_in_dir(os.path.dirname(legacy_action_c))
        except Exception:
            pass

        state["script"] = {
            "source":      source,
            "zip_path":    LR_RUNNER_SCRIPT_ZIP,
            "name":        display_name,
            "size":        total_bytes,
            "file_count":  file_count,
            "action_c":    legacy_action_c or action_c,
            "imported_at": now_iso(),
        }

    state["lr_install"] = lr_install

    # ── Step 7: success message + return ────────────────────────────────
    if lr_install["detected"]:
        lr_blurb = (f"LoadRunner {lr_install.get('version') or 'install'} "
                    f"detected ({lr_install['bin_dir']}).")
    else:
        lr_blurb = (
            "LoadRunner not detected on this machine. Scenario builder "
            "(Stage 1) still works — Validate / Execute / Report will be "
            "blocked until you run on a box with LR installed."
        )

    if mode == "add":
        action_blurb = f"Added '{script_name}' to script library"
    else:
        action_blurb = f"Loaded {display_name}"

    # ── Step 7a: invalidate every stage AFTER Prepare ───────────────────
    # Re-importing a script semantically invalidates everything that
    # was built from the OLD one — Stage 1's .lrs + bundle reference
    # the previous script_dir, Stage 2's findings are tied to the old
    # Action.c, Stage 3's vusers ran against the old VuGen layout,
    # Stage 4's report belongs to the old run. We reset all four so
    # the UI re-prompts the user instead of pretending the old
    # downstream artefacts are still good for the new script.
    #
    # This guards against the "Scenario creation fails after
    # re-prepare" bug: previously the scenario stage stayed at
    # ``status: ok`` from the prior import, the UI rendered it
    # green, and Stage 1 silently re-used stale ``scenario.groups``
    # references that pointed at slot folders the import just
    # deleted.
    cleared = invalidate_stages_after(state, "prepare",
                                      reason=f"Script changed: {script_name}")

    success_msg = (
        f"{action_blurb} ({file_count} files, "
        f"{total_bytes:,} bytes). {lr_blurb}"
    )
    if cleared:
        # Be explicit in the UI banner so the user knows the green
        # pills they remember are now back to pending. Order is
        # canonical (scenario → validate → execute → report) so the
        # message reads like a checklist of what to re-run.
        success_msg += (f" Cleared downstream stages "
                        f"({', '.join(cleared)}) — re-run them for "
                        f"the new script.")
    mark_stage(state, "prepare", "ok", success_msg)
    return {
        "ok":             True,
        "message":        success_msg,
        "script_name":    script_name,
        "script_id":      entry["id"],
        "file_count":     file_count,
        "size_bytes":     total_bytes,
        "action_c_path":  action_c,
        "lr_install":     lr_install,
        "mode":           mode,
        "scripts":        list(state.get("scripts") or []),
    }
