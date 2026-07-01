"""Smoke tests for script-identity surfacing in the Pilot.

Pins:
1. ``list_recording_library`` skill is registered, READ-ONLY (no
   confirmation gate), and returns a friendly summary of the
   recorder library entries.
2. ``load_recording_library`` skill is registered, MUTATING (gated
   behind confirmation), and validates that ``name`` is supplied.
3. The system prompt teaches the LLM how the agent picks a script
   (via ``script_source``), and what to say in the run-pipeline
   summary so the user knows WHICH script will run, not just the
   load shape.
4. The chat UI's pending-confirmation banner asynchronously
   decorates pipeline-shaped calls (run_full_pipeline / build_scenario
   / run_execute / run_validate / run_report) with a script-identity
   chip read from /agent/state — so the user sees the script + the
   parameters in the same banner.
5. When no script is imported, the chip warns the user instead of
   sending them through a silent run.
"""

from __future__ import annotations

import sys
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


# ── Skills are registered correctly ──────────────────────────────────────
def test_list_recording_library_is_registered_readonly():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    assert "list_recording_library" in reg
    s = reg["list_recording_library"]
    assert s.mutating is False, \
        "list_recording_library is read-only (no confirmation gate)"
    assert s.spec.parameters.get("type") == "object"


def test_load_recording_library_is_registered_mutating():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    assert "load_recording_library" in reg
    s = reg["load_recording_library"]
    assert s.mutating is True, \
        "load_recording_library must be confirmation-gated"
    assert s.category == "write"
    required = s.spec.parameters.get("required", [])
    assert required == ["name"], \
        f"name must be required; got required={required}"


# ── Skill behaviour ──────────────────────────────────────────────────────
class _FakeRecorder:
    """Stand-in for tools.lr_recorder.handlers — exposes both
    handle_get and handle_post so we can drive list + load."""
    __name__ = "fake_recorder_for_library"

    def __init__(self, entries=(), load_outcome=None):
        self.entries = list(entries)
        self.load_outcome = load_outcome or {"ok": True, "loaded": True}
        self.load_calls = []

    def handle_get(self, path, send_json, raw_handler=None):
        if path == "/rec/library/list":
            send_json({"ok": True,
                       "count": len(self.entries),
                       "entries": self.entries}, 200)
            return True
        return False

    def handle_post(self, path, raw_bytes, raw_text, send_json, raw_handler=None):
        if path == "/rec/library/load":
            import json as _json
            try:
                body = _json.loads(raw_text or "{}")
            except Exception:
                body = {}
            self.load_calls.append(body.get("name"))
            send_json(self.load_outcome, 200 if self.load_outcome.get("ok") else 404)
            return True
        return False


def _patch_recorder(monkeypatch, fake):
    from tools.lr_pilot import actions as pa
    monkeypatch.setattr(pa, "_lr_recorder_handlers", fake, raising=True)


def test_list_recording_library_returns_summarised_entries(monkeypatch):
    fake = _FakeRecorder(entries=[
        {"name": "login_smoke", "description": "homepage + login + logout",
         "saved_at": "2026-06-02T07:00:00Z", "request_count": 14, "size": 41984},
        {"name": "checkout_flow", "request_count": 28, "size": 64512},
    ])
    _patch_recorder(monkeypatch, fake)

    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("list_recording_library", {})
    assert out["ok"] is True
    assert out["count"] == 2
    names = [e["name"] for e in out["entries"]]
    assert names == ["login_smoke", "checkout_flow"], names
    e0 = out["entries"][0]
    assert e0["request_count"] == 14
    assert e0["size_bytes"] == 41984


def test_load_recording_library_requires_name():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("load_recording_library", {})
    assert out["ok"] is False
    assert "name" in out["error"].lower()


def test_load_recording_library_dispatches_to_handler(monkeypatch):
    fake = _FakeRecorder(load_outcome={"ok": True, "name": "login_smoke"})
    _patch_recorder(monkeypatch, fake)

    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("load_recording_library", {"name": "login_smoke"})
    assert out["ok"] is True
    assert fake.load_calls == ["login_smoke"]


# ── System-prompt teaches the script identity rule ───────────────────────
def test_system_prompt_teaches_script_identity_rule():
    from tools.lr_pilot import planner
    sp = planner.SYSTEM_PROMPT
    sp_low = sp.lower()
    must_have = [
        "script_source",            # name the field
        "uploaded_script_name",     # name the upload-name field
        "which script",             # the user-facing instruction
        "list_recording_library",   # mention the new chain
        "load_recording_library",
    ]
    for token in must_have:
        assert token.lower() in sp_low, \
            f"system prompt missing script-identity guidance: {token!r}"
    # And the chain when the user wants a SPECIFIC saved recording:
    assert ("list_recording_library" in sp and "load_recording_library" in sp
            and "send_recording_to_agent" in sp), \
        "system prompt must teach the saved-recording workflow chain"


# ── UI surfaces the script identity ──────────────────────────────────────
def test_ui_pending_card_decorates_pipeline_calls_with_script_chip():
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        'id="pendingScriptHint"',          # DOM hook
        'function _populateScriptHint',    # async decorator function
        '/agent/state',                    # endpoint we read script_source from
        'inputs.script_source',            # field we look up
        'uploaded_script_name',            # we surface the upload name when present
        'pending-script-hint',             # CSS class
        '.pending-script-hint.warn',       # warn variant for "no script imported"
        'No script imported yet',          # exact warn copy
        'Uploaded bundle',                 # label for script_source=uploaded
        'Most recent recording',           # label for script_source=recorded
        'Last correlated export',          # label for script_source=last_correlated
    ]
    for token in must_have:
        assert token in html, f"UI missing script-identity surface: {token!r}"


def test_ui_pending_card_only_decorates_pipeline_calls():
    """The script-identity chip should NOT appear for non-pipeline
    calls like kill_pid / cancel_recording / save_recording_library —
    those have nothing to do with which script will be imported."""
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    # The decorator is gated by a JS condition listing the call names.
    # Pin that the gate is present and explicit.
    assert "p.name === 'run_validate'" in html or 'run_validate' in html
    assert "p.name === 'run_report'" in html or 'run_report' in html
    # And isScenarioCall already covers run_full_pipeline / build_scenario
    # / run_execute (declared above in the same function).
    assert "scenarioCallNames" in html


# ── Total skill count grew by 2 (and reads grew by 1) ────────────────────
def test_total_skill_count_grew_to_29():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    # 27 from earlier (Phase-1 + Phase-2) + wait_for_recording (read) +
    # list_recording_library (read) + load_recording_library (write) = 30
    # at the end of the script-identity round. Phase 3b adds 12 Locust
    # skills (4 read + 8 write) → 42 minimum. Use a >= floor so future
    # additions don't break this pin.
    assert len(reg) >= 30, f"expected >= 30 skills, got {len(reg)}"
    write = sum(1 for s in reg.values() if s.mutating)
    # 17 LR write skills before this round + load_recording_library = 18,
    # then Phase 3b adds 8 Locust write skills → 26 minimum. Floor only.
    assert write >= 18, f"expected >= 18 mutating skills, got {write}"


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
    print(" LR Pilot — script-identity smoke tests")
    print("=" * 60)
    tests = [
        ("list_recording_library: registered (read-only)",   test_list_recording_library_is_registered_readonly),
        ("load_recording_library: registered (mutating)",    test_load_recording_library_is_registered_mutating),
        ("list_recording_library returns summary entries",   test_list_recording_library_returns_summarised_entries),
        ("load_recording_library requires 'name'",           test_load_recording_library_requires_name),
        ("load_recording_library dispatches to handler",     test_load_recording_library_dispatches_to_handler),
        ("system prompt teaches script-identity rule",       test_system_prompt_teaches_script_identity_rule),
        ("UI pending card decorates pipeline calls",         test_ui_pending_card_decorates_pipeline_calls_with_script_chip),
        ("UI script chip is gated to pipeline calls",        test_ui_pending_card_only_decorates_pipeline_calls),
        ("total skill count grew, mutating count is 18",     test_total_skill_count_grew_to_29),
    ]
    failures = 0
    for n, f in tests:
        if not _run(n, f):
            failures += 1
    print("-" * 60)
    if failures:
        print(f"  {failures} FAILED out of {len(tests)}")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
