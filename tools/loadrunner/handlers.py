"""HTTP request handlers for the LoadRunner pipeline.

This module is a thin layer between ``server.AppHandler`` and the LR pipeline
code. It owns all ``/lr/...`` URL routes and is the ONLY place that touches
the LR workspace directory directly from the web layer — pipeline stages
(stage1, stage2, …) only deal with reading/writing files and never see the
HTTP request.

Endpoints
---------
``GET  /lr/state``                      → returns ``state.json`` (or fresh default).
``GET  /lr/preview_action``             → first 200 lines of uploaded Action.c.
``GET  /lr/preview_correlated``         → first 600 lines of Action_correlated.c (post-Stage 5).
``GET  /lr/recommended_helpers``        → curated registry + the user's saved picks.
``GET  /lr/host_catalog``               → host catalog for the Filter stage UI.
``GET  /lr/filtered_urls``              → URLs surviving the host filter (per-call review).
``GET  /lr/snapshots_merged_summary``   → compact summary of snapshots_merged.json.
``GET  /lr/candidates``                 → Stage 3 candidate list for the UI table.
``GET  /lr/allowed_vars``               → previously-saved correlation picks.
``GET  /lr/manifest``                   → Stage 5 manifest (post-export).
``GET  /lr/export_download``            → streams the export zip with proper headers.
``POST /lr/upload_action``              → form-encoded ``action_text=...`` writes Action.c.
``POST /lr/upload_snapshots``           → raw ``application/zip`` body, unzipped into snapshots/.
``POST /lr/skip_snapshots``             → no body; marks the recording as intentionally absent.
``POST /lr/apply_filter``               → JSON ``{allow_hosts: [...]}``; rewrites Action.c.
``POST /lr/drop_urls``                  → JSON ``{urls_to_drop: [...]}``; per-URL pruning of the filtered Action.c.
``POST /lr/save_allowed_vars``          → JSON ``{selections: [...]}``; persists Stage 4 decisions.
``POST /lr/run_stage/<stage_id>``       → run one pipeline stage (``validate|filter|stage1|stage2|stage3|stage4|stage5``).
``POST /lr/reset``                      → wipe ``tools/loadrunner/workspace`` + ``outputs``.

Wiring
------
``server.AppHandler`` calls :func:`handle_get` / :func:`handle_post` with the
parsed URL path. Each returns ``True`` if it handled the request, ``False``
to let the existing Locust routes try.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import time
import traceback
import zipfile
from http import HTTPStatus
from typing import Callable
from urllib.parse import parse_qs

from .shared import (
    ACTION_CORRELATED_FILE,
    ACTION_DIFF_FILE,
    ACTION_FILE,
    ACTION_FILTERED_FILE,
    ALLOWED_VARS_FILE,
    CANDIDATES_FILE,
    DOMAIN_FILTER_FILE,
    HOST_CATALOG_FILE,
    LR_EXPORT_ZIP,
    LR_MANIFEST_FILE,
    LR_OUTPUTS,
    LR_STATE_FILE,
    LR_WORKSPACE,
    PARSED_ACTION_FILE,
    SNAPSHOTS_DIR,
    SNAPSHOTS_MERGED_FILE,
    SNAPSHOTS_SKIPPED_MARKER,
    SNAPSHOTS_ZIP,
    default_lr_state,
    ensure_lr_dirs,
    enhance_library_delete,
    enhance_library_list,
    enhance_library_load,
    enhance_library_save,
    snapshots_were_skipped,
    stamp_now,
)
from .steps import (
    stage0_5_filter_hosts,
    stage0_validate,
    stage1_preprocess_snapshots,
    stage2_parse_action,
    stage3_dependency_analysis,
    stage4_correlation_decision,
    stage5_apply,
)

# Map URL stage IDs → the module that owns each stage's run(). Keeping this
# dispatch table inline (instead of dynamic getattr) means a typo in a URL
# segment hits a clean 400 instead of an obscure AttributeError.
#
# Note on the "filter" stage: its actual work happens in
# ``POST /lr/apply_filter`` (because the UI sends the user's allow-list),
# but we ALSO register a no-arg ``run()``-style entrypoint here so the
# Validate-style "Run" button shorthand still works — invoking
# ``/lr/run_stage/filter`` simply (re)generates the catalog. Applying the
# allow-list requires the dedicated endpoint.
#
# Stage 4 is analogous: actual decisions land via /lr/save_allowed_vars,
# but the runner validates the file (and fails clean if the user hasn't
# saved yet) so Stage 5's prereq gate works the same way for it.
_STAGE_RUNNERS: dict[str, Callable[[], dict]] = {
    "validate": stage0_validate.run,
    "filter":   stage0_5_filter_hosts.catalog_hosts,
    "stage1":   stage1_preprocess_snapshots.run,
    "stage2":   stage2_parse_action.run,
    "stage3":   stage3_dependency_analysis.run,
    "stage4":   stage4_correlation_decision.run,
    "stage5":   stage5_apply.run,
}

# Each stage may only run after the listed prerequisites are "ok". Empty list
# means "no prereqs other than the file uploads checked separately". The
# handler enforces this before delegating to the stage so we never run
# analysis on missing inputs.
_STAGE_PREREQS: dict[str, list[str]] = {
    "validate": [],
    "filter":   ["validate"],
    "stage1":   ["validate", "filter"],
    "stage2":   ["validate", "filter"],
    "stage3":   ["stage1", "stage2"],
    "stage4":   ["stage3"],
    "stage5":   ["stage4"],
}


# ── State persistence ──────────────────────────────────────────────────────
# Cache the last successfully-parsed state so a transient read failure
# (Windows antivirus + os.replace + concurrent reader is the canonical
# trigger) doesn't bounce the UI back to "everything is pending" — that
# was the 2026-06-19 user report: "URL removal tab is getting
# disappeared and when I click reload browser it is appearing back".
# When read_lr_state() catches a JSONDecodeError or OSError, we now
# retry a few times AND fall back to the last good state we observed
# in this process before returning a fresh default.
_LR_STATE_LAST_GOOD: dict | None = None
_LR_STATE_READ_RETRIES = 3
_LR_STATE_READ_RETRY_DELAY = 0.025   # 25 ms between attempts


def read_lr_state() -> dict:
    """Return the LoadRunner pipeline state. Falls back to a fresh default
    when state.json is genuinely missing, but rides through transient
    read failures (mid-rename, antivirus lock, concurrent writer) by
    retrying briefly and caching the last good state in memory.

    The transient-failure path was the root cause of the URL-review
    panel disappearing intermittently after a successful
    ``/lr/drop_urls`` call: ``write_lr_state`` writes ``state.json.tmp``
    and ``os.replace``-s it, but on Windows an immediate concurrent
    read can briefly see an empty / mid-rename file. The old fallback
    returned ``default_lr_state()`` (every stage = pending), which the
    UI then read as "filter just got reset" and hid the URL panel.
    Retry + last-good caching turns that transient blip into a no-op.
    """
    global _LR_STATE_LAST_GOOD
    if not os.path.exists(LR_STATE_FILE):
        # Genuine first-visit case — no state has ever been written.
        # Don't poison the cache with a default; the next legitimate
        # write will populate it.
        return default_lr_state()
    last_exc: Exception | None = None
    for attempt in range(_LR_STATE_READ_RETRIES):
        try:
            with open(LR_STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
            _LR_STATE_LAST_GOOD = state
            return state
        except (json.JSONDecodeError, OSError) as exc:
            last_exc = exc
            # 25 ms is long enough for an os.replace to settle on
            # most filesystems but short enough that the retry is
            # invisible to the user (the surrounding HTTP request
            # will still respond well under 100 ms total).
            if attempt < _LR_STATE_READ_RETRIES - 1:
                time.sleep(_LR_STATE_READ_RETRY_DELAY)
        except Exception as exc:
            last_exc = exc
            break
    # All retries exhausted — prefer the last good state we cached
    # over a fresh default. Returning the default would tell the UI
    # "every stage is pending" and trigger downstream invalidation
    # (URL panel hides, filter selections wipe, etc.) when in reality
    # the writer is just mid-flight.
    if _LR_STATE_LAST_GOOD is not None:
        return _LR_STATE_LAST_GOOD
    # No cached state and we couldn't read disk — last resort.
    return default_lr_state()


# Audit log for full-state resets ─────────────────────────────────────────
# 2026-06-22 user report: "Pop-up appears after 2-3 min, page reloads,
# every stage card is back to pending and I have to re-upload Action.c."
# The only code paths that legitimately set ``action_uploaded=False`` are
# ``_handle_reset`` (explicit user click + window.confirm) and the very
# first init when no state.json exists yet. If ANY other write fires a
# pending → pristine transition, we want a paper trail to point the
# finger at the actual caller. We stamp the audit into state.json's
# ``reset_audit`` array AND emit a stderr line so the user can grab it
# from the dev console / server log next time they hit the issue.
LR_RESET_AUDIT_CAP = 20

def _capture_reset_audit(previous_state: dict | None, new_state: dict) -> dict | None:
    """If ``new_state`` is wiping a previously-populated ``state.json``
    (action_uploaded transitioning True → False), return an audit row.
    The caller stitches it into ``new_state['reset_audit']`` before we
    write to disk so the trail survives the very reset that produced
    it. Returns ``None`` when no transition is detected (i.e. ordinary
    write that doesn't downgrade the upload flag)."""
    if not isinstance(previous_state, dict):
        return None
    prev_uploaded = bool(previous_state.get("action_uploaded"))
    new_uploaded  = bool(new_state.get("action_uploaded"))
    if not (prev_uploaded and not new_uploaded):
        return None
    # Best-effort caller chain — skip our own frames so the row points
    # at the actual handler / endpoint that asked for the wipe.
    callers: list[str] = []
    try:
        frames = traceback.extract_stack()[:-1]
        for fr in frames[-8:]:
            callers.append(
                f"{os.path.basename(fr.filename)}:{fr.lineno} {fr.name}"
            )
    except Exception:
        callers = []
    return {
        "ts":            stamp_now(),
        "prev_action_size":  int(previous_state.get("action_size") or 0),
        "prev_snapshots":    int(previous_state.get("snapshots_count") or 0),
        "prev_stages_ok":    sum(
            1 for s in (previous_state.get("stages") or {}).values()
            if isinstance(s, dict) and s.get("status") == "ok"
        ),
        "callers":       callers,
    }


def write_lr_state(state: dict) -> None:
    """Persist state.json atomically (write to a temp file then rename).

    The atomic-rename pattern avoids torn writes; on Windows the
    rename can briefly contend with antivirus / search indexers, so
    ``read_lr_state`` knows to retry and fall back to its in-memory
    cache rather than returning a fresh default — see the
    ``_LR_STATE_LAST_GOOD`` block above.

    Side-effect: if this write is wiping a previously-populated
    workspace (``action_uploaded`` transitioning True → False) we
    snapshot the caller chain into ``state['reset_audit']`` BEFORE
    the atomic rename so the trail survives the very wipe that
    produced it. The cap (``LR_RESET_AUDIT_CAP``) bounds growth on a
    machine that hits the wipe repeatedly.
    """
    global _LR_STATE_LAST_GOOD
    ensure_lr_dirs()

    # Snapshot the previous state for wipe-detection.
    # Prefer the in-memory cache because every successful write
    # seeds it AND every successful read refreshes it. Falling back
    # to a fresh disk read here would re-open state.json while we
    # are also about to ``os.replace`` over it — on Windows that
    # second handle races with our own tmp-rename and surfaces as
    # PermissionError [WinError 5]. The cache is single-process so
    # this is safe; the only case where it lags is right after a
    # server restart, where missing one audit row is acceptable
    # (the on-disk state.json itself still reflects the prior data).
    previous: dict | None = (
        _LR_STATE_LAST_GOOD if isinstance(_LR_STATE_LAST_GOOD, dict) else None
    )
    if previous is None and os.path.exists(LR_STATE_FILE):
        try:
            with open(LR_STATE_FILE, "r", encoding="utf-8") as fh:
                _disk = json.load(fh)
            if isinstance(_disk, dict):
                previous = _disk
        except Exception:
            previous = None

    # Preserve any existing audit trail across non-wipe writes too —
    # otherwise a normal stage update after a recorded wipe would
    # silently drop the row and the user would lose the evidence.
    prior_audit: list[dict] = []
    if isinstance(previous, dict):
        prior_audit = list(previous.get("reset_audit") or [])

    audit_row = _capture_reset_audit(previous, state)
    if audit_row:
        history = (prior_audit + [audit_row])[-LR_RESET_AUDIT_CAP:]
        state["reset_audit"] = history
        try:
            sys.stderr.write(
                "[lr-state] WIPE detected — action_uploaded True→False. "
                f"prev_size={audit_row['prev_action_size']} "
                f"prev_stages_ok={audit_row['prev_stages_ok']} "
                f"callers={audit_row['callers']}\n"
            )
            sys.stderr.flush()
        except Exception:
            pass
    elif prior_audit and "reset_audit" not in state:
        # No new wipe, but the caller didn't carry the audit forward
        # explicitly. Inherit it so the trail persists across the
        # ordinary stage upserts that happen between wipes.
        state["reset_audit"] = prior_audit[-LR_RESET_AUDIT_CAP:]

    tmp = LR_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, LR_STATE_FILE)
    # Successful write → seed the read cache with the just-persisted
    # state so a same-tick read can serve the in-memory copy without
    # touching the filesystem at all (and is therefore immune to any
    # AV / indexer race).
    _LR_STATE_LAST_GOOD = state


def _append_log(state: dict, stage: str, level: str, msg: str) -> None:
    """Append one row to ``state['execution_log']`` and trim to the most recent
    50 entries so the file never grows unbounded."""
    state.setdefault("execution_log", []).append(
        {"ts": stamp_now(), "stage": stage, "level": level, "message": msg}
    )
    if len(state["execution_log"]) > 50:
        state["execution_log"] = state["execution_log"][-50:]


def _mark_stage(state: dict, stage_id: str, status: str, message: str = "") -> None:
    """Set the status of one stage (``pending`` | ``ok`` | ``error``) and stamp
    the change time."""
    state.setdefault("stages", {})[stage_id] = {
        "status":  status,
        "message": message,
        "ts":      stamp_now(),
    }


def _invalidate_downstream(state: dict, reason: str = "") -> None:
    """Reset every stage status to ``pending``. Called when the user
    re-uploads Action.c or snapshots — any prior stage result is now stale.
    Cheap insurance against showing the user a green "filter applied" badge
    that secretly belongs to the previous recording."""
    stages = state.setdefault("stages", {})
    for sid in list(stages.keys()):
        if stages[sid].get("status") == "ok":
            _mark_stage(state, sid, "pending", reason or "Upstream input changed — re-run.")
    # Clear the convenience flags that mirror the stages.
    state.pop("domain_filter_applied", None)
    state.pop("domain_filter_count",   None)


def _purge_pipeline_artifacts() -> None:
    """Remove every downstream artifact (filter files, merged JSON, parsed
    action, candidates, allowed vars, export zip, ...) without touching the
    user-uploaded Action.c / snapshots. Called from both upload handlers so
    stale outputs can't outlive the inputs that produced them.
    """
    artifacts = (
        DOMAIN_FILTER_FILE, HOST_CATALOG_FILE, ACTION_FILTERED_FILE,
        SNAPSHOTS_MERGED_FILE,
        PARSED_ACTION_FILE, CANDIDATES_FILE, ALLOWED_VARS_FILE,
        ACTION_CORRELATED_FILE, ACTION_DIFF_FILE, LR_MANIFEST_FILE,
        LR_EXPORT_ZIP,
    )
    for p in artifacts:
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            # Best-effort — non-fatal.
            pass


# ── Workspace allow-list policy ───────────────────────────────────────────
# Strict allow-list: the only files we extract from the uploaded zip are
# the ones the pipeline actually reads. Everything else is dropped before
# touching disk, because a real VuGen data/ folder can be hundreds of MB
# of debug logs, image responses, font files, page HTML, and recorder
# settings — none of which carry correlation evidence.
#
# Decision tree (case-insensitive, basename only):
#
#   ✅ t<N>.inf                                  manifest
#   ✅ t<N>_RequestHeader.txt                    request headers
#   ✅ t<N>_RequestBody.txt                      request body
#   ✅ t<N>_ResponseHeader.txt                   response headers
#   ✅ t<N>.<json|txt|xml|ndjson>                response body (correlation-friendly)
#   ✅ t<N>_<descriptive>.<json|txt|xml|ndjson>  response body (alt naming, e.g. t212_loadTradeInDetails.json)
#   ❌ snapshot_*.xml                            legacy format we no longer use
#   ❌ t<N>.<html|js|css|png|jpg|gif|avif|svg|webp|woff|woff2|ttf|eot|ico|otf|pdf|...>
#   ❌ lrc_debug_*.log / lrc_*.dat / *.ini       recorder internals
#   ❌ action.c / actions.c / globals.h / *.h    Action.c is uploaded separately
#   ❌ events*/...                               UI replay assets
#   ❌ http.db / RecordingLog.txt / etc.         opaque caches & logs
#
# The category each drop falls into is returned so the upload response
# can show a tidy breakdown (e.g. "skipped 612 binary, 89 logs, 158
# legacy XML").
_INF_NAME_FULL_RE     = re.compile(r"^t(\d+)\.inf$", re.IGNORECASE)
_REQ_HDR_FULL_RE      = re.compile(r"^t(\d+)_RequestHeader\.txt$",  re.IGNORECASE)
_REQ_BODY_FULL_RE     = re.compile(r"^t(\d+)_RequestBody\.txt$",    re.IGNORECASE)
_RESP_HDR_FULL_RE     = re.compile(r"^t(\d+)_ResponseHeader\.txt$", re.IGNORECASE)
# Response body shapes: ``t<N>.<ext>`` and ``t<N>_<anything>.<ext>`` where
# the ext is one of the correlation-friendly text formats.
#
# 2026-06-19: ``html`` and ``htm`` were added after a user reported
# that VuGen's "Snapshot → Recording" panel was showing empty
# Path/Start-Time/Response-Time for every transaction whose response
# was an HTML page (login, redirect, error pages, full-page renders).
# Root cause: ``_classify_zip_entry`` was dropping ``t<N>_<...>.html``
# files as ``page_asset`` before they reached the snapshot path, so
# the manifest's ``Body=t<N>_<name>.html`` reference resolved to a
# 404 at IDE-load time. We now keep them. Stage 1 still skips HTML
# bodies for correlation analysis (Content-Type filter), so this
# only adds disk usage at export time, not analysis cost.
_KEEPABLE_BODY_EXTS   = ("json", "txt", "xml", "ndjson", "form", "html", "htm")
# The descriptive segment between the ``t<N>_`` prefix and the final
# extension can contain dots (e.g. ``t14_en.translation.json``,
# ``t212_player.min.js.html`` — though the latter is not keepable). We
# anchor the FINAL extension and let the middle be anything that doesn't
# itself end the filename. The ``.<ext>$`` at the end is what's enforced.
_BODY_FULL_RE         = re.compile(
    r"^t(\d+)(?:_.+)?\.(" + "|".join(_KEEPABLE_BODY_EXTS) + r")$",
    re.IGNORECASE,
)


def _classify_zip_entry(name: str) -> tuple[bool, str]:
    """Return ``(keep, category)`` for one zip entry.

    ``name`` is the entry's full path inside the zip (with forward
    slashes); we only inspect the basename for the keep decision. The
    category is a short, sortable label used in upload status messages.
    """
    base = name.rsplit("/", 1)[-1].lower()
    if not base:
        return False, "empty"

    # Subdirectory blocklist. VuGen stores entire mirror copies of the
    # captured traffic in two folders we never read:
    #   • events / events1 / …  — UI replay assets
    #   • http.db/              — raw resp_<N>_<N>.dat / rqst_<N>_<N>.dat
    #                             on-disk cache (despite the ``.db`` name
    #                             being a directory, not a SQLite file).
    parts = name.split("/")
    for p in parts[:-1]:
        pl = p.lower()
        if pl == "events" or (pl.startswith("events") and pl[6:].isdigit()):
            return False, "events_dir"
        if pl == "http.db":
            return False, "http_db_cache"

    if _INF_NAME_FULL_RE.match(base):
        return True, "manifest"
    if _REQ_HDR_FULL_RE.match(base):
        return True, "request_header"
    if _REQ_BODY_FULL_RE.match(base):
        return True, "request_body"
    if _RESP_HDR_FULL_RE.match(base):
        return True, "response_header"
    if _BODY_FULL_RE.match(base):
        return True, "response_body"
    # Recorder timing sidecar (lr_recorder.snapshot_writer._TIMING_SIDECAR_FILENAME).
    # Holds {snapshot_id, started_ts_ms, duration_ms} for every kept HAR entry so
    # Stage 1 can thread timing into snapshots_merged.json — which Stage 3's
    # concurrency detector then uses to identify parallel-burst windows
    # (web_concurrent_start/end candidates). Must be kept here or the entire
    # concurrent-call feature silently no-ops on real uploads (no timing → no
    # groups detected → no markers emitted).
    if base == "_timing.json":
        return True, "timing_sidecar"

    # ── Known noise categories, ordered by likely volume ────────────
    if base.startswith("snapshot_") and base.endswith(".xml"):
        return False, "legacy_xml"
    if base.startswith("lrc_debug") and base.endswith(".log"):
        return False, "debug_log"
    if base.startswith("lrc_") and base.endswith((".dat", ".ini", ".log")):
        return False, "recorder_settings"
    if base in {
        "action.c", "actions.c", "globals.h", "interfaces.h",
        "lrw_custom_body.h", "lrw_custom_body.c",
        "vuser_init.c", "vuser_end.c", "user.h",
        "websocketbuffer.h", "websocketcb.c",
        "ipaddress.ini", "hostnames.dat", "port_mapping.dat",
        "recordsets.inf", "record_summary_settings.ini",
        "recordinglog.txt", "codegenerationlog.txt",
        "cross_correlation_parameters.txt",
        "custom_body_variables.txt", "http.db",
        "vugen_modules_dump.txt", "web_persist_settings.dat",
        "web_proxy_settings.ini", "web_recording_summary.json",
    }:
        return False, "recorder_settings"
    if base.startswith("processes_dump") and base.endswith(".txt"):
        return False, "recorder_settings"
    if base.endswith(".cer") or base.endswith(".pem") or base.endswith(".crt"):
        # TLS certificates VuGen captured during handshakes. Not
        # correlation evidence and often dozens per recording.
        return False, "certificate"
    if base.endswith((
        # Image / video / font / archive — never correlation evidence.
        ".png", ".jpg", ".jpeg", ".gif", ".avif", ".svg", ".webp",
        ".ico", ".bmp", ".tif", ".tiff", ".mp4", ".webm", ".mp3",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".zip", ".gz", ".tar", ".rar", ".7z", ".pdf",
    )):
        return False, "binary_asset"
    if base.endswith((".html", ".htm", ".js", ".css", ".map")):
        # Page chrome / scripts / styles — stage 1 would drop them by
        # Content-Type anyway. Dropping at extract saves disk & I/O.
        return False, "page_asset"

    return False, "other"


# ── Zip extraction (safe + filtered) ──────────────────────────────────────
def _safe_extract_zip(zf: zipfile.ZipFile, dest: str) -> tuple[int, list[str], dict]:
    """Extract a zip while defending against path-traversal entries AND
    applying the workspace allow-list. Returns ``(extracted_count,
    skipped_unsafe, skipped_by_category)``:

      * ``extracted_count`` — entries written to disk.
      * ``skipped_unsafe``  — entries rejected because their resolved
        path escaped ``dest`` (path traversal). We only ever surface
        the count of these.
      * ``skipped_by_category`` — dict of ``{category: count}`` for
        entries the allow-list filter rejected, so the UI can render a
        "skipped N noise file(s)" summary that's actually informative.
    """
    dest_abs = os.path.abspath(dest)
    extracted = 0
    skipped_unsafe: list[str] = []
    skipped_by_category: dict[str, int] = {}
    for info in zf.infolist():
        # Normalize to forward slashes, strip drive letters, refuse absolute
        # paths, and finally check the resolved target stays under dest_abs.
        name = info.filename.replace("\\", "/").lstrip("/")
        if not name or name.endswith("/"):
            continue  # directory entries — created implicitly by file writes
        target = os.path.abspath(os.path.join(dest_abs, name))
        if not (target == dest_abs or target.startswith(dest_abs + os.sep)):
            skipped_unsafe.append(info.filename)
            continue
        # Allow-list filter — runs AFTER the path-traversal check so a
        # malicious entry never gets to influence the category histogram.
        keep, category = _classify_zip_entry(name)
        if not keep:
            skipped_by_category[category] = skipped_by_category.get(category, 0) + 1
            continue
        # Windows MAX_PATH safety. Default Windows API caps absolute
        # paths at 260 characters; VuGen occasionally encodes huge
        # base64 payloads as filenames (e.g. WebSocket-frame dumps) that
        # blow past it. Re-categorise rather than crashing the whole
        # extract. Leave a small margin for tools that read the file
        # later (e.g. parsed_action.json carries the path).
        if os.name == "nt" and len(target) > 250:
            skipped_by_category["path_too_long"] = (
                skipped_by_category.get("path_too_long", 0) + 1
            )
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
        except OSError:
            # Last-ditch defence — anything else that the OS rejects
            # (filesystem name policy, encoding issues, …) gets binned
            # under the same category so the run still completes.
            skipped_by_category["path_too_long"] = (
                skipped_by_category.get("path_too_long", 0) + 1
            )
            continue
        extracted += 1
    return extracted, skipped_unsafe, skipped_by_category


def _count_snapshot_xmls(root: str) -> int:
    """Walk ``root`` and count VuGen recorded transactions. Counts BOTH:

      * ``t<N>.inf`` manifests (the normal VuGen layout), and
      * orphan ``t<N>_RequestHeader.txt`` files — transactions whose
        VuGen build didn't emit an ``.inf`` (some recent builds skip
        the manifest entirely and rely on the convention alone).

    The function name is historical (this used to count snapshot XMLs).
    Returns the union so the UI badge stays accurate in both layouts."""
    inf_ids_by_dir:    dict[str, set[str]] = {}
    reqhdr_ids_by_dir: dict[str, set[str]] = {}
    inf_re    = re.compile(r"^t(\d+)\.inf$", re.IGNORECASE)
    reqhdr_re = re.compile(r"^t(\d+)_RequestHeader\.txt$", re.IGNORECASE)
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            mi = inf_re.match(f)
            if mi:
                inf_ids_by_dir.setdefault(dirpath, set()).add(mi.group(1))
                continue
            mh = reqhdr_re.match(f)
            if mh:
                reqhdr_ids_by_dir.setdefault(dirpath, set()).add(mh.group(1))
    n_inf    = sum(len(s) for s in inf_ids_by_dir.values())
    n_orphan = 0
    for d, ids in reqhdr_ids_by_dir.items():
        n_orphan += len(ids - inf_ids_by_dir.get(d, set()))
    return n_inf + n_orphan


# ── GET routes ─────────────────────────────────────────────────────────────
def _handle_state(send_json: Callable[[dict], None]) -> None:
    send_json(read_lr_state())


def _handle_preview_action(send_json: Callable[[dict, int], None]) -> None:
    """Return the first 200 lines of the uploaded Action.c for the UI preview.
    Returns ``ok: False`` if no file has been uploaded yet — the UI uses that
    to keep the preview card hidden."""
    if not os.path.exists(ACTION_FILE):
        send_json({"ok": False, "error": "No Action.c uploaded yet."})
        return
    try:
        with open(ACTION_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = []
            for i, line in enumerate(f):
                if i >= 200:
                    lines.append("... (truncated — preview shows first 200 lines)")
                    break
                lines.append(line.rstrip("\n"))
        send_json({"ok": True, "preview": "\n".join(lines), "lines": len(lines)})
    except Exception as exc:
        send_json({"ok": False, "error": f"Failed to read Action.c: {exc}"})


def _handle_transactions(send_json: Callable[..., None]) -> None:
    """Return the list of transactions discovered in the uploaded
    Action.c (the recorder auto-names them from click context). The
    UI uses this to render the rename table — one row per transaction
    with the auto-name on the left and an empty input on the right
    where the user types their preferred custom name. The user clicks
    ``Apply renames`` and the saved mapping flows through Stage 4 →
    Stage 5 where every paired ``lr_start_transaction`` /
    ``lr_end_transaction`` is rewritten atomically.

    Response shape::

        {
          "ok":           True,
          "transactions": [
            {"name": "T0_goto_shop_phones", "start_count": 1, "end_count": 1},
            {"name": "T1_click_iPhone",     "start_count": 1, "end_count": 1},
            ...
          ],
          "saved_renames": {"T0_goto_shop_phones": "BL01_HomePage", ...},
        }

    ``saved_renames`` reflects the user's previously-saved mapping
    (from ``allowed_vars.json``) so the rename UI can re-populate
    the input fields on page reload.
    """
    from .steps.stage5_transaction_rename import collect_transactions
    if not os.path.exists(ACTION_FILE):
        send_json({"ok": False, "error": "No Action.c uploaded yet."})
        return
    try:
        with open(ACTION_FILE, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        transactions = collect_transactions(text)
    except OSError as exc:
        send_json({"ok": False, "error": f"Failed to read Action.c: {exc}"})
        return

    saved_renames: dict[str, str] = {}
    if os.path.exists(ALLOWED_VARS_FILE):
        try:
            with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
                prev = json.load(f)
            raw = prev.get("transaction_renames") or {}
            if isinstance(raw, dict):
                saved_renames = {
                    str(k): str(v) for k, v in raw.items()
                    if isinstance(v, str) and v.strip()
                }
        except (OSError, json.JSONDecodeError):
            saved_renames = {}

    send_json({
        "ok":            True,
        "transactions":  transactions,
        "saved_renames": saved_renames,
    })


def _handle_save_transaction_renames(raw_body_text: str,
                                     send_json: Callable[..., None]) -> None:
    """Persist a ``{old_name: new_name}`` rename mapping into
    ``allowed_vars.json``. Stage 5 picks it up on the next run and
    rewrites every paired ``lr_start_transaction("OLD")`` /
    ``lr_end_transaction("OLD", ...)`` plus the recorder's banner
    comments. Validation (empty names, collisions, missing
    transactions) lives in ``stage5_transaction_rename.apply_renames``;
    this handler is purely a persistence shim so the UI can save the
    table without triggering a full Stage 5 run."""
    if not raw_body_text:
        send_json({"ok": False, "error": "Empty body."}, 400)
        return
    try:
        body = json.loads(raw_body_text)
    except json.JSONDecodeError as exc:
        send_json({"ok": False, "error": f"Bad JSON: {exc}"}, 400)
        return
    mapping_in = body.get("renames") or {}
    if not isinstance(mapping_in, dict):
        send_json({"ok": False, "error": "renames must be a JSON object"}, 400)
        return

    cleaned: dict[str, str] = {}
    for old, new in mapping_in.items():
        old_s = str(old or "").strip()
        new_s = str(new or "").strip()
        if old_s and new_s and old_s != new_s:
            cleaned[old_s] = new_s

    # Merge into existing allowed_vars.json (preserving every other
    # key — selections, parameters, helper picks, etc.)
    existing: dict = {}
    if os.path.exists(ALLOWED_VARS_FILE):
        try:
            with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
                existing = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            existing = {}
    if not isinstance(existing, dict):
        existing = {}
    if cleaned:
        existing["transaction_renames"] = cleaned
    else:
        existing.pop("transaction_renames", None)

    try:
        os.makedirs(os.path.dirname(ALLOWED_VARS_FILE), exist_ok=True)
        with open(ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
    except OSError as exc:
        send_json({"ok": False, "error": f"Persist failed: {exc}"}, 500)
        return

    send_json({
        "ok":      True,
        "saved":   cleaned,
        "message": (
            f"Saved {len(cleaned)} transaction rename(s). "
            "Re-run Stage 5 to apply them to Action.c."
            if cleaned else
            "Cleared all transaction renames."
        ),
    })


def _handle_recommended_helpers(send_json: Callable[..., None]) -> None:
    """Return the curated registry of recommended VuGen helpers so the
    Stage 4 UI can render the checklist without hard-coding the list
    in HTML/JS. Each entry includes the key, title, blurb, and target
    block ("Action" or "vuser_init") — the UI uses the target to
    show a small badge so users understand WHERE the helper lands.

    Also returns the user's previously-saved picks (read from
    allowed_vars.json) so refreshing the page restores the ticks."""
    from .steps.stage5_apply import RECOMMENDED_HELPERS
    helpers_public = [
        {"key": h["key"], "title": h["title"],
         "blurb": h["blurb"], "target": h["target"]}
        for h in RECOMMENDED_HELPERS
    ]
    picked: list[str] = []
    if os.path.exists(ALLOWED_VARS_FILE):
        try:
            with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
                prev = json.load(f)
            picked = [h for h in (prev.get("recommended_helpers") or [])
                      if isinstance(h, str)]
        except (OSError, json.JSONDecodeError):
            picked = []
    send_json({"ok": True, "helpers": helpers_public, "picked": picked})


def _handle_preview_correlated(send_json: Callable[..., None]) -> None:
    """Return the post-Stage-5 ``Action_correlated.c`` so the UI can show
    a "preview before download" pane.

    Sizing: VuGen scripts in our sample set top out around 5k lines
    (≈150 KiB). We allow up to 8k lines / 512 KiB before truncating so
    the entire correlated script is visible in one go for the common
    case. Beyond that, the user is expected to download the zip — but
    we still ship the start so they can see the structure.

    On top of the raw preview we attach a ``highlights`` array — one
    entry per inserted ``web_reg_save_param`` — listing the line
    number where the injection landed. The UI uses this to render
    "Jump to save #1 (line 1453)" links so the user can audit each
    injection without scrolling 4k lines manually.
    """
    if not os.path.exists(ACTION_CORRELATED_FILE):
        send_json(
            {"ok": False,
             "error": ("No correlated script yet — run Stage 5 (Build correlated "
                       "script) first.")},
            HTTPStatus.NOT_FOUND,
        )
        return

    PREVIEW_LINE_LIMIT  = 8000
    PREVIEW_BYTE_LIMIT  = 512 * 1024
    try:
        with open(ACTION_CORRELATED_FILE, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        total_bytes = len(text.encode("utf-8", errors="replace"))
        all_lines   = text.splitlines()
        total_lines = len(all_lines)
        truncated   = False
        if total_lines > PREVIEW_LINE_LIMIT:
            shown = all_lines[:PREVIEW_LINE_LIMIT]
            shown.append(f"... (truncated — preview shows first {PREVIEW_LINE_LIMIT:,} of "
                         f"{total_lines:,} lines; download the zip for the full script)")
            truncated = True
        else:
            shown = all_lines
        body = "\n".join(shown)
        if len(body.encode("utf-8", errors="replace")) > PREVIEW_BYTE_LIMIT:
            body = body.encode("utf-8", errors="replace")[:PREVIEW_BYTE_LIMIT].decode(
                "utf-8", errors="replace"
            ) + "\n... (truncated — preview body capped at 512 KiB)"
            truncated = True

        # ── Build the "highlights" map ─────────────────────────────
        # One entry per ``web_reg_save_param[_json]`` line in the
        # preview + one entry per {paramName} substitution whose name
        # matches an actually-injected var. The UI renders these as
        # jump chips so the reviewer can audit each injection without
        # scrolling.
        #
        # We consult the Stage 5 manifest (if present) to learn the
        # set of variable names we ourselves inserted. That filters
        # out VuGen's own ``{WebSocketSend0}``, ``{XID}``, etc. — those
        # are legitimate uses of built-in VuGen parameters that have
        # nothing to do with our correlations.
        injected_names: set[str] = set()
        if os.path.exists(LR_MANIFEST_FILE):
            try:
                with open(LR_MANIFEST_FILE, "r", encoding="utf-8") as mf:
                    manifest = json.load(mf)
                # The Stage 5 manifest historically used several key
                # names for the same data; accept all of them so we
                # work across versions without a separate migration.
                for key in ("inserted", "inserted_vars", "vars",
                            "replacements"):
                    for v in (manifest.get(key) or []):
                        if isinstance(v, dict) and v.get("name"):
                            injected_names.add(v["name"])
                # Rolling chains now emit one slot per producer (param_names),
                # plus retain a back-compat base ``param_name``. Pull both
                # so the preview highlights ``{p_authorization_1}``,
                # ``{p_authorization_2}``, etc. as legitimate param uses
                # instead of dropping them as VuGen built-ins.
                for rc in (manifest.get("rolling_chains") or []):
                    if not isinstance(rc, dict):
                        continue
                    if rc.get("param_name"):
                        injected_names.add(rc["param_name"])
                    for n in (rc.get("param_names") or []):
                        if isinstance(n, str) and n:
                            injected_names.add(n)
            except (OSError, json.JSONDecodeError):
                pass   # Highlights are best-effort; don't fail the preview.

        highlights: list[dict] = []
        save_pat = re.compile(r"\bweb_reg_save_param(_json|_ex)?\s*\(", re.IGNORECASE)
        for lineno, line in enumerate(shown, start=1):
            if not save_pat.search(line):
                continue
            # VuGen prints multi-line save calls — the parameter name
            # sits a few lines below the opening ``(``. Peek up to 4
            # lines ahead for the first quoted identifier.
            param_name = None
            for ahead in shown[lineno - 1: lineno - 1 + 5]:
                m = re.search(r"\"([A-Za-z_]\w*)\"", ahead)
                if m:
                    param_name = m.group(1)
                    break
            highlights.append({
                "line":  lineno,
                "name":  param_name,
                "kind":  "save_param",
                "label": line.strip()[:80],
            })

        # Param substitutions — filtered to our injected names only,
        # so we don't spam the chip bar with VuGen built-ins. Capped
        # at 80 entries in the unlikely event of a very dense rewrite.
        use_count = 0
        for lineno, line in enumerate(shown, start=1):
            if use_count >= 80:
                break
            for m in re.finditer(r"\{([A-Za-z_]\w*)\}", line):
                nm = m.group(1)
                if injected_names and nm not in injected_names:
                    continue   # ignore {WebSocketSend0} etc.
                highlights.append({
                    "line":  lineno,
                    "name":  nm,
                    "kind":  "param_use",
                    "label": line.strip()[:80],
                })
                use_count += 1
                if use_count >= 80:
                    break

        send_json({
            "ok":          True,
            "preview":     body,
            "line_count":  min(total_lines, PREVIEW_LINE_LIMIT),
            "total_lines": total_lines,
            "size_bytes":  total_bytes,
            "truncated":   truncated,
            "highlights":  highlights,
        })
    except OSError as exc:
        send_json(
            {"ok": False, "error": f"Failed to read Action_correlated.c: {exc}"},
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )


# ── POST routes ────────────────────────────────────────────────────────────
def _parse_library_body(raw_body_text: str) -> tuple[str, str]:
    """Pull ``name`` + ``description`` out of a JSON or form-encoded
    body. Returns ``(name, description)`` — either may be ``""`` when
    absent. Used by both ``/lr/library/save`` and the load/delete
    routes that take a single ``name`` field."""
    name = ""
    description = ""
    raw = (raw_body_text or "").strip()
    if not raw:
        return name, description
    if raw.startswith("{"):
        try:
            doc = json.loads(raw)
            if isinstance(doc, dict):
                name = (doc.get("name") or "").strip()
                description = (doc.get("description") or "").strip()
        except Exception:
            pass
    else:
        # Form encoded — accept ``name=foo&description=bar``.
        try:
            qs = parse_qs(raw, keep_blank_values=True)
            name = (qs.get("name", [""])[0] or "").strip()
            description = (qs.get("description", [""])[0] or "").strip()
        except Exception:
            pass
    return name, description


def _handle_library_save(raw_body_text: str,
                         send_json: Callable[..., None]) -> None:
    """Snapshot the current Enhance run into a named library entry.

    Body fields:
      * ``name`` (required) — short label; sanitised to letters /
        digits / ``_-.`` only, capped at 64 chars.
      * ``description`` (optional) — free-text up to 500 chars.

    Returns the list of remaining entries on success so the UI can
    re-render the panel without a separate GET round-trip.

    Auto-promote to scenario-builder library
    ----------------------------------------
    Once the enhance entry is committed, we ALSO push the bundled
    ``loadrunner_export.zip`` through the LR Runner's import plumbing
    so the enhanced script appears as a fresh entry in the scenario
    builder's script picker. This matches the user's stated workflow
    ("we can use enhanced script and record scenario") — saving
    once makes the script available in BOTH places without an
    extra download → upload round-trip. The promotion is best-
    effort: a failure there does not roll back the enhance save (the
    user's library entry is the canonical artefact; the runner copy
    is a convenience).
    """
    name, description = _parse_library_body(raw_body_text)
    if not name:
        send_json({"ok": False, "error":
                   "Library name is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    result = enhance_library_save(name, description)
    if not result.get("ok"):
        send_json(result, HTTPStatus.BAD_REQUEST)
        return

    # ── Auto-promote: register the same export zip as a runner-
    # library script so it shows up in the scenario builder ────────
    promotion_info: dict = {"ok": False, "error": "skipped"}
    try:
        # Local import keeps the loadrunner package import-clean for
        # users who don't have the lr_runner package on their path
        # (some packaged tarballs ship loadrunner standalone). We
        # silently skip promotion in that case rather than failing
        # the whole save.
        from tools.lr_runner.steps.stage0_prepare import (
            import_zip_for_scenario_builder,
        )
        # The zip we just snapshotted lives at LR_EXPORT_ZIP — same
        # path the enhance save manifest copied from. Using the live
        # path (not the copy inside the library entry) lets the
        # scenario builder resolve back to the active workspace's
        # export when the user iterates and re-promotes.
        promotion_info = import_zip_for_scenario_builder(
            LR_EXPORT_ZIP,
            name=result.get("name") or name,
            source="enhance_library",
        )
    except Exception as exc:
        # Auto-promote is opportunistic — log the reason in the
        # response so the UI can surface "Saved to library, but
        # could not register in scenario builder: …", and keep going.
        promotion_info = {"ok": False,
                          "error": f"promotion failed: {exc}"}

    send_json({
        **result,
        "entries":     enhance_library_list(),
        "promotion":   promotion_info,
    })


def _handle_library_list(send_json: Callable[..., None]) -> None:
    """List every saved Enhance entry, newest-first. Cheap — one
    ``listdir`` + one ``meta.json`` read per entry."""
    send_json({"ok": True, "entries": enhance_library_list()})


def _handle_library_load(raw_body_text: str,
                         send_json: Callable[..., None]) -> None:
    """Restore a saved entry into the live workspace + outputs. The
    response includes the restored state.json so the UI can refresh
    without a separate ``/lr/state`` round-trip."""
    name, _desc = _parse_library_body(raw_body_text)
    if not name:
        send_json({"ok": False, "error":
                   "Library name is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    result = enhance_library_load(name)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
    send_json(result, status)


def _handle_library_delete(raw_body_text: str,
                           send_json: Callable[..., None]) -> None:
    """Delete one saved entry. Idempotent — deleting a non-existent
    entry returns ``ok=True, removed=False`` so the UI's optimistic
    refresh is always safe."""
    name, _desc = _parse_library_body(raw_body_text)
    if not name:
        send_json({"ok": False, "error":
                   "Library name is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    result = enhance_library_delete(name)
    if not result.get("ok"):
        send_json(result, HTTPStatus.BAD_REQUEST)
        return
    send_json({**result, "entries": enhance_library_list()})


def _handle_recorder_freshness(send_json: Callable[[dict], None]) -> None:
    """Tell the UI whether the LR Recorder has a NEWER Action.c than
    the one currently sitting in the correlator workspace.

    Used by the Enhance page to show an unobtrusive banner — "A newer
    recording is available — click to load" — so the user doesn't have
    to remember to click "Use last recording" by hand after every
    capture. The previous behaviour (manual click only) was the root
    cause of the user-reported bug "recording is completed but script
    is not getting auto updated in enhance".

    Response shape::

        {
            "ok": True,
            "recorder_present": bool,        # recorder package installed?
            "recorder_action_c": str | None, # absolute path or null
            "recorder_mtime":   float|null,  # epoch seconds
            "recorder_size":    int,         # bytes
            "correlator_mtime": float|null,
            "correlator_size":  int,
            "newer_available":  bool,        # the headline flag
            "reason":           str,         # human-friendly summary
        }

    ``newer_available`` is True iff:
      * the recorder has an Action.c on disk, AND
      * the correlator either has no Action.c yet, OR
      * the correlator's Action.c mtime is at least 2 seconds older
        than the recorder's (the 2-second floor avoids false positives
        from clock skew / FAT timestamp granularity on Windows).

    Cheap to call (two ``stat`` syscalls) so the UI can poll it on
    page load and after each recorder action without measurable cost.
    """
    out: dict = {
        "ok":                True,
        "recorder_present":  False,
        "recorder_action_c": None,
        "recorder_mtime":    None,
        "recorder_size":     0,
        "correlator_mtime":  None,
        "correlator_size":   0,
        "newer_available":   False,
        "reason":            "",
    }

    try:
        from tools.lr_recorder.shared import LR_RECORDER_ACTION_C
    except Exception as exc:
        out["reason"] = (f"LR Recorder package not available "
                         f"({exc!r}); manual upload still works.")
        send_json(out)
        return

    out["recorder_present"]  = True
    out["recorder_action_c"] = LR_RECORDER_ACTION_C

    try:
        rec_st = os.stat(LR_RECORDER_ACTION_C)
        out["recorder_mtime"] = rec_st.st_mtime
        out["recorder_size"]  = rec_st.st_size
    except OSError:
        out["reason"] = ("No recording on disk yet. Open the LR "
                         "Recorder, run a flow, then come back.")
        send_json(out)
        return

    try:
        cor_st = os.stat(ACTION_FILE)
        out["correlator_mtime"] = cor_st.st_mtime
        out["correlator_size"]  = cor_st.st_size
    except OSError:
        # No Action.c uploaded to the correlator yet → the recorder
        # one IS the newest. Surface that affirmatively.
        out["newer_available"] = True
        out["reason"] = ("Recorder has an Action.c but the correlator "
                         "has none yet — click to load.")
        send_json(out)
        return

    rec_m = out["recorder_mtime"] or 0.0
    cor_m = out["correlator_mtime"] or 0.0
    # 2-second floor: FAT timestamps round to even seconds, and clock
    # skew between a quick rec→enhance hop can briefly inverted-look
    # newer-on-correlator. The 2s tolerance avoids the false-positive
    # banner without missing a real recapture.
    if rec_m > cor_m + 2.0:
        out["newer_available"] = True
        out["reason"] = ("Recorder Action.c is newer than the one "
                         "currently in Enhance — click to load.")
    else:
        out["reason"] = ("Correlator Action.c is up to date with the "
                         "recorder.")

    send_json(out)


def _handle_use_last_recording(send_json: Callable[[dict], None]) -> None:
    """One-click handoff from the LR Recorder into the LoadRunner
    correlator workspace.

    Reads the recorder's most-recent outputs from
    ``tools/lr_recorder/workspace/outputs/`` and copies them into
    THIS tool's workspace as if the user had manually clicked
    "Upload Action.c" + "Upload snapshots.zip". Specifically:

    * ``LR_RECORDER_ACTION_C`` → ``ACTION_FILE`` (correlator's
      ``workspace/Action.c``).
    * ``LR_RECORDER_SNAPSHOTS_ZIP`` → ``SNAPSHOTS_ZIP`` AND extracted
      into ``SNAPSHOTS_DIR``.
    * If the recording has no snapshots zip (e.g. user opted out of
      data capture), we still publish the Action.c and leave
      snapshots empty — same semantics as the user clicking "Skip
      snapshots".

    Why this exists
    ---------------
    Before this endpoint, every recorder→correlator handoff went
    through one of two paths:

    1. **Manual re-upload** — drag the .c file out of the recorder
       UI, drop it into the correlator UI. Two-step, error-prone.
    2. **LR Agent ``import_script(recorded)``** — works but only via
       LR Runner, not the standalone correlator.

    The standalone ``/tools/loadrunner`` page had no automatic way
    to ingest the latest recording. The user-reported bug "recording
    is completed but script is not getting auto updated in enhance"
    boils down to that gap. This endpoint closes it.

    Side effects mirror :func:`_handle_upload_action` +
    :func:`_handle_upload_snapshots`:
      * ``_purge_pipeline_artifacts`` so any stale filter / merged
        snapshots are gone.
      * ``_invalidate_downstream`` so every stage past Stage 0 is
        reset to pending.
      * Stage banner says "Loaded last recording …" so the UI
        clearly tells the user where the file came from.
    """
    # Late-import the recorder constants so a deploy that doesn't
    # ship the recorder package (Linux box without Playwright, say)
    # still imports loadrunner.handlers cleanly.
    try:
        from tools.lr_recorder.shared import (
            LR_RECORDER_ACTION_C,
            LR_RECORDER_SNAPSHOTS_ZIP,
            LR_RECORDER_OUTPUTS,
        )
    except Exception as exc:           # pragma: no cover — defensive
        send_json(
            {"ok": False,
             "error": f"LR Recorder package not available: {exc}. "
                      f"Use the standard 'Upload Action.c' flow instead."},
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )
        return

    # ── 1. Action.c must exist; that's the minimum viable handoff ──────
    if not os.path.isfile(LR_RECORDER_ACTION_C):
        send_json({
            "ok": False,
            "error": (
                "No recording on disk yet. Open the LR Recorder, "
                "complete a flow, and try again. (Looked under "
                f"{LR_RECORDER_OUTPUTS}.)"
            ),
        })
        return

    try:
        with open(LR_RECORDER_ACTION_C, "r", encoding="utf-8",
                  errors="replace") as fh:
            action_text = fh.read()
    except OSError as exc:
        send_json({
            "ok": False,
            "error": f"Could not read recorder Action.c: {exc!r}.",
        })
        return

    if not action_text.strip():
        send_json({
            "ok": False,
            "error": "Recorder Action.c is empty. Re-record the flow.",
        })
        return

    # ── 2. Persist Action.c on the correlator side ─────────────────────
    ensure_lr_dirs()
    with open(ACTION_FILE, "w", encoding="utf-8") as f:
        f.write(action_text)
    _purge_pipeline_artifacts()
    state = read_lr_state()
    state["action_uploaded"] = True
    state["action_size"]     = len(action_text)
    state["action_lines"]    = action_text.count("\n") + 1
    # Stamp the source so the UI banner can render "Loaded from
    # recording at <ts>" instead of the generic "Action.c uploaded".
    state["action_source"]   = "recorder_handoff"

    # ── 3. Snapshots — copy the zip if present, else mark skipped ──────
    snapshots_count = 0
    snapshots_extracted = 0
    snapshots_warnings: list[str] = []
    snap_zip_size = 0
    if (os.path.isfile(LR_RECORDER_SNAPSHOTS_ZIP)
            and os.path.getsize(LR_RECORDER_SNAPSHOTS_ZIP) > 0):
        try:
            with open(LR_RECORDER_SNAPSHOTS_ZIP, "rb") as fh:
                snap_bytes = fh.read()
        except OSError as exc:
            snap_bytes = b""
            snapshots_warnings.append(
                f"Could not read recorder snapshots.zip: {exc!r}; "
                f"continuing with Action.c only.")

        if snap_bytes.startswith(b"PK\x03\x04") or snap_bytes.startswith(b"PK\x05\x06"):
            with open(SNAPSHOTS_ZIP, "wb") as f:
                f.write(snap_bytes)
            snap_zip_size = len(snap_bytes)

            if os.path.isdir(SNAPSHOTS_DIR):
                shutil.rmtree(SNAPSHOTS_DIR, ignore_errors=True)
            os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
            if os.path.exists(SNAPSHOTS_SKIPPED_MARKER):
                try:
                    os.remove(SNAPSHOTS_SKIPPED_MARKER)
                except OSError:
                    pass

            try:
                with zipfile.ZipFile(io.BytesIO(snap_bytes)) as zf:
                    snapshots_extracted, _skipped_unsafe, _by_cat = (
                        _safe_extract_zip(zf, SNAPSHOTS_DIR)
                    )
                snapshots_count = _count_snapshot_xmls(SNAPSHOTS_DIR)
            except zipfile.BadZipFile as exc:
                snapshots_warnings.append(
                    f"Recorder snapshots.zip is corrupt: {exc}. "
                    f"Action.c was still imported.")
            state["snapshots_uploaded"]  = True
            state["snapshots_skipped"]   = False
            state["snapshots_zip_size"]  = snap_zip_size
            state["snapshots_extracted"] = snapshots_extracted
            state["snapshots_count"]     = snapshots_count
            state["snapshots_source"]    = "recorder_handoff"
        else:
            snapshots_warnings.append(
                "Recorder snapshots.zip is not a valid zip; skipping. "
                "Action.c was still imported.")
    else:
        # Recording had no snapshots — equivalent to the user clicking
        # "Skip snapshots". We DO mirror that intent so downstream
        # stages don't keep waiting for them.
        try:
            with open(SNAPSHOTS_SKIPPED_MARKER, "w", encoding="utf-8") as f:
                f.write("skipped via recorder handoff")
        except OSError:
            pass
        state["snapshots_uploaded"] = False
        state["snapshots_skipped"]  = True
        state["snapshots_count"]    = 0
        state["snapshots_source"]   = "recorder_handoff_no_snapshots"

    # ── 4. Invalidate the rest of the pipeline + log + return ──────────
    _invalidate_downstream(state, reason="Loaded last recording.")
    msg_parts = [f"Loaded recorder Action.c "
                 f"({state['action_size']:,} bytes, "
                 f"{state['action_lines']:,} lines)"]
    if snapshots_count > 0:
        msg_parts.append(f"+ {snapshots_count} VuGen transaction(s) "
                         f"from snapshots.zip")
    elif snap_zip_size > 0:
        msg_parts.append("+ snapshots.zip (no .xml manifests detected)")
    else:
        msg_parts.append("(no snapshots — proceeding without them)")
    summary = ". ".join(msg_parts) + "."
    _append_log(state, "use_last_recording", "ok", summary)
    write_lr_state(state)

    send_json({
        "ok":          True,
        "message":     summary,
        "warnings":    snapshots_warnings,
        "size":        state["action_size"],
        "lines":       state["action_lines"],
        "snapshots":   {
            "zip_size":  snap_zip_size,
            "extracted": snapshots_extracted,
            "count":     snapshots_count,
            "skipped":   state.get("snapshots_skipped", False),
        },
    })


def _handle_upload_action(raw_body: str, send_json: Callable[[dict], None]) -> None:
    """Body is form-encoded with ``action_text=<entire Action.c content>``.
    Empty bodies are rejected so an accidental click doesn't wipe a previously
    uploaded script."""
    form = parse_qs(raw_body)
    text = form.get("action_text", [""])[0]
    if not text.strip():
        send_json({"ok": False, "error": "Empty Action.c body received."})
        return

    # Quick sanity: a real VuGen Action.c always contains "Action()" or
    # "vuser_init" plus at least one web_* call. Warn rather than fail so the
    # user can still proceed (they may have a stub during testing).
    warnings = []
    if "Action(" not in text and "vuser_init" not in text:
        warnings.append("File does not look like a VuGen Action.c (no Action() / vuser_init found).")
    if "web_url(" not in text and "web_custom_request(" not in text and "web_submit_data(" not in text:
        warnings.append("No web_url / web_custom_request / web_submit_data calls found — is this the right file?")

    ensure_lr_dirs()
    with open(ACTION_FILE, "w", encoding="utf-8") as f:
        f.write(text)
    # New Action.c invalidates the filter / merged-snapshots artifacts so
    # the next pipeline run starts clean. Cheap to regenerate; expensive to
    # debug a "why is my filter applied to a different recording" issue.
    _purge_pipeline_artifacts()

    # Update state: validate stage stays "pending" until the user clicks
    # "Validate inputs"; we only flag that the file is present.
    state = read_lr_state()
    state["action_uploaded"] = True
    state["action_size"]     = len(text)
    state["action_lines"]    = text.count("\n") + 1
    _invalidate_downstream(state, reason="Action.c re-uploaded.")
    _append_log(state, "upload_action", "ok",
                f"Uploaded Action.c ({state['action_size']:,} bytes, {state['action_lines']:,} lines)")
    write_lr_state(state)

    send_json({
        "ok":       True,
        "message":  f"Action.c uploaded ({state['action_size']:,} bytes, {state['action_lines']:,} lines).",
        "warnings": warnings,
        "size":     state["action_size"],
        "lines":    state["action_lines"],
    })


def _handle_upload_snapshots(raw_body: bytes, send_json: Callable[[dict], None]) -> None:
    """Body is the raw zip file. We:
       1. Persist the zip to ``tools/loadrunner/workspace/snapshots.zip`` (for
          reproducibility).
       2. Wipe any previous extracted ``snapshots/`` directory.
       3. Extract safely (path-traversal protection).
       4. Count ``snapshot_*.xml`` entries for the UI badge.
    """
    if not raw_body:
        send_json({"ok": False, "error": "Empty zip body received."})
        return

    # Sanity-check: zip files start with "PK\x03\x04". Reject obvious garbage
    # immediately so we don't waste time unzipping nonsense.
    if not raw_body.startswith(b"PK\x03\x04") and not raw_body.startswith(b"PK\x05\x06"):
        send_json({"ok": False, "error": "Uploaded file is not a valid zip archive (missing PK header)."})
        return

    ensure_lr_dirs()
    with open(SNAPSHOTS_ZIP, "wb") as f:
        f.write(raw_body)

    # Always start from a clean snapshots dir — re-uploading must NOT mix old
    # and new snapshot files (would corrupt the analysis later).
    if os.path.isdir(SNAPSHOTS_DIR):
        shutil.rmtree(SNAPSHOTS_DIR, ignore_errors=True)
    os.makedirs(SNAPSHOTS_DIR, exist_ok=True)

    # If the user had previously opted to skip the recording, this upload
    # supersedes that choice — drop the sentinel so downstream stages no
    # longer treat the empty dir as intentional.
    if os.path.exists(SNAPSHOTS_SKIPPED_MARKER):
        try:
            os.remove(SNAPSHOTS_SKIPPED_MARKER)
        except OSError:
            pass

    try:
        with zipfile.ZipFile(io.BytesIO(raw_body)) as zf:
            extracted, skipped_unsafe, skipped_by_category = (
                _safe_extract_zip(zf, SNAPSHOTS_DIR)
            )
    except zipfile.BadZipFile as exc:
        send_json({"ok": False, "error": f"Bad zip file: {exc}"})
        return
    except Exception as exc:
        send_json({"ok": False, "error": f"Failed to extract zip: {exc}"})
        return

    inf_count = _count_snapshot_xmls(SNAPSHOTS_DIR)
    total_filtered = sum(skipped_by_category.values())
    # Same invalidation argument as upload_action: any prior filter / merged
    # output was generated against the OLD recording set, so it must go.
    _purge_pipeline_artifacts()

    state = read_lr_state()
    state["snapshots_uploaded"]     = True
    state["snapshots_skipped"]      = False   # Explicit upload wins over a prior skip.
    state["snapshots_zip_size"]     = len(raw_body)
    state["snapshots_extracted"]    = extracted
    state["snapshots_count"]        = inf_count
    # Renamed from the historical (misleading) ``snapshots_skipped`` key —
    # this is the list of zip entries the *extractor* refused (path-traversal
    # attempts, MAX_PATH overflows, …). It is unrelated to the user's
    # "I want to skip the upload" choice tracked by ``snapshots_skipped``.
    state["snapshots_unsafe_entries"] = skipped_unsafe
    state["snapshots_filtered_out"] = total_filtered
    state["snapshots_filter_breakdown"] = skipped_by_category
    _invalidate_downstream(state, reason="snapshots.zip re-uploaded.")
    _append_log(
        state, "upload_snapshots", "ok",
        f"Uploaded VuGen data zip ({len(raw_body):,} bytes); extracted {extracted} useful file(s); "
        f"{inf_count} transaction(s) detected; filtered out {total_filtered} noise file(s).",
    )
    write_lr_state(state)

    warnings = []
    if skipped_unsafe:
        warnings.append(
            f"{len(skipped_unsafe)} entries were skipped because their paths "
            f"escape the snapshots dir."
        )
    if inf_count == 0:
        warnings.append(
            "No VuGen transactions found in the zip. Expected either "
            "``t<N>.inf`` manifests OR the granular per-request files "
            "(``t<N>_RequestHeader.txt`` + ``t<N>_ResponseHeader.txt`` + "
            "body files). Re-zip the recording's ``data/`` folder so those "
            "files are at the top of the archive."
        )

    # Build a friendly tail like "skipped 612 binary, 158 legacy XML, 89 logs".
    if skipped_by_category:
        pretty = {
            "manifest":         "manifest",
            "request_header":   "request header",
            "request_body":     "request body",
            "response_header":  "response header",
            "response_body":    "response body",
            "timing_sidecar":   "timing sidecar",
            "legacy_xml":       "legacy snapshot XML",
            "debug_log":        "debug log",
            "recorder_settings":"recorder setting",
            "binary_asset":     "binary asset",
            "page_asset":       "page asset (HTML/JS/CSS)",
            "certificate":      "captured TLS certificate",
            "events_dir":       "events/ asset",
            "http_db_cache":    "http.db/ cache entry",
            "path_too_long":    "filename too long for the filesystem",
            "other":            "unrecognised file",
            "empty":            "empty entry",
        }
        # Sort by count desc, drop zero counts.
        ranked = sorted(
            ((k, v) for k, v in skipped_by_category.items() if v > 0),
            key=lambda kv: -kv[1],
        )
        breakdown_str = ", ".join(f"{v:,} {pretty.get(k, k)}" for k, v in ranked[:6])
    else:
        breakdown_str = ""

    msg = (
        f"Extracted {extracted:,} useful file(s); "
        f"{inf_count:,} VuGen transaction(s) ready for analysis"
    )
    if total_filtered:
        msg += (
            f". Filtered out {total_filtered:,} noise file(s)"
            + (f" ({breakdown_str})" if breakdown_str else "")
            + "."
        )
    else:
        msg += "."

    send_json({
        "ok":            True,
        "message":       msg,
        "zip_size":      len(raw_body),
        "extracted":     extracted,
        "snapshots":     inf_count,
        "skipped":       len(skipped_unsafe),
        "filtered_out":  total_filtered,
        "filter_breakdown": skipped_by_category,
        "warnings":      warnings,
    })


def _handle_skip_snapshots(send_json: Callable[..., None]) -> None:
    """Mark the recording upload as intentionally skipped.

    Some teams want to run the pipeline before they have a recording —
    e.g. to apply manual ``web_add_header`` injections, or just to
    sanity-check Action.c parsing. Skipping unblocks the rest of the
    flow at the obvious cost: Stage 3 has no evidence to mine, so it
    will produce zero correlation candidates and zero missing-header
    suggestions.

    Side-effects:
      * Wipes any previously-extracted snapshots dir (re-purposes it
        as the sentinel location).
      * Drops the uploaded snapshots.zip if present.
      * Drops any downstream pipeline artifacts — the previous run is
        no longer reproducible against this empty input.
      * Creates ``SNAPSHOTS_SKIPPED_MARKER`` so Stage 0 / Stage 1 can
        distinguish "deliberately empty" from "user forgot to upload".
    """
    ensure_lr_dirs()

    # Clean slate: anything that was there before is now stale.
    if os.path.isdir(SNAPSHOTS_DIR):
        shutil.rmtree(SNAPSHOTS_DIR, ignore_errors=True)
    os.makedirs(SNAPSHOTS_DIR, exist_ok=True)
    if os.path.exists(SNAPSHOTS_ZIP):
        try:
            os.remove(SNAPSHOTS_ZIP)
        except OSError:
            pass

    # Plant the sentinel. Empty file — its presence is the signal.
    try:
        with open(SNAPSHOTS_SKIPPED_MARKER, "w", encoding="utf-8") as f:
            f.write("user opted to skip the VuGen recording upload\n")
    except OSError as exc:
        send_json(
            {"ok": False, "error": f"Failed to record skip choice: {exc}"},
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )
        return

    _purge_pipeline_artifacts()

    state = read_lr_state()
    state["snapshots_uploaded"]      = False
    state["snapshots_skipped"]       = True
    state["snapshots_zip_size"]      = 0
    state["snapshots_extracted"]     = 0
    state["snapshots_count"]         = 0
    state["snapshots_unsafe_entries"] = []
    state["snapshots_filtered_out"] = 0
    state["snapshots_filter_breakdown"] = {}
    _invalidate_downstream(
        state,
        reason="user chose to run without a VuGen recording.",
    )
    _append_log(
        state, "skip_snapshots", "ok",
        "User skipped the VuGen recording upload — pipeline will run with no correlation evidence.",
    )
    write_lr_state(state)

    send_json({
        "ok":      True,
        "skipped": True,
        "message": (
            "Recording skipped. The pipeline will run, but Stage 3 will produce zero "
            "correlation candidates and zero header suggestions (no evidence to compare "
            "Action.c against). Upload a VuGen data zip anytime to re-enable correlations."
        ),
    })


def _handle_host_catalog(send_json: Callable[..., None]) -> None:
    """Return the cached ``host_catalog.json`` (rebuild on demand if it's
    missing — saves the UI a separate "scan now" round-trip).

    Returns 404 with a helpful error if the inputs aren't uploaded yet — the
    UI uses that to keep the filter card collapsed until Validate has run.
    """
    if not os.path.exists(ACTION_FILE) or not os.path.isdir(SNAPSHOTS_DIR):
        send_json(
            {"ok": False, "error": "Upload Action.c and snapshots.zip before scanning hosts."},
            HTTPStatus.NOT_FOUND,
        )
        return
    # Build (or rebuild) the catalog. ``catalog_hosts`` is idempotent and
    # cheap — re-running on every GET keeps the catalog in sync with the
    # latest uploads without us having to invalidate caches manually.
    result = stage0_5_filter_hosts.catalog_hosts()
    if not result.get("ok"):
        send_json(result, HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    catalog = (result.get("details") or {}).get("catalog") or {}
    # If catalog isn't embedded in details (older code path), fall back to
    # reading the on-disk file so the endpoint is robust to future changes.
    if not catalog and os.path.exists(HOST_CATALOG_FILE):
        try:
            with open(HOST_CATALOG_FILE, "r", encoding="utf-8") as f:
                catalog = json.load(f)
        except Exception:
            catalog = {}
    # Pull the user's previously-saved selection (if any) so the UI can
    # restore the checkbox state on reload.
    selected: list[str] = []
    if os.path.exists(DOMAIN_FILTER_FILE):
        try:
            with open(DOMAIN_FILTER_FILE, "r", encoding="utf-8") as f:
                selected = list(json.load(f).get("allow_hosts") or [])
        except Exception:
            pass
    send_json({"ok": True, "catalog": catalog, "selected": selected})


def _handle_apply_filter(raw_body_text: str, send_json: Callable[..., None]) -> None:
    """Accept JSON ``{"allow_hosts": ["host1", "host2", ...]}`` and persist
    the filter. Marks the ``filter`` stage as ``ok`` in state.json on success
    — no separate ``/lr/run_stage/filter`` call is needed."""
    if not os.path.exists(ACTION_FILE):
        send_json(
            {"ok": False, "error": "Cannot apply filter: Action.c has not been uploaded."},
            HTTPStatus.CONFLICT,
        )
        return

    # Body should be JSON. Tolerate empty body → empty allow-list (the apply
    # step itself surfaces a warning rather than failing).
    allow_hosts: list[str] = []
    if raw_body_text.strip():
        try:
            doc = json.loads(raw_body_text)
        except Exception as exc:
            send_json({"ok": False, "error": f"Invalid JSON body: {exc}"},
                      HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(doc, dict):
            send_json({"ok": False, "error": "Body must be a JSON object with 'allow_hosts'."},
                      HTTPStatus.BAD_REQUEST)
            return
        raw_allow = doc.get("allow_hosts")
        if raw_allow is None:
            raw_allow = []
        if not isinstance(raw_allow, list):
            send_json({"ok": False, "error": "'allow_hosts' must be a list of strings."},
                      HTTPStatus.BAD_REQUEST)
            return
        allow_hosts = [str(h) for h in raw_allow]

    try:
        result = stage0_5_filter_hosts.apply_filter(allow_hosts)
    except Exception as exc:                                     # pragma: no cover
        send_json({"ok": False, "error": f"Filter failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    state = read_lr_state()
    if result.get("ok"):
        _mark_stage(state, "filter", "ok", result.get("message", "Filter applied."))
        _append_log(state, "filter", "ok", result.get("message", ""))
        # Re-applying invalidates downstream stages — flip them back to
        # pending so the UI nudges the user to re-run.
        for downstream in ("stage1", "stage2", "stage3", "stage4", "stage5"):
            stages = state.setdefault("stages", {})
            if stages.get(downstream, {}).get("status") == "ok":
                _mark_stage(state, downstream, "pending",
                            "Domain filter changed — re-run.")
        state["domain_filter_applied"] = True
        state["domain_filter_count"]   = len(set(allow_hosts))
        write_lr_state(state)
        send_json({"ok": True, **result})
    else:
        _mark_stage(state, "filter", "error", result.get("error", ""))
        _append_log(state, "filter", "error", result.get("error", ""))
        write_lr_state(state)
        send_json(result, HTTPStatus.BAD_REQUEST)


def _handle_filtered_urls(send_json: Callable[..., None]) -> None:
    """Return the per-URL review table for the UI: every web_* call that
    survived the host filter, with method/host/path/snapshot/blocked
    flags. 404 when the host filter hasn't been applied AND Action.c isn't
    uploaded; otherwise we list URLs from whichever source is current."""
    try:
        result = stage0_5_filter_hosts.list_filtered_urls()
    except Exception as exc:                                     # pragma: no cover
        send_json({"ok": False, "error": f"list_filtered_urls failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    if not result.get("ok"):
        send_json(result, HTTPStatus.NOT_FOUND)
        return
    send_json(result)


def _handle_drop_urls(raw_body_text: str,
                       send_json: Callable[..., None]) -> None:
    """Accept JSON ``{"urls_to_drop": [...], "snap_tokens_to_drop": [...]}``
    (both keys optional) and prune those calls from the filtered
    Action.c.

    The snap-token list is the PRIMARY handle for the per-URL review
    screen — one VuGen call has at most one Snapshot=... ref, so dropping
    by token cleanly separates calls that share the same URL literal
    (analytics/RUM beacons). The URL list is the fallback for calls
    without a snapshot ref.

    The block lists are persisted in ``domain_filter.json`` so the choice
    survives reload but is wiped on Action.c re-upload or pipeline reset.
    Downstream stages are invalidated automatically."""
    if not os.path.exists(DOMAIN_FILTER_FILE):
        send_json({"ok": False,
                   "error": "Apply the host filter first — no domain_filter.json yet."},
                  HTTPStatus.CONFLICT)
        return

    urls_to_drop:        list[str] = []
    snap_tokens_to_drop: list[str] = []
    if raw_body_text.strip():
        try:
            doc = json.loads(raw_body_text)
        except Exception as exc:
            send_json({"ok": False, "error": f"Invalid JSON: {exc}"},
                      HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(doc, dict):
            send_json({"ok": False,
                       "error": "Body must be a JSON object."},
                      HTTPStatus.BAD_REQUEST)
            return
        raw_urls   = doc.get("urls_to_drop")        or []
        raw_tokens = doc.get("snap_tokens_to_drop") or []
        if not isinstance(raw_urls, list):
            send_json({"ok": False,
                       "error": "'urls_to_drop' must be a list of strings."},
                      HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(raw_tokens, list):
            send_json({"ok": False,
                       "error": "'snap_tokens_to_drop' must be a list of strings."},
                      HTTPStatus.BAD_REQUEST)
            return
        urls_to_drop        = [str(u) for u in raw_urls]
        snap_tokens_to_drop = [str(t) for t in raw_tokens]

    if not urls_to_drop and not snap_tokens_to_drop:
        send_json({"ok": False,
                   "error": "Nothing to drop — supply 'urls_to_drop' or 'snap_tokens_to_drop'."},
                  HTTPStatus.BAD_REQUEST)
        return

    try:
        result = stage0_5_filter_hosts.apply_url_drops(
            urls_to_drop=urls_to_drop,
            snap_tokens_to_drop=snap_tokens_to_drop,
        )
    except Exception as exc:                                     # pragma: no cover
        send_json({"ok": False, "error": f"URL drop failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    state = read_lr_state()
    if result.get("ok"):
        _mark_stage(state, "filter", "ok",
                    result.get("message", "URL filter updated."))
        _append_log(state, "filter", "ok", result.get("message", ""))
        # Same downstream invalidation as apply_filter — any Stage 2+
        # output is now stale because Action.filtered.c has changed.
        for downstream in ("stage1", "stage2", "stage3", "stage4", "stage5"):
            stages = state.setdefault("stages", {})
            if stages.get(downstream, {}).get("status") == "ok":
                _mark_stage(state, downstream, "pending",
                            "URL filter changed — re-run.")
        write_lr_state(state)
        send_json({"ok": True, **result})
    else:
        _mark_stage(state, "filter", "error", result.get("error", ""))
        _append_log(state, "filter", "error", result.get("error", ""))
        write_lr_state(state)
        send_json(result, HTTPStatus.BAD_REQUEST)


def _handle_snapshots_summary(send_json: Callable[..., None]) -> None:
    """Return a compact, JSON-friendly summary of ``snapshots_merged.json``
    so the UI can render the Stage 1 result card without re-fetching the
    full file (which can be tens of MiB on real recordings).

    The summary preserves the parts the UI actually shows: counts, content-
    type histogram, the first kept-body preview (truncated), and the first
    few parse-error rows. The full file is still on disk for Stage 3."""
    if not os.path.exists(SNAPSHOTS_MERGED_FILE):
        send_json({"ok": False, "error": "snapshots_merged.json not generated yet."},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(SNAPSHOTS_MERGED_FILE, "r", encoding="utf-8") as f:
            merged = json.load(f)
    except Exception as exc:
        send_json({"ok": False, "error": f"Failed to read snapshots_merged.json: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    # Build a small preview record from the first kept snapshot. Same shape
    # as the one Stage 1 emits, but recomputed here so the UI can recover
    # even if state.json was lost.
    preview = None
    for r in merged.get("snapshots", []):
        if r.get("kept_body") and (r.get("response", {}).get("body") or "") != "":
            body = r["response"]["body"] or ""
            preview = {
                "snapshot_id":   r.get("snapshot_id"),
                "url":           r.get("request", {}).get("url"),
                "method":        r.get("request", {}).get("method"),
                "status_code":   r.get("response", {}).get("status_code"),
                "content_type":  r.get("response", {}).get("content_type"),
                "body_size":     r.get("response", {}).get("body_size"),
                "body_excerpt":  body[:800] + ("\n…(truncated)" if len(body) > 800 else ""),
            }
            break

    send_json({
        "ok":                     True,
        "schema":                 merged.get("schema"),
        "generated_at":           merged.get("generated_at"),
        "snapshot_count":         merged.get("snapshot_count", 0),
        "kept_body_count":        merged.get("kept_body_count", 0),
        "dropped_body_count":     merged.get("dropped_body_count", 0),
        "parse_errors":           merged.get("parse_errors", [])[:10],
        "parse_error_count":      len(merged.get("parse_errors", [])),
        "content_type_histogram": merged.get("content_type_histogram", {}),
        "preview":                preview,
    })


# ── Stage runner dispatcher ───────────────────────────────────────────────
def _missing_prereqs(state: dict, stage_id: str) -> list[str]:
    """Return prereq stage IDs that are not yet ``ok``. Empty list means we
    can run. Order is preserved so the error message mirrors STAGE_IDS."""
    prereqs = _STAGE_PREREQS.get(stage_id, [])
    stages  = state.get("stages", {})
    return [
        p for p in prereqs
        if (stages.get(p) or {}).get("status") != "ok"
    ]


def _input_files_ready() -> tuple[bool, str]:
    """Validate that the inputs Stage 0 / 1 need are physically on disk.
    Cheap pre-flight check so we don't even start running stage code when
    the user forgot the upload step."""
    if not os.path.exists(ACTION_FILE):
        return False, "Action.c has not been uploaded yet."
    if not os.path.isdir(SNAPSHOTS_DIR):
        return False, "snapshots/ has not been uploaded yet."
    return True, ""


def _run_stage(stage_id: str, send_json: Callable[..., None]) -> None:
    """Dispatch one stage by its URL ID. Enforces:
      • Stage exists in ``_STAGE_RUNNERS``.
      • Required input files are on disk.
      • All prerequisite stages are ``ok``.
      • Any exception inside the stage is captured, logged into state.json,
        and reported as a clean JSON error (never bubbles to the client as
        an HTML 500 traceback).
    On success, state.json's stage entry flips to ``ok`` and the response
    carries the stage's full result envelope so the UI can show details.
    """
    runner = _STAGE_RUNNERS.get(stage_id)
    if runner is None:
        send_json(
            {"ok": False, "error": f"Unknown stage id '{stage_id}'."},
            HTTPStatus.BAD_REQUEST,
        )
        return

    files_ok, files_err = _input_files_ready()
    if not files_ok:
        send_json({"ok": False, "error": files_err}, HTTPStatus.CONFLICT)
        return

    state = read_lr_state()
    missing = _missing_prereqs(state, stage_id)
    if missing:
        send_json(
            {
                "ok":      False,
                "error":   f"Stage '{stage_id}' needs prerequisite(s) {missing} to be ok first.",
                "missing": missing,
            },
            HTTPStatus.CONFLICT,
        )
        return

    started = time.monotonic()
    try:
        result = runner() or {}
    except Exception as exc:                                     # pragma: no cover
        # Defensive: a buggy stage should not 500 the server.
        tb = traceback.format_exc()
        _mark_stage(state, stage_id, "error", f"crash: {exc}")
        _append_log(state, stage_id, "error", f"unhandled exception: {exc}")
        write_lr_state(state)
        send_json(
            {"ok": False, "error": f"Stage '{stage_id}' crashed: {exc}", "traceback": tb},
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )
        return
    elapsed_ms = int((time.monotonic() - started) * 1000)

    # Normalise result shape — every stage is expected to return ok / error
    # but be defensive in case a future stage returns something odd.
    ok = bool(result.get("ok"))
    message = result.get("message") if ok else result.get("error", "Stage failed.")
    details = result.get("details", {}) or {}

    _mark_stage(state, stage_id, "ok" if ok else "error", message or "")
    _append_log(
        state,
        stage_id,
        "ok" if ok else "error",
        f"{stage_id} {'ok' if ok else 'failed'} in {elapsed_ms} ms — {message}",
    )
    write_lr_state(state)

    # ── Auto-sync the correlated Action.c into the LR Runner script
    # path after Stage 5 succeeds ─────────────────────────────────────
    # Why: when the user opens the pipeline (record → enhance → scenario),
    # Step 2's "Apply" runs Stage 5 against the correlator's own workspace
    # and produces ``LR_OUTPUTS/Action_correlated.c``. Without this sync,
    # the agent's LR Runner workspace still holds the ORIGINAL recorded
    # Action.c, so Step 3 (Scenario) and Step 4 (Execute) replay the
    # pre-correlation script and the user's stage-5 work is silently
    # ignored. The propose-mode flow had this gap; we close it here.
    #
    # The sync is best-effort. If the LR Runner isn't available, the
    # original script wasn't staged via the agent, or the re-import
    # itself errors, we DON'T fail the stage-5 response — the user
    # still has the correlated bundle to download. Any sync failure
    # is recorded as ``runner_sync`` in the details so the UI can
    # surface it.
    runner_sync_info: dict | None = None
    if ok and stage_id == "stage5":
        runner_sync_info = _sync_correlated_to_runner()
        if runner_sync_info is not None:
            details = dict(details)
            details["runner_sync"] = runner_sync_info

    payload = {
        "ok":         ok,
        "stage":      stage_id,
        "elapsed_ms": elapsed_ms,
        "message":    message if ok else None,
        "error":      None if ok else message,
        "details":    details,
    }
    send_json(payload, HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST)


def _sync_correlated_to_runner() -> dict | None:
    """Push the freshly written ``Action_correlated.c`` back into the
    LR Runner workspace so downstream pipeline steps (Scenario,
    Validate, Execute) see the corrected script.

    Returns one of three envelopes:
      * ``None``                          — LR Runner package not
                                            present or workspace is
                                            empty; nothing to sync.
      * ``{"ok": True,  ...}``            — sync succeeded; details
                                            carry a short summary the
                                            UI can show.
      * ``{"ok": False, "error": "..."}`` — sync was attempted but
                                            failed; the original
                                            stage-5 response still
                                            succeeds so the user can
                                            grab the correlated bundle
                                            manually.

    The actual heavy lifting reuses ``stage0_prepare.run(source=
    'last_correlated')`` — the exact same path the agent's
    ``enhance`` node uses in auto-apply mode. Centralising the logic
    means one re-import code path; we won't drift between the manual
    Apply button and the auto-apply pipeline.
    """
    # Bail early if the LR Runner package isn't importable on this
    # install (very rare but supported).
    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage0_prepare
    except Exception:
        return None

    # Bail if there isn't an existing imported script — the user
    # opened /tools/loadrunner directly, hand-uploaded an Action.c,
    # and never went through the pipeline. We don't want to "create"
    # an LR Runner workspace they didn't ask for.
    script_root = getattr(lrr_shared, "LR_RUNNER_SCRIPT_DIR", "")
    if not script_root or not os.path.isdir(script_root):
        return None
    populated = False
    for entry in os.listdir(script_root):
        if entry.startswith(".") or entry.lower() == "__pycache__":
            continue
        populated = True
        break
    if not populated:
        return None

    # Run the re-import. ``last_correlated`` source means "pull
    # tools/loadrunner/outputs/loadrunner_export.zip and unpack it
    # into the LR Runner workspace, renaming Action_correlated.c →
    # Action.c so the script directory matches the original layout".
    try:
        lrr_state = lrr_shared.load_state()
        res = stage0_prepare.run(lrr_state, source="last_correlated")
        lrr_shared.save_state(lrr_state)
    except Exception as exc:
        return {"ok": False,
                "error": f"Failed to re-import correlated script into "
                         f"LR Runner workspace: {type(exc).__name__}: {exc}"}
    if not res.get("ok"):
        return {"ok": False,
                "error": (res.get("error") or res.get("message")
                          or "Re-import failed with no error message.")}

    # ── Gap 6b: maintain ONE canonical script folder ─────────────────
    # The user explicitly asked: "maintain only 1 script you are
    # keeping recorded in one folder and just action.c in loadrunner.
    # it doesn't make any sense as scenario will pick raw not just
    # action.c file". So after the LR Runner re-import succeeds, we
    # also push the enhanced Action.c BACK into the recorder's
    # ``recorded_script/`` folder and rebuild ``recorded_script.zip``.
    # That folder is the one the recorder UI surfaces, and from the
    # user's POV is "the script". We archive the raw original alongside
    # so they can always diff or roll back.
    recorder_sync = _sync_correlated_to_recorder()
    out = {
        "ok":       True,
        "message":  "Correlated Action.c is now active in the LR Runner "
                    "script path (Scenario / Execute will use it).",
        "details":  {"reimport": res.get("message") or "",
                     "stage_used": "stage0_prepare(source=last_correlated)",
                     "recorder_sync": recorder_sync},
    }
    if recorder_sync.get("ok"):
        # Roll the recorder-sync summary into the headline so the UI
        # banner reflects BOTH workspaces in one sentence.
        out["message"] += (
            "  The recorder's ``recorded_script/`` folder was also "
            "updated so /tools/lr-recorder shows the enhanced script "
            "going forward."
        )
    return out


def _handle_sync_to_recorded(send_json: Callable[..., None]) -> None:
    """POST /lr/sync_to_recorded — re-run the "merge enhanced Action.c
    into the recorder's script folder" step on demand.

    The same sync also fires automatically when Stage 5 finishes, but
    users asked for an explicit button so they can:
      * re-merge after editing the correlated Action.c by hand,
      * re-merge if the auto-sync silently failed (locked files,
        antivirus, etc),
      * see a clear "done" confirmation instead of relying on the
        small banner inside the Stage 5 result panel.
    """
    if not os.path.exists(ACTION_CORRELATED_FILE):
        send_json({
            "ok":    False,
            "error": "No Action_correlated.c yet — run Stage 5 (Apply & "
                     "build export) first.",
        }, HTTPStatus.CONFLICT)
        return

    rec_sync   = _sync_correlated_to_recorder()
    lrr_sync   = _sync_correlated_to_runner_only()

    overall_ok = bool(rec_sync.get("ok")) or bool(
        (lrr_sync or {}).get("ok"))
    send_json({
        "ok":              overall_ok,
        "recorder_sync":   rec_sync,
        "runner_sync":     lrr_sync,
        # Convenience headline for the banner.
        "message": ("Enhanced Action.c merged into recorded script "
                    "folder + LR Runner workspace."
                    if overall_ok else
                    "Merge skipped — see details below."),
    })


def _sync_correlated_to_runner_only() -> dict | None:
    """Re-import the correlator's loadrunner_export.zip into the LR
    Runner workspace. Kept as a separate helper so the explicit
    "Merge" button can run it independently of the automatic Stage 5
    flow."""
    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage0_prepare
    except Exception:
        return None
    script_root = getattr(lrr_shared, "LR_RUNNER_SCRIPT_DIR", "")
    if not script_root or not os.path.isdir(script_root):
        return {"ok": False,
                "error": "No LR Runner workspace yet — upload a script "
                         "or run the pipeline first."}
    try:
        lrr_state = lrr_shared.load_state()
        res = stage0_prepare.run(lrr_state, source="last_correlated")
        lrr_shared.save_state(lrr_state)
    except Exception as exc:
        return {"ok": False,
                "error": f"{type(exc).__name__}: {exc}"}
    if not res.get("ok"):
        return {"ok": False,
                "error": res.get("error") or res.get("message")
                         or "stage0_prepare returned no detail."}
    return {"ok": True, "message": res.get("message") or "Re-imported."}


def _sync_correlated_to_recorder() -> dict:
    """Overwrite the recorder's canonical ``Action.c`` with the
    correlated version, archive the original raw copy, and rebuild
    ``recorded_script.zip`` so the recorder's UI / pipeline import
    paths see the enhanced script instead of the raw recording.

    Returns ``{"ok": bool, "message": str, "details": {...}}``. Never
    raises — callers treat a failure here as informational only (the
    canonical LR Runner sync above is the load-bearing one).
    """
    # Local-import to avoid a circular module load: the loadrunner
    # package imports lr_recorder shared on first call, but
    # tools.lr_recorder also imports tools.loadrunner at module-load
    # time for some helpers. Import inside the function side-steps
    # the ordering problem.
    try:
        from tools.loadrunner.shared import ACTION_CORRELATED_FILE
        from tools.lr_recorder.shared import (
            LR_RECORDER_SCRIPT_DIR,
            LR_RECORDER_ACTION_C,
            LR_RECORDER_BUNDLE_ZIP,
            retry_on_file_lock,
        )
        from tools.lr_recorder.vugen_packager import _zip_script_dir
    except Exception as exc:                                  # pragma: no cover
        return {"ok": False,
                "error": f"recorder package not importable: {exc}",
                "details": {}}

    if not os.path.isfile(ACTION_CORRELATED_FILE):
        return {"ok": False,
                "error": "Correlator did not produce Action_correlated.c",
                "details": {}}
    if not os.path.isdir(LR_RECORDER_SCRIPT_DIR):
        # No recorded script on disk → nothing to update. Common when
        # the user uploaded a script directly via /tools/loadrunner
        # without going through the recorder.
        return {"ok": False,
                "error": "No recorded_script/ folder on disk — recorder "
                         "was never used in this session.",
                "details": {"recorder_dir": LR_RECORDER_SCRIPT_DIR}}

    # Path to the live Action.c inside the canonical recorded folder.
    action_in_folder = os.path.join(LR_RECORDER_SCRIPT_DIR, "Action.c")

    # 1. Archive the raw original. We use a single ``.bak`` suffix
    #    (not a timestamped name) because the user wants ONE folder,
    #    not a graveyard of dated backups — but they DO want a way
    #    to roll back the very last enhancement. .bak survives the
    #    next enhancement (overwritten in place).
    archive_path = os.path.join(LR_RECORDER_SCRIPT_DIR,
                                "Action.original.c.bak")
    archive_msg = ""
    if os.path.isfile(action_in_folder):
        try:
            shutil.copy2(action_in_folder, archive_path)
            archive_msg = (
                f"Raw Action.c archived as Action.original.c.bak "
                f"({os.path.getsize(archive_path):,} bytes)."
            )
        except Exception as exc:
            archive_msg = f"Could not archive raw Action.c: {exc}"

    # 2. Overwrite the live Action.c with the correlated version.
    try:
        with open(ACTION_CORRELATED_FILE, "r", encoding="utf-8") as src:
            new_body = src.read()
        def _write_action() -> None:
            # Match the recorder's writer: CRLF + UTF-8. ``newline``
            # honours the in-text newlines (which are ``\n``) and
            # rewrites them. This pairs with the .usr's
            # ``Encoding=UTF-8`` so VuGen doesn't lock the file.
            with open(action_in_folder, "w",
                      encoding="utf-8", newline="\r\n") as fh:
                fh.write(new_body)
            try:
                os.chmod(action_in_folder, 0o644)
            except OSError:
                pass
        # Also keep the recorder-output convenience copy in sync —
        # that's the file Step 1's UI surfaces a download link for.
        def _write_outputs_copy() -> None:
            with open(LR_RECORDER_ACTION_C, "w",
                      encoding="utf-8", newline="\r\n") as fh:
                fh.write(new_body)
            try:
                os.chmod(LR_RECORDER_ACTION_C, 0o644)
            except OSError:
                pass
        retry_on_file_lock(_write_action)
        retry_on_file_lock(_write_outputs_copy)
    except Exception as exc:
        return {"ok": False,
                "error": f"Could not write enhanced Action.c into "
                         f"recorded_script/: {type(exc).__name__}: {exc}",
                "details": {"archive": archive_msg}}

    # 3. Rebuild recorded_script.zip so the pipeline's hand-off zip
    #    matches the on-disk folder. Without this, "Send to LR Agent"
    #    would ship the OLD raw zip even though the on-disk folder
    #    is enhanced.
    zip_info: dict = {}
    try:
        script_name = os.path.basename(LR_RECORDER_SCRIPT_DIR.rstrip(os.sep))
        zip_info = _zip_script_dir(
            LR_RECORDER_SCRIPT_DIR,
            LR_RECORDER_BUNDLE_ZIP,
            script_name=script_name,
        )
    except Exception as exc:
        # Non-fatal — the folder is updated, only the zip is stale.
        return {"ok": True,
                "message": "Action.c updated in recorded_script/ but the "
                           f"bundle zip rebuild failed: {exc}. "
                           "Re-run enhance or delete recorded_script.zip "
                           "to force a rebuild.",
                "details": {"archive": archive_msg,
                            "action_path": action_in_folder}}

    return {
        "ok":      True,
        "message": "recorded_script/Action.c overwritten with enhanced "
                   "version; bundle zip rebuilt.",
        "details": {
            "archive":     archive_msg,
            "action_path": action_in_folder,
            "zip_bytes":   zip_info.get("zip_bytes"),
        },
    }


def _handle_candidates(send_json: Callable[..., None]) -> None:
    """Return the full ``candidates.json`` so the Stage 4 table can render.

    Substring-overlap inner candidates are filtered OUT of the main
    ``candidates`` array and surfaced under a parallel
    ``substring_overlap_suppressions`` array. That fix addresses the
    2026-06-19 user report: ``deviceOfferIds = 9230591`` was showing
    up alongside ``id_2 = 9230791_9230591`` even though the short
    value is the trailing fragment of the long one (same producer,
    same response). Showing both as ticket-able candidates was
    misleading — the user could pick the inner one and end up with
    a doomed correlation that fails at replay because its left
    boundary was carved out of the outer's literal.

    The detector (``detect_substring_overlap_in_candidates``) is
    deliberately conservative: it only fires when the outer's full
    value appears verbatim inside the inner's source ``context``,
    so legitimately-distinct candidates that happen to share a
    substring (e.g. ``"orderId": "9230791_9230591"`` AND
    ``"productId": "9230591"`` from different JSON fields) are NOT
    suppressed.
    """
    if not os.path.exists(CANDIDATES_FILE):
        send_json({"ok": False,
                   "error": "candidates.json not generated yet — run Stage 3."},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(CANDIDATES_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception as exc:
        send_json({"ok": False, "error": f"Read failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    try:
        from .steps.stage4_correlation_decision import (
            detect_substring_overlap_in_candidates,
        )
        raw_candidates = list(doc.get("candidates") or [])
        survivors, suppressed = detect_substring_overlap_in_candidates(
            raw_candidates
        )
        # Replace the candidate array in-place so every existing UI
        # path (counts, name suggestions, search) keeps working
        # against the survivors. The dropped rows live in a parallel
        # field so the front-end can render an "N hidden because
        # already covered by X" disclosure panel without polluting
        # the main table.
        doc["candidates"] = survivors
        doc["substring_overlap_suppressions"] = suppressed
        doc["substring_overlap_count"] = len(suppressed)
    except Exception as exc:                                     # pragma: no cover
        # A bug in the detector must never break candidate listing —
        # surface the raw candidates and leave the suppression list
        # empty rather than 500-ing the whole Stage 4 table.
        doc["substring_overlap_suppressions"] = []
        doc["substring_overlap_count"] = 0
        doc["substring_overlap_error"] = (
            f"Substring-overlap detector skipped: {exc}"
        )
    send_json({"ok": True, "candidates": doc})


def _handle_allowed_vars(send_json: Callable[..., None]) -> None:
    """Return the saved ``allowed_vars.json`` so the UI can restore checkbox
    state on reload. 404 when nothing has been saved yet — the UI treats
    that as a clean slate."""
    if not os.path.exists(ALLOWED_VARS_FILE):
        send_json({"ok": False, "error": "allowed_vars.json missing."},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
            send_json({"ok": True, "allowed_vars": json.load(f)})
    except Exception as exc:
        send_json({"ok": False, "error": f"Read failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)


def _handle_manifest(send_json: Callable[..., None]) -> None:
    """Return the export manifest (post-Stage 5). UI reads this to show the
    "ready for download" summary card."""
    if not os.path.exists(LR_MANIFEST_FILE):
        send_json({"ok": False, "error": "Export hasn't been generated yet."},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(LR_MANIFEST_FILE, "r", encoding="utf-8") as f:
            send_json({"ok": True, "manifest": json.load(f)})
    except Exception as exc:
        send_json({"ok": False, "error": f"Read failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)


def _handle_save_allowed_vars(raw_body_text: str,
                              send_json: Callable[..., None]) -> None:
    """Persist Stage 4 picks. Body shape::

        { "selections": [
            {"candidate_id": "c0001", "name": "token"},
            {"candidate_id": "c0007"},                    # name defaults to suggestion
            ...
          ],
          "header_selections": [
            {"header_id": "h0001", "correlate_with": "token"},
            {"header_id": "h0007"},                       # constant header (no var)
            ...
          ],
          "rolling_header_selections": [
            {"rolling_id": "r0001", "name": "auth_token"},
            {"rolling_id": "r0002"},                      # name defaults to suggestion
            ...
          ]
        }

    All three arrays are optional — an empty body is "save nothing",
    which moves the stage to OK with zero correlations.

    On success the ``stage4`` slot in ``state.json`` flips to ``ok`` and
    every later stage (only stage5 today) is reset to pending."""
    if not os.path.exists(CANDIDATES_FILE):
        send_json({"ok": False, "error": "Run Stage 3 first — no candidates exist."},
                  HTTPStatus.CONFLICT)
        return
    try:
        doc = json.loads(raw_body_text) if raw_body_text.strip() else {}
    except Exception as exc:
        send_json({"ok": False, "error": f"Invalid JSON: {exc}"},
                  HTTPStatus.BAD_REQUEST)
        return
    selections = doc.get("selections")
    if selections is None:
        selections = []
    if not isinstance(selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'selections'."},
                  HTTPStatus.BAD_REQUEST)
        return
    header_selections = doc.get("header_selections")
    if header_selections is None:
        header_selections = []
    if not isinstance(header_selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'header_selections'."},
                  HTTPStatus.BAD_REQUEST)
        return

    rolling_header_selections = doc.get("rolling_header_selections")
    if rolling_header_selections is None:
        rolling_header_selections = []
    if not isinstance(rolling_header_selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'rolling_header_selections'."},
                  HTTPStatus.BAD_REQUEST)
        return

    recommended_helpers = doc.get("recommended_helpers")
    if recommended_helpers is None:
        recommended_helpers = []
    if not isinstance(recommended_helpers, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'recommended_helpers'."},
                  HTTPStatus.BAD_REQUEST)
        return

    auto_header_selections = doc.get("auto_header_selections")
    if auto_header_selections is None:
        auto_header_selections = []
    if not isinstance(auto_header_selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'auto_header_selections'."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Case 5 picks (client-generated parameters). Optional — older
    # clients won't send the key at all, which we treat the same as
    # an empty list (i.e. no client-generated params requested).
    client_generated_selections = doc.get("client_generated_selections")
    if client_generated_selections is None:
        client_generated_selections = []
    if not isinstance(client_generated_selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'client_generated_selections'."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Case 6 picks (polling loops). Same shape as the others — older
    # clients that don't know about the feature simply send no key, in
    # which case Stage 4 falls back to "no polling loops to wrap".
    polling_loop_selections = doc.get("polling_loop_selections")
    if polling_loop_selections is None:
        polling_loop_selections = []
    if not isinstance(polling_loop_selections, list):
        send_json({"ok": False,
                   "error": "Body must include a list 'polling_loop_selections'."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Case 7 picks (concurrent groups). Different default than the
    # others: when the body OMITS the key entirely, we forward
    # ``None`` so Stage 4 auto-accepts every detected group (the
    # "auto-wrap" UX). When the body sends an empty list, we forward
    # ``[]`` which means "user explicitly turned every group off".
    # Older clients that don't send the key get auto-accept; newer
    # UI clients that want surgical control send the explicit list.
    if "concurrent_group_selections" in doc:
        concurrent_group_selections = doc.get("concurrent_group_selections")
        if concurrent_group_selections is None:
            concurrent_group_selections = []
        if not isinstance(concurrent_group_selections, list):
            send_json({"ok": False,
                       "error": "Body must include a list 'concurrent_group_selections'."},
                      HTTPStatus.BAD_REQUEST)
            return
    else:
        concurrent_group_selections = None

    # Step 7 — parameter selections from the interactive "Dynamic-looking
    # values" table. Only forwarded when present so older UIs (or the
    # programmatic API caller) keep working without sending an empty
    # list every time.
    parameter_selections = None
    if "parameter_selections" in doc:
        parameter_selections = doc.get("parameter_selections") or []
        if not isinstance(parameter_selections, list):
            send_json({"ok": False,
                       "error": "Body must include a list 'parameter_selections'."},
                      HTTPStatus.BAD_REQUEST)
            return

    result = stage4_correlation_decision.save_allowed_vars(
        selections,
        header_selections=header_selections,
        rolling_header_selections=rolling_header_selections,
        recommended_helpers=recommended_helpers,
        auto_header_selections=auto_header_selections,
        client_generated_selections=client_generated_selections,
        polling_loop_selections=polling_loop_selections,
        concurrent_group_selections=concurrent_group_selections,
        parameter_selections=parameter_selections,
    )
    state = read_lr_state()
    if result.get("ok"):
        _mark_stage(state, "stage4", "ok", result.get("message", ""))
        _append_log(state, "stage4", "ok", result.get("message", ""))
        # Re-saving picks invalidates the previously generated export.
        if (state.get("stages", {}).get("stage5") or {}).get("status") == "ok":
            _mark_stage(state, "stage5", "pending",
                        "Correlation picks changed — re-run export.")
        write_lr_state(state)
        send_json({"ok": True, **result})
    else:
        _mark_stage(state, "stage4", "error", result.get("error", ""))
        _append_log(state, "stage4", "error", result.get("error", ""))
        write_lr_state(state)
        send_json(result, HTTPStatus.BAD_REQUEST)


def _handle_export_download(handler) -> None:
    """Stream the export zip with proper Content-Disposition. Unlike the
    JSON endpoints, this one writes its own headers because we want a
    binary body — so the caller passes the raw ``BaseHTTPRequestHandler``
    so we can call ``send_response`` / ``send_header`` / ``wfile.write``
    directly."""
    if not os.path.exists(LR_EXPORT_ZIP):
        handler.send_response(HTTPStatus.NOT_FOUND)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(
            b'{"ok": false, "error": "Export zip not generated yet."}'
        )
        return
    try:
        with open(LR_EXPORT_ZIP, "rb") as f:
            data = f.read()
    except Exception as exc:
        handler.send_response(HTTPStatus.INTERNAL_SERVER_ERROR)
        handler.send_header("Content-Type", "application/json")
        handler.end_headers()
        handler.wfile.write(json.dumps(
            {"ok": False, "error": f"Read failed: {exc}"}
        ).encode("utf-8"))
        return
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "application/zip")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header(
        "Content-Disposition",
        f'attachment; filename="{os.path.basename(LR_EXPORT_ZIP)}"',
    )
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(data)


def _handle_reset(send_json: Callable[[dict], None]) -> None:
    """Wipe ``tools/loadrunner/workspace`` and ``outputs`` fully, then recreate
    empty dirs and a fresh state.json. Does NOT touch the Locust workspace.

    Stamps the freshly-written state with ``reset_audit[-1].source =
    "explicit_user_reset"`` so the audit trail (see ``write_lr_state``)
    distinguishes a deliberate Reset-button click from a mysterious
    background wipe.
    """
    try:
        for d in (LR_WORKSPACE, LR_OUTPUTS):
            shutil.rmtree(d, ignore_errors=True)
        ensure_lr_dirs()
        fresh = default_lr_state()
        # The audit row is written by write_lr_state when it detects the
        # True→False transition; we pre-seed source so the row is
        # self-explanatory in the UI / logs.
        fresh["last_reset_source"] = "explicit_user_reset"
        fresh["last_reset_ts"]     = stamp_now()
        write_lr_state(fresh)
        send_json({"ok": True, "message": "LoadRunner pipeline fully reset."})
    except Exception as exc:
        # Best-effort recreate so the UI doesn't deadlock with "no state file".
        try:
            ensure_lr_dirs()
            fallback = default_lr_state()
            fallback["last_reset_source"] = "explicit_user_reset_error_fallback"
            fallback["last_reset_ts"]     = stamp_now()
            write_lr_state(fallback)
        except Exception:
            pass
        send_json({"ok": False, "error": f"Reset hit an error: {exc}"})


# ── Dispatchers (called from server.AppHandler) ────────────────────────────
def handle_get(path: str, send_json: Callable[..., None],
               raw_handler=None) -> bool:
    """Return True if ``path`` is a LoadRunner GET route we handled.

    ``raw_handler`` is the underlying ``BaseHTTPRequestHandler`` — needed
    for routes that return a binary body (export zip). When the caller
    can't supply one, those routes degrade gracefully to a JSON error."""
    if path == "/lr/state":
        _handle_state(send_json)
        return True
    if path == "/lr/preview_action":
        _handle_preview_action(send_json)
        return True
    if path == "/lr/preview_correlated":
        _handle_preview_correlated(send_json)
        return True
    if path == "/lr/recommended_helpers":
        _handle_recommended_helpers(send_json)

    if path == "/lr/transactions":
        _handle_transactions(send_json)
        return True
    if path == "/lr/snapshots_merged_summary":
        _handle_snapshots_summary(send_json)
        return True
    if path == "/lr/host_catalog":
        _handle_host_catalog(send_json)
        return True
    if path == "/lr/filtered_urls":
        _handle_filtered_urls(send_json)
        return True
    if path == "/lr/candidates":
        _handle_candidates(send_json)
        return True
    if path == "/lr/allowed_vars":
        _handle_allowed_vars(send_json)
        return True
    if path == "/lr/manifest":
        _handle_manifest(send_json)
        return True
    # Recorder ↔ correlator freshness probe — the UI polls this on
    # page load to decide whether to show the "A newer recording is
    # available" banner. Cheap; two stat() calls.
    if path == "/lr/recorder_freshness":
        _handle_recorder_freshness(send_json)
        return True
    # Enhance library — list saved entries. Saved/loaded/deleted via
    # POST routes below; the GET only enumerates so the panel can
    # render after the page loads.
    if path == "/lr/library/list":
        _handle_library_list(send_json)
        return True
    if path == "/lr/export_download":
        if raw_handler is not None:
            _handle_export_download(raw_handler)
        else:
            send_json({"ok": False,
                       "error": "export_download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        return True
    return False


def handle_post(
    path: str,
    raw_body_bytes: bytes,
    raw_body_text:  str,
    send_json:      Callable[..., None],
) -> bool:
    """Return True if ``path`` is a LoadRunner POST route we handled."""
    if path == "/lr/upload_action":
        _handle_upload_action(raw_body_text, send_json)
        return True
    if path == "/lr/upload_snapshots":
        _handle_upload_snapshots(raw_body_bytes, send_json)
        return True
    # Recorder→correlator one-click handoff. Body is ignored — the
    # endpoint reads its inputs from the recorder's workspace on disk.
    if path == "/lr/use_last_recording":
        _handle_use_last_recording(send_json)
        return True
    if path == "/lr/skip_snapshots":
        _handle_skip_snapshots(send_json)
        return True
    if path == "/lr/apply_filter":
        _handle_apply_filter(raw_body_text, send_json)
        return True
    if path == "/lr/drop_urls":
        _handle_drop_urls(raw_body_text, send_json)
        return True
    if path == "/lr/save_allowed_vars":
        _handle_save_allowed_vars(raw_body_text, send_json)
        return True
    if path == "/lr/save_transaction_renames":
        _handle_save_transaction_renames(raw_body_text, send_json)
        return True
    if path == "/lr/reset":
        _handle_reset(send_json)
        return True
    if path == "/lr/sync_to_recorded":
        _handle_sync_to_recorded(send_json)
        return True
    # Enhance library mutations — save the current run, restore a saved
    # run into the live workspace, or delete an entry. Names are
    # sanitised and the save path requires Stage 5 to be complete (so
    # there's actually something useful to save).
    if path == "/lr/library/save":
        _handle_library_save(raw_body_text, send_json)
        return True
    if path == "/lr/library/load":
        _handle_library_load(raw_body_text, send_json)
        return True
    if path == "/lr/library/delete":
        _handle_library_delete(raw_body_text, send_json)
        return True
    if path.startswith("/lr/run_stage/"):
        stage_id = path[len("/lr/run_stage/"):].strip("/")
        _run_stage(stage_id, send_json)
        return True
    return False
