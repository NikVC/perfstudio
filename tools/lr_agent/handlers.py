"""HTTP handlers for the LR Agent.

Mirrors the dispatch pattern in the other tools: ``server.AppHandler``
calls :func:`handle_get` / :func:`handle_post` with the parsed path
and raw body; each returns True if it owns the route.

Endpoints
---------
``GET  /agent/state``         → current agent state.json
``GET  /agent/health``        → Ollama liveness + LR install detection
``GET  /agent/trace``         → bounded event log (last 500 events)
``POST /agent/start``         → kick off a new run (optionally with input overrides)
``POST /agent/cancel``        → ask the runner to stop
``POST /agent/rerun_verdict`` → re-run JUST the verdict node against the
                                current state (handy when Ollama was
                                offline / cold during the original run)
``POST /agent/force_kill``    → panic button: cancel the agent + kill
                                every mdrv/Wlrun/magentproc/analysisui
                                process by image name + release any
                                stuck agent thread bookkeeping. Use
                                this to recover from a deadlocked
                                "Cancel the running agent first"
                                state when the runner thread is wedged
                                or the workspace was reset while
                                children were still alive.
``POST /agent/reset``         → wipe workspace + reset state to defaults
``POST /agent/upload_script`` → accept a zipped VuGen script (raw bytes,
                                X-Filename header carries the original name).
                                The agent imports it eagerly via the LR
                                Runner's stage0_prepare so subsequent runs
                                can use source='uploaded' as a no-op import.
``POST /agent/use_local_folder`` → import an existing VuGen script folder
                                from a local path (no zip step required).
                                Body: ``{"path": "C:\\\\path\\\\to\\\\Script"}``.
                                Validated, zipped in memory, then handed
                                to the same stage0_prepare(source='upload')
                                path as the upload endpoint."""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile
from http import HTTPStatus
from typing import Callable

from .shared import (
    LR_AGENT_WORKSPACE,
    default_state,
    ensure_lr_agent_dirs,
    load_state,
    save_state,
)
from . import runner as runner_mod


# ── Helpers ────────────────────────────────────────────────────────────────

def _parse_json_body(raw_body_text: str) -> tuple[bool, dict | str]:
    """Lenient JSON parser — empty body OK, non-object body rejected."""
    if not raw_body_text or not raw_body_text.strip():
        return True, {}
    try:
        doc = json.loads(raw_body_text)
    except Exception as exc:
        return False, f"Invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return False, "Body must be a JSON object."
    return True, doc


# ── GET ────────────────────────────────────────────────────────────────────

def _handle_state(send_json: Callable[..., None]) -> None:
    send_json({"ok": True,
               "running":            runner_mod.is_running(),
               "state":              load_state(),
               "recorded_available": _probe_recorded_bundle()})


def _probe_recorded_bundle() -> dict:
    """Cheap filesystem peek for the Auto Recorder's latest bundle.

    The agent UI uses this to decide whether to OFFER and AUTO-SELECT
    the "Last recording" source — so it MUST be quick (sub-millisecond)
    because /agent/state is polled every couple of seconds. We avoid
    any imports of the recorder package here; the file's own metadata
    is what we care about.

    Returns
    -------
    dict with::

        {
          "present":  bool,
          "path":     str,           # absolute path (may not exist)
          "size":     int,           # 0 when missing
          "mtime":    float,         # POSIX timestamp, 0 when missing
          "mtime_iso": str,          # ISO-8601, "" when missing
        }
    """
    # Compute the path WITHOUT importing the recorder — the recorder
    # package pulls Playwright on import, and that's a heavyweight
    # import we don't want on every /agent/state poll. Path mirrors
    # ``tools/lr_recorder/shared.LR_RECORDER_BUNDLE_ZIP``
    # = ``<recorder>/workspace/outputs/recorded_script.zip``.
    here = os.path.dirname(os.path.abspath(__file__))
    bundle = os.path.normpath(os.path.join(
        here, "..", "lr_recorder", "workspace", "outputs",
        "recorded_script.zip"))

    out = {"present": False, "path": bundle,
           "size": 0, "mtime": 0.0, "mtime_iso": ""}
    try:
        st = os.stat(bundle)
    except OSError:
        return out
    if st.st_size == 0:
        return out
    from datetime import datetime, timezone
    out.update({
        "present":   True,
        "size":      st.st_size,
        "mtime":     st.st_mtime,
        "mtime_iso": datetime.fromtimestamp(st.st_mtime,
                                             tz=timezone.utc).isoformat(),
    })
    return out


def _handle_health(send_json: Callable[..., None]) -> None:
    """Combined health probe — Ollama liveness + LR install detection.
    The UI uses this to render the AI / LR readiness pills before the
    user even clicks Run."""
    ai_blob = {"ok": False, "error": "ai_assistant module unavailable"}
    try:
        from tools.ai_assistant import client as ai_client
        ai_blob = ai_client.health()
    except Exception as exc:
        ai_blob = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    lr_blob = {"detected": False}
    try:
        from tools.lr_runner.shared import detect_lr_install
        lr_blob = detect_lr_install()
    except Exception as exc:
        lr_blob = {"detected": False, "error": f"{type(exc).__name__}: {exc}"}

    send_json({"ok": True, "ai": ai_blob, "lr_install": lr_blob})


def _handle_trace(send_json: Callable[..., None]) -> None:
    """Trace-only view. Same data as /agent/state but pruned to just
    the event log + run metadata — handy for tailing without re-
    fetching the full per-node detail tree on every poll."""
    state = load_state()
    send_json({
        "ok":         True,
        "run_id":     state.get("run_id"),
        "status":     state.get("status"),
        "started_at": state.get("started_at"),
        "ended_at":   state.get("ended_at"),
        "trace":      state.get("trace") or [],
    })


# ── POST ───────────────────────────────────────────────────────────────────

def _handle_start(raw_body_text: str,
                  send_json: Callable[..., None]) -> None:
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    inputs = doc_or_err if isinstance(doc_or_err, dict) else {}
    # ``stop_after`` is a meta-control (not a real input), so peel it off
    # before forwarding. Powers the "Run Enhance only" button on Step 2
    # of the unified pipeline page — it asks the runner to halt after a
    # named node so the user can review enhance proposals before
    # committing to the full run.
    stop_after = inputs.pop("_stop_after_node", None) \
        or inputs.pop("stop_after", None)
    # Tier 3.3: peel ``start_from`` off the body the same way. The
    # field can arrive under either ``start_from`` (the public name
    # we expose to the UI) or ``_start_from_node`` (the internal
    # marker the runner stamps onto state["inputs"]).
    start_from = inputs.pop("_start_from_node", None) \
        or inputs.pop("start_from", None)
    result = runner_mod.start(inputs_override=inputs or None,
                              stop_after=stop_after,
                              start_from=start_from)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
    send_json({**result, "state": load_state()}, status)


def _handle_cancel(send_json: Callable[..., None]) -> None:
    result = runner_mod.cancel()
    send_json({**result, "state": load_state()})


def _handle_force_kill(send_json: Callable[..., None]) -> None:
    """Panic button: kill EVERYTHING the LR pipeline could have spawned
    and clear every "is something running?" flag.

    What this does, in order:

      1. ``runner_mod.cancel()`` — set the cooperative cancel flag so
         the agent thread stops at its next yield (best-effort wind
         down).
      2. ``stage3_execute.cancel(state)`` — terminate every mdrv pid
         tracked in the runner's execution state and mark the run
         cancelled.
      3. ``kill_all_by_image_name`` — sweep-kill orphans by image
         name (mdrv.exe, Wlrun.exe, magentproc.exe, analysisui.exe).
         Catches processes that aren't tracked in any state file
         because the state was wiped while children were alive (the
         exact "Cancel the running agent first" deadlock the user
         hit when the recorder refused a re-upload).
      4. ``runner_mod.force_release()`` — hard-reset the agent's
         in-memory thread tracker so ``/agent/state.running`` is
         False on the very next poll, even if the old thread is
         still alive but stuck.
      5. Write the runner state back so ``execution.status`` is
         ``cancelled`` (the user's UI uses this to re-enable buttons
         like "Upload script" that gate on ``is_running``).

    Always returns 200 OK with a structured summary the UI can show
    in a banner. Any individual step that fails is recorded in
    ``warnings`` but does not abort the rest — the whole point of
    the panic button is "do as much as you can, never refuse".
    """
    summary: dict = {
        "ok": True,
        "agent_cancel":      None,
        "execute_cancel":    None,
        "image_sweep":       None,
        "agent_release":     None,
        "warnings":          [],
        "summary":           "",
    }

    # Step 1: cooperative agent cancel. Doesn't kill the thread, just
    # asks it to stop at its next yield.
    try:
        summary["agent_cancel"] = runner_mod.cancel()
    except Exception as exc:                  # noqa: BLE001
        summary["warnings"].append(f"agent.cancel raised: {exc!r}")

    # Step 2: kill mdrv pids tracked in the runner's execution state.
    # Done BEFORE the image-name sweep so the engine can update its
    # state.json (vusers[*].killed_by, status='cancelled') for the
    # ones it knows about.
    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage3_execute
        lrr_state = lrr_shared.load_state()
        cancel_result = stage3_execute.cancel(lrr_state)
        lrr_shared.save_state(lrr_state)
        summary["execute_cancel"] = cancel_result
    except Exception as exc:                  # noqa: BLE001
        summary["warnings"].append(
            f"lr_runner.execute_cancel raised: {exc!r}")

    # Step 3: sweep-kill orphan LR processes by image name. Catches
    # anything the state-aware cancel above missed (most commonly
    # mdrv pids from a wiped state).
    try:
        from tools.lr_runner.lr_proc import kill_all_by_image_name
        summary["image_sweep"] = kill_all_by_image_name()
    except Exception as exc:                  # noqa: BLE001
        summary["warnings"].append(
            f"image-name kill sweep raised: {exc!r}")

    # Step 4: hard-release the agent thread bookkeeping. After this
    # call ``runner_mod.is_running()`` returns False, which unblocks
    # the recorder's "Cancel the running agent first" guard.
    try:
        summary["agent_release"] = runner_mod.force_release()
    except Exception as exc:                  # noqa: BLE001
        summary["warnings"].append(f"force_release raised: {exc!r}")

    # Stitch a one-line headline for the UI banner. We surface the
    # number of processes killed and the count of any warnings so
    # the user gets a meaningful status, not a "done" with no
    # details.
    sweep      = summary.get("image_sweep") or {}
    killed_map = sweep.get("killed") or {}
    killed_n   = sum(killed_map.values())
    parts: list[str] = []
    if killed_n:
        kpart = ", ".join(f"{n}× {img}" for img, n in killed_map.items())
        parts.append(f"killed {killed_n} process(es) ({kpart})")
    else:
        parts.append("no LR processes were running")
    if (summary.get("agent_release") or {}).get("thread_alive"):
        parts.append("released stuck agent thread")
    if summary["warnings"]:
        parts.append(f"{len(summary['warnings'])} warning(s)")
    summary["summary"] = "Force-kill complete: " + "; ".join(parts) + "."

    send_json({**summary, "state": load_state()}, HTTPStatus.OK)


def _handle_rerun_verdict(send_json: Callable[..., None]) -> None:
    """Re-run ONLY the verdict node against the current agent state.

    Why a dedicated endpoint? Three real-world cases:

      * **Cold-start timeout** — the first call to a 7B local model
        often blows past our 240s timeout while Ollama loads weights
        from disk. The verdict node degrades to ``skipped`` with a
        helpful headline. The user shouldn't have to re-run the
        full pipeline (validate + execute + report) just to get the
        narration; one button → re-ask Ollama → done in 30s once the
        model is warm.

      * **Ollama was offline at run-time** — user launched Ollama
        AFTER the pipeline ran. State now has report=ok and
        verdict=skipped; we can synthesise a verdict from the
        already-on-disk report without re-running anything else.

      * **User wants a fresh narration** — they tweaked the system
        prompt or want a second opinion from a different model;
        re-running verdict in isolation is cheap.

    Refuses (409) when:
      * the agent is currently running — we don't want to mutate
        ``state.verdict`` while the graph is mid-flight, AND
      * the report node hasn't finished — verdict needs the report
        metrics; without them the prompt is a stub.
    """
    if runner_mod.is_running():
        send_json({"ok": False,
                   "error": "Agent is currently running — let the "
                            "current run finish before re-running "
                            "the verdict.",
                   "state": load_state()},
                  HTTPStatus.CONFLICT)
        return

    state = load_state()
    nodes = state.get("nodes") or {}
    report_status = (nodes.get("report") or {}).get("status")
    if report_status not in ("ok",):
        send_json({"ok": False,
                   "error": "No completed report to verdict against. "
                            "Run the pipeline at least once so a "
                            "report.html is on disk, then come back.",
                   "report_status": report_status,
                   "state": state},
                  HTTPStatus.CONFLICT)
        return

    # Lazy import so a broken AI module doesn't break unrelated
    # endpoints. Mirrors the pattern in ``graph.build_graph``.
    from .nodes import verdict as n_verdict

    try:
        n_verdict.run(state)
    except Exception as exc:                  # noqa: BLE001 — surface
        send_json({"ok": False,
                   "error": f"verdict node raised: {exc!r}",
                   "state": load_state()},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    save_state(state)
    final_verdict = (state.get("verdict") or {}).get("verdict")
    final_score   = (state.get("verdict") or {}).get("score")
    headline      = (state.get("verdict") or {}).get("headline") or ""
    msg = (f"{(final_verdict or 'verdict').upper()}"
           f"{f' ({final_score}/100)' if final_score is not None else ''} — "
           f"{headline}".strip()
           if final_verdict else
           "Verdict re-run completed (see state.verdict for details).")
    send_json({"ok": True,
               "message": msg,
               "verdict": state.get("verdict"),
               "state": state},
              HTTPStatus.OK)


def _handle_upload_script(raw_body_bytes: bytes,
                          send_json: Callable[..., None],
                          raw_handler=None) -> None:
    """Accept a zipped VuGen script and import it *eagerly* into the LR
    Runner workspace via ``stage0_prepare(source='upload')``. The agent's
    ``import_script`` node then runs in pure verify-mode (source='uploaded')
    when the user clicks Run.

    Why eager? Two reasons:

      1. Validation feedback (bad zip / >200 MB / no Action.c) happens at
         upload time when the user is still on the page and can fix it,
         not 5 seconds into an agent run.
      2. The agent thread stays tiny and synchronous — it never has to
         juggle multipart uploads or stream raw bytes through its state.

    Refuses while a run is in flight so an upload mid-run can't yank the
    script out from under the executor."""
    # Bail if the agent is mid-run — replacing the script under a running
    # pipeline would silently break Stages 2/3/4. Refuse, surface why.
    if runner_mod.is_running():
        send_json({"ok": False,
                   "error": "Cancel the running agent first; uploading a "
                            "new script mid-run is unsafe."},
                  HTTPStatus.CONFLICT)
        return

    filename = None
    if raw_handler is not None:
        try:
            filename = raw_handler.headers.get("X-Filename")
        except Exception:
            filename = None

    # Defer to the existing LR Runner stage. It owns extraction, magic-
    # byte checks, MAX_UPLOAD_BYTES enforcement, and Action.c discovery —
    # so the agent inherits all those guards for free.
    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage0_prepare
    except Exception as exc:                                  # pragma: no cover
        send_json({"ok": False,
                   "error": f"LR Runner not importable: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    lrr_state = lrr_shared.load_state()
    result = stage0_prepare.run(
        lrr_state,
        source="upload",
        raw_body_bytes=raw_body_bytes,
        original_filename=filename,
    )
    lrr_shared.save_state(lrr_state)

    # Stash a hint into the AGENT state so the UI can render an
    # "uploaded: my-script.zip (47 files)" pill and the import_script
    # node knows to run in verify-only mode.
    agent_state = load_state()
    if result.get("ok"):
        script = (lrr_state.get("script") or {})
        agent_state.setdefault("inputs", {})["script_source"]   = "uploaded"
        agent_state["inputs"]["uploaded_script_name"]            = script.get("name") or filename
        agent_state["inputs"]["uploaded_script_file_count"]      = script.get("file_count")
        agent_state["inputs"]["uploaded_script_size_bytes"]      = script.get("size")
        save_state(agent_state)
        send_json({"ok": True,
                   "message": result.get("message", "Uploaded."),
                   "script": script,
                   "state":  agent_state})
        return

    # Failure path — surface the LR Runner stage's error verbatim so
    # the user sees the same hint they'd see in /tools/lr-runner.
    send_json({"ok": False,
               "error": result.get("message", "Upload failed."),
               "state": agent_state},
              HTTPStatus.BAD_REQUEST)


# ── Local-folder import ────────────────────────────────────────────────────
# Hard ceiling. After whitelist filtering a real script is typically
# <2 MB; anything bigger is almost always recording artefacts that
# slipped through. Same number as the upload endpoint for consistency.
_LOCAL_FOLDER_MAX_BYTES = 200 * 1024 * 1024
# Per-file ceiling. Script files (.c, .h, .cfg, .usr, parameter files)
# are tiny. A single file >50 MB inside a script folder is virtually
# always a recording snapshot or capture file the user forgot to clean.
_LOCAL_FOLDER_MAX_FILE_BYTES = 50 * 1024 * 1024

# ── Whitelist approach ───────────────────────────────────────────────────
# We include ONLY files that VuGen needs at replay time. This is much
# safer than a blacklist because:
#   * VuGen versions invent new metadata dirs over time (data, data2,
#     data3, combined, recording_state, …) and a blacklist forgets at
#     least one of them.
#   * Recording snapshots have arbitrarily long base64-ish filenames
#     (e.g. "t545_ChVDaHJvbWUv…138.txt") that blow past Windows
#     MAX_PATH when re-extracted into our deep workspace path.
#
# If a user's script genuinely needs a file outside this list, they
# can fall back to the zip-upload path which extracts everything.
_KEEP_EXTENSIONS = {
    ".c", ".h",                 # script source + helpers (Action.c, globals.h, …)
    ".usr", ".usp",             # script descriptors
    ".cfg",                     # runtime config (default.cfg)
    ".prm", ".dat", ".par",     # parameter files
    ".grp",                     # parameter groups
    ".ini",                     # legacy config some scripts ship with
}
# Names we explicitly include regardless of extension (covers files
# VuGen ships with no extension or unusual ones).
_KEEP_NAMES = {
    "globals.h",
}
# Directory names we NEVER descend into. Matched case-insensitively
# AND with numeric suffix stripped — "data", "data2", "data17" all
# match "data"; "result", "result1", "results" all match "result".
_SKIP_DIR_PREFIXES = {
    "data", "result", "combined", "extra",
    "__macosx", ".git", ".vs", "bin", "obj", "recording",
}


def _is_skipped_dir(name: str) -> bool:
    """Strip a trailing run of digits then compare against the skip
    prefix set. Tolerates new VuGen variants without code changes."""
    base = name.lower().rstrip("0123456789")
    return base in _SKIP_DIR_PREFIXES


def _is_kept_file(name: str) -> bool:
    """Whitelist check — see _KEEP_EXTENSIONS / _KEEP_NAMES rationale."""
    lower = name.lower()
    if lower in {n.lower() for n in _KEEP_NAMES}:
        return True
    _root, ext = os.path.splitext(lower)
    return ext in _KEEP_EXTENSIONS


def _zip_local_folder(folder: str) -> tuple[bytes | None, str]:
    """Walk ``folder`` and return ``(zip_bytes, error_or_empty)``.

    Only files matching the whitelist above are included. Recording
    snapshots, debug captures, and IDE metadata are dropped — the
    resulting zip is typically <2 MB even for a folder that's 4 GB
    on disk."""
    total = 0
    members: list[tuple[str, str]] = []  # (arcname, abs_path)
    skipped_dirs: list[str] = []
    skipped_files = 0
    oversize_files: list[str] = []

    for root, dirs, files in os.walk(folder):
        # In-place prune so os.walk doesn't descend into skipped dirs.
        kept_dirs = []
        for d in dirs:
            if _is_skipped_dir(d):
                skipped_dirs.append(os.path.relpath(os.path.join(root, d), folder))
            else:
                kept_dirs.append(d)
        dirs[:] = kept_dirs

        for name in files:
            if not _is_kept_file(name):
                skipped_files += 1
                continue
            abs_path = os.path.join(root, name)
            try:
                size = os.path.getsize(abs_path)
            except OSError:
                continue
            if size > _LOCAL_FOLDER_MAX_FILE_BYTES:
                oversize_files.append(
                    f"{os.path.relpath(abs_path, folder)} ({size:,} bytes)"
                )
                continue
            total += size
            if total > _LOCAL_FOLDER_MAX_BYTES:
                return None, (
                    f"Filtered folder still exceeds "
                    f"{_LOCAL_FOLDER_MAX_BYTES:,}-byte cap. Likely cause: "
                    f"giant parameter files. Trim them and retry."
                )
            arcname = os.path.relpath(abs_path, folder).replace(os.sep, "/")
            members.append((arcname, abs_path))

    has_action = any(m[0].lower().endswith("action.c") for m in members)
    if not has_action:
        return None, ("Folder does not contain Action.c. Point at the "
                      "VuGen script folder (the one with Action.c, "
                      "vuser_init.c, *.usr).")

    if oversize_files:
        # Don't fail — just warn via the trace event. The script can
        # still replay without the giant file in most cases.
        pass   # surface via reply summary instead of trace; see _handle_use_local_folder

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, abs_path in members:
            try:
                zf.write(abs_path, arcname)
            except OSError as exc:
                return None, f"Failed to read {abs_path!r}: {exc}"

    # Attach a small summary the caller can surface to the UI. We use
    # a side-channel attribute on the bytes object via a wrapping tuple
    # — keeps the function signature ``(bytes, error)`` stable.
    _zip_local_folder.last_summary = {                # type: ignore[attr-defined]
        "kept_files":    len(members),
        "kept_bytes":    total,
        "skipped_files": skipped_files,
        "skipped_dirs":  skipped_dirs[:10],
        "oversize_files": oversize_files[:5],
    }
    return buf.getvalue(), ""


def _handle_use_local_folder(raw_body_text: str,
                             send_json: Callable[..., None]) -> None:
    """Import a script from a local folder path. Same outcome as the
    upload endpoint — we just skip the zip-then-upload round trip
    because the bytes are already on the same machine.

    JSON body: ``{"path": "C:\\\\Users\\\\me\\\\Documents\\\\MyScript"}``."""
    if runner_mod.is_running():
        send_json({"ok": False,
                   "error": "Cancel the running agent first; importing a "
                            "new script mid-run is unsafe."},
                  HTTPStatus.CONFLICT)
        return

    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return

    path = (doc_or_err.get("path") or "").strip().strip('"').strip("'") \
           if isinstance(doc_or_err, dict) else ""
    if not path:
        send_json({"ok": False, "error": "Missing 'path' in body."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Normalise + validate the path. We DON'T resolve symlinks because
    # network shares on Windows often surface as junctions and the user
    # might legitimately want to pull from one.
    folder = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(folder):
        send_json({"ok": False, "error": f"Path does not exist: {folder}"},
                  HTTPStatus.BAD_REQUEST)
        return
    if not os.path.isdir(folder):
        send_json({"ok": False,
                   "error": f"Path is a file, not a folder: {folder}. "
                            f"If it's a .zip use the upload button instead."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Zip in memory, then hand off to the same stage0_prepare path the
    # upload endpoint uses — single import code path keeps Stages 1-5
    # blissfully unaware of where the script came from.
    zip_bytes, err = _zip_local_folder(folder)
    if not zip_bytes:
        send_json({"ok": False, "error": err}, HTTPStatus.BAD_REQUEST)
        return

    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage0_prepare
    except Exception as exc:                                  # pragma: no cover
        send_json({"ok": False,
                   "error": f"LR Runner not importable: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    folder_name = os.path.basename(folder.rstrip(os.sep)) or "local-folder"
    pseudo_filename = f"{folder_name}.zip"

    lrr_state = lrr_shared.load_state()
    result = stage0_prepare.run(
        lrr_state,
        source="upload",
        raw_body_bytes=zip_bytes,
        original_filename=pseudo_filename,
    )
    lrr_shared.save_state(lrr_state)

    agent_state = load_state()
    if result.get("ok"):
        script = lrr_state.get("script") or {}
        agent_state.setdefault("inputs", {})["script_source"]   = "uploaded"
        agent_state["inputs"]["uploaded_script_name"]            = script.get("name") or pseudo_filename
        agent_state["inputs"]["uploaded_script_file_count"]      = script.get("file_count")
        agent_state["inputs"]["uploaded_script_size_bytes"]      = script.get("size")
        agent_state["inputs"]["uploaded_script_local_folder"]    = folder
        save_state(agent_state)
        summary = getattr(_zip_local_folder, "last_summary", {}) or {}
        msg = f"Loaded from {folder}: {result.get('message', '')}".strip()
        if summary.get("skipped_dirs"):
            msg += (f"  (skipped {len(summary['skipped_dirs'])} "
                    f"recording/result dirs)")
        send_json({"ok": True,
                   "message": msg,
                   "script": script,
                   "folder": folder,
                   "filter_summary": summary,
                   "state":  agent_state})
        return

    send_json({"ok": False,
               "error": result.get("message", "Folder import failed."),
               "state": agent_state},
              HTTPStatus.BAD_REQUEST)


def _handle_reset(send_json: Callable[..., None]) -> None:
    """Wipe the agent's workspace and reset state. Does NOT touch the
    LR Runner / correlation workspaces — the user can do that
    independently from their own UIs.

    Refuses while a run is in flight to avoid yanking state out from
    under the runner thread."""
    if runner_mod.is_running():
        send_json({"ok": False,
                   "error": "Cancel the running agent first."},
                  HTTPStatus.CONFLICT)
        return
    try:
        shutil.rmtree(LR_AGENT_WORKSPACE, ignore_errors=True)
        ensure_lr_agent_dirs()
        save_state(default_state())
        send_json({"ok": True, "message": "LR Agent reset.",
                   "state": load_state()})
    except Exception as exc:
        send_json({"ok": False, "error": f"Reset failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)


# ── Dispatchers ────────────────────────────────────────────────────────────

def handle_get(path: str,
               send_json: Callable[..., None],
               raw_handler=None) -> bool:
    if path == "/agent/state":
        _handle_state(send_json)
        return True
    if path == "/agent/health":
        _handle_health(send_json)
        return True
    if path == "/agent/trace":
        _handle_trace(send_json)
        return True
    return False


def handle_post(path: str,
                raw_body_bytes: bytes,
                raw_body_text:  str,
                send_json: Callable[..., None],
                raw_handler=None) -> bool:
    if path == "/agent/start":
        _handle_start(raw_body_text, send_json)
        return True
    if path == "/agent/cancel":
        _handle_cancel(send_json)
        return True
    if path == "/agent/force_kill":
        _handle_force_kill(send_json)
        return True
    if path == "/agent/rerun_verdict":
        _handle_rerun_verdict(send_json)
        return True
    if path == "/agent/reset":
        _handle_reset(send_json)
        return True
    if path == "/agent/upload_script":
        _handle_upload_script(raw_body_bytes, send_json,
                              raw_handler=raw_handler)
        return True
    if path == "/agent/use_local_folder":
        _handle_use_local_folder(raw_body_text, send_json)
        return True
    return False
