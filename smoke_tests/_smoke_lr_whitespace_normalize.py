"""Smoke tests for the Action.c whitespace normalization pass.

Background
----------
VuGen's recorder emits every attribute of ``web_url`` /
``web_custom_request`` on its own line with a decorative blank line
BETWEEN each attribute line AND a trailing space after each comma.
Legal C, but bloats files ~3× and clashes visually with the compact
form we use for our own inserts (correlation saves, status guards,
``web_add_header`` injects). User requested 2026-06-23 that the
exported form be compact.

The normalization runs as Pass 4 in ``stage5_apply.run()``, AFTER all
ops + helper appends complete — so no Stage 5 byte-offset math
depends on the trimmed form. This suite exercises the
``_normalize_web_call_whitespace`` helper directly to lock in the
contract:

  1. Decorative blank lines INSIDE recognised ``web_*`` calls collapse.
  2. Trailing spaces on attribute lines get trimmed.
  3. Indentation OF content lines is preserved (only whitespace
     BETWEEN content lines is touched).
  4. Calls outside the function-name allowlist (prose comments,
     ``lr_*`` calls, unknown ``web_*`` extensions) pass through
     untouched.
  5. Embedded ``)`` / ``);`` inside ``web_custom_request`` body
     strings doesn't terminate the match early — the regex anchors
     on ``LAST);``.
  6. Single-line ``web_concurrent_start(NULL);`` / ``web_concurrent_end``
     pass through unchanged (already compact, no need to touch).
  7. Our own compact insertions (already in target form) round-trip
     to themselves — idempotent.

Run::

    python smoke_tests/_smoke_lr_whitespace_normalize.py
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from tools.loadrunner.steps.stage5_apply import (  # noqa: E402
    _normalize_web_call_whitespace,
)

_RUN = 0
_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _RUN
    _RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _RUN, _FAIL
    _RUN += 1
    _FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert_eq(got: str, want: str, label: str) -> None:
    if got == want:
        _ok(label)
    else:
        _fail(label, f"expected:\n{want!r}\ngot:\n{got!r}")


# ---------------------------------------------------------------------------
# 1. Recorder-native format → compact form
# ---------------------------------------------------------------------------

def t_collapses_decorative_blanks_in_web_url() -> None:
    """The bread-and-butter case: a VuGen-recorded ``web_url`` with a
    blank line between every attribute and a trailing space after
    each comma. Compact output must keep one line per attribute, no
    blanks, no trailing spaces."""
    src = (
        '\tweb_url("phones", \n'
        '\n'
        '\t\t"URL=https://x/phones", \n'
        '\n'
        '\t\t"TargetFrame=", \n'
        '\n'
        '\t\t"Resource=0", \n'
        '\n'
        '\t\t"RecContentType=text/html", \n'
        '\n'
        '\t\t"Snapshot=t1.inf", \n'
        '\n'
        '\t\t"Mode=HTML", \n'
        '\n'
        '\t\tLAST);'
    )
    want = (
        '\tweb_url("phones",\n'
        '\t\t"URL=https://x/phones",\n'
        '\t\t"TargetFrame=",\n'
        '\t\t"Resource=0",\n'
        '\t\t"RecContentType=text/html",\n'
        '\t\t"Snapshot=t1.inf",\n'
        '\t\t"Mode=HTML",\n'
        '\t\tLAST);'
    )
    got = _normalize_web_call_whitespace(src)
    _assert_eq(got, want,
               "web_url: decorative blanks dropped, trailing spaces "
               "trimmed, indent preserved")


def t_collapses_web_custom_request_with_body() -> None:
    """``web_custom_request`` body strings can contain ``)`` bytes
    inside JSON literals. The regex MUST anchor on ``LAST);`` so a
    naked ``);`` in the body doesn't terminate the match early."""
    src = (
        '\tweb_custom_request("update", \n'
        '\n'
        '\t\t"URL=https://x/api", \n'
        '\n'
        '\t\t"Method=POST", \n'
        '\n'
        '\t\t"Body={\\"q\\":\\"select count(*) from t)\\"}", \n'
        '\n'
        '\t\tLAST);'
    )
    got = _normalize_web_call_whitespace(src)
    # Critical: the ``)`` inside the JSON body must still be present
    # in the output, AND the trailing ``LAST);`` must still close
    # the call. If the regex terminated on the inner ``)`` the
    # ``LAST);`` line would survive as orphan text.
    _ok_body_preserved = 'select count(*) from t)' in got
    _ok_last_present = 'LAST);' in got
    _ok_blanks_gone  = '\n\n' not in got
    _assert_eq(
        f"body={_ok_body_preserved} last={_ok_last_present} "
        f"blanks_gone={_ok_blanks_gone}",
        "body=True last=True blanks_gone=True",
        "web_custom_request: embedded ')' in body doesn't break match anchor",
    )


def t_collapses_web_reg_save_param() -> None:
    """Our own ``web_reg_save_param`` insertions arrive compact, but
    a user-edited Action.c could have re-introduced VuGen-style
    blanks. Normalizer must handle both shapes."""
    src = (
        'web_reg_save_param("p_id",\n'
        '\n'
        '    "LB=id=",\n'
        '\n'
        '    "RB=&",\n'
        '\n'
        '    "Ord=1",\n'
        '\n'
        '    LAST);'
    )
    want = (
        'web_reg_save_param("p_id",\n'
        '    "LB=id=",\n'
        '    "RB=&",\n'
        '    "Ord=1",\n'
        '    LAST);'
    )
    _assert_eq(_normalize_web_call_whitespace(src), want,
               "web_reg_save_param: same compaction applies")


# ---------------------------------------------------------------------------
# 2. Idempotence + pass-through
# ---------------------------------------------------------------------------

def t_compact_input_is_no_op() -> None:
    """Already-compact code must round-trip to itself. Catches a class
    of bugs where the normalizer accidentally swallows a single
    newline or shifts indentation."""
    src = (
        '\tweb_url("phones",\n'
        '\t\t"URL=https://x/phones",\n'
        '\t\t"TargetFrame=",\n'
        '\t\tLAST);'
    )
    _assert_eq(_normalize_web_call_whitespace(src), src,
               "compact input passes through unchanged")


def t_double_normalize_is_stable() -> None:
    """f(f(x)) == f(x) — running the normalizer twice must produce
    the same output as running it once. This is the contract a
    safety net like 'normalize on save' depends on."""
    src = (
        '\tweb_url("phones", \n'
        '\n'
        '\t\t"URL=https://x/phones", \n'
        '\n'
        '\t\tLAST);'
    )
    once  = _normalize_web_call_whitespace(src)
    twice = _normalize_web_call_whitespace(once)
    _assert_eq(twice, once, "normalize is idempotent (double-apply == single)")


def t_unrelated_text_passes_through() -> None:
    """Prose comments, ``lr_*`` calls, the file header — anything
    outside the function-name allowlist must NOT be touched, even
    if it contains blank lines (which it legitimately does, e.g.
    a multi-paragraph file header)."""
    src = (
        '/*\n'
        ' * Action.c — generated by PerfStudio.\n'
        ' *\n'
        ' * This is a multi-paragraph comment.\n'
        ' */\n'
        '\n'
        'Action()\n'
        '{\n'
        '\tlr_think_time(20);\n'
        '\n'
        '\tlr_start_transaction("step_1");\n'
        '\n'
        '\treturn 0;\n'
        '}\n'
    )
    _assert_eq(_normalize_web_call_whitespace(src), src,
               "non-web_* text passes through verbatim, including "
               "header blank lines and inter-statement blanks")


def t_blank_lines_between_calls_preserved() -> None:
    """Blank lines BETWEEN calls are good visual spacing — only blanks
    INSIDE a web_* call body get collapsed. This tests that the
    regex doesn't reach across call boundaries."""
    src = (
        '\tweb_url("a", \n'
        '\n'
        '\t\t"URL=https://x/a", \n'
        '\n'
        '\t\tLAST);\n'
        '\n'
        '\tlr_think_time(2);\n'
        '\n'
        '\tweb_url("b", \n'
        '\n'
        '\t\t"URL=https://x/b", \n'
        '\n'
        '\t\tLAST);'
    )
    got = _normalize_web_call_whitespace(src)
    # The inter-call ``\n\n`` (around lr_think_time) must SURVIVE.
    _assert_eq(
        got,
        '\tweb_url("a",\n'
        '\t\t"URL=https://x/a",\n'
        '\t\tLAST);\n'
        '\n'
        '\tlr_think_time(2);\n'
        '\n'
        '\tweb_url("b",\n'
        '\t\t"URL=https://x/b",\n'
        '\t\tLAST);',
        "inter-call blank lines preserved; only intra-call blanks collapsed",
    )


def t_single_line_concurrent_calls_unchanged() -> None:
    """``web_concurrent_start(NULL);`` / ``web_concurrent_end(NULL);``
    don't carry ``LAST`` and are already single-line — they must
    pass through verbatim."""
    src = (
        '\tweb_concurrent_start(NULL);\n'
        '\tweb_url("a",\n'
        '\t\t"URL=https://x/a",\n'
        '\t\tLAST);\n'
        '\tweb_concurrent_end(NULL);'
    )
    _assert_eq(_normalize_web_call_whitespace(src), src,
               "web_concurrent_start/end pass through (no LAST anchor needed)")


def t_empty_or_no_web_calls() -> None:
    """Defensive: empty string and 'no web_ at all' both return the
    input unchanged. The fast-path ``"web_" not in text`` early-exit
    is the line of defense here."""
    _assert_eq(_normalize_web_call_whitespace(""), "",
               "empty string passes through")
    _assert_eq(_normalize_web_call_whitespace("lr_think_time(1);"),
               "lr_think_time(1);",
               "lr-only script (no web_ calls) passes through")


# ---------------------------------------------------------------------------
# 3. End-to-end against the user's recorded snippet
# ---------------------------------------------------------------------------

def t_real_world_recorded_snippet() -> None:
    """The exact format from the user's screenshot (line 22-38 of
    workspace/outputs/Action.c). Lock in the user-visible
    transformation."""
    src = (
        '\tweb_url("phones", \n'
        '\n'
        '\t\t"URL=https://ptdexrla02:42102/shop/phones", \n'
        '\n'
        '\t\t"TargetFrame=", \n'
        '\n'
        '\t\t"Resource=0", \n'
        '\n'
        '\t\t"RecContentType=text/html", \n'
        '\n'
        '\t\t"Referer=", \n'
        '\n'
        '\t\t"Snapshot=t1.inf", \n'
        '\n'
        '\t\t"Mode=HTML", \n'
        '\n'
        '\t\tLAST);'
    )
    expected = (
        '\tweb_url("phones",\n'
        '\t\t"URL=https://ptdexrla02:42102/shop/phones",\n'
        '\t\t"TargetFrame=",\n'
        '\t\t"Resource=0",\n'
        '\t\t"RecContentType=text/html",\n'
        '\t\t"Referer=",\n'
        '\t\t"Snapshot=t1.inf",\n'
        '\t\t"Mode=HTML",\n'
        '\t\tLAST);'
    )
    _assert_eq(_normalize_web_call_whitespace(src), expected,
               "real-world recorded snippet (user's screenshot) "
               "produces the compact form the user asked for")


TESTS = [
    ("decorative blanks collapse in web_url",
     t_collapses_decorative_blanks_in_web_url),
    ("web_custom_request body with embedded ')' anchor-safe",
     t_collapses_web_custom_request_with_body),
    ("web_reg_save_param compaction",
     t_collapses_web_reg_save_param),
    ("compact input is no-op",
     t_compact_input_is_no_op),
    ("double normalize is stable (idempotent)",
     t_double_normalize_is_stable),
    ("unrelated text (header, lr_* calls) passes through",
     t_unrelated_text_passes_through),
    ("blank lines BETWEEN calls preserved",
     t_blank_lines_between_calls_preserved),
    ("single-line web_concurrent_start/end unchanged",
     t_single_line_concurrent_calls_unchanged),
    ("empty / no-web_ inputs pass through",
     t_empty_or_no_web_calls),
    ("real-world recorded snippet (user screenshot)",
     t_real_world_recorded_snippet),
]


def main() -> int:
    print(f"== LR whitespace normalize smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_RUN - _FAIL}/{_RUN} passed, {_FAIL} failed ==")
    for label, why in _FAILURES:
        print(f"   FAIL: {label}\n         {why}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
