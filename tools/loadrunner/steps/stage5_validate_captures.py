"""Stage 5 capture validator — shift-left correlation testing.

For every ``web_reg_save_param[_json]`` we're about to emit, this
module simulates the LB/RB (or JSONPath) match against the producer's
recorded response and stamps the result as one of:

* ``pass``       — the regex/JSONPath matched and the captured group
                   equals the recorded value. The save_param will
                   succeed at replay (assuming the live response shape
                   matches the recording, which we can't predict).
* ``ambiguous``  — the pattern matched but ``Ord=N`` picks a value
                   that disagrees with the recording. The save_param
                   may still succeed at replay (LR will pick whatever
                   the Nth match yields), but the recorded value won't
                   round-trip.
* ``fail``       — the pattern didn't match the producer response at
                   all. The save_param will throw the
                   ``NotFound=ERROR`` we now ship as default and abort
                   the vuser. THIS IS THE CASE WE WANT TO CATCH AT
                   BUILD TIME, BEFORE THE USER OPENS VUGEN.
* ``skipped``    — producer snapshot not on disk (record-and-replay
                   recordings sometimes lose snapshots; nothing we
                   can validate without the bytes).

Why this exists
---------------
The user reported (2026-06-17) that ``p_authorization_1..4`` were
empty at replay because the LB ``"uxfauthorization: "`` didn't match
the actual response (header name casing or location differed). With
``NotFound=WARNING`` (since removed) the script silently leaked an
empty string into the next request's auth header; with the new
``NotFound=ERROR`` default it aborts with a "no value found"
diagnostic at the producer step. THIS module catches the same
problem ONE STEP EARLIER — before the script is even written. Stage 5
surfaces the failures in the manifest and the UI; the user fixes
the LB/RB before downloading the bundle.

Entry point
-----------
``validate_captures(allowed_vars, snapshots, requests)`` returns a
result dict suitable for json-dumping to
``_correlator/capture_validation.json``. The Stage 5 manifest also
gets a compact rollup so the UI doesn't have to load the full audit.

JSONPath note
-------------
We only support ``$..<key>`` recursive descent, which is what
``stage4_correlation_decision.synthesise_save_args`` emits today
(field-name extraction). More complex JSONPath expressions would
require a real parser (jsonpath-ng) — out of scope until we ship
filter expressions.
"""
from __future__ import annotations

import json
import re
from typing import Any


# ── String-escape translator ──────────────────────────────────────────
# Modern allowed_vars.json files written by Stage 3/4/5 store boundary
# strings with REAL control bytes (``\r``, ``\n``, ``\t``) — see
# ``_normalise_allowed_vars_boundaries`` in stage5_apply, which is the
# load-time migration that translates older payloads in place.
#
# This validator still runs ``_unescape_boundary`` defensively, for
# three reasons:
#
#   1. Hand-crafted unit tests (and a couple of legacy library
#      bundles) sometimes feed in the OLD 4-char escape literal
#      directly — we don't want them to silently report a false
#      "fail" just because they didn't go through Stage 5's
#      normaliser.
#   2. Other VuGen escape sequences (``\t`` for header tabs,
#      ``\"`` quote-in-string, ``\\`` literal backslash) DO appear
#      in user-edited LB/RB and need to be decoded before matching
#      against the recorded response bytes.
#   3. The function is fully idempotent — strings that already carry
#      real control bytes pass through unchanged.
_ESCAPE_TABLE = {"r": "\r", "n": "\n", "t": "\t", '"': '"', "\\": "\\", "0": "\0"}


def _unescape_boundary(s: str) -> str:
    if not s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt in _ESCAPE_TABLE:
                out.append(_ESCAPE_TABLE[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


# ── Haystack builders ────────────────────────────────────────────────
# VuGen's ``Search=`` flag controls which slice of the response the
# regex runs against. We mirror those semantics:
#
#   Search=Headers : status line + every "Name: Value" header line +
#                    the empty-line terminator. Matches what VuGen's
#                    own log shows under "Response Headers".
#   Search=Body    : the response body bytes verbatim.
#   Search=All     : Headers + Body (the rare default for legacy
#                    recordings that don't set Search at all).
#
# We don't normalise header casing — the user's reported bug was
# precisely a casing mismatch (``uxfauthorization`` vs
# ``Uxfauthorization``) and the validator MUST surface it instead of
# papering over it.

def _build_header_haystack(resp: dict) -> str:
    status_line = resp.get("status_line") or (
        f"HTTP/1.1 {resp.get('status_code', 200)} OK"
    )
    parts: list[str] = [status_line + "\r\n"]
    for k, v in (resp.get("headers") or {}).items():
        parts.append(f"{k}: {v}\r\n")
    parts.append("\r\n")
    return "".join(parts)


def _select_haystack(resp: dict, search_in: str) -> tuple[str, str]:
    """Returns (haystack, where) where ``where`` is the human-readable
    label used in diagnostics (``response headers``, ``response body``,
    ``response (headers+body)``)."""
    s = (search_in or "Body").lower()
    if s == "headers":
        return _build_header_haystack(resp), "response headers"
    if s == "body":
        return resp.get("body") or "", "response body"
    return (
        _build_header_haystack(resp) + (resp.get("body") or ""),
        "response (headers + body)",
    )


# ── Regex (LB/RB) validator ───────────────────────────────────────────

def _validate_regex_capture(var: dict, snapshot: dict) -> dict:
    save = var.get("save_args") or {}
    lb = _unescape_boundary(save.get("LB", ""))
    rb = _unescape_boundary(save.get("RB", ""))
    search_in = save.get("Search") or "Body"
    ord_str = save.get("Ord") or "1"
    try:
        ord_n = max(1, int(ord_str))
    except (TypeError, ValueError):
        ord_n = 1
    expected = var.get("value") or ""

    resp = snapshot.get("response") or {}
    haystack, where = _select_haystack(resp, search_in)
    if not haystack:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": (
                f"producer's {where} is empty — Stage 1 dropped the body "
                f"(filter, content-type rule, or 0-byte response). The "
                f"capture will fail at replay; pick a different producer "
                f"or restore the body via Stage 1's keep-list."
            ),
        }

    # An LB-or-RB-only pattern is legal in VuGen and useful when one
    # boundary is anchored to the start/end of the search region. We
    # require AT LEAST one to be non-empty.
    if not lb and not rb:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": "both LB and RB are empty — VuGen would reject this at compile time",
        }

    pattern = re.escape(lb) + r"(.*?)" + re.escape(rb)
    try:
        matches = re.findall(pattern, haystack, flags=re.DOTALL)
    except re.error as exc:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": f"regex compile error after escape: {exc}",
        }

    if not matches:
        suggestion = _suggest_lb_fix(haystack, lb, rb, expected, where)
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": (
                f"LB/RB did not match anywhere in the producer's {where}. "
                f"At replay this fires NotFound=ERROR and aborts the vuser."
            ),
            "suggested_fix": suggestion,
        }

    if ord_n - 1 >= len(matches):
        return {
            "verdict": "fail",
            "match_count": len(matches),
            "captured": None,
            "diagnostic": (
                f"Ord={ord_n} but only {len(matches)} match(es) found in "
                f"the {where}. Either lower Ord or tighten the boundaries."
            ),
        }

    captured = matches[ord_n - 1]
    if captured == expected:
        return {
            "verdict": "pass",
            "match_count": len(matches),
            "captured": captured,
        }

    # Captured something, but not the value we recorded. That's still
    # potentially fine at replay (the live token will differ from the
    # recording every time), BUT it could also mean the LB/RB picked
    # a stray match. If the recorded value DOES appear in the match
    # list at a different ordinal, suggest bumping Ord.
    suggested_ord = None
    if expected in matches:
        suggested_ord = matches.index(expected) + 1
    return {
        "verdict": "ambiguous",
        "match_count": len(matches),
        "captured": captured,
        "diagnostic": (
            f"pattern matched {len(matches)} time(s); Ord={ord_n} picks "
            f"`{_truncate(captured, 60)}` which differs from the recorded "
            f"value `{_truncate(expected, 60)}`. "
            + (f"Bump Ord to {suggested_ord} to pick the recorded value."
               if suggested_ord
               else "Tighten LB or RB so only the wanted match remains.")
        ),
        **({"suggested_ord": suggested_ord} if suggested_ord else {}),
    }


def _truncate(s: str, n: int) -> str:
    if not s:
        return ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _suggest_lb_fix(haystack: str, lb: str, rb: str,
                    expected: str, where: str) -> dict | None:
    """When the LB/RB doesn't match, try to find the recorded value in
    the haystack and propose a correction. Three common cases:

      • Value is present but the LB needs case-folding (``Authorization:``
        vs ``authorization:``).
      • Value is present but lives in a DIFFERENT header than we
        thought (``set-cookie`` instead of the request-side
        ``uxfauthorization``).
      • Value is present in the BODY but Search=Headers was set
        (or vice versa).
    """
    if not expected:
        return None
    pos = haystack.find(expected)
    if pos == -1:
        # Try case-insensitive — if THIS finds it, the LB/RB probably
        # need their casing fixed.
        ci_pos = haystack.lower().find(expected.lower())
        if ci_pos == -1:
            return None
        actual = haystack[ci_pos:ci_pos + len(expected)]
        return {
            "kind": "case_mismatch",
            "hint": (
                f"recorded value found case-insensitively in {where} as "
                f"`{actual}` — the LB/RB or the value itself differs in case"
            ),
        }
    # Found it — peel 16 chars on each side to suggest a fresh LB/RB.
    lb_window = haystack[max(0, pos - 24):pos]
    rb_window = haystack[pos + len(expected):pos + len(expected) + 24]
    return {
        "kind": "rebound",
        "hint": (
            f"recorded value found in {where}; surrounding context "
            f"`...{lb_window}` <VALUE> `{rb_window}...`. Consider "
            f"setting LB/RB from this context."
        ),
        "suggested_lb": lb_window[-12:] if len(lb_window) >= 12 else lb_window,
        "suggested_rb": rb_window[:12] if len(rb_window) >= 12 else rb_window,
    }


# ── JSON ($..key) validator ───────────────────────────────────────────

# Matches the only QueryString shape Stage 4 emits today: ``$..fieldName``
# (recursive descent looking for any property named ``fieldName``). Any
# more complex expression returns ``skipped`` until we add a proper
# JSONPath dependency.
_DOTDOT_RE = re.compile(r"^\s*\$\.\.([A-Za-z_][\w\-]*)\s*$")


def _walk_recursive_descent(obj: Any, key: str, out: list) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                out.append(v)
            _walk_recursive_descent(v, key, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_recursive_descent(v, key, out)


def _validate_json_capture(var: dict, snapshot: dict) -> dict:
    save = var.get("save_args") or {}
    qs = save.get("QueryString") or ""
    expected = var.get("value") or ""

    body = (snapshot.get("response") or {}).get("body") or ""
    if not body:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": "producer response body empty (Stage 1 dropped it).",
        }

    try:
        doc = json.loads(body)
    except (TypeError, ValueError) as exc:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": (
                f"producer body is not valid JSON ({exc.__class__.__name__}): "
                f"{exc}. ``web_reg_save_param_json`` will fail at replay. "
                "Switch to a regex (LB/RB) capture instead."
            ),
        }

    m = _DOTDOT_RE.match(qs)
    if not m:
        return {
            "verdict": "skipped",
            "diagnostic": (
                f"QueryString '{qs}' is more complex than $..<key>; only "
                "the simple recursive-descent shape is currently validated."
            ),
        }

    key = m.group(1)
    matches: list = []
    _walk_recursive_descent(doc, key, matches)
    if not matches:
        return {
            "verdict": "fail",
            "match_count": 0,
            "captured": None,
            "diagnostic": (
                f"$..{key} found no values in the producer body. The field "
                f"name may be wrong, or the value lives under a different key."
            ),
        }

    captured = matches[0]
    captured_str = "" if captured is None else str(captured)
    if captured_str == expected:
        return {
            "verdict": "pass",
            "match_count": len(matches),
            "captured": captured_str,
        }
    suggested_ord = None
    str_matches = [str(x) if x is not None else "" for x in matches]
    if expected in str_matches:
        suggested_ord = str_matches.index(expected) + 1
    return {
        "verdict": "ambiguous",
        "match_count": len(matches),
        "captured": captured_str,
        "diagnostic": (
            f"$..{key} matched {len(matches)} time(s); the first hit "
            f"`{_truncate(captured_str, 60)}` differs from the recorded "
            f"value `{_truncate(expected, 60)}`. "
            + (f"Add Ord={suggested_ord} to the save_args to lock onto "
               f"the recorded position."
               if suggested_ord
               else "Use a more specific JSONPath (e.g. $.cart.id instead "
                    "of $..id) to avoid sibling-key collisions.")
        ),
        **({"suggested_ord": suggested_ord} if suggested_ord else {}),
    }


# ── Public entry point ────────────────────────────────────────────────

def validate_captures(allowed_vars: dict,
                      snapshots: list[dict],
                      requests: list[dict] | None = None) -> dict:
    """Walk every var in ``allowed_vars["vars"]`` and simulate its
    save_param against the producer snapshot.

    ``requests`` is currently unused but kept in the signature for
    symmetry with future enhancements (e.g. validating that the
    ``Search=`` flag matches the producer's content-type).
    """
    snap_by_id: dict[str, dict] = {}
    for s in snapshots or []:
        sid = s.get("snapshot_id")
        if sid:
            snap_by_id[sid] = s

    results: list[dict] = []
    summary = {
        "total":      0,
        "pass":       0,
        "fail":       0,
        "ambiguous":  0,
        "skipped":    0,
    }

    for var in (allowed_vars or {}).get("vars") or []:
        name = var.get("name") or "<unnamed>"
        save_kind = (var.get("save_kind") or "regex").lower()
        src = var.get("source") or {}
        snap_id = src.get("snapshot_id")
        snap = snap_by_id.get(snap_id) if snap_id else None

        base = {
            "name":                  name,
            "save_kind":             save_kind,
            "expected":              var.get("value"),
            "producer_snapshot_id":  snap_id,
            "producer_request_idx":  src.get("request_index"),
            "save_args":             dict(var.get("save_args") or {}),
            "consumer_count":        len(var.get("consumers") or []),
        }

        if not snap:
            base.update({
                "verdict":     "skipped",
                "match_count": 0,
                "captured":    None,
                "diagnostic":  (
                    f"producer snapshot '{snap_id}' not on disk — Stage 1 "
                    f"dropped it or the recording lost the body. Skipping "
                    f"validation; the save_param may still work at replay "
                    f"if the live response shape matches the original."
                ),
            })
            results.append(base)
            summary["skipped"] += 1
            summary["total"] += 1
            continue

        if save_kind == "json":
            verdict_data = _validate_json_capture(var, snap)
        else:
            verdict_data = _validate_regex_capture(var, snap)

        base.update(verdict_data)
        results.append(base)
        v = base.get("verdict") or "fail"
        summary[v] = summary.get(v, 0) + 1
        summary["total"] += 1

    summary["healthy"] = (
        summary["pass"] + summary["skipped"] == summary["total"]
        and summary["fail"] == 0 and summary["ambiguous"] == 0
    )
    return {"results": results, "summary": summary}
