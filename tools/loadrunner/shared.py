"""Shared paths and constants for the LoadRunner pipeline.

Everything LoadRunner-related lives under ``tools/loadrunner/workspace`` and
``tools/loadrunner/outputs`` so it is fully isolated from the Locust pipeline
(which has its own self-contained tree under ``tools/locust/``). There is no
shared workspace at the project root — each tool owns its filesystem
hierarchy end-to-end. All HTTP endpoints and pipeline steps import the
constants below instead of hard-coding paths — change one constant here and
every caller follows.

State machine
-------------
``LR_STATE_FILE`` (``tools/loadrunner/workspace/state.json``) tracks where we
are in the 6-stage pipeline. Each stage carries ``pending`` / ``ok`` /
``error`` plus a human-readable message and timestamp. The UI polls
``GET /lr/state`` to render the sidebar and gate the run-stage buttons.
Stage names match :data:`STAGE_IDS`.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

# ── Filesystem layout ───────────────────────────────────────────────────────
# Anchor every path to *this file's package*. Each tool owns its workspace,
# outputs, and static files entirely — there is no shared project-root
# directory any more. Walking up two parents lands us in ``tools/loadrunner/``.
LR_PKG_DIR      = os.path.dirname(os.path.abspath(__file__))
HAR2LOCUST_ROOT = os.path.dirname(os.path.dirname(LR_PKG_DIR))
LR_WORKSPACE    = os.path.join(LR_PKG_DIR, "workspace")
LR_OUTPUTS      = os.path.join(LR_PKG_DIR, "outputs")
LR_STATIC       = os.path.join(LR_PKG_DIR, "static")

# User-uploaded artefacts. ``ACTION_FILE`` is the *raw* upload and is NEVER
# modified after it is written — the filter stage produces a separate
# ``ACTION_FILTERED_FILE`` so the user can always inspect (or download) what
# they originally provided.
ACTION_FILE     = os.path.join(LR_WORKSPACE, "Action.c")
SNAPSHOTS_ZIP   = os.path.join(LR_WORKSPACE, "snapshots.zip")
SNAPSHOTS_DIR   = os.path.join(LR_WORKSPACE, "snapshots")     # unpacked

# Sentinel file written by ``POST /lr/skip_snapshots`` when the user
# wants to run the pipeline without a recording. Its presence means:
# "the empty SNAPSHOTS_DIR is intentional — don't treat it as a missing
# upload." Stages check ``snapshots_were_skipped()`` to branch.
SNAPSHOTS_SKIPPED_MARKER = os.path.join(LR_WORKSPACE, ".snapshots_skipped")

# Filter stage output. ``HOST_CATALOG_FILE`` is the deterministic scan result
# (host → counts, samples, smart-default flag) that the UI checkbox list is
# rendered from. ``DOMAIN_FILTER_FILE`` stores the user's final allow-list.
# ``ACTION_FILTERED_FILE`` is Action.c minus the web_* calls whose URL points
# at a filtered-out host — produced when the user clicks Apply.
HOST_CATALOG_FILE     = os.path.join(LR_WORKSPACE, "host_catalog.json")
DOMAIN_FILTER_FILE    = os.path.join(LR_WORKSPACE, "domain_filter.json")
ACTION_FILTERED_FILE  = os.path.join(LR_WORKSPACE, "Action.filtered.c")

# Pipeline intermediate / output files
SNAPSHOTS_MERGED_FILE = os.path.join(LR_WORKSPACE, "snapshots_merged.json")
PARSED_ACTION_FILE    = os.path.join(LR_WORKSPACE, "parsed_action.json")
DEPENDENCIES_FILE     = os.path.join(LR_WORKSPACE, "dependencies.json")
CANDIDATES_FILE       = os.path.join(LR_WORKSPACE, "candidates.json")
ALLOWED_VARS_FILE     = os.path.join(LR_WORKSPACE, "allowed_vars.json")
LR_STATE_FILE         = os.path.join(LR_WORKSPACE, "state.json")

# Final exports — bundled into the export zip in Stage 5.
ACTION_CORRELATED_FILE = os.path.join(LR_OUTPUTS, "Action_correlated.c")
ACTION_DIFF_FILE       = os.path.join(LR_OUTPUTS, "action_changes.diff")
LR_MANIFEST_FILE       = os.path.join(LR_OUTPUTS, "loadrunner.manifest.json")
LR_EXPORT_ZIP          = os.path.join(LR_OUTPUTS, "loadrunner_export.zip")

# ── Pipeline stages ─────────────────────────────────────────────────────────
# Sidebar order; the UI uses these IDs and the order is significant (a stage
# can only run when the previous one is ``ok``).
STAGE_IDS = (
    "validate",   # Stage 0: presence + sanity of uploaded files
    "filter",     # Stage 0.5: pick which hosts the rest of the pipeline considers
    "stage1",     # Stage 1: snapshot preprocessing
    "stage2",     # Stage 2: Action.c parsing
    "stage3",     # Stage 3: dependency analysis
    "stage4",     # Stage 4: correlation decision (allowed_vars)
    "stage5",     # Stage 5: apply + export zip
)

STAGE_META = {
    "validate": {
        "label": "Validate inputs",
        "desc":  "Confirm Action.c and the VuGen data-folder zip are present and well-formed.",
        "icon":  "✅",
    },
    "filter": {
        "label": "Filter hosts",
        "desc":  "Pick which domains the rest of the pipeline analyses — strip 3rd-party noise.",
        "icon":  "🌐",
    },
    "stage1": {
        "label": "Preprocess recording",
        "desc":  "Read each t<N>.inf manifest + RequestHeader.txt + ResponseHeader.txt + body file into snapshots_merged.json.",
        "icon":  "🗂️",
    },
    "stage2": {
        "label": "Parse Action.c",
        "desc":  "Deterministic parse of every web_* call. Preserves existing correlations / parameters.",
        "icon":  "📄",
    },
    "stage3": {
        "label": "Dependency analysis",
        "desc":  "For every literal in every request, find its first generating response.",
        "icon":  "🔗",
    },
    "stage4": {
        "label": "Correlation decision",
        "desc":  "Pick which candidates become correlations (allowed_vars). Nothing applies until you confirm.",
        "icon":  "⚙️",
    },
    "stage5": {
        "label": "Apply & Export",
        "desc":  "Insert web_reg_save_param[_json], replace literals, emit Action_correlated.c + zip bundle.",
        "icon":  "📦",
    },
}

# Sentinel content types whose response bodies we KEEP for correlation analysis.
# Everything else (HTML, CSS, JS, images, fonts, octet-stream, etc.) is metadata
# only — we record the request/response headers but skip the body.
CORRELATION_FRIENDLY_TYPES = (
    "application/json",
    "application/problem+json",
    "application/ld+json",
    "application/vnd.api+json",
    "text/plain",
    "text/json",
    "application/xml",
    "text/xml",
    "application/x-ndjson",
    "application/x-www-form-urlencoded",
)

# ── Helpers ────────────────────────────────────────────────────────────────
def ensure_lr_dirs() -> None:
    """Create the LR workspace + outputs directories if they don't exist yet."""
    for d in (LR_WORKSPACE, LR_OUTPUTS, SNAPSHOTS_DIR):
        os.makedirs(d, exist_ok=True)


def default_lr_state() -> dict:
    """Initial state document — every stage starts pending, no files uploaded."""
    return {
        "schema":         1,
        "action_uploaded":      False,
        "snapshots_uploaded":   False,
        # ``snapshots_skipped`` (boolean) is set by ``POST /lr/skip_snapshots``
        # when the user wants to run without a recording. The UI uses it to
        # turn the "VuGen data" upload card into a "skipped" pill and stage 0
        # / stage 1 read the on-disk sentinel (``SNAPSHOTS_SKIPPED_MARKER``)
        # to short-circuit gracefully.
        "snapshots_skipped":    False,
        "snapshots_count":      0,                # number of t<N>.inf manifests inside the zip
        "stages": {sid: {"status": "pending", "message": "", "ts": None}
                   for sid in STAGE_IDS},
        "execution_log":  [],
        "created_at":     datetime.now(timezone.utc).isoformat(),
    }


def effective_action_file() -> str:
    """Return the Action.c file later stages should READ.

    If the filter stage has produced ``Action.filtered.c`` it takes priority;
    otherwise we fall back to the raw upload. Centralising this lookup keeps
    every consumer (Stage 2 parser, exporters, previews) honest about the
    "use filtered version when present" contract.
    """
    if os.path.exists(ACTION_FILTERED_FILE):
        return ACTION_FILTERED_FILE
    return ACTION_FILE


def load_domain_filter() -> dict | None:
    """Return the parsed ``domain_filter.json`` or ``None`` if the filter
    stage has not been applied yet. Stages call this and treat ``None`` as
    "allow everything" so the pipeline still works when filter is skipped
    by other callers (e.g. the CLI, future tools)."""
    if not os.path.exists(DOMAIN_FILTER_FILE):
        return None
    try:
        with open(DOMAIN_FILTER_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def stamp_now() -> str:
    """ISO-8601 timestamp in UTC — used everywhere state.json records times."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Cross-tool stage-stamp recording ─────────────────────────────────────
#
# Why this lives here (not handlers.py)
# -------------------------------------
# The ``handlers.py`` ``_mark_stage`` writes the same shape — but it's a
# private helper bound to the HTTP request lifecycle (it gets the in-flight
# state dict that the handler also reads, so a single read-modify-write
# is enough). Other callers (the agent's enhance node, tests, future
# tooling) need to update ``state.json`` WITHOUT going through the HTTP
# loop; they can't reach ``_mark_stage`` because it's underscore-prefixed
# and they don't have the live state dict either.
#
# This helper is the public, side-effecting equivalent: read → mutate →
# atomic write, all in one call. It exists so the agent's auto-apply path
# can update the legacy LoadRunner page's per-stage timestamps the moment
# its programmatic ``stageN.run()`` finishes — without that, the user goes
# to ``/tools/loadrunner`` and sees stale ``ts`` values from whenever they
# last clicked the buttons by hand (or never).
#
# Failure mode
# ------------
# Disk-write failures are swallowed silently by design — a busy agent run
# should not abort because state.json is locked or the disk is full. The
# stage's actual return value is still surfaced via ``stage_log`` in
# agent state, so the user sees what really happened. The ``return``
# value here just lets callers tell whether the persist succeeded; nothing
# is supposed to BLOCK on it.

_EXEC_LOG_CAP = 500   # bound state.json size; oldest entries fall off

def record_stage_run(stage_id: str, status: str, message: str = "") -> bool:
    """Stamp a non-HTTP run of one pipeline stage into ``state.json``.

    Use this when something OTHER than the HTTP ``/lr/run_stage/<id>``
    endpoint runs a correlator stage — e.g. the agent's enhance node
    calling ``stage1_preprocess_snapshots.run()`` directly. Without this
    call the legacy LoadRunner page (``/tools/loadrunner``) keeps
    showing stale ``stages[<id>].ts`` from the last manual click and
    the user can't tell whether their auto-apply actually re-ran the
    stage.

    ``status`` SHOULD be one of ``"ok"`` / ``"error"`` / ``"running"``.
    Unknown values are written through verbatim — the UI's CSS classes
    only react to the known three, so a typo just falls back to the
    neutral pill style (no exception).

    Returns ``True`` if the on-disk state was updated, ``False`` if the
    write failed (e.g. disk full, permission denied). Callers should
    log the False but never raise — the source-of-truth for the
    stage's outcome lives in the caller's own state, not state.json.
    """
    if not stage_id:
        return False
    try:
        if os.path.exists(LR_STATE_FILE):
            with open(LR_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                state = default_lr_state()
        else:
            state = default_lr_state()

        # Mutate stage entry. Keep the same shape ``handlers._mark_stage``
        # writes so the UI doesn't have to special-case "agent-written"
        # vs. "handler-written" — they're indistinguishable on disk.
        state.setdefault("stages", {})[stage_id] = {
            "status":  status,
            "message": message or "",
            "ts":      stamp_now(),
        }

        # Append to the chronological audit trail so the user can see
        # the agent's run in /lr/state's execution_log alongside their
        # own manual clicks. Cap so a long-running agent session doesn't
        # bloat state.json over time.
        log = state.setdefault("execution_log", [])
        log.append({
            "ts":      stamp_now(),
            "stage":   stage_id,
            "level":   status if status in ("ok", "error") else "info",
            "message": message or "",
            "source":  "agent",     # so the UI can distinguish if it ever wants
        })
        if len(log) > _EXEC_LOG_CAP:
            del log[: len(log) - _EXEC_LOG_CAP]

        # Atomic write — same pattern as ``handlers.write_lr_state`` so a
        # crash mid-write can never leave a partial JSON on disk.
        ensure_lr_dirs()
        tmp = LR_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, LR_STATE_FILE)
        return True
    except Exception:
        # The caller's stage_log already captured the real outcome —
        # losing the timestamp persist is purely cosmetic, not worth
        # halting an auto-apply run for.
        return False


def snapshots_were_skipped() -> bool:
    """Return True iff the user chose to run the pipeline without a
    VuGen recording (handled via the ``POST /lr/skip_snapshots``
    endpoint). Stage 0 and Stage 1 use this to skip the "no manifests
    found" failure and emit empty, well-formed outputs instead."""
    return os.path.exists(SNAPSHOTS_SKIPPED_MARKER)


# ── Persistent Enhance library ───────────────────────────────────────────────
# A user-driven snapshot store for completed enhance runs. Each saved
# entry is a self-contained folder under ``ENHANCE_LIBRARY_DIR`` holding
# every artefact the user could need to revisit / re-export / re-run a
# correlation later:
#
#   meta.json                       ← human metadata (name, description,
#                                     saved_at, action_lines, snapshot count,
#                                     host count, transactions)
#   state.snapshot.json             ← snapshot of state.json at save time so
#                                     loading restores the stage pills
#   Action.c                        ← original raw upload (never modified)
#   Action.filtered.c               ← filter-stage output (if any)
#   Action_correlated.c             ← primary deliverable
#   action_changes.diff             ← diff between original and correlated
#   loadrunner.manifest.json        ← Stage 5 correlation manifest
#   loadrunner_export.zip           ← packaged bundle for VuGen / LR Runner
#   candidates.json                 ← Stage 3 analysis output
#   allowed_vars.json               ← Stage 4 user decisions
#   domain_filter.json              ← per-host allow-list
#   host_catalog.json               ← Stage 0.5 host scan result
#   parsed_action.json              ← Stage 2 AST
#   snapshots.zip                   ← original VuGen data zip (if uploaded)
#
# The library is DELIBERATELY OUTSIDE ``LR_WORKSPACE`` and ``LR_OUTPUTS``
# so the existing wipe paths (``_purge_pipeline_artifacts`` /
# ``_handle_reset`` / fresh upload of a new Action.c) never touch it. The
# user-reported ask "things saved in library to be available for ever"
# requires this isolation: the workspace is per-RUN and gets clobbered
# every time the user starts over, but the library is per-SAVE and
# persists across server restarts, version upgrades, and even Replace-
# mode imports.

ENHANCE_LIBRARY_DIR = os.path.join(LR_PKG_DIR, "library")


import re as _enh_re
import shutil as _enh_shutil


_ENH_SAFE_NAME_RE = _enh_re.compile(r"[^A-Za-z0-9_\-.]+")


def _enh_sanitise_name(name: str) -> str:
    """Strip everything except letters / digits / ``_-.`` so the name is
    safe to use as a directory basename on every OS we support. Empty
    or whitespace-only inputs return ``""`` so callers can reject them."""
    if not name:
        return ""
    safe = _ENH_SAFE_NAME_RE.sub("_", name.strip())
    safe = safe.strip("._-")
    return safe[:64]


def _enh_entry_dir(safe_name: str) -> str:
    """Absolute path of one library entry's folder. Caller is responsible
    for verifying the directory exists before reading from it."""
    return os.path.join(ENHANCE_LIBRARY_DIR, safe_name)


def ensure_enhance_library_dir() -> None:
    """Lazy-create the library root. Called from every list/save/load/
    delete entry point so the first save on a fresh install just works
    without a one-time bootstrap step."""
    os.makedirs(ENHANCE_LIBRARY_DIR, exist_ok=True)


# Files we SAVE from the live workspace into a library entry. Each tuple
# is ``(absolute_source_path, basename_inside_entry, required)``. Required
# files trigger a hard error when missing; optional ones are skipped
# silently — saving still succeeds because the bundle has the must-have
# pieces (Action_correlated.c + manifest + export zip).
def _enh_save_manifest() -> list[tuple[str, str, bool]]:
    """Return the list of (src_path, dst_basename, required) tuples for
    the save operation. Computed lazily so the constants above can move
    without a stale snapshot here."""
    return [
        (ACTION_FILE,             "Action.c",                   True),
        (ACTION_CORRELATED_FILE,  "Action_correlated.c",        True),
        (LR_MANIFEST_FILE,        "loadrunner.manifest.json",   True),
        (LR_EXPORT_ZIP,           "loadrunner_export.zip",      True),
        (ACTION_DIFF_FILE,        "action_changes.diff",        False),
        (ACTION_FILTERED_FILE,    "Action.filtered.c",          False),
        (CANDIDATES_FILE,         "candidates.json",            False),
        (ALLOWED_VARS_FILE,       "allowed_vars.json",          False),
        (DOMAIN_FILTER_FILE,      "domain_filter.json",         False),
        (HOST_CATALOG_FILE,       "host_catalog.json",          False),
        (PARSED_ACTION_FILE,      "parsed_action.json",         False),
        (SNAPSHOTS_ZIP,           "snapshots.zip",              False),
        (LR_STATE_FILE,           "state.snapshot.json",        False),
    ]


def enhance_library_save(name: str, description: str = "") -> dict:
    """Snapshot the current Enhance workspace into a library entry.

    Returns ``{ok, name, path, meta}`` on success, or
    ``{ok: False, error: str}`` on failure. Refuses to save when:

    * ``name`` is empty / unsafe after sanitisation.
    * Any required file is missing — typically means the user didn't
      finish Stage 5 yet, so there's nothing meaningful to save.
    * An entry with the same sanitised name already exists. The caller
      must DELETE first or pick a different name (matches the recorder
      library's atomic-promote semantics).

    The save is two-phase: copy everything into ``<entry>.tmp/`` first,
    then ``os.replace`` the .tmp to the final path. A crash mid-copy
    leaves the final path untouched, so the listing never shows a
    half-written entry.
    """
    safe = _enh_sanitise_name(name)
    if not safe:
        return {"ok": False, "error":
                "Library name must contain at least one letter, digit, "
                "'_' or '-' character."}

    ensure_enhance_library_dir()

    dest = _enh_entry_dir(safe)
    if os.path.exists(dest):
        return {"ok": False, "error":
                f"A library entry named '{safe}' already exists. Delete "
                f"it first or pick a different name."}

    # Verify required artefacts exist BEFORE we start copying — we don't
    # want a half-saved entry that's missing the export zip.
    manifest = _enh_save_manifest()
    missing_required = [dst for src, dst, required in manifest
                        if required and not os.path.isfile(src)]
    if missing_required:
        return {"ok": False, "error":
                f"Cannot save — finish the enhance pipeline first. "
                f"Missing required artefact(s): {', '.join(missing_required)}. "
                f"Stage 5 (Apply correlation + export zip) needs to be ok."}

    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        _enh_shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    # ── Copy every present artefact into the .tmp folder ──────────────
    file_count = 0
    size_bytes = 0
    try:
        for src, dst_base, _required in manifest:
            if not os.path.isfile(src):
                continue
            try:
                _enh_shutil.copy2(src, os.path.join(tmp, dst_base))
                size_bytes += os.path.getsize(src)
                file_count += 1
            except OSError as exc:
                # Best-effort: a single file lock shouldn't fail the
                # whole save. Required files were checked above so any
                # OSError here is on an OPTIONAL file — log but continue.
                pass

        # ── Build meta.json ───────────────────────────────────────────
        # Pull a few summary stats off the live state so the library
        # listing UI can render "12 transactions, 3 hosts" without
        # re-parsing the artefacts on every list call.
        live_state: dict = {}
        try:
            if os.path.isfile(LR_STATE_FILE):
                with open(LR_STATE_FILE, encoding="utf-8") as fh:
                    live_state = json.load(fh) or {}
        except Exception:
            live_state = {}

        meta = {
            "schema":         1,
            "name":           safe,
            "raw_name":       name,
            "description":    (description or "").strip()[:500],
            "saved_at":       stamp_now(),
            "file_count":     file_count,
            "size_bytes":     size_bytes,
            "action_lines":   int(live_state.get("action_lines", 0) or 0),
            "action_size":    int(live_state.get("action_size",  0) or 0),
            "snapshots_count": int(live_state.get("snapshots_count", 0) or 0),
        }

        # Try to lift transaction / host counts off the manifest so the
        # listing UI can show "12 tx / 3 hosts" without parsing
        # candidates / hosts on every list request.
        try:
            man_path = os.path.join(tmp, "loadrunner.manifest.json")
            if os.path.isfile(man_path):
                with open(man_path, encoding="utf-8") as fh:
                    man_doc = json.load(fh) or {}
                meta["transactions"] = int(
                    man_doc.get("transactions_count")
                    or len(man_doc.get("transactions") or [])
                    or 0)
                meta["correlations"] = int(
                    len(man_doc.get("correlations") or []) or 0)
                meta["headers"]      = int(
                    len(man_doc.get("injected_headers") or []) or 0)
        except Exception:
            pass

        try:
            host_path = os.path.join(tmp, "host_catalog.json")
            if os.path.isfile(host_path):
                with open(host_path, encoding="utf-8") as fh:
                    host_doc = json.load(fh) or {}
                hosts = host_doc.get("hosts") or []
                if isinstance(hosts, list):
                    meta["hosts"] = int(len(hosts))
        except Exception:
            pass

        with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)

        # ── Atomic-ish promote: rename .tmp -> final ─────────────────
        try:
            os.replace(tmp, dest)
        except OSError as exc:
            _enh_shutil.rmtree(tmp, ignore_errors=True)
            return {"ok": False,
                    "error": f"Save failed during promote: {exc}"}
        return {"ok": True, "name": safe, "path": dest, "meta": meta}
    except Exception as exc:
        _enh_shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": f"Save failed: {exc}"}


def enhance_library_list() -> list[dict]:
    """Return every saved entry, newest-first. Tolerates missing /
    corrupt ``meta.json`` on individual entries — those are still
    surfaced with the best info we can reconstruct from disk so the
    user never sees the library "disappear" because one save went
    sideways."""
    out: list[dict] = []
    if not os.path.isdir(ENHANCE_LIBRARY_DIR):
        return out
    for entry_name in os.listdir(ENHANCE_LIBRARY_DIR):
        entry = os.path.join(ENHANCE_LIBRARY_DIR, entry_name)
        if not os.path.isdir(entry):
            continue
        if entry_name.endswith(".tmp"):
            # Half-written save — clean it up so a future list call
            # doesn't keep showing a phantom entry.
            try:
                _enh_shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                pass
            continue
        meta_path = os.path.join(entry, "meta.json")
        meta: dict = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
            except Exception:
                meta = {}
        export_path = os.path.join(entry, "loadrunner_export.zip")
        try:
            export_size = (os.path.getsize(export_path)
                           if os.path.isfile(export_path) else 0)
        except OSError:
            export_size = 0
        out.append({
            "name":           entry_name,
            "description":    meta.get("description", "") or "",
            "saved_at":       meta.get("saved_at") or "",
            "file_count":     int(meta.get("file_count", 0) or 0),
            "size_bytes":     int(meta.get("size_bytes", export_size) or 0),
            "action_lines":   int(meta.get("action_lines", 0) or 0),
            "snapshots_count": int(meta.get("snapshots_count", 0) or 0),
            "transactions":   int(meta.get("transactions", 0) or 0),
            "correlations":   int(meta.get("correlations", 0) or 0),
            "headers":        int(meta.get("headers",      0) or 0),
            "hosts":          int(meta.get("hosts",        0) or 0),
            "has_export":     os.path.isfile(export_path),
        })
    out.sort(key=lambda e: e.get("saved_at") or "", reverse=True)
    return out


def enhance_library_load(name: str) -> dict:
    """Restore a saved entry into the live correlator workspace +
    outputs so the rest of the pipeline picks it up as if the user had
    just finished a fresh enhance run.

    Returns ``{ok, name, restored: [...], state: <restored state dict>}``
    on success, or ``{ok: False, error: str}`` on failure.

    The restore wipes the live workspace + outputs FIRST so a half-
    finished prior run can't leak state (e.g. a stale ``Action.c``
    from a different recording). Then every present artefact in the
    library entry is copied back to its canonical path, and finally
    ``state.snapshot.json`` is written back to ``state.json`` so the
    UI shows the original stage pills (validate ok / filter ok /
    stage1..5 ok)."""
    safe = _enh_sanitise_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid library name."}

    src_dir = _enh_entry_dir(safe)
    if not os.path.isdir(src_dir):
        return {"ok": False, "error":
                f"No library entry named '{safe}' found."}

    ensure_lr_dirs()

    # ── 1. Wipe the live workspace + outputs (but NOT the library) ─────
    # We're about to overwrite Action.c / Action_correlated.c /
    # snapshots.zip etc. The cleanest semantic is "this load is the
    # user's new starting point" — anything left behind from a prior
    # run would be confusing. The library folder is OUTSIDE these
    # paths so it's untouched.
    for d in (LR_WORKSPACE, LR_OUTPUTS):
        if os.path.isdir(d):
            for entry in os.listdir(d):
                fp = os.path.join(d, entry)
                try:
                    if os.path.isdir(fp):
                        _enh_shutil.rmtree(fp, ignore_errors=True)
                    else:
                        os.remove(fp)
                except OSError:
                    pass

    # Re-create the canonical sub-dirs after the wipe.
    ensure_lr_dirs()

    # ── 2. Copy artefacts back to their live paths ─────────────────────
    # The reverse of _enh_save_manifest. Each tuple is
    # (basename_inside_entry, absolute_destination, required-on-load).
    restore_map: list[tuple[str, str, bool]] = [
        ("Action.c",                  ACTION_FILE,             True),
        ("Action_correlated.c",       ACTION_CORRELATED_FILE,  True),
        ("loadrunner.manifest.json",  LR_MANIFEST_FILE,        True),
        ("loadrunner_export.zip",     LR_EXPORT_ZIP,           True),
        ("action_changes.diff",       ACTION_DIFF_FILE,        False),
        ("Action.filtered.c",         ACTION_FILTERED_FILE,    False),
        ("candidates.json",           CANDIDATES_FILE,         False),
        ("allowed_vars.json",         ALLOWED_VARS_FILE,       False),
        ("domain_filter.json",        DOMAIN_FILTER_FILE,      False),
        ("host_catalog.json",         HOST_CATALOG_FILE,       False),
        ("parsed_action.json",        PARSED_ACTION_FILE,      False),
        ("snapshots.zip",             SNAPSHOTS_ZIP,           False),
    ]
    restored: list[str] = []
    for base, dst, required in restore_map:
        src = os.path.join(src_dir, base)
        if not os.path.isfile(src):
            if required:
                return {"ok": False, "error":
                        f"Library entry '{safe}' is missing "
                        f"'{base}' — cannot restore. Re-save the "
                        f"entry from a complete enhance run."}
            continue
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            _enh_shutil.copy2(src, dst)
            restored.append(base)
        except OSError as exc:
            return {"ok": False, "error":
                    f"Could not restore '{base}': {exc}"}

    # If there's a snapshots.zip, also extract it so per-stage code
    # that walks SNAPSHOTS_DIR sees the same data the original run
    # had. We wrap in a try/except so a corrupt zip doesn't break
    # the whole load — Action.c + Action_correlated.c + manifest are
    # already in place and the stages can re-run if needed.
    snap_zip = os.path.join(src_dir, "snapshots.zip")
    if os.path.isfile(snap_zip):
        try:
            import zipfile as _enh_zf
            with _enh_zf.ZipFile(snap_zip) as zf:
                zf.extractall(SNAPSHOTS_DIR)
        except Exception:
            pass

    # ── 3. Restore the state snapshot ──────────────────────────────────
    # If the entry has state.snapshot.json, write it back as the live
    # state.json so the UI's stage pills, filter status, and execution
    # log all match what the user saw at save time. If it's missing
    # (older entry / corrupted), synthesise a "stages all ok" state.
    state_doc: dict = {}
    state_snap = os.path.join(src_dir, "state.snapshot.json")
    if os.path.isfile(state_snap):
        try:
            with open(state_snap, encoding="utf-8") as fh:
                state_doc = json.load(fh) or {}
        except Exception:
            state_doc = {}
    if not state_doc:
        # Synthesise — set every stage to ok with a "loaded from
        # library" message so the user can see where the state came
        # from. action_lines / sizes are best-effort from disk.
        try:
            with open(ACTION_FILE, encoding="utf-8", errors="replace") as fh:
                action_text = fh.read()
            action_size = len(action_text)
            action_lines = action_text.count("\n") + 1
        except OSError:
            action_size = 0
            action_lines = 0
        state_doc = default_lr_state()
        state_doc["action_uploaded"] = True
        state_doc["action_size"]  = action_size
        state_doc["action_lines"] = action_lines
        for sid in STAGE_IDS:
            state_doc.setdefault("stages", {})[sid] = {
                "status":  "ok",
                "message": f"Loaded from Enhance library entry '{safe}'.",
                "ts":      stamp_now(),
            }
    # Always stamp the source so the UI banner can say "Loaded from
    # library at <ts>" instead of the generic "validate ok".
    state_doc["action_source"]    = "enhance_library"
    state_doc["snapshots_source"] = "enhance_library"
    state_doc["loaded_from_library"] = safe

    tmp = LR_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state_doc, fh, indent=2)
    os.replace(tmp, LR_STATE_FILE)

    return {"ok": True, "name": safe, "restored": restored,
            "state": state_doc}


def enhance_library_delete(name: str) -> dict:
    """Delete one library entry. Idempotent — returns ``ok=True`` even
    if the entry was already gone, so the UI doesn't have to second-
    guess a stale list."""
    safe = _enh_sanitise_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid library name."}
    dest = _enh_entry_dir(safe)
    if not os.path.exists(dest):
        return {"ok": True, "removed": False}
    try:
        _enh_shutil.rmtree(dest, ignore_errors=False)
        return {"ok": True, "removed": True}
    except OSError as exc:
        return {"ok": False, "error": f"Delete failed: {exc}"}
