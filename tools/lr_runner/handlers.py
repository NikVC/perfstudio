"""HTTP handlers for the LR Runner tool.

Mirrors the dispatch pattern in ``tools/loadrunner/handlers.py`` and
``tools/loadrunner_api_builder/handlers.py``: ``server.AppHandler`` calls
:func:`handle_get` / :func:`handle_post` with the parsed URL path and
the raw body; each returns ``True`` if it owns the route.

Endpoints
---------
``GET  /lrr/state``                  → current state.json
``GET  /lrr/health``                 → re-detect LR install (no state mutation)
``GET  /lrr/scripts``                → list the multi-script library + group refs
``GET  /lrr/execute_status``         → poll the running Wlrun.exe (Stage 3)
``GET  /lrr/processes``              → snapshot LR processes alive on host
``GET  /lrr/preview_report``         → serve the generated report.html inline
``GET  /lrr/replay_log``             → fetch the mdrv.exe replay log (Stage 2)
``GET  /lrr/execute_log``            → fetch the Wlrun.exe log (Stage 3)
``GET  /lrr/download_scenario``      → stream scenario.lrs as an attachment
``GET  /lrr/download_bundle``        → stream lr_runner_bundle.zip
``GET  /lrr/download_report``        → stream report.html

``POST /lrr/use_last_correlated``    → import from tools/loadrunner export
                                       Headers: X-Mode (replace|add),
                                       X-Script-Name (friendly name)
``POST /lrr/upload_script``          → accept a zipped VuGen script
                                       Headers: X-Filename, X-Mode,
                                       X-Script-Name
``POST /lrr/scripts/remove``         → delete a library entry by script_id
``POST /lrr/groups/update``          → replace scenario.groups with a
                                       validated list of per-group configs
``POST /lrr/build_scenario``         → run Stage 1 with form values
``POST /lrr/validate``               → run Stage 2 (mdrv.exe replay)
``POST /lrr/execute``                → run Stage 3 (Wlrun.exe; backgrounds)
``POST /lrr/execute_cancel``         → kill the running Wlrun.exe
``POST /lrr/kill_pid``               → kill one specific LR pid (panel)
``POST /lrr/kill_all``               → sweep-kill mdrv/Wlrun/etc. (panel)
``POST /lrr/report``                 → run Stage 4 (analysisui.exe)
``POST /lrr/report_cancel``          → kill the in-flight analysisui.exe
``POST /lrr/reset``                  → wipe workspace + outputs

The dispatcher fast-paths on ``path.startswith("/lrr/")`` for the
parametric/static routes, then falls back to exact-match. Keeping the
prefix short (``/lrr/``) avoids any risk of colliding with the existing
``/lr/`` (correlation) and ``/lr_api/`` (API builder) namespaces."""

from __future__ import annotations

import json
import os
import shutil
from http import HTTPStatus
from typing import Callable

from .shared import (
    LR_RUNNER_BUNDLE_ZIP,
    LR_RUNNER_HISTORY_DIR,
    LR_RUNNER_LIBRARY_DIR,
    LR_RUNNER_OUTPUTS,
    LR_RUNNER_REPORT_HTML,
    LR_RUNNER_SCENARIO_LRS,
    LR_RUNNER_WORKSPACE,
    LR_STATE_LOCK,
    detect_lr_install,
    default_state,
    ensure_lr_runner_dirs,
    history_delete,
    history_get_chart_asset_path,
    history_get_charts_manifest,
    history_get_metrics,
    history_get_report_path,
    history_list,
    history_set_description,
    library_get_script,
    library_list_scripts,
    library_remove_script,
    load_state,
    resolve_scenario_groups,
    sanitise_scenario_library_name,
    save_state,
    scenario_library_delete,
    scenario_library_list,
    scenario_library_load,
    scenario_library_save,
)
from .lr_proc import (
    kill_all_by_image_name,
    kill_pid,
    list_lr_processes,
)
from .steps import (
    stage0_prepare,
    stage1_scenario,
    stage2_validate,
    stage3_execute,
    stage4_report,
)


# ── Helpers ────────────────────────────────────────────────────────────────

def _parse_json_body(raw_body_text: str) -> tuple[bool, dict | str]:
    """Lenient JSON parser. Empty body → ``{}`` (so POSTs that don't
    need a payload work without one). Anything that doesn't parse to
    a dict is a 400."""
    if not raw_body_text or not raw_body_text.strip():
        return True, {}
    try:
        doc = json.loads(raw_body_text)
    except Exception as exc:
        return False, f"Invalid JSON: {exc}"
    if not isinstance(doc, dict):
        return False, "Body must be a JSON object."
    return True, doc


def _send_file(handler, path: str, *, content_type: str,
               attachment_name: str | None = None) -> None:
    """Stream ``path`` back to the client. 404s cleanly if the file is
    missing. Used for all the GET /lrr/download_* endpoints."""
    if not os.path.isfile(path):
        body = json.dumps({"ok": False,
                           "error": f"{os.path.basename(path)} not found. "
                                    f"Run the relevant stage first."}).encode("utf-8")
        handler.send_response(HTTPStatus.NOT_FOUND)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return
    size = os.path.getsize(path)
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(size))
    if attachment_name:
        handler.send_header("Content-Disposition",
                            f'attachment; filename="{attachment_name}"')
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    with open(path, "rb") as fh:
        shutil.copyfileobj(fh, handler.wfile)


# ── GET handlers ───────────────────────────────────────────────────────────

def _handle_state(send_json: Callable[..., None]) -> None:
    send_json({"ok": True, "state": load_state()})


def _handle_health(send_json: Callable[..., None]) -> None:
    """Re-detect LR install on demand. We do NOT mutate state here —
    callers who want the detection cached run Prepare instead. This
    endpoint exists so the UI can show a live install banner without
    forcing a full prepare cycle."""
    send_json({"ok": True, "lr_install": detect_lr_install()})


def _read_log_safely(path: str, max_bytes: int = 256 * 1024) -> dict:
    """Read up to ``max_bytes`` from a log file and return a dict the
    UI can consume directly. We cap at 256 KB so a pathological
    multi-megabyte mdrv log doesn't blow up the JSON response."""
    if not path:
        return {"ok": False, "error": "No log path on record."}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"Log not found: {path}"}
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                head = b"# [truncated to last 256 KB]\n"
            else:
                head = b""
            data = head + fh.read()
        return {
            "ok":         True,
            "path":       path,
            "size_bytes": size,
            "truncated":  size > max_bytes,
            "text":       data.decode("utf-8", errors="replace"),
        }
    except Exception as exc:
        return {"ok": False, "error": f"Could not read log: {exc}"}


def _handle_replay_log(send_json: Callable[..., None]) -> None:
    state = load_state()
    log_path = (state.get("validation") or {}).get("log_path")
    send_json(_read_log_safely(log_path))


def _handle_execute_log(send_json: Callable[..., None]) -> None:
    state = load_state()
    log_path = (state.get("execution") or {}).get("log_path")
    send_json(_read_log_safely(log_path))


def _handle_preview_report(send_json: Callable[..., None],
                           raw_handler) -> None:
    """Serve the canonical report.html inline. Used by the UI iframe
    so the user can review the report without a separate download
    cycle. Falls back to a clean 404 envelope if no report has been
    generated yet."""
    state = load_state()
    html_path = (state.get("report") or {}).get("html_path") or LR_RUNNER_REPORT_HTML
    if not os.path.isfile(html_path):
        send_json({"ok": False,
                   "error": "No report.html yet — run Stage 4 first."},
                  HTTPStatus.NOT_FOUND)
        return
    # Stream the HTML directly so the iframe gets a real text/html
    # response instead of a JSON envelope.
    _send_file(raw_handler, html_path,
               content_type="text/html; charset=utf-8",
               attachment_name=None)


# ── Test history handlers ─────────────────────────────────────────────────
# Backs the "📜 Test history" panel on the Report stage. Every successful
# Stage 4 / report run is auto-archived under tools/lr_runner/history/
# (see stage4_report.run + shared.history_save). These endpoints let the
# UI list, view, compare and delete entries.

def _qs_param(path_or_qs: str, key: str) -> str:
    """Cheap URL-query-string extractor. Used for ``id=`` /``a=`` /
    ``b=`` lookups on history GETs without a full ``urlparse`` import.
    Returns ``""`` when the key is missing or the value is empty."""
    qs = path_or_qs.split("?", 1)[1] if "?" in path_or_qs else path_or_qs
    if not qs:
        return ""
    for pair in qs.split("&"):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        if k == key:
            from urllib.parse import unquote_plus
            return unquote_plus(v)
    return ""


def _handle_history_list(send_json: Callable[..., None]) -> None:
    """Return every archived run, newest-first. Cheap — one
    ``listdir`` + one ``meta.json`` read per entry."""
    send_json({"ok": True, "entries": history_list()})


def _handle_history_report(send_json: Callable[..., None],
                           raw_handler, qs: str) -> None:
    """Serve one entry's report.html so the iframe can render it
    without needing a copy of the file on the live workspace path."""
    name = _qs_param(qs, "id")
    if not name:
        send_json({"ok": False, "error": "Missing id query param."},
                  HTTPStatus.BAD_REQUEST)
        return
    p = history_get_report_path(name)
    if not p:
        send_json({"ok": False,
                   "error": f"History entry '{name}' has no report.html."},
                  HTTPStatus.NOT_FOUND)
        return
    _send_file(raw_handler, p,
               content_type="text/html; charset=utf-8",
               attachment_name=None)


def _handle_history_download(send_json: Callable[..., None],
                             raw_handler, qs: str) -> None:
    """Same source as /lrr/history/report but with a Content-
    Disposition: attachment header so the browser saves it instead
    of rendering inline."""
    name = _qs_param(qs, "id")
    if not name:
        send_json({"ok": False, "error": "Missing id query param."},
                  HTTPStatus.BAD_REQUEST)
        return
    p = history_get_report_path(name)
    if not p:
        send_json({"ok": False,
                   "error": f"History entry '{name}' has no report.html."},
                  HTTPStatus.NOT_FOUND)
        return
    _send_file(raw_handler, p,
               content_type="text/html; charset=utf-8",
               attachment_name=f"{name}.report.html")


def _handle_history_compare(send_json: Callable[..., None], qs: str) -> None:
    """Return both entries' metrics blobs so the UI can render a
    side-by-side diff client-side. The UI does the diff math (pure
    presentation) — we just deliver the raw structured data.

    Response shape::

        {
          "ok":    True,
          "a":     {"name": str, "meta": {...}, "metrics": {...}},
          "b":     {"name": str, "meta": {...}, "metrics": {...}},
          "missing": [str, ...]   # ids that didn't resolve to an entry
        }
    """
    a = _qs_param(qs, "a")
    b = _qs_param(qs, "b")
    if not a or not b:
        send_json({"ok": False,
                   "error": "Both 'a' and 'b' query params are required."},
                  HTTPStatus.BAD_REQUEST)
        return
    if a == b:
        send_json({"ok": False,
                   "error": "Pick two DIFFERENT history entries to compare."},
                  HTTPStatus.BAD_REQUEST)
        return
    from .shared import history_get_meta
    out: dict = {"ok": True, "missing": []}
    for label, name in (("a", a), ("b", b)):
        meta = history_get_meta(name)
        if not meta:
            out["missing"].append(name)
            out[label] = {"name": name, "meta": {}, "metrics": {}}
            continue
        metrics = history_get_metrics(name)
        out[label] = {"name": name, "meta": meta, "metrics": metrics}
    if out["missing"]:
        # Still return 200 so the UI can render a "missing" message
        # without treating the whole compare as a hard failure.
        out["ok"] = False
        out["error"] = (f"Could not load: {', '.join(out['missing'])}. "
                        f"Maybe deleted from another tab?")
    send_json(out)


def _handle_history_delete(raw_body_text: str,
                           send_json: Callable[..., None]) -> None:
    """Delete one history entry by id. Idempotent — returns
    ``ok=True, removed=False`` if the entry was already gone."""
    name = ""
    if raw_body_text and raw_body_text.strip():
        try:
            doc = json.loads(raw_body_text)
            if isinstance(doc, dict):
                name = (doc.get("name") or doc.get("id") or "").strip()
        except Exception:
            pass
    if not name:
        # Fall back to form-encoded body (rare, but cheap).
        from urllib.parse import parse_qs
        try:
            qs = parse_qs(raw_body_text or "", keep_blank_values=True)
            name = (qs.get("name", [""])[0] or
                    qs.get("id",   [""])[0] or "").strip()
        except Exception:
            pass
    if not name:
        send_json({"ok": False, "error": "name (or id) is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    res = history_delete(name)
    if not res.get("ok"):
        send_json(res, HTTPStatus.BAD_REQUEST)
        return
    send_json({**res, "entries": history_list()})


def _handle_history_describe(raw_body_text: str,
                             send_json: Callable[..., None]) -> None:
    """Update the ``description`` field on one history entry's
    meta.json. Body fields: ``name`` (or ``id``), ``description``."""
    name = ""
    description = ""
    if raw_body_text and raw_body_text.strip():
        try:
            doc = json.loads(raw_body_text)
            if isinstance(doc, dict):
                name = (doc.get("name") or doc.get("id") or "").strip()
                description = (doc.get("description") or "").strip()
        except Exception:
            pass
    if not name:
        send_json({"ok": False, "error": "name (or id) is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    res = history_set_description(name, description)
    if not res.get("ok"):
        send_json(res, HTTPStatus.BAD_REQUEST)
        return
    send_json({**res, "entries": history_list()})


# ── POST handlers ──────────────────────────────────────────────────────────

def _read_import_mode_headers(raw_handler) -> tuple[str, str | None]:
    """Pull the optional ``X-Mode`` (``replace`` | ``add``) and
    ``X-Script-Name`` headers from the raw HTTP request.

    Default is ``add`` (since 2026-06-05): new imports append to the
    library and leave saved entries intact. Older clients that send
    ``X-Mode: replace`` still get the destructive wipe — that's an
    explicit, opt-in instruction. Anything else (missing header,
    unknown value) falls through to ``add``.

    Why this changed
    ----------------
    The previous default (``replace``) was the root cause of the
    user-reported "every restart all existing scripts and scenarios
    are getting deleted which is wrong" bug: the agent's
    ``stage0_prepare.run()`` calls don't pass a ``mode`` argument, so
    they took the function default (also ``replace``), which silently
    wiped every prior library entry on every agent enhance / import.
    Flipping the default here AND in the function signature makes
    "preserve the library" the safe path, with destructive intent
    being something the caller has to OPT INTO."""
    mode = "add"
    script_name: str | None = None
    if raw_handler is not None:
        m = (raw_handler.headers.get("X-Mode") or "").strip().lower()
        if m == "replace":
            mode = "replace"
        n = (raw_handler.headers.get("X-Script-Name") or "").strip()
        if n:
            script_name = n
    return mode, script_name


def _handle_use_last_correlated(send_json: Callable[..., None],
                                raw_handler=None) -> None:
    """Import the last-correlated script. ``X-Mode: add`` (header) or
    falling back to ``replace`` chooses whether to wipe the workspace
    or append to the script library. ``X-Script-Name`` optionally
    overrides the friendly label shown in the library."""
    mode, script_name = _read_import_mode_headers(raw_handler)
    state = load_state()
    result = stage0_prepare.run(
        state, source="last_correlated",
        mode=mode, script_name=script_name,
    )
    save_state(state)
    status = HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST
    send_json({**result, "state": state}, status)


def _handle_upload_script(raw_body_bytes: bytes,
                          send_json: Callable[..., None],
                          raw_handler=None) -> None:
    """Accept a raw zip body (we tell the UI to POST the file as
    ``application/zip`` so we don't need a multipart parser). The
    original filename, if any, comes in via the ``X-Filename`` header
    so the success message can mention it. ``X-Mode`` and
    ``X-Script-Name`` are honoured the same way as for
    ``/lrr/use_last_correlated``."""
    filename = None
    if raw_handler is not None:
        # HTTP headers are case-insensitive; BaseHTTPRequestHandler
        # exposes them via case-insensitive .get().
        filename = raw_handler.headers.get("X-Filename")
    mode, script_name = _read_import_mode_headers(raw_handler)
    state = load_state()
    result = stage0_prepare.run(
        state, source="upload",
        raw_body_bytes=raw_body_bytes,
        original_filename=filename,
        mode=mode, script_name=script_name,
    )
    save_state(state)
    status = HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST
    send_json({**result, "state": state}, status)


# ── Multi-script library + group handlers ──────────────────────────────────
# A small CRUD surface so the UI can list / remove scripts and rewrite the
# scenario.groups array without going through the heavier "build scenario"
# stage. Group edits don't require Stage 1 to re-run — they just update
# state. The user clicks "Build scenario" when they want a fresh .lrs.

def _handle_scripts_list(send_json: Callable[..., None]) -> None:
    """Return the current script library + which groups reference each
    entry. Cheap; backs the Scripts panel and the group dropdowns."""
    state = load_state()
    scripts = library_list_scripts(state)
    groups = (state.get("scenario") or {}).get("groups") or []
    refs: dict[str, int] = {}
    for g in groups:
        sid = g.get("script_id")
        if sid:
            refs[sid] = refs.get(sid, 0) + 1
    enriched = [{**s, "group_count": refs.get(s.get("id"), 0)}
                for s in scripts]
    send_json({"ok": True, "scripts": enriched, "state": state})


def _handle_scripts_remove(raw_body_text: str,
                           send_json: Callable[..., None]) -> None:
    """Drop a library entry by ``script_id``. Also rewrites groups to
    remove any row that referenced the deleted script. Idempotent —
    deleting a non-existent id returns ``ok=True, removed=False``."""
    ok, doc = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc}, HTTPStatus.BAD_REQUEST)
        return
    sid = (doc.get("script_id") or "").strip() if isinstance(doc, dict) else ""
    if not sid:
        send_json({"ok": False, "error": "script_id is required."},
                  HTTPStatus.BAD_REQUEST)
        return
    state = load_state()
    out = library_remove_script(state, sid)
    save_state(state)
    send_json({**out, "script_id": sid, "state": state}, HTTPStatus.OK)


def _validate_group_payload(state: dict, raw_groups: list) -> tuple[
        bool, str, list[dict]]:
    """Validate an incoming groups[] payload against the script library.
    Returns ``(ok, error_message, sanitised_groups)``.

    Each group must reference an existing script_id, have a sensible
    vusers count, and have valid pacing / think-time / log-level fields
    OR omit them (in which case the group inherits the scenario-wide
    defaults via resolve_scenario_groups)."""
    if not isinstance(raw_groups, list):
        return False, "groups must be a JSON array.", []
    if not raw_groups:
        # Empty groups[] is valid — it means "fall back to legacy".
        return True, "", []
    scripts_by_id = {s.get("id") for s in library_list_scripts(state)}
    seen_group_ids: set[str] = set()
    out: list[dict] = []
    for i, g in enumerate(raw_groups):
        if not isinstance(g, dict):
            return False, f"groups[{i}] must be a JSON object.", []
        sid = (g.get("script_id") or "").strip()
        if not sid:
            return False, f"groups[{i}].script_id is required.", []
        if sid not in scripts_by_id and sid != "scr_legacy":
            return False, (f"groups[{i}].script_id='{sid}' does not "
                           f"match any script in the library."), []
        # Be strict about vusers — a missing key is a 400 ("you forgot
        # to set it"), an explicit 0/None is also a 400 ("you typed it
        # wrong"). The historical ``g.get("vusers", 1) or 1`` pattern
        # accidentally rescued falsy inputs into 1, which let the form
        # silently accept ``vusers=0`` and ``vusers=null`` payloads.
        if "vusers" not in g or g["vusers"] in (None, ""):
            return False, (f"groups[{i}].vusers is required "
                           f"(positive integer)."), []
        try:
            vusers = int(g["vusers"])
        except (TypeError, ValueError):
            return False, f"groups[{i}].vusers must be an integer.", []
        if not (1 <= vusers <= 50_000):
            return False, (f"groups[{i}].vusers must be in "
                           f"[1, 50000] (got {vusers})."), []
        gid = (g.get("id") or f"grp_{i + 1}").strip() or f"grp_{i + 1}"
        if gid in seen_group_ids:
            return False, (f"groups[{i}].id='{gid}' is duplicated; "
                           f"each group needs a unique id."), []
        seen_group_ids.add(gid)
        clean: dict = {"id": gid, "script_id": sid, "vusers": vusers}
        for k, lo, hi in (("pacing_sec", 0, 3_600),
                          ("iterations", 1, 10_000)):
            if k in g and g[k] is not None and g[k] != "":
                try:
                    val = int(g[k])
                except (TypeError, ValueError):
                    return False, f"groups[{i}].{k} must be an integer.", []
                if not (lo <= val <= hi):
                    return False, (f"groups[{i}].{k} must be in "
                                   f"[{lo}, {hi}] (got {val})."), []
                clean[k] = val
        if "think_time_mode" in g and g["think_time_mode"]:
            ttm = str(g["think_time_mode"]).strip().lower()
            if ttm not in ("as_recorded", "ignore", "random"):
                return False, (f"groups[{i}].think_time_mode must be "
                               f"as_recorded|ignore|random."), []
            clean["think_time_mode"] = ttm
        if "log_level" in g and g["log_level"]:
            ll = str(g["log_level"]).strip().lower()
            if ll not in ("disabled", "brief", "extended"):
                return False, (f"groups[{i}].log_level must be "
                               f"disabled|brief|extended."), []
            clean["log_level"] = ll
        if "run_mode" in g and g["run_mode"]:
            rm = str(g["run_mode"]).strip()
            if rm not in ("Continuous", "OneIteration"):
                return False, (f"groups[{i}].run_mode must be "
                               f"Continuous|OneIteration."), []
            clean["run_mode"] = rm
        out.append(clean)
    return True, "", out


def _handle_groups_update(raw_body_text: str,
                          send_json: Callable[..., None]) -> None:
    """Replace ``state.scenario.groups`` with a validated list. Body::

        {"groups": [{"id": "grp_1", "script_id": "scr_ab12cd34",
                     "vusers": 10, "pacing_sec": 1, ...}, ...]}

    An empty groups list is allowed — it triggers the legacy
    single-group fallback in ``resolve_scenario_groups``."""
    ok, doc = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc}, HTTPStatus.BAD_REQUEST)
        return
    if not isinstance(doc, dict):
        send_json({"ok": False, "error": "Body must be an object."},
                  HTTPStatus.BAD_REQUEST)
        return
    state = load_state()
    ok, err, clean_groups = _validate_group_payload(
        state, doc.get("groups", []))
    if not ok:
        send_json({"ok": False, "error": err}, HTTPStatus.BAD_REQUEST)
        return
    state.setdefault("scenario", {})["groups"] = clean_groups
    # Stage 1 will need to re-run for the .lrs to reflect the new
    # groups; mark the scenario stage as pending so the UI nudges
    # the user to click Build. We do NOT clear the lrs_path on
    # state.scenario so the existing bundle is still downloadable.
    stages = state.setdefault("stages", {})
    sc_stage = stages.setdefault("scenario", {})
    if sc_stage.get("status") == "ok":
        sc_stage["status"]  = "pending"
        sc_stage["message"] = "Groups changed — click Build scenario to re-render."
    save_state(state)
    resolved = resolve_scenario_groups(state)
    send_json({"ok": True, "groups": clean_groups,
               "resolved_groups": resolved,
               "state": state}, HTTPStatus.OK)


def _handle_build_scenario(raw_body_text: str,
                           send_json: Callable[..., None]) -> None:
    ok, doc_or_err = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc_or_err}, HTTPStatus.BAD_REQUEST)
        return
    form = doc_or_err if isinstance(doc_or_err, dict) else {}
    state = load_state()
    result = stage1_scenario.run(state, form=form)
    save_state(state)
    status = HTTPStatus.OK if result["ok"] else HTTPStatus.BAD_REQUEST
    send_json({**result, "state": state}, status)


def _handle_validate(send_json: Callable[..., None]) -> None:
    state = load_state()
    result = stage2_validate.run(state)
    save_state(state)
    # Stub returns ok=False but is NOT an error — we send 200 so the UI
    # can read the ``stub``/``skipped`` flags without thinking the
    # request itself failed.
    send_json({**result, "state": state}, HTTPStatus.OK)


def _handle_execute(raw_body_text: str,
                    send_json: Callable[..., None]) -> None:
    """Stage 3 launcher. Accepts an optional JSON body of the form
    ``{"execution_mode": "headless" | "wlrun"}`` so the Runner page's
    mode dropdown can override the default backend without users
    having to round-trip through the Pipeline form. Empty / missing
    body keeps the original behaviour (headless default)."""
    with LR_STATE_LOCK:
        state = load_state()
        ok, parsed = _parse_json_body(raw_body_text)
        if ok and isinstance(parsed, dict):
            mode = (parsed.get("execution_mode") or "").strip().lower()
            if mode in ("headless", "wlrun"):
                state.setdefault("inputs", {})["execution_mode"] = mode
        result = stage3_execute.run(state)
        save_state(state)
    send_json({**result, "state": state}, HTTPStatus.OK)


def _handle_execute_status(send_json: Callable[..., None]) -> None:
    """Poll-friendly status snapshot. Cheap — we persist any state
    transition discovered during the poll so the UI gets a consistent
    view even if the user refreshes the page mid-run.

    Tier 2.3: persist coalescing. Before this, every poll (every
    3-4 s from the runner UI) wrote ~50 KB of state.json to disk
    even when the run was idle. Now we only persist when the poll
    actually advanced state — detected by snapshotting a small set
    of "what would change for the UI" fields before the poll and
    comparing afterwards. The hot idle case (between runs) becomes
    free; the running-run case still writes once per poll because
    live_tx.total changes constantly.

    Concurrency: the read-modify-write window is wrapped in
    ``LR_STATE_LOCK`` so the Stage 3 supervisor daemon (which polls
    independently of the UI) can't clobber our write — and vice
    versa."""
    with LR_STATE_LOCK:
        state = load_state()
        # Snapshot the small fingerprint that captures everything the
        # UI cares about. Anything outside this set is, by construction,
        # not visible to the UI and wouldn't be missed if the disk
        # version drifts a tick behind memory.
        before = _execute_state_fingerprint(state)
        out = stage3_execute.poll(state)
        after = _execute_state_fingerprint(state)
        if before != after:
            save_state(state)
    send_json({"ok": True, **out, "state": state})


def _execute_state_fingerprint(state: dict) -> tuple:
    """Return a small tuple that changes whenever the execute path
    has produced a UI-visible difference. Used by
    ``_handle_execute_status`` to skip disk writes on idle polls.

    Picks: stage status / message, run id, status & total tx count
    on execution, count of warnings, and live_tx.tps so a running
    run still triggers a write each poll (the rolling window has
    new numbers). Everything else (per-vuser arrays, the recent
    buffer) is implicitly captured via ``total`` and ``status``."""
    stages = state.get("stages") or {}
    s_exec = stages.get("execute") or {}
    ex = state.get("execution") or {}
    live = ex.get("live_tx") or {}
    return (
        s_exec.get("status"),
        s_exec.get("message"),
        ex.get("run_id"),
        ex.get("status"),
        int(live.get("total") or 0),
        # tps is rounded to 2 dp in stage3 already, so equality is
        # stable — a running run still tweaks it every few polls,
        # which is the desired "save if running" cadence.
        live.get("tps"),
        len(ex.get("warnings") or []),
        len(ex.get("vusers") or []),
    )


def _handle_execute_cancel(send_json: Callable[..., None]) -> None:
    with LR_STATE_LOCK:
        state = load_state()
        out = stage3_execute.cancel(state)
        save_state(state)
    send_json({**out, "state": state})


def _handle_report(send_json: Callable[..., None]) -> None:
    state = load_state()
    result = stage4_report.run(state)
    save_state(state)
    send_json({**result, "state": state}, HTTPStatus.OK)


def _handle_report_cancel(send_json: Callable[..., None]) -> None:
    """Stop the in-flight Stage 4 (analysisui.exe).

    Idempotent: if no analysis is running we still return ok=True so
    a stale "Stop" click doesn't surface as an error. The actual kill
    happens inside :func:`run_blocking`'s poll loop within ~250 ms;
    the UI should re-poll ``/lrr/state`` (or the ``/lrr/report`` POST
    response, which will return as soon as the kill takes effect) to
    pick up the final ``stages.report.status = 'cancelled'``."""
    state = load_state()
    out = stage4_report.cancel(state)
    save_state(state)
    send_json({**out, "state": state}, HTTPStatus.OK)


def _handle_reset(send_json: Callable[..., None]) -> None:
    """Wipe workspace + outputs and recreate empty dirs. Fully
    self-contained — never touches another tool's data.

    Library + history protection
    ----------------------------
    The user explicitly asked for saved scenarios to survive
    ``/lrr/reset`` (and restarts in general). Same goes for the test-
    history archive added in 2026-06-05 ("history of previous tests
    so I can check / compare old results"). We skip BOTH ``library/``
    (in workspace/) and the package-level ``history/`` (sibling of
    workspace/) so a reset only wipes the live run state.

    Outputs is fair game — it only holds the *current* scenario
    artefacts that will be regenerated on the next build. The
    history folder lives outside outputs/ specifically so we
    don't have to special-case it here.

    Live-execution protection
    -------------------------
    Reset is destructive: it ``shutil.rmtree``-s every per-vuser
    log directory and re-writes ``state.json`` with the default
    ``execution.status="idle"``. If we did this while ``mdrv.exe``
    processes are still running, the user is left with:

      * 5+ orphan vuser pids hammering the SUT silently (the agent
        spawned them, the parent tracking dict has been wiped, the
        OS process still lives until LR's hard duration cap fires
        — which can be hours);
      * Disk-state showing ``status=idle`` so the agent's poll
        loop reads "no run in progress" and reports the run as
        ``Execution ended without success``;
      * No ``run_logs/<run_id>/vu_*/drv.log`` files to inspect
        because we ``rmtree``'d them mid-write.

    Defense in depth — even if a frontend forgets to cancel first
    (or a third-party tool POSTs ``/lrr/reset`` directly), we
    detect a live run, kill its vusers via the engine's own
    ``cancel`` path, briefly wait for the pids to die, and only
    THEN proceed with the wipe. The whole thing fits inside the
    request timeout because ``stage3_execute.cancel`` issues
    ``TerminateProcess`` synchronously and ``poll_pid`` returns
    quickly once the OS has reaped the child.
    """
    try:
        # ── Pre-flight: cancel any in-flight execution ──────────────
        # Without this, the wipe below races mdrv processes that
        # are still writing per-vuser logs (silent zombie regression).
        cancel_summary = _cancel_running_execution_before_wipe()

        # Outputs: nuke wholesale (no library here).
        shutil.rmtree(LR_RUNNER_OUTPUTS, ignore_errors=True)
        # Workspace: walk + skip library/. Tolerates a missing
        # workspace dir on first reset after server install.
        try:
            for entry in os.listdir(LR_RUNNER_WORKSPACE):
                if entry == "library":
                    continue  # ← do NOT touch saved scenarios
                fp = os.path.join(LR_RUNNER_WORKSPACE, entry)
                if os.path.isdir(fp):
                    shutil.rmtree(fp, ignore_errors=True)
                elif os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
        except FileNotFoundError:
            pass
        ensure_lr_runner_dirs()
        save_state(default_state())
        # Build a message that surfaces what we cancelled (if
        # anything) so the UI's reset toast can show "1 run
        # cancelled — N vusers killed" instead of a silent wipe.
        if cancel_summary["cancelled"]:
            msg = (f"LR Runner reset. Cancelled in-flight run "
                   f"({cancel_summary['killed_pids']} vuser pid(s) "
                   f"killed) before wiping state.")
        else:
            msg = "LR Runner reset."
        send_json({"ok": True, "message": msg,
                   "cancelled_run": cancel_summary,
                   "state": load_state()})
    except Exception as exc:
        # Best-effort recover so the UI doesn't get stuck without a
        # state file. We swallow the inner exception because the only
        # caller is the user clicking Reset — they don't need a stack
        # trace, just a clear "try again" message.
        try:
            ensure_lr_runner_dirs()
            save_state(default_state())
        except Exception:
            pass
        send_json({"ok": False, "error": f"Reset failed: {exc}"},
                  HTTPStatus.INTERNAL_SERVER_ERROR)


def _cancel_running_execution_before_wipe() -> dict:
    """If the runner state shows ``execution.status=="running"``,
    invoke ``stage3_execute.cancel`` (kills mdrv/Wlrun pids, marks
    the run cancelled) and wait briefly for the pids to die so the
    subsequent ``rmtree`` doesn't race them on Windows. Returns a
    small summary dict ``{cancelled, killed_pids, waited_sec}`` so
    the caller can include it in the response — invaluable when
    the user reports "I clicked reset and 5 mdrv processes are
    still alive" and we need to know if the cancel branch fired.

    No-op when no run is in flight (returns ``{cancelled: False,
    killed_pids: 0, waited_sec: 0}``)."""
    import time as _time
    summary = {"cancelled": False, "killed_pids": 0,
               "waited_sec": 0.0}
    try:
        state = load_state()
    except Exception:
        return summary
    ex = state.get("execution") or {}
    if (ex.get("status") or "idle") != "running":
        return summary

    # Snapshot the live pids before we tell the engine to cancel —
    # ``stage3_execute.cancel`` mutates ``vusers[*].pid`` only on
    # the in-memory copy it receives, so what we count here is the
    # source of truth for "how many did we kill".
    pids_before = [v.get("pid") for v in (ex.get("vusers") or [])
                   if v.get("pid") and not v.get("ended_at")]
    pid_singleton = ex.get("pid")  # Wlrun mode has a single pid
    if pid_singleton and not ex.get("ended_at"):
        pids_before.append(pid_singleton)

    try:
        stage3_execute.cancel(state)
        save_state(state)
    except Exception:
        # Cancel failed — don't block the reset, but record that
        # we tried. The wipe still goes ahead because the alternative
        # (refuse to reset) leaves the user with no way to recover.
        return summary

    summary["cancelled"]  = True
    summary["killed_pids"] = len(pids_before)

    # ── Wait for the OS to reap the children ─────────────────────────
    # Without this short wait, ``shutil.rmtree`` on Windows can
    # raise ``WinError 32: file in use`` against per-vuser drv.log
    # files the killed mdrv was still flushing. We poll quickly
    # rather than ``time.sleep(N)`` so a fast cancel returns ASAP.
    deadline = _time.time() + 3.0
    while _time.time() < deadline and pids_before:
        from .lr_proc import poll_pid
        still_alive = []
        for p in pids_before:
            try:
                if poll_pid(p)["alive"]:
                    still_alive.append(p)
            except Exception:
                pass
        if not still_alive:
            break
        pids_before = still_alive
        _time.sleep(0.1)
    summary["waited_sec"] = round(_time.time() - (deadline - 3.0), 2)
    return summary


# ── Scenario library handlers ─────────────────────────────────────────────
# Mounted under /lrr/library/*. Survives /lrr/reset and server restarts —
# see ``scenario_library_*`` helpers in shared.py for the on-disk layout.


def _handle_lib_list(send_json: Callable[..., None]) -> None:
    entries = scenario_library_list()
    send_json({"ok": True, "count": len(entries), "entries": entries})


def _handle_lib_save(raw_body_text: str,
                     send_json: Callable[..., None]) -> None:
    ok, parsed = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": parsed}, HTTPStatus.BAD_REQUEST)
        return
    body: dict = parsed if isinstance(parsed, dict) else {}
    name = body.get("name") or ""
    desc = body.get("description") or ""
    result = scenario_library_save(name, desc)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.CONFLICT
    send_json(result, status)


def _handle_lib_load(raw_body_text: str,
                     send_json: Callable[..., None]) -> None:
    ok, parsed = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": parsed}, HTTPStatus.BAD_REQUEST)
        return
    body: dict = parsed if isinstance(parsed, dict) else {}
    name = body.get("name") or ""
    result = scenario_library_load(name)
    if result.get("ok"):
        result["state"] = load_state()
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.NOT_FOUND
    send_json(result, status)


def _handle_lib_delete(raw_body_text: str,
                       send_json: Callable[..., None]) -> None:
    ok, parsed = _parse_json_body(raw_body_text)
    name = ""
    if ok and isinstance(parsed, dict):
        name = parsed.get("name") or ""
    result = scenario_library_delete(name)
    status = HTTPStatus.OK if result.get("ok") else HTTPStatus.BAD_REQUEST
    send_json(result, status)


def _handle_lib_download(raw_handler,
                         send_json: Callable[..., None],
                         query: str) -> None:
    name = ""
    for pair in query.split("&"):
        if pair.startswith("name="):
            name = pair[5:]
    safe = sanitise_scenario_library_name(name)
    if not safe:
        send_json({"ok": False, "error": "Invalid library name."},
                  HTTPStatus.BAD_REQUEST)
        return
    src = os.path.join(LR_RUNNER_LIBRARY_DIR, safe, "lr_runner_bundle.zip")
    if not os.path.isfile(src):
        # Fall back to the .lrs alone — saved entries with no bundle
        # still let the user download the scenario file itself.
        src = os.path.join(LR_RUNNER_LIBRARY_DIR, safe, "scenario.lrs")
        if not os.path.isfile(src):
            send_json({"ok": False, "error":
                       "No downloadable artefact in that library entry."},
                      HTTPStatus.NOT_FOUND)
            return
        _send_file(raw_handler, src,
                   content_type="text/plain; charset=utf-8",
                   attachment_name=f"{safe}_scenario.lrs")
        return
    _send_file(raw_handler, src,
               content_type="application/zip",
               attachment_name=f"{safe}.zip")


# ── Process snapshot / kill (GUI panel) ────────────────────────────────────
#
# These three endpoints power the "Running LR processes" panel in
# both ``lr_runner.html`` and ``lr_pipeline.html``. The panel is the
# answer to a recurring perf-engineer question: "I cancelled the
# run, but did mdrv.exe / Wlrun.exe actually exit?" — without it
# the only way to find out is to crack open Task Manager.

def _tracked_pids_from_state(state: dict) -> set[int]:
    """Pull the pids the on-disk state file claims to own.

    We mark these ``tracked: true`` in the snapshot so the UI can
    distinguish "this is your current run" from "this is an orphan
    from a previous run that you should kill". Best-effort — the
    state schema can hold pids in two shapes (single Wlrun pid, or a
    per-vuser list in headless mode)."""
    pids: set[int] = set()
    ex = state.get("execution") or {}
    pid = ex.get("pid")
    if isinstance(pid, int) and pid > 0:
        pids.add(pid)
    for vu in ex.get("vusers") or []:
        vp = vu.get("pid") if isinstance(vu, dict) else None
        if isinstance(vp, int) and vp > 0:
            pids.add(vp)
    return pids


def _handle_processes(send_json: Callable[..., None]) -> None:
    """Snapshot every LR-related process (mdrv, Wlrun, magentproc,
    analysisui) currently alive on the host. See
    :func:`lr_proc.list_lr_processes` for the response shape."""
    state = load_state()
    snap = list_lr_processes(tracked_pids=_tracked_pids_from_state(state))
    send_json({"ok": True, **snap})


def _handle_kill_pid(raw_body_text: str,
                     send_json: Callable[..., None]) -> None:
    """Terminate a single pid the user clicked Kill on. We still
    sanity-check that the pid corresponds to one of our
    ``_LR_IMAGE_NAMES`` so the GUI can't be tricked into killing,
    say, the user's editor — even if a tampered request body sends
    a bogus pid we only act when the live snapshot still shows it
    as an LR process. This is the same defence-in-depth pattern as
    the API builder's pid endpoints."""
    ok, doc = _parse_json_body(raw_body_text)
    if not ok:
        send_json({"ok": False, "error": doc}, HTTPStatus.BAD_REQUEST)
        return
    try:
        pid = int(doc.get("pid")) if doc.get("pid") is not None else 0
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0:
        send_json({"ok": False, "error": "pid must be a positive integer."},
                  HTTPStatus.BAD_REQUEST)
        return

    # Re-check live state — only proceed if THIS pid is currently an
    # LR process. Closes the "stale UI clicks an unrelated pid" gap.
    snap = list_lr_processes()
    matched = next((p for p in snap.get("processes", [])
                    if p.get("pid") == pid), None)
    if matched is None:
        send_json({
            "ok":      False,
            "error":   (f"pid {pid} is not currently a LoadRunner "
                        f"process. Refresh the panel and try again."),
            "polled_at": snap.get("polled_at"),
        }, HTTPStatus.BAD_REQUEST)
        return

    result = kill_pid(pid)
    # Re-snapshot post-kill so the UI gets the up-to-date table in
    # the SAME response — no extra round-trip needed.
    after = list_lr_processes(
        tracked_pids=_tracked_pids_from_state(load_state()))
    send_json({
        "ok":         bool(result.get("ok")),
        "message":    result.get("message"),
        "killed_pid": pid,
        "image":      matched.get("image"),
        "snapshot":   after,
    })


def _handle_kill_all(send_json: Callable[..., None]) -> None:
    """Sweep-kill every LR image at once. Wraps the same helper used
    by the agent's panic button — the perf engineer often wants this
    button on the LR Runner page too (e.g. after a failed Stage 3 has
    left mdrv processes spinning)."""
    result = kill_all_by_image_name()
    after = list_lr_processes(
        tracked_pids=_tracked_pids_from_state(load_state()))
    send_json({"ok": bool(result.get("ok")),
               **{k: v for k, v in result.items() if k != "ok"},
               "snapshot": after})


# ── Dispatchers (called from server.AppHandler) ────────────────────────────

def handle_get(path: str,
               send_json: Callable[..., None],
               raw_handler=None) -> bool:
    """Return True if ``path`` is a LR Runner GET route we handled."""
    if path == "/lrr/state":
        _handle_state(send_json)
        return True
    if path == "/lrr/health":
        _handle_health(send_json)
        return True
    if path == "/lrr/scripts" or path.startswith("/lrr/scripts?"):
        _handle_scripts_list(send_json)
        return True
    if path == "/lrr/library/list" or path.startswith("/lrr/library/list?"):
        _handle_lib_list(send_json); return True
    if path.startswith("/lrr/library/download"):
        qs = path.split("?", 1)[1] if "?" in path else ""
        if raw_handler is None:
            send_json({"ok": False, "error": "download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _handle_lib_download(raw_handler, send_json, qs)
        return True
    if path == "/lrr/execute_status":
        _handle_execute_status(send_json)
        return True
    if path == "/lrr/processes":
        _handle_processes(send_json)
        return True
    if path == "/lrr/replay_log":
        _handle_replay_log(send_json)
        return True
    if path == "/lrr/execute_log":
        _handle_execute_log(send_json)
        return True
    if path == "/lrr/preview_report":
        if raw_handler is None:
            send_json({"ok": False, "error": "preview requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _handle_preview_report(send_json, raw_handler)
        return True
    # ── Test history GETs ────────────────────────────────────────────
    # /lrr/history/list           → enumerate archived runs
    # /lrr/history/report?id=…    → stream report.html (for iframe)
    # /lrr/history/download?id=…  → stream report.html (attachment)
    # /lrr/history/compare?a=…&b= → both entries' metrics for diff UI
    # /lrr/history/metrics?id=…   → one entry's parsed metrics JSON
    if path == "/lrr/history/list" or path.startswith("/lrr/history/list?"):
        _handle_history_list(send_json)
        return True
    if path.startswith("/lrr/history/report"):
        if raw_handler is None:
            send_json({"ok": False, "error":
                       "history report requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _handle_history_report(send_json, raw_handler, path)
        return True
    if path.startswith("/lrr/history/download"):
        if raw_handler is None:
            send_json({"ok": False, "error":
                       "history download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _handle_history_download(send_json, raw_handler, path)
        return True
    if path.startswith("/lrr/history/compare"):
        _handle_history_compare(send_json, path)
        return True
    if path.startswith("/lrr/history/metrics"):
        name = _qs_param(path, "id")
        if not name:
            send_json({"ok": False, "error": "Missing id query param."},
                      HTTPStatus.BAD_REQUEST)
        else:
            send_json({"ok": True, "name": name,
                       "metrics": history_get_metrics(name)})
        return True
    # /lrr/history/charts?id=…       → chart manifest JSON for the gallery
    if path.startswith("/lrr/history/charts?") or path == "/lrr/history/charts":
        name = _qs_param(path, "id")
        if not name:
            send_json({"ok": False, "error": "Missing id query param."},
                      HTTPStatus.BAD_REQUEST)
        else:
            manifest = history_get_charts_manifest(name)
            send_json({
                "ok": bool(manifest.get("ok") if manifest else False),
                "name": name,
                "charts": (manifest.get("charts") if manifest else []) or [],
                "warnings": (manifest.get("warnings") if manifest else []) or [],
            })
        return True
    # /lrr/history/chart_asset?id=…&path=charts/img_001_foo.png
    #                                → stream one chart asset binary
    # Path traversal is rejected inside ``history_get_chart_asset_path``;
    # this endpoint just maps the request → safe path → file stream.
    if path.startswith("/lrr/history/chart_asset"):
        if raw_handler is None:
            send_json({"ok": False, "error":
                       "chart_asset requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
            return True
        name = _qs_param(path, "id")
        rel  = _qs_param(path, "path")
        if not name or not rel:
            send_json({"ok": False, "error":
                       "Both id and path query params are required."},
                      HTTPStatus.BAD_REQUEST)
            return True
        abspath = history_get_chart_asset_path(name, rel)
        if not abspath:
            send_json({"ok": False, "error":
                       f"Chart asset '{rel}' not found in history "
                       f"entry '{name}' (or path traversal blocked)."},
                      HTTPStatus.NOT_FOUND)
            return True
        # Pick a reasonable content-type from the extension. The
        # archive only ever holds SVG / PNG / GIF / JPG (the formats
        # analysisui produces + our own SVG output) — anything else
        # is treated as octet-stream so the browser at least offers
        # a download.
        ext = os.path.splitext(abspath)[1].lower()
        ctype = {
            ".svg":  "image/svg+xml; charset=utf-8",
            ".png":  "image/png",
            ".gif":  "image/gif",
            ".jpg":  "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }.get(ext, "application/octet-stream")
        _send_file(raw_handler, abspath,
                   content_type=ctype, attachment_name=None)
        return True
    if path == "/lrr/download_scenario":
        if raw_handler is None:
            send_json({"ok": False, "error": "download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _send_file(raw_handler, LR_RUNNER_SCENARIO_LRS,
                       content_type="text/plain; charset=utf-8",
                       attachment_name="scenario.lrs")
        return True
    if path == "/lrr/download_bundle":
        if raw_handler is None:
            send_json({"ok": False, "error": "download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _send_file(raw_handler, LR_RUNNER_BUNDLE_ZIP,
                       content_type="application/zip",
                       attachment_name="lr_runner_bundle.zip")
        return True
    if path == "/lrr/download_report":
        if raw_handler is None:
            send_json({"ok": False, "error": "download requires raw handler"},
                      HTTPStatus.INTERNAL_SERVER_ERROR)
        else:
            _send_file(raw_handler, LR_RUNNER_REPORT_HTML,
                       content_type="text/html; charset=utf-8",
                       attachment_name="report.html")
        return True
    return False


def handle_post(path: str,
                raw_body_bytes: bytes,
                raw_body_text:  str,
                send_json: Callable[..., None],
                raw_handler=None) -> bool:
    """Return True if ``path`` is a LR Runner POST route we handled."""
    if path == "/lrr/use_last_correlated":
        _handle_use_last_correlated(send_json, raw_handler=raw_handler)
        return True
    if path == "/lrr/upload_script":
        _handle_upload_script(raw_body_bytes, send_json,
                              raw_handler=raw_handler)
        return True
    if path == "/lrr/scripts/remove":
        _handle_scripts_remove(raw_body_text, send_json)
        return True
    if path == "/lrr/groups/update":
        _handle_groups_update(raw_body_text, send_json)
        return True
    if path == "/lrr/build_scenario":
        _handle_build_scenario(raw_body_text, send_json)
        return True
    if path == "/lrr/validate":
        _handle_validate(send_json)
        return True
    if path == "/lrr/execute":
        _handle_execute(raw_body_text, send_json)
        return True
    if path == "/lrr/execute_cancel":
        _handle_execute_cancel(send_json)
        return True
    if path == "/lrr/kill_pid":
        _handle_kill_pid(raw_body_text, send_json)
        return True
    if path == "/lrr/kill_all":
        _handle_kill_all(send_json)
        return True
    if path == "/lrr/report":
        _handle_report(send_json)
        return True
    if path == "/lrr/report_cancel":
        _handle_report_cancel(send_json)
        return True
    if path == "/lrr/reset":
        _handle_reset(send_json)
        return True
    if path == "/lrr/library/save":
        _handle_lib_save(raw_body_text, send_json); return True
    if path == "/lrr/library/load":
        _handle_lib_load(raw_body_text, send_json); return True
    if path == "/lrr/library/delete":
        _handle_lib_delete(raw_body_text, send_json); return True
    # ── Test history POSTs ───────────────────────────────────────────
    if path == "/lrr/history/delete":
        _handle_history_delete(raw_body_text, send_json); return True
    if path == "/lrr/history/describe":
        _handle_history_describe(raw_body_text, send_json); return True
    return False
