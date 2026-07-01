"""Paths, state schema, and small helpers for the LR Recorder tool."""

from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timezone


# ── Filesystem layout (per-tool, fully isolated) ──────────────────────────
LR_RECORDER_PKG_DIR   = os.path.dirname(os.path.abspath(__file__))
LR_RECORDER_WORKSPACE = os.path.join(LR_RECORDER_PKG_DIR, "workspace")
LR_RECORDER_STATIC    = os.path.join(LR_RECORDER_PKG_DIR, "static")
LR_RECORDER_OUTPUTS   = os.path.join(LR_RECORDER_WORKSPACE, "outputs")
LR_RECORDER_LOGS      = os.path.join(LR_RECORDER_WORKSPACE, "logs")

LR_RECORDER_STATE_FILE    = os.path.join(LR_RECORDER_WORKSPACE, "state.json")
LR_RECORDER_HAR_FILE      = os.path.join(LR_RECORDER_OUTPUTS,   "recording.har")
LR_RECORDER_ACTION_C      = os.path.join(LR_RECORDER_OUTPUTS,   "Action.c")
LR_RECORDER_BUNDLE_ZIP    = os.path.join(LR_RECORDER_OUTPUTS,   "recorded_script.zip")
LR_RECORDER_SCRIPT_DIR    = os.path.join(LR_RECORDER_OUTPUTS,   "recorded_script")
# Where snapshot_writer drops its t<N>.* bundle. Lives next to the
# Action.c so it's easy to inspect during debugging. The packager
# copies these into ``recorded_script/data/`` AND emits a flat
# ``snapshots.zip`` ready for the correlator.
LR_RECORDER_DATA_DIR      = os.path.join(LR_RECORDER_OUTPUTS,   "data")
LR_RECORDER_SNAPSHOTS_ZIP = os.path.join(LR_RECORDER_OUTPUTS,   "snapshots.zip")
# Playwright trace (open with ``python -m playwright show-trace ...``)
# AND optional video recording. Trace is the killer debugging artifact —
# it captures DOM snapshots, screenshots, network calls, console messages,
# and source code references at every step, all on a scrubbable timeline.
# Video is an opt-in .webm of the actual browser; great for showing
# stakeholders what the script does but huge files for long sessions.
LR_RECORDER_TRACE_FILE    = os.path.join(LR_RECORDER_OUTPUTS,   "trace.zip")
LR_RECORDER_VIDEO_DIR     = os.path.join(LR_RECORDER_OUTPUTS,   "video")
# Live screenshot stream — the recorder UI polls /rec/live_screenshot
# every ~800ms and displays this file as an <img>, so the user can
# WATCH each step happen without unzipping anything. The browser is
# usually headless, so without this you'd be flying blind. The runner
# updates it after every step and during long-running clicks.
LR_RECORDER_LIVE_DIR      = os.path.join(LR_RECORDER_WORKSPACE, "live")
LR_RECORDER_LIVE_PNG      = os.path.join(LR_RECORDER_LIVE_DIR,  "latest.png")

# ── Persistent script library ─────────────────────────────────────────────
# Each new recording overwrites the single-tenant ``outputs/`` folder. The
# library lets users SAVE a recording under a name (e.g. "iphone17_flow")
# so a subsequent recording doesn't destroy it. Library entries survive
# /rec/reset and server restarts — only an explicit
# ``DELETE /rec/library?name=...`` removes them.
#
# Layout::
#
#     workspace/
#       library/                     <- protected from reset / re-record
#         iphone17_flow/
#           recorded_script.zip      <- copy of the canonical bundle
#           recorded_script/         <- copy of the unpacked folder
#           recording.har            <- raw HAR for re-conversion
#           snapshots.zip            <- optional (only if non-empty)
#           meta.json                <- name, description, saved_at, file_count
LR_RECORDER_LIBRARY_DIR   = os.path.join(LR_RECORDER_WORKSPACE, "library")


SCHEMA_VERSION = 1
MAX_TRACE_EVENTS = 400


def ensure_lr_recorder_dirs() -> None:
    """Create the workspace + outputs + logs directories if missing.
    Idempotent; called from server startup."""
    for d in (LR_RECORDER_WORKSPACE, LR_RECORDER_OUTPUTS, LR_RECORDER_LOGS,
              LR_RECORDER_SCRIPT_DIR, LR_RECORDER_DATA_DIR,
              LR_RECORDER_VIDEO_DIR, LR_RECORDER_LIVE_DIR,
              LR_RECORDER_LIBRARY_DIR):
        os.makedirs(d, exist_ok=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── State schema ───────────────────────────────────────────────────────────
# Keys are intentionally flat — the UI polls /rec/state every 2s and
# we don't want it walking deep object trees on each tick.

def default_state() -> dict:
    return {
        "schema":      SCHEMA_VERSION,
        "status":      "idle",       # idle | recording | converting | finished | failed | cancelled
        "started_at":  None,
        "ended_at":    None,
        "run_id":      None,
        # User inputs persisted so a page reload keeps the editor populated.
        "inputs": {
            "base_url":      "",          # optional, used as the first goto
            "steps_json":    "",          # raw text the user typed
            "steps_parsed":  [],          # parsed list of step dicts
            "headless":      True,
            "viewport_w":    1280,
            "viewport_h":    800,
            "wait_after_ms": 1500,        # idle wait after the last step
            "ignore_static": True,        # drop CSS/JS/img from the generated Action.c
            "auto_dismiss_consent": True, # auto-click OneTrust/Cookiebot/etc.
            "record_trace":         True, # produce trace.zip for Trace Viewer
            "record_video":         False,# produce video.webm (off by default)
        },
        # Live recording stats.
        "stats": {
            "captured_requests": 0,
            "current_step":      None,    # index into steps_parsed
            "har_bytes":         0,
        },
        # Result of the HAR → Action.c conversion.
        "convert": {
            "ok":             False,
            "request_count":  0,
            "action_c_lines": 0,
            "bundle_path":    None,
            "warnings":       [],
            "error":          None,
        },
        # Diagnostic artifacts written DURING the Playwright session.
        # Surfaced separately from ``convert`` because they're available
        # even when the conversion step fails — exactly when the user
        # needs them most.
        "artifacts": {
            "trace_path":   None,  # set when trace.zip is written
            "trace_bytes":  0,
            "video_path":   None,  # set when video file is written
            "video_bytes":  0,
        },
        # Live event log — bounded so state.json stays small.
        "trace": [],
        # Capability probe — surfaced so the UI can show a helpful
        # "Playwright not installed" hint before the user clicks Record.
        "playwright_available": False,
        "playwright_error":     None,
    }


def load_state() -> dict:
    """Read persisted state, merging in any missing keys from default_state
    so older schemas continue to render in the UI."""
    if not os.path.isfile(LR_RECORDER_STATE_FILE):
        return default_state()
    try:
        with open(LR_RECORDER_STATE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except Exception:
        return default_state()
    base = default_state()
    for key, default_val in base.items():
        if key not in stored:
            stored[key] = default_val
        elif isinstance(default_val, dict) and isinstance(stored[key], dict):
            merged = dict(default_val)
            merged.update(stored[key])
            stored[key] = merged
    return stored


def save_state(state: dict) -> None:
    """Atomic write: tempfile then replace, with Windows-safe retries.

    The recorder runs three concurrent agents that touch ``state.json``:

      * Recorder thread (``_on_request`` callback) writes a heartbeat
        every few captured requests so the UI shows live counters.
      * UI poller (``GET /rec/state`` HTTP handler) reads the file every
        second from a different worker thread.
      * Windows Defender / Search Indexer / Backup tooling may briefly
        open the file in the background.

    On POSIX ``os.replace`` is atomic and never blocks. On Windows the
    rename fails with ``WinError 5`` / ``WinError 32`` if **any** other
    process has the destination file open — even just for read. Without
    a retry that single transient collision crashes the recorder thread
    mid-``page.goto``, which is exactly the failure mode we kept
    seeing. So we retry with exponential back-off + jitter; the
    contention window is typically sub-millisecond, so a handful of
    short sleeps is plenty.

    On Linux/macOS the loop body always succeeds on the first iteration
    and adds zero overhead."""
    ensure_lr_recorder_dirs()
    tmp = LR_RECORDER_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)

    # ── Atomic rename with Windows-safe retry ──────────────────────────
    last_exc: Exception | None = None
    delay = 0.005  # 5 ms first wait, doubles to 80 ms max
    for _attempt in range(12):
        try:
            os.replace(tmp, LR_RECORDER_STATE_FILE)
            return
        except PermissionError as exc:
            last_exc = exc
        except OSError as exc:
            # WinError 5 == access denied, WinError 32 == sharing
            # violation. Anything else (disk full, path too long, ...)
            # is not retryable — re-raise immediately.
            winerr = getattr(exc, "winerror", None)
            if winerr not in (5, 32):
                raise
            last_exc = exc
        time.sleep(delay + random.uniform(0, delay))
        delay = min(delay * 2, 0.080)

    # Exhausted retries. Best effort: leave the tmp file in place so a
    # later save can use the same name without overwriting any in-flight
    # write; surface the original error so callers can log/swallow it.
    if last_exc is not None:
        raise last_exc


_WINERR_SHARING_VIOLATION = 32   # "process cannot access the file…"
_WINERR_ACCESS_DENIED     = 5    # "access is denied"


def _replace_with_retry(src: str, dest: str, *,
                        attempts: int = 16,
                        initial_delay: float = 0.020,
                        max_delay: float = 0.250) -> None:
    """``os.replace`` with Windows-aware retry on transient lock errors.

    On POSIX ``os.replace`` is atomic and the loop succeeds first
    iteration. On Windows the rename can fail with
    ``WinError 5`` (access denied) or ``WinError 32`` (sharing
    violation) when a transient handle is held by:

      * Windows Defender / Microsoft Defender Antivirus mid-scan of
        a freshly-created file or folder
      * Windows Search Indexer touching the new files
      * File Explorer's preview pane / thumbnail provider
      * Backup software (OneDrive, Time Machine equivalents, etc.)

    The contention window is usually sub-second so a short backoff
    loop converts a hard failure into a successful save. The
    defaults (16 attempts, 20-250 ms backoff) cover ~3 s worst-case,
    which is enough for Defender's "scan a new folder I haven't
    seen before" pass and avoids hanging the request thread for
    much longer than that.

    Parameters mirror the inline retry block in ``save_state`` —
    that one is older and we left it as-is to keep its on-disk
    behaviour identical (12 attempts, 5-80 ms). Use the helper for
    new sites.
    """
    last_exc: Exception | None = None
    delay = initial_delay
    for _ in range(attempts):
        try:
            os.replace(src, dest)
            return
        except PermissionError as exc:
            last_exc = exc
        except OSError as exc:
            # Anything that isn't a Windows lock error (disk full,
            # path too long, cross-device) is not retryable — fail
            # fast so the caller surfaces the real cause.
            winerr = getattr(exc, "winerror", None)
            if winerr not in (_WINERR_ACCESS_DENIED,
                              _WINERR_SHARING_VIOLATION):
                raise
            last_exc = exc
        time.sleep(delay + random.uniform(0, delay))
        delay = min(delay * 2, max_delay)
    if last_exc is not None:
        raise last_exc


def is_transient_lock_error(exc: BaseException) -> bool:
    """True iff ``exc`` is a Windows file-locking error worth retrying.

    The recorder's conversion stage zips Action.c + snapshots, and on
    Windows the destination zip can be momentarily held by:

      * Explorer's preview pane / thumbnail provider
      * Antivirus / Defender mid-scan
      * VuGen / a code editor with the previous Action.c open
      * Indexing services (Search, OneDrive, backup tooling)

    Any of those produces ``OSError(winerror=32)`` "The process cannot
    access the file because it is being used by another process" — the
    exact failure mode the user reported. The window is usually
    sub-second, so a short retry loop converts a hard failure into a
    successful run. On POSIX the same code path returns False, so the
    helper is a no-op for everyone except Windows users.
    """
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        winerr = getattr(exc, "winerror", None)
        if winerr in (_WINERR_SHARING_VIOLATION, _WINERR_ACCESS_DENIED):
            return True
    return False


def retry_on_file_lock(fn, *args, attempts: int = 6,
                       initial_delay: float = 0.05,
                       max_delay: float = 1.2,
                       **kwargs):
    """Run ``fn(*args, **kwargs)`` retrying transient file-lock errors.

    Backoff doubles each iteration with a small jitter to avoid
    thundering-herd retries when multiple writers contend for the
    same path. Non-retryable exceptions (anything that isn't a
    Windows sharing-violation / access-denied) propagate immediately
    so we don't mask real bugs.

    Returns whatever ``fn`` returns. Raises the LAST seen retryable
    exception if every attempt fails so the caller can surface an
    actionable diagnostic.
    """
    delay = initial_delay
    last_exc: BaseException | None = None
    for _i in range(max(1, attempts)):
        try:
            return fn(*args, **kwargs)
        except BaseException as exc:                          # noqa: BLE001
            if not is_transient_lock_error(exc):
                raise
            last_exc = exc
        time.sleep(delay + random.uniform(0, delay * 0.5))
        delay = min(delay * 2, max_delay)
    # Exhausted the budget — propagate the last error so callers can
    # surface a "this file was locked, here's what to try" hint.
    assert last_exc is not None
    raise last_exc


def diagnose_locked_path(exc: BaseException) -> dict:
    """Extract a human-readable hint from a file-lock exception.

    Returns ``{path, hint, candidates: [...]}`` where ``candidates``
    lists the most common Windows processes that lock recording
    artefacts. The UI surfaces these in the failure modal so the
    user has a concrete checklist instead of a bare WinError.
    """
    path = ""
    if isinstance(exc, OSError):
        # filename2 (the destination in os.replace) is the more useful
        # one when present; fall back to filename for plain opens.
        path = getattr(exc, "filename2", "") or getattr(exc, "filename", "") or ""
    if not path:
        # Best-effort: pull a path-looking token from the message.
        msg = str(exc) or ""
        for token in msg.replace("'", '"').split('"'):
            if (":\\" in token) or token.startswith("/"):
                path = token.strip()
                break
    base = os.path.basename(path) if path else ""
    candidates: list[str] = []
    lower = (base or "").lower()
    if lower.endswith(".zip"):
        candidates.extend([
            "File Explorer preview pane (close any window showing the zip)",
            "An archive viewer such as 7-Zip / WinRAR still browsing the file",
            "Antivirus mid-scan (Defender / corporate AV)",
        ])
    if lower.endswith(".c") or lower.endswith(".usr") or lower.endswith(".prm"):
        candidates.extend([
            "VuGen has the script open — close the Action.c tab",
            "A code editor (VS Code, Notepad++, Cursor) holding the file open",
        ])
    if lower in ("state.json", "state.json.tmp"):
        candidates.extend([
            "A previous recorder process is still running (check Task Manager for python.exe / chrome.exe)",
        ])
    if not candidates:
        candidates.append(
            "Another process is briefly holding the file — usually antivirus, "
            "Search Indexer, or a backup tool. Wait 5–10 seconds and retry."
        )
    return {
        "path":       path,
        "basename":   base,
        "hint":       (f"Windows is reporting that '{base}' is held by another "
                       f"process." if base else
                       "Windows is reporting a file-in-use error."),
        "candidates": candidates,
    }


def append_trace(state: dict, event: str, message: str = "",
                 details: dict | None = None) -> None:
    """Append an event to the trace ring buffer. Caller still has to
    persist via save_state()."""
    trace = state.setdefault("trace", [])
    trace.append({
        "ts":      now_iso(),
        "event":   event,
        "message": message,
        "details": details or {},
    })
    if len(trace) > MAX_TRACE_EVENTS:
        state["trace"] = trace[-MAX_TRACE_EVENTS:]


# ── Playwright capability probe ────────────────────────────────────────────
# Called on every /rec/health hit so the UI can render a "Playwright
# ready" / "playwright install chromium" pill. Cached for 5 seconds —
# importing playwright is fast but we still don't want to do it on every
# 2-second poll.

_probe_cache: dict = {"checked_at": 0.0, "ok": False, "error": None}
_PROBE_TTL_SEC = 5.0


def probe_playwright() -> dict:
    """Return ``{ok, error}`` describing Playwright availability.

    Two separate failure modes the UI cares about:
      * Package not installed  → ``pip install playwright``
      * Browsers not installed → ``python -m playwright install chromium``

    We surface them with distinct error strings so the hint we render
    in the UI is precise."""
    import time
    now = time.monotonic()
    if (now - _probe_cache["checked_at"]) < _PROBE_TTL_SEC:
        return {"ok": _probe_cache["ok"], "error": _probe_cache["error"]}

    err: str | None = None
    ok = False
    try:
        import playwright          # noqa: F401  (presence check only)
        # Browser binaries are downloaded into a per-user cache; the
        # cheap way to check is to peek at the registry the playwright
        # package exposes. We fall back to "assume installed" if the
        # internal API name changes — Record will still raise cleanly.
        try:
            from playwright._impl._driver import compute_driver_executable
            drv = compute_driver_executable()
            if drv and not os.path.exists(drv[0] if isinstance(drv, (list, tuple)) else drv):
                err = ("Playwright is installed but the browser driver "
                       "is missing. Run: python -m playwright install chromium")
        except Exception:
            pass
        ok = (err is None)
    except ImportError as exc:
        err = (f"Playwright is not installed ({exc}). Run: "
               f"pip install playwright  &&  python -m playwright install chromium")
    except Exception as exc:                                  # pragma: no cover
        err = f"Playwright probe failed: {exc}"

    _probe_cache.update({"checked_at": now, "ok": ok, "error": err})
    return {"ok": ok, "error": err}


# ── Persistent script library ─────────────────────────────────────────────
# These helpers expose the ``workspace/library/`` directory as a CRUD API.
# Library entries survive ``/rec/reset`` and server restarts; only an
# explicit ``library_delete()`` removes them. Each entry is a folder
# named after the sanitised user name and contains a copy of the
# canonical recorded_script bundle plus a meta.json descriptor.
#
# Design notes:
#   * We sanitise names aggressively — only [A-Za-z0-9_-] survive. This
#     dodges every Windows path-illegal character (``< > : " / \ | ? *``)
#     plus reserved device names (``CON``, ``PRN``, ``AUX``…). A name
#     that sanitises to the empty string is rejected so we never create
#     a library entry rooted at the library directory itself.
#   * Saves are atomic-ish: we write to ``<name>.tmp/`` first, then
#     ``os.replace`` over the final name. Partial saves get cleaned up
#     on a later list() pass.
#   * load() copies the entry BACK over the canonical outputs — same
#     layout an actual recording would produce — so the rest of the
#     pipeline (enhance, scenario, replay) is none the wiser.

import re as _re
import shutil as _shutil
import zipfile as _zipfile


_NAME_SAFE_RE  = _re.compile(r"[^A-Za-z0-9_\-]+")
_NAME_MAX_LEN  = 64
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitise_library_name(raw: str) -> str:
    """Reduce a user-supplied name to a safe directory basename.

    Returns ``""`` when the input would yield an unsafe / empty result
    so callers can reject early with a clear error.
    """
    if not isinstance(raw, str):
        return ""
    cleaned = _NAME_SAFE_RE.sub("_", raw.strip()).strip("_-")
    if not cleaned:
        return ""
    if len(cleaned) > _NAME_MAX_LEN:
        cleaned = cleaned[:_NAME_MAX_LEN].rstrip("_-")
    if cleaned.upper() in _WINDOWS_RESERVED:
        # Reserved on Windows even with an extension — prefix to dodge.
        cleaned = f"lib_{cleaned}"
    return cleaned


def _library_entry_path(safe_name: str) -> str:
    return os.path.join(LR_RECORDER_LIBRARY_DIR, safe_name)


def _rebuild_recorded_script_zip(script_dir: str, zip_path: str) -> None:
    """Re-zip an unpacked VuGen script folder into ``zip_path``.

    The internal layout mirrors what
    :func:`tools.lr_recorder.vugen_packager._zip_script_dir` produces
    for fresh recordings: the zip's root is the script folder name,
    every file inside is stored under that prefix. Reused by
    :func:`library_load` to rescue library entries whose
    ``recorded_script.zip`` is missing (interrupted save, manual
    folder-only copy, conversion failure during the original
    recording, etc.) so the user can still load the recording instead
    of having to re-record from scratch.

    The function is intentionally write-once (we delete an existing
    target if present) and skips silently when ``script_dir`` doesn't
    exist — the caller has already validated the unpacked folder is
    usable before getting here.
    """
    if not os.path.isdir(script_dir):
        return
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if os.path.isfile(zip_path):
        try:
            os.remove(zip_path)
        except OSError:
            # If we can't remove the stale zip we'd happily append to
            # it, which would produce a double-rooted archive. Better
            # to fail loudly than to ship a confused bundle.
            raise
    # Use the basename of script_dir as the in-zip prefix — same
    # convention File-Explorer's "Send to → Compressed folder"
    # produces, which is what Stage 0 of the LR Runner expects.
    arc_root = os.path.basename(script_dir.rstrip(os.sep)) or "recorded_script"
    with _zipfile.ZipFile(zip_path, "w", _zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(script_dir):
            for fn in files:
                abs_path = os.path.join(root, fn)
                rel = os.path.relpath(abs_path, script_dir).replace(os.sep, "/")
                zf.write(abs_path, f"{arc_root}/{rel}")


def library_list() -> list[dict]:
    """Return ``[{name, saved_at, description, file_count, size_bytes,
    has_zip, has_har, has_snapshots}, ...]`` sorted newest-first.

    Tolerates missing / corrupt meta.json on individual entries — those
    are still listed but with the best info we can reconstruct from
    disk, so the user never sees their library "disappear" because one
    save went sideways.
    """
    out: list[dict] = []
    if not os.path.isdir(LR_RECORDER_LIBRARY_DIR):
        return out
    for name in os.listdir(LR_RECORDER_LIBRARY_DIR):
        entry = os.path.join(LR_RECORDER_LIBRARY_DIR, name)
        if not os.path.isdir(entry):
            continue
        if name.endswith(".tmp"):
            # Half-written save — surface as an opportunity to clean up.
            try:
                _shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                pass
            continue
        meta_path = os.path.join(entry, "meta.json")
        meta: dict = {}
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
            except Exception:
                meta = {}
        zip_path = os.path.join(entry, "recorded_script.zip")
        har_path = os.path.join(entry, "recording.har")
        snap_path = os.path.join(entry, "snapshots.zip")
        try:
            zip_size = os.path.getsize(zip_path) if os.path.isfile(zip_path) else 0
        except OSError:
            zip_size = 0
        out.append({
            "name":          name,
            "description":   meta.get("description", "") or "",
            "saved_at":      meta.get("saved_at") or "",
            "file_count":    int(meta.get("file_count", 0) or 0),
            "size_bytes":    int(meta.get("size_bytes", zip_size) or zip_size),
            "transactions":  int(meta.get("transactions", 0) or 0),
            "request_count": int(meta.get("request_count", 0) or 0),
            "has_zip":       os.path.isfile(zip_path),
            "has_har":       os.path.isfile(har_path),
            "has_snapshots": os.path.isfile(snap_path),
        })
    # Newest first.
    out.sort(key=lambda e: e.get("saved_at") or "", reverse=True)
    return out


def library_exists(name: str) -> bool:
    safe = sanitise_library_name(name)
    return bool(safe) and os.path.isdir(_library_entry_path(safe))


def library_save(name: str, description: str = "") -> dict:
    """Snapshot the current recorded_script bundle into the library.

    Returns ``{ok, name, path}`` on success or ``{ok: False, error}``.
    Refuses to save when:
      * The name is empty / unsafe after sanitisation.
      * No ``recorded_script.zip`` exists (nothing to save).
      * An entry with that name already exists (caller must DELETE first).

    We REQUIRE the zip so a half-built workspace (e.g. user clicked save
    during /rec/start) can't poison the library. The .zip is the
    canonical bundle the rest of the pipeline consumes.
    """
    safe = sanitise_library_name(name)
    if not safe:
        return {"ok": False, "error":
                "Library name must contain at least one letter, digit, '_' "
                "or '-' character."}
    if not os.path.isfile(LR_RECORDER_BUNDLE_ZIP):
        return {"ok": False, "error":
                "No recorded_script.zip in the recorder workspace yet — "
                "finish a recording before saving."}
    dest = _library_entry_path(safe)
    if os.path.exists(dest):
        return {"ok": False, "error":
                f"A library entry named '{safe}' already exists. Delete "
                f"it first or pick a different name."}

    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        _shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    file_count = 0
    size_bytes = 0
    try:
        # Required: the canonical zip.
        _shutil.copy2(LR_RECORDER_BUNDLE_ZIP,
                      os.path.join(tmp, "recorded_script.zip"))
        size_bytes += os.path.getsize(LR_RECORDER_BUNDLE_ZIP)
        file_count += 1

        # Required-when-present: the unpacked folder. We copy
        # rather than re-extract so any post-conversion edits
        # (e.g. correlator merge) are preserved verbatim.
        if os.path.isdir(LR_RECORDER_SCRIPT_DIR):
            _shutil.copytree(LR_RECORDER_SCRIPT_DIR,
                             os.path.join(tmp, "recorded_script"),
                             dirs_exist_ok=False)
            for root, _dirs, files in os.walk(os.path.join(tmp, "recorded_script")):
                for fn in files:
                    fp = os.path.join(root, fn)
                    try:
                        size_bytes += os.path.getsize(fp)
                        file_count += 1
                    except OSError:
                        pass

        # Optional artefacts. Each one we copy lets the user fully
        # re-run conversion from the library entry without needing
        # the recorder workspace.
        for src, basename in (
            (LR_RECORDER_HAR_FILE,      "recording.har"),
            (LR_RECORDER_SNAPSHOTS_ZIP, "snapshots.zip"),
            (LR_RECORDER_TRACE_FILE,    "trace.zip"),
        ):
            if os.path.isfile(src):
                _shutil.copy2(src, os.path.join(tmp, basename))
                try:
                    size_bytes += os.path.getsize(src)
                    file_count += 1
                except OSError:
                    pass

        # Stash a meta.json descriptor. We also try to lift transaction
        # / request counts off the live recorder state so the library
        # view can show "12 requests / 4 transactions" without parsing
        # Action.c on every list call.
        meta = {
            "schema":      1,
            "name":        safe,
            "raw_name":    name,
            "description": (description or "").strip()[:500],
            "saved_at":    now_iso(),
            "file_count":  file_count,
            "size_bytes":  size_bytes,
        }
        try:
            current = load_state()
            arts = (current.get("artifacts") or {})
            meta["transactions"]  = int(arts.get("transactions", 0) or 0)
            meta["request_count"] = int(arts.get("request_count", 0) or 0)
        except Exception:
            pass
        with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)

        # Atomic-ish promote: rename .tmp -> final. We use the
        # Windows-aware retry helper because a directory rename is
        # the operation most likely to be blocked by Defender /
        # Search Indexer scanning the freshly-created files INSIDE
        # the .tmp folder. Without the retry the user sees a
        # one-shot ``[WinError 5] Access is denied`` even though the
        # contention is gone milliseconds later.
        try:
            _replace_with_retry(tmp, dest)
        except (PermissionError, OSError) as exc:
            # Retries exhausted — tell the user *why* this typically
            # happens on Windows so they don't think the recorder is
            # broken. The retry budget covers Defender's first-scan
            # window for a folder of this size; a longer block almost
            # always means a real handle (e.g. VuGen has a file from
            # the previous library save open in another tab).
            _shutil.rmtree(tmp, ignore_errors=True)
            winerr = getattr(exc, "winerror", None)
            hint = ""
            if winerr in (_WINERR_ACCESS_DENIED, _WINERR_SHARING_VIOLATION):
                hint = (
                    " — typically caused by Windows Defender / Search "
                    "Indexer / a code editor (VuGen, VS Code) holding "
                    "a file inside the new library entry. Close any "
                    "open VuGen tabs pointing at this name, wait a few "
                    "seconds for Defender to finish its scan, and try "
                    "again. If it persists, exclude the recorder "
                    "workspace from realtime AV scanning."
                )
            return {"ok": False,
                    "error": f"Save failed: {exc}{hint}"}
        return {"ok": True, "name": safe, "path": dest, "meta": meta}
    except Exception as exc:
        # Any error during the COPY phase (zip → tmp, scriptdir → tmp,
        # meta.json) lands here. The .tmp directory is cleaned up so
        # a retry from the user lands on a clean slate.
        _shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": f"Save failed: {exc}"}


def library_delete(name: str) -> dict:
    """Delete a library entry. Idempotent — returns ok=True even if
    the entry was already gone, so the UI doesn't have to second-guess
    a stale list."""
    safe = sanitise_library_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid library name."}
    dest = _library_entry_path(safe)
    if not os.path.isdir(dest):
        return {"ok": True, "name": safe, "removed": False,
                "message": "Already gone."}
    try:
        _shutil.rmtree(dest, ignore_errors=False)
        return {"ok": True, "name": safe, "removed": True}
    except Exception as exc:
        return {"ok": False, "error": f"Delete failed: {exc}"}


def library_load(name: str) -> dict:
    """Restore a library entry into the canonical recorder workspace
    so the rest of the pipeline (enhance / scenario / replay) picks it
    up as if it had just been recorded.

    Returns ``{ok, name, path, restored: {...}}`` on success.

    We do NOT overwrite state.json blindly — instead we update only
    the artifact-bearing fields (bundle_zip, request_count, etc.) so
    any user-edited inputs (start URL, mode, etc.) stay intact.
    """
    safe = sanitise_library_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid library name."}
    src = _library_entry_path(safe)
    if not os.path.isdir(src):
        return {"ok": False, "error":
                f"No library entry named '{safe}' found."}

    src_zip    = os.path.join(src, "recorded_script.zip")
    src_dir    = os.path.join(src, "recorded_script")
    src_har    = os.path.join(src, "recording.har")
    src_snaps  = os.path.join(src, "snapshots.zip")
    src_trace  = os.path.join(src, "trace.zip")
    src_meta_p = os.path.join(src, "meta.json")
    # Resilient gate: load proceeds if EITHER the canonical zip OR the
    # unpacked recorded_script/ folder exists. The folder is the
    # ground-truth artefact (Action.c + data/ live there); the zip is
    # just a packaging convention. Older entries (or any entry whose
    # save was interrupted between copytree and zip-finalise) ship
    # only the folder, and refusing to load them would force the user
    # to re-record from scratch — pointlessly punitive when the data
    # is right there.
    has_zip = os.path.isfile(src_zip)
    has_dir = os.path.isdir(src_dir)
    if not has_zip and not has_dir:
        return {"ok": False, "error":
                "Library entry has neither recorded_script.zip nor a "
                "recorded_script/ folder — nothing to restore. Delete "
                "the entry and re-save."}

    ensure_lr_recorder_dirs()
    restored: dict[str, bool] = {}
    try:
        # Sync the unpacked folder into the canonical workspace
        # location FIRST. This is the artefact every downstream stage
        # (correlator, replay, analysis) actually reads.
        if os.path.isdir(LR_RECORDER_SCRIPT_DIR):
            _shutil.rmtree(LR_RECORDER_SCRIPT_DIR, ignore_errors=True)
        os.makedirs(LR_RECORDER_SCRIPT_DIR, exist_ok=True)
        if has_dir:
            _shutil.copytree(src_dir, LR_RECORDER_SCRIPT_DIR,
                             dirs_exist_ok=True)
            restored["recorded_script/"] = True
        else:
            # No folder — fall back to extracting from the zip.
            with _zipfile.ZipFile(src_zip, "r") as zf:
                zf.extractall(LR_RECORDER_SCRIPT_DIR)
            restored["recorded_script/ (from zip)"] = True

        # Bundle zip — copy when the library has one, or rebuild from
        # the unpacked folder when it doesn't. The downstream LR Runner
        # (Stage 0 prepare) consumes the zip, so we cannot leave it
        # missing. Rebuilding from the freshly-synced workspace folder
        # keeps the zip and the folder byte-aligned even when the
        # library entry only had the folder on disk.
        if has_zip:
            _shutil.copy2(src_zip, LR_RECORDER_BUNDLE_ZIP)
            restored["recorded_script.zip"] = True
        else:
            _rebuild_recorded_script_zip(
                LR_RECORDER_SCRIPT_DIR, LR_RECORDER_BUNDLE_ZIP
            )
            restored["recorded_script.zip (rebuilt from folder)"] = True

        # Optional artefacts — only restore when present so the
        # canonical outputs/ folder doesn't carry stale leftovers
        # from the previous recording.
        for src_p, dest_p, key in (
            (src_har,   LR_RECORDER_HAR_FILE,      "recording.har"),
            (src_snaps, LR_RECORDER_SNAPSHOTS_ZIP, "snapshots.zip"),
            (src_trace, LR_RECORDER_TRACE_FILE,    "trace.zip"),
        ):
            if os.path.isfile(src_p):
                _shutil.copy2(src_p, dest_p)
                restored[key] = True
            else:
                # Tidy: zap a stale file from the previous recording
                # so the UI doesn't show a misleading "download HAR"
                # button that maps to a different session.
                if os.path.isfile(dest_p):
                    try:
                        os.remove(dest_p)
                    except OSError:
                        pass

        # Update state.json so /rec/state reports a finished recording
        # with the library entry's metadata. Keep user inputs intact.
        meta: dict = {}
        if os.path.isfile(src_meta_p):
            try:
                with open(src_meta_p, "r", encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
            except Exception:
                meta = {}
        try:
            st = load_state()
        except Exception:
            st = default_state()
        st["status"]     = "finished"
        st["ended_at"]   = now_iso()
        st["loaded_from_library"] = safe
        arts = st.setdefault("artifacts", {})
        arts["bundle_zip"]    = LR_RECORDER_BUNDLE_ZIP
        arts["script_dir"]    = LR_RECORDER_SCRIPT_DIR
        arts["request_count"] = int(meta.get("request_count", 0) or 0)
        arts["transactions"]  = int(meta.get("transactions",  0) or 0)
        try:
            arts["bundle_bytes"] = os.path.getsize(LR_RECORDER_BUNDLE_ZIP)
        except OSError:
            pass
        try:
            save_state(st)
        except Exception:
            pass

        return {"ok": True, "name": safe, "path": src,
                "restored": restored, "meta": meta}
    except Exception as exc:
        return {"ok": False, "error": f"Load failed: {exc}"}
