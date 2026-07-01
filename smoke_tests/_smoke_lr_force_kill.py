"""Regression smoke for the panic-button "Force kill all" workflow.

User report:
    > Can you create an option to delete/kill all existing process like
    > Agent, mdrv etc — if I get [Cancel the running agent first;
    > replacing its script mid-run is unsafe.] I can just click the
    > button in backend and it will kill everything?

Background:
    The recorder + agent share a "is anything running?" guard backed
    by ``runner_mod.is_running()`` (returns True while the agent's
    background thread is alive). That guard refuses uploads, resets,
    and re-uploads while the agent is in flight — correct in steady
    state, but wedges the user when the runner thread itself is
    stuck (hung Ollama call, mdrv crash that didn't reset state,
    etc.). The only recovery used to be killing the entire server.

What we added:
    * ``runner_mod.force_release()`` — drops the in-memory thread
      bookkeeping so ``is_running()`` flips to False even if the
      old thread is still alive but stuck.
    * ``kill_all_by_image_name()`` — sweep-kills mdrv.exe, Wlrun.exe,
      magentproc.exe, analysisui.exe via ``taskkill /F /T /IM`` on
      Windows; no-op on POSIX.
    * ``POST /agent/force_kill`` — orchestrator endpoint that calls
      cancel + execute_cancel + image-name sweep + force_release in
      that order, returns a structured summary, and never refuses.
    * Pipeline page button (⚠ Force kill all) + Recorder dialog
      auto-offers it when the user hits the deadlock.

These tests exercise each piece in isolation against fakes so we
don't actually kill anything on the dev box.

Run::

    python _smoke_lr_force_kill.py
"""

from __future__ import annotations

import json
import os
import sys
from http import HTTPStatus
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[force-kill-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── 1. runner.force_release flips is_running() to False ──────────────────

def test_force_release_clears_thread_tracker_even_when_stuck() -> None:
    """Simulate a wedged thread: set the module's ``_runner_th`` to a
    sentinel that always claims ``is_alive() == True`` (i.e. the
    thread is hung). ``is_running()`` returns True. Calling
    ``force_release()`` must drop the bookkeeping so the very next
    ``is_running()`` returns False — without trying to join or
    terminate the thread, which Python can't safely do."""
    _say("test_force_release_clears_thread_tracker_even_when_stuck …")
    import threading
    from tools.lr_agent import runner as agent_runner

    class FakeStuckThread:
        def is_alive(self):
            return True

    saved_th  = agent_runner._runner_th
    saved_evt = agent_runner._cancel_evt
    fake_evt  = threading.Event()
    try:
        agent_runner._runner_th  = FakeStuckThread()
        agent_runner._cancel_evt = fake_evt

        _check(agent_runner.is_running() is True,
               "is_running() returns True for a wedged-but-alive thread")

        result = agent_runner.force_release()
        _check(result.get("ok") is True,
               "force_release returns ok=True")
        _check(result.get("thread_alive") is True,
               "force_release reports thread_alive=True so the UI can "
               "tell the user the old thread will keep running until "
               "it observes the cancel flag")
        _check(result.get("cancel_set") is True,
               "force_release set the cancel flag (the wedged thread "
               "will see it on its next yield and exit cleanly)")
        _check(fake_evt.is_set(),
               "the cancel event is actually set after force_release")
        _check(agent_runner.is_running() is False,
               "is_running() now returns False — the recorder's "
               "'Cancel the running agent first' guard will let the "
               "next upload through")
        _check(agent_runner._runner_th is None,
               "_runner_th is None after release")
        _check(agent_runner._cancel_evt is None,
               "_cancel_evt is None after release")
    finally:
        agent_runner._runner_th  = saved_th
        agent_runner._cancel_evt = saved_evt


def test_force_release_when_nothing_running_is_a_noop() -> None:
    """Idempotent: calling force_release with no live thread must
    succeed and report no work done — important because the UI
    blasts the button on every panic without checking state."""
    _say("test_force_release_when_nothing_running_is_a_noop …")
    from tools.lr_agent import runner as agent_runner

    saved_th  = agent_runner._runner_th
    saved_evt = agent_runner._cancel_evt
    try:
        agent_runner._runner_th  = None
        agent_runner._cancel_evt = None
        result = agent_runner.force_release()
        _check(result.get("ok") is True, "ok=True even when nothing was running")
        _check(result.get("thread_alive") is False,
               "thread_alive=False so the UI banner says 'no live thread'")
    finally:
        agent_runner._runner_th  = saved_th
        agent_runner._cancel_evt = saved_evt


# ── 2. kill_all_by_image_name sweeps the right executables ───────────────

def test_kill_all_by_image_name_targets_lr_executables() -> None:
    """The image list must cover every LR-spawned executable we know
    about. Pinned here so a future refactor that drops one (e.g. the
    Wlrun GUI mode) lands as a smoke failure rather than a silent
    coverage gap."""
    _say("test_kill_all_by_image_name_targets_lr_executables …")
    from tools.lr_runner.lr_proc import _LR_IMAGE_NAMES

    expected = {"mdrv.exe", "Wlrun.exe", "magentproc.exe",
                "analysisui.exe"}
    _check(set(_LR_IMAGE_NAMES) >= expected,
           f"covers {sorted(expected)} (got {sorted(_LR_IMAGE_NAMES)})")


def test_kill_all_by_image_name_handles_no_matches_cleanly() -> None:
    """When taskkill returns non-zero because nothing matched, the
    sweep must still return ok=True (this is the steady-state case
    the user hits 99% of the time when clicking the panic button on
    a quiet system). No crash on POSIX hosts either."""
    _say("test_kill_all_by_image_name_handles_no_matches_cleanly …")
    from tools.lr_runner.lr_proc import kill_all_by_image_name

    # Use an image name guaranteed not to exist.
    fake = ("__definitely_not_a_real_image_xy123.exe",)
    out = kill_all_by_image_name(fake)
    _check(out.get("ok") is True,
           "ok=True even when nothing matched the image filter")
    _check(isinstance(out.get("killed"), dict),
           "killed map is a dict (empty if nothing was running)")
    _check(0 == sum((out.get("killed") or {}).values()),
           "0 processes killed for a fake image name")
    _check("summary" in out and isinstance(out["summary"], str),
           "summary string present so the UI banner has something to show")


# ── 3. /agent/force_kill orchestrator endpoint ───────────────────────────

def test_force_kill_handler_orchestrates_all_four_steps() -> None:
    """The endpoint must call (1) agent_runner.cancel,
    (2) lr_runner stage3_execute.cancel + save_state, (3) the image
    sweep, (4) agent_runner.force_release — in that order. Verifying
    by patching each step and checking the call ordering pinned to
    the request response shape."""
    _say("test_force_kill_handler_orchestrates_all_four_steps …")
    from tools.lr_agent import handlers as agent_handlers
    from tools.lr_runner import shared as lrr_shared
    from tools.lr_runner.steps import stage3_execute
    import tools.lr_runner.lr_proc as lr_proc

    call_log: list[str] = []

    def fake_runner_cancel():
        call_log.append("agent_cancel")
        return {"ok": True, "message": "Cancel requested."}

    def fake_force_release():
        call_log.append("force_release")
        return {"ok": True, "thread_alive": False,
                "cancel_set": False,
                "message": "No live agent thread to release."}

    def fake_lrr_load():
        call_log.append("lrr_load")
        return {"execution": {}}

    def fake_lrr_save(_state):
        call_log.append("lrr_save")

    def fake_stage3_cancel(_state):
        call_log.append("execute_cancel")
        return {"ok": True, "message": "no run in flight"}

    def fake_image_sweep(images=None):
        call_log.append("image_sweep")
        return {
            "ok": True,
            "attempted": list(images or ("mdrv.exe", "Wlrun.exe")),
            "killed":     {"mdrv.exe": 3},
            "unaffected": ["Wlrun.exe"],
            "summary":    "Killed 3 process(es) across 1 image(s).",
        }

    def fake_agent_load_state():
        return {"status": "cancelled"}

    sent: list = []
    def fake_send_json(payload, status=HTTPStatus.OK):
        sent.append((payload, status))

    orig_cancel       = agent_handlers.runner_mod.cancel
    orig_release      = agent_handlers.runner_mod.force_release
    orig_lrr_load     = lrr_shared.load_state
    orig_lrr_save     = lrr_shared.save_state
    orig_st3_cancel   = stage3_execute.cancel
    orig_sweep        = lr_proc.kill_all_by_image_name
    orig_agent_load   = agent_handlers.load_state

    agent_handlers.runner_mod.cancel        = fake_runner_cancel
    agent_handlers.runner_mod.force_release = fake_force_release
    lrr_shared.load_state                   = fake_lrr_load
    lrr_shared.save_state                   = fake_lrr_save
    stage3_execute.cancel                   = fake_stage3_cancel
    lr_proc.kill_all_by_image_name          = fake_image_sweep
    agent_handlers.load_state               = fake_agent_load_state
    try:
        agent_handlers._handle_force_kill(fake_send_json)
        payload, status = sent[-1]
        _check(status == HTTPStatus.OK,
               f"endpoint returns 200 OK on success (got {status})")
        _check(payload.get("ok") is True, "ok=True in the response")
        # Order matters: cancel agent first (cooperative), then engine
        # cancel (state-aware kills), then image sweep (orphans), then
        # release the bookkeeping. Reversing this ordering can drop
        # state writes or kill processes the engine-level cancel was
        # about to track — pin the order.
        _check(call_log == ["agent_cancel", "lrr_load", "execute_cancel",
                            "lrr_save", "image_sweep", "force_release"],
               f"steps run in pinned order (got {call_log})")
        _check("killed 3 process(es)" in payload.get("summary", "").lower(),
               f"summary mentions kill count (got {payload.get('summary')})")
        _check(payload.get("warnings") == [],
               "no warnings on the happy path")
    finally:
        agent_handlers.runner_mod.cancel        = orig_cancel
        agent_handlers.runner_mod.force_release = orig_release
        lrr_shared.load_state                   = orig_lrr_load
        lrr_shared.save_state                   = orig_lrr_save
        stage3_execute.cancel                   = orig_st3_cancel
        lr_proc.kill_all_by_image_name          = orig_sweep
        agent_handlers.load_state               = orig_agent_load


def test_force_kill_continues_through_step_failures() -> None:
    """If one sub-step raises (e.g. the LR Runner module is broken),
    the panic button must keep going through the rest of the steps
    and surface every error as a warning. The whole point is "do
    as much as you can, never refuse"."""
    _say("test_force_kill_continues_through_step_failures …")
    from tools.lr_agent import handlers as agent_handlers
    from tools.lr_runner import shared as lrr_shared
    import tools.lr_runner.lr_proc as lr_proc

    def boom_load():
        raise RuntimeError("disk on fire")

    def fake_force_release():
        return {"ok": True, "thread_alive": False,
                "cancel_set": False, "message": "released"}

    def fake_image_sweep(images=None):
        # Even when the engine cancel exploded, the image sweep
        # should still run — that's what kills the orphans.
        return {"ok": True, "attempted": list(images or ()),
                "killed": {}, "unaffected": [],
                "summary": "Killed 0 process(es) across 0 image(s)."}

    sent: list = []
    def fake_send_json(payload, status=HTTPStatus.OK):
        sent.append((payload, status))

    orig_cancel     = agent_handlers.runner_mod.cancel
    orig_release    = agent_handlers.runner_mod.force_release
    orig_lrr_load   = lrr_shared.load_state
    orig_sweep      = lr_proc.kill_all_by_image_name
    orig_agent_load = agent_handlers.load_state

    agent_handlers.runner_mod.cancel        = lambda: {"ok": True}
    agent_handlers.runner_mod.force_release = fake_force_release
    lrr_shared.load_state                   = boom_load
    lr_proc.kill_all_by_image_name          = fake_image_sweep
    agent_handlers.load_state               = lambda: {}
    try:
        agent_handlers._handle_force_kill(fake_send_json)
        payload, status = sent[-1]
        _check(status == HTTPStatus.OK,
               "endpoint still returns 200 OK when a sub-step blows up")
        _check(payload.get("ok") is True,
               "ok=True so the UI doesn't show a hard error")
        warnings = payload.get("warnings") or []
        _check(any("disk on fire" in w for w in warnings),
               f"raised exception is recorded as a warning "
               f"(got warnings: {warnings})")
        _check("warning" in payload.get("summary", "").lower(),
               "summary advertises that warnings happened so the user "
               "can investigate the per-step result fields")
    finally:
        agent_handlers.runner_mod.cancel        = orig_cancel
        agent_handlers.runner_mod.force_release = orig_release
        lrr_shared.load_state                   = orig_lrr_load
        lr_proc.kill_all_by_image_name          = orig_sweep
        agent_handlers.load_state               = orig_agent_load


def test_force_kill_route_is_registered() -> None:
    _say("test_force_kill_route_is_registered …")
    src = Path(os.path.join(HERE, "tools", "lr_agent",
                            "handlers.py")).read_text(encoding="utf-8")
    _check('"/agent/force_kill"' in src,
           "POST /agent/force_kill route is registered in handle_post")
    _check("_handle_force_kill" in src,
           "_handle_force_kill defined in handlers.py")


# ── 4. UI surfaces (Pipeline button + Recorder rescue dialog) ────────────

def test_pipeline_html_has_force_kill_button() -> None:
    _say("test_pipeline_html_has_force_kill_button …")
    src = Path(os.path.join(HERE, "static",
                            "lr_pipeline.html")).read_text(encoding="utf-8")
    _check('id="forceKillBtn"' in src,
           "Pipeline page has a forceKillBtn button next to Full reset")
    _check("/agent/force_kill" in src,
           "Pipeline JS POSTs to /agent/force_kill")
    _check("wireForceKill" in src,
           "Pipeline page wires the click handler in wireForceKill IIFE")


def test_recorder_send_offers_force_kill_on_busy_error() -> None:
    """When /rec/send_to_agent is refused with the 'Cancel the running
    agent first' phrase, the recorder UI should upgrade the plain
    alert to a confirm() that lets the user trigger the panic
    button without leaving the page."""
    _say("test_recorder_send_offers_force_kill_on_busy_error …")
    src = Path(os.path.join(HERE, "tools", "lr_recorder", "static",
                            "lr_recorder.html")).read_text(encoding="utf-8")
    _check("cancel the running agent first" in src.lower(),
           "Recorder JS detects the agent-busy phrase from the backend")
    _check("/agent/force_kill" in src,
           "Recorder JS can POST to /agent/force_kill from the upgraded "
           "confirm dialog")
    _check("FORCE KILL EVERYTHING" in src,
           "Recorder confirm() makes the destructive action obvious")


# ── Driver ───────────────────────────────────────────────────────────────

def main() -> int:
    tests = (
        test_force_release_clears_thread_tracker_even_when_stuck,
        test_force_release_when_nothing_running_is_a_noop,
        test_kill_all_by_image_name_targets_lr_executables,
        test_kill_all_by_image_name_handles_no_matches_cleanly,
        test_force_kill_handler_orchestrates_all_four_steps,
        test_force_kill_continues_through_step_failures,
        test_force_kill_route_is_registered,
        test_pipeline_html_has_force_kill_button,
        test_recorder_send_offers_force_kill_on_busy_error,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")

    if _FAILURES:
        print(f"\n[force-kill-smoke] FAILED: {len(_FAILURES)} assertion(s)")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[force-kill-smoke] OK: all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
