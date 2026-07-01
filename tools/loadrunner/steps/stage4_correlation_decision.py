"""Stage 4 — Correlation decision.

The user picks which Stage 3 candidates become real correlations. This step
is intentionally **stateless** at the runner level — all decision-making
happens in the UI (or in a future programmatic API). The runner just
**validates** that ``allowed_vars.json`` exists and is well-formed, so the
pipeline can fail fast before Stage 5 starts rewriting code.

Decision artefact
-----------------
``tools/loadrunner/workspace/allowed_vars.json``::

    {
      "schema": 1,
      "generated_at": "...",
      "var_count": 3,
      "vars": [
        {
          "name":              "token",          # final VuGen parameter name
          "value":             "AB12-CDEF-3456",
          "candidate_id":      "c0001",
          "source": {                            # echoed from candidates.json
            "snapshot_id":   "snapshot_1",
            "request_index": 0,
            "kind":          "json" | "text" | "header",
            "json_path":     "$.token",          # optional
            "header":        "Set-Cookie"        # when kind=header
          },
          "save_kind":         "json" | "regex" | "header",
          "save_args": {                         # backed into web_reg_save_param[_json]
            "LB":    "...",
            "RB":    "...",
            "JsonPath": "$.token",
            "Ord":   "1"
          },
          "consumers": [                         # locations the literal appears
            {"request_index": 2, "location": "body", "field": "token"},
            ...
          ]
        },
        ...
      ]
    }

The runner enforces the shape; the writer endpoint (POST /lr/save_allowed_vars)
synthesises sensible ``save_kind`` / ``save_args`` defaults when the UI
just sends ``{candidate_id, name}`` so the simplest possible UI still
produces a complete decision artefact.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from ..shared import (
    ALLOWED_VARS_FILE,
    CANDIDATES_FILE,
    SNAPSHOTS_MERGED_FILE,
    ensure_lr_dirs,
)

SCHEMA_VERSION = 13  # bumped: allowed_vars.json now carries a top-level demoted_vars[] array — the UI's "Step 7" parameterisation table promotes Stage 3 unmatched values into VuGen parameters (file/.dat, random_number, date_time, iteration_number, unique_number, group_name, vuser_id, load_generator_name). Stage 5 replaces every occurrence of the recorded literal with {PARAM_NAME} and the export bundle ships <script>.prm + <PARAM>.dat files so the script is runnable as-is. Schema 11 added concurrent_groups[] evidence; schema 12 added the parameter contract; schema 13 adds the substring-overlap demotion: when an inner candidate's value is a strict substring of another candidate's value AND they share a producer (so the inner's LB is hard-coded to a runtime-dependent prefix of the outer), the inner is moved to demoted_vars[] with a reason so the Step 4 UI can surface the demotion and the user can add a manual replacement if needed.

# Whitelist of parameter types the UI may submit. Defined here (not in
# stage 5) so validation runs at the cheapest possible point — the moment
# the user clicks Save, before Stage 5 has done any work. Any new type
# added here MUST also be handled by the .prm renderer in
# ``tools.lr_recorder.vugen_packager`` and by the file-emit branch in
# ``stage5_apply._build_vugen_export_bundle``; the smoke suite asserts
# that every entry in this list round-trips through both layers.
# ── 2026-06-25: Surface trimmed to File + Date/Time (initial
#                cleanup). 2026-06-26: Random Number restored after
#                a user requested it for vuser-id-like fields
#                (NFT_VO_<10-digit>) that need a unique-per-call
#                synthetic value without the bookkeeping of a .dat
#                file. The remaining VuGen built-ins (Iteration
#                Number, Unique Number, Group Name, Vuser ID, Load
#                Generator Name) stay removed — none of them have
#                shown up in real recordings the user has run.
#
#                Any client (UI or API) submitting one of the
#                still-removed types gets a clear warning back:
#                "unsupported param_type 'iteration_number' —
#                accepted: ['date_time', 'file', 'random_number']".
#                The validator rejects the row, the rest of
#                save_allowed_vars continues, and the parameter
#                falls through to be re-picked.
#
#                Re-enabling a removed type is a one-line change
#                here (add the string back) PLUS a matching emit
#                branch in vugen_packager._render_prm — the smoke
#                suite refuses unknown types but also has a test
#                that walks every type in this frozenset to make
#                sure both layers agree.
_VALID_PARAM_TYPES: frozenset[str] = frozenset({
    "file",          # .dat-backed (CSV); covers username, mobile,
                     # email, business-day dates, contact IDs —
                     # anything where the user supplies the row
                     # list directly.
    "date_time",     # VuGen built-in: format mask + optional offset
                     # (structured: N days + HH:MM:SS + working-day
                     # flag + prior-to-current flag). For business-
                     # day-only delivery dates, use Working Days Only.
    "random_number", # VuGen built-in: integer within [min, max]
                     # rendered through a printf-style format mask.
                     # Used for synthetic vuser IDs and request
                     # nonces where the recorded value would
                     # collide if every vuser sent it verbatim.
})

# C identifier rule for parameter names. We match VuGen's Param Name
# constraint (alnum + underscore, must not start with a digit). The UI
# enforces this client-side too; this is the server-side belt to
# match the client's braces.
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _self_heal_schema(payload: dict) -> dict:
    """Upgrade a freshly-loaded ``allowed_vars.json`` payload from an
    older schema to the current ``SCHEMA_VERSION``.

    The bumps from 12 → 13 only added OPTIONAL fields
    (``demoted_vars``, ``substring_overlaps``, ``demoted_var_count``).
    Older payloads stay completely valid under the schema-13 contract
    once we stamp these fields with empty defaults — no destructive
    rewrites needed. Mutates ``payload`` in place AND returns it so
    callers can chain ``_validate(_self_heal_schema(p))``.

    Self-heal is intentionally LIBERAL: any older schema becomes a
    schema-13 view of the same data. Newer schemas (e.g. someone
    hand-edited the file from a future build) are left alone — the
    validator below will refuse them so we don't silently lose
    fields we don't yet understand.
    """
    if not isinstance(payload, dict):
        return payload
    current = payload.get("schema")
    if current == SCHEMA_VERSION:
        return payload
    if not isinstance(current, int) or current >= SCHEMA_VERSION:
        return payload   # Newer or non-int schema — let _validate yell.
    payload.setdefault("demoted_vars",         [])
    payload.setdefault("substring_overlaps",   [])
    payload.setdefault("demoted_var_count",    len(payload["demoted_vars"]))
    payload["schema"] = SCHEMA_VERSION
    return payload


def _validate(payload: dict) -> tuple[bool, str]:
    """Return ``(ok, error_message)``. Validates BOTH the vars[] list
    (correlation picks) and header_injects[] (Case 2: snapshot-only
    request headers to add via ``web_add_header``)."""
    if not isinstance(payload, dict):
        return False, "allowed_vars.json must be a JSON object."
    if payload.get("schema") != SCHEMA_VERSION:
        return False, f"allowed_vars.json schema mismatch (expected {SCHEMA_VERSION})."
    vars_list = payload.get("vars")
    if not isinstance(vars_list, list):
        return False, "allowed_vars.json missing 'vars' list."
    names = set()
    for i, v in enumerate(vars_list):
        if not isinstance(v, dict):
            return False, f"vars[{i}] is not an object."
        for required in ("name", "value", "source", "save_kind"):
            if required not in v:
                return False, f"vars[{i}] missing '{required}'."
        nm = v["name"]
        if not isinstance(nm, str) or not nm:
            return False, f"vars[{i}].name must be a non-empty string."
        if nm in names:
            return False, f"vars[{i}].name '{nm}' is duplicated."
        names.add(nm)
    # header_injects[] is optional — older clients won't send it.
    headers_list = payload.get("header_injects") or []
    if not isinstance(headers_list, list):
        return False, "header_injects must be a list when present."
    for i, h in enumerate(headers_list):
        if not isinstance(h, dict):
            return False, f"header_injects[{i}] is not an object."
        if not h.get("header_name"):
            return False, f"header_injects[{i}] missing 'header_name'."
        if h.get("consumer", {}).get("request_index") is None:
            return False, f"header_injects[{i}] missing consumer.request_index."
    # rolling_headers[] — optional; lets us recover gracefully when an
    # older client doesn't send it.
    rolling_list = payload.get("rolling_headers") or []
    if not isinstance(rolling_list, list):
        return False, "rolling_headers must be a list when present."
    for i, r in enumerate(rolling_list):
        if not isinstance(r, dict):
            return False, f"rolling_headers[{i}] is not an object."
        for required in ("header_name", "param_name", "producers", "consumers"):
            if required not in r:
                return False, f"rolling_headers[{i}] missing '{required}'."
        if not isinstance(r.get("producers"), list):
            return False, f"rolling_headers[{i}].producers must be a list."
        if not isinstance(r.get("consumers"), list):
            return False, f"rolling_headers[{i}].consumers must be a list."
    # auto_headers[] — optional; case 4 picks.
    auto_list = payload.get("auto_headers") or []
    if not isinstance(auto_list, list):
        return False, "auto_headers must be a list when present."
    for i, a in enumerate(auto_list):
        if not isinstance(a, dict):
            return False, f"auto_headers[{i}] is not an object."
        if not a.get("header_name"):
            return False, f"auto_headers[{i}] missing 'header_name'."
    # custom_params[] — optional; case 5 picks (client-generated values).
    # Each entry is a per-iteration random parameter that Stage 5
    # converts into a C helper call + literal substitution. Missing
    # ``header_name`` would leave Stage 5 unable to find the values to
    # replace; missing ``generator`` would leave it unable to choose
    # the right C helper. Both are required.
    custom_list = payload.get("custom_params") or []
    if not isinstance(custom_list, list):
        return False, "custom_params must be a list when present."
    for i, p in enumerate(custom_list):
        if not isinstance(p, dict):
            return False, f"custom_params[{i}] is not an object."
        for required in ("name", "header_name", "generator", "values"):
            if required not in p:
                return False, f"custom_params[{i}] missing '{required}'."
        if not isinstance(p["name"], str) or not p["name"]:
            return False, f"custom_params[{i}].name must be a non-empty string."
        if p["name"] in names:
            return False, (f"custom_params[{i}].name '{p['name']}' "
                           f"collides with an existing var name.")
        names.add(p["name"])
        if not isinstance(p.get("values"), list) or not p["values"]:
            return False, (f"custom_params[{i}].values must be a non-empty "
                           f"list of recorded literal value(s) to replace.")
    # parameters[] — Step 7 parameterisation picks. Each entry promotes
    # one unmatched-dynamic-value into a VuGen parameter; Stage 5 turns
    # the recorded literal into ``{<param_name>}`` everywhere it appears
    # across the per-row consumer set, and the export bundle ships any
    # required ``<param_name>.dat`` file alongside ``Action.c``.
    parameters_list = payload.get("parameters") or []
    if not isinstance(parameters_list, list):
        return False, "parameters must be a list when present."
    for i, p in enumerate(parameters_list):
        if not isinstance(p, dict):
            return False, f"parameters[{i}] is not an object."
        for required in ("param_name", "param_type", "value", "consumers"):
            if required not in p:
                return False, f"parameters[{i}] missing '{required}'."
        pname = p["param_name"]
        if not isinstance(pname, str) or not pname:
            return False, f"parameters[{i}].param_name must be a non-empty string."
        if not _PARAM_NAME_RE.match(pname):
            return False, (f"parameters[{i}].param_name '{pname}' is not a "
                           f"valid VuGen parameter name (use letters, digits, "
                           f"and underscore; must not start with a digit).")
        if pname in names:
            return False, (f"parameters[{i}].param_name '{pname}' collides "
                           f"with an existing var/custom_param name.")
        names.add(pname)
        if p["param_type"] not in _VALID_PARAM_TYPES:
            return False, (f"parameters[{i}].param_type '{p['param_type']}' "
                           f"is not one of {sorted(_VALID_PARAM_TYPES)}.")
        if not isinstance(p.get("value"), str) or not p["value"]:
            return False, (f"parameters[{i}].value must be the recorded "
                           f"literal we replace (non-empty string).")
        if not isinstance(p.get("consumers"), list) or not p["consumers"]:
            return False, (f"parameters[{i}].consumers must list at least "
                           f"one location whose literal will be replaced.")
        # File-type rows MUST carry a non-empty rows list — Stage 5
        # writes <param_name>.dat from this. Other types either need
        # a config block (random_number / date_time / unique_number)
        # or no extra config (built-ins). Schema-validate the shape;
        # Stage 5 surfaces type-specific config issues at apply time.
        if p["param_type"] == "file":
            rows = p.get("rows")
            if not isinstance(rows, list) or not rows:
                return False, (f"parameters[{i}] is type='file' but has no "
                               f"rows[] — at minimum the recorded value must "
                               f"be present so the .dat is non-empty.")
            for ri, row in enumerate(rows):
                if not isinstance(row, str):
                    return False, (f"parameters[{i}].rows[{ri}] must be a "
                                   f"string (one row of the .dat file).")
    return True, ""


def synthesise_save_args(candidate: dict, name: str,
                         save_kind_override: str = "") -> dict:
    """Given a Stage 3 candidate, propose ``save_kind`` + ``save_args`` so
    the UI can persist a complete row with only ``{candidate_id, name}``.
    The default strategy:

      • ``kind=json``   → ``web_reg_save_param_json`` with a best-effort
        JSON path derived from the matched key (or ``$..key`` if we don't
        know the path).
      • ``kind=header`` → ``web_reg_save_param`` with LB/RB boundaries
        synthesised from the header name (``"<header>: "`` and ``"\\r\\n"``).
      • ``kind=text``   → ``web_reg_save_param`` with LB/RB best-effort
        derived from the candidate's context excerpt (chars before/after
        the matched value).

    ``save_kind_override`` (added 2026-06-19, extended 2026-06-22)
    lets the UI force a specific extractor regardless of
    ``source.kind``. Accepts ``"json"`` / ``"regex"`` / ``"regexp"``
    / ``""``. The ``"regexp"`` variant emits
    ``web_reg_save_param_regexp`` with a pattern built from the
    same LB / RB context window the LB/RB path uses, but anchored
    with a single capture group so VuGen can disambiguate cases
    where literal LB/RB strings collide with several values in the
    response body.
    """
    src = candidate.get("source", {}) or {}
    kind = src.get("kind", "text")
    # Honor the override (if any) by remapping ``kind`` BEFORE the
    # strategy fork. ``"regex"`` from the UI maps to ``"text"`` so the
    # context-window LB/RB code path runs; ``"regexp"`` is a sibling
    # kind that funnels into the ``web_reg_save_param_regexp`` emitter.
    if save_kind_override == "json":
        kind = "json"
    elif save_kind_override == "regex":
        kind = "text"
    elif save_kind_override == "regexp":
        kind = "regexp"
    value = candidate.get("value", "")
    consumer = candidate.get("consumer", {}) or {}
    field = consumer.get("field", "")
    # NotFound contract:
    # We deliberately omit ``NotFound`` from every save_args dict. The
    # LoadRunner default for both ``web_reg_save_param`` and
    # ``web_reg_save_param_json`` is ``NotFound=ERROR``, which aborts
    # the vuser with an explicit "Notification: Saving Parameter
    # ... [no value found]" message the moment the LB/RB pattern fails
    # to match. The previous default of ``NotFound=WARNING`` (used
    # before 2026-06-17) silently saved an empty string and let the
    # script continue — which is exactly what produced the user-
    # reported "p_authorization_1..4 expand to empty, next request's
    # auth header is blank, replay fails three steps later with a
    # confusing 401" footgun. Surfacing the failure at the producer
    # call is far more debuggable than chasing a silent NUL down the
    # request chain.
    if kind == "json":
        # NOTE: LoadRunner ``web_reg_save_param_json`` expects the JSONPath
        # expression under the ``QueryString=`` attribute. Earlier
        # versions of this builder emitted ``JsonPath=…`` which mdrv.exe
        # rejects with ``MERR-26396: argument is unrecognized or
        # misplaced`` at replay time. Keep the legacy ``JsonPath`` key
        # nowhere in this dict — downstream emitter formats keys as
        # ``key=value`` verbatim.
        #
        # JSONPath preference order (2026-06-19): the producer-side
        # ``source.json_path`` (set by Stage 3 when the value lives
        # in a recognised JSON key) wins over the consumer-side
        # field name. When the user forces ``save_kind=json`` on a
        # non-JSON source neither is available, so we fall back to
        # the catch-all ``$..*`` and rely on Ord disambiguation /
        # capture validation to flag the inevitable ambiguity.
        producer_path = src.get("json_path") or ""
        if producer_path:
            qs = producer_path
        elif field:
            qs = f"$..{field}"
        else:
            qs = "$..*"
        return {
            "save_kind": "json",
            "save_args": {
                "QueryString": qs,
            },
        }
    if kind == "header":
        header_name = src.get("header") or "Location"
        # ``RB`` is a REAL CR+LF byte pair, not the 4-char escape
        # sequence. ``_escape_c_string`` re-encodes it as the C
        # source form ``\r\n`` (4 source chars), which the C
        # compiler bakes back into the actual two-byte CRLF
        # terminator that real HTTP header lines use. Storing the
        # 4-char escape literal here would compile into the literal
        # chars ``\r\n`` and VuGen's byte-wise boundary search
        # would never find that in a recorded response. See
        # _smoke_lr_boundary_crlf.
        #
        # ``Search=Headers`` scopes the LB/RB scan to the response
        # header block. VuGen's default ``Search=ALL`` walks BOTH
        # headers and body — which is unsafe for header correlations
        # whose LB ("X-Auth-Token: ") might coincidentally appear
        # inside the response body (e.g. a self-describing JSON
        # payload that echoes the header name in a value). The
        # rolling-header path already emits this attribute; pinning
        # it here closes the gap for single-shot header correlations
        # promoted directly from Stage 3 candidates.
        return {
            "save_kind": "regex",
            "save_args": {
                "LB":     f"{header_name}: ",
                "RB":     "\r\n",
                "Ord":    "1",
                "Search": "Headers",
            },
        }
    # Regexp fallback: same context window the LB/RB path uses, but
    # rendered as a real regex pattern with a single capture group
    # around the value. We re.escape LB and RB so any regex
    # metacharacters in the literal context (``+ - . ?`` etc.) match
    # themselves at replay time. The capture class is intentionally
    # permissive (``[^<rb-anchor>]*`` for a single-char RB,
    # ``[\s\S]*?`` otherwise so the lazy match obeys the lazy-greedy
    # contract VuGen's regex engine uses). The user can hand-edit the
    # exported pattern after build if a tighter character class fits
    # their value better; the goal here is "uniquely capture this
    # specific occurrence and never panic if a substring also looks
    # like LB/RB".
    if kind == "regexp":
        ctx = src.get("context", "") or ""
        pos = ctx.find(value)
        lb = ctx[max(0, pos - 8):pos] if pos > 0 else ""
        rb = ctx[pos + len(value): pos + len(value) + 8] if pos != -1 else ""
        # Grow LB/RB to full word boundaries when the 8-char slice
        # cut a word in half (e.g. ``ource"`` → ``Source"``). See
        # _extend_lb_rb_to_word_boundary for the rationale.
        lb, rb = _extend_lb_rb_to_word_boundary(ctx, pos, len(value), lb, rb)
        lb_re = re.escape(lb)
        rb_re = re.escape(rb)
        if rb and len(rb) >= 1:
            # Anchored single-char class — fast and unambiguous.
            cap = f"([^{re.escape(rb[0])}]*)"
        else:
            cap = "([\\s\\S]*?)"
        pattern = lb_re + cap + rb_re if (lb_re or rb_re) else cap
        return {
            "save_kind": "regexp",
            "save_args": {
                "RegExp": pattern,
                "Group":  "1",
            },
        }
    # Text fallback: peel boundary characters from the recorded context
    # excerpt. ``context`` looks like ``"...prefix<value>suffix..."`` so we
    # take the 8 chars before the value and the 8 chars after as LB/RB.
    #
    # ``Search=Body`` makes the emitted scope explicit. VuGen's default
    # for ``web_reg_save_param`` is ``Search=ALL`` (headers + body),
    # which is broader than what our validator simulates (it defaults
    # to Body when the attribute is absent). Pinning Body here closes
    # that validator/replay drift AND protects body captures from
    # accidentally matching against header bytes that happen to
    # contain the same LB/RB pattern (a rare but real failure mode
    # when the LB is short / generic).
    ctx = src.get("context", "") or ""
    pos = ctx.find(value)
    lb = ctx[max(0, pos - 8):pos] if pos > 0 else ""
    rb = ctx[pos + len(value): pos + len(value) + 8] if pos != -1 else ""
    # If the 8-char window happened to slice a word in half, extend
    # LB leftward / RB rightward to capture the whole word. The
    # bug this avoids: a recorded context like ``"Source":"<value>",
    # "status":"OK"`` returns ``LB=ource":"`` and ``RB=,"statu"`` —
    # both partial-word boundaries that look like garbage at the
    # ``web_reg_save_param`` call site, even though they replay
    # correctly. The extension below grows them to ``LB=Source":"``
    # and ``RB=,"status"`` (or whatever the surrounding word actually
    # is). The replay semantics are unchanged because the extended
    # prefix/suffix is verbatim from the recorded body — it WAS
    # present at recording time, so it'll be present at replay
    # time. Capped at 16 extra chars per side so a long alphanumeric
    # neighbour (e.g. a base64 token) doesn't pull the whole thing
    # into the boundary.
    lb, rb = _extend_lb_rb_to_word_boundary(ctx, pos, len(value), lb, rb)
    return {
        "save_kind": "regex",
        "save_args": {
            "LB":     lb,
            "RB":     rb,
            "Ord":    "1",
            "Search": "Body",
        },
    }


# ---------------------------------------------------------------------------
# LB/RB word-boundary extension
# ---------------------------------------------------------------------------

def _is_word_char(ch: str) -> bool:
    """A single character is a "word char" iff it's a letter, digit,
    or underscore — matching Python's ``\\w`` (which the user expects
    when they say "if you see any word in LB please include it").
    Hyphens and dots are deliberately NOT word chars: a partial
    ``-foo-`` boundary is much rarer than a partial alphanumeric run
    and treating ``-`` as a boundary char produces sensible results
    for ``"data-id":"<value>"`` patterns where we genuinely want
    ``LB="data-id":"``."""
    return ch.isalnum() or ch == "_"


def _extend_lb_rb_to_word_boundary(
    ctx: str,
    value_pos: int,
    value_len: int,
    lb: str,
    rb: str,
    max_extend: int = 16,
) -> tuple[str, str]:
    """Grow ``lb`` leftward and ``rb`` rightward when the recorded
    8-char slice happened to land in the middle of a word.

    The 8-char window we use to synthesise an LB/RB pair is fixed-
    width — VuGen replays it as a literal anchor — so an unlucky
    cut produces partial-word boundaries like ``LB=ource":"`` /
    ``RB=,"statu"``. These look like garbage at the call site, and
    while they replay correctly (the recorded prefix WAS literally
    there) they regress the readability of the generated script
    and make user-side hand-edits to the boundary much harder.

    Heuristic
    ---------
    * If the FIRST character of ``lb`` is a word char AND there's a
      word char immediately to its LEFT in ``ctx``, ``lb`` is
      mid-word — walk left while word chars remain (and we're still
      inside ``ctx``), up to ``max_extend`` characters.
    * Symmetrically for ``rb``: if the LAST char is a word char AND
      there's a word char immediately to its RIGHT, walk right.

    The cap prevents a long alphanumeric neighbour (base64 tokens,
    GUIDs, etc.) from dragging an entire ~60-char run into the
    boundary. 16 chars is enough for any natural English / camelCase
    identifier and short enough that the resulting LB still fits on
    a single line in Action.c.

    Returns ``(extended_lb, extended_rb)``. Either may be the input
    string unchanged.
    """
    if not ctx or value_pos < 0 or value_len < 0:
        return lb, rb
    extended_lb = lb
    extended_rb = rb
    ctx_len = len(ctx)

    # LB extension: walk LEFT.
    lb_start = value_pos - len(lb)
    if (lb_start >= 0
            and lb               # non-empty LB
            and _is_word_char(lb[0])
            and lb_start - 1 >= 0
            and _is_word_char(ctx[lb_start - 1])):
        new_start = lb_start
        cap = max(0, lb_start - max_extend)
        while new_start - 1 >= cap and _is_word_char(ctx[new_start - 1]):
            new_start -= 1
        if new_start < lb_start:
            extended_lb = ctx[new_start:value_pos]

    # RB extension: walk RIGHT.
    rb_end = value_pos + value_len + len(rb)
    if (rb_end <= ctx_len
            and rb               # non-empty RB
            and _is_word_char(rb[-1])
            and rb_end < ctx_len
            and _is_word_char(ctx[rb_end])):
        new_end = rb_end
        cap = min(ctx_len, rb_end + max_extend)
        while new_end < cap and _is_word_char(ctx[new_end]):
            new_end += 1
        if new_end > rb_end:
            extended_rb = ctx[value_pos + value_len:new_end]

    return extended_lb, extended_rb


def _load_snapshots_by_id() -> dict[str, dict]:
    """Best-effort load of ``snapshots_merged.json`` keyed by
    ``snapshot_id``. Returns an empty dict on any read / parse failure
    so the disambiguator degrades to a no-op rather than blowing up
    the save flow."""
    if not os.path.exists(SNAPSHOTS_MERGED_FILE):
        return {}
    try:
        with open(SNAPSHOTS_MERGED_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except Exception:
        return {}
    by_id: dict[str, dict] = {}
    for s in doc.get("snapshots") or []:
        sid = s.get("snapshot_id")
        if sid:
            by_id[sid] = s
    return by_id


def _producer_haystack(snapshot: dict) -> str:
    """Return the bytes a ``web_reg_save_param`` would scan against —
    body by default, since 99% of dynamic captures are body-resident.
    Headers are handled by the dedicated header path which already
    gets a unique-per-header LB (``"<HeaderName>: "``) so it doesn't
    suffer from the LB/RB-collision bug we're fixing here."""
    return ((snapshot.get("response") or {}).get("body") or "")


def _find_all_matches(haystack: str, lb: str, rb: str,
                      max_matches: int = 200) -> list[tuple[int, str]]:
    """Find every ``LB + <captured> + RB`` occurrence in ``haystack``
    using the same lazy-greedy semantics ``web_reg_save_param`` uses
    at replay (smallest match, left-to-right). Returns
    ``[(value_start_pos, captured_value), …]`` capped to
    ``max_matches`` so we don't OOM on a body with thousands of
    look-alike fragments.

    Implementation note: we use ``str.find`` instead of ``re`` for two
    reasons. (1) LB/RB are LITERAL strings in VuGen — they're not
    regexes, so the literal find matches what mdrv.exe will do byte
    for byte. (2) Some LB/RB strings carry regex metacharacters
    (``?``, ``.``, ``+``); compiling them as regex would either error
    or produce silently-wrong results. Stays in lockstep with
    :func:`stage5_validate_captures._validate_regex_capture`.
    """
    if not haystack:
        return []
    matches: list[tuple[int, str]] = []
    cursor = 0
    h_len = len(haystack)
    lb_len = len(lb)
    rb_len = len(rb)
    while cursor < h_len and len(matches) < max_matches:
        if lb:
            lb_pos = haystack.find(lb, cursor)
        else:
            # Empty LB → match starts at the cursor (unbounded-left
            # capture). VuGen treats this as "from the beginning of
            # the search region", but for our offset-based logic the
            # cursor is sufficient.
            lb_pos = cursor
        if lb_pos < 0:
            break
        val_start = lb_pos + lb_len
        if rb:
            rb_pos = haystack.find(rb, val_start)
            if rb_pos < 0:
                break
        else:
            # Empty RB → take the rest of the string. Pathological
            # but let's not crash.
            rb_pos = h_len
        captured = haystack[val_start:rb_pos]
        matches.append((val_start, captured))
        # Step PAST the captured value so we don't infinite-loop on
        # zero-width matches and so overlapping-but-distinct
        # occurrences can both be found.
        cursor = rb_pos + max(rb_len, 1)
    return matches


def _locate_value_position(body: str, value: str, hint_context: str = "") -> int:
    """Best-effort: pick the byte offset where ``value`` lives in
    ``body`` for THIS specific candidate. When the value appears
    multiple times we use ``hint_context`` (Stage 3's
    ``source.context`` excerpt) to disambiguate. Falls back to the
    first occurrence when no hint is provided.

    Returns ``-1`` if the value isn't found at all.
    """
    if not value or not body:
        return -1
    if hint_context:
        # The hint is the ``source.context`` excerpt Stage 3 emits —
        # roughly ``"…NNN<value>MMM…"`` with 8–12 bytes of body on
        # either side of the recorded value. We disambiguate by
        # building a NEEDLE = "<bytes-before-value-in-hint><value>",
        # then searching for that needle in the body. If the hint
        # captured 8 chars of context, the needle is 8 + len(value)
        # chars long — long enough to disambiguate identical values
        # at different positions, short enough to survive minor
        # changes in the hint's tail.
        hint_idx = hint_context.find(value)
        if hint_idx > 0:
            before = hint_context[max(0, hint_idx - 12): hint_idx]
            # Strip the leading ellipsis Stage 3 sometimes adds — it
            # never appears in the body verbatim and would prevent
            # the lookup from matching anything.
            before = before.lstrip(". ")
            if before:
                needle = before + value
                found = body.find(needle)
                if found >= 0:
                    return found + len(before)
        # Fallback: single-occurrence body match.
        positions: list[int] = []
        cursor = 0
        while True:
            p = body.find(value, cursor)
            if p < 0:
                break
            positions.append(p)
            cursor = p + 1
        if not positions:
            return -1
        if len(positions) == 1:
            return positions[0]
        # Multi-occurrence + hint without usable prefix: return
        # the FIRST occurrence as a best-effort. Stage 5 capture
        # validator will flag if it picks the wrong one.
        return positions[0]
    return body.find(value)


def _try_extend_boundaries(
    body: str, value: str, pos: int, default_lb: str, default_rb: str,
    radii: tuple[int, ...] = (12, 16, 24, 32, 48, 64),
) -> tuple[str, str] | None:
    """Try to grow LB / RB outward from ``pos`` until the boundary
    PATTERN itself (independent of the captured value) matches
    ``body`` at exactly ONE position. Returns ``(new_lb, new_rb)``
    on success, or ``None`` if no extension up to the largest
    radius produces a unique LB/RB pair.

    Why uniqueness must be value-independent
    ----------------------------------------
    LoadRunner's ``web_reg_save_param`` doesn't know the recorded
    value at replay — it scans for the LB, then captures bytes up
    to the next RB. For the capture to land on THIS specific
    occurrence at replay, the LB itself must occur uniquely in the
    response (or at least: must occur at THIS position FIRST so
    Ord=1 picks it). A check like ``body.count(LB + value + RB) == 1``
    is misleading because the value is different per candidate; the
    same LB can be "unique-given-the-value" yet match every sibling
    candidate's value too.

    So we check: ``body.find(LB) == lb_start`` AND the very next RB
    after that LB lands at ``val_end``. If both, the LB+RB pair is
    unique-to-this-position and Ord=1 is provably correct.

    Honors the user's preference (2026-06-19) for "make the
    boundaries unique so Ord=1 actually means the right thing" over
    "share the LB and cherry-pick by Ord", which is fragile when
    the response order drifts at replay.
    """
    val_end = pos + len(value)
    n = len(body)
    for r in radii:
        lb_start = max(0, pos - r)
        new_lb = body[lb_start: pos]
        new_rb = body[val_end: min(n, val_end + r)]
        if not new_lb and not new_rb:
            continue
        # Two-step uniqueness check, both must hold:
        #   1. The LB must appear at THIS lb_start before any other
        #      occurrence in the body. (find returns leftmost.)
        #   2. The first RB AFTER that LB occurrence must land at
        #      val_end (= the actual end of THIS var's value), so
        #      ``web_reg_save_param`` Ord=1 captures this value.
        if new_lb:
            first_lb = body.find(new_lb)
            if first_lb != lb_start:
                continue
            # Belt-and-braces: also reject if the LB appears AGAIN
            # later in the body. Even though Ord=1 would still pick
            # the first one, a recurring LB makes the capture
            # fragile against replay-time response shape changes.
            second_lb = body.find(new_lb, first_lb + 1)
            if second_lb >= 0:
                continue
        # The first RB after our LB must close the captured region
        # at val_end — anything else means RB picks the wrong end
        # at replay. Empty RB is allowed (LR treats as "to end of
        # response"); we don't pretend that's a useful capture.
        if not new_rb:
            continue
        next_rb = body.find(new_rb, pos)
        if next_rb != val_end:
            continue
        return new_lb, new_rb
    return None


def _disambiguate_regex_captures(
    vars_list: list[dict],
    snapshots_by_id: dict[str, dict] | None = None,
) -> list[dict]:
    """Assign distinct ``Ord`` values to ``web_reg_save_param`` calls
    that share a producer + LB + RB.

    Why this exists
    ---------------
    The 2026-06-19 user report attached a screenshot of four
    consecutive ``web_reg_save_param`` calls — ``id_35`` … ``id_38``
    — all with identical ``LB="ffering/"``, ``RB="?salesCh"``,
    ``Ord="1"``. LoadRunner's ``Ord=1`` always picks the FIRST
    boundary match; with four save_params in the same prefix block
    that meant all four parameters captured the SAME value at
    replay (whatever happened to be the 1st ``ffering/<X>?salesCh``
    in the response). Three of the four were silently wrong.

    The root cause is :func:`synthesise_save_args` returning a
    hard-coded ``Ord="1"`` from the 8-byte context window. When the
    response body contains the same ``LB`` / ``RB`` literals around
    multiple distinct dynamic values (very common in list responses
    — search results, recommendation tiles, offer cards), every
    candidate ends up with the same boundaries.

    What this function does
    -----------------------
    Walk every regex-kind var that has a non-empty LB / RB and a
    known producer snapshot. Group by ``(snapshot_id, LB, RB)`` and,
    for each group of size > 1:

      1. Load the producer body and enumerate every ``LB + … + RB``
         match (in order). That's the canonical Ord index VuGen
         will use at replay.
      2. For each var in the group, find the match whose captured
         value equals the var's recorded ``value``. Set
         ``Ord = match_index + 1``.
      3. If two vars in the group share the SAME recorded value
         (rare — it means Stage 3 emitted a duplicate row), the
         second one inherits the same Ord; downstream Stage 5 will
         dedupe at apply time. We log a disambiguation warning
         either way.
      4. When a var's value is NOT among the captured matches (the
         body changed between recording and Stage 4 save, or the
         LB/RB are too aggressive), leave Ord at its existing
         value and append a ``warnings`` entry — the Stage 5
         capture validator will then mark it ``ambiguous`` /
         ``fail`` so the user sees the issue in the manifest.

    We mutate ``vars_list`` in place (each var's ``save_args["Ord"]``
    field) and return a list of warning records describing every
    change made. The records are persisted into the
    ``allowed_vars.json`` warnings stream so the UI can surface
    "N save_params had Ord auto-corrected because they shared a
    producer + LB + RB".

    Important: this only addresses CORRECTNESS at the boundary
    level. If a recording legitimately needs the same value
    captured twice (e.g. the same token re-injected into two
    requests), Stage 3 already collapses those into ONE candidate
    with multiple consumers, so we never see duplicate-value rows
    in this list.
    """
    warnings: list[dict] = []
    if snapshots_by_id is None:
        snapshots_by_id = _load_snapshots_by_id()
    # Bucket regex vars by (snapshot_id, LB, RB).
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for v in vars_list:
        if v.get("save_kind") != "regex":
            continue
        sa = v.get("save_args") or {}
        lb = sa.get("LB", "")
        rb = sa.get("RB", "")
        # An entirely-empty boundary pair would match anywhere — skip
        # rather than risk producing garbage Ord values. The header
        # path always carries a non-empty LB.
        if not lb and not rb:
            continue
        sid = (v.get("source") or {}).get("snapshot_id")
        if not sid:
            continue
        groups.setdefault((sid, lb, rb), []).append(v)

    for (sid, lb, rb), members in groups.items():
        if len(members) <= 1:
            continue   # no collision, no work
        snap = snapshots_by_id.get(sid)
        if not snap:
            # Producer body unavailable (snapshots skipped, or this
            # snapshot was dropped by Stage 1). Without the body we
            # can't determine occurrence order — fall back to a
            # left-to-right Ord assignment based on the consumer's
            # request_index so at LEAST each save_param gets a
            # distinct Ord. Warn so the user knows it's a guess.
            sorted_members = sorted(members, key=lambda v: (
                ((v.get("consumers") or [{}])[0]).get("request_index", 0)
            ))
            for i, v in enumerate(sorted_members):
                old_ord = (v.get("save_args") or {}).get("Ord", "1")
                v.setdefault("save_args", {})["Ord"] = str(i + 1)
                v.setdefault("disambiguation", {})
                v["disambiguation"]["ord_was"] = old_ord
                v["disambiguation"]["ord_now"] = str(i + 1)
                v["disambiguation"]["strategy"] = "consumer_order_fallback"
            warnings.append({
                "snapshot_id":     sid,
                "lb":              lb,
                "rb":              rb,
                "var_count":       len(members),
                "vars":            [v["name"] for v in members],
                "strategy":        "consumer_order_fallback",
                "reason":          (
                    "Producer snapshot unavailable; assigned Ord by "
                    "consumer request order. Re-run with snapshots "
                    "uploaded for an exact body-position-based Ord."
                ),
            })
            continue
        body = _producer_haystack(snap)
        if not body:
            warnings.append({
                "snapshot_id":     sid,
                "lb":              lb,
                "rb":              rb,
                "var_count":       len(members),
                "vars":            [v["name"] for v in members],
                "strategy":        "skipped_empty_body",
                "reason":          "Producer body empty; cannot disambiguate.",
            })
            continue
        all_matches = _find_all_matches(body, lb, rb)
        # Build value -> earliest-Ord lookup so a member's Ord is the
        # 1-based index of the first body match whose captured value
        # equals the member's recorded value.
        value_to_ord: dict[str, int] = {}
        for idx, (_pos, captured) in enumerate(all_matches, start=1):
            if captured not in value_to_ord:
                value_to_ord[captured] = idx
        # ── Strategy 1: extend LB / RB to make each var's boundary
        # pattern UNIQUE in the body. Preferred over Ord cherry-
        # picking because it's replay-stable: when the live response
        # changes the relative order of items (almost guaranteed in
        # any list / search / recommendation endpoint) the extended-
        # boundary capture still hits the right value, while an
        # Ord-based capture grabs whatever now sits at slot N.
        extended: dict[str, tuple[str, str]] = {}
        for v in members:
            val = v.get("value", "")
            hint = (v.get("source") or {}).get("context") or ""
            target_pos = _locate_value_position(body, val, hint)
            if target_pos < 0:
                continue
            ext = _try_extend_boundaries(
                body, val, target_pos,
                default_lb=lb, default_rb=rb,
            )
            if ext is not None:
                extended[v["name"]] = ext
        # Verify the extensions are all distinct AND each is unique
        # in the body. If any var failed to extend OR two vars
        # produced the same extension, fall through to the Ord
        # strategy for the unsolvable ones.
        ext_signatures = set()
        ext_collisions = set()
        for name, (elb, erb) in extended.items():
            sig = (elb, erb)
            if sig in ext_signatures:
                ext_collisions.add(sig)
            ext_signatures.add(sig)
        changes: list[dict] = []
        unresolved: list[str] = []
        for v in members:
            val = v.get("value", "")
            old_ord = (v.get("save_args") or {}).get("Ord", "1")
            ext = extended.get(v["name"])
            if ext is not None and (ext[0], ext[1]) not in ext_collisions:
                # Strategy 1 win: unique extended boundaries → Ord=1
                # is now meaningful and replay-safe.
                new_lb, new_rb = ext
                old_lb = (v.get("save_args") or {}).get("LB", lb)
                old_rb = (v.get("save_args") or {}).get("RB", rb)
                v.setdefault("save_args", {})["LB"] = new_lb
                v["save_args"]["RB"] = new_rb
                v["save_args"]["Ord"] = "1"
                v.setdefault("disambiguation", {})
                v["disambiguation"]["lb_was"] = old_lb
                v["disambiguation"]["lb_now"] = new_lb
                v["disambiguation"]["rb_was"] = old_rb
                v["disambiguation"]["rb_now"] = new_rb
                v["disambiguation"]["ord_was"] = old_ord
                v["disambiguation"]["ord_now"] = "1"
                v["disambiguation"]["strategy"] = "extend_boundaries"
                changes.append({
                    "name":     v["name"],
                    "value":    val,
                    "strategy": "extend_boundaries",
                    "lb_was":   old_lb,
                    "lb_now":   new_lb,
                    "rb_was":   old_rb,
                    "rb_now":   new_rb,
                })
                continue
            # Strategy 2 fallback: assign Ord by body-match order.
            new_ord = value_to_ord.get(val)
            if new_ord is None:
                unresolved.append(v["name"])
                continue
            if str(new_ord) != str(old_ord):
                v.setdefault("save_args", {})["Ord"] = str(new_ord)
                v.setdefault("disambiguation", {})
                v["disambiguation"]["ord_was"] = old_ord
                v["disambiguation"]["ord_now"] = str(new_ord)
                v["disambiguation"]["strategy"] = "body_position"
                changes.append({
                    "name":     v["name"],
                    "value":    val,
                    "strategy": "body_position",
                    "ord_was":  old_ord,
                    "ord_now":  str(new_ord),
                })
        if changes or unresolved:
            warnings.append({
                "snapshot_id":      sid,
                "lb":               lb,
                "rb":               rb,
                "var_count":        len(members),
                "vars":             [v["name"] for v in members],
                "match_count":      len(all_matches),
                "strategy":         "extend_then_ord",
                "changes":          changes,
                "unresolved":       unresolved,
                "reason":           (
                    f"{len(members)} save_params shared LB={lb!r} / RB={rb!r} "
                    f"on snapshot {sid}. Tried extending LB/RB so each is "
                    f"unique; fell back to distinct Ord values for the rest."
                ),
            })
    return warnings


def _detect_substring_overlap_pairs(
    vars_list: list[dict],
) -> list[dict]:
    """Find correlation candidates whose ``value`` is a strict substring
    of another candidate's ``value`` AND whose ``save_args.LB`` was
    drawn from inside the outer's literal.

    Why this matters
    ----------------
    Stage 3 generates one candidate per (producer, distinct value)
    tuple. When a producer's response carries a string like
    ``"href":"/foo/9230791_9230591?salesChannel=…"`` the value
    extractor happily emits TWO candidates from the same source:

      • outer  →  ``9230791_9230591``  (LB=``foo/``, RB=``?salesChannel``)
      • inner  →  ``9230591``           (LB=``9230791_``, RB=``?salesCh``)

    The inner candidate is doomed at replay because its LB
    (``9230791_``) is the leading half of the outer's value — at
    replay the outer captures a fresh value with a different prefix,
    so the inner's LB never matches and ``{deviceOfferIds}`` resolves
    to a literal string. Worse, at apply time the inner's
    substitution range OVERLAPS the outer's, so the
    reverse-application walk in Stage 5 yields the
    ``{id_2}OfferIds}`` artefact the user reported on 2026-06-19.

    Detection rule
    --------------
    Demote candidate ``B`` when ALL of these hold:

      1. There exists another candidate ``A`` such that
         ``B.value`` is a STRICT substring of ``A.value``
         (``A.value != B.value`` and ``B.value in A.value``).
      2. ``A`` and ``B`` come from the same producer
         (``source.snapshot_id`` and ``source.request_index`` agree).
      3. The chunk of ``A.value`` that sits immediately BEFORE the
         inner value is itself contained inside ``B.save_args.LB``.

         Concretely: let ``k = A.value.find(B.value)``; demote when
         ``k > 0`` and ``A.value[:k]`` ⊂ ``B.save_args.LB``. That
         prefix is the literal text the inner candidate's left
         boundary was carved from — at replay the outer's value
         will be different, the prefix won't match, and the
         inner's capture will silently fail.

    Rule (3) is the false-positive killer: legitimately distinct
    candidates that happen to share a substring (e.g. one is
    ``"id": "abc123"`` and the other is ``"version": "123"`` from a
    DIFFERENT JSON field) won't share their leading bytes, so they
    pass through. Only candidates whose LBs were physically carved
    out of the outer's literal — the actual replay-fragility
    pattern — get demoted.

    Returns
    -------
    A list of ``{"outer": <name>, "inner": <name>, "outer_value": …,
    "inner_value": …, "reason": …}`` records — one per demotion.
    """
    pairs: list[dict] = []
    for inner in vars_list:
        inner_val = (inner.get("value") or "").strip()
        if len(inner_val) < 3:
            continue
        inner_src = inner.get("source") or {}
        inner_snap = inner_src.get("snapshot_id")
        inner_ridx = inner_src.get("request_index")
        inner_lb = ((inner.get("save_args") or {}).get("LB") or "")
        if not inner_lb:
            continue
        for outer in vars_list:
            if outer is inner:
                continue
            outer_val = (outer.get("value") or "").strip()
            if not outer_val or outer_val == inner_val:
                continue
            if inner_val not in outer_val:
                continue
            outer_src = outer.get("source") or {}
            if outer_src.get("snapshot_id") != inner_snap:
                continue
            if outer_src.get("request_index") != inner_ridx:
                continue
            # Tightest signal: was the inner's LB carved from the
            # outer's value? Concretely, the chunk of the outer's
            # value that sits immediately before the inner's value
            # ("9230791_" for the id_2 / deviceOfferIds pair, "51067_"
            # for the id_4 / id_39 pair) must appear inside
            # ``inner_lb``. The LB may carry extra leading anchor
            # bytes from the recorded response (like the "g/" in
            # ``"g/51067_"``), so we use ``in`` not equality.
            inner_pos = outer_val.find(inner_val)
            if inner_pos <= 0:
                # Inner is at the very start of outer (or absent —
                # the earlier guard should have caught that). A
                # zero-length prefix is a substring of any string
                # and would yield a runaway false positive, so we
                # require at least one byte of carving evidence.
                continue
            outer_prefix = outer_val[:inner_pos]
            if outer_prefix not in inner_lb:
                continue
            pairs.append({
                "outer":        outer.get("name"),
                "inner":        inner.get("name"),
                "outer_value":  outer_val,
                "inner_value":  inner_val,
                "outer_id":     outer.get("candidate_id"),
                "inner_id":     inner.get("candidate_id"),
                "inner_lb":     inner_lb,
                "snapshot_id":  inner_snap,
                "request_index": inner_ridx,
                "reason": (
                    f"The inner candidate's value is a strict substring "
                    f"of '{outer.get('name')}' (`{inner_val}` ⊂ "
                    f"`{outer_val}`) and shares the same producer. "
                    f"Its boundary `LB={inner_lb!r}` was carved out of "
                    f"the outer literal, so at replay the LB will not "
                    f"match (the outer's prefix is itself dynamic) and "
                    f"`{{{inner.get('name')}}}` would resolve to an "
                    f"empty / literal string. Demoted to keep the "
                    f"generated script replay-safe; '{outer.get('name')}' "
                    f"covers every occurrence of this value in the URL "
                    f"path / query."
                ),
            })
            # An inner candidate is demoted by any outer; one match is
            # enough — record it and move on so we don't double-list.
            break
    return pairs


def detect_substring_overlap_in_candidates(
    candidates: list[dict],
) -> tuple[list[dict], list[dict]]:
    """Pre-Stage-4 variant of :func:`_detect_substring_overlap_pairs`
    that works on RAW candidates straight out of ``candidates.json``
    (i.e. before ``save_args`` are computed).

    Why a separate function
    -----------------------
    The post-save detector needs ``save_args.LB`` to verify that the
    inner candidate's left boundary was carved out of the outer
    literal. At candidate-listing time (``/lr/candidates`` handler)
    those save_args don't exist yet — they're synthesised by
    :func:`_compute_save_args` only when the user clicks "Save
    selection". Running the post-save detector here would be a
    no-op (every candidate has empty LB).

    What we use instead
    -------------------
    Stage 3 attaches ``source.context`` to every candidate — a short
    string excerpt showing where the value was found in the
    producer's body. For the substring-overlap pattern (a single
    underlying literal that the value extractor split into a long +
    short pair), the inner candidate's ``context`` will physically
    contain the outer's full value:

        outer.value   = "9230791_9230591"
        inner.value   = "9230591"
        inner.context = "...href=\"/foo/9230791_9230591?...\""
                                         ^^^^^^^^^^^^^^^^
                                         outer.value lives inside

    Demotion rule
    -------------
    Demote candidate ``B`` when ALL hold:

      1. ``B.value`` is a strict substring of some other candidate
         ``A.value`` (``A.value != B.value``, ``B.value in A.value``).
      2. ``A`` and ``B`` share a producer (``source.snapshot_id``
         and ``source.request_index`` agree). They came from the
         same response, so they're describing the same byte stream.
      3. ``A.value`` appears verbatim inside ``B.source.context``.
         That's the smoking gun — the inner was extracted from a
         context that ALSO contained the outer literal, which
         means at replay the outer is the canonical capture and
         the inner is a doomed substring of it.

    Rule (3) is the false-positive killer. Two legitimately-distinct
    candidates from the same JSON body (e.g. ``"orderId":
    "9230791_9230591"`` AND ``"productId": "9230591"`` from a
    different field) will have different contexts; the inner's
    context will NOT contain the outer's value. So they pass.

    Returns
    -------
    ``(survivors, suppressed)`` — the candidate list pruned of the
    substring inners, plus a parallel list of the dropped rows
    (each enriched with ``overlap_outer_id`` / ``overlap_outer_value``
    / ``overlap_reason`` so the UI can render an "N hidden because
    already covered by X" banner).
    """
    survivors: list[dict] = []
    suppressed: list[dict] = []
    # Build an index keyed by (snapshot_id, request_index) so we
    # only compare candidates that share a producer. Stage 3 can emit
    # hundreds of candidates on a real telco recording; an O(N^2)
    # scan over the whole list would be prohibitive. The producer
    # bucket is typically <20 candidates.
    by_producer: dict[tuple, list[dict]] = {}
    for cand in candidates:
        src = cand.get("source") or {}
        key = (src.get("snapshot_id"), src.get("request_index"))
        by_producer.setdefault(key, []).append(cand)

    for cand in candidates:
        inner_val = (cand.get("value") or "").strip()
        # Same lower-bound guard as the post-save detector: 3 chars
        # is the minimum-credible dynamic value (anything shorter
        # is almost certainly a flag / type tag and would generate
        # false positives en masse).
        if len(inner_val) < 3:
            survivors.append(cand)
            continue
        src = cand.get("source") or {}
        producer_key = (src.get("snapshot_id"), src.get("request_index"))
        peers = by_producer.get(producer_key, [])
        # Stage 3 stores the snippet under ``context`` on the source
        # object; some older runs put it at the top level instead, so
        # check both. Either way it's the byte excerpt around the
        # extracted value — exactly what we need to verify carving.
        ctx = (src.get("context") or cand.get("context") or "")
        outer_match: dict | None = None
        for peer in peers:
            if peer is cand:
                continue
            outer_val = (peer.get("value") or "").strip()
            if not outer_val or outer_val == inner_val:
                continue
            if inner_val not in outer_val:
                continue
            # Producer check is implicit (same bucket key), but the
            # context check is the false-positive killer: was the
            # inner literally extracted from a snippet that ALSO
            # contained the full outer value? If yes, the outer is
            # the canonical capture and the inner is a doomed
            # substring of it.
            if outer_val and outer_val in ctx:
                outer_match = peer
                break
        if outer_match is None:
            survivors.append(cand)
            continue
        # Annotate the suppressed row with provenance so the UI can
        # tell the user "deviceOfferIds hidden because id_2 already
        # captures the whole 9230791_9230591 literal".
        dropped = dict(cand)
        outer_val = (outer_match.get("value") or "").strip()
        dropped["overlap_outer_id"] = outer_match.get("id")
        dropped["overlap_outer_value"] = outer_val
        dropped["overlap_outer_name_suggestion"] = (
            outer_match.get("name_suggestion") or ""
        )
        dropped["overlap_reason"] = (
            f"This candidate's value ({inner_val!r}) is the trailing "
            f"part of another candidate's value ({outer_val!r}) from "
            f"the same response, and the surrounding context shows "
            f"the longer value was the actual literal in the body. "
            f"Capturing the full value via the outer candidate is "
            f"replay-safe; capturing only the trailing fragment "
            f"would fail at replay because its left boundary was "
            f"carved from the outer's leading bytes."
        )
        suppressed.append(dropped)
    return survivors, suppressed


def save_allowed_vars(selections: list[dict],
                      header_selections: list[dict] | None = None,
                      rolling_header_selections: list[dict] | None = None,
                      recommended_helpers: list[str] | None = None,
                      auto_header_selections: list[dict] | None = None,
                      client_generated_selections: list[dict] | None = None,
                      polling_loop_selections: list[dict] | None = None,
                      concurrent_group_selections: list[dict] | None = None,
                      parameter_selections: list[dict] | None = None) -> dict:
    """Persist user selections. Two input arrays:

    ``selections`` — correlation picks. Each item accepts EITHER a full
    row (must include ``name``, ``value``, ``source``, ``save_kind``) OR
    a short form (``candidate_id`` + optional ``name``) which we expand
    against ``candidates.json``.

    ``header_selections`` — Case 2 picks. Each item is either:
      • ``{header_id, header_name?, value?, name?, correlate_with?}`` —
        the short form. ``header_id`` is the ``"h0042"`` id emitted by
        stage 3; we look the rest up in ``candidates.json``.
      • A full row with ``header_name`` + ``value`` + ``consumer`` already
        populated — used when the UI lets the user manually add an
        adhoc header that wasn't in stage 3's output.

    ``correlate_with`` (when present) is the name of a correlation var
    from ``selections`` — stage 5 will emit ``{name}`` instead of the
    hard-coded literal value when injecting the header.

    Returns the standard pipeline result envelope.
    """
    ensure_lr_dirs()
    if not os.path.exists(CANDIDATES_FILE):
        return {"ok": False,
                "error": "candidates.json missing — run Stage 3 first."}
    with open(CANDIDATES_FILE, "r", encoding="utf-8") as f:
        candidates_doc = json.load(f)
    cand_by_id = {c["id"]: c for c in candidates_doc.get("candidates", [])}
    header_cand_by_id = {h["id"]: h for h in candidates_doc.get("missing_headers", [])}
    rolling_cand_by_id = {r["id"]: r for r in candidates_doc.get("rolling_headers", [])}
    auto_cand_by_id    = {a["id"]: a for a in candidates_doc.get("auto_headers", [])}
    client_gen_cand_by_id = {
        g["id"]: g for g in candidates_doc.get("client_generated", [])
    }
    polling_cand_by_id = {
        p["id"]: p for p in candidates_doc.get("polling_loops", [])
    }
    concurrent_cand_by_id = {
        g["id"]: g for g in candidates_doc.get("concurrent_groups", [])
    }

    vars_list: list[dict] = []
    name_counts: dict[str, int] = {}
    warnings: list[str] = []
    for sel in (selections or []):
        if not isinstance(sel, dict):
            warnings.append(f"Skipped non-object selection: {sel!r}")
            continue
        if "candidate_id" in sel and sel["candidate_id"] in cand_by_id:
            cand = cand_by_id[sel["candidate_id"]]
            name = (sel.get("name") or cand.get("name_suggestion") or "").strip()
            if not name:
                warnings.append(f"Skipped {sel['candidate_id']}: no name.")
                continue
            override = (sel.get("save_kind_override") or "").strip().lower()
            if override and override not in ("json", "regex", "regexp"):
                warnings.append(
                    f"Ignored unknown save_kind_override "
                    f"{override!r} for {sel['candidate_id']}; using auto."
                )
                override = ""
            args = synthesise_save_args(cand, name,
                                        save_kind_override=override)
            if override:
                warnings.append(
                    f"Forced save_kind={args['save_kind']} for '{name}' "
                    f"per UI override (was source.kind="
                    f"{(cand.get('source') or {}).get('kind')})."
                )
            # Forward the FULL consumer list. Stage 3 now emits one
            # candidate per (producer, value) tuple with every
            # downstream consumer attached, so one save_param + N
            # replacements is the correct outcome. Older candidate
            # blobs (pre-collapse) only carry ``consumer`` singular —
            # fall back so we don't break replays of stale workspaces.
            consumers_full = cand.get("consumers") or [cand["consumer"]]
            vars_list.append({
                "name":          name,
                "value":         cand["value"],
                "candidate_id":  cand["id"],
                "source":        cand["source"],
                "save_kind":     args["save_kind"],
                "save_args":     args["save_args"],
                "consumers":     consumers_full,
            })
        else:
            # Long-form row provided directly.
            for req in ("name", "value", "source", "save_kind"):
                if req not in sel:
                    warnings.append(f"Skipped row missing '{req}'.")
                    break
            else:
                vars_list.append({**sel,
                                  "save_args": sel.get("save_args", {})})

    # Disambiguate duplicate names (the UI shouldn't allow this but we
    # accept it defensively).
    final: list[dict] = []
    for v in vars_list:
        nm = v["name"]
        if nm in name_counts:
            name_counts[nm] += 1
            v["name"] = f"{nm}_{name_counts[nm]}"
            warnings.append(f"Renamed duplicate '{nm}' → '{v['name']}'.")
        else:
            name_counts[nm] = 0
        final.append(v)

    # ── Substring-overlap demotion (schema 13) ──────────────────────
    # Two correlation candidates whose values overlap (one is a
    # strict substring of the other) AND who share a producer cannot
    # both correlate cleanly. The shorter (inner) candidate's LB is
    # always carved from the outer's literal, so it's hard-coded to
    # a runtime value and will fail to capture at replay. Worse, at
    # apply time both candidates queue replacement ops at overlapping
    # byte ranges, which produces the ``{id_2}OfferIds}`` artefact
    # the user reported on 2026-06-19. Demote the inner here so the
    # generated script never sees the broken save_param and the
    # apply-pass overlap-dedup never fires for these pairs.
    overlap_pairs = _detect_substring_overlap_pairs(final)
    demoted_vars: list[dict] = []
    if overlap_pairs:
        demoted_names = {p["inner"] for p in overlap_pairs}
        survivors: list[dict] = []
        demoted_lookup = {p["inner"]: p for p in overlap_pairs}
        for v in final:
            if v["name"] in demoted_names:
                pair = demoted_lookup[v["name"]]
                # Stamp the demotion details onto the var record so
                # the UI / audit can surface "why" alongside "what",
                # then file it in demoted_vars[] (kept out of vars[]
                # so Stage 5 never emits a save_param for it).
                demoted = dict(v)
                demoted["overlap_warning"] = {
                    "outer_name":  pair["outer"],
                    "outer_value": pair["outer_value"],
                    "outer_id":    pair["outer_id"],
                    "inner_lb":    pair["inner_lb"],
                    "kind":        "substring_of_outer_value",
                    "reason":      pair["reason"],
                }
                demoted_vars.append(demoted)
                warnings.append(
                    f"Demoted '{v['name']}' (value={v.get('value')!r}) — "
                    f"strict substring of '{pair['outer']}' "
                    f"(value={pair['outer_value']!r}); the save_param "
                    f"boundary would be unstable at replay. Use "
                    f"'{pair['outer']}' for substitution and add a "
                    f"manual extract via Step 7 if you need just the "
                    f"trailing segment."
                )
            else:
                survivors.append(v)
        final = survivors

    # ── Ord disambiguation for colliding LB/RB groups (schema 14) ──
    # Multiple ``web_reg_save_param`` calls that share a producer +
    # LB + RB all default to ``Ord=1``, which means each save_param
    # captures the SAME first match — three of every four parameters
    # end up wrong at replay (user report 2026-06-19, screenshot of
    # ``id_35``…``id_38``). Re-derive each save_param's Ord from the
    # producer body so each captures its OWN recorded value. See
    # :func:`_disambiguate_regex_captures` for full rationale.
    disambig_warnings = _disambiguate_regex_captures(final)
    if disambig_warnings:
        for dw in disambig_warnings:
            changes = dw.get("changes") or []
            if changes:
                warnings.append(
                    f"Disambiguated {len(changes)} save_param Ord(s) on "
                    f"snapshot {dw.get('snapshot_id')} (LB={dw.get('lb')!r}, "
                    f"RB={dw.get('rb')!r}) — these had collided on Ord=1."
                )
            unresolved = dw.get("unresolved") or []
            if unresolved:
                warnings.append(
                    f"Could not resolve Ord for {len(unresolved)} save_param(s) "
                    f"on snapshot {dw.get('snapshot_id')} — values not present "
                    f"in producer body matches. Stage 5 capture validator will "
                    f"flag these."
                )

    # ── Header injects (Case 2) ────────────────────────────────────
    header_injects: list[dict] = []
    valid_var_names = {v["name"] for v in final}
    # Custom params are processed AFTER header_injects below, but a
    # cross-link from missing-headers may want to reference them by
    # name. Peek the selections so the validator below recognises a
    # custom_param name as a legitimate ``correlate_with`` target.
    for _gsel in (client_generated_selections or []):
        if not isinstance(_gsel, dict):
            continue
        _gid = _gsel.get("client_generated_id") or _gsel.get("id")
        _cand = client_gen_cand_by_id.get(_gid) if _gid else None
        if _cand is None:
            continue
        _candidate_name = (
            _gsel.get("name") or _cand.get("suggested_name") or ""
        ).strip()
        if _candidate_name:
            valid_var_names.add(_candidate_name)
    # Track client_generated candidates that we auto-pull in through
    # missing-header cross-links, so the wire-up doesn't dangle when
    # the user only ticks the missing-header row. Maps generated_id →
    # resolved param name. After the loop we synthesise matching
    # entries in client_generated_selections if the user didn't.
    auto_pulled_cg: dict[str, str] = {}
    for hsel in (header_selections or []):
        if not isinstance(hsel, dict):
            warnings.append(f"Skipped non-object header selection: {hsel!r}")
            continue
        # Short form: look up by header_id and EXPAND across every
        # consumer the collapsed candidate covers. Stage 5 still gets
        # one ``header_injects`` entry per Action.c request that needs
        # the snippet — so the rewriter stays simple (no per-row
        # consumer-loop logic at apply time) while the UI gets to
        # show a single tick-box for "User-Agent across 102 requests".
        if "header_id" in hsel and hsel["header_id"] in header_cand_by_id:
            hc = header_cand_by_id[hsel["header_id"]]
            # Resolve the correlate_with link once for the whole group.
            correlate_with = (hsel.get("correlate_with") or "").strip()
            # Auto-link from Stage 3's client_generated_link metadata —
            # if the user didn't explicitly pick a var AND Stage 3
            # cross-linked this row to a client-generated param, wire
            # them together. The user can still override by passing
            # ``correlate_with`` explicitly. Without this auto-wire,
            # Stage 5 would inject the recorded literal alongside the
            # client-generated helper, leaving the script using a
            # stale value while the helper sits unused.
            if not correlate_with:
                cg_link = hc.get("client_generated_link") or {}
                cg_param = (cg_link.get("param_name") or "").strip()
                cg_id = (cg_link.get("id") or "").strip()
                if cg_param:
                    # The client-generated param lives in custom_params,
                    # which Stage 5 resolves by name independently from
                    # vars[]. We accept the link even though the name
                    # isn't in valid_var_names — Stage 5 will produce
                    # ``"{<param>}"`` literally and lr_save_string will
                    # have populated the slot at runtime.
                    correlate_with = cg_param
                    valid_var_names.add(cg_param)
                    if cg_id:
                        auto_pulled_cg[cg_id] = cg_param
                    warnings.append(
                        f"Auto-linked header '{hc['header_name']}' "
                        f"to client-generated param '{cg_param}'."
                    )
            elif correlate_with not in valid_var_names:
                # Allow correlate_with to point at custom_params too —
                # we no longer hard-fail when the name isn't a vars[]
                # entry, since Stage 5 resolves both vars and
                # custom_params via lr_save_string slots.
                cg_link = hc.get("client_generated_link") or {}
                if (cg_link.get("param_name") or "").strip() != correlate_with:
                    warnings.append(
                        f"Header '{hc['header_name']}' references unknown var "
                        f"'{correlate_with}' — falling back to a constant value."
                    )
                    correlate_with = ""
            # Pre-collapse candidates only carry ``consumer`` singular;
            # fall back so old workspace replays don't crash.
            consumers_list = hc.get("consumers") or [hc["consumer"]]
            # The UI MAY supply a single ``value`` override on the
            # selection — when it does, that wins for every consumer
            # (the user explicitly picked one value to use script-wide).
            # Otherwise we use each consumer's own recorded value so
            # rotating headers like ``x-dtpc`` get exactly the bytes
            # the browser sent for that specific request.
            value_override = hsel.get("value")
            fallback_value = hc.get("value", "")
            for cons in consumers_list:
                per_cons_value = (cons.get("value") if isinstance(cons, dict) else None)
                effective_value = (
                    value_override
                    if value_override is not None
                    else (per_cons_value if per_cons_value is not None else fallback_value)
                )
                header_injects.append({
                    "header_name":    hsel.get("header_name") or hc["header_name"],
                    "value":          effective_value,
                    "consumer":       cons,
                    "source":         hc.get("source"),
                    "header_id":      hc["id"],
                    "correlate_with": correlate_with or None,
                    # Forward Stage 3's static-auth-token warning so
                    # Stage 5 can emit a /* WARNING */ comment in
                    # Action_correlated.c. Only present when the row
                    # was tagged in Stage 3 — usually None.
                    "warning":        hc.get("warning"),
                })
            continue

        # Long form: caller already specified header_name + a single
        # consumer. We accept it as-is for back-compat with adhoc UI
        # additions, but the standard path is the header_id branch above.
        if not hsel.get("header_name") or not hsel.get("consumer"):
            warnings.append(
                f"Skipped header row missing 'header_name' or 'consumer': {hsel!r}"
            )
            continue
        row = {
            "header_name": hsel["header_name"],
            "value":       hsel.get("value", ""),
            "consumer":    hsel["consumer"],
            "source":      hsel.get("source"),
        }
        correlate_with = (hsel.get("correlate_with") or "").strip()
        if correlate_with and correlate_with not in valid_var_names:
            warnings.append(
                f"Header '{row['header_name']}' references unknown var "
                f"'{correlate_with}' — falling back to a constant value."
            )
            correlate_with = ""
        row["correlate_with"] = correlate_with or None
        header_injects.append(row)

    # ── Rolling-header selections (Case 3) ─────────────────────────
    # Each accepted entry expands at Stage-5 apply time into:
    #   • N × ``web_reg_save_param`` calls (one before each producer
    #     request) — same parameter name, so VuGen re-captures the
    #     latest value on every refresh.
    #   • M × ``web_add_header`` calls (one before each consumer) using
    #     ``{<param>}`` so the script always replays the most-recently
    #     captured value.
    # We persist the full producer + consumer lists here so Stage 5
    # doesn't have to re-load candidates.json.
    rolling_picks: list[dict] = []
    for rsel in (rolling_header_selections or []):
        if not isinstance(rsel, dict):
            warnings.append(f"Skipped non-object rolling selection: {rsel!r}")
            continue
        rid = rsel.get("rolling_id") or rsel.get("id")
        cand = rolling_cand_by_id.get(rid) if rid else None
        if not cand:
            warnings.append(
                f"Skipped rolling selection {rsel!r}: unknown rolling_id."
            )
            continue
        name = (rsel.get("name") or cand.get("param_name") or "").strip()
        if not name:
            warnings.append(f"Skipped rolling {rid}: no parameter name.")
            continue
        if name in valid_var_names:
            # Same name as an accepted correlation var — namespace it
            # to keep Stage 5's name-lookup unambiguous.
            warnings.append(
                f"Rolling header '{cand['header_name']}' wanted name "
                f"'{name}' but it collides with an existing variable — "
                f"renaming to '{name}_h'."
            )
            name = name + "_h"
        rolling_picks.append({
            "rolling_id":   cand["id"],
            "header_name":  cand["header_name"],
            "param_name":   name,
            "chain_kind":   cand.get("chain_kind"),
            "boundary":     cand.get("boundary"),  # may be None for body chains
            "producers":    cand.get("producers", []),
            "consumers":    cand.get("consumers", []),
            "manual_review_note": cand.get("manual_review_note"),
        })
        valid_var_names.add(name)

    # Recommended boilerplate helpers — flat list of stable keys
    # (validated by Stage 5 against its registry). We don't enrich
    # here because the registry is the single source of truth for what
    # snippet to emit.
    helpers = []
    for h in (recommended_helpers or []):
        if isinstance(h, str) and h.strip():
            helpers.append(h.strip())

    # ── Auto-header picks (Case 4) ─────────────────────────────────
    # The UI sends ``{auto_header_id, value?}`` short forms; we look
    # up the candidate to recover header_name + the recorder-derived
    # value. The user MAY override the value (rare — the recorded
    # value is almost always right) but typically just ticks the box.
    auto_headers_out: list[dict] = []
    for asel in (auto_header_selections or []):
        if not isinstance(asel, dict):
            warnings.append(f"Skipped non-object auto-header selection: {asel!r}")
            continue
        aid = asel.get("auto_header_id") or asel.get("id")
        cand = auto_cand_by_id.get(aid) if aid else None
        if not cand:
            warnings.append(
                f"Skipped auto-header selection {asel!r}: unknown id."
            )
            continue
        value = (asel.get("value") if asel.get("value") is not None
                 else cand.get("value", ""))
        auto_headers_out.append({
            "auto_header_id": cand["id"],
            "header_name":    cand["header_name"],
            "value":          value,
            "prevalence":     cand.get("prevalence"),
            "stability":      cand.get("stability"),
        })

    # ── Client-generated parameter picks (Case 5) ─────────────────
    # The UI sends ``{client_generated_id, name?, generator?, values?}``
    # short forms; we look up each candidate to recover the recorded
    # values that need to be replaced in Action.c. Each accepted entry
    # expands at Stage-5 apply time into:
    #   • One ``lr_save_string(<gen>(buf), "<name>")`` call at the top
    #     of ``Action()`` (per-iteration scope) — fresh value every loop.
    #   • One ``perfstudio_*`` helper function emitted ONCE at the
    #     bottom of Action.c (Stage 5 dedupes by ``generator``).
    #   • N literal-replacement ops: every occurrence of any value in
    #     ``values`` becomes ``{<name>}`` inside ``web_add_header(...)``
    #     calls for the matching header_name.
    custom_params: list[dict] = []
    for gsel in (client_generated_selections or []):
        if not isinstance(gsel, dict):
            warnings.append(f"Skipped non-object client-generated selection: {gsel!r}")
            continue
        gid = gsel.get("client_generated_id") or gsel.get("id")
        cand = client_gen_cand_by_id.get(gid) if gid else None
        if not cand:
            warnings.append(
                f"Skipped client-generated selection {gsel!r}: unknown id."
            )
            continue
        # Resolve the parameter name. UI may rename via ``name`` override;
        # otherwise use the auto-suggested ``context_id_1`` style.
        name = (gsel.get("name") or cand.get("suggested_name") or "").strip()
        if not name:
            warnings.append(f"Skipped client-generated {gid}: no parameter name.")
            continue
        if name in valid_var_names:
            warnings.append(
                f"Client-generated param '{cand['header_name']}' wanted "
                f"name '{name}' but it collides with an existing variable — "
                f"renaming to '{name}_g'."
            )
            name = name + "_g"
        # Generator: usually inherited from the candidate (the detector
        # picked the right helper based on the value's pattern), but the
        # UI MAY override (e.g. switch hex32 → uuid4 if a future
        # version exposes it). Validate against the known set so a
        # typo doesn't propagate to Stage 5 as a missing-helper crash.
        generator = (gsel.get("generator") or cand.get("generator") or "").strip()
        if generator not in ("random_hex_32",):
            warnings.append(
                f"Client-generated '{name}' has unknown generator "
                f"'{generator}' — defaulting to random_hex_32."
            )
            generator = "random_hex_32"
        # Scope: per-iteration is the only supported value today; UI
        # places the slot for future per-VUser support without
        # breaking the schema.
        scope = (gsel.get("scope") or cand.get("scope") or "per_iteration").strip()
        if scope not in ("per_iteration", "per_vuser"):
            warnings.append(
                f"Client-generated '{name}' has unknown scope '{scope}' — "
                f"defaulting to per_iteration."
            )
            scope = "per_iteration"
        # Values to replace. The UI MAY override (e.g. user types extra
        # values they want covered) but the standard path uses the
        # candidate's recorded value as the single value-to-replace.
        values_override = gsel.get("values")
        if isinstance(values_override, list) and values_override:
            values = [str(v) for v in values_override if isinstance(v, str) and v]
        else:
            values = [cand["value"]] if cand.get("value") else []
        if not values:
            warnings.append(
                f"Client-generated '{name}': no values to replace — skipping."
            )
            continue
        custom_params.append({
            "client_generated_id": cand["id"],
            "name":         name,
            "header_name":  cand["header_name"],
            "generator":    generator,
            "scope":        scope,
            "values":       values,
            "consumers":    cand.get("consumers") or [],
        })
        valid_var_names.add(name)

    # Auto-pull client_generated candidates that header_injects linked
    # to but the user didn't explicitly tick. Without this, Stage 5
    # would emit ``web_add_header(..., "{context_id_2}")`` referencing
    # a slot that was never filled by ``lr_save_string`` — replays
    # would send the literal string ``{context_id_2}`` to the server.
    explicit_cg_ids = {p["client_generated_id"] for p in custom_params}
    for cg_id, resolved_name in auto_pulled_cg.items():
        if cg_id in explicit_cg_ids:
            continue
        cand = client_gen_cand_by_id.get(cg_id)
        if cand is None:
            continue
        custom_params.append({
            "client_generated_id": cand["id"],
            "name":         resolved_name,
            "header_name":  cand["header_name"],
            "generator":    cand.get("generator") or "random_hex_32",
            "scope":        cand.get("scope") or "per_iteration",
            "values":       [cand["value"]] if cand.get("value") else [],
            "consumers":    cand.get("consumers") or [],
            "auto_pulled":  True,
        })
        warnings.append(
            f"Auto-included client-generated '{resolved_name}' so the "
            f"missing-header link has a populated slot at replay time."
        )

    # ── Polling-loop selections (Case 6) ──────────────────────────
    #
    # The UI sends ``{polling_loop_id, success_terminals?, max_iterations?,
    # interval_seconds?, fail_on_timeout?}``. Anything the user didn't
    # override falls back to the value Stage 3 inferred. We don't try
    # to invent a polling-loop entry from thin air — the Stage 3
    # detector is the only authoritative source for which runs in the
    # recording look like polling.
    polling_loops_out: list[dict] = []
    seen_pids: set[str] = set()
    for psel in (polling_loop_selections or []):
        if not isinstance(psel, dict):
            warnings.append(f"Skipped non-object polling selection: {psel!r}")
            continue
        pid = psel.get("polling_loop_id") or psel.get("id")
        if not pid or pid not in polling_cand_by_id:
            warnings.append(f"Polling loop '{pid}' not in Stage 3 output — skipping.")
            continue
        if pid in seen_pids:
            warnings.append(f"Duplicate polling-loop selection '{pid}' — skipping.")
            continue
        seen_pids.add(pid)
        cand = polling_cand_by_id[pid]

        # User-edited fields (with sane fallbacks). The terminal-values
        # list MUST be non-empty — a polling loop with no break
        # conditions will spin forever, so refuse to forward a row that
        # would generate that.
        raw_terms = psel.get("success_terminals")
        if raw_terms is None:
            raw_terms = cand.get("success_terminals") or []
        if not isinstance(raw_terms, list):
            warnings.append(
                f"Polling loop '{pid}': success_terminals must be a list — "
                f"falling back to detector default {cand.get('success_terminals')!r}."
            )
            raw_terms = cand.get("success_terminals") or []
        success_terms = [str(t).strip() for t in raw_terms if str(t).strip()]
        if not success_terms:
            warnings.append(
                f"Polling loop '{pid}': no success terminal value(s) — skipping. "
                f"At least one must be specified or the loop would never break."
            )
            continue

        try:
            max_iter = int(psel.get("max_iterations",
                                    cand.get("max_iterations") or 60))
        except (TypeError, ValueError):
            max_iter = int(cand.get("max_iterations") or 60)
        max_iter = max(1, min(max_iter, 1000))  # clamp sanity range

        try:
            interval = float(psel.get("interval_seconds",
                                      cand.get("interval_seconds_default") or 1))
        except (TypeError, ValueError):
            interval = float(cand.get("interval_seconds_default") or 1)
        interval = max(0.05, min(interval, 60.0))  # 50ms .. 60s

        polling_loops_out.append({
            "polling_loop_id":     cand["id"],
            "step_name":           cand.get("step_name") or "",
            "url":                 cand.get("url") or "",
            "method":              cand.get("method") or "",
            "first_request_index": cand.get("first_request_index"),
            "status_path":         cand.get("status_path") or "",
            "status_lb":           cand.get("status_lb") or "",
            "status_rb":           cand.get("status_rb") or ",",
            "success_terminals":   success_terms,
            "max_iterations":      max_iter,
            "interval_seconds":    interval,
            "poll_count_observed": cand.get("poll_count"),
            "param_name":          (psel.get("param_name") or
                                    f"poll_status_{cand['id']}").strip(),
        })

    # ── Concurrent-group selections (Case 7) ──────────────────────
    #
    # Each item is ``{concurrent_group_id, accept?: bool}``. Default is
    # accept=True (auto-wrap policy chosen at design time). The UI may
    # later let the user UN-wrap a group — passing accept=False here
    # drops that group from the emit list. We always validate the id
    # against Stage 3's output; an unknown id is a programming error,
    # not a user-recoverable warning, so we surface it in ``warnings``
    # and skip the row.
    #
    # AUTO-INCLUSION POLICY: when ``concurrent_group_selections`` is
    # ``None`` (the caller didn't say anything about concurrency at all,
    # which is the common case until the UI exists), we forward EVERY
    # concurrent group from candidates.json as accepted. This matches
    # the "auto-wrap detected groups" UX the user picked: detection +
    # emission happen by default; an explicit caller is required to
    # un-wrap a group.
    concurrent_groups_out: list[dict] = []
    seen_cgs: set[str] = set()

    def _emit_concurrent_group(cand: dict) -> None:
        request_indexes = cand.get("request_indexes") or []
        if not (isinstance(request_indexes, list)
                and len(request_indexes) >= 2
                and all(isinstance(r, int) for r in request_indexes)):
            warnings.append(
                f"Concurrent group '{cand.get('id')}' has no usable "
                f"request_indexes — skipping."
            )
            return
        concurrent_groups_out.append({
            "concurrent_group_id": cand["id"],
            "request_indexes":     list(request_indexes),
            "snapshot_orders":     list(cand.get("snapshot_orders") or []),
            "host":                cand.get("host") or "",
            "size":                cand.get("size") or len(request_indexes),
            "span_ms":             cand.get("span_ms") or 0,
            "first_step_name":     cand.get("first_step_name") or "",
            "anchor_step_name":    cand.get("anchor_step_name") or "",
            "wave_index":          cand.get("wave_index") or 0,
            "had_dependency_split": bool(cand.get("had_dependency_split")),
            # Evidence chain: forward the per-request waterfall so Stage 5
            # can write a downloadable concurrent_groups_evidence.json and
            # the UI can show the proof on reload (post-Stage-4-save the UI
            # re-reads allowed_vars.json, not candidates.json, when the
            # user revisits the page after a refresh).
            "window":          dict(cand.get("window") or {}),
            "members":         list(cand.get("members") or []),
            "min_overlap_ms":  cand.get("min_overlap_ms"),
            "max_overlap_ms":  cand.get("max_overlap_ms"),
        })

    if concurrent_group_selections is None:
        # No explicit toggles — auto-accept every detected group.
        for cand in candidates_doc.get("concurrent_groups", []) or []:
            cgid = cand.get("id")
            if not cgid or cgid in seen_cgs:
                continue
            seen_cgs.add(cgid)
            _emit_concurrent_group(cand)
    else:
        for csel in concurrent_group_selections:
            if not isinstance(csel, dict):
                warnings.append(f"Skipped non-object concurrent selection: {csel!r}")
                continue
            cgid = csel.get("concurrent_group_id") or csel.get("id")
            if not cgid or cgid not in concurrent_cand_by_id:
                warnings.append(
                    f"Concurrent group '{cgid}' not in Stage 3 output — skipping."
                )
                continue
            if cgid in seen_cgs:
                warnings.append(
                    f"Duplicate concurrent-group selection '{cgid}' — skipping."
                )
                continue
            seen_cgs.add(cgid)
            # Default accept=True so an unspecified row still gets
            # wrapped (matches the auto-pull policy above when caller
            # only sends explicit DROP rows).
            if csel.get("accept", True) is False:
                continue
            _emit_concurrent_group(concurrent_cand_by_id[cgid])

    # ── Parameter selections (Step 7 — promote unmatched values) ──
    #
    # The UI's "Dynamic-looking values with no traceable source" table
    # is now interactive: each row carries a ``param_type`` dropdown,
    # a ``param_name`` input, and (for type='file') a ``rows[]`` list
    # of .dat-file lines. We accept the rows verbatim, validate names
    # against the same registry that guards correlation/custom params,
    # and pair every row with its ``consumers[]`` (looked up against
    # ``unmatched`` by ``(value, location, field)`` since unmatched
    # entries don't carry stable ids — collapse keys are stable).
    #
    # Why look-up by triple instead of trusting the UI to forward
    # consumers? Stage 3's noise filter and (value, location, field)
    # collapse mean the UI's view is post-collapse; the canonical
    # consumer list lives in candidates.json. We trust the UI for
    # selection (which value to parameterise) but rebuild the
    # consumer set from the source of truth so a stale UI snapshot
    # can't ship a partial replacement.
    parameters_out: list[dict] = []
    if parameter_selections:
        # Build TWO views of Stage 3's unmatched output:
        #   - by_key: indexes the (value, location, field) triple so the
        #     UI's selection can find its anchor row quickly.
        #   - by_value: groups every unmatched row that shares a value,
        #     regardless of location/field. The user's intent is
        #     "replace this value everywhere"; if the same value
        #     appears in two separate request-fields (e.g. mobile in
        #     a JSON body AND in a query string of a downstream
        #     request), picking the parameter once should cover both.
        #     We aggregate consumers across every matching row before
        #     handing them to Stage 5.
        unmatched_by_key: dict[tuple[str, str, str], dict] = {}
        unmatched_by_value: dict[str, list[dict]] = {}
        for u in candidates_doc.get("unmatched", []) or []:
            cons0 = (u.get("consumer") or {})
            key = (
                u.get("value") or "",
                cons0.get("location") or "",
                cons0.get("field") or "",
            )
            unmatched_by_key[key] = u
            unmatched_by_value.setdefault(u.get("value") or "", []).append(u)
        # Track parameter names we've already emitted so a duplicate row
        # (same param_name across two parameter_selections entries) is
        # dropped with a warning rather than written twice. A duplicate
        # would cause the .prm to declare the same [parameter:NAME]
        # section twice — VuGen's parameg.dll loads the LAST one and
        # silently ignores the others, so the user would see one
        # parameter with the value of the wrong row.
        seen_param_names: set[str] = set()
        for i, psel in enumerate(parameter_selections):
            if not isinstance(psel, dict):
                warnings.append(f"Skipped non-object parameter selection: {psel!r}")
                continue
            value = (psel.get("value") or "").strip() if isinstance(
                psel.get("value"), str) else ""
            location = (psel.get("location") or "")
            field = (psel.get("field") or "")
            param_name = (psel.get("param_name") or "").strip()
            param_type = (psel.get("param_type") or "").strip()
            if not value or not param_name or not param_type:
                warnings.append(
                    f"Parameter row #{i}: needs value + param_name + "
                    f"param_type; got value={value!r}, param_name="
                    f"{param_name!r}, param_type={param_type!r}."
                )
                continue
            if param_type not in _VALID_PARAM_TYPES:
                warnings.append(
                    f"Parameter row #{i}: unsupported param_type "
                    f"'{param_type}' — accepted: "
                    f"{sorted(_VALID_PARAM_TYPES)}."
                )
                continue
            if not _PARAM_NAME_RE.match(param_name):
                warnings.append(
                    f"Parameter row #{i}: param_name '{param_name}' is not a "
                    f"valid VuGen identifier — skipping."
                )
                continue
            if param_name in seen_param_names:
                warnings.append(
                    f"Parameter row #{i}: param_name '{param_name}' is a "
                    f"duplicate of an earlier row — keeping the first only."
                )
                continue
            # Aggregate consumers across EVERY unmatched row that shares
            # the recorded value. The user's mental model is "replace
            # this value everywhere it appears"; a value used as
            # ``mobile`` in a JSON body AND ``mobile`` in a query string
            # of a different request are TWO separate Stage 3 rows
            # (different (location, field) tuples) but a SINGLE
            # parameter from the user's perspective. Aggregating here
            # means Stage 5's literal-replace covers both consumer
            # spans without the user having to pick the parameter
            # twice — and without us shipping a half-rewritten Action.c
            # which is exactly what would mismatch the .dat at replay.
            agg: list[dict] = []
            seen_consumer_keys: set[tuple] = set()
            for row in unmatched_by_value.get(value, []):
                row_consumers = row.get("consumers") or [row.get("consumer") or {}]
                for c in row_consumers:
                    ckey = (
                        c.get("request_index"),
                        c.get("location") or "",
                        c.get("field") or "",
                    )
                    if ckey in seen_consumer_keys:
                        continue
                    seen_consumer_keys.add(ckey)
                    agg.append(dict(c))
            if agg:
                consumers_full = agg
            else:
                # No matching unmatched row at all — see comment below
                # for why we still emit a row instead of dropping it.
                # Stage 5's defensive gate handles the dead-literal case
                # (parameters_skipped[] with a clear reason), which is
                # strictly better UX than the picked row silently
                # disappearing between Stage 4 save and Stage 5 apply.
                warnings.append(
                    f"Parameter row #{i}: no Stage 3 unmatched entry for "
                    f"value={value!r} at {location}/{field} — saving with "
                    f"a single-consumer fallback; Stage 5 will skip if the "
                    f"recorded literal is no longer in Action.c."
                )
                consumers_full = [{
                    "request_index": psel.get("request_index"),
                    "step_name":     psel.get("step_name") or "",
                    "location":      location,
                    "field":         field,
                }]
            seen_param_names.add(param_name)
            entry: dict = {
                "param_name": param_name,
                "param_type": param_type,
                "value":      value,
                "consumers":  list(consumers_full),
                "location":   location,
                "field":      field,
            }
            # Type-specific config. We deep-copy whatever the UI sent
            # (rows[] for file, min/max/format for random_number, etc.)
            # so Stage 5 can render the .prm block without reaching back
            # into the candidate doc.
            if param_type == "file":
                rows_in = psel.get("rows")
                # Always seed with the recorded value so the .dat is
                # never empty — the user typically pastes more rows on
                # top, but a one-row .dat is still a valid file.
                if isinstance(rows_in, list):
                    rows = [str(r) for r in rows_in if isinstance(r, str)]
                else:
                    rows = []
                # Strip every row whose stripped value is empty OR
                # exactly matches the param name. The "exactly matches
                # param name" filter is the defensive fix for the
                # 2026-06-22 bug where the textarea ended up with a
                # leading row whose value was the parameter name
                # (typically because the user pasted the column header
                # in by hand, or a stale UI state echoed it back).
                # The .dat we ship represents the column-name as a
                # header line ONCE (handled by _render_dat_file in the
                # packager) — including it as a data row would replay
                # the literal string "<param_name>" as the first value
                # on every iteration, breaking the test in a way
                # that's almost impossible to diagnose from the IDE.
                rows = [r for r in (s.strip() for s in rows)
                        if r and r != param_name]
                if not rows:
                    rows = [value]
                entry["rows"] = rows
                entry["select_next_row"] = (
                    psel.get("select_next_row") or "Sequential"
                )
                entry["update_value_on"] = (
                    psel.get("update_value_on") or "Each iteration"
                )
                entry["out_of_range"] = (
                    psel.get("out_of_range") or "Continue with last value"
                )
                # ── 2026-06-26: multi-column .dat support ────────────
                # VuGen allows N sibling parameters to share ONE .dat
                # file where each parameter pins to a DIFFERENT column.
                # The "Select next row" can be "Same line as <param>",
                # which is the typical case for credentials.dat-style
                # files where username/password/email all draw from the
                # same row.
                #
                # Wire fields (all optional, all back-compat — empty
                # means "this parameter owns its own .dat"):
                #
                # ``share_with_param`` — name of the sibling parameter
                #     whose .dat this one shares. The packager resolves
                #     transitively (P3→P2→P1 ends up sharing P1's .dat).
                #     Validated below in a second pass.
                #
                # ``column_name`` — column header in the multi-column
                #     .dat. Defaults to the parameter name itself,
                #     which preserves single-column .dat behaviour for
                #     non-sharing parameters.
                #
                # ``when_out_of_values`` — VuGen's "When out of values"
                #     dropdown (Continue with last value / Abort vuser
                #     / Continue cyclic). Aliased to the existing
                #     ``out_of_range`` field for back-compat — if the
                #     UI sends ``when_out_of_values`` we prefer that,
                #     else we fall back to ``out_of_range``.
                share_raw = psel.get("share_with_param") or ""
                entry["share_with_param"] = (
                    str(share_raw).strip() if share_raw else ""
                )
                col_raw = str(psel.get("column_name") or "").strip()
                # Default to param_name; this preserves the historical
                # single-column .dat behaviour where Column=<param_name>.
                entry["column_name"] = (
                    col_raw if _PARAM_NAME_RE.match(col_raw) else param_name
                )
                # Prefer the new key, accept the old one for back-compat
                # (UI rolled out in two waves; some payloads in flight
                # may still use ``out_of_range``).
                woov = (
                    psel.get("when_out_of_values")
                    or psel.get("out_of_range")
                    or "Continue with last value"
                )
                entry["when_out_of_values"] = str(woov)
            elif param_type == "random_number":
                # ── 2026-06-26: restored after the 2026-06-25 trim.
                # User's recording (NFT_VO_<10-digit>) needs an
                # integer-in-range with a printf-style format mask;
                # %lu is the typical mask but the UI exposes
                # %01lu..%08lu examples for zero-padded fields.
                # ``update_value_on`` is new on this branch — File
                # and Date/Time both expose it, so Random gains
                # parity for consistency.
                entry["min"] = int(psel.get("min", 1) or 1)
                entry["max"] = int(
                    psel.get("max", 4_294_967_295) or 4_294_967_295
                )
                entry["format"] = str(psel.get("format") or "%lu")
                entry["update_value_on"] = str(
                    psel.get("update_value_on") or "Each iteration"
                )
            elif param_type == "date_time":
                entry["format"] = str(psel.get("format") or "%Y-%m-%d")
                # ── Legacy free-form offset preserved as a back-compat
                # fallback. Older saved payloads only carried this
                # field; the packager's ``_compile_datetime_offset``
                # uses it when ``offset_enabled`` is absent / False.
                entry["offset"] = str(psel.get("offset") or "")
                # ── 2026-06-26: structured offset fields (clone of
                # VuGen 25's dialog). The UI sends:
                #   offset_enabled    — bool checkbox
                #   offset_days       — int N (non-negative)
                #   offset_time       — "HH:MM:SS" string
                #   offset_prior      — bool, "Prior to current date"
                #   working_days_only — bool, "Working days only"
                # Validation is light here: we coerce to the expected
                # types and clamp negative numerics to zero. The
                # packager handles the actual translation to canonical
                # .prm keys; this layer just shapes the persisted dict.
                entry["offset_enabled"] = bool(psel.get("offset_enabled"))
                try:
                    od = int(psel.get("offset_days") or 0)
                except (TypeError, ValueError):
                    od = 0
                entry["offset_days"] = max(0, od)
                entry["offset_time"] = str(
                    psel.get("offset_time") or "00:00:00"
                )
                entry["offset_prior"] = bool(psel.get("offset_prior"))
                entry["working_days_only"] = bool(
                    psel.get("working_days_only")
                )
                # ── 2026-06-25: Date/Time gains an Update-value-on
                # control matching File. The packager maps the
                # spaced display token to the slashless canonical
                # VuGen token at emit time, so the wire format here
                # uses the same spaced strings as File for
                # consistency. Default remains "Each iteration" —
                # matches the historical hard-coded value, so older
                # saves that don't carry this field re-render
                # identically.
                entry["update_value_on"] = str(
                    psel.get("update_value_on") or "Each iteration"
                )
            elif param_type == "unique_number":
                entry["start"] = int(psel.get("start", 1) or 1)
                entry["block_size"] = int(psel.get("block_size", 100) or 100)
                entry["format"] = str(psel.get("format") or "%d")
            # iteration_number / group_name / vuser_id /
            # load_generator_name take no extra config.
            parameters_out.append(entry)

    # ── 2026-06-26: Post-pass validation of multi-column .dat shares ─
    # The per-entry validation above accepts whatever ``share_with_param``
    # the UI sends. Here we cross-check the references:
    #
    #   1. ``share_with_param`` must reference an EXISTING File
    #      parameter in this payload (typo / stale UI state →
    #      silently clear the ref so the param falls back to its
    #      own .dat).
    #
    #   2. The referenced parameter must be type='file' (sharing
    #      a Date/Time or Random Number .dat makes no sense; a
    #      runtime crash here is worse than a silent fallback).
    #
    #   3. The reference graph must be ACYCLIC. Self-shares (P→P)
    #      and tight cycles (P1→P2→P1) get cleared, again falling
    #      back to own-.dat semantics.
    #
    # We do this as a post-pass (not inline) because the user may
    # have rearranged their parameter order in the UI — the
    # referenced sibling might appear AFTER the referencing one
    # in parameters_out, and we don't want order-dependence.
    file_params_by_name = {
        p["param_name"]: p for p in parameters_out
        if p.get("param_type") == "file"
    }
    for p in parameters_out:
        if p.get("param_type") != "file":
            continue
        ref = (p.get("share_with_param") or "").strip()
        if not ref:
            continue
        # Self-reference → clear.
        if ref == p["param_name"]:
            p["share_with_param"] = ""
            continue
        # Unknown reference → clear (UI typo / stale state).
        if ref not in file_params_by_name:
            p["share_with_param"] = ""
            continue
        # Walk the chain looking for a cycle that comes back to p.
        seen = {p["param_name"]}
        cur = ref
        cycle = False
        while cur:
            if cur in seen:
                cycle = True
                break
            seen.add(cur)
            nxt_param = file_params_by_name.get(cur)
            if nxt_param is None:
                break
            cur = (nxt_param.get("share_with_param") or "").strip()
            if not cur:
                break
        if cycle:
            p["share_with_param"] = ""

    payload = {
        "schema":         SCHEMA_VERSION,
        "generated_at":   datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "var_count":      len(final),
        "header_inject_count": len(header_injects),
        "rolling_header_count": len(rolling_picks),
        "auto_header_count":    len(auto_headers_out),
        "custom_param_count":   len(custom_params),
        "polling_loop_count":   len(polling_loops_out),
        "concurrent_group_count": len(concurrent_groups_out),
        "parameter_count":        len(parameters_out),
        "demoted_var_count":      len(demoted_vars),
        "vars":           final,
        "header_injects": header_injects,
        "rolling_headers": rolling_picks,
        "auto_headers":   auto_headers_out,
        "custom_params":  custom_params,
        "polling_loops":  polling_loops_out,
        "concurrent_groups": concurrent_groups_out,
        "parameters":     parameters_out,
        "demoted_vars":   demoted_vars,
        "substring_overlaps": overlap_pairs,
        "ord_disambiguations": disambig_warnings,
        "recommended_helpers": helpers,
    }
    ok, err = _validate(payload)
    if not ok and (final or header_injects):
        # If at least one row got built, surface the error but write
        # nothing — fail-loud is friendlier than silently emitting bad data.
        return {"ok": False, "error": err}

    with open(ALLOWED_VARS_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    pieces = [f"{len(final):,} correlation variable(s)"]
    if demoted_vars:
        pieces.append(
            f"{len(demoted_vars):,} substring-overlap demotion(s)"
        )
    if header_injects:
        pieces.append(f"{len(header_injects):,} header injection(s)")
    if rolling_picks:
        pieces.append(f"{len(rolling_picks):,} rolling-header chain(s)")
    if auto_headers_out:
        pieces.append(f"{len(auto_headers_out):,} auto-header(s)")
    if custom_params:
        pieces.append(f"{len(custom_params):,} client-generated param(s)")
    if polling_loops_out:
        pieces.append(f"{len(polling_loops_out):,} polling loop(s)")
    if concurrent_groups_out:
        pieces.append(
            f"{len(concurrent_groups_out):,} concurrent group(s)"
        )
    if parameters_out:
        pieces.append(f"{len(parameters_out):,} parameter(s)")
    if helpers:
        pieces.append(f"{len(helpers):,} recommended helper(s)")
    return {
        "ok":      True,
        "message": "Saved " + " and ".join(pieces) + ".",
        "details": {
            "var_count":            len(final),
            "var_names":            [v["name"] for v in final],
            "header_inject_count":  len(header_injects),
            "header_inject_names":  [h["header_name"] for h in header_injects],
            "rolling_header_count": len(rolling_picks),
            "rolling_header_names": [r["header_name"] for r in rolling_picks],
            "auto_header_count":    len(auto_headers_out),
            "auto_header_names":    [a["header_name"] for a in auto_headers_out],
            "custom_param_count":   len(custom_params),
            "custom_param_names":   [p["name"] for p in custom_params],
            "polling_loop_count":   len(polling_loops_out),
            "polling_loop_steps":   [p["step_name"] for p in polling_loops_out],
            "concurrent_group_count": len(concurrent_groups_out),
            "concurrent_group_ids": [g["concurrent_group_id"] for g in concurrent_groups_out],
            "parameter_count":      len(parameters_out),
            "parameter_names":      [p["param_name"] for p in parameters_out],
            "demoted_var_count":    len(demoted_vars),
            "demoted_vars": [
                {
                    "name":   d["name"],
                    "value":  d.get("value"),
                    "reason": d.get("overlap_warning", {}).get("reason"),
                    "outer":  d.get("overlap_warning", {}).get("outer_name"),
                }
                for d in demoted_vars
            ],
            "substring_overlaps":   overlap_pairs,
            "ord_disambiguation_count": len(disambig_warnings),
            "ord_disambiguations":  disambig_warnings,
            "helper_count":         len(helpers),
            "helpers":              helpers,
            "warnings":             warnings,
            "logs":                 [
                f"STAGE4: saved {len(final)} vars, "
                f"{len(header_injects)} header injection(s), "
                f"{len(rolling_picks)} rolling chain(s), "
                f"{len(custom_params)} client-generated param(s), "
                f"{len(polling_loops_out)} polling loop(s), "
                f"{len(concurrent_groups_out)} concurrent group(s), "
                f"{len(helpers)} helper(s); "
                f"{len(warnings)} warning(s)"
            ],
        },
    }


def run() -> dict:
    """Validation-only runner. Stage 5 calls this implicitly via the prereq
    chain to ensure the user clicked "Save selection" before triggering
    the rewriter."""
    ensure_lr_dirs()
    if not os.path.exists(ALLOWED_VARS_FILE):
        return {
            "ok": False,
            "error": ("allowed_vars.json missing — pick correlations on the Stage 4 "
                      "card and save your selection first."),
            "details": {"logs": ["STAGE4: allowed_vars.json not yet written"]},
        }
    with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        try:
            payload = json.load(f)
        except Exception as exc:
            return {"ok": False, "error": f"Could not parse allowed_vars.json: {exc}"}
    # Auto-upgrade older schemas (12 → 13) by stamping the new
    # optional fields with empty defaults so existing workspaces
    # don't have to be re-saved before running Stage 5. Idempotent
    # for already-current payloads.
    payload = _self_heal_schema(payload)
    ok, err = _validate(payload)
    if not ok:
        return {"ok": False, "error": err,
                "details": {"logs": [f"STAGE4: validation failed -> {err}"]}}
    return {
        "ok":      True,
        "message": f"Confirmed {payload['var_count']} variable(s) ready for export.",
        "details": {
            "var_count":  payload["var_count"],
            "var_names":  [v["name"] for v in payload.get("vars", [])],
            "logs":       [f"STAGE4: validated {payload['var_count']} vars"],
        },
    }
