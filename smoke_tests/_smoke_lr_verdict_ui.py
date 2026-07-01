"""Regression smoke for two verdict-related fixes the user reported:

1. **Pipeline page didn't show the verdict** even when the agent's
   verdict node had run successfully. The agent state had a fully
   populated ``state.verdict = {verdict, score, headline, findings,
   model, ...}`` dict (PASS 100/100 from qwen2.5-coder:7b in the
   user's run), but the Pipeline JS was reading
   ``verdict.summary`` — a non-existent field — so the UI rendered
   "Verdict: PASS — " with an empty body. Users assumed Ollama
   hadn't run.

2. **No way to re-run JUST the verdict.** When Ollama was offline at
   run-time, or the first call timed out on cold-start, the user
   had to re-run the WHOLE pipeline (validate + execute + report)
   to get a verdict. Adding ``POST /agent/rerun_verdict`` lets the
   Pipeline page surface a one-click recovery.

These tests are pure unit-level — no live Ollama required. We mock
the verdict node's ``run`` so the handler tests don't need a
running model.

Run::

    python _smoke_lr_verdict_ui.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[verdict-ui-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: Pipeline page reads the right verdict fields ─────────────────

def test_pipeline_html_renders_headline_score_model_not_summary() -> None:
    """The Pipeline JS must read ``verdict.headline`` (NOT
    ``verdict.summary``), include a score chip, and surface the
    model + tokens/sec meta — matching the agent state shape."""
    _say("test_pipeline_html_renders_headline_score_model_not_summary …")
    src = Path(os.path.join(HERE, "static",
                            "lr_pipeline.html")).read_text(encoding="utf-8")

    # Strip JS line comments (``// ...``) before searching — we keep
    # an explanatory comment that mentions the old buggy field name so
    # a future refactor doesn't accidentally reintroduce it. The check
    # is "is verdict.summary referenced in CODE?", not "is the string
    # anywhere in the file at all?".
    src_no_comments = "\n".join(
        # Drop everything from a leading ``//`` to the EOL. Doesn't
        # try to be clever about ``//`` inside strings — there are
        # none on the lines that matter (the verdict block uses
        # template-literals, never raw ``//``).
        (line.split("//", 1)[0] if line.lstrip().startswith("//")
         else line)
        for line in src.splitlines()
    )
    _check("verdict.summary" not in src_no_comments,
           "Pipeline JS no longer reads the non-existent verdict.summary "
           "field (was the root cause of the empty verdict UI)")
    _check("verdict.headline" in src,
           "Pipeline JS reads verdict.headline (matches agent state shape)")
    _check("verdict.score" in src,
           "Pipeline JS surfaces verdict.score so PASS 100/100 is visible")
    _check("verdict.model" in src,
           "Pipeline JS surfaces verdict.model so users see which "
           "Ollama model produced the verdict")
    _check("verdict.findings" in src,
           "Pipeline JS surfaces verdict.findings (top 3) inline")
    _check("verdict.elapsed_ms" in src,
           "Pipeline JS surfaces verdict.elapsed_ms so users see how "
           "long Ollama took (helps diagnose timeouts on the next run)")


def test_pipeline_html_has_rerun_verdict_button_and_handler() -> None:
    """User-recovery surface: a button when verdict ran (re-roll for
    a fresh narration) AND when verdict was skipped (Ollama was
    offline / cold). Plus a click handler that POSTs to the new
    /agent/rerun_verdict endpoint."""
    _say("test_pipeline_html_has_rerun_verdict_button_and_handler …")
    src = Path(os.path.join(HERE, "static",
                            "lr_pipeline.html")).read_text(encoding="utf-8")

    _check('id="rerunVerdictBtn"' in src,
           "Pipeline page renders a 'rerunVerdictBtn' button in the "
           "Analyze step's info area")
    _check("/agent/rerun_verdict" in src,
           "Pipeline page POSTs to /agent/rerun_verdict")
    _check("_onRerunVerdictClick" in src,
           "Pipeline page wires _onRerunVerdictClick handler")
    _check("verdictNode.status === 'running'" in src,
           "Pipeline page shows a spinner while the verdict node is "
           "actively running (covers cold-start latency)")
    _check("verdictNode.status === 'skipped'" in src,
           "Pipeline page surfaces a 'verdict skipped' state with the "
           "reason from nodes.verdict.message (Ollama offline / cold)")


def test_spinner_css_is_defined_for_pipeline() -> None:
    """The verdict-running card uses a ``.spinner`` element. Without a
    matching CSS rule it would render as an invisible empty span and
    the user would see "Asking Ollama for a verdict…" with no visible
    progress hint."""
    _say("test_spinner_css_is_defined_for_pipeline …")
    src = Path(os.path.join(HERE, "static",
                            "lr_pipeline.html")).read_text(encoding="utf-8")
    _check(".spinner {" in src,
           ".spinner CSS rule is defined")
    _check("@keyframes spinSpin" in src,
           "@keyframes spinSpin animation is declared so the spinner "
           "actually rotates")


# ── Test 2: /agent/rerun_verdict endpoint behaves correctly ──────────────

def test_rerun_verdict_handler_routes_correctly() -> None:
    """The new /agent/rerun_verdict path must be wired into
    ``handle_post`` and dispatched to ``_handle_rerun_verdict``."""
    _say("test_rerun_verdict_handler_routes_correctly …")
    src = Path(os.path.join(HERE, "tools", "lr_agent",
                            "handlers.py")).read_text(encoding="utf-8")

    _check('"/agent/rerun_verdict"' in src,
           "/agent/rerun_verdict route is registered in handle_post")
    _check("_handle_rerun_verdict" in src,
           "_handle_rerun_verdict is defined in handlers.py")


def test_rerun_verdict_refuses_when_running() -> None:
    """If a pipeline run is currently in flight, /agent/rerun_verdict
    must refuse with 409 — running the verdict node concurrently
    with the graph would race on state.verdict."""
    _say("test_rerun_verdict_refuses_when_running …")
    from http import HTTPStatus
    from tools.lr_agent import handlers as agent_handlers

    sent = []
    def fake_send_json(payload, status=HTTPStatus.OK):
        sent.append((payload, status))

    orig_running = agent_handlers.runner_mod.is_running
    orig_load    = agent_handlers.load_state
    agent_handlers.runner_mod.is_running = lambda: True
    agent_handlers.load_state            = lambda: {"nodes": {}}
    try:
        agent_handlers._handle_rerun_verdict(fake_send_json)
        payload, status = sent[-1]
        _check(status == HTTPStatus.CONFLICT,
               f"refused with 409 CONFLICT (got {status})")
        _check(payload.get("ok") is False,
               "ok=False so the UI shows the error inline")
        _check("running" in (payload.get("error") or "").lower(),
               "error message mentions the agent is running")
    finally:
        agent_handlers.runner_mod.is_running = orig_running
        agent_handlers.load_state            = orig_load


def test_rerun_verdict_refuses_when_no_report() -> None:
    """If there's no completed report, refuse with 409 — the verdict
    needs report metrics; running it against an empty state would
    just produce a hallucinated "no data" verdict."""
    _say("test_rerun_verdict_refuses_when_no_report …")
    from http import HTTPStatus
    from tools.lr_agent import handlers as agent_handlers

    sent = []
    def fake_send_json(payload, status=HTTPStatus.OK):
        sent.append((payload, status))

    orig_running = agent_handlers.runner_mod.is_running
    orig_load    = agent_handlers.load_state
    agent_handlers.runner_mod.is_running = lambda: False
    agent_handlers.load_state            = lambda: {
        "nodes": {"report": {"status": "not_started"}}
    }
    try:
        agent_handlers._handle_rerun_verdict(fake_send_json)
        payload, status = sent[-1]
        _check(status == HTTPStatus.CONFLICT,
               f"refused with 409 CONFLICT when report not done "
               f"(got {status})")
        _check(payload.get("report_status") == "not_started",
               "response includes the actual report_status so the UI "
               "can hint what's missing")
    finally:
        agent_handlers.runner_mod.is_running = orig_running
        agent_handlers.load_state            = orig_load


def test_rerun_verdict_invokes_node_and_persists_state() -> None:
    """Happy path: report.status='ok', not running. The handler
    should call the verdict node's run(state), save_state, and
    surface the headline + score in the response."""
    _say("test_rerun_verdict_invokes_node_and_persists_state …")
    from http import HTTPStatus
    from tools.lr_agent import handlers as agent_handlers

    state_snapshot = {
        "nodes": {"report": {"status": "ok"}},
    }
    saved_states = []

    def fake_load_state():
        # Return a deep-copied dict so the handler can mutate it
        # without poisoning the next test.
        return json.loads(json.dumps(state_snapshot))

    def fake_save_state(state):
        saved_states.append(json.loads(json.dumps(state)))

    def fake_verdict_run(state):
        state["verdict"] = {
            "verdict":  "pass",
            "score":    92,
            "headline": "Re-run completed cleanly.",
            "findings": [],
            "model":    "qwen2.5-coder:7b",
            "elapsed_ms": 12345,
        }
        return {}

    sent = []
    def fake_send_json(payload, status=HTTPStatus.OK):
        sent.append((payload, status))

    orig_running = agent_handlers.runner_mod.is_running
    orig_load    = agent_handlers.load_state
    orig_save    = agent_handlers.save_state
    agent_handlers.runner_mod.is_running = lambda: False
    agent_handlers.load_state            = fake_load_state
    agent_handlers.save_state            = fake_save_state

    # Patch the verdict node imported lazily inside the handler.
    import tools.lr_agent.nodes.verdict as verdict_mod
    orig_verdict_run = verdict_mod.run
    verdict_mod.run = fake_verdict_run
    try:
        agent_handlers._handle_rerun_verdict(fake_send_json)
        payload, status = sent[-1]
        _check(status == HTTPStatus.OK,
               f"happy path returns 200 OK (got {status})")
        _check(payload.get("ok") is True, "ok=True on happy path")
        _check(len(saved_states) == 1,
               "save_state called exactly once after the verdict ran "
               "(got {} call(s))".format(len(saved_states)))
        v = payload.get("verdict") or {}
        _check(v.get("verdict") == "pass",
               "response.verdict.verdict surfaces the new verdict")
        _check(v.get("score") == 92,
               "response.verdict.score surfaces the new score")
        _check("PASS (92/100)" in (payload.get("message") or ""),
               "response.message has the human-readable summary "
               "the UI banner can show without further parsing")
    finally:
        agent_handlers.runner_mod.is_running = orig_running
        agent_handlers.load_state            = orig_load
        agent_handlers.save_state            = orig_save
        verdict_mod.run                      = orig_verdict_run


# ── Driver ───────────────────────────────────────────────────────────────

def main() -> int:
    tests = (
        test_pipeline_html_renders_headline_score_model_not_summary,
        test_pipeline_html_has_rerun_verdict_button_and_handler,
        test_spinner_css_is_defined_for_pipeline,
        test_rerun_verdict_handler_routes_correctly,
        test_rerun_verdict_refuses_when_running,
        test_rerun_verdict_refuses_when_no_report,
        test_rerun_verdict_invokes_node_and_persists_state,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")

    if _FAILURES:
        print(f"\n[verdict-ui-smoke] FAILED: {len(_FAILURES)} assertion(s)")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[verdict-ui-smoke] OK: all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
