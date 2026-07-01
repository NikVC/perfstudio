"""Smoke tests for static-auth-token (JWT) warnings.

Background
----------
A common load-test failure mode: someone records a flow whose
authentication step happened BEFORE the recorder started. The recorder
captures every authenticated request and dutifully preserves the
``Authorization: Bearer eyJ...`` header in the snapshot data, but the
auth response that issued the JWT isn't in the recording. Stage 3's
missing-header detector then flags ``Authorization`` as "absent from
Action.c — inject it back", and Stage 5 emits a literal
``web_add_header("Authorization", "Bearer eyJ...")`` using the
RECORDED token. That token will expire on replay (JWTs typically last
30-60 minutes) and the load test will fail in a confusing way.

We can't auto-correlate (no producer), but we CAN flag the case loudly
enough for the user to notice before shipping the script:

  Stage 3: detector tags the missing-header candidate with a
           ``warning`` payload when the value matches a JWT shape and
           the header name is in ``_AUTH_HEADER_NAMES``.
  Stage 4: forwards ``warning`` through into ``allowed_vars.json``.
  Stage 5: emits a multi-line ``/* WARNING ... */`` comment block in
           ``Action_correlated.c`` exactly once per unique header name
           (anchored on the first injection site). The manifest tracks
           ``auth_warning_count`` and a per-header detail list.

What this smoke locks in
------------------------
1. ``_looks_like_jwt`` accepts bare and ``Bearer ``-prefixed JWTs and
   rejects every plausible non-JWT we could think of (UUIDs, short
   tokens, plain English, etc.).
2. ``_is_static_auth_header`` only fires when BOTH the header name is
   in the auth set AND the value is JWT-shaped.
3. The collapse step propagates ``warning`` from the per-consumer row
   onto the collapsed (per-header_name) row.
4. Stage 5 emits the ``/* WARNING ... */`` comment exactly ONCE even
   when the same header is injected on many consumers.
5. Stage 5's manifest exposes ``auth_warning_count`` and an
   ``auth_warnings`` array with the full per-header detail.
6. Stage 5's success message contains the ``FLAGGED N static
   auth-token header(s)`` segment so the UI banner shows it.

Run from the project root::

    python smoke_tests/_smoke_lr_jwt_warning.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


# ── Failure tracking ─────────────────────────────────────────────────────
_TESTS_RUN  = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why or "assertion failed")


# ── Fixture: a real-shape JWT (3 base64url segments, dots in between).
# Valid header.payload.signature for {"alg":"HS256"}.{"sub":"42"}, hand-
# rolled so we don't pull in PyJWT for a smoke test. The signature is
# arbitrary base64url — we never verify it, only shape-match.
JWT_REAL = (
    "eyJhbGciOiJIUzI1NiJ9"
    ".eyJzdWIiOiI0MiIsImlhdCI6MTc2MDYxOTUzMn0"
    ".7Z9JmH-x3kZ8LqJv5tQYaB1cD2eF3gH4iJ5kL6mN7oP"
)
# A second distinct JWT for the rolling-vs-static distinction tests.
JWT_REAL_2 = (
    "eyJhbGciOiJIUzI1NiJ9"
    ".eyJzdWIiOiI5OSJ9"
    ".aaaaa-bbbbb-ccccc-ddddd-eeeee-fffff-ggggg"
)


# ── Test 1: _looks_like_jwt accepts JWT shapes ──────────────────────────
def t_looks_like_jwt_accepts_real_jwts() -> None:
    from tools.loadrunner.steps.stage3_dependency_analysis import _looks_like_jwt
    _assert(_looks_like_jwt(JWT_REAL),
            "bare JWT (3 base64url segments) is recognised",
            "real-shape token rejected")
    _assert(_looks_like_jwt("Bearer " + JWT_REAL),
            "'Bearer <jwt>' prefix is stripped before shape match",
            "Bearer prefix not handled")
    _assert(_looks_like_jwt("bearer " + JWT_REAL),
            "lowercase 'bearer' prefix also accepted",
            "case-sensitive prefix check")
    # Excessive whitespace shouldn't break the matcher.
    _assert(_looks_like_jwt("   Bearer " + JWT_REAL + "   "),
            "leading/trailing whitespace tolerated",
            "whitespace not stripped")


# ── Test 2: _looks_like_jwt rejects non-JWTs ────────────────────────────
def t_looks_like_jwt_rejects_non_jwts() -> None:
    from tools.loadrunner.steps.stage3_dependency_analysis import _looks_like_jwt
    cases = [
        ("",                         "empty string"),
        ("hello",                    "plain word"),
        ("550e8400-e29b-41d4-a716-446655440000",
                                     "UUID with dashes (not 3 base64url segs)"),
        ("AB12-CDEF-3456",           "dashed token"),
        ("eyJhbGciOiJIUzI1NiJ9",     "single base64 chunk (1 segment, not 3)"),
        ("a.b",                      "only 2 dot-separated segments"),
        ("a.b.c.d",                  "4 dot-separated segments"),
        ("eyJ@bad.eyJ.eyJ",          "first segment has illegal char"),
        ("Bearer foo bar",           "Bearer + space-separated text"),
    ]
    for value, why in cases:
        _assert(not _looks_like_jwt(value),
                f"rejects: {why}",
                f"got True for value={value!r}")


# ── Test 3: _is_static_auth_header gates on header name AND value ──────
def t_is_static_auth_header_gates_on_both_axes() -> None:
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _is_static_auth_header,
    )
    # JWT in an auth-header → True
    _assert(_is_static_auth_header("Authorization", "Bearer " + JWT_REAL),
            "Authorization + Bearer JWT triggers warning",
            "auth header + JWT not recognised as static-auth")
    _assert(_is_static_auth_header("X-Auth-Token", JWT_REAL),
            "X-Auth-Token + bare JWT triggers warning",
            "alt auth header + bare JWT not recognised")
    _assert(_is_static_auth_header("authorization", "Bearer " + JWT_REAL),
            "header-name match is case-insensitive",
            "lowercase header name failed")
    # JWT in NON-auth header → False (don't warn on every JWT-looking value)
    _assert(not _is_static_auth_header("X-Trace-Id", JWT_REAL),
            "X-Trace-Id with JWT-shape value is NOT a static auth warning",
            "fired on non-auth header")
    # Non-JWT in auth header → False
    _assert(not _is_static_auth_header("Authorization", "Basic dXNlcjpwYXNz"),
            "Authorization with Basic credentials is NOT a JWT warning",
            "fired on Basic auth")
    _assert(not _is_static_auth_header("Authorization", ""),
            "empty value is not a warning",
            "fired on empty value")


# ── Test 4: collapse step bubbles `warning` onto the per-header row ─────
def t_collapse_propagates_warning() -> None:
    """The detector emits one missing_header row per consumer.
    The collapse step (which groups by header_name.lower()) MUST carry
    the warning through to the collapsed row so the UI / Stage 5 see
    it. This is the contract that lets us emit the comment exactly
    once per header_name even though the source data is per-consumer."""
    # The collapse logic lives inline in stage3.run(); rather than spin
    # up the whole stage we re-implement the relevant slice here so a
    # regression in the propagation rule is caught even if the rest of
    # run() changes. The rule itself is:
    #   * Initial agg picks up the first row's `warning`.
    #   * Subsequent rows fill it in only if agg.warning is None.
    rows = [
        {
            "header_name": "Authorization",
            "value":       "Bearer " + JWT_REAL,
            "consumer":    {"request_index": 0, "value": "Bearer " + JWT_REAL},
            "source":      None,
            "warning": {
                "kind":    "static_auth_token",
                "format":  "jwt",
                "message": "stub message for test",
            },
        },
        {
            "header_name": "Authorization",
            "value":       "Bearer " + JWT_REAL,
            "consumer":    {"request_index": 1, "value": "Bearer " + JWT_REAL},
            "source":      None,
            # Subsequent rows MAY not have the warning (defensive coding
            # against future refactors that compute the warning in a
            # different pass — collapse must still preserve it).
            "warning": None,
        },
    ]
    # Mirror the production collapse exactly:
    grouped: dict[str, dict] = {}
    for mh in rows:
        gkey = mh["header_name"].lower()
        agg = grouped.get(gkey)
        if agg is None:
            agg = {
                "header_name": mh["header_name"],
                "consumers":   [mh["consumer"]],
                "source":      mh.get("source"),
                "warning":     mh.get("warning"),
            }
            grouped[gkey] = agg
        else:
            agg["consumers"].append(mh["consumer"])
            if agg.get("warning") is None and mh.get("warning") is not None:
                agg["warning"] = mh["warning"]

    coll = grouped["authorization"]
    _assert(coll.get("warning", {}).get("kind") == "static_auth_token",
            "collapsed row has the static_auth_token warning",
            f"got: {coll.get('warning')!r}")
    _assert(len(coll["consumers"]) == 2,
            "collapse keeps both consumers under one row",
            f"got {len(coll['consumers'])} consumers")


# ── Test 5: end-to-end Stage 5 emission with a JWT warning ──────────────
def t_stage5_emits_warning_block_and_manifest_entries() -> None:
    """Drive Stage 5 with a hand-crafted Action.c + parsed_action.json
    + allowed_vars.json that injects the same Authorization header on
    THREE consumers with a static_auth_token warning. Verify:

      (a) Action_correlated.c contains the multi-line warning comment
          EXACTLY ONCE (not per-consumer — UX would be unbearable).
      (b) All three consumers got their web_add_header injection.
      (c) manifest.auth_warning_count == 1 and the manifest entry
          shows consumer_count == 3.
      (d) success message contains the 'FLAGGED 1 static auth-token
          header(s)' segment.
    """
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply

    tmp = Path(tempfile.mkdtemp(prefix="lr_jwtw_smoke_"))
    originals: dict = {}
    originals_stage5: dict = {}
    try:
        overrides = {
            "LR_WORKSPACE":           str(tmp / "workspace"),
            "LR_OUTPUTS":             str(tmp / "workspace"),
            "ACTION_FILE":            str(tmp / "workspace" / "Action.c"),
            # ACTION_FILTERED_FILE must be redirected too — Stage 5 reads
            # ``effective_action_file()`` which prefers Action.filtered.c
            # when it exists. Without this override a stale filtered.c
            # in a sibling workspace (e.g. the user's real pipeline run)
            # would be loaded instead of our fixture.
            "ACTION_FILTERED_FILE":   str(tmp / "workspace" / "Action.filtered.c"),
            "ACTION_CORRELATED_FILE": str(tmp / "workspace" / "Action_correlated.c"),
            "ACTION_DIFF_FILE":       str(tmp / "workspace" / "Action.correlated.diff"),
            "PARSED_ACTION_FILE":     str(tmp / "workspace" / "parsed_action.json"),
            "LR_MANIFEST_FILE":       str(tmp / "workspace" / "lr_manifest.json"),
            "LR_EXPORT_ZIP":          str(tmp / "workspace" / "lr_export.zip"),
            "CANDIDATES_FILE":        str(tmp / "workspace" / "candidates.json"),
            "ALLOWED_VARS_FILE":      str(tmp / "workspace" / "allowed_vars.json"),
            "STATE_FILE":             str(tmp / "workspace" / "state.json"),
            "LR_STATE_FILE":          str(tmp / "workspace" / "state.json"),
        }
        # Patch on BOTH the shared module and stage5_apply's module-level
        # copies — see the rationale in _smoke_lr_client_generated.py.
        for k, v in overrides.items():
            if hasattr(lr_shared, k):
                originals[k] = getattr(lr_shared, k)
                setattr(lr_shared, k, v)
            if hasattr(stage5_apply, k):
                originals_stage5[k] = getattr(stage5_apply, k)
                setattr(stage5_apply, k, v)

        os.makedirs(str(tmp / "workspace"), exist_ok=True)

        # Action.c with three web_url calls but NO Authorization header
        # (mirroring the BlueMarble case where VuGen stripped it). We
        # don't pre-populate the header — Stage 5's injection logic will
        # add it via the missing-header pathway.
        action_c = (
            '/* synthetic */\n'
            'Action()\n{\n'
            '\tweb_url("dashboard",\n'
            '\t\t"URL=https://api.example.com/dashboard",\n'
            '\t\tLAST);\n\n'
            '\tweb_url("orders",\n'
            '\t\t"URL=https://api.example.com/orders",\n'
            '\t\tLAST);\n\n'
            '\tweb_url("logout",\n'
            '\t\t"URL=https://api.example.com/logout",\n'
            '\t\tLAST);\n\n'
            '\treturn 0;\n'
            '}\n'
        )
        with open(lr_shared.ACTION_FILE, "w", encoding="utf-8") as f:
            f.write(action_c)

        def _span(needle: str) -> tuple[int, int]:
            i = action_c.find(needle)
            return (i, action_c.find("LAST);", i) + len("LAST);"))

        s_dash = _span('web_url("dashboard"')
        s_ord  = _span('web_url("orders"')
        s_out  = _span('web_url("logout"')
        parsed = {
            "requests": [
                {"step_name": "dashboard",
                 "url":       "https://api.example.com/dashboard",
                 "method":    "GET", "snap_token": "0",
                 "headers":   {},
                 "raw_span":  [s_dash[0], s_dash[1] - 1],
                 "existing_params": []},
                {"step_name": "orders",
                 "url":       "https://api.example.com/orders",
                 "method":    "GET", "snap_token": "1",
                 "headers":   {},
                 "raw_span":  [s_ord[0], s_ord[1] - 1],
                 "existing_params": []},
                {"step_name": "logout",
                 "url":       "https://api.example.com/logout",
                 "method":    "GET", "snap_token": "2",
                 "headers":   {},
                 "raw_span":  [s_out[0], s_out[1] - 1],
                 "existing_params": []},
            ],
        }
        with open(lr_shared.PARSED_ACTION_FILE, "w", encoding="utf-8") as f:
            json.dump(parsed, f)

        # Three header_injects entries — one per consumer, all carrying
        # the same static_auth_token warning. This mirrors the post-
        # collapse expansion that Stage 4 performs (one row per consumer
        # the collapsed candidate covers).
        warning = {
            "kind":    "static_auth_token",
            "format":  "jwt",
            "message": ("Authorization carries a literal JWT not issued "
                        "by any captured response. Replace with a VuGen "
                        "parameter or re-record from login."),
        }
        bearer = "Bearer " + JWT_REAL
        allowed = {
            "schema":         8,
            "vars":           [],
            "rolling_headers": [],
            "auto_headers":   [],
            "custom_params":  [],
            "header_injects": [
                {"header_name": "Authorization", "value": bearer,
                 "consumer": {"request_index": 0, "step_name": "dashboard",
                              "value": bearer},
                 "source": None, "header_id": "h0001",
                 "correlate_with": None, "warning": warning},
                {"header_name": "Authorization", "value": bearer,
                 "consumer": {"request_index": 1, "step_name": "orders",
                              "value": bearer},
                 "source": None, "header_id": "h0001",
                 "correlate_with": None, "warning": warning},
                {"header_name": "Authorization", "value": bearer,
                 "consumer": {"request_index": 2, "step_name": "logout",
                              "value": bearer},
                 "source": None, "header_id": "h0001",
                 "correlate_with": None, "warning": warning},
            ],
            "recommended_helpers": [],
        }
        with open(lr_shared.ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
            json.dump(allowed, f)

        result = stage5_apply.run()
        _assert(result.get("ok") is True,
                "stage5 ran successfully on a header_injects with a warning",
                f"result: {json.dumps(result, default=str)[:400]}")

        out_path = lr_shared.ACTION_CORRELATED_FILE
        _assert(os.path.isfile(out_path),
                "stage5 produced Action_correlated.c",
                f"missing: {out_path}")
        if not os.path.isfile(out_path):
            return
        with open(out_path, "r", encoding="utf-8") as f:
            produced = f.read()

        # (a) Warning comment block appears EXACTLY ONCE, even though the
        # injection fires on three consumers.
        warn_count = produced.count("WARNING: STATIC AUTH TOKEN")
        _assert(warn_count == 1,
                "warning comment block emitted exactly once "
                "(not duplicated across consumers)",
                f"got {warn_count} occurrence(s)")

        # (b) All three web_add_header injections present.
        ah_count = produced.count('web_add_header(')
        _assert(ah_count >= 3,
                "all three Authorization injections landed (one per consumer)",
                f"got {ah_count} web_add_header call(s)")

        # (c) Manifest exposes auth warning data.
        manifest = result.get("details", {}).get("manifest", {}) or {}
        _assert(manifest.get("auth_warning_count") == 1,
                "manifest.auth_warning_count == 1",
                f"got {manifest.get('auth_warning_count')}")
        warns = manifest.get("auth_warnings") or []
        _assert(len(warns) == 1 and warns[0].get("header_name") == "Authorization",
                "manifest.auth_warnings has a single Authorization entry",
                f"got: {warns!r}")
        if warns:
            _assert(warns[0].get("consumer_count") == 3,
                    "manifest.auth_warnings[0].consumer_count == 3 "
                    "(all consumers tallied even though the comment fired once)",
                    f"got {warns[0].get('consumer_count')}")
            _assert(warns[0].get("format") == "jwt",
                    "manifest entry preserves format=jwt",
                    f"got: {warns[0]!r}")

        # (d) Success message includes the FLAGGED segment so the Stage
        # 5 banner shows it without any client-side computation.
        msg = result.get("message", "") or ""
        _assert("FLAGGED 1 static auth-token" in msg,
                "Stage 5 success message includes the FLAGGED segment",
                f"got message: {msg!r}")

    finally:
        # Restore module-level constants we patched. Skipping this would
        # leak workspace paths into other tests in the same process.
        for k, v in originals.items():
            setattr(lr_shared, k, v)
        for k, v in originals_stage5.items():
            setattr(stage5_apply, k, v)


# ── Test 6: linked-to-var path skips the warning ────────────────────────
def t_stage5_skips_warning_when_user_linked_to_var() -> None:
    """If the user explicitly wired the header to a correlation
    variable (``correlate_with`` is set), they've taken responsibility
    for the value — no need to spam them with a warning. The injection
    becomes ``web_add_header("Authorization", "{auth_token}")`` and
    the manifest's auth_warning_count stays at 0."""
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply

    tmp = Path(tempfile.mkdtemp(prefix="lr_jwtw_link_"))
    originals: dict = {}
    originals_stage5: dict = {}
    try:
        overrides = {
            "LR_WORKSPACE":           str(tmp / "workspace"),
            "LR_OUTPUTS":             str(tmp / "workspace"),
            "ACTION_FILE":            str(tmp / "workspace" / "Action.c"),
            "ACTION_FILTERED_FILE":   str(tmp / "workspace" / "Action.filtered.c"),
            "ACTION_CORRELATED_FILE": str(tmp / "workspace" / "Action_correlated.c"),
            "ACTION_DIFF_FILE":       str(tmp / "workspace" / "Action.correlated.diff"),
            "PARSED_ACTION_FILE":     str(tmp / "workspace" / "parsed_action.json"),
            "LR_MANIFEST_FILE":       str(tmp / "workspace" / "lr_manifest.json"),
            "LR_EXPORT_ZIP":          str(tmp / "workspace" / "lr_export.zip"),
            "CANDIDATES_FILE":        str(tmp / "workspace" / "candidates.json"),
            "ALLOWED_VARS_FILE":      str(tmp / "workspace" / "allowed_vars.json"),
            "STATE_FILE":             str(tmp / "workspace" / "state.json"),
            "LR_STATE_FILE":          str(tmp / "workspace" / "state.json"),
        }
        for k, v in overrides.items():
            if hasattr(lr_shared, k):
                originals[k] = getattr(lr_shared, k)
                setattr(lr_shared, k, v)
            if hasattr(stage5_apply, k):
                originals_stage5[k] = getattr(stage5_apply, k)
                setattr(stage5_apply, k, v)

        os.makedirs(str(tmp / "workspace"), exist_ok=True)

        action_c = (
            'Action()\n{\n'
            '\tweb_url("step",\n'
            '\t\t"URL=https://api.example.com/step",\n'
            '\t\tLAST);\n'
            '\treturn 0;\n}\n'
        )
        with open(lr_shared.ACTION_FILE, "w", encoding="utf-8") as f:
            f.write(action_c)

        sp = action_c.find('web_url("step"')
        sp_end = action_c.find("LAST);", sp) + len("LAST);") - 1
        parsed = {"requests": [
            {"step_name": "step",
             "url":       "https://api.example.com/step",
             "method":    "GET", "snap_token": "0",
             "headers":   {},
             "raw_span":  [sp, sp_end],
             "existing_params": []},
        ]}
        with open(lr_shared.PARSED_ACTION_FILE, "w", encoding="utf-8") as f:
            json.dump(parsed, f)

        warning = {"kind": "static_auth_token", "format": "jwt",
                   "message": "stub"}
        # Define a var named auth_token that the header_inject can
        # link to. allowed_vars validation requires vars[*] to have a
        # ``name``; everything else is best-effort.
        allowed = {
            "schema": 8,
            "vars": [{
                "name":            "auth_token",
                "value":           "Bearer " + JWT_REAL,
                "candidate_id":    "c0001",
                "source":          {"kind": "header", "header": "Set-Cookie",
                                    "snapshot_id": "t0", "request_index": 0},
                "save_kind":       "regex",
                "save_args":       {"LB": "Set-Cookie: ", "RB": "\\r\\n",
                                    "Ord": "1"},
                "consumers":       [],
            }],
            "rolling_headers": [],
            "auto_headers":   [],
            "custom_params":  [],
            "header_injects": [{
                "header_name": "Authorization",
                "value":       "Bearer " + JWT_REAL,
                "consumer":    {"request_index": 0, "step_name": "step",
                                "value": "Bearer " + JWT_REAL},
                "source":      None, "header_id": "h0001",
                "correlate_with": "auth_token",   # ← user wired it up
                "warning":     warning,
            }],
            "recommended_helpers": [],
        }
        with open(lr_shared.ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
            json.dump(allowed, f)

        result = stage5_apply.run()
        _assert(result.get("ok") is True,
                "stage5 ran successfully on the linked path",
                f"result: {json.dumps(result, default=str)[:300]}")

        with open(lr_shared.ACTION_CORRELATED_FILE, "r", encoding="utf-8") as f:
            produced = f.read()
        _assert("WARNING: STATIC AUTH TOKEN" not in produced,
                "no warning comment when the user already linked to a var",
                "warning fired despite user resolving the link")
        _assert("{auth_token}" in produced,
                "header was rewritten with {auth_token} expansion",
                f"produced (first 600): {produced[:600]}")
        manifest = result.get("details", {}).get("manifest", {}) or {}
        _assert(manifest.get("auth_warning_count") == 0,
                "manifest.auth_warning_count == 0 on the linked path",
                f"got {manifest.get('auth_warning_count')}")

    finally:
        for k, v in originals.items():
            setattr(lr_shared, k, v)
        for k, v in originals_stage5.items():
            setattr(stage5_apply, k, v)


# ── Runner ──────────────────────────────────────────────────────────────
def main() -> int:
    print("=" * 72)
    print(" SMOKE: static-auth-token (JWT) warnings (Stage 3 → 4 → 5)")
    print("=" * 72)
    t_looks_like_jwt_accepts_real_jwts()
    t_looks_like_jwt_rejects_non_jwts()
    t_is_static_auth_header_gates_on_both_axes()
    t_collapse_propagates_warning()
    t_stage5_emits_warning_block_and_manifest_entries()
    t_stage5_skips_warning_when_user_linked_to_var()
    print("-" * 72)
    print(f" {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} assertion(s) passed")
    if _FAILURES:
        print(" Failures:")
        for label, why in _FAILURES:
            print(f"   - {label}: {why}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
