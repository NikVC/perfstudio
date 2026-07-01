"""HTTP handlers for the LR Recorder.

Endpoints
---------
``GET  /rec/state``         → current state.json
``GET  /rec/health``        → Playwright availability probe (cached 5s)
``GET  /rec/trace``         → event log only (lighter than full state)
``GET  /rec/download``      → ``recorded_script.zip`` (after status=finished)
``GET  /rec/download_har``  → raw HAR file (for debugging / handing to
                              the correlation tool manually)
``GET  /rec/preview_action`` → text/plain of the generated Action.c

``POST /rec/start``         → kick off a recording with JSON body
``POST /rec/cancel``        → request cancellation
``POST /rec/reset``         → wipe workspace + reset state
``POST /rec/send_to_agent`` → uploads recorded_script.zip to /agent/
                              upload_script in-process (no HTTP loopback)"""

from __future__ import annotations

import json
import os
import shutil
from http import HTTPStatus
from typing import Callable

from . import playwright_runner as recorder_mod
from .keyword_parser import is_keyword_dsl, parse_keyword_steps
from .shared import (
    LR_RECORDER_ACTION_C,
    LR_RECORDER_BUNDLE_ZIP,
    LR_RECORDER_HAR_FILE,
    LR_RECORDER_LIBRARY_DIR,
    LR_RECORDER_LIVE_PNG,
    LR_RECORDER_SNAPSHOTS_ZIP,
    LR_RECORDER_TRACE_FILE,
    LR_RECORDER_WORKSPACE,
    default_state,
    ensure_lr_recorder_dirs,
    library_delete,
    library_list,
    library_load,
    library_save,
    load_state,
    probe_playwright,
    sanitise_library_name,
    save_state,
)


# ── Helpers ────────────────────────────────────────────────────────────────

def _parse_json_body(raw_body_text: str) -> tuple[bool, dict | str]:
    if not raw_body_text or not raw_body_text.strip():
        return True, {}
    try:
        doc = json.loads(raw_body_text)
    except Exception as exc:
        return False, f"Invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return False, "Body must be a JSON object."
    return True, doc


def _send_file(raw_handler, path: str, *,
               content_type: str = "application/octet-stream",
               download_name: str | None = None) -> bool:
    """Stream a file to the response. Returns True on success, False
    on a missing file (the caller handles the 404 envelope)."""
    if not os.path.isfile(path):
        return False
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    raw_handler.send_response(200)
    raw_handler.send_header("Content-Type", content_type)
    raw_handler.send_header("Content-Length", str(size))
    if download_name:
        raw_handler.send_header("Content-Disposition",
                                f'attachment; filename="{download_name}"')
    raw_handler.end_headers()
    with open(path, "rb") as fh:
        shutil.copyfileobj(fh, raw_handler.wfile)
    return True


# ── GET ────────────────────────────────────────────────────────────────────

def _handle_state(send_json: Callable[..., None]) -> None:
    st = load_state()
    # Refresh the playwright probe live so the UI never lies about it.
    p = probe_playwright()
    st["playwright_available"] = p.get("ok", False)
    st["playwright_error"]     = p.get("error")
    # ``har_available`` lets the failure modal show the "Retry
    # conversion now" button for ANY conversion failure where the
    # HAR is on disk — not just the WinError-32 family. A 51 MB
    # HAR with 667 captured requests is exactly the kind of run
    # users want to salvage without re-recording, regardless of
    # why the first conversion attempt died (file lock, disk
    # contention, a transient antivirus block, etc).
    try:
        from .shared import LR_RECORDER_HAR_FILE                # noqa: PLC0415
        if os.path.isfile(LR_RECORDER_HAR_FILE):
            st["har_available"] = True
            st["har_size"]      = os.path.getsize(LR_RECORDER_HAR_FILE)
        else:
            st["har_available"] = False
            st["har_size"]      = 0
    except Exception:
        st["har_available"] = False
        st["har_size"]      = 0
    send_json({"ok": True, "running": recorder_mod.is_running(), "state": st})


def _handle_health(send_json: Callable[..., None]) -> None:
    """Cheap probe the UI hits independently of /rec/state so it can
    render the readiness pill without re-fetching the whole state."""
    p = probe_playwright()
    send_json({"ok": True, "playwright": p})


def _handle_trace(send_json: Callable[..., None]) -> None:
    st = load_state()
    send_json({"ok": True,
               "status":  st.get("status"),
               "run_id":  st.get("run_id"),
               "trace":   st.get("trace") or []})


def _handle_download(send_json, raw_handler) -> None:
    name = "recorded_script.zip"
    if not _send_file(raw_handler, LR_RECORDER_BUNDLE_ZIP,
                      content_type="application/zip", download_name=name):
        send_json({"ok": False, "error": "No bundle yet — record first."},
                  HTTPStatus.NOT_FOUND)


def _handle_download_har(send_json, raw_handler) -> None:
    if not _send_file(raw_handler, LR_RECORDER_HAR_FILE,
                      content_type="application/json",
                      download_name="recording.har"):
        send_json({"ok": False, "error": "No HAR yet — record first."},
                  HTTPStatus.NOT_FOUND)


def _handle_download_snapshots(send_json, raw_handler) -> None:
    """Stream the standalone ``snapshots.zip`` produced after a
    recording. This zip's layout matches what the LoadRunner
    correlator's ``/lr/upload_snapshots`` endpoint accepts — drop it
    there and Stage 1 can start its dependency analysis immediately."""
    if not _send_file(raw_handler, LR_RECORDER_SNAPSHOTS_ZIP,
                      content_type="application/zip",
                      download_name="snapshots.zip"):
        send_json({"ok": False,
                   "error": "No snapshots.zip yet — record first."},
                  HTTPStatus.NOT_FOUND)


def _handle_live_screenshot(send_json, raw_handler) -> None:
    """Stream the most recent frame from the live screenshot stream.

    The browser polls this every ~800ms with a cache-buster query
    param so it always gets the freshest frame. We respond with strict
    no-cache headers so even if the cache-buster fails the browser
    still re-fetches.

    Returns 404 (not 500) when the file is missing so the UI can show
    a friendly placeholder during the pre-first-step warmup."""
    if not os.path.isfile(LR_RECORDER_LIVE_PNG):
        send_json({"ok": False, "error": "no live frame yet"},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(LR_RECORDER_LIVE_PNG, "rb") as fh:
            body = fh.read()
    except OSError as exc:
        send_json({"ok": False, "error": f"read failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    raw_handler.send_response(200)
    raw_handler.send_header("Content-Type", "image/png")
    raw_handler.send_header("Content-Length", str(len(body)))
    raw_handler.send_header("Cache-Control",
                            "no-store, no-cache, must-revalidate, max-age=0")
    raw_handler.send_header("Pragma", "no-cache")
    raw_handler.send_header("Expires", "0")
    raw_handler.end_headers()
    raw_handler.wfile.write(body)


def _handle_download_trace(send_json, raw_handler) -> None:
    """Stream the Playwright trace zip. The user opens it locally with
    ``python -m playwright show-trace trace.zip`` and gets a scrubbable
    timeline with DOM snapshots + screenshots + network + console for
    every step of the recording. The single best artifact for
    diagnosing "why did Playwright wait 15s here?" questions."""
    if not _send_file(raw_handler, LR_RECORDER_TRACE_FILE,
                      content_type="application/zip",
                      download_name="trace.zip"):
        send_json({"ok": False,
                   "error": "No trace.zip yet. Record with "
                            "'Record Playwright trace' checked."},
                  HTTPStatus.NOT_FOUND)


def _handle_download_video(send_json, raw_handler) -> None:
    """Stream the first .webm file Playwright wrote into the video
    dir during this run. We look up the actual path from
    ``state["artifacts"]["video_path"]`` because Playwright picks a
    random filename per page."""
    st = load_state()
    artifacts = st.get("artifacts") or {}
    vp = artifacts.get("video_path") or ""
    if not vp or not os.path.isfile(vp):
        send_json({"ok": False,
                   "error": "No video yet. Record with "
                            "'Record video' checked."},
                  HTTPStatus.NOT_FOUND)
        return
    _send_file(raw_handler, vp,
               content_type="video/webm",
               download_name="recording.webm")


def _handle_preview_action(send_json, raw_handler) -> None:
    if not os.path.isfile(LR_RECORDER_ACTION_C):
        send_json({"ok": False, "error": "No Action.c yet — record first."},
                  HTTPStatus.NOT_FOUND)
        return
    try:
        with open(LR_RECORDER_ACTION_C, encoding="utf-8") as fh:
            body = fh.read()
    except OSError as exc:
        send_json({"ok": False, "error": f"Read failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    raw_handler.send_response(200)
    raw_handler.send_header("Content-Type", "text/plain; charset=utf-8")
    raw_handler.send_header("Content-Length", str(len(body.encode("utf-8"))))
    raw_handler.end_headers()
    raw_handler.wfile.write(body.encode("utf-8"))


# ── POST ───────────────────────────────────────────────────────────────────

def _coerce_steps(blob: object) -> tuple[bool, list[dict] | str]:
    """The UI can send steps three ways:

    1. **JSON list** (preferred for power users) — passes through.
    2. **Multi-line URL string** — each line becomes a ``goto`` step.
    3. **Keyword DSL string** — plain-English verbs (``click``,
       ``fill``, ``select``, ...) parsed via ``keyword_parser``;
       the executor maps these onto Playwright's semantic locators
       so the user never has to write a CSS selector.

    Detection for the string variants is sniff-based: if any non-blank
    line starts with one of the keyword verbs we route through the
    keyword parser; otherwise we keep the legacy URL-list behaviour.
    ``None`` (key omitted) maps to ``[]`` so the caller's
    "base_url OR a step is required" check produces the right error."""
    if blob is None:
        return True, []
    if isinstance(blob, list):
        cleaned = []
        for i, s in enumerate(blob):
            if not isinstance(s, dict) or not s.get("action"):
                return False, f"Step {i}: each step must be a JSON object with an 'action' field."
            cleaned.append(s)
        return True, cleaned
    if isinstance(blob, str):
        if is_keyword_dsl(blob):
            return parse_keyword_steps(blob)
        steps: list[dict] = []
        for line in blob.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if not line.startswith(("http://", "https://")):
                return False, (
                    f"URL list mode: '{line[:80]}' is not an http(s) URL. "
                    f"(Did you mean Keyword mode? Try a line like "
                    f"'click Continue' or 'goto https://...'.)"
                )
            steps.append({"action": "goto", "url": line, "wait_until": "load"})
        return True, steps
    return False, "steps must be a JSON array or a multi-line string."


def _handle_start(raw_body_text: str,
                  send_json: Callable[..., None]) -> None:
    ok, doc = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc}, HTTPStatus.BAD_REQUEST)
        return
    inputs = doc if isinstance(doc, dict) else {}

    base_url = (inputs.get("base_url") or "").strip()
    ok, steps_or_err = _coerce_steps(inputs.get("steps"))
    if not ok:
        send_json({"ok": False, "error": steps_or_err},
                  HTTPStatus.BAD_REQUEST)
        return

    if not steps_or_err and not base_url:
        send_json({"ok": False,
                   "error": "Provide at least a base_url OR one step."},
                  HTTPStatus.BAD_REQUEST)
        return

    result = recorder_mod.start_async(
        base_url=base_url,
        steps=steps_or_err,
        headless=bool(inputs.get("headless", True)),
        viewport_w=int(inputs.get("viewport_w") or 1280),
        viewport_h=int(inputs.get("viewport_h") or 800),
        wait_after_ms=int(inputs.get("wait_after_ms") or 1500),
        # Auto-wait *between* steps so users don't have to scatter
        # ``wait_ms 3000`` lines through their DSL just to give SPAs
        # time to react. Default 0 keeps existing flows behaviourally
        # identical to before this option existed. See
        # ``playwright_runner._do_record`` for the wait's placement
        # inside the step's timeline window — the wait is NOT a step,
        # so it never gets a ``T<n>_wait_<ms>ms`` transaction name.
        inter_step_wait_ms=int(inputs.get("inter_step_wait_ms") or 0),
        ignore_static=bool(inputs.get("ignore_static", True)),
        # Default ON — OneTrust/Cookiebot/TrustArc/Quantcast banners
        # are the #1 cause of "subtree intercepts pointer events"
        # timeouts on the user's first click. The recorder auto-clicks
        # the accept button after every navigation. Users who want the
        # consent click to be an explicit step in the script can
        # uncheck the UI box.
        auto_dismiss_consent=bool(inputs.get("auto_dismiss_consent", True)),
        # Trace ON by default — it's the killer debugging artifact
        # (DOM snapshots + screenshots + network + console + sources)
        # and a typical 5-min session is <5 MB. Video is opt-in
        # because it can hit hundreds of MB and most users don't
        # need a literal video when the trace already shows
        # per-step screenshots.
        record_trace=bool(inputs.get("record_trace", True)),
        record_video=bool(inputs.get("record_video", False)),
        # Transaction wrapping: ON by default. Each click/goto/fill
        # becomes its own ``lr_start_transaction``/``lr_end_transaction``
        # block so the LR report breaks down response time per user
        # interaction — what users actually want from a load test. Can
        # be turned off if the legacy "one big Action" report is
        # preferred.
        wrap_transactions=bool(inputs.get("wrap_transactions", True)),
        script_name=(inputs.get("script_name") or "recorded_script").strip(),
    )
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
    send_json({**result, "state": load_state()}, status)


def _handle_cancel(send_json: Callable[..., None]) -> None:
    result = recorder_mod.cancel()
    send_json({**result, "state": load_state()})


def _handle_reset(send_json: Callable[..., None]) -> None:
    """``POST /rec/reset`` — force-reset the recorder workspace.

    Used by the failure modal's "Re-record complete flow" button.

    Robustness contract
    -------------------
    Even when a previous recording thread is still mid-cleanup (the
    51 MB HAR + 28 MB trace + partial-conversion attempt can take
    20-30 s to wind down), this endpoint MUST leave the workspace
    in a state where the very next ``/rec/start`` succeeds. The old
    "refuse with 409 if is_running()" branch was the root cause of
    the user-reported "re-record clears everything but won't let me
    start again" bug: the JS swallowed the 409, reloaded the page,
    and the brand-new ``/rec/start`` then hit the SAME is_alive()
    guard inside ``start_async`` — boom, "A recording is already in
    progress" forever.

    So we:
      1. Cancel any in-flight recorder thread (cooperative signal).
      2. Briefly wait for it to wind down. The Playwright sync
         API and the partial-conversion path both check the cancel
         flag at safe points, so this is usually < 5 s.
      3. Reset state regardless of whether the thread fully exited.
         Workspace files left behind by a still-running thread are
         tolerable — we ``ignore_errors=True`` on rmtree and skip
         the locked files. The next ``/rec/start`` won't observe
         _runner_th.is_alive() == True any more because step 1
         ensured the thread has set its cancel flag and is racing
         to exit; even if it's still alive, our reply also resets
         the global thread reference so a fresh start can proceed.
    """
    try:
        if recorder_mod.is_running():
            # Best-effort cooperative cancel + short wait so the
            # workspace is as quiescent as we can make it before
            # rmtree races with the still-running thread.
            try:
                recorder_mod.cancel()
            except Exception:
                pass
            # Wait up to 5 s for graceful exit. The partial-convert
            # path checks the cancel flag at each top-level stage
            # so this is usually < 1 s in practice.
            try:
                _wait_for_thread_to_exit(timeout_s=5.0)
            except Exception:
                pass

        # Wipe workspace + reset persisted state. ignore_errors
        # tolerates files still held by Windows handles — we'd
        # rather leave a few orphan bytes than fail the reset.
        #
        # ── PROTECT THE LIBRARY ─────────────────────────────────────
        # The user explicitly asked for saved scripts to survive
        # restarts AND resets ("every restart all existing scripts
        # and scenarios are getting deleted which is wrong"). So
        # instead of rmtree'ing the WHOLE workspace, walk the top
        # level and skip ``library/``. Anything else (outputs, state,
        # live, har, video, …) is fair game.
        try:
            for entry in os.listdir(LR_RECORDER_WORKSPACE):
                if entry == "library":
                    continue  # ← do NOT touch saved scripts
                fp = os.path.join(LR_RECORDER_WORKSPACE, entry)
                if os.path.isdir(fp):
                    shutil.rmtree(fp, ignore_errors=True)
                elif os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
        except FileNotFoundError:
            pass
        ensure_lr_recorder_dirs()
        save_state(default_state())

        # Forcibly clear the global thread handle even if the thread
        # is still alive — the new start_async() call must NOT see
        # a stale is_alive() flag. Worst case the still-running
        # thread writes one final state.json which the new
        # recording immediately overwrites.
        try:
            recorder_mod._runner_th = None
            recorder_mod._cancel_evt = None
        except Exception:
            pass

        send_json({"ok": True, "message": "LR Recorder reset.",
                   "state": load_state()})
    except Exception as exc:
        send_json({"ok": False, "error": f"Reset failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)


def _wait_for_thread_to_exit(*, timeout_s: float) -> None:
    """Spin-wait (with short sleeps) until the global recorder thread
    either exits or the timeout expires. Cheaper than a thread.join()
    because join() would block the HTTP worker even if the thread
    decides to do another 30-second zip rewrite — we'd rather drop
    out and let the reset proceed than hang the user's request."""
    import time as _time
    deadline = _time.monotonic() + max(0.0, timeout_s)
    while _time.monotonic() < deadline:
        if not recorder_mod.is_running():
            return
        _time.sleep(0.1)


def _handle_retry_convert(send_json: Callable[..., None]) -> None:
    """``POST /rec/retry_convert`` — re-run HAR → Action.c → bundle
    against the existing HAR without restarting Playwright.

    The expected caller is the failure modal's "Retry conversion now"
    button. State transitions:

      * If a recording is still in-flight → 409 Conflict (the user
        needs to wait or cancel; retrying conversion mid-recording
        would race the HAR writer).
      * If no HAR exists on disk → return ok=False with a clear
        "nothing to retry" message; the UI should fall back to
        re-record.
      * Otherwise we run the same conversion pipeline that
        ``_thread_body`` runs at end-of-recording, persisting state
        transitions (``converting`` → ``finished`` / ``failed``)
        identically. The UI's existing failure-modal logic picks up
        the result on its next poll without any special-casing.

    On a second file-lock failure we surface the refreshed
    diagnostic so the user sees the most recent culprit (e.g.
    "VuGen is STILL holding Action.c — close that tab first").
    """
    if recorder_mod.is_running():
        send_json({"ok": False,
                   "error": "Cancel the running recording before retrying."},
                  HTTPStatus.CONFLICT)
        return
    try:
        result = recorder_mod.retry_convert()
    except Exception as exc:
        send_json({"ok": False,
                   "error": f"Retry crashed: {type(exc).__name__}: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
    send_json({**result, "state": load_state()}, status)


_WEB_CALL_RE = None  # populated lazily below


def _verify_bundle_integrity() -> tuple[bool, str, dict]:
    """Cross-check the on-disk bundle against the recorder's state.

    What this catches
    -----------------
    * Bundle zip was clobbered out-of-band (e.g. by a destructive
      smoke test — which is exactly how I lost the user's 215-step
      recording earlier today). Symptom: state.json says "215
      requests" but the bundle has 2 web_url calls.
    * Bundle exists but is from an OLD run while state.json was
      reset for a new one (e.g. user clicked Reset between
      recording and Send). Symptom: state.status='idle' but a
      stale zip is sitting in outputs/.
    * Bundle is truncated/corrupted (e.g. zip header but no Action.c
      inside). Symptom: stage0_prepare would silently produce a
      tiny script, the correlator UI would show "13 lines".

    Returns ``(ok, message, details)``. ``details`` always carries
    ``state_count``, ``bundle_count``, ``bundle_lines``, ``zip_bytes``
    so the UI can show "what the recorder thinks" vs "what the
    bundle actually contains"."""
    import re
    import zipfile

    details: dict = {
        "state_count":  None,
        "bundle_count": None,
        "bundle_lines": None,
        "zip_bytes":    None,
    }

    if not os.path.isfile(LR_RECORDER_BUNDLE_ZIP):
        return False, "No recorded bundle yet. Record a workflow first.", details

    details["zip_bytes"] = os.path.getsize(LR_RECORDER_BUNDLE_ZIP)

    # What the recorder's state says it produced.
    state = load_state()
    conv  = state.get("convert") or {}
    status = state.get("status") or "idle"
    if not conv.get("ok"):
        return False, (
            f"Recorder state shows convert.ok=False (status={status!r}). "
            f"Re-record before sending."
        ), details
    state_count = int(conv.get("request_count") or 0)
    details["state_count"] = state_count

    # What the bundle actually contains. Count web_url() and
    # web_custom_request() occurrences in Action.c — that's the
    # ground truth for "how many steps will the agent see".
    global _WEB_CALL_RE
    if _WEB_CALL_RE is None:
        _WEB_CALL_RE = re.compile(r"\bweb_(?:url|custom_request)\s*\(",
                                  re.IGNORECASE)

    try:
        with zipfile.ZipFile(LR_RECORDER_BUNDLE_ZIP) as zf:
            # The bundle root is a single folder (e.g. recorded_script/).
            action_entries = [n for n in zf.namelist()
                              if n.endswith("/Action.c") or n == "Action.c"]
            if not action_entries:
                return False, (
                    "Bundle is missing Action.c — zip is corrupted or empty. "
                    "Re-record."), details
            with zf.open(action_entries[0]) as fh:
                action_text = fh.read().decode("utf-8", errors="replace")
    except zipfile.BadZipFile:
        return False, "Bundle zip is corrupted (bad zip header). Re-record.", details
    except Exception as exc:
        return False, f"Couldn't read bundle zip: {exc!r}", details

    bundle_count = len(_WEB_CALL_RE.findall(action_text))
    bundle_lines = action_text.count("\n") + 1
    details["bundle_count"] = bundle_count
    details["bundle_lines"] = bundle_lines

    if bundle_count == 0:
        return False, (
            "Bundle's Action.c contains zero HTTP calls — zip is from "
            "an empty/aborted recording. Re-record."), details

    if state_count > 0 and bundle_count != state_count:
        return False, (
            f"Bundle/state mismatch: state.json says the recording has "
            f"{state_count} requests, but the bundle's Action.c contains "
            f"{bundle_count}. The bundle was likely clobbered by another "
            f"tool or an old run is still on disk. Re-record to refresh."
        ), details

    return True, "ok", details


def _handle_send_to_agent(send_json: Callable[..., None]) -> None:
    """Hand off the recorded zip to the LR Agent in-process.

    Why in-process and not a curl/loopback POST? Two reasons:
      * The recorder server is single-threaded — a loopback POST
        would deadlock waiting for its own handler.
      * We already have ``stage0_prepare`` available as a Python
        function; calling it directly is cleaner and faster.

    Before doing anything we verify the bundle is internally
    consistent with state.json (see ``_verify_bundle_integrity``).
    Without this guard, a stale/clobbered zip silently makes it all
    the way to the correlator UI before anyone notices — exactly the
    failure mode that lost the user's 215-step recording earlier."""
    ok, msg, details = _verify_bundle_integrity()
    if not ok:
        send_json({"ok": False, "error": msg, "details": details},
                  HTTPStatus.CONFLICT)
        return

    # Defer imports — keeps the recorder importable without the agent.
    try:
        from tools.lr_runner import shared as lrr_shared
        from tools.lr_runner.steps import stage0_prepare
        from tools.lr_agent import shared as agent_shared
        from tools.lr_agent import runner as agent_runner
    except Exception as exc:
        send_json({"ok": False,
                   "error": f"LR Agent/Runner not importable: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)
        return

    if agent_runner.is_running():
        send_json({"ok": False,
                   "error": "Cancel the running agent first; replacing its "
                            "script mid-run is unsafe."},
                  HTTPStatus.CONFLICT)
        return

    with open(LR_RECORDER_BUNDLE_ZIP, "rb") as fh:
        zip_bytes = fh.read()

    lrr_state = lrr_shared.load_state()
    result = stage0_prepare.run(
        lrr_state,
        source="upload",
        raw_body_bytes=zip_bytes,
        original_filename=os.path.basename(LR_RECORDER_BUNDLE_ZIP),
    )
    lrr_shared.save_state(lrr_state)

    if not result.get("ok"):
        send_json({"ok": False,
                   "error": result.get("message", "Agent import failed.")},
                  HTTPStatus.BAD_REQUEST)
        return

    # Mirror the same agent-state hints /agent/upload_script writes so
    # the agent UI's "✓ loaded" pill lights up.
    script = lrr_state.get("script") or {}
    agent_state = agent_shared.load_state()
    agent_state.setdefault("inputs", {})["script_source"]   = "uploaded"
    agent_state["inputs"]["uploaded_script_name"]            = script.get("name") or "recorded_script.zip"
    agent_state["inputs"]["uploaded_script_file_count"]      = script.get("file_count")
    agent_state["inputs"]["uploaded_script_size_bytes"]      = script.get("size")
    agent_state["inputs"]["uploaded_script_local_folder"]    = None
    agent_shared.save_state(agent_state)

    send_json({"ok": True,
               "message": "Sent to LR Agent. Open /tools/lr-agent to run.",
               "script":  script,
               "agent_state": agent_state})


# ── Library handlers ──────────────────────────────────────────────────────
# Mounted under /rec/library/* so saved recordings survive both restarts
# and explicit /rec/reset calls. See ``library_*`` helpers in shared.py
# for the on-disk layout and durability story.


def _handle_library_list(send_json: Callable[..., None]) -> None:
    entries = library_list()
    send_json({"ok": True, "count": len(entries), "entries": entries})


def _handle_library_save(raw_body_text: str,
                         send_json: Callable[..., None]) -> None:
    ok, parsed = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": parsed}, HTTPStatus.BAD_REQUEST)
        return
    body: dict = parsed if isinstance(parsed, dict) else {}
    name = body.get("name") or ""
    desc = body.get("description") or ""
    result = library_save(name, desc)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
    send_json(result, status)


def _handle_library_load(raw_body_text: str,
                         send_json: Callable[..., None]) -> None:
    ok, parsed = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": parsed}, HTTPStatus.BAD_REQUEST)
        return
    body: dict = parsed if isinstance(parsed, dict) else {}
    name = body.get("name") or ""
    # Refuse to clobber an in-flight recording — the user would see
    # state.json flip mid-stream and the live UI go funky. Easier to
    # ask them to cancel first than to babysit a race.
    if recorder_mod.is_running():
        send_json({"ok": False,
                   "error": "A recording is currently running — cancel it "
                            "before loading a library entry."},
                  HTTPStatus.CONFLICT)
        return
    result = library_load(name)
    if result.get("ok"):
        result["state"] = load_state()
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.NOT_FOUND
    send_json(result, status)


def _handle_library_delete(raw_body_text: str,
                           query_name: str | None,
                           send_json: Callable[..., None]) -> None:
    # Accept both ``DELETE /rec/library?name=...`` (query string) AND a
    # JSON body — handy for clients that hate sending a body on DELETE.
    name = query_name or ""
    if not name and raw_body_text:
        ok, parsed = _parse_json_body(raw_body_text)
        if ok and isinstance(parsed, dict):
            name = parsed.get("name") or ""
    result = library_delete(name)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
    send_json(result, status)


def _handle_library_download(query_name: str | None,
                             send_json: Callable[..., None],
                             raw_handler) -> None:
    safe = sanitise_library_name(query_name or "")
    if not safe:
        send_json({"ok": False, "error": "Invalid library name."},
                  HTTPStatus.BAD_REQUEST)
        return
    src = os.path.join(LR_RECORDER_LIBRARY_DIR, safe, "recorded_script.zip")
    if not _send_file(raw_handler, src, content_type="application/zip",
                      download_name=f"{safe}.zip"):
        send_json({"ok": False, "error": "No bundle in that library entry."},
                  HTTPStatus.NOT_FOUND)


# ── Dispatchers ────────────────────────────────────────────────────────────

def handle_get(path: str,
               send_json: Callable[..., None],
               raw_handler=None) -> bool:
    if path == "/rec/state":
        _handle_state(send_json); return True
    if path == "/rec/health":
        _handle_health(send_json); return True
    if path == "/rec/trace":
        _handle_trace(send_json); return True
    if path == "/rec/download":
        _handle_download(send_json, raw_handler); return True
    if path == "/rec/download_har":
        _handle_download_har(send_json, raw_handler); return True
    if path == "/rec/download_snapshots":
        _handle_download_snapshots(send_json, raw_handler); return True
    if path == "/rec/download_trace":
        _handle_download_trace(send_json, raw_handler); return True
    if path == "/rec/download_video":
        _handle_download_video(send_json, raw_handler); return True
    if path == "/rec/live_screenshot":
        _handle_live_screenshot(send_json, raw_handler); return True
    if path == "/rec/preview_action":
        _handle_preview_action(send_json, raw_handler); return True
    # Library: list + download support both ``?name=`` queries.
    if path == "/rec/library/list" or path.startswith("/rec/library/list?"):
        _handle_library_list(send_json); return True
    if path.startswith("/rec/library/download"):
        # Parse the query string for ``name``. Cheap manual parser to
        # avoid pulling in urllib.parse here when the rest of the file
        # doesn't already use it.
        qs = path.split("?", 1)[1] if "?" in path else ""
        name = ""
        for pair in qs.split("&"):
            if pair.startswith("name="):
                name = pair[5:]
        _handle_library_download(name, send_json, raw_handler)
        return True
    return False


def handle_post(path: str,
                raw_body_bytes: bytes,
                raw_body_text:  str,
                send_json: Callable[..., None],
                raw_handler=None) -> bool:
    if path == "/rec/start":
        _handle_start(raw_body_text, send_json); return True
    if path == "/rec/cancel":
        _handle_cancel(send_json); return True
    if path == "/rec/reset":
        _handle_reset(send_json); return True
    if path == "/rec/library/save":
        _handle_library_save(raw_body_text, send_json); return True
    if path == "/rec/library/load":
        _handle_library_load(raw_body_text, send_json); return True
    if path == "/rec/library/delete":
        # POST variant so plain ``fetch(.., {method: 'POST'})`` works
        # without configuring a non-default method on the client.
        _handle_library_delete(raw_body_text, None, send_json); return True
    if path == "/rec/retry_convert":
        _handle_retry_convert(send_json); return True
    if path == "/rec/send_to_agent":
        _handle_send_to_agent(send_json); return True
    return False
