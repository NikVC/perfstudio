"""Tier 4 smoke — verdict prompt enrichment + `unavailable` verdict.

Pins the contract changes added by Tier 4 to ``verdict_prompt`` and
``nodes/verdict``:

1. **SLA gate is rendered.** When ``metrics["sla"].configured`` is
   True, the prompt MUST include a ``## SLA acceptance gate`` block
   with the operator-supplied thresholds and the SLA status. Without
   this the LLM grades latency on its own prior, which contradicts
   the user's hard thresholds.

2. **Steady-state window is rendered.** When ``metrics["window"]``
   is present (i.e. Tier 1.1 emitted a steady-state slice), the
   prompt MUST mention ramp-up exclusion and the kept-event count
   so the LLM doesn't double-count warm-up effects in its latency
   reasoning.

3. **Per-tx richer columns are rendered.** Headless slowest-tx lines
   MUST surface ``p99``, ``stddev``, ``fail%``, and ``top_error``
   when present — that's the entire point of Tier 1.1 + Tier 1.3,
   and the verdict prompt was the last consumer that didn't see them.

4. **Correlation block is rendered.** When ``agent_state`` carries
   an enhance node with candidate counts, the prompt MUST include
   a ``## Correlation enhancements`` section so the LLM knows the
   agent did dynamic-parameter work (vs a raw HAR replay).

5. **Unavailable verdict is structurally distinct from a model warn.**
   ``parse_verdict("")`` and ``parse_verdict("not json")`` MUST yield
   ``status == "unavailable"`` and ``parsing_error == True``, while
   keeping the legacy ``verdict`` field as ``"warn"`` (UI back-compat).
   ``make_unavailable_verdict`` MUST produce the same shape for
   callers that already know the call failed.

Run::

    python _smoke_lr_verdict_prompt.py
"""

from __future__ import annotations

import os
import sys
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# UTF-8 stdout/stderr shim — see _smoke_io_utf8.py.
import _smoke_io_utf8  # noqa: F401,E402 — side-effect import

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[verdict-prompt-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Fixtures ─────────────────────────────────────────────────────────
def _scenario() -> dict:
    return {
        "scenario_name":   "checkout_smoke",
        "vusers":          25,
        "ramp_up_sec":     30,
        "duration_sec":    600,
        "ramp_down_sec":   30,
        "pacing_sec":      0.0,
        "think_time_mode": "ignore",
        "load_generator":  "localhost",
        "iterations":      0,
        "log_level":       "brief",
    }


def _validation() -> dict:
    return {
        "exit_code":   0,
        "error_count": 0,
        "warn_count":  1,
        "elapsed_sec": 7.4,
        "findings":    [],
    }


def _execution() -> dict:
    return {
        "mode":           "headless",
        "status":         "ok",
        "exit_code":      0,
        "vusers_planned": 25,
        "vusers_spawned": 25,
        "vusers_done":    25,
        "summary": {
            "ok_vusers":       25,
            "error_vusers":    0,
            "total_errors":    0,
            "avg_elapsed_sec": 12.3,
            "min_elapsed_sec": 11.1,
            "max_elapsed_sec": 14.0,
        },
    }


def _report_with_rich_metrics() -> dict:
    """Mirrors what ``stage4_report`` emits post-Tier 1.1/1.2/1.3."""
    return {
        "mode":      "headless",
        "html_path": "",
        "metrics": {
            "mode":            "headless",
            "ok_vusers":       25,
            "vusers_planned":  25,
            "error_vusers":    0,
            "total_errors":    0,
            "avg_elapsed_sec": 12.3,
            "passed":          1480,
            "failed":          20,
            "window": {
                "ramp_up_sec":      30,
                "steady_sec":       540,
                "events_in_window": 1450,
                "events_total":     1500,
            },
            "transactions": [
                {
                    "name":         "checkout_submit",
                    "count":        500,
                    "avg_sec":      1.85,
                    "p50_sec":      1.7,
                    "p90_sec":      2.4,
                    "p95_sec":      2.6,
                    "p99_sec":      3.4,
                    "max_sec":      4.8,
                    "stddev_sec":   0.55,
                    "pass":         482,
                    "fail":         18,
                    "fail_pct":     3.6,
                    "top_error":    {
                        "code":      "26625",
                        "text":      "HTTP 500 from /api/checkout",
                        "share_pct": 88.9,
                    },
                },
                {
                    "name":         "search_query",
                    "count":        500,
                    "avg_sec":      0.42,
                    "p50_sec":      0.39,
                    "p90_sec":      0.61,
                    "p95_sec":      0.72,
                    "p99_sec":      0.95,
                    "max_sec":      1.20,
                    "stddev_sec":   0.18,
                    "pass":         500,
                    "fail":         0,
                    "fail_pct":     0.0,
                    "top_error":    None,
                },
            ],
            "transactions_full_run": [
                {"name": "checkout_submit", "count": 540},
                {"name": "search_query",    "count": 520},
            ],
            "errors_by_code": [
                {
                    "code":  "26625",
                    "count": 18,
                    "top_messages": [
                        {"text": "HTTP 500 from /api/checkout", "count": 16},
                        {"text": "HTTP 502 from /api/checkout", "count": 2},
                    ],
                }
            ],
            "sla": {
                "configured": True,
                "status":     "warn",
                "summary":    "p95 within slack on checkout_submit",
                "thresholds": {
                    "p95_max_sec":         2.5,
                    "p99_max_sec":         3.0,
                    "avg_max_sec":         1.5,
                    "error_rate_max_pct":  2.0,
                },
                "breaches": [
                    {
                        "scope":  "checkout_submit",
                        "axis":   "p95",
                        "actual": 2.6,
                        "limit":  2.5,
                        "status": "warn",
                    },
                    {
                        "scope":  "checkout_submit",
                        "axis":   "p99",
                        "actual": 3.4,
                        "limit":  3.0,
                        "status": "fail",
                    },
                ],
            },
        },
    }


def _agent_state_with_enhance() -> dict:
    return {
        "nodes": {
            "enhance": {
                "status":  "ok",
                "message": "11 candidates",
                "details": {
                    "candidates_count":   14,
                    "candidates_applied": 11,
                    "apply_mode":         "auto",
                },
            },
        },
    }


# ── Test 1: SLA + steady-state + per-tx columns ─────────────────────
def test_prompt_renders_sla_window_and_rich_tx_columns() -> None:
    _say("test_prompt_renders_sla_window_and_rich_tx_columns …")

    from tools.lr_agent.verdict_prompt import build_user_prompt

    prompt = build_user_prompt(
        scenario   = _scenario(),
        validation = _validation(),
        execution  = _execution(),
        report     = _report_with_rich_metrics(),
        agent_state= _agent_state_with_enhance(),
    )

    _check("## SLA acceptance gate" in prompt,
           "SLA acceptance gate header is present in the prompt")
    _check("p95<= 2.5s" in prompt,
           "SLA p95 threshold rendered with the numeric limit")
    _check("p99<= 3.0s" in prompt,
           "SLA p99 threshold rendered with the numeric limit")
    _check("error_rate_max_pct" not in prompt,
           "SLA threshold uses friendly label (not the raw key name)")
    _check("err%<= 2.0" in prompt,
           "SLA error-rate threshold rendered as 'err%' ")
    _check("SLA verdict: WARN" in prompt,
           "SLA verdict status surfaced in caps so the LLM can anchor")
    _check("on checkout_submit" in prompt and "actual=3.4" in prompt,
           "SLA breach detail (axis + actual vs limit) is present")

    _check("## Steady-state window" in prompt,
           "Steady-state window header is present in the prompt")
    _check("Ramp-up excluded: first 30s" in prompt,
           "Steady-state header lists the ramp-up exclusion in seconds")
    _check("Events kept: 1450 of 1500" in prompt,
           "Steady-state block reports kept-vs-total events")

    _check("p99=3.4s" in prompt,
           "Slowest-tx line includes p99 (Tier 1.1)")
    _check("stddev=0.55s" in prompt,
           "Slowest-tx line includes stddev (Tier 1.1)")
    _check("fail%=3.6" in prompt,
           "Slowest-tx line includes fail% (Tier 1.3)")
    _check("top_error=26625" in prompt,
           "Slowest-tx line includes top_error code (Tier 1.3)")
    _check("88.9% of fails" in prompt,
           "Slowest-tx line includes top_error share% (Tier 1.3)")

    _check("HTTP 500 from /api/checkout" in prompt,
           "Top error message text surfaced under errors_by_code "
           "(Tier 1.3 → Tier 4 prompt)")

    _check("## Correlation enhancements" in prompt,
           "Correlation enhancements header is present when "
           "agent_state carries an enhance node")
    _check("Candidates proposed: 14" in prompt
           and "applied: 11" in prompt
           and "apply_mode=auto" in prompt,
           "Correlation block lists proposed/applied counts and apply_mode")

    _check("Load generator: localhost" in prompt,
           "Scenario block lists the load generator (Tier 4 enrichment)")


# ── Test 2: SLA block omitted when not configured ────────────────────
def test_prompt_omits_sla_when_not_configured() -> None:
    _say("test_prompt_omits_sla_when_not_configured …")

    from tools.lr_agent.verdict_prompt import build_user_prompt

    rep = _report_with_rich_metrics()
    rep["metrics"]["sla"] = {"configured": False}

    prompt = build_user_prompt(
        scenario   = _scenario(),
        validation = _validation(),
        execution  = _execution(),
        report     = rep,
    )

    _check("## SLA acceptance gate" not in prompt,
           "no SLA acceptance gate when sla.configured is False")
    # Steady-state still renders (it's independent of SLA configuration).
    _check("## Steady-state window" in prompt,
           "Steady-state still rendered without SLA")


# ── Test 3: Correlation block omitted when no agent_state ────────────
def test_prompt_omits_correlation_when_agent_state_absent() -> None:
    _say("test_prompt_omits_correlation_when_agent_state_absent …")

    from tools.lr_agent.verdict_prompt import build_user_prompt

    prompt = build_user_prompt(
        scenario   = _scenario(),
        validation = _validation(),
        execution  = _execution(),
        report     = _report_with_rich_metrics(),
    )
    _check("## Correlation enhancements" not in prompt,
           "Correlation block is omitted when agent_state is None")


# ── Test 4: Unavailable verdict is structurally distinct ─────────────
def test_unavailable_verdict_is_distinct_from_warn() -> None:
    _say("test_unavailable_verdict_is_distinct_from_warn …")

    from tools.lr_agent.verdict_prompt import (
        make_unavailable_verdict,
        parse_verdict,
    )

    empty = parse_verdict("")
    _check(empty.get("status") == "unavailable",
           "parse_verdict('') sets status='unavailable'")
    _check(empty.get("parsing_error") is True,
           "parse_verdict('') sets parsing_error=True")
    _check(empty.get("verdict") == "warn",
           "parse_verdict('') keeps legacy verdict='warn' "
           "(UI back-compat)")
    _check(empty.get("score") == 0,
           "parse_verdict('') uses score=0 to flag 'no model' "
           "(distinct from a real warn @ 50)")
    _check(empty.get("parsing_kind") == "empty",
           "parse_verdict('') tags reason_kind='empty'")

    junk = parse_verdict("not even close to JSON {{{")
    _check(junk.get("status") == "unavailable",
           "parse_verdict(garbage) sets status='unavailable'")
    _check(junk.get("parsing_kind") == "parse_error",
           "parse_verdict(garbage) tags reason_kind='parse_error'")

    good = parse_verdict('{"verdict":"pass","score":92,"headline":"ok"}')
    _check(good.get("status") == "pass",
           "parse_verdict(good json) mirrors verdict into status")
    _check(good.get("parsing_error") is False,
           "parse_verdict(good json) sets parsing_error=False")
    _check(good.get("score") == 92,
           "parse_verdict(good json) preserves score")

    explicit = make_unavailable_verdict("Ollama unreachable.",
                                        reason_kind="ollama_unavailable")
    _check(explicit.get("status") == "unavailable"
           and explicit.get("parsing_error") is True
           and explicit.get("parsing_kind") == "ollama_unavailable",
           "make_unavailable_verdict yields the unavailable shape "
           "with the supplied reason_kind")


# ── Test 5: System prompt enforces SLA precedence ────────────────────
def test_system_prompt_lists_sla_override_rule() -> None:
    _say("test_system_prompt_lists_sla_override_rule …")

    from tools.lr_agent.verdict_prompt import SYSTEM_PROMPT

    _check("SLA acceptance gate" in SYSTEM_PROMPT,
           "SYSTEM_PROMPT references the SLA acceptance gate so "
           "the LLM knows to anchor on it")
    _check("OVERRIDES" in SYSTEM_PROMPT,
           "SYSTEM_PROMPT explicitly says SLA OVERRIDES subjective feel")
    _check("steady-state" in SYSTEM_PROMPT.lower(),
           "SYSTEM_PROMPT mentions steady-state windowing")
    _check("top_error" in SYSTEM_PROMPT,
           "SYSTEM_PROMPT mentions top_error so the LLM cites it")


# ── Driver ───────────────────────────────────────────────────────────
def main() -> int:
    test_prompt_renders_sla_window_and_rich_tx_columns()
    test_prompt_omits_sla_when_not_configured()
    test_prompt_omits_correlation_when_agent_state_absent()
    test_unavailable_verdict_is_distinct_from_warn()
    test_system_prompt_lists_sla_override_rule()

    if _FAILURES:
        print("")
        print(f"[verdict-prompt-smoke] FAILED — {len(_FAILURES)} "
              f"assertion(s) failed:")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("")
    print("[verdict-prompt-smoke] OK — all 5 test functions passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
