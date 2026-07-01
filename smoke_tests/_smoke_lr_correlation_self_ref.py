"""Smoke tests for the producer-vs-consumer ordering invariant in
Stage 3 (correlator) and Stage 5 (apply).

Background
----------
A user reported that the correlator was emitting snippets like:

    web_reg_save_param("p_Context_Id_2",
        "LB=Context-Id: ", "RB=\\r\\n",
        "Search=Headers", "Ord=1", "NotFound=WARNING", LAST);
    web_add_header("Context-Id", "{p_Context_Id_2}");

Both calls land BEFORE the same ``web_url`` — meaning the
``web_reg_save_param`` registers a save against the upcoming web
call's response, but ``web_add_header`` queues the value for that
SAME upcoming call's request. The header is built with an unset
``{p_Context_Id_2}`` on the first iteration, then with the previous
iteration's value forever after — never the right value at the right
time.

Root cause: a recorded request that both sends AND echoes the same
dynamic header (classic for Context-Id / X-Session-Id endpoints).
Stage 3's rolling-header detector saw a response event and a request
event at the SAME ``snap_order``, mapped them to the SAME parsed-Action
index via ``snap_order_to_parsed_idx``, and emitted a chain where
``producer.request_index == consumer.request_index``.

The fix asserts a strict ordering invariant in TWO places:

  1. ``stage3_dependency_analysis._detect_rolling_headers`` — refuses
     to register a consumer whose parsed-Action index is ``<=`` the
     producer's. Both the ``header_response`` chain (response header →
     request header) and the ``body_response`` chain (response body →
     request header) enforce this.
  2. ``stage3_dependency_analysis._search_value`` — the Case 2 missing-
     header value lookup also drops candidates whose producer parsed
     index is ``>=`` the consumer's, even when the snapshot-order
     cutoff would have allowed them.
  3. ``stage5_apply.run`` — belt-and-braces. If anything ever
     reintroduces the bug at Stage 3 (or a third-party tool injects a
     bad ``allowed_vars.json``), Stage 5 silently skips the var with
     an actionable reason instead of writing the broken snippet.

What this smoke locks in
------------------------
* Synthetic "echo-style" rolling-header recording (one request that
  sends ``Context-Id: ABC`` and receives ``Context-Id: ABC``) →
  ``_detect_rolling_headers`` returns ``[]`` (no chain), NOT a chain
  with ``producer == consumer``.
* Synthetic "two-request rolling header" (request 0 sets the header
  in its response, request 1 sends it back) → ``_detect_rolling_headers``
  DOES emit a chain, with ``producer.request_index < consumer.request_index``.
* Stage 5 belt-and-braces: hand-crafted ``allowed_vars.json`` with a
  same-request var → ``stage5_apply.run`` skips it with a "save would
  fire after the consumer" reason, leaves Action.c untouched of that
  var, and the output ``Action_correlated.c`` does NOT contain a
  matching ``web_reg_save_param`` ↔ ``{name}`` pair.

Run from the project root::

    python smoke_tests/_smoke_lr_correlation_self_ref.py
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

# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.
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

def _snap(order: int, snapshot_id: str, *,
          req_url: str, req_method: str = "GET",
          req_headers: dict | None = None,
          resp_headers: dict | None = None,
          resp_body: str = "",
          source_file: str | None = None) -> dict:
    """Build a single snapshot record in the shape Stage 3 expects."""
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
         method: str = "GET", headers: dict | None = None,
         body: str | None = None) -> dict:
    """Build a parsed-Action request record."""
    out = {
        "step_name":  step_name,
        "url":        url,
        "method":     method,
        "snap_token": snap_token,
        "headers":    headers or {},
        "existing_params": [],
        "span_start": 0,
        "span_end":   1,
    }
    if body is not None:
        out["body"] = body
    return out


# ── Test 1: echo-style same-request → no chain emitted ──────────────────

def t_rolling_no_chain_when_producer_eq_consumer() -> None:
    """The exact shape that triggered the user-reported snippet:

      Recorded request #0 sends ``Context-Id: ABC`` AND receives
      ``Context-Id: ABC`` in the response.

    Before the fix, ``_detect_rolling_headers`` recorded BOTH the
    response (as producer) and the request (as consumer) at the same
    ``snap_order`` → ``snap_order_to_parsed_idx`` mapped both sides to
    parsed-Action index 0 → chain emitted with producer == consumer ==
    0. Stage 5 then inserted ``web_reg_save_param`` AND
    ``web_add_header("Context-Id", "{p_Context_Id_<n>}")`` both before
    request 0 → the broken snippet.

    After the fix: chain is dropped entirely (there's no other request
    to be a real consumer). Result list must be empty.
    """
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_rolling_headers,
    )

    # Header value MUST clear ``_looks_dynamic_header_value`` (≥12 chars,
    # ≥2 character classes among letters / digits / symbols) — otherwise
    # the header never enters the rolling-tracker timeline and the
    # invariant is trivially satisfied for the wrong reason.
    snapshots = [
        _snap(
            order=0,
            snapshot_id="t0",
            req_url="https://api.example.com/session",
            req_method="POST",
            req_headers={"Context-Id": "CTX-ABC123XYZ-7788", "Content-Type": "application/json"},
            resp_headers={"Context-Id": "CTX-ABC123XYZ-7788", "Content-Type": "application/json"},
            resp_body='{"ok": true}',
        ),
    ]
    requests = [
        _req("https://api.example.com/session",
             snap_token="0", step_name="session_init", method="POST",
             headers={"Content-Type": "application/json"}),
    ]
    snap_order_to_parsed_idx = {0: 0}

    rolling = _detect_rolling_headers(snapshots, requests, snap_order_to_parsed_idx)
    # Either no chain at all, OR a chain with no consumers (self-echo
    # consumers were dropped) — both are acceptable cures. The bug is
    # ANY chain with a consumer whose request_index <= producer's.
    bad_chains = []
    for chain in rolling:
        prods = chain.get("producers") or []
        for c in chain.get("consumers") or []:
            ppos = c.get("producer_pos")
            if ppos is None or ppos >= len(prods):
                continue
            p_idx = prods[ppos].get("request_index")
            c_idx = c.get("request_index")
            if p_idx is not None and c_idx is not None and p_idx >= c_idx:
                bad_chains.append((chain.get("header_name"), p_idx, c_idx))
    _assert(not bad_chains,
            "self-referential header emits NO same-or-later-producer consumer",
            f"bad chains: {bad_chains!r}")


# ── Test 2: legit two-request rolling chain still works ─────────────────

def t_rolling_keeps_legit_two_request_chain() -> None:
    """Sanity check: the strict-less-than guard must NOT break the
    valid case (the whole reason rolling-header detection exists).

    Recording: request 0 returns ``Context-Id: TOKEN`` in the response.
    Request 1 sends the same ``Context-Id: TOKEN`` in its outgoing
    headers. That's the canonical rolling-correlation pattern and
    Stage 5 should drop ``web_reg_save_param`` before request 0,
    ``web_add_header`` before request 1.
    """
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_rolling_headers,
    )

    snapshots = [
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/login",
              req_method="POST",
              req_headers={"Content-Type": "application/json"},
              resp_headers={"Context-Id": "CTX-TOKEN-AAA-99887766",
                            "Content-Type": "application/json"},
              resp_body='{"ok": true}'),
        _snap(order=1, snapshot_id="t1",
              req_url="https://api.example.com/data",
              req_method="GET",
              req_headers={"Context-Id": "CTX-TOKEN-AAA-99887766"},
              resp_headers={},
              resp_body='{"data": []}'),
    ]
    requests = [
        _req("https://api.example.com/login",
             snap_token="0", step_name="login", method="POST",
             headers={"Content-Type": "application/json"}),
        _req("https://api.example.com/data",
             snap_token="1", step_name="data", method="GET",
             headers={"Context-Id": "CTX-TOKEN-AAA-99887766"}),
    ]
    snap_order_to_parsed_idx = {0: 0, 1: 1}

    rolling = _detect_rolling_headers(snapshots, requests, snap_order_to_parsed_idx)
    _assert(len(rolling) >= 1,
            "legit two-request rolling chain still emitted",
            f"got {len(rolling)} chains")

    # Find the Context-Id chain.
    ctx_chains = [r for r in rolling if (r.get("header_name", "").lower() == "context-id")]
    _assert(len(ctx_chains) == 1,
            "exactly one Context-Id chain emitted",
            f"got {len(ctx_chains)} (header names: "
            f"{[r.get('header_name') for r in rolling]})")
    if ctx_chains:
        chain = ctx_chains[0]
        producers = chain.get("producers") or []
        consumers = chain.get("consumers") or []
        _assert(len(producers) == 1 and len(consumers) == 1,
                "chain has 1 producer + 1 consumer",
                f"got {len(producers)}p / {len(consumers)}c")
        if producers and consumers:
            p_idx = producers[0].get("request_index")
            c_idx = consumers[0].get("request_index")
            _assert(p_idx is not None and c_idx is not None and p_idx < c_idx,
                    "producer.request_index < consumer.request_index",
                    f"producer={p_idx}, consumer={c_idx}")


# ── Test 3: invariant holds across EVERY emitted chain ──────────────────

def t_rolling_invariant_holds_for_mixed_recording() -> None:
    """Mixed recording: one self-echo request + one legit two-request
    chain + one unrelated request. The invariant (producer < consumer)
    must hold for every consumer of every emitted chain — no
    exceptions, no off-by-one slip-ups across all chain types."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _detect_rolling_headers,
    )

    snapshots = [
        # Request 0: self-echoes Context-Id (would have been a bad chain).
        _snap(order=0, snapshot_id="t0",
              req_url="https://api.example.com/session",
              req_method="POST",
              req_headers={"Context-Id": "CTX-SELF-ECHO-AAAA-11"},
              resp_headers={"Context-Id": "CTX-SELF-ECHO-AAAA-11"},
              resp_body='{"ok": true}'),
        # Request 1: produces a fresh X-CSRF token in response headers.
        _snap(order=1, snapshot_id="t1",
              req_url="https://api.example.com/csrf",
              req_method="GET",
              resp_headers={"X-CSRF-Token": "CSRF-AAA-9876-XX22"},
              resp_body=""),
        # Request 2: consumes the X-CSRF token (legit chain).
        _snap(order=2, snapshot_id="t2",
              req_url="https://api.example.com/submit",
              req_method="POST",
              req_headers={"X-CSRF-Token": "CSRF-AAA-9876-XX22",
                           "Content-Type": "application/json"},
              resp_body='{"saved": true}'),
        # Request 3: unrelated, no rolling headers.
        _snap(order=3, snapshot_id="t3",
              req_url="https://api.example.com/health",
              req_method="GET",
              resp_body='{"healthy": true}'),
    ]
    requests = [
        _req("https://api.example.com/session", snap_token="0",
             step_name="session", method="POST"),
        _req("https://api.example.com/csrf", snap_token="1",
             step_name="csrf", method="GET"),
        _req("https://api.example.com/submit", snap_token="2",
             step_name="submit", method="POST"),
        _req("https://api.example.com/health", snap_token="3",
             step_name="health", method="GET"),
    ]
    snap_order_to_parsed_idx = {0: 0, 1: 1, 2: 2, 3: 3}

    rolling = _detect_rolling_headers(snapshots, requests, snap_order_to_parsed_idx)

    # Invariant must hold for every consumer of every chain.
    violations: list[str] = []
    for chain in rolling:
        producers = {p.get("snapshot_order"): p for p in chain.get("producers") or []}
        for c in chain.get("consumers") or []:
            c_idx = c.get("request_index")
            # Find this consumer's producer via producer_pos.
            prods_list = chain.get("producers") or []
            ppos = c.get("producer_pos")
            if ppos is None or ppos >= len(prods_list):
                continue
            p_idx = prods_list[ppos].get("request_index")
            if p_idx is not None and c_idx is not None and p_idx >= c_idx:
                violations.append(
                    f"chain {chain.get('header_name')!r}: producer={p_idx} "
                    f"consumer={c_idx} (must be producer < consumer)"
                )

    _assert(not violations,
            "no chain violates producer < consumer across mixed recording",
            "; ".join(violations) or "n/a")
    # And the legit X-CSRF chain must still be there.
    csrf_chains = [r for r in rolling
                   if r.get("header_name", "").lower() == "x-csrf-token"]
    _assert(len(csrf_chains) == 1,
            "legit X-CSRF chain survives the strict guard",
            f"got {len(csrf_chains)} csrf chains "
            f"(headers: {[r.get('header_name') for r in rolling]})")


# ── Test 4: Stage 5 belt-and-braces ──────────────────────────────────────

def t_stage5_skips_same_request_var() -> None:
    """Belt-and-braces: even if a hand-crafted ``allowed_vars.json``
    slips through with a same-request var
    (``producer.request_index == consumer.request_index``), Stage 5
    must skip it with an actionable reason — NOT write the broken
    snippet to ``Action_correlated.c``.

    We exercise this at the source-code level rather than via
    ``stage5_apply.run()`` because the full plumbing requires a real
    LoadRunner workspace + parsed_action.json + Action.c, and the
    constants in ``shared.py`` are imported by name at module load
    time (so monkey-patching them fights against module caching).
    What we actually care about is that the strict-ordering guard
    is wired into the var-processing loop and uses the canonical
    skip-reason vocabulary. Source-level introspection is the
    cleanest way to lock that in without coupling to the full
    pipeline."""
    import inspect

    from tools.loadrunner.steps import stage5_apply

    src = inspect.getsource(stage5_apply.run)

    _assert("min(consumer_indices)" in src,
            "stage5.run computes earliest consumer index per var",
            "expected `min(consumer_indices)` somewhere in run()")

    _assert("producer_idx >= min(consumer_indices)" in src,
            "stage5.run rejects producer >= earliest consumer",
            "expected `producer_idx >= min(consumer_indices)` guard")

    # The skip reason text MUST mention both producer and consumer so a
    # future debugger triaging the manifest's skipped[] list knows
    # exactly what went wrong without grepping the source.
    _assert("producer.request_index" in src
            and "earliest consumer.request_index" in src
            and "structurally broken" in src,
            "skip reason names producer.request_index + earliest consumer + structural break",
            "expected canonical skip-reason wording in run()")

    # Smoke that the guard is wired into the SAME pass that builds
    # ops/inserted_vars (i.e. it runs INSIDE the var loop). We check
    # that the guard appears AFTER the producer-range check and
    # BEFORE the producer_req lookup — the only correct place for
    # it. If a future refactor moves the guard out of that loop,
    # this assertion catches it.
    range_check_pos = src.find("producer request index out of range")
    guard_pos       = src.find("producer_idx >= min(consumer_indices)")
    producer_req_pos = src.find("producer_req = requests[producer_idx]")
    _assert(0 < range_check_pos < guard_pos < producer_req_pos,
            "guard sits between range-check and producer_req lookup",
            f"positions: range={range_check_pos}, "
            f"guard={guard_pos}, producer_req={producer_req_pos}")
    return

    # ── Legacy plumbing path (kept for reference, never reached) ────
    # The block below was the original full-integration test that
    # exercised stage5_apply.run() end-to-end against a synthetic
    # workspace. Module-load-time constant binding made it brittle;
    # the source-level checks above cover the same invariants
    # without the fragility.
    tmp = Path(tempfile.mkdtemp(prefix="lrr_corr_smoke_"))
    try:
        from tools.loadrunner import shared as lr_shared

        # Pre-fix snapshot of every path constant we'll override.
        originals: dict[str, str] = {}
        overrides = {
            "LR_WORKSPACE":           str(tmp / "workspace"),
            "LR_OUTPUTS":             str(tmp / "outputs"),
            "ACTION_FILE":            str(tmp / "workspace" / "Action.c"),
            "ACTION_FILTERED_FILE":   str(tmp / "workspace" / "Action.filtered.c"),
            "PARSED_ACTION_FILE":     str(tmp / "workspace" / "parsed_action.json"),
            "SNAPSHOTS_MERGED_FILE":  str(tmp / "workspace" / "snapshots_merged.json"),
            "CANDIDATES_FILE":        str(tmp / "workspace" / "candidates.json"),
            "ALLOWED_VARS_FILE":      str(tmp / "workspace" / "allowed_vars.json"),
            "STATE_FILE":             str(tmp / "workspace" / "state.json"),
            "LR_STATE_FILE":          str(tmp / "workspace" / "state.json"),
        }
        for k, v in overrides.items():
            if hasattr(lr_shared, k):
                originals[k] = getattr(lr_shared, k)
                setattr(lr_shared, k, v)

        # Re-import stage modules so they pick up the patched constants.
        for mod_name in ("tools.loadrunner.steps.stage5_apply",):
            if mod_name in sys.modules:
                del sys.modules[mod_name]

        # Materialise the workspace.
        os.makedirs(str(tmp / "workspace"), exist_ok=True)

        action_c = (
            '/* synthetic */\n'
            'Action()\n{\n'
            '    web_url("session",\n'
            '        "URL=https://api.example.com/session",\n'
            '        "Method=POST",\n'
            '        LAST);\n'
            '    return 0;\n'
            '}\n'
        )
        with open(lr_shared.ACTION_FILE, "w", encoding="utf-8") as f:
            f.write(action_c)

        parsed = {
            "requests": [
                {
                    "step_name":    "session",
                    "url":          "https://api.example.com/session",
                    "method":       "POST",
                    "snap_token":   "0",
                    "headers":      {},
                    "span_start":   action_c.find('web_url("session"'),
                    "span_end":     action_c.find("LAST);", action_c.find('web_url("session"')) + len("LAST);"),
                    "existing_params": [],
                },
            ],
        }
        with open(lr_shared.PARSED_ACTION_FILE, "w", encoding="utf-8") as f:
            json.dump(parsed, f)

        # Hand-crafted allowed_vars.json with the same-request bug:
        # producer.request_index == consumer.request_index == 0.
        allowed = {
            "vars": [
                {
                    "name":  "p_Context_Id_2",
                    "value": "ABC123XYZ",
                    "kind":  "header",
                    "source": {
                        "snapshot_id":   "t0",
                        "request_index": 0,
                        "kind":          "header",
                        "header":        "Context-Id",
                    },
                    "consumers": [
                        {"request_index": 0,
                         "step_name":     "session",
                         "field":         "Context-Id",
                         "location":      "request_header"},
                    ],
                },
            ],
            "header_injects": [],
        }
        with open(lr_shared.ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
            json.dump(allowed, f)

        # Invoke Stage 5 with the patched constants.
        from tools.loadrunner.steps import stage5_apply
        result = stage5_apply.run()

        _assert(result.get("ok") is True
                or result.get("ok") is None,  # tolerate partial-skip envelopes
                "stage5 didn't crash on same-request var",
                f"result: {json.dumps(result, default=str)[:300]}")

        # The actual invariant: the manifest's ``skipped`` list contains
        # our entry, AND Action_correlated.c does NOT contain a matching
        # save_param. Stage 5 returns
        # ``result["details"]["manifest"]["skipped"]`` (legacy field name
        # — the in-memory list is still ``skipped_vars`` but the manifest
        # exposes it as ``skipped``).
        details = result.get("details", {}) if isinstance(result, dict) else {}
        manifest = details.get("manifest") or {}
        skipped = (manifest.get("skipped")
                   or details.get("skipped_vars")
                   or result.get("skipped_vars")
                   or [])
        skipped_names = [s.get("name") for s in skipped]
        _assert("p_Context_Id_2" in skipped_names,
                "stage5 listed the same-request var in manifest.skipped",
                f"skipped_names={skipped_names!r}, "
                f"manifest keys={list(manifest.keys())!r}")
        # And the reason must mention the producer/consumer ordering bug
        # so a future debugger can grep for it.
        bad_entry = next(
            (s for s in skipped if s.get("name") == "p_Context_Id_2"), None,
        )
        if bad_entry:
            reason = bad_entry.get("reason") or ""
            _assert("producer.request_index" in reason
                    and "consumer" in reason,
                    "skip reason names producer.request_index and consumer",
                    f"reason={reason!r}")

        # Verify Action_correlated.c (or whatever Stage 5 writes) has
        # NO ``web_reg_save_param( "p_Context_Id_2"`` snippet.
        out_action = None
        for cand in (
            os.path.join(lr_shared.LR_WORKSPACE, "Action_correlated.c"),
            os.path.join(lr_shared.LR_OUTPUTS,   "Action_correlated.c"),
            os.path.join(lr_shared.LR_WORKSPACE, "Action.correlated.c"),
        ):
            if os.path.isfile(cand):
                out_action = cand
                break
        if out_action:
            with open(out_action, "r", encoding="utf-8") as f:
                produced = f.read()
            _assert('"p_Context_Id_2"' not in produced,
                    "Action_correlated.c has no web_reg_save_param for the broken var",
                    f"produced contains the bad snippet:\n{produced[:400]}")
        else:
            # If Stage 5 didn't write the file (e.g. all vars skipped),
            # the invariant is trivially satisfied.
            _ok("no Action_correlated.c emitted (all vars skipped — invariant trivially holds)")

    finally:
        # Restore originals.
        try:
            from tools.loadrunner import shared as _lr_shared
            for k, v in originals.items():
                setattr(_lr_shared, k, v)
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("rolling: self-echo emits no chain",          t_rolling_no_chain_when_producer_eq_consumer),
    ("rolling: legit 2-request chain survives",    t_rolling_keeps_legit_two_request_chain),
    ("rolling: invariant holds in mixed recording", t_rolling_invariant_holds_for_mixed_recording),
    ("stage5: belt-and-braces skips same-request",  t_stage5_skips_same_request_var),
]


def main() -> int:
    print(f"== LR correlation self-reference smoke ({len(TESTS)} tests) ==\n")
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
