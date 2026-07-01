"""Smoke test for the helper-codrop fix in
``tools.loadrunner.steps.stage0_5_filter_hosts._rewrite_action_c``.

Background
----------
VuGen's "per-request helper" calls — ``web_add_header``,
``web_add_cookie``, ``web_reg_save_param``, ``web_reg_find``,
``web_set_max_html_param_len``, … — apply to the *next*
``web_url``/``web_submit_data``/``web_custom_request`` only. Before the
fix, the host filter dropped the actual request but LEFT every
preceding helper in place, so:

  * an ``Authorization`` header destined for the dropped 3rd-party
    request silently leaked onto the next kept request,
  * a ``web_reg_save_param`` boundary intended for the dropped
    response triggered a "Notification: Saving Parameter" warning
    against the wrong response, and
  * a ``web_reg_find`` content assertion that was meant to validate
    the dropped response started failing against unrelated kept
    responses, causing the entire script to error out.

The fix walks backward from every dropped request and co-drops any
contiguous run of ``pre_call`` helpers up to (but not including) the
previous request or any boundary call. This file pins that behaviour
with focused unit cases that run in <100 ms and don't need a server.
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
    _find_all_call_spans,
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
        print(f"[FAIL] {msg}")


# ── Test 1: simple header+cookie are co-dropped ───────────────────────────
def test_basic_pre_call_codrop():
    text = """\
Action()
{
    web_add_header("Authorization", "Bearer secret");
    web_add_cookie("sid=abc; DOMAIN=keep.com");
    web_url("good_1",
        "URL=https://keep.com/api/me",
        LAST);

    web_add_header("X-Tracker", "trk-12");
    web_url("ga_collect",
        "URL=https://www.google-analytics.com/collect",
        LAST);

    web_url("good_2",
        "URL=https://keep.com/api/cart",
        LAST);
    return 0;
}
"""
    new_text, summary = _rewrite_action_c(text, allow_hosts={"keep.com"})

    _assert("good_1" in new_text and "good_2" in new_text,
            "kept requests survive the rewrite")
    _assert("ga_collect" not in new_text,
            "3rd-party request is dropped")
    _assert("X-Tracker" not in new_text,
            "pre-call header attached to dropped request is co-dropped")
    _assert("Authorization" in new_text,
            "pre-call header attached to a KEPT request is preserved")
    _assert("sid=abc" in new_text,
            "pre-call cookie attached to a KEPT request is preserved")
    _assert(summary["calls_dropped"] == 1,
            f"calls_dropped == 1 (got {summary['calls_dropped']})")
    _assert(summary["helpers_codropped"] == 1,
            f"helpers_codropped == 1 (got {summary['helpers_codropped']})")
    _assert(summary["helpers_codropped_by_fn"].get("web_add_header") == 1,
            "X-Tracker header counted under web_add_header")


# ── Test 2: orphaned web_reg_save_param boundary is removed ──────────────
def test_reg_save_param_codrop():
    text = """\
Action()
{
    web_reg_save_param("doomed_token",
        "LB=token=",
        "RB=&",
        LAST);
    web_url("ga_collect",
        "URL=https://www.google-analytics.com/collect?token=xyz",
        LAST);

    web_url("good_after",
        "URL=https://keep.com/api/me",
        LAST);
    return 0;
}
"""
    new_text, summary = _rewrite_action_c(text, allow_hosts={"keep.com"})
    _assert("doomed_token" not in new_text,
            "web_reg_save_param tied to dropped request was co-dropped")
    _assert("ga_collect" not in new_text,
            "3rd-party request was dropped")
    _assert("good_after" in new_text,
            "kept request still present")
    _assert(summary["helpers_codropped"] == 1,
            "helpers_codropped tracks the save_param")
    _assert("web_reg_save_param" in (summary.get("helpers_codropped_by_fn") or {}),
            "co-drop summary names web_reg_save_param")


# ── Test 3: helpers between TWO dropped requests are correctly attributed
def test_helpers_belonging_to_previous_kept_request():
    """A pre_call between a KEPT request and a DROPPED one belongs to the
    dropped one (next request semantics) and must be co-dropped — but a
    pre_call BEFORE a kept request must stay even if the *previous*
    request is dropped."""
    text = """\
Action()
{
    web_url("drop_first",
        "URL=https://drop.io/a",
        LAST);

    web_add_header("Stays-For-Keep", "yes");
    web_url("keep_one",
        "URL=https://keep.com/one",
        LAST);

    web_add_header("Dies-With-Drop", "no");
    web_url("drop_second",
        "URL=https://drop.io/b",
        LAST);
    return 0;
}
"""
    new_text, summary = _rewrite_action_c(text, allow_hosts={"keep.com"})
    _assert("drop_first" not in new_text and "drop_second" not in new_text,
            "both 3rd-party requests were dropped")
    _assert("keep_one" in new_text,
            "the kept request is preserved")
    _assert("Stays-For-Keep" in new_text,
            "helper attached to a KEPT request is preserved even though the "
            "request BEFORE it was dropped (header belongs to NEXT request)")
    _assert("Dies-With-Drop" not in new_text,
            "helper attached to the second dropped request is co-dropped")
    _assert(summary["calls_dropped"] == 2,
            f"calls_dropped == 2 (got {summary['calls_dropped']})")
    _assert(summary["helpers_codropped"] == 1,
            f"helpers_codropped == 1 (got {summary['helpers_codropped']})")


# ── Test 4: lr_* / web_add_auto_header boundaries are NOT eaten ──────────
def test_global_helpers_are_never_dropped():
    text = """\
Action()
{
    web_add_auto_header("X-Global", "always");
    lr_start_transaction("checkout");

    web_add_header("Tracker", "tr");
    web_url("ga_collect",
        "URL=https://www.google-analytics.com/collect",
        LAST);

    lr_end_transaction("checkout", LR_AUTO);
    web_url("keep_one",
        "URL=https://keep.com/api/me",
        LAST);
    return 0;
}
"""
    new_text, summary = _rewrite_action_c(text, allow_hosts={"keep.com"})
    _assert("web_add_auto_header" in new_text,
            "global web_add_auto_header is preserved")
    _assert("lr_start_transaction" in new_text and "lr_end_transaction" in new_text,
            "lr_* transaction wrappers are preserved")
    _assert("ga_collect" not in new_text,
            "3rd-party request dropped")
    _assert("Tracker" not in new_text,
            "tracker header just before the dropped request is co-dropped")
    _assert(summary["calls_dropped"] == 1,
            "exactly one request dropped")
    _assert(summary["helpers_codropped"] == 1,
            "exactly one helper co-dropped")


# ── Test 5: span classifier sanity ───────────────────────────────────────
def test_find_all_call_spans_classifies():
    text = """\
Action()
{
    web_add_auto_header("X-Global", "v");
    web_add_header("X-One", "v");
    web_url("a", "URL=https://x.io/a", LAST);
    lr_save_string("hello", "greeting");
    web_reg_save_param("tok", "LB=t=", "RB=&", LAST);
    web_submit_data("post", "URL=https://x.io/b", "Method=POST", LAST);
    return 0;
}
"""
    spans = _find_all_call_spans(text)
    kinds = [(s["fn"], s["kind"]) for s in spans]
    _assert(("web_add_auto_header", "never_drop") in kinds,
            "web_add_auto_header classified as never_drop")
    _assert(("web_add_header", "pre_call") in kinds,
            "web_add_header classified as pre_call")
    _assert(("web_url", "request") in kinds,
            "web_url classified as request")
    _assert(("web_submit_data", "request") in kinds,
            "web_submit_data classified as request")
    _assert(("web_reg_save_param", "pre_call") in kinds,
            "web_reg_save_param classified as pre_call")
    _assert(any(fn == "lr_save_string" and k == "never_drop"
                for fn, k in kinds),
            "lr_save_string classified as never_drop")


# ── Test 6: dropping by block_url (per-row drop) also co-drops helpers ───
def test_block_url_codrop():
    text = """\
Action()
{
    web_add_header("X-Cart", "v");
    web_add_cookie("sid=abc; DOMAIN=keep.com");
    web_url("checkout",
        "URL=https://keep.com/api/cart",
        LAST);

    web_url("keep_after",
        "URL=https://keep.com/api/me",
        LAST);
    return 0;
}
"""
    new_text, summary = _rewrite_action_c(
        text,
        allow_hosts={"keep.com"},
        block_urls={"https://keep.com/api/cart"},
    )
    _assert("checkout" not in new_text,
            "per-row blocked URL was dropped")
    _assert("X-Cart" not in new_text,
            "header co-dropped with per-row blocked URL")
    _assert("sid=abc" not in new_text,
            "cookie co-dropped with per-row blocked URL")
    _assert("keep_after" in new_text,
            "downstream kept request still present")
    _assert(summary["helpers_codropped"] == 2,
            f"helpers_codropped == 2 (got {summary['helpers_codropped']})")


# ── Test 7: no helpers, no problem ───────────────────────────────────────
def test_no_helpers_baseline():
    text = """\
Action()
{
    web_url("a", "URL=https://keep.com/a", LAST);
    web_url("b", "URL=https://www.google-analytics.com/collect", LAST);
    return 0;
}
"""
    _, summary = _rewrite_action_c(text, allow_hosts={"keep.com"})
    _assert(summary["calls_dropped"] == 1, "one request dropped")
    _assert(summary["helpers_codropped"] == 0,
            "no helpers to co-drop, counter stays 0")


def main() -> int:
    tests = [
        test_basic_pre_call_codrop,
        test_reg_save_param_codrop,
        test_helpers_belonging_to_previous_kept_request,
        test_global_helpers_are_never_dropped,
        test_find_all_call_spans_classifies,
        test_block_url_codrop,
        test_no_helpers_baseline,
    ]
    for fn in tests:
        print(f"\n== {fn.__name__} ==")
        fn()
    print(f"\n{_TESTS_RUN} test(s) ran, {_TESTS_FAIL} failed")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
