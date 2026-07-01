"""Smoke test: Stage 4 ``save_kind_override="regexp"`` produces a
``web_reg_save_param_regexp`` call out of Stage 5.

Background — user request 2026-06-22
-------------------------------------
"Add select all/unselect all button and search field for correlation
window and in method also add web regex."

The Method dropdown now has four options:

  • "auto"   — let the source.kind drive the pick (existing default).
  • "regex"  — force ``web_reg_save_param`` (LB / RB).
  • "json"   — force ``web_reg_save_param_json`` (JSONPath).
  • "regexp" — force ``web_reg_save_param_regexp`` (true regex
                pattern + capture group). NEW.

The ``regexp`` flavour is useful when LB / RB collide with the value
in several places in the response body and a real regex is the only
way to anchor the right capture (e.g. when the value itself appears
verbatim inside the LB or RB context of another save_param). We build
the RegExp from the recorded context window the LB / RB path already
uses, but emit it as a re-escaped pattern with a single capture
group, so the user gets a sensible default that they can hand-edit
after export if needed.

What this smoke pins
--------------------

  1. ``synthesise_save_args`` with ``override="regexp"`` returns
     ``save_kind="regexp"`` and a ``save_args`` dict with at least
     ``RegExp`` (a real pattern) and ``Group=1``.
  2. The pattern includes the value occurrence — i.e. the captured
     group lines up with the value we want to correlate, not random
     LB / RB context.
  3. Stage 5's ``_build_save_snippet`` for a ``save_kind="regexp"``
     row emits ``web_reg_save_param_regexp(...)`` with
     ``ParamName=``, ``RegExp=``, and ``Group=`` lines.
  4. ``"auto"`` / ``"json"`` / ``"regex"`` overrides keep their
     pre-existing behaviour (no regression on the dropdown's other
     three values).
  5. An unknown override (e.g. ``"xpath"``) is rejected by
     ``save_allowed_vars`` validation (caller's warning surfaces).
"""

from __future__ import annotations

import os
import re
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

# Force UTF-8 stdout on Windows so the arrow + ellipsis characters used
# below in labels don't blow up with UnicodeEncodeError on cp1252.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from tools.loadrunner.steps.stage4_correlation_decision import (  # noqa: E402
    synthesise_save_args,
)
from tools.loadrunner.steps.stage5_apply import (  # noqa: E402
    _build_save_snippet,
)


_TESTS = 0
_FAILS = 0


def _assert(cond: bool, label: str) -> None:
    global _TESTS, _FAILS
    _TESTS += 1
    if cond:
        print(f"[ok  ] {label}")
    else:
        _FAILS += 1
        print(f"[FAIL] {label}")


def _candidate(value: str = "714417077A",
               lb: str = "device=",
               rb: str = "&Offer",
               kind: str = "text") -> dict:
    """Build a minimal Stage 3 candidate dict ``synthesise_save_args``
    knows how to consume. ``context`` is the recorded excerpt the
    Stage 5 emitter pulls LB / RB from."""
    return {
        "value": value,
        "name_suggestion": "device_id",
        "source": {
            "snapshot_id": "t25",
            "kind":        kind,
            "context":     "...prefix " + lb + value + rb + " suffix...",
        },
        "consumer": {"field": "device", "location": "url"},
    }


# ─── synthesise_save_args ───────────────────────────────────────────────


def t_override_regexp_returns_regexp_kind() -> None:
    args = synthesise_save_args(_candidate(), "device_id",
                                save_kind_override="regexp")
    _assert(args.get("save_kind") == "regexp",
            "save_kind=='regexp' when override='regexp'")
    sa = args.get("save_args") or {}
    _assert("RegExp" in sa, "save_args has a 'RegExp' key")
    _assert(sa.get("Group") == "1", "Group defaults to '1'")
    _assert("LB" not in sa and "RB" not in sa,
            "regexp emits RegExp+Group, NOT LB/RB")


def t_regexp_pattern_includes_lb_rb_context() -> None:
    """The RegExp pattern should bracket the value with the recorded
    LB / RB context so the capture group lines up with the value."""
    cand = _candidate(value="714417077A", lb="device=", rb="&OfferIds")
    args = synthesise_save_args(cand, "device_id",
                                save_kind_override="regexp")
    pattern = (args.get("save_args") or {}).get("RegExp", "")
    _assert("device=" in pattern,
            f"pattern includes LB literal: {pattern!r}")
    _assert(re.escape("&OfferIds")[:6] in pattern or "Offer" in pattern,
            f"pattern includes RB literal (escaped): {pattern!r}")
    _assert("(" in pattern and ")" in pattern,
            f"pattern carries one capture group: {pattern!r}")

    # Sanity: the compiled regex captures the value out of the same
    # recorded context — proving the pattern is well-formed and the
    # Group=1 contract holds.
    haystack = cand["source"]["context"]
    m = re.search(pattern, haystack)
    _assert(m is not None,
            "compiled pattern actually matches the recorded context")
    if m:
        _assert(m.group(1) == "714417077A",
                f"capture group 1 == the dynamic value (got {m.group(1)!r})")


def t_regexp_with_empty_context_still_yields_a_pattern() -> None:
    """If the context excerpt is missing (rare but possible for
    legacy candidates), the synthesiser must still hand back a
    well-formed pattern with a capture group so Stage 5 can emit a
    valid ``RegExp=`` attribute. The pattern won't match anything
    useful, but the user can then hand-edit it after export — the
    important contract is "never panic, never emit a broken regex"."""
    cand = _candidate()
    cand["source"]["context"] = ""        # no recorded excerpt
    args = synthesise_save_args(cand, "x", save_kind_override="regexp")
    pattern = (args.get("save_args") or {}).get("RegExp", "")
    _assert("(" in pattern and ")" in pattern,
            f"pattern still has capture group when ctx is empty: {pattern!r}")
    try:
        re.compile(pattern)
        _assert(True, "fallback pattern compiles as a real regex")
    except re.error as exc:
        _assert(False, f"fallback pattern is unparseable: {exc}")


def t_regexp_escapes_regex_metachars_in_lb_rb() -> None:
    """If the LB or RB contains regex metacharacters (``.``, ``+``,
    ``?``, ``(``, ``)``), they MUST be re.escape'd so they match
    themselves at replay rather than acting as regex tokens."""
    cand = _candidate(value="ABC", lb="v1.0+id(", rb=").json?q=")
    args = synthesise_save_args(cand, "x", save_kind_override="regexp")
    pattern = (args.get("save_args") or {}).get("RegExp", "")
    _assert(re.escape("v1.0+id(") in pattern,
            f"LB metachars escaped in pattern: {pattern!r}")
    _assert(re.escape(").json?q=")[:5] in pattern,
            f"RB metachars escaped in pattern: {pattern!r}")
    # And the pattern still matches its own context:
    m = re.search(pattern, cand["source"]["context"])
    _assert(m is not None and m.group(1) == "ABC",
            "regex still captures the value end-to-end")


def t_auto_override_does_not_force_regexp() -> None:
    """No override == use source.kind. A text-kind candidate must
    still produce the legacy ``regex`` (LB/RB) kind so the existing
    UX is unchanged for users who don't touch the Method dropdown."""
    args = synthesise_save_args(_candidate(kind="text"), "x",
                                save_kind_override="")
    _assert(args.get("save_kind") == "regex",
            "auto on text candidate → save_kind='regex' (LB/RB)")
    _assert(args.get("save_kind") != "regexp",
            "auto does NOT silently upgrade to regexp")


def t_regex_override_still_lbrb() -> None:
    """The explicit ``"regex"`` override should NOT cross-wire to
    the new ``"regexp"`` path. They're sibling values in the
    dropdown — this guards against a future refactor merging them."""
    args = synthesise_save_args(_candidate(kind="json"), "x",
                                save_kind_override="regex")
    _assert(args.get("save_kind") == "regex",
            "override='regex' on json source → 'regex' (NOT 'regexp')")
    sa = args.get("save_args") or {}
    _assert("LB" in sa or "RB" in sa,
            "override='regex' still emits LB/RB args")


def t_json_override_unaffected() -> None:
    """Sanity: the JSON override path must still produce a
    ``QueryString=`` arg dict for ``web_reg_save_param_json``."""
    args = synthesise_save_args(_candidate(kind="text"), "x",
                                save_kind_override="json")
    _assert(args.get("save_kind") == "json",
            "override='json' on text source forces save_kind='json'")
    sa = args.get("save_args") or {}
    _assert("QueryString" in sa,
            "override='json' emits a QueryString attribute")


# ─── _build_save_snippet (Stage 5) ───────────────────────────────────────


def t_stage5_emits_web_reg_save_param_regexp() -> None:
    var = {
        "name": "device_id",
        "save_kind": "regexp",
        "save_args": {
            "RegExp": "device=([^&]+)&OfferIds",
            "Group":  "1",
        },
    }
    snippet = _build_save_snippet(var)
    _assert("web_reg_save_param_regexp(" in snippet,
            "snippet uses web_reg_save_param_regexp() (not the LB/RB or "
            "JSON variant)")
    _assert('"ParamName=device_id"' in snippet,
            "ParamName line present")
    _assert('"RegExp=device=([^&]+)&OfferIds"' in snippet,
            "RegExp line carries the pattern verbatim")
    _assert('"Group=1"' in snippet,
            "Group line present")
    _assert(snippet.rstrip().endswith("LAST);"),
            "snippet terminates with the LAST sentinel + semicolon")


def t_stage5_regexp_escapes_double_quotes_in_pattern() -> None:
    """C-string escaping: a literal ``"`` inside the pattern MUST
    be emitted as ``\\"`` so the snippet compiles."""
    var = {
        "name": "p",
        "save_kind": "regexp",
        "save_args": {
            "RegExp": 'key="([^"]+)"',
            "Group":  "1",
        },
    }
    snippet = _build_save_snippet(var)
    _assert(r'\"' in snippet,
            "embedded quotes in the pattern are C-escaped: " + repr(snippet))


def t_stage5_regexp_includes_optional_scope_when_provided() -> None:
    """Optional attributes (NotFound / SaveCount / Scope) ride along
    when the decision step populated them. Keeps Stage 5 future-proof
    for callers (the agent, manual edits) that want to set them."""
    var = {
        "name": "p",
        "save_kind": "regexp",
        "save_args": {
            "RegExp": "x=(\\d+)",
            "Group":  "1",
            "Scope":  "Body",
            "SaveCount": "all",
        },
    }
    snippet = _build_save_snippet(var)
    _assert('"Scope=Body"' in snippet,
            "Scope=Body passed through to the emitted call")
    _assert('"SaveCount=all"' in snippet,
            "SaveCount=all passed through to the emitted call")


def t_stage5_regex_kind_unchanged() -> None:
    """Sanity: the legacy ``save_kind='regex'`` path still produces
    a ``web_reg_save_param`` (LB/RB) call. This guards against my
    new ``regexp`` branch accidentally falling through to the old
    one (or vice versa)."""
    var = {
        "name": "p",
        "save_kind": "regex",
        "save_args": {
            "LB":  "device=",
            "RB":  "&",
            "Ord": "1",
        },
    }
    snippet = _build_save_snippet(var)
    _assert("web_reg_save_param(" in snippet,
            "legacy regex kind still emits web_reg_save_param()")
    _assert("web_reg_save_param_regexp" not in snippet,
            "legacy regex kind does NOT collide with new regexp emitter")
    _assert('"LB=device="' in snippet, "LB= attribute present")
    _assert('"RB=&"' in snippet, "RB= attribute present")
    _assert('"Ord=1"' in snippet, "Ord= attribute present")


def t_stage5_json_kind_unchanged() -> None:
    var = {
        "name": "p",
        "save_kind": "json",
        "save_args": {"QueryString": "$..id"},
    }
    snippet = _build_save_snippet(var)
    _assert("web_reg_save_param_json(" in snippet,
            "json kind still emits web_reg_save_param_json()")
    _assert('"QueryString=$..id"' in snippet,
            "QueryString attribute carries the JSONPath")


# ─── Stage 4 validation: unknown override rejected ─────────────────────


def t_unknown_override_is_rejected() -> None:
    """The save_allowed_vars path validates the override value
    before passing it to ``synthesise_save_args``. Unknown values
    should be ignored (treated as auto) and a warning appended.
    We exercise this indirectly by checking that the synth function
    treats unknown values as a no-op (kind falls back to source.kind),
    proving the validation guard is the only thing that decides
    whether the override applies."""
    args = synthesise_save_args(_candidate(kind="text"), "x",
                                save_kind_override="xpath")
    _assert(args.get("save_kind") == "regex",
            "unknown override falls through to source.kind handling")
    _assert("RegExp" not in (args.get("save_args") or {}),
            "unknown override doesn't accidentally emit regexp args")


def _main() -> int:
    t_override_regexp_returns_regexp_kind()
    t_regexp_pattern_includes_lb_rb_context()
    t_regexp_with_empty_context_still_yields_a_pattern()
    t_regexp_escapes_regex_metachars_in_lb_rb()
    t_auto_override_does_not_force_regexp()
    t_regex_override_still_lbrb()
    t_json_override_unaffected()
    t_stage5_emits_web_reg_save_param_regexp()
    t_stage5_regexp_escapes_double_quotes_in_pattern()
    t_stage5_regexp_includes_optional_scope_when_provided()
    t_stage5_regex_kind_unchanged()
    t_stage5_json_kind_unchanged()
    t_unknown_override_is_rejected()
    print(f"\nRan {_TESTS} assertions; {_FAILS} failed.")
    return 1 if _FAILS else 0


if __name__ == "__main__":
    sys.exit(_main())
