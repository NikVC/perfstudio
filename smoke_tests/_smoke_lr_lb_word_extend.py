"""Smoke test: LB/RB word-boundary extension in
``stage4_correlation_decision.synthesise_save_args``.

Background
----------
The user reported on 2026-06-25:

    "I request you to add extra left boundary, if you see any word
     in LB please include it. web_reg_save_param(
       \"id_3\", \"LB=ource\":\"\", \"RB=\",\"statu\",
       \"Ord=1\", \"Search=Body\", LAST);"

Our 8-character LB/RB window had cut both ``Source`` and ``status``
mid-word, producing the noisy ``LB=ource":"`` / ``RB=","statu``
boundaries. The replay would still WORK (the recorded prefix WAS
literally there), but the generated script reads like garbage and
the user cannot reason about / hand-edit it.

The fix: when the 8-char slice's first/last char is a word char AND
there's a word char immediately outside it in the recorded
``context``, grow the boundary outward until we hit a non-word char
(or a 16-char cap). The replay semantics are unchanged because the
extended prefix/suffix is verbatim from the recorded body.

What this suite locks in
------------------------
1. The user's exact ``Source`` / ``status`` example extends correctly.
2. ``_is_word_char`` recognises letters / digits / underscore as word
   chars, and treats quotes / colons / spaces / hyphens as boundaries.
3. The 16-char extension cap fires when the surrounding word is
   longer than 16 chars (so a base64 token / GUID can't drag itself
   into the boundary).
4. ``synthesise_save_args`` integrates the extension on BOTH the
   regex (``kind="text"``) and regexp (``kind="regexp"``) fallbacks.
5. The extension is a no-op when the slice already lands on a
   non-word boundary (e.g. ``<token>VAL</token>``).
6. The extension is a no-op when ``context`` is empty / missing /
   doesn't contain the value (defensive — never throws).
"""
from __future__ import annotations

import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass


_RUN = 0
_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _RUN
    _RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str = "") -> None:
    global _RUN, _FAIL
    _RUN += 1
    _FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


def _fresh_import():
    """Drop any cached stage4 module so each test sees a clean import.
    Stage 4 stamps a few module-level state files at import time —
    re-importing keeps tests order-independent."""
    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    return s4


# ---------------------------------------------------------------------------
# 1. Helper unit tests
# ---------------------------------------------------------------------------

def t_word_char_classification() -> None:
    """``_is_word_char`` is the kernel of the extension. It must agree
    with Python's ``\\w`` for the ASCII subset (letters, digits, ``_``)
    and treat quotes / colons / hyphens / whitespace as non-word
    boundaries so a partial-word slice anchored by ``"``, ``:``, etc.
    is not silently dragged into a longer LB.
    """
    s4 = _fresh_import()
    for ch in "azAZ09_aB9_":
        _assert(s4._is_word_char(ch),
                f"_is_word_char({ch!r}) is True (letter/digit/underscore)")
    for ch in '":,;-.\t\n /\\|()[]{}!?@#$%^&*=+<>':
        _assert(not s4._is_word_char(ch),
                f"_is_word_char({ch!r}) is False (delimiter / punctuation)")


def t_extends_partial_word_users_example() -> None:
    """The user's reported example must extend correctly.

    Recorded body excerpt::

        {"Source":"VAL","status":"OK"}

    8-char window around ``VAL`` (pos=11, len=3):
        raw LB = 'ource":"'   ← first char 'o' is a word char and 'r'
                                  (at pos 10) is also a word char
                                  ⇒ extend LEFT to "Source\":\""
        raw RB = '","statu'   ← last char 'u' is a word char and 's'
                                  (at pos 25) is also a word char
                                  ⇒ extend RIGHT to "\",\"status"
    """
    s4 = _fresh_import()
    ctx = '{"Source":"VAL","status":"OK"}'
    value = "VAL"
    pos = ctx.find(value)
    _assert(pos == 11, "fixture: VAL is at offset 11", f"pos={pos}")
    lb = ctx[max(0, pos - 8):pos]                      # 'ource":"'
    rb = ctx[pos + len(value):pos + len(value) + 8]    # '","statu'
    _assert(lb == 'ource":"',  "fixture: raw LB is the mid-word slice",
            f"got {lb!r}")
    _assert(rb == '","statu',  "fixture: raw RB is the mid-word slice",
            f"got {rb!r}")

    new_lb, new_rb = s4._extend_lb_rb_to_word_boundary(
        ctx, pos, len(value), lb, rb)
    _assert(new_lb == 'Source":"',
            "LB extends LEFT to capture the full word 'Source' "
            "(user's exact reported example)",
            f"got {new_lb!r}")
    _assert(new_rb == '","status',
            "RB extends RIGHT to capture the full word 'status' "
            "(user's exact reported example)",
            f"got {new_rb!r}")


def t_extension_is_noop_when_already_at_boundary() -> None:
    """When the 8-char slice already starts / ends on a non-word
    character (e.g. the recorded body uses ``<tag>VALUE</tag>``), the
    extension must be a strict no-op — we don't want to over-grow a
    boundary that's already at a natural word-edge."""
    s4 = _fresh_import()
    ctx = '<token>VAL</token>'
    value = "VAL"
    pos = ctx.find(value)                              # 7
    lb = ctx[max(0, pos - 8):pos]                      # '<token>'
    rb = ctx[pos + len(value):pos + len(value) + 8]    # '</token>'
    new_lb, new_rb = s4._extend_lb_rb_to_word_boundary(
        ctx, pos, len(value), lb, rb)
    _assert(new_lb == lb,
            "LB unchanged when first char ('<') is a non-word char",
            f"got {new_lb!r}, expected {lb!r}")
    _assert(new_rb == rb,
            "RB unchanged when last char ('>') is a non-word char",
            f"got {new_rb!r}, expected {rb!r}")


def t_extension_respects_16_char_cap() -> None:
    """A surrounding word longer than 16 chars (rare — base64 tokens,
    GUIDs, long camelCase names) must not be dragged whole into the
    boundary. We cap the extension at 16 extra characters per side
    so the generated LB stays readable on a single line.
    """
    s4 = _fresh_import()
    long_left  = "a" * 30          # 30 'a's
    long_right = "b" * 30
    ctx = long_left + "word" + "VAL" + "word" + long_right
    value = "VAL"
    pos = ctx.find(value)
    lb = ctx[max(0, pos - 8):pos]
    rb = ctx[pos + len(value):pos + len(value) + 8]
    new_lb, new_rb = s4._extend_lb_rb_to_word_boundary(
        ctx, pos, len(value), lb, rb)
    _assert(len(new_lb) <= len(lb) + 16,
            "LB extension does not exceed the 16-char cap "
            "(prevents base64 / GUID neighbours from being dragged in)",
            f"got len(new_lb)={len(new_lb)}, "
            f"original={len(lb)}, delta={len(new_lb) - len(lb)}")
    _assert(len(new_rb) <= len(rb) + 16,
            "RB extension does not exceed the 16-char cap",
            f"got len(new_rb)={len(new_rb)}, "
            f"original={len(rb)}, delta={len(new_rb) - len(rb)}")


def t_extension_is_safe_on_degenerate_inputs() -> None:
    """The extension must NEVER throw on weird / missing inputs.
    Callers feed it whatever Stage 3 produced; an empty ``context``
    or a value that doesn't appear in the context are both routine
    in dev fixtures and partial recordings."""
    s4 = _fresh_import()
    # Empty context.
    a_lb, a_rb = s4._extend_lb_rb_to_word_boundary("", 0, 3, "abc", "xyz")
    _assert(a_lb == "abc" and a_rb == "xyz",
            "empty context: LB/RB returned unchanged (no IndexError)")
    # Negative pos (value not found upstream).
    b_lb, b_rb = s4._extend_lb_rb_to_word_boundary(
        "no match here", -1, 3, "abc", "xyz")
    _assert(b_lb == "abc" and b_rb == "xyz",
            "negative pos: LB/RB returned unchanged")
    # Empty LB/RB at a word-cut point — must not extend (input is
    # empty, so there's no first/last char to test).
    c_lb, c_rb = s4._extend_lb_rb_to_word_boundary(
        "abcVALdef", 3, 3, "", "")
    _assert(c_lb == "" and c_rb == "",
            "empty LB/RB: extension is a no-op (no anchor to extend "
            "from — VuGen treats empty boundaries as unanchored)")


# ---------------------------------------------------------------------------
# 2. End-to-end through synthesise_save_args
# ---------------------------------------------------------------------------

def _make_candidate(value: str, ctx: str) -> dict:
    """Build the minimal Stage-3-shaped candidate that
    ``synthesise_save_args`` will read from on the text/regex
    fallback path. Stage 4 picks ``kind`` based on the surrounding
    record; here we only care that the LB/RB extension fires when
    we hit the regex path."""
    return {
        "value":   value,
        "name":    "id_3",
        "consumer": {"location": "body", "field": ""},
        "source": {
            "kind":    "text",
            "context": ctx,
            "request_index": 0,
            "snapshot_id":   "t1",
        },
        "confidence": 0.5,
    }


def t_synthesise_save_args_extends_text_fallback() -> None:
    """The user reproduces against the text/regex fallback path: a
    body capture whose 8-char slice cuts a word in half. After the
    fix the emitted LB/RB must be word-aligned."""
    s4 = _fresh_import()
    ctx = '{"Source":"VAL","status":"OK"}'
    cand = _make_candidate("VAL", ctx)
    spec = s4.synthesise_save_args(cand, "id_3", save_kind_override="text")
    sa = spec.get("save_args") or {}
    lb = sa.get("LB", "")
    rb = sa.get("RB", "")
    _assert(spec.get("save_kind") == "regex",
            "synthesise_save_args picks the regex emit path for text",
            f"got spec={spec!r}")
    _assert(lb == 'Source":"',
            "synthesise_save_args emits the WORD-EXTENDED LB",
            f"got LB={lb!r} (expected 'Source\":\"')")
    _assert(rb == '","status',
            "synthesise_save_args emits the WORD-EXTENDED RB",
            f"got RB={rb!r} (expected '\",\"status')")
    _assert(sa.get("Search") == "Body",
            "Search=Body still pinned (the extension does not lose "
            "the explicit-scope attribute we added earlier)",
            f"got Search={sa.get('Search')!r}")


def t_synthesise_save_args_extends_regexp_fallback() -> None:
    """The regexp fallback should ALSO benefit from the extension —
    the user may force ``save_kind_override="regexp"`` for any
    candidate whose LB/RB contains regex metacharacters or whose
    capture is tricky to express literally."""
    s4 = _fresh_import()
    ctx = '{"Source":"VAL","status":"OK"}'
    cand = _make_candidate("VAL", ctx)
    spec = s4.synthesise_save_args(cand, "id_3", save_kind_override="regexp")
    sa = spec.get("save_args") or {}
    _assert(spec.get("save_kind") == "regexp",
            "regexp override emits a regexp save",
            f"got spec={spec!r}")
    # The pattern is the escaped extended LB + capture group + escaped
    # extended RB. We don't pin the exact escape encoding (re.escape
    # treats some chars differently across Python versions) — just
    # check the LITERAL extended substrings appear inside the regex.
    pattern = sa.get("RegExp", "")
    _assert("Source" in pattern,
            "regexp pattern contains the extended LB word 'Source'",
            f"got pattern={pattern!r}")
    _assert("status" in pattern,
            "regexp pattern contains the extended RB word 'status'",
            f"got pattern={pattern!r}")


def t_synthesise_save_args_header_path_unchanged() -> None:
    """The header path emits its own ``<HeaderName>: `` LB and
    ``\\r\\n`` RB — neither of which can be mid-word. The extension
    must NOT touch them (we don't want a regression on the
    already-canonical header correlation path)."""
    s4 = _fresh_import()
    cand = {
        "value":   "tokenABC",
        "name":    "auth_token",
        "consumer": {"header": "Authorization"},
        "source": {
            "kind":    "header",
            "header":  "Authorization",
            "context": "Authorization: tokenABC\r\n",
        },
        "confidence": 0.9,
    }
    spec = s4.synthesise_save_args(cand, "auth_token")
    sa = spec.get("save_args") or {}
    _assert(spec.get("save_kind") == "regex",
            "header kind synthesises a regex save (LB/RB pair)",
            f"got spec={spec!r}")
    _assert(sa.get("LB") == "Authorization: ",
            "header LB still '<HeaderName>: ' (extension is a no-op "
            "on the header path)",
            f"got LB={sa.get('LB')!r}")
    _assert(sa.get("RB") == "\r\n",
            "header RB still real CR+LF (extension is a no-op)",
            f"got RB={sa.get('RB')!r}")


def t_synthesise_save_args_noop_when_already_bounded() -> None:
    """When the recorded slice already lands on a non-word boundary,
    ``synthesise_save_args`` returns the same boundaries it always
    has — proves the extension is an additive enhancement, not a
    rewrite of the boundary-picking logic."""
    s4 = _fresh_import()
    ctx = '<token>HELLO</token>'
    cand = _make_candidate("HELLO", ctx)
    spec = s4.synthesise_save_args(cand, "id_x", save_kind_override="text")
    sa = spec.get("save_args") or {}
    _assert(sa.get("LB") == "<token>",
            "LB unchanged: '<' starts the slice → no extension fired",
            f"got LB={sa.get('LB')!r}")
    _assert(sa.get("RB") == "</token>",
            "RB unchanged: '>' ends the slice → no extension fired",
            f"got RB={sa.get('RB')!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    ("word-char classification covers ASCII subset",   t_word_char_classification),
    ("user's Source / status example extends",         t_extends_partial_word_users_example),
    ("extension is a no-op at natural word boundaries", t_extension_is_noop_when_already_at_boundary),
    ("extension respects the 16-char cap",             t_extension_respects_16_char_cap),
    ("extension is safe on degenerate inputs",         t_extension_is_safe_on_degenerate_inputs),
    ("synthesise_save_args text fallback extends",     t_synthesise_save_args_extends_text_fallback),
    ("synthesise_save_args regexp fallback extends",   t_synthesise_save_args_extends_regexp_fallback),
    ("synthesise_save_args header path unchanged",     t_synthesise_save_args_header_path_unchanged),
    ("synthesise_save_args no-op at natural boundary", t_synthesise_save_args_noop_when_already_bounded),
]


def main() -> int:
    print(f"== LR LB/RB word-boundary extension smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_RUN - _FAIL}/{_RUN} passed, {_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
