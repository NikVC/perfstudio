"""Node: execute — run the load test end-to-end.

This node bridges the LR Runner's async execute pattern (spawn + poll
+ cancel) and the agent's synchronous node-by-node flow:

  1. Call ``stage3_execute.run`` to kick off the run. Default backend
     is *headless* (N parallel mdrv.exe processes) — no Controller GUI
     interaction needed. Wlrun is opt-in via
     ``state['inputs']['execution_mode'] = 'wlrun'``.
  2. Loop, calling ``stage3_execute.poll`` every few seconds, until
     the status is no longer ``running``.
  3. Check the cancellation flag the runner sets (so the user's
     Cancel button stops us promptly).

Persistence contract: this node may run for hours, so we ``save_state``
periodically inside the loop. The runner thread only writes state.json
*between* node yields — without in-loop persistence the UI would show
"Execute: Not Started" the entire time the test is running.

Watchdog: if the test shows no progress for N minutes, we abort with a
clear error pointing at the most likely cause (broken script, missing
load generator, etc.) rather than spinning forever."""

from __future__ import annotations

import os
import time

from tools.lr_runner import shared as lrr_shared
from tools.lr_runner.steps import stage3_execute

from ..shared import append_trace, mark_node, save_state


POLL_INTERVAL_SEC = 3.0
# How often we persist agent state during the poll loop. Every Nth
# tick = POLL_INTERVAL_SEC * N seconds between disk writes.
SAVE_STATE_EVERY_N_TICKS = 4   # ~12 s with the 3 s tick rate
# Hard ceiling on the loop itself — stage3 has its own 24h cap; this
# guards against poll() somehow getting stuck.
MAX_LOOP_SEC = 30 * 60 * 60   # 30h
# Watchdog: if no progress for this many seconds we warn / abort. We
# define "progress" by mode (see _has_progressed below). LR startup is
# slow; the abort threshold is generous so we don't false-positive a
# real long-init script.
NO_PROGRESS_WARN_SEC   = 120.0
NO_PROGRESS_ABORT_SEC  = 600.0


def _persist_agent(state: dict) -> None:
    """Best-effort save of agent state.json. We swallow exceptions
    because a transient Windows file lock here MUST NOT crash a
    multi-hour load test."""
    try:
        save_state(state)
    except Exception:
        pass


def _has_progressed(mode: str, ex: dict, prev_log_size: int) -> tuple[bool, int]:
    """Return ``(progressed, new_log_size)`` for the watchdog.

    Headless: progress = total bytes across all per-vuser logs has
    grown OR a new vuser was spawned OR a vuser finished.
    Wlrun:    progress = primary log grew OR .lrr file appeared.
    """
    if mode == "headless":
        total = 0
        for v in ex.get("vusers") or []:
            lp = v.get("log_path") or ""
            try:
                if lp and os.path.isfile(lp):
                    total += os.path.getsize(lp)
            except OSError:
                pass
        return (total > prev_log_size), total
    # wlrun
    lp = ex.get("log_path") or ""
    try:
        cur = os.path.getsize(lp) if lp and os.path.isfile(lp) else 0
    except OSError:
        cur = prev_log_size
    progressed = (cur > prev_log_size) or os.path.isfile(ex.get("lrr_path") or "")
    return progressed, cur


def _running_message(mode: str, ex: dict, elapsed: int) -> str:
    """Short status string for the agent's running banner."""
    mins, secs = divmod(elapsed, 60)
    if mode == "headless":
        spawned = ex.get("vusers_spawned") or 0
        planned = ex.get("vusers_planned") or 0
        done    = ex.get("vusers_done") or 0
        return (f"Headless run in flight ({mins}m {secs:02d}s elapsed) — "
                f"{spawned}/{planned} vusers spawned, {done}/{spawned} "
                f"finished, run_id={ex.get('run_id')}.")
    return (f"Wlrun.exe running ({mins}m {secs:02d}s elapsed) — "
            f"pid {ex.get('pid')}, run_id {ex.get('run_id')}.")


def run(state: dict, *, cancel_flag=None) -> dict:
    """``cancel_flag`` is a threading.Event the runner sets when the
    user clicks Cancel. We check it on every poll tick."""
    mark_node(state, "execute", "running", "Starting execution…")
    _persist_agent(state)

    lrr_state = lrr_shared.load_state()
    # Bridge the agent's execution_mode input into the LR Runner state
    # so stage3_execute's dispatcher can pick the right backend. The
    # agent stores inputs at state['inputs']; the LR Runner has its
    # own state file, so we copy the value across explicitly.
    agent_inputs = state.get("inputs") or {}
    requested_mode = (agent_inputs.get("execution_mode") or "").strip().lower()
    if requested_mode in ("headless", "wlrun"):
        lrr_state.setdefault("inputs", {})["execution_mode"] = requested_mode
    result = stage3_execute.run(lrr_state)
    lrr_shared.save_state(lrr_state)

    # ── Blocked: Wlrun mode against a seed .lrs ──────────────────────────
    # Only fires when the user explicitly opted into Wlrun mode; the
    # default headless path doesn't care about the .lrs at all.
    if result.get("blocked"):
        mark_node(state, "execute", "blocked",
                  result.get("message", "scenario.lrs needs manual save."),
                  reason=result.get("reason"),
                  lrs_path=result.get("lrs_path"))
        append_trace(state, "execute.blocked",
                     "Wlrun mode requires a Controller-saved .lrs. "
                     "Switch back to headless mode or save the scenario.",
                     node="execute",
                     details={"lrs_path": result.get("lrs_path")})
        _persist_agent(state)
        return {"_halt": True}

    if not result.get("ok"):
        mark_node(state, "execute", "error",
                  result.get("message", "launch failed"))
        _persist_agent(state)
        return {"_halt": True}

    ex = lrr_state.get("execution") or {}
    mode = ex.get("mode") or "headless"
    started_msg = (f"Headless execution started (run_id={ex.get('run_id')}, "
                   f"vusers planned={ex.get('vusers_planned')})…"
                   if mode == "headless"
                   else f"Wlrun.exe started (run_id={ex.get('run_id')}, "
                        f"pid={ex.get('pid')})…")
    mark_node(state, "execute", "running", started_msg,
              run_id=ex.get("run_id"),
              mode=mode,
              pid=ex.get("pid"),
              vusers_planned=ex.get("vusers_planned"),
              log_path=ex.get("log_path"))
    _persist_agent(state)

    # ── Poll until finished/failed/cancelled ────────────────────────────
    # Capture the run_id we just spawned. If a future poll sees the
    # disk state has lost this run_id (e.g. the user clicked
    # ``Full reset`` on the Pipeline, which wipes lr_runner state.json
    # to defaults), that's an EXTERNAL state wipe — not a genuine
    # finish or cancel. Without this guard the loop would read
    # ``status="idle"`` from the wiped state, exit, and report
    # ``Execution ended without success (status=idle)`` while 5
    # orphaned mdrv.exe processes kept running on the user's box.
    our_run_id = ex.get("run_id")
    started = time.time()
    tick = 0
    last_log_size = 0
    no_progress_warn_emitted = False
    while True:
        if cancel_flag is not None and cancel_flag.is_set():
            append_trace(state, "agent.cancel",
                         "User requested cancel — stopping execution.",
                         node="execute")
            stage3_execute.cancel(lrr_state)
            lrr_shared.save_state(lrr_state)
            mark_node(state, "execute", "cancelled",
                      "Cancelled by user.")
            _persist_agent(state)
            return {"_halt": True}

        # Reload + poll + save so any UI-driven cancel (POSTed to
        # /lrr/execute_cancel directly) doesn't get clobbered by our
        # in-memory copy.
        disk_state = lrr_shared.load_state()
        disk_run_id = (disk_state.get("execution") or {}).get("run_id")

        # Detect external wipe: our run started with a run_id, the
        # disk now has a different one (None / something else). Most
        # commonly: user clicked Full reset. Killing our vusers here
        # is critical — without it they keep running headless and
        # accumulate as silent zombie processes the user can't see.
        if our_run_id and disk_run_id != our_run_id:
            append_trace(
                state, "execute.external_wipe",
                f"LR Runner state.json was reset externally during "
                f"execution (run_id={our_run_id} -> {disk_run_id!r}). "
                f"Most likely cause: 'Full reset' clicked while the "
                f"test was running. Killing in-flight vusers so they "
                f"don't keep running as zombies.",
                node="execute",
                details={"our_run_id": our_run_id,
                         "disk_run_id":  disk_run_id,
                         "elapsed_sec": int(time.time() - started)},
            )
            try:
                # Use OUR last-known good in-memory state (where the
                # vuser pids live) to kill — the disk state lost the
                # vuser list when it was wiped.
                stage3_execute.cancel(lrr_state)
            except Exception:
                pass

            # Pre-fix bug: we used to call ``cancel()`` on our IN-MEMORY
            # ``lrr_state`` only. The on-disk runner state.json was
            # never updated, so the LR Runner page polling
            # ``/lrr/execute_status`` would still see
            # ``stages.execute.status = 'running'`` forever — its
            # Stage 4 card stayed orange-spinner-stuck even though
            # the vusers were dead.
            #
            # We now reload whatever the disk has (post-Full-reset
            # this is usually the freshly-wiped default state, but
            # could also be a state snapshot the user edited by hand)
            # and stamp a ``cancelled`` execution block on it before
            # saving back. The merge-not-overwrite shape keeps any
            # other fields the user/runner re-populated since the
            # wipe; we only own ``execution`` + ``stages.execute``.
            try:
                fresh = lrr_shared.load_state() or {}
                fresh.setdefault("stages", {})["execute"] = {
                    "status": "cancelled",
                    "message": ("Cancelled by agent — external state "
                                "wipe detected during execution "
                                "(Full reset clicked mid-run)."),
                    "ts":      lrr_shared.now_iso(),
                }
                fresh["execution"] = {
                    **(fresh.get("execution") or {}),
                    "run_id":     our_run_id,
                    "status":     "cancelled",
                    "ended_at":   lrr_shared.now_iso(),
                    "exit_code":  -1,
                    "mode":       mode,
                    "cancelled_by": "external_state_wipe",
                }
                lrr_shared.save_state(fresh)
            except Exception:
                # Best-effort: the wipe may still be in progress and
                # holding the file lock. The agent-side cancellation
                # is the authoritative signal — the runner's UI will
                # re-sync on its next poll regardless.
                pass

            mark_node(state, "execute", "cancelled",
                      "Execution was reset externally (Full reset "
                      "clicked while running). All in-flight vusers "
                      "have been stopped. Re-run the pipeline to "
                      "start fresh.",
                      run_id=our_run_id,
                      mode=mode,
                      cancelled_by="external_state_wipe")
            _persist_agent(state)
            return {"_halt": True}

        # Normal path: trust the disk state. ``poll`` will mutate it
        # in place (vuser exit codes, transitions to finished/failed)
        # and we save it back.
        lrr_state = disk_state
        stage3_execute.poll(lrr_state)
        lrr_shared.save_state(lrr_state)

        ex = lrr_state.get("execution") or {}
        status = ex.get("status")
        if status not in ("running",):
            break

        # ── Periodic agent state refresh ─────────────────────────
        tick += 1
        elapsed = int(time.time() - started)
        if tick % SAVE_STATE_EVERY_N_TICKS == 0:
            mark_node(state, "execute", "running",
                      _running_message(mode, ex, elapsed),
                      run_id=ex.get("run_id"),
                      mode=mode,
                      pid=ex.get("pid"),
                      vusers_planned=ex.get("vusers_planned"),
                      vusers_spawned=ex.get("vusers_spawned"),
                      vusers_done=ex.get("vusers_done"),
                      log_path=ex.get("log_path"),
                      elapsed_sec=elapsed)
            _persist_agent(state)

        # ── Watchdog: warn / abort on no-progress ─────────────────
        progressed, cur_log_size = _has_progressed(mode, ex, last_log_size)
        if progressed:
            last_log_size = cur_log_size
        else:
            if (not no_progress_warn_emitted) and elapsed > NO_PROGRESS_WARN_SEC:
                append_trace(state, "execute.no_progress_warn",
                             f"Execution has been running for {elapsed}s "
                             f"without writing any log output. Common "
                             f"causes: missing runtime DLLs, license "
                             f"prompt, or a script that hangs on init.",
                             node="execute",
                             details={"elapsed_sec": elapsed,
                                      "mode": mode,
                                      "pid": ex.get("pid")})
                _persist_agent(state)
                no_progress_warn_emitted = True
            if elapsed > NO_PROGRESS_ABORT_SEC:
                stage3_execute.cancel(lrr_state)
                lrr_shared.save_state(lrr_state)
                mark_node(state, "execute", "error",
                          f"Execution ran for {elapsed}s without any "
                          f"progress and was aborted. Likely a missing "
                          f"runtime / license issue. Try re-running "
                          f"Stage 2 (Validate) — if THAT also hangs, "
                          f"the script itself is the problem.",
                          run_id=ex.get("run_id"),
                          pid=ex.get("pid"),
                          mode=mode,
                          elapsed_sec=elapsed)
                _persist_agent(state)
                return {"_halt": True}

        if elapsed > MAX_LOOP_SEC:
            mark_node(state, "execute", "error",
                      f"Execute loop exceeded {MAX_LOOP_SEC}s — bailing.")
            _persist_agent(state)
            return {"_halt": True}

        time.sleep(POLL_INTERVAL_SEC)

    # ── Finalise ─────────────────────────────────────────────────────────
    ex = lrr_state.get("execution") or {}
    status = ex.get("status")
    summary = ex.get("summary") or {}

    # Clean success: nothing crashed, mdrv returned 0.
    if status == "finished" and (ex.get("exit_code") in (0, None)):
        if mode == "headless":
            mark_node(state, "execute", "ok",
                      f"Headless run finished — "
                      f"{summary.get('ok_vusers', 0)}/"
                      f"{summary.get('vusers_planned', 0)} vusers OK, "
                      f"{summary.get('total_errors', 0)} error(s), "
                      f"avg {summary.get('avg_elapsed_sec', 0):.1f}s.",
                      run_id=ex.get("run_id"),
                      mode=mode,
                      summary=summary,
                      results_dir=ex.get("results_dir"),
                      summary_path=ex.get("summary_path"),
                      started_at=ex.get("started_at"),
                      ended_at=ex.get("ended_at"))
        else:
            mark_node(state, "execute", "ok",
                      f"Execution finished (exit {ex.get('exit_code')}).",
                      run_id=ex.get("run_id"),
                      mode=mode,
                      lrr_path=ex.get("lrr_path"),
                      results_dir=ex.get("results_dir"),
                      started_at=ex.get("started_at"),
                      ended_at=ex.get("ended_at"))
        _persist_agent(state)
        return {}

    # ──────────────────────────────────────────────────────────────────────
    # Soft-fail: the headless run completed normally — every spawned vuser
    # finished — but stage3_execute flagged the run as ``failed`` because
    # at least one vuser hit HTTP-runtime errors (typically 4xx from a
    # correlation gap). The data exists, the report can be built, and the
    # user gets the per-URL failure breakdown they need to drive the next
    # correlation pass. Halting here would hide the most actionable
    # diagnostic in the whole pipeline.
    #
    # Hard-fail (the existing branch below) is reserved for runs where
    # mdrv.exe never spawned, crashed mid-flight, or the engine itself
    # exploded — i.e. there is genuinely nothing useful to report on.
    # ──────────────────────────────────────────────────────────────────────
    spawned = summary.get("vusers_spawned") or ex.get("vusers_spawned") or 0
    done    = summary.get("vusers_done") or ex.get("vusers_done") or 0
    can_soft_pass = (
        mode == "headless"
        and spawned > 0
        and done >= spawned
        and not (cancel_flag is not None and cancel_flag.is_set())
    )
    if can_soft_pass:
        ok_vu  = summary.get("ok_vusers", 0)
        err_vu = max(spawned - ok_vu, 0)
        total_errors = summary.get("total_errors", 0)
        avg_elapsed  = summary.get("avg_elapsed_sec", 0) or 0
        msg = (
            f"Headless run completed with vuser errors — "
            f"{ok_vu}/{spawned} vusers OK, {err_vu} with HTTP errors, "
            f"{total_errors} total error(s), avg "
            f"{float(avg_elapsed):.1f}s. Pipeline continues so report "
            f"and verdict can surface the per-URL breakdown."
        )
        append_trace(
            state, "agent.decision",
            f"Execute soft-passing: {ok_vu}/{spawned} vusers OK, "
            f"{total_errors} error(s). Letting report/verdict run.",
            node="execute",
            details={"softfail": True, "vusers_spawned": spawned,
                     "vusers_ok": ok_vu, "vusers_errored": err_vu},
        )

        # ── Promote the LR Runner stage state too ────────────────────────
        # ``stage4_report.run`` gates on ``state.stages.execute.status``
        # which stage3_execute set to ``error`` because at least one vuser
        # hit HTTP failures. From the agent's standpoint the run is a
        # soft-pass — the data is there, the report SHOULD be built. We
        # patch the stage status to ``ok`` (preserving the original under
        # ``softfail_status`` for diagnostics) so the next node can run.
        try:
            stages = lrr_state.setdefault("stages", {})
            ex_stage = stages.setdefault("execute", {})
            if ex_stage.get("status") != "ok":
                ex_stage["softfail_status"] = ex_stage.get("status")
                ex_stage["softfail_message"] = ex_stage.get("message")
                ex_stage["status"] = "ok"
                ex_stage["message"] = msg
                ex_stage["softfail_kind"] = "vuser_http_errors"
            # Also normalise the execution.status so downstream stages
            # (and the LR Runner UI) see a consistent picture.
            run_ex = lrr_state.setdefault("execution", {})
            run_ex["softfail_status"] = run_ex.get("status")
            run_ex["status"] = "finished"
            lrr_shared.save_state(lrr_state)
        except Exception:
            pass

        mark_node(state, "execute", "ok", msg,
                  run_id=ex.get("run_id"),
                  mode=mode,
                  summary=summary,
                  results_dir=ex.get("results_dir"),
                  summary_path=ex.get("summary_path"),
                  started_at=ex.get("started_at"),
                  ended_at=ex.get("ended_at"),
                  runner_status=status,
                  exit_code=ex.get("exit_code"),
                  softfail_kind="vuser_http_errors")
        _persist_agent(state)
        return {}

    # Build a hint that points the user at the most likely cause for
    # each terminal status. Pre-fix, all the user saw was the bare
    # ``status=idle`` which gave them no idea where to look.
    if status == "idle":
        hint = (" (most likely the LR Runner state was reset while "
                "the test was running — check for a stray Full reset "
                "click on the Pipeline page).")
    elif status == "cancelled":
        hint = (" (the run was cancelled — either via Cancel run on "
                "the UI or by the engine after the wall-clock cap "
                "fired).")
    elif status == "failed":
        hint = (" (mdrv.exe spawned and exited non-zero — see "
                "per-vuser logs in the run_logs folder for the exact "
                "error code).")
    else:
        hint = ""
    mark_node(state, "execute", "error",
              f"Execution ended without success (status={status}, "
              f"exit_code={ex.get('exit_code')}).{hint}",
              run_id=ex.get("run_id"),
              mode=mode,
              # NOTE: must NOT call this key ``status`` — ``mark_node`` has
              # ``status`` as a positional arg and Python raises ``TypeError:
              # mark_node() got multiple values for argument 'status'`` when
              # both are supplied. Renaming to ``runner_status`` keeps the
              # diagnostic in the node details without clashing.
              runner_status=status,
              exit_code=ex.get("exit_code"))
    _persist_agent(state)
    return {"_halt": True}
