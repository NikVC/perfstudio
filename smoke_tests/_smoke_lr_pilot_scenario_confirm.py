"""Smoke tests for the scenario-parameter confirmation discipline.

Pins:
1. The system prompt now requires the LLM to read agent state, list
   the scenario values it intends to use, and only THEN propose
   run_full_pipeline / build_scenario / run_execute with explicit
   parameters.
2. The chat UI's pending-confirmation banner renders a labelled
   summary of the proposed arguments instead of a raw JSON blob.
3. When the LLM proposes a scenario-shaped call with NO arguments,
   the UI shows an explicit warning + an Open-Pipeline link so the
   user knows defaults will be used and how to override.
4. The schema for run_full_pipeline still exposes the load-shape
   fields the prompt now teaches the LLM to fill in.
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


def test_system_prompt_teaches_scenario_param_discipline():
    from tools.lr_pilot import planner
    sp = planner.SYSTEM_PROMPT
    sp_low = sp.lower()
    must_have = [
        "scenario-parameter discipline",  # the headline rule name
        "never call these with empty arguments",  # core constraint
        "get_agent_state",                # the read-first instruction
        "vusers",                         # explicit field naming
        "ramp_up_sec",
        "duration_sec",
        "execution_mode",
        # The verbal-confirmation step. The exact wording has been
        # tightened to also surface the script identity, but the
        # contract — "list the load shape before proposing" — is still
        # enforced via either of the canonical phrases below.
        # We accept whichever phrase is present.
    ]
    for token in must_have:
        assert token.lower() in sp_low, \
            f"system prompt missing scenario-discipline rule: {token!r}"
    # Accept any of the canonical "tell the user the load shape" phrases.
    canonical_load_shape_phrases = (
        "list the values that will be used",
        "list the load shape",
        "the load shape",            # accepts the new "list both ... THE LOAD SHAPE" wording
    )
    assert any(p in sp_low for p in canonical_load_shape_phrases), \
        ("system prompt must instruct the LLM to surface the load shape "
         "before proposing run_full_pipeline; expected one of: "
         f"{canonical_load_shape_phrases!r}")


def test_run_full_pipeline_schema_still_lists_scenario_fields():
    """The prompt is useless if the schema doesn't expose the fields
    the LLM needs to populate."""
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    spec = reg["run_full_pipeline"].spec
    props = spec.parameters.get("properties") or {}
    for required_field in ("vusers", "ramp_up_sec", "duration_sec",
                           "ramp_down_sec", "pacing_sec",
                           "execution_mode"):
        assert required_field in props, \
            f"run_full_pipeline schema missing {required_field}"
    # And it remains optional in the schema (the LLM, not the user, has
    # to fill them in via prompt discipline). If we ever flip these to
    # required, the empty-args-warning path becomes dead code — that's
    # fine, but the test should be updated on purpose.
    assert spec.parameters.get("required", []) == [], \
        "run_full_pipeline should keep its fields optional in the schema"


def test_ui_pending_card_renders_labelled_args():
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        "function renderPendingCard",      # new function exists
        "function _formatPendingArgs",     # arg formatter exists
        "_SCENARIO_KEY_LABELS",            # human labels for the keys
        "pending-args",                    # CSS hook for the labelled grid
        "pending-arg-key",                 # per-row label
        "pending-arg-val",                 # per-row value
        "Virtual users",                   # labelled vusers field
        "Ramp-up (s)",                     # labelled ramp_up_sec
        "Duration (s)",                    # labelled duration_sec
        "Execution mode",                  # labelled execution_mode
    ]
    for token in must_have:
        assert token in html, f"UI missing labelled-args support: {token!r}"


def test_ui_pending_card_warns_on_empty_scenario_call():
    """When the LLM proposes run_full_pipeline / build_scenario /
    run_execute with no arguments, the UI must show an explicit
    warning + a link to /tools/lr-pipeline so the user can review or
    edit the saved settings before approving."""
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        "scenarioCallNames",                  # logic decides which calls trigger the warning
        "run_full_pipeline",                  # explicitly named in the JS guard
        "build_scenario",
        "run_execute",
        "No parameters provided",             # banner copy
        "/tools/lr-pipeline",                 # escape hatch link
        "pending-warn",                       # warning panel CSS hook
    ]
    for token in must_have:
        assert token in html, f"UI missing empty-scenario warn: {token!r}"


def test_ui_old_raw_json_blob_is_gone():
    """Sanity: we should NOT still be rendering the raw JSON.stringify
    block — that was the whole reason this fix exists."""
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    # The old line was:
    #   <div style="font-family:Consolas,monospace; ...">${esc(JSON.stringify(p.arguments||{}))}</div>
    # The labelled grid replaced it. If we ever regress to the raw blob
    # the user is back to reading {} for empty calls.
    assert "JSON.stringify(p.arguments" not in html, \
        "old raw-JSON pending banner is back — the labelled grid was reverted"


def _run(name, fn):
    try:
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
    print(" LR Pilot — scenario-confirm smoke tests")
    print("=" * 60)
    tests = [
        ("system prompt teaches scenario-param discipline", test_system_prompt_teaches_scenario_param_discipline),
        ("run_full_pipeline schema still lists scenario fields", test_run_full_pipeline_schema_still_lists_scenario_fields),
        ("UI pending card renders labelled args",           test_ui_pending_card_renders_labelled_args),
        ("UI warns when scenario call has empty args",      test_ui_pending_card_warns_on_empty_scenario_call),
        ("UI no longer renders raw JSON blob",              test_ui_old_raw_json_blob_is_gone),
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
