"""Smoke tests for the Phase-3a T1 fixes.

Pins:
* A1 — backend-neutral arg coercion + validation (validation.py)
* A2 — run_full_pipeline switched from call_now to call_in_background
* A3 — confirmation gate is idempotent (double-clicked Approve fires
       the skill exactly once)
* B1 — SLA support: build_scenario + run_full_pipeline accept the
       'sla' object, validate p95<=p99, forward it to the backend
* B2 — smoke-first guardrail: high-vuser runs on a never-validated
       workspace are refused with an actionable error

The validators / smoke-first rule are written backend-neutral so the
upcoming Locust skills (Phase 3b) inherit the same rules; this is
also pinned below.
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


# ── A1: argument coercion + validation ───────────────────────────────────
def test_coerce_int_accepts_string_digits():
    from tools.lr_pilot.validation import coerce_int
    assert coerce_int("5", field="vusers", minimum=1, maximum=1000) == 5
    assert coerce_int("  5  ", field="vusers") == 5
    assert coerce_int(5.0, field="vusers") == 5


def test_coerce_int_rejects_bool_string_garbage_and_oob():
    from tools.lr_pilot.validation import coerce_int, ArgError
    for bad in (True, False, "five", "5e3", 5.5, []):
        try:
            coerce_int(bad, field="vusers", minimum=1, maximum=10)
        except ArgError:
            pass
        else:
            raise AssertionError(f"expected ArgError for {bad!r}")
    try:
        coerce_int(0, field="vusers", minimum=1, maximum=10)
    except ArgError as exc:
        assert "≥ 1" in str(exc)
    else:
        raise AssertionError("expected ArgError for vusers=0")
    try:
        coerce_int(11, field="vusers", minimum=1, maximum=10)
    except ArgError as exc:
        assert "≤ 10" in str(exc)
    else:
        raise AssertionError("expected ArgError for vusers=11")


def test_coerce_enum_case_insensitive_returns_canonical():
    from tools.lr_pilot.validation import coerce_enum, EXECUTION_MODES
    assert coerce_enum("HEADLESS", field="execution_mode",
                        choices=EXECUTION_MODES) == "headless"
    assert coerce_enum(" Wlrun ", field="execution_mode",
                        choices=EXECUTION_MODES) == "wlrun"


def test_coerce_scenario_drops_extras_and_nests():
    from tools.lr_pilot.validation import coerce_scenario
    out = coerce_scenario({
        "vusers": "5",
        "duration_sec": 600,
        "extra_garbage": "ignored",
        "scenario": {"ramp_up_sec": 60},     # nested form
    })
    assert out == {"vusers": 5, "duration_sec": 600, "ramp_up_sec": 60}


def test_coerce_sla_validates_cross_field_p95_le_p99():
    from tools.lr_pilot.validation import coerce_sla, ArgError
    out = coerce_sla({"p95_ms": 500, "p99_ms": 1000, "error_rate_pct": "1.5"})
    assert out["p95_ms"] == 500.0
    assert out["p99_ms"] == 1000.0
    assert out["error_rate_pct"] == 1.5
    try:
        coerce_sla({"p95_ms": 1000, "p99_ms": 500})
    except ArgError as exc:
        assert "p95_ms" in str(exc) and "p99_ms" in str(exc)
    else:
        raise AssertionError("expected ArgError for p95 > p99")


def test_skill_run_full_pipeline_rejects_garbage_vusers():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("run_full_pipeline", {"vusers": "five"})
    assert out["ok"] is False
    assert "vusers" in out["error"].lower()


def test_skill_run_full_pipeline_rejects_bad_sla():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("run_full_pipeline", {
        "vusers": 5,
        "sla":     {"p95_ms": 800, "p99_ms": 600},
    })
    assert out["ok"] is False
    assert "p95" in out["error"].lower()


def test_skill_run_full_pipeline_rejects_bad_node_order():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("run_full_pipeline", {
        "vusers": 1,
        "start_from": "verdict",
        "stop_after": "validate",
    })
    assert out["ok"] is False
    assert "start_from" in out["error"]


# ── A2: run_full_pipeline routes through call_in_background ──────────────
def test_run_full_pipeline_uses_background_dispatch(monkeypatch):
    """We patch the in-process action driver so it never actually calls
    the agent; we only assert the SKILL routes through the bg path."""
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    calls = {"now": 0, "bg": 0, "bg_path": None, "bg_body": None}

    def fake_call_in_background(handlers, path, body, *, label="", settle_ms=200):
        calls["bg"]      += 1
        calls["bg_path"]  = path
        calls["bg_body"]  = body
        return {"ok": True, "started": True, "_background": True}

    def fake_call_now(handlers, path, body=None):
        calls["now"] += 1
        return {"ok": True, "called_now": True}

    # Provide a fake handlers module so the action driver doesn't bail
    # with "Target tool is not loaded".
    class _FakeAgentHandlers:
        __name__ = "fake_agent_handlers"
        def handle_post(self, *a, **k):
            return False

    monkeypatch.setattr(pa, "_lr_agent_handlers", _FakeAgentHandlers(),
                        raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_call_in_background,
                        raising=True)
    monkeypatch.setattr(pa, "call_now", fake_call_now, raising=True)
    # Force the smoke probe to PASS so the smoke-first guard isn't what
    # short-circuits the skill.
    monkeypatch.setattr(sk, "_lr_has_clean_validation",
                        lambda: True, raising=True)

    out = sk.execute_skill("run_full_pipeline", {
        "vusers":       5,
        "duration_sec": 60,
        "execution_mode": "headless",
    })
    assert out["ok"] is True
    assert calls["bg"]  == 1, f"expected 1 background call, got {calls['bg']}"
    assert calls["now"] == 0, "run_full_pipeline must NOT use call_now (T1.A2)"
    assert calls["bg_path"] == "/agent/start"
    assert calls["bg_body"]["execution_mode"] == "headless"
    assert calls["bg_body"]["scenario"]["vusers"] == 5


# ── A3: idempotent confirmation gate ─────────────────────────────────────
def test_planner_skips_already_executed_call_id():
    """A confirmed call_id must not fire the skill twice even when the
    planner re-enters the loop with the same id."""
    from tools.lr_pilot import planner

    sess = {"messages": [], "tool_calls": [], "turns_used": 0}
    # Simulate that we already ran call_id="call_xyz" once.
    planner._mark_executed(sess, "call_xyz")
    assert planner._has_already_executed(sess, "call_xyz")
    # A second mark is a no-op (idempotent log).
    planner._mark_executed(sess, "call_xyz")
    assert sess[planner._CONFIRMED_LOG_KEY].count("call_xyz") == 1
    # An unknown id is not flagged as executed.
    assert not planner._has_already_executed(sess, "call_other")


def test_planner_log_has_a_cap():
    from tools.lr_pilot import planner
    sess = {}
    for i in range(150):
        planner._mark_executed(sess, f"call_{i}")
    log = sess[planner._CONFIRMED_LOG_KEY]
    assert len(log) == 100, f"log should be capped at 100, got {len(log)}"
    # We keep the most recent 100 — oldest are evicted.
    assert log[0]  == "call_50"
    assert log[-1] == "call_149"


# ── B1: SLA support is end-to-end ────────────────────────────────────────
def test_run_full_pipeline_schema_exposes_sla():
    from tools.lr_pilot import skills as sk
    spec = sk.get_registry()["run_full_pipeline"].spec
    props = spec.parameters.get("properties") or {}
    assert "sla" in props, "run_full_pipeline schema must expose 'sla'"
    sla_props = (props["sla"].get("properties") or {})
    for f in ("error_rate_pct", "p95_ms", "p99_ms",
              "avg_response_ms", "throughput_rps"):
        assert f in sla_props, f"sla.{f} missing from run_full_pipeline schema"


def test_build_scenario_schema_exposes_sla():
    from tools.lr_pilot import skills as sk
    spec = sk.get_registry()["build_scenario"].spec
    props = spec.parameters.get("properties") or {}
    assert "sla" in props
    sla_props = props["sla"].get("properties") or {}
    assert "p95_ms" in sla_props


def test_run_full_pipeline_forwards_sla_to_backend(monkeypatch):
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    captured = {}

    def fake_bg(handlers, path, body, *, label="", settle_ms=200):
        captured["body"] = body
        return {"ok": True, "started": True}

    class _FakeAgentHandlers:
        __name__ = "fake"
        def handle_post(self, *a, **k):
            return False

    monkeypatch.setattr(pa, "_lr_agent_handlers", _FakeAgentHandlers(),
                        raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_bg, raising=True)
    monkeypatch.setattr(sk, "_lr_has_clean_validation",
                        lambda: True, raising=True)

    out = sk.execute_skill("run_full_pipeline", {
        "vusers": 10, "duration_sec": 300,
        "sla": {"p95_ms": 800, "p99_ms": 1500, "error_rate_pct": 1},
    })
    assert out["ok"] is True
    assert captured["body"]["sla"]["p95_ms"] == 800.0
    assert captured["body"]["sla"]["error_rate_pct"] == 1.0


# ── B2: smoke-first guardrail ────────────────────────────────────────────
def test_smoke_first_allows_vuser_1():
    from tools.lr_pilot.validation import check_smoke_first
    assert check_smoke_first(vusers=1, has_clean_validation=False) is None
    assert check_smoke_first(vusers=None, has_clean_validation=False) is None


def test_smoke_first_refuses_high_vuser_unvalidated():
    from tools.lr_pilot.validation import check_smoke_first
    msg = check_smoke_first(vusers=50, has_clean_validation=False)
    assert msg is not None
    assert "vuser" in msg.lower()
    assert "validate" in msg.lower() or "smoke" in msg.lower()


def test_smoke_first_allows_high_vuser_after_validation():
    from tools.lr_pilot.validation import check_smoke_first
    assert check_smoke_first(vusers=50, has_clean_validation=True) is None


def test_skill_run_full_pipeline_refuses_high_vuser_unvalidated(monkeypatch):
    from tools.lr_pilot import skills as sk
    monkeypatch.setattr(sk, "_lr_has_clean_validation",
                        lambda: False, raising=True)
    out = sk.execute_skill("run_full_pipeline", {
        "vusers": 50, "duration_sec": 600,
    })
    assert out["ok"] is False
    err = out["error"].lower()
    assert "50" in err and ("validate" in err or "smoke" in err)


def test_skill_build_scenario_refuses_high_vuser_unvalidated(monkeypatch):
    from tools.lr_pilot import skills as sk
    monkeypatch.setattr(sk, "_lr_has_clean_validation",
                        lambda: False, raising=True)
    out = sk.execute_skill("build_scenario", {"vusers": 25})
    assert out["ok"] is False
    err = out["error"].lower()
    assert "25" in err and ("validate" in err or "smoke" in err)


def test_skill_run_full_pipeline_smoke_first_allows_when_starting_at_validate(monkeypatch):
    """If the user asks the agent to start AT validate (or earlier),
    the smoke is implicit in the run — we shouldn't refuse."""
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    captured = {}
    def fake_bg(handlers, path, body, *, label="", settle_ms=200):
        captured["called"] = True
        return {"ok": True, "started": True}
    class _FakeAgentHandlers:
        __name__ = "fake"
        def handle_post(self, *a, **k):
            return False
    monkeypatch.setattr(pa, "_lr_agent_handlers", _FakeAgentHandlers(),
                        raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_bg, raising=True)
    monkeypatch.setattr(sk, "_lr_has_clean_validation",
                        lambda: False, raising=True)

    out = sk.execute_skill("run_full_pipeline", {
        "vusers": 50, "duration_sec": 60, "start_from": "validate",
    })
    assert out["ok"] is True
    assert captured.get("called") is True


# ── Backend-neutral pin: validation module has zero LR imports ───────────
def test_validation_module_is_backend_neutral():
    """The whole point of validation.py living separate from skills.py
    is that the upcoming Locust skills (Phase 3b) reuse it verbatim.
    Pin: it must NOT import from any backend (lr_runner / lr_agent /
    lr_recorder / locust)."""
    text = (HERE / "tools" / "lr_pilot" / "validation.py").read_text(encoding="utf-8")
    forbidden = (
        "from tools.lr_runner",
        "from tools.lr_agent",
        "from tools.lr_recorder",
        "from tools.locust",
        "import tools.lr_runner",
        "import tools.lr_agent",
        "import tools.lr_recorder",
        "import tools.locust",
    )
    for token in forbidden:
        assert token not in text, \
            f"validation.py must stay backend-neutral; found {token!r}"


def test_check_smoke_first_takes_a_backend_label():
    """The same helper drives LR today and Locust in 3b. Pin the
    function signature so the upcoming Locust skill can plug in
    with backend_label='Locust' without the validator caring."""
    from tools.lr_pilot.validation import check_smoke_first
    msg = check_smoke_first(
        vusers=10,
        has_clean_validation=False,
        backend_label="Locust",
        validate_skill_name="run_locust_smoke",
        smoke_pipeline_hint="run_full_locust_pipeline with vusers=1",
    )
    assert msg is not None
    assert "Locust" in msg
    assert "run_locust_smoke" in msg


# ── System prompt teaches the new rules ──────────────────────────────────
def test_system_prompt_teaches_smoke_first_and_sla():
    from tools.lr_pilot import planner
    sp = planner.SYSTEM_PROMPT
    sp_low = sp.lower()
    must_have = [
        "smoke-first",
        "sla discipline",
        "load-shape sanity",
        "p95_ms",
        "error_rate_pct",
        "throughput_rps",
        "pacing",
    ]
    for token in must_have:
        assert token.lower() in sp_low, \
            f"system prompt missing {token!r}"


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
    print(" LR Pilot — Phase 3a T1 fixes (universal)")
    print("=" * 60)
    tests = [
        # A1
        ("A1: coerce_int accepts string digits",                    test_coerce_int_accepts_string_digits),
        ("A1: coerce_int rejects bool/garbage/oob",                 test_coerce_int_rejects_bool_string_garbage_and_oob),
        ("A1: coerce_enum is case-insensitive",                     test_coerce_enum_case_insensitive_returns_canonical),
        ("A1: coerce_scenario drops extras + nests",                test_coerce_scenario_drops_extras_and_nests),
        ("A1: coerce_sla cross-checks p95<=p99",                    test_coerce_sla_validates_cross_field_p95_le_p99),
        ("A1: run_full_pipeline rejects garbage vusers",            test_skill_run_full_pipeline_rejects_garbage_vusers),
        ("A1: run_full_pipeline rejects bad SLA",                   test_skill_run_full_pipeline_rejects_bad_sla),
        ("A1: run_full_pipeline rejects bad node order",            test_skill_run_full_pipeline_rejects_bad_node_order),
        # A2
        ("A2: run_full_pipeline routes through call_in_background", test_run_full_pipeline_uses_background_dispatch),
        # A3
        ("A3: planner skips already-executed call_id",              test_planner_skips_already_executed_call_id),
        ("A3: confirmed-id log is capped at 100",                   test_planner_log_has_a_cap),
        # B1
        ("B1: run_full_pipeline schema exposes sla",                test_run_full_pipeline_schema_exposes_sla),
        ("B1: build_scenario schema exposes sla",                   test_build_scenario_schema_exposes_sla),
        ("B1: run_full_pipeline forwards sla",                      test_run_full_pipeline_forwards_sla_to_backend),
        # B2
        ("B2: smoke-first allows vuser=1",                          test_smoke_first_allows_vuser_1),
        ("B2: smoke-first refuses high vuser unvalidated",          test_smoke_first_refuses_high_vuser_unvalidated),
        ("B2: smoke-first allows high vuser after validation",      test_smoke_first_allows_high_vuser_after_validation),
        ("B2: run_full_pipeline refuses high vuser unvalidated",    test_skill_run_full_pipeline_refuses_high_vuser_unvalidated),
        ("B2: build_scenario refuses high vuser unvalidated",       test_skill_build_scenario_refuses_high_vuser_unvalidated),
        ("B2: smoke-first allows when start_from <= validate",      test_skill_run_full_pipeline_smoke_first_allows_when_starting_at_validate),
        # Backend-neutrality + prompt
        ("Pin: validation.py is backend-neutral",                   test_validation_module_is_backend_neutral),
        ("Pin: smoke-first helper accepts backend label",           test_check_smoke_first_takes_a_backend_label),
        ("Pin: system prompt teaches smoke-first + SLA",            test_system_prompt_teaches_smoke_first_and_sla),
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
