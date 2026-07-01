"""Smoke tests for LR Pilot Phase 2 — action skills.

Pins:
1. All 15 new write skills are present and flagged ``mutating=True``
   (so the planner's confirmation gate covers them).
2. The action driver (``actions.call_now``) routes through each tool's
   public ``handle_post`` and propagates the captured payload.
3. Background-mode actions (``call_in_background``) do not block:
   they spawn a thread, return ``started=true`` quickly, and do NOT
   wait for the underlying handler to finish.
4. ``start_recording`` validates input (rejects empty body) and
   accepts both the structured ``base_url`` and the LLM-friendly
   ``goto_url + extra_dsl`` shapes.
5. The planner's confirmation gate fires for each new write skill.
6. Phase 1 read skills + existing pipeline imports STILL work (full
   regression — no Phase-1 behaviour was disturbed).
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


# ── Required skill set ───────────────────────────────────────────────────
EXPECTED_NEW_SKILLS = {
    # Recording
    "start_recording", "cancel_recording", "send_recording_to_agent",
    "save_recording_library", "reset_recording",
    # LR Runner stages
    "build_scenario", "run_validate", "run_execute",
    "cancel_execute", "run_report", "reset_runner",
    # LR Agent end-to-end
    "run_full_pipeline", "cancel_pipeline",
    "rerun_verdict", "reset_pipeline",
}

EXPECTED_PHASE1_READ = {
    "get_runner_state", "get_agent_state", "get_last_verdict",
    "get_agent_trace", "get_recorder_state", "summarise_last_run",
    "list_processes", "read_drv_log_tail",
    "list_my_sessions", "recall_session",
}


# ── Tests ────────────────────────────────────────────────────────────────
def test_phase1_skills_still_present():
    """Phase-1 read skills must still register exactly as before."""
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    missing = EXPECTED_PHASE1_READ - set(reg.keys())
    assert not missing, f"Phase-1 read skills regressed: {missing}"
    for name in EXPECTED_PHASE1_READ:
        assert not reg[name].mutating, f"{name} should be read-only"


def test_phase2_action_skills_are_registered_and_mutating():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    missing = EXPECTED_NEW_SKILLS - set(reg.keys())
    assert not missing, f"Phase-2 action skills missing: {missing}"
    for name in EXPECTED_NEW_SKILLS:
        s = reg[name]
        assert s.mutating, f"{name} must be mutating=True"
        assert s.category == "write", f"{name} must be category='write'"
        params = s.spec.parameters
        assert isinstance(params, dict)
        assert params.get("type") == "object", f"{name}: schema must be object"


def test_total_skill_count_makes_sense():
    """Phase 1 + Phase 2 should be ~27 skills (10 read + 2 mem + 15 write)."""
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    total = len(reg)
    # Floor: 27 = 12 phase-1 reads + 15 phase-2 writes. Later additions
    # (wait_for_recording, list_recording_library, load_recording_library)
    # raise this to 30+. Use a >= floor so future additions don't break
    # this pin.
    assert total >= 27, f"Expected >= 27 skills, got {total}"
    write = sum(1 for s in reg.values() if s.mutating)
    # 15 phase-2 + 2 phase-1 (kill_pid, kill_all_lr_processes) +
    # later: load_recording_library (1) → 18 minimum. The strict count
    # is pinned in the dedicated identity-skills smoke; here we just
    # ensure the floor.
    assert write >= 17, f"Expected >= 17 mutating skills, got {write}"


# ── Action driver: call_now propagates payload via handle_post ──────────
class _FakeHandlersOK:
    """Stand-in tool whose handle_post echoes what it received."""
    __name__ = "fake_handlers_ok"
    seen: list[dict] = []

    @staticmethod
    def handle_post(path, raw_bytes, raw_text, send_json, raw_handler=None):
        _FakeHandlersOK.seen.append({"path": path, "body": raw_text})
        send_json({"ok": True, "echoed": json.loads(raw_text or "{}"),
                   "path": path}, 200)
        return True


class _FakeHandlersUnhandled:
    __name__ = "fake_handlers_unhandled"

    @staticmethod
    def handle_post(path, raw_bytes, raw_text, send_json, raw_handler=None):
        return False


class _FakeHandlersHTTP409:
    __name__ = "fake_handlers_409"

    @staticmethod
    def handle_post(path, raw_bytes, raw_text, send_json, raw_handler=None):
        send_json({"ok": False, "error": "already running"}, 409)
        return True


class _FakeHandlersSlow:
    """Blocks for ``sleep_for`` seconds — used to verify background mode
    really doesn't wait for the handler to finish."""
    __name__ = "fake_handlers_slow"
    sleep_for = 1.5

    @staticmethod
    def handle_post(path, raw_bytes, raw_text, send_json, raw_handler=None):
        time.sleep(_FakeHandlersSlow.sleep_for)
        send_json({"ok": True, "slow": True}, 200)
        return True


def test_action_driver_call_now_returns_handler_payload():
    from tools.lr_pilot import actions
    _FakeHandlersOK.seen = []
    out = actions.call_now(_FakeHandlersOK, "/fake/echo", {"x": 1, "y": "z"})
    assert out["ok"] is True, out
    assert out["echoed"] == {"x": 1, "y": "z"}
    assert out["path"] == "/fake/echo"
    assert _FakeHandlersOK.seen[-1]["path"] == "/fake/echo"


def test_action_driver_handles_missing_module():
    from tools.lr_pilot import actions
    out = actions.call_now(None, "/x/y", {})
    assert out["ok"] is False
    assert "not loaded" in out["error"].lower()


def test_action_driver_surfaces_unhandled_route():
    from tools.lr_pilot import actions
    out = actions.call_now(_FakeHandlersUnhandled, "/who/knows", {})
    assert out["ok"] is False
    assert "not handled" in out["error"].lower()


def test_action_driver_marks_4xx_as_not_ok():
    """When a handler answers HTTP 409 (e.g. 'already running'), the
    driver must surface ok=False even if the handler's body is
    already an error envelope. The LLM must not see 'ok: true' for a
    409."""
    from tools.lr_pilot import actions
    out = actions.call_now(_FakeHandlersHTTP409, "/lrr/execute", {})
    assert out["ok"] is False
    assert out["_status"] == 409


def test_call_in_background_does_not_block_on_slow_handler():
    """Background mode must return well before the handler finishes.

    Tolerance: the slow handler sleeps 1.5s. We expect call_in_background
    to return inside ~300ms (it gives the handler 200ms to fast-fail,
    then returns 'started')."""
    from tools.lr_pilot import actions
    t0 = time.monotonic()
    out = actions.call_in_background(
        _FakeHandlersSlow, "/slow/endpoint", {},
        label="slow", settle_ms=200,
    )
    dt = time.monotonic() - t0
    assert dt < 0.6, f"call_in_background should return fast; took {dt:.2f}s"
    assert out["ok"] is True
    assert out["started"] is True
    assert out["_background"] is True


def test_call_in_background_fast_fail_is_surfaced():
    """If the handler errors out inside the settle window (e.g. a
    quick HTTP 409 from 'already running'), we should NOT pretend
    the action started — surface the error directly."""
    from tools.lr_pilot import actions
    out = actions.call_in_background(
        _FakeHandlersHTTP409, "/lrr/execute", {},
        label="fast-fail", settle_ms=400,
    )
    # Either fast-finish path or background path is acceptable here,
    # but if we caught the fast finish we MUST forward ok=False.
    if out.get("_background_fast_finish"):
        assert out["ok"] is False
        assert out["_status"] == 409


# ── Recording step coercion ──────────────────────────────────────────────
def test_recording_steps_normaliser_passes_through_structured():
    from tools.lr_pilot import actions
    raw = [{"action": "goto", "url": "https://x"}]
    assert actions.normalise_recording_steps({"steps": raw}) == raw
    # String is also a valid shape.
    assert actions.normalise_recording_steps({"steps": "https://x"}) == "https://x"


def test_recording_steps_normaliser_synthesises_dsl():
    from tools.lr_pilot import actions
    out = actions.normalise_recording_steps({
        "goto_url": "https://example.com",
        "extra_dsl": "click Login\nfill username with demo",
    })
    assert isinstance(out, str)
    assert out.startswith("goto https://example.com")
    assert "click Login" in out
    assert "fill username with demo" in out


def test_recording_steps_normaliser_returns_none_when_empty():
    from tools.lr_pilot import actions
    assert actions.normalise_recording_steps({}) is None
    assert actions.normalise_recording_steps({"goto_url": ""}) is None


def test_start_recording_skill_rejects_empty_input():
    """The skill must surface a friendly error when the LLM forgets
    to supply any URL or step at all."""
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("start_recording", {})
    assert out["ok"] is False
    assert "base_url" in out["error"].lower() or "step" in out["error"].lower()


def test_save_recording_library_skill_requires_name():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("save_recording_library", {})
    assert out["ok"] is False
    assert "name" in out["error"].lower()


# ── Planner gates every Phase-2 write skill ──────────────────────────────
def _isolated_pilot_storage(tmp_path, monkeypatch):
    from tools.lr_pilot import shared as ps
    state_dir = tmp_path / "state"
    sessions_dir = state_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr(ps, "LR_PILOT_STATE",    state_dir, raising=True)
    monkeypatch.setattr(ps, "LR_PILOT_SESSIONS", sessions_dir, raising=True)
    monkeypatch.setattr(ps, "SETTINGS_FILE",     state_dir / "settings.json", raising=True)


class _StubProvider:
    name = "stub"

    def __init__(self, scripted_call):
        # ``scripted_call``: a single (name, args) pair the model wants to make.
        self._call = scripted_call

    def health(self):
        return {"ok": True}

    def chat(self, messages, *, tools=None, model=None,
             temperature=0.2, max_tokens=None, timeout=None,
             on_chunk=None):
        from tools.lr_pilot.providers.base import ChatResponse, ToolCall
        name, args = self._call
        return ChatResponse(
            ok=True, content="", tool_calls=[ToolCall("c1", name, args)],
            finish_reason="tool_calls", elapsed_ms=1, model=model or "stub",
        )


def test_planner_gates_every_phase2_write_skill(tmp_path, monkeypatch):
    """For each new mutating skill, an LLM-issued tool call must park
    as ``pending_confirmation`` instead of executing."""
    _isolated_pilot_storage(tmp_path, monkeypatch)
    from tools.lr_pilot import planner

    minimal_args = {
        "start_recording":         {"base_url": "https://example.com"},
        "cancel_recording":        {},
        "send_recording_to_agent": {},
        "save_recording_library":  {"name": "smoke_lib"},
        "reset_recording":         {},
        "build_scenario":          {"vusers": 5, "duration_sec": 60},
        "run_validate":            {},
        "run_execute":             {"execution_mode": "headless"},
        "cancel_execute":          {},
        "run_report":              {},
        "reset_runner":            {},
        "run_full_pipeline":       {"vusers": 10, "duration_sec": 120},
        "cancel_pipeline":         {},
        "rerun_verdict":           {},
        "reset_pipeline":          {},
    }

    settings = {"max_turns": 4, "require_confirm_for_writes": True,
                "model": "stub", "provider": "stub"}

    for name, args in minimal_args.items():
        prov = _StubProvider((name, args))
        res = planner.run_chat(goal=f"please {name}", provider=prov,
                               settings=settings)
        sess = res["session"]
        assert sess["status"] == "pending_confirmation", (
            f"{name}: expected pending_confirmation, got {sess['status']!r}"
        )
        assert sess["pending"]["name"] == name
        # Critical: the action must NOT have executed yet.
        assert sess["tool_calls"] == [], (
            f"{name}: tool_call recorded BEFORE confirmation — "
            f"the gate is broken!"
        )


# ── Phase-2 doesn't break Phase-1 imports / pipeline imports ─────────────
def test_existing_pipeline_imports_still_clean():
    from tools import lr_agent             # noqa: F401
    from tools import lr_runner            # noqa: F401
    from tools import lr_recorder          # noqa: F401
    from tools.lr_agent import handlers as agent_h    # noqa: F401
    from tools.lr_runner import handlers as runner_h  # noqa: F401
    from tools.lr_recorder import handlers as rec_h   # noqa: F401


# ── Runner ───────────────────────────────────────────────────────────────
class _MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value, raising=True):
        if raising and not hasattr(target, name):
            raise AttributeError(f"{target} has no attribute {name!r}")
        old = getattr(target, name, None)
        self._undo.append((target, name, old))
        setattr(target, name, value)

    def undo(self):
        while self._undo:
            target, name, old = self._undo.pop()
            try:
                setattr(target, name, old)
            except Exception:
                pass


def _run(name, fn):
    try:
        kw = {}
        if "tmp_path" in fn.__code__.co_varnames:
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                kw["tmp_path"] = Path(td)
                if "monkeypatch" in fn.__code__.co_varnames:
                    kw["monkeypatch"] = _MonkeyPatch()
                fn(**kw)
                if isinstance(kw.get("monkeypatch"), _MonkeyPatch):
                    kw["monkeypatch"].undo()
        else:
            if "monkeypatch" in fn.__code__.co_varnames:
                kw["monkeypatch"] = _MonkeyPatch()
                fn(**kw)
                kw["monkeypatch"].undo()
            else:
                fn()
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Pilot Phase-2 (action skills) smoke tests")
    print("=" * 60)
    tests = [
        ("Phase-1 read skills still registered",        test_phase1_skills_still_present),
        ("Phase-2: 15 action skills registered & mutating", test_phase2_action_skills_are_registered_and_mutating),
        ("Total skill count is sane",                   test_total_skill_count_makes_sense),
        ("call_now: payload propagated via handle_post", test_action_driver_call_now_returns_handler_payload),
        ("call_now: missing module → friendly error",   test_action_driver_handles_missing_module),
        ("call_now: unhandled route → friendly error",  test_action_driver_surfaces_unhandled_route),
        ("call_now: HTTP 4xx forces ok=False",          test_action_driver_marks_4xx_as_not_ok),
        ("call_in_background: does not block on slow handler", test_call_in_background_does_not_block_on_slow_handler),
        ("call_in_background: fast-fail surfaces error", test_call_in_background_fast_fail_is_surfaced),
        ("recording-steps normaliser passes structured", test_recording_steps_normaliser_passes_through_structured),
        ("recording-steps normaliser builds DSL string", test_recording_steps_normaliser_synthesises_dsl),
        ("recording-steps normaliser returns None on empty", test_recording_steps_normaliser_returns_none_when_empty),
        ("start_recording rejects empty input",         test_start_recording_skill_rejects_empty_input),
        ("save_recording_library requires name",        test_save_recording_library_skill_requires_name),
        ("planner gates every Phase-2 write skill",     test_planner_gates_every_phase2_write_skill),
        ("existing pipeline imports unaffected",        test_existing_pipeline_imports_still_clean),
    ]
    failures = 0
    for name, fn in tests:
        if not _run(name, fn):
            failures += 1
    print("-" * 60)
    if failures:
        print(f"  {failures} FAILED out of {len(tests)}")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
