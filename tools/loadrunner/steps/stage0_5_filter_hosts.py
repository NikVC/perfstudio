"""Stage 0.5 — Filter hosts.

Lets the user prune 3rd-party noise (analytics, ads, CDNs, fonts, telemetry)
from a VuGen recording **before** dependency analysis runs. VuGen recordings
capture every byte of HTTPS traffic the browser made, so a typical session
ends up with hundreds of requests to domains that have nothing to do with
the application under test.

Pipeline contract
-----------------
1. ``catalog_hosts()`` runs after Validate and produces ``host_catalog.json``
   — a deterministic list of every host referenced by ``Action.c`` and every
   ``snapshot_*.xml``. Each row carries:
     • request count in Action.c
     • request count in snapshots
     • a small set of sample URL paths
     • a small set of sample response content-types (from snapshots)
     • ``default_keep`` flag — our smart guess based on registrable-domain
       match and a known 3rd-party block-list.
2. The UI renders that as a checkbox list and POSTs the final allow-list back.
3. ``apply_filter(allow_hosts)`` writes ``domain_filter.json`` (allow-list +
   timestamp + counts) and produces ``Action.filtered.c`` — the original
   Action.c minus every ``web_*()`` call whose URL points at a host the user
   removed. ``Action.c`` itself is **never modified**: future stages call
   :func:`tools.loadrunner.shared.effective_action_file` which returns the
   filtered version when it exists.

Action.c rewriter — design rationale
------------------------------------
We can't reliably re-tokenise Action.c here (that's Stage 2's job) but we
DO need to delete whole call blocks across multi-line statements. The
rewriter:

  • Walks the source counting parentheses, **respecting C string literals**
    so a ``)`` inside ``"URL=..."`` doesn't mis-balance.
  • For every top-level ``web_(url|custom_request|submit_data)`` call
    found, extracts the first ``"URL=https://host/..."`` literal, parses
    the host, and decides keep/drop.
  • Calls whose URL is parameterised (``"URL={server}/api"``) keep ALWAYS —
    we'd rather leave a redundant call in than wrongly drop one we can't
    resolve.
  • Surrounding ``//`` comment lines and blank trailing lines belonging to
    the dropped call are removed too so the output stays readable.

The rewriter is intentionally narrow: anything fancier (e.g. correlating
inside ``EXTRARES`` lists, dropping ``web_concurrent_start/end`` brackets)
is deferred to the full Stage 2 parser.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone

from ..shared import (
    ACTION_FILE,
    ACTION_FILTERED_FILE,
    DOMAIN_FILTER_FILE,
    HOST_CATALOG_FILE,
    SNAPSHOTS_DIR,
    ensure_lr_dirs,
)

# Matches VuGen's per-request manifest filename: ``t<N>.inf``.
_INF_FILENAME_RE     = re.compile(r"^t(\d+)\.inf$", re.IGNORECASE)
# Manifestless fallback (some VuGen builds emit only the granular files).
# We discover hosts from the request-header file in that case.
_REQHDR_FILENAME_RE  = re.compile(r"^t(\d+)_RequestHeader\.txt$", re.IGNORECASE)

CATALOG_SCHEMA = 1
FILTER_SCHEMA  = 1

# A small static "obvious 3rd-party noise" list. Smart-default UNCHECKS any
# host whose suffix matches one of these. Users can re-check anything.
_THIRD_PARTY_PATTERNS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "googleadservices.com",
    "googlesyndication.com",
    "facebook.com/tr",
    "connect.facebook.net",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "fbcdn.net",
    "sentry.io",
    "ingest.sentry.io",
    "newrelic.com",
    "nr-data.net",
    "fullstory.com",
    "hotjar.com",
    "hotjar.io",
    "amplitude.com",
    "mixpanel.com",
    "segment.io",
    "segment.com",
    "cdn.segment.com",
    "intercom.io",
    "intercomcdn.com",
    "hubspot.com",
    "hs-analytics.net",
    "linkedin.com/li",
    "twitter.com/i",
    "ads.linkedin.com",
    "pinterest.com",
    "tiktok.com",
)

# Maximum samples kept per host (small so the JSON stays light over the wire).
_MAX_SAMPLES = 3


# ── URL / host helpers ─────────────────────────────────────────────────────
_URL_LITERAL_RE      = re.compile(r'"\s*URL\s*=\s*([^"]+)"', re.IGNORECASE)
# VuGen 12+ embeds a "Snapshot=t<N>.inf" parameter inside each web_* call. We
# parse it out so the filter stage can produce the EXACT set of snapshot
# files Stage 1 should merge — far tighter than host-based filtering alone.
_SNAPSHOT_LITERAL_RE = re.compile(r'"\s*Snapshot\s*=\s*([^"]+)"', re.IGNORECASE)

# Patterns to find each top-level web_* call OPENING. We don't try to match
# the close here — the bracket walker below does that.
_WEB_CALL_OPEN_RE = re.compile(
    r"\b(web_(?:url|custom_request|submit_data))\s*\(",
    re.IGNORECASE,
)

# Generalised opener — matches ANY ``ident(`` at the top level so we can
# also catch the per-request helper calls that VuGen sprinkles right
# above the actual ``web_url``/``web_submit_data``/``web_custom_request``.
# When we drop a request without also dropping these helpers, they end
# up attached to whatever the NEXT real request is, which silently
# corrupts headers, cookies, save_param boundaries, and assertions in
# the kept part of the script. See ``_HELPER_FNS_PRE_CALL`` below for
# the exact list of identifiers we treat as "pre-call".
_ANY_CALL_OPEN_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(",
)

# Function names whose effect applies to the NEXT request only. When we
# drop a request, every contiguous run of these calls IMMEDIATELY
# preceding it must be dropped too — otherwise their effect (a header,
# a cookie, a correlation parameter, a response assertion) silently
# leaks into the unrelated request the recorder happens to emit next.
# This list is the canonical "per-call helper" surface in the
# LoadRunner web-protocol API.
_HELPER_FNS_PRE_CALL: frozenset[str] = frozenset({
    # Headers / cookies / certs that apply to the next request.
    "web_add_header",
    "web_add_cookie",
    "web_add_cookie_ex",
    "web_remove_cookie",
    "web_set_certificate_ex",   # per-request override
    # Correlation captures (boundary / xpath / json / regex / attrib).
    "web_reg_save_param",
    "web_reg_save_param_ex",
    "web_reg_save_param_attrib",
    "web_reg_save_param_xpath",
    "web_reg_save_param_json",
    "web_reg_save_param_regexp",
    # Assertions on the next response.
    "web_reg_find",
    "web_reg_avail_blob",
    # Per-request body / param length tuning.
    "web_set_max_html_param_len",
    # Less common but still per-call.
    "web_reg_async_attributes",
    "web_reg_save_param_attrib",
})

# Function names whose effect is GLOBAL or wraps the actual request —
# they must NEVER be auto-dropped just because the next request is
# being filtered. ``web_add_auto_*`` for example installs a header /
# cookie on EVERY subsequent request; killing it would break unrelated
# kept requests downstream.
_HELPER_FNS_NEVER_DROP: frozenset[str] = frozenset({
    "web_add_auto_header",
    "web_add_auto_cookie",
    "web_cleanup_cookies",
    "web_remove_auto_header",
    "web_set_certificate",
    "web_set_user",
    "web_set_proxy",
    "web_set_sockets_option",
    # lr_* family — measurement / logging / save_string / etc.
    # We treat them as "boundary" markers: a kept lr_start_transaction
    # before a dropped request should stay (cheap; produces a 0ms
    # transaction in the report instead of a missing one).
})

# Common VuGen snapshot-ref shapes we have to map onto real filenames:
#   "t1.inf"                  -> snapshot_1.xml or snapshot_t1.xml or t1.xml
#   "snapshot_3.inf"          -> snapshot_3.xml
#   "t9_response.inf"         -> snapshot_9.xml or t9.xml
# The matcher strips extensions + "snapshot_" / "t" prefixes + "_response"
# suffixes and falls back to the trailing numeric token. Anything we can't
# map is recorded so the UI can surface "N orphan snapshot refs" warnings.
_SNAP_TOKEN_RE = re.compile(r"(\d+)")


def _host_of(url: str) -> str:
    """Return the lowercased host of an absolute URL, or ``""`` for relative
    / parameterised URLs we don't try to resolve."""
    if not url:
        return ""
    # Parameterised URLs like {server}/api are inherently un-resolvable from
    # static text; treat as "unknown — keep".
    if "{" in url and "}" in url:
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    return host


def _registrable_domain(host: str) -> str:
    """Naive eTLD+1 — last two dot-separated labels of ``host``. Good enough
    for the 'same site as the primary' heuristic; we deliberately avoid
    pulling in a PSL dependency. Edge cases (``foo.co.uk``) end up grouped
    by ``co.uk`` but that's harmless — users can still pick individually."""
    if not host or "." not in host:
        return host or ""
    parts = host.split(".")
    return ".".join(parts[-2:])


def _is_third_party_pattern(host: str) -> bool:
    """True iff ``host`` matches one of the noise patterns above."""
    if not host:
        return False
    h = host.lower()
    for pat in _THIRD_PARTY_PATTERNS:
        # Allow "foo.com/path" patterns by stripping the path part for the
        # suffix comparison.
        pat_host = pat.split("/", 1)[0]
        if h == pat_host or h.endswith("." + pat_host):
            return True
    return False


def _normalize_snap_token(raw: str) -> str:
    """Return a canonical snapshot token used for ref↔file matching. Strips
    common decorations so all of these collapse to the same thing::

        "t1.inf"                -> "1"
        "snapshot_3.inf"        -> "3"
        "snapshot_t9.xml"       -> "9"
        "t12_response.inf"      -> "12"

    Returns ``""`` when no numeric component survives; callers treat that as
    "no usable ref" and fall back to host-based filtering."""
    if not raw:
        return ""
    tok = raw.strip().lower()
    # Drop extension(s) like .inf / .xml / .html.
    if "." in tok:
        tok = tok.split(".", 1)[0]
    # Drop the snapshot_ prefix used by some VuGen versions.
    if tok.startswith("snapshot_"):
        tok = tok[len("snapshot_"):]
    # Drop the bare 't' prefix VuGen 12+ uses ("t1", "t12").
    if tok.startswith("t") and tok[1:2].isdigit():
        tok = tok[1:]
    # Drop the "_response" / "_request" suffix some recordings emit.
    for suffix in ("_response", "_request"):
        if tok.endswith(suffix):
            tok = tok[: -len(suffix)]
    # Final: take the FIRST run of digits — robust to any leftover noise.
    m = _SNAP_TOKEN_RE.search(tok)
    return m.group(1) if m else ""


def _file_token(filename: str) -> str:
    """Canonical token for an on-disk snapshot file. Mirrors
    :func:`_normalize_snap_token` so a ref of ``"t1.inf"`` matches a file of
    ``"snapshot_1.xml"``."""
    base = os.path.basename(filename or "")
    name, _ = os.path.splitext(base)
    return _normalize_snap_token(name)


# ── Action.c walker ────────────────────────────────────────────────────────
def _find_web_call_spans(text: str) -> list[dict]:
    """Walk Action.c finding every top-level web_(url|custom_request|submit_data)
    call. Returns a list of dicts (one per call). Keys:

      * ``start``      — span start index in ``text``
      * ``end``        — span end index inclusive (the closing ``)``)
      * ``fn``         — fn name lowered (``web_url`` / ``web_custom_request`` / ``web_submit_data``)
      * ``url``        — value of the ``"URL=..."`` literal (``""`` if absent)
      * ``snapshot``   — value of the ``"Snapshot=..."`` literal (``""`` if absent)
      * ``snap_token`` — canonical numeric token for the snapshot (``""`` if absent)

    The walker scans character-by-character respecting:
      • C double-quoted strings (with ``\\`` escapes),
      • C ``//`` and ``/* */`` comments,
    so a literal ``)`` inside ``"URL=https://x.com/foo)"`` is correctly
    ignored. Bracket nesting is counted so inner ``f(a,b)`` arguments
    inside web_submit_data DON'T close the call early.
    """
    spans: list[dict] = []
    n = len(text)
    i = 0
    while i < n:
        m = _WEB_CALL_OPEN_RE.search(text, i)
        if not m:
            break
        fn = m.group(1).lower()
        open_paren = m.end() - 1
        depth = 1
        j = open_paren + 1
        while j < n and depth > 0:
            c = text[j]
            if c == "/" and j + 1 < n and text[j + 1] == "/":
                nl = text.find("\n", j + 2)
                j = n if nl == -1 else nl + 1
                continue
            if c == "/" and j + 1 < n and text[j + 1] == "*":
                end = text.find("*/", j + 2)
                j = n if end == -1 else end + 2
                continue
            if c == '"':
                j += 1
                while j < n and text[j] != '"':
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                    else:
                        j += 1
                j += 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    span_text = text[m.start(): j + 1]
                    url_match  = _URL_LITERAL_RE.search(span_text)
                    snap_match = _SNAPSHOT_LITERAL_RE.search(span_text)
                    url      = url_match.group(1).strip() if url_match else ""
                    snap_raw = snap_match.group(1).strip() if snap_match else ""
                    spans.append({
                        "start":      m.start(),
                        "end":        j,
                        "fn":         fn,
                        "url":        url,
                        "snapshot":   snap_raw,
                        "snap_token": _normalize_snap_token(snap_raw),
                    })
                    break
            j += 1
        if depth != 0:
            break
        i = j + 1
    return spans


def _find_all_call_spans(text: str) -> list[dict]:
    """Find EVERY top-level C-style function call in ``text`` — not just
    the ``web_url`` family. Each span records the function name and its
    semantic category so the rewriter can co-drop per-request helpers
    when their owning request is filtered out.

    Returned dicts carry:
      * ``start`` / ``end`` — character offsets (``end`` is the closing
        ``)`` index, inclusive).
      * ``fn``              — function name lowercased.
      * ``kind``            — one of:
                                'request'   — web_url / web_submit_data /
                                               web_custom_request
                                'pre_call'  — applies to the next request
                                               (web_add_header, web_reg_*,
                                               web_reg_find, …)
                                'never_drop'— global / wrapping helper
                                               (web_add_auto_*, lr_*,
                                               web_set_user, …)
                                'other'     — anything else, treated as
                                               an opaque boundary.

    Uses the same string/comment-aware bracket walker as
    :func:`_find_web_call_spans` so it stays robust against ``)``
    characters inside ``"URL=..."`` literals.
    """
    spans: list[dict] = []
    n = len(text)
    i = 0
    request_set: set[str] = {"web_url", "web_custom_request", "web_submit_data"}
    while i < n:
        m = _ANY_CALL_OPEN_RE.search(text, i)
        if not m:
            break
        fn_orig = m.group(1)
        fn = fn_orig.lower()
        # Skip C control-flow / type-cast openers — none of these are
        # function calls we care about for drop semantics. The list is
        # narrow on purpose: false negatives (treating a real call as
        # "other") are merely a missed drop, not a corrupt rewrite.
        if fn in {"if", "while", "for", "switch", "return", "sizeof",
                  "do", "else", "case"}:
            i = m.end()
            continue
        open_paren = m.end() - 1
        depth = 1
        j = open_paren + 1
        while j < n and depth > 0:
            c = text[j]
            if c == "/" and j + 1 < n and text[j + 1] == "/":
                nl = text.find("\n", j + 2)
                j = n if nl == -1 else nl + 1
                continue
            if c == "/" and j + 1 < n and text[j + 1] == "*":
                end = text.find("*/", j + 2)
                j = n if end == -1 else end + 2
                continue
            if c == '"':
                j += 1
                while j < n and text[j] != '"':
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                    else:
                        j += 1
                j += 1
                continue
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    if fn in request_set:
                        kind = "request"
                    elif fn in _HELPER_FNS_PRE_CALL:
                        kind = "pre_call"
                    elif fn in _HELPER_FNS_NEVER_DROP or fn.startswith("lr_"):
                        kind = "never_drop"
                    else:
                        kind = "other"
                    spans.append({
                        "start": m.start(),
                        "end":   j,
                        "fn":    fn,
                        "kind":  kind,
                    })
                    break
            j += 1
        if depth != 0:
            break
        i = j + 1
    return spans


def _expand_drop_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen ``(start, end)`` to cover:
      • the trailing semicolon and newline of the call,
      • blank lines BETWEEN the call and the comment above it,
      • the leading ``//`` line-comment OR ``/* ... */`` single-line block
        comment that precedes the call on its own line.

    Why both comment styles? The recorder writes per-step header comments
    in block-comment form (``/* ── click "Empty basket" ── */``) — the
    old ``//``-only rule left those orphan lines hanging in the script
    after a host filter dropped the request they belonged to, which is
    exactly Gap 2 in the user's report. We now eat single-line block
    comments too. We deliberately STOP at multi-line block comments to
    avoid swallowing arbitrary chunks of prose.

    Result: ``(extended_start, extended_end_exclusive)``. ``end_exclusive``
    is the slice end, suitable for ``text[:start] + text[end_exclusive:]``."""
    end_excl = end + 1
    # Eat trailing whitespace + a single ';'
    while end_excl < len(text) and text[end_excl] in " \t":
        end_excl += 1
    if end_excl < len(text) and text[end_excl] == ";":
        end_excl += 1
    # Eat at most one trailing newline
    if end_excl < len(text) and text[end_excl] == "\n":
        end_excl += 1

    # ── Walk backward, line by line, eating comments and blanks. ────
    # We sit ``cursor`` on the start-of-line of whatever we're currently
    # considering keeping. Initial value: start-of-line of the call.
    line_start = text.rfind("\n", 0, start) + 1   # 0 means start of file
    prefix = text[line_start:start]
    if prefix.strip() != "":
        # The call doesn't start at column-0; another statement shares
        # this line. Don't touch anything to its left.
        return start, end_excl

    cursor = line_start
    while cursor > 0:
        # Step to start of previous line.
        prev_nl = text.rfind("\n", 0, cursor - 1)
        prev_line_start = prev_nl + 1
        prev_line = text[prev_line_start:cursor - 1]   # exclude trailing \n
        stripped  = prev_line.strip()

        # Whole-line comment? Eat it. Two flavours:
        #   * //-comment occupying the whole line.
        #   * /* ... */ single-line block comment occupying the whole
        #     line (recorder emits these for step labels).
        is_line_comment  = stripped.startswith("//")
        is_block_comment = (
            stripped.startswith("/*")
            and stripped.endswith("*/")
            # Must be a SINGLE-line block comment — multi-line is
            # almost always real prose the user wants to keep.
            and "\n" not in stripped
        )
        is_blank_line = stripped == ""

        if is_line_comment or is_block_comment or is_blank_line:
            # Eat this line. Move cursor to its start.
            cursor = prev_line_start
            # A blank line is only eaten when it sits BETWEEN a kept
            # comment and the call — i.e. we DON'T want to keep
            # walking past a blank into prose. So if we just ate a
            # blank line, peek further: if the NEXT line up isn't a
            # comment, stop here (re-add the blank so we don't punch
            # a hole in unrelated code above).
            if is_blank_line:
                # Peek upward without committing.
                _prev_nl = text.rfind("\n", 0, cursor - 1) if cursor > 0 else -1
                _prev_ls = _prev_nl + 1
                _prev_ln = text[_prev_ls:cursor - 1] if cursor > 0 else ""
                _stripped = _prev_ln.strip()
                _next_is_comment = (
                    _stripped.startswith("//") or
                    (_stripped.startswith("/*") and _stripped.endswith("*/")
                     and "\n" not in _stripped)
                )
                if not _next_is_comment:
                    # Undo: put the blank line back.
                    cursor = prev_line_start + len(prev_line) + 1  # +1 for the \n
                    break
            continue

        # Hit non-comment, non-blank prose — stop.
        break

    return cursor, end_excl


def _rewrite_action_c(
    text:              str,
    allow_hosts:       set[str],
    block_urls:        set[str] | None = None,
    block_snap_tokens: set[str] | None = None,
) -> tuple[str, dict]:
    """Return ``(new_text, summary)``. A call is dropped if ANY of these
    is true:
      • its host is not in ``allow_hosts``,
      • its full URL appears in ``block_urls`` (exact match), OR
      • its canonical snapshot token (``"1"``, ``"123"`` etc.) appears in
        ``block_snap_tokens``.

    The snap-token axis is the primary handle for the per-URL review UI —
    one call ≡ one snapshot is the cleanest VuGen invariant, and using it
    lets the user drop a single call out of N that all share the same URL
    literal (common with analytics/RUM beacons).

    ``summary`` carries:
      * ``calls_total``  / ``calls_kept`` / ``calls_dropped``
      * ``calls_dropped_by_host``  / ``calls_dropped_by_url``  / ``calls_dropped_by_token``
      * ``calls_unresolved`` (URLs we couldn't parse a host out of — kept)
      * ``dropped_hosts``: ``{host: count}``
      * ``kept_snap_tokens``: list of canonical snapshot tokens referenced
        by the **kept** web_* calls (used by Stage 1 to drop unreferenced
        snapshots before merging)
      * ``kept_snap_refs``: list of the raw "Snapshot=" values for the
        diagnostics panel
    """
    allow       = {h.lower() for h in allow_hosts}
    block_u     = {u.strip() for u in (block_urls        or set()) if u and u.strip()}
    block_tok   = {t.strip() for t in (block_snap_tokens or set()) if t and t.strip()}

    # We now reason in TWO span lists:
    #   * ``web_spans`` — every web_url / web_submit_data /
    #                      web_custom_request call. The keep/drop
    #                      decision lives on these.
    #   * ``all_spans`` — every top-level call, used to find the
    #                      pre_call helpers that come right before a
    #                      dropped request and must be dropped WITH it.
    web_spans = _find_web_call_spans(text)
    all_spans = _find_all_call_spans(text)
    total = len(web_spans)
    kept = 0
    dropped = 0
    dropped_by_host  = 0
    dropped_by_url   = 0
    dropped_by_token = 0
    unresolved = 0
    dropped_hosts: dict[str, int] = {}
    kept_snap_tokens: list[str] = []
    kept_snap_refs:   list[str] = []
    # New: track how many auxiliary helper calls got co-dropped so the
    # UI / smoke tests can verify the fix didn't accidentally start
    # eating unrelated calls.
    helpers_codropped         = 0
    helpers_codropped_by_fn: dict[str, int] = {}

    def _index_in_all_spans(req_span: dict) -> int:
        for k, s in enumerate(all_spans):
            if s["start"] == req_span["start"] and s["fn"] == req_span["fn"]:
                return k
        return -1

    def _codrop_preceding_helpers(req_span: dict) -> tuple[int, int]:
        """Return the (start, end_excl) range covering the request span
        PLUS every contiguous pre-call helper that precedes it.

        Walks backward through ``all_spans`` until it hits a span that
        belongs to a different request (``kind == 'request'``) or a
        non-droppable boundary (``never_drop``/``other``). Each
        ``pre_call`` span found along the way is added to the drop
        range with its surrounding whitespace stripped via
        :func:`_expand_drop_span`.
        """
        nonlocal helpers_codropped
        ext_start, ext_end_excl = _expand_drop_span(text,
                                                   req_span["start"],
                                                   req_span["end"])
        idx = _index_in_all_spans(req_span)
        if idx < 0:
            return ext_start, ext_end_excl
        j = idx - 1
        while j >= 0:
            sib = all_spans[j]
            if sib["kind"] == "pre_call":
                h_start, h_end_excl = _expand_drop_span(text,
                                                        sib["start"],
                                                        sib["end"])
                ext_start = min(ext_start, h_start)
                # ``h_end_excl`` is rarely past the request, but in
                # case of nested whitespace overlap merging keeps the
                # range tight.
                ext_end_excl = max(ext_end_excl, h_end_excl)
                helpers_codropped += 1
                helpers_codropped_by_fn[sib["fn"]] = (
                    helpers_codropped_by_fn.get(sib["fn"], 0) + 1
                )
                j -= 1
                continue
            # Any other kind (a previous request, an lr_* boundary,
            # an 'other' call) terminates the walk. Pre-calls past
            # that boundary belong to that prior call, not this one.
            break
        return ext_start, ext_end_excl

    # Decide keep/drop per call, accumulate referenced snapshots from KEPT
    # calls in one pass. Order of checks: most-specific first
    # (snap_token → URL → host) so the recorded drop reason matches the
    # user's MOST specific action when several axes could match the call.
    drop_ranges: list[tuple[int, int]] = []
    for span in web_spans:
        url  = span["url"]
        tok  = span.get("snap_token") or ""
        host = _host_of(url)

        # 1) Per-call snapshot-token block list — the user clicked a
        #    specific row in the URL-review screen.
        if tok and tok in block_tok:
            drop_ranges.append(_codrop_preceding_helpers(span))
            dropped += 1
            dropped_by_token += 1
            if host:
                dropped_hosts[host] = dropped_hosts.get(host, 0) + 1
            continue

        # 2) URL-level block list — covers calls without a snapshot ref or
        #    calls the user explicitly listed by URL.
        if url and url in block_u:
            drop_ranges.append(_codrop_preceding_helpers(span))
            dropped += 1
            dropped_by_url += 1
            if host:
                dropped_hosts[host] = dropped_hosts.get(host, 0) + 1
            continue

        if not host:
            unresolved += 1
            kept += 1
            if span["snap_token"]:
                kept_snap_tokens.append(span["snap_token"])
                kept_snap_refs.append(span["snapshot"])
            continue
        if host in allow:
            kept += 1
            if span["snap_token"]:
                kept_snap_tokens.append(span["snap_token"])
                kept_snap_refs.append(span["snapshot"])
            continue
        drop_ranges.append(_codrop_preceding_helpers(span))
        dropped += 1
        dropped_by_host += 1
        dropped_hosts[host] = dropped_hosts.get(host, 0) + 1

    drop_ranges.sort()

    # Merge overlapping / abutting ranges so a pre_call helper that's
    # ALSO touched by an adjacent dropped request doesn't end up
    # double-deleted (or worse, partially deleted).
    merged: list[tuple[int, int]] = []
    for s, e in drop_ranges:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    new_chars: list[str] = []
    cursor = 0
    for s, e in merged:
        new_chars.append(text[cursor:s])
        cursor = e
    new_chars.append(text[cursor:])
    new_text = "".join(new_chars)
    new_text = re.sub(r"\n{3,}", "\n\n", new_text)

    return new_text, {
        "calls_total":             total,
        "calls_kept":              kept,
        "calls_dropped":           dropped,
        "calls_dropped_by_host":   dropped_by_host,
        "calls_dropped_by_url":    dropped_by_url,
        "calls_dropped_by_token":  dropped_by_token,
        "calls_unresolved":        unresolved,
        "dropped_hosts":           dropped_hosts,
        "kept_snap_tokens":        sorted(set(kept_snap_tokens)),
        "kept_snap_refs":          sorted(set(kept_snap_refs)),
        "helpers_codropped":       helpers_codropped,
        "helpers_codropped_by_fn": helpers_codropped_by_fn,
    }


# ── VuGen manifest scanner ────────────────────────────────────────────────
def _manifest_url_and_ct(path: str) -> tuple[str, str]:
    """Best-effort: pull the request URL and declared response Content-Type
    from one ``t<N>.inf`` manifest. Returns ``("", "")`` on any failure —
    the catalog silently skips files we can't read.

    The .inf is a tiny INI file (~10 lines) so this is cheap; we run it
    over every manifest in the recording, twice if the user re-saves the
    filter.
    """
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            cfg.read_file(f)
    except (OSError, configparser.Error):
        return "", ""

    section = next(
        (s for s in cfg.sections() if s.lower() != "protocolinfo"),
        None,
    )
    if section is None:
        return "", ""

    fields = {k.lower(): v for k, v in cfg.items(section)}
    url = (fields.get("url1") or "").strip()
    ct  = (fields.get("contenttype") or "").split(";", 1)[0].strip().lower()
    return url, ct


def _reqhdr_url_and_ct(path: str) -> tuple[str, str]:
    """Manifestless equivalent of :func:`_manifest_url_and_ct`. Parses
    the first non-blank line + Host header out of a
    ``t<N>_RequestHeader.txt`` file and synthesizes the absolute URL.

    Content-type isn't available from the request side, so we always
    return ``""`` for it (the host catalog falls back to the response
    side later if needed).
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return "", ""
    lines = text.replace("\r\n", "\n").split("\n")
    request_path = ""
    host_value = ""
    seen_request_line = False
    for raw in lines:
        line = raw.strip()
        if not line:
            if seen_request_line and host_value:
                break
            continue
        if not seen_request_line:
            parts = line.split()
            if len(parts) >= 2 and parts[-1].startswith("HTTP/"):
                request_path = parts[1]
                seen_request_line = True
                continue
            seen_request_line = True
        if ":" in line:
            key, _, val = line.partition(":")
            if key.strip().lower() == "host":
                host_value = val.strip()
                if seen_request_line:
                    break
    if not request_path:
        return "", ""
    if request_path.lower().startswith(("http://", "https://")):
        return request_path, ""
    if not host_value:
        return "", ""
    if not request_path.startswith("/"):
        request_path = "/" + request_path
    # Default to https — overwhelmingly the modern case. The host part
    # (which is all this catalog cares about) is correct either way.
    return f"https://{host_value}{request_path}", ""


# ── Catalog construction ───────────────────────────────────────────────────
def _bump_sample(samples: list[str], value: str) -> None:
    """Add ``value`` to ``samples`` if it isn't there yet and we still have
    room. Keeps the list small and dedup'd without using a set (we want
    deterministic ordering)."""
    if not value:
        return
    if value in samples:
        return
    if len(samples) >= _MAX_SAMPLES:
        return
    samples.append(value)


def catalog_hosts() -> dict:
    """Build (and persist) the host catalog. Returns the same dict that is
    written to ``host_catalog.json`` so callers can render it directly
    without a re-read."""
    ensure_lr_dirs()
    logs: list[str] = []

    if not os.path.exists(ACTION_FILE):
        return {
            "ok": False,
            "error": "Action.c is missing — upload it before scanning hosts.",
            "details": {"logs": ["FILTER: Action.c not found"]},
        }
    if not os.path.isdir(SNAPSHOTS_DIR):
        return {
            "ok": False,
            "error": "snapshots/ directory is missing — upload the zip first.",
            "details": {"logs": ["FILTER: snapshots dir not found"]},
        }

    # 1) Action.c side
    with open(ACTION_FILE, "r", encoding="utf-8", errors="replace") as f:
        action_text = f.read()
    spans = _find_web_call_spans(action_text)
    logs.append(f"FILTER: discovered {len(spans)} web_* call(s) in Action.c")

    hosts: dict[str, dict] = {}
    unresolved_action = 0
    for span in spans:
        url = span["url"]
        host = _host_of(url)
        if not host:
            unresolved_action += 1
            continue
        rec = hosts.setdefault(host, {
            "host":              host,
            "action_count":      0,
            "snapshot_count":    0,
            "sample_paths":      [],
            "sample_content_types": [],
        })
        rec["action_count"] += 1
        try:
            path = urllib.parse.urlparse(url).path or "/"
        except Exception:
            path = "/"
        _bump_sample(rec["sample_paths"], path)

    # 2) Recording side — read each ``t<N>.inf`` manifest. URL + content-type
    #    sit right at the top of the INI so this is cheap compared to the
    #    old "parse 80kB of XML per request" path.
    #
    #    Also collect "orphan" RequestHeader files (transactions whose
    #    VuGen build didn't emit an ``.inf``). For each orphan we read
    #    the request header file directly to extract the URL.
    manifest_files = []
    orphan_reqhdrs: list[str] = []
    for dirpath, _dirs, files in os.walk(SNAPSHOTS_DIR):
        inf_ids_here: set[str] = set()
        for fn in files:
            m = _INF_FILENAME_RE.match(fn)
            if m:
                manifest_files.append(os.path.join(dirpath, fn))
                inf_ids_here.add(m.group(1))
        for fn in files:
            m = _REQHDR_FILENAME_RE.match(fn)
            if not m:
                continue
            if m.group(1) in inf_ids_here:
                continue   # covered by the .inf already.
            orphan_reqhdrs.append(os.path.join(dirpath, fn))

    if orphan_reqhdrs:
        logs.append(
            f"FILTER: scanning {len(manifest_files)} manifest(s) + "
            f"{len(orphan_reqhdrs)} orphan RequestHeader file(s)"
        )
    else:
        logs.append(f"FILTER: scanning {len(manifest_files)} recording manifest(s)")

    unresolved_snap = 0

    def _record_snap_url(url: str, ct: str) -> None:
        nonlocal unresolved_snap
        if not url:
            unresolved_snap += 1
            return
        host = _host_of(url)
        if not host:
            unresolved_snap += 1
            return
        rec = hosts.setdefault(host, {
            "host":                  host,
            "action_count":          0,
            "snapshot_count":        0,
            "sample_paths":          [],
            "sample_content_types":  [],
        })
        rec["snapshot_count"] += 1
        try:
            path_only = urllib.parse.urlparse(url).path or "/"
        except Exception:
            path_only = "/"
        _bump_sample(rec["sample_paths"], path_only)
        if ct:
            _bump_sample(rec["sample_content_types"], ct)

    for path in manifest_files:
        url, ct = _manifest_url_and_ct(path)
        _record_snap_url(url, ct)

    # Orphan RequestHeader files — read the URL directly out of the
    # first line (``METHOD path HTTP/x.y``) + the ``Host:`` header.
    for path in orphan_reqhdrs:
        url, ct = _reqhdr_url_and_ct(path)
        _record_snap_url(url, ct)

    # 3) Smart defaults — find the "primary" host (most requests overall)
    #    and group everything by registrable domain.
    def total(rec):
        return rec["action_count"] + rec["snapshot_count"]
    if not hosts:
        primary_etld = ""
    else:
        primary = max(hosts.values(), key=total)
        primary_etld = _registrable_domain(primary["host"])

    for rec in hosts.values():
        host = rec["host"]
        etld = _registrable_domain(host)
        rec["registrable_domain"] = etld
        rec["matches_primary"]    = bool(primary_etld) and etld == primary_etld
        rec["is_third_party"]     = _is_third_party_pattern(host)
        # default_keep: same-domain OR no known 3rd-party hit.
        if rec["matches_primary"]:
            rec["default_keep"] = True
            rec["default_reason"] = "same registrable domain as primary host"
        elif rec["is_third_party"]:
            rec["default_keep"] = False
            rec["default_reason"] = "known 3rd-party noise"
        else:
            # Unknown host — default to KEEP (safer than silently dropping).
            rec["default_keep"] = True
            rec["default_reason"] = "unknown — kept by default"

    # 4) Persist
    rows = sorted(hosts.values(),
                  key=lambda r: (-total(r), r["host"]))
    catalog = {
        "schema":               CATALOG_SCHEMA,
        "generated_at":         datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "primary_host":         rows[0]["host"] if rows else "",
        "primary_registrable":  primary_etld,
        "host_count":           len(rows),
        "hosts":                rows,
        "action_unresolved":    unresolved_action,
        "snapshot_unresolved":  unresolved_snap,
    }

    with open(HOST_CATALOG_FILE, "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2)

    logs.append(f"FILTER: cataloged {len(rows)} host(s); primary={catalog['primary_host']}")
    return {
        "ok":      True,
        "message": f"Cataloged {len(rows):,} host(s); primary host is {catalog['primary_host'] or 'unknown'}.",
        "details": {
            "host_count":       len(rows),
            "primary_host":     catalog["primary_host"],
            "primary_registrable": primary_etld,
            "default_keep_count": sum(1 for r in rows if r["default_keep"]),
            "default_drop_count": sum(1 for r in rows if not r["default_keep"]),
            "logs":             logs,
            "catalog":          catalog,
        },
    }


def apply_filter(allow_hosts:       list[str],
                 block_urls:        list[str] | None = None,
                 block_snap_tokens: list[str] | None = None) -> dict:
    """Persist ``domain_filter.json`` and produce ``Action.filtered.c``.
    Three-axis filter:

      • ``allow_hosts``       — hosts the user wants to keep.
      • ``block_urls``        — *optional* per-URL block list. Drops calls
        whose ``URL=...`` literal matches exactly. Useful for calls
        without a Snapshot=... ref.
      • ``block_snap_tokens`` — *optional* per-call block list keyed on the
        canonical snapshot token (``"1"``, ``"123"`` etc.). This is the
        primary handle used by the per-URL review screen: it lets the user
        drop a SINGLE call out of N that share the same URL literal
        (analytics/RUM beacons typically hit the same endpoint many
        times with different snapshots).

    The catalog is regenerated on the fly if it doesn't exist yet so this
    function is usable as a one-shot entry point too. An empty allow-list
    is permitted (drops every resolvable web_* call) but a warning is
    surfaced.
    """
    ensure_lr_dirs()
    if not os.path.exists(ACTION_FILE):
        return {
            "ok": False,
            "error": "Cannot apply filter: Action.c has not been uploaded.",
        }

    # Make sure the catalog exists so the filter file can record the
    # population of hosts it was compared against (helps future debugging).
    if not os.path.exists(HOST_CATALOG_FILE):
        cat_result = catalog_hosts()
        if not cat_result.get("ok"):
            return cat_result
    with open(HOST_CATALOG_FILE, "r", encoding="utf-8") as f:
        catalog = json.load(f)
    all_known_hosts = {h["host"] for h in catalog.get("hosts", [])}

    # Normalise input
    allow_set = {h.strip().lower() for h in (allow_hosts or []) if (h or "").strip()}
    block_set = {u.strip()         for u in (block_urls  or []) if (u or "").strip()}
    block_tokens = {
        _normalize_snap_token(t) for t in (block_snap_tokens or []) if (t or "").strip()
    }
    block_tokens = {t for t in block_tokens if t}
    unknown   = sorted(allow_set - all_known_hosts)

    # 1) Read + rewrite Action.c (all three axes applied)
    with open(ACTION_FILE, "r", encoding="utf-8", errors="replace") as f:
        action_text = f.read()
    new_text, rewrite_summary = _rewrite_action_c(
        action_text, allow_set, block_set, block_tokens,
    )
    with open(ACTION_FILTERED_FILE, "w", encoding="utf-8") as f:
        f.write(new_text)

    # 2) Resolve the snapshot refs from kept calls → actual ``t<N>.inf``
    #    manifests on disk. Stage 1 will use ``referenced_snapshots`` to
    #    parse ONLY the recordings the (filtered) Action.c actually points
    #    at. Orphan refs (no on-disk match) are recorded for the UI's
    #    warnings panel.
    available_files: list[str] = []
    if os.path.isdir(SNAPSHOTS_DIR):
        for dirpath, _dirs, files in os.walk(SNAPSHOTS_DIR):
            for fn in files:
                if _INF_FILENAME_RE.match(fn):
                    available_files.append(fn)
    file_by_token: dict[str, list[str]] = {}
    for fn in available_files:
        tok = _file_token(fn)
        if tok:
            file_by_token.setdefault(tok, []).append(fn)

    referenced_files: list[str] = []
    orphan_refs: list[str]      = []
    for tok in rewrite_summary["kept_snap_tokens"]:
        matches = file_by_token.get(tok, [])
        if matches:
            # Prefer the deterministic shortest name, sorted lexically — so
            # snapshot_1.xml beats snapshot_1_v2.xml without us having to
            # care which VuGen version produced it.
            referenced_files.append(sorted(matches, key=lambda s: (len(s), s))[0])
        else:
            orphan_refs.append(tok)
    referenced_files = sorted(set(referenced_files))

    # 3) Persist filter file
    payload = {
        "schema":              FILTER_SCHEMA,
        "generated_at":        datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "allow_hosts":         sorted(allow_set),
        "host_count":          len(allow_set),
        "block_urls":          sorted(block_set),
        "block_url_count":     len(block_set),
        "block_snap_tokens":   sorted(block_tokens),
        "block_token_count":   len(block_tokens),
        "rewrite":             rewrite_summary,
        "unknown_allowed":     unknown,
        # Snapshot linkage outputs ↓
        "referenced_snapshots": referenced_files,
        "referenced_count":    len(referenced_files),
        "available_count":     len(available_files),
        "orphan_refs":         orphan_refs,
        "catalog_ref":         {
            "primary_host":   catalog.get("primary_host"),
            "host_count":     catalog.get("host_count"),
            "generated_at":   catalog.get("generated_at"),
        },
    }
    with open(DOMAIN_FILTER_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    warnings: list[str] = []
    if not allow_set:
        warnings.append("Allow-list is empty — every web_* call with a resolvable host was removed.")
    if unknown:
        warnings.append(f"{len(unknown)} host(s) in your allow-list weren't in the catalog: " +
                        ", ".join(unknown[:5]) + (", …" if len(unknown) > 5 else ""))
    if rewrite_summary["calls_unresolved"]:
        warnings.append(
            f"{rewrite_summary['calls_unresolved']} web_* call(s) had parameterised URLs "
            f"(e.g. \"URL={{server}}/...\"); those were kept as-is."
        )
    if orphan_refs:
        warnings.append(
            f"{len(orphan_refs)} Snapshot=... reference(s) in kept web_* calls did not match "
            f"any file on disk: " + ", ".join(orphan_refs[:5]) +
            (", …" if len(orphan_refs) > 5 else "")
        )

    msg = (
        f"Filter applied — kept {len(allow_set):,} host(s); "
        f"Action.c rewritten: {rewrite_summary['calls_kept']} kept, "
        f"{rewrite_summary['calls_dropped']} dropped; "
        f"{len(referenced_files):,} of {len(available_files):,} snapshot(s) will be merged."
    )

    return {
        "ok":      True,
        "message": msg,
        "details": {
            "allow_hosts":          sorted(allow_set),
            "block_urls":           sorted(block_set),
            "block_snap_tokens":    sorted(block_tokens),
            "filter_file":          DOMAIN_FILTER_FILE,
            "filtered_action":      ACTION_FILTERED_FILE,
            "rewrite":              rewrite_summary,
            "referenced_snapshots": referenced_files,
            "referenced_count":     len(referenced_files),
            "available_count":      len(available_files),
            "orphan_refs":          orphan_refs,
            "warnings":             warnings,
            "logs":                 [
                f"FILTER: allow_hosts={len(allow_set)} "
                f"block_urls={len(block_set)} block_tokens={len(block_tokens)}",
                f"FILTER: web_* kept={rewrite_summary['calls_kept']} "
                f"dropped={rewrite_summary['calls_dropped']} "
                f"(by-host={rewrite_summary['calls_dropped_by_host']}, "
                f"by-url={rewrite_summary['calls_dropped_by_url']}, "
                f"by-token={rewrite_summary['calls_dropped_by_token']}) "
                f"unresolved={rewrite_summary['calls_unresolved']} "
                f"co-dropped-helpers={rewrite_summary.get('helpers_codropped', 0)}",
                f"FILTER: snapshots referenced={len(referenced_files)} "
                f"of available={len(available_files)} orphans={len(orphan_refs)}",
                f"FILTER: dropped-by-host top -> " + ", ".join(
                    f"{k}={v}" for k, v in sorted(
                        rewrite_summary["dropped_hosts"].items(),
                        key=lambda kv: -kv[1],
                    )[:5]
                ),
            ],
        },
    }


def list_filtered_urls() -> dict:
    """List every ``web_*`` call surviving the host filter so the UI can
    show a per-call review screen. Reads from ``Action.filtered.c`` when
    available (the post-host-filter source of truth); falls back to
    Action.c if the filter hasn't been applied yet.

    Returns one row per kept call::

        {"index": 4, "fn": "web_url",
         "method": "GET",                # heuristic; see below
         "url": "https://api.example.com/v1/me",
         "host": "api.example.com",
         "path": "/v1/me",
         "step_name": "get_me",
         "snapshot": "t4.inf",
         "snap_token": "4",
         "blocked": false}               # True if the URL is in block_urls

    Method is inferred conservatively: ``web_url`` ⇒ GET, ``web_submit_data``
    ⇒ POST, ``web_custom_request`` ⇒ "?" (could be either; we'd need full
    Stage 2 parsing for the explicit Method=… literal). That's fine for the
    review screen — the user picks based on URL.
    """
    ensure_lr_dirs()
    src_path = ACTION_FILTERED_FILE if os.path.exists(ACTION_FILTERED_FILE) else ACTION_FILE
    if not os.path.exists(src_path):
        return {"ok": False,
                "error": "No Action.c on disk — upload one first.",
                "details": {"logs": ["FILTER: list_filtered_urls: nothing to list"]}}

    with open(src_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    spans = _find_web_call_spans(text)

    block_url_set:   set[str] = set()
    block_token_set: set[str] = set()
    if os.path.exists(DOMAIN_FILTER_FILE):
        try:
            with open(DOMAIN_FILTER_FILE, "r", encoding="utf-8") as f:
                doc = json.load(f)
            block_url_set   = {u.strip() for u in (doc.get("block_urls")        or []) if u}
            block_token_set = {t.strip() for t in (doc.get("block_snap_tokens") or []) if t}
        except Exception:
            pass

    method_by_fn = {
        "web_url":            "GET",
        "web_submit_data":    "POST",
        "web_custom_request": "?",
    }
    # Pull the step name (first positional arg) — same regex Stage 2 uses.
    step_name_re = re.compile(
        r'web_(?:url|custom_request|submit_data)\s*\(\s*"([^"]*)"'
    )

    rows: list[dict] = []
    for idx, span in enumerate(spans):
        span_text = text[span["start"]: span["end"] + 1]
        sm = step_name_re.search(span_text)
        url = span["url"]
        snap_token = span.get("snap_token") or ""
        try:
            parsed = urllib.parse.urlparse(url) if url else None
            host = (parsed.hostname or "").lower() if parsed else ""
            path = parsed.path  if parsed else ""
            query = parsed.query if parsed else ""
        except Exception:
            host = path = query = ""

        # Each row gets a stable ID so the UI can drop one without
        # accidentally dropping its 37 siblings (same URL, different
        # snap_token — typical for analytics/RUM beacons). When the call
        # has no Snapshot=... ref we fall back to the URL literal.
        if snap_token:
            row_id_kind = "token"
            row_id = snap_token
        else:
            row_id_kind = "url"
            row_id = url

        rows.append({
            "index":         idx,
            "row_id":        row_id,
            "row_id_kind":   row_id_kind,
            "fn":            span["fn"],
            "method":        method_by_fn.get(span["fn"], "?"),
            "url":           url,
            "host":          host,
            "path":          path,
            "query":         query,
            "step_name":     sm.group(1) if sm else "",
            "snapshot":      span.get("snapshot", "") or "",
            "snap_token":    snap_token,
            "blocked":       bool(
                (snap_token and snap_token in block_token_set) or
                (url and url in block_url_set)
            ),
        })

    return {
        "ok":      True,
        "message": f"{len(rows)} web_* call(s) currently in the filtered Action.c.",
        "details": {
            "source_file":       os.path.basename(src_path),
            "rows":              rows,
            "block_urls":        sorted(block_url_set),
            "block_snap_tokens": sorted(block_token_set),
            "logs":              [f"FILTER: list_filtered_urls -> {len(rows)} rows"],
        },
    }


def apply_url_drops(urls_to_drop:        list[str] | None = None,
                    snap_tokens_to_drop: list[str] | None = None) -> dict:
    """Drop additional calls from the already-filtered Action.c. Two axes:

      • ``urls_to_drop``        — full ``URL=...`` literals to block.
      • ``snap_tokens_to_drop`` — canonical snapshot tokens (``"1"``,
        ``"123"``, etc.) to block. Preferred when many calls share the
        same URL (analytics/RUM beacons) — lets the user drop a single
        call rather than every call to that URL.

    Both lists are MERGED into the existing block lists in
    ``domain_filter.json`` (additive — the user keeps prior decisions when
    they prune again) and the filter is re-applied so
    ``Action.filtered.c`` is rebuilt from scratch with everything
    composed in one pass. Returns the same envelope as
    :func:`apply_filter`.
    """
    ensure_lr_dirs()
    if not os.path.exists(DOMAIN_FILTER_FILE):
        return {"ok": False,
                "error": "No host filter yet — apply the host filter first."}
    with open(DOMAIN_FILTER_FILE, "r", encoding="utf-8") as f:
        doc = json.load(f)
    allow_hosts = list(doc.get("allow_hosts") or [])

    existing_urls   = {u.strip() for u in (doc.get("block_urls")        or []) if u}
    existing_tokens = {t.strip() for t in (doc.get("block_snap_tokens") or []) if t}

    incoming_urls   = {u.strip() for u in (urls_to_drop or []) if u}
    incoming_tokens = {
        _normalize_snap_token(t) for t in (snap_tokens_to_drop or []) if t
    }
    incoming_tokens = {t for t in incoming_tokens if t}

    merged_urls   = sorted(existing_urls   | incoming_urls)
    merged_tokens = sorted(existing_tokens | incoming_tokens)
    return apply_filter(allow_hosts, merged_urls, merged_tokens)


# Exposed for tests; the handler uses both functions directly.
__all__ = ["catalog_hosts", "apply_filter", "list_filtered_urls", "apply_url_drops"]
