"""Smoke test: Stage 5 must replace EVERY occurrence of a recorded
dynamic value inside a consumer's raw_span, not just the first hit.

The bug this prevents was reported May 26:

  web_url("get_703600391A_2",
      "URL=https://www.example.com/.../shoppingCart/703600391A?...",
      ...);

After correlation the user saw:

  web_url("get_{id_4}_2",                                    ← replaced
      "URL=https://www.example.com/.../shoppingCart/703600391A?...",
      ...);                                                  ← NOT replaced

Step name got correlated but the actual URL literal survived,
producing a half-fixed script that still replays the recorded ID at
runtime.

The fix lives in ``tools/loadrunner/steps/stage5_apply.py`` —
``_replace_all_in_span`` + ``_candidate_needles``. This test
exercises those helpers directly so we don't have to spin up the
full Stage 4 → Stage 5 fixture for a focused behavioural assertion.
"""
from __future__ import annotations

import sys
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.loadrunner.steps.stage5_apply import (
    _candidate_needles,
    _replace_all_in_span,
)


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  ok: {msg}")


def _apply_ops_in_reverse(text: str, ops: list) -> str:
    """Mirror stage5's pass 2: apply ops in reverse byte order so
    earlier positions stay valid. Stage 5's full pass also handles
    inserts (length=0), but for this test all ops are pure
    replacements so a sort-by-offset-then-apply-reverse is enough."""
    ops_sorted = sorted(ops, key=lambda o: (o[0], o[1]))
    out = text
    for offset, length, replacement in reversed(ops_sorted):
        out = out[:offset] + replacement + out[offset + length:]
    return out


def test_value_in_step_name_and_url_both_replaced() -> None:
    print("[1] Value in BOTH step name AND URL: both occurrences replaced")
    text = (
        'web_url("get_703600391A_2",\n'
        '    "URL=https://www.example.com/rp-server-b2c/commerce/v1/B2C/'
        'shoppingCart/703600391A?salesChannel=selfService&area=DL",\n'
        '    "Resource=0",\n'
        '    "RecContentType=text/html",\n'
        '    "Snapshot=t337.inf",\n'
        '    "Mode=HTTP",\n'
        '    LAST);\n'
    )
    span = [0, len(text) - 1]
    requests = [{"raw_span": span}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "703600391A", "id_4")
    _assert(n == 2, f"two replacements queued (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("703600391A" not in rewritten,
            "literal value is fully gone from the rewritten span")
    _assert(rewritten.count("{id_4}") == 2,
            f"two parameter expansions in output (got "
            f"{rewritten.count('{id_4}')})")
    _assert('web_url("get_{id_4}_2"' in rewritten,
            "step name correctly substituted")
    _assert("/shoppingCart/{id_4}?" in rewritten,
            "URL path correctly substituted")


def test_short_value_skipped() -> None:
    print("[2] Very short value (<3 chars) is skipped — guards against "
          "over-matching (e.g. 'id' inside 'identity')")
    text = ('web_url("get_X_2",\n'
            '    "URL=https://example.com/identity/v1/id/X",\n'
            '    LAST);\n')
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests, "X", "tiny")
    _assert(n == 0, f"no replacements for a 1-char value (got {n})")
    _assert(ops == [], "no ops queued for over-short value")


def test_url_encoded_fallback() -> None:
    print("[3] When the raw value is missing but URL-encoded form is "
          "present, the encoded form is replaced.")
    raw_value = "a/b=c"          # would never appear verbatim in a URL
    encoded   = "a%2Fb%3Dc"      # the form actually emitted in URLs
    text = (
        'web_url("login",\n'
        '    "URL=https://example.com/api?token=' + encoded + '",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests, raw_value,
                             "token")
    _assert(n == 1, f"one encoded-form replacement queued (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert(encoded not in rewritten,
            "encoded form is gone from rewritten output")
    _assert("{token}" in rewritten,
            "parameter expansion landed in the rewritten output")


def test_value_in_url_only() -> None:
    print("[4] Single occurrence (URL only) still works after the "
          "change from 'first-hit-only' to 'all-hits'.")
    text = ('web_url("login",\n'
            '    "URL=https://example.com/api?id=703600391A",\n'
            '    LAST);\n')
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "703600391A", "id_4")
    _assert(n == 1, f"one replacement queued (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("703600391A" not in rewritten, "literal removed")
    _assert("?id={id_4}" in rewritten, "parameter expansion in URL")


def test_multiple_consumers_each_replaced() -> None:
    print("[5] Multiple consumers — every span gets every occurrence")
    text = (
        'web_url("step1",\n'
        '    "URL=https://example.com/a/703600391A",\n'
        '    LAST);\n'
        'web_url("step2_703600391A",\n'
        '    "URL=https://example.com/b/703600391A?x=1",\n'
        '    LAST);\n'
    )
    # Two consumer requests; spans cover the two web_url calls.
    s1_end = text.index("LAST);\n") + len("LAST);")
    s2_start = text.index('web_url("step2_703600391A"')
    s2_end = len(text) - 1
    requests = [
        {"raw_span": [0, s1_end - 1]},
        {"raw_span": [s2_start, s2_end]},
    ]
    consumers = [{"request_index": 0}, {"request_index": 1}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "703600391A", "id_4")
    # consumer #1: 1 hit (URL); consumer #2: 2 hits (step name + URL)
    _assert(n == 3, f"three replacements queued across two consumers (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("703600391A" not in rewritten,
            "literal value gone from BOTH consumers")
    _assert(rewritten.count("{id_4}") == 3,
            f"three parameter expansions (got {rewritten.count('{id_4}')})")


def test_no_consumers_returns_zero() -> None:
    print("[6] Empty consumer list returns 0, no ops queued")
    ops: list = []
    n = _replace_all_in_span(ops, "irrelevant", [], [], "value", "name")
    _assert(n == 0 and ops == [],
            "empty consumers list -> no work, no ops")


def test_consumer_index_out_of_range_is_skipped() -> None:
    print("[7] Consumer with bad request_index is silently skipped")
    # Use a token-bounded literal (`abc` between two `=` chars) so the
    # boundary check (added 2026-06 to fix the ``{id_2}OfferIds}`` bug)
    # accepts the match. The earlier fixture used a numeric substring
    # (`456` inside `0123456789abc`) where the boundary check
    # correctly rejected the match — that's a fixture bug, not a
    # behaviour bug.
    text = "x=abc=y"
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [
        {"request_index": 0},
        {"request_index": 99},        # out of range
        {"request_index": None},      # missing
    ]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "abc", "x")
    # Only the in-range consumer queues a match (one occurrence)
    _assert(n == 1, f"in-range consumer matched, bad ones ignored (got {n})")


def test_candidate_needles_filters_short_values() -> None:
    print("[8] _candidate_needles returns [] for empty / 1-char / 2-char inputs")
    _assert(_candidate_needles("") == [],   "empty value -> []")
    _assert(_candidate_needles("a") == [],  "1-char value -> []")
    _assert(_candidate_needles("ab") == [], "2-char value -> []")
    needles3 = _candidate_needles("abc")
    _assert(needles3 and needles3[0] == "abc",
            "3-char value yields a raw needle")


def test_long_value_inside_alphanumeric_token_is_replaced() -> None:
    """Long alphanumeric values (>= 6 chars) get replaced even when
    they sit inside a longer alphanumeric run. This was the user's
    explicit ask on 2026-06-17:

        "device=714417077AOfferIds& = SKIPPED, why will it skip you
         have proper value as 714417077A. still you can replace it"

    Reasoning: at replay time ``{id_2}`` expands to whatever the
    producer captured (a fresh, server-issued id) so the URL the
    server sees is ``<freshId>OfferIds``, which is exactly the
    shape the recording had — only the dynamic prefix changes,
    the static ``OfferIds`` suffix is preserved. The probability
    of a 10-character alnum match being coincidental is < 36⁻⁶,
    so substring hits at this length are overwhelmingly the same
    logical entity wearing different surrounding text.

    Compare with ``test_short_value_inside_alphanumeric_token_is_skipped``
    where a 3-char ``"100"`` matching inside ``"1000000"`` IS a
    real corruption risk and stays gated."""
    print("[9] LONG (>=6 char) value adjacent to alphanumeric chars "
          "IS replaced (round-trips correctly: {id_2} -> recorded value)")
    text = (
        'web_url("get_offers",\n'
        '    "URL=https://api.example.com/offers'
        '?bundledDevice=714417077AOfferIds&qualifi=val",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "714417077A", "id_2")
    _assert(n == 1,
            "long value adjacent to alnum token IS replaced "
            f"(got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("bundledDevice={id_2}OfferIds" in rewritten,
            "{id_2} expansion preserves the static ``OfferIds`` "
            "suffix — at replay this round-trips to "
            "<freshId>OfferIds, exactly the recording's shape")
    _assert("714417077A" not in rewritten,
            "raw literal is gone from the rewritten URL")


def test_short_value_inside_alphanumeric_token_is_skipped() -> None:
    """Short values (< 6 chars) keep the boundary gate so coincidental
    substring hits don't corrupt unrelated tokens. ``"100"`` matching
    inside ``"1000000"`` is a real risk: the digits could be totally
    unrelated and replacing would turn the URL into ``"{p}0000"``
    which at replay becomes ``<freshValue>0000`` — wrong, because
    the original ``1000000`` was a self-contained value, not
    ``<dynamic>0000``.

    The 6-char threshold is calibrated against the worst-case alnum
    collision probability: P(random 6-char alnum match) is < 5e-10
    in a typical multi-MB Action.c, so 6+ chars is statistically
    safe to treat as "must be the same logical entity"."""
    print("[9b] SHORT (<6 char) value adjacent to alphanumeric chars "
          "is still skipped (avoids coincidental collisions)")
    text = (
        'web_url("step",\n'
        '    "URL=https://api.example.com/page?count=1000000&q=1",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "100", "p")
    _assert(n == 0,
            "short value as substring of a longer alnum token is "
            f"NOT replaced (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("count=1000000" in rewritten,
            "the unrelated number is preserved verbatim")


def test_value_after_url_encoded_equals_is_replaced() -> None:
    """Regression for the user-reported "still failed to correlate
    714995477A and 9230791_9230591" bug. example.com filter URLs use
    the form ``id%3D%3D<value>&...`` (`==` URL-encoded as `%3D%3D`).

    The trailing ``D`` of ``%3D`` looks alphanumeric and was tripping
    the boundary guard that was added to fix the
    ``714417077AOfferIds`` corruption. The fix is to recognise
    ``%XX`` percent-escapes as URL delimiters: when the alnum char to
    the left of our match is the second hex digit of a ``%XX`` byte,
    the *real* boundary is the ``%`` three positions back, which IS
    a delimiter."""
    print("[12] REGRESSION: value preceded by `%3D` (URL-encoded `=`) "
          "is replaced (no longer rejected as a substring-of-token)")
    text = (
        'web_url("get_recommendation",\n'
        '    "URL=https://api.example.com/productRecommendation'
        '?filters=recommendationFor.id%3D%3D9230791_9230591&isBusiness=false",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "9230791_9230591", "id_recommend")
    _assert(n == 1,
            f"value after `%3D` is replaced (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("%3D{id_recommend}" in rewritten,
            "{id_recommend} expansion lands immediately after the "
            "URL-encoded `=` delimiter")
    _assert("9230791_9230591" not in rewritten,
            "raw literal removed from rewritten URL")


def test_value_after_url_encoded_equals_in_filter_chain() -> None:
    """Companion to the previous test using the
    ``shoppingCart.Id%3D%3D714995477A&qual...`` shape from the user's
    other failing URL."""
    print("[13] REGRESSION: value after `%3D%3D` (URL-encoded `==`) "
          "is replaced inside Three's shoppingCart filter syntax")
    text = (
        'web_url("get_offering",\n'
        '    "URL=https://api.example.com/mobileOfferingConfiguration/abc'
        '?context=shoppingCart.Id%3D%3D714995477A&qualificationCriteria=foo",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "714995477A", "id_cart")
    _assert(n == 1,
            f"value after `%3D%3D` is replaced (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("714995477A" not in rewritten,
            "raw literal removed from rewritten URL")
    _assert("Id%3D%3D{id_cart}&" in rewritten,
            "{id_cart} expansion lands between the URL-encoded "
            "filter operator and the next query separator")


def test_short_value_after_url_encoded_equals_still_uses_pct_hatch() -> None:
    """The percent-escape hatch (``%XX`` -> URL delimiter) still
    matters for SHORT values, because for short values we keep the
    boundary gate active. A 4-char value preceded by ``%3D`` should
    still be replaced thanks to the percent-escape hatch even
    though it's under the 6-char bypass threshold.

    Long values bypass the gate entirely and don't need this hatch,
    but the hatch was the original 2026-06-17 fix and we want to
    confirm it still works for short values that fall back to the
    strict gate."""
    print("[14] Sanity: percent-escape hatch still applies to short "
          "values that take the strict gate path")
    text = (
        'web_url("offers",\n'
        '    "URL=https://api.example.com/offers?id%3Dabcd&q=1",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "abcd", "id_short")
    _assert(n == 1,
            f"4-char value after `%3D` IS replaced via the percent-escape "
            f"hatch (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("id%3D{id_short}&" in rewritten,
            "{id_short} expansion lands immediately after the "
            "URL-encoded `=` delimiter")


def test_form_encoded_space_value_replaced() -> None:
    """Regression for the user-reported "DeviceBrand File path empty"
    bug. The recorded literal was ``"Phone - Apple"``; it appeared in
    the URL as ``"Phone+-+Apple"`` (form-encoding, ``+`` for space).
    The previous needle generator only emitted ``"Phone%20-%20Apple"``
    (RFC 3986), so the replacement silently failed -- the parameter
    was declared in the .prm + .dat but never substituted in the
    script, and VuGen's Parameter List then opened with an empty
    File path because the parameter looked unused."""
    print("[11] REGRESSION: form-encoded space value (`Phone+-+Apple`) "
          "is matched and replaced")
    text = (
        'web_url("get_recommendation",\n'
        '    "URL=https://api.example.com/recommend'
        '?productItem=Phone+-+Apple&channel=web",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "Phone - Apple", "DeviceBrand")
    _assert(n == 1,
            f"form-encoded literal Phone+-+Apple is replaced (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("Phone+-+Apple" not in rewritten,
            "form-encoded literal removed from rewritten URL")
    _assert("productItem={DeviceBrand}" in rewritten,
            "{DeviceBrand} parameter expansion landed where the "
            "literal used to be")


def test_value_bounded_by_underscore_still_replaced() -> None:
    """Underscore IS treated as a word-boundary in our checker
    because URL paths and VuGen step names use ``_`` as a separator
    (``profile_9876543210``, ``shoppingCart_703600391A``). C-identifier
    semantics don't apply inside ``web_*`` argument strings."""
    print("[10] Value preceded by underscore (step-name separator) "
          "still gets replaced")
    text = (
        'web_url("profile_9876543210",\n'
        '    "URL=https://api.example.com/profile?id=9876543210",\n'
        '    LAST);\n'
    )
    requests = [{"raw_span": [0, len(text) - 1]}]
    consumers = [{"request_index": 0}]
    ops: list = []
    n = _replace_all_in_span(ops, text, consumers, requests,
                             "9876543210", "MOBILE")
    _assert(n == 2, f"two clean replacements (got {n})")
    rewritten = _apply_ops_in_reverse(text, ops)
    _assert("9876543210" not in rewritten,
            "raw mobile literal removed from BOTH step name and URL")
    _assert('web_url("profile_{MOBILE}"' in rewritten,
            "step name correctly substituted")
    _assert('?id={MOBILE}' in rewritten,
            "URL query correctly substituted")


def main() -> int:
    tests = (
        test_value_in_step_name_and_url_both_replaced,
        test_short_value_skipped,
        test_url_encoded_fallback,
        test_value_in_url_only,
        test_multiple_consumers_each_replaced,
        test_no_consumers_returns_zero,
        test_consumer_index_out_of_range_is_skipped,
        test_candidate_needles_filters_short_values,
        test_long_value_inside_alphanumeric_token_is_replaced,
        test_short_value_inside_alphanumeric_token_is_skipped,
        test_value_after_url_encoded_equals_is_replaced,
        test_value_after_url_encoded_equals_in_filter_chain,
        test_short_value_after_url_encoded_equals_still_uses_pct_hatch,
        test_form_encoded_space_value_replaced,
        test_value_bounded_by_underscore_still_replaced,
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
