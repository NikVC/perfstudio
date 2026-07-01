"""Smoke tests for nested JSON-in-string correlation coverage.

Background
----------
A user reported many UUIDs / SHA-256-shaped signatures being missed
by the correlator. Root cause: cart / order APIs commonly bundle
whole sub-documents as a single STRING field of the outer JSON
body, e.g.::

    {
      "action": "add",
      "itemData": "{\\"items\\":[{\\"id\\":\\"fcb32aa3-...\\","
                  "\\"cartSignature\\":\\"6f35ec78...\\"}]}"
    }

Stage 3's ``_walk_json`` used to treat the whole ``itemData`` string
as a single leaf value. ``_looks_interesting`` rejected it via
``_MAX_LEN = 512`` and every UUID/signature inside the envelope was
invisible to Stage 3 — neither as a candidate (no consumer literal)
nor as unmatched (no consumer literal at all).

A second blocker: Stage 2's ``_classify_body`` only set
``body_json`` when Content-Type was exactly ``application/json`` /
``text/json``. Recordings without an explicit Content-Type, or with
``text/plain`` / ``application/octet-stream``, would short-circuit
to ``raw`` and Stage 3's body-walker never ran on the JSON values
at all.

What this smoke locks in
------------------------
1. Stage 2 duck-types the body: ``{...}`` / ``[...]`` shapes parse
   as JSON regardless of (or even with a missing) Content-Type.
2. Stage 2 honours ``+json`` Content-Types like
   ``application/vnd.api+json`` and ``application/hal+json``.
3. Stage 3's ``_walk_json`` recurses INTO JSON-in-string envelopes,
   so inner UUIDs and signatures are emitted as consumer literals.
4. Recursion is bounded by ``_MAX_JSON_IN_STRING_UNWRAPS`` so a
   pathological self-referential blob can't loop forever.
5. ``_maybe_decode_json_string`` is a strict shape gate — random
   long strings ("Lorem ipsum...") don't pay a json.loads cost.

Run from the project root::

    python smoke_tests/_smoke_lr_nested_json.py
"""

from __future__ import annotations

import json
import sys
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


# ── Real-shape fixtures (lifted from a BlueMarble-style cart trace) ─────
# UUIDs use 8-4-4-4-12 lowercase hex; signatures are 64-char SHA-256.
PRODUCT_ID    = "fcb32aa3-a6c9-4889-a20a-2821212e561c"
CART_ITEM_ID  = "6d356631-f026-4a2f-a35e-aa097f1f6d2e"
PORTFOLIO_ID  = "76cbfa5d-2021-49be-9d22-4d9b671bbd70"
CART_SIG_64   = "6f35ec78aad69b7424d8cd6f4ce7a7f7bb642d30e0490aa77f0aa4cff994c209"
CTX_SIG_64    = "982e26b983948ff29005ef6e2e926bf38b17a9d773cdaf9d4a356c18ea4377df"


def _nested_cart_body() -> str:
    """Build the kind of JSON-in-string envelope cart APIs send. The
    OUTER body is JSON; the inner ``itemData`` field is a JSON STRING
    that itself contains a list of cart items, each carrying UUIDs
    and signatures we want correlated."""
    inner = {
        "items": [
            {
                "id":          CART_ITEM_ID,
                "productId":   PRODUCT_ID,
                "portfolioId": PORTFOLIO_ID,
                "quantity":    1,
            }
        ],
        "cartSignature":    CART_SIG_64,
        "contextSignature": CTX_SIG_64,
    }
    outer = {
        "action":   "add",
        "itemData": json.dumps(inner),  # <- JSON-in-string
    }
    return json.dumps(outer)


# ── Test 1: stage2 duck-types body without Content-Type ─────────────────

def t_stage2_ducks_body_without_content_type() -> None:
    """The most common real-world miss: a recorder captured a JSON
    request body but the Content-Type header was either missing or
    set to ``text/plain``. Stage 2's classifier must duck-type the
    shape and still set ``body_json``, otherwise Stage 3 never walks
    the body."""
    from tools.loadrunner.steps.stage2_parse_action import _classify_body

    body_text = _nested_cart_body()
    # No Content-Type at all.
    kind, body_json = _classify_body({}, body_text)
    _assert(kind == "json",
            "missing Content-Type with JSON shape → body_kind == 'json'",
            f"got kind={kind!r}")
    _assert(isinstance(body_json, dict),
            "body_json is a parsed dict",
            f"got {type(body_json).__name__}")
    if isinstance(body_json, dict):
        _assert(body_json.get("action") == "add",
                "outer 'action' field round-trips",
                f"got {body_json.get('action')!r}")

    # Content-Type: text/plain (the recorder occasionally lies).
    kind2, body_json2 = _classify_body({"Content-Type": "text/plain"}, body_text)
    _assert(kind2 == "json",
            "text/plain + JSON shape → body_kind == 'json' (duck-typed)",
            f"got kind={kind2!r}")
    _assert(isinstance(body_json2, dict),
            "duck-typed body_json is a parsed dict",
            f"got {type(body_json2).__name__}")


# ── Test 2: stage2 honours +json Content-Types ──────────────────────────

def t_stage2_honours_plus_json_content_types() -> None:
    """Some APIs use ``application/vnd.api+json`` (JSON-API) or
    ``application/hal+json``. The classifier must treat anything
    ending in ``+json`` as JSON, not as raw."""
    from tools.loadrunner.steps.stage2_parse_action import _classify_body

    body_text = '{"data": {"id": "12345abcde"}}'
    for ct in ("application/vnd.api+json",
               "application/hal+json",
               "application/problem+json"):
        kind, body_json = _classify_body({"Content-Type": ct}, body_text)
        _assert(kind == "json",
                f"{ct} → body_kind == 'json'",
                f"got kind={kind!r}")
        _assert(isinstance(body_json, dict),
                f"{ct} body_json is parsed",
                f"got {type(body_json).__name__}")


# ── Test 3: stage2 leaves non-JSON bodies alone ─────────────────────────

def t_stage2_does_not_misclassify_non_json() -> None:
    """The duck-type fallback must not turn random text into JSON.
    URL-encoded forms must remain ``form``; arbitrary text must
    remain ``raw``. Otherwise Stage 3's form-parser (or other
    downstream consumers) would silently lose bodies."""
    from tools.loadrunner.steps.stage2_parse_action import _classify_body

    cases = [
        ({"Content-Type": "application/x-www-form-urlencoded"},
         "username=alice&password=hunter2",
         "form"),
        ({"Content-Type": "text/plain"}, "just some text",       "raw"),
        ({"Content-Type": "text/plain"}, "{not json at all,",    "raw"),
        ({"Content-Type": "text/plain"}, "[1, 2, 3, oops",       "raw"),
        ({},                              "raw bytes here",       "raw"),
    ]
    for hdrs, body, expected_kind in cases:
        kind, _ = _classify_body(hdrs, body)
        _assert(kind == expected_kind,
                f"non-JSON body → kind={expected_kind!r}",
                f"got kind={kind!r}, body={body[:40]!r}")


# ── Test 4: stage3 _walk_json recurses into JSON-in-string envelopes ────

def t_walk_json_recurses_into_nested_envelopes() -> None:
    """The actual bug fix: when the body has a JSON-in-string field,
    every interesting leaf inside that string must be emitted just
    like a normal nested dict / list field. UUIDs and 64-char
    signatures are exactly the values the user reported missing."""
    from tools.loadrunner.steps.stage3_dependency_analysis import _walk_json

    body_dict = json.loads(_nested_cart_body())
    out: list[tuple[str, str, str]] = []
    _walk_json(body_dict, [], 0, out, "body")
    values = [v for v, _loc, _f in out]

    _assert(PRODUCT_ID in values,
            "productId UUID emitted as a consumer literal",
            f"out: {values[:6]}")
    _assert(CART_ITEM_ID in values,
            "cartItem id UUID emitted",
            f"out: {values[:6]}")
    _assert(PORTFOLIO_ID in values,
            "portfolioId UUID emitted",
            f"out: {values[:6]}")
    _assert(CART_SIG_64 in values,
            "64-char cart signature emitted",
            f"got {len(CART_SIG_64)}-char hex literal? "
            f"{[v for v in values if len(v) == 64]!r}")
    _assert(CTX_SIG_64 in values,
            "64-char context signature emitted",
            f"got {len(CTX_SIG_64)}-char hex literal? "
            f"{[v for v in values if len(v) == 64]!r}")

    # Field names must be preserved. Each emitted tuple's field is
    # the LAST non-numeric key on the JSON pointer, so the inner
    # ``cartSignature`` and ``contextSignature`` should land with
    # their proper field names — Stage 5 uses these for the
    # auto-suggested parameter name.
    by_value = {v: f for v, _loc, f in out}
    _assert(by_value.get(CART_SIG_64) == "cartSignature",
            "cartSignature carries its inner field name",
            f"got field={by_value.get(CART_SIG_64)!r}")
    _assert(by_value.get(CTX_SIG_64) == "contextSignature",
            "contextSignature carries its inner field name",
            f"got field={by_value.get(CTX_SIG_64)!r}")
    _assert(by_value.get(PRODUCT_ID) == "productId",
            "productId UUID carries its inner field name",
            f"got field={by_value.get(PRODUCT_ID)!r}")


# ── Test 5: walk_json's shape sniff rejects non-JSON strings ────────────

def t_walk_json_shape_sniff_rejects_non_json_strings() -> None:
    """``_maybe_decode_json_string`` is the cheap gate that prevents
    every leaf string from paying a ``json.loads`` cost. Long
    free-text fields, URLs, and arbitrary tokens must be rejected
    BEFORE we even try to parse — otherwise large non-JSON bodies
    would balloon Stage 3's runtime."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _maybe_decode_json_string,
    )

    cases_reject = [
        "Lorem ipsum dolor sit amet, consectetur adipiscing.",
        "https://api.example.com/path?q=v",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.signature",
        "fcb32aa3-a6c9-4889-a20a-2821212e561c",        # bare UUID, no braces
        "6f35ec78aad69b7424d8cd6f4ce7a7f7bb642d30",   # bare hex
        "",
        "{ unterminated",
        "[ unterminated",
        "not json at all just words",
    ]
    for s in cases_reject:
        decoded = _maybe_decode_json_string(s)
        _assert(decoded is None,
                f"shape-sniff rejects {s[:35]!r}",
                f"got {type(decoded).__name__}: {str(decoded)[:60]}")

    cases_accept = [
        ('{"x": 1}',                          dict),
        ('[1, 2, 3]',                          list),
        ('{"items":[{"id":"a"}]}',             dict),
        ('  {"x":1}  ',                        dict),   # leading whitespace
    ]
    for s, expected_type in cases_accept:
        decoded = _maybe_decode_json_string(s)
        _assert(isinstance(decoded, expected_type),
                f"shape-sniff accepts {s[:35]!r} → "
                f"{expected_type.__name__}",
                f"got {type(decoded).__name__}")


# ── Test 6: triple-nested unwrap budget terminates ──────────────────────

def t_walk_json_unwrap_budget_terminates() -> None:
    """A self-referential or deeply-nested JSON-in-string blob must
    NOT cause infinite recursion. The unwrap budget caps the chain
    at 4; pathological inputs exit cleanly even if every level is
    another JSON envelope."""
    from tools.loadrunner.steps.stage3_dependency_analysis import _walk_json

    # Build 6 nested envelopes (each level is JSON-in-string with a
    # leaf 'id' field at the deepest layer the budget can reach).
    UNIQUE_ID = "deadbeef-1234-5678-9abc-fedcba987654"
    inner = {"id": UNIQUE_ID}
    for _ in range(6):
        inner = {"wrapped": json.dumps(inner)}
    out: list[tuple[str, str, str]] = []
    # Set the budget back to its default; we expect the walker to
    # stop unwrapping after 4 levels (so the deepest UUID at level 6
    # is NOT emitted, but no infinite loop / RecursionError either).
    _walk_json(inner, [], 0, out, "body")
    # Hard requirement: no crash, returns within bounded time.
    _ok("walker terminates on 6-level nested envelope (no RecursionError)")
    # Soft expectation: deepest level beyond budget is not reached.
    values = [v for v, _l, _f in out]
    _assert(UNIQUE_ID not in values,
            "deepest UUID (beyond unwrap budget) NOT emitted",
            f"unexpectedly found in: {values!r}")


# ── Multi-line C-string-literal continuation (BlueMarble cart bug) ────

def t_stage2_concatenates_adjacent_c_string_literals() -> None:
    """VuGen splits long ``Body=...`` payloads across many adjacent C
    string literals so no single source line is too wide. The C
    language joins adjacent literals at compile time; our parser
    must do the same. Pre-fix: only the first line's chunk made it
    into ``parsed_action.requests[i].body``, silently truncating
    7 KiB cart payloads down to ~400 bytes and dropping every UUID
    after the first wrap."""
    from tools.loadrunner.steps.stage2_parse_action import _extract_kv_pairs

    # A realistic web_custom_request span where ``Body=`` spans 4
    # adjacent literals, separated only by whitespace, then a
    # comma-bounded next argument.
    span = (
        '"URL=https://example.com/api/checkout",\n'
        '\t\t"Method=POST",\n'
        '\t\t"EncType=application/json",\n'
        '\t\t"Body={\\"channel\\":{\\"id\\":\\"retail\\"},\\"cart\\":{\\"id\\":\\"abc-123\\","\n'
        '\t\t"\\"item\\":[{\\"id\\":\\"2be157d1-a71a-4889-beb1-c884350dc91e\\","\n'
        '\t\t"\\"name\\":\\"Disney+ Premium\\","\n'
        '\t\t"\\"sku\\":\\"po_f_overstappen\\"}]}}",\n'
        '\t\tLAST'
    )
    pairs = _extract_kv_pairs(span)
    by_key = {k: v for k, v in pairs}

    _assert("Body" in by_key,
            "Body kv-pair extracted from multi-line web_custom_request",
            f"keys: {list(by_key)!r}")
    body = by_key.get("Body", "")

    # All four UUIDs/SKUs that lived AFTER the first wrap must be
    # present in the reconstructed body.
    for token in ("2be157d1-a71a-4889-beb1-c884350dc91e",
                  "Disney+ Premium",
                  "po_f_overstappen"):
        _assert(token in body,
                f"reconstructed body contains {token!r} (was lost pre-fix)",
                f"body length={len(body)}, preview={body[:200]!r}")

    # And the body must parse as valid JSON now that the splits are
    # joined — a partial body would have unbalanced braces.
    _assert(body.startswith("{") and body.endswith("}"),
            "reconstructed body parses as a balanced JSON object",
            f"head={body[:30]!r} tail={body[-30:]!r}")
    try:
        decoded = json.loads(body)
        _assert(isinstance(decoded, dict),
                "reconstructed body decodes to a dict",
                f"got {type(decoded).__name__}")
    except Exception as exc:
        _fail("reconstructed body decodes via json.loads",
              f"json.loads raised {exc!r}")


def t_stage2_does_not_merge_across_comma_boundaries() -> None:
    """The opposite mistake would be to greedily merge two genuinely
    separate kv-pairs because they look adjacent. The merge boundary
    is the comma that separates function-call arguments — if a comma
    sits between two literals (with whitespace either side) they're
    independent kv-pairs, even if they fit on adjacent lines."""
    from tools.loadrunner.steps.stage2_parse_action import _extract_kv_pairs

    span = (
        '"URL=https://example.com/x",\n'
        '"Method=POST",\n'
        '"Body={\\"a\\":1}",\n'
        '"Referer=https://example.com",\n'
        'LAST'
    )
    pairs = _extract_kv_pairs(span)
    by_key = {k: v for k, v in pairs}
    _assert(by_key.get("Body") == '{"a":1}',
            "Body remains its own kv-pair (not merged with Referer)",
            f"got Body={by_key.get('Body')!r}")
    _assert(by_key.get("Referer") == "https://example.com",
            "Referer remains its own kv-pair",
            f"got Referer={by_key.get('Referer')!r}")


# ── Deep-nested leaf escape hatch (BlueMarble cartItem.id at depth 7) ──

def t_walk_json_emits_deeply_nested_leaves() -> None:
    """The original walker capped recursion at depth 6 AND used the
    same check to gate leaf emission. Real-world cart payloads put
    leaf IDs at depth 7+ (e.g.
    ``$.context.shoppingCart.offerContainer[0].cartItem[7].id``).
    Pre-fix: every such ID was silently dropped — neither candidate
    nor unmatched. Fix: leaves emit at any depth; only the recursion
    INTO containers is bounded."""
    from tools.loadrunner.steps.stage3_dependency_analysis import _walk_json

    deep_value = "deadbeef-cafe-1234-5678-aaaaaaaaaaaa"
    blob = {
        "context": {                    # 1
            "shoppingCart": {           # 2
                "offerContainer": [     # 3
                    {                   # 4
                        "cartItem": [   # 5
                            {           # 6
                                "id": deep_value,    # 7 (leaf depth)
                            }
                        ]
                    }
                ]
            }
        }
    }
    out: list = []
    _walk_json(blob, [], 0, out, "body")
    values = [v for v, _, _ in out]
    _assert(deep_value in values,
            "depth-7 UUID leaf emitted (pre-fix it was silently dropped)",
            f"emitted {len(values)} value(s); preview={values[:5]!r}")


def t_candidate_cap_applies_after_collapse_not_during_emission() -> None:
    """Reproduces the "shopping-cart UUIDs not replaced past request 51"
    bug. A wide-fan-out value (one UUID echoed in many consumer request
    bodies) used to push the pre-collapse candidate buffer past
    ``_MAX_CANDIDATES`` long before every parsed_action.request had been
    walked. The loop broke out, leaving 80+ requests unscanned; Stage 5
    then "replaced 610 literals" but every UUID still appeared 100+
    times in Action_correlated.c because the consumer rolls weren't
    complete.

    Lock-in: emit a synthetic parsed_action with N=120 requests, all
    consuming the SAME UUID at body.id. After Stage 3, the lone
    candidate must list ALL N consumers (not the first ~10). The
    post-collapse cap kicks in only on distinct (producer,value)
    pairs, never on consumer-side fan-out.
    """
    import json as _json
    import os as _os
    import tempfile as _tempfile
    from tools.loadrunner.steps import stage3_dependency_analysis as _s3

    UUID = "deadbeef-cafe-1234-5678-aaaaaaaaaaaa"
    N    = 120

    snapshots = [{
        "snapshot_id":  "t001",
        "order":        1,
        "source_file":  "t1.inf",
        "kept_body":    True,
        "request":  {"url": "https://example.com/login",
                     "method": "POST", "headers": {}, "body": ""},
        "response": {"headers": {"Content-Type": "application/json"},
                     "body": _json.dumps({"id": UUID})},
    }]
    requests = [{
        "step_name": "login", "method": "POST",
        "url": "https://example.com/login",
        "snap_token": "1", "raw_span": [0, 50],
        "headers": {}, "query": "", "path": "/login",
        "body": "", "body_kind": "raw", "body_json": None,
        "existing_params": [],
    }]
    for i in range(N):
        order = i + 2
        snapshots.append({
            "snapshot_id":  f"t{order:03d}",
            "order":        order,
            "source_file":  f"t{order}.inf",
            "kept_body":    False,
            "request":  {"url": f"https://example.com/op/{i}",
                         "method": "POST", "headers": {},
                         "body": _json.dumps({"id": UUID})},
            "response": {"headers": {}, "body": ""},
        })
        requests.append({
            "step_name": f"op_{i}", "method": "POST",
            "url": f"https://example.com/op/{i}",
            "snap_token": str(order),
            "raw_span": [100 + i*20, 100 + i*20 + 19],
            "headers": {}, "query": "", "path": f"/op/{i}",
            "body":      _json.dumps({"id": UUID}),
            "body_kind": "json",
            "body_json": {"id": UUID},
            "existing_params": [],
        })

    tmp = _tempfile.mkdtemp(prefix="lr_cap_smoke_")
    parsed_path  = _os.path.join(tmp, "parsed_action.json")
    snap_path    = _os.path.join(tmp, "snapshots_merged.json")
    cand_path    = _os.path.join(tmp, "candidates.json")
    with open(parsed_path, "w", encoding="utf-8") as f:
        _json.dump({"requests": requests, "auto_headers": []}, f)
    with open(snap_path, "w", encoding="utf-8") as f:
        _json.dump({"snapshots": snapshots}, f)

    saved = (_s3.PARSED_ACTION_FILE, _s3.SNAPSHOTS_MERGED_FILE,
             _s3.CANDIDATES_FILE, _s3.ensure_lr_dirs)
    try:
        _s3.PARSED_ACTION_FILE   = parsed_path
        _s3.SNAPSHOTS_MERGED_FILE = snap_path
        _s3.CANDIDATES_FILE       = cand_path
        _s3.ensure_lr_dirs        = lambda: None
        result = _s3.run()
    finally:
        (_s3.PARSED_ACTION_FILE, _s3.SNAPSHOTS_MERGED_FILE,
         _s3.CANDIDATES_FILE, _s3.ensure_lr_dirs) = saved

    _assert(bool(result.get("ok")),
            "stage3.run() succeeded on a wide-fan-out recording",
            f"result={result!r}")

    with open(cand_path, "r", encoding="utf-8") as f:
        cdoc = _json.load(f)

    matching = [c for c in (cdoc.get("candidates") or [])
                if c.get("value") == UUID]
    _assert(len(matching) == 1,
            "exactly one collapsed candidate per (producer,value) pair",
            f"got {len(matching)} matches")
    if matching:
        cs = matching[0].get("consumers") or []
        _assert(len(cs) == N,
                f"all {N} consumers recorded after collapse "
                "(was capped to ~10 pre-fix)",
                f"got {len(cs)} consumers — late requests dropped by "
                "the pre-collapse cap")


def t_post_collapse_cap_trims_to_max_candidates() -> None:
    """The cap still has to bite — the user shouldn't see a UI with
    50,000 rows just because we moved the check. Synthesize many
    distinct (producer, value) pairs and confirm the final candidate
    list is trimmed to ``_MAX_CANDIDATES``."""
    import json as _json
    import os as _os
    import tempfile as _tempfile
    from tools.loadrunner.steps import stage3_dependency_analysis as _s3

    saved_cap = _s3._MAX_CANDIDATES
    try:
        _s3._MAX_CANDIDATES = 5  # tiny so the test is fast

        # 10 producer/consumer pairs, all with distinct UUIDs.
        snapshots = []
        requests  = []
        for i in range(10):
            uuid = f"deadbeef-{i:04x}-0000-0000-000000000000"
            order = i*2 + 1
            snapshots.append({
                "snapshot_id":  f"p{i}",
                "order":        order,
                "source_file":  f"t{order}.inf",
                "kept_body":    True,
                "request":  {"url": f"https://example.com/p/{i}",
                             "method": "POST", "headers": {}, "body": ""},
                "response": {"headers": {}, "body": _json.dumps({"id": uuid})},
            })
            requests.append({
                "step_name": f"p_{i}", "method": "POST",
                "url": f"https://example.com/p/{i}",
                "snap_token": str(order), "raw_span": [i*200, i*200+50],
                "headers": {}, "query": "", "path": f"/p/{i}",
                "body": "", "body_kind": "raw", "body_json": None,
                "existing_params": [],
            })
            corder = i*2 + 2
            snapshots.append({
                "snapshot_id":  f"c{i}",
                "order":        corder,
                "source_file":  f"t{corder}.inf",
                "kept_body":    False,
                "request":  {"url": f"https://example.com/c/{i}",
                             "method": "POST", "headers": {},
                             "body": _json.dumps({"id": uuid})},
                "response": {"headers": {}, "body": ""},
            })
            requests.append({
                "step_name": f"c_{i}", "method": "POST",
                "url": f"https://example.com/c/{i}",
                "snap_token": str(corder),
                "raw_span": [i*200+100, i*200+150],
                "headers": {}, "query": "", "path": f"/c/{i}",
                "body":      _json.dumps({"id": uuid}),
                "body_kind": "json",
                "body_json": {"id": uuid},
                "existing_params": [],
            })

        tmp = _tempfile.mkdtemp(prefix="lr_postcap_smoke_")
        parsed_path = _os.path.join(tmp, "parsed_action.json")
        snap_path   = _os.path.join(tmp, "snapshots_merged.json")
        cand_path   = _os.path.join(tmp, "candidates.json")
        with open(parsed_path, "w", encoding="utf-8") as f:
            _json.dump({"requests": requests, "auto_headers": []}, f)
        with open(snap_path, "w", encoding="utf-8") as f:
            _json.dump({"snapshots": snapshots}, f)

        saved = (_s3.PARSED_ACTION_FILE, _s3.SNAPSHOTS_MERGED_FILE,
                 _s3.CANDIDATES_FILE, _s3.ensure_lr_dirs)
        try:
            _s3.PARSED_ACTION_FILE   = parsed_path
            _s3.SNAPSHOTS_MERGED_FILE = snap_path
            _s3.CANDIDATES_FILE       = cand_path
            _s3.ensure_lr_dirs        = lambda: None
            result = _s3.run()
        finally:
            (_s3.PARSED_ACTION_FILE, _s3.SNAPSHOTS_MERGED_FILE,
             _s3.CANDIDATES_FILE, _s3.ensure_lr_dirs) = saved

        _assert(bool(result.get("ok")),
                "stage3.run() succeeded with tiny post-collapse cap",
                f"result={result!r}")

        with open(cand_path, "r", encoding="utf-8") as f:
            cdoc = _json.load(f)

        cands = cdoc.get("candidates") or []
        _assert(len(cands) == 5,
                "post-collapse cap trims to _MAX_CANDIDATES",
                f"got {len(cands)} candidates with cap=5")
        ids = [c.get("id") for c in cands]
        _assert(ids == [f"c{i:04d}" for i in range(1, 6)],
                "candidate ids are re-stamped contiguously after trim",
                f"got ids={ids!r}")
    finally:
        _s3._MAX_CANDIDATES = saved_cap


def t_looks_interesting_accepts_long_pure_digit_ids() -> None:
    """``_looks_interesting`` previously required ≥2 character
    classes, which dropped pure-digit identifiers like BlueMarble's
    ``externalId: 10033366``. Long pure-digit values now qualify so
    they can be correlated. Short pure-digit values (e.g. page
    sizes, ``42``) still get filtered out."""
    from tools.loadrunner.steps.stage3_dependency_analysis import _looks_interesting

    # Long pure-digit IDs — should now qualify.
    for v in ("10033366", "10032536", "987654321"):
        _assert(_looks_interesting(v),
                f"long pure-digit ID {v!r} qualifies",
                f"_looks_interesting returned False")
    # Short pure-digit values — still rejected (likely constants).
    for v in ("42", "100", "999"):
        _assert(not _looks_interesting(v),
                f"short pure-digit {v!r} still rejected",
                f"_looks_interesting returned True (would spam candidates)")
    # Pure-letter long values — still rejected (English words / constants).
    for v in ("homepage", "available", "pending"):
        _assert(not _looks_interesting(v),
                f"long pure-letter {v!r} still rejected",
                f"_looks_interesting returned True")


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("stage2: ducks JSON body without Content-Type",   t_stage2_ducks_body_without_content_type),
    ("stage2: honours +json Content-Types",            t_stage2_honours_plus_json_content_types),
    ("stage2: leaves non-JSON bodies as form/raw",     t_stage2_does_not_misclassify_non_json),
    ("stage2: concatenates adjacent C string literals", t_stage2_concatenates_adjacent_c_string_literals),
    ("stage2: respects comma boundaries between kv-pairs", t_stage2_does_not_merge_across_comma_boundaries),
    ("stage3: walks into JSON-in-string envelopes",    t_walk_json_recurses_into_nested_envelopes),
    ("stage3: emits deeply-nested leaves (depth 7+)",  t_walk_json_emits_deeply_nested_leaves),
    ("stage3: cap is post-collapse, not mid-loop",     t_candidate_cap_applies_after_collapse_not_during_emission),
    ("stage3: post-collapse cap trims final list",     t_post_collapse_cap_trims_to_max_candidates),
    ("stage3: long pure-digit IDs qualify",            t_looks_interesting_accepts_long_pure_digit_ids),
    ("stage3: shape sniff rejects non-JSON strings",   t_walk_json_shape_sniff_rejects_non_json_strings),
    ("stage3: unwrap budget terminates safely",        t_walk_json_unwrap_budget_terminates),
]


def main() -> int:
    print(f"== LR nested JSON-in-string smoke ({len(TESTS)} tests) ==\n")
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
