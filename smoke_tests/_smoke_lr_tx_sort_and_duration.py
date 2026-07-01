"""Regression smoke for two recent runner bug fixes.

1. Transaction sort in the headless report. Without ``_tx_sort_key``
   the rows arrive lexicographically (``T0_..., T10_..., T11_...,
   T12_..., T13_..., T1_..., T2_...``) which is the order the user
   complained about in the screenshot. After the fix they should
   render in numeric step order: T_base_nav, T0, T1, ..., T13.

2. Duration-based runs leaving ``RunLogicNumOfIterations="1"`` in
   default.usp. That value caused VuGen to run the script ONCE per
   vuser and exit cleanly long before our duration cap fired —
   exactly the "300s set, only 1m 08s elapsed, 1 iteration" symptom
   the user reported. The fix in stage1_scenario.py overrides the
   value with 999_999 when ``duration_sec > 0`` so the run-logic
   loop keeps spinning until stage3_execute kills mdrv at the cap.

Both tests are exercised against the on-disk source code so a
refactor that drops either fix lands here loudly.

Run::

    python _smoke_lr_tx_sort_and_duration.py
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


def _say(msg: str) -> None:
    print(f"[runner-fix-smoke] {msg}", flush=True)


# ── Test 1: transaction sort key ──────────────────────────────────
def test_tx_sort_key_numeric_order() -> None:
    _say("test_tx_sort_key_numeric_order …")
    from tools.lr_runner.steps.stage4_report import _tx_sort_key

    # Mirror the user's screenshot: 14 transactions named T0..T13 —
    # all the digits, including the multi-digit ones that broke
    # lexicographic sort in the original code.
    names = [
        "T13_click_Return_to_Main_Menu",
        "T0_goto_actions_Catalog_action",
        "T6_click_Login",
        "T11_click_Continue",
        "T1_click_Sign_In",
        "T_base_nav",
        "T2_click_Username",
        "T3_fill_898990",
        "T4_click_Password",
        "T5_fill_Testingnew",
        "T7_goto_actions_Catalog_action",
        "T8_click_FI_SW_01",
        "T9_click_Add_to_Cart",
        "T10_click_Proceed_to_Checkout",
        "T12_click_Confirm",
        "Custom_postlogin_metric",   # non-T<N>_ name → alpha tail
    ]
    # Build the (name, rec) pairs the real callsite passes in.
    items = [(n, {"pass": 1, "fail": 0, "durations": [0.1]})
             for n in names]
    sorted_names = [name for name, _rec in sorted(items, key=_tx_sort_key)]

    expected = [
        "T_base_nav",           # bucket 0, idx=-1 → first
        "T0_goto_actions_Catalog_action",
        "T1_click_Sign_In",
        "T2_click_Username",
        "T3_fill_898990",
        "T4_click_Password",
        "T5_fill_Testingnew",
        "T6_click_Login",
        "T7_goto_actions_Catalog_action",
        "T8_click_FI_SW_01",
        "T9_click_Add_to_Cart",
        "T10_click_Proceed_to_Checkout",
        "T11_click_Continue",
        "T12_click_Confirm",
        "T13_click_Return_to_Main_Menu",
        "Custom_postlogin_metric",  # bucket 1, alpha tail
    ]
    assert sorted_names == expected, (
        "transaction sort regression — got:\n"
        + "\n".join(f"  {n}" for n in sorted_names)
        + "\nexpected:\n"
        + "\n".join(f"  {n}" for n in expected)
    )
    _say("  ok — T_base_nav first, T0..T13 numeric, custom names "
         "alphabetical at the tail")


# ── Test 2: duration-based runs override RunLogicNumOfIterations ──
def test_duration_overrides_usp_iterations() -> None:
    _say("test_duration_overrides_usp_iterations …")
    src_path = os.path.join(HERE, "tools", "lr_runner",
                            "steps", "stage1_scenario.py")
    with open(src_path, "r", encoding="utf-8") as fh:
        src = fh.read()

    # The fix lives in the bundle-assembly block; pin all three
    # signals so a partial refactor (e.g. someone removes the
    # branch but leaves the comment) still trips the test.
    needles = [
        # The conditional that detects a duration-based run.
        "duration_for_usp > 0",
        # The override constant — same number as
        # stage3_execute.INFINITE_ITERATIONS.
        "999_999",
        # The kwarg that actually flows into _patch_script_runtime.
        "iterations=effective_iters,",
    ]
    for n in needles:
        assert n in src, (
            f"stage1_scenario.py: missing {n!r}. The duration-vs-iterations "
            "bug is back: VuGen will read RunLogicNumOfIterations=1 from "
            "default.usp and exit after a single iteration even when the "
            "form set duration_sec=300s."
        )

    # Also check the comment block referencing the bug exists, so a
    # future reader understands WHY this branch is here. Without
    # the explanation a refactor that "simplifies" it back to the
    # old form would look harmless.
    assert "RunLogicNumOfIterations" in src, (
        "stage1_scenario.py: bug-context comment about "
        "RunLogicNumOfIterations is missing — the fix is undocumented."
    )
    assert "duration_sec=300" in src or "duration cap" in src, (
        "stage1_scenario.py: explanation of the duration-cap "
        "interaction has been removed — it's the 'why' of this branch."
    )
    _say("  ok — stage1_scenario.py overrides RunLogicNumOfIterations "
         "to 999_999 for duration-based runs (with bug-context comment)")


def main() -> int:
    failures = 0
    for fn in (test_tx_sort_key_numeric_order,
               test_duration_overrides_usp_iterations):
        try:
            fn()
        except AssertionError as exc:
            _say(f"FAIL {fn.__name__}: {exc}")
            failures += 1
        except Exception as exc:                    # pragma: no cover
            _say(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
            import traceback; traceback.print_exc()
            failures += 1

    if failures:
        _say(f"{failures} test(s) failed.")
        return 1
    _say("ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
