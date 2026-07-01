"""Run every smoke script in this folder and print a one-line pass /
fail summary per file.

Usage
-----
    python smoke_tests/run_all.py             # run all smokes sequentially
    python smoke_tests/run_all.py --filter ui # only run smokes whose name contains 'ui'
    python smoke_tests/run_all.py -k pilot    # short alias for --filter
    python smoke_tests/run_all.py --fast      # stop after the FIRST failure
    python smoke_tests/run_all.py --quiet     # only print the per-file summary (no per-test output)
    python smoke_tests/run_all.py --list      # just print the smoke files; don't execute

Exit code
---------
0 if every smoke exited 0; 1 if any smoke failed. CI scripts can wire
this in directly without parsing stdout.

Why this lives next to the smokes (not at the project root)
-----------------------------------------------------------
The smokes were moved out of the project root in late June 2026
because 60+ ``_smoke_*.py`` files at the top level made the repo's
listing unwieldy. Keeping the runner alongside them means every
"how do I run all the smokes?" lookup leads directly to this folder
— no chasing scripts elsewhere in the tree.

Each smoke is invoked as a separate Python subprocess (not imported)
so a crash in one smoke can't poison module-level state for another
— some smokes monkey-patch internal modules, and importing two
back-to-back would risk one's patch leaking into the next.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent

# Smokes we deliberately skip in --all runs because they require LIVE
# external state (an Ollama model loaded, a real LR install, etc.) and
# would either hang or false-fail in CI. Operators who want to run
# them explicitly can still ``python smoke_tests/<name>.py`` directly.
#
# Empty list right now — every existing smoke is self-contained or
# has its own internal "skip if backend missing" guard. Add file
# names here if a future smoke turns out to need real-world state.
_LIVE_ONLY: set[str] = set()


def _say(msg: str) -> None:
    print(msg, flush=True)


def _discover_smokes(*, filter_substr: str | None = None) -> list[Path]:
    """List every ``_smoke_*.py`` next to this runner. Sorted by name
    so reruns produce a stable diff-able log.

    A non-empty ``filter_substr`` narrows the list to smokes whose
    filename contains the substring (case-insensitive). This is the
    only "select a subset" mechanism — there's intentionally no glob
    or regex, because perf-engineers tend to pick filters by typing a
    token like ``pilot`` or ``runner`` and we want that to Just Work
    without quoting wildcard characters in PowerShell.
    """
    files = sorted(p for p in HERE.glob("_smoke_*.py")
                   if p.is_file() and p.name not in _LIVE_ONLY)
    if filter_substr:
        needle = filter_substr.lower()
        files = [p for p in files if needle in p.name.lower()]
    return files


def _run_one(path: Path, *, quiet: bool) -> tuple[bool, float, str]:
    """Invoke one smoke as a fresh Python subprocess.

    Returns ``(passed, elapsed_sec, last_summary_line)``. The "last
    summary line" is a best-effort attempt to extract a one-liner
    like ``== 176/176 passed, 0 failed ==`` so the dashboard at the
    end shows numbers rather than just "ok"/"fail".
    """
    cmd = [sys.executable, str(path)]
    t0 = time.time()
    try:
        result = subprocess.run(cmd,
                                cwd=str(PROJECT_ROOT),
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                                timeout=600)
    except subprocess.TimeoutExpired:
        return False, time.time() - t0, "timeout (>600s)"
    except Exception as exc:                       # noqa: BLE001
        return False, time.time() - t0, f"runner error: {exc!r}"

    elapsed = time.time() - t0
    passed = (result.returncode == 0)

    # Print full output unless we're in quiet mode.
    if not quiet:
        if result.stdout:
            sys.stdout.write(result.stdout)
        if result.stderr:
            sys.stderr.write(result.stderr)

    # Pull a short summary line from stdout. We look for the most
    # common terminators each smoke uses; if none match, fall back to
    # the last non-empty stdout line.
    summary = _extract_summary(result.stdout) or _extract_summary(result.stderr)
    if not summary:
        for line in reversed((result.stdout or "").splitlines()):
            if line.strip():
                summary = line.strip()[:200]
                break
    return passed, elapsed, summary or ("OK" if passed else "FAIL (no summary)")


_SUMMARY_PATTERNS = (
    # Multi-script + UI suites — "== 176/176 passed, 0 failed =="
    re.compile(r"^=+\s+(\d+/\d+\s+passed,\s+\d+\s+failed)\s+=+$",
               re.MULTILINE),
    # Pilot suites — "All N smoke tests PASSED."
    re.compile(r"^\s*(All \d+ smoke tests (?:PASSED|FAILED)\.?)\s*$",
               re.MULTILINE),
    # Tier-style suites — "[xxx-smoke] OK — all N test functions passed"
    re.compile(r"^\s*(\[[\w\-]+\]\s+(?:OK|FAIL).{0,160})$",
               re.MULTILINE),
    # Generic Ran/passed style — "Ran N assertions; 0 failed."
    re.compile(r"^\s*(Ran \d+ assertions?;\s+\d+ failed\.?)\s*$",
               re.MULTILINE),
    # Test-group style — "== 7/7 test groups passed =="
    re.compile(r"^\s*=+\s+(\d+/\d+\s+test groups passed)\s+=+$",
               re.MULTILINE),
)


def _extract_summary(text: str | None) -> str | None:
    """Walk known patterns in priority order; return the LAST match
    (the one closest to end-of-file is the actual summary, since some
    smokes print intermediate banners that match weaker patterns)."""
    if not text:
        return None
    best: str | None = None
    for pat in _SUMMARY_PATTERNS:
        for m in pat.finditer(text):
            best = m.group(1).strip()
    return best


def _format_table(rows: list[tuple[str, bool, float, str]]) -> str:
    """Pretty-print the per-file results. The columns are:

        STATUS  TIME   FILE                       SUMMARY

    We size the FILE column to the widest filename so summaries line
    up across rows even when smoke names range from 18 to 42 chars.
    """
    name_w = max((len(r[0]) for r in rows), default=20)
    out = []
    for name, passed, elapsed, summary in rows:
        status = "PASS" if passed else "FAIL"
        out.append(f"  {status}  {elapsed:6.1f}s  "
                   f"{name.ljust(name_w)}  {summary}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run every _smoke_*.py in this folder and print "
                    "a pass/fail dashboard.")
    parser.add_argument("--filter", "-k", default=None,
                        help="Only run smokes whose filename contains "
                             "this substring (case-insensitive).")
    parser.add_argument("--fast", action="store_true",
                        help="Stop after the first failing smoke.")
    parser.add_argument("--quiet", action="store_true",
                        help="Suppress per-smoke stdout; just print the "
                             "final dashboard.")
    parser.add_argument("--list", action="store_true",
                        help="List the smokes that would run, without "
                             "executing any of them.")
    args = parser.parse_args(argv)

    smokes = _discover_smokes(filter_substr=args.filter)
    if not smokes:
        _say("[run_all] no smokes matched.")
        return 0

    if args.list:
        for s in smokes:
            print(s.name, flush=True)
        return 0

    _say(f"[run_all] running {len(smokes)} smoke "
         f"file{'s' if len(smokes) != 1 else ''}…")
    if args.filter:
        _say(f"[run_all] filter: '{args.filter}'")
    _say("=" * 70)

    rows: list[tuple[str, bool, float, str]] = []
    failed_count = 0
    t_total = time.time()
    for s in smokes:
        if not args.quiet:
            _say(f"\n--- {s.name} " + "-" * (66 - len(s.name)))
        passed, elapsed, summary = _run_one(s, quiet=args.quiet)
        rows.append((s.name, passed, elapsed, summary))
        if not passed:
            failed_count += 1
            if args.fast:
                _say(f"[run_all] --fast: stopping after first failure "
                     f"({s.name}).")
                break

    elapsed_total = time.time() - t_total

    _say("\n" + "=" * 70)
    _say("RESULTS")
    _say("=" * 70)
    _say(_format_table(rows))
    _say("=" * 70)
    passed_count = sum(1 for _, p, _, _ in rows if p)
    _say(f"  total : {len(rows)}  pass : {passed_count}  "
         f"fail : {failed_count}  elapsed : {elapsed_total:.1f}s")
    _say("=" * 70)

    return 0 if failed_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
