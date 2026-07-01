"""Stage 3 — Dependency analysis.

For every literal-looking value in every request (URL query params, body
fields, header values, path segments), find the FIRST prior response whose
body produced that value. Each successful match becomes a correlation
**candidate** the user can later accept (Stage 4) or reject.

Inputs
------
* ``parsed_action.json``     — Stage 2's structured request list
* ``snapshots_merged.json``  — Stage 1's kept response bodies

Output
------
* ``candidates.json``::

      {
        "schema": 1,
        "generated_at": "...",
        "request_count": 12,
        "candidate_count": 24,
        "candidates": [
          {
            "id":            "c0001",
            "value":         "AB12-CDEF-3456",
            "name_suggestion": "token",
            "consumer_count": 2,
            "occurrences":   2,            # alias of consumer_count
            "consumer": {                  # first consumer, kept for back-compat
              "request_index": 2,
              "step_name":     "submit",
              "location":      "body" | "url" | "header" | "path" | "query",
              "field":         "token"     # JSON key, query key, or header name
            },
            "consumers": [                 # full list: one save_param covers all
              {"request_index": 2, "step_name": "submit",
               "location": "body", "field": "token"},
              {"request_index": 4, "step_name": "verify",
               "location": "url",  "field": "token"}
            ],
            "source": {
              "snapshot_id":   "snapshot_1",
              "request_index": 0,
              "kind":          "json" | "text" | "header",
              "json_path":     "$.token"   # when kind=json
              "context":       "...token: AB12-CDEF-3456..."
            },
            "confidence":     0.85
          },
          ...
        ]
      }

Heuristics
----------
This is a **first-pass** dependency analyser — useful but intentionally
conservative. Hard problems (URL-encoded vs decoded, base64 round-trip,
JSON path uniqueness) are deferred. Each candidate carries a
``confidence`` so the UI can sort sensibly.

A literal is interesting if all of:
  • length ≥ 6,
  • contains at least one letter AND one digit (or one ``-``/``_``),
  • not a common English word from the small block-list below,
  • not already covered by an ``existing_params`` substitution on this
    request (no point re-correlating ``{token}``),
  • not a literal that ALSO appears in the request's own body (would be
    circular: we'd correlate from ourselves).

Source matching: we scan kept response bodies in **strict recording order**
(Stage 1 sorted them by ``order``). We stop at the first hit — that's the
"first generating response" the user expects to see.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from datetime import datetime, timezone

from ..shared import (
    CANDIDATES_FILE,
    PARSED_ACTION_FILE,
    SNAPSHOTS_MERGED_FILE,
    ensure_lr_dirs,
)

SCHEMA_VERSION = 14  # bumped: concurrent-group detection tightened to require MUTUAL pairwise overlap (every pair of members must share a common time window of ≥ _CONCUR_MIN_OVERLAP_MS) instead of just one overlapping pair. Without this, three requests A,B,C where A overlaps B and B overlaps C but A↔C are sequential would all get wrapped together — and any cross-A→C dependency the auto-correlator missed would race at replay time. Pass 3 now trims each loose overlap window to its largest mutual-overlap clique (interval-graph max clique under a min-window constraint); Pass 4's dependency-split then operates on a guaranteed time-safe set. Schema 13 added the audit waterfall; schema 14 enforces the safety property the waterfall was meant to prove.

# Heuristic thresholds — tunable; tested by the e2e smoke.
_MIN_LEN          = 5
_MAX_LEN          = 512       # super-long literals are usually HTML chunks

# Post-collapse cap. Applied to the FINAL candidate list (one row per
# (producer, value) pair, with all consumers rolled up) — that's the
# count the UI actually renders and the count Stage 5 actually iterates.
# NOT applied during candidate emission: with deep cart/order JSON
# bodies a single recurring value (e.g. a shoppingCart UUID echoed in
# 25 consumer request bodies) drives 25 pre-collapse rows on its own,
# and the old per-emission cap of 800 was triggered at ~request 50 of
# a typical telco recording, silently abandoning the remaining requests
# and producing the "Stage 5 only replaced some occurrences" symptom.
_MAX_CANDIDATES   = 800
# Defensive ceiling on the pre-collapse buffer. Only fires for truly
# pathological recordings (millions of literals); kept high enough that
# real apps don't notice it.
_MAX_PRE_COLLAPSE = 200_000
# How deep we recurse into ``body_json`` containers. Was 6 originally;
# raised to 16 because real-world cart/order APIs (BlueMarble, telco
# product catalogs, anything with offerContainer/cartItem nesting)
# legitimately put leaf IDs at depth 7+ (e.g.
# ``$.context.shoppingCart.offerContainer[0].cartItem[7].id``). The
# leaf-escape hatch in ``_walk_json`` means scalars at any depth still
# get emitted; this ceiling bounds runaway recursion into pathological
# self-referential blobs without missing real data along the way.
_NESTED_JSON_MAX_DEPTH = 16

# Common short words / safe values we never correlate against — keeps the
# candidate list focused.
_STOP_LITERALS = frozenset({
    "true", "false", "null", "none", "undefined", "english", "yes", "no",
    "GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD",
    "application/json", "application/x-www-form-urlencoded", "text/html",
    "https", "http", "localhost",
})

_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_]+")

# Headers we NEVER suggest as a missing-header candidate because they're
# either set automatically by VuGen at replay time, or they're browser
# noise the server doesn't actually validate. The match is
# case-insensitive and done on the header name only.
_AUTO_OR_NOISE_HEADERS = frozenset(h.lower() for h in (
    # VuGen / replay-engine owned
    "Host",
    "Content-Length",
    "Connection",
    "Transfer-Encoding",
    "Accept-Encoding",
    "Cookie",                # VuGen has its own cookie engine
    "Upgrade-Insecure-Requests",
    # Browser fingerprint noise — usually safe to skip
    "sec-ch-ua",
    "sec-ch-ua-platform",
    "sec-ch-ua-mobile",
    "Sec-Fetch-Site",
    "Sec-Fetch-Mode",
    "Sec-Fetch-Dest",
    "Sec-Fetch-User",
    "DNT",
    "Pragma",
    "Cache-Control",
))

# Maximum missing-header candidates we emit. Big recordings can have
# hundreds of duplicate auth-header rows; we de-dupe by (name, value) so
# the UI table stays usable.
_MAX_MISSING_HEADERS = 200

# Maximum rolling-header candidates we emit. Each entry already collapses
# the full producer/consumer chain for a single header name into one row.
_MAX_ROLLING_HEADERS = 50

# ── Static auth-token detection ──────────────────────────────────────────
#
# When a recording is started AFTER login (very common in performance-test
# workflows), the auth response that minted the bearer token isn't
# captured. The recorder still preserves the ``Authorization: Bearer
# eyJ...`` header on every subsequent request, and Stage 3's
# missing-header detector dutifully flags it as "absent from Action.c —
# inject it back". Stage 5 then emits ``web_add_header("Authorization",
# "Bearer eyJ...")`` using the recorded literal — which is going to fail
# on replay the moment that JWT expires (typically 30–60 minutes).
#
# We can't auto-correlate this (no producer in the recording), but we
# CAN flag it loudly so the user knows the script needs a parameter
# before running a load test. The detector fires only when ALL hold:
#   1. Header name is in ``_AUTH_HEADER_NAMES``.
#   2. Value matches a JWT shape (3 base64url segments separated by `.`),
#      either bare or behind a ``Bearer `` prefix.
#   3. The missing-header candidate has no ``source`` (no response in
#      the recording produced the same value).
_AUTH_HEADER_NAMES = frozenset(h.lower() for h in (
    "Authorization",
    "Proxy-Authorization",
    "X-Auth-Token",
    "X-Auth",
    "X-Access-Token",
    "X-Api-Key",
    "X-API-Key",
    "X-Authentication-Token",
    "X-Bearer-Token",
))

# Three base64url segments (allowing `-` and `_` per RFC 7515) joined by
# dots. We deliberately don't constrain length — real-world JWTs span
# ~150 chars (small payloads) to ~3 KiB (corporate tokens with
# permission lists). The shape is distinctive enough on its own.
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def _looks_like_jwt(value: str) -> bool:
    """Return True if ``value`` looks like a JWT (3 base64url segments
    separated by dots), accepting either a bare token or a ``Bearer ``
    prefix. Whitespace is stripped first so values like
    ``"Bearer  eyJ..."`` (with extra spaces) still match.
    """
    if not value:
        return False
    s = value.strip()
    # Strip a single ``Bearer`` / ``bearer`` prefix — case-insensitive.
    if len(s) > 7 and s[:7].lower() == "bearer ":
        s = s[7:].strip()
    return bool(_JWT_RE.match(s))


def _is_static_auth_header(header_name: str, value: str) -> bool:
    """Return True for headers whose value looks like a server-issued
    bearer token we can't auto-correlate. Used by the missing-header
    detector to attach a ``warning`` field — Stage 5 turns that into a
    visible comment in ``Action_correlated.c`` so the user notices the
    JWT will expire before they ship the script.
    """
    if not header_name or not value:
        return False
    if header_name.lower() not in _AUTH_HEADER_NAMES:
        return False
    return _looks_like_jwt(value)


def _build_static_auth_warning(header_name: str) -> dict:
    """Build the ``warning`` payload attached to a missing-header
    candidate when its value is a static (off-record) auth token.
    Centralised here so Stage 4/5/UI all see the same wording.
    """
    return {
        "kind":   "static_auth_token",
        "format": "jwt",
        "message": (
            f"{header_name} carries a literal JWT that was not issued by "
            "any captured response in the recording. The recorded token "
            "will expire on replay (JWTs typically last 30-60 minutes). "
            "Before running a load test, either re-record from the login "
            "screen so the auth response is captured and the token can "
            "be correlated automatically, OR define a VuGen parameter "
            "(Design > Parameters > New > File) and replace the recorded "
            "value with {param_name}."
        ),
    }

# ── Auto-header detection (Case 4) ────────────────────────────────────────
#
# Headers that are SAFE to set once via ``web_add_auto_header`` at the top
# of Action(). VuGen then applies them to every subsequent web_url /
# web_submit_data call until explicitly removed.
#
# Eligibility (in order):
#   1. Header name is in this whitelist (browser-set, payload-shape headers
#      the server might validate but that don't carry session state).
#   2. The recorded value is identical across MOST requests that send it
#      (we require ≥``_AUTO_HEADER_STABILITY`` of the recordings to match).
#   3. The header is sent on ≥``_AUTO_HEADER_MIN_PREVALENCE`` of requests
#      (otherwise it's not worth a script-wide auto_header).
#
# Why a whitelist? Auto-headers are global — they leak across calls that
# may have different semantics (e.g. an Authorization auto-header would
# fire on logout calls too). The conservative move is to only auto-apply
# things the recorder reliably treats as constant per-session.
_AUTO_HEADER_WHITELIST = frozenset(h.lower() for h in (
    "Accept",
    "Accept-Language",
    # Connection / Upgrade-Insecure-Requests / Accept-Encoding are
    # technically eligible but VuGen sets them itself, so we'd just be
    # echoing the recorder. Leaving them off keeps the suggestion list
    # short and useful.
    "User-Agent",
    "Origin",
))
_AUTO_HEADER_MIN_PREVALENCE = 0.50   # fraction of requests that must carry the header
_AUTO_HEADER_STABILITY      = 0.80   # fraction of recorded values that must agree
_MAX_AUTO_HEADERS           = 12

# Headers we NEVER track in the rolling chain — VuGen / replay engine
# manages these itself (Cookie / Set-Cookie) or they're meaningless to
# correlate (Date, Server, …). This is a SUPERSET of _AUTO_OR_NOISE_HEADERS
# because some "auto" headers (Content-Length etc.) are fine to record as
# noise on the request side but never appear as dynamic.
_NEVER_ROLLING_HEADERS = frozenset(h.lower() for h in (
    # Cookies — VuGen's cookie jar already handles rotation.
    "Cookie", "Set-Cookie", "Set-Cookie2",
    # Pure transport metadata.
    "Host", "Content-Length", "Connection", "Transfer-Encoding",
    "Accept-Encoding", "Content-Encoding",
    # Server response bookkeeping that's never echoed back.
    "Date", "Server", "Last-Modified", "ETag",
    "Cache-Control", "Pragma", "Expires", "Age", "Vary",
    # Browser noise.
    "User-Agent", "Accept", "Accept-Language", "Accept-Charset",
    "DNT", "Referer", "Origin", "Upgrade-Insecure-Requests",
    "sec-ch-ua", "sec-ch-ua-platform", "sec-ch-ua-mobile",
    "Sec-Fetch-Site", "Sec-Fetch-Mode", "Sec-Fetch-Dest", "Sec-Fetch-User",
    # CORS preflight / response shape — rarely something the next request
    # has to echo back.
    "Access-Control-Allow-Origin", "Access-Control-Allow-Methods",
    "Access-Control-Allow-Headers", "Access-Control-Allow-Credentials",
    "Access-Control-Expose-Headers", "Access-Control-Max-Age",
    # Security / framing — static during a session.
    "Strict-Transport-Security", "Content-Security-Policy", "X-Frame-Options",
    "X-Content-Type-Options", "X-XSS-Protection",
    "Timing-Allow-Origin", "Server-Timing",
    # Conditional GETs — caching headers, not session correlation.
    "If-Modified-Since", "If-None-Match", "If-Match", "If-Unmodified-Since",
    "If-Range", "Range",
    # Body shape — varies by content but never something to web_add_header.
    "Content-Type", "Content-Disposition", "Content-Range",
    "Content-Location", "Accept-Ranges",
    # Dynatrace browser-RUM beacons — generated client-side, no server
    # producer ever exists.
    "x-dtpc", "x-dtreferer", "x-dttracestate", "x-dtagent",
    # Other vendor noise.
    "X-Requested-With",
))


# ── Literal extraction ────────────────────────────────────────────────────
def _looks_interesting(s: str) -> bool:
    """Heuristic: does this string look like an opaque identifier worth
    correlating? We want IDs/tokens (e.g. ``AB12-CDEF``, ``12345-abc``,
    UUIDs, JWTs, hex hashes) but NOT English words (``homepage``,
    ``profile``) and not URLs.

    Rules (all must hold):
      * length within [_MIN_LEN, _MAX_LEN]
      * not in the static stop-list (HTTP methods, common content types)
      * at least 2 character classes from {letter, digit, ``-_``}
      * for short values (< 8 chars), MUST include at least one digit —
        keeps the noise floor low. Pure-letter 5–7 char words like
        ``token`` or ``status`` would otherwise spam the candidate list.
      * not a URL (we care about values INSIDE URLs, not URLs themselves)
    """
    if not s or len(s) < _MIN_LEN or len(s) > _MAX_LEN:
        return False
    if s in _STOP_LITERALS or s.lower() in _STOP_LITERALS:
        return False
    has_letter = any(c.isalpha() for c in s)
    has_digit  = any(c.isdigit() for c in s)
    has_sym    = any(c in "-_" for c in s)
    classes = sum([has_letter, has_digit, has_sym])
    if classes < 2:
        # Single-class fallback: long pure-digit strings (>=6 chars) are
        # almost always opaque numeric IDs (BlueMarble externalIds like
        # ``10033366``, OAuth client IDs, transaction numbers). The
        # original "two classes required" rule silently dropped them
        # — every consumer carrying such an ID failed to correlate
        # against its producing response. We still reject pure-letter
        # long strings (English words, status names, locale codes).
        if not (has_digit and not has_letter and not has_sym and len(s) >= 6):
            return False
    if len(s) < 8 and not has_digit:
        # Short letter-only / letter-symbol values are almost always
        # constants (e.g. "active", "en-US"). Require digits to qualify.
        return False
    if s.startswith(("http://", "https://")):
        return False
    return True


def _suggest_name(field_name: str, value: str) -> str:
    """Generate a candidate VuGen parameter name. Prefer the field name
    (``token`` from ``"token": "..."`` or query ``?token=``); fall back to a
    deterministic short hash of the value so each candidate gets a stable,
    URL-safe identifier."""
    if field_name:
        cleaned = _NAME_SAFE_RE.sub("_", field_name).strip("_")
        if cleaned:
            return cleaned[:40]
    # Hash-style fallback: short digest of the value
    h = abs(hash(value)) % (10 ** 6)
    return f"var_{h:06d}"


# ── Value-shape classifier for Step-7 parameter-type suggestions ──────
#
# When we emit an unmatched value to the UI, we ALSO try to guess what
# VuGen parameter type would best fit it — saves the user a click in
# the dropdown for the common cases (recorded timestamps → Date/Time
# with auto-derived format; everything else → File / .dat).
#
# The result is ADVISORY only: the UI uses it as a default that the
# user can override, and the rest of the pipeline never relies on it.
# Old recordings whose stored unmatched rows lack these fields keep
# working — the UI falls back to its existing "— review only —" default.
#
# Patterns we recognise (return ``(suggested_type, suggested_format)``):
#
#   ISO datetime with fractional seconds + Z:
#     "2025-12-11T07:00:00.000Z"  → date_time, "%Y-%m-%dT%H:%M:%S.000Z"
#   ISO datetime (no fractional, with timezone or Z):
#     "2025-12-11T07:00:00Z"      → date_time, "%Y-%m-%dT%H:%M:%S"
#     "2025-12-11T07:00:00"       → date_time, "%Y-%m-%dT%H:%M:%S"
#   Space-separated datetime:
#     "2025-12-11 07:00:00"       → date_time, "%Y-%m-%d %H:%M:%S"
#   ISO date only:
#     "2025-12-11"                → date_time, "%Y-%m-%d"
#   Slash-date US/EU (ambiguous — we pick the canonical US first):
#     "12/11/2025"                → date_time, "%m/%d/%Y"
#   Compact yyyymmdd:
#     "20251211"                  → date_time, "%Y%m%d"
#   10-digit epoch seconds (post-2001, pre-2286):
#     "1782920400"                → date_time, "%s"
#   13-digit epoch millis (post-2001, pre-2286):
#     "1782920400000"             → date_time, "%s"  (user trims trailing 000)
#
# All other shapes fall through to ``("file", "")`` — File is the
# generic "user supplies the data" type and works for any value.
# Returning ``("file", "")`` instead of ``None`` lets the UI ALWAYS
# pre-select a sensible type; users who don't want a parameter can
# just leave the row alone (the dropdown defaults to "— review only —"
# when they explicitly clear it).
_ISO_DATETIME_FRACTIONAL_Z = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"
)
_ISO_DATETIME_Z = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z?$"
)
_ISO_DATETIME_SPACE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"
)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLASH_DATE_US = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_COMPACT_YYYYMMDD = re.compile(r"^\d{8}$")
_EPOCH_SECONDS = re.compile(r"^1[0-9]{9}$")     # 10-digit, leads with 1
_EPOCH_MILLIS  = re.compile(r"^1[0-9]{12}$")    # 13-digit, leads with 1


def _classify_value_shape(value: str) -> tuple[str, str]:
    """Return ``(suggested_type, suggested_format)`` for a dynamic-
    looking literal so the UI can pre-select a VuGen parameter type.

    Always returns a tuple — ``("file", "")`` is the fallback. Never
    raises; on any exception (e.g. weird input), returns the fallback.

    The format string is the strftime mask that round-trips the value
    if VuGen's Date/Time engine renders the current time through it.
    For shapes where round-trip exactness matters (e.g. ".000Z" suffix
    that VuGen's %s and %z can't reproduce) we keep the literal
    fractional/Z part inside the mask so replay produces a string
    that matches what the recorded request actually carried.
    """
    if not value or not isinstance(value, str):
        return ("file", "")
    s = value.strip()
    if not s:
        return ("file", "")
    try:
        if _ISO_DATETIME_FRACTIONAL_Z.match(s):
            return ("date_time", "%Y-%m-%dT%H:%M:%S.000Z")
        if _ISO_DATETIME_Z.match(s):
            return ("date_time", "%Y-%m-%dT%H:%M:%S")
        if _ISO_DATETIME_SPACE.match(s):
            return ("date_time", "%Y-%m-%d %H:%M:%S")
        if _ISO_DATE.match(s):
            return ("date_time", "%Y-%m-%d")
        if _SLASH_DATE_US.match(s):
            return ("date_time", "%m/%d/%Y")
        if _COMPACT_YYYYMMDD.match(s):
            # Only treat 8 digits as a date when the first 4 plausibly
            # parse as a year (1900-2099). A SKU like "12345678" would
            # otherwise get a Date/Time suggestion the user has to
            # override.
            year = int(s[:4])
            month = int(s[4:6])
            day = int(s[6:8])
            if 1900 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31:
                return ("date_time", "%Y%m%d")
        if _EPOCH_SECONDS.match(s):
            return ("date_time", "%s")
        if _EPOCH_MILLIS.match(s):
            # VuGen's %s emits seconds; the user typically wants the
            # ".000" suffix to match the recorded value byte-for-byte.
            return ("date_time", "%s000")
    except (ValueError, TypeError):
        # Defensive — int() in the yyyymmdd branch could trip on
        # non-numeric characters that somehow slipped past the regex
        # (e.g. unicode digits that don't round-trip). Fall through.
        pass
    return ("file", "")


def _maybe_decode_json_string(sv: str) -> object | None:
    """Return the decoded JSON value if ``sv`` looks like a serialised
    JSON object/array (the classic "JSON-in-a-string" envelope used by
    cart APIs that bundle whole shopping carts as opaque payloads),
    otherwise None.

    Cheap shape sniff first — only attempt ``json.loads`` when the
    string trims to ``{...}`` or ``[...]``. Without this gate every
    leaf string would pay the cost of a parse attempt; recordings
    routinely have thousands of leaves and most are not JSON.

    Hard cap on length (256 KiB) keeps a single pathological field
    from blocking correlation analysis. Real-world cart blobs we've
    seen top out around 80 KiB.
    """
    if not sv or len(sv) < 2 or len(sv) > 256 * 1024:
        return None
    # Trim leading/trailing whitespace before sniffing braces — real
    # JSON-in-string blobs from json.dumps don't have padding, but
    # human-pasted samples occasionally do, and json.loads itself
    # accepts whitespace, so the sniff should match what json.loads
    # would accept anyway.
    trimmed = sv.strip()
    if len(trimmed) < 2:
        return None
    head = trimmed[0]
    tail = trimmed[-1]
    if not ((head == "{" and tail == "}") or (head == "[" and tail == "]")):
        return None
    try:
        decoded = json.loads(sv)
    except Exception:
        return None
    if isinstance(decoded, (dict, list)):
        return decoded
    return None


# Maximum number of times we'll recurse THROUGH a JSON-in-string
# envelope while walking one body. Bounds the worst case where a
# pathological recording has deeply-nested JSON-in-JSON-in-JSON
# strings — without this guard, ``_walk_json`` could in theory
# recurse forever against a self-referential blob.
_MAX_JSON_IN_STRING_UNWRAPS = 4


def _walk_json(obj, key_path: list[str], depth: int,
               out: list[tuple[str, str, str]],
               location: str = "body",
               unwraps_remaining: int = _MAX_JSON_IN_STRING_UNWRAPS) -> None:
    """Recursively walk a JSON value, emitting ``(value, location, field)``
    tuples for every leaf string/number that ``_looks_interesting``. The
    ``key_path`` accumulates the JSON pointer (e.g. ``data.user.token``) so
    name suggestions are stable for nested values. Recursion is bounded
    by ``_NESTED_JSON_MAX_DEPTH`` to avoid pathological recordings.

    Nested JSON-in-string handling
    ------------------------------
    Cart / order APIs commonly bundle whole sub-documents as a single
    string field (e.g. ``"itemData": "{\\"items\\":[{\\"id\\":\\"...\\"}]}"``).
    Without recursing into those strings every UUID and signature
    inside is invisible to the correlator — the leaf would be a single
    ~2KB blob that ``_looks_interesting`` rejects via the ``_MAX_LEN``
    guard. We attempt a one-shot ``json.loads`` (with a size cap and
    a shape sniff) on string leaves and recurse on success. The
    ``unwraps_remaining`` budget caps the chain at 4 nested envelopes,
    so a self-referential blob can't loop forever."""
    # Recursion-depth check applies ONLY to container types (dict /
    # list). Scalar leaves at any depth are still emitted — the
    # original "abort at depth > MAX" rule silently dropped the entire
    # value when a UUID happened to sit one level deeper than the
    # ceiling. Real-world payloads (BlueMarble cart, telco catalogs)
    # routinely place IDs 7-9 levels deep; missing them defeats the
    # whole correlator. The container check still bounds runaway
    # recursion into pathological self-referential blobs.
    if isinstance(obj, dict):
        if depth > _NESTED_JSON_MAX_DEPTH:
            return
        for k, v in obj.items():
            _walk_json(v, key_path + [str(k)], depth + 1, out, location,
                       unwraps_remaining)
    elif isinstance(obj, list):
        if depth > _NESTED_JSON_MAX_DEPTH:
            return
        for i, v in enumerate(obj):
            _walk_json(v, key_path + [str(i)], depth + 1, out, location,
                       unwraps_remaining)
    elif isinstance(obj, (str, int, float, bool)):
        if isinstance(obj, bool):
            return
        sv = str(obj)
        # ── JSON-in-string envelope: recurse with a fresh budget ──
        # We try the unwrap BEFORE the ``_looks_interesting`` check
        # because the WHOLE envelope is way too long to look
        # interesting on its own — but the inner leaves usually are.
        if unwraps_remaining > 0 and isinstance(obj, str):
            inner = _maybe_decode_json_string(sv)
            if inner is not None:
                _walk_json(
                    inner, key_path, depth + 1, out, location,
                    unwraps_remaining - 1,
                )
                # Fall through: the envelope ITSELF might still be
                # an interesting literal in some edge case (e.g.
                # short JSON like ``[1,2,3]``). _looks_interesting
                # below will normally reject long envelopes.
        if _looks_interesting(sv):
            # field = last meaningful key (skips numeric array indices)
            field = ""
            for kp in reversed(key_path):
                if not kp.isdigit():
                    field = kp
                    break
            if not field and key_path:
                field = key_path[-1]
            out.append((sv, location, field))


def _consumer_literals(req: dict) -> list[tuple[str, str, str]]:
    """Walk a parsed-request record and yield ``(value, location, field)``
    tuples for every interesting literal. ``location`` is one of
    ``url|query|path|header|body|cookie`` and ``field`` is the property
    name we can use for a parameter-name suggestion."""
    out: list[tuple[str, str, str]] = []

    # Query string parameters
    if req.get("query"):
        for k, v in urllib.parse.parse_qsl(req["query"], keep_blank_values=True):
            if _looks_interesting(v):
                out.append((v, "query", k))

    # Path segments — last segment of a REST URL is often the resource id
    path = req.get("path") or ""
    for seg in [s for s in path.split("/") if s]:
        if _looks_interesting(seg):
            out.append((seg, "path", "id"))

    # Headers — Authorization / X-CSRF / Cookie are the usual suspects
    for hk, hv in (req.get("headers") or {}).items():
        if not hv:
            continue
        hk_lower = hk.lower()
        # Cookies: split by `;` then `name=value`; each value is a candidate
        # in its own right.
        if hk_lower == "cookie":
            for cookie in (hv or "").split(";"):
                cookie = cookie.strip()
                if "=" in cookie:
                    ck, _, cv = cookie.partition("=")
                    cv = cv.strip().strip('"')
                    if _looks_interesting(cv):
                        out.append((cv, "cookie", ck.strip()))
            continue
        # Authorization / X-Auth / etc: strip the scheme prefix ("Bearer ").
        if _looks_interesting(hv):
            out.append((hv, "header", hk))
        parts = (hv or "").split(maxsplit=1)
        if len(parts) == 2 and _looks_interesting(parts[1]):
            out.append((parts[1], "header", hk))
        # Also try comma-split for headers like "X-Trace: id, id2".
        if "," in (hv or ""):
            for chunk in hv.split(","):
                chunk = chunk.strip()
                if _looks_interesting(chunk):
                    out.append((chunk, "header", hk))

    # Body — JSON (recurse) or raw form-encoded
    body_json = req.get("body_json")
    if body_json is not None:
        _walk_json(body_json, [], 0, out, "body")
    elif req.get("body"):
        # form / raw — split on common separators and scan
        for chunk in re.split(r"[&;\n\r,]", req["body"]):
            if "=" in chunk:
                k, _, v = chunk.partition("=")
                vs = urllib.parse.unquote(v)
                if _looks_interesting(vs):
                    out.append((vs, "body", urllib.parse.unquote(k)))

    return out


# ── Source matching ───────────────────────────────────────────────────────
def _find_in_body(value: str, body: str) -> tuple[bool, str, str]:
    """Search ``body`` for ``value``. Returns ``(found, kind, context_excerpt)``.
    ``kind`` distinguishes a JSON value match (``"json"``) from a plain
    substring (``"text"``). The context excerpt is ±60 chars around the
    first match so the UI can show *where* it came from."""
    if not body or not value:
        return False, "", ""
    pos = body.find(value)
    if pos == -1:
        # Try the URL-encoded form before giving up — values often differ
        # between request and response transport.
        enc = urllib.parse.quote(value, safe="")
        pos = body.find(enc)
        if pos == -1:
            return False, "", ""
    start = max(0, pos - 60)
    end   = min(len(body), pos + len(value) + 60)
    excerpt = body[start:end].replace("\n", "\\n")
    # Was the match adjacent to a JSON ``"key":`` pattern? (rough sniff)
    kind = "text"
    pre  = body[max(0, pos - 80):pos]
    json_key_match = re.search(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"$', pre)
    if json_key_match:
        kind = "json"
    return True, kind, excerpt


def _find_in_headers(value: str, headers: dict) -> tuple[bool, str, str]:
    """Same idea but scans response headers, useful for Set-Cookie / Location
    / ETag values that downstream requests often consume."""
    for k, v in (headers or {}).items():
        if value in (v or ""):
            return True, k, (v or "")[:160]
        # Cookies are usually ``name=value; HttpOnly``; check the cookie
        # value portion separately.
        if k.lower() == "set-cookie":
            for cookie in (v or "").split(";"):
                if value in cookie:
                    return True, k, cookie[:160]
    return False, "", ""


# ── Rolling header detection ──────────────────────────────────────────────
def _looks_dynamic_header_value(value: str) -> bool:
    """A *much* more permissive sibling of :func:`_looks_interesting` for
    the rolling-header detector.

    The "dynamic" candidates we want to surface include things the body
    scanner deliberately rejects:

      * **Very long blobs** — auth tokens, signed payloads, encrypted
        session strings can easily reach 1–4 KiB. ``_looks_interesting``
        caps at 512 chars to avoid HTML-body false positives; for
        rolling header detection that cap is wrong (a 2 KiB Authorization
        header is the LITERAL textbook case we want).
      * **Base64-ish blobs** — heavy ``+``/``/``/``=`` usage. The
        2-character-class rule still applies.

    We still reject:

      * < 12 chars (short header values are almost always static)
      * pure stop-list matches (``GET``, ``application/json``, …)
      * URLs (rolling URL headers belong in the body-source scan, not
        here)
    """
    if not value or len(value) < 12:
        return False
    s = value
    if s in _STOP_LITERALS or s.lower() in _STOP_LITERALS:
        return False
    if s.startswith(("http://", "https://")):
        return False
    has_letter = any(c.isalpha() for c in s)
    has_digit  = any(c.isdigit() for c in s)
    has_sym    = any(c in "-_+/=:." for c in s)
    classes = sum([has_letter, has_digit, has_sym])
    return classes >= 2


def _detect_rolling_headers(snapshots: list[dict],
                            requests:  list[dict],
                            snap_order_to_parsed_idx: dict[int, int]) -> list[dict]:
    """Find headers whose values are produced by some response and then
    consumed by a later request — i.e. the same pattern the Locust
    pipeline calls "Pattern C / always_send / rolling correlation".

    Algorithm — chronological walk:

      1. For each header name observed across the recording, collect the
         ordered timeline ``[(snap_order, kind, value)]`` where kind is
         ``"request"`` (Action.c sent it) or ``"response"`` (server
         returned it).
      2. Walk the timeline. Track ``current_value`` (None initially).
         When we see a *response* with a new dynamic value, mark a
         **producer point** there and set ``current_value = V``. When we
         later see a *request* carrying that same value, mark a
         **consumer point**. Subsequent responses with a different
         dynamic value become NEW producer points (the chain keeps
         rolling).
      3. A header qualifies as "rolling" only if at least one producer
         has at least one downstream consumer with the same value. Static
         headers (User-Agent, Accept-*) are filtered out up front via
         :data:`_NEVER_ROLLING_HEADERS`.

    Each emitted candidate gives Stage 5 enough to:

      * insert ``web_reg_save_param("p_<name>", "LB=<Header>: ",
        "RB=\r\n", "Search=Headers", LAST);`` BEFORE every producer
        request (the ``\r\n`` shows up in source as ONE escape pair
        that the C compiler bakes into a real CR+LF byte sequence —
        VuGen treats LB/RB as opaque bytes, so the legacy
        double-escaped ``\\\\r\\\\n`` form would never match a real
        HTTP header line ending in 0x0D 0x0A), and
      * insert ``web_add_header("<Header>", "{p_<name>}");`` BEFORE every
        consumer request.

    Producer ``request_index`` values that don't resolve to a parsed
    Action.c slot are still emitted as ``None`` — the UI can flag the
    chain as "producer was filtered out; consumers will run with the
    initially-recorded literal" rather than silently dropping the row.
    """
    # 1) Per-header timeline. We only record dynamic-looking values so
    #    the noise floor stays low.
    timelines: dict[str, list[tuple[int, str, str, dict]]] = {}
    # The display-case name (first one we see wins) — keeps "X-CSRF-Token"
    # rather than collapsing to "x-csrf-token" everywhere.
    display_name: dict[str, str] = {}

    for snap in snapshots:
        order = snap.get("order")
        if not isinstance(order, int):
            continue
        req_h  = (snap.get("request")  or {}).get("headers") or {}
        resp_h = (snap.get("response") or {}).get("headers") or {}
        for hname, hvalue in req_h.items():
            key = (hname or "").lower()
            if not key or key in _NEVER_ROLLING_HEADERS:
                continue
            if not _looks_dynamic_header_value(hvalue or ""):
                continue
            display_name.setdefault(key, hname)
            timelines.setdefault(key, []).append((order, "request", hvalue, snap))
        for hname, hvalue in resp_h.items():
            key = (hname or "").lower()
            if not key or key in _NEVER_ROLLING_HEADERS:
                continue
            if not _looks_dynamic_header_value(hvalue or ""):
                continue
            display_name.setdefault(key, hname)
            timelines.setdefault(key, []).append((order, "response", hvalue, snap))

    # We now ALSO want to flag headers whose VALUES were almost certainly
    # generated by a producer we DIDN'T capture (login pre-recording,
    # in-page JS that mints tokens, OAuth refresh on a non-recorded
    # endpoint, …). The signal is: the same header name carries multiple
    # distinct dynamic-looking values across the recording. Even without
    # a Stage-5-auto-injectable producer, the user needs to know this
    # header is dynamic so they can wire a manual ``web_param_load_from_file``
    # or move the token capture into ``vuser_init``.
    #
    # We also scan response BODIES for header values: many real flows
    # extract tokens from JSON bodies (``{"access_token": "..."}``) and
    # only THEN set them on subsequent request headers — so the
    # producer is in the body, not the response header.

    # Build the timeline against bodies once so we can attribute each
    # request value back to the FIRST response (header OR body) that
    # carried it. ``kept_in_order`` filtering happens upstream — here we
    # just need the prior-snapshots view.
    snaps_in_order = sorted(snapshots, key=lambda s: s.get("order") or 0)

    def _find_producer_for_value(value: str, before_order: int) -> dict | None:
        """Find the FIRST snapshot whose response (headers or body)
        carries ``value`` and whose order is strictly less than
        ``before_order``. Returns the producer's metadata or None.

        Crucially we record the ±60-char context excerpt around the
        match so Stage 5 can synthesise an LB/RB pair for the
        ``web_reg_save_param`` call. Without context Stage 5 would
        have to fall back to ``LB=<value>`` style placeholders, which
        wouldn't work at runtime.
        """
        if not value:
            return None
        for s in snaps_in_order:
            o = s.get("order") or 0
            if o >= before_order:
                break
            resp = s.get("response") or {}
            body = resp.get("body") or ""
            ok, kind, ctx = _find_in_body(value, body)
            if ok:
                return {
                    "snapshot_id":    s.get("snapshot_id"),
                    "snapshot_order": o,
                    "request_index":  snap_order_to_parsed_idx.get(o),
                    "value":          value,
                    "found_in":       "body",
                    "kind":           kind,      # "json" / "text"
                    "context":        ctx,
                }
            resp_h = resp.get("headers") or {}
            ok, hk, hctx = _find_in_headers(value, resp_h)
            if ok:
                return {
                    "snapshot_id":    s.get("snapshot_id"),
                    "snapshot_order": o,
                    "request_index":  snap_order_to_parsed_idx.get(o),
                    "value":          value,
                    "found_in":       f"header:{hk}",
                    "kind":           "header",
                    "header":         hk,
                    "context":        hctx,
                }
        return None

    rolling: list[dict] = []
    cand_id = 0

    for key, events in timelines.items():
        events.sort(key=lambda e: (e[0], 0 if e[1] == "response" else 1))

        # Count distinct dynamic-looking values seen on the REQUEST side.
        # This is the "is this header rotating?" signal — independent of
        # whether we found a producer.
        req_values = {e[2] for e in events if e[1] == "request" and e[2]}
        n_distinct_req_values = len(req_values)

        # Hard-chain path: we have at least one producer in scope.
        has_response_producer = any(e[1] == "response" for e in events)

        # ── Hard-chain pass (Pattern C) ───────────────────────────
        # Walk the timeline and build response→request chains.
        producers: list[dict] = []
        consumers: list[dict] = []
        current_value: str | None = None
        current_producer_idx: int | None = None
        chain_kind = None   # "header_response" | "body_response" | "soft"

        for snap_order, kind, value, snap in events:
            if kind == "response":
                if value != current_value:
                    parsed_idx = snap_order_to_parsed_idx.get(snap_order)
                    producers.append({
                        "snapshot_id":    snap.get("snapshot_id"),
                        "snapshot_order": snap_order,
                        "request_index":  parsed_idx,
                        "value":          value,
                        "found_in":       "header",
                    })
                    current_value = value
                    current_producer_idx = len(producers) - 1
            else:  # request
                if value == current_value and current_producer_idx is not None:
                    parsed_idx = snap_order_to_parsed_idx.get(snap_order)
                    if parsed_idx is None:
                        continue
                    # Strict producer < consumer guard.
                    #
                    # When a single recorded request both sends AND
                    # receives the same dynamic header (classic case:
                    # an echo-style session endpoint that takes
                    # ``Context-Id: ABC`` in the request and returns
                    # ``Context-Id: ABC`` in the response), the events
                    # list contains BOTH a response and a request entry
                    # at the SAME ``snap_order``. Sort tie-breaks the
                    # response first → it becomes the producer; then
                    # the request entry — at the same snap_order, so
                    # ``snap_order_to_parsed_idx`` maps both sides to
                    # the SAME parsed-Action index — would be picked up
                    # as a consumer of itself.
                    #
                    # Stage 5 then inserts ``web_reg_save_param`` and
                    # ``web_add_header("X", "{p_X_<n>}")`` BOTH before
                    # the same request, producing exactly the broken
                    # snippet the user reported (save fires AFTER the
                    # header is already on the wire). Drop these.
                    producer = producers[current_producer_idx]
                    producer_idx = producer.get("request_index")
                    if producer_idx is not None and producer_idx >= parsed_idx:
                        continue
                    consumers.append({
                        "snapshot_id":    snap.get("snapshot_id"),
                        "snapshot_order": snap_order,
                        "request_index":  parsed_idx,
                        "value":          value,
                        "step_name":      requests[parsed_idx].get("step_name", "")
                                          if 0 <= parsed_idx < len(requests) else "",
                        "producer_pos":   current_producer_idx,
                    })

        if consumers:
            chain_kind = "header_response"
            used_pos = {c["producer_pos"] for c in consumers}
            producers = [p for i, p in enumerate(producers) if i in used_pos]
        else:
            # ── Body-producer pass ──────────────────────────────
            # Header's value never appeared in a response *header*,
            # but might be set from a JSON token in a response *body*.
            # Iterate the request-side events and try to attribute
            # each unique value to its body producer.
            req_events = sorted([e for e in events if e[1] == "request"],
                                key=lambda e: e[0])
            value_to_prod: dict[str, dict] = {}
            for snap_order, _kind, value, snap in req_events:
                if not value:
                    continue
                if value in value_to_prod:
                    continue   # already attributed
                prod = _find_producer_for_value(value, snap_order)
                if prod:
                    value_to_prod[value] = prod

            if value_to_prod:
                # Build producers list + consumers list, deduped.
                seen_producer_pos: dict[int, int] = {}
                for snap_order, _k, value, snap in req_events:
                    prod = value_to_prod.get(value)
                    if not prod:
                        continue
                    parsed_idx = snap_order_to_parsed_idx.get(snap_order)
                    if parsed_idx is None:
                        continue
                    # Strict producer < consumer guard (body-producer
                    # variant). Same rationale as the header_response
                    # pass: the producer must come strictly before the
                    # consumer in parsed-Action order, otherwise the
                    # save_param can't possibly populate in time.
                    prod_idx = prod.get("request_index")
                    if prod_idx is not None and prod_idx >= parsed_idx:
                        continue
                    # Add producer (once per producer order). Done AFTER
                    # the guard so we don't register a producer we then
                    # never use — keeps the producers[] list tight.
                    p_order = prod["snapshot_order"]
                    if p_order not in seen_producer_pos:
                        producers.append(prod)
                        seen_producer_pos[p_order] = len(producers) - 1
                    consumers.append({
                        "snapshot_id":    snap.get("snapshot_id"),
                        "snapshot_order": snap_order,
                        "request_index":  parsed_idx,
                        "value":          value,
                        "step_name":      requests[parsed_idx].get("step_name", "")
                                          if 0 <= parsed_idx < len(requests) else "",
                        "producer_pos":   seen_producer_pos[p_order],
                    })
                if consumers:
                    chain_kind = "body_response"

        # ── Soft-chain pass ───────────────────────────────────────
        # If we still have nothing but the header's VALUES rotate
        # (multiple distinct dynamic-looking strings across the
        # recording), emit a "manual review" entry. The user can:
        #   • parameterise via ``web_param_load_from_file`` (recorded
        #     values stored in a data file), or
        #   • move the token issuance into ``vuser_init`` so it runs
        #     once before Action() starts.
        # We DON'T emit soft chains for static-value headers (e.g.
        # Authorization with the same Bearer literal everywhere — no
        # rotation, no correlation needed).
        if not consumers and n_distinct_req_values >= 2:
            # Build a "consumer-only" view so the UI can still surface
            # this and Stage 5 can warn rather than silently drop.
            for snap_order, kind, value, snap in events:
                if kind != "request":
                    continue
                parsed_idx = snap_order_to_parsed_idx.get(snap_order)
                if parsed_idx is None:
                    continue
                consumers.append({
                    "snapshot_id":    snap.get("snapshot_id"),
                    "snapshot_order": snap_order,
                    "request_index":  parsed_idx,
                    "value":          value,
                    "step_name":      requests[parsed_idx].get("step_name", "")
                                      if 0 <= parsed_idx < len(requests) else "",
                    "producer_pos":   None,   # no producer in scope
                })
            if consumers:
                chain_kind = "soft"

        if not consumers:
            continue

        cand_id += 1
        param_name = _suggest_name(display_name[key].replace("-", "_"), "")
        rolling.append({
            "id":               f"r{cand_id:04d}",
            "header_name":      display_name[key],
            "param_name":       f"p_{param_name}",
            "chain_kind":       chain_kind,     # "header_response" / "body_response" / "soft"
            "value_count":      n_distinct_req_values,
            "producer_count":   len(producers),
            "consumer_count":   len(consumers),
            "producers":        producers,
            "consumers":        consumers,
            # Stage 5 uses this to build the ``web_reg_save_param``
            # boundary spec. For body producers we don't ship LB/RB
            # (Stage 5 will compute them from the response body context
            # at apply time, like it already does for ``c_order_id``).
            "boundary": (
                # NotFound is omitted — LR defaults to ``ERROR``,
                # which aborts the vuser with a clear "no value
                # found" diagnostic the moment the LB/RB fails to
                # match (instead of saving an empty string that
                # silently leaks into the next request's header).
                #
                # ``RB`` carries a REAL CR+LF byte pair (not the
                # 4-char escape ``\\r\\n``). VuGen treats the
                # boundary string as opaque bytes — it does NOT
                # parse C escape sequences a second time at
                # runtime — so ``"RB=\\\\r\\\\n"`` (which compiles
                # down to the 4 literal chars ``\r\n``) never
                # matches a real header line ending in 0x0D 0x0A.
                # ``_escape_c_string`` re-encodes our actual CR/LF
                # back to source-form ``\r\n`` (4 source chars)
                # which the C compiler bakes into the right two
                # bytes. See _smoke_lr_boundary_crlf for the
                # contract test.
                {
                    "LB":       f"{display_name[key]}: ",
                    "RB":       "\r\n",
                    "Search":   "Headers",
                    "Ord":      "1",
                }
                if chain_kind == "header_response"
                else None
            ),
            "manual_review_note": (
                "Producer not captured in the recording — the token is set "
                "before Action() starts (login, JS bootstrap, or out-of-band "
                "OAuth). Parameterise via a data file or move the issuance "
                "into vuser_init."
                if chain_kind == "soft" else None
            ),
        })

        if len(rolling) >= _MAX_ROLLING_HEADERS:
            break

    # Order:
    #   1. ``header_response`` (cleanest auto-correlation)
    #   2. ``body_response``   (auto-correlatable, but value came from a body)
    #   3. ``soft``            (rotation observed, but producer not in recording)
    # Within each tier, more consumers / higher value-count come first.
    _kind_rank = {"header_response": 0, "body_response": 1, "soft": 2}
    rolling.sort(
        key=lambda r: (
            _kind_rank.get(r.get("chain_kind"), 9),
            -r["consumer_count"],
            -r.get("value_count", 0),
            r["header_name"].lower(),
        )
    )
    return rolling


# ── Client-generated correlation (Case 5) ───────────────────────────────
# Apps that mint their OWN session/transaction identifiers client-side
# (BlueMarble's Context-Id, anti-fraud device IDs, idempotency tokens
# minted in the browser, …) need a fresh value PER VUSER / PER ITERATION
# at replay time — NOT the literal value the recording captured. The
# rolling-header detector above only handles SERVER-issued values
# (response → next request); this detector handles the dual case of
# CLIENT-issued values that never appear in any response body or
# header in the recording.
#
# Detection rule (intentionally narrow):
#   * The value matches a known "synthetic ID" pattern (initial release:
#     ``^[a-f0-9]{32}$`` — lowercase 32-char hex, the textbook
#     UUID-without-dashes / session-token shape).
#   * The value appears in at least one Action.c REQUEST header.
#   * The value DOES NOT appear in any RESPONSE (header or body) of
#     any snapshot. If it did, the rolling-header detector would have
#     picked it up as ``server-issued`` and we should defer to that.
#
# A header qualifies even when only ONE distinct synthetic value was
# seen across the whole recording — single-iteration recordings often
# show only one Context-Id, and the user still wants a fresh value at
# replay time.

# Maximum client-generated candidates we emit per pipeline run. Big
# recordings can have a lot of long-hex headers; we de-dupe by
# (header_name, value) so the UI table stays usable.
_MAX_CLIENT_GENERATED = 50

# Patterns that look like client-minted synthetic IDs. Order matters —
# we attribute each value to the FIRST matching pattern.
import re as _re_mod  # noqa: PLC0415 — local import keeps the top of the file tidy
_CLIENT_GENERATED_PATTERNS: list[tuple[str, str, str]] = [
    # (id, regex, generator_id) — generator_id is what Stage 5 uses to
    # pick the C helper function. Adding a new pattern is a 4-line
    # change here + a new helper in stage5_apply._build_*_helper.
    ("hex32", r"^[a-f0-9]{32}$", "random_hex_32"),
]
_CLIENT_GENERATED_COMPILED: list[tuple[str, "_re_mod.Pattern[str]", str]] = [
    (pid, _re_mod.compile(pat), gen) for pid, pat, gen in _CLIENT_GENERATED_PATTERNS
]


def _classify_client_generated_value(value: str) -> tuple[str, str] | None:
    """Return ``(pattern_id, generator_id)`` for the first matching
    pattern, or ``None`` if no pattern matches. Used to label each
    candidate with the right C helper to emit in Stage 5."""
    if not value:
        return None
    for pid, regex, gen in _CLIENT_GENERATED_COMPILED:
        if regex.match(value):
            return (pid, gen)
    return None


def _suggest_param_name_from_header(header_name: str, ordinal: int) -> str:
    """Convert a header name into a snake_case parameter name with an
    ordinal suffix (``Context-Id`` + 1 → ``context_id_1``).

    Ordinal disambiguates multiple distinct values under the same
    header — e.g. BlueMarble's launch context-id vs login context-id,
    both appearing as the ``Context-Id`` header but with different
    values. The user can rename in the UI; this is just the default."""
    s = (header_name or "").strip()
    s = _re_mod.sub(r"[^A-Za-z0-9]+", "_", s)
    s = _re_mod.sub(r"([a-z])([A-Z])", r"\1_\2", s)
    s = s.strip("_").lower()
    if not s:
        s = "param"
    return f"{s}_{ordinal}"


def _detect_client_generated_candidates(
    snapshots: list[dict],
    requests:  list[dict],
    snap_order_to_parsed_idx: dict[int, int],
    rolling_headers: list[dict],
) -> list[dict]:
    """Find request-header values that look like client-minted synthetic
    IDs and were NOT issued by any response in the recording. Each
    candidate is one (header_name, value) pair the user can opt into
    replacing with a per-iteration random generator at replay time.

    Returns a list of candidate dicts, each shaped like::

        {
          "id":               "g0001",
          "header_name":      "Context-Id",
          "value":            "f9fbe3b94eeb4a43a1c8a89da05631a7",
          "pattern_id":       "hex32",
          "generator":        "random_hex_32",
          "suggested_name":   "context_id_1",
          "scope":            "per_iteration",
          "consumers": [
            {"request_index": 5, "step_name": "launch"},
            {"request_index": 6, "step_name": "init"},
            ...
          ],
          "consumer_count":   N,
          "first_seen_request_index": 5,
        }

    Empty list when the recording has no such values — that's the
    common case for plain HTML/JSON apps that don't mint client-side
    IDs.
    """
    if not requests:
        return []

    # Step 1: which (header_name_lower, value) pairs are ALREADY
    # accounted for by the rolling-header detector? Those are
    # server-issued and we MUST NOT emit them as client-generated, or
    # the user would see two competing offers for the same value.
    rolling_pairs: set[tuple[str, str]] = set()
    for rh in rolling_headers or []:
        hname_l = (rh.get("header_name") or "").strip().lower()
        if not hname_l:
            continue
        for c in rh.get("consumers") or []:
            v = c.get("value") or ""
            if v:
                rolling_pairs.add((hname_l, v))
        for p in rh.get("producers") or []:
            v = p.get("value") or ""
            if v:
                rolling_pairs.add((hname_l, v))

    # Step 2: timeline-aware response indexing.
    #
    # Original implementation: skip if the value EVER appeared in any
    # response. That was too aggressive: it dropped the very common
    # ECHO case where the client mints a session/transaction ID and
    # the server reflects it back in the SAME (or a later) transaction
    # for tracing. Example from the BlueMarble recording —
    #
    #   t8 request : Context-Id: 2d0750318fa54021954d3349f1d303bd
    #   t8 response: Context-Id: 2d0750318fa54021954d3349f1d303bd
    #
    # The request goes out FIRST within the transaction; the server
    # is just bouncing the value back. With the original "any
    # response → skip" rule the value silently disappeared from BOTH
    # the rolling detector (which already enforces producer < consumer
    # by snapshot order) AND the client-generated detector. Result:
    # the user sees the value injected as a stale literal in
    # missing_headers and no correlation offer.
    #
    # New rule: skip only when SOME response with snapshot_order <
    # earliest_request_order containing the value exists — i.e. the
    # server demonstrably issued the value BEFORE any request sent it.
    # Same-snapshot or later responses are echoes and do NOT
    # disqualify the value from being client-generated.
    earliest_response_order: dict[str, int] = {}   # value → earliest order
    response_bodies: list[tuple[int, str]] = []    # (order, body) for body scan

    for snap in snapshots or []:
        order = snap.get("order")
        if order is None:
            continue
        resp = snap.get("response") or {}
        # Response headers — every value, regardless of header name,
        # since we shape-match on value alone.
        for hv in (resp.get("headers") or {}).values():
            if not hv:
                continue
            cur = earliest_response_order.get(hv)
            if cur is None or order < cur:
                earliest_response_order[hv] = order
        body = resp.get("body") or ""
        if body and len(body) <= 1_000_000:
            response_bodies.append((int(order), body))

    # Map parsed-action request_index → originating snapshot order, so
    # a per-request lookup ``request_idx → snap_order`` is O(1).
    parsed_to_snap_order: dict[int, int] = {}
    for snap_order, parsed_idx in (snap_order_to_parsed_idx or {}).items():
        if isinstance(parsed_idx, int) and isinstance(snap_order, int):
            parsed_to_snap_order[parsed_idx] = snap_order

    def _earliest_response_order_for(value: str) -> int | None:
        """Return the earliest snapshot.order where ``value`` appears
        in any response (header or body), or None when never seen.
        We cache the header sweep above; the body sweep is O(N * K)
        in snapshot-count × body-length, mirroring the original
        ``_value_in_any_response_body`` helper but keyed by order."""
        if not value:
            return None
        best = earliest_response_order.get(value)
        for order, body in response_bodies:
            if best is not None and order >= best:
                # Already have a strictly-earlier hit; bail early.
                continue
            if value in body:
                if best is None or order < best:
                    best = order
        return best

    def _is_server_issued(value: str, request_snap_order: int | None) -> bool:
        """True iff some response with snapshot_order strictly less
        than ``request_snap_order`` contains ``value``. Handles None
        request_snap_order (request not mapped to a snapshot — defer
        to the original conservative behaviour: any response presence
        disqualifies)."""
        ero = _earliest_response_order_for(value)
        if ero is None:
            return False
        if request_snap_order is None:
            # No timeline info for this request — fall back to the
            # pre-fix behaviour rather than risk a false positive.
            return True
        return ero < int(request_snap_order)

    # Step 3: per (header_name, value), gather the request rows that
    # carry it. A SAME value may appear on N different requests; we
    # keep them all so the UI shows impact ("replaces 7 calls").
    #
    # We collect HITS from TWO sources and union them:
    #
    #   (A) parsed_action.requests headers — the ground truth for
    #       what's currently in Action.c. Stage 5 substitutes the
    #       literal here directly.
    #   (B) snapshot request headers — what the BROWSER actually sent.
    #       VuGen sometimes drops headers from Action.c (BlueMarble's
    #       Context-Id on the post-checkout calls); without scanning
    #       snapshots we'd miss exactly the values the user needs the
    #       client-generated helper for. The cross-link with
    #       missing_headers (run() below) will wire these up at
    #       Stage 5 apply time.
    #
    # Subtlety with the timeline check: the "is server-issued?" answer
    # is a property of the (header_name, value) PAIR, not of any
    # single request. Take the BlueMarble echo case —
    #   t8 request : Context-Id: <X>    (client mints X)
    #   t8 response: Context-Id: <X>    (server echoes X)
    #   t9 request : Context-Id: <X>    (client reuses X)
    #   t9 response: Context-Id: <X>    (server echoes X)
    # If we ran the timeline check per-request, t9 would falsely fail
    # (t8 response has X and 8 < 9, so "server-issued"). The correct
    # check is: does any response containing X come BEFORE the FIRST
    # request (across both sources) that sends X? If not, X is
    # client-minted across the entire transcript and ALL consumers
    # count.
    consumers_per_pair: dict[tuple[str, str], dict[int, int]] = {}
    display_name_per_pair: dict[tuple[str, str], str] = {}
    step_name_per_pair: dict[tuple[str, str], str] = {}

    def _record_hit(hname: str, hvalue: str, parsed_idx: int,
                    snap_order: int, step_name: str) -> None:
        hname_l = hname.strip().lower()
        if hname_l in _NEVER_ROLLING_HEADERS or hname_l in _AUTO_OR_NOISE_HEADERS:
            return
        if _classify_client_generated_value(hvalue) is None:
            return
        key = (hname_l, hvalue)
        # Earliest snap_order per (pair, parsed_idx) — usually parsed_idx
        # appears in only one snapshot, but a defensive min covers the
        # rare case where the same parsed request gets relinked.
        bucket = consumers_per_pair.setdefault(key, {})
        cur = bucket.get(parsed_idx)
        if cur is None or snap_order < cur:
            bucket[parsed_idx] = snap_order
        # Display name: prefer the longest-cased version (``Context-Id``
        # over ``context-id``) — purely a UI nicety.
        cur_display = display_name_per_pair.get(key, "")
        if len(cur_display) < len(hname):
            display_name_per_pair[key] = hname
        # Step name: keep the first non-empty one we find — used as
        # fallback for the consumer entry's step_name.
        if step_name and key not in step_name_per_pair:
            step_name_per_pair[key] = step_name

    # Pass A: parsed_action.requests headers.
    for ridx, req in enumerate(requests):
        req_snap_order = parsed_to_snap_order.get(ridx)
        if req_snap_order is None:
            continue
        step = req.get("step_name", "")
        for hname, hvalue in (req.get("headers") or {}).items():
            if not hname or not hvalue:
                continue
            _record_hit(hname, hvalue, ridx, req_snap_order, step)

    # Pass B: snapshot request headers (catches headers VuGen dropped
    # from Action.c — without this, BlueMarble-style apps where the
    # recorder filters Context-Id off the post-checkout requests get
    # no client-generated candidate at all).
    snap_to_parsed: dict[int, int] = {
        int(sno): int(pidx) for pidx, sno in parsed_to_snap_order.items()
    }
    for snap in (snapshots or []):
        snap_o = snap.get("order")
        if not isinstance(snap_o, int):
            continue
        parsed_idx = snap_to_parsed.get(snap_o)
        if parsed_idx is None:
            continue
        # Step name comes from the parsed_action request when we have
        # one, otherwise fall back to the snapshot's URL path tail.
        step = ""
        if 0 <= parsed_idx < len(requests):
            step = (requests[parsed_idx] or {}).get("step_name", "")
        rq_headers = (snap.get("request") or {}).get("headers") or {}
        for hname, hvalue in rq_headers.items():
            if not hname or not hvalue:
                continue
            _record_hit(hname, hvalue, parsed_idx, snap_o, step)

    if not consumers_per_pair:
        return []

    # Per-pair earliest request order — drives the server-issued check.
    earliest_request_order_per_pair: dict[tuple[str, str], int] = {
        key: min(idx_to_order.values())
        for key, idx_to_order in consumers_per_pair.items()
    }

    # Per-pair server-issued decision (computed once).
    server_issued_pairs: set[tuple[str, str]] = set()
    for key, earliest_req_order in earliest_request_order_per_pair.items():
        _, hvalue = key
        if _is_server_issued(hvalue, earliest_req_order):
            server_issued_pairs.add(key)

    # Build the per-pair grouped/ordered shape the legacy emit loop
    # below expects, in first-seen order.
    grouped: dict[tuple[str, str], dict] = {}
    grouped_order: list[tuple[str, str]] = []
    # Sort pairs by their earliest_request_order so context_id_1 ends
    # up assigned to the value that was sent FIRST chronologically.
    sorted_pairs = sorted(
        consumers_per_pair.items(),
        key=lambda kv: (earliest_request_order_per_pair[kv[0]], kv[0]),
    )
    for key, idx_to_order in sorted_pairs:
        hname_l, hvalue = key
        if key in rolling_pairs:
            continue
        if key in server_issued_pairs:
            continue
        cls = _classify_client_generated_value(hvalue)
        if cls is None:
            continue
        pattern_id, generator_id = cls
        consumers_list = []
        # Order consumers by parsed_action index for deterministic UI.
        for parsed_idx in sorted(idx_to_order.keys()):
            step = ""
            if 0 <= parsed_idx < len(requests):
                step = (requests[parsed_idx] or {}).get("step_name", "")
            if not step:
                step = step_name_per_pair.get(key, "")
            consumers_list.append({
                "request_index": parsed_idx,
                "step_name":     step,
            })
        grouped[key] = {
            "header_name":  display_name_per_pair.get(key) or hname_l,
            "value":        hvalue,
            "pattern_id":   pattern_id,
            "generator":    generator_id,
            "first_index":  min(idx_to_order.keys()),
            "consumers":    consumers_list,
        }
        grouped_order.append(key)

    if not grouped:
        return []

    # Step 4: emit candidates. Within a single header_name, number the
    # distinct values in first-seen order so BlueMarble's launch
    # context-id becomes ``context_id_1`` and the post-login context-id
    # becomes ``context_id_2`` automatically.
    out: list[dict] = []
    per_header_ordinal: dict[str, int] = {}
    cand_id = 0
    for key in grouped_order:
        if cand_id >= _MAX_CLIENT_GENERATED:
            break
        agg = grouped[key]
        hname_l = key[0]
        ordinal = per_header_ordinal.get(hname_l, 0) + 1
        per_header_ordinal[hname_l] = ordinal

        cand_id += 1
        consumers = agg["consumers"]
        out.append({
            "id":              f"g{cand_id:04d}",
            "header_name":     agg["header_name"],
            "value":           agg["value"],
            "pattern_id":      agg["pattern_id"],
            "generator":       agg["generator"],
            "suggested_name":  _suggest_param_name_from_header(
                                  agg["header_name"], ordinal),
            "scope":           "per_iteration",
            "consumers":       consumers,
            "consumer_count":  len(consumers),
            "first_seen_request_index": agg["first_index"],
        })

    # Sort: most impactful first (consumer count desc), then by
    # first-seen request order (so context_id_1 appears before
    # context_id_2 in the UI).
    out.sort(key=lambda c: (
        -c["consumer_count"],
        c["first_seen_request_index"],
        c["header_name"].lower(),
        c["value"],
    ))
    return out


# ── Polling-loop detection (Case 6) ──────────────────────────────────────
#
# Many backend workflows model "long-running" actions (credit check, order
# placement, payment authorisation, shipment booking, anti-fraud review)
# as: client kicks off the job, then the client polls a status endpoint
# every ~1s until the response carries a terminal value
# (Approved / Deferred / Error / Completed / Rejected …).
#
# In a VuGen recording this materialises as N consecutive captures of the
# same ``GET /…/orderStatus/<id>`` (or POST), with timestamps roughly 1s
# apart. After Stage 0.5 host-filtering only the FIRST of those N calls
# usually survives in Action.c (the rest are dropped by the recorder's
# de-dupe pass or by our domain filter), so a faithful replay needs to
# WRAP that first call in a polling loop:
#
#     for (poll_iter = 0; poll_iter < MAX; poll_iter++) {
#         if (poll_iter > 0) lr_think_time(1);
#         web_reg_save_param_ex("ParamName=poll_status", LB=…, RB=…);
#         web_url(…);  // the recorded call
#         status = lr_eval_string("{poll_status}");
#         if (strstr(status, "Approved")) break;   // success terminals
#         if (strstr(status, "Deferred")) break;
#     }
#     if (poll_iter >= MAX) { lr_error_message(…); lr_exit(LR_FAIL); }
#
# The detector below identifies a candidate by:
#
#   1. Walking ``snapshots`` (sorted by recording order) and grouping
#      strictly consecutive snapshots that share the same (URL, method).
#      "Strictly consecutive" — because the same status URL may legitimately
#      be hit at very different points in a multi-flow script and those
#      should NOT be lumped together.
#   2. Requiring at least ``_POLL_MIN_RUN_LEN`` (3) snapshots in a row.
#   3. For each candidate run, walking the response bodies in parallel and
#      looking for a JSON leaf path whose value is constant across the
#      first N-1 responses and DIFFERS on the last response — that's the
#      classic "still pending until the terminal answer" signature. Empty
#      / null / whitespace early values + any non-empty late value is the
#      strongest signal; we also accept "stable string A → different string
#      B" (e.g. "Pending" → "Approved").
#   4. Emitting a row with the parsed_action index of the FIRST call
#      (which is the one that survives in Action.c and is therefore the
#      one Stage 5 will rewrite into a loop), plus enough metadata for
#      the UI to let the user edit the success-terminal list and the
#      max-iteration cap before applying.
#
# What we deliberately DO NOT do here:
#
#   * Fuse two non-consecutive runs of the same URL — the user explicitly
#     said different parts of the script may legitimately hit the same
#     status endpoint and shouldn't be merged.
#   * Detect polling on URLs that have no response-body variation across
#     the run — without a terminal-value signal Stage 5 has nothing to
#     break out of the loop with.
#   * Promote runs of length 2 — could be a retry, could be unrelated.
_POLL_MIN_RUN_LEN = 3
# Heuristic: short string values that look like "still in progress"
# placeholders. When the first N-1 responses hit one of these and the
# last response carries something else, that's the strongest polling
# signal we can pick up without external knowledge of the API.
_POLL_INPROGRESS_LITERALS = frozenset({
    "", "null", "none", "pending", "processing", "inprogress",
    "in_progress", "in-progress", "queued", "submitted", "scheduled",
    "running", "started", "initiated", "created", "open", "active",
    "waiting", "wip", "todo",
})
# Field names whose terminal-transition is the polling break signal
# (rather than e.g. an ID that just happens to populate at the same
# time). The match is on the LAST path segment, case-insensitive,
# substring — so ``creditCheckStatus`` and ``orderStatus`` match the
# ``status`` rule, and ``processingState`` matches the ``state`` rule.
# Order matters only for documentation; the picker scores against the
# whole set.
_POLL_STATUS_FIELD_HINTS = (
    "status", "state", "phase", "outcome", "result", "verdict",
    "decision", "stage", "lifecycle", "step", "completion",
)
# Terminal-value shapes that REALLY look like a status string (vs an
# ID being populated). Used to break ties when multiple candidate paths
# qualify; we'd rather wrap the loop around a string-status transition
# than a numeric-ID populate.
_POLL_KNOWN_TERMINAL_TOKENS = frozenset({
    "approved", "completed", "complete", "done", "success",
    "successful", "deferred", "denied", "rejected", "failed",
    "failure", "error", "errored", "cancelled", "canceled",
    "expired", "timeout", "finished", "finalised", "finalized",
    "fulfilled", "shipped", "delivered", "active", "ready",
})


def _coerce_leaf_str(v) -> str | None:
    """Normalise a JSON leaf to a comparable string, or ``None`` if the
    leaf is itself a container. ``json.dumps(None)`` gives ``"null"``,
    matching the placeholder list above."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return v
    return None  # dict / list — not a leaf for our purposes


def _flatten_json_leaves(obj, path: list[str], out: dict[str, str],
                         depth: int = 0) -> None:
    """Walk ``obj`` and stash every scalar leaf under its dotted/indexed
    path so two response bodies can be diffed by path. Bounded by
    ``_NESTED_JSON_MAX_DEPTH`` so a self-referential blob can't loop.

    Path shape mirrors common JSON-pointer notation: dict keys append
    ``.<key>`` and list indices append ``[<i>]``. Multiple leaves under
    the same path (e.g. a list of dicts each with a ``status`` field)
    keep their distinct paths thanks to the index, so a polling response
    with ``creditCheck[0].status`` and ``creditCheck[1].status`` can be
    diffed independently."""
    if depth > _NESTED_JSON_MAX_DEPTH:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kpath = path + [f".{k}"]
            if isinstance(v, (dict, list)):
                _flatten_json_leaves(v, kpath, out, depth + 1)
            else:
                leaf = _coerce_leaf_str(v)
                if leaf is not None:
                    out["".join(kpath)] = leaf
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            ipath = path + [f"[{i}]"]
            if isinstance(v, (dict, list)):
                _flatten_json_leaves(v, ipath, out, depth + 1)
            else:
                leaf = _coerce_leaf_str(v)
                if leaf is not None:
                    out["".join(ipath)] = leaf


def _parse_json_body(body: str):
    """Best-effort JSON parse of a response body. Returns the parsed
    object on success or None when the body isn't valid JSON. We don't
    duck-type as aggressively as Stage 2's body classifier here — a
    polling endpoint that returns non-JSON would likely need a regex-
    based status capture, which is out of scope for the MVP detector."""
    if not body:
        return None
    s = body.lstrip()
    if not s or s[0] not in "{[":
        return None
    try:
        return json.loads(body)
    except (ValueError, TypeError):
        return None


def _suggest_polling_terminator(values: list[str]) -> tuple[str, list[str]] | None:
    """Given the per-snapshot leaf values for a single JSON path across
    the polling run, decide whether this path is the "status field" the
    loop should break on. Returns ``(terminal_value, success_terminals)``
    on a hit, or ``None`` when the path doesn't look like a status field.

    Two acceptance shapes:

      A) **In-progress → terminal**: every value before the last falls
         into ``_POLL_INPROGRESS_LITERALS`` (case-insensitive) AND the
         last value does NOT. This matches the BlueMarble shape:
         ``status: null, null, …, "Approved"``.
      B) **Stable A → different stable B**: every value before the last
         is identical (and non-empty) AND the last value is different.
         Catches ``status: "Pending", "Pending", …, "Done"`` where the
         in-progress label isn't in our placeholder list.

    The success-terminals list returned to Stage 4 is seeded with the
    last observed value; the user adds peers (Deferred, Completed, …)
    in the UI before applying.
    """
    if len(values) < _POLL_MIN_RUN_LEN:
        return None
    head, tail = values[:-1], values[-1]
    norm = lambda s: (s or "").strip().lower()
    if norm(tail) in _POLL_INPROGRESS_LITERALS or not tail.strip():
        # The LAST observation is itself an in-progress value — the
        # job didn't finish during recording. Can't infer a terminal.
        return None
    head_norms = {norm(h) for h in head}
    # Shape A: every prior value was an in-progress placeholder.
    if head_norms.issubset(_POLL_INPROGRESS_LITERALS):
        return tail, [tail]
    # Shape B: every prior value identical, last differs.
    if len(head_norms) == 1 and norm(tail) not in head_norms:
        return tail, [tail]
    return None


def _detect_polling_loops(snapshots: list[dict],
                          requests:  list[dict],
                          snap_order_to_parsed_idx: dict[int, int]) -> list[dict]:
    """Find polling patterns in the recording. See module-level comment
    for the algorithm; returns a list of polling-loop candidates ready
    to be carried straight through Stage 4 into Stage 5.

    The returned shape (one entry per detected loop)::

        {
          "step_name":            "orderStatus_500000057",
          "url":                  "https://…/orderStatus/500000057?…",
          "method":               "GET",
          "first_request_index":  53,            # parsed_action.requests[]
          "snapshot_orders":      [112,113,…,127],
          "poll_count":           16,
          "interval_seconds":     1.0,           # observed median
          "status_path":          ".data.creditCheck[0].status",
          "status_lb":            "\"status\":",
          "status_rb":            ",",
          "observed_values":      [null, null, …, "Approved"],
          "terminal_value":       "Approved",
          "success_terminals":    ["Approved"],  # user-editable in UI
          "max_iterations":       60,            # default; user-editable
          "interval_seconds_default": 1,
        }

    Stage 4 carries the user's edits (success_terminals, max_iterations)
    forward into ``allowed_vars.json`` under the same shape; Stage 5
    reads that and emits the for-loop.
    """
    if not snapshots:
        return []
    ordered = sorted(snapshots, key=lambda s: s.get("order") or 0)

    # Walk consecutively, grouping by (url, method).
    groups: list[list[dict]] = []
    cur: list[dict] = []
    last_key: tuple[str, str] | None = None
    for s in ordered:
        req = s.get("request") or {}
        url = req.get("url") or ""
        method = (req.get("method") or "").upper()
        if not url:
            if cur:
                groups.append(cur); cur = []
            last_key = None
            continue
        key = (url, method)
        if key == last_key:
            cur.append(s)
        else:
            if cur:
                groups.append(cur)
            cur = [s]
            last_key = key
    if cur:
        groups.append(cur)

    candidates: list[dict] = []
    for grp in groups:
        if len(grp) < _POLL_MIN_RUN_LEN:
            continue
        # Need response bodies on every snapshot in the run for the
        # diff to be meaningful. (The first one might be filtered out;
        # we tolerate that by skipping the run.)
        leaves_per_snap: list[dict[str, str]] = []
        for s in grp:
            body = (s.get("response") or {}).get("body") or ""
            j = _parse_json_body(body)
            if j is None:
                leaves_per_snap.append({})
            else:
                leaves: dict[str, str] = {}
                _flatten_json_leaves(j, [], leaves)
                leaves_per_snap.append(leaves)
        # Common-paths intersection: a path must be present in every
        # snapshot for us to compare its value series.
        common_paths: set[str] | None = None
        for leaves in leaves_per_snap:
            keys = set(leaves.keys())
            common_paths = keys if common_paths is None else (common_paths & keys)
        if not common_paths:
            continue

        # Pick the path that gives the strongest polling signal. Many
        # endpoints have multiple fields that null-flip at the terminal
        # call (e.g. an order-status response also populates the
        # customer's PAN, the order ID, the package list, …). We score
        # each candidate path by whether its NAME and TERMINAL VALUE
        # look like a status indicator vs an ID-populate side effect:
        #
        #   +3  if the path's last segment matches a known status
        #       hint (``status``, ``state``, ``phase``, …)
        #   +2  if the terminal value (lowercased) is a known status
        #       token (``approved``, ``completed``, ``failed``, …)
        #   +1  if the terminal value is non-numeric (status fields are
        #       usually labels, not IDs)
        #   −1  if the path is deeper than 3 segments (status fields
        #       are usually shallow)
        #
        # Highest score wins. Ties broken by shortest path, then
        # alphabetical, so the choice is deterministic across runs.
        winners: list[tuple[int, int, str, str, list[str], list[str]]] = []
        for path in common_paths:
            series = [leaves[path] for leaves in leaves_per_snap]
            sig = _suggest_polling_terminator(series)
            if sig is None:
                continue
            terminal, success_terminals = sig
            last_seg = path.rsplit(".", 1)[-1].rstrip("]").lstrip("[").lower()
            t_lower = (terminal or "").strip().lower()

            score = 0
            if any(hint in last_seg for hint in _POLL_STATUS_FIELD_HINTS):
                score += 3
            if t_lower in _POLL_KNOWN_TERMINAL_TOKENS:
                score += 2
            try:
                float(terminal)
                # Numeric — an ID being populated, not a status.
            except (TypeError, ValueError):
                score += 1
            depth = path.count(".") + path.count("[")
            if depth > 3:
                score -= 1
            winners.append((score, len(path), path, terminal,
                            success_terminals, series))

        if not winners:
            continue
        winners.sort(key=lambda w: (-w[0], w[1], w[2]))
        score, _, path, terminal, success_terminals, observed = winners[0]
        # If the BEST path scored < 1 (no status hint, no known token,
        # numeric terminal), this run is most likely an ID-populate
        # side effect, not a real polling pattern. Drop it — better to
        # under-report than to wrap a non-polling sequence in a loop.
        if score < 1:
            continue

        # Resolve the parsed_action.requests index for the FIRST
        # snapshot in the run — that's the call Stage 5 will wrap.
        first = grp[0]
        first_order = first.get("order")
        first_request_index = snap_order_to_parsed_idx.get(first_order)
        if first_request_index is None:
            # Filtered-out producer — nothing for Stage 5 to wrap.
            # Surface the row only when we have a parsed_action target.
            continue

        # Step name + interval observation. Snapshots carry a
        # ``timestamp_ms`` when available; fall back to a flat 1-second
        # default if we can't compute one.
        step_name = (
            (requests[first_request_index].get("step_name") or "")
            if 0 <= first_request_index < len(requests) else ""
        )
        intervals: list[float] = []
        for a, b in zip(grp, grp[1:]):
            ta = a.get("timestamp_ms"); tb = b.get("timestamp_ms")
            if isinstance(ta, (int, float)) and isinstance(tb, (int, float)) and tb > ta:
                intervals.append((tb - ta) / 1000.0)
        if intervals:
            intervals.sort()
            median = intervals[len(intervals) // 2]
        else:
            median = 1.0

        req0 = (first.get("request") or {})
        # Lookbehind / lookahead boundaries for web_reg_save_param_ex.
        # We embed the JSON key from the path's last segment so the
        # boundary is self-explanatory; Stage 5 will use exactly these.
        last_segment = path.rsplit(".", 1)[-1].rstrip("]").lstrip("[")
        lb = f'"{last_segment}":'
        rb = ","

        candidates.append({
            "step_name":            step_name,
            "url":                  req0.get("url") or "",
            "method":               (req0.get("method") or "").upper(),
            "first_request_index":  first_request_index,
            "snapshot_orders":      [s.get("order") for s in grp],
            "poll_count":           len(grp),
            "interval_seconds":     round(median, 2),
            "interval_seconds_default": 1,
            "status_path":          path,
            "status_lb":            lb,
            "status_rb":            rb,
            "observed_values":      observed,
            "terminal_value":       terminal,
            "success_terminals":    success_terminals,
            "max_iterations":       60,
        })

    # Most observable polls first (longest run = strongest signal),
    # then by parsed_action position so the UI list is deterministic.
    candidates.sort(key=lambda c: (
        -c["poll_count"], c["first_request_index"], c["url"],
    ))
    # Stamp stable ids so Stage 4 can address each row when forwarding
    # user edits (success_terminals, max_iterations, interval). The id
    # is regenerated per Stage 3 run; the UI tracks selections by id
    # within a single session.
    for i, c in enumerate(candidates, 1):
        c["id"] = f"pl{i:04d}"
    return candidates


# ── Concurrent-group detection (Case 7) ──────────────────────────────────
#
# Detect bursts of requests that fire in parallel during a recording (the
# classic "browser fetches HTML, then 30 resources concurrently" waterfall).
# These can be wrapped in `web_concurrent_start(NULL); ... web_concurrent_end(NULL);`
# so the replay mirrors what the browser actually did — instead of running
# everything sequentially, which inflates the elapsed time and misrepresents
# the load profile on the server.
#
# Algorithm (per recording, in 4 passes):
#
#   1. **Build timing series** — pull (parsed_request_index, started_ts_ms,
#      end_ts_ms) for every snapshot that has a `timing` block. Sort by
#      started_ts_ms. Snapshots without timing are silently skipped (the
#      detector is a no-op when the recorder didn't capture it — typical
#      for legacy bundles).
#
#   2. **Find overlap windows** — sliding-window scan: grow a window while
#      the next entry's started_ts_ms is < max(end_ts_ms) of every entry
#      already in the window. The window closes when the next entry starts
#      strictly after every existing one ends.
#
#   3. **Filter** — drop windows that:
#        • have fewer than `_CONCUR_MIN_GROUP_SIZE` entries,
#        • are NOT a contiguous parsed_action range (gap = a sequential
#          request snuck in between two overlapping ones; safer to skip),
#        • intersect a polling-loop range (those are sequential by design).
#
#   4. **Dependency-aware wave split** — within each surviving window,
#      build a producer→consumer DAG from the `candidates` list. Each
#      "wave" = the set of requests in the window with no incoming edges
#      from other in-window requests. The wave becomes one concurrent
#      group; its descendants become the next wave. Per Case A in the
#      design doc: if R5 needs a value from R2, splitting ensures R2 has
#      finished (sequentially) before R5 fires.
#
# Output shape: one entry per accepted group, ready for Stage 4 to forward
# into allowed_vars.json and Stage 5 to wrap with web_concurrent_start/end.

_CONCUR_MIN_GROUP_SIZE = 3
# Minimum mutual-overlap (ms) before we call two requests "concurrent".
# A 5-10ms overlap is typically just browser scheduling jitter, not real
# parallelism. 50ms keeps us conservative.
_CONCUR_MIN_OVERLAP_MS = 50
# Cap how many groups we surface per recording. Even a heavy SPA rarely
# has more than a handful of distinct concurrent bursts — anything past
# this is almost certainly noise from the heuristic.
_CONCUR_MAX_GROUPS = 32


def _max_overlap_clique(
    intervals: list[tuple[int, int, int, int, dict]],
    min_overlap_ms: int,
) -> list[tuple[int, int, int, int, dict]]:
    """Return the largest subset of ``intervals`` where EVERY pair
    mutually overlaps by ≥ ``min_overlap_ms``.

    Each input tuple is ``(parsed_idx, snapshot_order, started_ms,
    end_ms, snap)``. Output preserves recording order (parsed_idx
    ascending) so downstream contiguity checks see a stable shape.

    Why a clique, not just any pairwise-overlap pair? When we wrap
    requests in ``web_concurrent_start(NULL); ... web_concurrent_end(NULL);``,
    the replay engine fires them ALL in parallel. So the only safe
    grouping is one where every member was simultaneously in-flight
    during recording — i.e. they share a common time window of width
    ≥ ``min_overlap_ms``. Three requests A, B, C where A↔B and B↔C
    overlap but A↔C are sequential would, under load, race A vs C —
    if a hidden dependency exists (cookie / session / opaque token
    the auto-correlator missed) the script breaks at replay time.

    Algorithm — interval-graph max clique with a window constraint.
    Interval graphs are perfect, so the max clique equals the max
    point-wise concurrency. We extend that to "max concurrency over
    a window of width ≥ ``min_overlap_ms``" by anchoring the window
    at each interval's start time (the natural latest-start of any
    clique containing it):

      For every candidate window-start ``t`` (= some interval's
      start), the active set ``A(t) = {iv : iv.start ≤ t and
      iv.end ≥ t + min_overlap_ms}`` is the largest clique that
      can be formed with ``t`` as its earliest possible common
      moment. The optimum across all such ``t`` is the max clique.

    O(n²) — fine for n ≤ ``_CONCUR_MAX_GROUPS`` (32).
    """
    n = len(intervals)
    if n == 0:
        return []
    # Iterate over every interval's start as the candidate clique's
    # latest-start (= earliest moment when every member of the clique
    # has begun). For each, gather all intervals that started by that
    # moment AND remain active for at least ``min_overlap_ms`` longer.
    best: list[tuple[int, int, int, int, dict]] = []
    for anchor in intervals:
        t = anchor[2]
        cutoff = t + min_overlap_ms
        active = [iv for iv in intervals
                  if iv[2] <= t and iv[3] >= cutoff]
        if len(active) > len(best):
            best = active
    # Stable order: by parsed_idx so the contiguity check downstream
    # sees the natural recording order (== Action.c order).
    best.sort(key=lambda iv: iv[0])
    return best


def _read_timing(snap: dict) -> tuple[int, int] | None:
    """Pull (started_ts_ms, end_ts_ms) off a snapshot if the recorder
    captured timing. Returns ``None`` when timing is absent or invalid —
    which is the signal to skip that snapshot from the concurrency pass.

    Both fields are required and must be coercible to ``int``; we don't
    fall back to ``order`` because an order-only heuristic would lump
    anything-that-was-recorded-close-together into a fake group (recall
    that ``order`` is a recording sequence number, NOT a timestamp).
    """
    t = snap.get("timing")
    if not isinstance(t, dict):
        return None
    started = t.get("started_ts_ms")
    duration = t.get("duration_ms")
    if not isinstance(started, (int, float)):
        return None
    if not isinstance(duration, (int, float)) or duration < 0:
        return None
    return int(started), int(started) + int(duration)


def _detect_concurrent_groups(
    snapshots: list[dict],
    requests:  list[dict],
    snap_order_to_parsed_idx: dict[int, int],
    candidates: list[dict],
    polling_loops: list[dict],
) -> list[dict]:
    """Find groups of requests that fired in parallel during recording.

    Returns a list of ready-to-wrap concurrent-group dicts (one per wave,
    sorted by first parsed_action index). Empty list when there's no
    timing data, no overlaps meet the threshold, or every overlap window
    fails the contiguity / polling-loop checks.

    Each entry shape::

        {
          "id":                 "cg0001",
          "request_indexes":    [3, 4, 5, 6],     # parsed_action.requests[]
          "snapshot_orders":    [4, 5, 6, 7],     # for cross-ref / UI
          "host":               "petstore.octoperf.com",  # majority host
          "hosts":              ["petstore.octoperf.com"],
          "size":               4,
          "span_ms":            387,
          "anchor_step_name":   "submit_form",    # request just before group
          "first_step_name":    "fetch_logo",
          "had_dependency_split": False,          # True if a wave was split
          "wave_index":         0,                # 0 = primary; 1+ = downstream waves
        }
    """
    if not snapshots:
        return []

    # ── Pass 1: timing series ────────────────────────────────────────
    # Build (parsed_idx, snapshot_order, started_ms, end_ms, snap)
    # tuples. Drop snapshots without timing — the detector silently
    # no-ops on legacy recordings.
    series: list[tuple[int, int, int, int, dict]] = []
    for snap in snapshots:
        order = snap.get("order")
        if not isinstance(order, int):
            continue
        parsed_idx = snap_order_to_parsed_idx.get(order)
        if not isinstance(parsed_idx, int):
            continue
        timing = _read_timing(snap)
        if timing is None:
            continue
        started_ms, end_ms = timing
        series.append((parsed_idx, order, started_ms, end_ms, snap))

    if len(series) < _CONCUR_MIN_GROUP_SIZE:
        return []

    series.sort(key=lambda r: (r[2], r[1]))

    # Build a quick lookup: parsed_idx → polling-loop membership. Any
    # request that's part of a detected polling loop is automatically
    # excluded — those are sequential by design and Stage 5 already
    # wraps them in a for-loop.
    polling_indexes: set[int] = set()
    for pl in polling_loops or []:
        first = pl.get("first_request_index")
        if not isinstance(first, int):
            continue
        for so in pl.get("snapshot_orders") or []:
            ridx = snap_order_to_parsed_idx.get(so)
            if isinstance(ridx, int):
                polling_indexes.add(ridx)
        polling_indexes.add(first)

    # ── Pass 2: overlap windows ─────────────────────────────────────
    # Sliding window. Open a new window with the first eligible entry.
    # Grow while the next entry's started_ms < window_max_end_ms (i.e.
    # it overlaps SOMETHING in the window). Close when no overlap.
    windows: list[list[tuple[int, int, int, int, dict]]] = []
    cur: list[tuple[int, int, int, int, dict]] = []
    cur_max_end = -1
    for entry in series:
        _, _, started, end, _ = entry
        if cur and started < cur_max_end:
            cur.append(entry)
            cur_max_end = max(cur_max_end, end)
        else:
            if len(cur) >= _CONCUR_MIN_GROUP_SIZE:
                windows.append(cur)
            cur = [entry]
            cur_max_end = end
    if len(cur) >= _CONCUR_MIN_GROUP_SIZE:
        windows.append(cur)

    # ── Pass 3: filter (contiguous + min-overlap + polling) ────────
    # Build a parsed_idx → step_name lookup for the output shape.
    def _step_name(ridx: int) -> str:
        if 0 <= ridx < len(requests):
            return (requests[ridx] or {}).get("step_name", "") or ""
        return ""
    def _host_of(snap: dict) -> str:
        return ((snap.get("request") or {}).get("host") or "") or ""

    filtered: list[list[tuple[int, int, int, int, dict]]] = []
    for win in windows:
        # Polling exclusion — if ANY member is in a polling loop, drop
        # the whole window. Mixing polling + concurrency would be
        # incorrect: the for-loop emit and the concurrent-block emit
        # collide on the same request range.
        if any(p in polling_indexes for (p, _, _, _, _) in win):
            continue
        # Defensive: a duplicated parsed_idx (same request appearing
        # twice in the window) means upstream merging produced an
        # ambiguous shape; refuse to wrap it.
        ridxs_in_win = [p for (p, _, _, _, _) in win]
        if len(ridxs_in_win) != len(set(ridxs_in_win)):
            continue
        # ── Mutual-overlap clique trim ─────────────────────────────
        # The original "any-pair-overlaps" gate let through windows
        # where a transitive chain (A↔B, B↔C) was treated as a 3-way
        # concurrency even though A and C ran sequentially. At replay
        # time, web_concurrent_start fires ALL members in parallel —
        # so any pair without real overlap during recording becomes a
        # NEW race condition that didn't exist in production traffic.
        # Trim each window down to the largest subset where every pair
        # shares a common time window of ≥ _CONCUR_MIN_OVERLAP_MS.
        clique = _max_overlap_clique(win, _CONCUR_MIN_OVERLAP_MS)
        if len(clique) < _CONCUR_MIN_GROUP_SIZE:
            continue
        # Re-check contiguity after trimming. The clique members must
        # form a contiguous parsed_action run so Stage 5 can wrap them
        # without re-ordering the trace. Non-contiguous cliques (gap
        # in the middle = a sequential request snuck in during the
        # burst) stay sequential — safer than reshuffling Action.c.
        clique_ridxs = sorted(p for (p, _, _, _, _) in clique)
        if clique_ridxs[-1] - clique_ridxs[0] != len(clique_ridxs) - 1:
            continue
        filtered.append(clique)

    if not filtered:
        return []

    # ── Pass 4: dependency-aware wave split ────────────────────────
    # Build producer→consumer DAG from candidates: producer = the
    # request that EMITS a value into a response; consumer = the
    # request that READS that value. We only care about dependency
    # edges that fall ENTIRELY within a window — cross-window edges
    # are handled by recording order outside the concurrent block.
    edges: dict[int, set[int]] = {}    # producer_idx → {consumer_idx}
    parents: dict[int, set[int]] = {}  # consumer_idx → {producer_idx}
    for cand in candidates or []:
        src = (cand.get("source") or {}).get("request_index")
        if not isinstance(src, int):
            continue
        for cons in cand.get("consumers") or []:
            dst = cons.get("request_index")
            if not isinstance(dst, int) or dst == src:
                continue
            edges.setdefault(src, set()).add(dst)
            parents.setdefault(dst, set()).add(src)

    out: list[dict] = []
    for win in filtered:
        win_indexes = {p for (p, _, _, _, _) in win}
        # Wave decomposition: depth(node) = max(depth(parent_in_window))+1,
        # 0 if no in-window parent. Each depth becomes its own group.
        depth: dict[int, int] = {}
        # Stable parsed-order processing so deterministic depths.
        for ridx in sorted(win_indexes):
            in_win_parents = (parents.get(ridx) or set()) & win_indexes
            depth[ridx] = (max((depth[p] for p in in_win_parents), default=-1) + 1
                           if in_win_parents else 0)
        had_split = max(depth.values()) > 0

        # Group by depth — each wave is one concurrent block.
        by_wave: dict[int, list[int]] = {}
        for ridx, d in depth.items():
            by_wave.setdefault(d, []).append(ridx)

        # Map parsed_idx → window entry for fast lookup of timing/snap.
        by_idx = {p: (p, o, s, e, snap) for (p, o, s, e, snap) in win}

        # Anchor: the request immediately preceding the first wave (the
        # "click" or "submit" that triggered the burst). Purely
        # informational — Stage 5 doesn't consume it; UI uses it.
        first_idx = min(win_indexes)
        anchor_step = ""
        if first_idx > 0:
            anchor_step = _step_name(first_idx - 1)

        for wave_i in sorted(by_wave.keys()):
            wave_idxs = sorted(by_wave[wave_i])
            if len(wave_idxs) < _CONCUR_MIN_GROUP_SIZE:
                # Wave shrunk below the threshold — leave its members
                # sequential. (Common after an aggressive split.)
                continue
            # Re-check wave-internal contiguity: after a split the wave
            # may no longer be a contiguous parsed_action run, in which
            # case Stage 5 can't safely lump it (would re-order the
            # trace). Skip non-contiguous waves silently.
            if wave_idxs[-1] - wave_idxs[0] != len(wave_idxs) - 1:
                continue
            members = [by_idx[r] for r in wave_idxs]
            starts = [m[2] for m in members]
            ends   = [m[3] for m in members]
            hosts_seen: dict[str, int] = {}
            for m in members:
                h = _host_of(m[4])
                if h:
                    hosts_seen[h] = hosts_seen.get(h, 0) + 1
            host_majority = max(hosts_seen, key=hosts_seen.get) if hosts_seen else ""

            # Per-request waterfall: enough metadata for the UI to render a
            # mini-Gantt and for an analyst to manually verify "yes, these
            # really did fire in parallel". ``url_short`` collapses long
            # query strings so the table stays readable; ``url`` keeps the
            # full thing for downloadable evidence JSON.
            window_start = min(starts)
            window_end   = max(ends)
            members_audit: list[dict] = []
            for (p, o, s, e, snap) in members:
                req = (snap.get("request") or {}) if isinstance(snap, dict) else {}
                full_url = req.get("url") or ""
                # ``url_short``: host + path, no query — keeps the row narrow.
                short = full_url.split("?", 1)[0] if full_url else ""
                members_audit.append({
                    "request_index":  p,
                    "snapshot_order": o,
                    "step_name":      _step_name(p),
                    "method":         (req.get("method") or "").upper(),
                    "url":            full_url,
                    "url_short":      short,
                    "host":           _host_of(snap),
                    "started_ts_ms":  s,
                    "duration_ms":    max(0, e - s),
                    "end_ts_ms":      e,
                    "started_offset_ms": s - window_start,
                })

            # Pairwise overlap stats — ``min_overlap_ms`` is the strongest
            # guarantee ("at least these many ms of overlap exists between
            # ANY two members"); ``max_overlap_ms`` reflects the burst
            # peak. Surfaced so users see the evidence weight at a glance.
            min_pair = float("inf")
            max_pair = 0
            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    a_s, a_e = members[i][2], members[i][3]
                    b_s, b_e = members[j][2], members[j][3]
                    ov = max(0, min(a_e, b_e) - max(a_s, b_s))
                    if ov < min_pair: min_pair = ov
                    if ov > max_pair: max_pair = ov
            min_pair_int = 0 if min_pair == float("inf") else int(min_pair)

            out.append({
                "request_indexes":      wave_idxs,
                "snapshot_orders":      [m[1] for m in members],
                "host":                 host_majority,
                "hosts":                sorted(hosts_seen),
                "size":                 len(wave_idxs),
                "span_ms":              window_end - window_start,
                "anchor_step_name":     anchor_step,
                "first_step_name":      _step_name(wave_idxs[0]),
                "had_dependency_split": had_split,
                "wave_index":           wave_i,
                # Audit / evidence chain — the proof the user asked for.
                "window": {
                    "started_ts_ms": window_start,
                    "end_ts_ms":     window_end,
                    "span_ms":       window_end - window_start,
                },
                "members":          members_audit,
                "min_overlap_ms":   min_pair_int,
                "max_overlap_ms":   int(max_pair),
            })
            if len(out) >= _CONCUR_MAX_GROUPS:
                break
        if len(out) >= _CONCUR_MAX_GROUPS:
            break

    out.sort(key=lambda g: (g["request_indexes"][0], g["wave_index"]))
    for i, g in enumerate(out, 1):
        g["id"] = f"cg{i:04d}"
    return out


def run() -> dict:
    """Match every interesting request literal to its first generating
    response. Emits ``candidates.json``."""
    ensure_lr_dirs()
    if not os.path.exists(PARSED_ACTION_FILE):
        return {"ok": False, "error": "parsed_action.json missing — run Stage 2 first.",
                "details": {"logs": ["STAGE3: missing parsed_action"]}}
    if not os.path.exists(SNAPSHOTS_MERGED_FILE):
        return {"ok": False, "error": "snapshots_merged.json missing — run Stage 1 first.",
                "details": {"logs": ["STAGE3: missing snapshots_merged"]}}

    with open(PARSED_ACTION_FILE, "r", encoding="utf-8") as f:
        parsed = json.load(f)
    with open(SNAPSHOTS_MERGED_FILE, "r", encoding="utf-8") as f:
        merged = json.load(f)
    requests = parsed.get("requests", [])
    snapshots = merged.get("snapshots", [])

    logs: list[str] = []
    logs.append(f"STAGE3: scanning {len(requests)} request(s) "
                f"against {len(snapshots)} snapshot(s)")

    # Build two views of the snapshot population so we can match
    # generously:
    #
    #   • ``snap_by_token`` — for the snap_token-linked path. Lets us
    #     answer "what response was the producer for request #X" using
    #     the Snapshot=tN.inf ref VuGen embedded.
    #   • ``kept_in_order`` — every snapshot that kept its body, sorted
    #     by recording order. Used as a FALLBACK so requests without a
    #     usable snap_token still see all prior responses.
    snap_by_token: dict[str, dict] = {}
    kept_in_order: list[dict] = []
    from .stage0_5_filter_hosts import _file_token as _ft
    for s in snapshots:
        tok = _ft(s.get("source_file", "")) or str(s.get("order", ""))
        if tok:
            snap_by_token[tok] = s
        if s.get("kept_body"):
            kept_in_order.append(s)
    kept_in_order.sort(key=lambda r: r.get("order") or 0)

    # Snapshot-order → parsed_action.requests index map.
    #
    # Stage 5 (apply) expects ``source.request_index`` to point INTO the
    # parsed-Action.c request list so it can locate the producer line
    # and insert ``web_reg_save_param`` just above it. The snapshot's
    # own ``order`` field (e.g. 205 for t205) is the RECORDING ORDER —
    # those two indices coincide only by accident in tiny recordings
    # and almost never in real ones (filtering, gaps in the recorder,
    # multi-step transactions all break the mapping). Without this
    # lookup Stage 5 silently skips every save because every order is
    # ≥ len(requests).
    #
    # We match in two passes:
    #   1. By snap_token — parsed_action carries ``snap_token = "205"``
    #      for any web_* call VuGen annotated with ``Snapshot=t205.inf``.
    #      This is the most reliable link.
    #   2. By (URL, method) — fallback for manifestless recordings where
    #      Action.c doesn't carry Snapshot=... tokens. We pair each
    #      parsed request to the snapshot whose URL+method match.
    snap_order_to_parsed_idx: dict[int, int] = {}
    parsed_by_token: dict[str, int] = {}
    parsed_by_url_method: dict[tuple[str, str], int] = {}
    for ridx, req in enumerate(requests):
        tok = (req.get("snap_token") or "").strip()
        if tok:
            parsed_by_token.setdefault(tok, ridx)
        u = req.get("url") or ""
        m = (req.get("method") or "").upper()
        if u:
            parsed_by_url_method.setdefault((u, m), ridx)

    for s in snapshots:
        order = s.get("order")
        if not isinstance(order, int):
            continue
        ridx = parsed_by_token.get(str(order))
        if ridx is None:
            u = (s.get("request") or {}).get("url") or ""
            m = ((s.get("request") or {}).get("method") or "").upper()
            if u:
                ridx = parsed_by_url_method.get((u, m))
        if ridx is not None:
            snap_order_to_parsed_idx[order] = ridx

    def _producer_indices(snap: dict) -> tuple[int | None, int | None]:
        """Return ``(parsed_action_idx_or_None, snapshot_order_or_None)``
        for the snapshot record ``snap``. Used to fill in both indices
        on the ``source`` block — Stage 5 reads ``request_index`` (the
        parsed-Action idx) for insertion; the UI / debugging reads
        ``snapshot_order``."""
        order = snap.get("order") if isinstance(snap.get("order"), int) else None
        ridx  = snap_order_to_parsed_idx.get(order) if order is not None else None
        return ridx, order

    candidates: list[dict] = []
    unmatched:  list[dict] = []   # dynamic-looking values with no source
    missing_headers: list[dict] = []   # snapshot-only headers (Case 2)
    cand_id = 0
    seen_value_per_request: set[tuple[int, str]] = set()

    # Build a token → snapshot lookup so the missing-header pass can find
    # the snapshot that mirrors each Action.c request. The existing
    # snap_by_token covers the most common case (Action.c carries
    # ``Snapshot=t<N>.inf``); we fall back to matching by URL+method when
    # the call doesn't have a snap_token but the consumer URL matches one
    # snapshot exactly.
    snap_by_url_method: dict[tuple[str, str], dict] = {}
    for s in snapshots:
        u = (s.get("request") or {}).get("url") or ""
        m = ((s.get("request") or {}).get("method") or "").upper()
        if u:
            snap_by_url_method.setdefault((u, m), s)

    def _search_value(value: str, this_req: dict, this_ridx: int) -> dict | None:
        """Search every snapshot recorded BEFORE ``this_req``'s own
        snapshot for ``value``. Returns the first match (FIFO ⇒ earliest
        producing response) or None.

        Producer-vs-consumer invariant
        ------------------------------
        The producer snapshot's parsed-Action index MUST be strictly
        less than the consumer's parsed-Action index (``this_ridx``).
        The snapshot-order cutoff alone is NOT sufficient — a snapshot
        recorded earlier in wall-clock time can still map back to the
        SAME parsed-Action request (e.g. a retransmit, a redirect, or
        a request that appears in the snapshot stream both as an
        outgoing request and as the response that echoes its own
        Context-Id back). When that happens, Stage 5 would insert
        ``web_reg_save_param`` immediately before the request that's
        ALSO the consumer of ``{p_<name>}`` — meaning the param is
        used (in ``web_add_header`` or as a literal substitution)
        BEFORE the save fires. Result: first iteration sends an empty
        / placeholder value and every subsequent iteration replays
        the previous iteration's value. The strict-less-than guard
        below catches every shape of that bug.
        """
        # Determine the cut-off order: the order of THIS request's own
        # snapshot if we can resolve it, otherwise use the request's
        # source-order position as a proxy. Anything strictly < cutoff
        # is "prior" by recording order.
        my_tok = (this_req.get("snap_token") or "").strip()
        my_snap = snap_by_token.get(my_tok) if my_tok else None
        if my_snap and isinstance(my_snap.get("order"), int):
            cutoff = my_snap["order"]
        else:
            cutoff = this_ridx + 1
        for snap in kept_in_order:
            if (snap.get("order") or 0) >= cutoff:
                break
            pidx, sorder = _producer_indices(snap)
            # Strict-less-than guard. ``pidx is None`` means the producer
            # snapshot has no matching parsed-Action request (e.g. it
            # was filtered out by host-allowlist) — Stage 5 already
            # skips those, so we keep them as candidates and let the
            # apply step record the skip reason. ``pidx >= this_ridx``
            # is the actual bug: a producer that's ALSO the consumer
            # (or comes after it) can't possibly populate its param
            # in time. Drop the candidate and keep scanning.
            if pidx is not None and pidx >= this_ridx:
                continue
            body = (snap.get("response") or {}).get("body") or ""
            ok, kind, ctx = _find_in_body(value, body)
            if ok:
                return {
                    "snapshot_id":   snap.get("snapshot_id"),
                    # parsed-Action.c index (None if producer was
                    # filtered out / has no matching web_* call).
                    "request_index":  pidx,
                    # Recording order — kept for UI + debugging only.
                    "snapshot_order": sorder,
                    "kind":          kind,
                    "context":       ctx,
                }
            ok, hkey, hctx = _find_in_headers(
                value, (snap.get("response") or {}).get("headers") or {},
            )
            if ok:
                return {
                    "snapshot_id":   snap.get("snapshot_id"),
                    "request_index":  pidx,
                    "snapshot_order": sorder,
                    "kind":          "header",
                    "header":        hkey,
                    "context":       hctx,
                }
        return None

    for ridx, req in enumerate(requests):
        existing = set(req.get("existing_params") or [])
        literals = _consumer_literals(req)
        for value, location, field in literals:
            key = (ridx, value)
            if key in seen_value_per_request:
                continue
            seen_value_per_request.add(key)
            # Skip values already covered by an existing {paramName}.
            if field in existing:
                continue
            found = _search_value(value, req, ridx)

            if not found:
                # Dynamic-looking value with NO known source snapshot. The
                # user should see this in the UI — we can't auto-correlate
                # it, but the user may want to add a manual web_reg_save
                # call or check whether a missing snapshot would have
                # contained the value.
                #
                # ── 2026-06-25: add a VuGen parameter-type suggestion
                # alongside the name suggestion so the UI can pre-select
                # the dropdown. Old recordings that pre-date this field
                # keep working — the UI's dropdown default is unchanged
                # when ``suggested_type`` / ``suggested_format`` are
                # absent. See ``_classify_value_shape`` for the full
                # pattern matrix; the gist is "looks like a timestamp
                # → date_time + auto-format; everything else → file".
                _sug_type, _sug_fmt = _classify_value_shape(value)
                unmatched.append({
                    "value":           value,
                    "name_suggestion": _suggest_name(field, value),
                    "suggested_type":   _sug_type,
                    "suggested_format": _sug_fmt,
                    "consumer": {
                        "request_index": ridx,
                        "step_name":     req.get("step_name", ""),
                        "location":      location,
                        "field":         field,
                    },
                })
                continue

            # Build a confidence score: stronger when the field name matches
            # a JSON key, weaker for raw substring hits.
            conf = 0.5
            if found["kind"] == "json":
                conf += 0.3
            if found["kind"] == "header":
                conf += 0.2
            if field and field == _suggest_name(field, value):
                conf += 0.1
            conf = min(1.0, conf)

            cand_id += 1
            candidates.append({
                "id":              f"c{cand_id:04d}",
                "value":           value,
                "name_suggestion": _suggest_name(field, value),
                "consumer": {
                    "request_index": ridx,
                    "step_name":     req.get("step_name", ""),
                    "location":      location,
                    "field":         field,
                },
                "source":      found,
                "confidence":  round(conf, 2),
            })

            # Defensive only — _MAX_PRE_COLLAPSE is intentionally far
            # higher than _MAX_CANDIDATES so the per-(consumer,value)
            # buffer never trips early on deep-fan-out cart/order
            # bodies. The user-visible cap fires AFTER collapse below.
            if len(candidates) >= _MAX_PRE_COLLAPSE:
                break
        if len(candidates) >= _MAX_PRE_COLLAPSE:
            break

    # ── Collapse candidates by (producer, value) ───────────────────────
    #
    # The loop above emits ONE candidate per (consumer_request, value)
    # tuple, so the same captured value used by N downstream requests
    # appears as N rows. That's the right granularity for analysis but
    # the wrong granularity for the UI and for Stage 5:
    #
    #   • UI:      the user shouldn't have to tick the same value six
    #              times and name it six times. A single
    #              ``web_reg_save_param`` on the producer covers every
    #              consumer.
    #   • Stage 5: it already iterates ``var.consumers`` (plural) when
    #              replacing literals, so forwarding the FULL consumer
    #              list — instead of just one of them — is strictly
    #              better than the current one-replacement-per-row
    #              behaviour.
    #
    # Grouping key is the PRODUCER side: same ``source.request_index``
    # (or ``source.snapshot_order`` when the producer was filtered out)
    # and the same captured ``value``. Different producers that happen
    # to emit the same value stay separate — each one needs its own
    # ``web_reg_save_param`` insertion point.
    grouped: dict[tuple, dict] = {}
    grouped_order: list[tuple] = []
    for c in candidates:
        src = c.get("source") or {}
        gkey = (
            src.get("request_index"),
            src.get("snapshot_order"),
            c["value"],
        )
        agg = grouped.get(gkey)
        if agg is None:
            agg = {
                "value":           c["value"],
                "name_suggestion": c["name_suggestion"],
                "consumers":       [c["consumer"]],
                "source":          src,
                "confidence":      c["confidence"],
            }
            grouped[gkey] = agg
            grouped_order.append(gkey)
        else:
            agg["consumers"].append(c["consumer"])
            if c["confidence"] > agg["confidence"]:
                agg["confidence"] = c["confidence"]

    collapsed: list[dict] = []
    name_seen: dict[str, int] = {}
    for i, gkey in enumerate(grouped_order, 1):
        g = grouped[gkey]
        # If the suggested name has already been used by a sibling
        # candidate AND the value is actually different, suffix it so
        # the user can debug. Same name + same value is fine — those
        # would have already collapsed at the (producer, value) step.
        nm = g["name_suggestion"]
        if nm in name_seen:
            name_seen[nm] += 1
            g["name_suggestion"] = f"{nm}_{name_seen[nm]}"
        else:
            name_seen[nm] = 1
        g["id"]              = f"c{i:04d}"
        g["consumer_count"]  = len(g["consumers"])
        # ``consumer`` (singular) kept for back-compat with older
        # UI builds + the AI-assist endpoint that reads c.consumer.field.
        g["consumer"]        = g["consumers"][0]
        # ``occurrences`` mirror kept for the same reason. Both fields
        # are aliases of ``consumer_count`` now.
        g["occurrences"]     = g["consumer_count"]
        collapsed.append(g)

    # Post-collapse cap: this is the count the UI renders and Stage 5
    # iterates. Trim to the highest-confidence rows so the user still
    # gets the strongest correlations even on enormous recordings.
    # Order-stable trim — collapsed already preserves first-seen order
    # so the trim picks the earliest (and therefore most upstream)
    # candidates first, which Stage 5 then expands to ALL their
    # consumers.
    if len(collapsed) > _MAX_CANDIDATES:
        collapsed.sort(key=lambda c: (-c.get("confidence", 0.0),
                                      -(c.get("consumer_count") or 0)))
        collapsed = collapsed[:_MAX_CANDIDATES]
        # Re-stamp ids so the ``c0001..`` sequence stays contiguous.
        for i, c in enumerate(collapsed, 1):
            c["id"] = f"c{i:04d}"

    candidates = collapsed

    # ── Case 2: detect snapshot-recorded request headers that DIDN'T
    #    make it into Action.c. This catches the classic VuGen omission
    #    of Authorization / X-CSRF / custom session headers that the
    #    recorder dropped from the script even though the browser
    #    actually sent them. We emit them as a separate candidate kind
    #    so the user can opt into injecting ``web_add_header`` calls.
    #
    #    For each missing header we ALSO try to find its value in a
    #    prior response (just like a normal candidate) so the user can
    #    parameterise the injected header instead of hard-coding the
    #    one-shot recorded value.
    seen_missing: set[tuple[int, str, str]] = set()
    mh_id = 0
    for ridx, req in enumerate(requests):
        # Resolve the matching snapshot. Two strategies, in order:
        my_tok = (req.get("snap_token") or "").strip()
        snap = snap_by_token.get(my_tok) if my_tok else None
        if snap is None:
            url = req.get("url") or ""
            method = (req.get("method") or "GET").upper()
            snap = snap_by_url_method.get((url, method))
        if snap is None:
            continue

        snap_headers = (snap.get("request") or {}).get("headers") or {}
        action_header_names = {
            (k or "").lower() for k in (req.get("headers") or {}).keys()
        }
        # Existing correlations also implicitly cover a header that uses
        # the same parameter name (e.g. ``Authorization: Bearer {token}``).
        # We DON'T parse that today — relying on the literal name match is
        # already conservative enough.

        for hname, hvalue in snap_headers.items():
            hname_l = (hname or "").lower()
            if not hname_l:
                continue
            # Skip headers that VuGen / replay engine sets automatically
            # or that are pure browser-fingerprint noise.
            if hname_l in _AUTO_OR_NOISE_HEADERS:
                continue
            # Skip headers already present on this Action.c request.
            if hname_l in action_header_names:
                continue
            # De-dupe (request, name, value) so the same long
            # Authorization header doesn't show up dozens of times.
            key = (ridx, hname_l, hvalue or "")
            if key in seen_missing:
                continue
            seen_missing.add(key)

            # Try to correlate the header VALUE against a prior response.
            # If found, the user can replay this header with a {param}.
            source = None
            if hvalue and _looks_interesting(hvalue):
                source = _search_value(hvalue, req, ridx)

            mh_id += 1
            mh_entry = {
                "id":          f"h{mh_id:04d}",
                "header_name": hname,
                "value":       hvalue or "",
                "consumer": {
                    "request_index": ridx,
                    "step_name":     req.get("step_name", ""),
                    # Per-consumer recorded value so the collapse below
                    # can group by header name only while Stage 5 still
                    # replays the EXACT value the browser sent for each
                    # individual request.
                    "value":         hvalue or "",
                },
                "source": source,          # None ⇒ inject as constant
                "name_suggestion": _suggest_name(hname, hvalue or ""),
            }
            # Static-auth-token guard: if the header is Authorization /
            # X-Auth / etc. AND the value is a JWT AND we couldn't find
            # a producer in any captured response, the recorded token
            # will expire on replay. Stage 5 will surface this as an
            # inline ``/* WARNING ... */`` comment so the user notices
            # before shipping the script.
            if source is None and _is_static_auth_header(hname, hvalue or ""):
                mh_entry["warning"] = _build_static_auth_warning(hname)
            missing_headers.append(mh_entry)
            if len(missing_headers) >= _MAX_MISSING_HEADERS:
                break
        if len(missing_headers) >= _MAX_MISSING_HEADERS:
            break

    # ── Rolling header detection (Case 3) ─────────────────────────
    # Pattern C from the Locust pipeline ported to LR: headers whose
    # values rotate across the recording (Authorization, X-CSRF-Token,
    # opaque session IDs, …) and are produced by some response then
    # echoed back in a later request. We track the full producer →
    # consumer chain so Stage 5 can drop ``web_reg_save_param`` on each
    # producer + ``web_add_header`` on each consumer with a SHARED
    # variable name — capturing the rotation at runtime.
    rolling_headers = _detect_rolling_headers(
        snapshots, requests, snap_order_to_parsed_idx
    )

    # ── Client-generated parameter detection (Case 5) ────────────
    # Apps that mint their OWN session/transaction IDs client-side
    # (BlueMarble's Context-Id, anti-fraud device IDs, idempotency
    # tokens generated in the browser, …) need a fresh value at replay
    # time — not the literal one captured during recording. The detector
    # is intentionally narrow: only values matching a known synthetic-ID
    # pattern (initial release: ^[a-f0-9]{32}$) AND not seen anywhere
    # in any response qualify. Anything that looked server-issued has
    # already been claimed by ``rolling_headers`` above, so we pass
    # that list in to avoid double-counting.
    client_generated = _detect_client_generated_candidates(
        snapshots, requests, snap_order_to_parsed_idx, rolling_headers,
    )

    # ── Polling-loop detection (Case 6) ──────────────────────────
    # Strictly consecutive same-(URL,method) snapshots whose response
    # body shows a status-field transitioning from in-progress to
    # terminal. Stage 5 will wrap the first call in a for-loop with
    # web_reg_save_param_ex + lr_think_time + success-terminal break.
    polling_loops = _detect_polling_loops(
        snapshots, requests, snap_order_to_parsed_idx,
    )

    # ── Concurrent-group detection (Case 7) ──────────────────────
    # Identify request bursts that fired in parallel during recording
    # so Stage 5 can wrap them in `web_concurrent_start/end` and the
    # replay's load profile mirrors the browser's. The detector is a
    # no-op when no snapshots carry timing data (legacy bundles); on
    # fresh recordings, the recorder embeds a `timing` block on each
    # snapshot. Polling-loop members are excluded automatically.
    concurrent_groups = _detect_concurrent_groups(
        snapshots, requests, snap_order_to_parsed_idx,
        candidates, polling_loops,
    )

    # Suppress missing_headers rows that are already captured by a
    # rolling-header chain — no point listing "Authorization" twice on
    # the UI when the rolling pass produces a complete correlation.
    rolling_consumer_keys: set[tuple[int, str]] = set()
    for rh in rolling_headers:
        hkey = rh["header_name"].lower()
        for c in rh.get("consumers", []):
            ridx = c.get("request_index")
            if isinstance(ridx, int):
                rolling_consumer_keys.add((ridx, hkey))
    if rolling_consumer_keys:
        before = len(missing_headers)
        missing_headers = [
            mh for mh in missing_headers
            if (mh["consumer"]["request_index"],
                mh["header_name"].lower()) not in rolling_consumer_keys
        ]
        suppressed = before - len(missing_headers)
        if suppressed:
            logs.append(
                f"STAGE3: suppressed {suppressed} missing-header row(s) already "
                f"covered by rolling-header chain(s)"
            )

    # ── Collapse missing_headers by header_name ────────────────────────
    #
    # The per-consumer loop emits one row per Action.c request, so a
    # single missing header like ``User-Agent`` or ``x-dtpc`` shows up
    # as one row per request — even when the user only needs to make
    # one decision: "yes, inject this header everywhere". Collapse
    # purely by ``header_name.lower()`` here. Each consumer keeps its
    # OWN recorded value (we stashed it on ``consumer.value`` above),
    # so Stage 5 still replays the exact bytes the browser sent for
    # every consumer — important for headers like ``x-dtpc`` whose
    # values rotate per request.
    mh_grouped: dict[str, dict] = {}
    mh_order: list[str] = []
    for mh in missing_headers:
        gkey = mh["header_name"].lower()
        agg = mh_grouped.get(gkey)
        if agg is None:
            agg = {
                "header_name":     mh["header_name"],
                # Representative value for UI display — the first one
                # we encountered. Real per-consumer values live on
                # consumers[i].value.
                "value":           mh.get("value") or "",
                "consumers":       [mh["consumer"]],
                "source":          mh.get("source"),
                "name_suggestion": mh.get("name_suggestion", ""),
                "distinct_values": {mh.get("value") or ""},
                # Bubble warning up to the collapsed row so the UI / Stage
                # 5 only see a single record per header_name. We sample
                # from the first row that has one — for static-auth
                # tokens every consumer has the same warning anyway
                # (it's keyed off the header name + value shape).
                "warning":         mh.get("warning"),
            }
            mh_grouped[gkey] = agg
            mh_order.append(gkey)
        else:
            agg["consumers"].append(mh["consumer"])
            agg["distinct_values"].add(mh.get("value") or "")
            if agg.get("warning") is None and mh.get("warning") is not None:
                agg["warning"] = mh["warning"]

    mh_collapsed: list[dict] = []
    for i, gkey in enumerate(mh_order, 1):
        g = mh_grouped[gkey]
        # Materialise distinct_values into a JSON-serialisable shape and
        # surface the count so the UI can show "5 distinct values".
        distinct = list(g.pop("distinct_values"))
        g["value_count"]    = len(distinct)
        g["id"]             = f"h{i:04d}"
        g["consumer_count"] = len(g["consumers"])
        # Singular ``consumer`` kept for back-compat (older builds /
        # AI-assist endpoint reads .consumer.request_index).
        g["consumer"]       = g["consumers"][0]
        mh_collapsed.append(g)

    if len(mh_collapsed) < len(missing_headers):
        logs.append(
            f"STAGE3: collapsed {len(missing_headers)} missing-header row(s) "
            f"into {len(mh_collapsed)} unique header(s)"
        )
    missing_headers = mh_collapsed

    # ── Cross-link missing_headers ↔ client_generated ──────────────────
    #
    # When a missing-header row's (header_name, value) is ALSO emitted as
    # a client_generated candidate, the two represent the same logical
    # variable: the recorder dropped the header from Action.c, AND the
    # value is a client-minted synthetic ID that needs a fresh value at
    # replay time. Without this cross-link the user has to make two
    # decisions (tick the missing-header row, tick the client-generated
    # row) AND manually wire ``correlate_with`` to the param name —
    # otherwise Stage 5 injects the recorded literal into Action_correlated.c
    # while silently emitting the helper at the bottom, leaving the
    # script using a stale value.
    #
    # We surface the link as ``client_generated_link`` on the collapsed
    # missing-header row. Stage 4 reads this when the user accepts the
    # row without specifying ``correlate_with`` and auto-resolves the
    # link to the generated parameter name. The UI shows a green
    # "auto-link" badge so the user can see (and override) the wire-up.
    if client_generated and missing_headers:
        cg_by_value: dict[tuple[str, str], dict] = {}
        for c in client_generated:
            cg_by_value[(c["header_name"].lower(), c["value"])] = c
        linked = 0
        for mh in missing_headers:
            mh_hname_l = mh["header_name"].lower()
            # Try each consumer's recorded value against the
            # client_generated index — one row may carry multiple
            # distinct values (e.g. two BlueMarble Context-Ids), in
            # which case only the first match steers ``correlate_with``
            # for now. Stage 5 still replays per-consumer recorded
            # values so unmatched consumers keep their literal.
            for cons in (mh.get("consumers") or []):
                v = cons.get("value") or ""
                cg = cg_by_value.get((mh_hname_l, v))
                if cg is None:
                    continue
                mh["client_generated_link"] = {
                    "id":              cg["id"],
                    "param_name":      cg["suggested_name"],
                    "generator":       cg["generator"],
                    "value_preview":   v[:60],
                }
                linked += 1
                break
        if linked:
            logs.append(
                f"STAGE3: cross-linked {linked} missing-header row(s) "
                f"to a client-generated param"
            )

    # ── Case 4: detect web_add_auto_header() candidates ────────────────
    #
    # Walk every snapshot's request headers and tally (header_name → most
    # common value, prevalence, stability). Whitelisted headers that pass
    # both prevalence + stability thresholds become auto_header
    # candidates. The UI defaults them ON so the user just validates
    # ("yes, replay Accept: */* on every call"), and Stage 5 emits ONE
    # ``web_add_auto_header()`` block at the top of Action() instead of
    # N ``web_add_header()`` calls (much cleaner script + faster replay).
    auto_headers: list[dict] = []
    # Exclude headers Action.c ALREADY auto-applies (Stage 2 collects
    # ``web_add_auto_header`` declarations into parsed_action.auto_headers).
    # Duplicating them would just clutter the script — VuGen overwrites
    # the same slot anyway, but the reviewer thinks we don't trust the
    # recorder.
    existing_auto_lower = {
        (k or "").lower()
        for k in (parsed.get("auto_headers") or {}).keys()
    }
    if snapshots:
        from collections import Counter
        total_requests = 0
        per_header_values: dict[str, Counter[str]] = {}
        per_header_seen:   dict[str, int]          = {}
        for s in snapshots:
            rq_headers = (s.get("request") or {}).get("headers") or {}
            if not rq_headers:
                continue
            total_requests += 1
            for hname, hvalue in rq_headers.items():
                hname_l = (hname or "").lower()
                if not hname_l or hname_l not in _AUTO_HEADER_WHITELIST:
                    continue
                if hname_l in existing_auto_lower:
                    continue
                per_header_values.setdefault(hname_l, Counter())[hvalue or ""] += 1
                per_header_seen[hname_l] = per_header_seen.get(hname_l, 0) + 1
        if total_requests:
            ah_id = 0
            for hname_l, vcounter in per_header_values.items():
                seen = per_header_seen[hname_l]
                prevalence = seen / total_requests
                if prevalence < _AUTO_HEADER_MIN_PREVALENCE:
                    continue
                # Pick the most common recorded value.
                top_value, top_count = vcounter.most_common(1)[0]
                stability = top_count / seen
                if stability < _AUTO_HEADER_STABILITY:
                    continue
                # Recover the display-cased name from any snapshot that
                # carried this header (Counter holds values, not names).
                display_name = hname_l
                for s in snapshots:
                    for k in ((s.get("request") or {}).get("headers") or {}):
                        if (k or "").lower() == hname_l:
                            display_name = k
                            break
                    if display_name != hname_l:
                        break
                ah_id += 1
                auto_headers.append({
                    "id":          f"a{ah_id:04d}",
                    "header_name": display_name,
                    "value":       top_value,
                    "prevalence":  round(prevalence, 3),
                    "stability":   round(stability, 3),
                    "sample_size": seen,
                })
                if len(auto_headers) >= _MAX_AUTO_HEADERS:
                    break
        # Sort by prevalence descending so the most-impactful candidates
        # surface first in the UI.
        auto_headers.sort(key=lambda a: (-a["prevalence"], a["header_name"].lower()))
        # Suppress missing_headers rows that are already covered by an
        # auto_header — the user has a single, more efficient way to
        # handle these (one web_add_auto_header call, not N per-request
        # web_add_header calls).
        auto_header_names = {a["header_name"].lower() for a in auto_headers}
        if auto_header_names:
            before = len(missing_headers)
            missing_headers = [
                mh for mh in missing_headers
                if mh["header_name"].lower() not in auto_header_names
            ]
            sup = before - len(missing_headers)
            if sup:
                logs.append(
                    f"STAGE3: suppressed {sup} missing-header row(s) covered by "
                    f"auto_header candidate(s)"
                )

    # Sort: highest confidence first, then most consumers (biggest impact
    # per save_param), then by earliest consumer position so the order
    # mirrors the script flow.
    candidates.sort(
        key=lambda c: (
            -c["confidence"],
            -c.get("consumer_count", 1),
            c["consumer"]["request_index"],
        )
    )

    # ── Unmatched-values noise filter ──────────────────────────────────
    # The "dynamic-looking but no source" section is informational only,
    # so we keep it short by:
    #   • Filtering values that look like static config (lang codes,
    #     short kebab-case identifiers, repeated environment slugs).
    #   • Collapsing the rest by ``(value, location, field)`` so the
    #     same hard-coded constant isn't listed once per request.
    _STATIC_CONFIG_RE = re.compile(
        # All of: only [a-z0-9._-], at most one ``-`` block, len <= 24.
        # Catches things like ``rp-server-b2c``, ``prod-eu-west``.
        r"^[a-z0-9]+([._-][a-z0-9]+){1,3}$"
    )
    _LANG_CODE_RE = re.compile(
        # en-US,en;q=0.9 / en;q=0.9 / en-GB / pt-BR,en-US;q=0.7
        r"^[a-z]{2}(-[A-Z]{2})?(,[a-z]{2}(-[A-Z]{2})?(;q=0\.[0-9])?)*"
        r"(;q=0\.[0-9])?$"
    )

    def _looks_like_static_config(v: str) -> bool:
        if not v:
            return True
        if len(v) <= 24 and _STATIC_CONFIG_RE.match(v):
            return True
        if _LANG_CODE_RE.match(v):
            return True
        return False

    if unmatched:
        before_filter = len(unmatched)
        unmatched = [u for u in unmatched
                     if not _looks_like_static_config(u.get("value") or "")]
        filtered = before_filter - len(unmatched)
        # Collapse by (value, location, field) — same hard-coded literal
        # in N requests → 1 row with consumer_count.
        u_grouped: dict[tuple[str, str, str], dict] = {}
        u_order: list[tuple[str, str, str]] = []
        for u in unmatched:
            cons = u.get("consumer") or {}
            gkey = (u.get("value") or "",
                    cons.get("location") or "",
                    cons.get("field") or "")
            agg = u_grouped.get(gkey)
            if agg is None:
                u["consumers"]      = [u["consumer"]]
                u["consumer_count"] = 1
                u_grouped[gkey] = u
                u_order.append(gkey)
            else:
                agg["consumers"].append(u["consumer"])
                agg["consumer_count"] = len(agg["consumers"])
        unmatched = [u_grouped[k] for k in u_order]
        if filtered or len(unmatched) != before_filter - filtered:
            logs.append(
                f"STAGE3: filtered {filtered} static-config noise value(s) and "
                f"collapsed {before_filter - filtered} -> {len(unmatched)} "
                f"unmatched row(s)"
            )

    unmatched.sort(key=lambda u: (
        -u.get("consumer_count", 1),
        u["consumer"]["request_index"],
    ))
    # Sort missing headers by impact (most consumers first), then by name
    # so the same header value clusters together when impact ties.
    missing_headers.sort(
        key=lambda h: (
            -h.get("consumer_count", 1),
            h["header_name"].lower(),
            h["consumer"]["request_index"],
        )
    )

    # Tally static-auth-token warnings so the success message and the
    # UI can show "N auth token(s) need manual parameterization" without
    # re-walking missing_headers.
    auth_warning_count = sum(
        1 for mh in missing_headers
        if (mh.get("warning") or {}).get("kind") == "static_auth_token"
    )

    payload = {
        "schema":              SCHEMA_VERSION,
        "generated_at":        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "request_count":       len(requests),
        "candidate_count":     len(candidates),
        "unmatched_count":     len(unmatched),
        "missing_header_count": len(missing_headers),
        "rolling_header_count": len(rolling_headers),
        "auto_header_count":    len(auto_headers),
        "client_generated_count": len(client_generated),
        "polling_loop_count":   len(polling_loops),
        "concurrent_group_count": len(concurrent_groups),
        "auth_warning_count":   auth_warning_count,
        "candidates":          candidates,
        "unmatched":           unmatched,
        "missing_headers":     missing_headers,
        "rolling_headers":     rolling_headers,
        "auto_headers":        auto_headers,
        "client_generated":    client_generated,
        "polling_loops":       polling_loops,
        "concurrent_groups":   concurrent_groups,
    }
    with open(CANDIDATES_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    logs.append(
        f"STAGE3: emitted {len(candidates)} candidate(s), "
        f"{len(unmatched)} unmatched dynamic value(s), "
        f"{len(missing_headers)} missing-header(s) (Case 2), "
        f"{len(rolling_headers)} rolling-header chain(s) (Case 3), "
        f"{len(auto_headers)} auto-header candidate(s) (Case 4), "
        f"{len(client_generated)} client-generated candidate(s) (Case 5)"
    )

    auth_warn_clause = (
        f" {auth_warning_count} of those header(s) carry an auth token "
        f"that needs manual parameterization (the auth response wasn't "
        f"captured)."
        if auth_warning_count
        else ""
    )

    polling_clause = (
        f" Detected {len(polling_loops):,} polling loop(s) in the recording "
        f"(the same status URL hit ≥3× in a row until a terminal value)."
        if polling_loops else ""
    )

    concurrent_clause = (
        f" Detected {len(concurrent_groups):,} concurrent group(s) of "
        f"≥{_CONCUR_MIN_GROUP_SIZE} requests that fired in parallel "
        f"during recording — Stage 5 will wrap each with "
        f"web_concurrent_start/end."
        if concurrent_groups else ""
    )

    return {
        "ok":      True,
        "message": (
            f"Found {len(candidates):,} dynamic value(s) we can auto-correlate, "
            f"{len(unmatched):,} unmatched value(s) for manual review, "
            f"{len(rolling_headers):,} rolling header chain(s), "
            f"{len(auto_headers):,} auto-header suggestion(s), and "
            f"{len(missing_headers):,} request header(s) present in the recording "
            f"but missing from Action.c (across {len(requests):,} request(s))."
            f"{auth_warn_clause}"
            f"{polling_clause}"
            f"{concurrent_clause}"
        ),
        "details": {
            "request_count":        len(requests),
            "candidate_count":      len(candidates),
            "unmatched_count":      len(unmatched),
            "missing_header_count": len(missing_headers),
            "polling_loop_count":   len(polling_loops),
            "concurrent_group_count": len(concurrent_groups),
            "auth_warning_count":   auth_warning_count,
            "by_location":          {
                loc: sum(1 for c in candidates if c["consumer"]["location"] == loc)
                for loc in {c["consumer"]["location"] for c in candidates}
            } if candidates else {},
            "by_kind":              {
                kind: sum(1 for c in candidates if c["source"]["kind"] == kind)
                for kind in {c["source"]["kind"] for c in candidates}
            } if candidates else {},
            "top":                  candidates[:8],
            "top_missing_headers":  missing_headers[:8],
            "logs":                 logs,
        },
    }
