"""Smoke test: ``web_reg_save_param`` / ``web_reg_save_param_json``
must NOT carry ``NotFound=WARNING`` (or any explicit ``NotFound``
attribute) in their save_args. LR's default is ``NotFound=ERROR``,
which aborts the vuser the moment a capture pattern fails to match
— far better than the silent-empty-string behaviour of WARNING that
let bad correlations leak into downstream auth headers.

The user reported: "I have replayed the script manually from VuGen,
authorization function failed to capture the dynamic value. If you
give warning it will ignore and move to next step and header in
next step will be empty and request might fail."

Each fixture below verifies that the save_args dict produced by the
relevant decision step has NO ``NotFound`` key.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _build_save_args_for(kind: str) -> dict:
    """Drive ``stage4_correlation_decision.synthesise_save_args`` with
    a synthetic Stage-3 candidate dict that exercises one of the
    three branches (json / header / text)."""
    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4

    candidate = {
        "value":    "A7HO3gs6nYZqkgV8",
        "consumer": {"field": "token"},
        "source":   {
            "kind":    kind,
            "field":   "token" if kind == "json" else None,
            "header":  "X-Custom-Auth" if kind == "header" else None,
            "context": "prefix-A7HO3gs6nYZqkgV8-suffix" if kind == "text" else None,
        },
    }
    spec = s4.synthesise_save_args(candidate, "p_token")
    return spec.get("save_args") or {}


def t_json_kind_omits_notfound() -> None:
    print("[1] kind=json -> save_args has no NotFound key")
    args = _build_save_args_for("json")
    _assert("NotFound" not in args,
            "json save_args excludes NotFound")
    _assert(args.get("QueryString"),
            "json save_args still contains QueryString (sanity)")


def t_header_kind_omits_notfound() -> None:
    print("[2] kind=header -> save_args has no NotFound key")
    args = _build_save_args_for("header")
    _assert("NotFound" not in args,
            "header save_args excludes NotFound")
    _assert(args.get("LB", "").startswith("X-Custom-Auth"),
            "header save_args still computes the LB from header name")


def t_text_kind_omits_notfound() -> None:
    print("[3] kind=text -> save_args has no NotFound key")
    args = _build_save_args_for("text")
    _assert("NotFound" not in args,
            "text save_args excludes NotFound")
    _assert(args.get("LB") and args.get("RB"),
            "text save_args still derives LB/RB from context (sanity)")


def t_emitted_snippet_omits_notfound() -> None:
    """End-to-end: the rendered C snippet from
    ``stage5_apply._build_save_snippet`` must NOT contain
    ``NotFound=`` for either flavour of save call."""
    print("[4] _build_save_snippet output has no NotFound= line")
    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner.steps import stage5_apply as s5

    var_regex = {
        "name": "p_authorization_1",
        "save_kind": "regex",
        "save_args": {
            "LB": "uxfauthorization: ",
            "RB": "\\r\\n",
            "Search": "Headers",
            "Ord": "1",
        },
    }
    out_regex = s5._build_save_snippet(var_regex)
    _assert("NotFound" not in out_regex,
            "regex flavour emits no NotFound=")
    _assert("uxfauthorization: " in out_regex,
            "regex flavour still emits the LB (sanity)")

    var_json = {
        "name": "deviceGroupName",
        "save_kind": "json",
        "save_args": {"QueryString": "$..deviceGroupName"},
    }
    out_json = s5._build_save_snippet(var_json)
    _assert("NotFound" not in out_json,
            "json flavour emits no NotFound=")
    _assert("$..deviceGroupName" in out_json,
            "json flavour still emits the QueryString (sanity)")


def main() -> int:
    tests = (
        t_json_kind_omits_notfound,
        t_header_kind_omits_notfound,
        t_text_kind_omits_notfound,
        t_emitted_snippet_omits_notfound,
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
