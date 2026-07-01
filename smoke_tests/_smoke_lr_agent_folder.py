"""Focused smoke for the new /agent/use_local_folder endpoint.

Exercises the path against a local sample folder, configurable via the
``LR_AGENT_SAMPLE_FOLDER`` environment variable (skips with a clear note
if it's not there).
The full end-to-end test still lives in _smoke_lr_agent.py — this one
is a fast unit check that the folder→zip→stage0_prepare hand-off
populates agent state the way the verify-only import_script node
expects.

Run::

    python _smoke_lr_agent_folder.py

Exits 0 on success, non-zero on any assertion failure."""

from __future__ import annotations

import json
import os
import shutil
import sys


def _say(msg: str) -> None:
    print(f"[folder-smoke] {msg}", flush=True)


try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.


HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.lr_agent import (                                  # noqa: E402
    handlers as agent_handlers,
    shared as agent_shared,
)
from tools.lr_runner import shared as lrr_shared              # noqa: E402


REAL_FOLDER = os.environ.get(
    "LR_AGENT_SAMPLE_FOLDER",
    os.path.join(HERE, "tools", "lr_agent", "sample_script"),
)


def _call(handler_fn, body_dict: dict) -> tuple[dict, int | None]:
    """Invoke a JSON-handler directly, capturing the reply. Same trick
    we use in the main smoke; avoids spinning up an HTTP server."""
    captured: dict = {}

    def send_json(payload, status=None):
        captured["payload"] = payload
        captured["status"] = status

    handler_fn(json.dumps(body_dict), send_json)
    return captured.get("payload") or {}, captured.get("status")


def main() -> int:
    if not os.path.isdir(REAL_FOLDER):
        _say(f"SKIP — {REAL_FOLDER} not found on this machine.")
        return 0
    _say(f"target folder: {REAL_FOLDER}")

    # Fresh agent + LR Runner workspaces so we're not contaminated by
    # a previous run.
    shutil.rmtree(lrr_shared.LR_RUNNER_WORKSPACE, ignore_errors=True)
    shutil.rmtree(agent_shared.LR_AGENT_WORKSPACE, ignore_errors=True)
    lrr_shared.ensure_lr_runner_dirs()
    agent_shared.ensure_lr_agent_dirs()

    # ── 1. Negative test: missing path field ─────────────────────────────
    reply, status = _call(agent_handlers._handle_use_local_folder, {})
    assert not reply.get("ok"), f"empty body should fail: {reply}"
    assert "path" in (reply.get("error") or "").lower(), reply
    _say(f"OK negative-empty: {reply.get('error')}")

    # ── 2. Negative test: non-existent path ──────────────────────────────
    reply, status = _call(agent_handlers._handle_use_local_folder,
                          {"path": r"C:\does\not\exist\anywhere"})
    assert not reply.get("ok"), f"nonexistent path should fail: {reply}"
    _say(f"OK negative-missing: {reply.get('error')[:80]}")

    # ── 3. Negative test: file (not folder) ──────────────────────────────
    file_target = os.path.join(REAL_FOLDER, "Action.c")
    reply, status = _call(agent_handlers._handle_use_local_folder,
                          {"path": file_target})
    assert not reply.get("ok"), f"file-as-folder should fail: {reply}"
    assert "folder" in (reply.get("error") or "").lower(), reply
    _say(f"OK negative-file: {reply.get('error')[:80]}")

    # ── 4. Happy path: the real Automation_Sample folder ─────────────────
    reply, status = _call(agent_handlers._handle_use_local_folder,
                          {"path": REAL_FOLDER})
    if not reply.get("ok"):
        _say(f"FAIL: {reply}")
        return 2

    sc = reply.get("script") or {}
    assert sc.get("file_count", 0) > 0, f"no files imported: {sc}"
    assert sc.get("name"), f"no script name: {sc}"
    _say(f"OK happy-path: {sc.get('name')} ({sc.get('file_count')} files, "
         f"{sc.get('size', 0):,} bytes) at {reply.get('folder')}")

    # ── 5. Agent state should now be in 'uploaded' mode with the folder
    #       path remembered, ready for the verify-only import path. ───────
    st = agent_shared.load_state()
    inputs = st.get("inputs") or {}
    assert inputs.get("script_source") == "uploaded", inputs
    assert inputs.get("uploaded_script_name"), inputs
    assert inputs.get("uploaded_script_local_folder") == REAL_FOLDER, inputs
    _say(f"OK agent state: source={inputs.get('script_source')}, "
         f"folder={inputs.get('uploaded_script_local_folder')}")

    # ── 6. The LR Runner workspace should now have the extracted script
    #       with at least Action.c (or it'd be a useless import). ─────────
    script_dir = lrr_shared.LR_RUNNER_SCRIPT_DIR
    has_action = False
    for root, _dirs, files in os.walk(script_dir):
        if any(f.lower() == "action.c" for f in files):
            has_action = True
            break
    assert has_action, f"Action.c not found in extracted script under {script_dir}"
    _say("OK Action.c present in extracted workspace")

    _say("ALL ASSERTIONS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
