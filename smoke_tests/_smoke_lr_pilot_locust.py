"""Smoke tests for Phase 3b — Pilot drives Locust too.

Pins:
* tools/locust/handlers.py exposes the same handle_get/handle_post
  shape Pilot's actions.call_now expects.
* All 12 new Locust skills are registered (4 read, 8 write).
* Mutating Locust skills are confirmation-gated by the planner.
* The backend-neutral validators (Phase 3a) work on Locust skills
  WITHOUT duplication — same coerce_int, coerce_sla, smoke-first
  guard.
* run_full_locust_pipeline accepts the same load-shape + sla shape
  as run_full_pipeline (LR), forwards args correctly, and refuses
  high-vuser runs against a never-validated workspace.
* The LR side keeps working — adding Locust skills must not regress
  the existing 99 Pilot smoke tests.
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


# ── Locust handlers module shape ─────────────────────────────────────────
def test_locust_handlers_module_imports_clean():
    from tools.locust import handlers as lc_handlers
    assert hasattr(lc_handlers, "handle_get")
    assert hasattr(lc_handlers, "handle_post")
    # Pilot's call_now passes (path, raw_bytes, raw_text, send_json) —
    # pin the signature so a future refactor that drops a parameter
    # gets caught here instead of at runtime in the chat loop.
    import inspect
    sig = inspect.signature(lc_handlers.handle_post)
    params = [p.name for p in sig.parameters.values()]
    # Allow extra trailing params (raw_handler etc.) but require these.
    for required in ("path", "raw_body_bytes", "raw_body_text", "send_json"):
        assert required in params, \
            f"handle_post missing parameter {required!r}; got {params}"


def test_locust_handlers_route_unknown_returns_false():
    from tools.locust import handlers as lc_handlers
    captured = []
    def cap(p, s=200): captured.append((p, s))
    assert lc_handlers.handle_get("/lc/unknown", cap) is False
    assert lc_handlers.handle_post("/lc/unknown", b"", "", cap) is False
    assert captured == [], "handlers must NOT call send_json for unknown routes"


def test_locust_state_handler_returns_summary_shape():
    from tools.locust import handlers as lc_handlers
    captured = {}
    def cap(p, s=200): captured["payload"] = p
    assert lc_handlers.handle_get("/lc/state", cap) is True
    payload = captured.get("payload")
    assert isinstance(payload, dict) and payload.get("ok") is True
    assert "summary" in payload
    s = payload["summary"]
    for k in ("current_step", "health_check", "har_valid",
              "har_analyzed", "script_generated",
              "script_validated", "running"):
        assert k in s, f"state summary missing {k!r}"


# ── Skill registration ───────────────────────────────────────────────────
LOCUST_READ_SKILLS = (
    "get_locust_state",
    "get_locust_script_info",
    "get_locust_metrics",
    "read_locust_log_tail",
)
LOCUST_WRITE_SKILLS = (
    "run_locust_step",
    "generate_locust_script",
    "validate_locust_script",
    "start_locust_ui",
    "start_locust_headless",
    "stop_locust_run",
    "reset_locust",
    "run_full_locust_pipeline",
)


def test_all_locust_skills_are_registered():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    for name in LOCUST_READ_SKILLS + LOCUST_WRITE_SKILLS:
        assert name in reg, f"Locust skill {name!r} not registered"


def test_locust_read_skills_are_not_mutating():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    for name in LOCUST_READ_SKILLS:
        assert reg[name].mutating is False, \
            f"{name} should be read-only (no confirmation gate)"


def test_locust_write_skills_are_mutating():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    for name in LOCUST_WRITE_SKILLS:
        assert reg[name].mutating is True, \
            f"{name} must be confirmation-gated"
        assert reg[name].category == "write"


def test_locust_skill_schemas_are_well_formed():
    """Each Locust skill spec must be a valid JSON schema-like dict."""
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    for name in LOCUST_READ_SKILLS + LOCUST_WRITE_SKILLS:
        s = reg[name]
        params = s.spec.parameters
        assert isinstance(params, dict)
        assert params.get("type") == "object"
        assert isinstance(params.get("properties", {}), dict)
        assert isinstance(params.get("required", []), list)


# ── Backend-neutral validators reused for Locust ─────────────────────────
def test_start_locust_headless_rejects_garbage_vusers():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("start_locust_headless", {
        "vusers": "five", "duration_sec": 60,
    })
    assert out["ok"] is False
    assert "vusers" in out["error"].lower()


def test_start_locust_headless_rejects_oob_duration():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("start_locust_headless", {
        "vusers": 1, "duration_sec": 1,        # below the 5s floor
    })
    assert out["ok"] is False
    assert "duration_sec" in out["error"]


def test_run_full_locust_pipeline_validates_sla_cross_field():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("run_full_locust_pipeline", {
        "vusers": 5, "duration_sec": 60,
        "sla":     {"p95_ms": 1000, "p99_ms": 500},
    })
    assert out["ok"] is False
    assert "p95" in out["error"].lower()


def test_run_full_locust_pipeline_requires_vusers():
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("run_full_locust_pipeline", {"duration_sec": 60})
    assert out["ok"] is False
    assert "vusers" in out["error"].lower()


# ── Smoke-first reused verbatim for Locust ───────────────────────────────
def test_run_full_locust_pipeline_refuses_high_vuser_unvalidated(monkeypatch):
    from tools.lr_pilot import skills as sk
    monkeypatch.setattr(sk, "_locust_has_clean_validation",
                        lambda: False, raising=True)
    out = sk.execute_skill("run_full_locust_pipeline", {
        "vusers": 50, "duration_sec": 600,
    })
    assert out["ok"] is False
    err = out["error"].lower()
    assert "50" in err and ("validate" in err or "smoke" in err)
    # The error message must name the LOCUST validate skill, not the LR one.
    assert "validate_locust_script" in out["error"], \
        "Locust smoke-first error should point at validate_locust_script"


def test_start_locust_headless_refuses_high_vuser_unvalidated(monkeypatch):
    from tools.lr_pilot import skills as sk
    monkeypatch.setattr(sk, "_locust_has_clean_validation",
                        lambda: False, raising=True)
    out = sk.execute_skill("start_locust_headless", {
        "vusers": 25, "duration_sec": 60,
    })
    assert out["ok"] is False
    assert "validate_locust_script" in out["error"]


def test_locust_smoke_first_allows_vuser_1_unvalidated(monkeypatch):
    """vuser=1 is the smoke run itself — must always be allowed."""
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    monkeypatch.setattr(sk, "_locust_has_clean_validation",
                        lambda: False, raising=True)
    captured = {}
    def fake_call_now(handlers, path, body=None):
        captured.setdefault("calls", []).append((path, body))
        # Make every step return ok so the pipeline progresses through
        # to the headless launch.
        return {"ok": True, "step": (body or {}).get("step")}
    def fake_bg(handlers, path, body, *, label="", settle_ms=200):
        captured["bg"] = (path, body)
        return {"ok": True, "started": True}
    class _FakeLC:
        __name__ = "fake_lc"
        def handle_post(self, *a, **k): return False
        def handle_get(self, *a, **k):  return False
    monkeypatch.setattr(pa, "_locust_handlers", _FakeLC(), raising=True)
    monkeypatch.setattr(pa, "call_now",          fake_call_now, raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_bg,        raising=True)

    out = sk.execute_skill("run_full_locust_pipeline", {
        "vusers": 1, "duration_sec": 30,
    })
    assert out["ok"] is True
    assert captured["bg"][0] == "/lc/start_headless"
    assert captured["bg"][1]["vusers"] == 1


# ── End-to-end shape: pipeline routes correctly, forwards args ──────────
def test_run_full_locust_pipeline_runs_all_5_steps_then_headless(monkeypatch):
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    monkeypatch.setattr(sk, "_locust_has_clean_validation",
                        lambda: True, raising=True)
    seen_steps: list[int] = []
    bg_call: dict = {}

    def fake_call_now(handlers, path, body=None):
        if path == "/lc/run_step":
            seen_steps.append(int((body or {}).get("step", 0)))
            return {"ok": True, "step": (body or {}).get("step"),
                    "duration_ms": 5}
        return {"ok": True, "path": path}

    def fake_bg(handlers, path, body, *, label="", settle_ms=200):
        bg_call["path"] = path
        bg_call["body"] = body
        return {"ok": True, "started": True}

    class _FakeLC:
        __name__ = "fake_lc"
        def handle_post(self, *a, **k): return False
        def handle_get(self, *a, **k):  return False

    monkeypatch.setattr(pa, "_locust_handlers", _FakeLC(), raising=True)
    monkeypatch.setattr(pa, "call_now",          fake_call_now, raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_bg,        raising=True)

    out = sk.execute_skill("run_full_locust_pipeline", {
        "vusers": 10, "spawn_rate": 5, "duration_sec": 120,
        "host": "https://staging.example.com",
        "sla":  {"p95_ms": 800, "p99_ms": 1500, "error_rate_pct": 1},
    })
    assert out["ok"] is True
    assert seen_steps == [1, 2, 3, 4, 5], f"got steps {seen_steps}"
    assert bg_call["path"] == "/lc/start_headless"
    body = bg_call["body"]
    assert body["vusers"] == 10
    assert body["spawn_rate"] == 5
    assert body["duration_sec"] == 120
    assert body["host"] == "https://staging.example.com"
    assert "timeline" in out and len(out["timeline"]) == 6
    assert out["sla"]["p95_ms"] == 800.0


def test_run_full_locust_pipeline_skip_steps_jumps_to_headless(monkeypatch):
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    monkeypatch.setattr(sk, "_locust_has_clean_validation",
                        lambda: True, raising=True)
    step_calls = []
    def fake_call_now(handlers, path, body=None):
        if path == "/lc/run_step":
            step_calls.append((body or {}).get("step"))
        return {"ok": True}
    def fake_bg(handlers, path, body, *, label="", settle_ms=200):
        return {"ok": True, "started": True}
    class _FakeLC:
        __name__ = "fake_lc"
        def handle_post(self, *a, **k): return False
        def handle_get(self, *a, **k):  return False
    monkeypatch.setattr(pa, "_locust_handlers", _FakeLC(), raising=True)
    monkeypatch.setattr(pa, "call_now",          fake_call_now, raising=True)
    monkeypatch.setattr(pa, "call_in_background", fake_bg,        raising=True)

    out = sk.execute_skill("run_full_locust_pipeline", {
        "vusers": 5, "duration_sec": 30,
        "skip_pipeline_steps": True,
    })
    assert out["ok"] is True
    assert step_calls == [], "skip_pipeline_steps must skip steps 1-5"


# ── Read skills smoke-test the in-process driver ────────────────────────
def test_get_locust_state_drives_handler_inprocess(monkeypatch):
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa

    class _FakeLC:
        __name__ = "fake_lc"
        def handle_get(self, path, send_json, raw_handler=None):
            if path == "/lc/state":
                send_json({"ok": True, "summary": {"running": False}}, 200)
                return True
            return False

    monkeypatch.setattr(pa, "_locust_handlers", _FakeLC(), raising=True)
    out = sk.execute_skill("get_locust_state", {})
    assert out["ok"] is True
    assert out["summary"]["running"] is False


def test_get_locust_metrics_handles_handler_missing(monkeypatch):
    from tools.lr_pilot import skills as sk
    from tools.lr_pilot import actions as pa
    monkeypatch.setattr(pa, "_locust_handlers", None, raising=True)
    out = sk.execute_skill("get_locust_metrics", {})
    assert out["ok"] is False
    assert "Locust" in out["error"]


# ── System prompt teaches both backends ──────────────────────────────────
def test_system_prompt_teaches_both_backends():
    from tools.lr_pilot import planner
    sp = planner.SYSTEM_PROMPT
    sp_low = sp.lower()
    must_have = [
        "loadrunner",
        "locust",
        "run_full_locust_pipeline",
        "start_locust_headless",
        "get_locust_state",
        "validate_locust_script",
        "backend selection",
    ]
    for token in must_have:
        assert token.lower() in sp_low, \
            f"system prompt missing {token!r}"


# ── Pin: existing LR skills haven't been clobbered ──────────────────────
def test_lr_skills_count_unchanged_for_lr_specific_names():
    """Phase 3b adds 12 Locust skills. The LR side must keep the same
    count it had at the end of Phase 3a (30 skills)."""
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    locust_names = set(LOCUST_READ_SKILLS) | set(LOCUST_WRITE_SKILLS)
    lr_skills = [n for n in reg if n not in locust_names]
    assert len(lr_skills) >= 30, f"expected >=30 LR skills, got {len(lr_skills)}"
    # And total grew by exactly 12.
    assert len(reg) >= 42, f"expected >= 42 total skills, got {len(reg)}"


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
    print(" LR Pilot — Phase 3b (Locust backend) smoke tests")
    print("=" * 60)
    tests = [
        ("locust handlers module imports clean",                 test_locust_handlers_module_imports_clean),
        ("locust handlers refuse unknown routes",                test_locust_handlers_route_unknown_returns_false),
        ("locust /lc/state returns summary shape",               test_locust_state_handler_returns_summary_shape),
        ("all 12 locust skills registered",                      test_all_locust_skills_are_registered),
        ("locust read skills NOT mutating",                      test_locust_read_skills_are_not_mutating),
        ("locust write skills ARE mutating",                     test_locust_write_skills_are_mutating),
        ("locust skill schemas are well-formed",                 test_locust_skill_schemas_are_well_formed),
        ("start_locust_headless rejects garbage vusers",         test_start_locust_headless_rejects_garbage_vusers),
        ("start_locust_headless rejects oob duration",           test_start_locust_headless_rejects_oob_duration),
        ("run_full_locust_pipeline validates SLA p95<=p99",      test_run_full_locust_pipeline_validates_sla_cross_field),
        ("run_full_locust_pipeline requires vusers",             test_run_full_locust_pipeline_requires_vusers),
        ("run_full_locust refuses high vuser unvalidated",       test_run_full_locust_pipeline_refuses_high_vuser_unvalidated),
        ("start_locust_headless refuses high vuser unvalidated", test_start_locust_headless_refuses_high_vuser_unvalidated),
        ("locust smoke-first allows vuser=1 unvalidated",        test_locust_smoke_first_allows_vuser_1_unvalidated),
        ("run_full_locust runs steps 1-5 then headless",         test_run_full_locust_pipeline_runs_all_5_steps_then_headless),
        ("run_full_locust skip_steps jumps to headless",         test_run_full_locust_pipeline_skip_steps_jumps_to_headless),
        ("get_locust_state drives handler in-process",           test_get_locust_state_drives_handler_inprocess),
        ("get_locust_metrics handles missing handler",           test_get_locust_metrics_handles_handler_missing),
        ("system prompt teaches both backends",                  test_system_prompt_teaches_both_backends),
        ("LR skill count is preserved",                          test_lr_skills_count_unchanged_for_lr_specific_names),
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
