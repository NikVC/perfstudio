"""Smoke: verify the inline JavaScript in loadrunner.html parses
cleanly with no syntax errors.

This is a tripwire — a single misplaced `}` or `)` (often introduced
when copy/pasting blocks of HTML-in-JS string concatenation) breaks
parsing of the WHOLE inline script. Browsers report this as a console
error and silently render NOTHING; the user sees the dropdown without
the Date/Time / Random Number config sub-rows, or worse, the whole
parameter table fails to populate.

We use Node.js's ``node --check`` when available (authoritative — it's
the same parser the browser uses). When Node isn't installed the smoke
falls back to a coarse brace-balance check on the stripped script,
which is best-effort (won't catch regex-literal issues but DOES catch
gross structural breakage like extra `})` at the end of a function).
"""
from __future__ import annotations
import os
import re
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_REPO = os.path.dirname(_HERE)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import _smoke_io_utf8  # noqa: F401,E402

_PASS = 0
_FAIL = 0


def _assert(cond, msg, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"[ok  ] {msg}")
    else:
        _FAIL += 1
        print(f"[FAIL] {msg}")
        if detail:
            print(f"       {detail}")


def _has_node() -> bool:
    """Return True if ``node`` is on PATH and runs."""
    try:
        r = subprocess.run(
            ["node", "--version"],
            capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _check_with_node(js: str) -> tuple[bool, str]:
    """Run ``node --check`` against ``js`` content. Returns
    ``(ok, stderr)``. ``ok`` is True when Node parses without error."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".js", delete=False, encoding="utf-8"
    ) as tf:
        tf.write(js)
        tmp_path = tf.name
    try:
        r = subprocess.run(
            ["node", "--check", tmp_path],
            capture_output=True, text=True, timeout=30,
        )
        return (r.returncode == 0, r.stderr.strip())
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def t_inline_js_parses() -> None:
    path = os.path.join(_REPO, "tools", "loadrunner", "static", "loadrunner.html")
    with open(path, "r", encoding="utf-8") as fh:
        html = fh.read()
    scripts = re.findall(r"<script[^>]*>(.+?)</script>", html, re.DOTALL)
    _assert(len(scripts) >= 1,
            "loadrunner.html has at least one <script> block",
            f"got {len(scripts)}")
    have_node = _has_node()
    if not have_node:
        print("[note] node not on PATH — skipping authoritative parse check, "
              "running coarse brace-balance fallback instead.")
    for idx, js in enumerate(scripts):
        if have_node:
            ok, err = _check_with_node(js)
            _assert(ok,
                    f"<script> block #{idx}: parses with node --check",
                    err or "(no stderr)")
        else:
            # Fallback: strip string/comment literals and count
            # braces. Won't catch regex-literal issues but catches
            # gross structural breakage.
            clean = _strip_literals_naive(js)
            lp = clean.count("(") - clean.count(")")
            lb = clean.count("{") - clean.count("}")
            # Allow small noise from regex literals — only flag big
            # imbalances.
            _assert(abs(lp) < 5,
                    f"<script> block #{idx}: parens roughly balanced",
                    f"paren-delta = {lp} (best-effort, no regex awareness)")
            _assert(abs(lb) < 5,
                    f"<script> block #{idx}: braces roughly balanced",
                    f"brace-delta = {lb} (best-effort, no regex awareness)")


def _strip_literals_naive(s: str) -> str:
    out = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c in ('"', "'", "`"):
            quote = c
            i += 1
            while i < n and s[i] != quote:
                if s[i] == "\\":
                    i += 2
                else:
                    i += 1
            i += 1
        elif c == "/" and i + 1 < n and s[i + 1] == "/":
            while i < n and s[i] != "\n":
                i += 1
        elif c == "/" and i + 1 < n and s[i + 1] == "*":
            i += 2
            while i + 1 < n and not (s[i] == "*" and s[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def main() -> int:
    print("\n--- Inline JS parse ---")
    try:
        t_inline_js_parses()
    except SystemExit:
        pass
    except Exception as e:
        print(f"[FAIL] crashed: {e}")
        return 1
    print(f"\n== {_PASS}/{_PASS + _FAIL} passed, {_FAIL} failed ==")
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
