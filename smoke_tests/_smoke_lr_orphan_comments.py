"""Smoke test for the orphan-comment co-drop fix in
``tools.loadrunner.steps.stage0_5_filter_hosts._expand_drop_span``.

Background
----------
The LR recorder writes a one-line "step name" block-comment above every
recorded request, e.g.

    /* -- click "Empty basket" -- */
    web_add_header("X-Whatever", "...");
    web_url("Empty basket", "URL=https://x.example.com/api/cart", ...);

When the host filter drops the ``web_url`` (third-party host, blocked
URL, etc.) the previous implementation only ate ``//`` line-comments
on the line above. The ``/*  ...  */`` block-comment was left dangling,
producing scripts like:

    /* -- click "Empty basket" -- */
    /* -- click "Continue to checkout" -- */
    web_url("Continue to checkout", "URL=https://kept.example.com/checkout", ...);

— two stale comments dangling above an unrelated kept call.

This file pins the new behaviour: the dropped request takes its
companion comment with it, regardless of whether the comment used
``//`` or single-line ``/* ... */`` form.
"""

from __future__ import annotations

import os
import sys
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.loadrunner.steps.stage0_5_filter_hosts import (  # noqa: E402
    _expand_drop_span,
    _rewrite_action_c,
)

_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"  [FAIL] {msg}")


def _slice(text: str, span: tuple[int, int]) -> str:
    return text[span[0]:span[1]]


# ── Unit tests for _expand_drop_span ───────────────────────────────────────

def test_block_comment_co_dropped() -> None:
    print("[block-comment co-drop]")
    text = (
        '    /* -- click "Empty basket" -- */\n'
        '    web_url("Empty basket",\n'
        '            "URL=https://x.example.com/empty",\n'
        '            LAST);\n'
    )
    # Locate the `web_url(` call open
    call_start = text.index("web_url(")
    call_end   = text.index(");") + 1  # include the ')'
    ext_start, ext_end_excl = _expand_drop_span(text, call_start, call_end)
    eaten = _slice(text, (ext_start, ext_end_excl))
    _assert("/* -- click" in eaten,
            "block-comment line is included in the dropped span")
    _assert(eaten.endswith(";\n"),
            "trailing semicolon + newline are included")
    # The remainder of the file must NOT contain the comment anymore.
    after = text[:ext_start] + text[ext_end_excl:]
    _assert("/* -- click" not in after,
            "block-comment is fully removed from the rewritten text")


def test_line_comment_still_co_dropped() -> None:
    print("[//-comment still co-drops (regression)]")
    text = (
        '    // Step 12 -- analytics beacon\n'
        '    web_url("Beacon",\n'
        '            "URL=https://tracker.example.com/x",\n'
        '            LAST);\n'
    )
    call_start = text.index("web_url(")
    call_end   = text.index(");") + 1
    ext_start, ext_end_excl = _expand_drop_span(text, call_start, call_end)
    eaten = _slice(text, (ext_start, ext_end_excl))
    _assert("// Step 12" in eaten,
            "line-comment is included in the dropped span")


def test_multiline_block_comment_not_eaten() -> None:
    print("[multi-line block-comment is preserved]")
    text = (
        '    /* This is a really long\n'
        '       multi-line comment that explains\n'
        '       something important. */\n'
        '    web_url("Beacon",\n'
        '            "URL=https://tracker.example.com/x",\n'
        '            LAST);\n'
    )
    call_start = text.index("web_url(")
    call_end   = text.index(");") + 1
    ext_start, ext_end_excl = _expand_drop_span(text, call_start, call_end)
    eaten = _slice(text, (ext_start, ext_end_excl))
    _assert("This is a really long" not in eaten,
            "multi-line comment is NOT swallowed (only single-line are)")


def test_blank_lines_between_comment_and_call_eaten() -> None:
    print("[blank line between comment and call is eaten]")
    text = (
        '    /* -- click "Empty basket" -- */\n'
        '\n'
        '    web_url("Empty basket",\n'
        '            "URL=https://x.example.com/empty",\n'
        '            LAST);\n'
    )
    call_start = text.index("web_url(")
    call_end   = text.index(");") + 1
    ext_start, ext_end_excl = _expand_drop_span(text, call_start, call_end)
    eaten = _slice(text, (ext_start, ext_end_excl))
    _assert("/* -- click" in eaten,
            "comment is still eaten when separated by a blank line")
    after = text[:ext_start] + text[ext_end_excl:]
    _assert("/* -- click" not in after,
            "no orphan comment remains in the rewritten text")


def test_call_not_at_column_zero_skips_comment_eating() -> None:
    print("[call sharing a line with other code keeps its left context]")
    # If the call is the SECOND statement on its line, we must NOT
    # touch the comment above — it belongs to the first statement.
    text = (
        '    /* totally unrelated comment */\n'
        '    foo(); web_url("Beacon",\n'
        '            "URL=https://x.example.com/y",\n'
        '            LAST);\n'
    )
    call_start = text.index("web_url(")
    call_end   = text.index(");") + 1
    ext_start, ext_end_excl = _expand_drop_span(text, call_start, call_end)
    # ``ext_start`` must NOT step over the comment when the call shares
    # a line with another statement.
    _assert(ext_start >= text.index("foo()"),
            "comment above is preserved when call isn't at column 0")


# ── Integration test ───────────────────────────────────────────────────────

def test_rewrite_drops_block_comments_for_third_party_calls() -> None:
    print("[end-to-end: third-party host drop eats its block comment]")
    text = (
        'Action()\n'
        '{\n'
        '    /* -- click "Buy now" -- */\n'
        '    web_url("Buy now",\n'
        '            "URL=https://kept.example.com/checkout",\n'
        '            LAST);\n'
        '\n'
        '    /* -- click "Track" -- */\n'
        '    web_url("Track",\n'
        '            "URL=https://tracker.example.com/beacon",\n'
        '            LAST);\n'
        '\n'
        '    return 0;\n'
        '}\n'
    )
    allow = {"kept.example.com"}
    new_text, summary = _rewrite_action_c(text, allow_hosts=allow)
    _assert(summary["calls_dropped"] == 1,
            "exactly 1 third-party call is dropped")
    _assert('/* -- click "Track" -- */' not in new_text,
            "block-comment for the dropped 'Track' call is gone")
    _assert('/* -- click "Buy now" -- */' in new_text,
            "block-comment for the kept 'Buy now' call is preserved")


def _main() -> int:
    test_block_comment_co_dropped()
    test_line_comment_still_co_dropped()
    test_multiline_block_comment_not_eaten()
    test_blank_lines_between_comment_and_call_eaten()
    test_call_not_at_column_zero_skips_comment_eating()
    test_rewrite_drops_block_comments_for_third_party_calls()

    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
