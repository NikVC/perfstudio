"""Subprocess helpers for the LR Runner.

Three patterns recur across Stages 2/3/4 — synchronous "run and parse",
background "spawn and poll", and "is this pid still alive?". Centralising
them here keeps each stage focused on its domain (log parsing, scenario
fields, report layout) instead of the same try/except/timeout dance.

Why not just call ``subprocess.run`` inline? Two reasons:

    1. We need ALL output captured to a file on disk so the UI can
       link to "view full log" from the per-stage success/failure
       banner. Inline ``capture_output=True`` loses it in memory.
    2. Stage 3 (Wlrun.exe) is long-running and must NOT block the HTTP
       handler — we need ``Popen`` + status polling. Keeping the same
       process model for all three stages avoids "why does this one
       file launch differently?" surprises.

Cross-platform note: this tool is Windows-first (LoadRunner is
Windows-only). The ``creationflags`` we set are no-ops on POSIX, so
nothing here actively breaks on Linux/macOS — it just won't find any
LR binaries to talk to."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional


# On Windows, CREATE_NEW_PROCESS_GROUP lets us send Ctrl-Break to kill
# a tree of LR processes cleanly (Wlrun.exe in particular spawns helper
# processes for each vuser). Hard ``TerminateProcess`` works too but
# can leave temp files behind.
_WIN_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


@dataclass
class ProcResult:
    """Outcome of a blocking subprocess call. Held as a dataclass so
    callers can pass it around / pattern-match on it instead of juggling
    a tuple.

    ``cancelled`` is the cooperative-cancel signal: True when the
    caller's ``cancel_flag`` (passed to :func:`run_blocking`) fired
    while the process was still running. Distinct from ``timed_out``
    so the surrounding stage handler can render the right banner —
    "you cancelled" vs "we hit the timeout"."""
    ok:           bool
    exit_code:    int
    stdout:       str
    stderr:       str
    log_path:     str
    elapsed_sec:  float
    timed_out:    bool
    cmd_repr:     str    # shell-friendly version of cmd for log headers
    cancelled:    bool = False

    def head(self, n: int = 60) -> str:
        """First ``n`` lines of stdout — used in error banners so the
        UI can show what failed without forcing the user to open the
        full log file."""
        return "\n".join(self.stdout.splitlines()[:n])


def _format_cmd(cmd: list[str]) -> str:
    """Shell-friendly rendering of the argv list — for log headers and
    user-facing error messages. Uses ``shlex.join`` on POSIX and a
    home-rolled quoter on Windows (shlex's POSIX rules break Windows
    paths with backslashes)."""
    if sys.platform == "win32":
        parts = []
        for a in cmd:
            # Quote anything with spaces or special chars.
            if " " in a or "\t" in a or '"' in a:
                parts.append('"' + a.replace('"', '\\"') + '"')
            else:
                parts.append(a)
        return " ".join(parts)
    return shlex.join(cmd)


def run_blocking(cmd: list[str], *,
                 cwd: Optional[str] = None,
                 timeout_sec: int = 600,
                 log_path: Optional[str] = None,
                 env: Optional[dict] = None,
                 cancel_flag: Optional[threading.Event] = None,
                 on_pid: Optional["callable"] = None) -> ProcResult:
    """Run ``cmd`` to completion and return a :class:`ProcResult`.

    Captures stdout+stderr (merged) both to memory AND to ``log_path``
    if provided — the on-disk copy is what the UI links to and it
    survives across requests, the in-memory copy is what we parse for
    structured findings.

    ``timeout_sec`` is a hard wall-clock limit. On timeout we kill the
    process tree and return with ``timed_out=True``.

    ``cancel_flag`` is an optional :class:`threading.Event`. When set,
    the wait loop breaks within ~250ms (one poll cadence), the child
    process tree is killed, and the result returns with
    ``cancelled=True``. Distinct from ``timed_out`` so callers can
    render "you cancelled" vs "we hit the timeout". Without this,
    long-running children like ``analysisui.exe`` (Stage 4 report)
    parked the agent thread for the whole duration even after
    ``/agent/cancel`` had been clicked.

    ``on_pid`` is a callback that's invoked exactly once with the
    spawned child's pid right after :class:`subprocess.Popen` returns
    successfully. Useful for callers that need to track / publish the
    pid (e.g. a UI status panel) without re-implementing the whole
    spawn dance."""
    started = time.time()
    cmd_repr = _format_cmd(cmd)

    # Open the log file lazily so callers who pass log_path=None don't
    # touch the filesystem at all (useful for unit tests).
    log_fh = None
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
        log_fh.write(f"# LR Runner: {cmd_repr}\n")
        log_fh.write(f"# cwd: {cwd or os.getcwd()}\n")
        log_fh.write(f"# started: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
        log_fh.write("# " + "─" * 70 + "\n")
        log_fh.flush()

    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1,                                 # line-buffered
            creationflags=_WIN_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
        )
    except FileNotFoundError as exc:
        # Binary missing — return a clean ProcResult instead of raising
        # so callers can render a normal "not found" banner.
        if log_fh:
            log_fh.write(f"FAILED TO LAUNCH: {exc}\n")
            log_fh.close()
        return ProcResult(
            ok=False, exit_code=-1, stdout="", stderr=str(exc),
            log_path=log_path or "", elapsed_sec=0.0,
            timed_out=False, cmd_repr=cmd_repr,
        )

    # Hand the pid back to the caller's registry (if any). Done
    # IMMEDIATELY after Popen so the cancel handler has the pid in
    # hand before any meaningful work runs in the child — racing
    # the child's startup vs. the user's cancel-click is the worst
    # case and we want it to win.
    if on_pid is not None:
        try:
            on_pid(proc.pid)
        except Exception:
            # Telemetry callback should never bring down the run.
            pass

    # Stream output line-by-line to BOTH the log file and the in-memory
    # buffer. The naive shape — a single ``for line in
    # iter(proc.stdout.readline, "")`` loop on the main thread — has
    # one fatal flaw on Windows: when the child stops emitting output
    # (e.g. mdrv.exe blocked on a server response that never arrives),
    # ``readline()`` blocks indefinitely with no way to honour the
    # caller's ``timeout_sec`` until the next line arrives. We hit
    # exactly that on a 30-minute hang where the agent thread sat in
    # readline() and the 600s timeout never fired.
    #
    # Fix: run the read loop on a daemon thread that just appends
    # whatever bytes the child produces, and let the MAIN thread own
    # the wall-clock deadline via ``proc.wait(timeout=remaining)``.
    # That gives us two independent clocks — the reader can sit in
    # readline() forever without preventing the main thread from
    # killing the process tree when the deadline lapses.
    stdout_chunks: list[str] = []
    reader_lock = threading.Lock()

    def _drain() -> None:
        try:
            assert proc.stdout is not None
            for line in iter(proc.stdout.readline, ""):
                with reader_lock:
                    stdout_chunks.append(line)
                if log_fh:
                    try:
                        log_fh.write(line)
                        log_fh.flush()
                    except Exception:
                        # Disk full / log file closed — keep draining
                        # so the child doesn't block on a full pipe.
                        pass
        except Exception:
            # Pipe closed mid-read after we killed the child. That's
            # the expected unwind path on timeout — swallow it so the
            # thread terminates quietly.
            pass

    reader_th = threading.Thread(target=_drain, name="lr_proc_reader",
                                 daemon=True)
    reader_th.start()

    timed_out = False
    cancelled = False
    deadline  = started + timeout_sec
    # Poll cadence — the smaller, the snappier cancel feels; the
    # bigger, the cheaper. 250 ms hits the "feels instant" threshold
    # without measurably loading the host even on a 30-min run.
    POLL_SEC = 0.25
    try:
        # Poll-and-wait loop. Without this, ``proc.wait(timeout=remaining)``
        # parks the thread for the full ``timeout_sec`` and a cooperative
        # cancel never gets a look-in. The loop wakes up every
        # POLL_SEC seconds, checks the cancel flag, and re-issues
        # ``wait`` with a short slice.
        while True:
            if cancel_flag is not None and cancel_flag.is_set():
                # Caller-driven abort. Kill the tree and break — the
                # post-loop cleanup below handles the wait/drain.
                cancelled = True
                _kill_process_tree(proc.pid)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                break
            remaining = deadline - time.time()
            if remaining <= 0:
                # Synthesise the same exception path the original
                # single-wait code took so the existing log message
                # stays accurate.
                raise subprocess.TimeoutExpired(cmd, timeout_sec)
            try:
                proc.wait(timeout=min(POLL_SEC, remaining))
                break       # process exited cleanly
            except subprocess.TimeoutExpired:
                # Slice expired without the child exiting — go round
                # again to recheck cancel_flag and the wall clock.
                continue
    except subprocess.TimeoutExpired:
        # Hard deadline reached. Kill the whole process tree (helper
        # processes mdrv may have spawned) so we don't leave orphans
        # holding ports / files open.
        timed_out = True
        _kill_process_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # Some Windows AV products briefly hold a handle on the
            # child after TerminateProcess returns — give up after a
            # second wait and let the OS clean up.
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

    # Give the reader a moment to drain any output the child flushed
    # right before exiting / being killed. Don't wait forever — the
    # daemon thread is fine to outlive us if the pipe is wedged.
    reader_th.join(timeout=2.0)

    elapsed = time.time() - started
    # The daemon reader may still be writing if the pipe is wedged
    # (the killed child's parent process still holds a handle). Hold
    # the lock so we get a coherent snapshot rather than a torn one.
    with reader_lock:
        stdout = "".join(stdout_chunks)

    if log_fh:
        log_fh.write("# " + "─" * 70 + "\n")
        log_fh.write(f"# exit: {proc.returncode}, elapsed: {elapsed:.1f}s\n")
        if timed_out:
            log_fh.write(f"# TIMED OUT after {timeout_sec}s\n")
        if cancelled:
            log_fh.write("# CANCELLED by caller (cancel_flag set)\n")
        log_fh.close()

    return ProcResult(
        # A cancelled run is NOT "ok" — the caller asked us to stop
        # mid-flight and the output is half-baked. Surfacing as
        # ok=False keeps the surrounding stage handler from claiming
        # success.
        ok=(proc.returncode == 0 and not timed_out and not cancelled),
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout, stderr="",
        log_path=log_path or "",
        elapsed_sec=elapsed,
        timed_out=timed_out,
        cmd_repr=cmd_repr,
        cancelled=cancelled,
    )


def spawn_background(cmd: list[str], *,
                     cwd: Optional[str] = None,
                     log_path: str,
                     env: Optional[dict] = None) -> tuple[Optional[int], str]:
    """Launch ``cmd`` in the background with stdout/stderr redirected
    to ``log_path``. Returns ``(pid, error_or_empty)``.

    Use case: Stage 3 (Wlrun.exe) which can take hours. The handler
    spawns and returns immediately; the UI then polls
    ``GET /lrr/execute_status`` to find out whether the pid is still
    alive and what the latest log lines say.

    We open the log file fresh (truncating any previous run) and
    write a header with the command + cwd + timestamp so a perf
    engineer reading the file later knows exactly what produced it."""
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    cmd_repr = _format_cmd(cmd)
    try:
        # Header first, then hand the file off to the child as both
        # stdout and stderr. Closing here is fine — Popen dups the FD
        # for the child to keep writing to.
        with open(log_path, "w", encoding="utf-8", errors="replace") as hdr:
            hdr.write(f"# LR Runner: {cmd_repr}\n")
            hdr.write(f"# cwd: {cwd or os.getcwd()}\n")
            hdr.write(f"# started: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")
            hdr.write(f"# pid: <pending>\n")
            hdr.write("# " + "─" * 70 + "\n")
        # ``a`` so we don't blow away the header we just wrote.
        log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"Could not open log file {log_path!r}: {exc}"

    try:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=log_fh, stderr=subprocess.STDOUT,
            creationflags=_WIN_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
        )
    except FileNotFoundError as exc:
        log_fh.write(f"# FAILED TO LAUNCH: {exc}\n")
        log_fh.close()
        return None, f"Could not launch {cmd[0]!r}: {exc}"
    finally:
        # Even on success we close *our* handle — the child has its own
        # dup'd copy, so writes still get through.
        try:
            log_fh.close()
        except Exception:
            pass

    # Backfill the pid placeholder we left in the header. Best-effort:
    # if this fails, the rest of the launch still works.
    try:
        with open(log_path, "r+", encoding="utf-8", errors="replace") as f:
            text = f.read()
            text = text.replace("# pid: <pending>", f"# pid: {proc.pid}", 1)
            f.seek(0); f.write(text); f.truncate()
    except Exception:
        pass

    return proc.pid, ""


def poll_pid(pid: Optional[int]) -> dict:
    """Return ``{alive, exit_code}`` for a previously-spawned pid.

    On Windows we use ``OpenProcess`` + ``GetExitCodeProcess`` via
    ctypes — the stdlib ``os.kill(pid, 0)`` trick is unreliable on
    Windows. On POSIX we send signal 0 and read /proc.

    ``alive`` is True only if the process still exists AND hasn't
    exited. A returned ``exit_code`` of None means we couldn't read
    it (process may have been reaped by something else)."""
    if not pid:
        return {"alive": False, "exit_code": None}
    if sys.platform == "win32":
        return _poll_pid_windows(pid)
    return _poll_pid_posix(pid)


def kill_pid(pid: Optional[int]) -> dict:
    """Best-effort terminate. Returns ``{ok, message}``.

    On Windows we try ``CTRL_BREAK_EVENT`` first (graceful — Wlrun
    catches it and shuts down vusers cleanly), then escalate to
    ``TerminateProcess`` if the process is still around 5 s later."""
    if not pid:
        return {"ok": False, "message": "No pid to kill."}
    if not poll_pid(pid)["alive"]:
        return {"ok": True, "message": "Already exited."}
    if sys.platform == "win32":
        return _kill_pid_windows(pid)
    return _kill_pid_posix(pid)


# ── Internal helpers ───────────────────────────────────────────────────────

def _kill_process_tree(pid: int) -> None:
    """Used by ``run_blocking`` on timeout. Best-effort, swallow all
    exceptions because the caller is already in an error path."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=10)
        else:
            os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


def _poll_pid_windows(pid: int) -> dict:
    """Windows pid poll via ctypes ``OpenProcess`` + ``GetExitCodeProcess``."""
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    OpenProcess  = kernel32.OpenProcess
    OpenProcess.restype  = wintypes.HANDLE
    OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    GetExitCode  = kernel32.GetExitCodeProcess
    GetExitCode.restype  = wintypes.BOOL
    GetExitCode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    CloseHandle  = kernel32.CloseHandle

    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        # Either the pid never existed or it was reaped already.
        return {"alive": False, "exit_code": None}
    code = wintypes.DWORD()
    if not GetExitCode(h, ctypes.byref(code)):
        CloseHandle(h)
        return {"alive": False, "exit_code": None}
    CloseHandle(h)
    if code.value == STILL_ACTIVE:
        return {"alive": True, "exit_code": None}
    return {"alive": False, "exit_code": int(code.value)}


def _poll_pid_posix(pid: int) -> dict:
    """POSIX pid poll via signal-0 probe."""
    try:
        os.kill(pid, 0)
        return {"alive": True, "exit_code": None}
    except ProcessLookupError:
        return {"alive": False, "exit_code": None}
    except PermissionError:
        # Process exists but we don't own it — count as alive.
        return {"alive": True, "exit_code": None}


def _kill_pid_windows(pid: int) -> dict:
    """Graceful Ctrl-Break then escalate to ``taskkill /F /T``."""
    import ctypes
    CTRL_BREAK_EVENT = 1
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    # GenerateConsoleCtrlEvent only works for processes that share our
    # console group, which Popen with CREATE_NEW_PROCESS_GROUP does NOT
    # — so we skip straight to taskkill, the only reliable cross-LR-
    # version option. ``/T`` kills the whole tree (vusers + helpers).
    r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                       capture_output=True, text=True, timeout=15)
    if r.returncode == 0:
        return {"ok": True, "message": f"Killed pid {pid} (taskkill /F /T)."}
    return {"ok": False, "message": f"taskkill failed (code {r.returncode}): {r.stderr.strip()}"}


def _kill_pid_posix(pid: int) -> dict:
    """SIGTERM, wait 5 s, then SIGKILL if still alive."""
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            time.sleep(0.1)
            if not _poll_pid_posix(pid)["alive"]:
                return {"ok": True, "message": f"Killed pid {pid} (SIGTERM)."}
        os.kill(pid, signal.SIGKILL)
        return {"ok": True, "message": f"Killed pid {pid} (SIGKILL after SIGTERM)."}
    except ProcessLookupError:
        return {"ok": True, "message": "Already exited."}
    except Exception as exc:
        return {"ok": False, "message": f"kill failed: {exc}"}


# Image names we sweep with `taskkill /IM ...` for the panic-button
# "Force kill all" endpoint. Anything LR spawns and that we'd otherwise
# orphan if a user hits Cancel + reset in quick succession ends up
# here. Order is irrelevant; ``taskkill`` happily takes /IM that
# doesn't match any running process and exits non-zero — we treat
# that as success (nothing to kill = nothing to do).
_LR_IMAGE_NAMES = (
    "mdrv.exe",            # headless vuser drivers
    "Wlrun.exe",           # opt-in Controller GUI
    "magentproc.exe",      # LR load generator agent (rarely orphaned)
    "analysisui.exe",      # LR Analysis UI (only spawned by stage4 Wlrun mode)
)


def list_lr_processes(
    images: tuple[str, ...] = _LR_IMAGE_NAMES,
    *,
    tracked_pids: set[int] | None = None,
) -> dict:
    """Snapshot every LoadRunner-related process currently running.

    Used by the GUI's "Running LR processes" panel so a perf engineer
    can see at a glance whether ``mdrv.exe`` / ``Wlrun.exe`` etc. are
    still alive after a cancelled run, and decide whether they need
    a manual kill before re-running.

    Returns::

        {
            "ok":         True,
            "host":       "win32" | "linux" | ...,
            "supported":  True | False,
            "polled_at":  "<iso-utc>",
            "images":     ["mdrv.exe", "Wlrun.exe", ...],
            "processes":  [
                {
                    "image":        "mdrv.exe",
                    "pid":          1234,
                    "session_name": "Console",
                    "session_id":   1,
                    "mem_kb":       53248,
                    "tracked":      True,    # we spawned this one
                },
                ...
            ],
            "summary":    "2 mdrv.exe, 1 Wlrun.exe",
        }

    ``tracked_pids`` lets the caller mark which pids the current
    state file claims to own — so the UI can show "this is from your
    run" vs "this is an orphan you should kill". Pass ``None`` (the
    default) and every row will report ``tracked=False`` neutrally.

    On non-Windows hosts we can't usefully snapshot LR processes (LR
    only runs on Windows), so we return ``supported=False`` with an
    empty list — the UI shows a banner instead of a table."""
    polled_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out: dict = {
        "ok":         True,
        "host":       sys.platform,
        "supported":  sys.platform == "win32",
        "polled_at":  polled_at,
        "images":     list(images),
        "processes":  [],
        "summary":    "",
    }
    if not out["supported"]:
        out["summary"] = ("LR process snapshot is Windows-only "
                          "(host is non-Windows).")
        return out

    tracked = set(tracked_pids or ())
    counts: dict[str, int] = {}

    for img in images:
        # ``/FO CSV /NH`` is the simplest stable shape across Windows
        # versions: one CSV row per matching process, no header. We
        # split with a tiny CSV parser instead of importing ``csv`` for
        # one call. Field order from tasklist is:
        #   "Image Name","PID","Session Name","Session#","Mem Usage"
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {img}",
                 "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=10)
        except Exception as exc:                  # noqa: BLE001
            # A failed tasklist for one image shouldn't kill the whole
            # snapshot — skip and keep going so the panel still shows
            # whatever else is alive.
            counts.setdefault(img, 0)
            continue

        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line or line.lower().startswith("info:"):
                continue
            parts = _parse_tasklist_csv_row(line)
            if len(parts) < 5:
                continue
            try:
                pid = int(parts[1])
            except (TypeError, ValueError):
                continue
            mem_kb = _parse_tasklist_mem_kb(parts[4])
            row = {
                "image":        parts[0],
                "pid":          pid,
                "session_name": parts[2],
                "session_id":   _safe_int(parts[3]),
                "mem_kb":       mem_kb,
                "tracked":      pid in tracked,
            }
            out["processes"].append(row)
            counts[img] = counts.get(img, 0) + 1

    # Sort: tracked-first, then by image, then by pid — keeps "this
    # is YOUR run" rows pinned to the top of the table.
    out["processes"].sort(
        key=lambda r: (not r["tracked"], r["image"].lower(), r["pid"]))

    if counts:
        out["summary"] = ", ".join(
            f"{n} {img}" for img, n in sorted(counts.items()) if n)
    else:
        out["summary"] = "No LR processes running."
    return out


def _parse_tasklist_csv_row(line: str) -> list[str]:
    """Tiny purpose-built CSV parser for ``tasklist /FO CSV`` output.

    Each field is double-quoted with embedded ``""`` for literal
    quotes (RFC 4180-ish). We don't pull in stdlib ``csv`` because
    that needs an iterable of lines and we want a per-line helper
    that's cheap to call inside the snapshot loop.

    Returns the list of unquoted fields. Malformed input → empty
    list (caller already guards against ``len(parts) < 5``)."""
    fields: list[str] = []
    cur: list[str] = []
    in_quote = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            if in_quote and i + 1 < len(line) and line[i + 1] == '"':
                cur.append('"'); i += 2; continue
            in_quote = not in_quote
            i += 1; continue
        if ch == "," and not in_quote:
            fields.append("".join(cur)); cur = []; i += 1; continue
        cur.append(ch); i += 1
    fields.append("".join(cur))
    return fields


def _parse_tasklist_mem_kb(text: str) -> int:
    """Convert tasklist's locale-formatted memory column (e.g.
    ``"53,248 K"``) into an integer kilobyte count. Falls back to 0
    on anything we don't recognise — memory display is a nice-to-have,
    not a correctness signal."""
    if not text:
        return 0
    digits = "".join(c for c in text if c.isdigit())
    try:
        return int(digits) if digits else 0
    except ValueError:
        return 0


def _safe_int(text: str) -> int:
    try:
        return int(text)
    except (TypeError, ValueError):
        return 0


def kill_all_by_image_name(images: tuple[str, ...] = _LR_IMAGE_NAMES) -> dict:
    """Sweep-kill every running process matching one of ``images``.

    Used by the agent's ``/agent/force_kill`` panic button to clean up
    orphaned mdrv / Wlrun processes that aren't tracked in any state
    file (e.g. left over from a previous server crash, or from a run
    whose state.json got wiped while children were alive).

    Returns ``{ok, summary, attempted, killed, unaffected}``::

        {
          "ok": True,
          "attempted": ["mdrv.exe", "Wlrun.exe", ...],
          "killed":     {"mdrv.exe": 5, "Wlrun.exe": 1},
          "unaffected": ["analysisui.exe", "magentproc.exe"],
          "summary":    "Killed 6 process(es) across 2 image(s)."
        }

    On non-Windows this is a no-op that returns
    ``{ok: True, summary: "Nothing to do (non-Windows host)."}`` —
    the panic button still resets in-memory state on Linux/macOS,
    just without the process sweep that's only meaningful for LR
    Windows binaries.
    """
    out: dict = {
        "ok": True,
        "attempted": list(images),
        "killed": {},
        "unaffected": [],
        "summary": "",
    }
    if sys.platform != "win32":
        out["summary"] = "Nothing to do (non-Windows host)."
        out["unaffected"] = list(images)
        return out

    total_killed = 0
    images_with_kills = 0
    for img in images:
        # ``tasklist /FI "IMAGENAME eq foo.exe" /FO CSV /NH`` lists each
        # matching process on its own CSV line; we count them so the
        # summary can say "killed 5 mdrv.exe" instead of just "ran
        # taskkill". Empty stdout (no matches) means nothing to do.
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {img}",
                 "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=10)
        except Exception as exc:                  # noqa: BLE001
            out["unaffected"].append(f"{img} (tasklist failed: {exc})")
            continue

        # tasklist prints "INFO: No tasks are running..." on stderr
        # /stdout when no match. The CSV body is empty in that case.
        running_count = 0
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if line.lower().startswith("info:"):
                continue
            running_count += 1

        if running_count == 0:
            out["unaffected"].append(img)
            continue

        # /F = force, /T = also kill child processes (mdrv parent + any
        # vuser helpers). /IM matches by image name across all PIDs.
        try:
            kr = subprocess.run(
                ["taskkill", "/F", "/T", "/IM", img],
                capture_output=True, text=True, timeout=20)
            if kr.returncode == 0:
                out["killed"][img] = running_count
                total_killed += running_count
                images_with_kills += 1
            else:
                out["unaffected"].append(
                    f"{img} (taskkill rc={kr.returncode}: "
                    f"{(kr.stderr or kr.stdout or '').strip()[:120]})")
        except Exception as exc:                  # noqa: BLE001
            out["unaffected"].append(f"{img} (taskkill raised: {exc})")

    out["summary"] = (f"Killed {total_killed} process(es) across "
                      f"{images_with_kills} image(s).")
    return out
