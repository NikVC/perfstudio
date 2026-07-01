"""Shared smoke-output helper — reconfigure stdout/stderr to UTF-8 so
smokes that print Unicode (arrows, check marks, warning symbols) don't
blow up on Windows PowerShell's default cp1252 codepage.

Background
----------
On Windows, Python's default stdout encoding follows the active console
codepage, which is typically cp1252 (Western Latin-1) for PowerShell.
Many smoke tests pretty-print test labels with Unicode glyphs:

    print("[ok  ] stage1 -> stage2 transition")
    print("\u2192 derived var: token")

When the codepage can't encode the character, Python raises
``UnicodeEncodeError`` mid-print, which surfaces as a TEST FAILURE
even though the assertion underneath actually passed. This has been
a long-running source of spurious red builds on Windows CI.

Two approaches that DON'T work well
-----------------------------------
1. ``set PYTHONIOENCODING=utf-8`` — works but requires every smoke
   invocation to remember the env var. Easy to forget.
2. ``chcp 65001`` before running — fragile, affects the entire
   shell session, and PowerShell ignores it for child Python
   processes in some configurations.

The approach used here
----------------------
Import this module at the top of each smoke. The import side-effect
reconfigures stdout/stderr to UTF-8 with ``errors='replace'`` so:
  * arrows / check marks / warning glyphs render correctly when the
    console can handle them;
  * if the console truly can't render UTF-8 (very old terminal), we
    fall back to ``?`` substitution rather than raising — the smoke
    still completes, with slightly garbled labels.

The reconfiguration is a no-op on POSIX (stdout already UTF-8) and
on Python builds where ``sys.stdout.reconfigure`` doesn't exist
(Python < 3.7, or non-TextIOWrapper streams when running under pytest
capture). In all those cases we silently skip — the smoke runs
unchanged.

Usage
-----
At the top of any smoke that prints Unicode:

    import _smoke_io_utf8  # noqa: F401 — side-effect import

That's it. No further plumbing needed.
"""

from __future__ import annotations

import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except (AttributeError, OSError):
    pass
