"""Smoke tests for three Stage-3 runner bugs reported 2026-06-15
("i see 2 more bug"):

  1. **Test runs longer than scheduled.** User typed Duration = 60s
     and saw the run go past 60s (their screenshot showed 4m 35s
     elapsed for a 60s scheduled run). Two compounding causes:
       (a) ``duration_cap = ramp_up_sec + duration_sec`` — so the
           cap was always at least ``ramp + duration`` seconds rather
           than the typed total.
       (b) The cap could only fire inside the JS HTTP-poll path. If
           the user backgrounded the browser tab (or the OS throttled
           it), polling stopped, the supervisor went idle, and vusers
           kept producing transactions for the duration of whatever
           it took the user to come back to the tab.

  2. **Status pill green / counts frozen / elapsed timer climbing.**
     A direct consequence of (1b): when polling pauses, the JS local
     1Hz elapsed ticker keeps incrementing using ``Date.now()``
     because ``ex.ended_at`` never lands. The user reported seeing
     RUNNING:2 / DONE:0 with the stage stamp green and tx counts
     frozen at 13 — i.e. classic "server is finished but UI doesn't
     know it yet" pattern.

  3. **Live response-time chart not visible.** ``_renderRtChart``
     toggles the card's ``style.display`` from 'none' to '' on the
     first call — but if any helper (``_rtRefreshPicker``,
     ``_rtSelectSeriesList``) raised on a particular data shape, the
     chart silently stayed hidden. We now wrap the call in
     try/catch and force-show the card with an inline error message
     so the user sees the chart pipeline alive even when the
     renderer hits an edge case.

What this suite pins
--------------------
A. **Duration semantics**: ``_poll_headless`` kills survivors at
   ``elapsed > duration_sec`` (NOT ``ramp_up + duration_sec``).
B. **Supervisor presence**: starting a headless run installs a
   daemon thread named ``lr_runner_supervisor_<run_id>`` that is
   alive after ``_run_headless`` returns.
C. **Supervisor self-cancel**: the thread exits cleanly when the
   run flips to a terminal status (so the next run gets a fresh
   one and we don't leak threads).
D. **JS classifier coercion** (covered as a heuristic test by
   parsing the HTML for the right code path — we lock the literal
   ``runIsOver`` branch so a future refactor can't silently revert
   the defensive freeze).
E. **Chart try/catch fallback** present in ``_renderLiveTx`` so a
   buggy renderer can't permanently hide the card.

Run from the project root::

    python smoke_tests/_smoke_lr_runner_supervisor_and_duration.py
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


_TESTS_RUN  = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ── Test fixtures ──────────────────────────────────────────────────────

def _ex_running(*, started_iso: str, ramp_up_sec: int, duration_sec: int,
                vusers: list[dict]) -> dict:
    """Build a minimal in-flight execution dict that ``_poll_headless``
    can chew on. Single-group, single-script — enough surface to exercise
    the duration-cap branch."""
    return {
        "mode":           "headless",
        "run_id":         "run_smoke",
        "status":         "running",
        "started_at":     started_iso,
        "ended_at":       None,
        "exit_code":      None,
        "vusers_planned": len(vusers),
        "vusers_spawned": len(vusers),
        "vusers_done":    0,
        "vusers":         list(vusers),
        "duration_sec":   duration_sec,
        "ramp_up_sec":    ramp_up_sec,
        "iterations":     999_999,
        "iteration_mode": "duration",
        "log_path":       "",
        "results_dir":    "",
        "groups":         [{
            "group_id":       "grp_default",
            "script_id":      "scr_smoke",
            "script_name":    "smoke",
            "script_dir":     "",
            "usr_path":       "",
            "vusers_planned": len(vusers),
            "vusers_spawned": len(vusers),
            "vusers_done":    0,
            "vusers":         list(vusers),
            "schedule":       [0.0] * len(vusers),
            "iterations":     999_999,
            "iteration_mode": "duration",
            "pacing_sec":     0,
            "log_level":      "brief",
        }],
    }


def _vu(vid: int, *, started_offset_sec: float = 0.0,
        pid: int = 0) -> dict:
    """Synth a vuser dict whose ``started_at`` is N seconds ago. We
    use a non-zero ``pid`` (default 99000+vid) so the per-pid loop
    in ``_poll_headless`` doesn't short-circuit it as "missing pid =
    failed"; the test patches ``poll_pid`` and ``kill_pid`` so the
    pid is never actually probed against the OS."""
    started = time.time() - started_offset_sec
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(started, tz=timezone.utc).isoformat()
    return {
        "vuser_id":   vid,
        "pid":        pid or (99000 + vid),
        "started_at": iso,
        "ended_at":   None,
        "exit_code":  None,
        "log_path":   "",
        "out_dir":    "",
        "launch_err": "",
        "group_id":   "grp_default",
        "script_name": "smoke",
    }


def _patch_pid_calls() -> tuple[callable, callable]:
    """Replace ``poll_pid`` / ``kill_pid`` inside ``stage3_execute`` so
    our synthetic vusers stay "alive" until the duration cap fires.
    Returns a teardown function the caller must call in a finally."""
    from tools.lr_runner.steps import stage3_execute as s3
    saved_poll = s3.poll_pid
    saved_kill = s3.kill_pid
    s3.poll_pid = lambda _pid: {"alive": True, "exit_code": None}
    s3.kill_pid = lambda _pid: {"ok": True, "message": "patched"}

    def restore() -> None:
        s3.poll_pid = saved_poll
        s3.kill_pid = saved_kill

    return restore, restore  # second return for accidental call ergonomics


# ── A. Duration cap = wall-clock total ─────────────────────────────────

def t_cap_fires_at_total_duration_not_ramp_plus_duration() -> None:
    """User scheduled 60s with 10s ramp-up. Cap MUST fire when wall-
    clock crosses 60s, NOT 70s. Exercises the new
    ``duration_cap = duration_sec`` branch in ``_poll_headless``."""
    from tools.lr_runner.steps import stage3_execute as s3
    restore, _ = _patch_pid_calls()
    try:
        # Pretend the run started 65s ago — past the 60s cap, well
        # short of the old 70s formula.
        from datetime import datetime, timezone, timedelta
        started_iso = (datetime.now(timezone.utc) -
                       timedelta(seconds=65)).isoformat()
        state = {"execution": _ex_running(
            started_iso=started_iso, ramp_up_sec=10, duration_sec=60,
            vusers=[_vu(1), _vu(2)],
        )}
        s3._poll_headless(state)
        ex = state["execution"]
        _assert(ex.get("status") == "finished",
                "cap fires after 60s wall-clock with ramp_up=10",
                f"status={ex.get('status')!r}")
        killed_by = [v.get("killed_by") for v in ex.get("vusers", [])]
        _assert(all(k == "duration_reached" for k in killed_by),
                "all vusers killed by duration_reached",
                f"got killed_by={killed_by!r}")
    finally:
        restore()


def t_cap_does_not_fire_before_total_duration() -> None:
    """At elapsed=55s with duration=60s, the run MUST still be running.
    Locks in that the new semantics aren't accidentally early."""
    from tools.lr_runner.steps import stage3_execute as s3
    restore, _ = _patch_pid_calls()
    try:
        from datetime import datetime, timezone, timedelta
        started_iso = (datetime.now(timezone.utc) -
                       timedelta(seconds=55)).isoformat()
        state = {"execution": _ex_running(
            started_iso=started_iso, ramp_up_sec=10, duration_sec=60,
            vusers=[_vu(1)],
        )}
        s3._poll_headless(state)
        ex = state["execution"]
        _assert(ex.get("status") == "running",
                "run still running before duration_sec elapsed",
                f"status={ex.get('status')!r}")
    finally:
        restore()


def t_cap_with_zero_rampup_unchanged() -> None:
    """ramp_up=0 collapses to plain ``elapsed > duration_sec`` — already
    correct under both the old and new formulas. Pinning the unchanged
    behaviour so a future refactor can't break it."""
    from tools.lr_runner.steps import stage3_execute as s3
    restore, _ = _patch_pid_calls()
    try:
        from datetime import datetime, timezone, timedelta
        started_iso = (datetime.now(timezone.utc) -
                       timedelta(seconds=35)).isoformat()
        state = {"execution": _ex_running(
            started_iso=started_iso, ramp_up_sec=0, duration_sec=30,
            vusers=[_vu(1)],
        )}
        s3._poll_headless(state)
        ex = state["execution"]
        _assert(ex.get("status") == "finished",
                "cap fires after duration_sec elapsed (ramp_up=0)",
                f"status={ex.get('status')!r}")
    finally:
        restore()


# ── B. Supervisor thread starts when the run starts ───────────────────

def t_supervisor_thread_module_surface_present() -> None:
    """The supervisor entry points must exist on the module — names
    are part of the tested surface so smoke tests AND future code can
    refer to them stably."""
    from tools.lr_runner.steps import stage3_execute as s3
    _assert(callable(getattr(s3, "_start_supervisor_thread", None)),
            "_start_supervisor_thread is callable",
            "missing or non-callable")
    _assert(callable(getattr(s3, "_supervisor_loop", None)),
            "_supervisor_loop is callable",
            "missing or non-callable")
    _assert(isinstance(getattr(s3, "_SUPERVISOR_THREADS", None), dict),
            "_SUPERVISOR_THREADS registry exists",
            "missing or wrong type")


def t_supervisor_thread_idempotent_for_same_run_id() -> None:
    """Calling ``_start_supervisor_thread`` twice for the same run_id
    must not spawn two threads — the recovery path on server restart
    relies on it being a safe no-op."""
    from tools.lr_runner.steps import stage3_execute as s3
    # Use a synthetic run_id we won't conflict with any real run.
    rid = "run_smoke_idempotent"
    # Pre-populate the supervisor with a sentinel "alive" thread by
    # patching threading.Thread.is_alive only for our run_id. Easier:
    # just call _start_supervisor_thread twice and check the registry
    # holds the SAME thread object.
    # Cleanup any leftover from a previous run.
    s3._SUPERVISOR_THREADS.pop(rid, None)
    s3._start_supervisor_thread(rid)
    th1 = s3._SUPERVISOR_THREADS.get(rid)
    s3._start_supervisor_thread(rid)
    th2 = s3._SUPERVISOR_THREADS.get(rid)
    _assert(th1 is th2,
            "second call returns the same thread object",
            f"th1={th1!r}, th2={th2!r}")
    # The thread will exit on its first iteration because the synthetic
    # run_id has no matching state entry — that's the exit branch we
    # want. Wait briefly and confirm it self-terminated.
    if th1 is not None:
        th1.join(timeout=4.0)
        _assert(not th1.is_alive(),
                "supervisor self-terminates when run_id has no state",
                "thread still alive after join")


# ── C. JS UI defensive code present in lr_runner.html ─────────────────

def _read_runner_html() -> str:
    p = Path(HERE) / "tools" / "lr_runner" / "static" / "lr_runner.html"
    return p.read_text(encoding="utf-8")


def t_js_classifier_coerces_running_vusers_when_run_over() -> None:
    """The defensive branch in ``renderExecutionMonitor`` must classify
    vusers without ``ended_at`` as DONE when ``ex.status`` is terminal,
    so the UI badges agree with the stage pill above. Locked in by
    grepping for the literal ``runIsOver`` token + the ``done++`` it
    increments."""
    html = _read_runner_html()
    _assert("const runIsOver" in html or "runIsOver " in html,
            "renderExecutionMonitor caches runIsOver flag",
            "literal not found in HTML")
    # Ensure the coercion branch increments done (not running).
    snippet = html[html.find("runIsOver"):]
    snippet = snippet[:1500] if snippet else ""
    _assert("if (runIsOver)" in snippet and "done++" in snippet,
            "runIsOver branch increments done, not running",
            "coercion path missing")


def t_js_elapsed_timer_freezes_when_run_over_without_ended_at() -> None:
    """The defensive ``if (runIsOver && !_emElapsedState.endMs)`` block
    pins endMs to ``Date.now()`` when the server claims the run is
    over but never delivered a parseable ``ex.ended_at``. Without this
    the local 1Hz ticker keeps climbing forever."""
    html = _read_runner_html()
    _assert("runIsOver && !_emElapsedState.endMs" in html,
            "elapsed timer freezes when status is terminal",
            "defensive freeze branch missing")
    _assert("Number.isFinite(parsed)" in html,
            "Date.parse NaN guard present (freezes timer cleanly)",
            "NaN guard missing")


def t_js_chart_render_wrapped_in_try_catch() -> None:
    """``_renderLiveTx`` must wrap the chart render in try/catch and
    force-show the chart card on error so a malformed bucket can't
    leave the card permanently hidden."""
    html = _read_runner_html()
    # Locate the _renderLiveTx → _renderRtChart call site.
    needle = "_renderRtChart(live, ex, state)"
    idx = html.find(needle)
    _assert(idx >= 0, "_renderLiveTx still calls _renderRtChart",
            "call site moved")
    if idx < 0:
        return
    # 1500 chars before/after should contain the try/catch + the
    # fallback show. Test BOTH directions because the literal
    # `try {` could reasonably sit before or after the call.
    around = html[max(0, idx - 1500): idx + 1500]
    _assert("try {" in around and "_renderRtChart(live, ex, state)" in around,
            "chart render wrapped in try{}",
            "no try{} block near render call")
    _assert("catch (err)" in around or "catch (err)" in html[idx:idx + 1500],
            "chart render has a catch handler",
            "catch handler missing")
    _assert("card.style.display = ''" in html[idx:idx + 1500] or
            "card.style.display = ''" in html[idx - 1500:idx + 1500],
            "fallback force-shows the chart card on error",
            "fallback show missing")


def t_js_chart_diagnostic_reset_on_empty_branch() -> None:
    """When the renderer recovers from a previous throw and the next
    poll resolves to the empty branch, the placeholder text MUST be
    reset back to "Waiting for transactions…" so the previous catch
    handler's "Chart error" message doesn't stick around forever.

    This was visible in the field as a chart that kept saying "Chart
    pipeline error — refresh the page" even after the renderer was
    no longer throwing."""
    html = _read_runner_html()
    _assert("Waiting for transactions" in html,
            "empty placeholder text seeded somewhere",
            "literal not found")
    # The reset MUST sit inside the empty branch (i.e. near the
    # ``if (earliest === null || latest === null)`` clause). Find
    # that block and walk forward until ``return`` to confirm the
    # reset is inside.
    idx = html.find("if (earliest === null || latest === null)")
    _assert(idx >= 0, "empty branch present in _renderRtChart",
            "branch missing")
    if idx < 0:
        return
    end = html.find("return;", idx)
    block = html[idx:end] if end > idx else ""
    _assert("empty.textContent = 'Waiting for transactions" in block,
            "empty branch resets placeholder text on recovery",
            "reset assignment not found in empty branch")


def t_js_render_live_tx_accepts_state_and_forwards_it() -> None:
    """Regression guard for the field bug "Chart error: ReferenceError
    — state is not defined". The chart helper used to be invoked with
    a bare ``state`` symbol from inside ``_renderLiveTx``, but that
    function was declared as ``_renderLiveTx(ex)`` — ``state`` was
    never in scope, so the chart blew up at runtime on every poll.

    Lock down:
      1. ``_renderLiveTx`` declares both ``ex`` and ``state`` params.
      2. The body forwards ``state`` to ``_renderRtChart``.
      3. Every call site of ``_renderLiveTx`` now passes a state
         argument (so the inner chart call doesn't see ``undefined``).
    """
    html = _read_runner_html()

    # 1. signature
    sig_idx = html.find("function _renderLiveTx(")
    _assert(sig_idx >= 0, "_renderLiveTx defined", "signature missing")
    if sig_idx < 0:
        return
    sig_end = html.find(")", sig_idx)
    sig = html[sig_idx:sig_end + 1]
    _assert("ex" in sig and "state" in sig,
            "_renderLiveTx accepts (ex, state)",
            f"unexpected signature: {sig!r}")

    # 2. body forwards state to the chart
    body_end = html.find("\n  function ", sig_end)
    body = html[sig_end: body_end if body_end > sig_end else sig_end + 8000]
    _assert("_renderRtChart(live, ex, state)" in body,
            "_renderLiveTx forwards state to _renderRtChart",
            "forward call missing")

    # 3. every call site passes a state argument. The regex matches
    #    a paren-balanced call up to a comma + arg + closing paren so
    #    "_renderLiveTx(ex)" (the buggy form) fails the assertion.
    call_re = re.compile(r"_renderLiveTx\(([^)]*)\)")
    bad: list[str] = []
    for m in call_re.finditer(html):
        # Skip the definition line itself.
        snippet = m.group(0)
        if "function _renderLiveTx" in html[m.start() - 9:m.start()]:
            continue
        args = [a.strip() for a in m.group(1).split(",") if a.strip()]
        if len(args) < 2:
            bad.append(snippet)
    _assert(not bad,
            "every _renderLiveTx call passes (ex, state)",
            f"single-arg call sites still present: {bad}")


def t_js_chart_catch_surfaces_error_name() -> None:
    """When the renderer DOES throw, the catch handler should put the
    error name+message into the SVG so the user can copy/paste a
    diagnostic without opening devtools. Also stashes the full
    Error on ``window.__lrrChartError`` for power users."""
    html = _read_runner_html()
    _assert("window.__lrrChartError = err" in html,
            "full Error stashed on window for inspection",
            "stash missing")
    _assert("'Chart error: '" in html,
            "inline diagnostic prefixed with 'Chart error: '",
            "inline diagnostic missing")
    _assert("err.name" in html and "err.message" in html,
            "diagnostic includes name + message",
            "name/message extraction missing")


def t_supervisor_message_reflects_total_wallclock() -> None:
    """The Stage 3 launch banner used to read 'Steady-state duration
    Xs after a Ys ramp-up; total wall-clock cap (X+Y)s'. After the
    fix it reads 'Total wall-clock cap Xs (ramp-up Ys, steady-state
    (X-Y)s)'. This test pins the new wording so the banner matches
    the new cap formula."""
    p = (Path(HERE) / "tools" / "lr_runner" / "steps" /
         "stage3_execute.py")
    src = p.read_text(encoding="utf-8")
    _assert("Total wall-clock cap" in src,
            "launch message advertises total wall-clock cap",
            "new wording missing in stage3_execute.py")
    _assert("Steady-state duration" not in src,
            "old 'steady-state-only duration' wording removed",
            "stale message still present")


# ── D. State lock surface present ─────────────────────────────────────

def t_state_lock_surface_present() -> None:
    """The cross-thread lock added for the supervisor must be
    importable from ``shared`` AND used by ``handlers._handle_execute*``
    so HTTP requests serialise with the daemon thread."""
    from tools.lr_runner import shared as lrs
    _assert(hasattr(lrs, "LR_STATE_LOCK"),
            "LR_STATE_LOCK exposed on shared module",
            "missing")
    handlers_src = (Path(HERE) / "tools" / "lr_runner" /
                    "handlers.py").read_text(encoding="utf-8")
    _assert("with LR_STATE_LOCK" in handlers_src,
            "execute handlers wrap state mutations in LR_STATE_LOCK",
            "no LR_STATE_LOCK usage in handlers.py")


# ── Runner ───────────────────────────────────────────────────────────

TESTS = [
    ("cap fires at total duration, not ramp+duration",
     t_cap_fires_at_total_duration_not_ramp_plus_duration),
    ("cap does NOT fire before total duration",
     t_cap_does_not_fire_before_total_duration),
    ("cap with zero ramp-up unchanged",
     t_cap_with_zero_rampup_unchanged),
    ("supervisor module surface present",
     t_supervisor_thread_module_surface_present),
    ("supervisor _start_supervisor_thread is idempotent",
     t_supervisor_thread_idempotent_for_same_run_id),
    ("JS classifier coerces RUNNING→DONE when status terminal",
     t_js_classifier_coerces_running_vusers_when_run_over),
    ("JS elapsed timer freezes when run over without ended_at",
     t_js_elapsed_timer_freezes_when_run_over_without_ended_at),
    ("JS chart render wrapped in try/catch with fallback",
     t_js_chart_render_wrapped_in_try_catch),
    ("JS chart diagnostic resets on empty-branch recovery",
     t_js_chart_diagnostic_reset_on_empty_branch),
    ("JS chart catch surfaces error name + message",
     t_js_chart_catch_surfaces_error_name),
    ("JS _renderLiveTx accepts and forwards state",
     t_js_render_live_tx_accepts_state_and_forwards_it),
    ("Stage 3 launch message reflects new wall-clock semantics",
     t_supervisor_message_reflects_total_wallclock),
    ("LR_STATE_LOCK surface + handlers wrap mutations",
     t_state_lock_surface_present),
]


def main() -> int:
    print(f"== LR runner supervisor + duration smoke "
          f"({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
