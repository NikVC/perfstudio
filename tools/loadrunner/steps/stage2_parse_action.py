"""Stage 2 — Parse Action.c.

Tokenises every ``web_*`` call in the (filtered) Action.c into a structured
record so Stage 3 can reason about it without re-parsing C syntax.

We deliberately do NOT try to be a full C compiler: this is a domain-aware
walker that knows about VuGen's call shapes. Every record carries enough
context to do dependency analysis on:

  • the request URL & method,
  • the request headers (web_add_header + Content-Type/EncType inside the call),
  • the request body (web_submit_data ITEMDATA blocks, web_custom_request "Body=…"),
  • the snapshot reference,
  • the EXTRARES list (for sub-resource calls),
  • any existing correlations (``{paramName}`` substitutions),
  • adjacent web_reg_save_param[_json] calls that fire BEFORE this request.

Output: ``tools/loadrunner/workspace/parsed_action.json`` of the shape::

    {
      "schema": 1,
      "generated_at": "...",
      "source_file": "Action.filtered.c",
      "request_count": 12,
      "requests": [
        {
          "index": 0,
          "step_name": "home",
          "fn": "web_url",
          "url": "https://api.example.com/v1/home",
          "host": "api.example.com",
          "path": "/v1/home",
          "method": "GET",
          "headers": {"Accept": "...", ...},
          "body": "...",
          "body_kind": "json" | "form" | "raw" | null,
          "snapshot": "t1.inf",
          "snap_token": "1",
          "extrares": ["https://...", ...],
          "existing_params": ["token", "csrf"],
          "preceding_saves": [
            {"fn":"web_reg_save_param_json", "name":"csrf", "args":{"LB":"...","RB":"..."}}
          ],
          "raw_span": [start, end]
        },
        ...
      ],
      "preceding_saves_total": 4,
      "header_calls": 3
    }
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from datetime import datetime, timezone

from ..shared import (
    PARSED_ACTION_FILE,
    effective_action_file,
    ensure_lr_dirs,
)

SCHEMA_VERSION = 1

# Reuse the bracket walker from the filter stage so we maintain one source
# of truth for "what's a web_* call span". Import lazily to keep stage2
# independently runnable from the CLI.
from .stage0_5_filter_hosts import _find_web_call_spans  # noqa: E402

# Step name regex — first positional string literal after the open paren.
# Safe because the step name never contains embedded quotes.
_STEP_NAME_RE  = re.compile(r'web_(?:url|custom_request|submit_data)\s*\(\s*"([^"]*)"')
_HEADER_RE     = re.compile(
    r'web_add_(?:auto_)?header\s*\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)\s*;',
    re.IGNORECASE,
)
# web_reg_save_param[_ex] / web_reg_save_param_json — appears BEFORE the
# request whose response should be saved from.
_REG_SAVE_OPEN_RE = re.compile(
    r"\b(web_reg_save_param(?:_json|_ex|_xpath|_regexp)?)\s*\(",
    re.IGNORECASE,
)
# Detect {varName} substitutions in URL / body. Match identifiers only —
# JSON braces around literal data don't qualify (they have spaces / colons).
_PARAM_SUB_RE  = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _strip_quotes(s: str) -> str:
    return (s or "").strip().strip('"')


_KV_NAME_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_-]*)\s*=")


def _iter_c_string_literals(span_text: str):
    """Yield ``(start, end, decoded_value)`` for every C string literal in
    ``span_text``. Honours ``\\"`` escapes so a literal like
    ``"Body={\\"token\\":\\"abc\\"}"`` is yielded ONCE with its full
    decoded payload, not split into pieces by the inner quotes."""
    n = len(span_text)
    i = 0
    while i < n:
        if span_text[i] != '"':
            i += 1
            continue
        start = i
        i += 1
        chars: list[str] = []
        while i < n and span_text[i] != '"':
            if span_text[i] == "\\" and i + 1 < n:
                nxt = span_text[i + 1]
                # Standard C escapes we care about.
                chars.append({
                    "n": "\n", "t": "\t", "r": "\r",
                    '"': '"', "\\": "\\",
                }.get(nxt, span_text[i:i + 2]))
                i += 2
            else:
                chars.append(span_text[i])
                i += 1
        end = i
        i += 1  # consume closing quote (or pass over a stray EOF)
        yield start, end, "".join(chars)


def _extract_kv_pairs(span_text: str) -> list[tuple[str, str]]:
    """Pull ``"Name=Value"`` literal pairs out of a web_* span. Returns
    them in source order — order matters for VuGen (LAST sentinel, ITEMDATA
    boundaries). Honours ``\\"`` escapes inside string literals (critical
    for ``"Body={\\"token\\":\\"...\\"}"`` JSON payloads).

    C-string-literal concatenation
    ------------------------------
    The C language joins adjacent string literals separated only by
    whitespace. VuGen exploits this when generating long bodies — a
    single ``Body=`` value gets split across many lines so no single
    line exceeds VuGen's preferred wrap width::

        "Body={\\"a\\":\\"foo\\","
        "\\"b\\":\\"bar\\","
        "\\"c\\":\\"baz\\"}",

    All three literals together form ONE logical kv-pair. The previous
    implementation walked literals one at a time and only kept the
    first-matching ``Name=Value`` line, silently truncating bodies
    after the first wrap (BlueMarble cart payloads ~7 KiB lost ~95% of
    their content). We now buffer adjacent continuation literals and
    flush on a comma boundary (the actual argument separator in the
    C function call) or end-of-span."""
    out: list[tuple[str, str]] = []
    last_end: int | None = None
    cur_decoded: list[str] = []
    cur_started_at: int = 0

    def _flush() -> None:
        if not cur_decoded:
            return
        joined = "".join(cur_decoded)
        m = _KV_NAME_RE.match(joined)
        if m:
            out.append((m.group(1), joined[m.end():]))
        cur_decoded.clear()

    for s, e, decoded in _iter_c_string_literals(span_text):
        if last_end is None:
            cur_decoded.append(decoded)
            cur_started_at = s
            last_end = e + 1
            continue
        # Gap text between the previous literal's closing quote (last_end)
        # and this literal's opening quote (s). C concatenation kicks in
        # when this gap contains ONLY whitespace — any comma means the
        # previous literal was a complete function-call argument.
        gap = span_text[last_end:s]
        if "," in gap or ")" in gap:
            _flush()
            cur_decoded.append(decoded)
            cur_started_at = s
        else:
            # Adjacent literal: append to the current accumulator. This
            # is the path that recovers BlueMarble-style long bodies.
            cur_decoded.append(decoded)
        last_end = e + 1
    _flush()
    return out


def _parse_extrares(kv_pairs: list[tuple[str, str]]) -> list[str]:
    """``EXTRARES`` sub-resource URLs sit between ``EXTRARES`` and ``LAST``
    in the kv list. We slice the window and return absolute URLs only."""
    urls: list[str] = []
    in_extrares = False
    for k, v in kv_pairs:
        if k.upper() == "EXTRARES":
            in_extrares = True
            continue
        if k.upper() == "LAST":
            break
        if in_extrares and k.upper() == "URL":
            urls.append(v)
    return urls


def _parse_body_form(kv_pairs: list[tuple[str, str]]) -> dict | None:
    """``web_submit_data`` carries form fields as
       ``ITEMDATA, "Name=foo", "Value=bar", ENDITEM, ...``
    We collect them into ``{name: value}``. Returns None if no ITEMDATA
    fence was found."""
    fields: dict[str, str] = {}
    item: dict[str, str] = {}
    in_item = False
    for k, v in kv_pairs:
        if k.upper() == "ITEMDATA":
            in_item = True
            item = {}
            continue
        if k.upper() == "ENDITEM":
            if in_item and "Name" in item:
                fields[item["Name"]] = item.get("Value", "")
            in_item = False
            continue
        if in_item:
            item[k] = v
    return fields if fields else None


def _find_reg_save_spans(text: str) -> list[dict]:
    """Find every ``web_reg_save_param*(...)`` call. Same bracket-walker
    pattern as web_* — we extract the saved variable name and a small kv
    map of its options so Stage 3 can decide whether a candidate is
    already covered by an existing save.
    """
    spans: list[dict] = []
    n = len(text)
    i = 0
    while i < n:
        m = _REG_SAVE_OPEN_RE.search(text, i)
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
                    # First positional string-literal arg is the variable
                    # name. Subsequent KV pairs (LB=, RB=, RegExp=, …) are
                    # captured into ``args``.
                    name_match = re.search(r'\(\s*"([^"]+)"', span_text)
                    name = name_match.group(1) if name_match else ""
                    args = {k: v for k, v in _extract_kv_pairs(span_text)}
                    # Strip the variable name itself out of args if it
                    # somehow landed there.
                    args.pop(name, None)
                    spans.append({
                        "start": m.start(),
                        "end":   j,
                        "fn":    fn,
                        "name":  name,
                        "args":  args,
                    })
                    break
            j += 1
        if depth != 0:
            break
        i = j + 1
    return spans


def _classify_body(headers: dict, body_text: str) -> tuple[str | None, dict | None]:
    """Return ``(body_kind, decoded)``. ``decoded`` is the parsed JSON dict
    when ``body_kind == 'json'`` and the body is short enough to parse;
    otherwise it's None. ``body_kind`` is one of ``json|form|raw|None``.

    Detection priority:
      1. Content-Type header (application/json, text/json, anything ending
         in ``+json`` like ``application/vnd.api+json`` or
         ``application/hal+json``).
      2. Duck-typed JSON: body trims to ``{...}`` or ``[...]`` and
         ``json.loads`` succeeds. Catches the very common case where the
         recording captured a JSON request without setting the
         Content-Type header (or set it to ``text/plain`` /
         ``application/octet-stream``). Stage 3's body-walker depends on
         ``body_json`` being populated; without this fallback every JSON
         value inside the request is invisible to the correlator and
         shows up as a missed dynamic ID.
      3. application/x-www-form-urlencoded → form (Stage 3 has its own
         form-parsing path).
      4. Anything else → raw.
    """
    if not body_text:
        return None, None
    ct = ""
    for k, v in headers.items():
        if k.lower() == "content-type":
            ct = (v or "").split(";", 1)[0].strip().lower()
            break
    # ── 1. Explicit JSON Content-Type ──────────────────────────────
    if ct in ("application/json", "text/json") or ct.endswith("+json"):
        try:
            return "json", json.loads(body_text)
        except Exception:
            return "json", None
    # ── 2. Duck-typed JSON detection ───────────────────────────────
    # Cheap shape sniff before we attempt json.loads on a potentially
    # large body: must trim to ``{...}`` or ``[...]``. Length cap keeps
    # us from spending CPU on multi-megabyte non-JSON bodies (uploads,
    # binary blobs masquerading as text). 4 MiB is generous — typical
    # API request bodies are well under 256 KiB.
    if body_text and len(body_text) <= 4 * 1024 * 1024:
        stripped = body_text.lstrip()
        if stripped and stripped[0] in "{[":
            try:
                return "json", json.loads(body_text)
            except Exception:
                # Genuinely malformed JSON shape — fall through to raw
                # so Stage 3's form/raw path still gets a crack at it.
                pass
    # ── 3. URL-encoded form ────────────────────────────────────────
    if ct in ("application/x-www-form-urlencoded",):
        return "form", None
    # ── 4. Default ─────────────────────────────────────────────────
    return "raw", None


def _parse_one_request(
    text: str,
    span: dict,
    pending_saves: list[dict],
    auto_headers: dict,
    pre_headers: list[tuple[str, str]],
    idx: int,
) -> dict:
    """Turn one bracket-walker span into a fully-populated record."""
    span_text = text[span["start"]: span["end"] + 1]
    name_m = _STEP_NAME_RE.search(span_text)
    step_name = name_m.group(1) if name_m else ""

    kv = _extract_kv_pairs(span_text)
    kv_map: dict[str, str] = {}
    for k, v in kv:
        # KEEP first occurrence — duplicates inside a single call (rare) are
        # usually for ITEMDATA repeats, not actual header overrides.
        kv_map.setdefault(k, v)

    url = kv_map.get("URL", "")
    method = (kv_map.get("Method") or
              ("POST" if span["fn"] == "web_submit_data" else "GET")).upper()
    if span["fn"] == "web_custom_request" and kv_map.get("Method"):
        method = kv_map["Method"].upper()

    # Headers
    headers: dict[str, str] = {}
    headers.update(auto_headers)
    for hk, hv in pre_headers:
        headers[hk] = hv
    if "EncType" in kv_map and span["fn"] in ("web_submit_data", "web_custom_request"):
        headers.setdefault("Content-Type", kv_map["EncType"])
    if "RecContentType" in kv_map:
        headers.setdefault("Accept", kv_map["RecContentType"])

    # Body
    body_text = None
    if span["fn"] == "web_custom_request":
        body_text = kv_map.get("Body")
    elif span["fn"] == "web_submit_data":
        form = _parse_body_form(kv_map.items() if isinstance(kv_map, dict) else kv)
        if form:
            body_text = urllib.parse.urlencode(form)
    body_kind, body_json = _classify_body(headers, body_text or "")

    # Existing correlations: {paramName} substitutions inside URL / headers /
    # body. We dedup and store the names — Stage 3 uses this to skip
    # candidates that are already covered.
    existing: set[str] = set()
    for hay in [url, body_text or ""] + list(headers.values()):
        for m in _PARAM_SUB_RE.finditer(hay or ""):
            existing.add(m.group(1))

    try:
        parsed_url = urllib.parse.urlparse(url) if url else None
        host = (parsed_url.hostname or "").lower() if parsed_url else ""
        path = parsed_url.path if parsed_url else ""
        query = parsed_url.query if parsed_url else ""
    except Exception:
        host = path = query = ""

    return {
        "index":             idx,
        "step_name":         step_name,
        "fn":                span["fn"],
        "url":               url,
        "host":              host,
        "path":              path,
        "query":             query,
        "method":            method,
        "headers":           dict(headers),
        "body":              body_text,
        "body_kind":         body_kind,
        "body_json":         body_json,
        "snapshot":          span.get("snapshot", "") or "",
        "snap_token":        span.get("snap_token", "") or "",
        "extrares":          _parse_extrares(kv),
        "existing_params":   sorted(existing),
        "preceding_saves":   pending_saves,
        "raw_span":          [span["start"], span["end"]],
    }


def run() -> dict:
    """Tokenise the effective Action.c into ``parsed_action.json``."""
    ensure_lr_dirs()
    action_path = effective_action_file()
    if not os.path.exists(action_path):
        return {
            "ok": False,
            "error": "Action.c is missing (have you uploaded it?).",
            "details": {"logs": ["STAGE2: action file not found"]},
        }
    with open(action_path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    logs: list[str] = [f"STAGE2: parsing {os.path.basename(action_path)}"]

    # 1) Find every web_* span (re-using the filter-stage walker).
    web_spans  = _find_web_call_spans(text)
    save_spans = _find_reg_save_spans(text)
    logs.append(f"STAGE2: found {len(web_spans)} web_* call(s), "
                f"{len(save_spans)} web_reg_save_param(*) call(s)")

    # 2) Collect ``web_add_(auto_)?header`` calls that fire BEFORE the
    #    first web_* call → "auto-headers" applied to every subsequent
    #    request. Headers between two requests apply ONLY to the next one.
    header_iter = list(_HEADER_RE.finditer(text))
    auto_headers: dict[str, str] = {}
    pre_headers_by_request: dict[int, list[tuple[str, str]]] = {}
    last_request_end = -1
    web_starts = [s["start"] for s in web_spans]
    for hm in header_iter:
        h_pos = hm.start()
        # Auto-headers = ones placed BEFORE the first request.
        if web_starts and h_pos < web_starts[0]:
            auto_headers[hm.group(1)] = hm.group(2)
            continue
        # Otherwise: assign to the next request to come.
        for idx, s in enumerate(web_spans):
            if h_pos < s["start"] and (idx == 0 or h_pos > web_spans[idx - 1]["end"]):
                pre_headers_by_request.setdefault(idx, []).append(
                    (hm.group(1), hm.group(2))
                )
                last_request_end = s["end"]
                break

    # 3) Map web_reg_save_param spans to the NEXT web_* request (VuGen's
    #    behaviour: the save fires on the response of whatever request
    #    runs immediately after).
    saves_by_request: dict[int, list[dict]] = {}
    for sv in save_spans:
        for idx, ws in enumerate(web_spans):
            if sv["start"] < ws["start"]:
                # Only attach if the save sits between the previous request
                # and this one (don't double-attach).
                prev_end = web_spans[idx - 1]["end"] if idx > 0 else -1
                if sv["start"] > prev_end:
                    saves_by_request.setdefault(idx, []).append({
                        "fn":   sv["fn"],
                        "name": sv["name"],
                        "args": sv["args"],
                    })
                break

    # 4) Build the requests list.
    requests: list[dict] = []
    for i, span in enumerate(web_spans):
        rec = _parse_one_request(
            text, span,
            pending_saves=saves_by_request.get(i, []),
            auto_headers=auto_headers,
            pre_headers=pre_headers_by_request.get(i, []),
            idx=i,
        )
        requests.append(rec)

    # 5) Persist.
    payload = {
        "schema":                SCHEMA_VERSION,
        "generated_at":          datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_file":           os.path.basename(action_path),
        "request_count":         len(requests),
        "preceding_saves_total": sum(len(v) for v in saves_by_request.values()),
        "auto_headers":          auto_headers,
        "requests":              requests,
    }
    with open(PARSED_ACTION_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    method_hist: dict[str, int] = {}
    for r in requests:
        method_hist[r["method"]] = method_hist.get(r["method"], 0) + 1
    logs.append("STAGE2: methods -> " + ", ".join(f"{k}={v}" for k, v in method_hist.items()))

    msg = (
        f"Parsed {len(requests):,} request(s); "
        f"{payload['preceding_saves_total']} existing web_reg_save_param(*) call(s); "
        f"{len(auto_headers)} auto-header(s)."
    )
    return {
        "ok":      True,
        "message": msg,
        "details": {
            "request_count":          len(requests),
            "preceding_saves_total":  payload["preceding_saves_total"],
            "auto_header_count":      len(auto_headers),
            "method_histogram":       method_hist,
            "logs":                   logs,
            "source_file":            payload["source_file"],
        },
    }
