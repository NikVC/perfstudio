"""Smoke test: stage5_status_guards inserts an HTTP-status check after
``web_url`` / ``web_custom_request`` calls so a non-2xx/3xx response
aborts the iteration with a clear ``lr_error_message`` instead of
letting the script continue with broken state.

History
-------
2026-06-17 — original ask:
    "Error Validation. example if last request status is 200 it
     should pass the transaction if not fail and exit the iteration."

2026-06-18 — follow-up after the user inspected the generated
script:
    "it is creating validation for many requests. i need only 1 in
     one transaction"
    → default scope flipped from per-request to per-transaction.
    The legacy per-request behaviour is still available via
    ``settings={"scope": "request"}``.

Each fixture below feeds a synthetic Action.c snippet to the guard
injector, applies the returned ops, and asserts the rendered output
shape (guard text, transaction tagging, mode handling, skip rules
for concurrent groups + polling loops, scope semantics).
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage5_status_guards import (
    inject_status_guards,
    build_transaction_index,
    _safe_c_ident,
    _build_pass_predicate,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _apply_ops(text: str, ops: list) -> str:
    """Apply ops in reverse offset order, mirroring Stage 5's pass 2."""
    out = text
    for offset, length, replacement in sorted(ops, key=lambda o: (o[0], o[1]),
                                              reverse=True):
        out = out[:offset] + replacement + out[offset + length:]
    return out


def _make_request(idx: int, step: str, span: tuple[int, int]) -> dict:
    return {"index": idx, "step_name": step, "raw_span": [span[0], span[1]]}


# ── Fixtures ──────────────────────────────────────────────────────────

def t_safe_c_ident_sanitises_step_names() -> None:
    print("[1] _safe_c_ident coerces step names into C identifiers")
    _assert(_safe_c_ident("get_user") == "get_user", "alphanum + underscore unchanged")
    _assert(_safe_c_ident("get-user") == "get_user", "hyphen -> underscore")
    _assert(_safe_c_ident("714417077A") == "_714417077A",
            "leading digit gets prefixed underscore")
    _assert(_safe_c_ident("") == "step", "empty -> 'step' fallback")
    _assert(len(_safe_c_ident("x" * 200)) <= 48, "long names truncated to 48")


def t_predicate_strict_lenient_custom() -> None:
    print("[2] _build_pass_predicate emits the right C boolean per mode")
    p_strict = _build_pass_predicate("strict", set(), "rc")
    _assert("rc < 400" in p_strict and "rc >= 100" in p_strict,
            "strict mode passes 1xx/2xx/3xx, fails 4xx/5xx")
    p_lenient = _build_pass_predicate("lenient", set(), "rc")
    _assert(p_lenient.strip() == "(1)", "lenient mode is always-true")
    p_custom = _build_pass_predicate("custom", {200, 304}, "rc")
    _assert("rc == 200" in p_custom and "rc == 304" in p_custom,
            "custom mode emits OR'd equality on the allow-list")


def t_emits_guard_after_each_request() -> None:
    print("[3] scope=request: one guard inserted after each web_url's "
          "closing LAST); — legacy per-request behaviour")
    text = (
        '    web_url("get_user",\n'
        '        "URL=https://api.example.com/user",\n'
        '        LAST);\n'
        '\n'
        '    web_url("get_cart",\n'
        '        "URL=https://api.example.com/cart",\n'
        '        LAST);\n'
    )
    requests = [
        _make_request(0, "get_user", (4, text.find("LAST);") + 6)),
        _make_request(1, "get_cart", (text.find('"get_cart"') - 14, len(text) - 1)),
    ]
    # scope=request keeps the legacy "guard every request" behaviour
    # for scripts that intentionally don't wrap in transactions.
    ops, summary = inject_status_guards(
        text, requests, settings={"scope": "request"},
    )
    _assert(summary["scope"] == "request",
            "summary.scope echoes back what the caller asked for")
    _assert(summary["emitted"] == 2,
            f"two guards emitted (got {summary['emitted']})")
    rendered = _apply_ops(text, ops)
    _assert(rendered.count("HTTP_INFO_RETURN_CODE") == 2,
            "rendered output has two HTTP_INFO_RETURN_CODE reads")
    _assert(rendered.count("lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL)") == 2,
            "rendered output has two lr_exit fallbacks (using "
            "LR_EXIT_ITERATION_AND_CONTINUE so the next iteration "
            "still runs after a failure)")
    _assert("lr_exit(LR_EXIT_ITERATION," not in rendered.replace(
                "lr_exit(LR_EXIT_ITERATION_AND_CONTINUE,", ""),
            "the legacy LR_EXIT_ITERATION constant must not leak through")
    _assert("rc_0" in rendered, "request_index-based variable for request 0")
    _assert("rc_1" in rendered, "request_index-based variable for request 1")
    _assert('"get_user"' in rendered,
            "step name still surfaces in lr_error_message for human-readable logs")
    _assert('"get_cart"' in rendered,
            "step name still surfaces in lr_error_message for human-readable logs")


def t_strict_mode_emits_correct_threshold() -> None:
    print("[4] strict mode predicate fails on >= 400")
    text = '    web_url("step", "URL=u", LAST);\n'
    requests = [_make_request(0, "step", (4, len(text) - 1))]
    # Single loose request (no transaction) — explicitly use scope=request
    # so the assertion still applies under the new transaction-default.
    ops, _ = inject_status_guards(
        text, requests,
        settings={"scope": "request", "default_mode": "strict"},
    )
    rendered = _apply_ops(text, ops)
    _assert("rc_0 >= 100" in rendered and "rc_0 < 400" in rendered,
            "strict pass-set is [100, 400) — variable named after request_index")


def t_per_step_override_to_lenient() -> None:
    print("[5] per-step override flips a single step to lenient")
    text = '    web_url("noisy_telemetry", "URL=u", LAST);\n'
    requests = [_make_request(0, "noisy_telemetry", (4, len(text) - 1))]
    ops, summary = inject_status_guards(
        text, requests,
        settings={
            "scope": "request",  # loose request fixture
            "default_mode": "strict",
            "per_step": {"noisy_telemetry": {"mode": "lenient"}},
        },
    )
    rendered = _apply_ops(text, ops)
    _assert(summary["by_mode"].get("lenient") == 1, "summary tallies the lenient")
    _assert("if (!(1))" in rendered,
            "lenient predicate degenerates to `if (!(1))` — guard never fires")


def t_custom_mode_with_explicit_allow_list() -> None:
    print("[6] custom mode emits OR'd allow-list (e.g. 200, 404 for safe lookups)")
    text = '    web_url("optional_lookup", "URL=u", LAST);\n'
    requests = [_make_request(0, "optional_lookup", (4, len(text) - 1))]
    ops, summary = inject_status_guards(
        text, requests,
        settings={
            "scope": "request",  # loose request fixture
            "default_mode": "custom",
            "default_expected_codes": [200, 404],
        },
    )
    rendered = _apply_ops(text, ops)
    _assert(summary["by_mode"].get("custom") == 1, "summary tallies the custom")
    _assert("rc_0 == 200" in rendered, "200 in allow-list (var = rc_<idx>)")
    _assert("rc_0 == 404" in rendered, "404 in allow-list (var = rc_<idx>)")


def t_skip_concurrent_indexes() -> None:
    print("[7] requests inside a concurrent group skip the guard "
          "(web_get_int_property is racy under parallel)")
    text = (
        '    web_concurrent_start(NULL);\n'
        '    web_url("concur_a", "URL=u", LAST);\n'
        '    web_url("concur_b", "URL=u", LAST);\n'
        '    web_concurrent_end(NULL);\n'
        '    web_url("after_burst", "URL=u", LAST);\n'
    )
    a_start = text.find('"concur_a"') - 14
    a_end = text.find("LAST);", a_start) + 6
    b_start = text.find('"concur_b"') - 14
    b_end = text.find("LAST);", b_start) + 6
    after_start = text.find('"after_burst"') - 14
    after_end = text.find("LAST);", after_start) + 6
    requests = [
        _make_request(0, "concur_a", (a_start, a_end)),
        _make_request(1, "concur_b", (b_start, b_end)),
        _make_request(2, "after_burst", (after_start, after_end)),
    ]
    ops, summary = inject_status_guards(
        text, requests,
        settings={"scope": "request"},  # loose requests, no transactions
        skip_indexes={0, 1},
    )
    _assert(summary["emitted"] == 1,
            f"only the post-burst request gets a guard (got {summary['emitted']})")
    _assert(summary["skipped"] >= 2,
            f"both concurrent requests skipped (got {summary['skipped']})")
    _assert(summary["skipped_breakdown"]["explicit"] == 2,
            "both concurrent requests categorised as `explicit` skips "
            "(skip_indexes set by Stage 5 from the concurrent_groups detector)")
    rendered = _apply_ops(text, ops)
    _assert("rc_2" in rendered, "after_burst (idx=2) gets a guard")
    _assert("rc_0 =" not in rendered and "rc_1 =" not in rendered,
            "concurrent requests (idx 0, 1) do NOT get guards")


def t_disabled_emits_no_ops() -> None:
    print("[8] enabled=False short-circuits — zero guards emitted")
    text = '    web_url("a", "URL=u", LAST);\n'
    requests = [_make_request(0, "a", (4, len(text) - 1))]
    ops, summary = inject_status_guards(text, requests, settings={"enabled": False})
    _assert(ops == [], "no ops returned")
    _assert(summary["emitted"] == 0, "summary.emitted=0 when disabled")


def t_transaction_index_picks_up_open_txn() -> None:
    print("[9] build_transaction_index attributes each request to its open txn")
    text = (
        'Action()\n{\n'
        '    lr_start_transaction("T0_login");\n'
        '    web_url("step_a", "URL=u", LAST);\n'
        '    web_url("step_b", "URL=u", LAST);\n'
        '    lr_end_transaction("T0_login", LR_AUTO);\n'
        '\n'
        '    lr_start_transaction("T1_browse");\n'
        '    web_url("step_c", "URL=u", LAST);\n'
        '    lr_end_transaction("T1_browse", LR_AUTO);\n'
        '}\n'
    )
    a = text.find('"step_a"') - 14
    b = text.find('"step_b"') - 14
    c = text.find('"step_c"') - 14
    requests = [
        _make_request(0, "step_a", (a, text.find("LAST);", a) + 6)),
        _make_request(1, "step_b", (b, text.find("LAST);", b) + 6)),
        _make_request(2, "step_c", (c, text.find("LAST);", c) + 6)),
    ]
    idx = build_transaction_index(text, requests)
    _assert(idx.get(0) == "T0_login", f"step_a -> T0_login (got {idx.get(0)})")
    _assert(idx.get(1) == "T0_login", f"step_b -> T0_login (got {idx.get(1)})")
    _assert(idx.get(2) == "T1_browse", f"step_c -> T1_browse (got {idx.get(2)})")


def t_guard_includes_lr_end_transaction_when_inside_txn() -> None:
    print("[10] when the request is inside an open transaction, the guard "
          "calls lr_end_transaction(name, LR_FAIL) before lr_exit")
    text = (
        '    lr_start_transaction("T1_login");\n'
        '    web_url("get_user", "URL=u", LAST);\n'
        '    lr_end_transaction("T1_login", LR_AUTO);\n'
    )
    user_start = text.find('"get_user"') - 14
    user_end = text.find("LAST);", user_start) + 6
    requests = [_make_request(0, "get_user", (user_start, user_end))]
    txn_index = build_transaction_index(text, requests)
    ops, _ = inject_status_guards(text, requests, transaction_index=txn_index)
    rendered = _apply_ops(text, ops)
    _assert('lr_end_transaction("T1_login", LR_FAIL)' in rendered,
            "guard fails the parent transaction by name")
    # The lr_end_transaction(LR_FAIL) line MUST sit BEFORE the
    # lr_exit so the transaction is closed in the report before the
    # iteration aborts.
    fail_line = rendered.find('lr_end_transaction("T1_login", LR_FAIL)')
    exit_line = rendered.find("lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL)")
    _assert(fail_line >= 0 and exit_line > fail_line,
            "lr_end_transaction(LR_FAIL) precedes lr_exit (transaction "
            "closes before iteration aborts)")


def t_guard_omits_txn_close_when_outside_any_txn() -> None:
    print("[11] scope=request: a loose request (outside any open txn) "
          "still gets a guard, but the guard skips the lr_end_transaction call")
    text = '    web_url("preboot_call", "URL=u", LAST);\n'
    requests = [_make_request(0, "preboot_call", (4, len(text) - 1))]
    # Under the new transaction-default, loose requests get NO guard.
    # The legacy behaviour we're verifying here only applies under
    # scope=request — which is exactly what an opt-in caller picks
    # when their script doesn't use transactions at all.
    ops, _ = inject_status_guards(
        text, requests, settings={"scope": "request"},
    )
    rendered = _apply_ops(text, ops)
    _assert("lr_end_transaction" not in rendered,
            "no transaction close emitted when none is open")
    _assert("lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL)" in rendered,
            "iteration still aborts on failure (and the next iteration "
            "is allowed to start — LR_EXIT_ITERATION_AND_CONTINUE)")


TXN_FIXTURE = (
    'Action()\n{\n'
    '    lr_start_transaction("T0_login");\n'
    '    web_url("login_post", "URL=u", LAST);\n'
    '    web_url("auth_check", "URL=u", LAST);\n'
    '    web_url("home_render", "URL=u", LAST);\n'
    '    lr_end_transaction("T0_login", LR_AUTO);\n'
    '\n'
    '    lr_start_transaction("T1_browse");\n'
    '    web_url("list_phones", "URL=u", LAST);\n'
    '    web_url("filter_apply", "URL=u", LAST);\n'
    '    lr_end_transaction("T1_browse", LR_AUTO);\n'
    '}\n'
)


def _span_for(text: str, name: str) -> tuple[int, int]:
    """Pin a request span to the start of its ``web_url("...`` line.
    Searching by the function token (rather than by the quoted name)
    avoids the negative-offset bug that bites when the call sits on
    the very first column without any preceding indent characters."""
    needle = 'web_url("' + name + '"'
    s = text.find(needle)
    if s == -1:
        raise AssertionError("fixture broken: " + needle + " not found")
    e = text.find("LAST);", s) + 6
    return (s, e)


def _txn_fixture_requests() -> list[dict]:
    text = TXN_FIXTURE
    out = []
    for i, name in enumerate((
        "login_post", "auth_check", "home_render",
        "list_phones", "filter_apply",
    )):
        out.append(_make_request(i, name, _span_for(text, name)))
    return out


def t_default_scope_is_transaction() -> None:
    print("[12] default scope is `transaction` (no settings supplied) "
          "— summary echoes back the choice")
    requests = _txn_fixture_requests()
    _, summary = inject_status_guards(TXN_FIXTURE, requests)
    _assert(summary["scope"] == "transaction",
            f"scope defaults to transaction (got {summary['scope']!r})")


def t_transaction_scope_one_guard_per_txn() -> None:
    print("[13] scope=transaction: at most one guard per "
          "lr_start_transaction block; the LAST eligible request wins")
    requests = _txn_fixture_requests()
    ops, summary = inject_status_guards(TXN_FIXTURE, requests)
    _assert(summary["emitted"] == 2,
            "two transactions -> two guards (got " + str(summary["emitted"]) + ")")
    rendered = _apply_ops(TXN_FIXTURE, ops)
    _assert(rendered.count("HTTP_INFO_RETURN_CODE") == 2,
            "exactly two HTTP_INFO_RETURN_CODE reads in rendered Action.c")
    _assert("rc_2" in rendered,
            "T0_login guard sits on its LAST request (idx=2, home_render)")
    _assert("rc_4" in rendered,
            "T1_browse guard sits on its LAST request (idx=4, filter_apply)")
    _assert("rc_0" not in rendered.replace("rc_0_disable_via_scope", ""),
            "the FIRST request of T0 (idx=0) does NOT get a guard")
    _assert("rc_1" not in rendered,
            "the MIDDLE request of T0 (idx=1) does NOT get a guard")
    _assert("rc_3" not in rendered,
            "the FIRST request of T1 (idx=3) does NOT get a guard")
    _assert(summary["skipped_breakdown"]["not_last_in_txn"] == 3,
            "the 3 in-txn runner-ups are categorised as not_last_in_txn "
            "(got " + str(summary["skipped_breakdown"]["not_last_in_txn"]) + ")")


def t_transaction_scope_picks_last_eligible_when_actual_last_is_skipped() -> None:
    print("[14] scope=transaction: when the literal last request in a "
          "transaction is in skip_indexes (concurrent group / polling), "
          "the guard slides up to the previous eligible request")
    requests = _txn_fixture_requests()
    # Pretend the last request of T0_login (home_render, idx=2) was in
    # a concurrent group — Stage 5 would have added it to skip_indexes.
    ops, summary = inject_status_guards(
        TXN_FIXTURE, requests, skip_indexes={2},
    )
    rendered = _apply_ops(TXN_FIXTURE, ops)
    _assert(summary["emitted"] == 2,
            "still two transactions guarded (got " + str(summary["emitted"]) + ")")
    _assert("rc_1" in rendered,
            "T0_login guard slides up to auth_check (idx=1) since "
            "home_render (idx=2) is skipped")
    _assert("rc_2" not in rendered,
            "the skipped request (idx=2) does NOT get a guard")
    _assert(summary["skipped_breakdown"]["explicit"] == 1,
            "home_render counted as an explicit skip")


def t_transaction_scope_loose_requests_get_no_guard() -> None:
    print("[15] scope=transaction: requests outside any "
          "lr_start_transaction block get no guard at all "
          "(use scope=request if you need loose-request coverage)")
    text = (
        '    web_url("loose_a", "URL=u", LAST);\n'
        '    lr_start_transaction("T0");\n'
        '    web_url("inside_txn", "URL=u", LAST);\n'
        '    lr_end_transaction("T0", LR_AUTO);\n'
        '    web_url("loose_b", "URL=u", LAST);\n'
    )
    requests = [
        _make_request(0, "loose_a",    _span_for(text, "loose_a")),
        _make_request(1, "inside_txn", _span_for(text, "inside_txn")),
        _make_request(2, "loose_b",    _span_for(text, "loose_b")),
    ]
    ops, summary = inject_status_guards(text, requests)
    rendered = _apply_ops(text, ops)
    _assert(summary["emitted"] == 1,
            "only the in-txn request guarded (got " + str(summary["emitted"]) + ")")
    _assert("rc_1" in rendered, "in-txn request gets a guard")
    _assert("rc_0" not in rendered and "rc_2" not in rendered,
            "the two loose requests get no guards")
    _assert(summary["skipped_breakdown"]["loose"] == 2,
            "both loose requests categorised as `loose` skips "
            "(got " + str(summary["skipped_breakdown"]["loose"]) + ")")


def t_transaction_scope_handles_reused_name() -> None:
    print("[16] scope=transaction: same txn name appearing twice in two "
          "non-contiguous blocks is treated as TWO blocks (positional "
          "grouping) — each gets its own guard")
    text = (
        '    lr_start_transaction("Tshared");\n'
        '    web_url("first_run", "URL=u", LAST);\n'
        '    lr_end_transaction("Tshared", LR_AUTO);\n'
        '    lr_start_transaction("Tshared");\n'
        '    web_url("second_run", "URL=u", LAST);\n'
        '    lr_end_transaction("Tshared", LR_AUTO);\n'
    )
    requests = [
        _make_request(0, "first_run",  _span_for(text, "first_run")),
        _make_request(1, "second_run", _span_for(text, "second_run")),
    ]
    ops, summary = inject_status_guards(text, requests)
    _assert(summary["emitted"] == 2,
            "both reused-name blocks guarded (got " + str(summary["emitted"]) + ")")
    rendered = _apply_ops(text, ops)
    _assert(rendered.count("HTTP_INFO_RETURN_CODE") == 2,
            "two HTTP_INFO_RETURN_CODE reads emitted")


def t_single_close_when_guard_is_literal_last() -> None:
    print("[18] when the guard sits at the LITERAL last request "
          "before lr_end_transaction(name, LR_AUTO), the guard owns "
          "the transaction close: AUTO line is commented out, and "
          "an lr_end_transaction(name, LR_PASS) is emitted inside "
          "the guard block. Exactly one close per execution path.")
    text = (
        '    lr_start_transaction("T11_Test");\n'
        '    web_url("get_policy_6", "URL=u", LAST);\n'
        '    lr_end_transaction("T11_Test", LR_AUTO);\n'
    )
    s = text.find('web_url("get_policy_6"')
    e = text.find("LAST);", s) + 6
    requests = [_make_request(0, "get_policy_6", (s, e))]
    ops, summary = inject_status_guards(text, requests)
    rendered = _apply_ops(text, ops)

    _assert(summary["auto_closes_suppressed"] == 1,
            "exactly one AUTO close was suppressed "
            "(got " + str(summary["auto_closes_suppressed"]) + ")")
    _assert(summary["details"][0]["suppressed_auto_close"] is True,
            "per-step manifest entry flags suppressed_auto_close=True")
    _assert('lr_end_transaction("T11_Test", LR_FAIL)' in rendered,
            "fail path still calls LR_FAIL inside the guard")
    _assert('lr_end_transaction("T11_Test", LR_PASS)' in rendered,
            "success path calls LR_PASS inside the guard block")
    _assert(
        '// ' in rendered and
        '// lr_end_transaction("T11_Test", LR_AUTO);' in rendered,
        "original AUTO line is commented out (single close per path)",
    )
    # Crucially: the AUTO call must NOT survive as live code.
    live_auto = rendered.replace(
        '// lr_end_transaction("T11_Test", LR_AUTO);', '',
    )
    _assert('lr_end_transaction("T11_Test", LR_AUTO)' not in live_auto,
            "no live (uncommented) LR_AUTO close remains")
    # Order check: PASS close must sit AFTER the if-block's closing
    # brace so it only runs on the success path (the FAIL close +
    # lr_exit aborts on failure before we reach the PASS close).
    # We don't pin the exact indent — the guard inherits whatever
    # indent the request used — but the relative ordering and the
    # absence of any non-whitespace between ``}`` and the PASS close
    # is what matters. Use a regex anchored to "}" → whitespace →
    # "lr_end_transaction(LR_PASS)".
    import re as _re
    pass_after_if = _re.search(
        r'\}\s*lr_end_transaction\("T11_Test",\s*LR_PASS\)',
        rendered,
    )
    _assert(pass_after_if is not None,
            "LR_PASS close sits IMMEDIATELY after the closing brace "
            "of the if-block (success-path-only)")
    # And the PASS close must come AFTER the FAIL close in source order.
    fail_pos = rendered.find('lr_end_transaction("T11_Test", LR_FAIL)')
    pass_pos = rendered.find('lr_end_transaction("T11_Test", LR_PASS)')
    _assert(fail_pos >= 0 and pass_pos > fail_pos,
            "LR_FAIL close comes before LR_PASS close in source "
            "(fail-path inside if, success-path after if)")


def t_no_suppression_when_guard_slid_up_due_to_skip() -> None:
    print("[19] when the guard slid up to a non-last request "
          "(because the literal last is in skip_indexes — concurrent "
          "group, polling loop, …), the original LR_AUTO close MUST "
          "stay live so it runs on the success path after the "
          "skipped trailing requests fire.")
    text = (
        '    lr_start_transaction("T_burst");\n'
        '    web_url("api_call", "URL=u", LAST);\n'
        '    web_concurrent_start(NULL);\n'
        '    web_url("burst_a", "URL=u", LAST);\n'
        '    web_url("burst_b", "URL=u", LAST);\n'
        '    web_concurrent_end(NULL);\n'
        '    lr_end_transaction("T_burst", LR_AUTO);\n'
    )
    api = text.find('web_url("api_call"')
    a = text.find('web_url("burst_a"')
    b = text.find('web_url("burst_b"')
    requests = [
        _make_request(0, "api_call", (api, text.find("LAST);", api) + 6)),
        _make_request(1, "burst_a",  (a,   text.find("LAST);", a) + 6)),
        _make_request(2, "burst_b",  (b,   text.find("LAST);", b) + 6)),
    ]
    # Concurrent-group requests are in skip_indexes (Stage 5 wires
    # this from the concurrent_groups detector).
    ops, summary = inject_status_guards(text, requests, skip_indexes={1, 2})
    rendered = _apply_ops(text, ops)

    _assert(summary["emitted"] == 1,
            "guard slid up to api_call (got " + str(summary["emitted"]) + ")")
    _assert(summary["auto_closes_suppressed"] == 0,
            "AUTO close NOT suppressed when guard slid up "
            "(got " + str(summary["auto_closes_suppressed"]) + ")")
    _assert('// lr_end_transaction("T_burst", LR_AUTO)' not in rendered,
            "AUTO line not commented out — guard isn't at literal last")
    _assert('lr_end_transaction("T_burst", LR_AUTO);' in rendered,
            "live LR_AUTO close still present so it runs after the "
            "concurrent burst on the success path")
    _assert("lr_end_transaction(\"T_burst\", LR_PASS)" not in rendered,
            "no LR_PASS close emitted in guard when slid up "
            "(would close the txn before the burst even fires)")


def t_no_suppression_when_close_is_already_lr_pass() -> None:
    print("[20] if a previous tool already rewrote the close from "
          "LR_AUTO to LR_PASS / LR_FAIL, the suppression detector "
          "leaves it alone — we only swallow LR_AUTO.")
    text = (
        '    lr_start_transaction("T_already");\n'
        '    web_url("only_call", "URL=u", LAST);\n'
        '    lr_end_transaction("T_already", LR_PASS);\n'
    )
    s = text.find('web_url("only_call"')
    e = text.find("LAST);", s) + 6
    requests = [_make_request(0, "only_call", (s, e))]
    ops, summary = inject_status_guards(text, requests)
    rendered = _apply_ops(text, ops)
    _assert(summary["auto_closes_suppressed"] == 0,
            "no suppression when close is already LR_PASS")
    _assert('lr_end_transaction("T_already", LR_PASS)' in rendered,
            "the pre-existing LR_PASS close is left intact")


def t_invalid_scope_falls_back_to_transaction() -> None:
    print("[17] unknown scope value -> falls back to transaction with a "
          "scope_warning so the manifest tells the user what happened")
    requests = _txn_fixture_requests()
    _, summary = inject_status_guards(
        TXN_FIXTURE, requests, settings={"scope": "per_step"},
    )
    _assert(summary["scope"] == "transaction",
            "unknown scope falls back to transaction default")
    _assert("scope_warning" in summary,
            "scope_warning surfaces the bad input for diagnostics")


def main() -> int:
    tests = (
        t_safe_c_ident_sanitises_step_names,
        t_predicate_strict_lenient_custom,
        t_emits_guard_after_each_request,
        t_strict_mode_emits_correct_threshold,
        t_per_step_override_to_lenient,
        t_custom_mode_with_explicit_allow_list,
        t_skip_concurrent_indexes,
        t_disabled_emits_no_ops,
        t_transaction_index_picks_up_open_txn,
        t_guard_includes_lr_end_transaction_when_inside_txn,
        t_guard_omits_txn_close_when_outside_any_txn,
        # ── Transaction-scope contract (default since 2026-06-18) ──
        t_default_scope_is_transaction,
        t_transaction_scope_one_guard_per_txn,
        t_transaction_scope_picks_last_eligible_when_actual_last_is_skipped,
        t_transaction_scope_loose_requests_get_no_guard,
        t_transaction_scope_handles_reused_name,
        t_invalid_scope_falls_back_to_transaction,
        # ── Single-close contract (added 2026-06-19) ──
        t_single_close_when_guard_is_literal_last,
        t_no_suppression_when_guard_slid_up_due_to_skip,
        t_no_suppression_when_close_is_already_lr_pass,
    )
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"[FAIL] {exc}")
            failures += 1
        except Exception as exc:
            print(f"[ERROR] {type(exc).__name__}: {exc}")
            failures += 1
    print()
    print(f"== {len(tests) - failures}/{len(tests)} passed, {failures} failed ==")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
