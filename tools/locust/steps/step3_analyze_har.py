"""
step3_analyze_har.py  —  Performance-engineer-grade HAR analyzer

Produces TWO artefacts:
  workspace/candidates.json  — dynamic correlations
  workspace/parameters.json  — user-input parameters

Correlation rules:
  RULE 1 — Correlate only at the FIRST generation point
  RULE 2 — Only correlate values actually consumed in a later request
  RULE 3 — Skip values present in the first request (static config)
  RULE 4 — always_send headers (Pattern C) capture after EVERY response
  RULE 5 — Numeric IDs (int) are captured ONLY when the key suggests an ID
           (TOKEN_KEYWORDS match) AND the value is large enough to be meaningful
           (abs >= NUMERIC_MIN_ID). This prevents false-positives on prices,
           quantities, status codes, percentages, etc.

Parameter detection:
  ANY primitive value in a POST/PUT/PATCH body that is:
  • NOT already being correlated
  • NOT an empty string
  • NOT a boolean false/0 with no semantic meaning
  is a parameter candidate.
  The user decides in the UI which ones to actually use.
  Better to show too many than miss username/password.

Naming convention (consistent with step4 output):
  Correlations: c_<safe_var>   (c_ = captured from response, dynamic)
  Parameters:   p_<safe_var>   (p_ = parameterised, from CSV)
"""

import hashlib
import json
import os
import re
from urllib.parse import parse_qsl, urlparse, unquote

from ..shared import (
    CANDIDATES_FILE,
    PARAMETERS_FILE,
    ensure_step_dirs,
    sanitize_var_name,
    save_json,
)

# ── Tunables ──────────────────────────────────────────────────────────────────
MIN_LEN          = 6     # min length for a STRING value to be considered dynamic
NUMERIC_MIN_ID   = 1000  # min absolute value for an INT to be considered an ID
                         # (filters out status=200, qty=1, page=0, percentage=50, etc.)

TOKEN_KEYWORDS = re.compile(
    r"(token|session|auth|csrf|nonce|id|key|cart|order|transaction|config|offering)",
    re.IGNORECASE,
)

STATIC_HEADERS = frozenset({
    "content-type","content-length","content-encoding","accept",
    "accept-encoding","accept-language","cache-control","pragma",
    "expires","vary","date","server","strict-transport-security",
    "x-frame-options","x-xss-protection","access-control-allow-origin",
    "access-control-allow-credentials","access-control-allow-methods",
    "access-control-allow-headers","access-control-expose-headers",
    "x-oneagent-js-injection","content-security-policy","server-timing",
    "timing-allow-origin","x-hp-cam-color","isfutcustomer","x-total-count",
    "transfer-encoding","connection","keep-alive",
})

# ── Helpers ───────────────────────────────────────────────────────────────────

def _req_label(entry):
    req = entry.get("request", {})
    path = urlparse(req.get("url", "")).path or "/"
    segments = [s for s in path.split("/") if s]
    last = segments[-1] if segments else "root"
    return f"{req.get('method','?')} /{last}"


def _looks_dynamic(key, value):
    # Booleans pass isinstance(int) checks in Python — explicitly reject them.
    if isinstance(value, bool):
        return False

    # Numeric IDs: require BOTH a TOKEN_KEYWORDS-matching key AND a large absolute
    # value. This is intentionally conservative to avoid capturing prices,
    # quantities, status codes, pagination, percentages, etc.
    if isinstance(value, (int, float)):
        if isinstance(value, float):
            # Only treat whole-number floats (e.g. 1.0) as potential IDs;
            # fractional values are almost always prices/measurements.
            if value != int(value):
                return False
        if not TOKEN_KEYWORDS.search(key):
            return False
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            return False
        return abs(ivalue) >= NUMERIC_MIN_ID

    if not isinstance(value, str):
        return False
    v = value.strip()
    if len(v) < MIN_LEN:
        return False
    if TOKEN_KEYWORDS.search(key):
        return True
    return bool(re.match(r"^[A-Za-z0-9\-_.=+/:@]+$", v))


def _extract_json_values(obj, prefix=""):
    """
    Walk a parsed JSON response and emit (json_path, str_value) pairs for each
    leaf that looks dynamic. Numeric leaves are stringified for downstream
    substring matching against URLs / bodies / headers — but the runtime
    extractor preserves the original JSON type, so type is preserved when the
    value is later re-injected into a payload.
    """
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(_extract_json_values(v, f"{prefix}.{k}" if prefix else k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found.extend(_extract_json_values(v, f"{prefix}[{i}]"))
    else:
        leaf = prefix.split(".")[-1].split("[")[0]
        if _looks_dynamic(leaf, obj):
            # Stringify so it can be matched as a substring in URLs/bodies/headers.
            # Numeric type is restored at runtime by _extract_json_at_path because
            # the generated script extracts via response.json() (typed) rather than
            # text scraping.
            found.append((prefix, str(obj) if not isinstance(obj, str) else obj))
    return found


def _get_exposed_headers(entries):
    exposed = set()
    for entry in entries:
        for h in entry.get("response", {}).get("headers", []):
            hname = (h.get("name") or "").lower()
            hvalue = h.get("value") or ""
            if hname == "access-control-expose-headers":
                for n in hvalue.split(","):
                    exposed.add(n.strip().lower())
    return exposed


def _build_blobs(entries):
    blobs = []
    for idx, entry in enumerate(entries):
        req = entry.get("request", {})
        pu  = urlparse(req.get("url", ""))
        blobs.append({
            "index":   idx,
            "path":    pu.path,
            "qs":      unquote(pu.query),
            "headers": " ".join(
                f"{h['name']}:{h['value']}"
                for h in req.get("headers", [])
                if h.get("name") and h.get("value")
            ),
            "body": req.get("postData", {}).get("text", "") or "",
        })
    return blobs


def _find_consumption(value, blobs, after_idx):
    hits, primary = [], None
    for b in blobs:
        if b["index"] <= after_idx:
            continue
        where = None
        if value in b["path"]:            where = "url"
        elif value in b["qs"]:            where = "url"
        elif value in b["body"]:          where = "request_body"
        elif value in b["headers"]:       where = "request_header"
        if where:
            hits.append(b["index"])
            if primary is None:
                primary = where
    return hits, primary


# ── Parameter detection ───────────────────────────────────────────────────────

def _leaf_key(path: str) -> str:
    """Extract the human-readable leaf key from a JSON path.
    sections[0].steps[0].fields[8].value  ->  'value'
    username                               ->  'username'
    """
    # Take last dot-segment, strip array indices
    seg = path.split(".")[-1]
    seg = re.sub(r"\[\d+\]", "", seg)
    return seg or path


def _detect_parameters(entries, correlated_values):
    """
    Find ALL primitive values in POST/PUT/PATCH bodies as parameter candidates.

    Design: cast a WIDE net — show everything to the user, let them choose.
    A performance engineer always wants to see username, password, any field value,
    regardless of whether its name matches a keyword list.

    Uniqueness contract:
      safe_var  = sanitize_var_name(full_json_path)  → globally unique per field
      csv_column = leaf_key(full_json_path)           → human-friendly CSV header
      file_name  = safe_var + ".csv"                  → unique file per field
    """
    params = []
    seen_sigs = set()   # (safe_var) — prevent exact duplicate paths

    # Keys that are schema/descriptor labels when their sibling is "value" or "id"
    # e.g. {type:"text", name:"username", value:"john"} -> skip "type" and "name"
    SCHEMA_LABEL_KEYS = frozenset({"type", "name", "label", "key", "fieldName",
                                    "fieldType", "dataType", "format", "category"})

    def _walk(obj, prefix, req_idx, req_label):
        if isinstance(obj, dict):
            # Detect {name/type/label: X, value: Y} descriptor pattern
            # and skip the schema-label keys — only the "value" matters
            has_value_sibling = "value" in obj or "id" in obj
            for k, v in obj.items():
                if has_value_sibling and k in SCHEMA_LABEL_KEYS and isinstance(v, str):
                    continue  # skip schema label: "name", "type", "label" etc.
                _walk(v, f"{prefix}.{k}" if prefix else k, req_idx, req_label)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, f"{prefix}[{i}]", req_idx, req_label)
        else:
            val = obj
            if not isinstance(val, (str, int, float, bool)):
                return
            str_val = str(val)

            # Skip empty strings
            if isinstance(val, str) and not val.strip():
                return
            # Skip values already handled as correlations
            if str_val in correlated_values:
                return
            # Skip very long strings (likely tokens/IDs already correlated)
            if isinstance(val, str) and len(val) > 200:
                return

            # Generate unique safe_var from full path
            safe = sanitize_var_name(prefix)
            if not safe:
                safe = f"field_{req_idx}_{len(params)}"

            # Dedup: same path should only appear once across all requests
            sig = safe
            if sig in seen_sigs:
                return
            seen_sigs.add(sig)

            # csv_column MUST equal safe_var so each file has a unique column header
            # Using _leaf_key caused collisions when multiple fields shared the same
            # leaf name (e.g. both have a field called "value")
            col = safe   # full-path unique identifier, used as CSV column header

            params.append({
                "key":             prefix,
                "safe_var":        safe,
                "sample_value":    str_val,
                "value_type":      type(val).__name__,
                "source_request":  req_idx,
                "source_label":    req_label,
                "csv_column":      col,      # equals safe_var — unique per field
                "file_name":       f"{safe}.csv",   # unique per parameter path
            })

    for idx, entry in enumerate(entries):
        req = entry.get("request", {})
        if req.get("method", "GET") not in ("POST", "PUT", "PATCH"):
            continue
        body = req.get("postData", {}).get("text", "") or ""
        if not body:
            continue
        try:
            data = json.loads(body)
            _walk(data, "", idx, _req_label(entry))
        except (json.JSONDecodeError, ValueError):
            # Try form-encoded body: key=val&key2=val2
            from urllib.parse import parse_qsl
            try:
                pairs = parse_qsl(body, keep_blank_values=False)
                if pairs:
                    form_dict = {}
                    for k, v in pairs:
                        if k in form_dict:
                            # Multiple values for same key → make a list
                            existing = form_dict[k]
                            if isinstance(existing, list):
                                existing.append(v)
                            else:
                                form_dict[k] = [existing, v]
                        else:
                            form_dict[k] = v
                    _walk(form_dict, "", idx, _req_label(entry))
            except Exception:
                pass
        except Exception:
            pass

    return params


# ── Main ──────────────────────────────────────────────────────────────────────

def run(primary_har_path):
    ensure_step_dirs()

    try:
        with open(primary_har_path, encoding="utf-8") as f:
            har = json.load(f)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read HAR: {exc}"}

    entries = har.get("log", {}).get("entries", [])
    if not entries:
        return {"ok": False, "error": "HAR has no entries"}

    blobs        = _build_blobs(entries)
    exposed_hdrs = _get_exposed_headers(entries)
    first_req_str = json.dumps(entries[0].get("request", {}))

    value_first_gen = {}
    candidates      = []
    seen_ids        = set()

    def _add(cid, key, value, source, pattern, inject_as, resp_idx, reused, always_send):
        if cid in seen_ids:
            return
        seen_ids.add(cid)
        candidates.append({
            "id":                        cid,
            "key":                       key,
            "safe_var":                  sanitize_var_name(key),
            "value":                     value,
            "source":                    source,
            "pattern":                   pattern,
            "inject_as":                 inject_as,
            "response_entry_index":      resp_idx,
            "reused_in_request_entries": reused,
            "always_send":               always_send,
            "gen_request_name":          _req_label(entries[resp_idx]),
            "consumer_request_names":    list(dict.fromkeys(
                _req_label(entries[r]) for r in reused
            )),
        })

    # Pattern A
    for idx, entry in enumerate(entries):
        body_text = entry.get("response", {}).get("content", {}).get("text", "")
        if not body_text:
            continue
        try:
            body_json = json.loads(body_text)
        except Exception:
            continue
        for path, value in _extract_json_values(body_json):
            if value in first_req_str and len(value) < 20:
                continue
            if value in value_first_gen:
                continue
            hits, inject_as = _find_consumption(value, blobs, after_idx=idx)
            if not hits:
                continue
            value_first_gen[value] = idx
            cid = hashlib.md5(f"A:{value}".encode()).hexdigest()[:12]
            _add(cid, path, value, "response_body", "A", inject_as or "url", idx, hits, False)

    # Pattern B
    for idx, entry in enumerate(entries):
        for h in entry.get("response", {}).get("headers", []):
            hname = (h.get("name") or "").lower()
            hval  = h.get("value", "")
            if not hname:
                continue
            if hname in STATIC_HEADERS or not _looks_dynamic(hname, hval):
                continue
            hits, where = _find_consumption(hval, blobs, after_idx=idx)
            if not hits or where != "request_header":
                continue
            if hval in value_first_gen:
                continue
            value_first_gen[hval] = idx
            cid = hashlib.md5(f"B:{hname}:{hval}".encode()).hexdigest()[:12]
            _add(cid, h.get("name", hname), hval, "response_header", "B", "request_header", idx, hits, False)

    # Pattern C
    seen_c = set()
    for idx, entry in enumerate(entries):
        for h in entry.get("response", {}).get("headers", []):
            hname = (h.get("name") or "").lower()
            hval  = h.get("value", "")
            if not hname:
                continue
            if hname in STATIC_HEADERS or hname not in exposed_hdrs:
                continue
            if not hval or len(hval) < MIN_LEN or not _looks_dynamic(hname, hval):
                continue
            if hname in seen_c:
                continue
            seen_c.add(hname)
            subsequent = [b["index"] for b in blobs if b["index"] > idx]
            if not subsequent:
                continue
            cid = hashlib.md5(f"C:{hname}".encode()).hexdigest()[:12]
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            candidates.append({
                "id":                        cid,
                "key":                       h.get("name", hname),
                "safe_var":                  sanitize_var_name(h.get("name", hname)),
                "value":                     hval,
                "source":                    "response_header",
                "pattern":                   "C",
                "inject_as":                 "request_header",
                "response_entry_index":      idx,
                "reused_in_request_entries": subsequent,
                "always_send":               True,
                "gen_request_name":          _req_label(entries[idx]),
                "consumer_request_names":    ["ALL subsequent requests"],
            })

    # x-dtpc detection
    dtpc_values = set()
    for entry in entries:
        for h in entry["request"].get("headers", []):
            hname = (h.get("name") or "").lower()
            if hname == "x-dtpc":
                dtpc_values.add(h.get("value", ""))

    correlated_values = {c["value"] for c in candidates}
    parameters = _detect_parameters(entries, correlated_values)

    save_json(CANDIDATES_FILE, {"candidates": candidates})
    save_json(PARAMETERS_FILE, {
        "parameters":      parameters,
        "dtpc_is_dynamic": len(dtpc_values) > 1,
        "dtpc_sample":     next(iter(dtpc_values), ""),
    })

    counts = {p: sum(1 for c in candidates if c["pattern"] == p) for p in "ABC"}
    return {
        "ok":     True,
        "message": (
            f"Found {len(candidates)} correlation(s) and "
            f"{len(parameters)} parameter(s). "
            f"Patterns — Body: {counts['A']}, "
            f"Header echo: {counts['B']}, Rolling: {counts['C']}"
        ),
        "details": {
            "candidate_count":  len(candidates),
            "parameter_count":  len(parameters),
            "pattern_counts":   counts,
            "dtpc_is_dynamic":  len(dtpc_values) > 1,
        },
    }
