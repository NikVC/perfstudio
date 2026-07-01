"""Smoke tests for the LR Pilot persona system.

What this suite pins:
* The personas module exposes the expected catalogue (key + label +
  description + prompt) and a default key the planner can fall back on.
* The default persona (``performance_expert``) reaches the system
  prompt and contains the load-bearing perf-engineering vocabulary
  (Little's Law, percentiles, smoke smells, etc.) so the LLM
  actually inhabits the role.
* Switching personas via settings.persona swaps the top of the
  prompt — but the FIXED capability + hard-rules block (smoke-first,
  SLA discipline, scenario-parameter discipline, both backends)
  still appears regardless. Persona choice cannot weaken safety.
* ``planner.SYSTEM_PROMPT`` is a back-compat alias that stays valid
  for the older smoke suites which read it directly.
* GET /pilot/personas returns the metadata-only list (no prompt
  text leaks to the browser).
* POST /pilot/settings accepts a known persona; rejects an unknown
  one with HTTP 400.
* Resumed sessions (``_build_history``) and brand-new sessions
  (``_initial_messages``) both honour the configured persona.
"""

from __future__ import annotations

import json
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


# ── Catalogue shape ──────────────────────────────────────────────────────
def test_personas_catalogue_has_default_and_alternatives():
    from tools.lr_pilot import personas
    assert isinstance(personas.PERSONAS, dict) and personas.PERSONAS
    # Default must be a real entry — silent fallback can't redirect to
    # something that doesn't exist.
    assert personas.DEFAULT_PERSONA in personas.PERSONAS
    assert personas.DEFAULT_PERSONA == "performance_expert", (
        "performance_expert is the documented default; if you change "
        "it, update shared.py + this test together so the smoke "
        "suite keeps reflecting the production default."
    )
    # Every entry must have label + description + prompt.
    for key, body in personas.PERSONAS.items():
        assert isinstance(body, dict)
        for required in ("label", "description", "prompt"):
            assert body.get(required), f"{key}.{required} is missing"
        assert len(body["prompt"]) > 80, \
            f"{key}.prompt is suspiciously short — did you delete it?"


def test_list_personas_omits_prompt_text():
    """The metadata endpoint must NOT echo the prompt body — it's an
    attack surface (prompt-injection seeds, model regurgitation
    risk) and the browser doesn't need it.
    """
    from tools.lr_pilot import personas
    listed = personas.list_personas()
    assert listed and isinstance(listed, list)
    for entry in listed:
        assert "key" in entry and "label" in entry and "description" in entry
        assert "prompt" not in entry, \
            f"prompt body must NOT leak via list_personas(): saw key {entry.get('key')!r}"


# ── Default persona reaches the system prompt ────────────────────────────
def test_default_system_prompt_carries_perf_expert_voice():
    """Pin a few load-bearing phrases so the persona stays a
    recognisable senior-engineer voice and not generic boilerplate.
    """
    from tools.lr_pilot import planner
    sp = planner.build_system_prompt()
    must_contain = [
        "Principal Performance Engineer",
        "Little's Law",          # mental-model reference
        "Percentiles",            # case-sensitive header line
        "p95",                    # specific percentile cited
        "stress, load, soak, spike, capacity",   # the five test types
        "Evidence-first",         # communication-style stanza
    ]
    missing = [p for p in must_contain if p not in sp]
    assert not missing, f"Default persona is missing perf-engineer markers: {missing}"


def test_default_system_prompt_still_carries_hard_rules():
    """Persona must NOT replace the hard rules — capability overview,
    smoke-first, SLA discipline, scenario-parameter discipline,
    and the both-backends pitch all still need to be there.
    """
    from tools.lr_pilot import planner
    sp = planner.build_system_prompt()
    must_contain = [
        "BACKEND SELECTION",        # the both-backends pitch
        "CAPABILITY OVERVIEW (LoadRunner)",
        "CAPABILITY OVERVIEW (Locust)",
        "HARD RULES",
        "SMOKE-FIRST RULE",         # 9g
        "SLA DISCIPLINE",           # 9h
        "LOAD-SHAPE SANITY",        # 9i
        "SCENARIO-PARAMETER DISCIPLINE",
    ]
    missing = [p for p in must_contain if p not in sp]
    assert not missing, f"Hard rules dropped out of the default prompt: {missing}"


# ── Persona switching swaps the top, keeps the rules ─────────────────────
def test_concise_persona_replaces_voice_keeps_rules():
    from tools.lr_pilot import planner
    sp = planner.build_system_prompt({"persona": "concise"})
    # Concise marker present.
    assert "no-nonsense" in sp.lower(), \
        "concise persona text isn't reaching the prompt"
    # The verbose perf-expert markers must NOT be present (otherwise
    # the persona swap is a no-op).
    assert "Principal Performance Engineer" not in sp
    assert "Little's Law" not in sp
    # But hard rules MUST still be there — safety doesn't depend on
    # the persona the user picked.
    for required in ("HARD RULES", "SMOKE-FIRST RULE", "SLA DISCIPLINE",
                     "BACKEND SELECTION"):
        assert required in sp, \
            f"concise persona stripped {required!r} — that's a regression"


def test_coach_persona_is_explanatory():
    from tools.lr_pilot import planner
    sp = planner.build_system_prompt({"persona": "coach"})
    # The coach persona explicitly defines terms like "smoke" / "soak"
    # / "percentile" — pin one of them so a future edit can't quietly
    # drop the educational tone.
    sp_lower = sp.lower()
    assert "coach" in sp_lower
    assert "define" in sp_lower
    # Hard rules still in place.
    assert "HARD RULES" in sp


def test_unknown_persona_falls_back_to_default():
    """A typo in settings.persona must NOT wedge the agent — the
    builder silently uses the default. (Save-time validation in the
    HTTP handler is a separate gate; this test pins the runtime
    safety net.)
    """
    from tools.lr_pilot import planner
    sp = planner.build_system_prompt({"persona": "totally_made_up_42"})
    assert "Principal Performance Engineer" in sp, \
        "unknown persona key should silently fall back to the default"


# ── Back-compat alias still valid for older suites ───────────────────────
def test_legacy_SYSTEM_PROMPT_alias_is_the_default_build():
    from tools.lr_pilot import planner
    assert isinstance(planner.SYSTEM_PROMPT, str) and planner.SYSTEM_PROMPT
    # Identity check: the alias must reflect the default-persona
    # build, otherwise older suites that read it would test the wrong
    # thing.
    assert planner.SYSTEM_PROMPT == planner.build_system_prompt()
    assert "Principal Performance Engineer" in planner.SYSTEM_PROMPT


# ── _initial_messages / _build_history honour the setting ────────────────
def test_initial_messages_uses_configured_persona():
    from tools.lr_pilot import planner
    msgs = planner._initial_messages("hello", settings={"persona": "concise"})
    assert msgs and msgs[0].role == "system"
    assert "no-nonsense" in msgs[0].content.lower()
    # Hard rules still present in the seed system message.
    assert "HARD RULES" in msgs[0].content


def test_build_history_uses_current_settings_not_session_snapshot():
    """The persona is rebuilt EVERY turn from the live settings, so a
    user who switches persona mid-conversation sees the change on
    the next turn — they don't have to start a new chat.
    """
    from tools.lr_pilot import planner
    fake_session = {
        "session_id": "sess_test",
        "messages": [
            {"role": "user", "content": "what's running?"},
        ],
    }
    msgs_default = planner._build_history(fake_session, settings={"persona": "performance_expert"})
    msgs_concise = planner._build_history(fake_session, settings={"persona": "concise"})
    assert msgs_default[0].role == "system"
    assert msgs_concise[0].role == "system"
    assert "Principal Performance Engineer" in msgs_default[0].content
    assert "Principal Performance Engineer" not in msgs_concise[0].content
    # Subsequent messages survive untouched in both — only the system
    # prompt is the persona-driven slot.
    assert msgs_default[1].content == "what's running?"
    assert msgs_concise[1].content == "what's running?"


# ── Settings layer carries persona ───────────────────────────────────────
def test_load_settings_default_includes_persona():
    from tools.lr_pilot import shared
    s = shared.load_settings()
    assert s.get("persona") == "performance_expert", \
        "default settings must include persona=performance_expert"


def test_public_settings_exposes_persona():
    from tools.lr_pilot import handlers
    pub = handlers._public_settings({"persona": "coach"})
    assert pub.get("persona") == "coach"
    pub_none = handlers._public_settings({})
    assert pub_none.get("persona") == "performance_expert", \
        "missing persona must round-trip as the default, not None"


# ── HTTP handlers: list + set ────────────────────────────────────────────
def _capture():
    holder = {}
    def cap(payload, status=200):
        holder["payload"] = payload
        holder["status"]  = status
    return cap, holder


def test_handle_list_personas_returns_metadata_no_prompt():
    from tools.lr_pilot import handlers
    cap, h = _capture()
    handlers._handle_list_personas(cap)
    p = h["payload"]
    assert p["ok"] is True
    assert isinstance(p["personas"], list) and p["personas"]
    assert p["default"] == "performance_expert"
    assert p["current"]                          # whatever's in settings.json
    for entry in p["personas"]:
        assert "prompt" not in entry, \
            "GET /pilot/personas must not echo prompt bodies to the browser"


def test_handle_set_settings_accepts_known_persona(monkeypatch_compat):
    from tools.lr_pilot import handlers, shared
    cap, h = _capture()
    # Settings file lives under the tool dir; we're not stubbing it — a
    # real save+round-trip is the most honest test.
    handlers._handle_set_settings(json.dumps({"persona": "coach"}), cap)
    p = h["payload"]
    assert p["ok"] is True
    assert p["settings"]["persona"] == "coach"
    # Restore the default so later tests don't run with a dirty settings.json.
    handlers._handle_set_settings(json.dumps({"persona": "performance_expert"}), cap)


def test_handle_set_settings_rejects_unknown_persona(monkeypatch_compat):
    from tools.lr_pilot import handlers
    cap, h = _capture()
    handlers._handle_set_settings(json.dumps({"persona": "bogus_key_xyz"}), cap)
    p = h["payload"]
    assert p["ok"] is False
    assert h["status"] == 400
    assert "persona" in (p.get("error") or "").lower()


# ── Trivial monkeypatch shim so tests that don't need it still run ───────
class _MonkeyPatchCompat:
    def setattr(self, *a, **kw): pass
    def undo(self): pass


def _run(name, fn):
    try:
        kw = {}
        if "monkeypatch_compat" in fn.__code__.co_varnames:
            kw["monkeypatch_compat"] = _MonkeyPatchCompat()
        fn(**kw)
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Pilot — persona system smoke tests")
    print("=" * 60)
    tests = [
        ("personas catalogue: default + alternatives",       test_personas_catalogue_has_default_and_alternatives),
        ("list_personas() omits prompt text",                test_list_personas_omits_prompt_text),
        ("default prompt carries perf-expert voice",         test_default_system_prompt_carries_perf_expert_voice),
        ("default prompt still carries hard rules",          test_default_system_prompt_still_carries_hard_rules),
        ("concise persona replaces voice, keeps rules",      test_concise_persona_replaces_voice_keeps_rules),
        ("coach persona is explanatory",                     test_coach_persona_is_explanatory),
        ("unknown persona falls back to default",            test_unknown_persona_falls_back_to_default),
        ("legacy SYSTEM_PROMPT alias is default build",      test_legacy_SYSTEM_PROMPT_alias_is_the_default_build),
        ("_initial_messages uses configured persona",        test_initial_messages_uses_configured_persona),
        ("_build_history rebuilds from current settings",    test_build_history_uses_current_settings_not_session_snapshot),
        ("load_settings default includes persona",           test_load_settings_default_includes_persona),
        ("_public_settings exposes persona",                 test_public_settings_exposes_persona),
        ("/pilot/personas returns metadata, no prompt",      test_handle_list_personas_returns_metadata_no_prompt),
        ("/pilot/settings accepts a known persona",          test_handle_set_settings_accepts_known_persona),
        ("/pilot/settings rejects unknown persona (400)",    test_handle_set_settings_rejects_unknown_persona),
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
