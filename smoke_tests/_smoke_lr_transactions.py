"""Smoke test for the per-step transaction wrapping in the LR Recorder.

Covers three concerns the user explicitly asked for:

  1. Every click / fill / goto in a recording becomes its own
     ``lr_start_transaction``/``lr_end_transaction`` block in the
     generated Action.c, so the LoadRunner report breaks down
     response time PER USER ACTION instead of a single Action bucket.

  2. The transaction NAMES are derived deterministically from the
     user's keyword DSL — same script → same transaction names →
     same comparable reports across runs.

  3. The step timeline (wall-clock start times per step) plus the
     HAR's ``startedDateTime`` is enough to bucket each request
     into the click that triggered it, even when the request
     completes after the next step has already begun (late-fire
     AJAX) — that's still attributed to the step that STARTED
     it, which is what a human reads as natural.

Pure unit-level tests; no server, no Playwright, sub-second.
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

from tools.lr_recorder.keyword_parser import step_label  # noqa: E402
from tools.lr_recorder.har_to_specs import (  # noqa: E402
    har_to_specs,
    _bucket_step,
    _parse_iso,
)
from tools.loadrunner_api_builder.builder import (  # noqa: E402
    build_action_c,
    _sanitise_transaction_name,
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


# ── 1. step_label produces clean, deterministic VuGen labels ───────────
def test_step_label_basics():
    _assert(step_label({"action": "goto", "url": "https://x.io/shop/phones"},
                       idx=0) == "T0_goto_shop_phones",
            "goto URL path becomes the slug")
    _assert(step_label({"action": "click_text", "text": "Continue"},
                       idx=1) == "T1_click_Continue",
            "click_text uses the visible text")
    _assert(step_label({"action": "click_text",
                        "text": "Apple iPhone 17 Pro Max"},
                       idx=2) == "T2_click_Apple_iPhone_17_Pro_Max",
            "spaces become underscores")
    _assert(step_label({"action": "fill_label",
                        "label": "Email address",
                        "value": "alice@test.com"},
                       idx=3) == "T3_fill_Email_address",
            "fill uses the label, NOT the (possibly secret) value")
    _assert(step_label({"action": "type", "value": "hunter2"},
                       idx=4) == "T4_type_value",
            "type elides the value so passwords don't leak into reports")
    _assert(step_label({"action": "press_key", "key": "Enter"},
                       idx=5) == "T5_press_Enter",
            "press uses the key")
    _assert(step_label({"action": "wait_ms", "ms": 1500},
                       idx=6) == "T6_wait_1500ms",
            "wait_ms includes the duration so two waits don't collide")


def test_step_label_safety():
    # Punctuation, accents, unicode — everything outside [A-Za-z0-9_]
    # folds to underscore so the C-style identifier stays valid.
    out = step_label({"action": "click_text", "text": "Add to basket!"},
                     idx=10)
    _assert(out == "T10_click_Add_to_basket",
            f"punctuation folds away (got {out!r})")
    # Long labels are capped at 40 chars without a dangling underscore.
    long_text = "A" * 200
    out = step_label({"action": "click_text", "text": long_text}, idx=99)
    _assert(len(out) <= 40, f"length capped at 40 (got len={len(out)})")
    _assert(not out.endswith("_"),
            "no trailing underscore after the cap")


def test_sanitise_transaction_name():
    _assert(_sanitise_transaction_name("T0_click_Continue") == "T0_click_Continue",
            "already-safe name is passed through")
    _assert(_sanitise_transaction_name("hello world!") == "hello_world",
            "spaces/punctuation get folded")
    _assert(_sanitise_transaction_name("9starts_digit").startswith("T_"),
            "leading digit gets a T_ prefix")
    _assert(_sanitise_transaction_name("") == "T_step",
            "empty string falls back to T_step")
    _assert(len(_sanitise_transaction_name("a" * 100)) <= 40,
            "length capped at 40")


# ── 2. _bucket_step picks the LAST step that started before the entry
def test_bucket_step():
    timeline = [
        {"idx": 0, "label": "T0_goto",   "started_at": "2025-01-01T10:00:00+00:00"},
        {"idx": 1, "label": "T1_click",  "started_at": "2025-01-01T10:00:05+00:00"},
        {"idx": 2, "label": "T2_fill",   "started_at": "2025-01-01T10:00:10+00:00"},
    ]
    early = _parse_iso("2025-01-01T09:59:59+00:00")
    s1    = _parse_iso("2025-01-01T10:00:02+00:00")
    s2    = _parse_iso("2025-01-01T10:00:07+00:00")
    s3    = _parse_iso("2025-01-01T10:00:11+00:00")
    late  = _parse_iso("2025-01-01T10:00:30+00:00")

    _assert(_bucket_step(early, timeline) is None,
            "request before first step -> None (caller drops it)")
    _assert(_bucket_step(s1, timeline)["label"] == "T0_goto",
            "request between step 0 and 1 -> bucketed under step 0")
    _assert(_bucket_step(s2, timeline)["label"] == "T1_click",
            "request between step 1 and 2 -> bucketed under step 1")
    _assert(_bucket_step(s3, timeline)["label"] == "T2_fill",
            "request after step 2 starts -> bucketed under step 2")
    _assert(_bucket_step(late, timeline)["label"] == "T2_fill",
            "late-fire AJAX still belongs to last started step")


# ── 3. har_to_specs tags requests with the right transaction_name
def test_har_to_specs_tags_transactions():
    har = {"log": {"entries": [
        {"startedDateTime": "2025-01-01T10:00:01.000Z",
         "request": {"method": "GET",
                     "url": "https://api.x.io/v1/home",
                     "headers": []}},
        {"startedDateTime": "2025-01-01T10:00:06.000Z",
         "request": {"method": "GET",
                     "url": "https://api.x.io/v1/shop",
                     "headers": []}},
        {"startedDateTime": "2025-01-01T10:00:11.500Z",
         "request": {"method": "POST",
                     "url": "https://api.x.io/v1/cart",
                     "headers": []}},
    ]}}
    timeline = [
        {"idx": 0, "label": "T0_goto_home",  "started_at": "2025-01-01T10:00:00+00:00"},
        {"idx": 1, "label": "T1_click_Shop", "started_at": "2025-01-01T10:00:05+00:00"},
        {"idx": 2, "label": "T2_click_Add",  "started_at": "2025-01-01T10:00:10+00:00"},
    ]
    specs = har_to_specs(har, ignore_static=True, step_timeline=timeline)
    _assert(len(specs) == 3, f"all 3 entries kept (got {len(specs)})")
    _assert(specs[0]["transaction_name"] == "T0_goto_home",
            "first request bucketed to T0_goto_home")
    _assert(specs[1]["transaction_name"] == "T1_click_Shop",
            "second request bucketed to T1_click_Shop")
    _assert(specs[2]["transaction_name"] == "T2_click_Add",
            "third request bucketed to T2_click_Add")
    _assert(specs[0]["step_idx"] == 0,
            "step_idx is exposed on every tagged spec")


def test_har_to_specs_no_timeline():
    """When no timeline is provided, specs come out without
    transaction_name — which means build_action_c won't wrap anything.
    This is the legacy code path; we must not regress it."""
    har = {"log": {"entries": [
        {"startedDateTime": "2025-01-01T10:00:01.000Z",
         "request": {"method": "GET",
                     "url": "https://api.x.io/v1/home",
                     "headers": []}},
    ]}}
    specs = har_to_specs(har, ignore_static=True, step_timeline=None)
    _assert(len(specs) == 1, "one spec produced")
    _assert("transaction_name" not in specs[0],
            "no transaction_name when no timeline supplied")


# ── 4. build_action_c wraps contiguous specs in transactions
def test_build_action_c_wraps_transactions():
    specs = [
        {"step_name": "home",  "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0_goto_home"},
        {"step_name": "shop1", "method": "GET",
         "url": "https://x.io/shop",
         "transaction_name": "T1_click_Shop"},
        {"step_name": "shop2", "method": "GET",
         "url": "https://x.io/shop/items",
         "transaction_name": "T1_click_Shop"},
        {"step_name": "cart",  "method": "POST",
         "url": "https://x.io/cart",
         "payload_kind": "json",
         "payload_body": "{\"id\": 1}",
         "transaction_name": "T2_click_Add"},
    ]
    out = build_action_c({"requests": specs, "wrap_transactions": True})
    _assert(out["ok"], f"build_action_c ok (got {out.get('error')!r})")
    body = out["action_c"]
    _assert('lr_start_transaction("T0_goto_home")' in body,
            "T0_goto_home transaction opened")
    _assert('lr_start_transaction("T1_click_Shop")' in body,
            "T1_click_Shop transaction opened")
    _assert('lr_start_transaction("T2_click_Add")' in body,
            "T2_click_Add transaction opened")
    _assert('lr_end_transaction("T0_goto_home", LR_AUTO)' in body,
            "T0_goto_home transaction closed")
    _assert('lr_end_transaction("T1_click_Shop", LR_AUTO)' in body,
            "T1_click_Shop transaction closed")
    _assert('lr_end_transaction("T2_click_Add", LR_AUTO)' in body,
            "T2_click_Add transaction closed")
    # The shop1 + shop2 requests SHARE T1_click_Shop — there must be
    # exactly ONE lr_start_transaction("T1_click_Shop") (not two), and
    # the two web_url calls live inside the same transaction window.
    _assert(body.count('lr_start_transaction("T1_click_Shop")') == 1,
            "consecutive requests sharing a transaction emit one start, not two")
    _assert(body.count('lr_end_transaction("T1_click_Shop"') == 1,
            "consecutive requests sharing a transaction emit one end, not two")
    _assert(out["transaction_count"] == 3,
            f"transaction_count == 3 (got {out['transaction_count']})")


def test_build_action_c_legacy_no_wrap():
    """When ``wrap_transactions`` is False, the legacy output (no
    transaction calls) is produced even if the specs CARRY a
    transaction_name. Important so older callers / tests stay green
    when they pass the same spec list."""
    specs = [
        {"step_name": "home",  "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0_goto_home"},
    ]
    out = build_action_c({"requests": specs, "wrap_transactions": False})
    _assert(out["ok"], "build_action_c ok")
    _assert("lr_start_transaction" not in out["action_c"],
            "no transactions emitted when wrap_transactions=False")


def test_build_action_c_emits_lr_think_time_after_each_end():
    """User request (May 26, 7:25 PM): "After every lr_transaction_end
    step can we add lr_think_time(3)?"

    Every ``lr_end_transaction(...)`` — both the mid-flow boundary
    closes AND the final close at the end of the function — MUST be
    followed by ``lr_think_time(3);``. We assert the *paired count*
    so we catch any future regression where one close skips the
    think-time (e.g. someone adds a fast-path that bypasses
    ``_close_block``)."""
    specs = [
        {"step_name": "home",  "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0_goto_home"},
        {"step_name": "shop", "method": "GET",
         "url": "https://x.io/shop",
         "transaction_name": "T1_click_Shop"},
        {"step_name": "cart", "method": "POST",
         "url": "https://x.io/cart",
         "payload_kind": "json", "payload_body": "{}",
         "transaction_name": "T2_click_Add"},
    ]
    out = build_action_c({"requests": specs, "wrap_transactions": True})
    _assert(out["ok"], "build_action_c ok")
    body = out["action_c"]
    n_end   = body.count("lr_end_transaction(")
    n_think = body.count("lr_think_time(3)")
    _assert(n_end == 3,   f"three lr_end_transaction calls (got {n_end})")
    _assert(n_think == 3, f"three lr_think_time(3) calls — one per close "
                          f"(got {n_think})")
    # And the order must be ``...end_transaction... \n ...think_time...``
    # (think AFTER the close, not before). Scan the body for the first
    # close and verify the next non-blank line is the think_time.
    idx_end = body.find("lr_end_transaction(")
    after = body[idx_end:idx_end + 200]
    _assert("lr_end_transaction(" in after and
            after.find("lr_think_time(3)") > after.find("lr_end_transaction("),
            "lr_think_time(3) comes AFTER lr_end_transaction, not before")


def test_build_action_c_think_time_after_txn_opt_out():
    """Power users can disable the post-transaction pause by passing
    ``think_time_after_transaction=0``. Verify the emit suppresses
    only the think-time, not the close itself."""
    specs = [
        {"step_name": "home",  "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0_goto_home"},
    ]
    out = build_action_c({
        "requests":                    specs,
        "wrap_transactions":           True,
        "think_time_after_transaction": 0,
    })
    _assert(out["ok"], "build_action_c ok")
    body = out["action_c"]
    _assert("lr_end_transaction(" in body, "close still emitted")
    _assert("lr_think_time(0)" not in body,
            "think_time(0) is NOT emitted after close when opted out")
    _assert("lr_think_time(3)" not in body,
            "no default think_time(3) when explicitly disabled")


def test_build_action_c_think_time_after_txn_custom():
    """Custom values (e.g. 5 seconds) must propagate verbatim."""
    specs = [
        {"step_name": "home",  "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0_goto_home"},
    ]
    out = build_action_c({
        "requests":                    specs,
        "wrap_transactions":           True,
        "think_time_after_transaction": 5,
    })
    _assert(out["ok"], "build_action_c ok")
    _assert("lr_think_time(5)" in out["action_c"],
            "custom value 5 propagates into emit")


def test_build_action_c_sanitises_name_in_emit():
    """Even if a spec carries a transaction_name with punctuation,
    the emitted ``lr_start_transaction("...")`` text MUST contain a
    valid VuGen identifier — otherwise the script doesn't compile."""
    specs = [
        {"step_name": "home", "method": "GET",
         "url": "https://x.io/home",
         "transaction_name": "T0 click 'Add'  bucket!"},
    ]
    out = build_action_c({"requests": specs, "wrap_transactions": True})
    _assert(out["ok"], "build_action_c ok")
    _assert('lr_start_transaction("T0_click_Add_bucket")' in out["action_c"],
            "name is sanitised in the emit")
    _assert('lr_end_transaction("T0_click_Add_bucket", LR_AUTO)' in out["action_c"],
            "matching close uses sanitised name")


def main() -> int:
    tests = [
        test_step_label_basics,
        test_step_label_safety,
        test_sanitise_transaction_name,
        test_bucket_step,
        test_har_to_specs_tags_transactions,
        test_har_to_specs_no_timeline,
        test_build_action_c_wraps_transactions,
        test_build_action_c_legacy_no_wrap,
        test_build_action_c_emits_lr_think_time_after_each_end,
        test_build_action_c_think_time_after_txn_opt_out,
        test_build_action_c_think_time_after_txn_custom,
        test_build_action_c_sanitises_name_in_emit,
    ]
    for fn in tests:
        print(f"\n== {fn.__name__} ==")
        fn()
    print(f"\n{_TESTS_RUN} test(s) ran, {_TESTS_FAIL} failed")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
