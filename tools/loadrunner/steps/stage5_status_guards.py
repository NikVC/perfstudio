"""Stage 5 HTTP status code guards.

After every regular ``web_url`` / ``web_custom_request`` call in the
generated Action.c, optionally inject a small C block that:

  1. Reads the response status of the call we just fired.
  2. If it's NOT in the expected-codes set, logs an actionable error
     and aborts the current iteration with ``lr_exit(
     LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL)`` — the
     ``_AND_CONTINUE`` continuation tells LoadRunner to fail this
     iteration but keep running the load test with the next one
     (versus ``LR_EXIT_VUSER`` / ``LR_EXIT_VUSER_AND_CONTINUE`` which
     stop the vuser outright, or the older bare ``LR_EXIT_ITERATION``
     constant which is still emitted by some legacy LR samples but
     missing the explicit continuation semantics modern Controller
     reports expect).
  3. (When the request sits inside an ``lr_start_transaction("...")``
     block) marks the wrapping transaction as ``LR_FAIL`` so the
     LoadRunner report attributes the failure to the right step
     instead of leaving it as PASSED.

Why this is necessary
---------------------
LR's ``LR_AUTO`` end-transaction mode only auto-fails on transport
errors (DNS, TCP, TLS). A 401 / 403 / 500 with a valid HTTP envelope
is reported as PASSED unless the script explicitly checks the status
code. The user reported (2026-06-17) that an authorization-token
correlation failed at replay, the next request fired with an empty
``Authorization:`` header, the server returned a 401, and the
iteration silently continued — surfacing as a confusing failure four
steps later. Status guards stop the iteration AT the failing call
with a clear "step X returned HTTP Y" message.

Skipped scopes
--------------
* ``web_concurrent_start`` / ``web_concurrent_end`` blocks —
  ``web_get_int_property(HTTP_INFO_RETURN_CODE)`` returns the LAST
  request's code, which is racy when multiple requests fire in
  parallel. We skip every request whose ``request_index`` is in a
  detected concurrent group.
* Polling loops — they already manage their own success/failure
  termination via ``web_reg_save_param_ex`` + ``strstr`` and a
  ``lr_exit`` post-loop fail-safe. Adding a per-call guard here
  would fight the polling logic.

Public API
----------
``inject_status_guards(text, requests, *, settings, skip_indexes,
                       transaction_index)`` returns
``(new_text, ops, summary)``. ``ops`` is a list of
``(offset, length, replacement)`` triples in the same shape Stage 5
already collates so the per-call insertion can be merged into the
unified ops sort/apply loop. ``summary`` reports counts the manifest
will surface to the UI.
"""
from __future__ import annotations

import re
from typing import Iterable


# ── Settings shape ─────────────────────────────────────────────────────
# Settings dict (top-level, all optional with sensible defaults):
#   enabled:                bool   - master switch (default True)
#   default_mode:           str    - "strict" / "lenient" / "custom"
#                                    (default "strict": fail on >=400)
#   default_expected_codes: list   - explicit code allow-list when
#                                    default_mode == "custom"
#   per_step:               dict   - { step_name: { mode, expected_codes } }
#                                    overrides the default for one step
DEFAULT_STRICT_FAIL_AT_OR_ABOVE = 400
DEFAULT_LENIENT_FAIL_AT_OR_ABOVE = 600   # effectively never fails on HTTP code

# Pattern matching a single request's tail — the closing ``LAST);`` of
# a ``web_url`` / ``web_custom_request`` call. We anchor on the literal
# token rather than parsing the full call (which Stage 2 already did).
# Multiline + DOTALL because the call body spans many lines.
_END_OF_CALL_RE = re.compile(r"\bLAST\s*\)\s*;", re.MULTILINE)

# Pattern for the LR_AUTO end-transaction line that the recorder placed
# IMMEDIATELY after the last request in a transaction. We match it as a
# whole statement (start of leading whitespace through the trailing
# semicolon) so the suppression op replaces a clean line with a clean
# commented-out line — no orphaned indentation, no orphaned newlines.
_AUTO_END_TXN_RE = re.compile(
    r'^[ \t]*lr_end_transaction\(\s*"([^"]+)"\s*,\s*LR_AUTO\s*\)\s*;[ \t]*$',
    re.MULTILINE,
)

# How far past the guard's insertion point we'll scan for a trailing
# ``lr_end_transaction(name, LR_AUTO)``. 4 KB is plenty for any sane
# recording — the typical gap between a request's ``LAST);`` and the
# transaction close is < 60 bytes (a single newline + indent).
_TRAILING_CLOSE_SCAN_BYTES = 4096


def _resolve_step_settings(step_name: str, settings: dict) -> tuple[str, set[int]]:
    """Resolve the (mode, expected_codes) for one step. Returns
    ``(mode, expected_set)`` where ``expected_set`` is the set of
    codes that should NOT trigger a guard fire."""
    per_step = (settings.get("per_step") or {})
    default_mode = (settings.get("default_mode") or "strict").lower()
    override = per_step.get(step_name) or {}
    mode = (override.get("mode") or default_mode).lower()

    if mode == "lenient":
        # Treat ANY HTTP code as success — guard becomes a no-op
        # (we still emit it for symmetry with the rest of the script,
        # but the threshold puts every realistic code in the pass set).
        return ("lenient", set(range(0, 1000)))

    if mode == "custom":
        codes_iter = (
            override.get("expected_codes")
            or settings.get("default_expected_codes")
            or []
        )
        codes = {int(c) for c in codes_iter if isinstance(c, (int, str))
                 and str(c).isdigit()}
        return ("custom", codes)

    # default = "strict"
    pass_codes = set(range(100, DEFAULT_STRICT_FAIL_AT_OR_ABOVE))
    return ("strict", pass_codes)


def _build_pass_predicate(mode: str, expected: set[int], var_name: str) -> str:
    """Render the C boolean expression that returns TRUE when the
    captured status code is acceptable (no guard fire)."""
    if mode == "strict":
        return f"({var_name} >= 100 && {var_name} < {DEFAULT_STRICT_FAIL_AT_OR_ABOVE})"
    if mode == "lenient":
        return "(1)"   # always pass
    # custom: small explicit set, render as ``rc == 200 || rc == 304 || …``
    if not expected:
        # Defensive: empty allow-list is almost certainly a misconfig;
        # treat as "fail on anything except 2xx" rather than blocking
        # every request in the script.
        return f"({var_name} >= 200 && {var_name} < 300)"
    parts = [f"{var_name} == {c}" for c in sorted(expected)]
    return "(" + " || ".join(parts) + ")"


def _safe_c_ident(name: str) -> str:
    """Coerce a step name into a C identifier suffix. Used for the
    locally-scoped ``rc_<step>`` variable so two adjacent guards in
    the same translation unit don't collide. Mirrors VuGen's own
    sanitiser for transaction names."""
    out: list[str] = []
    for ch in (name or "step"):
        if ch.isalnum() or ch == "_":
            out.append(ch)
        else:
            out.append("_")
    s = "".join(out).strip("_") or "step"
    if s[0].isdigit():
        s = "_" + s
    return s[:48]   # keep it short — debugger-friendly, no 256-char monsters


def _escape_c_string(s: str) -> str:
    if s is None:
        return ""
    s = str(s)
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    return s


def _build_guard_snippet(step_name: str, txn_name: str | None,
                         indent: str, mode: str,
                         expected: set[int],
                         literal_to_param: dict[str, str] | None = None,
                         request_index: int | None = None,
                         emit_pass_close: bool = False) -> str:
    """Render the C block that gets inserted right after the request's
    closing ``LAST);``. Self-contained inside its own ``{ ... }`` to
    avoid leaking the locally-scoped ``rc_<idx>`` int into the
    surrounding function.

    The local-scope variable is named ``rc_<request_index>`` (or just
    ``rc_step`` when no index is available) rather than
    ``rc_<step_name>``: step names regularly carry literals that are
    being parameterised in the same Stage 5 pass (e.g.
    ``update_profile_9876543210`` where ``9876543210`` becomes
    ``{MOBILE}``), and we don't want those raw literals to survive
    into the guard's variable name.

    For the human-readable ``lr_error_message`` we substitute any
    ``literal_to_param`` mapping into the displayed step name so the
    error log uses ``{MOBILE}`` parameter expansion at replay time
    instead of the raw recorded value. This keeps the rendered
    Action.c clean of the literals AND gives operators a sensible
    log line.

    Iteration handling
    ------------------
    On a guard fire we use ``lr_exit(LR_EXIT_ITERATION_AND_CONTINUE,
    LR_FAIL)`` rather than ``LR_EXIT_ITERATION``. The "_AND_CONTINUE"
    variant aborts the current iteration, marks it as failed in the
    report, and lets the next iteration of the same Vuser proceed —
    which is what a load test almost always wants (you're collecting
    distributional data; one bad iteration doesn't invalidate the
    rest of the run). Plain ``LR_EXIT_ITERATION`` would exit the
    Vuser entirely.

    Single-close discipline
    -----------------------
    When ``emit_pass_close`` is True (the caller has decided the
    guard sits at the literal last request before
    ``lr_end_transaction(name, LR_AUTO)``), the success path inside
    the same ``{ ... }`` block ends the transaction with
    ``LR_PASS`` and the caller will comment out the original
    AUTO close. That keeps exactly one ``lr_end_transaction`` call
    per execution path — the user-facing complaint that motivated
    this knob was "2 end transactions doesn't make any sense". Set
    ``emit_pass_close=False`` whenever the guard is NOT the literal
    last (slid-up due to skip set, or downstream calls still pending
    in the same transaction): the original AUTO close stays put."""
    if request_index is not None:
        var = f"rc_{request_index}"
    else:
        var = "rc_" + _safe_c_ident(step_name)
    pred = _build_pass_predicate(mode, expected, var)

    display_step = step_name or ""
    if literal_to_param:
        for literal in sorted(literal_to_param.keys(), key=len, reverse=True):
            if literal:
                display_step = display_step.replace(
                    literal, "{" + literal_to_param[literal] + "}"
                )
    safe_step = _escape_c_string(display_step)

    lines: list[str] = []
    lines.append(f"{indent}/* HTTP status guard ({mode}) — fails iteration on unexpected response */")
    lines.append(f"{indent}{{")
    lines.append(f"{indent}    int {var} = web_get_int_property(HTTP_INFO_RETURN_CODE);")
    lines.append(f"{indent}    if (!{pred}) {{")
    lines.append(
        f'{indent}        lr_error_message("Step \\"{safe_step}\\" returned HTTP %d '
        f'(expected %s) — aborting iteration.",'
    )
    if mode == "strict":
        expected_label = "any 1xx/2xx/3xx"
    elif mode == "lenient":
        expected_label = "any (lenient)"
    else:
        expected_label = "/".join(str(c) for c in sorted(expected)) or "(none)"
    lines.append(f'{indent}            {var}, "{_escape_c_string(expected_label)}");')
    if txn_name:
        lines.append(f'{indent}        lr_end_transaction("{_escape_c_string(txn_name)}", LR_FAIL);')
    lines.append(f"{indent}        lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL);")
    lines.append(f"{indent}    }}")
    if emit_pass_close and txn_name:
        # Success path: the if-body never ran, so the transaction
        # hasn't been closed yet. Close it explicitly here so the
        # original ``lr_end_transaction(name, LR_AUTO)`` can be
        # commented out by the caller (single close per path).
        lines.append(
            f'{indent}    lr_end_transaction("{_escape_c_string(txn_name)}", LR_PASS);'
        )
    lines.append(f"{indent}}}")
    return "\n".join(lines) + "\n"


# Locate the surrounding ``lr_start_transaction("...")`` for one
# request by looking back from the request's ``raw_span[0]`` toward
# the start of the file. We stop at the nearest unmatched
# ``lr_end_transaction(...)``: if we hit one before a start, the
# request is OUTSIDE any open transaction (typical for the bootstrap
# region before the first user click is recorded).
_START_TXN_RE = re.compile(r'lr_start_transaction\(\s*"([^"]+)"\s*\)\s*;')
_END_TXN_RE = re.compile(r'lr_end_transaction\(\s*"([^"]+)"')


def _find_open_transaction(text: str, before_offset: int) -> str | None:
    """Walk every ``lr_start_transaction`` / ``lr_end_transaction``
    pair from the file start up to ``before_offset`` and return the
    name of the txn that's still OPEN at that position (or None)."""
    open_name: str | None = None
    for m in re.finditer(r'lr_(start|end)_transaction\(\s*"([^"]+)"', text[:before_offset]):
        kind = m.group(1)
        name = m.group(2)
        if kind == "start":
            open_name = name
        else:
            # end — only clear if it matches the currently open txn,
            # otherwise we've hit a stray end that was already paired
            # by a prior nesting (rare but possible if the recorder
            # mid-aborts).
            if open_name == name:
                open_name = None
    return open_name


def _find_trailing_auto_close(text: str,
                              insert_at: int,
                              txn_name: str
                              ) -> tuple[int, int] | None:
    """If the next significant statement after ``insert_at`` is an
    ``lr_end_transaction("<txn_name>", LR_AUTO);`` call (only
    whitespace/comments separating them), return its full line span
    ``(line_start, line_end_inclusive_of_newline)`` so the caller can
    replace it with a commented-out version. Return None when:

    * the next statement is something else (another web_url, an
      lr_think_time, a comment block with code below it, …),
    * the matching close isn't AUTO (already LR_PASS / LR_FAIL ─
      another tool already touched it, leave it alone),
    * the close belongs to a DIFFERENT transaction (slid-up guard
      where the surrounding txn is, say, T2 but the next close is
      for T1 because of nesting weirdness),
    * we don't find a close within ``_TRAILING_CLOSE_SCAN_BYTES`` of
      the insert point (defensive: don't comment something miles
      away).

    The "no comments / no other statements between" rule is what
    distinguishes "guard sits at the literal last request" from
    "guard slid up due to skip_indexes" — when it slid up, there
    are still trailing requests in the same txn, and we MUST leave
    the original LR_AUTO close intact so it runs after them on the
    success path.
    """
    scan_end = min(len(text), insert_at + _TRAILING_CLOSE_SCAN_BYTES)
    pos = insert_at
    # Skip whitespace and ``//`` line comments. We don't try to skip
    # ``/* … */`` block comments here — if Stage 5 ever generates
    # those between a request and its transaction close, they
    # signal "something happens here, don't presume safe to delete".
    while pos < scan_end:
        ch = text[pos]
        if ch in (" ", "\t", "\r", "\n"):
            pos += 1
            continue
        if text.startswith("//", pos):
            nl = text.find("\n", pos, scan_end)
            if nl == -1:
                return None
            pos = nl + 1
            continue
        break

    if pos >= scan_end:
        return None

    # The next non-whitespace, non-line-comment chunk MUST start with
    # ``lr_end_transaction("<txn_name>"`` for us to consider it.
    needle = f'lr_end_transaction("{txn_name}"'
    if not text.startswith(needle, pos):
        return None

    # Match the full LR_AUTO statement. We anchor the regex at the
    # line containing ``pos`` so trailing whitespace doesn't fool us.
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    if line_end == -1:
        line_end = len(text)
    line = text[line_start:line_end]
    m = _AUTO_END_TXN_RE.match(line)
    if not m:
        return None
    if m.group(1) != txn_name:
        return None

    # Include the trailing newline if present so the comment-out op
    # replaces a whole line and leaves spacing identical.
    end = line_end
    if end < len(text) and text[end] == "\n":
        end += 1
    return (line_start, end)


def _line_indent_at(text: str, offset: int) -> str:
    """Return the leading whitespace of the line containing ``offset``."""
    line_start = text.rfind("\n", 0, offset) + 1
    indent_chars: list[str] = []
    for ch in text[line_start:offset]:
        if ch in (" ", "\t"):
            indent_chars.append(ch)
        else:
            break
    return "".join(indent_chars) or "    "


_VALID_SCOPES = ("transaction", "request")


def _resolve_request_index(req: dict, enum_idx: int) -> int:
    """Pull the canonical request index out of a request dict, falling
    back to enumeration position when the upstream parser didn't stamp
    ``index`` (test fixtures, ad-hoc callers)."""
    idx = req.get("index")
    return enum_idx if idx is None else idx


def _request_is_well_formed(req: dict, text_len: int) -> bool:
    """Return ``True`` only when the request has a usable ``raw_span``
    that fits inside ``text``. Used by the eligibility pass so a
    malformed request never silently "claims" the last-in-transaction
    slot and starves a valid sibling out of its guard."""
    span = req.get("raw_span")
    if not isinstance(span, list) or len(span) != 2:
        return False
    s, e = int(span[0]), int(span[1])
    return 0 <= s <= e <= text_len


def _build_transaction_block_index(text: str,
                                   requests: list[dict]
                                   ) -> dict[int, int]:
    """Like ``build_transaction_index`` but keyed by positional block
    id instead of transaction name. Distinguishes two non-contiguous
    transactions that happen to share a name (rare in raw recordings,
    common after the user renames several originals onto the same
    final label) — each occurrence gets its own integer id, so the
    eligibility walk can flush at the real block boundary instead of
    coalescing them.

    Returns ``{request_index: block_id}``. Requests outside any
    transaction are absent from the dict (so callers can treat
    ``None`` as "no block").
    """
    out: dict[int, int] = {}
    if not requests:
        return out

    spans = sorted(
        ((int(r["raw_span"][0]), int(r["raw_span"][1]), r.get("index"))
         for r in requests
         if isinstance(r.get("raw_span"), list) and len(r["raw_span"]) == 2),
        key=lambda x: x[0],
    )

    open_block: int | None = None
    next_block_id = 0
    cursor = 0
    request_pos = 0

    for m in re.finditer(r'lr_(start|end)_transaction\(\s*"[^"]+', text):
        boundary_offset = m.start()
        while request_pos < len(spans) and spans[request_pos][0] < boundary_offset:
            sstart, _send, ridx = spans[request_pos]
            if ridx is not None and open_block is not None and sstart >= cursor:
                out[ridx] = open_block
            request_pos += 1

        cursor = m.end()
        if m.group(1) == "start":
            open_block = next_block_id
            next_block_id += 1
        else:
            open_block = None

    while request_pos < len(spans):
        sstart, _send, ridx = spans[request_pos]
        if ridx is not None and open_block is not None and sstart >= cursor:
            out[ridx] = open_block
        request_pos += 1

    return out


def _select_eligible_requests(text: str,
                              requests: list[dict],
                              skip_set: set[int],
                              txn_index: dict[int, str],
                              scope: str,
                              block_index: dict[int, int] | None = None,
                              ) -> tuple[list[tuple[int, int, dict, str | None]],
                                         dict]:
    """Pick which requests get a status guard, given the user-chosen
    scope. Returns ``(picked, breakdown)``:

      ``picked``    — list of ``(enum_idx, request_index, req, txn_name)``
                      tuples in original recording order.
      ``breakdown`` — counters for the summary so the manifest can
                      explain WHY each request that didn't get a guard
                      was passed over.

    Scopes
    ------
    ``"request"`` (legacy, opt-in)
        Every well-formed, non-skipped request gets a guard. This was
        the only behaviour pre-2026-06-18 and is still useful for
        scripts that have very few transactions.

    ``"transaction"`` (default)
        At most one guard per ``lr_start_transaction`` block: the
        LAST well-formed, non-skipped request in the block. Loose
        requests (not inside any transaction) are deliberately left
        unguarded — the user-facing complaint that motivated this
        change was "it is creating validation for many requests, I
        need only 1 in one transaction." If you need loose-request
        coverage, set ``scope: "request"`` in
        ``allowed_vars["status_guards"]``.

    Same-name re-used transactions
    ------------------------------
    Two non-contiguous transactions sharing a name (rare, but happens
    after the rename UI when the user maps multiple originals onto
    the same final label) are kept as SEPARATE blocks here — we walk
    the request stream in order and treat any change in
    ``txn_index[idx]`` as a block boundary, so each occurrence gets
    its own guard.
    """
    breakdown = {
        "explicit":          0,  # in skip_set (concurrent group, polling)
        "malformed":         0,  # raw_span missing or out-of-range
        "not_last_in_txn":   0,  # eligible but a later sibling won
        "loose":             0,  # outside any txn AND scope=transaction
    }
    text_len = len(text)

    if scope == "request":
        out: list[tuple[int, int, dict, str | None]] = []
        for enum_idx, req in enumerate(requests or []):
            ri = _resolve_request_index(req, enum_idx)
            if ri in skip_set:
                breakdown["explicit"] += 1
                continue
            if not _request_is_well_formed(req, text_len):
                breakdown["malformed"] += 1
                continue
            txn_name = txn_index.get(ri)
            out.append((enum_idx, ri, req, txn_name))
        return out, breakdown

    # scope == "transaction": walk in order, flush at each block
    # boundary. A "block" is a maximal run of consecutive requests
    # belonging to the SAME ``lr_start_transaction`` occurrence. We
    # detect boundaries by ``block_index`` (positional id from
    # ``_build_transaction_block_index``) when available so two
    # non-contiguous transactions that share a name still flush
    # correctly. Falling back to ``txn_index`` name comparison is a
    # safety net for callers that don't supply a block index.
    picked: list[tuple[int, int, dict, str | None]] = []
    block_key: object = None  # current block's identity (int id, or name)
    block_txn_name: str | None = None
    block_last: tuple[int, int, dict, str | None] | None = None
    block_runners_up: int = 0

    def flush_block() -> None:
        nonlocal block_runners_up
        if block_last is not None and block_txn_name is not None:
            picked.append(block_last)
            breakdown["not_last_in_txn"] += block_runners_up
        elif block_key is None and block_runners_up:
            breakdown["loose"] += block_runners_up
        block_runners_up = 0

    use_block_ids = block_index is not None

    for enum_idx, req in enumerate(requests or []):
        ri = _resolve_request_index(req, enum_idx)
        txn_name = txn_index.get(ri)
        # Boundary key: positional block id (best) → name → None
        if use_block_ids:
            cur_key: object = block_index.get(ri)
        else:
            cur_key = txn_name

        if cur_key != block_key:
            flush_block()
            block_key = cur_key
            block_txn_name = txn_name if cur_key is not None else None
            block_last = None

        if ri in skip_set:
            breakdown["explicit"] += 1
            continue
        if not _request_is_well_formed(req, text_len):
            breakdown["malformed"] += 1
            continue
        if cur_key is None:
            # Loose request — counted at flush time so the breakdown
            # distinguishes "loose" from "block had eligible requests
            # but we picked the latest".
            block_runners_up += 1
            continue

        if block_last is not None:
            block_runners_up += 1
        block_last = (enum_idx, ri, req, txn_name)

    flush_block()
    return picked, breakdown


def inject_status_guards(text: str,
                         requests: list[dict],
                         *,
                         settings: dict | None = None,
                         skip_indexes: Iterable[int] | None = None,
                         transaction_index: dict[int, str] | None = None,
                         literal_to_param: dict[str, str] | None = None
                         ) -> tuple[list[tuple[int, int, str]], dict]:
    """Build the list of insertion ops that add a status guard after
    each request's closing ``LAST);``.

    ``text`` is the current Action.c (after Stage 5's primary mutation
    pass — but before ops have been applied; we work on offsets
    relative to ``text``). ``requests`` is ``parsed.requests``.

    Returns ``(ops, summary)`` rather than mutating in place: Stage 5's
    canonical ops loop applies them alongside the save_param /
    replacement / Mode=HTML ops in a single reverse-offset pass.

    Scope of the guards
    -------------------
    Controlled by ``settings["scope"]``:

      * ``"transaction"`` (default) — one guard per
        ``lr_start_transaction`` block, on the LAST eligible request.
        This is what the user-reported 2026-06-18 complaint asked for:
        "it is creating validation for many requests. I need only 1 in
        one transaction."
      * ``"request"`` — legacy per-request behaviour, useful for
        scripts that don't wrap their calls in transactions.

    Unrecognised scope values fall back to ``"transaction"`` with a
    note in ``summary["scope_warning"]``.

    ``summary`` shape (everything the UI / manifest needs):
        {
          "enabled":   bool,
          "scope":     "transaction" | "request",
          "emitted":   int,
          "skipped":   int,
          "skipped_breakdown": {
              "explicit":        int,  # concurrent groups, polling loops
              "malformed":       int,  # raw_span missing/out-of-range
              "not_last_in_txn": int,  # had a later sibling in same txn
              "loose":           int,  # outside any txn AND scope=txn
              "no_end_marker":   int,  # request body missing LAST);
          },
          "by_mode":   {"strict": N, "lenient": N, "custom": N},
          "details":   [{"request_index": ..., "step_name": ...,
                         "transaction": ..., "mode": ...,
                         "expected_codes": [...]}],
        }
    """
    settings = settings or {}
    skip_set = set(skip_indexes or [])
    txn_index = transaction_index or {}

    raw_scope = settings.get("scope", "transaction")
    scope = raw_scope if raw_scope in _VALID_SCOPES else "transaction"

    summary: dict = {
        "enabled":            bool(settings.get("enabled", True)),
        "scope":              scope,
        "emitted":            0,
        "skipped":            0,
        "skipped_breakdown":  {
            "explicit":        0,
            "malformed":       0,
            "not_last_in_txn": 0,
            "loose":           0,
            "no_end_marker":   0,
        },
        "by_mode":            {"strict": 0, "lenient": 0, "custom": 0},
        "details":            [],
        # Count of trailing ``lr_end_transaction(name, LR_AUTO)``
        # lines we commented out + replaced with an in-guard
        # ``LR_PASS`` close. Surfaced in the manifest so users
        # can audit the "single close per path" rewrite.
        "auto_closes_suppressed": 0,
    }
    if scope != raw_scope:
        summary["scope_warning"] = (
            f"unknown scope {raw_scope!r}; falling back to 'transaction'"
        )

    if not summary["enabled"]:
        return ([], summary)

    # Lazily build a transaction index when the caller didn't supply
    # one — scope='transaction' depends on knowing each request's open
    # txn name, and per-request _find_open_transaction calls in the
    # eligibility pass would be O(R*N).
    if scope == "transaction" and not txn_index and requests:
        try:
            txn_index = build_transaction_index(text, requests)
        except Exception:                              # pragma: no cover
            txn_index = {}

    # Build a positional block index too — same cost, but lets the
    # eligibility walk distinguish two ``lr_start_transaction`` blocks
    # that share a name (which happens after the rename UI maps
    # several originals onto a single label).
    block_index: dict[int, int] | None = None
    if scope == "transaction" and requests:
        try:
            block_index = _build_transaction_block_index(text, requests)
        except Exception:                              # pragma: no cover
            block_index = None

    eligible, breakdown = _select_eligible_requests(
        text, requests or [], skip_set, txn_index, scope,
        block_index=block_index,
    )
    for k, v in breakdown.items():
        summary["skipped_breakdown"][k] += v

    ops: list[tuple[int, int, str]] = []

    for enum_idx, idx, req, txn_name_hint in eligible:
        span = req.get("raw_span")
        span_start, span_end = int(span[0]), int(span[1])

        # Find the ``LAST);`` that closes THIS request. Search forward
        # from span_start, stop at the first hit before span_end + a
        # tiny slack window (some recorders trail the closing parens
        # on the next line so the strict span end may sit on the
        # ``LAST`` token itself).
        slack_end = min(len(text), span_end + 80)
        m = _END_OF_CALL_RE.search(text, span_start, slack_end)
        if not m:
            summary["skipped_breakdown"]["no_end_marker"] += 1
            continue

        insert_at = m.end()
        # Use the txn hint computed during eligibility selection when
        # we have it (scope=transaction always does); otherwise fall
        # back to a fresh scan. The fresh scan path is only hit for
        # scope=request when ``transaction_index`` wasn't supplied.
        txn_name = txn_name_hint
        if txn_name is None:
            txn_name = txn_index.get(idx)
        if txn_name is None:
            txn_name = _find_open_transaction(text, insert_at)

        step_name = req.get("step_name") or f"request_{idx if idx is not None else '?'}"
        mode, expected = _resolve_step_settings(step_name, settings)
        indent = _line_indent_at(text, span_start)

        # Decide whether this guard owns the transaction's close. We
        # only suppress the trailing ``lr_end_transaction(name,
        # LR_AUTO)`` (and emit our own ``LR_PASS`` inside the guard
        # block) when the guard sits AT the literal last request of
        # the transaction. The detector returns the close's line span
        # only when there's nothing but whitespace / line-comments
        # between the guard and the AUTO close. Slid-up guards leave
        # the AUTO close alone — there are still requests pending
        # downstream that need to fire on the success path.
        suppress_span: tuple[int, int] | None = None
        if txn_name:
            suppress_span = _find_trailing_auto_close(text, insert_at, txn_name)

        snippet = _build_guard_snippet(
            step_name, txn_name, indent, mode, expected,
            literal_to_param=literal_to_param,
            request_index=idx,
            emit_pass_close=suppress_span is not None,
        )
        # Prepend a leading newline so the guard sits on its own line
        # below the ``LAST);`` instead of glued onto it.
        ops.append((insert_at, 0, "\n" + snippet))

        if suppress_span is not None:
            close_start, close_end = suppress_span
            original_line = text[close_start:close_end]
            stripped = original_line.rstrip("\n")
            trailing_nl = original_line[len(stripped):]
            # Preserve the source indent and place ``//`` BEFORE the
            # statement (after the indent) so the output reads like
            # standard C/C++ commented code:
            #     <indent>// lr_end_transaction(...);  // suppressed by …
            # This also means a script reviewer can re-enable the
            # legacy double-close behaviour by simply removing the
            # ``// `` prefix from the body — no whitespace fiddling.
            indent_match = re.match(r'[ \t]*', stripped)
            line_indent = indent_match.group(0) if indent_match else ''
            body = stripped[len(line_indent):]
            commented = (
                f"{line_indent}// {body}"
                + "  // suppressed by status-guard (LR_PASS emitted in guard above)"
                + trailing_nl
            )
            ops.append((close_start, close_end - close_start, commented))
            summary["auto_closes_suppressed"] += 1

        summary["emitted"] += 1
        summary["by_mode"][mode] = summary["by_mode"].get(mode, 0) + 1
        summary["details"].append({
            "request_index":   idx,
            "step_name":       step_name,
            "transaction":     txn_name,
            "mode":            mode,
            "expected_codes":  (
                sorted(expected) if mode == "custom" else
                ("any 1xx/2xx/3xx" if mode == "strict" else "any")
            ),
            # Emit per-request bookkeeping so the manifest tells the
            # user, on a step-by-step basis, whether the guard owns
            # the transaction close (suppressed=True) or fell back
            # to the legacy double-close pattern.
            "suppressed_auto_close": suppress_span is not None,
        })

    summary["skipped"] = sum(summary["skipped_breakdown"].values())
    return (ops, summary)


def build_transaction_index(text: str,
                            requests: list[dict]) -> dict[int, str]:
    """Walk Action.c once and return ``{request_index: open_txn_name}``
    for every request whose ``raw_span`` falls inside an open
    ``lr_start_transaction`` block. Cheap O(N+R) instead of running
    ``_find_open_transaction`` (which is O(R*N)) per request.

    Built as a public helper because Stage 5 already has both
    ``text`` and ``requests`` in hand and can reuse the index for
    other future stage features (transaction renaming, per-txn
    metrics, etc.)."""
    out: dict[int, str] = {}
    if not requests:
        return out

    spans = sorted(
        ((int(r["raw_span"][0]), int(r["raw_span"][1]), r.get("index"))
         for r in requests
         if isinstance(r.get("raw_span"), list) and len(r["raw_span"]) == 2),
        key=lambda x: x[0],
    )

    open_name: str | None = None
    cursor = 0
    request_pos = 0

    for m in re.finditer(r'lr_(start|end)_transaction\(\s*"([^"]+)"', text):
        boundary_offset = m.start()

        # Attribute every request whose span starts before this
        # boundary (and after our last cursor) to the currently-open
        # txn name (which may be None for pre-bootstrap requests).
        while request_pos < len(spans) and spans[request_pos][0] < boundary_offset:
            sstart, _send, ridx = spans[request_pos]
            if ridx is not None and open_name is not None and sstart >= cursor:
                out[ridx] = open_name
            request_pos += 1

        kind = m.group(1)
        name = m.group(2)
        cursor = m.end()
        if kind == "start":
            open_name = name
        else:
            if open_name == name:
                open_name = None

    # Tail — requests after the last txn boundary inherit the final
    # open_name (which is typically None because the script closes
    # its last transaction before vuser_end).
    while request_pos < len(spans):
        sstart, _send, ridx = spans[request_pos]
        if ridx is not None and open_name is not None and sstart >= cursor:
            out[ridx] = open_name
        request_pos += 1

    return out
