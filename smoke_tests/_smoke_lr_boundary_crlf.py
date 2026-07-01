"""Smoke test: VuGen boundary strings (``LB``/``RB``) must compile to
the REAL byte sequence they represent — not to literal backslash-escape
chars.

Background
----------
A user reported: "correlation passed only when I modified to ``\\r\\n``,
it failed to capture the value with ``\\\\r\\\\n``."

VuGen's ``web_reg_save_param`` and ``web_reg_save_param_json`` treat
LB/RB as opaque byte sequences. The runtime does NOT parse C escape
sequences a second time. So a save call written as
``"RB=\\\\r\\\\n"`` (8 source chars) compiles into the 4 literal
chars ``\\``, ``r``, ``\\``, ``n`` inside the in-memory string —
and VuGen's byte-wise boundary search will never find that 4-char
sequence at the end of an HTTP header line, which actually
terminates with the 2 bytes 0x0D 0x0A.

The fix is to keep REAL CR/LF bytes in ``save_args`` so that
``_escape_c_string`` re-encodes them to the C source form
``\\r\\n`` (4 source chars), which the C compiler then turns back
into the right two bytes.

Contract being locked here
--------------------------

  1. ``stage4_correlation_decision.synthesise_save_args`` for
     ``kind="header"`` returns ``save_args["RB"]`` containing the
     2-byte ``\\r\\n`` (real CR+LF), NOT the 4-char escape literal.
  2. ``stage5_apply._build_save_snippet`` renders that boundary as
     the C-source token ``"RB=\\r\\n"`` — exactly 4 chars after
     ``RB=``: backslash, r, backslash, n. The legacy
     ``"RB=\\\\r\\\\n"`` form (6 chars after ``RB=``: backslash,
     backslash, r, backslash, backslash, n) must NEVER appear.
  3. ``stage5_apply._normalise_allowed_vars_boundaries`` migrates
     legacy payloads in place — feeding it the broken 4-char
     literal must yield the corrected 2-byte form, idempotently.
  4. ``stage5_validate_captures._unescape_boundary`` continues to
     accept BOTH forms (so a hand-edited LB with the legacy
     escape still validates against a recorded response).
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


def _fresh_imports():
    for mod in (
        "tools.loadrunner.steps.stage4_correlation_decision",
        "tools.loadrunner.steps.stage5_apply",
        "tools.loadrunner.steps.stage5_validate_captures",
    ):
        if mod in sys.modules:
            del sys.modules[mod]


def t_stage4_synthesise_yields_real_crlf() -> None:
    """Stage 4's ``synthesise_save_args`` must put real CR+LF into the
    ``RB`` value for header-kind correlations — NOT the legacy 4-char
    escape literal."""
    print("[1] stage4 synthesise_save_args: kind=header -> RB is real "
          "CR+LF (2 bytes)")
    _fresh_imports()
    from tools.loadrunner.steps import stage4_correlation_decision as s4

    spec = s4.synthesise_save_args(
        {
            "value":    "tokenABC",
            "consumer": {"header": "Authorization"},
            "source":   {"kind": "header", "header": "Authorization"},
        },
        "p_x",
    )
    rb = spec["save_args"]["RB"]
    _assert(rb == "\r\n",
            f"RB is real CR+LF (got repr={rb!r})")
    _assert(len(rb) == 2,
            f"RB is exactly 2 bytes long (got {len(rb)})")


def t_stage5_emits_single_escape_in_c_source() -> None:
    """The C source emitted by ``_build_save_snippet`` must contain
    ``RB=\\r\\n`` (4 source chars after ``RB=``: backslash, r,
    backslash, n) and never ``RB=\\\\r\\\\n`` (the broken 6-char
    legacy form)."""
    print("[2] stage5 _build_save_snippet emits single-escape in C source")
    _fresh_imports()
    from tools.loadrunner.steps import stage5_apply as s5

    var = {
        "name":      "p_authorization_1",
        "value":     "Bearer token",
        "save_kind": "regex",
        "save_args": {
            "LB":     "Authorization: ",
            "RB":     "\r\n",
            "Search": "Headers",
            "Ord":    "1",
        },
    }
    snippet = s5._build_save_snippet(var)

    _assert("RB=\\r\\n" in snippet,
            "snippet contains the single-escaped form RB=\\r\\n "
            "(C compiler will bake this into real CR+LF)")
    _assert("RB=\\\\r\\\\n" not in snippet,
            "snippet does NOT contain the broken double-escaped form "
            "RB=\\\\r\\\\n (which would compile into 4 literal chars "
            "VuGen never finds in real HTTP headers)")
    _assert("LB=Authorization: " in snippet,
            "LB still emits cleanly (sanity)")


def t_normaliser_translates_legacy_payload() -> None:
    """The load-time normaliser ``_normalise_allowed_vars_boundaries``
    must rewrite legacy 4-char escape literals into real control
    bytes — covering both ``vars[].save_args`` and
    ``rolling_headers[].boundary``."""
    print("[3] _normalise_allowed_vars_boundaries: legacy payload -> "
          "real CR+LF in place")
    _fresh_imports()
    from tools.loadrunner.steps import stage5_apply as s5

    legacy = {
        "vars": [
            {
                "name": "p_a",
                "save_args": {"LB": "Authorization: ", "RB": "\\r\\n",
                              "Search": "Headers", "Ord": "1"},
            },
            {
                "name": "p_b",
                "save_args": {"LeftBoundary": "X: ", "RightBoundary": "\\r\\n"},
            },
            {
                "name": "p_c_no_save_args",
                "value": "skip me",
            },
        ],
        "rolling_headers": [
            {
                "rolling_id": "h1",
                "boundary": {"LB": "X-Auth: ", "RB": "\\r\\n",
                             "Search": "Headers", "Ord": "1"},
            },
        ],
    }
    out = s5._normalise_allowed_vars_boundaries(legacy)
    _assert(out is legacy, "returns the same dict (mutated in place)")

    rb_a = legacy["vars"][0]["save_args"]["RB"]
    _assert(rb_a == "\r\n",
            f"vars[0].save_args.RB normalised to real CR+LF (repr={rb_a!r})")

    rb_b = legacy["vars"][1]["save_args"]["RightBoundary"]
    _assert(rb_b == "\r\n",
            f"vars[1].save_args.RightBoundary normalised "
            f"(repr={rb_b!r})")

    rb_h = legacy["rolling_headers"][0]["boundary"]["RB"]
    _assert(rb_h == "\r\n",
            f"rolling_headers[0].boundary.RB normalised "
            f"(repr={rb_h!r})")


def t_normaliser_idempotent_on_real_crlf() -> None:
    """Running the normaliser on a payload that already carries real
    CR+LF must be a no-op — boundaries with legitimate backslashes
    (regex meta-chars like ``\\.``) must also pass through verbatim."""
    print("[4] _normalise_allowed_vars_boundaries: idempotent + "
          "preserves regex meta-chars")
    _fresh_imports()
    from tools.loadrunner.steps import stage5_apply as s5

    payload = {
        "vars": [
            {"name": "p_real", "save_args": {"LB": "X: ", "RB": "\r\n"}},
            # ``\\.`` and ``\\d`` are common in regex LB/RB and must
            # NOT be translated by the normaliser (no listed escape
            # follows the backslash).
            {"name": "p_re", "save_args": {"LB": "id=\\d+", "RB": "\\."}},
        ],
    }
    s5._normalise_allowed_vars_boundaries(payload)

    _assert(payload["vars"][0]["save_args"]["RB"] == "\r\n",
            "real CR+LF passes through unchanged")
    _assert(payload["vars"][1]["save_args"]["LB"] == "id=\\d+",
            "regex \\d meta-char preserved")
    _assert(payload["vars"][1]["save_args"]["RB"] == "\\.",
            "regex \\. meta-char preserved")


def t_validator_still_accepts_legacy_form() -> None:
    """``_unescape_boundary`` in the build-time validator must keep
    accepting the legacy 4-char escape form — older library bundles
    and a few existing smoke fixtures still feed it that way."""
    print("[5] validator _unescape_boundary still accepts legacy form")
    _fresh_imports()
    from tools.loadrunner.steps.stage5_validate_captures import (
        _unescape_boundary,
    )

    _assert(_unescape_boundary("\\r\\n") == "\r\n",
            "4-char escape literal -> 2-byte CR+LF")
    _assert(_unescape_boundary("\r\n") == "\r\n",
            "real CR+LF passes through (idempotent)")
    _assert(_unescape_boundary("Auth: \\t") == "Auth: \t",
            "literal \\t becomes real tab")


def t_emitters_share_the_same_real_crlf_contract() -> None:
    """Sanity: the three production emitters (Stage 3 chain boundary,
    Stage 4 synthesised save_args, Stage 5 fallback save_args) all
    produce the same 2-byte ``\\r\\n`` value. If any one of them
    regresses to the legacy literal we want a sharp failure here."""
    print("[6] all three emitters produce real CR+LF (2 bytes)")
    _fresh_imports()
    from tools.loadrunner.steps import stage4_correlation_decision as s4

    spec = s4.synthesise_save_args(
        {
            "value":    "x",
            "consumer": {"header": "Authorization"},
            "source":   {"kind": "header", "header": "Authorization"},
        },
        "p_x",
    )
    _assert(spec["save_args"]["RB"] == "\r\n",
            "stage4: synthesise_save_args(kind=header) -> RB=real CR+LF")

    # Stage 3 / Stage 5 emit module-level dict literals that mirror
    # the same constant. We grep the source rather than running the
    # full pipeline (which needs a HAR + parsed_action.json) — a
    # single regression in any emitter shows up as a textual diff.
    from tools.loadrunner.steps import (
        stage3_dependency_analysis as _s3_mod,
        stage5_apply               as _s5_mod,
    )
    s3_src = open(_s3_mod.__file__, "r", encoding="utf-8").read()
    s5_src = open(_s5_mod.__file__, "r", encoding="utf-8").read()

    # Require a trailing comma so the assertion fires on dict-literal
    # entries (real production code) and ignores commentary text that
    # mentions either pattern in passing.
    _assert('"RB":       "\\r\\n",' in s3_src
            or '"RB": "\\r\\n",'    in s3_src,
            "stage3: chain boundary dict literal stores real CR+LF")
    _assert('"RB":       "\\\\r\\\\n",' not in s3_src
            and '"RB": "\\\\r\\\\n",' not in s3_src,
            "stage3: NO legacy 4-char escape literal in any dict literal")

    _assert('"RB":       "\\r\\n",' in s5_src
            or '"RB": "\\r\\n",'    in s5_src,
            "stage5: header-fallback save_args dict literal stores real CR+LF")
    _assert('"RB":       "\\\\r\\\\n",' not in s5_src
            and '"RB": "\\\\r\\\\n",' not in s5_src,
            "stage5: NO legacy 4-char escape literal in any dict literal")


def main() -> int:
    tests = (
        t_stage4_synthesise_yields_real_crlf,
        t_stage5_emits_single_escape_in_c_source,
        t_normaliser_translates_legacy_payload,
        t_normaliser_idempotent_on_real_crlf,
        t_validator_still_accepts_legacy_form,
        t_emitters_share_the_same_real_crlf_contract,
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
    raise SystemExit(main())
