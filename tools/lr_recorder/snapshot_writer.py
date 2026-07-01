"""VuGen snapshot writer — turns HAR entries into the on-disk layout
VuGen + our LoadRunner correlator both expect.

For each spec returned by :func:`har_to_specs.har_to_specs`, this
module writes five companion files into the script's ``data/``
folder::

    data/
      t1.inf                       INI manifest, referenced by Action.c
      t1_RequestHeader.txt         raw HTTP/1.1 request headers
      t1_RequestBody.txt           raw request body (skipped if absent)
      t1_ResponseHeader.txt        raw HTTP/1.1 response headers
      t1.<ext>                     response body, extension by Content-Type

The Action.c is patched to carry ``"Snapshot=t1.inf"`` per step (handled
in :mod:`loadrunner_api_builder.builder`).

Format reference
----------------
Real VuGen ``.inf`` files look like this (from a recorded production
script — same layout the correlator's allowlist accepts)::

    [t300]
    FileName1=t300.json
    URL1=https://www.example.com/.../removeCartItem?salesChannel=selfService
    Total=1
    RequestHeaderFile=t300_RequestHeader.txt
    RequestBodyFile=t300_RequestBody.txt
    ResponseHeaderFile=t300_ResponseHeader.txt
    ContentType=application/json
    SnapshotXmlFile=snapshot_202.xml
    [ProtocolInfo]
    ProtocolId=QTWeb

Design choices
--------------
* We **never** drop or correlate values here — that's the correlation
  tool's job. This writer is a faithful transcriber.
* Response bodies are capped at ``_MAX_BODY_BYTES`` (10 MB by default)
  to keep the snapshots zip a sensible size. Bigger bodies are
  truncated with a `(truncated)` marker — the correlator's scanners
  still find tokens in the leading portion.
* Filenames use a 1-based index that matches the order specs were
  emitted. The Action.c step at position N gets ``Snapshot=t<N>.inf``.
"""

from __future__ import annotations

import base64
import json
import os
import re
from urllib.parse import urlparse


# Sidecar filename emitted alongside the per-snapshot ``t<N>.*`` bundle.
# Holds {snapshot_id, started_ts_ms, duration_ms} for every kept entry so
# Stage 1 can thread timing into snapshots_merged.json — which Stage 3's
# concurrency detector then uses to identify parallel-burst windows
# (web_concurrent_start/end candidates). Underscore-prefixed so the
# directory walkers in stage1_preprocess_snapshots.py don't accidentally
# treat it as a t<N>.inf manifest.
_TIMING_SIDECAR_FILENAME = "_timing.json"
_TIMING_SCHEMA_VERSION = 1


def _har_started_ms(entry: dict) -> int | None:
    """Parse a HAR entry's ``startedDateTime`` into Unix epoch
    milliseconds. Returns ``None`` for missing or malformed timestamps —
    the concurrency detector silently skips entries without timing.
    """
    ts = (entry.get("startedDateTime") or "").strip()
    if not ts:
        return None
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(ts).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def _har_duration_ms(entry: dict) -> int | None:
    """HAR ``time`` is the total wall-clock duration in milliseconds (incl.
    DNS, connect, send, wait, receive). Falls back to ``None`` when the
    field is missing or non-numeric (which is rare — Playwright/Chrome
    always populate it, but we don't want to crash on a third-party HAR)."""
    t = entry.get("time")
    if t is None:
        return None
    try:
        return max(0, int(round(float(t))))
    except (TypeError, ValueError):
        return None


# Cap individual response bodies — important for SPA dashboards where a
# single GraphQL response can be 8+ MB of JSON. The correlator only
# scans the beginning anyway.
_MAX_BODY_BYTES = 10 * 1024 * 1024

# Map MIME → file extension used for the response body. The correlator
# pre-filter only KEEPS extensions in {json, txt, xml, ndjson}; bodies
# with other extensions get dropped at snapshot upload. We surface that
# fact in summary() so users aren't surprised.
_MIME_EXT_TABLE = (
    ("application/json",          "json"),
    ("application/x-ndjson",      "ndjson"),
    ("application/ld+json",       "json"),
    ("text/json",                 "json"),
    ("application/xml",           "xml"),
    ("text/xml",                  "xml"),
    ("application/soap+xml",      "xml"),
    ("text/html",                 "txt"),    # write as .txt so the correlator scans it
    ("application/x-www-form-urlencoded", "txt"),
    ("text/plain",                "txt"),
    ("text/csv",                  "txt"),
)

# A short, safe filename character set for the optional descriptive
# segment ``t<N>_<descriptive>.<ext>``. We don't add a descriptor here
# (we use the bare ``t<N>.<ext>`` form) because it's simpler and the
# correlator's name regex accepts both.
_SANITISE_RE = re.compile(r"[^A-Za-z0-9_]+")


# ── HTTP serialisation helpers ────────────────────────────────────────────

def _headers_to_raw(method_line: str, headers: list[dict]) -> str:
    """Render a HAR ``headers`` list as the raw HTTP/1.1 header block
    VuGen's t<N>_*Header.txt files contain. Method line is the first
    line ("GET /path HTTP/1.1" or "HTTP/1.1 200 OK")."""
    lines = [method_line]
    for h in headers or []:
        name  = (h.get("name") or "").strip()
        value = (h.get("value") or "")
        if not name or name.startswith(":"):
            # Skip HTTP/2 pseudo-headers ("Header :method/:path/..." —
            # the method line we already wrote covers them).
            continue
        lines.append(f"{name}: {value}")
    return "\r\n".join(lines) + "\r\n\r\n"


def _request_line(req: dict) -> str:
    """Compose ``GET /path?qs HTTP/1.1``. We use the URL's path+query —
    HAR doesn't separately store the request-line, but reconstructing
    it from the URL is canonical."""
    method = (req.get("method") or "GET").upper()
    url    = req.get("url") or ""
    try:
        p = urlparse(url)
    except Exception:
        p = None
    if p is None:
        return f"{method} / HTTP/1.1"
    path_part = p.path or "/"
    if p.query:
        path_part = f"{path_part}?{p.query}"
    version  = req.get("httpVersion") or "HTTP/1.1"
    return f"{method} {path_part} {version}"


def _response_line(resp: dict) -> str:
    """Compose ``HTTP/1.1 200 OK`` style status line."""
    version = resp.get("httpVersion") or "HTTP/1.1"
    status  = resp.get("status") or 0
    text    = resp.get("statusText") or ""
    return f"{version} {status} {text}".rstrip()


# ── Body decoding ────────────────────────────────────────────────────────

def _decode_body(content: dict) -> tuple[bytes, str, bool]:
    """Return ``(body_bytes, mime, truncated)`` for a HAR ``content``
    block. ``mime`` is normalised to lowercase, with charset stripped.
    Handles Playwright's base64 encoding for binary responses."""
    text = content.get("text") or ""
    enc  = (content.get("encoding") or "").lower()
    mime = ((content.get("mimeType") or "").split(";")[0]).strip().lower()
    if not text:
        return b"", mime, False
    if enc == "base64":
        try:
            data = base64.b64decode(text, validate=False)
        except Exception:
            # Fall back to raw — better to write something than nothing.
            data = text.encode("utf-8", errors="replace")
    else:
        data = text.encode("utf-8", errors="replace")
    truncated = False
    if len(data) > _MAX_BODY_BYTES:
        data = data[:_MAX_BODY_BYTES]
        truncated = True
    return data, mime, truncated


def _ext_for_mime(mime: str) -> str:
    """Pick the body-file extension. Unknown / empty MIME ➜ ``.txt``
    (the correlator's allowlist accepts .txt for any content)."""
    for prefix, ext in _MIME_EXT_TABLE:
        if mime == prefix:
            return ext
    # Fuzzier match: anything that contains 'json' / 'xml' / 'ndjson'.
    if "json"   in mime: return "json"
    if "ndjson" in mime: return "ndjson"
    if "xml"    in mime: return "xml"
    return "txt"


# ── Public API ───────────────────────────────────────────────────────────

def write_snapshots(har_doc: dict, *,
                    data_dir: str,
                    ignore_static: bool = True) -> dict:
    """Walk the HAR, write one snapshot bundle per non-static entry.

    Parameters
    ----------
    har_doc : dict
        Parsed HAR document.
    data_dir : str
        Where to drop the ``t<N>.*`` files. Created if missing; existing
        files are overwritten.
    ignore_static : bool
        Mirrors :func:`har_to_specs.har_to_specs` so the spec indices
        and snapshot indices align 1-for-1.

    Returns
    -------
    dict ``{ok, written, ids, by_ext, total_bytes, truncated, error?}``

        * ``ids`` is the list of snapshot identifiers (``"t1"``,
          ``"t2"`` …) in the same order as the surviving specs — pass
          this list straight into ``build_action_c({"requests": [{...,
          "snapshot": ids[i]} for i, spec in enumerate(specs)]})``.
        * ``by_ext`` is a tiny histogram for the UI.
        * ``truncated`` counts how many response bodies hit the size
          cap.
    """
    # Deferred to avoid the package-level dependency cycle and to keep
    # this module unit-testable in isolation.
    from .har_to_specs import (                                # noqa: F401
        _is_static, _MIME_TO_PAYLOAD_KIND, _NON_LOAD_METHODS,
    )

    os.makedirs(data_dir, exist_ok=True)
    entries = (((har_doc or {}).get("log") or {}).get("entries")) or []

    counters = {"written": 0, "bytes": 0, "truncated": 0}
    ids: list[str] = []
    by_ext: dict[str, int] = {}
    errors: list[str] = []
    timing_entries: list[dict] = []

    # Counter for stable numbering. Must match ``har_to_specs.har_to_specs``
    # filtering EXACTLY (including the websocket skip, the
    # ``_is_static`` predicate, AND the ``_NON_LOAD_METHODS`` filter)
    # otherwise the snapshot IDs and the Action.c step numbers will
    # drift apart — and the script will reference t<N>.inf manifests
    # for the wrong request.
    next_idx = 1

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        req  = entry.get("request")  or {}
        url  = (req.get("url")  or "").strip()
        method = (req.get("method") or "GET").upper()
        if not url:
            continue
        if url.lower().startswith(("ws://", "wss://")):
            continue
        if ignore_static and _is_static(entry):
            continue
        # Same drop-list as har_to_specs.har_to_specs — OPTIONS preflights
        # and HEAD probes don't become Action.c steps, so they don't get
        # their own snapshot bundles either.
        if method in _NON_LOAD_METHODS:
            continue

        snap_id = f"t{next_idx}"
        next_idx += 1

        try:
            _write_one(entry, data_dir, snap_id, by_ext, counters)
        except Exception as exc:
            errors.append(f"{snap_id}: {exc}")
            continue
        ids.append(snap_id)

        # Capture timing for the concurrency detector. Best-effort: a
        # missing timestamp on a given entry just means that one snapshot
        # won't participate in concurrency analysis — everything else
        # proceeds normally.
        started_ms = _har_started_ms(entry)
        duration_ms = _har_duration_ms(entry)
        if started_ms is not None and duration_ms is not None:
            timing_entries.append({
                "snapshot_id":   snap_id,
                "started_ts_ms": started_ms,
                "duration_ms":   duration_ms,
            })

    # Emit the timing sidecar alongside the t<N>.* files. We tolerate
    # write failures here because the concurrency detector is opportunistic;
    # losing the sidecar means the detector silently skips this recording.
    if timing_entries:
        try:
            with open(os.path.join(data_dir, _TIMING_SIDECAR_FILENAME),
                      "w", encoding="utf-8") as fh:
                json.dump({
                    "schema":  _TIMING_SCHEMA_VERSION,
                    "entries": timing_entries,
                }, fh, indent=2, ensure_ascii=False)
        except OSError as exc:
            errors.append(f"timing sidecar: {exc}")

    return {
        "ok":             not errors,
        "written":        counters["written"],
        "ids":            ids,
        "by_ext":         by_ext,
        "total_bytes":    counters["bytes"],
        "truncated":      counters["truncated"],
        "data_dir":       data_dir,
        "errors":         errors,
    }


# ── Per-entry writer ─────────────────────────────────────────────────────

_TRUNCATED_MARKER = b"\r\n[...truncated by recorder at %d bytes...]\r\n"


def _write_one(entry: dict, data_dir: str, snap_id: str,
               by_ext: dict, counters: dict) -> None:
    """Write the 4-or-5-file bundle for one HAR entry. Mutates
    ``by_ext`` (extension histogram) and ``counters`` (running totals)
    in place — callers don't need return values for those."""
    req  = entry.get("request")  or {}
    resp = entry.get("response") or {}
    headers_req  = req.get("headers")  or []
    headers_resp = resp.get("headers") or []
    post = req.get("postData") or {}

    def _persist(name: str, data: bytes | str, *,
                 binary: bool, line_sep: str = "") -> None:
        path = os.path.join(data_dir, name)
        if binary:
            with open(path, "wb") as fh:
                fh.write(data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8"))
        else:
            with open(path, "w", encoding="utf-8",
                      newline=line_sep) as fh:
                fh.write(data)
        counters["written"] += 1
        try:
            counters["bytes"] += os.path.getsize(path)
        except OSError:
            pass

    # 1) Response body — pick extension first because the .inf has to
    #    reference it.
    body_bytes, resp_mime, truncated = _decode_body(resp.get("content") or {})
    ext = _ext_for_mime(resp_mime)
    by_ext[ext] = by_ext.get(ext, 0) + 1
    body_name = f"{snap_id}.{ext}"
    final_body = body_bytes
    if truncated:
        final_body = body_bytes + (_TRUNCATED_MARKER % _MAX_BODY_BYTES)
        counters["truncated"] += 1
    _persist(body_name, final_body, binary=True)

    # 2) Request header file (always).
    req_hdr_name = f"{snap_id}_RequestHeader.txt"
    _persist(req_hdr_name, _headers_to_raw(_request_line(req), headers_req),
             binary=False)

    # 3) Request body file (only if there is one). VuGen represents
    #    "no request body" as ``RequestBodyFile=NONE`` in the .inf
    #    rather than an empty file.
    req_body_name = "NONE"
    body_text = post.get("text") or ""
    if not body_text and post.get("params"):
        from urllib.parse import urlencode
        body_text = urlencode([(p.get("name", ""), p.get("value", ""))
                               for p in post["params"]])
    if body_text:
        req_body_name = f"{snap_id}_RequestBody.txt"
        _persist(req_body_name, body_text, binary=False)

    # 4) Response header file.
    resp_hdr_name = f"{snap_id}_ResponseHeader.txt"
    _persist(resp_hdr_name,
             _headers_to_raw(_response_line(resp), headers_resp),
             binary=False)

    # 5) The .inf manifest. Hand-rolled (not via configparser) because
    #    VuGen is picky about case + line endings and configparser
    #    lowercases keys.
    url = req.get("url") or ""
    inf_lines = [
        f"[{snap_id}]",
        f"FileName1={body_name}",
        f"URL1={url}",
        "Total=1",
        f"RequestHeaderFile={req_hdr_name}",
        f"RequestBodyFile={req_body_name}",
        f"ResponseHeaderFile={resp_hdr_name}",
        f"ContentType={resp_mime or 'text/plain'}",
        # Legacy field — VuGen and the correlator look for it but neither
        # actually open the file. Reference a sentinel name so old .inf
        # parsers don't choke on a missing key.
        f"SnapshotXmlFile=snapshot_{snap_id[1:]}.xml",
        "[ProtocolInfo]",
        "ProtocolId=QTWeb",
        "",
    ]
    _persist(f"{snap_id}.inf", "\n".join(inf_lines),
             binary=False, line_sep="\r\n")
