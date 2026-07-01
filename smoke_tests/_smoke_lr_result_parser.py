"""Smoke test for ``tools.lr_runner.result_parser`` — proves the parser
extracts the right numbers from a realistic ``analysisui.exe``
PerformanceSummary HTML report.

Why a dedicated test
--------------------
The agent's UI promises "12 iters · 11 pass / 1 fail · avg 245ms"
inline under the Report row. None of that content exists until the
parser pulls it out of the HTML. We need a confidence test that
exercises:

  * The header-row classifier (transactions / http_codes / errors /
    summary).
  * Number normalisation (commas, percentages, decimals).
  * Multiple HTML shapes — different LR versions use different table
    layouts; the parser is supposed to be header-driven, not
    position-driven.
  * The totals rollup (iterations passed/failed, avg/max response
    time, pass rate, http error count).
  * Edge cases: empty HTML, missing tables, malformed HTML, weird
    encodings.

We DON'T need a real LR install to run any of this — it's pure HTML
parsing.

Run from the project root::

    python _smoke_lr_result_parser.py
"""

from __future__ import annotations

import os
import sys
import tempfile
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.lr_runner.result_parser import (   # noqa: E402
    parse_report_html, _to_int, _to_float, _classify_table,
)


# ── Tiny test harness ───────────────────────────────────────────────────────
_FAILS: list[str] = []


def expect(cond: bool, msg: str) -> None:
    if not cond:
        _FAILS.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


def section(title: str) -> None:
    print(f"\n-- {title} " + "-" * (60 - len(title)))


def write_html(text: str) -> str:
    """Drop ``text`` into a temp .html file, return its path. The
    parser opens by path, not by string, so we need a real file."""
    fd, path = tempfile.mkstemp(suffix=".html", prefix="lr_report_")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


# ── Tests ───────────────────────────────────────────────────────────────────

def test_number_helpers() -> None:
    section("number helpers")
    expect(_to_int("1,234")           == 1234,      "_to_int strips commas")
    expect(_to_int("Total Hits: 500") == 500,       "_to_int finds digits in labels")
    expect(_to_int("not a number")    is None,      "_to_int returns None on garbage")
    expect(_to_int("")                is None,      "_to_int handles empty string")
    expect(_to_float("0.345")         == 0.345,     "_to_float parses decimals")
    expect(_to_float("1,234.56")      == 1234.56,   "_to_float handles thousand sep")
    expect(_to_float("89%")           == 89.0,      "_to_float strips %")
    expect(_to_float("-5.2")          == -5.2,      "_to_float handles negatives")


def test_classify_table() -> None:
    section("table classifier")
    tx_rows = [
        ["Transaction", "SLA Status", "Min", "Average", "Max", "Pass", "Fail", "Stop"],
        ["get_home", "Pass", "0.1", "0.3", "0.9", "10", "0", "0"],
    ]
    http_rows = [
        ["HTTP Responses", "Total"],
        ["HTTP_200", "480"],
        ["HTTP_500", "5"],
    ]
    err_rows = [
        ["Error message", "Occurrences"],
        ["Failed to load page", "3"],
    ]
    sum_rows = [
        ["Maximum Running Vusers", "10"],
        ["Total Hits", "500"],
    ]
    expect(_classify_table(tx_rows)   == "transactions", "classify Transactions")
    expect(_classify_table(http_rows) == "http_codes",   "classify HTTP codes")
    expect(_classify_table(err_rows)  == "errors",       "classify Errors")
    expect(_classify_table(sum_rows)  == "summary",      "classify Summary")
    expect(_classify_table([])        == "other",        "classify empty")


# Realistic-shape HTML based on the analysisui PerformanceSummary
# template. We've deliberately added: thousand separators, a TOTALS row
# in the transactions table (must be skipped), a 3-column errors table,
# and an `HTTPS_NNN` row to verify the regex handles both prefixes.
_REALISTIC_HTML = """
<html><head><title>Analysis Summary</title></head><body>
<h1>Analysis Summary</h1>

<h2>Statistics Summary</h2>
<table summary="Statistics">
  <tr><td>Maximum Running Vusers</td><td>50</td></tr>
  <tr><td>Total Throughput (bytes)</td><td>12,345,678</td></tr>
  <tr><td>Average Throughput (bytes/sec)</td><td>205,761</td></tr>
  <tr><td>Total Hits</td><td>2,400</td></tr>
  <tr><td>Average Hits per Second</td><td>40.0</td></tr>
  <tr><td>Total Scenario Duration</td><td>60</td></tr>
</table>

<h2>Transaction Summary</h2>
<table summary="Transactions">
  <tr>
    <th>Transaction</th><th>SLA Status</th><th>Minimum</th><th>Average</th><th>Maximum</th>
    <th>Std. Deviation</th><th>90 Percent</th><th>Pass</th><th>Fail</th><th>Stop</th>
  </tr>
  <tr>
    <td>get_homepage</td><td>Pass</td><td>0.123</td><td>0.345</td><td>1.234</td>
    <td>0.156</td><td>0.789</td><td>1,200</td><td>0</td><td>0</td>
  </tr>
  <tr>
    <td>post_login</td><td>Fail</td><td>0.456</td><td>2.100</td><td>5.678</td>
    <td>0.890</td><td>3.500</td><td>1,150</td><td>50</td><td>0</td>
  </tr>
  <tr>
    <td>TOTAL</td><td>—</td><td>0.123</td><td>1.22</td><td>5.678</td>
    <td>0.5</td><td>2.1</td><td>2,350</td><td>50</td><td>0</td>
  </tr>
</table>

<h2>HTTP Responses Summary</h2>
<table summary="HTTP">
  <tr><th>HTTP Responses</th><th>Total</th></tr>
  <tr><td>HTTP_200</td><td>2,300</td></tr>
  <tr><td>HTTP_404</td><td>50</td></tr>
  <tr><td>HTTPS_500</td><td>50</td></tr>
</table>

<h2>Errors Summary</h2>
<table summary="Errors">
  <tr><th>Error ID</th><th>Error Message</th><th>Count</th></tr>
  <tr><td>-26611</td><td>HTTP Status-Code=500 (Internal Server Error)</td><td>50</td></tr>
  <tr><td>-27796</td><td>Failed to connect to server</td><td>3</td></tr>
</table>

</body></html>
"""


def test_realistic_report() -> None:
    section("realistic LR-shape report")
    path = write_html(_REALISTIC_HTML)
    try:
        out = parse_report_html(path)
    finally:
        os.unlink(path)

    expect(out["ok"] is True, "parse marked ok")

    # ── Scenario-level summary ─────────────────────────────────────────
    s = out["summary"]
    expect(s["max_vusers"]       == 50,         f"max_vusers = 50 (got {s['max_vusers']})")
    expect(s["total_hits"]       == 2400,       f"total_hits = 2400 (got {s['total_hits']})")
    expect(s["avg_hits_per_sec"] == 40.0,       f"avg_hits/s = 40 (got {s['avg_hits_per_sec']})")
    expect(s["total_throughput"] == 12345678.0, f"total throughput parsed (got {s['total_throughput']})")
    expect(s["duration_sec"]     == 60.0,       f"duration = 60 (got {s['duration_sec']})")

    # ── Transaction table: must skip TOTAL row ─────────────────────────
    txs = out["transactions"]
    expect(len(txs) == 2,                "2 transactions, TOTAL row skipped")
    names = [t["name"] for t in txs]
    expect("get_homepage" in names,      "get_homepage present")
    expect("post_login"   in names,      "post_login present")
    expect(all(t["name"] != "TOTAL" for t in txs), "TOTAL row filtered out")

    home = next(t for t in txs if t["name"] == "get_homepage")
    expect(home["sla"]      == "Pass",   "home.sla = Pass")
    expect(home["avg_sec"]  == 0.345,    "home.avg = 0.345s")
    expect(home["p90_sec"]  == 0.789,    "home.p90 = 0.789s")
    expect(home["passed"]   == 1200,     "home.passed = 1200")
    expect(home["failed"]   == 0,        "home.failed = 0")

    login = next(t for t in txs if t["name"] == "post_login")
    expect(login["sla"]    == "Fail",    "login.sla = Fail")
    expect(login["avg_sec"] == 2.1,      "login.avg = 2.1s")
    expect(login["failed"] == 50,        "login.failed = 50")

    # ── HTTP code histogram ────────────────────────────────────────────
    codes = out["http_codes"]
    expect(codes.get("200") == 2300,     "HTTP 200 = 2300")
    expect(codes.get("404") == 50,       "HTTP 404 = 50 (from HTTPS_NNN row works too)")
    expect(codes.get("500") == 50,       "HTTP 500 = 50")

    # ── Errors ─────────────────────────────────────────────────────────
    errs = out["errors"]
    expect(len(errs) == 2,                                   "2 error rows extracted")
    expect(any("Internal Server Error" in e["message"] for e in errs),
           "500 error message captured")
    expect(any(e["count"] == 50 for e in errs),              "error count parsed")

    # ── Totals rollup ──────────────────────────────────────────────────
    t = out["totals"]
    expect(t["iterations_passed"] == 2350,         f"iterations_passed = 2350 (got {t['iterations_passed']})")
    expect(t["iterations_failed"] == 50,           f"iterations_failed = 50 (got {t['iterations_failed']})")
    expect(t["iterations_total"]  == 2400,         "iterations_total = 2400")
    expect(abs(t["pass_rate"] - (2350/2400)) < 1e-4, "pass_rate ~ 0.979")
    # avg of (0.345, 2.1) = 1.2225
    expect(abs(t["avg_resp_time_sec"] - 1.2225) < 1e-3,
           f"avg_resp_time_sec ~ 1.22 (got {t['avg_resp_time_sec']})")
    expect(t["max_resp_time_sec"] == 5.678,        "max_resp_time_sec = 5.678s")
    expect(t["http_error_count"]  == 100,          "http errors = 4xx + 5xx = 100")


# A minimal layout — only the summary table, no transactions/errors.
# Verifies the parser doesn't crash when tables are missing and
# gracefully returns Nones for unknown fields.
_PARTIAL_HTML = """
<html><body>
<h2>Statistics</h2>
<table>
  <tr><td>Maximum Running Vusers</td><td>5</td></tr>
  <tr><td>Total Hits</td><td>100</td></tr>
</table>
</body></html>
"""


def test_partial_report() -> None:
    section("partial report — only summary table")
    path = write_html(_PARTIAL_HTML)
    try:
        out = parse_report_html(path)
    finally:
        os.unlink(path)

    expect(out["ok"] is True,                       "partial: parse ok")
    expect(out["summary"]["max_vusers"] == 5,       "partial: max_vusers extracted")
    expect(out["summary"]["total_hits"] == 100,     "partial: total_hits extracted")
    expect(out["transactions"]          == [],      "partial: no transactions")
    expect(out["http_codes"]            == {},      "partial: no http codes")
    expect(out["errors"]                == [],      "partial: no errors")
    expect(out["totals"]["iterations_total"] == 0,  "partial: iterations_total = 0")
    expect(out["totals"]["pass_rate"]   == 0.0,     "partial: pass_rate defaults to 0")


def test_missing_file() -> None:
    section("missing report file")
    out = parse_report_html("/this/does/not/exist.html")
    expect(out["ok"] is False,        "missing file: ok=False")
    expect(len(out["warnings"]) > 0,  "missing file: warning surfaced")
    expect(out["transactions"] == [], "missing file: empty transactions")


def test_empty_html() -> None:
    section("empty / non-table HTML")
    for label, html in [
        ("empty body",      "<html><body></body></html>"),
        ("no tables",       "<html><body><p>Hello</p></body></html>"),
        ("comment-only",    "<html><body><!-- --></body></html>"),
    ]:
        path = write_html(html)
        try:
            out = parse_report_html(path)
        finally:
            os.unlink(path)
        expect(len(out["warnings"]) > 0, f"{label}: warning surfaced")
        expect(out["transactions"]  == [], f"{label}: empty transactions")


def test_malformed_numbers() -> None:
    section("malformed numbers in cells")
    bad_html = """
    <html><body>
    <table>
      <tr><th>Transaction</th><th>Min</th><th>Average</th><th>Max</th><th>90 Percent</th><th>Pass</th><th>Fail</th></tr>
      <tr><td>weird_tx</td><td>—</td><td>n/a</td><td>1.5</td><td></td><td>five</td><td>0</td></tr>
    </table>
    </body></html>
    """
    path = write_html(bad_html)
    try:
        out = parse_report_html(path)
    finally:
        os.unlink(path)

    txs = out["transactions"]
    expect(len(txs) == 1,              "malformed row still extracted")
    tx = txs[0]
    expect(tx["min_sec"] is None,      "non-numeric min -> None")
    expect(tx["avg_sec"] is None,      "non-numeric avg -> None")
    expect(tx["max_sec"] == 1.5,       "valid max parsed alongside garbage")
    expect(tx["passed"]  == 0,         "non-numeric pass coerced to 0")
    # And totals rollup must not crash
    expect(isinstance(out["totals"]["avg_resp_time_sec"], (float, type(None))),
           "totals rollup didn't crash on partial numbers")


# ── Driver ──────────────────────────────────────────────────────────────────

def main() -> int:
    print("Result-parser smoke test")
    test_number_helpers()
    test_classify_table()
    test_realistic_report()
    test_partial_report()
    test_missing_file()
    test_empty_html()
    test_malformed_numbers()

    print("\n" + "=" * 60)
    if _FAILS:
        print(f"FAILED: {len(_FAILS)} assertion(s) failed:")
        for f in _FAILS:
            print(f"  - {f}")
        return 1
    print("PASS — all result-parser assertions held.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
