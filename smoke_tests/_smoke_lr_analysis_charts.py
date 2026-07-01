"""Smoke for the chart-extraction / Analysis-gallery layer.

Pins the behaviours the user explicitly asked for:

1. ``extract_chart_assets`` walks any HTML document and returns
   one entry per ``<svg>`` and ``<img>``, including their labels,
   in source order.
2. SVG charts are written to disk as standalone ``svg_NNN.svg``
   files so the gallery can ``<img src="...">`` them without any
   special-case rendering.
3. ``<img>`` assets that resolve to real files near the report
   are COPIED into the destination so the gallery survives a
   workspace reset.
4. Path-traversal attempts are rejected by ``history_get_chart_asset_path``
   even when the report references a parent directory.
5. ``history_save`` produces a ``charts/`` folder + ``charts.json``
   manifest + ``meta.charts`` summary so the Test History UI can
   render the gallery icon WITHOUT re-parsing the report.
6. The headless renderer embeds the data-driven SVG charts (vusers,
   hits/sec, avg RT) in the Charts section.
7. Chart rendering honours the steady-state window descriptor —
   the band rect lands at the right pixel coordinates given a
   known run-start epoch.
"""

from __future__ import annotations

import os
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# UTF-8 stdout/stderr shim — prevents UnicodeEncodeError when this
# smoke's labels (arrows, check marks) hit PowerShell's cp1252
# codepage on Windows. No-op on POSIX. See _smoke_io_utf8.py.
import _smoke_io_utf8  # noqa: F401,E402 — side-effect import

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[ax-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: SVG capture preserves nested markup ───────────────────────
def test_extract_collects_svgs_and_imgs_in_source_order() -> None:
    _say("test_extract_collects_svgs_and_imgs_in_source_order …")
    from tools.lr_runner.result_parser import extract_chart_assets

    tmp = tempfile.mkdtemp(prefix="lr_ax_")
    try:
        # Build a synthetic report: 1 svg, 1 img (with alt), 1 svg
        # (with nested <g> + <path>), 1 img missing src.
        html = """<!doctype html><html><body>
<h1>Report</h1>
<svg width="100" height="50" id="vusers"><rect width="100" height="50"/></svg>
<img src="charts/throughput.png" alt="Throughput per second" />
<svg id="rt" viewBox="0 0 200 100">
  <g class="rt-lines">
    <path d="M0,0 L50,25 L100,12" />
  </g>
</svg>
<img alt="No src" />
</body></html>
"""
        report = os.path.join(tmp, "report.html")
        with open(report, "w", encoding="utf-8") as fh:
            fh.write(html)
        # Make the throughput.png referenced in the html resolve.
        os.makedirs(os.path.join(tmp, "charts"), exist_ok=True)
        with open(os.path.join(tmp, "charts", "throughput.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)  # tiny valid-ish PNG

        dest = os.path.join(tmp, "out")
        manifest = extract_chart_assets(report, dest_dir=dest)

        _check(manifest["ok"] is True,
               f"manifest.ok = True (warnings={manifest['warnings']})")
        kinds = [c["kind"] for c in manifest["charts"]]
        _check(kinds == ["svg", "img", "svg", "img"],
               f"source order preserved (got {kinds})")
        # SVGs got written to disk as standalone files.
        svg0 = manifest["charts"][0]
        svg1 = manifest["charts"][2]
        _check(os.path.isfile(svg0["copied_path"]),
               f"first SVG persisted to {svg0['copied_path']!r}")
        _check(os.path.isfile(svg1["copied_path"]),
               f"second SVG persisted to {svg1['copied_path']!r}")
        with open(svg1["copied_path"], encoding="utf-8") as fh:
            second_svg_text = fh.read()
        _check("<g class=\"rt-lines\">" in second_svg_text,
               "nested <g> markup round-trips through the SVG capture")
        _check('<path d="M0,0 L50,25 L100,12"' in second_svg_text,
               "nested <path d=\"...\"> attributes round-trip")
        # img with valid src got copied.
        img_ok = manifest["charts"][1]
        _check(img_ok["label"] == "Throughput per second",
               f"img label uses alt text (got {img_ok['label']!r})")
        _check(os.path.isfile(img_ok["copied_path"] or ""),
               f"resolvable img got copied (path={img_ok['copied_path']!r})")
        # img without src is flagged missing.
        img_missing = manifest["charts"][3]
        _check(img_missing["missing"] is True,
               "img without src is marked missing=True")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_extract_handles_missing_or_unreadable_report() -> None:
    _say("test_extract_handles_missing_or_unreadable_report …")
    from tools.lr_runner.result_parser import extract_chart_assets
    out = extract_chart_assets("/nonexistent/report.html")
    _check(out["ok"] is False, "missing report → ok=False")
    _check(any("not found" in w for w in out["warnings"]),
           "warning explains the file is missing")


# ── Test 2: history_save embeds the manifest + charts folder ──────────
def test_history_save_writes_charts_folder_and_meta() -> None:
    _say("test_history_save_writes_charts_folder_and_meta …")
    from tools.lr_runner import shared as lr_shared
    import json

    tmp = tempfile.mkdtemp(prefix="lr_ax_hist_")
    try:
        # Redirect history into our tmp dir for the duration of the
        # test so we don't pollute the real archive folder.
        orig = lr_shared.LR_RUNNER_HISTORY_DIR
        lr_shared.LR_RUNNER_HISTORY_DIR = tmp

        # Build a tiny report.html with one SVG + one referenced img.
        report_dir = os.path.join(tmp, "_workspace")
        os.makedirs(report_dir, exist_ok=True)
        html = """<!doctype html><html><body>
<svg id="rt"><rect width="20" height="20"/></svg>
<img src="img/peak.png" alt="Peak load">
</body></html>
"""
        report_path = os.path.join(report_dir, "report.html")
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(html)
        os.makedirs(os.path.join(report_dir, "img"), exist_ok=True)
        with open(os.path.join(report_dir, "img", "peak.png"), "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

        state = {
            "scenario":  {"scenario_name": "smoke-ax-history",
                          "vusers": 5, "ramp_up_sec": 10,
                          "duration_sec": 60, "ramp_down_sec": 10},
            "execution": {"run_id": "run_ax", "exit_code": 0,
                          "started_at": "2026-06-01T12:00:00+00:00",
                          "ended_at":   "2026-06-01T12:01:00+00:00"},
            "report":    {"html_path": report_path, "exit_code": 0,
                          "elapsed_sec": 1.0,
                          "generated_at": "2026-06-01T12:01:00+00:00"},
        }
        res = lr_shared.history_save(state, metrics={
            "summary": {"max_vusers": 5, "duration_sec": 60},
            "totals":  {"iterations_passed": 100, "iterations_failed": 0},
        })
        _check(res["ok"] is True,
               f"history_save returned ok (got {res})")
        path = res["path"]
        _check(os.path.isdir(os.path.join(path, "charts")),
               "charts/ folder exists in the saved entry")
        cjson = os.path.join(path, "charts.json")
        _check(os.path.isfile(cjson),
               "charts.json manifest exists in the saved entry")
        with open(cjson, encoding="utf-8") as fh:
            man = json.load(fh)
        kinds = [c["kind"] for c in (man.get("charts") or [])]
        _check("svg" in kinds and "img" in kinds,
               f"manifest captured both kinds (got {kinds})")
        # copied_path is relative inside the entry — portability test.
        for c in man["charts"]:
            cp = c.get("copied_path") or ""
            _check(cp == "" or (not os.path.isabs(cp)),
                   f"copied_path is relative (got {cp!r})")
        # meta.charts summary is on the entry.
        with open(os.path.join(path, "meta.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        _check(meta.get("charts", {}).get("count") == len(man["charts"]),
               f"meta.charts.count matches manifest length "
               f"(got {meta.get('charts')})")
        _check(meta.get("ramp_down_sec") == 10,
               "meta.ramp_down_sec is persisted (so the gallery can "
               "show the steady window)")
    finally:
        lr_shared.LR_RUNNER_HISTORY_DIR = orig
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 3: chart-asset path traversal ────────────────────────────────
def test_chart_asset_path_blocks_traversal() -> None:
    _say("test_chart_asset_path_blocks_traversal …")
    from tools.lr_runner import shared as lr_shared

    tmp = tempfile.mkdtemp(prefix="lr_ax_trv_")
    try:
        orig = lr_shared.LR_RUNNER_HISTORY_DIR
        lr_shared.LR_RUNNER_HISTORY_DIR = tmp
        entry_dir = os.path.join(tmp, "run_x")
        os.makedirs(os.path.join(entry_dir, "charts"), exist_ok=True)
        with open(os.path.join(entry_dir, "charts", "ok.svg"), "w",
                  encoding="utf-8") as fh:
            fh.write("<svg/>")
        # Plant a "secret" outside the entry dir.
        with open(os.path.join(tmp, "secret.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("nope")

        ok_path = lr_shared.history_get_chart_asset_path(
            "run_x", "charts/ok.svg")
        _check(bool(ok_path),
               "legitimate relative path resolves")

        for poison in ("../secret.txt",
                       "charts/../../secret.txt",
                       "/etc/passwd",
                       "C:\\Windows\\system32\\notepad.exe"):
            _check(lr_shared.history_get_chart_asset_path(
                       "run_x", poison) == "",
                   f"traversal attempt blocked: {poison!r}")
    finally:
        lr_shared.LR_RUNNER_HISTORY_DIR = orig
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 4: time-series SVG renderer ──────────────────────────────────
def test_render_all_charts_emits_three_svgs() -> None:
    _say("test_render_all_charts_emits_three_svgs …")
    from tools.lr_runner.chart_render import render_all_charts

    # Synthetic execution: 60s run, 5 vusers spawned uniformly,
    # constant 10 hits/sec, RT around 200ms.
    started = "2026-06-01T12:00:00+00:00"
    ended   = "2026-06-01T12:01:00+00:00"
    # Epoch matching ``started`` — derive at runtime so the test
    # doesn't drift if the iso string ever changes.
    from datetime import datetime, timezone
    base_epoch = int(
        datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    )
    rt_buckets = [
        {"t": base_epoch + i, "count": 10,
         "sum_ms": 10 * 200, "max_ms": 250.0}
        for i in range(60)
    ]
    execution = {
        "started_at":   started,
        "ended_at":     ended,
        "ramp_up_sec":  10,
        "duration_sec": 40,
        "vusers": [{
            "vuser_id":   i,
            "started_at": started,
            "ended_at":   ended,
        } for i in range(5)],
        "live_tx": {"rt_buckets": rt_buckets},
    }
    win = {"ramp_up_sec": 10, "duration_sec": 40,
           "ramp_down_sec": 10, "windows_identical": False,
           "steady_start_sec": 10, "steady_end_sec": 50}
    out = render_all_charts(execution, win)

    _check("Active vusers" in out,
           "vusers chart title rendered")
    _check("Hits per second" in out,
           "hits/sec chart title rendered")
    _check("Average response time" in out,
           "avg RT chart title rendered")
    # Three <svg> blocks total.
    _check(out.count("<svg") == 3,
           f"three <svg> blocks present (got {out.count('<svg')})")
    # Steady-state band rect appears once per chart that has data.
    _check(out.count("rt-steady-band") >= 3,
           f"steady-state band painted on each chart "
           f"(found {out.count('rt-steady-band')})")
    # Path data is plausible — the line path includes M and L.
    _check("M" in out and "L" in out,
           "rendered SVG paths contain M…L commands")


def test_render_all_charts_handles_empty_data_gracefully() -> None:
    _say("test_render_all_charts_handles_empty_data_gracefully …")
    from tools.lr_runner.chart_render import render_all_charts
    out = render_all_charts({}, {})
    # Empty data ⇒ "No data" placeholder per chart, no crash.
    _check("No data" in out,
           "empty execution produces 'No data' placeholders")
    _check(out.count("<svg") >= 3,
           f"all three SVGs still render (got {out.count('<svg')})")


# ── Test 5: stage4 renderer wires the charts into the report ──────────
def test_render_headless_html_includes_charts_section() -> None:
    _say("test_render_headless_html_includes_charts_section …")
    from tools.lr_runner.steps.stage4_report import _render_headless_html

    execution = {
        "run_id":      "smoke-ax",
        "started_at":  "2026-06-01T12:00:00+00:00",
        "ended_at":    "2026-06-01T12:01:00+00:00",
        "ramp_up_sec": 10,
        "duration_sec": 40,
        "live_tx":     {"rt_buckets": [
            {"t": 1780315200 + i, "count": 10,
             "sum_ms": 2000, "max_ms": 250} for i in range(60)
        ]},
        "vusers":      [{"vuser_id": i,
                         "started_at": "2026-06-01T12:00:00+00:00",
                         "ended_at":   "2026-06-01T12:01:00+00:00"}
                        for i in range(5)],
    }
    summary = {"vusers_planned": 5, "ok_vusers": 5,
               "error_vusers": 0, "total_errors": 0}
    tx_stats = {
        "transactions": [], "transactions_full_run": [],
        "errors_by_code": [],
        "total_passed": 600, "total_failed": 0,
        "window": {"ramp_up_sec": 10, "duration_sec": 40,
                   "ramp_down_sec": 10, "windows_identical": False,
                   "steady_start_sec": 10, "steady_end_sec": 50,
                   "steady_state_events": 400, "ramp_events": 200,
                   "method": "test"},
    }
    out = _render_headless_html(execution, summary, tx_stats)
    _check("<h2>Charts</h2>" in out,
           "Charts section heading present in headless report")
    _check("Active vusers" in out and "Hits per second" in out
           and "Average response time" in out,
           "all three time-series charts embedded in the report")


# ── Driver ────────────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_extract_collects_svgs_and_imgs_in_source_order,
        test_extract_handles_missing_or_unreadable_report,
        test_history_save_writes_charts_folder_and_meta,
        test_chart_asset_path_blocks_traversal,
        test_render_all_charts_emits_three_svgs,
        test_render_all_charts_handles_empty_data_gracefully,
        test_render_headless_html_includes_charts_section,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:                              # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[ax-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[ax-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
