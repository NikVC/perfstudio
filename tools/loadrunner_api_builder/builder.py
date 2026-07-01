"""Core engine that converts a user-entered request spec into valid
LoadRunner VuGen syntax.

Public surface
--------------
* :func:`validate_payload`     — parse JSON / XML / form payloads, return
                                 either a pretty-printed body or a clear
                                 error string with line/column.
* :func:`build_request_snippet` — render one request spec into a multi-
                                 line ``web_url`` / ``web_custom_request``
                                 block (plus the ``web_add_header`` calls
                                 that precede it).
* :func:`build_action_c`       — wrap a whole sequence of requests inside
                                 ``Action()``; produces a drop-in
                                 ``Action.c`` file.

Design notes
------------
* The builder is *pure* — it never touches disk, never talks to HTTP. The
  handlers layer is responsible for I/O, validation envelopes, and HTTP
  status codes.
* All emission goes through :func:`_c_escape` which handles the C-string
  escape rules VuGen needs (``\\``, ``\"``, ``\n``, ``\r``, ``\t``). Long
  bodies are split into adjacent string literals so VuGen's per-literal
  length limit can't bite us (``"line1\\n" "line2\\n"`` — C concatenates
  adjacent literals into one).
* ``Content-Type`` is set via VuGen's ``EncType`` attribute (the
  idiomatic way). Any *other* headers are emitted as ``web_add_header``
  calls right before the ``web_*`` call. If the user explicitly added a
  ``Content-Type`` header we trust their value over the auto-derived one.
* Auth shortcuts (Bearer / Basic) are sugar — they synthesise an
  ``Authorization`` header which is then emitted via ``web_add_header``
  exactly like any user-typed header.
"""

from __future__ import annotations

import base64
import json
import re
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import parse_qsl

from .shared import ALLOWED_AUTH, ALLOWED_METHODS, ALLOWED_PAYLOADS

# Max characters per C-string literal chunk. VuGen historically capped
# string literals at ~1024 chars; we stay comfortably below that so the
# generated code is portable across versions. Splits prefer newline
# boundaries (more readable) and fall back to fixed-length cuts.
_CHUNK_LEN = 256

# Map a payload kind to the Content-Type we *auto-derive* when the user
# hasn't set one explicitly. ``raw`` covers "I want to paste a body but
# none of these structured kinds apply" — defaults to text/plain which
# the user can override via the header editor.
_DEFAULT_CONTENT_TYPE = {
    "none": None,
    "json": "application/json",
    "xml":  "application/xml",
    "raw":  "text/plain",
    "form": "application/x-www-form-urlencoded",
}


# ── Public: payload validation ─────────────────────────────────────────────
def validate_payload(kind: str, body: str) -> dict:
    """Return ``{ok, pretty, error}``.

    On success ``pretty`` is the canonical pretty-printed body (so the UI
    can show "Format" as well as catch bugs). On failure ``error``
    carries a single-line, user-friendly diagnostic (with line:column
    when the underlying parser provides one).
    """
    kind = (kind or "none").lower()
    body = body or ""

    if kind == "none":
        # No body to validate — but if the user typed text anyway, warn.
        return {
            "ok":      True,
            "pretty":  "",
            "warning": "Payload kind is 'none' — any body text will be ignored." if body.strip() else "",
        }

    if not body.strip():
        return {"ok": False, "error": "Body is empty."}

    if kind == "json":
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            return {
                "ok":    False,
                "error": f"JSON parse error at line {exc.lineno} col {exc.colno}: {exc.msg}",
                "line":  exc.lineno, "column": exc.colno,
            }
        return {"ok": True, "pretty": json.dumps(parsed, indent=2, ensure_ascii=False)}

    if kind == "xml":
        try:
            tree = ET.fromstring(body)
        except ET.ParseError as exc:
            # ParseError.position is (line, column); 1-based for both.
            line, col = getattr(exc, "position", (0, 0))
            return {
                "ok":    False,
                "error": f"XML parse error at line {line} col {col}: {exc}",
                "line":  line, "column": col,
            }
        # ET.indent landed in Py3.9; use it when available for nice
        # pretty-printing, fall back to the raw body otherwise.
        try:
            ET.indent(tree, space="  ")
        except AttributeError:                                       # pragma: no cover
            pass
        pretty = ET.tostring(tree, encoding="unicode")
        return {"ok": True, "pretty": pretty}

    if kind == "form":
        # urlencoded form data: every line/&-separated pair must be
        # ``key=value`` with key non-empty. parse_qsl tolerates a lot,
        # so we add an explicit check on top.
        try:
            pairs = parse_qsl(body, keep_blank_values=True, strict_parsing=False)
        except ValueError as exc:
            return {"ok": False, "error": f"Form parse error: {exc}"}
        if not pairs:
            return {"ok": False, "error": "No 'key=value' pairs found in form body."}
        # Re-emit canonically so the user can spot weird spacing.
        from urllib.parse import urlencode
        return {"ok": True, "pretty": urlencode(pairs)}

    if kind == "raw":
        # Nothing to parse — just echo back. We trim trailing whitespace
        # for the pretty form so the body diff in the preview is stable.
        return {"ok": True, "pretty": body.rstrip()}

    return {"ok": False, "error": f"Unknown payload kind '{kind}'."}


# ── Helpers ────────────────────────────────────────────────────────────────
def _c_escape(s: str) -> str:
    """Escape a string for embedding inside a C string literal.

    VuGen accepts standard C escapes. We escape the minimum set:
      • backslash      → ``\\\\``
      • double quote   → ``\\"``
      • newline / CR   → ``\\n`` / ``\\r``
      • tab            → ``\\t``
    Other control chars are passed through as-is — VuGen treats them as
    literal UTF-8 which is usually what the user wants for non-ASCII bodies.
    """
    if not s:
        return ""
    return (
        s.replace("\\", "\\\\")
         .replace('"', '\\"')
         .replace("\r", "\\r")
         .replace("\n", "\\n")
         .replace("\t", "\\t")
    )


def _chunked_literal(body: str, prefix: str = "") -> list[str]:
    """Render a long body as a series of adjacent C-string literals.

    Example output for ``prefix="Body="`` and a 3-line JSON body::

        '"Body={\\n"',
        '"  \\"foo\\": 1,\\n"',
        '"  \\"bar\\": 2\\n"',
        '"}"',

    Adjacent C-string literals concatenate at compile time, so VuGen
    sees this as the single attribute ``Body={\\n  "foo": 1,\\n  ...}``.
    """
    if not body:
        return [f'"{prefix}"']

    # Split at line boundaries first (keeps the generated source readable);
    # if any resulting chunk still exceeds _CHUNK_LEN we slice it again on
    # raw character boundaries below.
    lines = body.splitlines(keepends=True)
    chunks: list[str] = []
    for ln in lines:
        # Slice every line that's longer than _CHUNK_LEN.
        for i in range(0, len(ln), _CHUNK_LEN):
            chunks.append(ln[i:i + _CHUNK_LEN])
    if not chunks:
        chunks = [""]

    # Prepend the prefix to the FIRST chunk and emit each as a C literal.
    out: list[str] = []
    for i, c in enumerate(chunks):
        text = (prefix + c) if i == 0 else c
        out.append('"' + _c_escape(text) + '"')
    return out


def _resolve_content_type(payload_kind: str, headers: list[dict]) -> str | None:
    """Pick the Content-Type for ``EncType=...``.

    Priority order:
      1. A header literally named ``Content-Type`` from the user — they win.
      2. The default derived from ``payload_kind``.
      3. ``None`` if the kind is ``none`` and no explicit header was set.
    """
    for h in headers or []:
        if (h.get("name") or "").strip().lower() == "content-type":
            v = (h.get("value") or "").strip()
            if v:
                return v
    return _DEFAULT_CONTENT_TYPE.get(payload_kind)


def _synthesise_auth_header(auth: dict | None) -> dict | None:
    """Turn the auth picker into a synthetic ``Authorization`` header.

    Returns ``None`` for ``auth.kind == 'none'`` or when the required
    fields are blank — we don't want to emit an obviously-broken
    ``Authorization: Bearer`` (no token) line because that would just
    confuse the user later.
    """
    if not auth:
        return None
    kind = (auth.get("kind") or "none").lower()
    if kind == "bearer":
        token = (auth.get("token") or "").strip()
        if not token:
            return None
        return {"name": "Authorization", "value": f"Bearer {token}"}
    if kind == "basic":
        user = auth.get("username") or ""
        pwd  = auth.get("password") or ""
        if not user and not pwd:
            return None
        encoded = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return {"name": "Authorization", "value": f"Basic {encoded}"}
    return None


def _merge_headers(user_headers: list[dict], auth_header: dict | None) -> list[dict]:
    """Combine user headers + the synthesised Authorization header.

    If the user already wrote an ``Authorization`` header, theirs wins —
    the auth picker is just a shortcut, not a hard override. Empty
    name/value pairs are filtered (the UI starts with one blank row).
    """
    out: list[dict] = []
    seen_auth = False
    for h in user_headers or []:
        name  = (h.get("name")  or "").strip()
        value = (h.get("value") or "").strip()
        if not name:
            continue
        if name.lower() == "authorization":
            seen_auth = True
        out.append({"name": name, "value": value})
    if auth_header and not seen_auth:
        out.append(auth_header)
    return out


def _sanitise_step_name(raw: str, fallback: str) -> str:
    """Trim whitespace + collapse internal runs.

    VuGen accepts pretty much any printable string as a step name, but
    quotes and control characters cause headaches later. We strip those
    and fall back to a deterministic ``method_path`` when the user
    leaves the field blank.
    """
    s = (raw or "").strip()
    if not s:
        return fallback
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r'[\\"\r\n\t]', "", s)
    # VuGen step names get used as transaction names too — keep them
    # short enough to be readable in the dashboard.
    return s[:80]


def _autoname_from_url(method: str, url: str) -> str:
    """Generate ``<METHOD>_<path-segment>`` when the user leaves
    step_name blank. Keeps the output stable across re-renders."""
    method = (method or "GET").upper()
    # Strip query string + scheme://host, keep just the path.
    path = re.sub(r"^[a-z]+://[^/]+", "", url or "", flags=re.IGNORECASE)
    path = path.split("?", 1)[0].split("#", 1)[0].strip("/")
    if not path:
        return f"{method}_root"
    # Take the LAST segment (most informative) and slugify it.
    last = path.split("/")[-1]
    slug = re.sub(r"[^A-Za-z0-9_]+", "_", last).strip("_")
    return f"{method}_{slug}" if slug else f"{method}_root"


# ── Public: per-request snippet ────────────────────────────────────────────
def build_request_snippet(req: dict) -> dict:
    """Convert one request spec into ``{ok, snippet, warnings}``.

    Inputs are validated against the same vocab the UI exposes; an
    invalid method / payload kind / auth kind is rejected up-front with
    a precise error so the user can fix the field that's wrong.
    """
    warnings: list[str] = []

    method = (req.get("method") or "GET").upper()
    if method not in ALLOWED_METHODS:
        return {"ok": False, "error": f"Unsupported method '{method}'. Allowed: {ALLOWED_METHODS}"}

    url = (req.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "URL is required."}

    payload_kind = (req.get("payload_kind") or "none").lower()
    if payload_kind not in ALLOWED_PAYLOADS:
        return {"ok": False, "error": f"Unsupported payload kind '{payload_kind}'."}

    auth = req.get("auth") or {"kind": "none"}
    if (auth.get("kind") or "none").lower() not in ALLOWED_AUTH:
        return {"ok": False, "error": f"Unsupported auth kind '{auth.get('kind')}'."}

    step_name = _sanitise_step_name(
        req.get("step_name") or "",
        fallback=_autoname_from_url(method, url),
    )

    # GET with a body is suspicious but legal. Warn the user rather than
    # silently dropping the body — they may genuinely need it for a
    # non-conformant API.
    body_raw = (req.get("payload_body") or "")
    has_body = payload_kind != "none" and body_raw.strip() != ""
    if method == "GET" and has_body:
        warnings.append("GET request has a body — most servers ignore it. "
                        "Generating web_custom_request instead of web_url.")

    # ── Header assembly ────────────────────────────────────────────────────
    user_headers = req.get("headers") or []
    if not isinstance(user_headers, list):
        return {"ok": False, "error": "'headers' must be a list of {name, value} objects."}
    auth_header = _synthesise_auth_header(auth)
    headers     = _merge_headers(user_headers, auth_header)

    # Content-Type goes into EncType (idiomatic VuGen); strip it from
    # the web_add_header set so we don't emit a duplicate.
    content_type = _resolve_content_type(payload_kind, headers)

    # Referer is special: VuGen's HAR import wizard surfaces it as the
    # ``Referer=`` attribute of ``web_url`` / ``web_custom_request``
    # — NOT as a ``web_add_header()`` call. The attribute slot is what
    # the IDE's snapshot panel uses to bind a request to a prior page
    # (the "request context" graph). Emitting it both ways would
    # produce a duplicate Referer header at replay (LR Web's runtime
    # ALSO writes the attribute value to the HTTP Referer), which
    # some bot-detection middleware flags as anomalous.
    #
    # We prefer the spec-level ``referer`` field (set by
    # ``har_to_specs.har_to_specs``) and fall back to scanning the
    # caller-supplied header list. Keeping the fallback means the
    # public ``build_request_snippet`` API still works for callers that
    # don't pre-extract Referer (GUI users hand-typing requests, etc.).
    referer_attr = (req.get("referer") or "").strip()
    if not referer_attr:
        for h in headers:
            if (h.get("name") or "").lower() == "referer":
                referer_attr = (h.get("value") or "").strip()
                break

    headers_for_add = [
        h for h in headers
        if h["name"].lower() != "content-type"
        and not (referer_attr and h["name"].lower() == "referer")
    ]

    # ── Body validation (only for kinds that have parseable structure) ─────
    if has_body:
        v = validate_payload(payload_kind, body_raw)
        if not v.get("ok"):
            return {"ok": False, "error": v.get("error") or "Payload validation failed."}
        # Use the pretty-printed body so the generated source is readable.
        body_for_emission = v.get("pretty") or body_raw
    else:
        body_for_emission = ""

    # ── Decide on web_url vs web_custom_request ───────────────────────────
    # web_url is for plain GETs with no body. Anything else needs the
    # more general web_custom_request. (web_submit_data is intentionally
    # not used — it's harder to parameterise correctly later.)
    use_web_url = (method == "GET" and not has_body)

    lines: list[str] = []
    lines.append("    /* ── " + step_name + " ── */")

    # web_add_header() emission. One call per header; VuGen applies each
    # to the *next* web_* call only, so the order matters.
    for h in headers_for_add:
        name_e  = _c_escape(h["name"])
        value_e = _c_escape(h["value"])
        lines.append(f'    web_add_header("{name_e}",')
        lines.append(f'                   "{value_e}");')

    step_name_e = _c_escape(step_name)
    url_e       = _c_escape(url)

    # ``Snapshot=t<N>.inf`` is an optional, NON-breaking attribute. The
    # recorder pipeline writes snapshot files to the script's ``data/``
    # folder, so each step can reference its captured server response.
    # When a spec doesn't carry one (every legacy hand-built path), we
    # simply omit the line — the script still compiles and runs, it
    # just can't show responses inside VuGen's IDE for that step.
    snapshot_raw = (req.get("snapshot") or "").strip()
    snapshot_e   = _c_escape(snapshot_raw) if snapshot_raw else ""

    # ``RecContentType`` records the MIME type the server returned at
    # capture time. VuGen's IDE snapshot panel uses it to pick a body
    # renderer (JSON tree-view vs HTML preview vs raw text). Without
    # this attribute the panel sees the .inf manifest but can't bind
    # the captured response body to the request — which is exactly
    # why pipeline-converted scripts showed empty snapshot panes
    # before this change. We fall back to ``application/octet-stream``
    # rather than ``text/html`` when the spec doesn't carry a value,
    # because guessing HTML for what's actually a JSON endpoint sends
    # the panel down the wrong parser path and produces a confusing
    # "unable to display" message instead of a clean "binary" hint.
    rec_ct_raw = (req.get("rec_content_type") or "").strip()
    if not rec_ct_raw:
        rec_ct_raw = "text/html" if use_web_url else "application/octet-stream"
    rec_ct_e = _c_escape(rec_ct_raw)

    referer_e = _c_escape(referer_attr) if referer_attr else ""

    # ``Mode=HTML`` matches VuGen's HAR-import default. The IDE's
    # snapshot viewer is gated on HTML mode — ``Mode=HTTP`` says
    # "treat as opaque transaction" and disables snapshot binding for
    # the call. We were emitting ``Mode=HTTP`` previously, which is
    # the second half of why snapshots didn't render. HTML mode is
    # also what the Controller's web-engine prefers because it lets
    # it follow embedded resources (auto-EXTRARES) when those become
    # relevant later.
    mode_attr = "HTML"

    if use_web_url:
        lines.append(f'    web_url("{step_name_e}",')
        lines.append(f'        "URL={url_e}",')
        # ``TargetFrame=`` is always emitted (empty value) to match
        # VuGen's recorded-script template. Some VuGen versions raise
        # a benign-but-noisy "missing TargetFrame" warning in the
        # output window when the attribute is absent.
        lines.append( '        "TargetFrame=",')
        lines.append( '        "Resource=0",')
        lines.append(f'        "RecContentType={rec_ct_e}",')
        if referer_e:
            lines.append(f'        "Referer={referer_e}",')
        if snapshot_e:
            lines.append(f'        "Snapshot={snapshot_e}",')
        lines.append(f'        "Mode={mode_attr}",')
        lines.append( '        LAST);')
    else:
        lines.append(f'    web_custom_request("{step_name_e}",')
        lines.append(f'        "URL={url_e}",')
        lines.append(f'        "Method={method}",')
        lines.append( '        "TargetFrame=",')
        lines.append( '        "Resource=0",')
        lines.append(f'        "RecContentType={rec_ct_e}",')
        if referer_e:
            lines.append(f'        "Referer={referer_e}",')
        if snapshot_e:
            lines.append(f'        "Snapshot={snapshot_e}",')
        lines.append(f'        "Mode={mode_attr}",')
        if content_type:
            ct_e = _c_escape(content_type)
            lines.append(f'        "EncType={ct_e}",')
        # Body emission. Most bodies fit in one line; the chunker only
        # produces multiple literals for very long payloads.
        body_chunks = _chunked_literal(body_for_emission, prefix="Body=")
        if len(body_chunks) == 1:
            lines.append(f'        {body_chunks[0]},')
        else:
            # Multi-chunk: first chunk owns the trailing comma; the
            # adjacent literals C-concatenate at compile time. Indent
            # continuations under the first chunk for readability.
            lines.append(f'        {body_chunks[0]}')
            for chunk in body_chunks[1:-1]:
                lines.append(f'        {chunk}')
            lines.append(f'        {body_chunks[-1]},')
        lines.append('        LAST);')

    snippet = "\n".join(lines)
    return {
        "ok":         True,
        "snippet":    snippet,
        "step_name":  step_name,
        "warnings":   warnings,
        "kind":       "web_url" if use_web_url else "web_custom_request",
    }


# ── Public: full Action.c ──────────────────────────────────────────────────
_HEADER_COMMENT = """\
/*
 * Action.c — generated by the LoadRunner API Builder.
 *
 * This file is hand-authored via the GUI: each request was entered as
 * URL / method / headers / payload and rendered into VuGen syntax by
 * the builder. Re-open the builder to edit; downloading replaces the
 * whole file (no in-place patching).
 */
"""

_FOOTER = """\

    return 0;
}
"""


def _sanitise_transaction_name(name: str) -> str:
    """Coerce ``name`` to a safe VuGen transaction identifier.

    LoadRunner's transaction names appear verbatim in the report
    columns and (for legacy code paths) in C-style identifiers. We
    fold to ``[A-Za-z0-9_]``, ensure a leading letter, and cap at
    40 chars. An empty result becomes ``T_step`` so we always
    produce a runnable name."""
    if not isinstance(name, str):
        return "T_step"
    chars: list[str] = []
    for ch in name.strip():
        if ch.isalnum() or ch == "_":
            chars.append(ch)
        elif chars and chars[-1] != "_":
            chars.append("_")
    out = "".join(chars).strip("_")
    if not out:
        return "T_step"
    if not out[0].isalpha():
        out = "T_" + out
    return out[:40]


def build_action_c(state: dict) -> dict:
    """Render the full sequence as a single ``Action.c``.

    Step-name uniqueness is enforced here (suffix duplicates with
    ``_2``, ``_3``…) so VuGen's transaction stats don't merge unrelated
    calls. Returns ``{ok, action_c, request_count, warnings}`` or
    ``{ok: False, error, failed_index}`` when one of the requests
    cannot be rendered. ``failed_index`` lets the UI focus the exact
    request that broke.

    Transaction wrapping
    --------------------
    When ``state['wrap_transactions']`` is true (or unset — defaults
    to opt-in via the per-request ``transaction_name`` field) and a
    request carries a ``transaction_name``, contiguous runs of
    requests sharing the same name get wrapped in
    ``lr_start_transaction("<name>")`` / ``lr_end_transaction("<name>", LR_AUTO)``
    so the LoadRunner report breaks down end-to-end response time
    per UI interaction instead of one giant Action bucket.

    Each new run also gets a ``lr_think_time`` placeholder for the
    user to fill in if they want to model human pacing — opt-out via
    ``state['emit_think_time'] = False``.

    Post-transaction think time
    ---------------------------
    When ``state['think_time_after_transaction']`` is a positive
    integer (default ``3`` seconds), every ``lr_end_transaction(...)``
    is immediately followed by ``lr_think_time(N);``. This gives the
    Vuser a small pause between user-interactions during replay —
    closer to real human pacing than firing the next transaction in
    the same ms. Set to ``0`` to disable.
    """
    requests = state.get("requests") or []
    if not isinstance(requests, list):
        return {"ok": False, "error": "state.requests must be a list."}

    wrap_transactions = bool(state.get("wrap_transactions", False))
    emit_think_time   = bool(state.get("emit_think_time",   False))
    # Post-transaction think time. We coerce defensively so a stray
    # string ("3") from form data still works, and clamp at 0 so a
    # negative value can't crash VuGen at replay time.
    try:
        think_after_txn = int(state.get("think_time_after_transaction", 3))
    except (TypeError, ValueError):
        think_after_txn = 3
    if think_after_txn < 0:
        think_after_txn = 0

    if not requests:
        # Empty sequence is a valid state — we still produce a
        # syntactically-correct (but empty) Action.c so the user can
        # download/inspect early. Helps when teaching new users.
        return {
            "ok":            True,
            "action_c":      _HEADER_COMMENT + "\nAction()\n{\n" + _FOOTER,
            "request_count": 0,
            "warnings":      [],
        }

    rendered: list[str] = []
    used_names: dict[str, int] = {}
    all_warnings: list[str] = []
    # Track the open transaction so we can close it before opening a
    # new one and after the final request. Empty string = no
    # transaction currently open.
    current_txn = ""
    txn_count = 0

    def _close_block(name: str) -> str:
        """Render the close-transaction lines for ``name``. Pulled
        into a helper so the mid-flow boundary and end-of-function
        close use the same emission rules (including the
        post-transaction think_time). Without the helper we'd have
        to hand-keep two copies in sync — exactly the kind of drift
        that lets the user's "lr_think_time after every
        lr_end_transaction" request silently regress later."""
        lines = [f'    lr_end_transaction("{name}", LR_AUTO);']
        if think_after_txn > 0:
            # Pause after every closed transaction so the next
            # interaction doesn't fire in the same millisecond.
            # Mimics a real user's reading / decision time.
            lines.append(f'    lr_think_time({think_after_txn});')
        return "\n".join(lines)

    for idx, req in enumerate(requests):
        # ── Transaction boundary handling ─────────────────────────────────
        if wrap_transactions:
            wanted_txn_raw = (req.get("transaction_name") or "").strip()
            wanted_txn = _sanitise_transaction_name(wanted_txn_raw) if wanted_txn_raw else ""
            if wanted_txn != current_txn:
                if current_txn:
                    rendered.append(_close_block(current_txn))
                if wanted_txn:
                    block: list[str] = []
                    block.append(f'    /* ====== transaction: {wanted_txn} ====== */')
                    if emit_think_time and txn_count > 0:
                        # Placeholder think-time between user clicks. 0
                        # by default so default runs match recorded
                        # pacing; users can pump it up to simulate
                        # human read time.
                        block.append('    lr_think_time(0);')
                    block.append(f'    lr_start_transaction("{wanted_txn}");')
                    rendered.append("\n".join(block))
                    txn_count += 1
                current_txn = wanted_txn

        result = build_request_snippet(req)
        if not result.get("ok"):
            return {
                "ok":           False,
                "error":        f"Request #{idx + 1} ({req.get('step_name') or '(unnamed)'}): "
                                f"{result.get('error')}",
                "failed_index": idx,
            }
        # Uniqueness pass: append _2 / _3 / … if a name has been seen.
        step_name = result["step_name"]
        n = used_names.get(step_name, 0) + 1
        used_names[step_name] = n
        if n > 1:
            new_step_name = f"{step_name}_{n}"
            all_warnings.append(
                f"Request #{idx + 1}: step name '{step_name}' already used — "
                f"renamed to '{new_step_name}' so VuGen reports them separately."
            )
            # Re-render with the unique name so the generated source
            # actually contains the new name (we can't string-substitute
            # because the name appears escaped in the snippet).
            req2 = dict(req); req2["step_name"] = new_step_name
            result = build_request_snippet(req2)
            if not result.get("ok"):                              # pragma: no cover
                return {
                    "ok":           False,
                    "error":        f"Request #{idx + 1}: re-render after rename failed.",
                    "failed_index": idx,
                }
        rendered.append(result["snippet"])
        for w in result.get("warnings", []):
            all_warnings.append(f"Request #{idx + 1}: {w}")

    # Close any open transaction at end of recording. Same helper as
    # mid-flow so the trailing think_time also fires after the last
    # transaction — keeps spacing consistent if the Vuser loops via
    # the iterations setting.
    if wrap_transactions and current_txn:
        rendered.append(_close_block(current_txn))

    body = "\n\n".join(rendered)
    full = _HEADER_COMMENT + "\nAction()\n{\n" + body + _FOOTER
    return {
        "ok":            True,
        "action_c":      full,
        "request_count": len(requests),
        "transaction_count": txn_count,
        "warnings":      all_warnings,
    }
