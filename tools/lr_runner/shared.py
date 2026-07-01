"""Paths, constants, state schema, and LoadRunner-install detection for
the LR Runner tool.

All filesystem paths are anchored to *this file's package* so the whole
tool is relocatable — drop ``tools/lr_runner/`` anywhere on PYTHONPATH
and it keeps working. There is NO overlap with ``tools/loadrunner/``;
the only thing the two share is a one-way handoff: when the user clicks
"Use last correlated script" we *copy* (never move/mutate) the export
zip from ``tools/loadrunner/outputs/loadrunner_export.zip`` into our
workspace.

State schema (``workspace/state.json``) is a single JSON document with
one entry per pipeline stage plus three sticky sub-trees:

    * ``lr_install`` — cached result of detect_lr_install()
    * ``script``     — info about the currently loaded script
    * ``scenario`` / ``execution`` / ``report`` — per-stage outputs

The schema version (``schema`` field) lets future migrations bail out
cleanly if a user has an older state.json lying around."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from typing import Optional

# ── Filesystem layout (per-tool, fully isolated) ───────────────────────────
LR_RUNNER_PKG_DIR   = os.path.dirname(os.path.abspath(__file__))
# Walk up two parents to reach the project root; we only use it to locate
# the sibling ``tools/loadrunner/outputs/`` for the "use last correlated"
# handoff. Nothing else outside our own package is touched.
HAR2LOCUST_ROOT     = os.path.dirname(os.path.dirname(LR_RUNNER_PKG_DIR))

LR_RUNNER_WORKSPACE = os.path.join(LR_RUNNER_PKG_DIR, "workspace")
LR_RUNNER_OUTPUTS   = os.path.join(LR_RUNNER_PKG_DIR, "outputs")
LR_RUNNER_STATIC    = os.path.join(LR_RUNNER_PKG_DIR, "static")

# Sub-dirs inside the workspace.
LR_RUNNER_SCRIPT_DIR  = os.path.join(LR_RUNNER_WORKSPACE, "script")     # LEGACY single-script slot (kept for back-compat)
# Multi-script library root — one folder per imported script (id == folder
# name). The legacy ``script/`` slot above is mirrored to ``scripts/<id>/``
# when scripts[] has exactly one entry, so callers that still walk the old
# location keep working without change. New callers should resolve a
# script_dir via ``library_script_dir(script_id)``.
LR_RUNNER_SCRIPTS_ROOT = os.path.join(LR_RUNNER_WORKSPACE, "scripts")
LR_RUNNER_SCRIPTS_MANIFEST = os.path.join(LR_RUNNER_WORKSPACE, "scripts.json")
LR_RUNNER_RESULTS_DIR = os.path.join(LR_RUNNER_WORKSPACE, "results")    # Wlrun.exe results
# Per-stage log directories. Each stage writes its full stdout/stderr
# capture under its own folder so the UI can offer a "view full log"
# link from the per-stage banner. Keeping them separate also means
# Reset can selectively wipe (e.g. clear replay logs but keep results).
LR_RUNNER_REPLAY_LOG_DIR = os.path.join(LR_RUNNER_WORKSPACE, "replay_logs")
LR_RUNNER_RUN_LOG_DIR    = os.path.join(LR_RUNNER_WORKSPACE, "run_logs")
LR_RUNNER_REPORT_LOG_DIR = os.path.join(LR_RUNNER_WORKSPACE, "report_logs")

# Single-file artefacts.
LR_RUNNER_STATE_FILE   = os.path.join(LR_RUNNER_WORKSPACE, "state.json")
LR_RUNNER_SCRIPT_ZIP   = os.path.join(LR_RUNNER_WORKSPACE, "script.zip") # raw upload (kept for re-extract)
LR_RUNNER_SCENARIO_LRS = os.path.join(LR_RUNNER_OUTPUTS,   "scenario.lrs")
LR_RUNNER_RUN_README   = os.path.join(LR_RUNNER_OUTPUTS,   "RUN_INSTRUCTIONS.txt")
LR_RUNNER_BUNDLE_ZIP   = os.path.join(LR_RUNNER_OUTPUTS,   "lr_runner_bundle.zip")
LR_RUNNER_REPORT_HTML  = os.path.join(LR_RUNNER_OUTPUTS,   "report.html")

# Sibling-tool handoff: the only path outside our package we ever read.
# Stays a *constant* (not computed inside a function) so it's grep-able.
LR_CORRELATED_EXPORT_ZIP = os.path.join(
    HAR2LOCUST_ROOT, "tools", "loadrunner", "outputs", "loadrunner_export.zip"
)

# ── Persistent scenario library ───────────────────────────────────────────
# Mirrors the recorder library — saved scenarios survive both
# /lrr/reset and server restarts. Each entry is a folder containing the
# generated .lrs, RUN_INSTRUCTIONS.txt, bundle zip and a meta.json with
# the runtime settings used to create it (vusers, ramp, duration, etc.).
LR_RUNNER_LIBRARY_DIR  = os.path.join(LR_RUNNER_WORKSPACE, "library")

# ── Persistent test-run history ──────────────────────────────────────────
# Auto-archive of every successful Stage 4 / report run so the user can
# come back later, open an old report, and compare against today's run.
# Lives at ``tools/lr_runner/history/`` — a SIBLING of workspace, outputs
# and library, deliberately OUTSIDE the workspace so the existing
# ``/lrr/reset`` wipe path (which already preserves ``library/``) leaves
# every saved run alone. Same isolation discipline as the Enhance and
# scenario libraries: persistence first, destructive operations require
# explicit user intent.
#
# Each archived run lives in ``history/<run_dir>/`` containing:
#   meta.json                <- scenario + run summary + headline metrics
#                               (read by the listing UI WITHOUT having to
#                               re-parse report.html on every refresh)
#   report.html              <- the analysisui.exe HTML output
#   metrics.json             <- full parse_report_html() result
#   stdout.log               <- analysisui.exe stdout (best-effort copy)
#   scenario_state.json      <- snapshot of state["scenario"]
#   execution_state.json     <- snapshot of state["execution"]
#
# The dir name format is ``run_<YYYYMMDDTHHMMSS>_<scenario>_<short>`` —
# sortable, human-readable, and unique per save. Auto-archive is wired
# at the END of stage4_report.run() so saving is invisible to the user
# (no extra click). The list / view / compare / delete UI is on the
# Report stage panel.
LR_RUNNER_HISTORY_DIR  = os.path.join(LR_RUNNER_PKG_DIR, "history")


# ── Pipeline stages ────────────────────────────────────────────────────────
# Order matters: stage N can only run if stage N-1 finished ``ok``.
# Names match the keys in ``state['stages']`` and the data-stage attribute
# on each panel in the UI.
STAGE_IDS = (
    "prepare",   # Stage 0: load the script (last correlated OR upload) + detect LR
    "scenario",  # Stage 1: build .lrs + RUN_INSTRUCTIONS.txt + bundle.zip
    "validate",  # Stage 2: mdrv.exe replay (1 vuser smoke test)
    "execute",   # Stage 3: Wlrun.exe headless run
    "report",    # Stage 4: analysisui.exe → HTML
)

STAGE_LABELS = {
    "prepare":  "Prepare script",
    "scenario": "Build scenario",
    "validate": "Validate (replay)",
    "execute":  "Execute load test",
    "report":   "Generate report",
}


# ── LoadRunner binary detection ────────────────────────────────────────────
# We look in three places, in this order: ``PATH``, the well-known install
# directories under ``Program Files (x86)``, and an ``LR_BIN`` env override
# the user can set if they have a non-standard layout. First hit wins.
#
# The check is *cheap and safe* — we never invoke the binary, only stat the
# file. That keeps it fast enough to call on every /lrr/state poll if we
# ever want to (currently we only call it from Stage 0 and cache the
# result in state.json).

_LR_BINARIES = ("mdrv.exe", "Wlrun.exe", "analysisui.exe")

# Standard install roots for OpenText / Micro Focus LoadRunner across
# the last several major versions. We probe each ``<root>\bin\`` for the
# binaries. Order: 64-bit first because that's the modern default.
_LR_INSTALL_ROOTS = (
    r"C:\Program Files\OpenText\LoadRunner",
    r"C:\Program Files\Micro Focus\LoadRunner",
    r"C:\Program Files (x86)\OpenText\LoadRunner",
    r"C:\Program Files (x86)\Micro Focus\LoadRunner",
    r"C:\Program Files (x86)\HP\LoadRunner",
    r"C:\Program Files\HP\LoadRunner",
)


def _try_path(directory: str, name: str) -> Optional[str]:
    """Return the absolute path if ``directory/name`` exists, else None."""
    if not directory:
        return None
    candidate = os.path.join(directory, name)
    return candidate if os.path.isfile(candidate) else None


def detect_lr_install() -> dict:
    """Find LoadRunner on the local machine. Returns a dict with:

        {
            "detected":   bool,
            "lr_root":    "<path or None>",
            "bin_dir":    "<path or None>",
            "mdrv":       "<full path or None>",
            "wlrun":      "<full path or None>",
            "analysisui": "<full path or None>",
            "version":    "<string or None>",
            "source":     "env|registry|programfiles|path|none",
        }

    ``detected`` is True only if *all three* binaries were found in the
    same ``bin\\`` directory — having mdrv.exe but no Wlrun.exe means we
    can validate but not execute, and the UI surfaces that asymmetry
    directly instead of pretending the install is healthy."""
    result = {
        "detected":   False,
        "lr_root":    None,
        "bin_dir":    None,
        "mdrv":       None,
        "wlrun":      None,
        "analysisui": None,
        "version":    None,
        "source":     "none",
    }

    candidates: list[tuple[str, str]] = []  # (source-tag, bin-dir)

    # 1. Explicit user override via env. Highest priority because it's
    #    the only way to point at a non-standard install.
    env_bin = os.environ.get("LR_BIN")
    if env_bin:
        candidates.append(("env", env_bin))

    # 2. Standard install roots. We check ``<root>\bin`` for each. The
    #    list is small enough that linear probing is fine.
    for root in _LR_INSTALL_ROOTS:
        candidates.append(("programfiles", os.path.join(root, "bin")))

    # 3. ``PATH`` lookup as a final fallback — shutil.which honours
    #    PATHEXT on Windows so this picks up mdrv.exe even if it was
    #    added to PATH without the extension.
    which_mdrv = shutil.which("mdrv.exe") or shutil.which("mdrv")
    if which_mdrv:
        candidates.append(("path", os.path.dirname(which_mdrv)))

    for source, bin_dir in candidates:
        mdrv  = _try_path(bin_dir, "mdrv.exe")
        wlrun = _try_path(bin_dir, "Wlrun.exe")
        anui  = _try_path(bin_dir, "analysisui.exe")
        if mdrv and wlrun and anui:
            # All three present — this is our install. Try to derive a
            # version string from the parent dir name (e.g.
            # ``LoadRunner 2023\bin`` → "2023"), best-effort only.
            lr_root = os.path.dirname(bin_dir)
            version = _read_lr_version(lr_root)
            result.update({
                "detected":   True,
                "lr_root":    lr_root,
                "bin_dir":    bin_dir,
                "mdrv":       mdrv,
                "wlrun":      wlrun,
                "analysisui": anui,
                "version":    version,
                "source":     source,
            })
            return result

    # No complete install found. Surface what we *did* find so the UI
    # can give a precise hint ("mdrv found but Wlrun missing").
    for _, bin_dir in candidates:
        mdrv  = _try_path(bin_dir, "mdrv.exe")
        wlrun = _try_path(bin_dir, "Wlrun.exe")
        anui  = _try_path(bin_dir, "analysisui.exe")
        if mdrv or wlrun or anui:
            result.update({
                "bin_dir":    bin_dir,
                "mdrv":       mdrv,
                "wlrun":      wlrun,
                "analysisui": anui,
                "source":     "partial",
            })
            return result

    return result


def _read_lr_version(lr_root: str) -> Optional[str]:
    """Best-effort version string. We try the trailing path component
    first (``…\\LoadRunner 2023\\`` → "2023") and fall back to None.
    We deliberately don't shell out to mdrv.exe -- that would slow the
    health check and is unnecessary for the UI label."""
    if not lr_root:
        return None
    tail = os.path.basename(lr_root.rstrip("\\/"))
    if not tail:
        return None
    # Strip the "LoadRunner " prefix so we end up with just the year/number.
    for prefix in ("LoadRunner ", "loadrunner ", "LoadRunner_"):
        if tail.startswith(prefix):
            return tail[len(prefix):].strip() or None
    # If the tail is bare "LoadRunner" (no version segment in the path),
    # don't echo that back as the version — callers prepend the word
    # "LoadRunner" themselves, so we'd end up with "LoadRunner LoadRunner".
    if tail.lower() == "loadrunner":
        return None
    return tail or None


# ── State helpers ──────────────────────────────────────────────────────────
# We persist a single JSON document and load/save it through tiny helpers
# so the rest of the code never sees a half-written file. Same pattern
# as ``tools/loadrunner_api_builder/state.py`` but inlined here because
# our schema is small enough not to warrant a separate module.

# Bump when the on-disk schema changes in a way old readers can't handle.
# v1 → Phase-1 skeleton (prepare + scenario only).
# v2 → Phase 2: added validation/execution/report sub-trees with rich
#      per-run fields (pid, log_path, findings, lrr_path, etc.).
# v3 → Multi-script: added top-level ``scripts: [...]`` library and
#      ``scenario.groups: [...]`` per-group config. Legacy ``script``
#      and ``scenario.vusers/pacing_sec/...`` are KEPT and used as a
#      fallback by ``resolve_scenario_groups()`` so v2 state.json files
#      still run end-to-end without manual migration.
SCHEMA_VERSION = 3


def ensure_lr_runner_dirs() -> None:
    """Create workspace + outputs (and sub-dirs) if missing. Cheap;
    called from the server's startup hook and from every endpoint that
    writes a file, so a manually-deleted directory doesn't break the
    next request."""
    for d in (LR_RUNNER_WORKSPACE, LR_RUNNER_OUTPUTS,
              LR_RUNNER_SCRIPT_DIR, LR_RUNNER_SCRIPTS_ROOT,
              LR_RUNNER_RESULTS_DIR,
              LR_RUNNER_REPLAY_LOG_DIR, LR_RUNNER_RUN_LOG_DIR,
              LR_RUNNER_REPORT_LOG_DIR, LR_RUNNER_LIBRARY_DIR,
              LR_RUNNER_HISTORY_DIR):
        os.makedirs(d, exist_ok=True)


def default_state() -> dict:
    """Initial state — every stage ``pending``, no script loaded, no
    LR-install info yet. Sensible defaults for the scenario form so the
    UI can render without making the user fill in every field."""
    return {
        "schema": SCHEMA_VERSION,
        "stages": {sid: {"status": "pending", "message": "", "ts": None}
                   for sid in STAGE_IDS},
        "lr_install": {
            "detected":   False,
            "lr_root":    None,
            "bin_dir":    None,
            "mdrv":       None,
            "wlrun":      None,
            "analysisui": None,
            "version":    None,
            "source":     "none",
        },
        "script": {
            "source":      None,   # "last_correlated" | "upload"
            "zip_path":    None,
            "name":        None,
            "size":        0,
            "file_count":  0,
            "action_c":    None,   # path to Action.c inside the unpacked dir
            "imported_at": None,
        },
        # Multi-script library — list of scripts available to this scenario.
        # Each entry is a fully-resolved script slot under
        # ``LR_RUNNER_SCRIPTS_ROOT/<id>/``. Empty by default; populated by
        # ``library_add_script()`` from Stage 0.
        "scripts": [],
        "scenario": {
            "vusers":          10,
            "ramp_up_sec":     60,
            "duration_sec":    600,
            "ramp_down_sec":   30,
            "pacing_sec":      1,
            "think_time_mode": "as_recorded",   # | "ignore" | "random"
            # Gap 5: per-Vuser action loops. Most tests are driven by
            # duration_sec instead, but iteration-driven runs are a
            # valid alternate model (especially for smoke tests
            # measuring throughput at a fixed work-unit count). Default
            # 1 matches the recorder's _DEFAULT_USP.
            "iterations":      1,
            # Gap 5: VuGen log verbosity. Maps to the script's
            # default.cfg [Log] section. Three levels chosen for the
            # UI dropdown:
            #   * disabled  -> no replay log (fastest, lowest disk)
            #   * brief     -> message-level only (default)
            #   * extended  -> Full request/response trace (largest
            #                  log; only enable for debugging).
            "log_level":       "brief",
            "scenario_name":   "LRRunnerScenario",
            "load_generator":  "localhost",
            "lrs_path":        None,
            "bundle_path":     None,
            "generated_at":    None,
            # Multi-script: per-group config. Each group binds one script
            # to its own vuser count + per-group runtime knobs (pacing,
            # think_time_mode, iterations, log_level). Empty by default;
            # ``resolve_scenario_groups()`` synthesises a single-group
            # fallback from the legacy fields above when this is empty,
            # so existing single-script setups need no migration.
            #
            # Shape::
            #     [{"id": "grp_login", "script_id": "scr_ab12cd34",
            #       "vusers": 10, "pacing_sec": 1,
            #       "think_time_mode": "as_recorded", "iterations": 1,
            #       "log_level": "brief", "run_mode": "Continuous"}, ...]
            "groups":          [],
        },
        "validation": {
            # Last Stage 2 (mdrv.exe replay) outcome. Carried in state
            # so the UI can render the findings table after a refresh
            # without re-running the replay.
            "run_at":      None,
            "log_path":    None,
            "exit_code":   None,
            "elapsed_sec": 0.0,
            "timed_out":   False,
            "error_count": 0,
            "warn_count":  0,
            "findings":    [],   # [{"severity":..,"code":..,"line":..,"text":..}]
            "trace_count": 0,    # how many lines were in the log
        },
        "execution": {
            "run_id":       None,
            "pid":          None,
            "started_at":   None,
            "ended_at":     None,
            "exit_code":    None,
            "log_path":     None,
            "results_dir":  None,
            "lrr_path":     None,
            "status":       "idle",   # idle | running | finished | failed | cancelled
            "tail_offset":  0,        # bytes already streamed to the UI
        },
        "report": {
            "html_path":    None,
            "log_path":     None,
            "generated_at": None,
            "exit_code":    None,
            "elapsed_sec":  0.0,
        },
    }


def load_state() -> dict:
    """Load the persisted state, falling back to ``default_state()`` if
    the file is missing or unreadable. Merges with defaults so a state
    file written by an older schema still produces a complete dict
    (no KeyError downstream)."""
    if not os.path.exists(LR_RUNNER_STATE_FILE):
        return default_state()
    try:
        with open(LR_RUNNER_STATE_FILE, encoding="utf-8") as fh:
            stored = json.load(fh)
    except Exception:
        return default_state()
    base = default_state()
    # Shallow-merge top-level keys + a deep-merge for ``stages`` and the
    # known sub-trees so we never lose a default field that the caller
    # forgot to include.
    for key, default_val in base.items():
        if key not in stored:
            stored[key] = default_val
        elif isinstance(default_val, dict) and isinstance(stored[key], dict):
            merged = dict(default_val)
            merged.update(stored[key])
            stored[key] = merged
    return stored


def save_state(state: dict) -> None:
    """Persist ``state`` atomically. Writes to a tempfile first so a
    crash mid-write can't leave behind a half-written JSON document."""
    ensure_lr_runner_dirs()
    tmp = LR_RUNNER_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, LR_RUNNER_STATE_FILE)


# ── Cross-thread state lock ────────────────────────────────────────────────
#
# Single re-entrant lock for serialising load_state → mutate → save_state
# sequences across threads. Originally the runner only mutated state from
# the HTTPServer's single-threaded request handler — no concurrency, no
# lock needed. The Stage 3 supervisor daemon (added 2026-06-15) runs a
# server-side poll loop that advances the headless run independently of
# UI polls, so we now have two writers that can race on state.json.
#
# Using ``RLock`` so the same thread can re-enter the critical section
# (e.g. an HTTP handler that already holds the lock and then calls a
# helper that also takes it). The lock guards the read-modify-write
# window; pure reads can skip it because ``load_state`` itself is atomic
# (a single ``json.load`` against an os.replace-written file).
LR_STATE_LOCK = threading.RLock()


def now_iso() -> str:
    """ISO-8601 UTC timestamp — used in every stage's ``ts`` field so
    the UI can render relative times consistently."""
    return datetime.now(timezone.utc).isoformat()


def mark_stage(state: dict, stage_id: str, status: str,
               message: str = "") -> None:
    """Mutate ``state`` in place to record a stage result. ``status``
    is one of ``pending`` / ``running`` / ``ok`` / ``error`` / ``skipped``.
    Callers still need to ``save_state(state)`` afterwards."""
    if stage_id not in STAGE_IDS:
        raise ValueError(f"Unknown stage_id: {stage_id!r}")
    state.setdefault("stages", {})[stage_id] = {
        "status":  status,
        "message": message,
        "ts":      now_iso(),
    }


def previous_stage_ok(state: dict, stage_id: str) -> bool:
    """Return True if every stage before ``stage_id`` finished ``ok``.
    Stage 0 (``prepare``) has no prerequisites and always returns True.
    Used by handlers to short-circuit out-of-order POSTs with a 400."""
    if stage_id not in STAGE_IDS:
        return False
    idx = STAGE_IDS.index(stage_id)
    if idx == 0:
        return True
    stages = state.get("stages") or {}
    for sid in STAGE_IDS[:idx]:
        if stages.get(sid, {}).get("status") != "ok":
            return False
    return True


def invalidate_stages_after(state: dict, stage_id: str, *,
                            reason: str = "") -> list[str]:
    """Reset every stage AFTER ``stage_id`` back to ``pending`` and
    drop the stale per-stage data subtrees.

    Why this exists
    ---------------
    Re-running Stage 0 (Prepare) imports a NEW script into the
    workspace, but the existing ``state["stages"]["scenario"]`` /
    ``"validate"`` / ``"execute"`` / ``"report"`` entries still show
    ``status: ok`` from the PREVIOUS script. The UI then renders all
    pills as green, the user clicks "Build scenario", and Stage 1
    silently re-uses stale ``state["scenario"]["groups"]`` /
    ``state["validation"]["groups"]`` references that point at
    library slots that no longer exist — manifesting as the
    user-reported "Scenario creation fails after re-prepare /
    re-import" bug.

    Calling this helper after a successful Prepare (or after any
    upstream stage that semantically invalidates everything below
    it) puts the downstream stages back into a clean ``pending``
    state and trims the stale data subtrees so subsequent re-runs
    start from a known-empty footing.

    What we DON'T touch
    -------------------
    * ``state["scripts"]`` — the library catalogue is owned by
      Stage 0 itself; clobbering it here would defeat the
      re-import.
    * ``state["lr_install"]`` — host detection is sticky; no
      reason to refresh it just because the script changed.
    * The ``stage_id`` argument's OWN entry — that's the stage we
      just successfully ran.

    Returns the list of stage ids that were reset (in canonical
    order) so callers can fold the diff into their success
    message — useful for surfacing "we cleared 3 downstream
    stages, please re-run them" in the UI banner.
    """
    if stage_id not in STAGE_IDS:
        # Caller passed an unknown stage; safest behaviour is to
        # reset nothing so we don't accidentally wipe valid state.
        return []

    cutoff = STAGE_IDS.index(stage_id)
    stages = state.setdefault("stages", {})
    pending_msg = (f"Pending — re-run after Stage {cutoff} (re-prepare). "
                   f"{reason}").strip()

    cleared: list[str] = []
    for sid in STAGE_IDS[cutoff + 1:]:
        stages[sid] = {
            "status":  "pending",
            "message": pending_msg,
            "ts":      now_iso(),
        }
        cleared.append(sid)

    # Drop the per-stage data subtrees too, so a downstream reader
    # that only looks at e.g. ``state["scenario"]["bundle_path"]``
    # without checking ``stages.scenario.status`` doesn't see a
    # stale path. We keep the user's FORM inputs (vusers, pacing,
    # …) on ``state["scenario"]`` because those are configuration,
    # not output — re-running Stage 1 with the same numbers is
    # what the user usually wants.
    if "scenario" in cleared:
        scn = state.setdefault("scenario", {})
        for k in ("lrs_path", "bundle_path", "results_dir",
                  "rendered_at", "groups_resolved",
                  "scenario_artefacts"):
            scn.pop(k, None)
    if "validate" in cleared:
        # Wholesale reset — validation findings are entirely tied
        # to the script we just replaced, so none of them carry
        # over.
        state["validation"] = {}
    if "execute" in cleared:
        state["execution"] = {}
        # Live tx counters live under execution; resetting the
        # subtree above already nuked them.
    if "report" in cleared:
        state["report"] = {}

    return cleared


# ── Persistent scenario library ───────────────────────────────────────────
# Mirrors the recorder library. Each saved entry is a folder under
# ``LR_RUNNER_LIBRARY_DIR`` containing:
#
#   scenario.lrs              <- the rendered LRScenario file
#   RUN_INSTRUCTIONS.txt      <- per-run README
#   lr_runner_bundle.zip      <- full bundle if available
#   scenario_state.json       <- snapshot of state["scenario"] so the
#                                user can re-run with the same
#                                vusers / pacing / log_level / ...
#   script/                   <- the script directory used to build it
#                                (so load() can fully restore the
#                                runtime without re-running the
#                                correlator / recorder)
#   meta.json                 <- name, description, saved_at, sizes

import re as _lrr_re
import shutil as _lrr_shutil


_LRR_NAME_SAFE_RE = _lrr_re.compile(r"[^A-Za-z0-9_\-]+")
_LRR_NAME_MAX_LEN = 64
_LRR_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitise_scenario_library_name(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _LRR_NAME_SAFE_RE.sub("_", raw.strip()).strip("_-")
    if not cleaned:
        return ""
    if len(cleaned) > _LRR_NAME_MAX_LEN:
        cleaned = cleaned[:_LRR_NAME_MAX_LEN].rstrip("_-")
    if cleaned.upper() in _LRR_WIN_RESERVED:
        cleaned = f"lib_{cleaned}"
    return cleaned


def _scenario_library_entry_path(safe: str) -> str:
    return os.path.join(LR_RUNNER_LIBRARY_DIR, safe)


def scenario_library_list() -> list[dict]:
    """Return a newest-first list of saved scenario entries."""
    out: list[dict] = []
    if not os.path.isdir(LR_RUNNER_LIBRARY_DIR):
        return out
    for name in os.listdir(LR_RUNNER_LIBRARY_DIR):
        entry = os.path.join(LR_RUNNER_LIBRARY_DIR, name)
        if not os.path.isdir(entry):
            continue
        if name.endswith(".tmp"):
            try:
                _lrr_shutil.rmtree(entry, ignore_errors=True)
            except Exception:
                pass
            continue
        meta: dict = {}
        meta_path = os.path.join(entry, "meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
            except Exception:
                meta = {}
        bundle_path = os.path.join(entry, "lr_runner_bundle.zip")
        lrs_path    = os.path.join(entry, "scenario.lrs")
        try:
            bundle_size = os.path.getsize(bundle_path) \
                if os.path.isfile(bundle_path) else 0
        except OSError:
            bundle_size = 0
        sc = meta.get("scenario") or {}
        out.append({
            "name":           name,
            "description":    meta.get("description", "") or "",
            "saved_at":       meta.get("saved_at") or "",
            "file_count":     int(meta.get("file_count", 0) or 0),
            "size_bytes":     int(meta.get("size_bytes", bundle_size) or bundle_size),
            "vusers":         sc.get("vusers", 0),
            "ramp_up_sec":    sc.get("ramp_up_sec", 0),
            "duration_sec":   sc.get("duration_sec", 0),
            "iterations":     sc.get("iterations", 1),
            "log_level":      sc.get("log_level", "brief"),
            "scenario_name":  sc.get("scenario_name", ""),
            "has_bundle":     os.path.isfile(bundle_path),
            "has_lrs":        os.path.isfile(lrs_path),
        })
    out.sort(key=lambda e: e.get("saved_at") or "", reverse=True)
    return out


def scenario_library_save(name: str, description: str = "") -> dict:
    safe = sanitise_scenario_library_name(name)
    if not safe:
        return {"ok": False, "error":
                "Scenario library name must contain at least one "
                "letter, digit, '_' or '-' character."}
    # Require at least the .lrs — without it there's no scenario to
    # restore. Bundle / script / instructions are optional but useful.
    if not os.path.isfile(LR_RUNNER_SCENARIO_LRS):
        return {"ok": False, "error":
                "No scenario.lrs yet — build a scenario before saving."}
    dest = _scenario_library_entry_path(safe)
    if os.path.exists(dest):
        return {"ok": False, "error":
                f"A scenario library entry named '{safe}' already exists. "
                f"Delete it first or pick a different name."}

    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    file_count = 0
    size_bytes = 0
    try:
        for src, basename in (
            (LR_RUNNER_SCENARIO_LRS, "scenario.lrs"),
            (LR_RUNNER_RUN_README,   "RUN_INSTRUCTIONS.txt"),
            (LR_RUNNER_BUNDLE_ZIP,   "lr_runner_bundle.zip"),
        ):
            if os.path.isfile(src):
                _lrr_shutil.copy2(src, os.path.join(tmp, basename))
                try:
                    size_bytes += os.path.getsize(src)
                    file_count += 1
                except OSError:
                    pass

        # Bring the script folder along so load() can fully restore
        # the runtime — without it the user would have to re-run the
        # correlator before the next replay.
        if os.path.isdir(LR_RUNNER_SCRIPT_DIR):
            dst_script = os.path.join(tmp, "script")
            _lrr_shutil.copytree(LR_RUNNER_SCRIPT_DIR, dst_script,
                                 dirs_exist_ok=False)
            for root, _dirs, files in os.walk(dst_script):
                for fn in files:
                    fp = os.path.join(root, fn)
                    try:
                        size_bytes += os.path.getsize(fp)
                        file_count += 1
                    except OSError:
                        pass

        # Snapshot the runtime knobs from state so the user can re-run
        # the same scenario with the same settings.
        scenario_snap: dict = {}
        try:
            st = load_state()
            scenario_snap = dict(st.get("scenario") or {})
            with open(os.path.join(tmp, "scenario_state.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(scenario_snap, fh, indent=2)
        except Exception:
            pass

        meta = {
            "schema":      1,
            "name":        safe,
            "raw_name":    name,
            "description": (description or "").strip()[:500],
            "saved_at":    now_iso(),
            "file_count":  file_count,
            "size_bytes":  size_bytes,
            "scenario":    scenario_snap,
        }
        with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)

        os.replace(tmp, dest)
        return {"ok": True, "name": safe, "path": dest, "meta": meta}
    except Exception as exc:
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False, "error": f"Save failed: {exc}"}


def scenario_library_delete(name: str) -> dict:
    safe = sanitise_scenario_library_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid scenario library name."}
    dest = _scenario_library_entry_path(safe)
    if not os.path.isdir(dest):
        return {"ok": True, "name": safe, "removed": False,
                "message": "Already gone."}
    try:
        _lrr_shutil.rmtree(dest, ignore_errors=False)
        return {"ok": True, "name": safe, "removed": True}
    except Exception as exc:
        return {"ok": False, "error": f"Delete failed: {exc}"}


def scenario_library_load(name: str) -> dict:
    """Restore a saved scenario into the canonical runner workspace
    so the rest of the pipeline (validate / execute / report) treats
    it as the active scenario."""
    safe = sanitise_scenario_library_name(name)
    if not safe:
        return {"ok": False, "error": "Invalid scenario library name."}
    src = _scenario_library_entry_path(safe)
    if not os.path.isdir(src):
        return {"ok": False, "error":
                f"No scenario library entry named '{safe}' found."}

    src_lrs    = os.path.join(src, "scenario.lrs")
    src_readme = os.path.join(src, "RUN_INSTRUCTIONS.txt")
    src_bundle = os.path.join(src, "lr_runner_bundle.zip")
    src_script = os.path.join(src, "script")
    src_meta_p = os.path.join(src, "meta.json")
    src_snap_p = os.path.join(src, "scenario_state.json")
    if not os.path.isfile(src_lrs):
        return {"ok": False, "error":
                "Library entry is missing scenario.lrs — possibly corrupted."}

    ensure_lr_runner_dirs()
    restored: dict[str, bool] = {}
    try:
        _lrr_shutil.copy2(src_lrs, LR_RUNNER_SCENARIO_LRS)
        restored["scenario.lrs"] = True
        for src_p, dest_p, key in (
            (src_readme, LR_RUNNER_RUN_README, "RUN_INSTRUCTIONS.txt"),
            (src_bundle, LR_RUNNER_BUNDLE_ZIP, "lr_runner_bundle.zip"),
        ):
            if os.path.isfile(src_p):
                _lrr_shutil.copy2(src_p, dest_p)
                restored[key] = True

        if os.path.isdir(src_script):
            if os.path.isdir(LR_RUNNER_SCRIPT_DIR):
                _lrr_shutil.rmtree(LR_RUNNER_SCRIPT_DIR, ignore_errors=True)
            _lrr_shutil.copytree(src_script, LR_RUNNER_SCRIPT_DIR,
                                 dirs_exist_ok=True)
            restored["script/"] = True

            # Belt-and-braces: re-patch default.usp's RunLogicNumOfIterations
            # against the saved scenario's duration_sec. Without this a
            # library entry saved BEFORE the duration-vs-iterations bug
            # fix (the one that flips RunLogicNumOfIterations to
            # 999_999 when duration_sec > 0) would silently bring the
            # bug back: load → execute → mdrv runs once per .usp's
            # value=1 → vusers exit at ~6s instead of looping for the
            # full duration. Re-patching here makes loaded scenarios
            # equivalent to freshly-built ones from the user's POV.
            try:
                from .steps.stage1_scenario import _patch_script_runtime
                # Find the unpacked script subdir (usually
                # ``recorded_script/``). Walk one level so we don't
                # have to hard-code the basename.
                script_subdir = None
                for entry in os.listdir(LR_RUNNER_SCRIPT_DIR):
                    cand = os.path.join(LR_RUNNER_SCRIPT_DIR, entry)
                    if (os.path.isdir(cand)
                            and os.path.isfile(os.path.join(cand, "default.usp"))):
                        script_subdir = cand
                        break
                if script_subdir:
                    sc = scenario_snap or (meta.get("scenario") or {})
                    iters     = int(sc.get("iterations", 1) or 1)
                    duration  = int(sc.get("duration_sec", 0) or 0)
                    eff_iters = max(iters, 999_999) if duration > 0 else max(1, iters)
                    _patch_script_runtime(
                        script_subdir,
                        iterations=eff_iters,
                        pacing_sec=int(sc.get("pacing_sec", 0) or 0),
                        log_level=str(sc.get("log_level", "brief")),
                    )
                    restored["default.usp_repatched"] = True
            except Exception:
                # Patch failure is non-fatal — the saved bundle still
                # works for everything else; only the iteration count
                # may be stale, and the user can rebuild the scenario
                # to fix it.
                pass

        # Restore the scenario form fields so the UI reflects the
        # saved settings, AND so a "Run scenario again" hits with the
        # same values. We do NOT touch lr_install or stages — those
        # describe the current machine / run, not the saved scenario.
        meta: dict = {}
        if os.path.isfile(src_meta_p):
            try:
                with open(src_meta_p, "r", encoding="utf-8") as fh:
                    meta = json.load(fh) or {}
            except Exception:
                meta = {}
        scenario_snap: dict = {}
        if os.path.isfile(src_snap_p):
            try:
                with open(src_snap_p, "r", encoding="utf-8") as fh:
                    scenario_snap = json.load(fh) or {}
            except Exception:
                scenario_snap = {}
        if not scenario_snap:
            scenario_snap = (meta.get("scenario") or {})

        try:
            st = load_state()
        except Exception:
            st = default_state()
        if scenario_snap and isinstance(scenario_snap, dict):
            cur = st.setdefault("scenario", {})
            cur.update(scenario_snap)
        # Mark the scenario stage as ok so the UI lets the user run
        # validate/execute against the restored .lrs without
        # re-clicking "Build scenario".
        mark_stage(st, "scenario", "ok",
                   f"Loaded scenario '{safe}' from library.")
        st["loaded_scenario_from_library"] = safe
        try:
            save_state(st)
        except Exception:
            pass

        return {"ok": True, "name": safe, "path": src,
                "restored": restored, "meta": meta,
                "scenario": scenario_snap}
    except Exception as exc:
        return {"ok": False, "error": f"Load failed: {exc}"}


# ── Multi-script library (Stage 0 → state.scripts[]) ──────────────────────
# A script library entry is a folder under ``LR_RUNNER_SCRIPTS_ROOT`` that
# carries the unpacked VuGen script EXACTLY the way Stage 1 / Stage 3 want
# it (Action.c, default.usp, default.cfg, …). The legacy single-script slot
# at ``LR_RUNNER_SCRIPT_DIR`` is kept and mirrors the FIRST library entry
# so older code paths (state v2 with no scripts[]) keep working unchanged.
#
# We store an explicit manifest at ``LR_RUNNER_SCRIPTS_MANIFEST`` so the
# library survives a corrupted state.json — losing the manifest at the
# same time as state.json is the only way to lose script tracking, and at
# that point the on-disk folders are still recoverable by hand.
#
# IDs are short (``scr_<8 hex>``) so they're greppable and URL-safe. The
# folder name == the id.

import secrets as _lrr_secrets


_LRR_SCRIPT_ID_RE = _lrr_re.compile(r"^scr_[0-9a-f]{8}$")


def _new_script_id() -> str:
    """Mint a fresh script id. Collisions are vanishingly unlikely (8 hex
    = 4 billion namespace) but we still loop to be defensive."""
    seen = {s.get("id") for s in _read_scripts_manifest() if isinstance(s, dict)}
    for _ in range(16):
        cand = "scr_" + _lrr_secrets.token_hex(4)
        if cand not in seen:
            return cand
    # Wildly unlucky — fall back to a longer id.
    return "scr_" + _lrr_secrets.token_hex(8)


def library_script_dir(script_id: str) -> str:
    """Return the on-disk path for a library entry. Does NOT verify the
    folder exists — callers either create it (Stage 0) or check
    existence themselves before using it."""
    if not _LRR_SCRIPT_ID_RE.match(script_id or ""):
        raise ValueError(f"Invalid script_id: {script_id!r}")
    return os.path.join(LR_RUNNER_SCRIPTS_ROOT, script_id)


def _read_scripts_manifest() -> list[dict]:
    """Load the on-disk scripts manifest. Falls back to ``[]`` when
    missing or corrupted — the manifest is *advisory*; the canonical
    source of truth is ``state.scripts``. We use the manifest only to
    self-heal a state.json that lost the field."""
    if not os.path.isfile(LR_RUNNER_SCRIPTS_MANIFEST):
        return []
    try:
        with open(LR_RUNNER_SCRIPTS_MANIFEST, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [s for s in data if isinstance(s, dict) and s.get("id")]


def _write_scripts_manifest(scripts: list[dict]) -> None:
    """Persist the scripts manifest atomically. Best-effort — manifest
    write failures don't break the request because state.json is the
    canonical source."""
    try:
        ensure_lr_runner_dirs()
        tmp = LR_RUNNER_SCRIPTS_MANIFEST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(scripts, fh, indent=2)
        os.replace(tmp, LR_RUNNER_SCRIPTS_MANIFEST)
    except Exception:
        pass


def library_list_scripts(state: dict) -> list[dict]:
    """Return the script library, preferring ``state.scripts`` and
    falling back to the on-disk manifest if the state lost the field
    (e.g. a hand-edited state.json)."""
    scripts = state.get("scripts")
    if isinstance(scripts, list) and scripts:
        return list(scripts)
    return _read_scripts_manifest()


def library_get_script(state: dict, script_id: str) -> Optional[dict]:
    """Fetch one library entry by id. Returns None if not found —
    callers should treat that as a 404."""
    if not script_id:
        return None
    for entry in library_list_scripts(state):
        if entry.get("id") == script_id:
            return entry
    return None


def library_add_script(state: dict, *, name: str, source: str,
                       zip_path: Optional[str], action_c: str,
                       script_dir: str, file_count: int,
                       size_bytes: int,
                       script_id: Optional[str] = None) -> dict:
    """Append a new library entry to ``state.scripts`` and write the
    manifest. Returns the entry. Caller is responsible for saving state
    afterwards (we don't persist here so the caller can batch other
    state mutations into the same save).

    ``script_id``
        Optional explicit id. When provided (typically by
        :mod:`stage0_prepare`, which mints the id BEFORE creating the
        on-disk folder so the folder name and the library id stay in
        lock-step), we use it as-is. When omitted we mint a fresh id
        — that path is the legacy behaviour kept for any caller that
        wires up a library entry without a slot of its own.

    Bug history
    -----------
    Before June 2026 this helper unconditionally minted a NEW id even
    when the caller had already created the slot folder under a
    different (also-minted) id. The mismatch broke
    :func:`resolve_scenario_groups` (which resolves a script_id back
    to a slot folder by name) and surfaced as the user-reported
    "Scenario creation fails after re-prepare" bug. Always pass the
    folder id from new call sites; old call sites that don't manage
    a slot keep working unchanged.
    """
    scripts = state.setdefault("scripts", [])
    entry = {
        "id":          script_id or _new_script_id(),
        "name":        (name or "").strip() or "script",
        "source":      source,
        "zip_path":    zip_path,
        "script_dir":  script_dir,
        "action_c":    action_c,
        "size":        int(size_bytes or 0),
        "file_count":  int(file_count or 0),
        "imported_at": now_iso(),
    }
    scripts.append(entry)
    _write_scripts_manifest(scripts)
    return entry


def library_remove_script(state: dict, script_id: str) -> dict:
    """Drop a library entry from state and delete its on-disk slot.
    Also rewrites scenario.groups to remove any group that referenced
    the deleted script, so the UI never shows a phantom row.
    Returns ``{"ok": bool, "removed": bool, "groups_pruned": int}``."""
    scripts = state.setdefault("scripts", [])
    keep = [s for s in scripts if s.get("id") != script_id]
    removed = (len(keep) != len(scripts))
    state["scripts"] = keep
    _write_scripts_manifest(keep)

    groups = state.setdefault("scenario", {}).setdefault("groups", [])
    pruned_groups = [g for g in groups if g.get("script_id") != script_id]
    pruned_count = len(groups) - len(pruned_groups)
    state["scenario"]["groups"] = pruned_groups

    if removed:
        try:
            slot = library_script_dir(script_id)
            if os.path.isdir(slot):
                shutil.rmtree(slot, ignore_errors=True)
        except ValueError:
            # Bad id format — nothing on disk to clean up.
            pass
    return {"ok": True, "removed": removed, "groups_pruned": pruned_count}


# ── Group resolver — the single place every stage asks "what's running" ───
# Returns a list of fully-resolved groups. Each entry has:
#
#     {
#         "group_id":        "grp_login",
#         "script_id":       "scr_ab12cd34",
#         "script_name":     "login_flow",
#         "script_dir":      "<absolute path to unpacked script>",
#         "action_c":        "<absolute path to Action.c>",
#         "vusers":          10,
#         "pacing_sec":      1,
#         "think_time_mode": "as_recorded",
#         "iterations":      1,
#         "log_level":       "brief",
#         "run_mode":        "Continuous",
#     }
#
# Resolution rules (in order):
#
#   1. If ``state.scenario.groups`` is non-empty, use it as authoritative.
#      Each group's ``script_id`` is resolved against ``state.scripts``;
#      groups pointing at a missing script are dropped (not silently —
#      callers can detect via the returned count vs. configured count).
#
#   2. Otherwise (legacy v2 state), synthesise ONE group from the legacy
#      fields ``state.scenario.{vusers,pacing_sec,...}`` paired with the
#      first available script — preferring ``state.scripts[0]`` if the
#      library has been populated, else the legacy ``state.script`` slot
#      mirrored as a synthetic library entry. This is the back-compat
#      hatch that keeps every existing single-script setup running
#      without any migration step.
#
#   3. If no script is available at all, returns ``[]`` and the caller
#      surfaces "no scripts loaded — run Stage 0" to the user.
def resolve_scenario_groups(state: dict) -> list[dict]:
    """Resolve the canonical group list. See module-level comment for
    the full contract — every stage that needs to know "which scripts
    run with which vuser counts" calls this."""
    scripts_by_id = {s.get("id"): s
                     for s in library_list_scripts(state)
                     if s.get("id")}
    sc = state.get("scenario") or {}
    legacy_script = state.get("script") or {}

    def _legacy_synth_script() -> Optional[dict]:
        """Build a synthetic library entry for the legacy single-script
        slot (LR_RUNNER_SCRIPT_DIR). Returns None if no legacy script
        is present either."""
        action_c = legacy_script.get("action_c")
        if not action_c or not os.path.isfile(action_c):
            return None
        return {
            "id":          "scr_legacy",
            "name":        legacy_script.get("name") or "legacy_script",
            "source":      legacy_script.get("source") or "legacy",
            "zip_path":    legacy_script.get("zip_path"),
            "script_dir":  LR_RUNNER_SCRIPT_DIR,
            "action_c":    action_c,
            "size":        int(legacy_script.get("size") or 0),
            "file_count":  int(legacy_script.get("file_count") or 0),
            "imported_at": legacy_script.get("imported_at"),
        }

    # ── Path 1: explicit groups configured ──────────────────────────────
    raw_groups = sc.get("groups") or []
    if isinstance(raw_groups, list) and raw_groups:
        out: list[dict] = []
        for g in raw_groups:
            if not isinstance(g, dict):
                continue
            sid = g.get("script_id")
            scr = scripts_by_id.get(sid)
            if not scr and sid == "scr_legacy":
                scr = _legacy_synth_script()
            if not scr:
                continue
            out.append({
                "group_id":        g.get("id") or f"grp_{len(out) + 1}",
                "script_id":       scr["id"],
                "script_name":     scr.get("name") or "script",
                "script_dir":      scr.get("script_dir") or "",
                "action_c":        scr.get("action_c") or "",
                "vusers":          int(g.get("vusers", 1) or 1),
                "pacing_sec":      int(g.get("pacing_sec",
                                            sc.get("pacing_sec", 0) or 0)),
                "think_time_mode": g.get("think_time_mode")
                                   or sc.get("think_time_mode", "as_recorded"),
                "iterations":      int(g.get("iterations",
                                             sc.get("iterations", 1) or 1)),
                "log_level":       g.get("log_level")
                                   or sc.get("log_level", "brief"),
                "run_mode":        g.get("run_mode", "Continuous"),
            })
        return out

    # ── Path 2: legacy fallback ─────────────────────────────────────────
    # The library is APPEND-ordered (oldest first), so naively picking
    # ``lib[0]`` was running the first script the user ever imported,
    # not the one they just re-recorded. That produced the
    # "I see a different script run, not the latest recording" bug:
    # state.scripts[0] was a stale script from days ago while
    # state.scripts[-1] was the freshly-recorded one the user expected
    # to fire. The Stage 0 import banner literally says "Cleared
    # downstream stages — re-run them for the new script", so the
    # mental contract is "latest import wins" when no explicit groups
    # are configured.
    #
    # Resolution order, strongest signal first:
    #   1. Sort the library by ``imported_at`` descending and pick the
    #      newest. Robust to manifest re-orderings (e.g. a future
    #      ``Pin to top`` UI), as long as imported_at is populated —
    #      which Stage 0 always does.
    #   2. Fall back to ``lib[-1]`` (last-appended) when imported_at is
    #      missing on every entry (legacy v2 manifests).
    #   3. Fall back to ``_legacy_synth_script()`` when the library
    #      itself is empty.
    lib = library_list_scripts(state)
    scr: Optional[dict] = None
    if lib:
        with_ts = [s for s in lib if s.get("imported_at")]
        if with_ts:
            scr = max(with_ts, key=lambda s: s["imported_at"])
        else:
            scr = lib[-1]
    if scr is None:
        scr = _legacy_synth_script()
    if not scr:
        return []
    return [{
        "group_id":        "grp_default",
        "script_id":       scr["id"],
        "script_name":     scr.get("name") or "script",
        "script_dir":      scr.get("script_dir") or "",
        "action_c":        scr.get("action_c") or "",
        "vusers":          int(sc.get("vusers", 1) or 1),
        "pacing_sec":      int(sc.get("pacing_sec", 0) or 0),
        "think_time_mode": sc.get("think_time_mode", "as_recorded"),
        "iterations":      int(sc.get("iterations", 1) or 1),
        "log_level":       sc.get("log_level", "brief"),
        "run_mode":        "Continuous",
    }]


# ── Test-run history helpers ──────────────────────────────────────────────
# These power the "history of previous tests — click to view / compare"
# feature on the Stage 4 report panel. The contract:
#
#   * Auto-archive: stage4_report.run() calls ``history_save(...)`` after
#     a successful report so prior runs never get clobbered by the next
#     one. The user doesn't have to remember to "save" — every successful
#     report is archived by default.
#   * Persistence: every entry lives under ``LR_RUNNER_HISTORY_DIR``,
#     which is OUTSIDE the workspace and therefore untouched by
#     ``/lrr/reset`` (mirrors the library folder isolation).
#   * Self-contained entries: each archive folder has report.html +
#     metrics.json + meta.json + scenario/execution state snapshots so
#     viewing or comparing an old run never depends on the live
#     workspace.
#   * Compare: two entries can be diffed by just loading both
#     metrics.json files — no re-parsing needed.

import hashlib as _lrr_hist_hash
from datetime import datetime as _lrr_hist_dt


def _history_short_hash(*parts: str) -> str:
    """6-char stable hash so two runs in the same second still get
    distinct folder names. Inputs are concatenated with ``\x00`` so
    nothing accidentally collides."""
    h = _lrr_hist_hash.sha1()
    h.update("\x00".join(str(p) for p in parts).encode("utf-8"))
    return h.hexdigest()[:6]


def _history_safe_scenario_name(raw: str) -> str:
    """Sanitise a free-text scenario name so it's safe as a folder
    basename component on Windows + Linux. Trims to 32 chars to keep
    the overall path well under MAX_PATH on Windows."""
    if not isinstance(raw, str) or not raw.strip():
        return "scenario"
    cleaned = _LRR_NAME_SAFE_RE.sub("_", raw.strip()).strip("_-")
    if not cleaned:
        return "scenario"
    if len(cleaned) > 32:
        cleaned = cleaned[:32].rstrip("_-") or "scenario"
    return cleaned


def history_entry_path(run_dir_name: str) -> str:
    """Absolute path of one history entry's folder. Caller is
    responsible for verifying it exists before reading from it."""
    # Hard-stop on basename escapes — every callable path that takes
    # a run_dir_name from the network MUST go through here so the
    # ``/lrr/history/report?id=<id>`` route can't be tricked into
    # reading arbitrary files via ``../`` or ``/``.
    if not run_dir_name or not isinstance(run_dir_name, str):
        return ""
    base = os.path.basename(run_dir_name.replace("\\", "/"))
    if base != run_dir_name:
        return ""
    if base.startswith(".") or "/" in base or "\\" in base:
        return ""
    return os.path.join(LR_RUNNER_HISTORY_DIR, base)


def _summarise_metrics_for_meta(metrics: dict) -> dict:
    """Pluck the 5-6 numbers the listing UI shows in each row so we
    don't have to re-load metrics.json on every list call. Tolerates
    missing fields — None survives through to the UI which shows ``—``.
    """
    if not isinstance(metrics, dict):
        return {}
    summary = metrics.get("summary") or {}
    totals  = metrics.get("totals")  or {}
    transactions = metrics.get("transactions") or []
    avg_resp = totals.get("avg_resp_time_sec")
    max_resp = totals.get("max_resp_time_sec")
    return {
        "max_vusers":         summary.get("max_vusers"),
        "duration_sec":       summary.get("duration_sec"),
        "total_hits":         summary.get("total_hits"),
        "avg_hits_per_sec":   summary.get("avg_hits_per_sec"),
        "iterations_passed":  totals.get("iterations_passed"),
        "iterations_failed":  totals.get("iterations_failed"),
        "iterations_stopped": totals.get("iterations_stopped"),
        "pass_rate":          totals.get("pass_rate"),
        "avg_resp_time_sec":  avg_resp,
        "max_resp_time_sec":  max_resp,
        "http_error_count":   totals.get("http_error_count"),
        "transaction_count":  len(transactions) if isinstance(transactions, list) else 0,
    }


def history_save(state: dict, *,
                 metrics: Optional[dict] = None,
                 stdout_log_path: Optional[str] = None) -> dict:
    """Snapshot the just-finished report run into a new history entry.

    Returns ``{ok, name, path, meta}`` on success or
    ``{ok: False, error: str}`` on failure. Best-effort: any optional
    file that fails to copy is logged in ``meta["save_warnings"]`` but
    doesn't abort the save — the user-visible artefacts (report.html +
    meta.json) take priority so the UI can always show the entry.

    Called from ``stage4_report.run()`` AFTER state["report"] has been
    written so we capture the freshest data.
    """
    if not isinstance(state, dict):
        return {"ok": False, "error": "Invalid state dict."}

    report = state.get("report") or {}
    html_path = report.get("html_path") or LR_RUNNER_REPORT_HTML
    if not html_path or not os.path.isfile(html_path):
        return {"ok": False, "error":
                f"No report.html found at '{html_path}'. "
                f"Run analysisui.exe first."}

    # ── 1. Build a unique, sortable folder name ─────────────────────
    scenario     = state.get("scenario") or {}
    scenario_lbl = _history_safe_scenario_name(
        scenario.get("scenario_name") or scenario.get("name") or "scenario")
    now_local    = _lrr_hist_dt.now()
    stamp        = now_local.strftime("%Y%m%dT%H%M%S")
    short        = _history_short_hash(stamp, scenario_lbl,
                                       (state.get("execution") or {})
                                       .get("run_id") or "")
    run_dir_name = f"run_{stamp}_{scenario_lbl}_{short}"
    dest         = os.path.join(LR_RUNNER_HISTORY_DIR, run_dir_name)

    # Collision guard: if the same hash lands twice (e.g. two manual
    # report re-runs in the same second with no run_id), bump a
    # counter rather than overwrite — preserve EVERY run. Update
    # ``run_dir_name`` in lock-step with ``dest`` so meta.json's
    # ``name`` field reflects the actual folder name on disk
    # (otherwise the listing UI shows the same name twice and the
    # second entry's "view" link 404s).
    base_name = run_dir_name
    bump = 1
    while os.path.exists(dest) and bump < 100:
        run_dir_name = f"{base_name}_{bump}"
        dest         = os.path.join(LR_RUNNER_HISTORY_DIR, run_dir_name)
        bump += 1

    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    save_warnings: list[str] = []

    # ── 2. Copy report.html (REQUIRED) ──────────────────────────────
    try:
        _lrr_shutil.copy2(html_path,
                          os.path.join(tmp, "report.html"))
    except OSError as exc:
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False,
                "error": f"Could not copy report.html: {exc}"}

    # ── 2b. Chart gallery (Analysis surface) ────────────────────────
    # Walk the just-copied report and pull out every <svg> + <img>
    # chart into a sibling ``charts/`` folder so the Test History
    # detail modal can render a gallery WITHOUT iframing the full
    # report. The original report.html is still copied above so
    # users keep the "open full report" escape hatch.
    #
    # Failure here is non-fatal: a malformed report still archives
    # without a gallery (the iframe link still works). The warning
    # surfaces in meta.json so a developer can investigate.
    charts_manifest: dict = {"ok": False, "charts": [], "warnings": []}
    try:
        from .result_parser import extract_chart_assets       # noqa: PLC0415
        charts_dir = os.path.join(tmp, "charts")
        charts_manifest = extract_chart_assets(
            os.path.join(tmp, "report.html"),
            dest_dir=charts_dir,
        )
        # Strip absolute paths from copied_path — we want the manifest
        # to be portable (a recipient could rsync the history folder
        # to a different machine and the gallery should still work).
        for c in charts_manifest.get("charts", []):
            cp = c.get("copied_path")
            if cp:
                c["copied_path"] = os.path.relpath(cp, tmp).replace("\\", "/")
        try:
            with open(os.path.join(tmp, "charts.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(charts_manifest, fh, indent=2)
        except OSError as exc:
            save_warnings.append(f"charts.json not written: {exc}")
    except Exception as exc:                                  # noqa: BLE001
        save_warnings.append(f"chart extraction skipped: {exc}")

    # ── 3. Optional artefacts: metrics, stdout.log, state slices ────
    try:
        if isinstance(metrics, dict):
            with open(os.path.join(tmp, "metrics.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(metrics, fh, indent=2)
    except Exception as exc:
        save_warnings.append(f"metrics.json not written: {exc}")

    try:
        if stdout_log_path and os.path.isfile(stdout_log_path):
            _lrr_shutil.copy2(stdout_log_path,
                              os.path.join(tmp, "stdout.log"))
    except OSError as exc:
        save_warnings.append(f"stdout.log not copied: {exc}")

    try:
        with open(os.path.join(tmp, "scenario_state.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(scenario, fh, indent=2)
    except Exception as exc:
        save_warnings.append(f"scenario_state.json not written: {exc}")

    try:
        with open(os.path.join(tmp, "execution_state.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(state.get("execution") or {}, fh, indent=2)
    except Exception as exc:
        save_warnings.append(f"execution_state.json not written: {exc}")

    # ── 4. Build meta.json — the listing index ──────────────────────
    execution    = state.get("execution") or {}
    summary      = _summarise_metrics_for_meta(metrics or {})
    started_at   = execution.get("started_at") or report.get("generated_at")
    ended_at     = execution.get("ended_at")   or report.get("generated_at")
    saved_at_iso = now_local.astimezone().isoformat(timespec="seconds")

    # Chart-gallery summary: count + a 1-line label list so the
    # Test History sidebar can render a "5 charts" badge and tooltip
    # without re-opening charts.json. Cheap to embed; one less round-
    # trip when the user clicks through.
    chart_entries = (charts_manifest.get("charts") if isinstance(charts_manifest, dict)
                     else []) or []
    chart_summary = {
        "count":   len(chart_entries),
        "labels":  [c.get("label") for c in chart_entries if c.get("label")][:12],
        # ``ok=False`` here either means extraction failed or the
        # report had no charts at all. Both are useful to the UI:
        # the gallery button can render disabled with a tooltip.
        "ok":      bool(charts_manifest.get("ok") if isinstance(charts_manifest, dict) else False),
    }
    meta = {
        "schema":           1,
        "name":             run_dir_name,
        "saved_at":         saved_at_iso,
        "scenario_name":    scenario.get("scenario_name") or scenario.get("name") or "",
        "run_id":           execution.get("run_id"),
        "started_at":       started_at,
        "ended_at":         ended_at,
        "duration_sec":     summary.get("duration_sec"),
        "vusers":           int(scenario.get("vusers", 0) or 0)
                            or summary.get("max_vusers") or 0,
        "iterations":       int(scenario.get("iterations", 0) or 0),
        "ramp_up_sec":      int(scenario.get("ramp_up_sec", 0) or 0),
        "ramp_down_sec":    int(scenario.get("ramp_down_sec", 0) or 0),
        "pacing_sec":       int(scenario.get("pacing_sec", 0) or 0),
        "log_level":        scenario.get("log_level") or "",
        "load_generator":   scenario.get("load_generator") or "",
        "exit_code":        execution.get("exit_code"),
        "report_exit_code": report.get("exit_code"),
        "report_elapsed":   report.get("elapsed_sec"),
        "summary":          summary,
        "charts":           chart_summary,
        "description":      "",
        "save_warnings":    save_warnings,
    }
    try:
        with open(os.path.join(tmp, "meta.json"),
                  "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
    except Exception as exc:
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False,
                "error": f"Could not write meta.json: {exc}"}

    # ── 5. Atomic-ish promote: rename .tmp → final ─────────────────
    try:
        os.replace(tmp, dest)
    except OSError as exc:
        _lrr_shutil.rmtree(tmp, ignore_errors=True)
        return {"ok": False,
                "error": f"History save promote failed: {exc}"}
    return {"ok": True, "name": run_dir_name, "path": dest, "meta": meta}


def history_list() -> list[dict]:
    """Return every archived run, newest-first. Tolerates corrupt
    or missing meta.json on individual entries (just shows whatever
    info we can salvage)."""
    out: list[dict] = []
    if not os.path.isdir(LR_RUNNER_HISTORY_DIR):
        return out
    for entry_name in os.listdir(LR_RUNNER_HISTORY_DIR):
        entry = os.path.join(LR_RUNNER_HISTORY_DIR, entry_name)
        if not os.path.isdir(entry):
            continue
        if entry_name.endswith(".tmp"):
            # Half-written save — clean up so the listing isn't
            # haunted by phantoms forever.
            try:
                _lrr_shutil.rmtree(entry, ignore_errors=True)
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
        report_path = os.path.join(entry, "report.html")
        try:
            report_size = (os.path.getsize(report_path)
                           if os.path.isfile(report_path) else 0)
        except OSError:
            report_size = 0
        summary = meta.get("summary") or {}
        out.append({
            "name":            entry_name,
            "scenario_name":   meta.get("scenario_name") or "",
            "saved_at":        meta.get("saved_at") or "",
            "started_at":      meta.get("started_at") or "",
            "ended_at":        meta.get("ended_at") or "",
            "run_id":          meta.get("run_id") or "",
            "vusers":          int(meta.get("vusers", 0) or 0),
            "iterations":      int(meta.get("iterations", 0) or 0),
            "duration_sec":    meta.get("duration_sec"),
            "exit_code":       meta.get("exit_code"),
            "description":     meta.get("description", "") or "",
            "report_size":     report_size,
            "has_report":      os.path.isfile(report_path),
            "has_metrics":     os.path.isfile(
                os.path.join(entry, "metrics.json")),
            "summary":         summary,
        })
    # Sort by saved_at desc; falling back to entry_name for older
    # entries that lack the field.
    out.sort(key=lambda e: (e.get("saved_at") or e.get("name") or ""),
             reverse=True)
    return out


def history_get_meta(name: str) -> dict:
    """Return one entry's meta.json (parsed) or ``{}`` on failure."""
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return {}
    meta_path = os.path.join(entry, "meta.json")
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def history_get_metrics(name: str) -> dict:
    """Return one entry's metrics.json (parsed) or ``{}`` on failure.
    The compare endpoint is the main caller — it loads two of these
    and lets the UI compute the diff client-side."""
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return {}
    p = os.path.join(entry, "metrics.json")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def history_get_report_path(name: str) -> str:
    """Return the absolute report.html path for one entry, or ``""``
    if the entry is missing / unsafe. Used by the GET endpoint that
    streams the HTML body to the UI's iframe."""
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return ""
    p = os.path.join(entry, "report.html")
    return p if os.path.isfile(p) else ""


def history_get_charts_manifest(name: str) -> dict:
    """Return the chart manifest dict for one entry, or ``{}`` on
    failure. The Test History gallery loads this once per entry and
    renders one ``<img>`` (or inline SVG) per chart entry — the
    image binaries are streamed by ``history_get_chart_asset_path``.

    Why a separate function from ``history_get_metrics``: charts and
    metrics live in different files, and the gallery wants to render
    even when metrics.json failed to write (e.g. older archives or
    a partial save). Keeping them independent means the UI can
    degrade gracefully.
    """
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return {}
    p = os.path.join(entry, "charts.json")
    if not os.path.isfile(p):
        return {}
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh) or {}
    except Exception:
        return {}


def history_get_chart_asset_path(name: str, rel_path: str) -> str:
    """Resolve a chart asset path SAFELY.

    The manifest stores ``copied_path`` as a relative posix-style
    path under the entry folder (e.g. ``charts/svg_001.svg``). The
    HTTP layer passes that to this helper which:
      1. Rejects anything containing ``..`` or absolute drive specs
         — defends against ``?path=../../etc/passwd`` traversal.
      2. Resolves relative to the entry folder.
      3. Ensures the resolved path is STILL under the entry folder
         (handles symlink trickery + Windows ``\\?\`` weirdness).
      4. Returns ``""`` when the file isn't readable.

    Returns the absolute filesystem path on success, or ``""``.
    """
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return ""
    if not rel_path or not isinstance(rel_path, str):
        return ""
    # Reject absolute paths and parent-traversals before path joining
    # so we never even hit the filesystem with a poisoned input.
    norm = rel_path.replace("\\", "/").lstrip("/")
    if ".." in norm.split("/") or os.path.isabs(norm):
        return ""
    candidate = os.path.normpath(os.path.join(entry, norm))
    # Belt-and-braces: resolve and re-check containment.
    try:
        entry_real = os.path.realpath(entry)
        cand_real  = os.path.realpath(candidate)
    except OSError:
        return ""
    if not cand_real.startswith(entry_real + os.sep) \
            and cand_real != entry_real:
        return ""
    return cand_real if os.path.isfile(cand_real) else ""


def history_delete(name: str) -> dict:
    """Delete one history entry. Idempotent — returns ``ok=True`` even
    if it was already gone, so optimistic UI refreshes are always
    safe."""
    entry = history_entry_path(name)
    if not entry:
        return {"ok": False, "error": "Invalid history id."}
    if not os.path.exists(entry):
        return {"ok": True, "removed": False}
    try:
        _lrr_shutil.rmtree(entry, ignore_errors=False)
        return {"ok": True, "removed": True}
    except OSError as exc:
        return {"ok": False, "error": f"Delete failed: {exc}"}


def history_set_description(name: str, description: str) -> dict:
    """Update the free-text ``description`` field in one entry's
    meta.json. Bounded to 500 chars so it stays cheap to render in the
    listing UI."""
    entry = history_entry_path(name)
    if not entry or not os.path.isdir(entry):
        return {"ok": False, "error": "Entry not found."}
    meta_path = os.path.join(entry, "meta.json")
    try:
        if os.path.isfile(meta_path):
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh) or {}
        else:
            meta = {}
        meta["description"] = (description or "").strip()[:500]
        tmp = meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=2)
        os.replace(tmp, meta_path)
        return {"ok": True, "description": meta["description"]}
    except OSError as exc:
        return {"ok": False, "error": f"Could not update meta.json: {exc}"}
