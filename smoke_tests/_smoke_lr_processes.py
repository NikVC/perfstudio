"""Smoke — "Running LR processes" panel.

Pins the four contracts behind the new GUI panel so a future
refactor can't silently regress any of them:

1. **``list_lr_processes`` parses tasklist CSV output correctly.**
   We mock ``subprocess.run`` to return synthetic tasklist payloads
   (one with running mdrv pids, one empty, one quoted-comma row to
   exercise the CSV parser) and assert pid / image / mem extraction.

2. **``tracked_pids`` flag flows through.** The snapshot must mark
   pids the caller passed in as ``tracked: True`` and pin them to
   the top of the sort order — that's how the UI distinguishes
   "pid from the current run" from "orphan from a crashed run".

3. **HTTP routes are dispatched.** Static assertions on
   ``handlers.py``: GET ``/lrr/processes``, POST ``/lrr/kill_pid``,
   POST ``/lrr/kill_all`` are wired and re-snapshot post-kill.

4. **Both UIs have the panel.** Static check that
   ``lr_runner.html`` and ``static/lr_pipeline.html`` both define
   the panel container, refresh button, and kill_pid fetch path.
   Saves a future "is the panel actually rendered on the agent
   page too?" headache.

Run::

    python _smoke_lr_processes.py
"""

from __future__ import annotations

import inspect
import os
import sys
import types
from pathlib import Path
from unittest import mock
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
    print(f"[procs-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: tasklist CSV parser + tracked-pids flag ──────────────────
def test_list_lr_processes_parses_tasklist_csv() -> None:
    _say("test_list_lr_processes_parses_tasklist_csv …")

    from tools.lr_runner import lr_proc

    _check(callable(getattr(lr_proc, "list_lr_processes", None)),
           "list_lr_processes is exported from lr_proc")
    _check(callable(getattr(lr_proc, "_parse_tasklist_csv_row", None)),
           "_parse_tasklist_csv_row helper exists")

    # Direct CSV row test — the parser MUST handle a quoted comma in
    # the image-name field (real Windows installs sometimes report
    # processes with comma-bearing names).
    parsed = lr_proc._parse_tasklist_csv_row(
        '"weird, name.exe","1234","Console","1","53,248 K"'
    )
    _check(parsed == ["weird, name.exe", "1234", "Console", "1", "53,248 K"],
           "CSV parser keeps embedded commas inside quoted fields")

    _check(lr_proc._parse_tasklist_mem_kb("53,248 K") == 53248,
           "memory parser strips locale separators (53,248 K → 53248)")
    _check(lr_proc._parse_tasklist_mem_kb("") == 0,
           "memory parser returns 0 on empty input (no crash)")


# ── Test 2: snapshot returns the right shape with mocked tasklist ────
def test_snapshot_uses_mocked_tasklist_and_marks_tracked() -> None:
    _say("test_snapshot_uses_mocked_tasklist_and_marks_tracked …")

    from tools.lr_runner import lr_proc

    # Pretend we're running on Windows so the function actually polls.
    # Two images respond, one returns no matches, one is unsupported.
    fake_outputs = {
        "mdrv.exe":      ('"mdrv.exe","1234","Console","1","53,248 K"\r\n'
                          '"mdrv.exe","1235","Console","1","42,000 K"\r\n'),
        "Wlrun.exe":     ('"Wlrun.exe","9999","Console","1","128,000 K"\r\n'),
        "magentproc.exe": "INFO: No tasks are running which match the specified criteria.\r\n",
        "analysisui.exe": "",
    }

    def _fake_run(cmd, *args, **kwargs):
        # ``cmd`` is the tasklist invocation — image name follows
        # 'IMAGENAME eq '. Pull it out and serve the canned reply.
        image = ""
        for tok in cmd:
            if tok.startswith("IMAGENAME eq "):
                image = tok.split(" ", 2)[-1]
        result = mock.Mock()
        result.stdout = fake_outputs.get(image, "")
        result.returncode = 0
        return result

    with mock.patch.object(lr_proc, "sys") as fake_sys, \
         mock.patch.object(lr_proc, "subprocess") as fake_subp:
        fake_sys.platform = "win32"
        fake_subp.run = _fake_run
        snap = lr_proc.list_lr_processes(
            tracked_pids={1234, 9999},
        )

    _check(snap["ok"] is True and snap["supported"] is True,
           "snapshot is ok+supported on simulated Windows host")
    pids = [p["pid"] for p in snap["processes"]]
    _check(pids == [1234, 9999, 1235],
           "tracked pids (1234, 9999) are pinned to the top, "
           "untracked (1235) follows — got " + str(pids))
    by_pid = {p["pid"]: p for p in snap["processes"]}
    _check(by_pid[1234]["tracked"] is True,
           "pid 1234 is marked tracked=True")
    _check(by_pid[1235]["tracked"] is False,
           "pid 1235 (not in tracked set) is marked tracked=False")
    _check(by_pid[1234]["mem_kb"] == 53248,
           "memory column parsed for pid 1234 (53,248 K → 53248)")
    _check("2 mdrv.exe" in snap["summary"]
           and "1 Wlrun.exe" in snap["summary"],
           "summary string lists per-image counts: " + snap["summary"])


# ── Test 3: snapshot is a graceful no-op on non-Windows ──────────────
def test_snapshot_returns_supported_false_off_windows() -> None:
    _say("test_snapshot_returns_supported_false_off_windows …")

    from tools.lr_runner import lr_proc

    with mock.patch.object(lr_proc, "sys") as fake_sys:
        fake_sys.platform = "linux"
        snap = lr_proc.list_lr_processes()
    _check(snap["ok"] is True
           and snap["supported"] is False
           and snap["processes"] == [],
           "non-Windows hosts get supported=False with an empty list "
           "(panel can show a banner instead of breaking)")


# ── Test 4: HTTP handlers + dispatcher wiring ────────────────────────
def test_http_routes_are_dispatched() -> None:
    _say("test_http_routes_are_dispatched …")

    from tools.lr_runner import handlers as h

    _check(callable(getattr(h, "_handle_processes", None)),
           "_handle_processes handler defined")
    _check(callable(getattr(h, "_handle_kill_pid", None)),
           "_handle_kill_pid handler defined")
    _check(callable(getattr(h, "_handle_kill_all", None)),
           "_handle_kill_all handler defined")

    src = Path(h.__file__).read_text(encoding="utf-8")
    _check('if path == "/lrr/processes":' in src
           and "_handle_processes(send_json)" in src,
           "GET /lrr/processes is wired in handle_get")
    _check('if path == "/lrr/kill_pid":' in src
           and "_handle_kill_pid(raw_body_text, send_json)" in src,
           "POST /lrr/kill_pid is wired in handle_post")
    _check('if path == "/lrr/kill_all":' in src
           and "_handle_kill_all(send_json)" in src,
           "POST /lrr/kill_all is wired in handle_post")
    _check("snapshot" in src,
           "kill handlers re-snapshot after the kill so the UI sees "
           "the post-kill table without an extra round-trip")


# ── Test 5: kill_pid handler refuses non-LR pids ─────────────────────
def test_kill_pid_handler_refuses_unknown_pid() -> None:
    _say("test_kill_pid_handler_refuses_unknown_pid …")

    from tools.lr_runner import handlers as h

    sent: list[tuple] = []

    def _send_json(payload, status=200):
        sent.append((status, payload))

    # No pid in body → 400.
    h._handle_kill_pid('{"pid": 0}', _send_json)
    _check(sent and sent[-1][0] == 400
           and "must be a positive integer" in sent[-1][1].get("error", ""),
           "kill_pid rejects pid=0 with 400")

    # pid not in current LR snapshot → 400 (defence-in-depth so a
    # tampered request can't kill arbitrary host processes).
    sent.clear()
    with mock.patch.object(h, "list_lr_processes") as fake_snap:
        fake_snap.return_value = {"processes": [],
                                   "polled_at": "2026-01-01T00:00:00Z"}
        h._handle_kill_pid('{"pid": 4242}', _send_json)
    _check(sent and sent[-1][0] == 400
           and "not currently a LoadRunner process" in sent[-1][1].get("error", ""),
           "kill_pid rejects pids that aren't in the live snapshot — "
           "no killing of unrelated host processes")


# ── Test 6: both UIs have the panel ──────────────────────────────────
def test_runner_html_has_panel() -> None:
    _say("test_runner_html_has_panel …")

    runner_html = Path(HERE) / "tools" / "lr_runner" / "static" / "lr_runner.html"
    src = runner_html.read_text(encoding="utf-8")
    _check('id="procPanel"' in src,
           "lr_runner.html has the proc-panel container element")
    _check('id="procRefreshBtn"' in src
           and "/lrr/processes" in src,
           "lr_runner.html refresh button calls /lrr/processes")
    _check('id="procKillAllBtn"' in src
           and "/lrr/kill_all" in src,
           "lr_runner.html kill-all button calls /lrr/kill_all")
    _check("/lrr/kill_pid" in src,
           "lr_runner.html per-row kill button calls /lrr/kill_pid")


def test_pipeline_html_has_panel() -> None:
    _say("test_pipeline_html_has_panel …")

    pipeline_html = Path(HERE) / "static" / "lr_pipeline.html"
    src = pipeline_html.read_text(encoding="utf-8")
    _check('id="procPanelInline"' in src,
           "lr_pipeline.html has the inline proc-panel container")
    _check('id="procToggleBtn"' in src,
           "lr_pipeline.html has the 'Running processes' toggle button")
    _check("/lrr/processes" in src,
           "lr_pipeline.html refresh logic calls /lrr/processes")
    _check("/lrr/kill_pid" in src and "/lrr/kill_all" in src,
           "lr_pipeline.html wires both kill_pid and kill_all")


# ── Driver ───────────────────────────────────────────────────────────
def main() -> int:
    test_list_lr_processes_parses_tasklist_csv()
    test_snapshot_uses_mocked_tasklist_and_marks_tracked()
    test_snapshot_returns_supported_false_off_windows()
    test_http_routes_are_dispatched()
    test_kill_pid_handler_refuses_unknown_pid()
    test_runner_html_has_panel()
    test_pipeline_html_has_panel()

    if _FAILURES:
        print("")
        print(f"[procs-smoke] FAILED — {len(_FAILURES)} assertion(s) "
              f"failed:")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("")
    print("[procs-smoke] OK — all 7 test functions passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
