"""
step6_launch_locust.py
Kill any running Locust instance, then launch fresh with the current script.
This is required because Locust does not hot-reload changed scripts.

We redirect Locust's stdout/stderr to files in the outputs/ directory so the
operator can inspect logs even when Locust is started from a parent process
that doesn't share a console (web UI / IDE child process). The generated
script also writes a detailed failure audit to outputs/locust_failures.log.
"""
import os
import signal
import subprocess
import sys
import time

from ..shared import (
    FINAL_LOCUST_FILE,
    LOCUST_PID_FILE as PID_FILE,
    LOCUST_STDERR_LOG as STDERR_LOG,
    LOCUST_STDOUT_LOG as STDOUT_LOG,
    OUTPUTS_DIR,
    WORKSPACE_DIR,
)

LOCUST_PORT     = 8089
LOCUST_WEB_HOST = "localhost"


def _terminate_pid(pid):
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F", "/T"],
            capture_output=True,
            text=True,
            check=False,
        )
        return
    os.kill(pid, signal.SIGTERM)


def _pids_on_locust_port():
    pids = set()
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                check=False,
            )
            needle = f":{LOCUST_PORT}"
            for line in result.stdout.splitlines():
                if needle not in line or "LISTENING" not in line.upper():
                    continue
                parts = line.split()
                if parts:
                    try:
                        pids.add(int(parts[-1]))
                    except ValueError:
                        pass
        except Exception:
            pass
        return pids
    try:
        result = subprocess.run(
            ["lsof", "-ti", f"tcp:{LOCUST_PORT}"],
            capture_output=True,
            text=True,
            check=False,
        )
        for pid_str in result.stdout.strip().splitlines():
            try:
                pids.add(int(pid_str.strip()))
            except ValueError:
                pass
    except FileNotFoundError:
        pass
    return pids


def _kill_existing():
    """Kill any Locust process we previously launched (tracked via PID file)."""
    killed = []

    # 1. Kill by saved PID file
    if os.path.exists(PID_FILE):
        try:
            pid = int(open(PID_FILE).read().strip())
            _terminate_pid(pid)
            killed.append(f"pid={pid}")
        except (ProcessLookupError, ValueError, OSError):
            pass
        finally:
            try:
                os.remove(PID_FILE)
            except OSError:
                pass

    # 2. Kill any process listening on the Locust web port (belt + braces)
    for pid in _pids_on_locust_port():
        try:
            _terminate_pid(pid)
            killed.append(f"port-pid={pid}")
        except (ProcessLookupError, OSError):
            pass

    if killed:
        time.sleep(1)  # give the process a moment to die

    return killed


def run():
    if not os.path.exists(FINAL_LOCUST_FILE):
        return {
            "ok":    False,
            "error": "final_locust.py not found — run Steps 4 and 5 first.",
        }

    killed = _kill_existing()

    cmd = [
        sys.executable, "-m", "locust",
        "-f",           FINAL_LOCUST_FILE,
        "--host",       "http://localhost",
        "--web-host",   LOCUST_WEB_HOST,
        "--web-port",   str(LOCUST_PORT),
        "--loglevel",   "INFO",
    ]
    try:
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        # Open in append mode so historical runs are preserved; rotate manually if needed.
        stdout_fp = open(STDOUT_LOG, "a", buffering=1, encoding="utf-8")
        stderr_fp = open(STDERR_LOG, "a", buffering=1, encoding="utf-8")
        stdout_fp.write(f"\n===== {time.strftime('%Y-%m-%dT%H:%M:%S')} launching {cmd} =====\n")
        stderr_fp.write(f"\n===== {time.strftime('%Y-%m-%dT%H:%M:%S')} launching {cmd} =====\n")
        stdout_fp.flush(); stderr_fp.flush()

        # PYTHONUNBUFFERED ensures Locust's own logging.StreamHandler flushes promptly
        # to the redirected file instead of buffering in the child process.
        env = os.environ.copy()
        env.setdefault("PYTHONUNBUFFERED", "1")

        proc = subprocess.Popen(
            cmd,
            stdout=stdout_fp,
            stderr=stderr_fp,
            env=env,
            # On Windows, detach from parent console so killing the parent doesn't
            # nuke Locust; the PID-file lookup in _kill_existing handles cleanup.
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0,
        )

        # Save PID for next kill — WORKSPACE_DIR is created lazily on every
        # call so manual deletions between runs don't leave us writing into
        # a non-existent directory.
        os.makedirs(WORKSPACE_DIR, exist_ok=True)
        open(PID_FILE, "w").write(str(proc.pid))

        msg_parts = [f"Locust launched (pid={proc.pid})."]
        if killed:
            msg_parts.insert(0, f"Stopped previous instance ({', '.join(killed)}).")
        msg_parts.append(f"Open http://{LOCUST_WEB_HOST}:{LOCUST_PORT} in your browser.")
        msg_parts.append(f"Logs: {STDOUT_LOG} and {STDERR_LOG}.")

        return {
            "ok":     True,
            "message": " ".join(msg_parts),
            "details": {
                "pid":          proc.pid,
                "killed":       killed,
                "command":      " ".join(cmd),
                "locust_url":   f"http://{LOCUST_WEB_HOST}:{LOCUST_PORT}",
                "stdout_log":   STDOUT_LOG,
                "stderr_log":   STDERR_LOG,
                "failure_log":  os.path.join(OUTPUTS_DIR, "locust_failures.log"),
            },
        }
    except FileNotFoundError:
        return {"ok": False, "error": "Locust is not installed. Run: pip install locust"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to launch Locust: {exc}"}
