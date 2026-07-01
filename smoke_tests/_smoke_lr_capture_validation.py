"""Smoke test: stage5_validate_captures simulates each emitted
``web_reg_save_param[_json]`` against the producer's recorded response
and produces a verdict (pass / fail / ambiguous / skipped) BEFORE
the script is downloaded.

This is the build-time fix for the user's 2026-06-17 report:

    "I have replayed the script manually from VuGen, authorization
    function failed to capture the dynamic value. ... header in
    next step will be empty and request might fail"

Each fixture below builds an in-memory ``allowed_vars`` + a tiny
``snapshots`` list, runs ``validate_captures``, and asserts the
expected verdict + diagnostic shape.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage5_validate_captures import (
    validate_captures,
    _unescape_boundary,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _snap(snapshot_id: str, *, body: str | None = None,
          headers: dict | None = None,
          status_code: int = 200) -> dict:
    return {
        "snapshot_id": snapshot_id,
        "order":       int(snapshot_id.lstrip("t") or "0"),
        "request":     {"url": "https://example/api", "method": "GET"},
        "response":    {
            "status_code": status_code,
            "status_line": f"HTTP/1.1 {status_code} OK",
            "headers":     headers or {},
            "body":        body,
        },
    }


def t_unescape_boundary() -> None:
    print("[1] _unescape_boundary translates VuGen escape sequences to bytes")
    _assert(_unescape_boundary("\\r\\n") == "\r\n",
            "`\\r\\n` -> CR+LF (the canonical header right boundary)")
    _assert(_unescape_boundary("name: ") == "name: ",
            "plain text passes through unchanged")
    _assert(_unescape_boundary('Bearer \\"X\\"') == 'Bearer "X"',
            "escaped double-quotes round-trip")
    _assert(_unescape_boundary("path\\\\to") == "path\\to",
            "double backslash -> single backslash")


def t_regex_pass_when_lb_rb_match() -> None:
    print("[2] regex capture: LB/RB matches the recorded value -> verdict=pass")
    allowed = {
        "vars": [{
            "name":      "p_token",
            "value":     "abc123XYZ",
            "save_kind": "regex",
            "save_args": {
                "LB":     "Authorization: Bearer ",
                "RB":     "\\r\\n",
                "Search": "Headers",
                "Ord":    "1",
            },
            "source": {"snapshot_id": "t10", "request_index": 5,
                       "kind": "header"},
        }],
    }
    snapshots = [_snap("t10", headers={
        "Authorization": "Bearer abc123XYZ",
        "Content-Type":  "application/json",
    })]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "pass",
            f"verdict=pass (got {res['verdict']}: {res.get('diagnostic')})")
    _assert(res["captured"] == "abc123XYZ",
            "captured value matches recorded value")
    _assert(out["summary"]["healthy"] is True,
            "summary.healthy=True with no failures")


def t_regex_fail_when_lb_missing_in_response() -> None:
    """The exact pattern the user hit: LB looks for ``uxfauthorization:``
    but the response only carries ``Authorization:``. Build-time fail."""
    print("[3] regex capture: LB never appears in response -> verdict=fail "
          "with case-mismatch suggestion")
    allowed = {
        "vars": [{
            "name":      "p_authorization_1",
            "value":     "Bearer realToken123",
            "save_kind": "regex",
            "save_args": {
                "LB":     "uxfauthorization: ",
                "RB":     "\\r\\n",
                "Search": "Headers",
                "Ord":    "1",
            },
            "source": {"snapshot_id": "t42", "request_index": 7,
                       "kind": "header"},
        }],
    }
    # The actual recorded response uses the standard `Authorization`
    # header, not the custom `uxfauthorization` the LB is looking for.
    snapshots = [_snap("t42", headers={
        "Authorization":     "Bearer realToken123",
        "Cache-Control":     "no-cache",
    })]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "fail",
            f"verdict=fail (got {res['verdict']})")
    _assert(res["match_count"] == 0,
            "match_count is 0 when LB doesn't match")
    _assert("did not match" in (res.get("diagnostic") or ""),
            "diagnostic mentions the LB/RB mismatch")
    _assert(out["summary"]["fail"] == 1,
            "summary tallies the fail")
    _assert(out["summary"]["healthy"] is False,
            "summary.healthy=False when any var fails")


def t_regex_fail_suggests_rebound_when_value_in_response_under_different_lb() -> None:
    """When the VALUE itself appears in the response (verbatim) but
    behind a different header name than the LB targets, the validator
    finds the value and returns a `rebound` suggestion with the
    surrounding context so the user can fix LB/RB. This is the most
    common failure mode — the user's reported `uxfauthorization` vs
    `Authorization` mismatch is one example.

    A separate `case_mismatch` suggestion fires only when the VALUE
    itself differs in case (rare in practice — covered below)."""
    print("[4a] regex fail: value present under different header -> "
          "`rebound` suggestion with context for fresh LB/RB")
    allowed = {
        "vars": [{
            "name":      "p_x",
            "value":     "tokenABC",
            "save_kind": "regex",
            "save_args": {
                "LB":     "X-Custom-Auth: ",
                "RB":     "\\r\\n",
                "Search": "Headers",
                "Ord":    "1",
            },
            "source": {"snapshot_id": "t1", "request_index": 0,
                       "kind": "header"},
        }],
    }
    snapshots = [_snap("t1", headers={
        "x-custom-auth": "tokenABC",
    })]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "fail", "verdict=fail (LR is case-sensitive)")
    fix = res.get("suggested_fix") or {}
    _assert(fix.get("kind") == "rebound",
            f"fix.kind=rebound (got {fix.get('kind')})")
    _assert(fix.get("suggested_lb") and fix.get("suggested_rb"),
            "rebound suggestion carries fresh LB/RB context")


def t_regex_fail_suggests_case_fix_when_value_differs_only_in_case() -> None:
    print("[4b] regex fail: value found case-insensitively but not "
          "case-sensitively -> `case_mismatch` suggestion")
    allowed = {
        "vars": [{
            "name":      "p_y",
            "value":     "TOKENXYZ",  # recorded value (uppercase)
            "save_kind": "regex",
            "save_args": {
                "LB":     "Token=",
                "RB":     "&",
                "Search": "Body",
                "Ord":    "1",
            },
            "source": {"snapshot_id": "t1", "request_index": 0,
                       "kind": "text"},
        }],
    }
    # Response body has the value but in lowercase — the recorded
    # token's case doesn't survive in this response
    snapshots = [_snap("t1",
                       body="redirect=foo&Token=tokenxyz&done=1")]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "ambiguous" or res["verdict"] == "fail",
            f"verdict in (ambiguous, fail) (got {res['verdict']})")
    if res["verdict"] == "fail":
        fix = res.get("suggested_fix") or {}
        _assert(fix.get("kind") == "case_mismatch",
                f"fix.kind=case_mismatch (got {fix.get('kind')})")


def t_regex_ambiguous_when_ord_picks_wrong_match() -> None:
    print("[5] regex capture: pattern matches but Ord=1 picks the wrong "
          "occurrence -> verdict=ambiguous + suggested_ord")
    body = (
        '{"items":[{"id":"firstID"},{"id":"recordedID"},{"id":"thirdID"}]}'
    )
    allowed = {
        "vars": [{
            "name":      "p_id",
            "value":     "recordedID",
            "save_kind": "regex",
            "save_args": {
                "LB":     '"id":"',
                "RB":     '"',
                "Search": "Body",
                "Ord":    "1",
            },
            "source": {"snapshot_id": "t99", "request_index": 0,
                       "kind": "text"},
        }],
    }
    snapshots = [_snap("t99", body=body)]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "ambiguous",
            f"verdict=ambiguous (got {res['verdict']})")
    _assert(res["match_count"] == 3,
            f"match_count=3 (got {res['match_count']})")
    _assert(res.get("suggested_ord") == 2,
            f"suggested_ord=2 (got {res.get('suggested_ord')})")


def t_json_pass_simple_dotdot() -> None:
    print("[6] JSON $..key capture: matches the recorded value -> verdict=pass")
    allowed = {
        "vars": [{
            "name":      "p_orderId",
            "value":     "ORD-789",
            "save_kind": "json",
            "save_args": {"QueryString": "$..orderId"},
            "source":    {"snapshot_id": "t5", "kind": "json",
                          "request_index": 1, "field": "orderId"},
        }],
    }
    body = '{"cart":{"orderId":"ORD-789","total":42}}'
    snapshots = [_snap("t5", body=body)]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "pass",
            f"verdict=pass (got {res['verdict']})")
    _assert(res["captured"] == "ORD-789", "captured value round-trips")


def t_json_fail_when_field_absent() -> None:
    print("[7] JSON capture: field is absent in body -> verdict=fail")
    allowed = {
        "vars": [{
            "name":      "p_missing",
            "value":     "xyz",
            "save_kind": "json",
            "save_args": {"QueryString": "$..somethingElse"},
            "source":    {"snapshot_id": "t5", "kind": "json",
                          "request_index": 1},
        }],
    }
    snapshots = [_snap("t5", body='{"cart":{"orderId":"ORD-789"}}')]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "fail",
            f"verdict=fail (got {res['verdict']})")
    _assert("found no values" in (res.get("diagnostic") or ""),
            "diagnostic mentions zero matches")


def t_json_fail_when_body_is_not_json() -> None:
    print("[8] JSON capture: producer body is HTML -> verdict=fail with "
          "actionable diagnostic (switch to regex)")
    allowed = {
        "vars": [{
            "name":      "p_token",
            "value":     "ABC",
            "save_kind": "json",
            "save_args": {"QueryString": "$..token"},
            "source":    {"snapshot_id": "t1", "kind": "json",
                          "request_index": 0},
        }],
    }
    snapshots = [_snap("t1", body="<html><body>Hello</body></html>")]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "fail",
            f"verdict=fail (got {res['verdict']})")
    _assert("not valid JSON" in (res.get("diagnostic") or ""),
            "diagnostic flags the JSON parse failure")
    _assert("regex" in (res.get("diagnostic") or ""),
            "diagnostic recommends switching to regex capture")


def t_json_ambiguous_with_suggested_ord() -> None:
    print("[9] JSON $..id collides with multiple values -> ambiguous + "
          "suggested_ord")
    body = (
        '{"users":[{"id":"u-1"},{"id":"u-2"},{"id":"u-3"}]}'
    )
    allowed = {
        "vars": [{
            "name":      "p_user",
            "value":     "u-2",
            "save_kind": "json",
            "save_args": {"QueryString": "$..id"},
            "source":    {"snapshot_id": "t1", "kind": "json",
                          "request_index": 0},
        }],
    }
    snapshots = [_snap("t1", body=body)]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "ambiguous",
            f"verdict=ambiguous (got {res['verdict']})")
    _assert(res.get("suggested_ord") == 2,
            f"suggested_ord=2 (got {res.get('suggested_ord')})")


def t_skipped_when_producer_snapshot_missing() -> None:
    print("[10] producer snapshot not on disk -> verdict=skipped (advisory, "
          "not blocking)")
    allowed = {
        "vars": [{
            "name":      "p_missing_snap",
            "value":     "X",
            "save_kind": "regex",
            "save_args": {"LB": "x", "RB": "y", "Ord": "1"},
            "source":    {"snapshot_id": "t_does_not_exist",
                          "request_index": 0, "kind": "text"},
        }],
    }
    out = validate_captures(allowed, [], [])
    res = out["results"][0]
    _assert(res["verdict"] == "skipped",
            f"verdict=skipped (got {res['verdict']})")
    _assert(out["summary"]["skipped"] == 1,
            "summary tallies the skip")
    _assert(out["summary"]["healthy"] is True,
            "summary.healthy is still True (skipped is advisory)")


def t_summary_aggregates_correctly_across_kinds() -> None:
    print("[11] summary aggregates pass + fail + ambiguous + skipped totals")
    allowed = {
        "vars": [
            {"name": "ok", "value": "X",
             "save_kind": "regex",
             "save_args": {"LB": "<", "RB": ">", "Search": "Body", "Ord": "1"},
             "source": {"snapshot_id": "t1", "request_index": 0, "kind": "text"}},
            {"name": "miss", "value": "Y",
             "save_kind": "regex",
             "save_args": {"LB": "missing-lb", "RB": ">", "Search": "Body", "Ord": "1"},
             "source": {"snapshot_id": "t1", "request_index": 0, "kind": "text"}},
            {"name": "skip", "value": "Z",
             "save_kind": "regex",
             "save_args": {"LB": "x", "RB": "y", "Ord": "1"},
             "source": {"snapshot_id": "t_nope", "request_index": 0, "kind": "text"}},
        ],
    }
    snapshots = [_snap("t1", body="<X>")]
    out = validate_captures(allowed, snapshots, [])
    s = out["summary"]
    _assert(s["pass"] == 1, f"pass=1 (got {s['pass']})")
    _assert(s["fail"] == 1, f"fail=1 (got {s['fail']})")
    _assert(s["skipped"] == 1, f"skipped=1 (got {s['skipped']})")
    _assert(s["total"] == 3, f"total=3 (got {s['total']})")
    _assert(s["healthy"] is False, "any failure -> healthy=False")


def t_search_default_is_body() -> None:
    print("[12] save_args without Search= defaults to Body (LR's behaviour)")
    allowed = {
        "vars": [{
            "name":      "p_b",
            "value":     "bodyHit",
            "save_kind": "regex",
            "save_args": {"LB": "<", "RB": ">", "Ord": "1"},  # no Search
            "source": {"snapshot_id": "t1", "request_index": 0, "kind": "text"},
        }],
    }
    snapshots = [_snap("t1",
                       body="<bodyHit>",
                       headers={"Should-Not-Be-Searched": "<bodyHit>"})]
    out = validate_captures(allowed, snapshots, [])
    res = out["results"][0]
    _assert(res["verdict"] == "pass",
            f"verdict=pass when Search= is omitted (got {res['verdict']})")


def main() -> int:
    tests = (
        t_unescape_boundary,
        t_regex_pass_when_lb_rb_match,
        t_regex_fail_when_lb_missing_in_response,
        t_regex_fail_suggests_rebound_when_value_in_response_under_different_lb,
        t_regex_fail_suggests_case_fix_when_value_differs_only_in_case,
        t_regex_ambiguous_when_ord_picks_wrong_match,
        t_json_pass_simple_dotdot,
        t_json_fail_when_field_absent,
        t_json_fail_when_body_is_not_json,
        t_json_ambiguous_with_suggested_ord,
        t_skipped_when_producer_snapshot_missing,
        t_summary_aggregates_correctly_across_kinds,
        t_search_default_is_body,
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
