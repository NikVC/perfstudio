"""Stage 1 — Preprocess VuGen recording.

Walks ``tools/loadrunner/workspace/snapshots/`` looking for the VuGen
per-request data layout — i.e. one ``t<N>.inf`` manifest per recorded
request, accompanied by:

  * ``t<N>_RequestHeader.txt``   — the HTTP request line + request headers
  * ``t<N>_RequestBody.txt``     — request body (VuGen's C-string literal
                                   wrapping; we unwrap it here)
  * ``t<N>_ResponseHeader.txt``  — the HTTP response status line + headers
  * ``t<N>.<ext>``               — the decoded response body. Extension
                                   varies (``.json``, ``.txt``, ``.html``,
                                   ``.js``, ``.css``, ``.xml``, …). The
                                   filename to read is given by
                                   ``FileName1=`` in the manifest.

We deliberately ignore the old ``snapshot_*.xml`` files: their schema
varies by VuGen version, the body inside them is base64-wrapped multiple
ways, and — critically — the granular ``.txt`` / ``.<ext>`` files are
already plain text and one-to-one with what was on the wire. Reading them
directly produces a faithful record and eliminates an entire class of
"the parser didn't recognise this XML shape" failure modes.

Output
------
``tools/loadrunner/workspace/snapshots_merged.json`` — same shape every
later stage already expects::

    {
      "schema": 1,
      "snapshot_count": 158,
      "snapshots": [
        {
          "snapshot_id": "t205",
          "source_file": "t205.inf",
          "order":       205,
          "request": {
            "url":        "https://www.example.com/...",
            "method":     "POST",
            "host":       "www.example.com",
            "headers":    {"Authorization": "...", ...},
            "body":       "{...}" | None,
            "body_size":  399
          },
          "response": {
            "status_code": 200,
            "status_line": "HTTP/1.1 200 OK",
            "headers":     {"Content-Type": "application/json", ...},
            "content_type": "application/json",
            "body":        "{...}" | None,
            "body_size":   3241
          },
          "kept_body":        true,
          "skip_reason":      null,
          "filtered_by_host": false
        },
        ...
      ]
    }

Keeping the shape stable means stage 3 (dependency analysis), stage 4
(correlation decision), and stage 5 (apply) need no changes — they only
read ``snapshots_merged.json``.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone

from ..shared import (
    CORRELATION_FRIENDLY_TYPES,
    SNAPSHOTS_DIR,
    SNAPSHOTS_MERGED_FILE,
    ensure_lr_dirs,
    load_domain_filter,
    snapshots_were_skipped,
)

SCHEMA_VERSION = 2  # bumped: optional snapshots[i].timing = {started_ts_ms, duration_ms} threaded from the recorder's _timing.json sidecar (backward-compatible — legacy bundles omit the field; downstream consumers only read it when present, e.g. Stage 3's concurrent-group detector).

# Recording-order extraction. VuGen names every per-request file group
# ``t<N>...`` where N is the (1-based) request index. We require at least
# one digit so files like "transactions.inf" (none in real recordings, but
# defensive) don't collide.
_INF_FILENAME_RE        = re.compile(r"^t(\d+)\.inf$", re.IGNORECASE)
_REQHDR_FILENAME_RE     = re.compile(r"^t(\d+)_RequestHeader\.txt$", re.IGNORECASE)
_REQBODY_FILENAME_RE    = re.compile(r"^t(\d+)_RequestBody\.txt$", re.IGNORECASE)
_RESPHDR_FILENAME_RE    = re.compile(r"^t(\d+)_ResponseHeader\.txt$", re.IGNORECASE)

# Match the primary response-body file:  t<N>.<ext>  (no underscore suffix).
# Variants like ``t101_token.json`` are auxiliary bodies for the same
# transaction and we ignore them — the convention is that the primary
# body sits at ``t<N>.<ext>``.
_PRIMARY_BODY_RE = re.compile(r"^t(\d+)\.([A-Za-z0-9]+)$")

# Extension preference order when picking the primary response body
# without a manifest. Earlier wins. JSON beats text/xml/html/ndjson/etc.
# The list is intentionally short — anything not here falls back to
# whichever file we found.
_BODY_EXT_PRIORITY = ("json", "ndjson", "xml", "txt", "html", "htm")

# Content-type families we keep response bodies for. Mirror of
# CORRELATION_FRIENDLY_TYPES in shared.py; checked by *prefix* so e.g.
# "application/json; charset=utf-8" matches "application/json".
_FRIENDLY_PREFIXES = tuple(t.lower() for t in CORRELATION_FRIENDLY_TYPES)

# Hard upper bound on body size we keep. Even JSON bodies above this are
# probably search-index dumps that would blow up dependency analysis
# without helping correlation. Tune later if a real recording proves it
# wrong.
_BODY_BYTES_KEEP_LIMIT = 4 * 1024 * 1024     # 4 MiB

# Sentinel pseudo content-type used internally when a snapshot didn't
# declare one. These ALWAYS get dropped — without a content-type we cannot
# tell text from binary safely.
_NO_CT = "<no-content-type>"


# ── INI / manifest parsing ────────────────────────────────────────────────
def _read_manifest(path: str) -> tuple[dict, str | None]:
    """Parse a ``t<N>.inf`` manifest. Returns ``(fields, error_or_None)``.

    The file is an INI-style document with two sections: ``[t<N>]`` (the
    interesting one) and ``[ProtocolInfo]``. ``configparser`` handles
    case-insensitive section/key names and skips blank lines for us; we
    just flatten the t<N> section's keys into a plain dict.
    """
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    # VuGen's .inf is straight ASCII, but recordings from non-EN locales
    # occasionally sneak a BOM in. Decode tolerantly so a single odd byte
    # never derails the whole pipeline.
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
            cfg.read_file(f)
    except (OSError, configparser.Error) as exc:
        return {}, f"manifest parse failed: {exc}"

    # The interesting section is the FIRST non-ProtocolInfo section.
    # Across VuGen versions it has been called "[t205]", "[transaction]",
    # or just "[main]" — so we don't hard-code the name.
    section_name = next(
        (s for s in cfg.sections() if s.lower() != "protocolinfo"),
        None,
    )
    if section_name is None:
        return {}, "no transaction section in manifest"

    out = {k: v for k, v in cfg.items(section_name)}
    return out, None


# ── Request / response header parsing ─────────────────────────────────────
def _read_text_tolerant(path: str) -> str:
    """Read a granular request/response file. The recorder sometimes emits
    files with mixed encodings (gzipped responses pre-decoded as latin-1,
    headers in UTF-8); ``errors='replace'`` keeps the pipeline running."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _parse_request_header_file(text: str) -> tuple[str, str, dict]:
    """Return ``(method, path_or_url, headers)``.

    The first non-blank line is the HTTP request line — ``METHOD path
    HTTP/x.y``. Subsequent ``Name: Value`` lines are the headers. Repeats
    keep the last value (Set-Cookie etc. is a response-side concern).
    """
    if not text:
        return "", "", {}
    lines = [ln for ln in text.replace("\r\n", "\n").split("\n")]
    method, path = "", ""
    headers: dict[str, str] = {}
    seen_request_line = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            # Blank line ends headers; we don't read the body from this
            # file (VuGen keeps it in *_RequestBody.txt instead).
            if seen_request_line:
                break
            continue
        if not seen_request_line:
            parts = line.split()
            if len(parts) >= 2 and parts[-1].startswith("HTTP/"):
                method = parts[0].upper()
                path = parts[1]
                seen_request_line = True
                continue
            # Some recordings omit the request line — treat the first
            # ``Name: Value`` we see as the start of headers.
            seen_request_line = True
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if key:
            headers[key] = val
    return method, path, headers


def _parse_response_header_file(text: str) -> tuple[int, str, dict]:
    """Return ``(status_code, status_line, headers)``. Mirrors the request
    parser but the start line is ``HTTP/x.y <code> <reason>``."""
    if not text:
        return 0, "", {}
    lines = [ln for ln in text.replace("\r\n", "\n").split("\n")]
    status_code = 0
    status_line = ""
    headers: dict[str, str] = {}
    seen_status_line = False
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            if seen_status_line:
                break
            continue
        if not seen_status_line:
            m = re.match(r"HTTP/\S+\s+(\d{3})", line)
            if m:
                status_code = int(m.group(1))
                status_line = line
                seen_status_line = True
                continue
            seen_status_line = True
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if key:
            headers[key] = val
    return status_code, status_line, headers


# ── Request body unwrapping ───────────────────────────────────────────────
# VuGen wraps the request body as a sequence of C string-literal lines so
# the file is replay-ready ("paste this into Action.c"). Example:
#
#     "{\"shoppingCart\":{\"cartItem\":[{\"type\":\"mobileCartItem\","
#     "\"object_type\":\"V1MobileCartIt"
#     "em\",..."
#
# To recover the original wire body we:
#   1. Trim leading/trailing whitespace per line.
#   2. Strip the bracketing ``"`` on each line.
#   3. Decode standard C escapes (``\"`` → ``"``, ``\\`` → ``\``, ``\n``,
#      ``\r``, ``\t``).
#   4. Concatenate with NO separator — VuGen splits long strings without
#      inserting any newlines.
_C_ESCAPE_RE = re.compile(r'\\(.)')


def _decode_c_escapes(s: str) -> str:
    """Replace C-string escapes inside one decoded line. Unknown escapes
    fall through to "drop the backslash" to match VuGen's behaviour."""

    def repl(m: re.Match) -> str:
        c = m.group(1)
        return {"n": "\n", "t": "\t", "r": "\r",
                "\\": "\\", '"': '"', "'": "'"}.get(c, c)
    return _C_ESCAPE_RE.sub(repl, s)


def _unwrap_request_body(text: str) -> str:
    """Unwrap a ``*_RequestBody.txt`` file into the original wire payload.
    Returns ``""`` if the file is empty / NONE. Robust to:
      • the whole body on a single line,
      • CRLF or LF line endings,
      • blank trailing lines,
      • lines that aren't ``"..."``-wrapped (rare, kept verbatim).
    """
    if not text:
        return ""
    stripped_all = text.strip()
    if not stripped_all or stripped_all.upper() == "NONE":
        return ""
    parts: list[str] = []
    for raw in stripped_all.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        # Lines we recognise look like ``"...stuff..."`` (possibly with
        # trailing comma). Strip both decorations.
        if line.endswith(","):
            line = line[:-1].rstrip()
        if line.startswith('"') and line.endswith('"') and len(line) >= 2:
            inner = line[1:-1]
            parts.append(_decode_c_escapes(inner))
        else:
            # Not a wrapped literal — keep as-is.
            parts.append(line)
    return "".join(parts)


# ── Content-type / body keep-or-drop policy ───────────────────────────────
def _classify_body(content_type: str) -> tuple[bool, str]:
    """Decide whether we keep the response body. Returns
    ``(keep, reason_when_dropped)``. Reasons surface on the UI so users
    can see *why* a snapshot was filtered out."""
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return False, "no Content-Type header — body cannot be classified safely"
    if ct.startswith(_FRIENDLY_PREFIXES):
        return True, ""
    if ct.startswith(("image/", "audio/", "video/", "font/")):
        return False, f"binary content-type ({ct}) — skipped"
    if ct in ("text/html", "application/xhtml+xml"):
        return False, "HTML response — skipped (page chrome, not correlation evidence)"
    if ct in ("text/css", "application/javascript", "text/javascript", "application/x-javascript"):
        return False, "static asset (CSS/JS) — skipped"
    if ct == "application/octet-stream":
        return False, "octet-stream — skipped"
    return False, f"unsupported content-type ({ct})"


def _host_of(url: str) -> str:
    if not url:
        return ""
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return ""


# ── Manifestless discovery ────────────────────────────────────────────────
def _pick_primary_body_file(txn_id: str, parent_files: list[str],
                            content_type: str) -> str:
    """When there's no ``t<N>.inf`` to tell us ``FileName1=``, infer the
    primary response body from the directory listing.

    Strategy:
      1. Among files matching ``t<N>.<ext>`` (NO underscore suffix),
         prefer the extension that matches the response Content-Type
         (json → .json, xml → .xml, html → .html|.htm, plain → .txt).
      2. Otherwise fall back to the global preference order in
         ``_BODY_EXT_PRIORITY``.
      3. If none of those exist, return ``""`` — the record will still
         be useful for header analysis even without a body.
    """
    primary = {}
    for fn in parent_files:
        m = _PRIMARY_BODY_RE.match(fn)
        if not m or m.group(1) != txn_id[1:]:
            continue
        primary[m.group(2).lower()] = fn

    if not primary:
        return ""

    ct = (content_type or "").split(";", 1)[0].strip().lower()
    ct_pref: tuple[str, ...]
    if "json" in ct:
        ct_pref = ("json", "ndjson", "txt")
    elif "xml" in ct:
        ct_pref = ("xml", "txt")
    elif "html" in ct or "xhtml" in ct:
        ct_pref = ("html", "htm", "txt")
    elif ct.startswith("text/"):
        ct_pref = ("txt", "json", "xml", "html")
    else:
        ct_pref = _BODY_EXT_PRIORITY

    for ext in ct_pref:
        if ext in primary:
            return primary[ext]
    # Fallback — pick whichever extension we got first deterministically.
    return primary[sorted(primary.keys())[0]]


def _synthesize_fields_from_pattern(txn_id: str, parent: str,
                                    parent_files: list[str]) -> dict:
    """Build a dict shaped like a parsed ``t<N>.inf`` manifest's first
    section, using only the directory listing + the request header file
    itself.

    The URL is reconstructed as ``https://<Host>/<request-line-path>``
    where Host and the request line both come from
    ``t<N>_RequestHeader.txt``. We default to ``https://`` because every
    modern VuGen recording is TLS; if the recording is plain HTTP the
    user can correct the export later — host extraction is what host-
    filter and dependency analysis actually care about, and that part
    is right either way.
    """
    # CRITICAL: file lookups must be SCOPED TO ``txn_id``. The naive
    # "first file matching this regex" approach would return the same
    # ``t101_RequestHeader.txt`` for every transaction in the same dir,
    # since every ``t<N>_RequestHeader.txt`` matches the open-ended regex.
    # Build a case-insensitive lookup keyed by exact filename instead.
    file_set = {fn.lower(): fn for fn in parent_files}

    def _exact(name: str) -> str:
        """Return the file whose lowercased name equals ``name`` (which
        must already be lowercased). Empty string if absent."""
        return file_set.get(name, "")

    req_hdr_file  = _exact(f"{txn_id}_requestheader.txt")
    req_body_file = _exact(f"{txn_id}_requestbody.txt")
    resp_hdr_file = _exact(f"{txn_id}_responseheader.txt")

    # Need the request line + Host header to synthesize URL1.
    url = ""
    if req_hdr_file:
        text = _read_text_tolerant(os.path.join(parent, req_hdr_file))
        method, path_or_url, headers = _parse_request_header_file(text)
        # Already absolute? Use it.
        if path_or_url.lower().startswith(("http://", "https://")):
            url = path_or_url
        elif path_or_url:
            host = ""
            for k, v in headers.items():
                if k.lower() == "host":
                    host = v.strip()
                    break
            if host:
                # Default to https; modern recordings are nearly always TLS,
                # and host-filter / dep-analysis only cares about the host
                # anyway. Worst case the user sees ``https://`` instead of
                # ``http://`` in debug logs.
                url = f"https://{host}{path_or_url if path_or_url.startswith('/') else '/' + path_or_url}"

    # ContentType: discover from response header file (best source).
    declared_ct = ""
    if resp_hdr_file:
        text = _read_text_tolerant(os.path.join(parent, resp_hdr_file))
        _, _, resp_headers = _parse_response_header_file(text)
        for k, v in resp_headers.items():
            if k.lower() == "content-type":
                declared_ct = v
                break

    body_filename = _pick_primary_body_file(txn_id, parent_files, declared_ct)

    return {
        "url1":              url,
        "filename1":         body_filename,
        "contenttype":       declared_ct,
        "requestheaderfile": req_hdr_file,
        "requestbodyfile":   req_body_file or "NONE",
        "responseheaderfile": resp_hdr_file,
    }


# ── Per-snapshot assembly ─────────────────────────────────────────────────
def _assemble_record(snapshot_id: str, source_file: str, parent: str,
                     order: int, fields: dict,
                     allow_hosts: set[str] | None,
                     synthesized_manifest: bool = False) -> dict:
    """Build a single merged record from the (parsed-or-synthesized)
    manifest ``fields`` dict plus the granular files it references.

    ``fields`` must look like the first non-ProtocolInfo section of a
    VuGen ``.inf``::

        url1, filename1, contenttype, requestheaderfile,
        requestbodyfile, responseheaderfile

    This shape is the seam between manifest-based and manifestless
    discovery — both code paths build the same dict and call this
    function.

    ALWAYS returns a dict; never raises on per-snapshot errors.
    """
    url            = (fields.get("url1") or "").strip()
    body_filename  = (fields.get("filename1") or "").strip()
    declared_ct    = (fields.get("contenttype") or "").strip()
    req_hdr_file   = (fields.get("requestheaderfile") or "").strip()
    req_body_file  = (fields.get("requestbodyfile") or "").strip()
    resp_hdr_file  = (fields.get("responseheaderfile") or "").strip()

    def _read_side_file(rel: str) -> str:
        if not rel or rel.upper() == "NONE":
            return ""
        full = os.path.join(parent, rel)
        return _read_text_tolerant(full) if os.path.isfile(full) else ""

    # ── Request side ───────────────────────────────────────────────
    req_method, req_path_or_url, req_headers = _parse_request_header_file(
        _read_side_file(req_hdr_file)
    )
    if not req_method:
        # Some recordings only put the method in the manifest; .inf does
        # not currently carry it, so default by body presence.
        req_method = "POST" if (req_body_file and req_body_file.upper() != "NONE") else "GET"
    req_body = _unwrap_request_body(_read_side_file(req_body_file))
    req_body_size = len(req_body.encode("utf-8", errors="replace")) if req_body else 0
    req_host = _host_of(url)

    # ── Response side ──────────────────────────────────────────────
    status_code, status_line, resp_headers = _parse_response_header_file(
        _read_side_file(resp_hdr_file)
    )

    # Content-type — prefer the response header (truth), fall back to the
    # manifest's declared ContentType. Headers win because gzipped
    # transports sometimes lie in the manifest.
    content_type = ""
    for k, v in resp_headers.items():
        if k.lower() == "content-type":
            content_type = v
            break
    if not content_type and declared_ct:
        content_type = declared_ct

    # ── Response body ──────────────────────────────────────────────
    resp_body = ""
    resp_body_size = 0
    if body_filename:
        body_full = os.path.join(parent, body_filename)
        if os.path.isfile(body_full):
            resp_body = _read_text_tolerant(body_full)
            resp_body_size = len(resp_body.encode("utf-8", errors="replace"))

    # Apply the content-type policy. Domain filter takes priority below.
    keep_body, drop_reason = _classify_body(content_type)
    if keep_body and resp_body_size > _BODY_BYTES_KEEP_LIMIT:
        keep_body = False
        drop_reason = (
            f"body too large ({resp_body_size:,} bytes > "
            f"{_BODY_BYTES_KEEP_LIMIT:,} keep-limit)"
        )

    # Domain filter — applied LAST so it can override a keep-decision.
    filtered_by_host = False
    if allow_hosts is not None and req_host and req_host not in allow_hosts:
        filtered_by_host = True
        keep_body = False
        drop_reason = f"filtered by domain ({req_host} not in allow-list)"

    return {
        "snapshot_id":  snapshot_id,
        "source_file":  source_file,
        "order":        order,
        "synthesized_manifest": synthesized_manifest,
        "request": {
            "url":      url,
            "method":   req_method,
            "host":     req_host,
            "headers":  req_headers,
            "body":     req_body if req_body else None,
            "body_size": req_body_size,
            # Path from the request line is occasionally more reliable
            # than parsing the URL (e.g. relative URLs in older recordings).
            "raw_path":  req_path_or_url or None,
        },
        "response": {
            "status_code":  status_code,
            "status_line":  status_line,
            "headers":      resp_headers,
            "content_type": content_type or None,
            "body":         resp_body if keep_body and resp_body else None,
            "body_size":    resp_body_size,
            # Where on disk the response body lived — handy for debug + UI.
            "body_filename": body_filename or None,
        },
        "kept_body":         bool(keep_body and resp_body),
        "skip_reason":       drop_reason if not keep_body else None,
        "filtered_by_host":  filtered_by_host,
    }


def _parse_one(inf_path: str, allow_hosts: set[str] | None) -> dict:
    """Build a single merged record from one ``t<N>.inf`` manifest plus
    the granular files it references."""
    fname = os.path.basename(inf_path)
    parent = os.path.dirname(inf_path)
    m = _INF_FILENAME_RE.match(fname)
    order = int(m.group(1)) if m else 10 ** 9
    snapshot_id = os.path.splitext(fname)[0]   # e.g. "t205"

    fields, err = _read_manifest(inf_path)
    if err:
        return {
            "snapshot_id": snapshot_id,
            "source_file": fname,
            "order":       order,
            "error":       err,
        }
    return _assemble_record(snapshot_id, fname, parent, order, fields,
                            allow_hosts, synthesized_manifest=False)


def _parse_one_orphan(txn_id: str, parent: str, parent_files: list[str],
                      allow_hosts: set[str] | None) -> dict:
    """Build a record for a transaction that has no ``t<N>.inf`` manifest
    but DOES have at least ``t<N>_RequestHeader.txt``.

    We synthesize the manifest fields from the filename pattern + the
    request header file itself (for URL + content-type). Same output
    shape as :func:`_parse_one`."""
    order = int(txn_id[1:]) if txn_id[1:].isdigit() else 10 ** 9
    fields = _synthesize_fields_from_pattern(txn_id, parent, parent_files)
    return _assemble_record(
        snapshot_id=txn_id,
        # Display name — points at the request header file so the UI's
        # "source_file" column still tells the user where to look.
        source_file=fields.get("requestheaderfile") or f"{txn_id} (no manifest)",
        parent=parent,
        order=order,
        fields=fields,
        allow_hosts=allow_hosts,
        synthesized_manifest=True,
    )


# ── Public entry point ────────────────────────────────────────────────────
def run() -> dict:
    """Walk SNAPSHOTS_DIR for ``t<N>.inf`` manifests and emit
    SNAPSHOTS_MERGED_FILE. Returns the standard pipeline result dict."""
    ensure_lr_dirs()
    logs: list[str] = []

    # Skip path: ``POST /lr/skip_snapshots`` planted a sentinel telling
    # us the empty SNAPSHOTS_DIR is intentional. Emit an empty but
    # well-formed merged JSON so every downstream consumer (stage 3
    # candidate mining, stage 5 export) keeps working without
    # special-casing "no snapshots".
    if snapshots_were_skipped():
        merged_stub = {
            "schema":                 SCHEMA_VERSION,
            "generated_at":           datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "snapshot_count":         0,
            "kept_body_count":        0,
            "dropped_body_count":     0,
            "dropped_by_domain":      0,
            "dropped_by_reference":   0,
            "reference_filter_active": False,
            "domain_filter_active":   False,
            "parse_errors":           [],
            "content_type_histogram": {},
            "host_histogram":         {},
            "snapshots":              [],
            "skipped_recording":      True,
        }
        with open(SNAPSHOTS_MERGED_FILE, "w", encoding="utf-8") as f:
            json.dump(merged_stub, f, ensure_ascii=False, indent=2)
        return {
            "ok": True,
            "message": (
                "Recording was skipped — wrote an empty snapshots_merged.json. "
                "Stage 3 will produce zero correlation candidates."
            ),
            "details": {
                "logs": ["STAGE1: snapshots skipped — empty merged JSON written"],
                "snapshot_count":  0,
                "kept_body_count": 0,
                "skipped_recording": True,
            },
        }

    if not os.path.isdir(SNAPSHOTS_DIR):
        return {
            "ok": False,
            "error": "snapshots/ directory missing — re-upload the VuGen data folder zip.",
            "details": {"logs": ["STAGE1: snapshots dir missing"]},
        }

    # 1) Discover every transaction. Two flavours:
    #      (a) manifest-based  — directory contains a ``t<N>.inf`` file.
    #      (b) manifestless    — directory has the granular per-request
    #                            files (``t<N>_RequestHeader.txt`` etc.)
    #                            but NO ``.inf``. We synthesize the
    #                            manifest from filename pattern.
    # Per-directory listing is cached so we only stat each dir once.
    inf_paths: list[str] = []
    orphan_specs: list[tuple[str, str, list[str]]] = []   # (txn_id, parent_abs, parent_files)
    for dirpath, _dirs, files in os.walk(SNAPSHOTS_DIR):
        inf_ids_here: set[str] = set()
        for fn in files:
            m = _INF_FILENAME_RE.match(fn)
            if m:
                inf_paths.append(os.path.join(dirpath, fn))
                inf_ids_here.add("t" + m.group(1))
        # Orphans: every ``t<N>_RequestHeader.txt`` whose txn-id has no
        # matching ``.inf`` in the SAME directory.
        for fn in files:
            m = _REQHDR_FILENAME_RE.match(fn)
            if not m:
                continue
            txn_id = "t" + m.group(1)
            if txn_id in inf_ids_here:
                continue
            orphan_specs.append((txn_id, dirpath, files))

    if not inf_paths and not orphan_specs:
        return {
            "ok": False,
            "error": ("No VuGen transactions found under workspace/snapshots/. "
                      "Expected either ``t<N>.inf`` manifests or the granular "
                      "``t<N>_RequestHeader.txt`` / ``t<N>_ResponseHeader.txt`` "
                      "files. Re-zip the recording's ``data/`` folder."),
            "details": {"logs": ["STAGE1: no transactions discovered"]},
        }

    if inf_paths and orphan_specs:
        logs.append(
            f"STAGE1: discovered {len(inf_paths)} manifest(s) and "
            f"{len(orphan_specs)} manifestless transaction(s)"
        )
    elif inf_paths:
        logs.append(f"STAGE1: discovered {len(inf_paths)} t<N>.inf manifest(s)")
    else:
        logs.append(
            f"STAGE1: no ``.inf`` manifests — synthesising "
            f"{len(orphan_specs)} transaction(s) from RequestHeader filenames"
        )

    # Domain + reference filters (carried over from the old XML pipeline).
    filter_doc = load_domain_filter()
    allow_hosts: set[str] | None = None
    referenced_files: set[str] | None = None
    if filter_doc is not None:
        allow_hosts = {h.lower() for h in (filter_doc.get("allow_hosts") or [])}
        ref_list = filter_doc.get("referenced_snapshots")
        if ref_list:
            referenced_files = {os.path.basename(p) for p in ref_list}
            logs.append(
                f"STAGE1: snapshot reference filter active — "
                f"{len(referenced_files)} file(s) referenced by kept web_* calls"
            )
        logs.append(f"STAGE1: domain filter active — {len(allow_hosts)} allowed host(s)")
    else:
        logs.append("STAGE1: no domain filter — all hosts pass through")

    # 2) Parse each — tolerant of malformed entries.
    records: list[dict] = []
    parse_errors: list[dict] = []

    # 2a) Manifest-based transactions (preferred when present).
    for path in inf_paths:
        fname = os.path.basename(path)
        # Reference-filter pre-check: skip the body read entirely for
        # snapshots that nothing in Action.c points at.
        if referenced_files is not None and fname not in referenced_files:
            stub = _parse_one(path, allow_hosts=allow_hosts)
            stub["kept_body"]        = False
            stub["filtered_by_host"] = False
            stub["filtered_by_ref"]  = True
            stub["skip_reason"]      = "not referenced by any kept web_* call in Action.c"
            if isinstance(stub.get("response"), dict):
                stub["response"]["body"] = None
            records.append(stub)
            continue
        rec = _parse_one(path, allow_hosts=allow_hosts)
        if "error" in rec:
            parse_errors.append({"file": rec["source_file"], "error": rec["error"]})
        records.append(rec)

    # 2b) Manifestless transactions — synthesize the same record shape.
    #     Reference-filter is intentionally NOT applied here: Action.c
    #     in this VuGen variant doesn't carry ``Snapshot=t<N>.inf``
    #     tokens, so there's nothing to reference-match against. The
    #     downstream stages handle that fine.
    for txn_id, parent, parent_files in orphan_specs:
        rec = _parse_one_orphan(txn_id, parent, parent_files, allow_hosts=allow_hosts)
        if "error" in rec:
            parse_errors.append({"file": rec["source_file"], "error": rec["error"]})
        records.append(rec)

    # 2c) Thread per-snapshot timing into each record. The recorder
    #     writes a ``_timing.json`` sidecar in each data directory with
    #     {snapshot_id, started_ts_ms, duration_ms} for every kept HAR
    #     entry. Stage 3's concurrency detector reads those fields off
    #     the merged record to identify parallel-burst windows. The
    #     sidecar is OPTIONAL: legacy bundles or hand-uploaded scripts
    #     simply won't have it and the detector becomes a no-op for that
    #     recording — every other stage proceeds unchanged.
    timing_index: dict[str, dict] = {}
    for dirpath, _dirs, files in os.walk(SNAPSHOTS_DIR):
        if "_timing.json" not in files:
            continue
        try:
            with open(os.path.join(dirpath, "_timing.json"),
                      "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as exc:
            parse_errors.append({
                "file": os.path.join(dirpath, "_timing.json"),
                "error": f"timing sidecar parse failed: {exc}",
            })
            continue
        for row in doc.get("entries") or []:
            if not isinstance(row, dict):
                continue
            sid = row.get("snapshot_id")
            started = row.get("started_ts_ms")
            duration = row.get("duration_ms")
            if (isinstance(sid, str) and isinstance(started, (int, float))
                    and isinstance(duration, (int, float))):
                timing_index[sid] = {
                    "started_ts_ms": int(started),
                    "duration_ms":   int(duration),
                }
    if timing_index:
        for rec in records:
            sid = rec.get("snapshot_id")
            if isinstance(sid, str) and sid in timing_index:
                rec["timing"] = timing_index[sid]
        logs.append(
            f"STAGE1: threaded timing for {sum(1 for r in records if 'timing' in r)} "
            f"of {len(records)} snapshot(s) — concurrency detector will run"
        )
    else:
        logs.append(
            "STAGE1: no _timing.json sidecar(s) found — "
            "concurrency detector will skip this recording"
        )

    # 3) Sort by recording order so stage 3's "first prior producer" walk
    #    is honest. Ties broken by filename for determinism.
    records.sort(key=lambda r: (r.get("order", 10 ** 9), r.get("source_file", "")))

    # 4) Summarise — kept vs dropped, content-type histogram, host histogram.
    kept              = sum(1 for r in records if r.get("kept_body"))
    dropped_by_domain = sum(1 for r in records if r.get("filtered_by_host"))
    dropped_by_ref    = sum(1 for r in records if r.get("filtered_by_ref"))
    dropped = len(records) - kept - len(parse_errors)
    ct_histogram: dict[str, int] = {}
    host_histogram: dict[str, dict] = {}
    for r in records:
        ct = (
            (r.get("response", {}).get("content_type") or _NO_CT)
            .split(";", 1)[0].strip().lower()
            or _NO_CT
        )
        ct_histogram[ct] = ct_histogram.get(ct, 0) + 1
        host = (r.get("request", {}).get("host") or "").lower() or _NO_CT
        hh = host_histogram.setdefault(host, {"total": 0, "kept": 0, "filtered": 0})
        hh["total"] += 1
        if r.get("kept_body"):
            hh["kept"] += 1
        if r.get("filtered_by_host"):
            hh["filtered"] += 1

    # Count synthesized records so the UI can flag "no manifest" mode.
    synthesized_count = sum(1 for r in records if r.get("synthesized_manifest"))

    # 5) Persist merged JSON.
    merged = {
        "schema":                 SCHEMA_VERSION,
        "generated_at":           datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "snapshot_count":         len(records),
        "kept_body_count":        kept,
        "dropped_body_count":     dropped,
        "dropped_by_domain":      dropped_by_domain,
        "dropped_by_reference":   dropped_by_ref,
        "reference_filter_active": referenced_files is not None,
        "domain_filter_active":   allow_hosts is not None,
        "synthesized_manifest_count": synthesized_count,
        "parse_errors":           parse_errors,
        "content_type_histogram": dict(
            sorted(ct_histogram.items(), key=lambda kv: -kv[1])
        ),
        "host_histogram":         dict(
            sorted(host_histogram.items(), key=lambda kv: -kv[1]["total"])
        ),
        "snapshots":              records,
    }
    try:
        with open(SNAPSHOTS_MERGED_FILE, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2, ensure_ascii=False)
    except OSError as exc:
        return {
            "ok": False,
            "error": f"Failed to write snapshots_merged.json: {exc}",
            "details": {"logs": logs + [f"STAGE1: write failure {exc}"]},
        }

    by_domain_segment = (
        f", {dropped_by_domain:,} filtered by domain" if dropped_by_domain else ""
    )
    by_ref_segment = (
        f", {dropped_by_ref:,} not referenced by Action.c" if dropped_by_ref else ""
    )
    msg = (
        f"Preprocessed {len(records):,} recording(s); "
        f"kept {kept:,} response body(ies), dropped {dropped:,}"
        f"{by_domain_segment}{by_ref_segment}, "
        f"{len(parse_errors)} parse error(s)."
    )
    logs.append("STAGE1: " + msg)
    logs.append(
        "STAGE1: top content-types -> "
        + ", ".join(f"{k}={v}" for k, v in list(merged["content_type_histogram"].items())[:5])
    )

    # Preview from the first kept record so the UI summary can prove
    # bodies were decoded correctly.
    preview_record = next((r for r in records if r.get("kept_body")), None)
    preview = None
    if preview_record:
        body = preview_record["response"]["body"] or ""
        preview = {
            "snapshot_id":   preview_record["snapshot_id"],
            "url":           preview_record["request"]["url"],
            "method":        preview_record["request"]["method"],
            "status_code":   preview_record["response"]["status_code"],
            "content_type":  preview_record["response"]["content_type"],
            "body_size":     preview_record["response"]["body_size"],
            "body_excerpt":  body[:800] + ("\n…(truncated)" if len(body) > 800 else ""),
        }

    return {
        "ok":      True,
        "message": msg,
        "details": {
            "merged_path":            SNAPSHOTS_MERGED_FILE,
            "snapshot_count":         len(records),
            "kept_body_count":        kept,
            "dropped_body_count":     dropped,
            "dropped_by_domain":      dropped_by_domain,
            "dropped_by_reference":   dropped_by_ref,
            "reference_filter_active": referenced_files is not None,
            "domain_filter_active":   allow_hosts is not None,
            "parse_error_count":      len(parse_errors),
            "content_type_histogram": merged["content_type_histogram"],
            "host_histogram":         merged["host_histogram"],
            "preview":                preview,
            "warnings":               [f"{e['file']}: {e['error']}" for e in parse_errors[:5]],
            "logs":                   logs,
        },
    }
