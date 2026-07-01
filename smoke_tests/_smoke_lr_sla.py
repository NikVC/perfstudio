"""Tier 1.2 smoke — SLA acceptance criteria.

Pins five behaviours:

1. **Form validation** of the new ``sla`` block in the scenario
   form. Out-of-range numbers are rejected loudly; empty axes are
   silently dropped (so an unset axis means "no SLA on that axis").

2. **`evaluate_sla` correctness.** The 3-state pass / warn / fail
   classifier gates on ``WARN_SLACK`` (25 %) — at threshold = pass,
   slightly over = warn, far over = fail. The aggregate verdict is
   the worst of any per-axis or global outcome.

3. **Empty SLA = "not configured"** so the report doesn't print a
   misleading "PASS" for runs that had no acceptance gate.

4. **Stage 4 message includes the SLA verdict** when configured.

5. **Pipeline UI form has the four SLA inputs and sends them** in
   the ``/agent/start`` body's ``scenario.sla`` block.

Run::

    python _smoke_lr_sla.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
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
    print(f"[sla-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: form validator ───────────────────────────────────────
def test_form_validator_accepts_sla_dict() -> None:
    _say("test_form_validator_accepts_sla_dict …")
    from tools.lr_runner.steps.stage1_scenario import _validate_form

    ok, err, clean = _validate_form({
        "sla": {"p95_max_sec": 2.0, "error_rate_max_pct": 1.0,
                "p99_max_sec": "", "avg_max_sec": None},
    })
    _check(ok, f"valid SLA passes: {err}")
    _check("sla" in clean, "sla key preserved on output")
    sla = clean["sla"]
    _check(sla.get("p95_max_sec") == 2.0,
           "p95_max_sec coerced to 2.0")
    _check(sla.get("error_rate_max_pct") == 1.0,
           "error_rate_max_pct coerced to 1.0")
    _check("p99_max_sec" not in sla,
           "blank p99_max_sec dropped (== not configured)")
    _check("avg_max_sec" not in sla,
           "None avg_max_sec dropped (== not configured)")


def test_form_validator_drops_sla_when_all_axes_blank() -> None:
    """An empty / all-None SLA block must NOT produce ``sla`` in
    the cleaned output — stage4 then sees a missing ``sla`` key on
    the scenario and skips the gate entirely. Otherwise the report
    would show a meaningless 'PASS' for runs that had no real gate."""
    _say("test_form_validator_drops_sla_when_all_axes_blank …")
    from tools.lr_runner.steps.stage1_scenario import _validate_form
    ok, err, clean = _validate_form({"sla": {"p95_max_sec": ""}})
    _check(ok, f"empty SLA still passes: {err}")
    _check("sla" not in clean,
           "'sla' key absent from cleaned output when no axis set")


def test_form_validator_rejects_out_of_range() -> None:
    _say("test_form_validator_rejects_out_of_range …")
    from tools.lr_runner.steps.stage1_scenario import _validate_form

    ok, err, _ = _validate_form({"sla": {"p95_max_sec": -1.0}})
    _check(not ok and "p95" in (err or "").lower(),
           f"negative p95_max rejected: {err!r}")

    ok, err, _ = _validate_form({"sla": {"error_rate_max_pct": 150}})
    _check(not ok and "error rate" in (err or "").lower(),
           f"error_rate > 100 rejected: {err!r}")

    ok, err, _ = _validate_form({"sla": {"p95_max_sec": "fast"}})
    _check(not ok and "must be a number" in (err or "").lower(),
           f"non-numeric value rejected: {err!r}")

    ok, err, _ = _validate_form({"sla": "not-a-dict"})
    _check(not ok, "non-dict sla rejected")


# ── Test 2: evaluator math (pass / warn / fail / worst-of) ──────
def test_evaluate_sla_classifies_each_band() -> None:
    _say("test_evaluate_sla_classifies_each_band …")
    from tools.lr_runner.steps.stage4_report import (
        evaluate_sla, _SLA_WARN_SLACK)

    # ceiling=2.0 ⇒ warn upper bound = 2.0 * 1.25 = 2.5
    metrics = {
        "transactions": [
            {"name": "T_pass", "p95_sec": 1.50, "p99_sec": 0, "avg_sec": 0,
             "fail_pct": 0, "count": 100, "pass": 100, "fail": 0},
            {"name": "T_warn", "p95_sec": 2.20, "p99_sec": 0, "avg_sec": 0,
             "fail_pct": 0, "count": 100, "pass": 100, "fail": 0},
            {"name": "T_fail", "p95_sec": 5.00, "p99_sec": 0, "avg_sec": 0,
             "fail_pct": 0, "count": 100, "pass": 100, "fail": 0},
        ],
        "passed": 300, "failed": 0,
    }
    sla = {"p95_max_sec": 2.0}
    res = evaluate_sla(metrics, sla)

    _check(res["configured"] is True, "SLA marked configured")
    by_name = {r["name"]: r for r in res["rows"]}
    _check(by_name["T_pass"]["verdict"] == "pass",
           f"p95 1.5 < 2.0 → pass (got {by_name['T_pass']['verdict']})")
    _check(by_name["T_warn"]["verdict"] == "warn", (
        f"p95 2.2 in (2.0, 2.0*{1+_SLA_WARN_SLACK}] → warn "
        f"(got {by_name['T_warn']['verdict']})"
    ))
    _check(by_name["T_fail"]["verdict"] == "fail",
           f"p95 5.0 >> 2.0 → fail (got {by_name['T_fail']['verdict']})")
    _check(res["overall"] == "fail",
           f"overall is the worst-of: fail (got {res['overall']})")
    _check("breaching: T_fail" in (res["summary"] or ""),
           f"summary names the failing tx (got {res['summary']!r})")


def test_evaluate_sla_global_error_rate() -> None:
    """The error_rate_max_pct gate is a *global* SLA — total fails
    over total events. It can fail the run even when every
    individual tx is under its per-tx fail rate."""
    _say("test_evaluate_sla_global_error_rate …")
    from tools.lr_runner.steps.stage4_report import evaluate_sla

    metrics = {
        "transactions": [
            {"name": "T0", "fail_pct": 1.5, "p95_sec": 0, "p99_sec": 0,
             "avg_sec": 0, "count": 50, "pass": 49, "fail": 1},
        ],
        "passed": 49, "failed": 1,    # 2.0% global error rate
    }
    sla = {"error_rate_max_pct": 1.0}
    res = evaluate_sla(metrics, sla)
    g = res["global"]
    _check(abs(g["actual_error_rate_pct"] - 2.0) < 0.01,
           f"actual_error_rate_pct = 2.0 (got {g['actual_error_rate_pct']})")
    _check(g["status"] == "fail",
           f"2.0% > 1.0% × 1.25 = 1.25% → fail "
           f"(got {g['status']})")
    _check(res["overall"] == "fail",
           "overall fail when global error rate breached")


def test_evaluate_sla_no_thresholds_set() -> None:
    _say("test_evaluate_sla_no_thresholds_set …")
    from tools.lr_runner.steps.stage4_report import evaluate_sla

    res = evaluate_sla({"transactions": [
        {"name": "T0", "p95_sec": 100, "fail_pct": 99,
         "count": 1, "pass": 0, "fail": 1, "p99_sec": 0, "avg_sec": 0},
    ], "passed": 0, "failed": 1}, {})
    _check(res["configured"] is False,
           "configured = False when sla is empty")
    _check(res["overall"] == "pass",
           "overall = pass (no SLA ⇒ vacuously pass) — UI must use "
           "configured to decide whether to render the gate")
    _check(not res["rows"],
           "no per-row data when SLA isn't configured")


# ── Test 3: rendered HTML (SLA card) ─────────────────────────────
def test_rendered_html_shows_sla_card_when_configured() -> None:
    _say("test_rendered_html_shows_sla_card_when_configured …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {"run_id": "x", "ramp_up_sec": 0,
                 "started_at": "2026-06-01T12:00:00+00:00",
                 "ended_at":   "2026-06-01T12:01:00+00:00"}
    summary = {"vusers_planned": 1, "ok_vusers": 1,
               "error_vusers": 0, "total_errors": 0}
    tx_stats = {
        "transactions": [],
        "transactions_full_run": [],
        "errors_by_code": [], "total_passed": 0, "total_failed": 0,
        "window": {"ramp_up_sec": 0, "steady_state_events": 0,
                   "ramp_events": 0, "windows_identical": True,
                   "method": "n/a"},
        "sla": {
            "configured": True,
            "thresholds": {"p95_max_sec": 2.0, "error_rate_max_pct": 1.0,
                           "p99_max_sec": None, "avg_max_sec": None},
            "overall": "fail",
            "rows": [{
                "name": "T_login", "verdict": "fail",
                "axes": {"p95": {"actual": 5.5, "ceiling": 2.0,
                                 "status": "fail"}},
            }],
            "global": {"actual_error_rate_pct": 0.5, "ceiling": 1.0,
                       "status": "pass"},
            "summary": "breaching: T_login",
        },
    }
    out = _render_headless_html(execution, summary, tx_stats)

    _check("class=\"sla-card sla-fail\"" in out,
           "SLA card renders with the sla-fail colour class")
    _check(">FAIL<" in out and "SLA acceptance" in out,
           "card shows the FAIL badge and 'SLA acceptance' title")
    _check("p95 ≤ 2.0s" in out,
           "thresholds line lists the configured p95 ceiling")
    _check("breaching: T_login" in out,
           "summary text rendered in the card")
    _check("p95: 5.500s &gt; 2.000s" in out,
           "axis breach detail rendered for the failing transaction")


def test_rendered_html_skips_sla_card_when_not_configured() -> None:
    _say("test_rendered_html_skips_sla_card_when_not_configured …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {"run_id": "x", "ramp_up_sec": 0,
                 "started_at": "2026-06-01T12:00:00+00:00",
                 "ended_at":   "2026-06-01T12:01:00+00:00"}
    tx_stats = {
        "transactions": [], "transactions_full_run": [],
        "errors_by_code": [], "total_passed": 0, "total_failed": 0,
        "window": {"ramp_up_sec": 0, "steady_state_events": 0,
                   "ramp_events": 0, "windows_identical": True,
                   "method": "n/a"},
        "sla": {"configured": False, "overall": "pass"},
    }
    out = _render_headless_html(execution, {}, tx_stats)
    # The CSS block always defines `.sla-card { ... }` rules, so we
    # can't look for the bare substring. Instead, look for the
    # rendered element opener (``class="sla-card …"``), which only
    # appears in actual <section> output.
    _check('class="sla-card' not in out,
           "no SLA card element when sla.configured=False "
           "(no misleading PASS)")
    _check(">SLA acceptance<" not in out,
           "no 'SLA acceptance' title when not configured")


# ── Test 4: Pipeline UI form has SLA inputs + sends them ─────────
def test_pipeline_html_has_sla_inputs() -> None:
    _say("test_pipeline_html_has_sla_inputs …")
    src = Path(os.path.join(HERE, "static", "lr_pipeline.html")
              ).read_text(encoding="utf-8")
    for needle, why in (
        ('id="f-sla-p95"',          'p95 max input'),
        ('id="f-sla-p99"',          'p99 max input'),
        ('id="f-sla-avg"',          'avg max input'),
        ('id="f-sla-err"',          'error rate max input'),
        ('SLA (acceptance thresholds)', 'section heading'),
        ('body.scenario.sla',       'SLA dict attached to /agent/start'),
        ("p95_max_sec",             'p95_max_sec key sent to backend'),
        ("error_rate_max_pct",      'error_rate_max_pct key sent to backend'),
    ):
        _check(needle in src, f"{needle} present — {why}")


# ── Driver ───────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_form_validator_accepts_sla_dict,
        test_form_validator_drops_sla_when_all_axes_blank,
        test_form_validator_rejects_out_of_range,
        test_evaluate_sla_classifies_each_band,
        test_evaluate_sla_global_error_rate,
        test_evaluate_sla_no_thresholds_set,
        test_rendered_html_shows_sla_card_when_configured,
        test_rendered_html_skips_sla_card_when_not_configured,
        test_pipeline_html_has_sla_inputs,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[sla-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[sla-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
