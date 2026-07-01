"""Shared paths and helpers for the Locust pipeline.

Every Locust step imports from this module so there is exactly **one** place
where a path or directory layout is defined. After the per-tool refactor the
entire Locust runtime lives inside ``tools/locust/`` — no more shared
``workspace/`` or ``outputs/`` directories at the project root.

Directory layout (anchored to this file's parent)::

    tools/locust/
    ├── shared.py             ← you are here
    ├── steps/                ← step1..step6
    ├── static/index.html     ← Locust pipeline UI
    ├── workspace/            ← runtime intermediates (HAR, candidates.json, …)
    ├── outputs/              ← final_locust.py, param_files/, locust logs
    └── reports/              ← run reports (created on demand)

All path constants below are **absolute** so the steps work regardless of
the process's CWD when ``server.py`` is launched — important on Windows
where launching via a shortcut can land in a system directory.
"""

from __future__ import annotations

import json
import os
import re

# ── Anchor: this file lives at tools/locust/shared.py — go up two directories
#    to find the project root, then down into tools/locust/ for the runtime
#    dirs. Resolving once at import time keeps every constant below cheap.
LOCUST_PKG_DIR  = os.path.dirname(os.path.abspath(__file__))
HAR2LOCUST_ROOT = os.path.dirname(os.path.dirname(LOCUST_PKG_DIR))

# ── Directory layout (all absolute, all inside tools/locust/) ───────────────
WORKSPACE_DIR = os.path.join(LOCUST_PKG_DIR, "workspace")
OUTPUTS_DIR   = os.path.join(LOCUST_PKG_DIR, "outputs")
REPORTS_DIR   = os.path.join(LOCUST_PKG_DIR, "reports")
STATIC_DIR    = os.path.join(LOCUST_PKG_DIR, "static")

# Sub-folders kept under outputs/ — created on demand by step4 / select_params.
PARAM_FILES_DIR = os.path.join(OUTPUTS_DIR, "param_files")

# ── Well-known file paths ──────────────────────────────────────────────────
# All caps so they read like constants at call sites.
PRIMARY_HAR_FILE         = os.path.join(WORKSPACE_DIR, "input_primary.har")
STATE_FILE               = os.path.join(WORKSPACE_DIR, "state.json")
CANDIDATES_FILE          = os.path.join(WORKSPACE_DIR, "candidates.json")
LOW_CONFIDENCE_FILE      = os.path.join(WORKSPACE_DIR, "low_confidence.json")
PARAMETERS_FILE          = os.path.join(WORKSPACE_DIR, "parameters.json")
UPLOADED_CSV_FILE        = os.path.join(WORKSPACE_DIR, "parameters.csv")
TRANSACTION_GROUPS_FILE  = os.path.join(WORKSPACE_DIR, "transaction_groups.json")
LOCUST_PID_FILE          = os.path.join(WORKSPACE_DIR, "locust.pid")

FINAL_LOCUST_FILE        = os.path.join(OUTPUTS_DIR, "final_locust.py")
FINAL_MANIFEST_FILE      = os.path.join(OUTPUTS_DIR, "final_locust.manifest.json")
OUTPUTS_CSV_FILE         = os.path.join(OUTPUTS_DIR, "parameters.csv")
LOCUST_STDOUT_LOG        = os.path.join(OUTPUTS_DIR, "locust.stdout.log")
LOCUST_STDERR_LOG        = os.path.join(OUTPUTS_DIR, "locust.stderr.log")

# Sidecar written by /select_params describing where each selected parameter
# reads its CSV column from. Allows the user to pick between two layouts:
#
#   layout = "split"  (default, backward-compatible)
#     One CSV per parameter under outputs/param_files/<safe_var>.csv
#     Each file has a single column named <safe_var>.
#
#   layout = "merged"
#     A single CSV at outputs/param_files/_merged.csv with one column per
#     selected parameter. All params advance together within one task iteration
#     because they share the same file_name in the row-alignment cache.
#
# Schema:
#   {
#     "layout":      "split" | "merged",
#     "merged_file": "<basename of merged CSV (only when layout=='merged')>",
#     "params": {
#         "<safe_var>": {"file": "<basename>.csv", "column": "<col>"}, ...
#     }
#   }
#
# step4 reads this file to decide which (file, column) pair to emit in each
# _next_param() call. If the file is missing it falls back to the legacy
# "one CSV per safe_var" convention.
PARAM_CSV_PLAN_FILE = os.path.join(WORKSPACE_DIR, "param_csv_plan.json")

# User-defined "page" groupings. Each group bundles a set of HAR request
# indices under a single transaction name (e.g. "launch", "checkout"). step4
# uses this file to:
#   • prefix the per-request `name=` with "<group> > " so individual requests
#     are visually grouped in Locust's stats panel, AND
#   • emit a synthetic Locust event after the last request of each group with
#     request_type="TXN", name="<group>", response_time=<sum_ms>,
#     exception=<set when ANY request in the group failed>. This gives a
#     single aggregate row per page so the user can immediately see which
#     page is slow / failing.
#
# Schema:
#   {
#     "groups": [
#       { "name": "launch",   "request_indices": [1, 2, 3, 4, 5, 6, 7, 8] },
#       { "name": "checkout", "request_indices": [15, 16, 17] }
#     ]
#   }
#
# Rules:
#   - group names are stripped and must be non-empty after stripping
#   - indices outside [0, len(entries)) are dropped at save time
#   - a single index may appear in only ONE group (later groups win)


def ensure_step_dirs() -> None:
    """Create every directory step* / handlers touch. Idempotent — safe to call
    on every request. Centralising this here means a server start-up sequence
    only needs to call us once."""
    for d in (WORKSPACE_DIR, OUTPUTS_DIR, REPORTS_DIR, PARAM_FILES_DIR):
        os.makedirs(d, exist_ok=True)


def load_json(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def sanitize_var_name(key: str) -> str:
    """Convert any JSON path or header name into a valid Python identifier.

        order.id     → order_id
        order[0].id  → order_0_id
        X-Auth-Token → X_Auth_Token

    Used by BOTH step3 (when building candidate ids) and step4 (when emitting
    variable names). Single definition — no divergence possible.
    """
    name = re.sub(r"[\[\]\.\-]", "_", key)
    name = re.sub(r"[^0-9a-zA-Z_]", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    if name and name[0].isdigit():
        name = "_" + name
    return name
