"""Regression smoke for the four user-reported issues fixed together:

1. **Report 2x count**: The headless parser was concatenating
   ``drv.log`` and ``output.txt`` even though those files are
   byte-mirror copies on every LR build. Each transaction was
   counted twice → "Live shows 736, Report shows 1522" gap.

2. **Per-vuser elapsed confusing**: The report header showed
   per-vuser min/avg/max instead of one wall-clock total. Replaced
   with Total elapsed / Pass / Fail cards (the user explicitly asked
   for "total elapsed time, total pass and failed").

3. **Duration semantics in headless mode**: ``duration_sec`` used to
   mean "wall-clock cap from t=0", so a 30s ramp-up + 180s duration
   only gave the LAST vuser ~150s of work. After the fix
   ``duration_sec`` is the steady-state window AFTER ramp-up
   (matches the Wlrun .lrs schedule shape), so the cap fires at
   ``ramp_up + duration``.

4. **Execution mode passthrough**: The /lrr/execute handler now
   accepts ``{"execution_mode": "headless" | "wlrun"}`` so the
   Runner page's mode dropdown can override the default backend
   without bouncing through the Pipeline form.

Run::

    python _smoke_lr_report_fixes.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


def _say(msg: str) -> None:
    print(f"[report-fix-smoke] {msg}", flush=True)


_FAILURES: list[str] = []


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: drv.log + output.txt mirror handling ──────────────────────────

def test_no_double_count_when_drv_log_mirrors_output_txt() -> None:
    """The biggest user-reported issue: live monitor said 736 tx,
    report said 1522 tx. Cause: drv.log == output.txt byte-for-byte
    on the user's LR build, and the parser concatenated both.

    This test fabricates a vuser dir where drv.log and output.txt are
    identical mirrors of three transaction events, runs the parser,
    and asserts the count is 3 (not 6)."""
    _say("test_no_double_count_when_drv_log_mirrors_output_txt …")
    from tools.lr_runner.steps.stage4_report import _parse_vuser_log

    log_lines = [
        'Action.c(10): Notify: Transaction "T0_goto" ended with a '
        '"Pass" status (Duration: 1.234 Wasted Time: 0.001).',
        'Action.c(20): Notify: Transaction "T1_click_Sign_In" ended with a '
        '"Pass" status (Duration: 0.5 Wasted Time: 0.0).',
        'Action.c(30): Notify: Transaction "T2_click_Login" ended with a '
        '"Fail" status (Duration: 0.1 Wasted Time: 0.0).',
    ]
    body = "\n".join(log_lines)

    with tempfile.TemporaryDirectory() as tmp:
        # drv.log and output.txt are byte-identical (same bytes that
        # mdrv writes on the user's LR 2025 build).
        drv = os.path.join(tmp, "drv.log")
        out = os.path.join(tmp, "output.txt")
        Path(drv).write_text(body, encoding="utf-8")
        Path(out).write_text(body, encoding="utf-8")
        # Add an empty mdrv.stdout.log too — should not affect the
        # count either (no transaction lines in it).
        Path(os.path.join(tmp, "mdrv.stdout.log")).write_text("",
                                                              encoding="utf-8")

        result = _parse_vuser_log(drv, out_dir=tmp)

    txns = result.get("transactions") or {}
    _check("T0_goto" in txns, "T0_goto recognised")
    _check("T1_click_Sign_In" in txns, "T1_click_Sign_In recognised")
    _check("T2_click_Login" in txns, "T2_click_Login recognised")

    t0 = txns.get("T0_goto", {})
    t1 = txns.get("T1_click_Sign_In", {})
    t2 = txns.get("T2_click_Login", {})
    _check(t0.get("pass") == 1 and t0.get("fail") == 0,
           "T0_goto: 1 pass / 0 fail (NOT 2/0 — the mirror bug)")
    _check(t1.get("pass") == 1, "T1_click_Sign_In: 1 pass (NOT 2)")
    _check(t2.get("fail") == 1, "T2_click_Login: 1 fail (NOT 2)")
    _check(len(t0.get("durations") or []) == 1,
           "exactly ONE duration sample for T0 (mirror not double-counted)")


def test_falls_back_to_output_txt_when_drv_log_missing() -> None:
    """Some LR builds drop drv.log and only write output.txt. The
    parser must still find transactions there. Picks the first file
    that exists in the priority list."""
    _say("test_falls_back_to_output_txt_when_drv_log_missing …")
    from tools.lr_runner.steps.stage4_report import _parse_vuser_log

    body = ('Action.c(1): Notify: Transaction "TA" ended with a '
            '"Pass" status (Duration: 0.1).')
    with tempfile.TemporaryDirectory() as tmp:
        Path(os.path.join(tmp, "output.txt")).write_text(body,
                                                         encoding="utf-8")
        result = _parse_vuser_log("", out_dir=tmp)

    _check("TA" in (result.get("transactions") or {}),
           "output.txt-only run still surfaces TA")


def test_errors_still_collected_from_all_files() -> None:
    """Errors come from all log files (some failures only appear in
    mdrv.stdout.log, never in drv.log) — confirm the dedupe still
    works after the transaction-parse refactor."""
    _say("test_errors_still_collected_from_all_files …")
    from tools.lr_runner.steps.stage4_report import _parse_vuser_log

    drv_body = (
        'Action.c(5): Notify: Transaction "T0" ended with a '
        '"Pass" status (Duration: 0.1).\n'
        'Action.c(7): Error -27728: Step download timeout (X)'
    )
    stdout_body = (
        '*** Error: license check failed [MsgId: MERR-19890] ***'
    )

    with tempfile.TemporaryDirectory() as tmp:
        Path(os.path.join(tmp, "drv.log")).write_text(drv_body,
                                                     encoding="utf-8")
        Path(os.path.join(tmp, "mdrv.stdout.log")).write_text(
            stdout_body, encoding="utf-8")
        result = _parse_vuser_log("", out_dir=tmp)

    err_codes = sorted({c for (c, _t) in result.get("errors") or []})
    _check("27728" in err_codes,
           "drv.log dash-code error -27728 surfaces")
    _check("19890" in err_codes,
           "mdrv.stdout.log MsgId error MERR-19890 surfaces "
           "(error scan still walks all log files)")


# ── Test 2: report HTML — Total elapsed / Pass / Fail (replaces per-vuser min/max) ──

def test_report_html_shows_total_elapsed_and_totals() -> None:
    """The report header used to show Per-vuser elapsed (Min/Avg/Max +
    Transactions). User said this was confusing. Verify the new shape
    has Total elapsed + Transactions + Pass + Fail cards, and the
    old per-vuser labels are gone."""
    _say("test_report_html_shows_total_elapsed_and_totals …")
    from tools.lr_runner.steps.stage4_report import (
        _render_headless_html, _compute_total_elapsed, _fmt_duration,
    )

    execution = {
        "run_id": "smoke-1",
        "started_at": "2026-06-01T07:59:45+00:00",
        "ended_at":   "2026-06-01T08:02:45+00:00",   # 3 minutes total
    }
    summary = {
        "vusers_planned": 5,
        "ok_vusers": 5,
        "error_vusers": 0,
        "total_errors": 0,
        # legacy keys still passed in — verify they're NO LONGER
        # rendered in the HTML.
        "min_elapsed_sec": 154.6,
        "avg_elapsed_sec": 168.7,
        "max_elapsed_sec": 183.7,
    }
    tx_stats = {
        "transactions": [
            {"name": "T0", "count": 10, "pass": 9, "fail": 1,
             "avg_sec": 0.5, "min_sec": 0.4, "max_sec": 0.7,
             "p50_sec": 0.5, "p90_sec": 0.65, "p95_sec": 0.68},
        ],
        "errors_by_code": [],
        "total_passed": 9,
        "total_failed": 1,
    }

    total = _compute_total_elapsed(execution, summary)
    _check(abs(total - 180.0) < 1.0,
           f"_compute_total_elapsed = {total:.2f}s (expected ~180.0)")
    _check(_fmt_duration(180) == "3m 00s",
           "_fmt_duration(180) -> '3m 00s'")
    _check(_fmt_duration(64) == "1m 04s",
           "_fmt_duration(64) -> '1m 04s' (matches live ELAPSED card)")

    html_str = _render_headless_html(execution, summary, tx_stats)

    _check("<h2>Totals</h2>" in html_str,
           "report has a <h2>Totals</h2> section heading")
    _check("Per-vuser elapsed" not in html_str,
           "the old 'Per-vuser elapsed' heading is GONE")
    _check(">Total elapsed<" in html_str,
           "report has a 'Total elapsed' card label")
    _check(">3m 00s<" in html_str,
           "Total elapsed value rendered as '3m 00s'")
    _check(">Pass<" in html_str and ">Fail<" in html_str,
           "report has Pass + Fail cards")
    # Sanity: the legacy min/avg/max numbers shouldn't bleed into the
    # HTML now that we drop those summary fields.
    _check("154.6" not in html_str and "183.7" not in html_str,
           "legacy min/max elapsed numbers no longer render in the HTML")


def test_compute_total_elapsed_falls_back_when_timestamps_missing() -> None:
    """If started_at / ended_at are missing the helper should fall
    back to ``summary['total_elapsed_sec']`` first, then
    ``max_elapsed_sec``, then 0. Important for older state files."""
    _say("test_compute_total_elapsed_falls_back_when_timestamps_missing …")
    from tools.lr_runner.steps.stage4_report import _compute_total_elapsed

    _check(_compute_total_elapsed({}, {"total_elapsed_sec": 42.0}) == 42.0,
           "summary.total_elapsed_sec used when timestamps absent")
    _check(_compute_total_elapsed({}, {"max_elapsed_sec": 99.0}) == 99.0,
           "summary.max_elapsed_sec used as last-resort fallback")
    _check(_compute_total_elapsed({}, {}) == 0.0,
           "0.0 returned when nothing usable in summary")


# ── Test 3: headless duration cap = ramp_up + duration_sec ───────────────────

def test_duration_cap_includes_ramp_up() -> None:
    """The user said: 'if i give 180s it means post ramp up of all
    users it should run for 180 secs'. Verify the new cap behaviour
    in stage3_execute._poll_headless: the kill-pid loop fires at
    elapsed > ramp_up + duration_sec, NOT at elapsed > duration_sec."""
    _say("test_duration_cap_includes_ramp_up …")
    src_path = os.path.join(HERE, "tools", "lr_runner", "steps",
                            "stage3_execute.py")
    src = Path(src_path).read_text(encoding="utf-8")

    # The fix lives in the section comment + the cap expression. Pin
    # both so a future refactor that drops either lands here loudly.
    _check("ramp_up_sec + duration_sec if duration_sec > 0 else 0" in src,
           "duration_cap is computed as ramp_up + duration_sec")
    _check("if duration_cap > 0 and elapsed > duration_cap:" in src,
           "kill loop fires when elapsed exceeds the new cap")
    _check("steady-state" in src,
           "comment documents the new 'steady-state after ramp-up' shape")
    # The old buggy line should be gone.
    _check("if duration_sec > 0 and elapsed > duration_sec:" not in src,
           "the old 'elapsed > duration_sec' cap line is GONE")


# ── Test 4: /lrr/execute accepts execution_mode body ────────────────────────

def test_execute_handler_persists_execution_mode_from_body() -> None:
    """The Runner page's mode dropdown POSTs ``{"execution_mode":
    "wlrun"}`` to /lrr/execute. The handler should store that on
    ``state.inputs.execution_mode`` so stage3 picks the right
    backend. Empty body ⇒ no override (default headless wins)."""
    _say("test_execute_handler_persists_execution_mode_from_body …")
    from tools.lr_runner import handlers as lrr_handlers

    captured = {"states": []}

    def fake_load_state():
        return {"inputs": {}, "stages": {}}

    def fake_save_state(state):
        captured["states"].append(json.loads(json.dumps(state)))

    def fake_run(state):
        return {"ok": True, "running": False, "message": "ran",
                "log_path": "x.log"}

    sent = []
    def fake_send_json(payload, status=None):
        sent.append((payload, status))

    # Monkeypatch the three globals the handler uses. Restore in finally.
    orig_load   = lrr_handlers.load_state
    orig_save   = lrr_handlers.save_state
    orig_run    = lrr_handlers.stage3_execute.run
    lrr_handlers.load_state         = fake_load_state
    lrr_handlers.save_state         = fake_save_state
    lrr_handlers.stage3_execute.run = fake_run
    try:
        # Body with explicit wlrun mode.
        lrr_handlers._handle_execute('{"execution_mode": "wlrun"}',
                                     fake_send_json)
        last = captured["states"][-1]
        _check(((last.get("inputs") or {}).get("execution_mode")) == "wlrun",
               "POST {execution_mode: wlrun} stamped onto state.inputs")

        # Empty body — no override, state.inputs.execution_mode stays
        # whatever it was (here: unset). Backend default is headless.
        captured["states"] = []
        lrr_handlers._handle_execute("", fake_send_json)
        last = captured["states"][-1]
        _check("execution_mode" not in (last.get("inputs") or {}),
               "empty body does NOT inject an execution_mode "
               "(backend default applies)")

        # Garbage value — ignored (only headless / wlrun are valid).
        captured["states"] = []
        lrr_handlers._handle_execute('{"execution_mode": "bananas"}',
                                     fake_send_json)
        last = captured["states"][-1]
        _check("execution_mode" not in (last.get("inputs") or {}),
               "invalid execution_mode value is rejected")
    finally:
        lrr_handlers.load_state         = orig_load
        lrr_handlers.save_state         = orig_save
        lrr_handlers.stage3_execute.run = orig_run


# ── Test 5: Pipeline page wires execution_mode + Total totals + duration hint ──

def test_pipeline_html_has_mode_dropdown_and_simplified_totals() -> None:
    """Pipeline form must:

      * have an ``f-execmode`` select with headless + wlrun options,
      * include ``execution_mode`` in the body sent to /agent/start,
      * pass the runner-state into renderAgent so the Analyze badge
        reflects a manually-generated report,
      * surface the simplified Pass/Fail/elapsed totals when the
        runner's report metrics are present,
      * show the steady-state hint next to the Duration field.
    """
    _say("test_pipeline_html_has_mode_dropdown_and_simplified_totals …")
    src_path = os.path.join(HERE, "static", "lr_pipeline.html")
    html_src = Path(src_path).read_text(encoding="utf-8")

    _check('id="f-execmode"' in html_src,
           "Pipeline form has an f-execmode select")
    _check('value="headless"' in html_src and 'value="wlrun"' in html_src,
           "f-execmode offers headless + wlrun options")
    _check("execution_mode:" in html_src,
           "execution_mode is included in the /agent/start body")
    _check("renderAgent(agentDoc, lrrDoc)" in html_src,
           "renderAgent is passed the runner state for cross-engine "
           "fallback")
    _check("Steady-state seconds after ramp-up" in html_src,
           "Duration field has the new steady-state hint")
    _check("runnerHasReport" in html_src,
           "Pipeline page detects a manually-generated runner report")
    _check("total_elapsed_sec" in html_src,
           "Pipeline page surfaces total_elapsed_sec from the "
           "runner's report metrics")


def test_runner_html_has_mode_dropdown() -> None:
    """Runner page Execute panel needs the same mode dropdown so
    users running directly from there can pick Wlrun GUI."""
    _say("test_runner_html_has_mode_dropdown …")
    src_path = os.path.join(HERE, "tools", "lr_runner", "static",
                            "lr_runner.html")
    html_src = Path(src_path).read_text(encoding="utf-8")

    _check('id="executeMode"' in html_src,
           "Runner Execute panel has an executeMode select")
    _check("execution_mode: mode" in html_src,
           "Runner /lrr/execute click handler sends the mode in the body")


# ── Driver ─────────────────────────────────────────────────────────────────

def main() -> int:
    tests = (
        test_no_double_count_when_drv_log_mirrors_output_txt,
        test_falls_back_to_output_txt_when_drv_log_missing,
        test_errors_still_collected_from_all_files,
        test_report_html_shows_total_elapsed_and_totals,
        test_compute_total_elapsed_falls_back_when_timestamps_missing,
        test_duration_cap_includes_ramp_up,
        test_execute_handler_persists_execution_mode_from_body,
        test_pipeline_html_has_mode_dropdown_and_simplified_totals,
        test_runner_html_has_mode_dropdown,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001 — we want every failure
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")

    if _FAILURES:
        print(f"\n[report-fix-smoke] FAILED: {len(_FAILURES)} assertion(s)")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[report-fix-smoke] OK: all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
