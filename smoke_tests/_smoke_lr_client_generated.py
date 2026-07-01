"""Smoke tests for client-generated correlation (Case 5).

Background
----------
Apps that mint their own session/transaction IDs client-side
(BlueMarble's Context-Id, anti-fraud device fingerprints,
idempotency tokens generated in the browser, …) need a fresh value
PER VUSER / PER ITERATION at replay time — NOT the literal value
the recording captured. This is the dual of rolling-header
correlation: rolling = server-issued, client-generated = client-issued.

Detection rule (intentionally narrow):
  * Value matches ``^[a-f0-9]{32}$`` (32-char lowercase hex).
  * Value appears in at least one Action.c REQUEST header.
  * Value does NOT appear in ANY response (header or body) of ANY
    snapshot. If it does, the rolling-header detector handles it.

Stage 5 emits, for each accepted candidate:
  * One ``static char* perfstudio_random_hex32(...)`` helper at the
    bottom of Action.c (deduped across params using the same generator).
  * One ``lr_save_string(<helper>(buf), "<paramName>")`` line at the
    top of ``Action()`` (per-iteration scope).
  * Replace EVERY ``web_add_header("<header>", "<recorded literal>")``
    with ``web_add_header("<header>", "{<paramName>}")``.

What this smoke locks in
------------------------
1. Stage 3 detector emits one candidate per (header_name, distinct
   value) when the value matches hex32 and is not echoed by any
   response.
2. Multiple distinct values under the same header name get
   numbered ordinals (``context_id_1``, ``context_id_2``).
3. Detector defers to rolling when the same value appears in any
   response.
4. Detector ignores values that don't match the hex32 pattern.
5. Stage 5 emits the prelude + helper + literal substitutions
   correctly when Stage 4 forwards a ``custom_params`` block.

Run from the project root::

    python smoke_tests/_smoke_lr_client_generated.py
"""

from __future__ import annotations

import json
import os
import shutil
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


# ── Fixture builders ─────────────────────────────────────────────────────
# Two real-shape synthetic 32-char hex values. Production Context-Id /
# device-fingerprint headers tend to use lowercase UUID-without-dashes
# format; both fixtures match that exactly.
HEX_LAUNCH = "f9fbe3b94eeb4a43a1c8a89da05631a7"
HEX_LOGIN  = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def _snap(order: int, snapshot_id: str, *,
          req_url: str, req_method: str = "GET",
          req_headers: dict | None = None,
          resp_headers: dict | None = None,
          resp_body: str = "",
          source_file: str | None = None) -> dict:
    return {
        "order":         order,
        "snapshot_id":   snapshot_id,
        "source_file":   source_file or f"t{order}.inf",
        "kept_body":     True,
        "request": {
            "url":     req_url,
            "method":  req_method,
            "headers": req_headers or {},
        },
        "response": {
            "status":  200,
            "headers": resp_headers or {},
            "body":    resp_body,
        },
    }


def _req(url: str, *, snap_token: str, step_name: str,
         method: str = "GET", headers: dict | None = None) -> dict:
    return {
        "step_name":  step_name,
        "url":        url,
        "method":     method,
        "snap_token": snap_token,
        "headers":    headers or {},
        "existing_params": [],
        "span_start": 0,
        "span_end":   1,
    }


# ── Test 1: detector emits one candidate per distinct hex32 value ───────

def t_detector_emits_two_candidates_for_two_distinct_hex32_values() -> None:
    """The BlueMarble pattern: two requests with the SAME header name
    (``Context-Id``) but DIFFERENT 32-char hex values — one for the
    launch session, one for the post-login session. Stage 3 must emit
    TWO client-generated candidates with sequential ordinals
    (context_id_1 for the launch value, context_id_2 for the login
    value)."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_client_generated_candidates,
    )

    snapshots = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://bluemarble.example.com/launch",
              req_method="GET",
              req_headers={"Context-Id": HEX_LAUNCH},
              resp_headers={"Content-Type": "text/html"},
              resp_body="<html>welcome</html>"),
        _snap(order=1, snapshot_id="t1",
              req_url="https://bluemarble.example.com/login",
              req_method="POST",
              req_headers={"Context-Id": HEX_LAUNCH},
              resp_headers={"Content-Type": "application/json"},
              resp_body='{"ok": true}'),
        _snap(order=2, snapshot_id="t2",
              req_url="https://bluemarble.example.com/dashboard",
              req_method="GET",
              req_headers={"Context-Id": HEX_LOGIN},
              resp_headers={"Content-Type": "application/json"},
              resp_body='{"data": []}'),
    ]
    requests = [
        _req("https://bluemarble.example.com/launch",
             snap_token="0", step_name="launch", method="GET",
             headers={"Context-Id": HEX_LAUNCH}),
        _req("https://bluemarble.example.com/login",
             snap_token="1", step_name="login", method="POST",
             headers={"Context-Id": HEX_LAUNCH}),
        _req("https://bluemarble.example.com/dashboard",
             snap_token="2", step_name="dashboard", method="GET",
             headers={"Context-Id": HEX_LOGIN}),
    ]
    snap_order_to_parsed_idx = {0: 0, 1: 1, 2: 2}

    # No rolling chains — those are detected on a separate pass.
    cands = _detect_client_generated_candidates(
        snapshots, requests, snap_order_to_parsed_idx, rolling_headers=[],
    )

    _assert(len(cands) == 2,
            "two distinct hex32 values → two client-generated candidates",
            f"got {len(cands)} candidate(s); names="
            f"{[c.get('suggested_name') for c in cands]!r}")

    # Both candidates should be Context-Id, with ordinals 1 and 2.
    if len(cands) >= 2:
        names = sorted(c.get("suggested_name") for c in cands)
        _assert(names == ["context_id_1", "context_id_2"],
                "candidates auto-named context_id_1 and context_id_2",
                f"got {names!r}")
        # Each candidate should carry the correct value and the right
        # consumer count.
        by_name = {c["suggested_name"]: c for c in cands}
        c1 = by_name.get("context_id_1")
        c2 = by_name.get("context_id_2")
        if c1 and c2:
            _assert(c1["value"] == HEX_LAUNCH,
                    "context_id_1.value == launch hex (first-seen value)",
                    f"got {c1['value']!r}")
            _assert(c1["consumer_count"] == 2,
                    "context_id_1 covers the 2 launch+login requests",
                    f"got {c1['consumer_count']}")
            _assert(c2["value"] == HEX_LOGIN,
                    "context_id_2.value == login hex",
                    f"got {c2['value']!r}")
            _assert(c2["consumer_count"] == 1,
                    "context_id_2 covers the 1 dashboard request",
                    f"got {c2['consumer_count']}")
        # Generator must be random_hex_32 — Stage 5 looks this up in
        # _GENERATOR_REGISTRY when emitting the C helper. A typo here
        # would crash the whole rewrite.
        for c in cands:
            _assert(c.get("generator") == "random_hex_32",
                    f"{c.get('suggested_name')} generator == random_hex_32",
                    f"got {c.get('generator')!r}")
            _assert(c.get("scope") == "per_iteration",
                    f"{c.get('suggested_name')} scope == per_iteration",
                    f"got {c.get('scope')!r}")


# ── Test 2: defer to rolling when value appears in a response ───────────

def t_detector_defers_to_rolling_when_value_seen_in_response() -> None:
    """If the SAME 32-char hex value appears in any response (header or
    body) of any snapshot, it's server-issued — the rolling-header
    detector owns it. Stage 3 must NOT emit a client-generated
    candidate for that value, otherwise the UI would show two
    competing offers (rolling chain vs client-generated)."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_client_generated_candidates,
    )

    snapshots = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/login",
              req_method="POST",
              req_headers={"Content-Type": "application/json"},
              # The hex value is RETURNED by the server here.
              resp_headers={"Context-Id": HEX_LAUNCH,
                            "Content-Type": "application/json"},
              resp_body='{"ok": true}'),
        _snap(order=1, snapshot_id="t1",
              req_url="https://api.example.com/data",
              req_method="GET",
              # ...and then SENT BACK by the client on the next request.
              # Classic rolling pattern.
              req_headers={"Context-Id": HEX_LAUNCH},
              resp_headers={"Content-Type": "application/json"},
              resp_body='{"data": []}'),
    ]
    requests = [
        _req("https://api.example.com/login",
             snap_token="0", step_name="login", method="POST",
             headers={"Content-Type": "application/json"}),
        _req("https://api.example.com/data",
             snap_token="1", step_name="data", method="GET",
             headers={"Context-Id": HEX_LAUNCH}),
    ]
    snap_order_to_parsed_idx = {0: 0, 1: 1}

    cands = _detect_client_generated_candidates(
        snapshots, requests, snap_order_to_parsed_idx, rolling_headers=[],
    )
    _assert(len(cands) == 0,
            "value seen in response → no client-generated candidate emitted",
            f"got {len(cands)} candidate(s): "
            f"{[c.get('suggested_name') for c in cands]!r}")


# ── Test 3: ignore values that don't match the hex32 pattern ────────────

def t_detector_ignores_non_hex32_values() -> None:
    """The detector's whole purpose is to catch CLIENT-MINTED
    synthetic IDs. Static config strings, base64 blobs, JWTs, short
    tokens — none of those should trip the detector. The pattern
    ``^[a-f0-9]{32}$`` is intentionally narrow."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_client_generated_candidates,
    )

    snapshots = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/whatever",
              req_method="GET",
              req_headers={
                  # Various non-hex32 patterns the detector must skip:
                  "X-App-Version":  "1.2.3",
                  "X-Trace-Id":     "trace-12345",
                  "X-Static-Token": "ABCDEFGHIJKLMNOP",          # uppercase, too short
                  "X-Bearer":       "Bearer abc.def.ghi",
                  "X-Hex16":        "f9fbe3b94eeb4a43",          # only 16 chars
                  "X-Hex64":        HEX_LAUNCH + HEX_LOGIN,      # 64 chars
                  "X-Mixed-Case":   "F9FBe3b94EEB4A43A1C8A89dA05631A7",
              },
              resp_headers={},
              resp_body=""),
    ]
    requests = [
        _req("https://api.example.com/whatever",
             snap_token="0", step_name="whatever", method="GET",
             headers={
                 "X-App-Version":  "1.2.3",
                 "X-Trace-Id":     "trace-12345",
                 "X-Static-Token": "ABCDEFGHIJKLMNOP",
                 "X-Bearer":       "Bearer abc.def.ghi",
                 "X-Hex16":        "f9fbe3b94eeb4a43",
                 "X-Hex64":        HEX_LAUNCH + HEX_LOGIN,
                 "X-Mixed-Case":   "F9FBe3b94EEB4A43A1C8A89dA05631A7",
             }),
    ]
    snap_order_to_parsed_idx = {0: 0}

    cands = _detect_client_generated_candidates(
        snapshots, requests, snap_order_to_parsed_idx, rolling_headers=[],
    )
    _assert(len(cands) == 0,
            "no candidates emitted for non-hex32 values",
            f"got {len(cands)} candidate(s): "
            f"{[(c.get('header_name'), c.get('value')) for c in cands]!r}")


# ── Test 4: Stage 5 emits helper, prelude, and literal substitutions ────

def t_stage5_emits_helper_prelude_and_substitutions() -> None:
    """End-to-end (Stage 5 only) test: feed Stage 5 a hand-crafted
    Action.c + allowed_vars.json with one client-generated param, run
    Stage 5, and verify the produced Action_correlated.c contains all
    three things:

      (a) the C helper function definition,
      (b) the per-iteration ``lr_save_string`` line in Action(),
      (c) the literal ``"<recorded value>"`` replaced by
          ``"{<paramName>}"`` inside ``web_add_header``.
    """
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply

    tmp = Path(tempfile.mkdtemp(prefix="lr_cgp_smoke_"))
    originals: dict = {}
    originals_stage5: dict = {}
    try:
        overrides = {
            "LR_WORKSPACE":           str(tmp / "workspace"),
            "LR_OUTPUTS":             str(tmp / "workspace"),
            "ACTION_FILE":            str(tmp / "workspace" / "Action.c"),
            # ACTION_FILTERED_FILE must be redirected — Stage 5 reads
            # ``effective_action_file()`` which prefers Action.filtered.c
            # if it exists. Without this override, a sibling workspace
            # with a populated ``Action.filtered.c`` (e.g. the user's
            # real pipeline run) overrides our synthetic fixture and
            # makes the literal-replacement assertions fail.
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
        # Patch BOTH the shared module (so functions that look up the
        # constants via globals in shared.py — e.g. effective_action_file
        # — see the new paths) AND the stage5_apply module's already-
        # bound copies (which were captured by ``from ..shared import``
        # at the original import time). The latter is the critical one
        # for stage5_apply.run() — we can't re-import it cleanly
        # because tools/loadrunner/steps/__init__.py eagerly imports
        # all stages, so the parent package retains a reference to the
        # original stage5_apply module even after popping it from
        # sys.modules.
        for k, v in overrides.items():
            if hasattr(lr_shared, k):
                originals[k] = getattr(lr_shared, k)
                setattr(lr_shared, k, v)
            if hasattr(stage5_apply, k):
                originals_stage5[k] = getattr(stage5_apply, k)
                setattr(stage5_apply, k, v)

        os.makedirs(str(tmp / "workspace"), exist_ok=True)

        # Synthetic Action.c with two web_add_header("Context-Id",
        # "<recorded literal>") calls + the matching web_url calls.
        # Stage 5 is supposed to:
        #   * replace HEX_LAUNCH literal with {context_id_1},
        #   * replace HEX_LOGIN literal with {context_id_2},
        #   * insert the prelude + lr_save_string lines at the top of
        #     Action(),
        #   * append the helper function at the end of the file.
        action_c = (
            '/* synthetic */\n'
            'Action()\n{\n'
            f'\tweb_add_header("Context-Id", "{HEX_LAUNCH}");\n'
            '\tweb_url("launch",\n'
            '\t\t"URL=https://bluemarble.example.com/launch",\n'
            '\t\tLAST);\n\n'
            f'\tweb_add_header("Context-Id", "{HEX_LOGIN}");\n'
            '\tweb_url("dashboard",\n'
            '\t\t"URL=https://bluemarble.example.com/dashboard",\n'
            '\t\tLAST);\n\n'
            '\treturn 0;\n'
            '}\n'
        )
        with open(lr_shared.ACTION_FILE, "w", encoding="utf-8") as f:
            f.write(action_c)

        parsed = {
            "requests": [
                {
                    "step_name":    "launch",
                    "url":          "https://bluemarble.example.com/launch",
                    "method":       "GET",
                    "snap_token":   "0",
                    "headers":      {"Context-Id": HEX_LAUNCH},
                    "span_start":   action_c.find('web_url("launch"'),
                    "span_end":     action_c.find("LAST);", action_c.find('web_url("launch"')) + len("LAST);"),
                    "existing_params": [],
                },
                {
                    "step_name":    "dashboard",
                    "url":          "https://bluemarble.example.com/dashboard",
                    "method":       "GET",
                    "snap_token":   "1",
                    "headers":      {"Context-Id": HEX_LOGIN},
                    "span_start":   action_c.find('web_url("dashboard"'),
                    "span_end":     action_c.find("LAST);", action_c.find('web_url("dashboard"')) + len("LAST);"),
                    "existing_params": [],
                },
            ],
        }
        with open(lr_shared.PARSED_ACTION_FILE, "w", encoding="utf-8") as f:
            json.dump(parsed, f)

        # allowed_vars.json: TWO custom_params, no other selections.
        # Schema_version 7 is what Stage 5 expects for the new payload.
        allowed = {
            "schema":         7,
            "vars":           [],
            "header_injects": [],
            "rolling_headers": [],
            "auto_headers":   [],
            "custom_params": [
                {
                    "client_generated_id": "g0001",
                    "name":         "context_id_1",
                    "header_name":  "Context-Id",
                    "generator":    "random_hex_32",
                    "scope":        "per_iteration",
                    "values":       [HEX_LAUNCH],
                    "consumers":    [
                        {"request_index": 0, "step_name": "launch"},
                    ],
                },
                {
                    "client_generated_id": "g0002",
                    "name":         "context_id_2",
                    "header_name":  "Context-Id",
                    "generator":    "random_hex_32",
                    "scope":        "per_iteration",
                    "values":       [HEX_LOGIN],
                    "consumers":    [
                        {"request_index": 1, "step_name": "dashboard"},
                    ],
                },
            ],
            "recommended_helpers": [],
        }
        with open(lr_shared.ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
            json.dump(allowed, f)

        result = stage5_apply.run()

        _assert(result.get("ok") is True,
                "stage5 ran successfully on a custom_params-only allowed_vars",
                f"result: {json.dumps(result, default=str)[:400]}")

        # Read the produced Action_correlated.c and assert on its shape.
        out_path = lr_shared.ACTION_CORRELATED_FILE
        _assert(os.path.isfile(out_path),
                "stage5 produced Action_correlated.c",
                f"missing: {out_path}")
        if not os.path.isfile(out_path):
            return

        with open(out_path, "r", encoding="utf-8") as f:
            produced = f.read()

        # (a) helper function present
        _assert("perfstudio_random_hex32" in produced,
                "produced Action_correlated.c contains the random_hex_32 helper",
                f"first 600 chars:\n{produced[:600]}")
        _assert("static char* perfstudio_random_hex32" in produced
                or "static char *perfstudio_random_hex32" in produced,
                "helper is declared static (private to Action.c TU)",
                "helper present but not static — may collide with vuser_init.c "
                "in multi-action scripts")
        _assert("for (i = 0; i < 32; i++)" in produced,
                "helper body emits 32 hex chars",
                "loop boundary changed unexpectedly")
        _assert("HEX[rand() % 16]" in produced,
                "helper uses rand() %% 16 against the lookup table",
                "core RNG line missing")

        # (b) per-iteration lr_save_string lines present
        _assert('lr_save_string(perfstudio_random_hex32(' in produced,
                "lr_save_string + helper call emitted",
                "save line missing")
        _assert('"context_id_1"' in produced and '"context_id_2"' in produced,
                "both param names appear in lr_save_string calls",
                "missing context_id_1 / context_id_2")
        # Buffer declarations
        _assert("context_id_1_buf[33]" in produced
                and "context_id_2_buf[33]" in produced,
                "33-byte buffers declared per param (32 hex + NUL)",
                "buffer size or naming changed unexpectedly")

        # (c) literal substitutions: the recorded values must be GONE
        # from web_add_header calls and replaced with {paramName}.
        # We don't enforce removal from the helper body comment etc. —
        # so we restrict the assertion to web_add_header(...) calls.
        import re as _re
        WAH = _re.compile(
            r'web_add_header\s*\(\s*"((?:[^"\\]|\\.)*)"\s*,'
            r'\s*"((?:[^"\\]|\\.)*)"\s*\)\s*;',
            _re.IGNORECASE | _re.DOTALL,
        )
        ctx_calls = [
            (m.group(1), m.group(2))
            for m in WAH.finditer(produced)
            if (m.group(1) or "").strip().lower() == "context-id"
        ]
        _assert(len(ctx_calls) >= 2,
                "produced script still has 2 Context-Id web_add_header calls",
                f"got {len(ctx_calls)} call(s)")
        bad_literals = [v for _h, v in ctx_calls if v in (HEX_LAUNCH, HEX_LOGIN)]
        _assert(not bad_literals,
                "no recorded literal hex value remains inside Context-Id headers",
                f"residual literals: {bad_literals!r}")
        param_values = [v for _h, v in ctx_calls if v.startswith("{") and v.endswith("}")]
        _assert(len(param_values) == 2,
                "both Context-Id headers now use {paramName} expansion",
                f"got {param_values!r}")
        _assert("{context_id_1}" in param_values
                and "{context_id_2}" in param_values,
                "the right param name landed on each header",
                f"got {param_values!r}")

        # Manifest assertions — exposed via result["details"]["manifest"].
        details = result.get("details", {}) if isinstance(result, dict) else {}
        manifest = details.get("manifest") or {}
        _assert(manifest.get("custom_param_count") == 2,
                "manifest.custom_param_count == 2",
                f"got {manifest.get('custom_param_count')!r}")
        _assert(manifest.get("custom_param_replacements") == 2,
                "manifest.custom_param_replacements == 2",
                f"got {manifest.get('custom_param_replacements')!r}")
        helpers_used = manifest.get("custom_param_helpers") or []
        _assert(helpers_used == ["random_hex_32"],
                "manifest.custom_param_helpers == ['random_hex_32']",
                f"got {helpers_used!r}")

    finally:
        try:
            from tools.loadrunner import shared as _lr_shared
            for k, v in originals.items():
                setattr(_lr_shared, k, v)
            for k, v in originals_stage5.items():
                setattr(stage5_apply, k, v)
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


# ── Test 5: helper is deduped across multiple params with same generator ─

def t_stage5_helper_emitted_only_once_for_shared_generator() -> None:
    """Two custom_params using the SAME generator (random_hex_32) must
    produce ONE copy of the helper function — not two — to avoid C
    redefinition errors at compile time. ``custom_param_helpers`` in
    the manifest must list each generator only once."""
    from tools.loadrunner.steps.stage5_apply import (
        _build_custom_param_helpers, _build_custom_param_prelude,
    )

    params = [
        {"name": "context_id_1", "generator": "random_hex_32", "header_name": "Context-Id"},
        {"name": "context_id_2", "generator": "random_hex_32", "header_name": "Context-Id"},
        {"name": "device_id",    "generator": "random_hex_32", "header_name": "X-Device-Id"},
    ]
    snippet, used = _build_custom_param_prelude(params)
    _assert(used == ["random_hex_32"],
            "prelude reports random_hex_32 only once across 3 params",
            f"got {used!r}")
    helpers_src = _build_custom_param_helpers(used)
    n_definitions = helpers_src.count("static char* perfstudio_random_hex32") \
                    + helpers_src.count("static char *perfstudio_random_hex32")
    _assert(n_definitions == 1,
            "helper function defined exactly once across 3 params",
            f"got {n_definitions} definition(s)")
    # Buffer declarations and save lines must still appear once per
    # NAME (so 3 of each in the prelude).
    _assert(snippet.count("lr_save_string(") == 3,
            "prelude has 3 lr_save_string lines (one per param)",
            f"got {snippet.count('lr_save_string(')}")
    _assert(snippet.count("[33]") == 3,
            "prelude has 3 33-byte buffer declarations",
            f"got {snippet.count('[33]')}")


# ── Test 6: echo case — value appears in SAME-snapshot response ────────

def t_detector_emits_candidate_when_value_only_echoed_in_same_or_later_snapshot() -> None:
    """The BlueMarble t8 case the user hit in production:

        t8 request : Context-Id: 2d0750318fa54021954d3349f1d303bd
        t8 response: Context-Id: 2d0750318fa54021954d3349f1d303bd

    The client mints the value; the server reflects it back in the
    SAME transaction for tracing. This is NOT a server-issued
    rolling chain — the request goes out FIRST. Pre-fix, the
    "any response presence ⇒ skip" rule silently dropped the value
    and the user saw the literal injected as a missing-header
    constant. Fix: skip only when a response with snapshot_order
    STRICTLY less than the earliest request_order contains the
    value."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_client_generated_candidates,
    )

    ECHO_VALUE = "2d0750318fa54021954d3349f1d303bd"

    snapshots = [
        # Earlier transactions: server NEVER produces ECHO_VALUE.
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/init",
              req_method="GET",
              req_headers={},
              resp_headers={"Content-Type": "application/json"},
              resp_body='{"ok": true}'),
        # The "echo" transaction: client sends ECHO_VALUE; server
        # reflects it in the SAME snapshot's response.
        _snap(order=8, snapshot_id="t8",
              req_url="https://api.example.com/checkout",
              req_method="POST",
              req_headers={"Context-Id": ECHO_VALUE,
                           "Content-Type": "application/json"},
              resp_headers={"Context-Id": ECHO_VALUE,
                            "Content-Type": "application/json"},
              resp_body='{"ack": true}'),
        # A later snapshot continues to use the same value (still
        # a client-minted reuse — the recorder happened to capture
        # the echo header again on its own response).
        _snap(order=9, snapshot_id="t9",
              req_url="https://api.example.com/finalise",
              req_method="POST",
              req_headers={"Context-Id": ECHO_VALUE},
              resp_headers={"Context-Id": ECHO_VALUE},
              resp_body=""),
    ]
    requests = [
        _req("https://api.example.com/init",
             snap_token="0", step_name="init", method="GET",
             headers={}),
        _req("https://api.example.com/checkout",
             snap_token="8", step_name="checkout", method="POST",
             headers={"Context-Id": ECHO_VALUE,
                      "Content-Type": "application/json"}),
        _req("https://api.example.com/finalise",
             snap_token="9", step_name="finalise", method="POST",
             headers={"Context-Id": ECHO_VALUE}),
    ]
    snap_order_to_parsed_idx = {0: 0, 8: 1, 9: 2}

    cands = _detect_client_generated_candidates(
        snapshots, requests, snap_order_to_parsed_idx, rolling_headers=[],
    )

    _assert(len(cands) == 1,
            "echo case → exactly one client-generated candidate emitted",
            f"got {len(cands)} candidate(s); pre-fix would have got 0")
    if cands:
        c = cands[0]
        _assert(c["value"] == ECHO_VALUE,
                "candidate value matches the echoed hex literal",
                f"got {c.get('value')!r}")
        _assert(c["consumer_count"] == 2,
                "candidate covers both consumer requests (t8 + t9)",
                f"got consumer_count={c.get('consumer_count')}")
        _assert(c["suggested_name"] == "context_id_1",
                "auto-named context_id_1",
                f"got {c.get('suggested_name')!r}")

    # Negative re-check: a value that appears in a response BEFORE
    # any request still counts as server-issued. We exercise this
    # path explicitly to lock in the timeline rule.
    snapshots_pre = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/auth",
              req_method="GET",
              req_headers={},
              resp_headers={"Context-Id": HEX_LAUNCH},
              resp_body=""),
        _snap(order=1, snapshot_id="t1",
              req_url="https://api.example.com/data",
              req_method="GET",
              req_headers={"Context-Id": HEX_LAUNCH},
              resp_headers={},
              resp_body=""),
    ]
    requests_pre = [
        _req("https://api.example.com/auth",
             snap_token="0", step_name="auth", method="GET", headers={}),
        _req("https://api.example.com/data",
             snap_token="1", step_name="data", method="GET",
             headers={"Context-Id": HEX_LAUNCH}),
    ]
    cands_pre = _detect_client_generated_candidates(
        snapshots_pre, requests_pre, {0: 0, 1: 1}, rolling_headers=[],
    )
    _assert(len(cands_pre) == 0,
            "value seen in EARLIER response → still no candidate (server-issued)",
            f"got {len(cands_pre)} candidate(s)")


# ── Test 7: cross-link in run() + Stage 4 auto-pull ─────────────────────

def t_run_cross_links_missing_header_to_client_generated_candidate() -> None:
    """End-to-end through Stage 3's ``run()``: when the same
    (header_name, value) shows up in BOTH ``missing_headers`` AND
    ``client_generated``, the missing-header row gets a
    ``client_generated_link`` block pointing at the generated param,
    and Stage 4 auto-pulls the client-generated candidate when the
    user only ticks the missing-header row."""
    import tempfile

    from tools.loadrunner.steps import stage3_dependency_analysis as s3
    from tools.loadrunner.steps import stage4_correlation_decision as s4

    ECHO_VALUE = "2d0750318fa54021954d3349f1d303bd"

    snapshots = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/init",
              req_method="GET",
              req_headers={},
              resp_headers={"Content-Type": "application/json"},
              resp_body='{"ok": true}'),
        _snap(order=8, snapshot_id="t8",
              req_url="https://api.example.com/checkout",
              req_method="POST",
              req_headers={"Context-Id": ECHO_VALUE},
              resp_headers={"Context-Id": ECHO_VALUE,
                            "Content-Type": "application/json"},
              resp_body='{"ack": true}'),
    ]
    # parsed_action: only the /init request is in Action.c. The
    # Context-Id header on /checkout was DROPPED by VuGen — that's
    # what puts it in missing_headers.
    parsed_action_requests = [
        {
            "step_name":  "init",
            "url":        "https://api.example.com/init",
            "method":     "GET",
            "snap_token": "0",
            "headers":    {},
            "raw_span":   [0, 100],
            "existing_params": [],
        },
        {
            "step_name":  "checkout",
            "url":        "https://api.example.com/checkout",
            "method":     "POST",
            "snap_token": "8",
            "headers":    {},        # ← Context-Id NOT in Action.c
            "raw_span":   [101, 200],
            "existing_params": [],
        },
    ]

    tmp = Path(tempfile.mkdtemp(prefix="lr_cglink_"))
    try:
        ws = tmp / "workspace"
        ws.mkdir()
        (ws / "parsed_action.json").write_text(json.dumps({
            "schema": 1,
            "requests": parsed_action_requests,
            "auto_headers": {},
            "globals": {},
            "raw_lines": 200,
        }), encoding="utf-8")
        # Stage 3 reads ``snapshots_merged.json`` (post-merge, post-
        # filter). For this fixture we hand-roll the minimum shape it
        # needs: a ``snapshots`` array.
        (ws / "snapshots_merged.json").write_text(json.dumps({
            "schema": 1,
            "snapshots": snapshots,
        }), encoding="utf-8")
        (ws / "ensure_dirs_marker").write_text("", encoding="utf-8")

        # Patch module globals to point at the tmp workspace. Stage 3
        # imports these names from ..shared, so reassigning the
        # attribute on the stage module rebinds the name within run().
        overrides = {
            "PARSED_ACTION_FILE":      str(ws / "parsed_action.json"),
            "SNAPSHOTS_MERGED_FILE":   str(ws / "snapshots_merged.json"),
            "CANDIDATES_FILE":         str(ws / "candidates.json"),
        }
        saved = {k: getattr(s3, k) for k in overrides}
        for k, v in overrides.items():
            setattr(s3, k, v)
        # Bypass ensure_lr_dirs (creates default workspace dirs) so
        # the test stays self-contained.
        saved_ensure = s3.ensure_lr_dirs
        s3.ensure_lr_dirs = lambda: None
        try:
            result = s3.run()
        finally:
            for k, v in saved.items():
                setattr(s3, k, v)
            s3.ensure_lr_dirs = saved_ensure

        _assert(result.get("ok"),
                "stage3 run() succeeded on cross-link fixture",
                f"result={result!r}")

        with open(ws / "candidates.json", "r", encoding="utf-8") as f:
            cands_doc = json.load(f)

        cgs = cands_doc.get("client_generated") or []
        _assert(len(cgs) == 1,
                "stage3 produced exactly one client_generated candidate",
                f"got {len(cgs)}")
        if not cgs:
            return
        cg = cgs[0]

        mhs = cands_doc.get("missing_headers") or []
        ctx_rows = [m for m in mhs if m.get("header_name", "").lower() == "context-id"]
        _assert(len(ctx_rows) == 1,
                "stage3 produced one collapsed Context-Id missing-header row",
                f"got {len(ctx_rows)}")
        if not ctx_rows:
            return
        mh = ctx_rows[0]
        link = mh.get("client_generated_link") or {}
        _assert(link.get("param_name") == cg["suggested_name"],
                "missing_headers row carries client_generated_link with param_name",
                f"link={link!r}")
        _assert(link.get("id") == cg["id"],
                "client_generated_link.id matches the candidate id",
                f"got {link.get('id')!r}, want {cg['id']!r}")
        _assert(link.get("generator") == "random_hex_32",
                "client_generated_link.generator == random_hex_32",
                f"got {link.get('generator')!r}")

        # Now exercise Stage 4: user ticks ONLY the missing-header row.
        # We expect Stage 4 to auto-set correlate_with AND auto-pull
        # the client_generated candidate into custom_params.
        s4_overrides = {
            "CANDIDATES_FILE":   str(ws / "candidates.json"),
            "ALLOWED_VARS_FILE": str(ws / "allowed_vars.json"),
        }
        s4_saved = {k: getattr(s4, k) for k in s4_overrides}
        for k, v in s4_overrides.items():
            setattr(s4, k, v)
        s4_saved_ensure = s4.ensure_lr_dirs
        s4.ensure_lr_dirs = lambda: None
        try:
            s4_result = s4.save_allowed_vars(
                selections=[],
                header_selections=[{"header_id": mh["id"]}],
                rolling_header_selections=[],
                auto_header_selections=[],
                client_generated_selections=[],   # ← user did NOT tick
            )
        finally:
            for k, v in s4_saved.items():
                setattr(s4, k, v)
            s4.ensure_lr_dirs = s4_saved_ensure

        _assert(s4_result.get("ok"),
                "stage4 run() succeeded with auto-pull",
                f"result={s4_result!r}")

        with open(ws / "allowed_vars.json", "r", encoding="utf-8") as f:
            av = json.load(f)

        injects = av.get("header_injects") or []
        ctx_injects = [i for i in injects if i.get("header_name", "").lower() == "context-id"]
        _assert(len(ctx_injects) >= 1,
                "stage4 emitted at least one Context-Id header_inject",
                f"got {len(ctx_injects)}")
        for inj in ctx_injects:
            _assert(inj.get("correlate_with") == cg["suggested_name"],
                    "stage4 auto-set correlate_with on the inject",
                    f"got {inj.get('correlate_with')!r}")

        cps = av.get("custom_params") or []
        _assert(len(cps) == 1,
                "stage4 auto-pulled the client_generated candidate into custom_params",
                f"got {len(cps)}")
        if cps:
            cp = cps[0]
            _assert(cp.get("name") == cg["suggested_name"],
                    "auto-pulled custom_param name matches the linked param",
                    f"got {cp.get('name')!r}")
            _assert(cp.get("auto_pulled") is True,
                    "auto-pulled custom_param flagged auto_pulled=True",
                    f"got {cp.get('auto_pulled')!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("detect: 2 distinct hex32 values → 2 candidates with ordinals",
                                                    t_detector_emits_two_candidates_for_two_distinct_hex32_values),
    ("detect: defer to rolling when value seen in response",
                                                    t_detector_defers_to_rolling_when_value_seen_in_response),
    ("detect: ignore non-hex32 values",             t_detector_ignores_non_hex32_values),
    ("detect: echo case — same/later response doesn't disqualify",
                                                    t_detector_emits_candidate_when_value_only_echoed_in_same_or_later_snapshot),
    ("run: missing_header ↔ client_generated cross-link + auto-pull",
                                                    t_run_cross_links_missing_header_to_client_generated_candidate),
    ("stage5: helper + prelude + substitutions",    t_stage5_emits_helper_prelude_and_substitutions),
    ("stage5: helper deduped across shared generator",
                                                    t_stage5_helper_emitted_only_once_for_shared_generator),
]


def main() -> int:
    print(f"== LR client-generated correlation smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
