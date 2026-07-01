"""Smoke test: Stage 5 must delete pre-existing literal ``web_add_header``
calls when injecting a correlated ``{slot}`` for the same header name.

The user-visible bug this prevents is the one reported on May 26: the
recorded ``web_add_header("authorization", "UXF_SessionToken:NRN3q…")``
line was surviving stage 5 right next to a freshly-correlated
``web_add_header("authorization", "{p_authorization_2}")`` — making
the script look broken ("the auth token is hard-coded AND
parameterised?") and, on some VuGen engines, actually shipping the
stale literal at replay time.

The fix lives in ``tools/loadrunner/steps/stage5_apply.py`` —
``_find_preceding_header_calls`` plus the consumer-side wiring inside
the rolling-header loop. This test:

  1. Asserts the helper returns the right byte ranges (and ONLY for
     the matching header name; case-insensitive; siblings preserved).
  2. Asserts the regex itself doesn't mis-fire on multi-line bodies
     or quoted ``)`` characters in the value.

We exercise the helper directly — building a full Stage 5 fixture
(parsed_action.json + allowed_vars.json + snapshots) for this single
behaviour would be 200 lines of plumbing for a 60-line behaviour.
The end-to-end coverage already exists in _smoke_lr_e2e.py.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Make ``tools/...`` importable from a top-level run.
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.
sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.loadrunner.steps.stage5_apply import (
    _find_preceding_header_calls,
    _WEB_ADD_HEADER_RE,
)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def test_finds_matching_header_only() -> None:
    print("[1] _find_preceding_header_calls — name-only match, case-insensitive")
    text = (
        'web_add_header("authorization",\n'
        '    "UXF_SessionToken:NRN3q9jg3mKmXSy+ehPYQA==");\n'
        'web_add_header("priority",\n'
        '    "u=1, i");\n'
        'web_add_header("referer",\n'
        '    "https://www.example.com/shop/phones");\n'
        'web_url("get_X", "URL=...");\n'
    )
    web_url_start = text.index('web_url(')
    ranges = _find_preceding_header_calls(text, web_url_start, "Authorization", 0)
    _assert(len(ranges) == 1,
            f"exactly one Authorization header match (got {len(ranges)})")
    s, e = ranges[0]
    snippet = text[s:e]
    _assert(snippet.startswith('web_add_header("authorization",'),
            "match starts with the right line")
    _assert(snippet.rstrip().endswith(');'),
            "match ends with the closing );")
    # The other two headers must NOT be in the range.
    _assert('"priority"' not in snippet,
            "non-matching header (priority) is NOT included")
    _assert('"referer"' not in snippet,
            "non-matching header (referer) is NOT included")


def test_multiple_matches_in_preamble() -> None:
    print("[2] _find_preceding_header_calls — picks up every match")
    text = (
        'web_url("login", "URL=...");\n'
        '\n'
        'web_add_header("Authorization",\n'
        '    "Bearer recorded-token-A");\n'
        'web_add_header("X-Trace-Id",\n'
        '    "trace-1");\n'
        'web_add_header("authorization",\n'
        '    "Bearer recorded-token-B");\n'
        'web_url("consumer", "URL=...");\n'
    )
    consumer_start = text.rindex('web_url("consumer"')
    prev_end = text.index('web_url("login"') + len('web_url("login", "URL=...");')
    ranges = _find_preceding_header_calls(text, consumer_start, "authorization", prev_end)
    _assert(len(ranges) == 2,
            f"both authorization calls in preamble (got {len(ranges)})")
    for s, e in ranges:
        chunk = text[s:e].lower()
        _assert('"authorization"' in chunk,
                "match always targets authorization")


def test_quoted_paren_does_not_confuse_regex() -> None:
    print("[3] _WEB_ADD_HEADER_RE — paren-in-value doesn't break parsing")
    # Some sites put parens INSIDE quoted header values (e.g. user-agent
    # strings). The regex must consume the whole string literal, not
    # stop at the first ')'.
    text = 'web_add_header("user-agent", "Mozilla/5.0 (Windows; NT 10.0)");'
    matches = list(_WEB_ADD_HEADER_RE.finditer(text))
    _assert(len(matches) == 1,
            f"single match across a paren-in-value header (got {len(matches)})")
    _assert(matches[0].group(1) == "user-agent",
            "header name captured correctly")


def test_escaped_quote_in_value() -> None:
    print("[4] _WEB_ADD_HEADER_RE — escaped quote in value doesn't break the match")
    text = 'web_add_header("authorization", "Bearer abc\\"def");'
    matches = list(_WEB_ADD_HEADER_RE.finditer(text))
    _assert(len(matches) == 1,
            f"single match with escaped quote (got {len(matches)})")


def test_empty_preamble() -> None:
    print("[5] _find_preceding_header_calls — empty / no-match preamble returns []")
    text = 'web_url("first", "URL=...");\nweb_url("second", "URL=...");\n'
    second_start = text.index('web_url("second"')
    first_end = text.index('web_url("first", "URL=...");') + len('web_url("first", "URL=...");')
    ranges = _find_preceding_header_calls(text, second_start, "authorization", first_end)
    _assert(ranges == [],
            "no web_add_header calls between requests means empty result")


def test_request_start_before_prev_end_is_safe() -> None:
    print("[6] _find_preceding_header_calls — out-of-order positions don't raise")
    text = 'something'
    ranges = _find_preceding_header_calls(text, 2, "auth", 5)
    _assert(ranges == [],
            "request_start < prev_end is gracefully handled")


def test_name_match_is_case_insensitive_both_ways() -> None:
    print("[7] _find_preceding_header_calls — case folding works both directions")
    text = (
        'web_add_header("AUTHORIZATION", "token-A");\n'
        'web_url("c", "URL=...");\n'
    )
    web_url_start = text.index('web_url(')
    ranges = _find_preceding_header_calls(text, web_url_start, "authorization", 0)
    _assert(len(ranges) == 1, "uppercase recorded vs lowercase query -> match")
    ranges = _find_preceding_header_calls(text, web_url_start, "Authorization", 0)
    _assert(len(ranges) == 1, "title-case query also matches")


def main() -> int:
    tests = (
        test_finds_matching_header_only,
        test_multiple_matches_in_preamble,
        test_quoted_paren_does_not_confuse_regex,
        test_escaped_quote_in_value,
        test_empty_preamble,
        test_request_start_before_prev_end_is_safe,
        test_name_match_is_case_insensitive_both_ways,
    )
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"  FAIL: {exc}")
            failures += 1
        except Exception as exc:
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            failures += 1
    print()
    print(f"== {len(tests) - failures}/{len(tests)} test groups passed ==")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
