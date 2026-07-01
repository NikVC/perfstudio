"""Tier 1.3 smoke — error→transaction binding + top-N error reasons.

Pins three behaviours the audit flagged as ``"failed transaction
captures Pass/Fail/Stop only; no failure reason"``:

1. **`_parse_vuser_log` populates `fail_reasons`.** Each Fail event
   gets the most-recent error line within
   ``_TX_ERROR_PROXIMITY_LINES`` lines as its proximate cause.
   Pass events clear the buffer so a Fail later in the run doesn't
   inherit a reason from a successful transaction.

2. **`_aggregate_vuser_stats` surfaces a `top_error` per row.**
   Each transaction in the rendered table carries the most-common
   ``(code, text)`` pair its failed events were attributed to,
   along with `count` and `share`.

3. **`errors_by_code` carries `top_messages`.** Up to three message
   text variants per code, sorted by frequency, so a perf engineer
   can triage ``-27728`` without opening drv.log.

Run::

    python _smoke_lr_error_binding.py
"""

from __future__ import annotations

import os
import sys
import shutil
import tempfile
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[err-bind-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: per-vuser error→tx binding ─────────────────────────────
def test_parse_vuser_log_binds_recent_error_to_fail() -> None:
    _say("test_parse_vuser_log_binds_recent_error_to_fail …")
    from tools.lr_runner.steps.stage4_report import _parse_vuser_log

    body = (
        # Pass event — clears the recent-error buffer, no binding.
        'Action.c(10): Notify: Transaction "T0_goto" ended with a '
        '"Pass" status (Duration: 0.5).\n'
        # An error fires before the next Fail. Should bind.
        'Action.c(15): Error -27728: Step download timeout (URL=...)\n'
        'Action.c(17): Notify: Transaction "T1_click_Login" ended with a '
        '"Fail" status (Duration: 30.0).\n'
        # Another Pass — clears buffer.
        'Action.c(20): Notify: Transaction "T2_navigate" ended with a '
        '"Pass" status (Duration: 0.3).\n'
        # MsgId-style error before the next Fail.
        'Action.c(28): *** Error: license check failed [MsgId: MERR-19890]\n'
        'Action.c(30): Notify: Transaction "T3_secure_action" ended with a '
        '"Fail" status (Duration: 1.2).\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        Path(os.path.join(tmp, "drv.log")).write_text(
            body, encoding="utf-8")
        per = _parse_vuser_log("", out_dir=tmp)

    txns = per["transactions"]
    _check("T0_goto" in txns and txns["T0_goto"]["fail_reasons"] == [],
           "T0_goto (Pass) has no fail_reasons")
    t1 = txns.get("T1_click_Login", {})
    _check(t1.get("fail") == 1, "T1_click_Login: 1 fail recorded")
    _check(t1.get("fail_reasons") and t1["fail_reasons"][0][0] == "27728",
           f"T1_click_Login fail bound to code -27728 "
           f"(got {t1.get('fail_reasons')!r})")
    _check("download timeout" in (t1["fail_reasons"][0][1] or "").lower(),
           "T1_click_Login fail_reason text mentions 'download timeout'")
    _check(txns.get("T2_navigate", {}).get("fail_reasons") == [],
           "T2_navigate (Pass) has no fail_reasons (no leakage from "
           "the prior Fail)")
    t3 = txns.get("T3_secure_action", {})
    _check(t3.get("fail_reasons") and t3["fail_reasons"][0][0] == "19890",
           f"T3_secure_action fail bound to MERR-19890 "
           f"(got {t3.get('fail_reasons')!r})")


def test_pass_clears_recent_error_buffer() -> None:
    """If an error is logged but the NEXT transaction passes, the
    error must NOT later bind to a different transaction's Fail
    event further down the log. Otherwise a stale error sticks
    around for the entire run."""
    _say("test_pass_clears_recent_error_buffer …")
    from tools.lr_runner.steps.stage4_report import _parse_vuser_log

    body = (
        'Action.c(5):  Error -27780: Connection reset (transient)\n'
        'Action.c(10): Notify: Transaction "T0_recovered" ended with a '
        '"Pass" status (Duration: 0.5).\n'
        'Action.c(20): Notify: Transaction "T1_unrelated_fail" ended with a '
        '"Fail" status (Duration: 1.0).\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        Path(os.path.join(tmp, "drv.log")).write_text(
            body, encoding="utf-8")
        per = _parse_vuser_log("", out_dir=tmp)
    t1 = per["transactions"]["T1_unrelated_fail"]
    _check(t1["fail_reasons"] == [],
           "T1's Fail does NOT inherit the transient -27780 from "
           "before T0's pass — the buffer was cleared correctly")


def test_distant_error_not_bound() -> None:
    """An error from way back in the log (further than the proximity
    window) must not be bound to a much-later Fail. Bounded buffer
    keeps memory and false-positive rate flat."""
    _say("test_distant_error_not_bound …")
    from tools.lr_runner.steps.stage4_report import (
        _parse_vuser_log, _TX_ERROR_PROXIMITY_LINES)

    # One error, then PROXIMITY+10 unrelated Notify lines, then a Fail.
    lines = ['Action.c(5): Error -99999: Stale ancient error\n']
    for i in range(_TX_ERROR_PROXIMITY_LINES + 10):
        lines.append(f'Action.c({100 + i}): Notify: Filler line {i}\n')
    lines.append(
        'Action.c(999): Notify: Transaction "T_late_fail" ended with a '
        '"Fail" status (Duration: 1.0).\n'
    )
    body = "".join(lines)
    with tempfile.TemporaryDirectory() as tmp:
        Path(os.path.join(tmp, "drv.log")).write_text(
            body, encoding="utf-8")
        per = _parse_vuser_log("", out_dir=tmp)
    t = per["transactions"]["T_late_fail"]
    _check(t["fail_reasons"] == [],
           f"distant error trimmed from buffer "
           f"(_TX_ERROR_PROXIMITY_LINES = {_TX_ERROR_PROXIMITY_LINES})")


# ── Test 2: aggregate top_error + errors_by_code top_messages ──────
def test_aggregate_picks_modal_top_error_per_tx() -> None:
    _say("test_aggregate_picks_modal_top_error_per_tx …")
    from tools.lr_runner.steps.stage4_report import _aggregate_vuser_stats

    # Two vusers; T_login fails 5 times across both vusers, with
    # 3× -27728 (the timeout) and 2× -27780 (transient reset).
    # The top_error must pick -27728 (most common) and report
    # share = 3/5 = 0.6.
    bodies = [
        # Vuser 1: 2× timeout fails, 1× reset fail.
        'Action.c(5): Error -27728: Step download timeout (URL=A)\n'
        'Action.c(7): Notify: Transaction "T_login" ended with a '
        '"Fail" status (Duration: 30.0).\n'
        'Action.c(9): Error -27728: Step download timeout (URL=B)\n'
        'Action.c(11): Notify: Transaction "T_login" ended with a '
        '"Fail" status (Duration: 30.0).\n'
        'Action.c(13): Error -27780: Connection reset by peer\n'
        'Action.c(15): Notify: Transaction "T_login" ended with a '
        '"Fail" status (Duration: 0.4).\n',
        # Vuser 2: 1× timeout, 1× reset.
        'Action.c(5): Error -27728: Step download timeout (URL=C)\n'
        'Action.c(7): Notify: Transaction "T_login" ended with a '
        '"Fail" status (Duration: 30.0).\n'
        'Action.c(9): Error -27780: Connection reset by peer\n'
        'Action.c(11): Notify: Transaction "T_login" ended with a '
        '"Fail" status (Duration: 0.5).\n',
    ]
    tmp = tempfile.mkdtemp(prefix="lr_errbind_")
    try:
        vusers = []
        for i, body in enumerate(bodies, start=1):
            d = os.path.join(tmp, f"vu_{i}")
            os.makedirs(d, exist_ok=True)
            Path(os.path.join(d, "drv.log")).write_text(
                body, encoding="utf-8")
            vusers.append({
                "vuser_id":   i,
                "out_dir":    d,
                "log_path":   os.path.join(d, "drv.log"),
                "started_at": "2026-06-01T12:00:00+00:00",
                "ended_at":   "2026-06-01T12:00:30+00:00",
            })
        execution = {
            "ramp_up_sec": 0,
            "started_at":  "2026-06-01T12:00:00+00:00",
            "vusers":      vusers,
        }
        agg = _aggregate_vuser_stats(execution)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    rows = agg["transactions"]
    assert rows, "expected at least one transaction row"
    t_login = next((r for r in rows if r["name"] == "T_login"), None)
    assert t_login is not None, "T_login row missing"
    top = t_login.get("top_error") or {}
    _check(t_login["fail"] == 5, f"T_login: 5 fails total (got {t_login['fail']})")
    _check(top.get("code") == "27728",
           f"top_error.code = '27728' (modal: 3× of 5; got {top.get('code')!r})")
    _check(top.get("count") == 3,
           f"top_error.count = 3 (got {top.get('count')})")
    _check(abs((top.get("share") or 0) - 0.6) < 0.01,
           f"top_error.share = 0.6 (got {top.get('share')})")

    # Verify the errors-by-code carries top_messages with the right
    # multiplicities. -27728 should top the list (4 hits), with the
    # full-message text variants captured.
    by_code = agg["errors_by_code"]
    top_code = by_code[0] if by_code else {}
    _check(top_code.get("code") == "27728",
           f"errors_by_code top entry is -27728 "
           f"(got {top_code.get('code')!r})")
    msgs = top_code.get("top_messages") or []
    _check(len(msgs) >= 1,
           f"errors_by_code['-27728'] carries at least 1 example message")
    msg_texts = [m["text"] for m in msgs]
    _check(any("URL=" in t for t in msg_texts),
           "example message text preserved (mentions 'URL=...')")


# ── Test 3: rendered HTML surfaces top_error and top_messages ──────
def test_rendered_html_has_top_error_column_and_top_messages() -> None:
    _say("test_rendered_html_has_top_error_column_and_top_messages …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {"run_id": "x", "ramp_up_sec": 0,
                 "started_at": "2026-06-01T12:00:00+00:00",
                 "ended_at":   "2026-06-01T12:01:00+00:00"}
    summary = {"vusers_planned": 1, "ok_vusers": 1,
               "error_vusers": 0, "total_errors": 2}
    tx_stats = {
        "transactions": [{
            "name": "T_login", "count": 5, "pass": 0, "fail": 5,
            "fail_pct": 100.0, "stats_basis": "all",
            "avg_sec": 30.0, "min_sec": 0.4, "max_sec": 30.0,
            "p50_sec": 30.0, "p90_sec": 30.0, "p95_sec": 30.0,
            "p99_sec": 30.0, "stddev_sec": 13.5,
            "top_error": {"code": "27728",
                          "text": "Step download timeout (URL=...)",
                          "count": 3, "share": 0.6},
        }],
        "transactions_full_run": [],
        "errors_by_code": [{
            "code": "27728", "count": 4,
            "top_messages": [
                {"text": "Step download timeout (URL=A)", "count": 2},
                {"text": "Step download timeout (URL=C)", "count": 1},
            ],
        }],
        "total_passed": 0, "total_failed": 5,
        "total_passed_full": 0, "total_failed_full": 5,
        "window": {"ramp_up_sec": 0, "steady_state_events": 5,
                   "ramp_events": 0, "windows_identical": True,
                   "method": "n/a"},
    }
    out = _render_headless_html(execution, summary, tx_stats)

    _check(">Top error<" in out,
           "transaction table has a 'Top error' column header")
    _check(">Top messages<" in out,
           "errors-by-code table has a 'Top messages' column header")
    _check("-27728" in out,
           "top_error code rendered in transaction row")
    _check("60% of fails" in out,
           "top_error share rendered ('60% of fails')")
    _check("download timeout" in out,
           "top_error text snippet rendered")
    _check("Step download timeout (URL=A)" in out,
           "top_messages text rendered under the error code")
    _check("<strong>2×</strong>" in out,
           "top_messages includes the example count (2×)")


# ── Driver ─────────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_parse_vuser_log_binds_recent_error_to_fail,
        test_pass_clears_recent_error_buffer,
        test_distant_error_not_bound,
        test_aggregate_picks_modal_top_error_per_tx,
        test_rendered_html_has_top_error_column_and_top_messages,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[err-bind-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[err-bind-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
