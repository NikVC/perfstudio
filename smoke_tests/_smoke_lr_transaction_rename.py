"""Smoke test: stage5_transaction_rename atomically rewrites every
``lr_start_transaction("OLD")`` / ``lr_end_transaction("OLD", ...)``
plus the matching banner comment to a user-supplied new name.

This implements the user's 2026-06-17 ask:

    "Now i have 13 transactions based on click you have added
     transaction name. if user want to use different format
     required for there project, you need to search and change
     transaction name in both start and end transaction. on GUI you
     can list all the transaction names and in parallel to it
     provide empty fields which User can write the required
     transaction name and apply button, once he clicks on it
     transaction name to be changed to latest."

The unit tests below exercise the helpers directly. End-to-end
integration with Stage 5 (``transaction_renames`` in
``allowed_vars.json``) is covered by the export-bundle smoke when
that file carries the new key — kept separate here so the helpers
can be reasoned about in isolation.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage5_transaction_rename import (
    apply_renames,
    collect_transactions,
    _sanitise_new_name,
    _validate_mapping,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _apply_ops(text: str, ops: list) -> str:
    out = text
    for offset, length, replacement in sorted(ops, key=lambda o: (o[0], o[1]),
                                              reverse=True):
        out = out[:offset] + replacement + out[offset + length:]
    return out


# ── Fixtures ──────────────────────────────────────────────────────────

_RECORDED_ACTION_C = (
    'Action()\n{\n'
    '    /* ====== transaction: T0_goto_shop_phones ====== */\n'
    '    lr_start_transaction("T0_goto_shop_phones");\n'
    '    web_url("get_phones", "URL=https://shop/phones", LAST);\n'
    '    lr_end_transaction("T0_goto_shop_phones", LR_AUTO);\n'
    '    lr_think_time(3);\n'
    '\n'
    '    /* ====== transaction: T1_click_iPhone ====== */\n'
    '    lr_start_transaction("T1_click_iPhone");\n'
    '    web_url("get_iphone", "URL=https://shop/iphone", LAST);\n'
    '    lr_end_transaction("T1_click_iPhone", LR_AUTO);\n'
    '    lr_think_time(3);\n'
    '\n'
    '    /* ====== transaction: T2_click_continue ====== */\n'
    '    lr_start_transaction("T2_click_continue");\n'
    '    web_url("post_cart", "URL=https://shop/cart", LAST);\n'
    '    lr_end_transaction("T2_click_continue", LR_AUTO);\n'
    '    return 0;\n'
    '}\n'
)


def t_collect_transactions_finds_all_three() -> None:
    print("[1] collect_transactions discovers every distinct txn name "
          "with start/end counts")
    rows = collect_transactions(_RECORDED_ACTION_C)
    names = [r["name"] for r in rows]
    _assert(names == ["T0_goto_shop_phones", "T1_click_iPhone",
                      "T2_click_continue"],
            f"all three txns discovered in order (got {names})")
    for row in rows:
        _assert(row["start_count"] == 1,
                f"{row['name']}.start_count == 1")
        _assert(row["end_count"] == 1,
                f"{row['name']}.end_count == 1")


def t_sanitise_rules_rejected_inputs() -> None:
    print("[2] _sanitise_new_name enforces LR's identifier rules")
    _assert(_sanitise_new_name(None) == (None, "empty new name"),
            "None -> rejected with empty-name reason")
    _assert(_sanitise_new_name("   ") == (None, "empty new name"),
            "whitespace-only -> rejected")
    name, err = _sanitise_new_name("01_Login")
    _assert(name == "_01_Login" and err is None,
            f"leading digit gets prefixed underscore (got {name!r})")
    name, err = _sanitise_new_name("BL Login Click")
    _assert(name == "BL Login Click" and err is None,
            "spaces are valid in LR transaction names (got "
            f"{name!r}, err={err!r})")
    name, err = _sanitise_new_name("Login!Click")
    _assert(name == "Login_Click" and err is None,
            f"special chars sanitised to underscore (got {name!r})")
    name, err = _sanitise_new_name("x" * 100)
    _assert(name is None and err and "longer than 64" in err,
            f"100-char name rejected (got name={name!r}, err={err!r})")


def t_validate_mapping_rejects_collision_to_same_new() -> None:
    print("[3] _validate_mapping rejects two old names mapping to one new "
          "(would collapse two measurement buckets into one)")
    safe, warnings = _validate_mapping(
        {"T0_goto_shop_phones": "BL01_Home",
         "T1_click_iPhone":     "BL01_Home"},
        existing_names={"T0_goto_shop_phones", "T1_click_iPhone"},
    )
    _assert(len(safe) == 1, f"only one survives collision (got {len(safe)})")
    _assert("T0_goto_shop_phones" in safe, "first-listed wins")
    _assert(any("two old names cannot collapse" in w["reason"] for w in warnings),
            "warning explains the collision")


def t_validate_mapping_silently_drops_no_op_renames() -> None:
    print("[4] same-name renames (e.g. left untouched in the UI) drop "
          "silently — no warning, no op")
    safe, warnings = _validate_mapping(
        {"T0_goto_shop_phones": "T0_goto_shop_phones",
         "T1_click_iPhone":     "BL_iPhone"},
        existing_names={"T0_goto_shop_phones", "T1_click_iPhone"},
    )
    _assert(safe == {"T1_click_iPhone": "BL_iPhone"},
            f"only the real rename survives (got {safe!r})")
    _assert(warnings == [], f"no warnings for no-op renames (got {warnings!r})")


def t_validate_mapping_warns_on_unknown_old_name() -> None:
    print("[5] mapping references an old name that doesn't exist -> "
          "warning, no op")
    safe, warnings = _validate_mapping(
        {"T9_does_not_exist": "BL_Login"},
        existing_names={"T0_goto_shop_phones"},
    )
    _assert(safe == {}, "no safe ops")
    _assert(any("not present in Action.c" in w["reason"] for w in warnings),
            "warning surfaces the typo")


def t_apply_renames_rewrites_start_end_and_banner() -> None:
    print("[6] apply_renames rewrites every paired start/end + banner "
          "for a single transaction in one batch")
    ops, summary = apply_renames(_RECORDED_ACTION_C, {
        "T1_click_iPhone": "BL02_iPhone_Detail",
    })
    rendered = _apply_ops(_RECORDED_ACTION_C, ops)
    _assert(summary["applied_count"] == 1, "one rename applied")
    _assert(summary["ops_emitted"] == 3,
            f"three ops emitted (start, end, banner) — got "
            f"{summary['ops_emitted']}")
    _assert('lr_start_transaction("BL02_iPhone_Detail");' in rendered,
            "start call renamed")
    _assert('lr_end_transaction("BL02_iPhone_Detail", LR_AUTO);' in rendered,
            "end call renamed (with LR_AUTO arg preserved)")
    _assert("transaction: BL02_iPhone_Detail" in rendered,
            "banner comment renamed")
    _assert("T1_click_iPhone" not in rendered,
            "old name fully gone from rendered Action.c")
    # Other transactions untouched
    _assert("T0_goto_shop_phones" in rendered,
            "untouched txn (T0) still present")
    _assert("T2_click_continue" in rendered,
            "untouched txn (T2) still present")


def t_apply_renames_atomic_batch_for_multiple_renames() -> None:
    print("[7] mapping with multiple entries -> all renames applied "
          "in a single batch, no leakage between them")
    ops, summary = apply_renames(_RECORDED_ACTION_C, {
        "T0_goto_shop_phones": "BL01_Home",
        "T1_click_iPhone":     "BL02_iPhone",
        "T2_click_continue":   "BL03_Continue",
    })
    rendered = _apply_ops(_RECORDED_ACTION_C, ops)
    _assert(summary["applied_count"] == 3,
            f"all three renames applied (got {summary['applied_count']})")
    _assert(summary["ops_emitted"] == 9,
            f"9 ops total (3 txns * 3 sites: start/end/banner) — got "
            f"{summary['ops_emitted']}")
    # Verify each new name is present in all three positions.
    for new in ("BL01_Home", "BL02_iPhone", "BL03_Continue"):
        _assert(f'lr_start_transaction("{new}");' in rendered,
                f"start renamed to {new}")
        _assert(f'lr_end_transaction("{new}", LR_AUTO);' in rendered,
                f"end renamed to {new}")
        _assert(f"transaction: {new}" in rendered,
                f"banner renamed to {new}")
    for old in ("T0_goto_shop_phones", "T1_click_iPhone", "T2_click_continue"):
        _assert(old not in rendered,
                f"old name {old} fully gone")


def t_apply_renames_preserves_lr_status_arg() -> None:
    """LR end calls vary in their second argument (LR_AUTO, LR_PASS,
    LR_FAIL, or no second arg). The rename MUST leave that argument
    intact — only the name string between the quotes is replaced."""
    print("[8] apply_renames preserves the lr_end_transaction status "
          "argument (LR_AUTO / LR_PASS / LR_FAIL)")
    text = (
        '    lr_start_transaction("T_pass");\n'
        '    lr_end_transaction("T_pass", LR_PASS);\n'
        '    lr_start_transaction("T_fail");\n'
        '    lr_end_transaction("T_fail", LR_FAIL);\n'
        '    lr_start_transaction("T_no_arg");\n'
        '    lr_end_transaction("T_no_arg");\n'
    )
    ops, _ = apply_renames(text, {
        "T_pass":   "PassedTxn",
        "T_fail":   "FailedTxn",
        "T_no_arg": "NoArgTxn",
    })
    rendered = _apply_ops(text, ops)
    _assert('lr_end_transaction("PassedTxn", LR_PASS);' in rendered,
            "LR_PASS preserved")
    _assert('lr_end_transaction("FailedTxn", LR_FAIL);' in rendered,
            "LR_FAIL preserved")
    _assert('lr_end_transaction("NoArgTxn");' in rendered,
            "no-arg form preserved")


def t_empty_mapping_returns_no_ops() -> None:
    print("[9] empty mapping -> no ops, summary reports zero applied")
    ops, summary = apply_renames(_RECORDED_ACTION_C, {})
    _assert(ops == [], "no ops")
    _assert(summary["applied_count"] == 0, "applied_count=0")
    _assert(summary["ops_emitted"] == 0, "ops_emitted=0")
    _assert(summary["warnings"] == [], "no warnings")


def main() -> int:
    tests = (
        t_collect_transactions_finds_all_three,
        t_sanitise_rules_rejected_inputs,
        t_validate_mapping_rejects_collision_to_same_new,
        t_validate_mapping_silently_drops_no_op_renames,
        t_validate_mapping_warns_on_unknown_old_name,
        t_apply_renames_rewrites_start_end_and_banner,
        t_apply_renames_atomic_batch_for_multiple_renames,
        t_apply_renames_preserves_lr_status_arg,
        t_empty_mapping_returns_no_ops,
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
