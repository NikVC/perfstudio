"""Smoke tests for the new LR Pilot package.

These tests pin three things:

1. The new package imports cleanly without touching Ollama.
2. The deterministic LR Agent / LR Runner pipeline is unaffected by
   the additive server.py edits — i.e. the existing imports STILL
   succeed even with the Pilot package present (and even when Ollama
   is offline, since we never call out at import time).
3. The ReAct planner loop drives a fake provider correctly:
   - tool calls trigger skill execution
   - the result is fed back as ``role="tool"``
   - mutating skills are gated behind confirmation
   - max_turns cuts off a runaway loop

We never hit a real LLM here. A ``FakeProvider`` returns canned
responses so the loop is deterministic.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Console encoding shield — Windows cp1252 chokes on the unicode arrows
# we use in pass/fail print statements.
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


# ── (1) imports ──────────────────────────────────────────────────────────
def test_imports_are_clean():
    """The whole Pilot package must import without raising."""
    from tools.lr_pilot import (
        shared,         # noqa: F401
        memory,         # noqa: F401
        skills,         # noqa: F401
        planner,        # noqa: F401
        handlers,       # noqa: F401
    )
    from tools.lr_pilot.providers import (
        ChatMessage,    # noqa: F401
        ChatProvider,   # noqa: F401
        ChatResponse,   # noqa: F401
        ToolCall,       # noqa: F401
        ToolSpec,       # noqa: F401
        get_provider,   # noqa: F401
    )
    from tools.lr_pilot.providers.ollama import OllamaProvider  # noqa: F401


def test_existing_pipeline_imports_still_work():
    """The existing LR Agent / LR Runner / Recorder must be unaffected.

    If the Pilot edits broke server-side imports, the rest of the hub
    would 500. We only need to import the *modules*, not exercise
    them — a clean import is the proof.
    """
    from tools import lr_agent             # noqa: F401
    from tools import lr_runner            # noqa: F401
    from tools import lr_recorder          # noqa: F401
    from tools import loadrunner           # noqa: F401
    from tools import locust               # noqa: F401
    from tools.lr_agent import handlers as agent_h    # noqa: F401
    from tools.lr_runner import handlers as runner_h  # noqa: F401


# ── (2) skills registry ──────────────────────────────────────────────────
def test_skills_registry_has_expected_skills():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    expected_read = {
        "get_runner_state", "get_agent_state", "get_last_verdict",
        "get_agent_trace", "get_recorder_state", "summarise_last_run",
        "list_processes", "read_drv_log_tail",
        "list_my_sessions", "recall_session",
    }
    expected_write = {"kill_pid", "kill_all_lr_processes"}
    have = set(reg.keys())
    missing = (expected_read | expected_write) - have
    assert not missing, f"Missing skills: {missing}"
    for name in expected_write:
        assert reg[name].mutating, f"Skill {name!r} should be mutating"
    for name in expected_read:
        assert not reg[name].mutating, f"Skill {name!r} should be read-only"


def test_skill_specs_have_valid_schema():
    from tools.lr_pilot import skills as sk
    for name, skill in sk.get_registry().items():
        spec = skill.spec
        assert spec.name == name
        assert isinstance(spec.description, str) and spec.description
        params = spec.parameters
        assert isinstance(params, dict)
        assert params.get("type") == "object", f"{name}: schema must be object"
        assert "properties" in params and "required" in params, (
            f"{name}: schema must have properties + required"
        )


def test_skill_get_runner_state_does_not_crash_when_state_absent(tmp_path):
    """Even with no state.json on disk yet, the skill returns ok=True
    with an empty-ish summary — never raises."""
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("get_runner_state", {})
    assert isinstance(out, dict)
    assert "ok" in out


# ── (3) memory ───────────────────────────────────────────────────────────
def test_memory_session_round_trip(tmp_path, monkeypatch):
    from tools.lr_pilot import shared as ps, memory
    monkeypatch.setattr(ps, "LR_PILOT_STATE",    tmp_path / "state",    raising=True)
    monkeypatch.setattr(ps, "LR_PILOT_SESSIONS", tmp_path / "sessions", raising=True)
    monkeypatch.setattr(ps, "SETTINGS_FILE",     tmp_path / "settings.json", raising=True)
    s = memory.new_session("hello", model="llama3.1:8b")
    memory.save_session(s)
    loaded = memory.load_session(s["session_id"])
    assert loaded is not None
    assert loaded["goal"] == "hello"
    listing = memory.list_sessions(limit=5)
    assert any(x["session_id"] == s["session_id"] for x in listing)
    assert memory.delete_session(s["session_id"]) is True
    assert memory.load_session(s["session_id"]) is None


# ── (4) Fake provider for planner tests ──────────────────────────────────
class FakeProvider:
    """Stub :class:`ChatProvider` that replays a pre-canned script.

    Each entry of ``script`` is a (content, tool_calls) tuple, returned
    in order across successive ``chat()`` calls. Lets us drive the
    planner without touching Ollama.
    """
    name = "fake"

    def __init__(self, script):
        self._script = list(script)
        self.calls = []

    def health(self):
        return {"ok": True, "provider": "fake"}

    def chat(self, messages, *, tools=None, model=None,
             temperature=0.2, max_tokens=None, timeout=None,
             on_chunk=None):
        from tools.lr_pilot.providers.base import ChatResponse
        self.calls.append({
            "messages_count": len(messages),
            "tools_count":    len(tools or []),
        })
        if not self._script:
            return ChatResponse(
                ok=True, content="(out of script)", tool_calls=[],
                finish_reason="stop", elapsed_ms=1, model=model or "fake",
            )
        content, tool_calls = self._script.pop(0)
        return ChatResponse(
            ok=True, content=content, tool_calls=tool_calls,
            finish_reason="tool_calls" if tool_calls else "stop",
            elapsed_ms=1, model=model or "fake",
        )


def _isolated_pilot_storage(tmp_path, monkeypatch):
    from tools.lr_pilot import shared as ps
    state_dir = tmp_path / "state"
    sessions_dir = state_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setattr(ps, "LR_PILOT_STATE",    state_dir,             raising=True)
    monkeypatch.setattr(ps, "LR_PILOT_SESSIONS", sessions_dir,          raising=True)
    monkeypatch.setattr(ps, "SETTINGS_FILE",     state_dir / "settings.json", raising=True)


def test_planner_loop_executes_a_tool_call_then_finishes(tmp_path, monkeypatch):
    """The planner must:
       1. Run the tool the model asked for,
       2. Append the result as role="tool",
       3. Take the second model reply as the final answer."""
    _isolated_pilot_storage(tmp_path, monkeypatch)
    from tools.lr_pilot import planner
    from tools.lr_pilot.providers.base import ToolCall

    fake = FakeProvider([
        # Turn 1: model asks for list_processes
        ("", [ToolCall(call_id="t1", name="list_processes", arguments={})]),
        # Turn 2: plain text (final answer)
        ("All clear — no LR processes are running.", []),
    ])
    res = planner.run_chat(goal="anything running?", provider=fake,
                           settings={"max_turns": 5,
                                     "require_confirm_for_writes": True,
                                     "model": "fake", "provider": "fake"})
    assert res["ok"] is True, res
    sess = res["session"]
    assert sess["status"] == "ok"
    # We should have at least: user, assistant(tool_call), tool, assistant(final)
    roles = [m["role"] for m in sess["messages"]]
    assert "tool" in roles, roles
    assert sess["final_answer"].startswith("All clear")
    # Tool call was actually recorded (with elapsed time + result)
    assert sess["tool_calls"], "expected at least one tool_call entry"
    tc = sess["tool_calls"][0]
    assert tc["name"] == "list_processes"
    assert "ok" in tc["result"]


def test_planner_gates_mutating_skill_until_confirmed(tmp_path, monkeypatch):
    """A kill_pid call should park as pending_confirmation — NOT execute."""
    _isolated_pilot_storage(tmp_path, monkeypatch)
    from tools.lr_pilot import planner
    from tools.lr_pilot.providers.base import ToolCall

    fake = FakeProvider([
        ("", [ToolCall(call_id="kp1", name="kill_pid", arguments={"pid": 1234})]),
    ])
    res = planner.run_chat(goal="kill the stuck mdrv", provider=fake,
                           settings={"max_turns": 5,
                                     "require_confirm_for_writes": True,
                                     "model": "fake", "provider": "fake"})
    sess = res["session"]
    assert sess["status"] == "pending_confirmation"
    assert sess["pending"]["name"] == "kill_pid"
    assert sess["pending"]["arguments"]["pid"] == 1234
    # The skill must NOT have run yet — no entry in tool_calls
    assert sess["tool_calls"] == []


def test_planner_halts_at_max_turns(tmp_path, monkeypatch):
    """A runaway model that always emits a tool call gets cut off."""
    _isolated_pilot_storage(tmp_path, monkeypatch)
    from tools.lr_pilot import planner
    from tools.lr_pilot.providers.base import ToolCall

    fake = FakeProvider([
        ("", [ToolCall(call_id=f"t{i}", name="list_processes", arguments={})])
        for i in range(20)
    ])
    res = planner.run_chat(goal="loop", provider=fake,
                           settings={"max_turns": 3,
                                     "require_confirm_for_writes": True,
                                     "model": "fake", "provider": "fake"})
    sess = res["session"]
    assert sess["status"] == "halt_max_turns", sess["status"]
    assert sess["turns_used"] == 3


# ── (5) Provider abstraction ─────────────────────────────────────────────
def test_provider_dispatch_returns_ollama():
    from tools.lr_pilot.providers import get_provider
    from tools.lr_pilot.providers.ollama import OllamaProvider
    p = get_provider("ollama", host="http://example.invalid:11434", model="x")
    assert isinstance(p, OllamaProvider)
    assert p.host == "http://example.invalid:11434"


def test_provider_unknown_raises():
    from tools.lr_pilot.providers import get_provider
    try:
        get_provider("anthropic")
    except ValueError as exc:
        # Error message should:
        #  * mention what was rejected ("anthropic"), AND
        #  * surface what IS supported (so the user knows their options).
        # Earlier wording was "Phase 1 supports: ['ollama']" — kept narrow
        # while only Ollama existed. Now that the OpenAI BYOK provider is
        # in, we assert on the supported-list shape instead so the test
        # tracks the contract (always include the supported names) rather
        # than the obsolete phase-numbering language.
        msg = str(exc).lower()
        assert "anthropic" in msg, f"error should name the rejected provider; got {msg!r}"
        assert "ollama" in msg, f"error should list supported providers; got {msg!r}"
    else:
        raise AssertionError("get_provider('anthropic') should raise")


def test_ollama_provider_health_returns_dict_when_offline(monkeypatch):
    """We never raise on a dead Ollama — we return an ok=False dict."""
    from tools.lr_pilot.providers.ollama import OllamaProvider
    p = OllamaProvider(host="http://127.0.0.1:1", model="x")
    h = p.health()
    assert isinstance(h, dict)
    assert h.get("ok") in (True, False)
    if h.get("ok") is False:
        assert "error" in h


# ── (6) Handler dispatch (no LLM) ────────────────────────────────────────
def test_handlers_dispatch_correct_routes(tmp_path, monkeypatch):
    _isolated_pilot_storage(tmp_path, monkeypatch)
    from tools.lr_pilot import handlers as h

    captured = {}
    def send_json(payload, status=200):
        captured["payload"] = payload
        captured["status"]  = status

    # GET /pilot/skills should produce a non-empty list
    assert h.handle_get("/pilot/skills", send_json) is True
    assert captured["payload"]["ok"] is True
    assert len(captured["payload"]["skills"]) >= 12

    # GET /pilot/sessions on empty storage should still succeed
    captured.clear()
    assert h.handle_get("/pilot/sessions", send_json) is True
    assert captured["payload"]["ok"] is True
    assert captured["payload"]["sessions"] == []

    # POST /pilot/tool_call with a read-only skill executes immediately
    captured.clear()
    body = json.dumps({"name": "list_processes", "arguments": {}})
    assert h.handle_post("/pilot/tool_call", body.encode(), body, send_json) is True
    assert "ok" in captured["payload"]
    assert captured["payload"]["skill"] == "list_processes"

    # POST /pilot/tool_call against a mutating skill without ``force`` is refused
    captured.clear()
    body = json.dumps({"name": "kill_all_lr_processes", "arguments": {}})
    assert h.handle_post("/pilot/tool_call", body.encode(), body, send_json) is True
    assert captured["payload"]["needs_confirm"] is True


# ── Runner ───────────────────────────────────────────────────────────────
def _run(name, fn, **kw):
    try:
        if "tmp_path" in fn.__code__.co_varnames:
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                from pathlib import Path as _P
                kw["tmp_path"] = _P(td)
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
                fn(**kw)
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


class _MonkeyPatch:
    """Tiny stand-in for pytest's monkeypatch (we don't want a hard
    pytest dependency just to run smoke tests)."""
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


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Pilot smoke tests")
    print("=" * 60)
    tests = [
        ("imports clean",                                   test_imports_are_clean),
        ("existing pipeline imports unaffected",            test_existing_pipeline_imports_still_work),
        ("skills registry has expected skills",             test_skills_registry_has_expected_skills),
        ("every skill schema is well-formed",               test_skill_specs_have_valid_schema),
        ("get_runner_state never raises",                   test_skill_get_runner_state_does_not_crash_when_state_absent),
        ("memory: round-trip a session",                    test_memory_session_round_trip),
        ("planner: tool call -> finish",                    test_planner_loop_executes_a_tool_call_then_finishes),
        ("planner: mutating skill is gated",                test_planner_gates_mutating_skill_until_confirmed),
        ("planner: max_turns cuts off",                     test_planner_halts_at_max_turns),
        ("provider dispatch returns Ollama",                test_provider_dispatch_returns_ollama),
        ("provider dispatch refuses unknown",               test_provider_unknown_raises),
        ("ollama health returns dict when offline",         test_ollama_provider_health_returns_dict_when_offline),
        ("handlers dispatch the right routes",              test_handlers_dispatch_correct_routes),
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
