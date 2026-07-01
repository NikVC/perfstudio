"""Node: enhance — auto-correlate the imported script using its snapshots.

What this node does
-------------------
After ``import_script`` lands a VuGen folder in the LR Runner workspace,
``enhance`` runs the LoadRunner correlator's analysis stages on it and
surfaces a candidate list (dynamic values that should be correlated
with ``web_reg_save_param``) into agent state.

How much of the loop the node closes depends on ``state.inputs.apply_mode``
(see ``tools.lr_agent.shared.APPLY_MODES``):

  * ``propose`` (default) — propose-only. Runs Stages 0-3, surfaces
    candidates, leaves Action.c untouched. The user manually applies
    at /tools/loadrunner, then re-runs with ``script_source='last_correlated'``.
    This is the conservative path — you see the proposed changes
    before they hit the script.

  * ``auto_apply_safe`` — runs Stages 0-3 AND (when candidates exist)
    auto-picks only the candidates with deterministic save_args
    (``kind in {json, header}``). Runs Stage 4 + Stage 5 to actually
    rewrite Action.c, then re-imports the corrected script via
    ``stage0_prepare(source='last_correlated')`` so downstream
    scenario / validate / execute see ``Action_correlated.c``.
    Skips risky text-regex candidates whose LB/RB boundaries we
    synthesise from a single recording — those still need human eyes.

  * ``auto_apply`` — same as above but picks EVERY candidate Stage 3
    emits, including text/regex ones. Closes the loop in one click,
    at the cost of occasional false-positive correlations.

When this node is skipped
-------------------------
* Script was not produced by the Auto Recorder (no snapshots available)
* The script's ``data/`` folder is empty (recording captured no kept
  responses — e.g. the user only visited static pages)
* The correlator package fails to import (deployment issue)

In all these cases the node marks itself ``skipped`` with an actionable
message and the pipeline continues with the original script.

Auto-apply failure mode
-----------------------
If auto-apply is requested but stage 4 or stage 5 errors mid-run, we
SURFACE the failure (``auto_applied=False`` + ``auto_apply_error=...``)
and let the pipeline continue with the original script — exactly the
same behaviour as propose mode would have produced. The user can still
look at the candidate list and apply manually at /tools/loadrunner.
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile

from tools.lr_runner import shared as lrr_shared

from ..shared import APPLY_MODES, append_trace, mark_node


# Hard cap on how many top candidates we copy into agent state. The full
# list is always on disk at ``LR_CORRELATOR_WORKSPACE/candidates.json``;
# keeping the in-state preview small means state.json stays cheap to
# render even on a 200-candidate run.
_TOP_PREVIEW = 8

# Candidate ``source.kind`` values we consider safe for auto-apply.
# These have deterministic save_args:
#   * ``json``   → web_reg_save_param_json with a JsonPath we derive
#                  from the matched key name (very reliable).
#   * ``header`` → web_reg_save_param with LB/RB synthesised from the
#                  exact header name + CRLF (also reliable).
# Everything else (``text``, ``regex``) is left for manual review in
# ``auto_apply_safe`` mode — those use boundary heuristics pulled from
# a single recording's context excerpt and can mis-fire under different
# response payloads.
_SAFE_KINDS = ("json", "header")


def run(state: dict) -> dict:
    # Defer the correlator import — keeps the agent loadable on a
    # broken/incomplete tools/loadrunner tree (extremely unlikely, but
    # matches the defensive style the other nodes use).
    try:
        from tools.loadrunner import shared as lr_shared
        from tools.loadrunner.steps import (
            stage0_validate,
            stage1_preprocess_snapshots,
            stage2_parse_action,
            stage3_dependency_analysis,
        )
    except Exception as exc:
        mark_node(state, "enhance", "skipped",
                  f"Correlator unavailable ({type(exc).__name__}: {exc}). "
                  f"Pipeline continues without correlation.")
        return {}

    mark_node(state, "enhance", "running",
              "Looking for snapshots to correlate against…")

    # ── Locate the imported script + its snapshots ──────────────────────
    src_action_c, src_data_dir = _locate_script_and_snapshots()
    if not src_action_c:
        mark_node(state, "enhance", "skipped",
                  "Imported script has no Action.c — nothing to correlate.")
        return {}

    if not src_data_dir or not _has_useful_snapshots(src_data_dir):
        mark_node(state, "enhance", "skipped",
                  "No snapshots in the imported script (script may have "
                  "come from upload rather than the Auto Recorder). "
                  "Record via /tools/lr-recorder, OR upload snapshots "
                  "manually at /tools/loadrunner to enable correlation.")
        return {}

    # ── Stage the script + snapshots into the correlator workspace ──────
    try:
        _stage_into_correlator(src_action_c, src_data_dir, lr_shared)
    except Exception as exc:
        mark_node(state, "enhance", "error",
                  f"Failed to stage script into correlator workspace: "
                  f"{type(exc).__name__}: {exc}")
        # Don't halt the pipeline — propose-only mode means a missed
        # enhance is no worse than the old (no-enhance) behaviour.
        return {}

    # ── Run stages 0 → 1 → 2 → 3 in sequence ────────────────────────────
    # The third tuple element is the legacy LoadRunner page's stage id
    # (the one used by ``state.json``'s ``stages.<id>`` key and rendered
    # in ``loadrunner.html``'s pill). We stamp those after each stage
    # finishes so the user opening ``/tools/loadrunner`` after an
    # auto-apply sees fresh ``Last run`` pills instead of stale ts
    # values from the previous manual click — see
    # ``loadrunner.shared.record_stage_run`` for the full rationale.
    stages = [
        ("validate",  stage0_validate.run,                "validate"),
        ("snapshots", stage1_preprocess_snapshots.run,    "stage1"),
        ("parse",     stage2_parse_action.run,            "stage2"),
        ("deps",      stage3_dependency_analysis.run,     "stage3"),
    ]
    stage_log: list[dict] = []
    for short_name, fn, lr_stage_id in stages:
        try:
            res = fn()
        except Exception as exc:
            stage_log.append({"stage": short_name, "ok": False,
                              "error": f"{type(exc).__name__}: {exc}"})
            # Surface the crash on the LR correlator page too — same ts
            # the user saw the agent run, so they don't have to chase
            # two timelines when triaging.
            lr_shared.record_stage_run(
                lr_stage_id, "error",
                f"agent auto-apply: {type(exc).__name__}: {exc}",
            )
            mark_node(state, "enhance", "error",
                      f"Correlator stage '{short_name}' raised "
                      f"{type(exc).__name__}: {exc}. Skipping enhance — "
                      f"pipeline continues with original script.",
                      stage_log=stage_log)
            return {}
        stage_log.append({"stage": short_name,
                          "ok": bool(res.get("ok")),
                          "message": (res.get("message") or "")[:160]})
        # Stamp the LR correlator page's stage entry with the SAME
        # outcome message we logged to agent state. Best-effort —
        # a write failure is silently swallowed (see record_stage_run).
        lr_shared.record_stage_run(
            lr_stage_id,
            "ok" if res.get("ok") else "error",
            (res.get("message") or res.get("error") or "")[:160],
        )
        if not res.get("ok"):
            # Stage failure (often: snapshots had no kept-text bodies,
            # or Action.c had a parse error). Surface it, but don't
            # halt — the user can still proceed with the original
            # script and see the validate failure downstream.
            mark_node(state, "enhance", "skipped",
                      f"Correlator stage '{short_name}' couldn't proceed: "
                      f"{(res.get('error') or res.get('message') or 'unknown')[:160]}. "
                      f"Pipeline continues with original script.",
                      stage_log=stage_log)
            return {}

    # ── Read candidates.json and surface a summary ──────────────────────
    details = (stages[-1][1].__module__,)  # for trace context only
    final = stage_log[-1]
    candidates_path = lr_shared.CANDIDATES_FILE
    try:
        with open(candidates_path, encoding="utf-8") as fh:
            cand_doc = json.load(fh)
    except OSError:
        cand_doc = {}

    candidates = cand_doc.get("candidates") or []
    by_kind     = _histogram(candidates, ("source", "kind"))
    by_location = _histogram(candidates, ("consumer", "location"))
    top_preview = candidates[:_TOP_PREVIEW]

    if not candidates:
        # No candidates is a legitimate "ok" outcome — the recording
        # may simply not have any dynamic values that need correlation.
        # Distinguish it from skipped so the UI doesn't show "go fix
        # something."
        mark_node(state, "enhance", "ok",
                  "Analysis complete — no dynamic values needed "
                  "correlation. Pipeline continues unchanged.",
                  candidate_count=0,
                  stage_log=stage_log)
        append_trace(state, "enhance.no_candidates",
                     "Correlator found nothing to substitute.",
                     node="enhance")
        return {}

    # ── Apply-mode branching ──────────────────────────────────────────
    # Read the user-selected apply_mode. Unknown values fall back to
    # ``propose`` rather than raising — we never want a typoed input
    # to break the pipeline.
    inputs = state.get("inputs") or {}
    apply_mode = (inputs.get("apply_mode") or "propose").lower()
    if apply_mode not in APPLY_MODES:
        apply_mode = "propose"

    # Propose-only path: surface candidates + bail. This is the default.
    if apply_mode == "propose":
        mark_node(state, "enhance", "ok",
                  f"Found {len(candidates)} correlation candidate(s). "
                  f"Review at /tools/loadrunner before re-running the agent "
                  f"with source = 'Last correlated' to apply them.",
                  candidate_count=len(candidates),
                  by_kind=by_kind,
                  by_location=by_location,
                  top_candidates=_compact_top(top_preview),
                  stage_log=stage_log,
                  review_url="/tools/loadrunner",
                  apply_mode=apply_mode,
                  auto_applied=False)
        append_trace(state, "enhance.candidates_proposed",
                     f"Proposed {len(candidates)} candidate(s); awaiting user "
                     f"review at /tools/loadrunner.",
                     node="enhance")
        return {}

    # Auto-apply path: try to close the loop in this run. Failures fall
    # back to propose semantics — never halt the pipeline just because
    # the auto-rewriter refused.
    return _auto_apply(
        state, lr_shared, candidates, by_kind, by_location,
        top_preview, stage_log, apply_mode,
    )


# ── Source-of-truth lookups ────────────────────────────────────────────

def _locate_script_and_snapshots() -> tuple[str | None, str | None]:
    """Find the imported Action.c and its companion data/ folder under
    the LR Runner workspace.

    Returns ``(action_c_path, data_dir_path)`` — either may be None
    when the layout doesn't include them (e.g. a hand-built script
    that omits the snapshot folder)."""
    script_root = lrr_shared.LR_RUNNER_SCRIPT_DIR
    if not os.path.isdir(script_root):
        return None, None
    # Walk one level — the unpacked script normally sits at
    # script/<script_name>/. Pick the first dir containing Action.c.
    candidates: list[str] = []
    for entry in os.listdir(script_root):
        full = os.path.join(script_root, entry)
        if os.path.isdir(full):
            candidates.append(full)
    # ALSO consider script_root itself in case the zip extracted flat.
    candidates.insert(0, script_root)

    for cdir in candidates:
        for action_name in ("Action.c", "Action_correlated.c"):
            ac = os.path.join(cdir, action_name)
            if os.path.isfile(ac):
                data = os.path.join(cdir, "data")
                if os.path.isdir(data):
                    return ac, data
                return ac, None
    return None, None


def _has_useful_snapshots(data_dir: str) -> bool:
    """The correlator needs at least one ``t<N>.inf`` manifest + one
    response body file. Empty data/ (or data/ with only header files)
    is treated as "no snapshots"."""
    try:
        entries = os.listdir(data_dir)
    except OSError:
        return False
    has_inf  = any(e.lower().endswith(".inf") for e in entries)
    has_body = any(
        e.lower().endswith((".json", ".txt", ".xml", ".ndjson"))
        and "_RequestHeader" not in e and "_ResponseHeader" not in e
        and "_RequestBody"   not in e
        for e in entries
    )
    return has_inf and has_body


# ── Staging: drop the script + snapshots where the correlator expects ──

def _stage_into_correlator(action_c_path: str, data_dir: str,
                            lr_shared) -> None:
    """Copy Action.c into ``LR_WORKSPACE`` and zip+extract the data/
    folder into ``SNAPSHOTS_DIR`` so the correlator stages find what
    they look for in their canonical paths.

    We ALSO scrub any per-script analysis artefacts left behind by an
    earlier standalone /tools/loadrunner run — domain filter,
    host catalog, Action.filtered.c, parsed action json, candidates,
    snapshots_merged. Without this, a stale ``domain_filter.json``
    from yesterday would silently drop today's snapshots ("filtered
    by domain") and the agent would think there are no candidates.
    The skipped-snapshots marker also gets cleared because the agent
    explicitly staged snapshots — pretending the user opted out is
    wrong.

    Why zip-then-extract rather than copytree? Stage 0 expects the
    user-uploaded ``snapshots.zip`` to exist for re-upload reproducibility
    (downstream stages key off its presence as proof of "user-supplied").
    Producing it the same way an upload would keeps the correlator
    happy on later re-runs."""
    os.makedirs(lr_shared.LR_WORKSPACE, exist_ok=True)

    # 0) Scrub stale per-script artefacts. We do NOT delete the entire
    #    workspace — the user's app + ai settings (state.json, etc.) live
    #    there too. Targeted unlink of the analysis outputs only.
    for attr in (
        "DOMAIN_FILTER_FILE",       # stage 0.5 host filter
        "HOST_CATALOG_FILE",        # stage 0.5 detected hosts
        "ACTION_FILTERED_FILE",     # Action.c minus dropped hosts
        "PARSED_ACTION_FILE",       # stage 2 output
        "CANDIDATES_FILE",          # stage 3 output
        "SNAPSHOTS_MERGED_FILE",    # stage 1 cache
        "ALLOWED_VARS_FILE",        # stage 4 picks — explicitly cleared
                                    # so a re-run doesn't accidentally
                                    # re-apply yesterday's selections.
    ):
        stale = getattr(lr_shared, attr, None)
        if stale and os.path.isfile(stale):
            try:
                os.remove(stale)
            except OSError:
                pass

    # 1) Action.c — straight copy.
    shutil.copy2(action_c_path, lr_shared.ACTION_FILE)

    # 2) Snapshots — zip flat (no top-level folder), persist, extract.
    if os.path.isfile(lr_shared.SNAPSHOTS_ZIP):
        os.remove(lr_shared.SNAPSHOTS_ZIP)
    if os.path.isdir(lr_shared.SNAPSHOTS_DIR):
        shutil.rmtree(lr_shared.SNAPSHOTS_DIR, ignore_errors=True)
    os.makedirs(lr_shared.SNAPSHOTS_DIR, exist_ok=True)

    with zipfile.ZipFile(lr_shared.SNAPSHOTS_ZIP, "w",
                         zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(data_dir):
            for name in files:
                abs_path = os.path.join(root, name)
                rel = os.path.relpath(abs_path, data_dir).replace(os.sep, "/")
                zf.write(abs_path, rel)
                shutil.copy2(abs_path,
                             os.path.join(lr_shared.SNAPSHOTS_DIR, rel))

    # Clear any stale "user skipped snapshots" marker — they didn't
    # skip, the agent staged this automatically.
    marker = lr_shared.SNAPSHOTS_SKIPPED_MARKER
    if os.path.isfile(marker):
        try:
            os.remove(marker)
        except OSError:
            pass

    # 3) Mark the standalone correlator UI's state.json so /tools/loadrunner
    # shows the script + snapshots as "uploaded by agent" instead of "Not
    # uploaded yet". Without this, the user opens the correlator from
    # Step 2 of the pipeline and sees empty upload boxes even though the
    # files were staged successfully — which is exactly the symptom we
    # kept getting reports about.
    try:
        _mark_correlator_uploaded(lr_shared, action_c_path, data_dir)
    except Exception:
        # Status-flagging is best-effort. The actual files are staged;
        # if the marker write fails the correlator stages will still
        # work — only the UI badge will be wrong. Don't fail the run.
        pass


def _mark_correlator_uploaded(lr_shared, action_c_path: str,
                              data_dir: str) -> None:
    """Patch the correlator's ``state.json`` so its UI reports the
    staged Action.c + snapshots zip as freshly uploaded.

    Mirrors the side-effects of ``_handle_upload_action`` and
    ``_handle_upload_snapshots`` in ``tools/loadrunner/handlers.py``
    so the visual badges (and the downstream "Validate inputs" button
    enablement) match what would happen if the user had uploaded the
    files by hand. We import lazily because ``tools.loadrunner.handlers``
    pulls a non-trivial dependency graph; keeping the import local
    means the agent still works on machines where the correlator
    package is broken / partially uninstalled.

    Bug fix (2026-06-04): previously this function bumped only the
    upload counters/flags but did NOT call ``_invalidate_downstream``
    or ``_purge_pipeline_artifacts``. That left stale "Filter applied
    — N kept / M dropped" / "Stage 4 / Stage 5 ok" banners from the
    previous recording visible on the Enhance page, even though the
    user had just imported a brand-new Action.c. The fresh upload
    semantics MUST mirror the manual-upload path or the user sees a
    confusing mix of new + old metadata side by side. We now invoke
    ``_purge_pipeline_artifacts()`` (deletes downstream output files
    on disk) and ``_invalidate_downstream(state, …)`` (resets every
    ``ok`` stage back to ``pending``) before stamping the new size /
    count fields, exactly like the native ``/lr/upload_action`` and
    ``/lr/use_last_recording`` handlers do.
    """
    from tools.loadrunner.handlers import (
        read_lr_state, write_lr_state, _count_snapshot_xmls,
        _invalidate_downstream, _purge_pipeline_artifacts,
    )

    # ── 1. Wipe stale pipeline artefacts BEFORE rewriting state ──────
    # Order matters: the disk artefacts (filter file, merged snapshots,
    # candidates, export zip, …) belong to the PREVIOUS Action.c. If we
    # left them in place, the next stage that does a "do I need to
    # re-run?" check might see a recent timestamp and short-circuit,
    # leaving the user looking at a correlated bundle generated from
    # the old recording. _purge_pipeline_artifacts is non-destructive
    # towards the just-staged Action.c + snapshots zip — those are the
    # only files we want to keep across an enhance handoff.
    try:
        _purge_pipeline_artifacts()
    except Exception:
        # Best-effort. Filesystem errors here (locked files, AV
        # interference) should not block the rest of the agent run.
        pass

    state = read_lr_state()

    # ── 2. Reset every "ok" downstream stage to "pending" ────────────
    # Mirrors the manual /lr/upload_action / /lr/use_last_recording
    # handlers. Without this, the Enhance UI's left pipeline panel
    # keeps showing green "Filter applied / Correlate / Export ready"
    # pills with banners that were generated from the OLD Action.c —
    # which is exactly the bug the user reported ("recording is
    # completed but script is not getting auto updated in enhance":
    # the Action.c WAS updated, but the surrounding banners weren't,
    # so it LOOKS like nothing changed).
    _invalidate_downstream(
        state,
        reason="New recording imported via agent — re-run enhance.",
    )

    # ── 3. Action.c side: stamp the new size / lines so the upload
    #      pill renders the fresh numbers, not the prior recording's. ─
    try:
        with open(action_c_path, encoding="utf-8", errors="replace") as fh:
            action_text = fh.read()
        state["action_uploaded"] = True
        state["action_size"]     = len(action_text)
        state["action_lines"]    = action_text.count("\n") + 1
        state["action_source"]   = "agent_enhance"
    except OSError:
        # Couldn't read the file we literally just copied — unlikely,
        # but if it happens we'd rather leave the flag false than lie.
        pass

    # ── 4. Snapshots side: same idea, drive off the on-disk zip. ─────
    # We zipped flat from ``data_dir`` so use that as the
    # source-of-truth for the count + size.
    try:
        snap_zip = lr_shared.SNAPSHOTS_ZIP
        snap_dir = lr_shared.SNAPSHOTS_DIR
        if os.path.isfile(snap_zip) and os.path.isdir(snap_dir):
            state["snapshots_uploaded"]  = True
            state["snapshots_skipped"]   = False
            state["snapshots_zip_size"]  = os.path.getsize(snap_zip)
            # Walking the extracted dir gives the same number the
            # native upload path reports, including non-xml ``.inf``
            # files (the modern format we emit). _count_snapshot_xmls
            # handles both legacy snapshot_*.xml and modern t<N>.inf.
            state["snapshots_count"]     = _count_snapshot_xmls(snap_dir)
            # extracted = total files extracted (everything in data/)
            extracted = sum(1 for _root, _ds, fs in os.walk(snap_dir)
                            for _ in fs)
            state["snapshots_extracted"] = extracted
            state["snapshots_source"]    = "agent_enhance"
    except OSError:
        pass

    # ── 5. Drop the convenience flags that mirror per-stage state ────
    # _invalidate_downstream already pops domain_filter_applied /
    # domain_filter_count, but the action_size / snapshots_count
    # fields above can race ahead if the agent re-runs without a
    # full pipeline cycle. Belt-and-braces: if we just nuked the
    # downstream stages, we should also drop any "stage5 export"
    # roll-ups so the UI re-renders from the fresh state.
    state.pop("export_ready", None)
    state.pop("export_zip_path", None)

    write_lr_state(state)


# ── Helpers ────────────────────────────────────────────────────────────

def _histogram(items: list[dict], key_path: tuple[str, ...]) -> dict:
    """Bucket count items by ``item[key_path[0]][key_path[1]]…``. Used
    to render compact 'by kind' / 'by location' rows in the UI."""
    out: dict[str, int] = {}
    for it in items:
        val = it
        for k in key_path:
            if not isinstance(val, dict):
                val = None
                break
            val = val.get(k)
        if val is None:
            continue
        sval = str(val)
        out[sval] = out.get(sval, 0) + 1
    return out


def _compact_top(candidates: list[dict]) -> list[dict]:
    """Pick the fields the UI actually needs so state.json doesn't grow
    huge. The full record is on disk in ``candidates.json``."""
    out: list[dict] = []
    for c in candidates:
        src      = c.get("source")   or {}
        consumer = c.get("consumer") or {}
        out.append({
            "name":     c.get("name") or src.get("name") or "?",
            "value":    (c.get("value") or src.get("value") or "")[:64],
            "kind":     src.get("kind") or "",
            "location": consumer.get("location") or "",
        })
    return out


# ── Auto-apply pathway ────────────────────────────────────────────────

def _auto_apply(state: dict, lr_shared, candidates: list[dict],
                by_kind: dict, by_location: dict,
                top_preview: list[dict], stage_log: list[dict],
                apply_mode: str) -> dict:
    """Build selections from the proposed candidates, run Stage 4 +
    Stage 5, then re-import the corrected script.

    Any failure short-circuits to "propose semantics" — we keep the
    candidate summary the user already had, mark ``auto_applied=False``
    plus ``auto_apply_error=<reason>``, and let the rest of the
    pipeline run against the ORIGINAL script. The UI surfaces the
    error so the user knows to fall back to the manual loop."""

    # Imports deferred to here so the top of the module stays loadable
    # in the (unlikely) event the correlator tree is broken — the
    # propose path doesn't need stage4/stage5 at all.
    try:
        from tools.loadrunner.steps import stage4_correlation_decision, stage5_apply
        from tools.lr_runner.steps import stage0_prepare
    except Exception as exc:
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Required correlator stages not "
                                  f"importable ({type(exc).__name__}: {exc}).")

    # ── 1. Build selections from candidates ──────────────────────────
    selections = _build_selections(candidates, apply_mode)
    if not selections:
        # No candidate qualified (e.g. all candidates were ``text`` kind
        # in safe mode). That's NOT a failure — it just means there's
        # nothing safe to auto-apply. Fall back to propose semantics
        # so the user can pick text candidates manually if they want.
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"No candidates qualified for "
                                  f"{apply_mode!r} (all are text/regex, "
                                  f"which only auto_apply (aggressive) "
                                  f"will accept).")

    # ── 2. Stage 4: persist allowed_vars.json ────────────────────────
    try:
        s4_res = stage4_correlation_decision.save_allowed_vars(selections)
    except Exception as exc:
        # Mirror the failure on the LR correlator page so the user sees
        # "agent auto-apply failed at stage 4 — 30 sec ago" instead of
        # a frozen ts from yesterday's manual attempt.
        lr_shared.record_stage_run(
            "stage4", "error",
            f"agent auto-apply: {type(exc).__name__}: {exc}",
        )
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Stage 4 (save_allowed_vars) raised: "
                                  f"{type(exc).__name__}: {exc}")
    if not s4_res.get("ok"):
        lr_shared.record_stage_run(
            "stage4", "error",
            (s4_res.get("error") or s4_res.get("message") or "stage 4 failed")[:160],
        )
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Stage 4 refused selections: "
                                  f"{s4_res.get('error') or s4_res.get('message') or 'unknown'}")
    stage_log.append({"stage": "save_allowed_vars",
                      "ok": True,
                      "message": (s4_res.get("message") or "")[:160]})
    # Successful Stage 4 → fresh ts on the LR correlator page so the
    # user can tell their auto-apply actually wrote allowed_vars.json
    # without diffing the file.
    lr_shared.record_stage_run(
        "stage4", "ok",
        (s4_res.get("message") or f"agent auto-apply: saved {len(selections)} pick(s)")[:160],
    )

    # ── 3. Stage 5: rewrite Action.c → Action_correlated.c ───────────
    try:
        s5_res = stage5_apply.run()
    except Exception as exc:
        lr_shared.record_stage_run(
            "stage5", "error",
            f"agent auto-apply: {type(exc).__name__}: {exc}",
        )
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Stage 5 (apply) raised: "
                                  f"{type(exc).__name__}: {exc}")
    if not s5_res.get("ok"):
        lr_shared.record_stage_run(
            "stage5", "error",
            (s5_res.get("error") or s5_res.get("message") or "stage 5 failed")[:160],
        )
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Stage 5 (apply) failed: "
                                  f"{s5_res.get('error') or s5_res.get('message') or 'unknown'}")
    # Successful Stage 5 → fresh ts so the user sees the apply happened
    # right when the agent finished, not at their last manual export.
    lr_shared.record_stage_run(
        "stage5", "ok",
        (s5_res.get("message") or "agent auto-apply: Action.c rewritten")[:160],
    )
    stage_log.append({"stage": "apply",
                      "ok": True,
                      "message": (s5_res.get("message") or "")[:160]})

    # Pull headline numbers out of the manifest stage 5 produced. The
    # canonical layout is:
    #
    #     stage5.run() → {
    #         "ok": True,
    #         "details": {
    #             "manifest": {
    #                 "inserted":     [{name, ...}, ...],
    #                 "replacements": [{name, replacements: N}, ...],
    #                 "skipped":      [...],
    #                 "injected_headers": [...],
    #                 ...
    #             },
    #             ...
    #         },
    #     }
    #
    # We accept the older top-level shape too as a fall-through so a
    # future LR Runner refactor that moves things back up doesn't break
    # the agent silently.
    s5_details = s5_res.get("details") or {}
    manifest   = (s5_details.get("manifest")
                  or s5_res.get("manifest")
                  or {})
    inserts        = manifest.get("inserted") or s5_res.get("inserted_vars") or []
    replacements   = manifest.get("replacements") or s5_res.get("replaced_vars") or []
    skipped_apply  = manifest.get("skipped") or s5_res.get("skipped_vars") or []
    inj_headers    = manifest.get("injected_headers") or s5_res.get("injected_headers") or []
    n_inserts      = len(inserts)
    n_replacements = sum((r.get("replacements") or 0) for r in replacements)
    n_skipped      = len(skipped_apply)

    # ── 4. Re-import via stage0_prepare(source='last_correlated') ─────
    # This pulls loadrunner_export.zip (produced by Stage 5) back into
    # the LR Runner workspace, so the rest of the pipeline sees the
    # corrected Action.c — exactly what the user would have gotten by
    # opening /tools/loadrunner, clicking Apply, then re-running the
    # agent with source='Last correlated'.
    #
    # We pass mode='replace' explicitly so the corrected Action.c
    # lands in BOTH the library entry AND the legacy single-script
    # slot (LR_RUNNER_SCRIPT_DIR) that the rest of the pipeline reads
    # from. The default became 'add' on 2026-06-05 to protect the
    # user's manually-saved library entries — but this auto-apply
    # path is genuinely a wipe-and-replace of the primary working
    # copy (we just regenerated it from the correlator), so we opt
    # back into the destructive behaviour with explicit intent.
    # Future refactor: introduce a smarter "update_primary" mode that
    # updates the legacy slot WITHOUT wiping unrelated library
    # entries — for now this preserves the agent's behaviour while
    # the user-driven flows enjoy the safer default.
    try:
        lrr_state = lrr_shared.load_state()
        re_res = stage0_prepare.run(lrr_state, source="last_correlated",
                                    mode="replace")
        lrr_shared.save_state(lrr_state)
    except Exception as exc:
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Re-import of corrected script raised: "
                                  f"{type(exc).__name__}: {exc}")
    if not re_res.get("ok"):
        return _auto_apply_failed(state, candidates, by_kind, by_location,
                                  top_preview, stage_log, apply_mode,
                                  f"Re-import of corrected script failed: "
                                  f"{re_res.get('error') or re_res.get('message') or 'unknown'}")
    stage_log.append({"stage": "reimport_corrected",
                      "ok": True,
                      "message": "Pipeline now runs against Action_correlated.c"})

    # ── Success: mark the node ok with the auto-applied details ──────
    headline = (
        f"Auto-applied {len(selections)} of {len(candidates)} candidate(s) "
        f"({apply_mode}): inserted {n_inserts} save_param call(s), "
        f"replaced {n_replacements} literal(s) with parameter expansions. "
        f"Pipeline continues with the correlated script."
    )
    mark_node(state, "enhance", "ok", headline,
              candidate_count=len(candidates),
              by_kind=by_kind,
              by_location=by_location,
              top_candidates=_compact_top(top_preview),
              stage_log=stage_log,
              review_url="/tools/loadrunner",
              apply_mode=apply_mode,
              auto_applied=True,
              applied_count=len(selections),
              insert_count=n_inserts,
              replacement_count=n_replacements,
              skipped_apply_count=n_skipped,
              injected_header_count=len(inj_headers),
              applied_kinds=_histogram_kinds(selections, candidates),
              applied_vars=[s.get("name") or "?" for s in selections][:_TOP_PREVIEW])
    append_trace(state, "enhance.candidates_applied",
                 headline, node="enhance",
                 details={"apply_mode": apply_mode,
                          "applied": len(selections),
                          "candidates": len(candidates)})
    return {}


def _build_selections(candidates: list[dict], apply_mode: str) -> list[dict]:
    """Convert Stage 3's candidate list into the short-form selection
    rows ``save_allowed_vars`` expects: ``{candidate_id, name}``.

    Names come from ``name_suggestion`` (Stage 3 emits these). When
    two candidates suggest the same name we suffix ``_2``, ``_3``, … so
    the downstream uniqueness check doesn't reject the batch.
    """
    selections: list[dict] = []
    name_counts: dict[str, int] = {}
    for c in candidates:
        cid = c.get("id")
        if not cid:
            continue
        kind = ((c.get("source") or {}).get("kind") or "").lower()
        if apply_mode == "auto_apply_safe" and kind not in _SAFE_KINDS:
            continue
        name = (c.get("name_suggestion") or c.get("name") or "").strip()
        if not name:
            # Without a name we can't synthesise the param expansion,
            # so skip. Stage 3 almost always emits one — this is
            # defensive against older candidate blobs.
            continue
        if name in name_counts:
            name_counts[name] += 1
            name = f"{name}_{name_counts[name]}"
        else:
            name_counts[name] = 0
        selections.append({"candidate_id": cid, "name": name})
    return selections


def _histogram_kinds(selections: list[dict],
                     candidates: list[dict]) -> dict:
    """Bucket APPLIED selections by their source.kind so the UI can
    show 'auto-applied: json×3, header×1'."""
    by_id = {c.get("id"): c for c in candidates}
    out: dict[str, int] = {}
    for s in selections:
        c = by_id.get(s.get("candidate_id"))
        if not c:
            continue
        kind = ((c.get("source") or {}).get("kind") or "?").lower()
        out[kind] = out.get(kind, 0) + 1
    return out


def _auto_apply_failed(state: dict, candidates: list[dict],
                       by_kind: dict, by_location: dict,
                       top_preview: list[dict], stage_log: list[dict],
                       apply_mode: str, reason: str) -> dict:
    """Mark the node ok (the analysis itself succeeded) but with
    ``auto_applied=False`` + ``auto_apply_error`` set. The pipeline
    continues with the ORIGINAL script — exactly the same end state
    the propose path would have produced. The UI surfaces the error
    so the user understands why auto-apply was skipped this run."""
    mark_node(state, "enhance", "ok",
              f"Found {len(candidates)} candidate(s) but auto-apply "
              f"({apply_mode}) was skipped: {reason} "
              f"Pipeline continues with the ORIGINAL script. Review at "
              f"/tools/loadrunner to apply manually.",
              candidate_count=len(candidates),
              by_kind=by_kind,
              by_location=by_location,
              top_candidates=_compact_top(top_preview),
              stage_log=stage_log,
              review_url="/tools/loadrunner",
              apply_mode=apply_mode,
              auto_applied=False,
              auto_apply_error=reason)
    append_trace(state, "enhance.auto_apply_skipped",
                 f"auto_apply({apply_mode}) skipped: {reason}",
                 node="enhance")
    return {}
