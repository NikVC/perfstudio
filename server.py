"""server.py — HTTP server + dispatcher for the PerfStudio automation hub.

Owns three concerns:

1. **Static pages** — the cross-tool landing page lives in the top-level
   ``static/`` directory; per-tool pages live in their own
   ``tools/<tool>/static/`` directories. ``_serve_html`` maps each URL to the
   right disk location so the filesystem hierarchy stays clean.
2. **Locust pipeline orchestration** — POST handlers for ``/run_step/N``,
   uploads, candidate selection, etc. The pipeline code itself lives under
   ``tools.locust.*``; this file only mediates between HTTP and those modules.
3. **LoadRunner dispatch** — every ``/lr/*`` route is forwarded to
   ``tools.loadrunner.handlers`` which owns its own state machine and routes.

After the per-tool refactor there is **no shared workspace/outputs/reports**
directory at the project root. Each tool's runtime artefacts live entirely
inside its own package folder so the two pipelines are fully isolated.
"""

import atexit
import csv
import io
import json
import os
import shutil
import signal
import sys
import time
import traceback

# ── Console encoding shield ────────────────────────────────────────────────
# Python 3.14 on Windows still defaults stdout/stderr to the system codepage
# (usually cp1252 for en-US locales), which crashes on every Unicode arrow,
# em-dash, or non-ASCII character we log. This affects startup banners,
# stage logs, and any print() that touches user-supplied data (e.g. file
# paths with non-ASCII chars). Force UTF-8 with errors="replace" so we
# downgrade gracefully on the rare console that can't render a glyph
# rather than killing the whole server.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    # Reconfigure only exists on TextIOWrapper; in the (rare) case stdout
    # has been replaced with something else (test harnesses, IDE consoles,
    # etc.) we silently fall through — print() may still crash on Unicode,
    # but that's exactly the situation we couldn't have helped anyway.
    pass
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

# Locust pipeline lives under tools/locust/. The shared module centralises
# every path the server needs to touch on the Locust side, so we never
# hard-code "workspace/foo.json" anywhere below.
from tools.locust import shared as locust_shared
from tools.locust.shared import (
    CANDIDATES_FILE,
    FINAL_LOCUST_FILE,
    OUTPUTS_DIR as LOCUST_OUTPUTS_DIR,
    OUTPUTS_CSV_FILE,
    PARAMETERS_FILE,
    PARAM_CSV_PLAN_FILE,
    PRIMARY_HAR_FILE as PRIMARY_HAR,
    STATE_FILE,
    TRANSACTION_GROUPS_FILE,
    UPLOADED_CSV_FILE,
    WORKSPACE_DIR as LOCUST_WORKSPACE_DIR,
    ensure_step_dirs as ensure_locust_dirs,
)
from tools.locust.steps import (
    step1_health_check,
    step2_upload_validate_har,
    step3_analyze_har,
    step4_generate_final,
    step5_validate_locust,
    step6_launch_locust,
)

# LoadRunner pipeline (Phase 2+). Imported defensively — if the package fails
# to load for any reason, ``/lr/*`` routes simply 404 and the Locust pipeline
# continues to work. The user sees a clear startup warning instead of a 500.
try:
    from tools.loadrunner import handlers as lr_handlers
except Exception as _lr_import_exc:           # pragma: no cover — diagnostics only
    lr_handlers = None
    print(f"[WARN] LoadRunner handlers unavailable: {_lr_import_exc}", flush=True)

# LoadRunner API Builder — separate hand-authoring tool. Same defensive
# import pattern so a broken package can't take down the rest of the hub.
try:
    from tools.loadrunner_api_builder import handlers as lr_api_handlers
except Exception as _lr_api_import_exc:        # pragma: no cover — diagnostics only
    lr_api_handlers = None
    print(f"[WARN] LoadRunner API Builder unavailable: {_lr_api_import_exc}", flush=True)

# LoadRunner Runner — Phase-2 tool that takes a correlated VuGen script
# (or an uploaded one) and drives scenario / validate / execute / report
# via LR's command-line binaries. Owns the /lrr/* namespace; defensive
# import keeps a missing-binary box from crashing the whole hub.
try:
    from tools.lr_runner import handlers as lr_runner_handlers
except Exception as _lr_runner_import_exc:     # pragma: no cover — diagnostics only
    lr_runner_handlers = None
    print(f"[WARN] LoadRunner Runner unavailable: {_lr_runner_import_exc}", flush=True)

# AI assistant — horizontal service shared by every tool. Defensive
# import so a missing/broken Ollama integration never breaks the rest
# of the hub. UIs detect availability via the /ai/health endpoint.
try:
    from tools.ai_assistant import handlers as ai_handlers
except Exception as _ai_import_exc:            # pragma: no cover — diagnostics only
    ai_handlers = None
    print(f"[WARN] AI assistant unavailable: {_ai_import_exc}", flush=True)

# LR Agent — Phase-A LangGraph-shaped state machine that drives the
# LR Runner pipeline end-to-end and asks Ollama for a verdict. Owns
# the /agent/* namespace. Defensive import: if the package is broken
# the hub still serves every other tool, just without the agent page.
try:
    from tools.lr_agent import handlers as lr_agent_handlers
except Exception as _lr_agent_import_exc:      # pragma: no cover — diagnostics only
    lr_agent_handlers = None
    print(f"[WARN] LR Agent unavailable: {_lr_agent_import_exc}", flush=True)

# LR Recorder — Phase-B Playwright-driven recorder + HAR-to-VuGen
# converter. Owns the /rec/* namespace. Playwright itself is imported
# lazily inside the recorder so the *handlers* module always loads;
# the page tells the user how to install Playwright if missing.
try:
    from tools.lr_recorder import handlers as lr_recorder_handlers
except Exception as _lr_recorder_import_exc:   # pragma: no cover — diagnostics only
    lr_recorder_handlers = None
    print(f"[WARN] LR Recorder unavailable: {_lr_recorder_import_exc}", flush=True)

# LR Pilot — Phase-1 *agentic* copilot built around an LLM tool-use
# loop (separate from the deterministic LR Agent pipeline). Owns the
# /pilot/* namespace. Same defensive-import pattern as everything
# else: a broken Pilot install leaves the rest of the hub running.
try:
    from tools.lr_pilot import handlers as lr_pilot_handlers
except Exception as _lr_pilot_import_exc:      # pragma: no cover — diagnostics only
    lr_pilot_handlers = None
    print(f"[WARN] LR Pilot unavailable: {_lr_pilot_import_exc}", flush=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Top-level static dir holds only the cross-tool pages (landing, jmeter
# placeholder). Per-tool pages (Locust index.html, LoadRunner UI) live inside
# each tool's own ``static/`` directory and are served via _serve_html().
TOP_STATIC_DIR = os.path.join(BASE_DIR, "static")
LOCUST_STATIC_DIR     = locust_shared.STATIC_DIR


# ── Helpers ───────────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    print(msg, flush=True)


def ensure_dirs() -> None:
    """Create every directory the server might write to. Each tool owns its
    own runtime root, so we delegate per-tool dir creation to the tool's
    ``ensure_*_dirs`` helper rather than walking a list of hard-coded names.
    """
    ensure_locust_dirs()
    os.makedirs(TOP_STATIC_DIR, exist_ok=True)
    # LoadRunner: only call if the package was importable; otherwise we'd raise
    # at startup just because LR couldn't load.
    if lr_handlers is not None:
        try:
            from tools.loadrunner.shared import ensure_lr_dirs
            ensure_lr_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LoadRunner dirs: {exc}")
    if lr_api_handlers is not None:
        try:
            from tools.loadrunner_api_builder.shared import ensure_lr_api_dirs
            ensure_lr_api_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LR API Builder dirs: {exc}")
    if lr_runner_handlers is not None:
        try:
            from tools.lr_runner.shared import ensure_lr_runner_dirs
            ensure_lr_runner_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LR Runner dirs: {exc}")
    if lr_agent_handlers is not None:
        try:
            from tools.lr_agent.shared import ensure_lr_agent_dirs
            ensure_lr_agent_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LR Agent dirs: {exc}")
    if lr_recorder_handlers is not None:
        try:
            from tools.lr_recorder.shared import ensure_lr_recorder_dirs
            ensure_lr_recorder_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LR Recorder dirs: {exc}")
    if lr_pilot_handlers is not None:
        try:
            from tools.lr_pilot.shared import ensure_lr_pilot_dirs
            ensure_lr_pilot_dirs()
        except Exception as exc:
            log(f"[WARN] Could not ensure LR Pilot dirs: {exc}")


def default_state() -> dict:
    return {
        "current_step":        0,
        "health_check":        False,
        "har_valid":           False,
        "har_analyzed":        False,
        "locust_generated":    False,
        "locust_validated":    False,
        "mode":                "partial",
        "selected_candidate_ids": [],
        "selected_param_ids": [],
        "execution_log":       [],
    }


def read_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return default_state()
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except Exception as exc:
        log(f"[WARN] Invalid state file, resetting state: {exc}")
        return default_state()
    merged = default_state()
    merged.update(state)
    return merged


def write_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def can_run_step(state: dict, step: int) -> bool:
    rules = {
        1: True,
        2: state["health_check"],
        3: state["har_valid"],
        4: state["har_analyzed"],
        5: state["locust_generated"],
        6: state["locust_validated"],
    }
    return rules.get(step, False)


def append_log(state: dict, step: int, result: dict) -> None:
    details = result.get("details") or {}
    logs = details.get("logs") if isinstance(details, dict) else None
    entry = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "step_id":        step,
        "ok":             result.get("ok", False),
        "message":        result.get("message", ""),
        "error":          result.get("error",   ""),
        "details":        details if isinstance(details, dict) else {},
        "logs":           logs if isinstance(logs, list) else [],
    }
    state["execution_log"].append(entry)
    state["execution_log"] = state["execution_log"][-100:]

    status = "SUCCESS" if entry["ok"] else "FAILED"
    text   = entry["message"] or entry["error"]
    log(f"[STEP {step}] {status} – {text}")
    if entry["logs"]:
        log("[STEP LOGS]")
        for line in entry["logs"][:30]:
            log(line)


def purge_pycache(root: str = None, *, verbose: bool = True) -> dict:
    """Recursively delete every ``__pycache__`` directory and stray ``*.pyc``
    file under ``root`` (default: the project directory containing this file).

    Returns ``{dirs_removed, files_removed, bytes_freed, root, errors}`` so
    callers can report how much was cleaned. Errors per-file are swallowed
    individually but tallied — one bad entry never aborts the whole sweep.

    Used by:
      • the ``/purge_pycache`` endpoint (manual button in the UI)
      • the ``atexit`` / ``SIGINT`` handlers registered in ``run_server`` so
        the project stays clean every time the server is stopped.
    """
    if root is None:
        root = BASE_DIR

    # Skip these directories — they have their own caches we should not touch
    # and walking them is just wasted work.
    SKIP_DIR_NAMES = {".git", ".venv", "venv", "env", "node_modules", ".idea", ".vscode"}

    dirs_removed = 0
    files_removed = 0
    bytes_freed = 0
    errors: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        # Prune skipped directories in-place so os.walk doesn't descend into them.
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIR_NAMES]

        # 1) __pycache__ directories — remove the whole tree.
        if "__pycache__" in dirnames:
            target = os.path.join(dirpath, "__pycache__")
            try:
                size = 0
                for sub_dp, _sd, sub_fs in os.walk(target):
                    for f in sub_fs:
                        try:
                            size += os.path.getsize(os.path.join(sub_dp, f))
                        except OSError:
                            pass
                shutil.rmtree(target, ignore_errors=False)
                dirs_removed += 1
                bytes_freed += size
            except Exception as exc:
                errors.append(f"{target}: {exc}")
            # Stop os.walk from descending into the (now-removed) cache directory.
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]

        # 2) Stray *.pyc files that live outside __pycache__ (rare but possible).
        for fname in filenames:
            if not fname.endswith(".pyc"):
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                bytes_freed += os.path.getsize(fpath)
                os.remove(fpath)
                files_removed += 1
            except Exception as exc:
                errors.append(f"{fpath}: {exc}")

    if verbose and (dirs_removed or files_removed or errors):
        log(
            f"[INFO] purge_pycache: removed {dirs_removed} __pycache__ dir(s) "
            f"and {files_removed} stray .pyc file(s); freed {bytes_freed:,} bytes."
        )
        for e in errors[:5]:
            log(f"[WARN] purge_pycache: {e}")
        if len(errors) > 5:
            log(f"[WARN] purge_pycache: ...and {len(errors) - 5} more error(s).")

    return {
        "ok":            True,
        "root":          root,
        "dirs_removed":  dirs_removed,
        "files_removed": files_removed,
        "bytes_freed":   bytes_freed,
        "errors":        errors,
    }


def read_json_file(path: str, default_payload: dict) -> dict:
    if not os.path.exists(path):
        return default_payload
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        log(f"[WARN] Failed to read JSON file {path}: {exc}")
        out = dict(default_payload)
        out["ok"] = False
        out["error"] = f"Invalid JSON in {os.path.basename(path)}"
        return out


# ── HAR helpers (used by /har_requests and /transaction_groups) ───────────────

def _har_request_summary() -> dict:
    """Return a UI-friendly flat list of all HAR requests for grouping.

    Each entry mirrors what step4 will name the request when no grouping is
    applied, so the user can correlate them with Locust's stats panel.
    """
    if not os.path.exists(PRIMARY_HAR):
        return {"ok": False, "error": "No HAR uploaded yet.", "requests": []}
    try:
        with open(PRIMARY_HAR, encoding="utf-8") as f:
            har = json.load(f)
    except Exception as exc:
        return {"ok": False, "error": f"Could not read HAR: {exc}", "requests": []}

    entries = har.get("log", {}).get("entries", []) or []
    requests = []
    for idx, entry in enumerate(entries):
        req = entry.get("request", {}) or {}
        method = req.get("method", "?")
        url    = req.get("url", "")
        path_only = ""
        try:
            from urllib.parse import urlparse as _urlparse
            path_only = _urlparse(url).path or "/"
        except Exception:
            path_only = url
        segments = [s for s in (path_only or "").split("/") if s]
        last = segments[-1] if segments else "root"
        # Trim long opaque IDs so the auto label is readable. step4 does the same.
        if len(last) > 20 and last.replace("-", "").replace("_", "").isalnum():
            last = (segments[-2] if len(segments) >= 2 else last)
        requests.append({
            "idx":    idx,
            "method": method,
            "url":    url,
            "path":   path_only,
            "label":  f"req_{idx}_{method}_{last}",
        })
    return {"ok": True, "requests": requests, "total": len(entries)}


def _sanitize_group_name(raw: str) -> str:
    """Trim whitespace and collapse internal whitespace; keep readable chars."""
    if not isinstance(raw, str):
        return ""
    name = raw.strip()
    # Collapse runs of whitespace into a single space so 'launch   page' becomes
    # 'launch page'. Keep punctuation as the user typed it.
    name = " ".join(name.split())
    return name


def _normalise_transaction_groups(raw_groups, max_idx: int) -> tuple[list[dict], list[str]]:
    """Clean up incoming groups payload.

    Returns (clean_groups, warnings). Rules:
      - Empty / whitespace-only names are dropped (with a warning).
      - Indices outside [0, max_idx) are dropped.
      - Each idx can appear in only ONE group; on conflict the LAST group wins.
      - Duplicate group names are merged into one (indices unioned, last wins for ordering).
    """
    warnings: list[str] = []
    by_name: dict[str, list[int]] = {}
    name_order: list[str] = []

    for g in raw_groups or []:
        name = _sanitize_group_name((g or {}).get("name"))
        if not name:
            warnings.append("Dropped a group with empty name.")
            continue
        idxs_in = (g or {}).get("request_indices") or []
        if not isinstance(idxs_in, list):
            warnings.append(f"Group '{name}': request_indices must be a list — ignored.")
            continue
        cleaned: list[int] = []
        for v in idxs_in:
            try:
                i = int(v)
            except (TypeError, ValueError):
                continue
            if 0 <= i < max_idx and i not in cleaned:
                cleaned.append(i)
        if not cleaned:
            warnings.append(f"Group '{name}': no valid request indices — skipped.")
            continue
        if name in by_name:
            by_name[name] = sorted(set(by_name[name]) | set(cleaned))
        else:
            by_name[name] = sorted(cleaned)
            name_order.append(name)

    # Enforce "an idx belongs to at most one group"; later definitions win.
    used: set[int] = set()
    for name in reversed(name_order):
        kept = [i for i in by_name[name] if i not in used]
        if not kept:
            warnings.append(f"Group '{name}': all indices already claimed by another group — skipped.")
            by_name[name] = []
            continue
        if len(kept) < len(by_name[name]):
            warnings.append(
                f"Group '{name}': some indices belonged to another group and were dropped."
            )
        by_name[name] = kept
        used.update(kept)

    clean = [
        {"name": n, "request_indices": by_name[n]}
        for n in name_order if by_name[n]
    ]
    return clean, warnings


# ── HTTP Handler ──────────────────────────────────────────────────────────────

class AppHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):  # silence default access log
        pass

    def _json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        """Handle CORS preflight requests."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise ValueError("Request body must be valid JSON.")

    # ── GET ───────────────────────────────────────────────────────────────────

    # URL → (on-disk filename, owning directory). Each tool now owns its own
    # static/ folder, so we keep the mapping explicit instead of guessing
    # from the URL. Top-level pages (landing, jmeter placeholder) still live
    # under the project-root static/ — they are not tool-specific.
    _PAGE_ROUTES = {
        "/":                             ("landing.html",                 None),   # filled at first use
        "/tools/locust":                 ("index.html",                   None),
        "/tools/loadrunner":             ("loadrunner.html",              None),
        "/tools/loadrunner-api-builder": ("loadrunner_api_builder.html",  None),
        "/tools/lr-runner":              ("lr_runner.html",               None),
        "/tools/lr-pipeline":             ("lr_pipeline.html",             None),
        "/tools/lr-agent":                ("lr_agent.html",                None),
        "/tools/lr-recorder":             ("lr_recorder.html",             None),
        "/tools/lr-pilot":                ("lr_pilot.html",                None),
        "/tools/jmeter":                 ("jmeter.html",                  None),
        # Knowledge book — NFT specialist playbook (meetings, monitoring,
        # NFR question bank, severity rubric, lifecycle). Read-only static
        # page served from the top-level static/ dir; no per-tool state.
        "/playbook":                      ("nft_playbook.html",            None),
    }

    @staticmethod
    def _resolve_page_dir(url: str) -> str:
        """Pick the on-disk directory that serves ``url``. Locust and
        LoadRunner own their own static/ dirs after the per-tool refactor;
        everything else falls back to the shared top-level static/."""
        if url == "/tools/locust":
            return LOCUST_STATIC_DIR
        if url == "/tools/loadrunner":
            # LoadRunner package may be unavailable — fall back gracefully.
            try:
                from tools.loadrunner.shared import LR_STATIC
                return LR_STATIC
            except Exception:
                return TOP_STATIC_DIR
        if url == "/tools/loadrunner-api-builder":
            try:
                from tools.loadrunner_api_builder.shared import LR_API_STATIC
                return LR_API_STATIC
            except Exception:
                return TOP_STATIC_DIR
        if url == "/tools/lr-runner":
            try:
                from tools.lr_runner.shared import LR_RUNNER_STATIC
                return LR_RUNNER_STATIC
            except Exception:
                return TOP_STATIC_DIR
        if url == "/tools/lr-agent":
            try:
                from tools.lr_agent.shared import LR_AGENT_STATIC
                return LR_AGENT_STATIC
            except Exception:
                return TOP_STATIC_DIR
        if url == "/tools/lr-recorder":
            try:
                from tools.lr_recorder.shared import LR_RECORDER_STATIC
                return LR_RECORDER_STATIC
            except Exception:
                return TOP_STATIC_DIR
        if url == "/tools/lr-pilot":
            try:
                from tools.lr_pilot.shared import LR_PILOT_STATIC
                return str(LR_PILOT_STATIC)
            except Exception:
                return TOP_STATIC_DIR
        return TOP_STATIC_DIR

    # ── Shared static assets ────────────────────────────────────────────────
    # Allowlisted absolute URL → on-disk filename + content-type. Add new
    # entries here when introducing more shared front-end partials. Keep
    # the map small (≤10 entries); anything bigger means we should switch
    # to a path-traversal-safe directory mount.
    _SHARED_ASSETS = {
        "/static/lr_stepper.css": ("lr_stepper.css", "text/css; charset=utf-8"),
        "/static/lr_stepper.js":  ("lr_stepper.js",  "application/javascript; charset=utf-8"),
    }

    def _serve_shared_asset(self, url: str) -> None:
        """Serve one of the allowlisted shared assets from
        ``har2locust/static/``. 404 if the on-disk file is missing — we
        deliberately don't fall back to anything else (a missing asset
        means the server build is incomplete and silent fallback would
        hide that)."""
        spec = self._SHARED_ASSETS.get(url)
        if spec is None:
            self._json({"ok": False, "error": "Unknown asset."}, HTTPStatus.NOT_FOUND)
            return
        filename, ctype = spec
        path = os.path.join(TOP_STATIC_DIR, filename)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except FileNotFoundError:
            self._json({"ok": False, "error": f"{filename} not found"},
                       HTTPStatus.NOT_FOUND)
            return
        self.send_response(200)
        self.send_header("Content-Type",   ctype)
        self.send_header("Content-Length", str(len(data)))
        # Short cache so a redeploy lands inside a minute. Long enough
        # to skip a fetch on every page nav within the same session.
        self.send_header("Cache-Control",  "public, max-age=60")
        self.end_headers()
        self.wfile.write(data)

    def _serve_html(self, url: str) -> None:
        """Serve the page registered for ``url``. 404 with a JSON body if
        the on-disk file isn't there (e.g. someone wiped tools/loadrunner/
        before booting). Per-tool dirs mean a missing Locust UI doesn't
        break the LoadRunner page and vice versa.

        Cache policy: HTML is always served with ``no-store`` so a UI
        change rolls out on the next navigation without a hard refresh.
        Without this, Chromium / Edge silently cache HTML for hours and
        users keep hitting stale buttons (the recorder "Send to LR
        Agent" navigation was a real example of this). HTML pages are
        small (single-digit kilobytes) so the cost is negligible
        compared to the UX cost of stale UIs."""
        spec = self._PAGE_ROUTES.get(url)
        if spec is None:
            self._json({"ok": False, "error": "Unknown page route."}, HTTPStatus.NOT_FOUND)
            return
        filename, _ = spec
        html_path = os.path.join(self._resolve_page_dir(url), filename)
        try:
            html = open(html_path, encoding="utf-8").read()
        except FileNotFoundError:
            self._json({"ok": False, "error": f"{filename} not found at {html_path}"}, HTTPStatus.NOT_FOUND)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control",
                         "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.end_headers()
        self.wfile.write(html.encode())

    def do_GET(self):
        path = urlparse(self.path).path

        # ── Page routes ─────────────────────────────────────────────────────
        # /                  → the tool-selector landing
        # /tools/locust      → the existing Locust pipeline UI (per-tool static)
        # /tools/loadrunner  → the LoadRunner pipeline UI (per-tool static)
        # /tools/jmeter      → a "coming soon" stub (top-level shared static)
        #
        # Everything else (state, candidates, downloads, API calls) is
        # unchanged — the Locust pipeline keeps working exactly as it did.
        if path in self._PAGE_ROUTES:
            self._serve_html(path)
            return

        # ── LoadRunner pipeline routes (Phase 2+) ───────────────────────────
        # The LR handlers own /lr/state, /lr/preview_action, etc. They only
        # touch workspace/lr/, so Locust state is unaffected. Returns True if
        # the path matched a LR route — otherwise we fall through to the
        # existing Locust GETs.
        if lr_handlers is not None and lr_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── LoadRunner API Builder routes ──────────────────────────────────
        # Owns /lr_api/state, /lr_api/preview_action, /lr_api/download_action,
        # etc. Fully isolated from /lr/* (recording-based) so the two tools
        # can be developed/reset independently.
        if lr_api_handlers is not None and lr_api_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── LoadRunner Runner routes ────────────────────────────────────────
        # Owns /lrr/state, /lrr/health, /lrr/download_*, etc. Picks up
        # exports from /lr/* (correlation tool) but writes only under its
        # own tools/lr_runner/ workspace — no shared state.
        if lr_runner_handlers is not None and lr_runner_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── LR Agent routes ─────────────────────────────────────────────────
        # Owns /agent/state, /agent/health, /agent/trace. The agent reads
        # the LR Runner state in-process (no HTTP loopback) so dispatch
        # order doesn't matter, but we keep it after /lrr/ for consistency.
        if lr_agent_handlers is not None and lr_agent_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── LR Recorder routes ──────────────────────────────────────────────
        # Owns /rec/state, /rec/health, /rec/download, /rec/preview_action.
        # The recorder posts its zip into the LR Agent in-process via
        # /rec/send_to_agent (POST), so order vs /agent/* doesn't matter.
        if lr_recorder_handlers is not None and lr_recorder_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── LR Pilot routes ─────────────────────────────────────────────────
        # Owns /pilot/health, /pilot/skills, /pilot/sessions, /pilot/session/<id>.
        # Read-only against the other tools' state files; only writes to its
        # own ``tools/lr_pilot/state/`` dir.
        if lr_pilot_handlers is not None and lr_pilot_handlers.handle_get(
                path, self._json, raw_handler=self):
            return

        # ── AI assistant routes ────────────────────────────────────────────
        # Stateless service used by every tool's UI; the only GET route
        # today is /ai/health which polls Ollama for liveness.
        if ai_handlers is not None and ai_handlers.handle_get(
                path, self._json):
            return

        # ── Shared front-end assets ────────────────────────────────────────
        # The persistent step-stepper component lives in two files
        # (``lr_stepper.css`` + ``lr_stepper.js``) under the top-level
        # ``static/`` dir and is included by every LoadRunner page. We
        # serve them via an explicit allowlist (no path-traversal attack
        # surface) instead of a generic ``/static/<x>`` mount, because
        # the rest of this server has always been route-explicit and
        # accidentally exposing ``static/landing.html`` over a
        # filesystem mount would be a regression.
        if path in ("/static/lr_stepper.css", "/static/lr_stepper.js"):
            self._serve_shared_asset(path)
            return

        if path == "/state":
            self._json(read_state())
            return

        if path == "/candidates":
            self._json(read_json_file(CANDIDATES_FILE, {"ok": True, "candidates": []}))
            return

        if path == "/parameters":
            self._json(read_json_file(PARAMETERS_FILE, {"ok": True, "parameters": [], "dtpc_is_dynamic": False}))
            return

        if path == "/preview_script":
            if not os.path.exists(FINAL_LOCUST_FILE):
                self._json({"ok": False, "error": "No script generated yet."})
            else:
                content = open(FINAL_LOCUST_FILE, encoding="utf-8").read()
                self._json({"ok": True, "script": content})
            return

        if path == "/preview_script_raw":
            if not os.path.exists(FINAL_LOCUST_FILE):
                self._json({"ok": False, "error": "No script generated yet."})
            else:
                data = open(FINAL_LOCUST_FILE, encoding="utf-8").read().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="final_locust.py"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            return

        if path == "/param_csv_plan":
            # Returns the current CSV plan so the UI can render the "Active CSV
            # bundles" panel. Same JSON shape that step4 reads.
            self._json(read_json_file(
                PARAM_CSV_PLAN_FILE,
                {"ok": True, "layout": "split", "merged_file": None,
                 "params": {}, "bundles": {}},
            ))
            return

        if path == "/har_requests":
            # Flat list of HAR requests for the transaction-grouping UI.
            # Returns {ok, requests:[{idx, method, url, path, label}, ...]} where
            # `label` is the auto-generated transaction name step4 would use
            # absent any grouping, so the user has a stable reference.
            self._json(_har_request_summary())
            return

        if path == "/transaction_groups":
            self._json(read_json_file(
                TRANSACTION_GROUPS_FILE,
                {"ok": True, "groups": []},
            ))
            return

        self._json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    # ── POST ──────────────────────────────────────────────────────────────────

    def do_POST(self):
        path = urlparse(self.path).path

        # ── LoadRunner pipeline POST routes (Phase 2+) ──────────────────────
        # Read the body once and pass BOTH the raw bytes (for binary uploads
        # like snapshots.zip) and the decoded text (for form-encoded uploads
        # like Action.c). Latency cost is one read either way.
        if lr_handlers is not None and path.startswith("/lr/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            # Decode as text only if it looks like text — zip bodies stay bytes.
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_handlers.handle_post(path, raw_body_bytes, raw_body_text, self._json):
                return
            # Fell through — let the catch-all 404 below run.

        # ── LoadRunner API Builder POST routes ──────────────────────────────
        # All payloads here are JSON; we still pass raw bytes for parity
        # with the LR handler interface so the dispatch signatures match.
        if lr_api_handlers is not None and path.startswith("/lr_api/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_api_handlers.handle_post(path, raw_body_bytes, raw_body_text, self._json):
                return

        # ── LoadRunner Runner POST routes ───────────────────────────────────
        # Mixed payload types: JSON (build_scenario) AND raw zip uploads
        # (upload_script). The handler signature accepts both — the raw
        # handler is forwarded so the upload route can read X-Filename.
        if lr_runner_handlers is not None and path.startswith("/lrr/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_runner_handlers.handle_post(
                    path, raw_body_bytes, raw_body_text,
                    self._json, raw_handler=self):
                return

        # ── LR Agent POST routes ────────────────────────────────────────────
        # /agent/start (optional JSON body of input overrides), /agent/cancel,
        # /agent/reset. All small JSON bodies — same dispatch shape as the
        # other tools so dropping in /agent/* additions is one-liner work.
        if lr_agent_handlers is not None and path.startswith("/agent/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_agent_handlers.handle_post(
                    path, raw_body_bytes, raw_body_text,
                    self._json, raw_handler=self):
                return

        # ── LR Recorder POST routes ─────────────────────────────────────────
        # /rec/start, /rec/cancel, /rec/reset, /rec/send_to_agent. Same
        # JSON-body dispatch as the rest of the tools.
        if lr_recorder_handlers is not None and path.startswith("/rec/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_recorder_handlers.handle_post(
                    path, raw_body_bytes, raw_body_text,
                    self._json, raw_handler=self):
                return

        # ── LR Pilot POST routes ────────────────────────────────────────────
        # /pilot/chat, /pilot/confirm, /pilot/cancel, /pilot/settings,
        # /pilot/delete_session, /pilot/tool_call. All small JSON bodies.
        if lr_pilot_handlers is not None and path.startswith("/pilot/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if lr_pilot_handlers.handle_post(
                    path, raw_body_bytes, raw_body_text,
                    self._json, raw_handler=self):
                return

        # ── AI assistant POST routes ────────────────────────────────────────
        # Always small JSON bodies; same dispatch signature as the other
        # tools so we can drop in additional /ai/* endpoints without
        # touching this file.
        if ai_handlers is not None and path.startswith("/ai/"):
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw_body_bytes = self.rfile.read(length) if length else b""
            try:
                raw_body_text = raw_body_bytes.decode("utf-8", errors="replace")
            except Exception:
                raw_body_text = ""
            if ai_handlers.handle_post(path, raw_body_bytes, raw_body_text, self._json):
                return

        # -- Reset — wipe Locust workspace/outputs/reports fully, then recreate
        # clean dirs. LoadRunner has its own /lr/reset endpoint; the two
        # pipelines are fully isolated now, so this endpoint only touches the
        # Locust per-tool dirs.
        if path == "/reset":
            try:
                for target in (LOCUST_WORKSPACE_DIR, LOCUST_OUTPUTS_DIR, locust_shared.REPORTS_DIR):
                    shutil.rmtree(target, ignore_errors=True)
                # Recreate dirs BEFORE writing state — write_state would fail
                # if the parent dir was just wiped.
                ensure_dirs()
                write_state(default_state())
                log("[INFO] Locust pipeline reset — workspace and outputs cleared")
                self._json({"ok": True, "message": "Locust pipeline fully reset. All workspace and output files cleared."})
            except Exception as exc:
                log(f"[ERROR] Reset failed: {exc}")
                # Still try to respond so client doesn't see "Failed to fetch".
                try:
                    ensure_dirs()
                    write_state(default_state())
                except Exception:
                    pass
                self._json({"ok": False, "error": f"Reset encountered an error: {exc}. Please restart the server."})
            return

        # -- Manual __pycache__ purge (button in the UI). Also runs automatically
        #    on shutdown via _shutdown_cleanup, but exposing it here lets users
        #    clean a long-running session without restarting the server.
        if path == "/purge_pycache":
            try:
                result = purge_pycache(BASE_DIR, verbose=True)
                # Friendly human-readable summary for the UI banner.
                msg = (
                    f"Removed {result['dirs_removed']} __pycache__ folder(s) "
                    f"and {result['files_removed']} stray .pyc file(s); "
                    f"freed {result['bytes_freed']:,} bytes."
                )
                if result["errors"]:
                    msg += f" ({len(result['errors'])} error(s); see server log.)"
                self._json({**result, "message": msg})
            except Exception as exc:
                log(f"[ERROR] /purge_pycache failed: {exc}")
                self._json({"ok": False, "error": str(exc)})
            return

        # -- HAR upload
        if path == "/upload_har":
            length   = int(self.headers.get("Content-Length", 0))
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            form     = parse_qs(raw_body)
            har_text = form.get("har_text", [""])[0]

            if not har_text.strip():
                self._json({"ok": False, "error": "Empty HAR body received."})
                return

            ensure_dirs()
            with open(PRIMARY_HAR, "w", encoding="utf-8") as f:
                f.write(har_text)

            # Reset pipeline state but keep the log
            state = read_state()
            old_log = state.get("execution_log", [])
            state = default_state()
            state["execution_log"] = old_log
            write_state(state)

            log("[INFO] HAR uploaded and pipeline reset")
            self._json({"ok": True, "message": "HAR uploaded successfully. Ready for Step 1."})
            return

        # -- Upload CSV (JSON body with csv_text)
        if path == "/upload_csv_text":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            csv_data = body.get("csv_text", "")
            ensure_dirs()
            with open(UPLOADED_CSV_FILE, "w", encoding="utf-8") as f:
                f.write(csv_data)
            # Mirror into outputs/ so the generated locust script (which lives
            # next to outputs/) can find parameters.csv without knowing about
            # the workspace tree.
            shutil.copy(UPLOADED_CSV_FILE, OUTPUTS_CSV_FILE)
            rows = list(csv.DictReader(io.StringIO(csv_data)))
            log(f"[INFO] CSV uploaded: {len(rows)} rows")
            self._json({"ok": True, "message": f"{len(rows)} row(s) loaded.", "rows": len(rows), "columns": list(rows[0].keys()) if rows else []})
            return

        # -- Upload CSV (form)
        if path == "/upload_csv":
            length   = int(self.headers.get("Content-Length", 0))
            csv_data = self.rfile.read(length).decode("utf-8", errors="replace")
            ensure_dirs()
            with open(UPLOADED_CSV_FILE, "w", encoding="utf-8") as f:
                f.write(csv_data)
            # Mirror into outputs/ so the generated locust script can find it
            # without having to know about the workspace tree layout.
            shutil.copy(UPLOADED_CSV_FILE, OUTPUTS_CSV_FILE)
            rows = list(csv.DictReader(io.StringIO(csv_data)))
            log(f"[INFO] CSV uploaded: {len(rows)} rows")
            self._json({"ok": True, "message": f"CSV uploaded — {len(rows)} row(s).", "rows": len(rows), "columns": list(rows[0].keys()) if rows else []})
            return

        # -- Define transaction groups (a.k.a. "pages") for nicer Locust stats.
        #    Body: { "groups": [{ "name": "...", "request_indices": [...] }, ...] }
        #    Persists to TRANSACTION_GROUPS_FILE; step4 reads this to prefix each
        #    request name and to emit a synthetic TXN aggregate event per group.
        if path == "/transaction_groups":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            summary = _har_request_summary()
            max_idx = summary.get("total", 0)
            if max_idx == 0:
                self._json({"ok": False, "error": "No HAR uploaded — cannot save groups."})
                return
            clean, warnings = _normalise_transaction_groups(body.get("groups") or [], max_idx)
            try:
                ensure_dirs()
                with open(TRANSACTION_GROUPS_FILE, "w", encoding="utf-8") as f:
                    json.dump({"groups": clean}, f, indent=2)
            except Exception as exc:
                self._json({"ok": False, "error": f"Could not save groups: {exc}"})
                return
            log(
                f"[INFO] Saved {len(clean)} transaction group(s); "
                f"{sum(len(g['request_indices']) for g in clean)} request(s) grouped."
            )
            self._json({
                "ok":       True,
                "message":  f"Saved {len(clean)} transaction group(s).",
                "groups":   clean,
                "warnings": warnings,
            })
            return

        # -- Select params — incrementally update the CSV plan.
        #
        # Body fields:
        #   selected_keys:           [str]  — params to (re-)assign in this save
        #   bundle_name:             str    — empty → write per-param files for
        #                                     selected params (split mode). Non-empty
        #                                     → write a single "<bundle_name>.csv"
        #                                     containing one column per selected param.
        #   merge_into_single_file:  bool   — legacy alias; true => bundle_name="_merged"
        #
        # Semantics:
        #   • Plan is updated IN-PLACE: only the selected params get rewritten.
        #     Params not in selected_keys keep their existing plan entries, so a
        #     previous bundle's CSV file is not touched.
        #   • A param can only live in ONE bundle. Saving it under a new bundle
        #     moves it; the old bundle's CSV is rewritten without that column,
        #     or deleted if it becomes empty.
        #   • selected_param_ids in state reflects the UNION of every param with
        #     a plan entry — so step4 emits a property for every bundled param.
        if path == "/select_params":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            ids = body.get("selected_keys", []) or []
            bundle_name_raw = body.get("bundle_name", "")
            if not isinstance(bundle_name_raw, str):
                bundle_name_raw = ""
            bundle_name = bundle_name_raw.strip()
            if not bundle_name and body.get("merge_into_single_file"):
                # Legacy alias for the old single-merge checkbox.
                bundle_name = "_merged"
            bundle_file = f"{bundle_name}.csv" if bundle_name else None

            # ── Load existing plan (incremental update; never wipe wholesale).
            existing_plan = read_json_file(
                PARAM_CSV_PLAN_FILE,
                {"layout": "split", "merged_file": None, "params": {}},
            )
            existing_plan.pop("ok", None)
            existing_plan.pop("error", None)
            plan_params: dict = dict(existing_plan.get("params") or {})

            # ── Load detected parameter definitions.
            param_data = read_json_file(PARAMETERS_FILE, {"parameters": []})
            all_params = param_data.get("parameters", []) or []
            selected_params = [p for p in all_params if p["key"] in ids]

            # Per-safe_var dedup (e.g. same path captured twice).
            seen_sv = set()
            uniq_selected = []
            for p in selected_params:
                if p["safe_var"] in seen_sv:
                    continue
                seen_sv.add(p["safe_var"])
                uniq_selected.append(p)

            # ── Load uploaded test-data CSV (if any) for value resolution.
            #   Column matching priority:
            #     1. exact safe_var
            #     2. exact leaf key (last JSON path segment, sans [n] indices)
            #     3. case-insensitive variants
            uploaded_rows: list[dict] = []
            uploaded_cols: list[str]  = []
            if os.path.exists(UPLOADED_CSV_FILE):
                try:
                    with open(UPLOADED_CSV_FILE, "r", encoding="utf-8") as f:
                        reader = csv.DictReader(f)
                        uploaded_rows = list(reader)
                        uploaded_cols = list(reader.fieldnames or [])
                except Exception as exc:
                    log(f"[WARN] Could not read uploaded parameters.csv: {exc}")

            def _leaf_key(full_path: str) -> str:
                import re as _re
                seg = full_path.split(".")[-1]
                return _re.sub(r"\[\d+\]", "", seg) or full_path

            def _resolve_upload_column(safe_var: str, full_path: str) -> str | None:
                if not uploaded_cols:
                    return None
                if safe_var in uploaded_cols:
                    return safe_var
                leaf = _leaf_key(full_path)
                if leaf in uploaded_cols:
                    return leaf
                lower_map = {c.lower(): c for c in uploaded_cols}
                if leaf.lower() in lower_map:
                    return lower_map[leaf.lower()]
                if safe_var.lower() in lower_map:
                    return lower_map[safe_var.lower()]
                return None

            def _resolve_values(p):
                safe_name = p["safe_var"]
                upload_col = _resolve_upload_column(safe_name, p["key"])
                if upload_col and uploaded_rows:
                    values = [row.get(upload_col, "") for row in uploaded_rows
                              if (row.get(upload_col, "") or "").strip()]
                    if not values:
                        values = [p["sample_value"]]
                    label = f"uploaded_csv:col={upload_col}:rows={len(values)}"
                else:
                    values = [p["sample_value"]]
                    label  = "sample_only"
                return values, label

            # ── Stage and output directories.
            # We mirror every param_files write into BOTH workspace/ and
            # outputs/ — the workspace copy is the staging area the next
            # /select_params call rewrites against; the outputs copy sits next
            # to the generated final_locust.py and is what Locust reads at
            # runtime. Keeping both in sync means a clean delete of either
            # location stays self-healing.
            _param_files_roots = (
                os.path.join(LOCUST_WORKSPACE_DIR, "param_files"),
                os.path.join(LOCUST_OUTPUTS_DIR,   "param_files"),
            )
            for pf_dir in _param_files_roots:
                os.makedirs(pf_dir, exist_ok=True)

            data_source_summary: dict[str, str] = {}

            # ── Apply this save to the plan.
            #
            # Case A: bundle_name set → ALL selected params join "<bundle>.csv".
            #         Any params PREVIOUSLY in this bundle but not in the new
            #         selection are evicted (their plan entry is dropped so they
            #         revert to split-mode defaults).
            # Case B: bundle_name empty → each selected param gets its own
            #         "<safe_var>.csv" entry; other bundles untouched.
            if bundle_name:
                # Drop members of this bundle that the user no longer wants.
                selected_sv = {p["safe_var"] for p in uniq_selected}
                for sv, entry in list(plan_params.items()):
                    if entry.get("file") == bundle_file and sv not in selected_sv:
                        plan_params.pop(sv, None)
                # (Re-)assign selected params to this bundle.
                for p in uniq_selected:
                    plan_params[p["safe_var"]] = {
                        "file":   bundle_file,
                        "column": p["csv_column"],
                    }
            else:
                # Split mode for selected params only. Other params untouched.
                for p in uniq_selected:
                    plan_params[p["safe_var"]] = {
                        "file":   f"{p['safe_var']}.csv",
                        "column": p["csv_column"],
                    }

            # ── Derive bundle membership view: {file: [safe_vars...]}.
            bundles: dict[str, list[str]] = {}
            for sv, entry in plan_params.items():
                bundles.setdefault(entry["file"], []).append(sv)

            # ── (Re-)write the CSV file(s) affected by this save.
            params_by_sv = {p["safe_var"]: p for p in all_params}

            def _write_csv(file_name: str, member_svs: list[str]):
                columns = []
                value_lists = []
                for sv in member_svs:
                    p = params_by_sv.get(sv)
                    if p is None:
                        continue
                    values, label = _resolve_values(p)
                    data_source_summary[sv] = label
                    columns.append(plan_params[sv]["column"])
                    value_lists.append(values)
                if not columns:
                    return None
                max_rows = max((len(v) for v in value_lists), default=1)
                for pf_dir in _param_files_roots:
                    fpath = os.path.join(pf_dir, file_name)
                    with open(fpath, "w", newline="", encoding="utf-8") as f:
                        writer = csv.writer(f)
                        writer.writerow(columns)
                        for i in range(max_rows):
                            writer.writerow([
                                vl[i % len(vl)] if vl else ""
                                for vl in value_lists
                            ])
                return file_name

            affected_files: list[str] = []
            if bundle_name:
                if bundle_file in bundles:
                    w = _write_csv(bundle_file, sorted(bundles[bundle_file]))
                    if w: affected_files.append(w)
                else:
                    # Selection was empty — the bundle no longer exists. Remove file.
                    for pf_dir in _param_files_roots:
                        fpath = os.path.join(pf_dir, bundle_file)
                        if os.path.exists(fpath):
                            try: os.remove(fpath)
                            except Exception: pass
            else:
                # Write per-param files for the newly-split params only.
                for p in uniq_selected:
                    name = f"{p['safe_var']}.csv"
                    w = _write_csv(name, [p["safe_var"]])
                    if w: affected_files.append(w)

            # If a param moved bundles, the OLD bundle's CSV needs rewriting
            # (without that column). Sweep all bundle files referenced by the
            # plan and rewrite any that lost members in this save.
            other_files_to_rewrite = set(bundles.keys()) - {bundle_file} if bundle_name else set(bundles.keys())
            # Only rewrite "shared" bundles (more than one member) when their
            # membership might have changed. Cheap heuristic: rewrite them all.
            for f_other in sorted(other_files_to_rewrite):
                members = sorted(bundles.get(f_other, []))
                if len(members) > 1:
                    _write_csv(f_other, members)

            # ── Cleanup: remove any stray CSV files no longer referenced by the plan.
            #    Track the OUTPUTS-side deletions in removed_stale because that's
            #    the copy the user-visible script reads from; deleting stale
            #    workspace copies is just hygiene.
            outputs_pf_dir = os.path.join(LOCUST_OUTPUTS_DIR, "param_files")
            referenced = set(bundles.keys())
            removed_stale: list[str] = []
            for pf_dir in _param_files_roots:
                try:
                    for fname in os.listdir(pf_dir):
                        if not fname.lower().endswith(".csv"):
                            continue
                        if fname in referenced:
                            continue
                        fpath = os.path.join(pf_dir, fname)
                        if os.path.isfile(fpath):
                            try:
                                os.remove(fpath)
                                if pf_dir == outputs_pf_dir:
                                    removed_stale.append(fname)
                            except Exception as exc:
                                log(f"[WARN] Could not remove stale {fpath}: {exc}")
                except FileNotFoundError:
                    pass

            # ── Persist plan and state.
            layout = (
                "merged" if (len(bundles) == 1 and bundle_name == "_merged")
                else "bundled" if any(f != f"{sv}.csv" for sv, e in plan_params.items() for f in [e["file"]])
                else "split"
            )
            plan_out = {
                "layout":      layout,
                "merged_file": "_merged.csv" if layout == "merged" else None,
                "params":      plan_params,
                "bundles":     {f: sorted(svs) for f, svs in bundles.items()},
            }
            try:
                with open(PARAM_CSV_PLAN_FILE, "w", encoding="utf-8") as f:
                    json.dump(plan_out, f, indent=2)
            except Exception as exc:
                log(f"[WARN] Could not write {PARAM_CSV_PLAN_FILE}: {exc}")

            # selected_param_ids reflects the UNION of every param with a plan entry
            # so step4 emits a property for each.
            union_keys = sorted({
                k for k, p_def in [(p["key"], p) for p in all_params]
                if p_def["safe_var"] in plan_params
            })
            state = read_state()
            state["selected_param_ids"] = union_keys
            state["merge_params"]       = bool(bundle_name == "_merged")
            write_state(state)

            log(
                f"[INFO] /select_params: {len(uniq_selected)} param(s) -> "
                f"{'bundle ' + repr(bundle_file) if bundle_name else 'split files'}; "
                f"plan has {len(plan_params)} param(s) across {len(bundles)} file(s); "
                f"{len(removed_stale)} stale file(s) cleared."
            )
            msg_parts = []
            if bundle_name:
                msg_parts.append(f"Saved {len(uniq_selected)} param(s) to bundle '{bundle_file}'.")
            else:
                msg_parts.append(f"Saved {len(uniq_selected)} param(s) as split CSV file(s).")
            msg_parts.append(f"Plan now has {len(plan_params)} param(s) across {len(bundles)} file(s).")

            self._json({
                "ok":                  True,
                "message":             " ".join(msg_parts),
                "layout":              layout,
                "bundle_name":         bundle_name or None,
                "bundle_file":         bundle_file,
                "generated_files":     sorted(affected_files),
                "bundles":             plan_out["bundles"],
                "removed_stale":       removed_stale,
                "data_source_summary": data_source_summary,
            })
            return

        # -- Select candidates (called from UI candidate table)
        if path == "/select_candidates":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            ids    = body.get("selected_ids", [])
            state  = read_state()
            state["selected_candidate_ids"] = ids
            write_state(state)
            self._json({"ok": True, "message": f"{len(ids)} candidate(s) selected."})
            return

        # -- Run step
        if path.startswith("/run_step/"):
            try:
                step = int(path.split("/")[-1])
            except ValueError:
                self._json({"ok": False, "error": "Invalid step number."}, HTTPStatus.BAD_REQUEST)
                return

            state = read_state()

            if not can_run_step(state, step):
                self._json(
                    {
                        "ok": False,
                        "error": f"Step {step} is blocked. Complete previous steps first.",
                        "details": {"logs": [f"Step {step} is blocked by prerequisite checks."]},
                    },
                    HTTPStatus.CONFLICT,
                )
                return

            start = time.time()
            try:
                if step == 1:
                    result = step1_health_check.run()
                    state["health_check"] = result["ok"]

                elif step == 2:
                    result = step2_upload_validate_har.run(PRIMARY_HAR)
                    state["har_valid"] = result["ok"]

                elif step == 3:
                    result = step3_analyze_har.run(PRIMARY_HAR)
                    state["har_analyzed"] = result["ok"]

                elif step == 4:
                    result = step4_generate_final.run(
                        PRIMARY_HAR,
                        selected_candidate_ids=state.get("selected_candidate_ids"),
                        selected_param_ids=state.get("selected_param_ids"),
                    )
                    state["locust_generated"] = result["ok"]

                elif step == 5:
                    result = step5_validate_locust.run()
                    # ok=True even with warnings — let the UI display them
                    state["locust_validated"] = result["ok"]

                elif step == 6:
                    result = step6_launch_locust.run()

                else:
                    result = {"ok": False, "error": "Invalid step number."}
            except Exception:
                tb = traceback.format_exc()
                result = {
                    "ok": False,
                    "error": f"Step {step} crashed unexpectedly.",
                    "details": {"logs": tb.strip().splitlines()},
                }

            result["duration_ms"] = int((time.time() - start) * 1000)
            if not result.get("ok"):
                details = result.setdefault("details", {})
                if isinstance(details, dict) and not details.get("logs"):
                    details["logs"] = [result.get("error", "Step failed without details.")]
            append_log(state, step, result)
            write_state(state)
            self._json(result)
            return

        self._json({"ok": False, "error": "Unknown endpoint."}, HTTPStatus.NOT_FOUND)


# ── Entry point ───────────────────────────────────────────────────────────────

def _shutdown_cleanup() -> None:
    """Best-effort cleanup that runs when the server stops.

    Currently this just purges ``__pycache__`` directories so the project
    tree stays tidy. It's wired into:
      • ``atexit`` — catches normal interpreter exit.
      • SIGINT / SIGTERM — catches Ctrl-C and most termination signals.
    Idempotent — safe to invoke more than once (the second call simply
    finds nothing to do).
    """
    try:
        log("[INFO] Server shutting down -- running cleanup tasks...")
        purge_pycache(BASE_DIR, verbose=True)
    except Exception as exc:  # never let cleanup mask the real exit reason
        try:
            log(f"[WARN] Shutdown cleanup failed: {exc}")
        except Exception:
            pass


def _install_shutdown_handlers() -> None:
    """Register ``_shutdown_cleanup`` for ``atexit`` and the usual termination
    signals. Signal registration is best-effort (some signals don't exist on
    every platform — e.g. SIGTERM behaves differently on Windows)."""
    atexit.register(_shutdown_cleanup)

    def _sig_handler(signum, _frame):
        # Run cleanup once, then re-raise default behaviour so the process
        # actually exits with the proper exit code.
        _shutdown_cleanup()
        # Restore default handler and re-raise so KeyboardInterrupt etc.
        # propagate naturally (atexit will then be a no-op for cleanup).
        try:
            signal.signal(signum, signal.SIG_DFL)
        except Exception:
            pass
        raise SystemExit(0)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _sig_handler)
        except (ValueError, OSError):
            # Some signals can't be set outside the main thread or on Windows;
            # atexit will still catch most exits.
            pass


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    ensure_dirs()
    if not os.path.exists(STATE_FILE):
        write_state(default_state())

    _install_shutdown_handlers()

    log("=" * 55)
    log("  PerfStudio — Performance Testing Suite")
    log(f"  http://{host}:{port}")
    log("=" * 55)
    log("[INFO] __pycache__ auto-cleanup is ENABLED (runs on shutdown).")

    httpd = HTTPServer((host, port), AppHandler)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("[INFO] KeyboardInterrupt received; stopping server...")
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
        # _shutdown_cleanup also runs via atexit, but invoking it here as well
        # guarantees ordering relative to the "Bye" log line.
        _shutdown_cleanup()
        log("[INFO] Server stopped.")


# ---------------------------------------------------------------------------
# Auto-reload supervisor
#
# When ``python server.py`` is invoked with no special flags the script
# becomes a *supervisor* that spawns ``python server.py --child`` and watches
# every ``*.py`` file under the project tree. When any file's mtime changes
# the child is terminated and respawned so the running server always reflects
# what is on disk. This is what avoids the recurring "I edited the file but
# the running process is still on old code" trap we kept hitting.
#
# Pass ``--no-reload`` to skip the supervisor entirely (single process), or
# ``--child`` to run the server in child mode (used internally by the
# supervisor).
# ---------------------------------------------------------------------------

_RELOAD_IGNORE_DIRS = {
    "__pycache__", ".git", ".hg", ".idea", ".vscode",
    "workspace", "terminals", "screenshots",
    "node_modules", ".pytest_cache", ".mypy_cache",
}


def _iter_watched_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in _RELOAD_IGNORE_DIRS
            and not d.startswith("recordings_")
            and not d.startswith("output")
        ]
        for fn in filenames:
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def _snapshot_mtimes(root: str) -> dict:
    snap = {}
    for path in _iter_watched_files(root):
        try:
            snap[path] = os.path.getmtime(path)
        except OSError:
            pass
    return snap


def _supervisor_main() -> None:
    import subprocess
    import time

    project_root = os.path.dirname(os.path.abspath(__file__))
    log("=" * 55)
    log("  HAR → Locust  (auto-reload supervisor)")
    log("  watching *.py files under " + project_root)
    log("  pass --no-reload to disable")
    log("=" * 55)

    cmd = [sys.executable, os.path.abspath(__file__), "--child"]

    def _spawn():
        # creationflags=0 → child shares console so Ctrl+C still reaches it
        # if user presses it; we handle KeyboardInterrupt below anyway.
        return subprocess.Popen(cmd, cwd=project_root)

    child = _spawn()
    mtimes = _snapshot_mtimes(project_root)
    changed_recently = 0.0

    try:
        while True:
            time.sleep(0.8)
            # If the child died on its own (crash, manual kill), respawn.
            if child.poll() is not None:
                log(f"[reload] child exited with code {child.returncode}; "
                    f"respawning in 1s ...")
                time.sleep(1.0)
                child = _spawn()
                mtimes = _snapshot_mtimes(project_root)
                continue

            current = _snapshot_mtimes(project_root)
            changed = []
            for path, mt in current.items():
                old = mtimes.get(path)
                if old is None or mt > old + 0.001:
                    changed.append(path)
            removed = [p for p in mtimes if p not in current]

            if changed or removed:
                # Debounce: editors often write in two stages. Wait until the
                # filesystem has been quiet for ~0.8s before restarting.
                now = time.time()
                if now - changed_recently < 0.8:
                    mtimes = current
                    changed_recently = now
                    continue
                changed_recently = now
                rel = [os.path.relpath(p, project_root) for p in changed[:5]]
                more = "" if len(changed) <= 5 else f" (+{len(changed)-5} more)"
                log(f"[reload] change detected: {', '.join(rel)}{more}")
                try:
                    child.terminate()
                    try:
                        child.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        log("[reload] child did not exit in 5s; killing.")
                        child.kill()
                        child.wait(timeout=3.0)
                except Exception as exc:
                    log(f"[reload] error terminating child: {exc}")
                child = _spawn()
                mtimes = _snapshot_mtimes(project_root)
    except KeyboardInterrupt:
        log("[reload] supervisor interrupted; stopping child ...")
        try:
            child.terminate()
            child.wait(timeout=5.0)
        except Exception:
            try:
                child.kill()
            except Exception:
                pass
        log("[reload] supervisor exiting.")


if __name__ == "__main__":
    args = set(sys.argv[1:])
    if "--child" in args:
        # Direct server run (no supervisor). This branch is what the parent
        # supervisor spawns; it's also useful for one-shot debugging.
        run_server()
    elif "--no-reload" in args:
        run_server()
    else:
        _supervisor_main()
