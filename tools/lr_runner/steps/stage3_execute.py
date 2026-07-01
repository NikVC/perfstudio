"""Stage 3 — run the load test for real.

Two backends:

  1. **Headless (DEFAULT)** — spawn N ``mdrv.exe`` processes directly,
     one per vuser, with proper ramp-up / duration / pacing. This is
     the SAME runtime Wlrun.exe spawns internally for each vuser, but
     we drive it ourselves so:

       * No "open Controller, save scenario.lrs, click Start" manual
         step. The seed .lrs is irrelevant to mdrv — it reads
         default.cfg + Action.c + the .usr file straight off disk.
       * Same pid/poll model as Stage 2 — easy to cancel, log, time
         out per vuser.
       * Works on any box that already passed Stage 2 validate.

  2. **Wlrun (opt-in)** — keep the old Controller-driven path for
     users who need Controller-specific features (think-time profiles,
     IP spoofer, custom RTS dialogs). Triggered by setting
     ``state['inputs']['execution_mode'] = 'wlrun'``. Requires the
     .lrs to have been opened + saved in Controller at least once
     (we detect the seed marker and refuse otherwise).

Polling model
-------------
Same external API in both backends — ``run()`` / ``poll()`` /
``cancel()`` — so the agent execute node doesn't care which backend
is active. Internally both write the same state shape:

    state['execution'] = {
        "mode":           "headless" | "wlrun",
        "run_id":         "run_YYYYMMDD_HHMMSS",
        "status":         "running" | "finished" | "failed" | "cancelled" | "blocked",
        "started_at":     iso,
        "ended_at":       iso | None,
        "exit_code":      int | None,
        "log_path":       str,     # primary log (Wlrun) or aggregate (headless)
        "results_dir":    str,     # per-mode results directory
        ...
        # Headless-only fields:
        "vusers_planned": int,
        "vusers_spawned": int,
        "vusers_done":    int,
        "vusers":         [ {vuser_id, pid, started_at, ended_at, exit_code,
                             log_path, scheduled_offset_sec}, ... ],
        "duration_sec":   int,
        "ramp_up_sec":    int,
        # Wlrun-only fields:
        "pid":            int,
        "lrr_path":       str,
        "blocked_reason": "seed_lrs" | None,
    }"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Optional

from ..lr_proc import kill_pid, poll_pid, spawn_background
from ..shared import (
    LR_RUNNER_RUN_LOG_DIR,
    LR_RUNNER_SCENARIO_LRS,
    LR_RUNNER_SCRIPT_DIR,
    LR_STATE_LOCK,
    ensure_lr_runner_dirs,
    load_state,
    mark_stage,
    now_iso,
    resolve_scenario_groups,
    save_state,
)


# ── Tunables ───────────────────────────────────────────────────────────────

# Hard wall-clock cap. A real perf test can run for hours; we let
# Wlrun-mode go up to 24 h and headless mode the same. The UI's poll
# interval is independent.
EXECUTE_MAX_WALLCLOCK_SEC = 24 * 60 * 60     # 24h hard cap
# How many bytes of trailing log we ship back per poll. 4 KB is plenty
# for the "latest activity" line + a sliver of context.
TAIL_BYTES = 4096
# After spawning a process, give it a couple of seconds to fail-fast.
# If it died inside this window the launch itself failed (bad input,
# missing license, etc.) and we want to fold that into the run()
# response instead of returning ``running`` and having the UI poll
# forever.
LAUNCH_GRACE_SEC = 3.0
# Stage 1 writes a hand-rolled .lrs SEED that Controller has to "save
# once" before it becomes a real LR scenario file. Wlrun.exe -Run
# -TestPath against a seed just opens the GUI without loading
# anything. Headless mode doesn't care about the .lrs at all so this
# only fires for the opt-in Wlrun mode.
SEED_LRS_MARKER = "LoadRunner scenario seed"
# Maximum number of vusers we allow in headless mode. A single box
# can comfortably run a few hundred mdrv.exe processes; past that you
# really do want Wlrun's load-generator dispatch. The cap stops a
# typo'd scenario (e.g. 100000 vusers) from wedging the machine.
HEADLESS_MAX_VUSERS = 500

# Tier 5.4: Wlrun ok-gate sanity threshold. A real Wlrun-produced
# .lrr (Controller "results" file) has at minimum the analysis
# header + a handful of internal markers — empirically ~4 KB. If
# Wlrun.exe exits 0 but the .lrr on disk is below this size, the
# run almost certainly aborted before any vuser produced
# transaction data (license dialog dismissed, load generator
# offline, scenario edited mid-run). We treat that as a soft-fail
# instead of a green tick. The threshold is intentionally
# conservative — false positives here mean a slightly louder
# failure message, NOT a missed real failure.
_LRR_MIN_OK_BYTES = 4 * 1024


# ── Shared helpers ─────────────────────────────────────────────────────────

def _read_tail(path: str, n: int = TAIL_BYTES) -> str:
    """Read the last ``n`` bytes of ``path``. Used by poll() to surface
    most recent output without shipping the whole log on every HTTP poll."""
    if not path or not os.path.isfile(path):
        return ""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > n:
                f.seek(size - n)
            data = f.read()
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def is_seed_lrs(lrs_path: str) -> bool:
    """Return True if the .lrs is the seed file Stage 1 produces — i.e.
    Controller hasn't been used to "save once" against it yet.

    Detection rule: the first 2 KB of the file contains the marker
    string ``LoadRunner scenario seed``. We scan only the head to keep
    this cheap on every execute() — the marker lives in the leading
    comment block.

    Used only by the Wlrun-mode path; headless mode reads the script
    directly and doesn't care whether the .lrs has been saved.
    """
    if not lrs_path or not os.path.isfile(lrs_path):
        return False
    try:
        with open(lrs_path, "rb") as f:
            head = f.read(2048)
        return SEED_LRS_MARKER.encode("utf-8") in head
    except OSError:
        return False


def _find_usr_file() -> Optional[str]:
    """Return the path to a ``.usr`` file under the unpacked script
    dir. Walks the tree because the file may sit at the top of the
    script folder OR one level deep depending on how the bundle was
    exported (recorder vs correlator)."""
    if not os.path.isdir(LR_RUNNER_SCRIPT_DIR):
        return None
    for root, _dirs, files in os.walk(LR_RUNNER_SCRIPT_DIR):
        for f in files:
            if f.lower().endswith(".usr"):
                return os.path.join(root, f)
    return None


def _synthesise_usr() -> Optional[str]:
    """Create a minimal ``default.usr`` next to the script's Action.c
    when the bundle didn't ship one. mdrv.exe insists on a .usr; we'd
    rather generate a passable one than fail the stage.

    Returns the new .usr path, or None if there's no Action.c to anchor
    on (in which case the caller surfaces a clear error)."""
    action_c = None
    for root, _dirs, files in os.walk(LR_RUNNER_SCRIPT_DIR):
        for f in files:
            if f.lower() == "action.c":
                action_c = os.path.join(root, f)
                break
        if action_c:
            break
    if not action_c:
        return None
    script_dir = os.path.dirname(action_c)
    usr_path = os.path.join(script_dir, "default.usr")
    if os.path.isfile(usr_path):
        return usr_path
    text = (
        "[General]\r\n"
        "Type=Multi\r\n"
        "DefaultCfg=default.cfg\r\n"
        "BuildTarget=\r\n"
        "MajorVersion=12\r\n"
        "MinorVersion=00\r\n"
        f"NewVuser_Name={os.path.basename(script_dir) or 'VuGenScript'}\r\n"
        "\r\n"
        "[Actions]\r\n"
        "Action=Action.c\r\n"
        "\r\n"
        "[Protocols]\r\n"
        "Mode=All\r\n"
        "Activated=WPlus\r\n"
    )
    with open(usr_path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return usr_path


def _preconditions(state: dict) -> tuple[bool, str]:
    """Common preconditions for both backends. Returns (ok, message).
    Caller mark_stage's the failure case."""
    stages = state.get("stages") or {}
    if stages.get("scenario", {}).get("status") != "ok":
        return False, "Build the scenario first (Stage 1)."
    if stages.get("validate", {}).get("status") == "pending":
        return False, ("Stage 2 (Validate) hasn't been attempted. Run it "
                       "first so a broken script doesn't burn a load-test "
                       "window.")
    lr = state.get("lr_install") or {}
    if not lr.get("detected"):
        return False, ("LoadRunner not detected — Stage 3 needs mdrv.exe "
                       "(or Wlrun.exe in opt-in Wlrun mode). Re-run "
                       "Prepare on a Windows box with LR installed.")
    return True, ""


def _pick_mode(state: dict) -> str:
    """Decide which backend to use. Default = headless. Opt into Wlrun
    by setting ``state['inputs']['execution_mode'] = 'wlrun'``."""
    inputs = state.get("inputs") or {}
    mode = (inputs.get("execution_mode") or "").strip().lower()
    if mode not in ("headless", "wlrun"):
        # The agent default. Keeps automation truly automatic —
        # Wlrun is one config flag away for power users.
        return "headless"
    return mode


def _multi_group_blocks_headless(state: dict) -> tuple[bool, str]:
    """Legacy guard kept for back-compat with the Checkpoint A smoke
    suite. Always returns ``(False, "")`` now that the headless
    backend can fan out across groups (Checkpoint B).

    This used to refuse multi-group scenarios on the headless path
    so that 10 groups didn't silently turn into "only group 1 ran".
    Once :func:`_resolve_execution_groups` and the per-group spawn
    loop landed, the guard became unnecessary — but a few external
    smoke tests still import this helper to assert the *block path
    no longer fires*. Keeping the function lets those tests
    continue to assert "blocked == False" without test churn.
    """
    return False, ""


# ── Multi-group execution helpers (Checkpoint B) ───────────────────────
#
# These translate the *scenario* groups (defined by Stage 1 / the UI's
# groups editor) into *execution* groups — runnable units carrying the
# per-group spawn schedule, the resolved .usr path, and everything
# else stage3 needs to drive that group's vusers without going back
# to the scenario state on every poll.

def _find_usr_in_dir(script_dir: str) -> Optional[str]:
    """Walk ``script_dir`` for a ``.usr`` file. Returns None if the
    directory doesn't exist or no .usr is present.

    Same idea as the module-level :func:`_find_usr_file` (which is
    bound to the legacy ``LR_RUNNER_SCRIPT_DIR``) but parametrised so
    each group can find its own .usr inside its own library slot."""
    if not script_dir or not os.path.isdir(script_dir):
        return None
    for root, _dirs, files in os.walk(script_dir):
        for f in files:
            if f.lower().endswith(".usr"):
                return os.path.join(root, f)
    return None


def _synthesise_usr_in_dir(script_dir: str) -> Optional[str]:
    """Materialise a minimal ``default.usr`` next to the script's
    ``Action.c`` when the bundle didn't ship one. Same fallback shape
    as the module-level :func:`_synthesise_usr` but rooted in
    ``script_dir`` so each group can synth its own without trampling
    sibling groups.

    Returns the new .usr path, or None if there's no Action.c to
    anchor on."""
    if not script_dir or not os.path.isdir(script_dir):
        return None
    action_c = None
    for root, _dirs, files in os.walk(script_dir):
        for f in files:
            if f.lower() == "action.c":
                action_c = os.path.join(root, f)
                break
        if action_c:
            break
    if not action_c:
        return None
    target_dir = os.path.dirname(action_c)
    usr_path = os.path.join(target_dir, "default.usr")
    if os.path.isfile(usr_path):
        return usr_path
    text = (
        "[General]\r\n"
        "Type=Multi\r\n"
        "DefaultCfg=default.cfg\r\n"
        "BuildTarget=\r\n"
        "MajorVersion=12\r\n"
        "MinorVersion=00\r\n"
        f"NewVuser_Name={os.path.basename(target_dir) or 'VuGenScript'}\r\n"
        "\r\n"
        "[Actions]\r\n"
        "Action=Action.c\r\n"
        "\r\n"
        "[Protocols]\r\n"
        "Mode=All\r\n"
        "Activated=WPlus\r\n"
    )
    with open(usr_path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return usr_path


def _resolve_execution_groups(state: dict) -> tuple[list[dict], str]:
    """Translate ``scenario.groups`` (or the legacy single-script
    fallback) into a list of *execution-ready* group dicts plus an
    error message.

    Returns ``(groups, error)`` where ``error == ""`` means the
    groups are runnable. On any failure we return ``([], error_msg)``
    with a clear message the caller can mark_stage with.

    Each execution group dict carries everything the spawn loop needs::

        {
            "group_id":       "grp_a",
            "script_id":      "scr_xxx",
            "script_name":    "login",
            "script_dir":     "...workspace/scripts/scr_xxx",
            "usr_path":       "...workspace/scripts/scr_xxx/login/default.usr",
            "vusers":         5,                # per-group vuser count
            "iterations":     3,                # mdrv -iterations override
            "iteration_mode": "duration"|"iterations",
            "pacing_sec":     0,                # documentation only;
                                                # mdrv reads this from .cfg
            "log_level":      "brief"|"standard"|"extended",
        }

    The mdrv ``iterations`` field is computed here (not just copied
    from the user's group input) so the spawn loop doesn't have to
    re-derive duration-vs-iteration mode for every group.

    Backwards compat: when ``scenario.groups`` is empty we synthesise
    a one-element list from the legacy ``state.scenario`` form fields
    + ``LR_RUNNER_SCRIPT_DIR``. That keeps every existing single-
    script smoke test green without any changes — the new code path
    runs with ``len(groups) == 1`` and produces byte-identical
    behaviour to the old single-script path.
    """
    sc = state.get("scenario") or {}
    raw_duration = sc.get("duration_sec")
    duration_sec = int(60 if raw_duration is None else raw_duration)
    iter_mode = "duration" if duration_sec > 0 else "iterations"

    resolved = resolve_scenario_groups(state)

    # Path A: legacy single-script (no groups[] configured). Synthesise
    # a one-element list from the legacy form fields so everything
    # downstream goes through the same multi-group code path.
    if not resolved:
        usr_path = _find_usr_file()
        if not usr_path:
            usr_path = _synthesise_usr()
        if not usr_path:
            return ([], "No .usr file found and no Action.c to "
                       "synthesise one from. Re-run Prepare with a "
                       "complete script.")
        vusers = int(sc.get("vusers") or 1)
        if vusers < 1:
            vusers = 1
        user_iters = int(sc.get("iterations") or 1)
        if iter_mode == "duration":
            mdrv_iters = max(user_iters, INFINITE_ITERATIONS)
        else:
            mdrv_iters = max(1, user_iters)
        return ([{
            "group_id":       "grp_legacy",
            "script_id":      "scr_legacy",
            "script_name":    (state.get("script") or {}).get("name")
                              or "script",
            "script_dir":     LR_RUNNER_SCRIPT_DIR,
            "usr_path":       usr_path,
            "vusers":         vusers,
            "iterations":     mdrv_iters,
            "iteration_mode": iter_mode,
            "pacing_sec":     int(sc.get("pacing_sec") or 0),
            "log_level":      sc.get("log_level") or "brief",
        }], "")

    # Path B: explicit groups[]. Walk each one, resolve its .usr,
    # bake in the iteration override.
    out: list[dict] = []
    for g in resolved:
        script_dir = g.get("script_dir") or ""
        usr_path = _find_usr_in_dir(script_dir)
        if not usr_path:
            usr_path = _synthesise_usr_in_dir(script_dir)
        if not usr_path:
            return ([], f"Group {g.get('group_id')} ({g.get('script_name')}) "
                       f"has no .usr and no Action.c to synthesise one. "
                       f"Re-import the script or remove the group.")
        vusers = int(g.get("vusers") or 1)
        if vusers < 1:
            vusers = 1
        user_iters = int(g.get("iterations") or 1)
        if iter_mode == "duration":
            mdrv_iters = max(user_iters, INFINITE_ITERATIONS)
        else:
            mdrv_iters = max(1, user_iters)
        out.append({
            "group_id":       g.get("group_id"),
            "script_id":      g.get("script_id"),
            "script_name":    g.get("script_name") or "script",
            "script_dir":     script_dir,
            "usr_path":       usr_path,
            "vusers":         vusers,
            "iterations":     mdrv_iters,
            "iteration_mode": iter_mode,
            "pacing_sec":     int(g.get("pacing_sec") or 0),
            "log_level":      g.get("log_level") or "brief",
        })
    return (out, "")


# ── Headless backend ───────────────────────────────────────────────────────

def _build_mdrv_command(mdrv: str, usr_path: str, out_dir: str,
                       vuser_id: int, *,
                       iterations: Optional[int] = None) -> list[str]:
    """Compose the mdrv.exe invocation for one vuser.

    Switches:
      * -usr            full path to .usr
      * -out            this vuser's output dir
      * -drv_log_file   driver log path (errors/warnings the parser
                        looks at)
      * -vuser_id       LR-internal id, distinguishes this process'
                        log output from its siblings
      * -iterations N   override the value in ``default.cfg``. We use
                        this for duration-based runs so mdrv keeps
                        looping until ``_poll_headless`` kills it at
                        the duration cap. Without this override mdrv
                        runs N iterations from .cfg (default 1) and
                        exits in milliseconds — useless for a load
                        test that's supposed to last minutes/hours.
    """
    cmd = [
        mdrv,
        "-usr",           usr_path,
        "-out",           out_dir,
        "-drv_log_file",  os.path.join(out_dir, "drv.log"),
        "-vuser_id",      str(vuser_id),
    ]
    if iterations is not None and iterations > 0:
        cmd.extend(["-iterations", str(iterations)])
    return cmd


# How many iterations we tell mdrv.exe to run for a duration-based
# scenario. We pick a very large number so mdrv keeps looping for
# the entire duration_sec window — we kill it ourselves at the cap.
# 999_999 covers >11 days at 1s per iteration; well past any real
# duration_sec the form lets you enter.
INFINITE_ITERATIONS = 999_999


def _compute_schedule(vusers: int, ramp_up_sec: int) -> list[float]:
    """Return a list of ``vusers`` offsets (seconds from t=0) at which
    each vuser should be spawned. We distribute the spawns linearly
    over ``ramp_up_sec`` so the last vuser starts exactly when ramp-up
    ends. ``ramp_up_sec == 0`` collapses everyone to t=0 (load spike)."""
    if vusers <= 0:
        return []
    if vusers == 1 or ramp_up_sec <= 0:
        return [0.0] * vusers
    step = ramp_up_sec / max(1, vusers - 1)
    return [i * step for i in range(vusers)]


def _spawn_one_vuser(*, mdrv: str, usr_path: str, run_id: str,
                    vuser_id: int,
                    iterations: Optional[int] = None,
                    group_id: Optional[str] = None,
                    script_name: Optional[str] = None,
                    group_subdir: Optional[str] = None) -> dict:
    """Spawn a single mdrv.exe vuser. Returns the per-vuser dict that
    gets appended to ``state['execution']['vusers']``.

    ``iterations`` overrides default.cfg's NumOfIterations. See
    ``_build_mdrv_command`` for the reasoning.

    Multi-group fields (Checkpoint B):
      * ``group_id`` / ``script_name`` get stamped on every event so
        the live-tx aggregator and the report renderer can attribute
        transactions to the right script.
      * ``group_subdir`` controls where this vuser's logs land. For
        single-group runs we keep the legacy flat layout
        (``<run_id>/vu_<id>/``) so existing path-checking smoke tests
        keep matching. For multi-group we nest one level deeper
        (``<run_id>/<group_subdir>/vu_<id>/``) so vuser_id collisions
        across groups can't clobber each other's logs.
    """
    if group_subdir:
        out_dir = os.path.join(LR_RUNNER_RUN_LOG_DIR, run_id,
                              group_subdir, f"vu_{vuser_id}")
    else:
        out_dir = os.path.join(LR_RUNNER_RUN_LOG_DIR, run_id,
                              f"vu_{vuser_id}")
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, "mdrv.stdout.log")
    cmd = _build_mdrv_command(mdrv, usr_path, out_dir, vuser_id,
                              iterations=iterations)
    pid, err = spawn_background(cmd, cwd=os.path.dirname(usr_path),
                                log_path=log_path)
    rec = {
        "vuser_id":   vuser_id,
        "pid":        pid,
        "started_at": now_iso() if pid is not None else None,
        "ended_at":   None,
        "exit_code":  None,
        "log_path":   log_path,
        "out_dir":    out_dir,
        "launch_err": err if pid is None else "",
    }
    if group_id:
        rec["group_id"] = group_id
    if script_name:
        rec["script_name"] = script_name
    return rec


def _run_headless(state: dict) -> dict:
    """Start the load test in headless mode. Fans out across every
    configured group, spawning each group's first vuser immediately
    and registering the per-group schedule for the rest. poll()
    spawns subsequent vusers as their offset elapses.

    Multi-group fan-out (Checkpoint B)
    ----------------------------------
    The execution state now carries a ``groups[]`` array that mirrors
    ``scenario.groups``. Each group has its own:

      * mdrv command (different .usr per script)
      * vuser id space (vuser ids start at 1 inside each group; the
        per-group out_dir nesting prevents collisions)
      * iteration count (per-group RTS override)
      * ramp schedule (every group gets the SAME scenario-wide
        ramp_up_sec, but its own per-vuser offsets — Controller's
        behaviour)
      * tally of spawned/done

    The legacy flat fields (``vusers_planned``, ``vusers``,
    ``schedule``, ``iterations``, ``iteration_mode``) are still
    written. For a single-group scenario they mirror groups[0]
    exactly so every existing single-script consumer keeps working
    byte-identically. For a multi-group scenario they're sums/unions
    across groups so legacy consumers that just want a "total vuser
    count" reading get a sensible number (e.g. the legacy headless
    cap check).
    """
    ensure_lr_runner_dirs()

    ok, msg = _preconditions(state)
    if not ok:
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    lr = state.get("lr_install") or {}
    mdrv = lr.get("mdrv")
    if not mdrv or not os.path.isfile(mdrv):
        msg = (f"mdrv.exe not found at the detected location "
               f"({mdrv!r}). Re-run Prepare to refresh LR install info.")
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    # Bail if an execution is already in flight — don't silently
    # background a second batch of vusers and orphan the first.
    existing = state.get("execution") or {}
    if existing.get("status") == "running":
        # Check any still-alive vuser pid.
        alive = [v for v in (existing.get("vusers") or [])
                 if v.get("pid") and poll_pid(v["pid"])["alive"]]
        if alive:
            return {"ok": False,
                    "message": f"An execution is already running "
                               f"({len(alive)} vuser(s) alive). Cancel "
                               f"it first or wait for it to finish."}

    # ── Resolve groups (multi-script aware) ─────────────────────────────
    # _resolve_execution_groups returns a 1-element list synthesised
    # from the legacy form fields when no scenario.groups[] are
    # configured, so the code below uses ONE multi-group code path
    # for both cases.
    exec_groups, gerr = _resolve_execution_groups(state)
    if gerr:
        mark_stage(state, "execute", "error", gerr)
        return {"ok": False, "message": gerr}

    sc = state.get("scenario") or {}
    ramp_up_sec  = int(sc.get("ramp_up_sec")  or 0)
    # NOTE: do NOT use ``or 60`` here — the user can deliberately set
    # duration_sec=0 to ask for an iteration-bounded run (run exactly
    # ``iterations`` per vuser, then exit cleanly). ``or`` would swap
    # that to the 60s default and we'd silently switch the run shape.
    raw_duration = sc.get("duration_sec")
    duration_sec = int(60 if raw_duration is None else raw_duration)
    iter_mode    = "duration" if duration_sec > 0 else "iterations"

    # Headless cap is the SUM across groups (one machine running 600
    # mdrv.exe processes spread across 10 groups is just as wedged as
    # 600 in one group).
    total_vusers = sum(int(g.get("vusers") or 1) for g in exec_groups)
    if total_vusers < 1:
        total_vusers = 1
    if total_vusers > HEADLESS_MAX_VUSERS:
        msg = (f"vusers={total_vusers} (sum across "
               f"{len(exec_groups)} group(s)) exceeds headless cap "
               f"({HEADLESS_MAX_VUSERS}). For larger runs switch to "
               f"Wlrun mode or reduce the vuser count.")
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    run_id = time.strftime("run_%Y%m%d_%H%M%S", time.gmtime())
    results_dir = os.path.join(LR_RUNNER_RUN_LOG_DIR, run_id)
    os.makedirs(results_dir, exist_ok=True)
    log_path = os.path.join(results_dir, "aggregate.log")

    multi_group = len(exec_groups) > 1

    # ── Build per-group execution state + spawn first vuser per group ───
    # We spawn one vuser per group up front (the t=0 offset) and let
    # poll() take care of the rest. Spawning the first vuser of every
    # group during run() means the user sees activity from every
    # group within a few seconds rather than waiting for ramp-up to
    # tickle group 2..N for the first time.
    group_states: list[dict] = []
    flat_vusers: list[dict] = []
    first_started_at: Optional[str] = None
    first_pid_for_msg: Optional[int] = None
    any_failed_first_launch = False
    failed_first_launch_msg = ""

    for g in exec_groups:
        sub = g.get("group_id") if multi_group else None
        # Per-group spawn schedule. Every group rises over the same
        # scenario-wide ramp_up_sec — that's how Controller does it
        # (per-group ramp would be a separate feature).
        sched = _compute_schedule(int(g["vusers"]), ramp_up_sec)
        first = _spawn_one_vuser(
            mdrv=mdrv, usr_path=g["usr_path"], run_id=run_id,
            vuser_id=1,
            iterations=g["iterations"],
            group_id=g["group_id"],
            script_name=g["script_name"],
            group_subdir=sub,
        )
        gs = {
            "group_id":       g["group_id"],
            "script_id":      g["script_id"],
            "script_name":    g["script_name"],
            "script_dir":     g["script_dir"],
            "usr_path":       g["usr_path"],
            "vusers_planned": int(g["vusers"]),
            "vusers_spawned": 1 if first.get("pid") is not None else 0,
            "vusers_done":    0,
            "vusers":         [first],
            "schedule":       sched,
            "iterations":     g["iterations"],
            "iteration_mode": g["iteration_mode"],
            "pacing_sec":     g.get("pacing_sec") or 0,
            "log_level":      g.get("log_level") or "brief",
        }
        group_states.append(gs)
        flat_vusers.append(first)
        if first_started_at is None and first.get("started_at"):
            first_started_at = first["started_at"]
        if first_pid_for_msg is None and first.get("pid") is not None:
            first_pid_for_msg = first["pid"]
        if first.get("pid") is None and not any_failed_first_launch:
            any_failed_first_launch = True
            failed_first_launch_msg = (
                f"Could not launch first mdrv.exe vuser for group "
                f"{g['group_id']} ({g['script_name']}): "
                f"{first.get('launch_err')}"
            )

    # If ANY group's first vuser couldn't even start, surface that
    # before we sleep through the launch-grace window. Kill any
    # siblings that DID start so we don't strand orphan mdrv pids.
    if any_failed_first_launch:
        for v in flat_vusers:
            if v.get("pid") is not None:
                kill_pid(v["pid"])
                v["ended_at"]  = now_iso()
                v["exit_code"] = -1
                v["killed_by"] = "sibling_launch_failed"
        mark_stage(state, "execute", "error", failed_first_launch_msg)
        return {"ok": False, "message": failed_first_launch_msg,
                "log_path": log_path}

    # Fail-fast: only treat a grace-window exit as a hard failure if
    # exit_code != 0 OR the log contains explicit Error lines. mdrv
    # can legitimately exit in <1s for tiny scripts with exit_code=0
    # — that's success, not failure. (Same heuristic as the original
    # single-script path.) We check EVERY group's first vuser; a
    # crash in any one group is a hard failure for the whole run.
    time.sleep(LAUNCH_GRACE_SEC)

    failed_groups: list[tuple[dict, dict, dict]] = []
    for gs in group_states:
        first = gs["vusers"][0]
        if first.get("pid") is None:
            continue
        p = poll_pid(first["pid"])
        if (not p["alive"]) and _looks_like_launch_failure(
                p["exit_code"], first["log_path"]):
            first["ended_at"]  = now_iso()
            first["exit_code"] = p["exit_code"]
            failed_groups.append((gs, first, p))
        elif not p["alive"]:
            # Clean fast exit (iterations=1, no errors) — count as done.
            first["ended_at"]  = now_iso()
            first["exit_code"] = p["exit_code"]
            gs["vusers_done"]  = 1

    if failed_groups:
        # Kill every sibling vuser still alive across all groups so
        # we don't end up with an inconsistent half-run.
        for gs in group_states:
            for v in gs["vusers"]:
                if not v.get("ended_at") and v.get("pid"):
                    kill_pid(v["pid"])
                    v["ended_at"]  = now_iso()
                    v["exit_code"] = v.get("exit_code", -1) or -1
                    v["killed_by"] = "sibling_launch_failed"
        gs0, first0, p0 = failed_groups[0]
        tail = _read_tail(first0["log_path"])
        msg = (f"First mdrv.exe vuser of group {gs0['group_id']} "
               f"({gs0['script_name']}) exited immediately "
               f"(code {p0['exit_code']}). Common causes: missing "
               f"runtime DLLs, license error, or a script that "
               f"validates OK but throws on init. Tail of log:\n"
               f"{tail[-600:]}")
        state["execution"] = _build_execution_state(
            mdrv=mdrv, run_id=run_id, results_dir=results_dir,
            log_path=log_path, status="failed",
            started_at=first_started_at,
            ended_at=now_iso(),
            exit_code=p0["exit_code"],
            ramp_up_sec=ramp_up_sec, duration_sec=duration_sec,
            iter_mode=iter_mode,
            group_states=group_states,
        )
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg, "log_path": log_path,
                "exit_code": p0["exit_code"]}

    # Healthy run — build the running execution state.
    flat_vusers = [v for gs in group_states for v in gs["vusers"]]
    flat_done   = sum(gs["vusers_done"] for gs in group_states)
    state["execution"] = _build_execution_state(
        mdrv=mdrv, run_id=run_id, results_dir=results_dir,
        log_path=log_path, status="running",
        started_at=first_started_at,
        ended_at=None, exit_code=None,
        ramp_up_sec=ramp_up_sec, duration_sec=duration_sec,
        iter_mode=iter_mode,
        group_states=group_states,
    )

    # Build the agent banner. Multi-group gets a list of group names
    # so the user sees which scripts are running concurrently.
    if multi_group:
        head = ", ".join(
            f"{gs['script_name']}×{gs['vusers_planned']}"
            for gs in group_states[:5]
        )
        if len(group_states) > 5:
            head += f", … (+{len(group_states) - 5} more)"
        prefix = (f"Headless execution started across "
                  f"{len(group_states)} group(s): {head}. "
                  f"Total {total_vusers} vuser(s) planned. ")
    else:
        prefix = (f"Headless execution started "
                  f"(vusers planned={total_vusers}, "
                  f"first vuser pid={first_pid_for_msg}). ")
    if iter_mode == "duration":
        steady = max(0, duration_sec - ramp_up_sec)
        msg = (f"{prefix}Total wall-clock cap {duration_sec}s "
               f"(ramp-up {ramp_up_sec}s, steady-state {steady}s). "
               f"Vusers killed at the duration cap.")
    else:
        msg = (f"{prefix}Subsequent vusers will spawn over the "
               f"{ramp_up_sec}s ramp-up.")
    mark_stage(state, "execute", "running", msg)
    # Kick off the server-side supervisor daemon so the run advances
    # (spawn schedule, live_tx, duration cap) even when no UI client
    # is polling. Without this the cap could only fire inside an HTTP
    # request handler, so a hidden/closed browser tab would let the
    # run go past its scheduled end indefinitely.
    _start_supervisor_thread(run_id)
    # ``iterations`` in the response keeps the legacy (single-script)
    # consumers working — it's groups[0]'s value, which equals the
    # scenario default for single-group runs and the first group's
    # value for multi-group. Per-group iterations live on the group
    # dicts in state.execution.groups[].
    return {"ok": True, "running": True, "message": msg,
            "run_id": run_id, "log_path": log_path,
            "vusers_planned": total_vusers,
            "groups_planned": len(group_states),
            "iterations":     group_states[0]["iterations"]
                              if group_states else None,
            "iteration_mode": iter_mode}


def _migrate_legacy_execution_to_groups(ex: dict) -> None:
    """Inject a synthetic ``groups[]`` into a legacy execution dict
    that predates Checkpoint B. Idempotent — does nothing when
    ``groups`` is already populated.

    Why this is needed
    ------------------
    A user could start a run on an old build, the runner saves
    ``state.json``, the user restarts the agent on a newer build with
    Checkpoint B in place, and the next ``poll()`` would see no
    ``groups`` key on the in-flight execution. Without the
    migration, the per-group spawn loop would never schedule the
    remaining ramp-up vusers and the run would silently stall.

    The migration builds a single synthetic group from the legacy
    flat fields (``vusers_planned``, ``vusers``, ``schedule``,
    ``iterations``, ``iteration_mode``, ``usr_path``). Group_id is a
    stable ``"grp_legacy"`` so subsequent polls don't keep
    re-migrating.
    """
    if ex.get("groups"):
        return
    if (ex.get("mode") or "").lower() != "headless":
        return
    legacy_v = ex.get("vusers")
    legacy_planned = ex.get("vusers_planned")
    if legacy_planned is None and legacy_v is None:
        return
    ex["groups"] = [{
        "group_id":       "grp_legacy",
        "script_id":      "scr_legacy",
        "script_name":    "script",
        "script_dir":     LR_RUNNER_SCRIPT_DIR,
        "usr_path":       ex.get("usr_path") or "",
        "vusers_planned": int(legacy_planned or len(legacy_v or [])),
        "vusers_spawned": int(ex.get("vusers_spawned")
                              or len(legacy_v or [])),
        "vusers_done":    int(ex.get("vusers_done") or 0),
        "vusers":         list(legacy_v or []),
        "schedule":       list(ex.get("schedule") or []),
        "iterations":     ex.get("iterations"),
        "iteration_mode": ex.get("iteration_mode") or "iterations",
        "pacing_sec":     0,
        "log_level":      "brief",
    }]


def _build_execution_state(*, mdrv: str, run_id: str, results_dir: str,
                          log_path: str, status: str,
                          started_at: Optional[str],
                          ended_at: Optional[str],
                          exit_code: Optional[int],
                          ramp_up_sec: int, duration_sec: int,
                          iter_mode: str,
                          group_states: list[dict]) -> dict:
    """Build the canonical ``state['execution']`` dict from per-group
    state. Single source of truth for which fields are top-level vs.
    per-group, so the run/poll/cancel paths can't drift apart.

    Legacy flat fields (mirrored across groups for back-compat):
      * ``vusers_planned`` = sum of group planned counts
      * ``vusers_spawned`` = sum of group spawned counts
      * ``vusers_done``    = sum of group done counts
      * ``vusers``         = flat union of every per-group vuser
                             (each one carrying its ``group_id``)
      * ``schedule``       = groups[0]'s schedule (legacy single-
                             script consumers); per-group schedules
                             live on ``groups[i]['schedule']``
      * ``iterations`` / ``iteration_mode``: groups[0]'s value (per-
                             group lives on the group dict)
      * ``usr_path``       = groups[0]'s usr_path (legacy consumers)

    Single-group scenarios produce byte-identical flat fields to the
    pre-Checkpoint-B path, so existing smoke tests keep matching.
    """
    flat_vusers = [v for gs in group_states for v in gs["vusers"]]
    flat_planned = sum(gs["vusers_planned"] for gs in group_states)
    flat_spawned = sum(gs["vusers_spawned"] for gs in group_states)
    flat_done    = sum(gs["vusers_done"]    for gs in group_states)
    g0 = group_states[0] if group_states else {}
    return {
        "mode":            "headless",
        "run_id":          run_id,
        "status":          status,
        "started_at":      started_at,
        "ended_at":        ended_at,
        "exit_code":       exit_code,
        "log_path":        log_path,
        "results_dir":     results_dir,
        "usr_path":        g0.get("usr_path") or "",
        "mdrv":            mdrv,
        # Legacy flat fields — mirror groups[0] for single-group,
        # sums/unions for multi-group.
        "vusers_planned":  flat_planned,
        "vusers_spawned":  flat_spawned,
        "vusers_done":     flat_done,
        "vusers":          flat_vusers,
        "schedule":        g0.get("schedule") or [],
        "ramp_up_sec":     ramp_up_sec,
        "duration_sec":    duration_sec,
        "iterations":      g0.get("iterations"),
        "iteration_mode":  iter_mode,
        # NEW: per-group breakdown (Checkpoint B). Stage 4 / UI keys
        # off this for per-group rendering. Legacy code paths that
        # only read flat fields still work.
        "groups":          group_states,
    }


def _looks_like_launch_failure(exit_code: Optional[int],
                              log_path: str) -> bool:
    """Decide whether a fast-exiting vuser is a genuine failure or
    just a legitimate fast completion.

    Heuristics (any one triggers a failure verdict):
      * Non-zero exit code — mdrv tells us it died unhappily.
      * exit_code is None — we couldn't determine the code, treat
        as suspicious.
      * Any of the vuser's log files (stdout, drv.log, output.txt)
        contains an LR error line — dash-code, MERR MsgId, or a
        free-form "Unresolved symbol" / "C interpreter run time
        error" marker.

    Otherwise (exit_code == 0 AND no error lines anywhere in the log
    family) we treat the fast exit as a successful 1-iteration run.

    This was the heart of the silent-crash bug: ``mdrv.exe`` raised
    an exception inside the CCI interpreter for an unresolved symbol,
    wrote the error to ``drv.log``, and exited with code 0. Our
    previous heuristic only looked at stdout, found no errors there,
    and marked the run successful.
    """
    if exit_code is None or exit_code != 0:
        return True
    paths = _all_log_paths(log_path)
    if not paths:
        # No log written at all — definitely a startup failure.
        return True
    # Scan ALL log files for any of our error markers (dash-code,
    # MERR MsgId, "Unresolved symbol", etc.). If we find any, this
    # is a silent-crash run masquerading as a clean exit.
    return _count_errors_in_log(log_path) > 0


def _elapsed_sec(started_iso: str) -> float:
    """Seconds since ``started_iso`` (UTC ISO-8601). Safe against
    malformed timestamps — returns 0.0 in that case."""
    if not started_iso:
        return 0.0
    try:
        from datetime import datetime
        started = datetime.fromisoformat(started_iso)
        return (datetime.now(started.tzinfo) - started).total_seconds()
    except Exception:
        return 0.0


# ── Live transaction telemetry (during execution) ──────────────────────
#
# We don't wait until the run finishes to learn what's happening — the
# user wants to see transaction names, completion counts and TPS while
# the run is in flight. Same idea as Controller's online graphs but
# free, without LR licences for online monitors.
#
# Implementation: per poll, tail each vuser's drv.log incrementally
# (file-position cursor stored in ``ex['_log_cursors']`` so we never
# re-scan bytes we've already counted), parse "Transaction X ended..."
# events with the same regex stage4 uses for the final report, then
# update three pieces of state:
#
#   * ex['live_tx']['by_name']  — running per-transaction summary
#   * ex['live_tx']['recent']   — sliding window of (epoch, name) pairs
#                                 used to compute TPS over the last N
#                                 seconds without keeping every event
#                                 forever
#   * ex['live_tx']['tps']      — pre-computed so the UI doesn't have
#                                 to do the math
#
# Memory: ``recent`` is bounded — we drop entries older than the TPS
# window each tick. ``by_name`` is bounded by the number of distinct
# transaction names in the script (10-30 for typical recordings).
_RE_LIVE_TX_END = re.compile(
    r'Transaction\s+"(?P<name>[^"]+)"\s+ended\s+with\s+(?:a\s+)?'
    r'"(?P<status>Pass|Fail|Stop)"\s+status'
    r'.*?Duration:\s+(?P<duration>[\d.]+)',
    re.IGNORECASE,
)
_LIVE_TX_LOG_CANDIDATES = (
    "drv.log",            # canonical — has all transaction events
    "mdrv.stdout.log",    # fallback — captured stdout, sometimes mirrors
    "output.txt",         # alternate name on some LR versions
)
LIVE_TPS_WINDOW_SEC = 30   # rolling window for TPS calculation

# ── Live response-time chart (Phase 4a) ──────────────────────────────────
#
# Why this exists
# ---------------
# The live-tx panel already shows TPS, total transactions, and per-name
# avg/last duration — but only as numbers in a table. Performance
# engineers want to *see* response time over time so they can read
# the shape of the run (warm-up, steady-state, saturation, GC spikes,
# tail-latency creep) at a glance instead of squinting at a sortable
# table during the run. Controller has online graphs; we don't have
# the LR licence for online monitors, so we build our own from the
# same drv.log events we already parse for live_tx.
#
# Data shape: one bucket per epoch-second, persisted on the execution
# state alongside live_tx so /lrr/execute_status and /lrr/state pick it
# up for free (no new endpoint needed). Each bucket is the smallest
# thing that lets the UI plot avg / max / count without re-doing
# arithmetic on the wire — sum_ms / count is avg, max_ms is the tail
# overlay, count is sample size for the tooltip.
#
# Memory cap: buckets older than RT_BUCKET_HISTORY_SEC fall off the
# end every tick. At 600 s × 1 bucket/sec × ~50 bytes per bucket
# the structure stays well under 50 KB even on hour-long runs.
# Older data is still in drv.log; the post-run report node re-parses
# everything from scratch and is the system of record.
RT_BUCKET_HISTORY_SEC = 600     # 10 minutes of per-second detail

# How many distinct transaction names we track per-name response-time
# buckets for. Beyond this we LRU-evict the name whose latest bucket
# is oldest so the structure stays bounded even on a recording with
# hundreds of unique transaction names. The overall ``rt_buckets``
# series (the "All transactions" view) is unaffected — it always
# folds in every event.
#
# Why 50: realistic VuGen scripts have 10-30 named transactions; the
# legacy LoadRunner Controller's "Transactions Response Time" graph
# similarly stops being readable past ~50 series, so we bound there.
RT_NAMES_CAP = 50

# Tier 2.2: log-size watchdog. drv.log on a noisy script (extended
# log level, many parameter substitutions, large request/response
# bodies) can exceed 1 GB on a long run, exhausting the build
# agent's disk and slowing the live-tx tail. The fix surfaces a
# warning ONCE per vuser in ``ex['warnings']`` when its log
# exceeds the threshold; the user can flip log_level to ``brief``
# from the runner page if the warning fires. We don't truncate
# (mdrv has the file open and Windows file semantics make in-place
# truncation racy) — surfacing the issue is the right level of
# intervention.
DRV_LOG_WARN_BYTES = 100 * 1024 * 1024   # 100 MB


def _live_tx_log_path(out_dir: str) -> Optional[str]:
    """Pick the first log file that exists for this vuser. Order
    matches stage4_report's preference list so live + final stats
    parse the SAME source (no "live shows 47 tx, final shows 50"
    mismatch from picking different files)."""
    if not out_dir or not os.path.isdir(out_dir):
        return None
    for fname in _LIVE_TX_LOG_CANDIDATES:
        p = os.path.join(out_dir, fname)
        if os.path.isfile(p):
            return p
    return None


def _fold_into_buckets(buckets: list, sec: int, dur_ms: float,
                        history: int) -> None:
    """Insert one ``(sec, dur_ms)`` sample into a bucket list, with
    history trimming and out-of-order backfill.

    Extracted from the original :func:`_add_rt_sample` so the same
    aggregation logic can drive BOTH the overall ``rt_buckets`` and
    each per-transaction list in ``rt_buckets_by_name`` without code
    duplication. The maths is identical; only the target list differs.

    Three landing paths, in order of likelihood:

      * Latest-bucket fast path (O(1)) — sample timestamp matches the
        tail bucket, just bump count/sum/max/min in place.
      * New tail bucket (O(buckets_in_history) for the trim) — sample
        timestamp is the largest seen so far; append a fresh bucket
        and trim head buckets older than ``cutoff = sec - history``.
      * Out-of-order backfill (O(buckets_in_history)) — sample lands
        inside the window but earlier than the tail. Walk from the
        tail to find either the matching second (fold) or the
        insertion point (insert in chronological order). Prepended
        if older than every existing bucket.

    Out-of-window samples are dropped silently; the renderer would
    clip them next tick anyway.
    """
    # Latest-bucket fast path — most events land here.
    if buckets and buckets[-1]["t"] == sec:
        b = buckets[-1]
        b["count"]   += 1
        b["sum_ms"]  += dur_ms
        if dur_ms > b["max_ms"]:
            b["max_ms"] = dur_ms
        if dur_ms < b["min_ms"]:
            b["min_ms"] = dur_ms
        return

    # New bucket at the tail (most common when sec advances by 1).
    if not buckets or sec > buckets[-1]["t"]:
        buckets.append({
            "t":       sec,
            "count":   1,
            "sum_ms":  dur_ms,
            "max_ms":  dur_ms,
            "min_ms":  dur_ms,
        })
        cutoff = sec - history
        if buckets[0]["t"] < cutoff:
            i = 0
            while i < len(buckets) and buckets[i]["t"] < cutoff:
                i += 1
            del buckets[:i]
        return

    # Out-of-order sample inside the window — backfill or insert.
    # Cutoff is relative to the LATEST bucket we already have, NOT
    # to the new sample itself.
    cutoff = buckets[-1]["t"] - history
    if sec < cutoff:
        return
    for i in range(len(buckets) - 1, -1, -1):
        bt = buckets[i]["t"]
        if bt == sec:
            b = buckets[i]
            b["count"]  += 1
            b["sum_ms"] += dur_ms
            if dur_ms > b["max_ms"]:
                b["max_ms"] = dur_ms
            if dur_ms < b["min_ms"]:
                b["min_ms"] = dur_ms
            return
        if bt < sec:
            buckets.insert(i + 1, {
                "t":       sec,
                "count":   1,
                "sum_ms":  dur_ms,
                "max_ms":  dur_ms,
                "min_ms":  dur_ms,
            })
            return
    buckets.insert(0, {
        "t":       sec,
        "count":   1,
        "sum_ms":  dur_ms,
        "max_ms":  dur_ms,
        "min_ms":  dur_ms,
    })


def _add_rt_sample(live: dict, event_t: float, duration_sec: float,
                   name: str | None = None,
                   group_id: str | None = None) -> None:
    """Fold one transaction-end event into the response-time series.

    Updates THREE places (last one is Checkpoint B):

      1. ``live.rt_buckets`` — the overall "All transactions" view.
      2. ``live.rt_buckets_by_name[name]`` — per-transaction picker.
      3. ``live.rt_buckets_by_group[group_id]`` — per-group picker
         so the UI can render one coloured line per script.

    The per-name dict is bounded to ``RT_NAMES_CAP`` distinct names —
    when a brand-new name would push it past the cap we LRU-evict
    the name whose latest bucket is oldest. That keeps long runs
    with hundreds of unique transaction names cheap to serialise.
    The overall series is never evicted; it always sees every event.
    The per-group dict is unbounded (a real scenario has at most a
    few dozen groups, far below the per-name cap).

    Both ``name`` and ``group_id`` are optional for backwards
    compatibility — older callers and smoke tests that pre-date
    Checkpoint A/B never pass them. Without ``name`` we still
    update the overall series. Without ``group_id`` we skip the
    per-group view but still update the rest.
    """
    history = int(live.get("rt_history_sec") or RT_BUCKET_HISTORY_SEC)
    sec     = int(event_t)
    dur_ms  = max(0.0, float(duration_sec) * 1000.0)

    # Overall series — same shape we've always exposed. Renderer
    # treats ``picker = "" / "all"`` as a request for this list.
    overall = live.get("rt_buckets")
    if overall is not None:
        _fold_into_buckets(overall, sec, dur_ms, history)

    # Per-group series (Checkpoint B). Even when ``name`` is missing
    # we still want to fold this event into the per-group view so a
    # multi-group run with ANY events at all gets per-group lines.
    if group_id:
        by_group = live.get("rt_buckets_by_group")
        if by_group is None:
            by_group = live["rt_buckets_by_group"] = {}
        gseries = by_group.get(group_id)
        if gseries is None:
            gseries = by_group[group_id] = []
        _fold_into_buckets(gseries, sec, dur_ms, history)

    # Per-transaction series — what the picker actually filters.
    if not name:
        return
    by_name = live.get("rt_buckets_by_name")
    if by_name is None:
        # Older saved state.json predates this field. Materialise it
        # lazily so the next poll starts populating without needing
        # a fresh run.
        by_name = live["rt_buckets_by_name"] = {}

    series = by_name.get(name)
    if series is None:
        # New transaction name. Apply the cap BEFORE allocating the
        # new entry so we never momentarily exceed the limit.
        if len(by_name) >= RT_NAMES_CAP:
            _rt_evict_least_recent_name(by_name)
        series = by_name[name] = []
    _fold_into_buckets(series, sec, dur_ms, history)


def _rt_evict_least_recent_name(by_name: dict) -> None:
    """Drop the per-name series whose most-recent bucket is oldest.

    LRU-ish: the "latest activity" timestamp of a transaction is the
    ``t`` field of its tail bucket. We evict the name with the
    smallest tail-t. Transactions that have NEVER produced a sample
    (empty list) are evicted first because their effective tail-t is
    -inf — that case is rare but happens if a name was created and
    then immediately had its only bucket trimmed by the history
    window before another sample arrived.
    """
    if not by_name:
        return
    victim = None
    victim_t = None
    for k, series in by_name.items():
        # Tail-t determines recency. An empty series wins
        # (gets evicted) immediately because there's nothing to
        # plot anyway.
        if not series:
            victim = k
            break
        t = series[-1]["t"]
        if victim_t is None or t < victim_t:
            victim = k
            victim_t = t
    if victim is not None:
        del by_name[victim]


def _update_live_tx(ex: dict) -> None:
    """Tail every vuser's drv.log since the last poll and fold new
    transaction events into ``ex['live_tx']``. Cheap — each tick only
    reads bytes the previous tick hadn't seen, so the cost is bounded
    by the *new* log volume per poll, not the total.

    Called from ``_poll_headless`` once per tick (every few seconds).
    Failures are silently swallowed: the live monitor is a courtesy,
    not the system of record. The final stage4 report re-parses the
    full logs from scratch and is authoritative.

    Correctness notes (Tier 1.4 fixes):

    * **Line-boundary cursor.** Each tick reads the bytes appended
      since the last cursor position, but a transaction-end line can
      straddle the chunk boundary if the writer hasn't flushed the
      whole line yet. We now only advance the cursor up to the
      position of the last newline in the chunk; bytes after the
      last newline are a partial line we'll see again next tick once
      the writer flushes. Without this, events on split lines were
      silently dropped from the live counter (final stage4 was fine
      because it re-parses the full file).

    * **Event-time stamping.** mdrv ``drv.log`` lines do not carry a
      wall-clock prefix (the line format is ``Action.c(N): Notify:
      Transaction "X" ended with a "Pass" status (Duration: 1.234)``
      — no timestamp), so we cannot extract the exact end time from
      the line itself. Instead we know the line was *written* between
      the previous poll for this vuser and now. We therefore
      distribute the chunk's events linearly across that interval
      rather than stamping all of them at ``now_s``. This kills the
      "burst spike at poll time" artefact in TPS — without it, a
      slow poll that drains 100 events would render as a 100-event
      spike in the rolling window followed by zeros.
    """
    live = ex.setdefault("live_tx", {
        "by_name":    {},      # {name: {count, pass, fail, last_dur, sum_dur}}
        "recent":     [],      # [(epoch_sec, name)] — TPS window
        "tps":        0.0,     # transactions/sec over the rolling window
        "tps_window_sec": LIVE_TPS_WINDOW_SEC,
        "total":      0,       # total transaction events seen so far
        "current_per_vuser": {},  # {vuser_id: last_tx_name} — "what's
                                  # running right now" hint for the UI
        # Per-group counters (Checkpoint B). Mirrors the top-level
        # ``by_name``/``recent``/``tps``/``total`` shape so the UI
        # can render one section per group from a single payload.
        # Keyed by group_id; populated lazily on first event per
        # group so single-group runs never see this field grow
        # beyond a single entry.
        "by_group":   {},
        # Response-time chart series (Phase 4a). Each bucket is
        # ``{t, count, sum_ms, max_ms, min_ms}`` for one wall-clock
        # second of transaction-end events. The UI plots avg=sum_ms/
        # count and max_ms over time; the count drives the tooltip's
        # "(N samples)" line so the user can see when the chart is
        # confident vs. statistically thin.
        "rt_buckets": [],
        # Per-transaction response-time series (Phase 4b). Same
        # bucket shape as ``rt_buckets`` but keyed by transaction
        # name so the UI picker can isolate "Login" from "Search"
        # from the noisy aggregate. Bounded to RT_NAMES_CAP names
        # via LRU-eviction in :func:`_add_rt_sample`.
        "rt_buckets_by_name": {},
        # Per-group response-time series (Checkpoint B). Same bucket
        # shape, keyed by ``group_id``. Lets the UI render one
        # coloured line per script in the live RT chart so a perf
        # engineer running 10 scripts concurrently can see at a
        # glance which one is degrading.
        "rt_buckets_by_group": {},
        "rt_history_sec": RT_BUCKET_HISTORY_SEC,
        "updated_at": "",
    })
    # Backfill on existing state — older saved state.json files may not
    # have rt_buckets yet, so we add them on the first poll after the
    # upgrade. (Otherwise the renderer KeyError'd the very first tick
    # of the first run after the patch landed.)
    if "rt_buckets" not in live:
        live["rt_buckets"]    = []
        live["rt_history_sec"] = RT_BUCKET_HISTORY_SEC
    # Same backfill logic for the per-name dict (Phase 4b). State.json
    # files written before this field existed don't carry it, but the
    # renderer reads it on every tick so we materialise an empty
    # mapping rather than a None.
    if "rt_buckets_by_name" not in live:
        live["rt_buckets_by_name"] = {}
    # Backfill the Checkpoint B per-group fields for any state.json
    # written by a pre-Checkpoint-B build that's still resuming on
    # the new code.
    if "by_group" not in live:
        live["by_group"] = {}
    if "rt_buckets_by_group" not in live:
        live["rt_buckets_by_group"] = {}
    cursors = ex.setdefault("_log_cursors", {})
    # Per-vuser timestamp of the previous poll. We need this to
    # distribute newly-discovered events across [last_poll, now]
    # instead of bunching them at now (the "spike at poll time"
    # bug — see docstring above). Initialised lazily below using
    # the run's ``started_at`` for the first poll.
    poll_times = ex.setdefault("_log_last_poll", {})

    now_s = time.time()
    cutoff = now_s - live["tps_window_sec"]
    # First-poll fallback for vusers we've never sampled before:
    # use the run's start time so the span is non-zero. ``started_at``
    # is ISO; convert via _elapsed_sec which already handles this.
    started_iso = ex.get("started_at") or ""
    run_start_s = now_s - _elapsed_sec(started_iso) if started_iso else now_s

    by_name  = live["by_name"]
    recent   = live["recent"]
    cur_by_v = live["current_per_vuser"]
    # Per-group counters (Checkpoint B). One entry per group_id seen
    # in this run; updated alongside the top-level counters so the
    # UI can render "scenario rollup" + "per-group breakdown" from
    # a single live_tx payload.
    by_group = live.setdefault("by_group", {})

    def _group_bucket(group_id: str) -> dict:
        """Return the per-group counter bucket, creating it on first
        sight. Same shape as the top-level live_tx so the renderer
        can iterate either one without special-casing."""
        b = by_group.get(group_id)
        if b is None:
            b = by_group[group_id] = {
                "by_name":    {},
                "total":      0,
                "tps":        0.0,
                "recent":     [],
            }
        return b

    # Tier 2.2: track which vusers we've already warned about
    # so we don't spam ``ex['warnings']``. Bookkeeping lives on
    # the execution dict so it survives state save / restore.
    warned_about = ex.setdefault("_log_size_warned", {})
    warnings = ex.setdefault("warnings", [])

    for v in ex.get("vusers") or []:
        vid = str(v.get("vuser_id"))
        gid = v.get("group_id") or ""
        out_dir = v.get("out_dir") or ""
        log_path = _live_tx_log_path(out_dir)
        if not log_path:
            continue
        pos = int(cursors.get(vid, 0) or 0)
        try:
            size = os.path.getsize(log_path)
        except OSError:
            continue

        # ── Log size watchdog ────────────────────────────────────
        # Fire ONCE per vuser; user-actionable advice ("flip
        # log_level to Brief") goes alongside the size so the
        # banner is self-explanatory. Note: this fires regardless
        # of whether new bytes were appended this tick — relevant
        # when a vuser's log is already over budget at startup
        # (e.g. left over from a previous run that wasn't cleaned).
        if size >= DRV_LOG_WARN_BYTES and not warned_about.get(vid):
            mb = size // (1024 * 1024)
            warnings.append({
                "kind":      "drv_log_size",
                "vuser_id":  vid,
                "size_mb":   mb,
                "log_path":  log_path,
                "issued_at": now_iso(),
                "advice":    (
                    "Driver log exceeds 100 MB. Consider rerunning "
                    "with log_level=brief, or trim the script's "
                    "lr_log_message calls. A single multi-GB log "
                    "slows live tail and may exhaust disk."
                ),
            })
            warned_about[vid] = True
        # File rotation guard — if size shrank, the file was reset
        # under us; restart from byte 0 and reset our poll-time
        # bookmark so distribution doesn't span across the rotation.
        if size < pos:
            pos = 0
            poll_times.pop(vid, None)
        if size == pos:
            continue
        try:
            with open(log_path, "rb") as fh:
                fh.seek(pos)
                chunk = fh.read(size - pos)
        except OSError:
            continue
        # Line-boundary safety: only consume up to the last complete
        # line. A chunk that ends mid-line (writer hasn't flushed the
        # rest yet) leaves bytes-past-last-newline unparsed; next
        # tick re-reads from the same cursor and now sees the full
        # line. Without this the regex silently drops a handful of
        # events per minute on busy runs.
        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            # Whole chunk was one partial line. Don't advance the
            # cursor — we'll come back next tick when more bytes
            # have flushed. (Safe: file rotation is handled above.)
            continue
        consumable = chunk[:last_nl + 1]
        cursors[vid] = pos + last_nl + 1
        try:
            text = consumable.decode("utf-8", errors="replace")
        except Exception:
            continue

        # ── Event-time distribution across the poll interval ──────
        # We don't have wall-clock timestamps on drv.log lines, so
        # we approximate: events were written at a steady rate
        # between this vuser's previous poll and now. For N events
        # we place them at fractions (i + 0.5) / N of the interval.
        # That puts a single event at the interval midpoint (more
        # accurate than "now") and N evenly-spaced events across it.
        prev_poll = float(poll_times.get(vid, 0.0))
        if prev_poll <= 0.0:
            prev_poll = run_start_s
        span = max(now_s - prev_poll, 0.0)

        matches = list(_RE_LIVE_TX_END.finditer(text))
        n_match = len(matches)

        for i, m in enumerate(matches):
            name   = m.group("name")
            status = (m.group("status") or "").lower()
            try:
                dur = float(m.group("duration"))
            except ValueError:
                dur = 0.0
            entry = by_name.setdefault(name, {
                "count": 0, "pass": 0, "fail": 0,
                "last_dur": 0.0, "sum_dur": 0.0,
            })
            entry["count"]    += 1
            entry["sum_dur"]  += dur
            entry["last_dur"]  = dur
            if status == "pass":
                entry["pass"] += 1
            else:
                entry["fail"] += 1
            # Spread events linearly across [prev_poll, now]. For
            # span == 0 (first event in a never-polled vuser with
            # no started_at) we fall back to now_s.
            if n_match > 0 and span > 0.0:
                event_t = prev_poll + span * (i + 0.5) / n_match
            else:
                event_t = now_s
            recent.append((event_t, name))
            live["total"] += 1
            cur_by_v[vid] = name
            # Per-group bookkeeping (Checkpoint B). Mirrors the
            # top-level updates above into a per-group bucket so
            # the UI can render per-script counts/TPS without any
            # extra tailing or aggregation work.
            if gid:
                gb = _group_bucket(gid)
                gentry = gb["by_name"].setdefault(name, {
                    "count": 0, "pass": 0, "fail": 0,
                    "last_dur": 0.0, "sum_dur": 0.0,
                })
                gentry["count"]   += 1
                gentry["sum_dur"] += dur
                gentry["last_dur"] = dur
                if status == "pass":
                    gentry["pass"] += 1
                else:
                    gentry["fail"] += 1
                gb["total"] += 1
                gb["recent"].append((event_t, name))
            # Fold the duration into the response-time time series —
            # the overall view, the per-transaction view, AND the
            # per-group view (Checkpoint B). The UI's RT chart
            # picker can switch between them without the backend
            # having to recompute anything.
            _add_rt_sample(live, event_t, dur, name, group_id=gid or None)

        poll_times[vid] = now_s

    # Trim the rolling TPS window — drop events older than the cutoff.
    # In-place rebuild keeps the list bounded; a long run stays cheap
    # because cleanup happens every tick rather than ad-hoc.
    if recent:
        live["recent"] = [pair for pair in recent if pair[0] >= cutoff]
    win = max(live["tps_window_sec"], 1)
    live["tps"] = round(len(live["recent"]) / win, 2)

    # Same trim + TPS recompute for every per-group bucket. Without
    # this each group's TPS would only ever go up; an idle group
    # would still show "stale" TPS forever.
    for gid_, gb in by_group.items():
        gr = gb.get("recent") or []
        if gr:
            gb["recent"] = [pair for pair in gr if pair[0] >= cutoff]
        gb["tps"] = round(len(gb.get("recent") or []) / win, 2)

    # Trim the response-time chart history. We trim every tick (not
    # just on bucket-add) so a run that goes idle for a while still
    # shows a freshly-windowed chart instead of frozen-in-time data.
    history = int(live.get("rt_history_sec") or RT_BUCKET_HISTORY_SEC)
    rt_cutoff = int(now_s) - history
    rt_buckets = live.get("rt_buckets") or []
    if rt_buckets and rt_buckets[0]["t"] < rt_cutoff:
        i = 0
        while i < len(rt_buckets) and rt_buckets[i]["t"] < rt_cutoff:
            i += 1
        del rt_buckets[:i]

    # Same head-trim for every per-transaction series. A series that
    # ends up empty (the named transaction has been silent for >
    # rt_history_sec) gets dropped from the dict entirely so the
    # picker doesn't list dead transactions as available choices.
    by_name = live.get("rt_buckets_by_name") or {}
    if by_name:
        dead: list[str] = []
        for k, series in by_name.items():
            if not series:
                continue
            if series[0]["t"] < rt_cutoff:
                i = 0
                while i < len(series) and series[i]["t"] < rt_cutoff:
                    i += 1
                del series[:i]
            if not series:
                # Trimmed away to nothing — name is no longer active.
                dead.append(k)
        for k in dead:
            del by_name[k]

    # Same head-trim for every per-group RT series (Checkpoint B).
    # Unlike per-name we do NOT drop empty groups — a group that
    # had a quiet minute and then resumes still belongs in the
    # picker for the rest of the run; the renderer treats empty
    # series as "no data yet" and just doesn't draw a line.
    rt_by_group = live.get("rt_buckets_by_group") or {}
    for k, series in rt_by_group.items():
        if not series:
            continue
        if series[0]["t"] < rt_cutoff:
            i = 0
            while i < len(series) and series[i]["t"] < rt_cutoff:
                i += 1
            del series[:i]

    live["updated_at"] = now_iso()


def _poll_headless(state: dict) -> dict:
    """Drive the headless run forward by one tick:

      * Spawn any pending vusers whose ramp-up offset has elapsed
        (per-group — each group gets its own spawn cursor).
      * Refresh exit-code for each vuser whose pid died.
      * Sample ``drv.log`` for live transaction telemetry (TPS,
        per-name counts, "what's running now" hints).
      * Once total elapsed > ``duration_sec``, kill any still-alive
        vusers (graceful end of run).
      * Once all vusers have exited, aggregate the results and mark
        the stage ``ok`` (or ``error`` if every vuser failed).

    Multi-group fan-out (Checkpoint B)
    ----------------------------------
    The spawn loop walks ``ex['groups']`` (added in :func:`_run_headless`),
    independently advancing each group's spawn cursor against its
    own schedule. The flat ``ex['vusers']`` list is rebuilt as the
    union of every group's vusers after spawning so legacy consumers
    (live tx, aggregator) still see one flat list.

    Old single-script state files (no ``groups`` key) are migrated
    on-the-fly into a synthetic 1-element groups list — see
    :func:`_migrate_legacy_execution_to_groups` — so a runner that
    started before this code landed and resumed afterwards keeps
    polling cleanly.
    """
    ex = state.get("execution") or {}
    status = ex.get("status") or "idle"
    if status not in ("running",):
        return {"execution": ex, "tail": _read_tail(ex.get("log_path") or "")}

    # On-the-fly migration for any legacy state.json that started a
    # run BEFORE Checkpoint B landed. Without this the spawn loop
    # below would see no groups[] and silently spawn nothing.
    _migrate_legacy_execution_to_groups(ex)

    duration_sec  = int(ex.get("duration_sec") or 0)
    ramp_up_sec   = int(ex.get("ramp_up_sec")  or 0)
    started_iso   = ex.get("started_at") or ""
    elapsed       = _elapsed_sec(started_iso)
    mdrv          = ex.get("mdrv")
    run_id        = ex.get("run_id")

    groups: list[dict] = ex.setdefault("groups", [])
    multi_group = len(groups) > 1

    # ── 1. Spawn any due vusers (per group) ───────────────────────────
    for gs in groups:
        sched      = gs.get("schedule") or []
        gv_planned = int(gs.get("vusers_planned") or 0)
        gv_list    = gs.setdefault("vusers", [])
        gv_spawned = len(gv_list)
        sub        = gs.get("group_id") if multi_group else None
        while gv_spawned < gv_planned and gv_spawned < len(sched):
            if elapsed < sched[gv_spawned]:
                break
            v = _spawn_one_vuser(
                mdrv=mdrv,
                usr_path=gs.get("usr_path"),
                run_id=run_id,
                vuser_id=gv_spawned + 1,
                iterations=gs.get("iterations") or None,
                group_id=gs.get("group_id"),
                script_name=gs.get("script_name"),
                group_subdir=sub,
            )
            gv_list.append(v)
            gv_spawned += 1
        gs["vusers_spawned"] = gv_spawned

    # ── 2. Poll each live pid; finalise the dead (per group) ──────────
    for gs in groups:
        gv_list = gs.get("vusers") or []
        done = 0
        for v in gv_list:
            if v.get("ended_at"):
                done += 1
                continue
            pid = v.get("pid")
            if not pid:
                v["ended_at"]  = now_iso()
                v["exit_code"] = -1
                done += 1
                continue
            p = poll_pid(pid)
            if not p["alive"]:
                v["ended_at"]  = now_iso()
                v["exit_code"] = p["exit_code"]
                done += 1
        gs["vusers_done"] = done

    # ── 3. Refresh the flat union views (legacy consumers) ────────────
    flat_vusers = [v for gs in groups for v in (gs.get("vusers") or [])]
    flat_planned = sum(int(gs.get("vusers_planned") or 0) for gs in groups)
    flat_spawned = sum(int(gs.get("vusers_spawned") or 0) for gs in groups)
    flat_done    = sum(int(gs.get("vusers_done")    or 0) for gs in groups)
    ex["vusers"]         = flat_vusers
    ex["vusers_planned"] = flat_planned
    ex["vusers_spawned"] = flat_spawned
    ex["vusers_done"]    = flat_done

    # Below code uses these aliases — keep them so the rest of the
    # function is identical to the pre-Checkpoint-B body.
    vusers_list  = flat_vusers
    vusers_total = flat_planned
    spawned = flat_spawned
    done    = flat_done

    # ── 2b. Live transaction telemetry ────────────────────────────────
    # Tail each vuser's drv.log for new "Transaction X ended..." events
    # so the UI can show running per-tx counts + a rolling TPS number.
    # Wrapped in a try/except: a parse failure here must NEVER take
    # down the run-supervision loop. Worst case the live panel goes
    # stale until the next tick; the final report still computes the
    # authoritative numbers from the same logs at run end.
    try:
        _update_live_tx(ex)
    except Exception:
        pass

    # ── 3. Duration cap: kill survivors when the budget is up ─────────
    #
    # Semantics (LR Controller convention, 2026-06-15 fix):
    #   ``duration_sec`` is the **total wall-clock window** for the
    #   scenario: vusers ramp up over ``ramp_up_sec`` and the WHOLE run
    #   ends at ``duration_sec``. Steady-state load runs from
    #   ``ramp_up_sec`` until ``duration_sec``. This matches what the
    #   user types into the form: "schedule 60s" → run ends at 60s.
    #
    # Previously we used ``ramp_up_sec + duration_sec`` (so duration
    # was treated as steady-state-only). Users found that confusing —
    # "I scheduled 60s but it ran 73s". Now we honour the typed value
    # as the total cap. ``ramp_up_sec`` is bounded by the form to be
    # smaller than ``duration_sec``, so the steady-state window is
    # always non-negative.
    duration_cap = duration_sec if duration_sec > 0 else 0
    if duration_cap > 0 and elapsed > duration_cap:
        for v in vusers_list:
            if v.get("ended_at"):
                continue
            kill_pid(v.get("pid"))
            v["ended_at"]  = now_iso()
            v["exit_code"] = v.get("exit_code") if v.get("exit_code") is not None else 0
            v["killed_by"] = "duration_reached"
            done += 1
        ex["vusers_done"] = done
        # Per-group counts must stay consistent with the flat
        # ``done`` we just bumped — recomputing from each group's
        # vuser list catches every vuser the kill loop just touched
        # (including ones across multiple groups).
        for gs in groups:
            gs["vusers_done"] = sum(
                1 for v in (gs.get("vusers") or [])
                if v.get("ended_at")
            )

    # ── 4. Hard wall-clock guard ──────────────────────────────────────
    if elapsed > EXECUTE_MAX_WALLCLOCK_SEC:
        for v in vusers_list:
            if not v.get("ended_at"):
                kill_pid(v.get("pid"))
                v["ended_at"]  = now_iso()
                v["killed_by"] = "max_wallclock"
        # Same per-group sync as the duration-cap branch — without
        # this the wallclock-cancel run would leave each group's
        # vusers_done count stuck at its pre-kill value, which the
        # UI's per-group progress bar would still render as "live".
        for gs in groups:
            gs["vusers_done"] = sum(
                1 for v in (gs.get("vusers") or [])
                if v.get("ended_at")
            )
        ex["vusers_done"] = sum(int(gs.get("vusers_done") or 0)
                                for gs in groups)
        ex["status"]    = "cancelled"
        ex["ended_at"]  = now_iso()
        ex["exit_code"] = -1
        mark_stage(state, "execute", "error",
                   f"Headless execution cancelled after {elapsed:.0f}s "
                   f"wall-clock (EXECUTE_MAX_WALLCLOCK_SEC).")
        state["execution"] = ex
        return {"execution": ex, "tail": ""}

    # ── 5. Finished? Aggregate and mark stage ─────────────────────────
    all_spawned = spawned >= vusers_total
    all_done    = done >= vusers_total
    if all_spawned and all_done:
        ex["ended_at"] = now_iso()
        summary = _aggregate_headless_results(ex)
        ex["summary"]  = summary
        ex["exit_code"] = 0 if summary["error_vusers"] == 0 else 1

        # Persist the summary to a JSON file so the report stage can
        # consume it without re-walking the per-vuser logs.
        try:
            results_dir = ex.get("results_dir") or ""
            if results_dir:
                with open(os.path.join(results_dir, "summary.json"), "w",
                          encoding="utf-8") as fh:
                    json.dump(summary, fh, indent=2)
                ex["summary_path"] = os.path.join(results_dir, "summary.json")
        except Exception:
            pass

        if summary["error_vusers"] == 0:
            ex["status"] = "finished"
            mark_stage(state, "execute", "ok",
                       f"Headless run finished. {summary['ok_vusers']}/"
                       f"{vusers_total} vusers OK, "
                       f"{summary['total_errors']} error(s) total, "
                       f"avg elapsed {summary['avg_elapsed_sec']:.1f}s.")
        else:
            ex["status"] = "failed"
            mark_stage(state, "execute", "error",
                       f"Headless run finished with "
                       f"{summary['error_vusers']}/{vusers_total} "
                       f"failing vuser(s). Total errors: "
                       f"{summary['total_errors']}. See per-vuser logs "
                       f"under {ex.get('results_dir')}.")
        state["execution"] = ex
        return {"execution": ex, "tail": ""}

    # Still running — bump the running message so the UI shows progress.
    ex["progress_msg"] = (f"{spawned}/{vusers_total} vusers spawned, "
                          f"{done}/{spawned} finished, "
                          f"elapsed {int(elapsed)}s.")
    state["execution"] = ex
    return {"execution": ex, "tail": ""}


def _cancel_headless(state: dict) -> dict:
    """Kill all live vusers across every group and mark the run
    cancelled. Re-syncs per-group ``vusers_done`` counts so the UI's
    per-group progress widgets jump straight to "all done" instead
    of waiting for the next poll."""
    ex = state.get("execution") or {}
    if ex.get("status") != "running":
        return {"ok": True, "message": "No execution in flight."}
    _migrate_legacy_execution_to_groups(ex)
    killed = 0
    for v in ex.get("vusers") or []:
        if v.get("ended_at"):
            continue
        if v.get("pid"):
            kill_pid(v["pid"])
            killed += 1
        v["ended_at"]  = now_iso()
        v["exit_code"] = -1
        v["killed_by"] = "user_cancel"
    # Per-group count sync — same idea as the duration-cap and
    # wallclock-guard branches in :func:`_poll_headless`. Without
    # this each group's progress card would still show its pre-
    # cancel "vusers running" number until the next /lrr/state poll.
    groups = ex.get("groups") or []
    for gs in groups:
        gs["vusers_done"] = sum(
            1 for v in (gs.get("vusers") or []) if v.get("ended_at")
        )
    if groups:
        ex["vusers_done"] = sum(int(gs.get("vusers_done") or 0)
                                for gs in groups)
    ex["status"]    = "cancelled"
    ex["ended_at"]  = now_iso()
    ex["exit_code"] = -1
    state["execution"] = ex
    mark_stage(state, "execute", "error",
               f"Headless execution cancelled by user ({killed} vuser(s) "
               f"killed).")
    return {"ok": True, "message": f"Cancelled. {killed} vuser(s) killed."}


# ── Headless results aggregator ────────────────────────────────────────────

# Error patterns. We have to recognise both LR formats:
#   1. Dash-code: ``Action.c(42): Error -27728: Step timeout...``
#   2. MsgId form: ``... [MsgId: MERR-19890]`` — which is what fires
#      for "Unresolved symbol" / "C interpreter run time error" silent
#      crashes.
# Without (2), exit-code-0 silent crashes go undetected and the run
# falsely reports "X/X vusers OK".
_RE_ERROR_WITH_CODE = re.compile(
    r"(?:Action(?:_\w+)?\.c|vuser_init\.c|vuser_end\.c)"
    r"\((?P<line>\d+)\):\s+"
    r"(?:Error|error)\s+-(?P<code>\d+):\s+(?P<text>.+)",
)
_RE_ERROR_MERR = re.compile(
    r"\[MsgId:\s+M(?:ERR)-\d+\]",
    re.IGNORECASE,
)
_RE_GENERIC_ERROR = re.compile(r"^(?:Error|ERROR):\s+.+$")
_RE_SILENT_CRASH = re.compile(
    r"(?:Unresolved\s+symbol|C\s+interpreter\s+run\s+time\s+error"
    r"|fatal\s+error|License.*(?:failed|missing|invalid))",
    re.IGNORECASE,
)

# Same filename family as stage4_report._LOG_FILENAMES. We scan all of
# these for errors so a script-level crash logged only to drv.log
# doesn't go unnoticed because we happened to look at stdout.
_LOG_FILENAMES = (
    "mdrv.stdout.log", "drv.log", "output.txt", "mdrv.log", "vugen.log",
)


def _all_log_paths(log_path: str) -> list[str]:
    """Resolve ``log_path``'s containing dir and return every existing
    mdrv-family log file under it. Used for error counting + the
    launch-failure heuristic."""
    paths: list[str] = []
    if log_path and os.path.isfile(log_path):
        paths.append(log_path)
    out_dir = os.path.dirname(log_path) if log_path else ""
    if out_dir and os.path.isdir(out_dir):
        for name in _LOG_FILENAMES:
            p = os.path.join(out_dir, name)
            if os.path.isfile(p) and p not in paths:
                paths.append(p)
    return paths


def _count_errors_in_log(log_path: str) -> int:
    """Scan a vuser's full log family for error lines. Lightweight —
    we only need a count for the summary; the full error rows live on
    disk."""
    n = 0
    for p in _all_log_paths(log_path):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.rstrip()
                    if (_RE_ERROR_WITH_CODE.search(line)
                            or _RE_ERROR_MERR.search(line)
                            or _RE_SILENT_CRASH.search(line)
                            or _RE_GENERIC_ERROR.match(line)):
                        n += 1
        except OSError:
            pass
    return n


def _aggregate_one_vuser_set(vusers: list[dict]) -> dict:
    """Compute the run-summary block for a list of vusers. Extracted
    from :func:`_aggregate_headless_results` so the same logic
    drives both the scenario-wide rollup and each per-group
    breakdown without duplication.

    Returns ``{ok_vusers, error_vusers, total_errors,
    elapsed_per_vuser_sec, avg/min/max_elapsed_sec}``."""
    ok_vusers    = 0
    error_vusers = 0
    total_errors = 0
    elapsed_list: list[float] = []
    for v in vusers:
        elapsed = _elapsed_sec_between(v.get("started_at"),
                                       v.get("ended_at"))
        if elapsed > 0:
            elapsed_list.append(elapsed)
        errs = _count_errors_in_log(v.get("log_path") or "")
        total_errors += errs
        if v.get("exit_code") == 0 and errs == 0:
            ok_vusers += 1
        else:
            error_vusers += 1
    return {
        "ok_vusers":             ok_vusers,
        "error_vusers":          error_vusers,
        "total_errors":          total_errors,
        "elapsed_per_vuser_sec": [round(x, 2) for x in elapsed_list],
        "avg_elapsed_sec":       round(sum(elapsed_list) / len(elapsed_list), 2)
                                 if elapsed_list else 0.0,
        "max_elapsed_sec":       round(max(elapsed_list), 2)
                                 if elapsed_list else 0.0,
        "min_elapsed_sec":       round(min(elapsed_list), 2)
                                 if elapsed_list else 0.0,
    }


def _aggregate_headless_results(ex: dict) -> dict:
    """Walk per-vuser logs and produce a JSON-friendly run summary.

    Shape (Checkpoint B — backwards-compatible additions marked NEW)::

        {
            "run_id":           str,
            "vusers_planned":   int,
            "vusers_spawned":   int,
            "vusers_done":      int,
            "ok_vusers":        int,   # exit_code == 0 AND no error lines
            "error_vusers":     int,
            "total_errors":     int,
            "elapsed_per_vuser_sec": [float, ...],
            "avg_elapsed_sec":  float,
            "max_elapsed_sec":  float,
            "min_elapsed_sec":  float,

            # NEW (Checkpoint B): per-group breakdown.
            "groups": [
                {
                    "group_id":       str,
                    "script_id":      str,
                    "script_name":    str,
                    "vusers_planned": int,
                    "vusers_spawned": int,
                    "vusers_done":    int,
                    "ok_vusers":      int,
                    "error_vusers":   int,
                    "total_errors":   int,
                    "avg_elapsed_sec": float,
                    "max_elapsed_sec": float,
                    "min_elapsed_sec": float,
                },
                ...
            ],
        }

    The top-level numbers (ok_vusers, error_vusers, total_errors,
    elapsed_*) match the *scenario rollup* across every group, so
    legacy single-script code paths reading the flat shape get the
    same numbers they always did. Single-group runs produce
    ``groups[0]`` whose numbers exactly equal the top-level —
    consumers that don't care about per-group can keep ignoring
    this field.
    """
    vusers_list = ex.get("vusers") or []
    overall = _aggregate_one_vuser_set(vusers_list)

    # Per-group breakdown. ``ex['groups']`` is the source of truth
    # (each group carries its own vusers list); we walk it and call
    # the same aggregator on each group's vuser slice.
    group_blocks: list[dict] = []
    for gs in ex.get("groups") or []:
        gv = gs.get("vusers") or []
        block = _aggregate_one_vuser_set(gv)
        block["group_id"]       = gs.get("group_id")
        block["script_id"]      = gs.get("script_id")
        block["script_name"]    = gs.get("script_name")
        block["vusers_planned"] = int(gs.get("vusers_planned") or 0)
        block["vusers_spawned"] = int(gs.get("vusers_spawned")
                                      or len(gv))
        block["vusers_done"]    = int(gs.get("vusers_done") or 0)
        group_blocks.append(block)

    return {
        "run_id":                 ex.get("run_id"),
        "vusers_planned":         int(ex.get("vusers_planned") or 0),
        "vusers_spawned":         int(ex.get("vusers_spawned") or 0),
        "vusers_done":            int(ex.get("vusers_done") or 0),
        "ok_vusers":              overall["ok_vusers"],
        "error_vusers":           overall["error_vusers"],
        "total_errors":           overall["total_errors"],
        "elapsed_per_vuser_sec":  overall["elapsed_per_vuser_sec"],
        "avg_elapsed_sec":        overall["avg_elapsed_sec"],
        "max_elapsed_sec":        overall["max_elapsed_sec"],
        "min_elapsed_sec":        overall["min_elapsed_sec"],
        "groups":                 group_blocks,
    }


def _elapsed_sec_between(started_iso: Optional[str],
                        ended_iso:   Optional[str]) -> float:
    """Seconds between two ISO timestamps. Returns 0.0 on missing/bad."""
    if not started_iso or not ended_iso:
        return 0.0
    try:
        from datetime import datetime
        s = datetime.fromisoformat(started_iso)
        e = datetime.fromisoformat(ended_iso)
        return max(0.0, (e - s).total_seconds())
    except Exception:
        return 0.0


# ── Wlrun backend (opt-in) ─────────────────────────────────────────────────

def _build_wlrun_command(wlrun: str, lrs_path: str, run_id: str,
                        results_dir: str) -> list[str]:
    """Compose the headless Wlrun.exe invocation."""
    return [
        wlrun,
        "-TestPath",       lrs_path,
        "-ResultName",     run_id,
        "-ResultLocation", results_dir,
        "-Run",
        "-InvokeAnalysis", "False",
        "-ExitOnFinish",   "1",
    ]


def _expected_lrr_path(results_dir: str, run_id: str) -> str:
    return os.path.join(results_dir, f"{run_id}.lrr")


def _run_wlrun(state: dict) -> dict:
    """Opt-in: launch Wlrun.exe against a Controller-saved .lrs.
    Refuses if the .lrs is still a seed file."""
    ensure_lr_runner_dirs()
    ok, msg = _preconditions(state)
    if not ok:
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    if not os.path.isfile(LR_RUNNER_SCENARIO_LRS):
        msg = "scenario.lrs missing — re-run Stage 1 to regenerate."
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    if is_seed_lrs(LR_RUNNER_SCENARIO_LRS):
        msg = (
            "Wlrun mode requires a Controller-saved .lrs but the file "
            "is still a SEED. To run headless without this manual step "
            "switch back to the default execution_mode='headless'. "
            "Otherwise:\n"
            "  1. Open LoadRunner Controller (Wlrun.exe).\n"
            f"  2. File -> Open -> {LR_RUNNER_SCENARIO_LRS}\n"
            "  3. File -> Save.\n"
            "  4. Re-click Execute."
        )
        mark_stage(state, "execute", "blocked", msg)
        state["execution"] = {
            "mode":            "wlrun",
            "status":          "blocked",
            "ended_at":        now_iso(),
            "blocked_reason":  "seed_lrs",
            "lrs_path":        LR_RUNNER_SCENARIO_LRS,
        }
        return {"ok": False, "blocked": True, "reason": "seed_lrs",
                "message": msg, "lrs_path": LR_RUNNER_SCENARIO_LRS}

    lr = state.get("lr_install") or {}
    wlrun = lr.get("wlrun")
    if not wlrun or not os.path.isfile(wlrun):
        msg = (f"Wlrun.exe not found at the detected location "
               f"({wlrun!r}). Re-run Prepare to refresh LR install info.")
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}

    sc = state.get("scenario") or {}
    results_dir = sc.get("results_dir")
    if not results_dir:
        msg = ("Scenario state has no results_dir — re-run Stage 1.")
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg}
    os.makedirs(results_dir, exist_ok=True)

    run_id = time.strftime("run_%Y%m%d_%H%M%S", time.gmtime())
    log_path = os.path.join(LR_RUNNER_RUN_LOG_DIR, f"{run_id}.log")
    cmd = _build_wlrun_command(wlrun, LR_RUNNER_SCENARIO_LRS, run_id, results_dir)

    pid, err = spawn_background(cmd, cwd=results_dir, log_path=log_path)
    if pid is None:
        msg = f"Could not launch Wlrun.exe: {err}"
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg, "log_path": log_path}

    time.sleep(LAUNCH_GRACE_SEC)
    p = poll_pid(pid)
    if not p["alive"]:
        tail = _read_tail(log_path)
        ended_at = now_iso()
        state["execution"] = {
            "mode":        "wlrun",
            "run_id":      run_id,
            "pid":         pid,
            "started_at":  ended_at,
            "ended_at":    ended_at,
            "exit_code":   p["exit_code"],
            "log_path":    log_path,
            "results_dir": results_dir,
            "lrr_path":    None,
            "status":      "failed",
            "tail_offset": os.path.getsize(log_path) if os.path.isfile(log_path) else 0,
        }
        msg = (f"Wlrun.exe exited immediately (code {p['exit_code']}). "
               f"Common causes: invalid .lrs, missing license, missing "
               f"load generator. Tail of log:\n{tail[-600:]}")
        mark_stage(state, "execute", "error", msg)
        return {"ok": False, "message": msg, "log_path": log_path,
                "exit_code": p["exit_code"]}

    state["execution"] = {
        "mode":        "wlrun",
        "run_id":      run_id,
        "pid":         pid,
        "started_at":  now_iso(),
        "ended_at":    None,
        "exit_code":   None,
        "log_path":    log_path,
        "results_dir": results_dir,
        "lrr_path":    _expected_lrr_path(results_dir, run_id),
        "status":      "running",
        "tail_offset": 0,
    }
    msg = (f"Wlrun execution started (run_id={run_id}, pid={pid}).")
    mark_stage(state, "execute", "running", msg)
    return {"ok": True, "running": True, "message": msg,
            "run_id": run_id, "pid": pid, "log_path": log_path}


def _poll_wlrun(state: dict) -> dict:
    ex = state.get("execution") or {}
    status = ex.get("status") or "idle"
    pid = ex.get("pid")
    log_path = ex.get("log_path") or ""
    results_dir = ex.get("results_dir") or ""
    lrr_path = ex.get("lrr_path") or ""
    run_id = ex.get("run_id")

    if status not in ("running",):
        return {"execution": ex, "tail": _read_tail(log_path)}

    p = poll_pid(pid)
    if p["alive"]:
        age = _elapsed_sec(ex.get("started_at") or "")
        if age > EXECUTE_MAX_WALLCLOCK_SEC:
            kill_pid(pid)
            ex["status"]    = "cancelled"
            ex["ended_at"]  = now_iso()
            ex["exit_code"] = -1
            mark_stage(state, "execute", "error",
                       f"Cancelled after {age:.0f}s wall-clock.")
            state["execution"] = ex
        return {"execution": ex, "tail": _read_tail(log_path)}

    ex["ended_at"]  = now_iso()
    ex["exit_code"] = p["exit_code"]

    found_lrr = lrr_path if (lrr_path and os.path.isfile(lrr_path)) else None
    if not found_lrr and results_dir and os.path.isdir(results_dir):
        candidates = []
        for name in os.listdir(results_dir):
            if name.lower().endswith(".lrr"):
                full = os.path.join(results_dir, name)
                candidates.append((os.path.getmtime(full), full))
        if candidates:
            candidates.sort(reverse=True)
            found_lrr = candidates[0][1]
            ex["lrr_path"] = found_lrr

    # Tier 5.4: Wlrun.exe can exit 0 even when the run was effectively
    # a no-op — license popup dismissed mid-run, no vusers actually
    # spawned, all transactions aborted in the first second. The
    # legacy gate (``exit_code == 0 and found_lrr``) treated that
    # silent-failure case as success and the user got a green tick
    # over a 0-transaction report.
    #
    # We now require:
    #
    #   * exit_code == 0                              (Wlrun's own signal)
    #   * the .lrr file exists                        (analysis input)
    #   * the .lrr is at least ``_LRR_MIN_OK_BYTES``  (sanity check)
    #
    # An ``.lrr`` file under ~4 KB has only the analysis-tool header —
    # no transaction data — and is the canonical fingerprint of a
    # crashed/aborted run. We surface that as ``softfail`` so the
    # report still runs (it'll show 0 transactions, which is what we
    # want the user to see) but the agent verdict knows to weigh it
    # the same as a hard failure.
    lrr_bytes = 0
    if found_lrr:
        try:
            lrr_bytes = os.path.getsize(found_lrr)
        except OSError:
            lrr_bytes = 0
    ex["lrr_bytes"] = lrr_bytes

    suspicious_lrr = bool(found_lrr) and lrr_bytes < _LRR_MIN_OK_BYTES

    if p["exit_code"] == 0 and found_lrr and not suspicious_lrr:
        ex["status"] = "finished"
        mark_stage(state, "execute", "ok",
                   f"Run {run_id} finished (exit 0). Results: {found_lrr} "
                   f"({lrr_bytes:,} bytes)")
    elif p["exit_code"] == 0 and found_lrr and suspicious_lrr:
        # Wlrun says ok but the .lrr is suspicious. Don't lie — call
        # it a softfail and surface the size so the user can decide.
        ex["status"] = "failed"
        ex["softfail_kind"] = "wlrun_empty_lrr"
        tail = _read_tail(log_path)[-600:]
        mark_stage(state, "execute", "error",
                   f"Run {run_id} reported exit 0 but the .lrr is only "
                   f"{lrr_bytes:,} bytes (< {_LRR_MIN_OK_BYTES:,}). "
                   f"This usually means Wlrun closed before any vusers "
                   f"produced transaction data — check the Controller "
                   f"log for license dialogs or load-generator failures. "
                   f"Tail of log:\n{tail}")
    else:
        ex["status"] = "failed"
        tail = _read_tail(log_path)[-600:]
        mark_stage(state, "execute", "error",
                   f"Run {run_id} ended without producing a .lrr "
                   f"(exit code {p['exit_code']}). Tail of log:\n{tail}")
    state["execution"] = ex
    return {"execution": ex, "tail": _read_tail(log_path)}


def _cancel_wlrun(state: dict) -> dict:
    ex = state.get("execution") or {}
    pid = ex.get("pid")
    if ex.get("status") != "running":
        return {"ok": True, "message": "No execution in flight."}
    k = kill_pid(pid)
    ex["ended_at"]  = now_iso()
    ex["exit_code"] = -1
    ex["status"]    = "cancelled"
    state["execution"] = ex
    mark_stage(state, "execute", "error",
               f"Execution cancelled by user. {k.get('message', '')}")
    return {"ok": True, "message": f"Cancelled. {k.get('message', '')}"}


# ── Top-level dispatchers ──────────────────────────────────────────────────

def run(state: dict) -> dict:
    """Dispatch to the configured backend. Default = headless."""
    mode = _pick_mode(state)
    if mode == "wlrun":
        return _run_wlrun(state)
    return _run_headless(state)


def poll(state: dict) -> dict:
    """Poll the active backend. Looks at state['execution']['mode'] —
    falls back to the configured mode if a previous poll lost that
    breadcrumb."""
    ex = state.get("execution") or {}
    mode = ex.get("mode") or _pick_mode(state)
    if mode == "wlrun":
        return _poll_wlrun(state)
    return _poll_headless(state)


def cancel(state: dict) -> dict:
    """Cancel the active backend."""
    ex = state.get("execution") or {}
    mode = ex.get("mode") or _pick_mode(state)
    if mode == "wlrun":
        return _cancel_wlrun(state)
    return _cancel_headless(state)


# ── Server-side supervisor thread ──────────────────────────────────────────
#
# Originally the headless run advanced ONLY when the UI sent an HTTP
# poll to ``/lrr/execute_status``. That meant:
#
#   * If the user backgrounded/minimised the browser tab, our JS
#     polling loop pauses (visibility guard) and the supervisor goes
#     idle. The duration cap can't fire because ``_poll_headless``
#     never runs. Vusers keep producing transactions for as long as
#     it takes the user to come back to the tab.
#   * Live ``ex.live_tx`` updates also stop, so the UI's elapsed timer
#     and per-tx counts diverge from reality.
#
# Fix: spawn a Python daemon thread when ``_run_headless`` starts a
# run and let it call ``_poll_headless`` every ~1 s. The thread takes
# the shared ``LR_STATE_LOCK`` so it doesn't race with concurrent HTTP
# handlers (which themselves wrap mutations in the same lock — see
# handlers.py). The thread exits when the run is no longer running OR
# a different run_id appears in state (a new run started, or the user
# pressed Reset).
#
# Polls are 1 s apart in the duration window's hot zone (within 30 s
# of the cap) and 2 s otherwise — keeps idle CPU low while still
# guaranteeing the cap fires within ~1 s of duration_sec elapsing.
_SUPERVISOR_THREADS: dict[str, threading.Thread] = {}
_SUPERVISOR_LOCK = threading.Lock()


def _start_supervisor_thread(run_id: str) -> None:
    """Spawn the daemon supervisor thread for ``run_id`` if one isn't
    already alive. Idempotent — calling twice for the same run_id is
    a no-op so the recovery path (server restart re-bootstrapping the
    supervisor for an in-flight run) doesn't double up."""
    if not run_id:
        return
    with _SUPERVISOR_LOCK:
        existing = _SUPERVISOR_THREADS.get(run_id)
        if existing is not None and existing.is_alive():
            return
        th = threading.Thread(
            target=_supervisor_loop,
            args=(run_id,),
            name=f"lr_runner_supervisor_{run_id}",
            daemon=True,
        )
        _SUPERVISOR_THREADS[run_id] = th
        th.start()


def _supervisor_loop(run_id: str) -> None:
    """Long-poll the run until it finishes or the run_id changes.

    Each iteration:
      1. Acquire LR_STATE_LOCK (shared with HTTP handlers).
      2. Load the latest state from disk.
      3. If the in-flight run is still ours and still running, advance
         it via ``_poll_headless`` and persist.
      4. Release the lock and sleep before the next tick.

    The disk re-read on every tick means we don't have to thread state
    around — the lock guarantees we see whatever the most recent
    writer (us OR an HTTP handler) saved.
    """
    # Bound the supervisor's lifetime so a runaway thread can't outlive
    # the process we expect. The hard wall-clock cap inside
    # ``_poll_headless`` already kills survivors at
    # EXECUTE_MAX_WALLCLOCK_SEC, but we belt-and-brace cap the loop
    # itself at the same horizon so a stuck poll path can't loop
    # forever. Add a 60 s grace window so the final aggregation pass
    # has time to land before the supervisor self-terminates.
    sup_started = time.time()
    sup_deadline = sup_started + EXECUTE_MAX_WALLCLOCK_SEC + 60
    while time.time() < sup_deadline:
        try:
            with LR_STATE_LOCK:
                state = load_state()
                ex = (state.get("execution") or {})
                cur_run = ex.get("run_id")
                cur_mode = (ex.get("mode") or "headless").lower()
                cur_status = ex.get("status") or "idle"
                if cur_run != run_id:
                    return
                if cur_mode != "headless":
                    return
                if cur_status != "running":
                    return
                _poll_headless(state)
                save_state(state)
                # Cheap pre-sleep peek: if the poll JUST flipped the
                # run to a terminal status, exit immediately rather
                # than sleeping one more tick for nothing.
                ex2 = state.get("execution") or {}
                if (ex2.get("status") or "running") != "running":
                    return
        except Exception:
            # Never let a bad poll take down the supervisor — the JS
            # poll path can still pick up the slack and a transient
            # disk error (e.g. AV scanning state.json) will resolve
            # itself by the next tick.
            pass
        time.sleep(1.0)

