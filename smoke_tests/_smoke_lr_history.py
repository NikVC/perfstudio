"""Smoke test for the LR Runner test-history feature.

User ask (2026-06-05): "in analysis, i need history of previous tests.
in case if i need to check/compare old test result. I will have option
to just click and check it."

These tests pin down the contract for the history feature:

  1. ``history_save`` writes a self-contained folder (report.html +
     metrics.json + meta.json + state snapshots) under
     ``LR_RUNNER_HISTORY_DIR`` and returns the new entry's name.
  2. ``history_list`` returns newest-first, with the headline metrics
     lifted out of meta.json so the listing UI has them without
     re-parsing each metrics.json.
  3. ``history_get_metrics`` returns the parsed metrics dict for the
     compare endpoint.
  4. ``history_get_report_path`` returns the absolute on-disk path to
     the saved report.html (used by the GET endpoint that streams it
     to the iframe). It refuses path-traversal attempts.
  5. ``history_delete`` is idempotent.
  6. ``history_set_description`` updates meta.json in place.
  7. ``/lrr/reset`` does NOT touch the history folder — the user
     explicitly asked saved test runs to survive resets and restarts.
  8. The HTTP layer round-trips correctly through ``handle_get`` /
     ``handle_post`` — list, compare, delete, describe.

Pure unit-level tests against the in-process helpers. We snapshot real
production paths before mutating them so running this smoke does NOT
clobber the user's archived runs.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"[FAIL] {msg}")


def _wipe_history_dir() -> None:
    """Empty the isolated history directory so each test starts from a
    known-clean state. Cheap (the dir has at most a handful of entries
    in tests). Done from a helper so the loop runner can call it
    between tests without each test having to remember."""
    from tools.lr_runner import shared as sh
    if os.path.isdir(sh.LR_RUNNER_HISTORY_DIR):
        for entry in os.listdir(sh.LR_RUNNER_HISTORY_DIR):
            shutil.rmtree(os.path.join(sh.LR_RUNNER_HISTORY_DIR, entry),
                          ignore_errors=True)


def _isolate_runner(tmp_root: str) -> None:
    """Re-point the LR Runner package globals into a tmp scratch
    directory so the test never touches production data."""
    from tools.lr_runner import shared as sh

    base    = os.path.join(tmp_root, "lr_runner", "workspace")
    outputs = os.path.join(tmp_root, "lr_runner", "outputs")
    history = os.path.join(tmp_root, "lr_runner", "history")
    os.makedirs(base,    exist_ok=True)
    os.makedirs(outputs, exist_ok=True)
    os.makedirs(history, exist_ok=True)

    sh.LR_RUNNER_WORKSPACE       = base
    sh.LR_RUNNER_OUTPUTS         = outputs
    sh.LR_RUNNER_SCRIPT_DIR      = os.path.join(base, "script")
    sh.LR_RUNNER_RESULTS_DIR     = os.path.join(base, "results")
    sh.LR_RUNNER_REPLAY_LOG_DIR  = os.path.join(base, "replay_logs")
    sh.LR_RUNNER_RUN_LOG_DIR     = os.path.join(base, "run_logs")
    sh.LR_RUNNER_REPORT_LOG_DIR  = os.path.join(base, "report_logs")
    sh.LR_RUNNER_STATE_FILE      = os.path.join(base, "state.json")
    sh.LR_RUNNER_SCRIPT_ZIP      = os.path.join(base, "script.zip")
    sh.LR_RUNNER_SCENARIO_LRS    = os.path.join(outputs, "scenario.lrs")
    sh.LR_RUNNER_RUN_README      = os.path.join(outputs, "RUN_INSTRUCTIONS.txt")
    sh.LR_RUNNER_BUNDLE_ZIP      = os.path.join(outputs, "lr_runner_bundle.zip")
    sh.LR_RUNNER_REPORT_HTML     = os.path.join(outputs, "report.html")
    sh.LR_RUNNER_LIBRARY_DIR     = os.path.join(base, "library")
    sh.LR_RUNNER_HISTORY_DIR     = history
    sh.ensure_lr_runner_dirs()


def _make_fake_report_state(*, scenario_name: str = "iphone17_smoke",
                            vusers: int = 25,
                            avg_resp_time: float = 0.8,
                            pass_rate: float = 1.0,
                            iterations_failed: int = 0,
                            total_hits: int = 1234) -> dict:
    """Build a state dict + on-disk report.html that history_save
    can snapshot, simulating a successful Stage 4 run."""
    from tools.lr_runner import shared as sh

    # Drop a stub report.html so the required-file check passes.
    with open(sh.LR_RUNNER_REPORT_HTML, "w", encoding="utf-8") as fh:
        fh.write(f"<html><body>Fake report for {scenario_name}</body></html>")

    return {
        "scenario": {
            "scenario_name":  scenario_name,
            "vusers":         vusers,
            "iterations":     3,
            "ramp_up_sec":    45,
            "pacing_sec":     2,
            "log_level":      "extended",
            "load_generator": "localhost",
        },
        "execution": {
            "run_id":     f"run_{scenario_name}",
            "started_at": "2026-06-05T10:00:00+00:00",
            "ended_at":   "2026-06-05T10:05:00+00:00",
            "exit_code":  0,
        },
        "report": {
            "html_path":    sh.LR_RUNNER_REPORT_HTML,
            "log_path":     "",
            "generated_at": "2026-06-05T10:05:30+00:00",
            "exit_code":    0,
            "elapsed_sec":  12.5,
        },
    }


def _make_fake_metrics(*, avg_resp_time: float = 0.8,
                       pass_rate: float = 1.0,
                       iterations_failed: int = 0,
                       total_hits: int = 1234,
                       max_resp_time: float = 2.4) -> dict:
    return {
        "ok": True,
        "summary": {
            "max_vusers":       25,
            "duration_sec":     300.0,
            "total_hits":       total_hits,
            "avg_hits_per_sec": total_hits / 300.0,
        },
        "transactions": [
            {"name": "login",  "avg_sec": avg_resp_time,
             "min_sec": 0.1, "max_sec": max_resp_time,
             "passed": 100, "failed": 0, "stopped": 0},
            {"name": "search", "avg_sec": avg_resp_time + 0.2,
             "min_sec": 0.2, "max_sec": max_resp_time + 0.5,
             "passed": 100, "failed": iterations_failed, "stopped": 0},
        ],
        "http_codes": {"200": total_hits, "500": 0},
        "errors":     [],
        "totals": {
            "iterations_passed":   100,
            "iterations_failed":   iterations_failed,
            "iterations_stopped":  0,
            "pass_rate":           pass_rate,
            "avg_resp_time_sec":   avg_resp_time,
            "max_resp_time_sec":   max_resp_time,
            "http_error_count":    iterations_failed,
        },
        "warnings": [],
    }


# ───────────────────────────────────────────────────────────────────────────
# Tests
# ───────────────────────────────────────────────────────────────────────────

def test_save_refused_when_no_report():
    from tools.lr_runner import shared as sh

    state = {"scenario": {}, "execution": {}, "report": {}}
    res = sh.history_save(state, metrics={}, stdout_log_path=None)
    _assert(not res.get("ok"), "save with no report.html refused")
    _assert("report.html" in (res.get("error") or "").lower()
            or "no report" in (res.get("error") or "").lower(),
            f"error mentions report.html (got {res.get('error')!r})")


def test_round_trip_save_list_get_delete():
    from tools.lr_runner import shared as sh

    state   = _make_fake_report_state()
    metrics = _make_fake_metrics()

    res = sh.history_save(state, metrics=metrics, stdout_log_path=None)
    _assert(res.get("ok"), f"first save succeeds (got {res!r})")
    name = res.get("name") or ""
    _assert(name.startswith("run_"),
            f"entry name is timestamped run_<...> (got {name!r})")
    saved_path = res.get("path") or ""
    _assert(os.path.isfile(os.path.join(saved_path, "report.html")),
            "report.html copied into entry")
    _assert(os.path.isfile(os.path.join(saved_path, "metrics.json")),
            "metrics.json written")
    _assert(os.path.isfile(os.path.join(saved_path, "meta.json")),
            "meta.json written")
    _assert(os.path.isfile(os.path.join(saved_path, "scenario_state.json")),
            "scenario_state.json snapshotted")
    _assert(os.path.isfile(os.path.join(saved_path, "execution_state.json")),
            "execution_state.json snapshotted")

    entries = sh.history_list()
    _assert(len(entries) == 1, f"list shows 1 entry (got {len(entries)})")
    e = entries[0]
    _assert(e["name"] == name, "name preserved")
    _assert(e["scenario_name"] == "iphone17_smoke",
            f"scenario_name lifted (got {e['scenario_name']!r})")
    _assert(e["vusers"] == 25,             "vusers preserved")
    _assert(e["iterations"] == 3,          "iterations preserved")
    s = e.get("summary") or {}
    _assert(s.get("total_hits") == 1234,   "summary.total_hits lifted")
    _assert(s.get("pass_rate") == 1.0,     "summary.pass_rate lifted")
    _assert(s.get("transaction_count") == 2,
            "summary.transaction_count derived from metrics")
    _assert(e.get("has_report") is True,   "has_report flag set")
    _assert(e.get("has_metrics") is True,  "has_metrics flag set")

    # ── Read-side helpers ────────────────────────────────────────
    rp = sh.history_get_report_path(name)
    _assert(rp and os.path.isfile(rp),
            f"history_get_report_path returns absolute file (got {rp!r})")
    m  = sh.history_get_metrics(name)
    _assert(m.get("ok") is True,           "metrics round-trip preserves payload")
    _assert(((m.get("totals") or {}).get("iterations_passed")) == 100,
            "metrics.totals.iterations_passed preserved")

    # ── Description set ──────────────────────────────────────────
    res = sh.history_set_description(name, "Smoke run for compare")
    _assert(res.get("ok"), f"set_description ok (got {res!r})")
    entries = sh.history_list()
    _assert(entries[0]["description"] == "Smoke run for compare",
            "description shows up in list")

    # ── Path-traversal hardening ─────────────────────────────────
    _assert(sh.history_get_report_path("../etc/passwd") == "",
            "path-traversal name rejected by history_get_report_path")
    _assert(sh.history_get_report_path("..\\foo") == "",
            "Windows-style traversal rejected too")

    # ── Delete idempotent ────────────────────────────────────────
    res = sh.history_delete(name)
    _assert(res.get("ok") and res.get("removed") is True, "delete removes")
    res = sh.history_delete(name)
    _assert(res.get("ok") and res.get("removed") is False,
            "delete idempotent (removed=False)")
    _assert(len(sh.history_list()) == 0,
            "list empty after delete")


def test_two_saves_get_distinct_folders():
    """Two saves in the same second must NOT collide. The
    short_hash + collision-bumping branch covers this."""
    from tools.lr_runner import shared as sh

    state   = _make_fake_report_state(scenario_name="back_to_back")
    metrics = _make_fake_metrics()
    a = sh.history_save(state, metrics=metrics, stdout_log_path=None)
    b = sh.history_save(state, metrics=metrics, stdout_log_path=None)
    _assert(a.get("ok") and b.get("ok"),
            f"both saves succeed (a={a.get('ok')}, b={b.get('ok')})")
    _assert(a["name"] != b["name"],
            f"two saves got distinct names ({a['name']} vs {b['name']})")
    _assert(len(sh.history_list()) == 2,
            "list shows 2 entries after two saves")

    # Cleanup so this test doesn't leak into the next one.
    sh.history_delete(a["name"])
    sh.history_delete(b["name"])


def test_reset_preserves_history():
    """The user's core ask: history must survive ``/lrr/reset``."""
    from tools.lr_runner import shared as sh
    from tools.lr_runner import handlers

    state   = _make_fake_report_state(scenario_name="survivor")
    metrics = _make_fake_metrics()
    saved   = sh.history_save(state, metrics=metrics, stdout_log_path=None)
    _assert(saved.get("ok"), "fixture save ok")
    name = saved["name"]

    captured: list[tuple] = []
    def fake_send(payload, status=None):
        captured.append((status, payload))

    handlers._handle_reset(fake_send)
    _assert(captured and captured[0][1].get("ok"),
            f"reset returned ok (captured={captured!r})")

    entries = sh.history_list()
    _assert(len(entries) == 1 and entries[0]["name"] == name,
            "history survivor still on disk after reset <- the fix")

    sh.history_delete(name)


def test_http_routes_round_trip():
    """Exercise the dispatcher so we cover route-string parsing,
    /lrr/history/list / report / compare / delete / describe end-to-
    end."""
    from tools.lr_runner import handlers
    from tools.lr_runner import shared as sh

    # Seed two distinct runs so compare has something to do.
    a_state = _make_fake_report_state(scenario_name="alpha", vusers=10)
    a_met   = _make_fake_metrics(avg_resp_time=0.5, pass_rate=1.0,
                                 iterations_failed=0, total_hits=1000)
    a = sh.history_save(a_state, metrics=a_met, stdout_log_path=None)
    b_state = _make_fake_report_state(scenario_name="beta",  vusers=20)
    b_met   = _make_fake_metrics(avg_resp_time=0.9, pass_rate=0.95,
                                 iterations_failed=5, total_hits=1800)
    b = sh.history_save(b_state, metrics=b_met, stdout_log_path=None)
    _assert(a.get("ok") and b.get("ok"),
            "both fixture saves ok before HTTP round-trip")

    # ── GET /lrr/history/list ─────────────────────────────────────
    captured: list[tuple] = []
    def fake_send(payload, status=None):
        captured.append((status, payload))

    handled = handlers.handle_get("/lrr/history/list", fake_send)
    _assert(handled, "GET /lrr/history/list claimed")
    payload = captured[-1][1]
    _assert(payload.get("ok") is True, "list returns ok=True")
    _assert(len(payload.get("entries") or []) == 2,
            f"list returns 2 entries (got {len(payload.get('entries') or [])})")

    # ── GET /lrr/history/compare?a=…&b=… ─────────────────────────
    captured.clear()
    qs = f"/lrr/history/compare?a={a['name']}&b={b['name']}"
    handled = handlers.handle_get(qs, fake_send)
    _assert(handled, "GET /lrr/history/compare claimed")
    payload = captured[-1][1]
    _assert(payload.get("ok") is True, f"compare ok=True (got {payload!r})")
    _assert("a" in payload and "b" in payload,
            "compare payload has a + b keys")
    _assert(payload["a"]["name"] == a["name"], "a.name matches")
    _assert(payload["b"]["name"] == b["name"], "b.name matches")
    _assert(payload["a"]["metrics"]["totals"]["avg_resp_time_sec"] == 0.5,
            "a.metrics.totals.avg_resp_time_sec round-tripped")
    _assert(payload["b"]["metrics"]["totals"]["iterations_failed"] == 5,
            "b.metrics.totals.iterations_failed round-tripped")

    # ── GET /lrr/history/compare with same id rejected ───────────
    captured.clear()
    handlers.handle_get(f"/lrr/history/compare?a={a['name']}&b={a['name']}",
                        fake_send)
    payload = captured[-1][1]
    _assert(payload.get("ok") is False,
            "compare same id returns ok=False")
    _assert("DIFFERENT" in (payload.get("error") or "").upper(),
            "error message asks for different ids")

    # ── POST /lrr/history/describe ───────────────────────────────
    # Avoid non-ASCII so this test runs on Windows consoles using cp1252
    # without UnicodeEncodeError on the [ok] print line.
    captured.clear()
    handlers.handle_post("/lrr/history/describe", b"",
                         json.dumps({"name": a["name"],
                                     "description": "alpha run for diff"}),
                         fake_send)
    payload = captured[-1][1]
    _assert(payload.get("ok") is True,
            f"describe ok (got ok={payload.get('ok')})")
    entries = sh.history_list()
    a_after = next((e for e in entries if e["name"] == a["name"]), None)
    _assert(a_after and a_after["description"] == "alpha run for diff",
            "describe persisted description on entry")

    # ── POST /lrr/history/delete ─────────────────────────────────
    captured.clear()
    handlers.handle_post("/lrr/history/delete", b"",
                         json.dumps({"name": a["name"]}), fake_send)
    payload = captured[-1][1]
    _assert(payload.get("ok") is True, "delete ok")
    _assert(payload.get("removed") is True,
            "delete reports removed=True the first time")
    _assert(len(payload.get("entries") or []) == 1,
            "delete payload includes remaining 1 entry")

    # ── Cleanup so the next test sees an empty history ───────────
    sh.history_delete(b["name"])


# ───────────────────────────────────────────────────────────────────────────
# Driver
# ───────────────────────────────────────────────────────────────────────────

def main() -> int:
    tmp = tempfile.mkdtemp(prefix="lr_history_smoke_")
    try:
        _isolate_runner(tmp)

        for fn in (
            test_save_refused_when_no_report,
            test_round_trip_save_list_get_delete,
            test_two_saves_get_distinct_folders,
            test_reset_preserves_history,
            test_http_routes_round_trip,
        ):
            print(f"\n== {fn.__name__} ==")
            _wipe_history_dir()
            fn()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{_TESTS_RUN} test(s) ran, {_TESTS_FAIL} failed")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
