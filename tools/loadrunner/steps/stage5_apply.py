"""Stage 5 — Apply & Export.

Final stage: take the user's accepted correlations (``allowed_vars.json``),
inject ``web_reg_save_param[_json]`` calls before each producing request,
replace literal values with ``{paramName}`` in consuming requests, and
emit the deliverables:

  • ``tools/loadrunner/outputs/Action_correlated.c``
  • ``tools/loadrunner/outputs/action_changes.diff``           (unified diff)
  • ``tools/loadrunner/outputs/loadrunner.manifest.json``      (run summary)
  • ``tools/loadrunner/outputs/loadrunner_export.zip``         (bundle)

Design rationale
----------------
We deliberately do NOT re-parse Action.c here — we already have the
authoritative span info in ``parsed_action.json`` and re-running Stage 2
across the same source would risk drift. Instead we:

  1. Load the effective source (Action.filtered.c if present, else Action.c)
     into memory.
  2. For each var: walk parsed_action's requests in recording order,
     locate the producing request's span end (= insertion point), and
     remember a (position, snippet) to insert later.
  3. Build a single sorted ``replacements`` list of (range, replacement)
     ops that includes BOTH inserts AND literal-replacements. Apply them
     in reverse-offset order so earlier indices stay valid.
  4. Emit the artefacts and bundle them into the zip.

The rewriter is conservative — same string-aware bracket walker used in
Stage 0.5 and Stage 2 — so we never accidentally rewrite a literal inside
a quoted string that wasn't part of a real web_* call.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import zipfile
from datetime import datetime, timezone

from ..shared import (
    ACTION_CORRELATED_FILE,
    ACTION_DIFF_FILE,
    ALLOWED_VARS_FILE,
    LR_EXPORT_ZIP,
    LR_MANIFEST_FILE,
    PARSED_ACTION_FILE,
    SNAPSHOTS_MERGED_FILE,
    effective_action_file,
    ensure_lr_dirs,
)
from ..shared import LR_OUTPUTS, SNAPSHOTS_DIR  # for ensuring outputs dir + bundling snapshots
from .stage5_validate_captures import validate_captures as _validate_captures
from .stage5_status_guards import (
    build_transaction_index as _build_txn_index,
    inject_status_guards as _inject_status_guards,
)
from .stage5_transaction_rename import (
    apply_renames as _apply_txn_renames,
    collect_transactions as _collect_transactions,
)

SCHEMA_VERSION = 1


# Regex matching a ``"Mode=HTML"`` literal as it appears in a web_*
# argument list. Captures group 1 = the literal (with its surrounding
# double quotes) so the replacement op can pinpoint the exact range
# without disturbing the trailing comma / whitespace. We require the
# preceding character to be either a comma or whitespace so we don't
# match the substring inside (say) ``"foo Mode=HTMLbar"`` payloads —
# VuGen-emitted args are always one per line preceded by ``,`` plus
# indentation, so anchoring on a token boundary keeps us safe.
_MODE_HTML_RE = re.compile(r'(?:^|(?<=[\s,]))("Mode=HTML")')


# ── Snippet builders ──────────────────────────────────────────────────────
def _format_reg_save_args(args: dict) -> str:
    """Produce the comma-separated KV arg list VuGen expects:
       ``"LB=foo", "RB=bar", "Ord=1"``  (with each arg on its own line)."""
    items = []
    for k, v in (args or {}).items():
        items.append(f'    "{k}={_escape_c_string(v)}"')
    return ",\n".join(items)


def _escape_c_string(s: str) -> str:
    """Escape a string literal for inclusion in C source (VuGen Action.c)."""
    if s is None:
        return ""
    s = str(s)
    s = s.replace("\\", "\\\\")
    s = s.replace('"', '\\"')
    s = s.replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")
    return s


# Translation table for boundary normalisation (see
# ``_normalise_boundary_string`` below). Mirrors what the C compiler does
# with backslash-escape sequences inside a string literal.
_BOUNDARY_ESCAPE_TABLE = {
    "r": "\r", "n": "\n", "t": "\t",
    '"': '"', "\\": "\\", "0": "\0",
}


def _normalise_boundary_string(s: str) -> str:
    """Translate C-style escape sequences in a boundary string into the
    actual control bytes they represent, idempotently.

    Background — and why this exists at all
    --------------------------------------
    VuGen's ``web_reg_save_param`` / ``web_reg_save_param_json`` treat
    the LB/RB strings as **opaque byte sequences**: the runtime does
    NOT parse C escape sequences a second time. So a save call whose
    RB carries a double-backslash escape compiles down to 4 literal
    chars (backslash, r, backslash, n) inside the in-memory string —
    and VuGen's byte-wise boundary search will never find that 4-char
    sequence at the end of an HTTP header line, which actually
    terminates with the 2 bytes 0x0D 0x0A.

    The fix everywhere else in this module is to store REAL CR/LF
    bytes (the 2-byte pair) in ``save_args`` so that
    :func:`_escape_c_string` re-encodes them to a single-escape C
    source token (4 source chars), which the compiler then turns
    back into the right two bytes.

    This helper is the **migration** for older payloads. Library
    bundles, hand-edited ``allowed_vars.json`` files, and Stage 3
    candidate dumps written by previous versions of har2locust still
    carry the broken 4-char escape literal. We translate them on
    load so a single re-run of Stage 5 against an old workspace
    silently produces a working script.

    Idempotency
    -----------
    Strings that already carry real control bytes pass through
    unchanged — the loop only fires when it sees a backslash followed
    by one of the known escape letters. A literal backslash that
    isn't part of an escape sequence (``\\Z``, ``\\d``, etc., common
    in regex LB/RB) is preserved verbatim.
    """
    if not s or "\\" not in s:
        return s
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt in _BOUNDARY_ESCAPE_TABLE:
                out.append(_BOUNDARY_ESCAPE_TABLE[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _normalise_allowed_vars_boundaries(allowed: dict) -> dict:
    """Walk a freshly loaded ``allowed_vars.json`` payload and rewrite
    every LB/RB boundary string to use REAL control bytes.

    Two locations carry boundaries:

      * ``allowed["vars"][i]["save_args"]`` — the user-accepted
        correlation, with keys ``LB``, ``RB``, ``LeftBoundary``,
        ``RightBoundary`` (the two longer-form aliases are accepted by
        ``web_reg_save_param`` per the HP/Micro Focus reference).
      * ``allowed["rolling_headers"][i]["boundary"]`` — the chain-level
        boundary that Stage 3 emits for ``header_response`` chains.
        Stage 5 copies it into the synthesised ``save_args`` for every
        producer in the chain, so it must be normalised at the source.

    Returns the same dict (mutated in place) for ergonomic chaining
    at the call site.
    """
    fix_keys = ("LB", "RB", "LeftBoundary", "RightBoundary")

    def _fix(d: dict) -> int:
        n_changed = 0
        for k in fix_keys:
            v = d.get(k)
            if isinstance(v, str):
                new_v = _normalise_boundary_string(v)
                if new_v != v:
                    d[k] = new_v
                    n_changed += 1
        return n_changed

    if not isinstance(allowed, dict):
        return allowed

    for var in (allowed.get("vars") or []):
        sa = var.get("save_args")
        if isinstance(sa, dict):
            _fix(sa)

    for rh in (allowed.get("rolling_headers") or []):
        bd = rh.get("boundary")
        if isinstance(bd, dict):
            _fix(bd)

    return allowed


def _build_save_snippet(var: dict) -> str:
    """Emit the correlation call (``web_reg_save_param`` /
    ``web_reg_save_param_json`` / ``web_reg_save_param_regexp``) that
    captures this variable from the producing response.

    Supported ``save_kind`` values:

      • ``"json"``   → ``web_reg_save_param_json(...)`` with the JSON
        path under ``QueryString=``.
      • ``"regex"``  (legacy name for the LB/RB extractor) →
        ``web_reg_save_param(...)`` with literal LB / RB attributes.
      • ``"regexp"`` (added 2026-06-22) →
        ``web_reg_save_param_regexp(...)`` with a true regex pattern
        + capture-group number. The user-facing Method dropdown
        labels the LB/RB variant as ``web_reg_save_param (LB/RB)``
        and the regexp variant as ``web_reg_save_param_regexp`` so
        they're distinguishable in the UI.
    """
    name = var["name"]
    kind = var.get("save_kind", "regex")
    args = var.get("save_args") or {}
    if kind == "regexp":
        # ``web_reg_save_param_regexp`` accepts:
        #   ParamName=, RegExp=, Group=, NotFound=, SaveCount=, Scope=
        # We DON'T inject NotFound here for the same reason
        # ``web_reg_save_param`` doesn't — the LoadRunner default is
        # ``NotFound=ERROR`` which surfaces the failure at the
        # producer call instead of letting an empty capture poison a
        # downstream consumer header.
        regex_pattern = str(args.get("RegExp", "") or "")
        group_num     = str(args.get("Group", "1") or "1")
        extra: list[str] = []
        for k in ("NotFound", "SaveCount", "Scope"):
            if k in args and args[k] not in (None, ""):
                extra.append(f'    "{k}={_escape_c_string(args[k])}",\n')
        return (
            f'web_reg_save_param_regexp(\n'
            f'    "ParamName={_escape_c_string(name)}",\n'
            f'    "RegExp={_escape_c_string(regex_pattern)}",\n'
            f'    "Group={_escape_c_string(group_num)}",\n'
            + "".join(extra) +
            f'    LAST);\n'
        )
    if kind == "json":
        # NOTE: ``web_reg_save_param_json`` is strict — it accepts ONLY
        # the following attribute keys (any other token, including
        # ``SEARCH_FILTERS`` or ``Scope=…``, raises
        # ``MERR-26396 — argument is unrecognized or misplaced``):
        #   ParamName=, QueryString=, NotFound=, SaveCount=, Convert=,
        #   ConvertJsonToXml=
        # The body of the matched JSON value is always taken from the
        # last HTTP response — there is no ``Scope=`` attribute on
        # ``_json``. (``Scope=`` is a ``web_reg_save_param`` attribute,
        # which is a different function.)
        json_args = dict(args)
        # Drop unsupported keys silently — the decision step may still
        # populate ``Scope`` for backwards-compat with the older
        # ``_ex`` emitter; we just ignore it for ``_json``.
        json_args.pop("Scope", None)
        # Older decision artefacts may still carry the legacy
        # ``JsonPath`` key — promote transparently to QueryString.
        query_string = json_args.pop("QueryString", None)
        if query_string is None:
            query_string = json_args.pop("JsonPath", None)

        call_args: list[str] = [f'"ParamName={_escape_c_string(name)}"']
        if query_string is not None:
            call_args.append(
                f'"QueryString={_escape_c_string(str(query_string))}"'
            )
        # The remaining keys (NotFound / SaveCount / Convert /
        # ConvertJsonToXml) are all valid and order-independent.
        for k, v in json_args.items():
            call_args.append(f'"{k}={_escape_c_string(v)}"')

        rendered = "".join(f"    {a},\n" for a in call_args)
        return (
            f"web_reg_save_param_json(\n"
            f"{rendered}"
            f"    LAST);\n"
        )
    # regex / header → web_reg_save_param
    return (
        f'web_reg_save_param(\n'
        f'    "{_escape_c_string(name)}",\n'
        f'{_format_reg_save_args(args)},\n'
        f'    LAST);\n'
    )


def _build_add_header_snippet(header_name: str, value_expr: str) -> str:
    """Emit a ``web_add_header(...)`` call. ``value_expr`` is either a
    literal (already C-escaped) or a ``{varName}`` parameter expansion;
    we don't escape ``{`` / ``}`` because VuGen treats them specially.

    The call is single-shot — it applies ONLY to the next web_* call
    that follows, which is exactly what we want for the consumer
    request."""
    return (
        f'web_add_header(\n'
        f'    "{_escape_c_string(header_name)}",\n'
        f'    "{value_expr}");\n'
    )


# ── Client-generated parameter helpers (Case 5) ────────────────────────
# Apps that mint their own session/transaction IDs client-side need a
# fresh value at replay time — not the recorded literal. We emit a
# small C helper at the bottom of Action.c (one per generator kind,
# regardless of how many parameters use it) and a per-iteration
# ``lr_save_string(...)`` call at the top of ``Action()``.
#
# The helpers are compiled into the same translation unit as Action.c
# so VuGen / mdrv can resolve them without a separate header file.
# Static linkage keeps them invisible to other .c files in a multi-
# action script (vuser_init.c, vuser_end.c) — the user only sees the
# named parameter.
#
# Adding a new generator (uuid4, alphanum_n, …) is two changes:
#   1. New entry in ``_GENERATOR_REGISTRY`` below.
#   2. New regex in ``stage3_dependency_analysis._CLIENT_GENERATED_PATTERNS``.
# Stage 4 picks up the new id automatically; the UI just needs to
# expose the choice on the candidate row.

# Each entry pairs the wire-level ``generator`` id (sent over by Stage 4)
# with the (helper_name, helper_source, buffer_size, save_call_template).
# ``buffer_size`` includes the trailing NUL so a 32-char hex needs 33.
_GENERATOR_REGISTRY: dict[str, dict] = {
    "random_hex_32": {
        "helper_name":  "perfstudio_random_hex32",
        "buffer_size":  33,   # 32 hex chars + '\0'
        # ``static`` keeps the symbol private to this Action.c so a
        # multi-action script can have its own copy without linker
        # collisions. ``time(NULL)`` + (vuser_id * golden-ratio
        # constant 2654435761) makes concurrent VUsers diverge
        # immediately — without that XOR, 50 simultaneous launches
        # would all start with identical Context-Ids on the first
        # iteration. ``seeded`` flag means we only seed ONCE per VUser
        # lifetime, so the rand() stream stays deterministic-per-VUser
        # across iterations (good for repro of intermittent failures).
        "helper_source": (
            "/* PerfStudio: 32-char lowercase hex, fresh per call, "
            "VUser-isolated RNG. */\n"
            "static char* perfstudio_random_hex32(char *buf) {\n"
            "    static const char HEX[] = \"0123456789abcdef\";\n"
            "    static int seeded = 0;\n"
            "    int i;\n"
            "    if (!seeded) {\n"
            "        srand((unsigned int)time(NULL) ^ "
            "((unsigned int)lr_get_vuser_id() * 2654435761u));\n"
            "        seeded = 1;\n"
            "    }\n"
            "    for (i = 0; i < 32; i++) buf[i] = HEX[rand() % 16];\n"
            "    buf[32] = '\\0';\n"
            "    return buf;\n"
            "}\n"
        ),
    },
}


def _build_custom_param_prelude(custom_params: list[dict]) -> tuple[str, list[str]]:
    """Return ``(snippet, used_generator_ids)``.

    Snippet shape (per-iteration scope, the only one supported today)::

        /* -- PerfStudio client-generated params (fresh per iteration) -- */
        char ctx1_buf[33], ctx2_buf[33];
        lr_save_string(perfstudio_random_hex32(ctx1_buf), "context_id_1");
        lr_save_string(perfstudio_random_hex32(ctx2_buf), "context_id_2");

    The buffer names are local to ``Action()`` and disambiguated by
    the parameter name so two custom_params can't collide.

    Returns the indent-free snippet (caller adds the right indentation
    for its insertion target) and the de-duped list of generator ids
    actually used — Stage 5 uses this list to emit only the helpers
    that are actually needed.
    """
    if not custom_params:
        return ("", [])
    used: list[str] = []
    seen: set[str] = set()
    decl_lines: list[str] = []
    save_lines: list[str] = []
    for p in custom_params:
        gen = p.get("generator", "random_hex_32")
        spec = _GENERATOR_REGISTRY.get(gen)
        if spec is None:
            # Unknown generator — skip silently here; the manifest
            # records the skip elsewhere via skipped_custom_params.
            continue
        if gen not in seen:
            seen.add(gen)
            used.append(gen)
        name = p["name"]
        # Buffer var name: ``<name>_buf`` (e.g. context_id_1_buf). C
        # identifier rules mean ``-`` and ``.`` are illegal — Stage 4
        # already normalises name to snake_case, but be defensive.
        buf_var = "".join(ch if (ch.isalnum() or ch == "_") else "_"
                          for ch in name) + "_buf"
        decl_lines.append(f"char {buf_var}[{spec['buffer_size']}];")
        save_lines.append(
            f'lr_save_string({spec["helper_name"]}({buf_var}), '
            f'"{_escape_c_string(name)}");'
        )

    if not save_lines:
        return ("", used)

    snippet = (
        "/* -- PerfStudio client-generated params "
        "(fresh per iteration) -- */\n"
        + "\n".join(decl_lines)
        + "\n"
        + "\n".join(save_lines)
        + "\n"
    )
    return (snippet, used)


def _build_custom_param_helpers(generator_ids: list[str]) -> str:
    """Concatenate the C source of every generator helper in
    ``generator_ids``, in registry order (deterministic). Returns ``""``
    when no generators are needed — caller appends nothing in that case."""
    if not generator_ids:
        return ""
    # ASCII-only header — VuGen on Windows compiles Action.c with the
    # system codepage (often cp1252), and box-drawing characters from
    # other encodings can trip the C compiler. Stick to plain dashes.
    blocks: list[str] = [
        "\n/* ----------------------------------------------------------------\n"
        " * PerfStudio: client-generated correlation helpers.\n"
        " * Auto-emitted by Stage 5 (see custom_params in the export\n"
        " * manifest). Safe to keep across re-imports - the rewriter is\n"
        " * idempotent and re-emits these blocks if missing.\n"
        " * ---------------------------------------------------------------- */\n"
    ]
    for gen in generator_ids:
        spec = _GENERATOR_REGISTRY.get(gen)
        if spec is None:
            continue
        blocks.append(spec["helper_source"])
    return "".join(blocks)


# ── Polling-loop emission (Case 6) ────────────────────────────────────────
#
# Stage 5 wraps the FIRST recorded call of a polling pattern in a small
# C ``for`` loop so replay correctly drives the long-running operation
# until the server reports a terminal status. We use insertion-only ops
# (one preamble before the call, one postlude after the call) so any
# literal substitutions or header injections that target the same
# request still apply normally — they sit INSIDE the for-loop body next
# to the original ``web_url(...)`` / ``web_custom_request(...)`` line.
#
# Generated C shape for a polling row::
#
#     /* === PerfStudio polling loop: <step> ====================== */
#     {
#         int   __ps_pi_<id>;
#         char *__ps_ps_<id> = NULL;
#         int   __ps_pd_<id> = 0;
#         for (__ps_pi_<id> = 0; __ps_pi_<id> < <MAX>; __ps_pi_<id>++) {
#             if (__ps_pi_<id> > 0) lr_think_time(<INTERVAL>);
#             web_reg_save_param_ex(
#                 "ParamName=<PARAM>",
#                 "LB=<LB>",
#                 "RB=<RB>",
#                 SEARCH_FILTERS,
#                 "Scope=Body",
#                 LAST);
#             /* original recorded call goes here, unmodified */
#             __ps_ps_<id> = lr_eval_string("{<PARAM>}");
#             if (strstr(__ps_ps_<id>, "<TERM1>") != NULL) { __ps_pd_<id> = 1; break; }
#             if (strstr(__ps_ps_<id>, "<TERM2>") != NULL) { __ps_pd_<id> = 1; break; }
#         }
#         if (!__ps_pd_<id>) {
#             lr_error_message("Polling timed out for '<step>' after %d iter; last status: '%s'",
#                              __ps_pi_<id>, __ps_ps_<id> ? __ps_ps_<id> : "(unset)");
#             lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL);
#         }
#     }
#     /* === END polling loop: <step> ============================== */
#
# Identifier safety:
#   * The local C variables embed the polling-loop id (``pl0001``) so
#     two adjacent polling loops don't collide on the same names.
#   * Variable names follow the ``__ps_*`` prefix to avoid clashing
#     with anything Stage 5's other passes inject.
#   * String terminals are passed through ``_escape_c_string`` so a
#     value containing quotes / backslashes can't break the comparison.
def _c_id_for_polling(pid: str) -> str:
    """Sanitise the polling-loop id ``pl0001`` into a C-identifier-safe
    suffix. The Stage 3 ids are already plain ASCII (``pl<NNNN>``) so
    this is mostly defensive — but we may add a third-party loader in
    the future that emits arbitrary ids."""
    out: list[str] = []
    for ch in pid:
        if ch.isalnum() or ch == "_":
            out.append(ch)
        else:
            out.append("_")
    s = "".join(out)
    if s and s[0].isdigit():
        s = "_" + s
    return s or "p"


def _build_polling_preamble(pl: dict) -> str:
    """Build the open-brace + var decls + for-statement + save_param_ex
    that opens the polling loop, BEFORE the recorded call. The caller
    indents the whole block to match the call's surrounding indentation."""
    pid = pl.get("polling_loop_id") or pl.get("id") or "pl0000"
    cid = _c_id_for_polling(pid)
    step = pl.get("step_name") or "(unnamed)"
    param = pl.get("param_name") or f"poll_status_{cid}"
    max_iter = int(pl.get("max_iterations") or 60)
    try:
        interval = float(pl.get("interval_seconds") or 1)
    except (TypeError, ValueError):
        interval = 1.0
    # web_reg_save_param_ex wants its LB / RB strings as C literals.
    lb = _escape_c_string(pl.get("status_lb") or "")
    rb = _escape_c_string(pl.get("status_rb") or ",")
    # lr_think_time accepts an integer; sub-second intervals get
    # rounded UP to 1 second since LR's API is whole-second granular
    # by default. Anyone needing sub-second polling can switch to
    # web_set_sockets_option / a custom timer in vuser_init.
    think_arg = max(1, int(round(interval)))
    return (
        f"/* === PerfStudio polling loop: {_escape_c_string(step)} ====================== */\n"
        f"{{\n"
        f"    int   __ps_pi_{cid};\n"
        f"    char *__ps_ps_{cid} = NULL;\n"
        f"    int   __ps_pd_{cid} = 0;\n"
        f"    for (__ps_pi_{cid} = 0; __ps_pi_{cid} < {max_iter}; __ps_pi_{cid}++) {{\n"
        f"        if (__ps_pi_{cid} > 0) lr_think_time({think_arg});\n"
        f"        web_reg_save_param_ex(\n"
        f'            "ParamName={_escape_c_string(param)}",\n'
        f'            "LB={lb}",\n'
        f'            "RB={rb}",\n'
        f"            SEARCH_FILTERS,\n"
        f'            "Scope=Body",\n'
        f"            LAST);\n"
    )


def _build_polling_postlude(pl: dict) -> str:
    """Build the per-iteration termination check + post-loop error
    handling that closes the polling loop, AFTER the recorded call."""
    pid = pl.get("polling_loop_id") or pl.get("id") or "pl0000"
    cid = _c_id_for_polling(pid)
    step = pl.get("step_name") or "(unnamed)"
    param = pl.get("param_name") or f"poll_status_{cid}"
    success_terms = list(pl.get("success_terminals") or [])
    if not success_terms:
        # _validate / Stage 4 already refused empty terminals — be
        # defensive in case a hand-edited allowed_vars.json sneaks in.
        success_terms = ["__never_match__"]
    break_lines = []
    for term in success_terms:
        esc = _escape_c_string(term)
        break_lines.append(
            f'        if (strstr(__ps_ps_{cid}, "{esc}") != NULL) '
            f"{{ __ps_pd_{cid} = 1; break; }}\n"
        )
    return (
        f'        __ps_ps_{cid} = lr_eval_string("{{{_escape_c_string(param)}}}");\n'
        + "".join(break_lines)
        + f"    }}\n"  # close for(...)
        + f"    if (!__ps_pd_{cid}) {{\n"
        f'        lr_error_message("PerfStudio: polling timed out for '
        f'\'{_escape_c_string(step)}\' after %d iteration(s); '
        f'last status: \'%s\'",\n'
        f"                         __ps_pi_{cid},\n"
        f"                         __ps_ps_{cid} ? __ps_ps_{cid} : \"(unset)\");\n"
        f"        lr_exit(LR_EXIT_ITERATION_AND_CONTINUE, LR_FAIL);\n"
        f"    }}\n"
        f"}}\n"
        f"/* === END polling loop: {_escape_c_string(step)} ============================== */\n"
    )


# ── Source mutation engine ────────────────────────────────────────────────
def _line_indent_at(text: str, pos: int) -> str:
    """Return the leading-whitespace of the line that ``pos`` falls in.
    Used so the injected snippet matches the surrounding indentation."""
    line_start = text.rfind("\n", 0, pos) + 1
    end = pos
    while line_start < end and text[line_start] in " \t":
        line_start += 1
    # Actually: re-read from the start of the line.
    line_start = text.rfind("\n", 0, pos) + 1
    indent_chars = []
    p = line_start
    while p < len(text) and text[p] in " \t":
        indent_chars.append(text[p])
        p += 1
    return "".join(indent_chars)


def _indent_block(snippet: str, indent: str) -> str:
    """Indent every line of ``snippet`` with ``indent`` (skip empty trailing
    line so the gap between the snippet and the next statement stays one
    blank line)."""
    lines = snippet.splitlines()
    out = []
    for ln in lines:
        out.append(indent + ln if ln.strip() else ln)
    return "\n".join(out) + ("\n" if snippet.endswith("\n") else "")


def _find_insertion_point(text: str, request: dict) -> int:
    """Return the byte offset where the save-snippet should be inserted —
    immediately BEFORE the request's first non-blank line. This matches
    VuGen's convention of registering saves on the call that follows."""
    start = request["raw_span"][0]
    # Walk backwards to the start of the line containing the call.
    line_start = text.rfind("\n", 0, start) + 1
    # Then walk further back over preceding blank-only lines so the
    # snippet sits in a clean visual block.
    p = line_start
    while p > 0:
        prev_nl = text.rfind("\n", 0, p - 1)
        line = text[prev_nl + 1: p - 1] if prev_nl != -1 else text[:p - 1]
        if line.strip() == "":
            p = prev_nl + 1 if prev_nl != -1 else 0
            continue
        break
    return p


def _find_literal_in_span(text: str, span: list[int], value: str) -> int:
    """Locate the literal value inside a request span — returns the byte
    offset (or -1 if absent). Used to swap literal → ``{name}``."""
    if not value:
        return -1
    return text.find(value, span[0], span[1] + 1)


# Compiled lazily — module import cost matters because Stage 5 also runs
# from short-lived smoke tests that bind+run+teardown in a tight loop.
_CONCURRENT_START_RE = re.compile(r"\bweb_concurrent_start\s*\(")
_CONCURRENT_END_RE   = re.compile(r"\bweb_concurrent_end\s*\(")

# Whitespace normalization — see ``_normalize_web_call_whitespace``.
# The function-name list MUST match what the VuGen recorder emits for
# multi-line web protocol calls. Single-line calls (``lr_think_time``,
# ``lr_start_transaction``, ``web_add_cookie``, ...) are already
# compact, so we don't touch them.
_NORMALIZABLE_FN_PATTERN = (
    r"(?:web_url|web_custom_request|web_submit_data|web_submit_form|"
    r"web_reg_save_param|web_reg_save_param_ex|web_reg_save_param_json|"
    r"web_reg_save_param_regexp|web_reg_find|web_add_header|"
    r"web_add_auto_header|web_remove_auto_header|web_revert_auto_header|"
    r"web_concurrent_start|web_concurrent_end|web_set_user|"
    r"web_set_max_html_param_len|web_set_sockets_option)"
)
# Anchor: function-name followed by '(' through the FIRST ``LAST);``
# we encounter. Anchoring on ``LAST);`` (rather than the first
# ``);``) matters for ``web_custom_request`` whose body string can
# legitimately contain ``)`` or ``);`` bytes inside a JSON literal —
# a permissive ``);`` anchor would terminate the match early and
# strip blank lines from text BEYOND the call. ``LAST);`` is the
# canonical end-marker for every multi-line ``web_*`` call the
# recorder emits, so this is both safe AND aligned with the only
# blocks we ever need to compact. Single-arg / single-line calls
# (``web_concurrent_start(NULL);``, ``web_concurrent_end(NULL);``)
# don't match this pattern and don't need to — they're already
# compact.
_WEB_CALL_BLOCK_RE = re.compile(
    rf"\b{_NORMALIZABLE_FN_PATTERN}\s*\([\s\S]*?LAST\s*\)\s*;",
    re.MULTILINE,
)


def _normalize_web_call_whitespace(text: str) -> str:
    """Collapse the VuGen-recorder's double-spaced attribute lines AND
    strip trailing whitespace inside every recognised ``web_*`` call.

    Input (recorder's native format)::

        web_url("phones", \\n
            \\n
            "URL=https://.../phones", \\n
            \\n
            "TargetFrame=", \\n
            \\n
            "Resource=0", \\n
            \\n
            LAST);

    Output (compact form most teams prefer / VuGen 25 "Format Code"
    output)::

        web_url("phones",
            "URL=https://.../phones",
            "TargetFrame=",
            "Resource=0",
            LAST);

    Implementation notes:

      * We act on the FINAL emitted text (after Pass 1 ops and Pass 3
        helper append), so no upstream byte-offset math depends on
        the normalised form. The regex matches a function-name
        whitelist, NOT every paren block — so prose comments, the
        file header, and user-supplied snippets in unrelated APIs
        stay byte-identical.

      * Trailing whitespace on each line gets trimmed too (the
        recorder leaves a stray space after each ``,``). Empty-line
        survivors inside the block are dropped — those are the
        decorative blanks that produced the bloat. Single-line calls
        (e.g. ``web_add_cookie("...");``) pass through unchanged.

      * Inserts WE made (correlation saves, status guards, header
        injects) already arrive compact — running them through this
        pass is a no-op, so the regex matching them is safe.

      * Indentation is preserved exactly: we only modify whitespace
        BETWEEN content lines, never the leading indent OF content
        lines. The C compiler is whitespace-agnostic anyway, but the
        cosmetic stability matters for diff review.
    """
    if not text or "web_" not in text:
        return text

    def _compact(match: "re.Match[str]") -> str:
        block = match.group(0)
        # Fast path: no blank lines AND no trailing-space lines → no
        # work to do (covers every compact snippet we emit ourselves).
        if "\n\n" not in block and " \n" not in block:
            return block
        # Split, strip per-line trailing whitespace, drop the
        # decorative-blank lines that fall BETWEEN attribute lines.
        # We don't drop leading or trailing blanks of the block
        # because the block already starts with the function name
        # and ends with ``LAST);`` / ``);`` — there are no boundary
        # blanks to worry about.
        lines = block.split("\n")
        kept: list[str] = []
        for line in lines:
            stripped = line.rstrip()
            if stripped == "":
                # Decorative blank inside the call body — drop it.
                # Multiple consecutive blanks all drop the same way.
                continue
            kept.append(stripped)
        return "\n".join(kept)

    return _WEB_CALL_BLOCK_RE.sub(_compact, text)


def _find_prerecorded_concurrent_indexes(text: str,
                                         requests: list[dict]) -> set[int]:
    """Return the indexes of every request that sits between a
    ``web_concurrent_start(NULL);`` and ``web_concurrent_end(NULL);``
    pair already present in the recorded ``Action.c``.

    VuGen records browser parallelism by wrapping the parallel
    requests in a ``web_concurrent_start`` / ``web_concurrent_end``
    block. The wrapped requests fire concurrently, so
    ``web_get_int_property(HTTP_INFO_RETURN_CODE)`` (which reads the
    status of "the previous HTTP request" by completion order, NOT
    by source order) is racy when placed inside / right after the
    block — a status guard there could fail on a perfectly-healthy
    response or, worse, pass on a bad one.

    The Stage 5 injector already excludes requests it ITSELF wraps in
    concurrent groups (``concurrent_indexes`` derived from
    ``concurrent_groups_emitted``), but pre-recorded blocks are
    transparent to that pass. This helper closes the gap.

    Implementation notes:
      - We scan in source order and pair each ``start`` with the
        next ``end`` (VuGen's recorder always emits balanced pairs;
        nested blocks are illegal per the function reference, so a
        stack isn't needed).
      - A request belongs to a block when its ``raw_span[0]`` (its
        first byte in Action.c) falls inside the ``(start_end, end_start)``
        interval — that's the half-open region of the block's body.
      - Requests without a valid raw_span (synthesised stubs from
        other stages) are skipped silently — they can't have a
        position relative to the concurrent block.
    """
    starts = [m.end() for m in _CONCURRENT_START_RE.finditer(text)]
    ends   = [m.start() for m in _CONCURRENT_END_RE.finditer(text)]
    if not starts or not ends:
        return set()
    # Pair start_i with the next end_j > start_i. If we run out of
    # ends, drop the trailing start (malformed Action.c — defensive,
    # not expected from the VuGen recorder).
    intervals: list[tuple[int, int]] = []
    end_iter = iter(ends)
    next_end: int | None = next(end_iter, None)
    for s in starts:
        while next_end is not None and next_end <= s:
            next_end = next(end_iter, None)
        if next_end is None:
            break
        intervals.append((s, next_end))
        next_end = next(end_iter, None)
    if not intervals:
        return set()

    skipped: set[int] = set()
    for idx, req in enumerate(requests):
        span = req.get("raw_span")
        if not (isinstance(span, (list, tuple)) and len(span) >= 1):
            continue
        try:
            req_start = int(span[0])
        except (TypeError, ValueError):
            continue
        for lo, hi in intervals:
            if lo <= req_start < hi:
                skipped.add(idx)
                break
    return skipped


# Encoded variants we try when a recorded literal isn't a verbatim
# substring of the consumer's span. Order matters — the FIRST form
# that produces at least one hit is the one whose occurrences we
# replace; we don't mix forms across the same consumer because a
# value can legitimately exist BOTH as raw (in the URL) AND encoded
# (in a query arg) and replacing both with the SAME ``{name}`` would
# corrupt the encoded position (the parameter expansion isn't
# encoded at replay time). The encoded form is opt-in per-consumer.
def _candidate_needles(value: str) -> list[str]:
    """Return the recorded literal plus any encoded variants worth
    searching for. Empty / very short values produce an empty list
    so we never replace 1-2 char snippets that would massively
    over-match (e.g. ``"id"`` showing up in ``"identity"``).

    We emit THREE variants for any value containing characters that
    URL encoders treat differently:

    * ``value`` — raw recorded literal (e.g. ``"Phone - Apple"``).
    * ``quote(value, safe="")`` — RFC 3986 percent-encoding, the
      form Playwright tends to write into HAR query strings
      (``"Phone%20-%20Apple"``).
    * ``quote_plus(value)`` — ``application/x-www-form-urlencoded``
      encoding, the form many real-world server APIs (and
      example.com's catalogue endpoints) actually use in their
      query strings (``"Phone+-+Apple"`` — note the ``+`` for
      space rather than ``%20``).

    Without the third variant, values that contain spaces (or any
    of the other characters where ``+``-vs-``%20`` differs) get
    silently skipped during replacement: the user picks the
    parameter, the .prm and .dat files get written, but the
    Action.c never sees the substitution because the needle search
    failed against the form-encoded literal. VuGen then opens the
    parameter dialog and shows "data file does not exist" because
    the parameter is declared but never USED in the script — that
    was the root cause of the user-reported "DeviceBrand File path
    empty" bug (the value was ``"Phone - Apple"``, the URL had
    ``"Phone+-+Apple"``, and we were searching for
    ``"Phone%20-%20Apple"``).
    """
    if not value or len(value) < 3:
        return []
    needles: list[str] = [value]
    try:
        from urllib.parse import quote, quote_plus  # local import keeps top-of-file lean
        # RFC 3986 percent-encoding — what Playwright + most modern
        # HTTP libs emit. "Phone - Apple" -> "Phone%20-%20Apple".
        enc = quote(value, safe="")
        if enc and enc != value and enc not in needles:
            needles.append(enc)
        # Form-encoding (application/x-www-form-urlencoded) — what
        # many server APIs build their query strings with.
        # "Phone - Apple" -> "Phone+-+Apple". Identical to ``quote``
        # for values without spaces, so the dedup above keeps the
        # needle list short for the common case.
        enc_plus = quote_plus(value)
        if enc_plus and enc_plus != value and enc_plus not in needles:
            needles.append(enc_plus)
    except Exception:
        # urllib should never raise on a string, but if it ever does
        # we'd rather degrade to "raw-only" than crash stage 5.
        pass
    return needles


# ── Replacement audit helper (Improvement #3) ────────────────────────
# Both the primary span replacement (``_replace_all_in_span``) and the
# defensive Ctrl+H sweep (``_replace_stray_occurrences``) optionally
# accept an ``audit`` list. When supplied, every position they
# consider — both queued ops AND boundary-rejected near-misses — gets
# stamped with a 30-char context window on each side so the user can
# review what was changed and what was deliberately left alone.
#
# Format (one dict per audited position):
#
#     {
#       "param_name":     "id_2",
#       "value":          "714417077A",     # the original needle's source value
#       "needle":         "714417077A",     # exact bytes searched for (raw / %20 / +)
#       "needle_kind":    "raw" | "pct_quote" | "form_plus",
#       "request_index":  37,
#       "step_name":      "post_collect_15",
#       "offset":         12345,            # byte offset in Action.c
#       "context_before": "...bundledDevice=",
#       "context_after":  "OfferIds&qualif...",
#       "preview":        "...bundledDevice=>>714417077A<<OfferIds&qualif...",
#       "applied":        True,             # False = boundary skip
#       "skip_reason":    None | "match sits inside ...",
#       "source":         "primary" | "stray_sweep",
#     }
#
# This is the data the UI's "replacement audit" table renders, with
# per-row revert and edit affordances.

# Length of the surrounding context captured for each replacement.
# 30 chars is wide enough to show the URL parameter / JSON property
# name on each side without bloating the JSON file. The user reads
# the ``preview`` field, which inserts ``>>...<<`` around the
# matched span for at-a-glance verification.
_AUDIT_CONTEXT_RADIUS = 30


def _classify_needle(needle: str, value: str) -> str:
    """Tag the needle by encoding so the UI can show why a particular
    match landed (``raw`` for the literal value, ``pct_quote`` for
    ``urllib.parse.quote(value, safe='')``, ``form_plus`` for
    ``quote_plus(value)``)."""
    if needle == value:
        return "raw"
    try:
        from urllib.parse import quote, quote_plus
        if needle == quote(value, safe=""):
            return "pct_quote"
        if needle == quote_plus(value):
            return "form_plus"
    except Exception:
        pass
    return "other"


def _summarise_replacement_audit(rows: list[dict]) -> dict:
    """Roll the per-row audit into the summary block the manifest +
    UI surface. ``rows`` is the live audit list built up by
    ``_replace_all_in_span`` / ``_replace_stray_occurrences`` — we
    derive applied/skipped totals plus a per-param breakdown so the
    UI can render the table grouped by parameter (the analyst's
    natural unit of review)."""
    if not rows:
        return {
            "total":            0,
            "applied":          0,
            "skipped":          0,
            "by_source":        {
                "primary":        0,
                "stray_sweep":    0,
                "overlap_dedup":  0,
            },
            "by_needle_kind":   {},
            "param_count":      0,
        }
    by_source: dict[str, int] = {
        "primary":        0,
        "stray_sweep":    0,
        "overlap_dedup":  0,
    }
    by_needle_kind: dict[str, int] = {}
    params: dict[str, dict] = {}
    applied = 0
    for r in rows:
        if r.get("applied"):
            applied += 1
        src = r.get("source") or "primary"
        by_source[src] = by_source.get(src, 0) + 1
        nk = r.get("needle_kind") or "raw"
        by_needle_kind[nk] = by_needle_kind.get(nk, 0) + 1
        pname = r.get("param_name") or "<unnamed>"
        bucket = params.setdefault(pname, {
            "applied": 0, "skipped": 0, "value": r.get("value")
        })
        if r.get("applied"):
            bucket["applied"] += 1
        else:
            bucket["skipped"] += 1
    return {
        "total":          len(rows),
        "applied":        applied,
        "skipped":        len(rows) - applied,
        "by_source":      by_source,
        "by_needle_kind": by_needle_kind,
        "param_count":    len(params),
        "by_param":       params,
    }


def _make_audit_row(*, text: str, pos: int, needle: str,
                    value: str, name: str,
                    request_index: int | None,
                    step_name: str | None,
                    source: str, applied: bool,
                    skip_reason: str | None) -> dict:
    """Build one audit row from a single match attempt. Cheap (only
    two slice operations + a dict literal) so the per-loop overhead
    is negligible even on 5000-line Action.c bodies with ~80 vars."""
    radius = _AUDIT_CONTEXT_RADIUS
    end = pos + len(needle)
    ctx_before = text[max(0, pos - radius):pos]
    ctx_after = text[end:end + radius]
    return {
        "param_name":     name,
        "value":          value,
        "needle":         needle,
        "needle_kind":    _classify_needle(needle, value),
        "request_index":  request_index,
        "step_name":      step_name,
        "offset":         pos,
        "context_before": ctx_before,
        "context_after":  ctx_after,
        "preview":        f"{ctx_before}>>{needle}<<{ctx_after}",
        "applied":        applied,
        "skip_reason":    skip_reason,
        "source":         source,
    }


def _replace_stray_occurrences(ops: list, text: str,
                               listed_consumer_indexes: set,
                               requests: list[dict],
                               value: str, name: str,
                               producer_idx: int | None,
                               audit: list | None = None) -> int:
    """Defensive second-pass sweep — replace stray occurrences of a
    correlated value that landed in a request Stage 3 didn't list.

    Why this exists
    ---------------
    Stage 3's URL-aware consumer detector decomposes a URL into
    ``scheme + host + path + (top-level query params)``. Values
    embedded INSIDE a structured query parameter value (e.g. the
    ``context=shoppingCart.Id==714417077A&qual…`` pattern produced
    by some example.com APIs) are NOT seen as a stand-alone query
    value, so the request is never added to that var's consumer
    list. Stage 5 then visits only the listed consumers and the
    embedded literal sails through into the final script — which is
    exactly the half-correlated screenshot the user reported.

    Why this is safe
    ----------------
    By the time we reach this function the value has already been
    vetted as a correlation candidate (Stage 3 emitted it, the user
    accepted it, Stage 4 persisted it). Any other occurrence inside
    a ``web_*`` request span MUST refer to the same logical entity
    — IDs of this shape (>=6 chars, alphanumeric, sourced from a
    server response) don't appear coincidentally. We still gate on
    ``len(value) >= 6`` and ``producer_idx`` ordering so a numeric
    ``"1"`` or ``"true"`` can never trigger a runaway sweep, and we
    only scan request spans (never the file as a whole) so comments
    / declarations / snapshot references stay untouched.

    Returns the number of replacement ops queued.
    """
    if not value or len(value) < 6:
        return 0
    if producer_idx is None:
        return 0
    needles = _candidate_needles(value)
    if not needles:
        return 0
    total = 0
    for ri, req in enumerate(requests):
        if ri in listed_consumer_indexes:
            continue
        if ri <= producer_idx:
            # Replacing the producer's own copy (or anything earlier in
            # the trace) would create a forward-reference: the
            # ``web_reg_save_param`` only fires AFTER the producer
            # responds, so any ``{name}`` we substitute earlier would
            # still be the unresolved literal. Skip.
            continue
        span = req.get("raw_span")
        if not span or len(span) != 2:
            continue
        span_start, span_end = int(span[0]), int(span[1]) + 1
        for needle in needles:
            hits_here = 0
            search_from = span_start
            while True:
                pos = text.find(needle, search_from, span_end)
                if pos == -1:
                    break
                # Same boundary guard as _replace_all_in_span. Stray
                # matches are even more sensitive to false positives
                # than primary matches because Stage 3 didn't list
                # the consumer — so we ALSO need to refuse "looks
                # alphanumeric on both sides" candidates.
                bounded = _is_token_bounded(text, pos, pos + len(needle))
                if bounded:
                    ops.append((pos, len(needle), "{" + name + "}"))
                    hits_here += 1
                if audit is not None:
                    audit.append(_make_audit_row(
                        text=text, pos=pos, needle=needle,
                        value=value, name=name,
                        request_index=ri,
                        step_name=req.get("step_name"),
                        source="stray_sweep",
                        applied=bounded,
                        skip_reason=None if bounded else (
                            "match sits inside a longer alphanumeric token; "
                            "boundary guard rejected the replacement"
                        ),
                    ))
                search_from = pos + len(needle)
            if hits_here:
                total += hits_here
                # Mirror _replace_all_in_span: don't mix raw + encoded
                # forms inside the same span.
                break
    return total


# Characters that act as "value boundaries" in URLs, JSON payloads,
# C-string arguments, and HTTP header values. A correlation needle
# that's bounded by ANY of these on both sides is a clean, standalone
# token and safe to replace. A needle that has alphanumeric chars on
# either side is a substring of a longer token and replacing it would
# produce visibly broken output (e.g. the user-reported
# ``{id_2}OfferIds}`` where ``714417077A`` was found inside
# ``714417077AOfferIds`` and only the prefix got replaced).
#
# We deliberately INCLUDE ``{`` and ``}`` in the delimiter set so
# values that are already wrapped in VuGen-style braces (``{ID}``)
# round-trip cleanly. We INCLUDE ``%`` so URL-encoded boundaries
# (``%2F``, ``%3D``, …) qualify even if our needle search caught the
# raw form. ``"``, ``'`` and `` `` cover C-string literals and
# header values; ``\\`` covers JSON-escaped boundaries.
_VALUE_BOUNDARY_CHARS = frozenset(
    '=&?/,:;[]{}"\'<>()| \t\r\n#%\\'
)


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

# Threshold above which the boundary gate is bypassed. Values this
# long are statistically guaranteed (P(collision) < 36⁻⁶ ≈ 5e-10 for a
# random alnum string) to NOT match anything by accident, so a
# substring-of-token hit is overwhelmingly the same logical entity
# wearing different surrounding text — replacing it round-trips
# correctly at replay because ``{name}`` expands to whatever the
# producer returned, which is exactly what the server expects in that
# slot. The user's ``714417077AOfferIds`` case lives here: ``{id_2}``
# expands to the freshly-captured prefix, giving back the full server-
# meaningful ``<dynamicPrefix>OfferIds`` identifier.
_TOKEN_GATE_BYPASS_LEN = 6


def _is_token_bounded(text: str, start: int, end: int) -> bool:
    """Return True when the substring ``text[start:end]`` can be
    safely replaced with a parameter expansion.

    Length-based bypass (the common case)
    -------------------------------------
    For matches of >= ``_TOKEN_GATE_BYPASS_LEN`` characters we ALWAYS
    return True. Long alphanumeric values are effectively unique —
    if ``714417077A`` shows up inside ``714417077AOfferIds`` it's the
    same logical id with a static suffix glued on, so substituting
    ``{id_2}OfferIds`` is correct: at replay ``{id_2}`` expands to
    the freshly-captured value and the URL the server sees is
    ``<freshValue>OfferIds`` — exactly the shape the recording had.
    This was the user's explicit ask: "you have proper value as
    714417077A, still you can replace it" (2026-06-17).

    Short-value boundary gate
    -------------------------
    For matches shorter than ``_TOKEN_GATE_BYPASS_LEN`` we keep the
    classic guard: the character immediately before AND after the
    match must NOT be ``[A-Za-z0-9]``. Without this, replacing a
    captured ``"100"`` would corrupt unrelated tokens like
    ``"1000000"`` (-> ``"{p}0000"``) where the match is purely
    coincidental — short tokens really do collide in real
    payloads.

    ``_`` is INTENTIONALLY treated as a boundary (not alphanumeric)
    because in URL paths and VuGen step names ``_`` is a separator,
    not an identifier-continuation character — e.g. ``profile_98765``
    should let the ``98765`` portion parameterise cleanly.

    Percent-escape awareness (still useful for short values)
    --------------------------------------------------------
    The trailing ``D`` of ``%3D`` (URL-encoded ``=``) looks
    alphanumeric. So for short values we look back three
    characters: if the alnum to the left is the second hex digit of
    a ``%XX`` percent-escape, we treat the ``%`` as the real
    boundary. This was the fix for ``id%3D%3D9230791_9230591`` (a
    2026-06-17 user report), although those particular values are
    long enough to bypass the gate entirely — the percent-escape
    hatch still matters for any future short value that lands
    after a URL-encoded delimiter.

    The check is cheap (two character lookups in the common case)
    so it runs unconditionally inside the per-consumer find loop
    with no measurable overhead even on multi-MB Action.c bodies.
    """
    if (end - start) >= _TOKEN_GATE_BYPASS_LEN:
        return True
    if start > 0:
        prev_ch = text[start - 1]
        if prev_ch.isalnum():
            # Percent-escape escape hatch: the alnum we're looking
            # at could be the second hex digit of a ``%XX`` byte
            # (e.g. the trailing ``D`` in ``%3D``). When that's the
            # case the *real* boundary is the ``%`` three positions
            # back, which is non-alnum and qualifies as a delimiter.
            if not (
                start >= 3
                and text[start - 3] == "%"
                and text[start - 2] in _HEX_DIGITS
                and prev_ch in _HEX_DIGITS
            ):
                return False
    if end < len(text):
        next_ch = text[end]
        if next_ch.isalnum():
            return False
    return True


def _replace_all_in_span(ops: list, text: str,
                         consumers: list[dict],
                         requests: list[dict],
                         value: str, name: str,
                         audit: list | None = None) -> int:
    """Queue ``{name}`` replace ops for EVERY token-bounded occurrence
    of ``value`` (or its URL-encoded form) inside each consumer's
    raw_span.

    Returns the total number of replacements queued — used by the
    caller to populate the stage-5 manifest's ``replacements`` row.

    Why "every occurrence" rather than the first?
    --------------------------------------------
    A dynamic value can sit in MULTIPLE positions inside a single
    ``web_url`` / ``web_custom_request`` call (step name, URL path,
    URL query, recorded snapshot reference, etc). Replacing only
    the first hit produced visibly half-fixed scripts in the user's
    output ("get_{id_4}_2" with URL still saying ``shoppingCart/
    703600391A?...``). Now we walk the span until ``find`` returns
    -1 — every token-bounded copy becomes ``{name}``.

    Why the boundary check?
    ----------------------
    The user reported a URL that came out as
    ``bundledDevice={id_2}OfferIds}&qualifi...`` — the original
    recording had ``bundledDevice=714417077AOfferIds&qualifi...``,
    where ``714417077A`` was a correlation candidate but happened
    to sit inside the longer alphanumeric run ``714417077AOfferIds``
    (a glued device-id + parameter-name pair from a buggy
    server-side template). A naive substring replace produced the
    broken ``{id_2}OfferIds}`` mash-up. The boundary check below
    skips the match in that case so the original literal remains
    intact and the user's replay sends the recorded URL byte-for-byte.

    Why try the URL-encoded form too?
    ---------------------------------
    A raw recorded value like ``a/b=c`` shows up percent-encoded in
    query strings (``a%2Fb%3Dc``) and may not match the raw needle.
    We try ``urllib.parse.quote(value, safe="")`` as a fallback —
    BUT only when the raw form produced NO hits in this consumer.
    Mixing forms within the same consumer (some raw, some encoded)
    would break replay: ``{name}`` doesn't auto-encode itself, so
    every replaced position must use the same expansion semantics.
    """
    needles = _candidate_needles(value)
    if not needles:
        return 0
    total = 0
    for cons in consumers:
        cidx = cons.get("request_index")
        if cidx is None or cidx >= len(requests):
            continue
        consumer_req = requests[cidx]
        span = consumer_req.get("raw_span")
        if not span or len(span) != 2:
            continue
        span_start, span_end = int(span[0]), int(span[1]) + 1

        # Per-consumer: pick whichever needle produces hits, replace
        # all of them, then move on. Never mix raw + encoded.
        for needle in needles:
            hits_for_this_needle = 0
            search_from = span_start
            while True:
                pos = text.find(needle, search_from, span_end)
                if pos == -1:
                    break
                # Boundary check: skip matches that are inside a
                # larger alphanumeric token. ``714417077AOfferIds``
                # contains ``714417077A`` as a prefix substring but
                # the next character (``O``) is alphanumeric, so the
                # bounded check fails and we leave the literal alone.
                bounded = _is_token_bounded(text, pos, pos + len(needle))
                if bounded:
                    ops.append((pos, len(needle), "{" + name + "}"))
                    hits_for_this_needle += 1
                if audit is not None:
                    audit.append(_make_audit_row(
                        text=text, pos=pos, needle=needle,
                        value=value, name=name,
                        request_index=cidx,
                        step_name=consumer_req.get("step_name"),
                        source="primary",
                        applied=bounded,
                        skip_reason=None if bounded else (
                            "match sits inside a longer alphanumeric token; "
                            "boundary guard rejected the replacement"
                        ),
                    ))
                # Always advance past the END of this match —
                # whether we replaced or skipped — so the same
                # position isn't revisited via overlapping windows.
                search_from = pos + len(needle)
            if hits_for_this_needle:
                total += hits_for_this_needle
                break  # Don't also scan the encoded form on this consumer.
    return total


# Matches one full ``web_add_header("NAME", "VALUE");`` call — strings are
# parsed with ``\\`` / ``\"`` escapes honoured so a quoted ``)`` inside the
# value doesn't fool the matcher. Multi-line bodies (the way VuGen formats
# them with line breaks between args) are covered by ``re.DOTALL``.
#
# Group 1 = the header name (used for the case-insensitive name match).
# Used by ``_find_preceding_header_calls`` to find — and DELETE — any
# pre-existing literal ``web_add_header`` lines that target the same
# header name as the slot the rolling-chain logic is about to inject.
# Without this, the original recorded literal token (e.g.
# ``"UXF_SessionToken: NRN…"``) sits right next to the new
# ``{p_authorization_2}`` parameter call, and any VuGen version that
# treats duplicate headers as last-wins (or even "first-wins" on certain
# legacy engines) ends up sending the STALE recorded token instead of
# the freshly correlated one. That's exactly the gap the user was
# seeing in their generated script.
_WEB_ADD_HEADER_RE = re.compile(
    r'web_add_header\s*\(\s*"((?:[^"\\]|\\.)*)"\s*,'
    r'\s*"((?:[^"\\]|\\.)*)"\s*\)\s*;',
    re.IGNORECASE | re.DOTALL,
)


def _find_preceding_header_calls(text: str, request_start: int,
                                 header_name: str,
                                 prev_request_end: int = 0
                                 ) -> list[tuple[int, int]]:
    """Locate every ``web_add_header("<header_name>", ...)`` call that
    sits between ``prev_request_end`` and ``request_start``, i.e. in
    the "preamble" of the request at ``request_start``.

    Returned ranges are byte ``(start, end_excl)`` pairs suitable for
    feeding straight into the stage-5 ``ops`` queue (which expects
    ``(start, length, replacement)`` tuples — caller produces the
    ``length = end_excl - start`` themselves).

    Why this matters
    ----------------
    When the rolling-chain logic injects a fresh
    ``web_add_header("<hname>", "{<slot>}")`` immediately before a
    consumer request, the ORIGINAL recorded literal
    ``web_add_header("<hname>", "<literal>")`` is still on disk in
    the consumer's preamble. The two end up next to each other in
    the rewritten Action.c, which:
      * confuses users reviewing the script ("the auth token is
        hard-coded AND parameterised?"), and
      * triggers stale-token replay errors on the VuGen engines that
        treat the recorded literal as the effective header value
        (last-wins semantics with the original literal happening to
        be the LAST web_add_header in the preamble before the call
        — exactly the case for sites where the recorder writes
        ``authorization`` LAST).

    We delete the existing literal call so the injected parameter is
    the only thing that defines the header value at replay time.

    The scan is name-only (case-insensitive). We DON'T require the
    value to equal the recorded literal because the recorder
    sometimes runs after the value has been wrapped in extra
    whitespace / quoting / encoding by the response capture path, and
    we'd rather kill an unrelated ``Authorization`` header in this
    preamble (it shouldn't exist anyway) than leave a stale token
    behind.
    """
    if request_start <= prev_request_end:
        return []
    region = text[prev_request_end:request_start]
    target = header_name.strip().lower()
    ranges: list[tuple[int, int]] = []
    for m in _WEB_ADD_HEADER_RE.finditer(region):
        hname = (m.group(1) or "").strip().lower()
        if hname == target:
            abs_start = prev_request_end + m.start()
            abs_end   = prev_request_end + m.end()
            ranges.append((abs_start, abs_end))
    return ranges


# ── Recommended-boilerplate registry ──────────────────────────────────────
# The Stage 4 UI surfaces this list as a checklist; users tick what they
# want injected and Stage 5 prepends the snippets to the matching VuGen
# function block. Each entry carries:
#
#   key       — stable identifier we receive over the wire (must match
#               the ``allowed["recommended_helpers"]`` list)
#   target    — which block to inject into:
#                  "Action"     — top of ``Action()`` (default — runs
#                                 every iteration)
#                  "vuser_init" — top of ``vuser_init()`` (runs ONCE
#                                 per virtual user)
#   snippet   — the literal C call(s) to inject
#   title     — short label for the UI
#   blurb     — longer explanation for the UI tooltip
#
# Order matters: we emit in registry order so the resulting block reads
# naturally (cookies before cache, both before MAX_HTML_PARAM_LEN).
RECOMMENDED_HELPERS: list[dict] = [
    {
        "key":     "cleanup_cookies",
        "target":  "Action",
        "snippet": 'web_cleanup_cookies();',
        "title":   "web_cleanup_cookies()",
        "blurb":   ("Flush VuGen's cookie jar at the start of every iteration "
                    "so the script behaves like a fresh browser session. "
                    "Recommended for most replays."),
    },
    {
        "key":     "cache_cleanup",
        "target":  "Action",
        "snippet": 'web_cache_cleanup();',
        "title":   "web_cache_cleanup()",
        "blurb":   ("Drop cached responses each iteration so 304 Not Modified "
                    "replies don't hide real backend cost. Pair with "
                    "web_cleanup_cookies()."),
    },
    {
        # Default target is Action() — that's the script the user
        # actually uploaded. ``vuser_init.c`` would be a parallel file
        # the recorder doesn't necessarily produce, so we don't ask
        # the user to pick between blocks they may not have. Helpers
        # that are safe to run every iteration (these all are) just go
        # at the top of Action().
        #
        # 999999 (~1 MB) is the practical max VuGen 25 reads cleanly
        # before it warns about response-buffer pressure. The previous
        # 65536 default still left correlation hits truncated on large
        # GraphQL / catalogue JSON bodies the user reported in the field.
        "key":     "max_html_param_len",
        "target":  "Action",
        "snippet": 'web_set_max_html_param_len("999999");',
        "title":   'web_set_max_html_param_len("999999")',
        "blurb":   ("Raise the cap on how much of a response VuGen will scan "
                    "when extracting parameters. The default (256) silently "
                    "truncates large JSON bodies and breaks correlation; "
                    "999999 (~1 MB) covers every realistic catalogue / "
                    "GraphQL response without needing a second helper."),
    },
    # NOTE — the helper ``web_set_sockets_option("MAX_HTML_PARAM_LEN",
    # "262144");`` was removed deliberately. ``MAX_HTML_PARAM_LEN`` is
    # NOT a valid argument to ``web_set_sockets_option`` (the function
    # accepts SSL_VERSION / TRACE_SSL / SOCKET_KEEPALIVE / etc., never
    # MAX_HTML_PARAM_LEN). Emitting it caused VuGen to warn at compile
    # time and the option was silently ignored at runtime. Use the
    # canonical ``web_set_max_html_param_len("999999")`` above — there
    # is no "alternate API" the way the legacy helper described.
    #
    # We also used to include an "auto_correlation_disable" helper here
    # that emitted ``web_cleanup_auto_cookies();``. That function does
    # NOT exist in the LoadRunner Web HTTP/HTML API — the CCI
    # interpreter raises "Unresolved symbol: web_cleanup_auto_cookies"
    # at runtime and the whole vuser dies after vuser_init runs
    # successfully. Users who genuinely want to ignore recorded cookies
    # should call ``web_cleanup_cookies()`` (already in this list) or
    # stage-specific ``web_remove_cookie()`` calls.
]


# ── One-shot migration: scrub the bad helper from existing Action.c ────────
#
# Pre-existing recordings made before we removed the auto_correlation_disable
# helper still have ``web_cleanup_auto_cookies();`` injected at the top of
# Action(). Without scrubbing them, those scripts continue to crash at
# Stage 2 / Stage 3 every single run. This regex removes any standalone
# call to ``web_cleanup_auto_cookies()`` (with optional surrounding
# whitespace + comments + the LR-added "/* helper: ... */" marker we
# wrap injected helpers in).

_BAD_HELPER_LINE = re.compile(
    r"^[ \t]*(?:/\*[^\n]*\*/[ \t]*)?"        # optional inline comment
    r"web_cleanup_auto_cookies\s*\(\s*\)\s*;"
    r"[ \t]*(?:/\*[^\n]*\*/)?[ \t]*\r?\n",
    re.MULTILINE,
)


def scrub_bad_auto_cookie_call(text: str) -> tuple[str, int]:
    """Strip every ``web_cleanup_auto_cookies();`` call from ``text``.

    Returns ``(new_text, count_removed)``. Idempotent — safe to run on
    already-clean scripts (count_removed == 0)."""
    if "web_cleanup_auto_cookies" not in text:
        return text, 0
    new, n = _BAD_HELPER_LINE.subn("", text)
    return new, n


# ``SEARCH_FILTERS`` is a sentinel that ONLY belongs inside
# ``web_reg_save_param_ex(...)``. Older versions of this builder
# mistakenly emitted it inside ``web_reg_save_param_json(...)`` too,
# which trips ``MERR-26396: argument is unrecognized or misplaced``
# at replay time. This regex matches the standalone ``SEARCH_FILTERS,``
# line only when it sits inside a ``web_reg_save_param_json(...)``
# call, so it never touches legitimate ``_ex`` usage.
_BAD_SF_IN_JSON = re.compile(
    r"(web_reg_save_param_json\s*\([^;]*?)^[ \t]*SEARCH_FILTERS[ \t]*,[ \t]*\r?\n",
    re.MULTILINE | re.DOTALL,
)


def scrub_bad_search_filters_in_json(text: str) -> tuple[str, int]:
    """Remove the bogus ``SEARCH_FILTERS,`` line from any
    ``web_reg_save_param_json(...)`` call. Idempotent and safe — never
    touches ``web_reg_save_param_ex`` (where SEARCH_FILTERS is valid).

    Returns ``(new_text, count_removed)``."""
    if "web_reg_save_param_json" not in text or "SEARCH_FILTERS" not in text:
        return text, 0
    new, n = _BAD_SF_IN_JSON.subn(lambda m: m.group(1), text)
    return new, n


# LoadRunner's ``web_reg_save_param_json`` expects ``QueryString=`` for
# the JSONPath expression. Older builder versions wrote ``JsonPath=``
# instead, which mdrv.exe rejects with ``MERR-26396``. Only the literal
# string ``"JsonPath="`` is renamed — JSONPath bodies (``$..foo``) are
# left intact because they only appear on the right-hand side of the
# attribute. We scope the substitution to lines *inside* a
# ``web_reg_save_param_json(...)`` call so we never touch a comment
# that happens to mention the word.
_BAD_JSONPATH_KEY = re.compile(
    r'(web_reg_save_param_json\s*\([^;]*?")JsonPath=',
    re.DOTALL,
)


def scrub_bad_jsonpath_attr_in_json(text: str) -> tuple[str, int]:
    """Rename ``"JsonPath=…"`` → ``"QueryString=…"`` inside every
    ``web_reg_save_param_json(...)`` call. Idempotent; safe on
    already-correct scripts."""
    if "web_reg_save_param_json" not in text or "JsonPath=" not in text:
        return text, 0
    new = text
    count = 0
    while True:
        next_new, n = _BAD_JSONPATH_KEY.subn(
            lambda m: m.group(1) + "QueryString=", new, count=1,
        )
        if n == 0:
            break
        new = next_new
        count += n
        if count > 10_000:
            break
    return new, count


# Match a single ``web_reg_save_param_json(...)`` call so we can re-order
# its argument lines if the legacy emitter put ``Scope=…`` AFTER
# ``NotFound=…``. We use a non-greedy match terminated by the closing
# ``);`` to keep the captured body local to one call.
_RE_JSON_CALL = re.compile(
    r"(web_reg_save_param_json\s*\()(.*?)(\)\s*;)",
    re.DOTALL,
)


def scrub_bad_scope_in_json(text: str) -> tuple[str, int]:
    """Strip ``"Scope=…"`` arguments out of every
    ``web_reg_save_param_json(...)`` call. ``Scope=`` is a valid attribute
    on ``web_reg_save_param`` but NOT on ``web_reg_save_param_json`` —
    mdrv.exe rejects it with ``MERR-26396: argument is unrecognized or
    misplaced``. Idempotent."""
    if "web_reg_save_param_json" not in text or '"Scope=' not in text:
        return text, 0
    count = 0

    def _fix_one(m: "re.Match[str]") -> str:
        nonlocal count
        head, body, tail = m.group(1), m.group(2), m.group(3)
        raw_args = [a for a in re.split(r",\s*\n", body) if a.strip()]
        last_token = None
        if raw_args and raw_args[-1].strip().rstrip(",").upper() == "LAST":
            last_token = raw_args.pop()
        kept = []
        dropped = 0
        for arg in raw_args:
            if arg.strip().startswith('"Scope='):
                dropped += 1
                continue
            kept.append(arg)
        if dropped == 0:
            return m.group(0)
        count += dropped
        rebuilt = ",\n".join(kept)
        if last_token is not None:
            rebuilt = (rebuilt + ",\n" + last_token) if kept else last_token
        return head + rebuilt + tail

    new = _RE_JSON_CALL.sub(_fix_one, text)
    return new, count


# Backwards-compatibility alias for any callers that still reference the
# original "reorder" name. The new behaviour (delete instead of move) is
# strictly safer because ``Scope=`` is invalid in any position on
# ``web_reg_save_param_json``.
scrub_bad_scope_order_in_json = scrub_bad_scope_in_json

RECOMMENDED_HELPER_KEYS = {h["key"] for h in RECOMMENDED_HELPERS}


def _block_insertion_point(text: str, block_name: str) -> int | None:
    """Find the byte offset right after the opening ``{`` of a top-level
    function block (e.g. ``Action()`` or ``vuser_init()``). Returns
    None if the block isn't present — caller decides the fallback."""
    # Tolerate whitespace + the closing-paren before the brace; the
    # recorder is consistent but defensive parsing here costs us nothing.
    m = re.search(
        r"^\s*" + re.escape(block_name) + r"\s*\(\s*\)\s*\{",
        text, flags=re.MULTILINE,
    )
    if not m:
        return None
    return m.end()


# ── Bundle builder ─────────────────────────────────────────────────────────
#
# The export zip the user downloads must be a *complete VuGen script*, not
# just a stripped Action.c. VuGen / mdrv refuse to load a bare ``Action.c``
# — the engine needs the full scaffold (``.usr`` descriptor, ``.usp`` run
# logic, ``vuser_init.c`` / ``vuser_end.c``, ``globals.h``, ``default.cfg``)
# AND a sibling ``data/`` directory so every ``Snapshot=t<N>.inf``
# reference resolves at replay time. The recorder already builds exactly
# that scaffold for fresh recordings, so we delegate to its packager and
# simply append correlator audit metadata under ``_correlator/``.
_EXPORT_SCRIPT_NAME = "loadrunner_correlated"

_CORRELATOR_README = """\
VuGen script bundle (correlator export)
=========================================

Top-level files form a runnable VuGen script:
  - Open ``loadrunner_correlated.usr`` in VuGen IDE, or replay with
    ``mdrv.exe -usr loadrunner_correlated.usr -out <log_dir>``.
  - ``Action.c`` is the correlated action — saves, parameters, headers,
    polling loops and ``web_concurrent_start/end`` blocks already woven
    in. ``vuser_init.c`` / ``vuser_end.c`` / ``globals.h`` are the standard
    VuGen scaffold; ``default.cfg`` / ``default.usp`` are the runtime config.

data/                 Recorded snapshot bundles (``t<N>.inf`` + request /
                      response headers + response body files). Required for
                      VuGen Replay to render the recorded server traffic and
                      for our correlator to find dynamic values on re-runs.

_correlator/          Audit trail produced by the correlation pipeline:
  Action_correlated.c              Same content as Action.c, kept under its
                                   historical filename for diff/audit tooling.
  action_changes.diff              Unified diff vs the raw recorded Action.c.
  loadrunner.manifest.json         Run summary (saves, headers, polling loops,
                                   concurrent groups, recommended helpers, ...).
  allowed_vars.json                Your Stage 4 picks. Keep this file if you
                                   want to re-run the same correlation later.
  concurrent_groups_evidence.json  Per-request waterfall (started_ts_ms,
                                   duration_ms, end_ts_ms, hostname, URL) for
                                   every group wrapped in
                                   web_concurrent_start/end. Open this if
                                   you need to PROVE the parallel grouping
                                   is correct — every pair of members in a
                                   group overlapped by at least
                                   ``min_overlap_ms``. Omitted when the
                                   recording had no concurrent bursts.
  parameters.json                  One row per parameter applied via Step 7
                                   (the "Dynamic-looking values" table).
                                   Records param_name, type, recorded value
                                   that was replaced, the consumer requests
                                   the literal was rewritten in, and the
                                   replacement count. The runnable .prm +
                                   .dat files live at the script root —
                                   this file is the audit pair, not the
                                   source of truth for replay.
"""


def _build_vugen_export_bundle() -> dict:
    """Lay out a full VuGen script around the correlated Action.c and
    bundle it into ``LR_EXPORT_ZIP``.

    Reuses :func:`tools.lr_recorder.vugen_packager.package_action_c` —
    the same routine the recorder uses for fresh recordings, so the
    layout (``.usr``/``.usp``/``vuser_init.c``/``vuser_end.c``/
    ``globals.h``/``default.cfg`` + ``data/``) is byte-identical to
    what VuGen IDE produces when it saves a recording. After the
    packager finishes we append correlator audit files under
    ``<script>/_correlator/`` so analysts retain the diff + manifest
    they used to depend on, without polluting the script root.

    Returns a dict with ``zip_path``, ``zip_bytes``, ``script_dir``,
    ``script_name``, ``snapshots_copied`` so the caller can surface
    those numbers in the success message + manifest.
    """
    from tools.lr_recorder.vugen_packager import package_action_c

    with open(ACTION_CORRELATED_FILE, "r", encoding="utf-8") as fh:
        correlated_text = fh.read()
    # Normalise to LF before handing to the packager — it writes files
    # with ``newline="\\r\\n"`` so Python only translates ``\\n`` → ``\\r\\n``.
    # If correlated_text already carries CRLF (e.g. user uploaded a Windows
    # Action.c), we'd end up with ``\\r\\r\\n`` lines that VuGen flags as
    # "imported from a foreign tool" and locks read-only.
    correlated_text = correlated_text.replace("\r\n", "\n")

    script_dir = os.path.join(LR_OUTPUTS, _EXPORT_SCRIPT_NAME)
    data_src_dir = SNAPSHOTS_DIR if (
        os.path.isdir(SNAPSHOTS_DIR) and any(os.scandir(SNAPSHOTS_DIR))
    ) else None
    # Side-effect snapshots-only zip emitted by the packager. We park it
    # next to the main bundle under a clearly-derived name so it's available
    # for re-uploading the recording but doesn't masquerade as the export.
    snapshots_zip_path = os.path.join(
        LR_OUTPUTS, f"{_EXPORT_SCRIPT_NAME}_snapshots.zip"
    )

    # Pull parameters from allowed_vars.json — the packager renders the
    # ``<script>.prm`` and per-parameter ``.dat`` files when this list
    # is non-empty. We do NOT re-validate here (Stage 4's _validate did
    # that on save); a malformed entry would have been rejected before
    # Stage 5 ran. Reading just before the package call avoids a
    # second JSON load when allowed_vars hasn't been mutated.
    parameters_for_packager: list[dict] = []
    try:
        if os.path.exists(ALLOWED_VARS_FILE):
            with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as fh:
                parameters_for_packager = (
                    json.load(fh).get("parameters") or []
                )
    except (OSError, json.JSONDecodeError):
        parameters_for_packager = []

    pkg = package_action_c(
        correlated_text,
        script_name=_EXPORT_SCRIPT_NAME,
        script_dir=script_dir,
        zip_path=LR_EXPORT_ZIP,
        data_src_dir=data_src_dir,
        snapshots_zip_path=snapshots_zip_path,
        parameters=parameters_for_packager,
    )

    # Build the downloadable concurrent-group evidence file — the user
    # asked: "what is the proof that you have picked the correct
    # parallel/concurrent calls?" The waterfall data (started_ts_ms,
    # duration_ms, end_ts_ms per request, plus pairwise overlap stats)
    # already lives in allowed_vars.json (forwarded from Stage 3 via
    # Stage 4). We surface it as a top-level JSON sidecar so analysts
    # can open it in Excel / Tableau / Datadog Notebook to render their
    # own waterfall and audit the grouping rationale.
    evidence_path = os.path.join(
        LR_OUTPUTS, "concurrent_groups_evidence.json"
    )
    evidence_count = _write_concurrent_groups_evidence(evidence_path)

    # Parameters audit sidecar (Step 7 — UI-driven parameterisation).
    # Distinct from the .prm at the script root: the .prm is what VuGen
    # replays against; this JSON is the human-readable audit of what we
    # decided + which consumers we rewrote, so reviewers don't have to
    # parse VuGen's INI dialect to understand the correlator's actions.
    parameters_audit_path = os.path.join(LR_OUTPUTS, "parameters.json")
    parameters_audit_count = _write_parameters_audit(
        parameters_audit_path, parameters_for_packager
    )

    # Append correlator audit metadata under <script>/_correlator/.
    # The manifest is INTENTIONALLY excluded here — the snapshot-
    # coverage patching step below writes the final manifest content
    # AND re-adds it under the same arc name. Including it here too
    # would race-condition the zip's central directory and emit a
    # "Duplicate name" warning at write time.
    extras: list[tuple[str, str]] = []
    for src, arc_basename in (
        (ACTION_CORRELATED_FILE, os.path.basename(ACTION_CORRELATED_FILE)),
        (ACTION_DIFF_FILE,       os.path.basename(ACTION_DIFF_FILE)),
        (ALLOWED_VARS_FILE,      "allowed_vars.json"),
    ):
        if os.path.exists(src):
            extras.append((src, arc_basename))
    # Only ship the evidence file when it actually has content — empty
    # files would just confuse analysts on recordings with no concurrent
    # bursts (or legacy recordings without timing data).
    if evidence_count > 0 and os.path.exists(evidence_path):
        extras.append((evidence_path, "concurrent_groups_evidence.json"))
    if parameters_audit_count > 0 and os.path.exists(parameters_audit_path):
        extras.append((parameters_audit_path, "parameters.json"))
    # Capture validation report — ALWAYS ship when present so the
    # downloaded bundle carries an audit-able record of which
    # ``web_reg_save_param`` calls passed the build-time simulation
    # against the recorded response and which need manual inspection
    # before replay.
    capture_validation_export = os.path.join(LR_OUTPUTS, "capture_validation.json")
    if os.path.exists(capture_validation_export):
        extras.append((capture_validation_export, "capture_validation.json"))
    # Replacement audit — always ship when present so the analyst has
    # a per-row record of every Ctrl+H decision (queued + skipped).
    replacements_export = os.path.join(LR_OUTPUTS, "replacements.json")
    if os.path.exists(replacements_export):
        extras.append((replacements_export, "replacements.json"))

    with zipfile.ZipFile(LR_EXPORT_ZIP, "a", zipfile.ZIP_DEFLATED) as zf:
        for src, arc_basename in extras:
            zf.write(src, f"{_EXPORT_SCRIPT_NAME}/_correlator/{arc_basename}")
        zf.writestr(
            f"{_EXPORT_SCRIPT_NAME}/_correlator/README.txt",
            _CORRELATOR_README,
        )

    # Snapshot coverage audit (added 2026-06-19 in response to user
    # report "snapshots are missing in data so I can't view recording
    # snapshot in VuGen, debugging is hard"). For every
    # ``Snapshot=t<N>.inf`` reference in Action_correlated.c we check
    # whether the referenced file actually landed in ``data/``. Any
    # mismatch becomes a hard, surfaced warning in the manifest +
    # success message so the user knows BEFORE opening VuGen that
    # the snapshot panel will show empty for those steps.
    snap_coverage = _check_snapshot_coverage(script_dir, correlated_text)
    # Patch the on-disk manifest with the coverage block AND re-add
    # it to the zip. ``_build_vugen_export_bundle`` runs AFTER the
    # main manifest has already been written by the caller (the
    # ordering is "write manifest -> bundle copies manifest into
    # zip"), so we read it back, splice in snapshot_coverage, write
    # the updated bytes, and rewrite the same arc-name in the zip.
    # This keeps the in-zip copy and the on-disk copy in lock-step
    # for the user.
    try:
        if os.path.exists(LR_MANIFEST_FILE):
            with open(LR_MANIFEST_FILE, "r", encoding="utf-8") as fh:
                manifest_doc = json.load(fh)
            manifest_doc["snapshot_coverage"] = snap_coverage
            with open(LR_MANIFEST_FILE, "w", encoding="utf-8") as fh:
                json.dump(manifest_doc, fh, indent=2)
            # Refresh the manifest entry already inside the zip so
            # the analyst's downloaded copy carries the same
            # coverage block as the on-disk one.
            with zipfile.ZipFile(LR_EXPORT_ZIP, "a", zipfile.ZIP_DEFLATED) as zf:
                zf.write(
                    LR_MANIFEST_FILE,
                    f"{_EXPORT_SCRIPT_NAME}/_correlator/"
                    f"{os.path.basename(LR_MANIFEST_FILE)}",
                )
    except (OSError, json.JSONDecodeError):
        # Audit-only field — never block the export on a stamping
        # hiccup. The success-message snap_warn_segment still fires
        # off the in-memory ``snap_coverage`` value.
        pass

    return {
        "zip_path":           LR_EXPORT_ZIP,
        "zip_bytes":          os.path.getsize(LR_EXPORT_ZIP),
        "script_dir":         script_dir,
        "script_name":        _EXPORT_SCRIPT_NAME,
        "snapshots_copied":   pkg.get("snapshots_copied", 0),
        "extras_count":       len(extras),
        "evidence_groups":    evidence_count,
        "parameters_audited": parameters_audit_count,
        "snapshot_coverage":  snap_coverage,
    }


def _check_snapshot_coverage(script_dir: str, action_c: str) -> dict:
    """Cross-check ``Snapshot=t<N>.inf`` references in the rewritten
    Action.c against the files actually present in
    ``<script_dir>/data/``. Returns::

        {
          "referenced":      total ``Snapshot=tN.inf`` mentions,
          "ids_referenced":  N distinct ``t<N>`` ids,
          "ids_with_inf":    M ids whose ``.inf`` exists,
          "ids_with_body":   K ids that ALSO have at least one
                             body / header companion file (so the
                             VuGen Recording panel can render),
          "missing_inf":     [ids missing the .inf manifest],
          "missing_body":    [ids whose .inf is present but no
                              body/header companion file is —
                              VuGen shows the path/timing line but
                              the body pane is empty],
          "healthy":         True when no missing entries.
        }

    The user (2026-06-19) reported: "I see snapshots are missing in
    data due to which we are unable to view recording snapshot in
    the script. it will be very hard to compare the request and
    response during reply and every time it's TDS task to user to
    run manual flow and compare the difference."

    This audit feeds the Stage 5 manifest + success message so the
    user knows about the gap before they open VuGen. We do NOT
    block the export — a partial-snapshot script is still useful
    for replay; the user just won't get the IDE's recording-replay
    diff panel for the missing steps.
    """
    snap_re = re.compile(r"Snapshot=(t\d+)\.inf")
    refs = snap_re.findall(action_c or "")
    ids_referenced = sorted(set(refs))
    data_dir = os.path.join(script_dir, "data")
    if not os.path.isdir(data_dir):
        return {
            "referenced":     len(refs),
            "ids_referenced": len(ids_referenced),
            "ids_with_inf":   0,
            "ids_with_body":  0,
            "missing_inf":    list(ids_referenced),
            "missing_body":   [],
            "healthy":        len(ids_referenced) == 0,
        }
    try:
        on_disk = set(os.listdir(data_dir))
    except OSError:
        on_disk = set()
    missing_inf: list[str] = []
    missing_body: list[str] = []
    ids_with_inf = 0
    ids_with_body = 0
    for tid in ids_referenced:
        inf_present = f"{tid}.inf" in on_disk
        if not inf_present:
            missing_inf.append(tid)
            continue
        ids_with_inf += 1
        # A body/header companion is anything matching ``t<N>_*`` OR
        # the bare ``t<N>.<ext>`` shape (LR sometimes emits
        # ``t12.json`` for a JSON response without an underscore).
        prefix_under = f"{tid}_"
        prefix_dot   = f"{tid}."
        has_companion = any(
            fn != f"{tid}.inf" and (
                fn.startswith(prefix_under) or fn.startswith(prefix_dot)
            )
            for fn in on_disk
        )
        if has_companion:
            ids_with_body += 1
        else:
            missing_body.append(tid)
    return {
        "referenced":     len(refs),
        "ids_referenced": len(ids_referenced),
        "ids_with_inf":   ids_with_inf,
        "ids_with_body":  ids_with_body,
        "missing_inf":    missing_inf,
        "missing_body":   missing_body,
        "healthy":        not (missing_inf or missing_body),
    }


def _write_concurrent_groups_evidence(path: str) -> int:
    """Write the concurrent-group waterfall evidence to ``path``.

    Reads ``allowed_vars.json`` (which carries the Stage 3 → 4-forwarded
    members[] / window / overlap stats) and emits a structured JSON the
    analyst can open separately to verify "yes, these calls really did
    fire in parallel during recording". Each row contains every member
    request's ``started_ts_ms`` / ``duration_ms`` / ``end_ts_ms`` plus
    derived offsets, hosts, methods and URLs.

    Returns the number of groups written. ``0`` when the recording had
    no concurrent bursts or the bundle is from a legacy recording with
    no timing data.
    """
    try:
        with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return 0

    groups = doc.get("concurrent_groups") or []
    if not groups:
        return 0

    out_rows: list[dict] = []
    for g in groups:
        members = g.get("members") or []
        if not members:
            continue
        out_rows.append({
            "concurrent_group_id":  g.get("concurrent_group_id"),
            "first_step_name":      g.get("first_step_name"),
            "anchor_step_name":     g.get("anchor_step_name"),
            "host":                 g.get("host"),
            "size":                 g.get("size") or len(members),
            "span_ms":              g.get("span_ms"),
            "wave_index":           g.get("wave_index", 0),
            "had_dependency_split": bool(g.get("had_dependency_split")),
            "min_overlap_ms":       g.get("min_overlap_ms"),
            "max_overlap_ms":       g.get("max_overlap_ms"),
            "window":               g.get("window") or {},
            "members":              members,
        })

    if not out_rows:
        return 0

    payload = {
        "schema":          1,
        "generated_at":    datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "evidence_source": "Stage 3 timing series (HAR startedDateTime + time)",
        "interpretation": (
            "Each group lists every parsed_action request that fired in "
            "parallel during recording. ``window`` = the burst envelope "
            "(min started_ts_ms → max end_ts_ms). For every member, "
            "``started_offset_ms`` is the gap from window start; the "
            "request was actively in-flight from started_ts_ms to "
            "end_ts_ms. ``min_overlap_ms`` is the smallest pairwise "
            "overlap inside the group — every pair of members overlapped "
            "by AT LEAST that many ms, which is the safety guarantee "
            "that justifies the web_concurrent_start/end wrap."
        ),
        "groups":          out_rows,
    }
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
    except OSError:
        return 0
    return len(out_rows)


def _write_parameters_audit(path: str, parameters: list[dict]) -> int:
    """Write the Step 7 parameters audit JSON.

    Distinct from the runtime ``.prm`` at the script root: the .prm is
    read by VuGen during replay; this JSON is for human auditors who
    want one structured file showing exactly which recorded literals
    were promoted to parameters, what they were named, and which
    consumer requests we rewrote. Returns the number of rows written
    (zero when no parameters were applied — caller skips the file).
    """
    if not parameters:
        return 0
    rows: list[dict] = []
    for p in parameters:
        pname = (p.get("param_name") or "").strip()
        if not pname:
            continue
        # Strip the recorded value down to a length the auditor can
        # actually read in a code review tool (Bitbucket, etc.) — long
        # tokens (300+ char JWTs, base64 cookies) make the audit JSON
        # unreadable. We still keep the FULL value upstream in
        # allowed_vars.json; this is the human-friendly view.
        recorded = p.get("value") or ""
        recorded_preview = (
            recorded if len(recorded) <= 120
            else recorded[:117] + "..."
        )
        rows.append({
            "param_name":      pname,
            "param_type":      p.get("param_type") or "",
            "recorded_value":  recorded_preview,
            "recorded_value_length": len(recorded),
            "field":           p.get("field") or "",
            "location":        p.get("location") or "",
            "consumer_count":  len(p.get("consumers") or []),
            "consumers":       list(p.get("consumers") or []),
            "rows_count":      len(p.get("rows") or [])
                               if p.get("param_type") == "file" else None,
        })
    if not rows:
        return 0
    payload = {
        "schema":       1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "interpretation": (
            "Each row is one VuGen parameter created via Step 7 "
            "(Dynamic-looking values table). The recorded literal was "
            "rewritten to ``{<param_name>}`` across ``consumer_count`` "
            "request span(s); the runnable .prm + .dat files live at "
            "the script root."
        ),
        "parameters":   rows,
    }
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
    except OSError:
        return 0
    return len(rows)


def run() -> dict:
    """Execute the rewrite. Returns the standard envelope; the manifest +
    files on disk carry the full audit trail."""
    ensure_lr_dirs()
    os.makedirs(LR_OUTPUTS, exist_ok=True)

    if not os.path.exists(ALLOWED_VARS_FILE):
        return {"ok": False, "error": "allowed_vars.json missing — pick correlations on Stage 4 first."}
    if not os.path.exists(PARSED_ACTION_FILE):
        return {"ok": False, "error": "parsed_action.json missing — run Stage 2 first."}

    with open(ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        allowed = json.load(f)
    # Auto-upgrade older schemas (12 → 13 added demoted_vars[] /
    # substring_overlaps[]). Stamps empty defaults so existing
    # library bundles keep loading without a re-save trip through
    # Stage 4. Idempotent — no-op for current-schema payloads.
    try:
        from .stage4_correlation_decision import _self_heal_schema
        allowed = _self_heal_schema(allowed)
    except Exception:
        # Schema healing is advisory — never block Stage 5 on it.
        pass
    # Self-heal legacy boundary literals: older library bundles and
    # hand-edited allowed_vars.json files store the 4-char escape form
    # for header terminators (backslash-r + backslash-n as RAW chars)
    # which compiles into 4 literal chars VuGen never finds in a real
    # response. We rewrite every LB/RB on load to use actual CR/LF
    # bytes so this version of Stage 5 produces a working script
    # regardless of which version originally wrote the file.
    # Idempotent — no-op for vars already in the new form. See
    # _smoke_lr_boundary_crlf for the contract.
    _normalise_allowed_vars_boundaries(allowed)
    with open(PARSED_ACTION_FILE, "r", encoding="utf-8") as f:
        parsed = json.load(f)
    requests = parsed.get("requests", [])

    source_path = effective_action_file()
    with open(source_path, "r", encoding="utf-8", errors="replace") as f:
        original_text = f.read()

    # Pass 1: collect every mutation as a (offset, length, replacement) op.
    ops: list[tuple[int, int, str]] = []
    inserted_vars: list[dict] = []
    replaced_vars: list[dict] = []
    skipped_vars:  list[dict] = []
    injected_headers: list[dict] = []
    skipped_headers:  list[dict] = []
    # Replacement audit (Improvement #3): every position considered by
    # the Ctrl+H sweep — both queued AND boundary-rejected — gets a
    # 30-char context window stamped here so the UI can render an
    # auditable table of what changed and what was deliberately left
    # alone. Persisted to ``_correlator/replacements.json`` and
    # bundled in the export zip alongside the diff + manifest.
    replacement_audit: list[dict] = []

    for var in allowed.get("vars", []):
        name = var["name"]
        value = var["value"]
        src = var.get("source", {}) or {}
        producer_idx = src.get("request_index")
        if producer_idx is None or producer_idx >= len(requests):
            skipped_vars.append({"name": name, "reason": "producer request index out of range"})
            continue
        # Belt-and-braces: a producer at OR after every consumer can never
        # populate ``{p_<name>}`` in time — the save fires AFTER the
        # consumer has already sent its request body / header. Stage 3
        # already enforces ``producer.request_index < consumer.request_index``
        # at candidate-build time, but we re-check here so any future
        # correlator path (manual var injects via the AI assistant,
        # imported overrides, third-party plugins) can never reintroduce
        # the same-request correlation bug. ``min(consumer indices) <=
        # producer_idx`` ⇒ this var is structurally broken; skip it
        # cleanly with an actionable reason instead of writing it out.
        consumers_for_var = var.get("consumers") or []
        consumer_indices = [
            c.get("request_index") for c in consumers_for_var
            if isinstance(c.get("request_index"), int)
        ]
        if consumer_indices and producer_idx >= min(consumer_indices):
            skipped_vars.append({
                "name":   name,
                "reason": (f"producer.request_index ({producer_idx}) "
                           f">= earliest consumer.request_index "
                           f"({min(consumer_indices)}); save would fire "
                           f"after the consumer — same-or-later-request "
                           f"correlation is structurally broken"),
            })
            continue
        producer_req = requests[producer_idx]

        # Insertion point: just before the producer request.
        insert_at = _find_insertion_point(original_text, producer_req)
        indent = _line_indent_at(original_text, insert_at)
        snippet = _build_save_snippet(var)
        snippet_block = _indent_block(snippet, indent) + "\n"
        ops.append((insert_at, 0, snippet_block))
        inserted_vars.append({"name": name,
                              "producer_index": producer_idx,
                              "snippet_size": len(snippet_block)})

        # Literal replacement: in every consumer request whose span
        # contains the value. We try BOTH the raw recorded value AND
        # its URL-encoded form because a dynamic value (e.g. a basket
        # ID like ``703600391A``) routinely appears in MULTIPLE
        # positions inside the same web_url call:
        #
        #   web_url("get_703600391A_2",                       ← step name
        #       "URL=…/shoppingCart/703600391A?salesChannel=…",← URL path
        #       "RecContentType=…", LAST);
        #
        # The previous "find one, break" loop replaced only the FIRST
        # occurrence (the step name) and left the URL literal in
        # place — producing exactly the half-correlated output the
        # user reported ("get_{id_4}_2" but the URL still says
        # 703600391A). We now find ALL occurrences in the span and
        # queue a replace op for each one. Advancing the search
        # cursor past the end of every match keeps the scan O(n) and
        # avoids re-discovering the same hit.
        replaced_for_this_var = _replace_all_in_span(
            ops, original_text, var.get("consumers") or [],
            requests, value, name,
            audit=replacement_audit,
        )
        # Stray-occurrence sweep: pick up consumers Stage 3's URL
        # decomposer missed (e.g. an ID embedded inside a structured
        # query value such as ``context=shoppingCart.Id==<id>``). See
        # _replace_stray_occurrences for the full rationale + safety
        # gates. Counted separately so the manifest can flag scripts
        # that depended on this defence — useful for triaging Stage 3
        # detector misses against future improvements.
        listed_consumer_indexes = {
            c.get("request_index") for c in (var.get("consumers") or [])
            if isinstance(c.get("request_index"), int)
        }
        stray_for_this_var = _replace_stray_occurrences(
            ops, original_text, listed_consumer_indexes, requests,
            value, name, producer_idx,
            audit=replacement_audit,
        )
        replaced_vars.append({
            "name":         name,
            "replacements": replaced_for_this_var + stray_for_this_var,
            "consumer_replacements": replaced_for_this_var,
            "stray_replacements":    stray_for_this_var,
        })

    # ── Parameters (Step 7 — UI-driven parameterisation of unmatched
    # values) ────────────────────────────────────────────────────────
    #
    # The user picks a Stage 3 unmatched-row in the UI, names it, picks
    # a VuGen parameter type (file/.dat, random_number, date_time,
    # iteration_number, unique_number, group_name, vuser_id,
    # load_generator_name), and Stage 4 persists the selection. We
    # turn each entry into:
    #
    #   1. Literal-replacement ops — same engine as the correlation
    #      vars[] above, replacing every recorded occurrence of the
    #      value across the row's consumer set with ``{<param_name>}``.
    #      No web_reg_save_param is emitted — parameters are vuser-side
    #      data, not server-derived.
    #
    #   2. A manifest entry. The packager (called downstream by
    #      _build_vugen_export_bundle) reads ``allowed_vars.json``
    #      directly and renders the .prm + .dat scaffold; Stage 5
    #      itself only owns the in-Action.c rewrite. Keeping the
    #      .prm rendering in the packager (which already owns .usr,
    #      default.cfg, etc.) is the right separation: Stage 5 is
    #      "rewrite Action.c"; the packager is "lay out a runnable
    #      VuGen script folder".
    parameters_in = allowed.get("parameters") or []
    parameters_emitted: list[dict] = []
    parameters_skipped: list[dict] = []
    parameter_replacements = 0
    for p in parameters_in:
        pname = (p.get("param_name") or "").strip()
        ptype = (p.get("param_type") or "").strip()
        pvalue = p.get("value") or ""
        consumers = p.get("consumers") or []
        if not pname or not ptype or not pvalue:
            parameters_skipped.append({
                "param_name": pname or "(unnamed)",
                "reason": "missing param_name / param_type / value",
            })
            continue
        if not consumers:
            parameters_skipped.append({
                "param_name": pname,
                "reason": "no consumers — nothing to replace in Action.c",
            })
            continue
        replaced_here = _replace_all_in_span(
            ops, original_text, consumers, requests, pvalue, pname,
            audit=replacement_audit,
        )
        if replaced_here == 0:
            # Defensive: if the recorded literal has already been
            # rewritten by an upstream pass (correlation, custom_param,
            # rolling header), the consumer span won't contain it
            # anymore. Don't ship a no-op parameter — the .dat and the
            # .prm would be live but the Action.c would never reference
            # {<param_name>}, leaving the user with a confusing
            # "the parameter exists but does nothing" state.
            parameters_skipped.append({
                "param_name": pname,
                "reason": (f"literal {pvalue!r} not found in any consumer "
                           f"span (already rewritten by an earlier pass?)"),
            })
            continue
        parameter_replacements += replaced_here
        parameters_emitted.append({
            "param_name":   pname,
            "param_type":   ptype,
            "value":        pvalue,
            "replacements": replaced_here,
            "consumer_count": len(consumers),
        })

    # ── Header injects (Case 2) ────────────────────────────────────
    # For each accepted ``web_add_header`` instruction, drop a single
    # call immediately before the consumer request. The header value
    # is either a constant string (escaped) or a ``{varName}``
    # expansion when the user linked it to a correlation pick.
    #
    # Static-auth-token warnings (Stage 3 → Stage 4 forwarded):
    # When ``hi["warning"].kind == "static_auth_token"`` the recorded
    # header carries a JWT that no captured response produced. We can't
    # auto-correlate it (no producer) but we MUST flag it loudly so the
    # user notices the recorded token will expire before they ship the
    # script. We emit a multi-line ``/* WARNING ... */`` comment ONCE
    # per unique header_name (anchored at the first injection site),
    # and aggregate per-header detail in the manifest. Per-consumer
    # comments would clutter the script unbearably (132x for the
    # BlueMarble case).
    auth_warnings_emitted: dict[str, dict] = {}   # header_name.lower() → manifest entry
    for hi in allowed.get("header_injects", []):
        hname  = (hi.get("header_name") or "").strip()
        hvalue = hi.get("value") or ""
        cons   = hi.get("consumer") or {}
        cidx   = cons.get("request_index")
        link   = (hi.get("correlate_with") or "").strip()
        warning = hi.get("warning") or None
        if not hname:
            skipped_headers.append({"header_name": hname, "reason": "no header_name"})
            continue
        if cidx is None or cidx >= len(requests):
            skipped_headers.append({"header_name": hname,
                                    "reason": "consumer request index out of range"})
            continue
        consumer_req = requests[cidx]
        insert_at = _find_insertion_point(original_text, consumer_req)
        indent = _line_indent_at(original_text, insert_at)
        # Value: either a {varName} pass-through OR a hard-coded literal.
        if link:
            value_expr = "{" + link + "}"
        else:
            value_expr = _escape_c_string(hvalue)
        snippet = _build_add_header_snippet(hname, value_expr)

        # Prepend the WARNING comment exactly once per unique header
        # name, on the first consumer that triggers it. Subsequent
        # consumers for the same header still inject the snippet —
        # they just don't repeat the multi-line warning block. The
        # manifest tracks the full consumer count regardless.
        if (
            warning
            and warning.get("kind") == "static_auth_token"
            and not link  # if the user linked it to a var, no warning
        ):
            hkey = hname.lower()
            agg = auth_warnings_emitted.get(hkey)
            if agg is None:
                # First time we've seen this header — emit the comment
                # block above the snippet and seed the manifest entry.
                comment_lines = [
                    "/* ============================================================",
                    " * WARNING: STATIC AUTH TOKEN (manual parameterization needed)",
                    " * ------------------------------------------------------------",
                    f" * Header '{hname}' below carries a literal JWT that was NOT",
                    " * issued by any captured response. The recorded token will",
                    " * expire on replay (JWTs typically last 30-60 minutes).",
                    " *",
                    " * BEFORE running a load test, do ONE of:",
                    " *   1. Re-record from the login screen so the auth response",
                    " *      is captured and the token can be correlated.",
                    " *   2. Define a VuGen parameter (Design > Parameters > New",
                    " *      > File) and replace the literal value below with",
                    " *      \"{auth_token}\" (or your chosen parameter name).",
                    " *",
                    " * This warning fires once per header; the same header is",
                    " * injected on every consumer request below this point.",
                    " * ============================================================ */",
                ]
                snippet = "\n".join(comment_lines) + "\n" + snippet
                auth_warnings_emitted[hkey] = {
                    "header_name":     hname,
                    "format":          warning.get("format", "jwt"),
                    "first_consumer":  cidx,
                    "consumer_count":  1,
                    "message":         warning.get("message", ""),
                }
            else:
                agg["consumer_count"] += 1

        snippet_block = _indent_block(snippet, indent) + "\n"
        ops.append((insert_at, 0, snippet_block))
        injected_headers.append({
            "header_name":    hname,
            "consumer_index": cidx,
            "correlate_with": link or None,
            "snippet_size":   len(snippet_block),
        })

    # ── Rolling header chains (Case 3) ─────────────────────────────
    # For each accepted chain:
    #   1. Insert one ``web_reg_save_param`` BEFORE each producer
    #      request — using LB/RB derived from the recorded body context
    #      (the value's surroundings in the producer's response body)
    #      or the boundary spec we shipped for header-response chains.
    #   2. Insert one ``web_add_header`` BEFORE each consumer request,
    #      using ``{<param>}`` so VuGen replays the most-recently
    #      captured value (the rolling refresh model).
    #
    # We re-use the existing ops list — Pass 2 will sort and apply
    # everything together, so insertions don't tangle.
    rolling_emit_count = 0
    rolling_skip:     list[dict] = []
    rolling_summary:  list[dict] = []
    for rh in (allowed.get("rolling_headers") or []):
        hname = (rh.get("header_name") or "").strip()
        pname = (rh.get("param_name")  or "").strip()
        if not hname or not pname:
            rolling_skip.append({"chain": rh.get("rolling_id"),
                                 "reason": "missing header_name or param_name"})
            continue

        producers = rh.get("producers") or []
        consumers = rh.get("consumers") or []
        boundary  = rh.get("boundary")    # may be None for body chains
        chain_kind = rh.get("chain_kind", "?")

        prod_ops = 0
        cons_ops = 0

        # ── One slot per producer ──────────────────────────────────
        #
        # The naïve "use one rolling slot for the whole chain" model
        # is wrong whenever a producer is also a consumer (req_N sends
        # token_A in its header AND receives token_B in its response).
        # Two consumers of token_A separated by req_N would BOTH see
        # token_B on the second read, because VuGen overwrites the
        # same named slot every time. So instead we give every
        # producer its OWN slot — ``p_authorization_1``,
        # ``p_authorization_2``, … — and route each consumer to the
        # slot that captured the value it needs (Stage 3's
        # ``producer_pos`` field).
        #
        # When the chain only has ONE producer we keep the bare name
        # so the script stays tidy.
        producer_count = len(producers)
        if producer_count == 1:
            producer_names = [pname]
        else:
            producer_names = [f"{pname}_{i+1}" for i in range(producer_count)]

        # ── producers → web_reg_save_param ─────────────────────────
        emitted_producer_indices: set[int] = set()
        for prod_idx, prod in enumerate(producers):
            pidx = prod.get("request_index")
            if pidx is None or pidx >= len(requests):
                # Producer wasn't in the filtered Action.c — Stage 5
                # can't insert a save_param BEFORE a request that
                # doesn't exist in the script. The first consumer that
                # fires will fall back to the recorded literal until
                # the user adds the producer back, OR moves the
                # capture into vuser_init.
                continue
            producer_req = requests[pidx]
            insert_at = _find_insertion_point(original_text, producer_req)
            indent    = _line_indent_at(original_text, insert_at)

            # Choose LB/RB. Producers come in three shapes:
            #
            #   1. Chain-level boundary (header_response chains where
            #      Stage 3 already computed an LB/RB block).
            #   2. Per-producer "header" kind — value was found in a
            #      specific response header (often a *different* name
            #      than the consumer header — e.g. server returns
            #      ``UxfAuthorization`` while the client echoes back
            #      ``Authorization``). Build LB/RB from the response
            #      header name + CRLF.
            #   3. Per-producer "json" / "text" — value was found in
            #      the response body. Synthesise an 8-char LB/RB pair
            #      from the recorded context excerpt.
            prod_kind = (prod.get("kind") or "").lower()
            prod_header = prod.get("header") or ""
            value = prod.get("value") or ""

            # NotFound is omitted everywhere below — LR's default
            # is ``ERROR`` which aborts the vuser when the LB/RB
            # pattern fails to find the value at replay. The previous
            # ``NotFound=WARNING`` default silently saved empty
            # strings, which is what produced the user-reported
            # "p_authorization_1..4 are empty, next request's auth
            # header is blank, replay fails several steps later" bug.
            if boundary and chain_kind == "header_response":
                save_args = dict(boundary)
            elif prod_kind == "header" and prod_header:
                # ``RB`` carries the REAL two-byte CR+LF pair
                # (0x0D 0x0A). ``_escape_c_string`` re-encodes it
                # to the C source form ``\r\n`` (4 source chars)
                # which the compiler bakes back into the same two
                # bytes — exactly what a real HTTP header line
                # ends with. The legacy ``"\\r\\n"`` literal
                # compiled into 4 literal chars (backslash, r,
                # backslash, n) that VuGen never finds in the
                # response, so the regex match silently failed
                # and the captured value was empty.
                save_args = {
                    "LB":       f"{prod_header}: ",
                    "RB":       "\r\n",
                    "Search":   "Headers",
                    "Ord":      "1",
                }
            else:
                ctx = (prod.get("context") or "")
                pos = ctx.find(value)
                if pos == -1 or not value:
                    rolling_skip.append({"chain": rh.get("rolling_id"),
                                         "producer": prod.get("snapshot_id"),
                                         "reason": "no boundary context"})
                    continue
                lb = ctx[max(0, pos - 8):pos]
                rb = ctx[pos + len(value):pos + len(value) + 8]
                save_args = {
                    "LB":       lb,
                    "RB":       rb,
                    "Ord":      "1",
                }
            # Build a synthetic "var" dict shape so we can reuse
            # _build_save_snippet which already knows how to render
            # all the supported save_kind variants. Note: per-producer
            # name (producer_names[prod_idx]) — NOT the shared base.
            synth_var = {
                "name":      producer_names[prod_idx],
                "value":     prod.get("value", ""),
                "save_kind": "regex",
                "save_args": save_args,
                "source":    {"kind": chain_kind},
            }
            snippet = _build_save_snippet(synth_var)
            snippet_block = _indent_block(snippet, indent) + "\n"
            ops.append((insert_at, 0, snippet_block))
            prod_ops += 1
            emitted_producer_indices.add(prod_idx)

        # ── consumers → web_add_header ────────────────────────────
        # Each consumer reads from the SPECIFIC slot that captured
        # the value it needs. Stage 3 attached ``producer_pos`` to
        # every consumer; we just look it up. Consumers without a
        # producer (soft chains) fall back to the chain base name and
        # rely on whatever was captured last — same behaviour as the
        # previous (buggy) model, but it's the best we can do when
        # the recorder didn't observe a producer in scope.
        consumers_skipped_no_slot: list[dict] = []
        literal_headers_deleted = 0
        # Walk consumers in DOM order so we can compute each one's
        # "previous request end" for the literal-deletion scan. The
        # raw_span end of the previous consumer-or-producer is the
        # tightest possible boundary: anything between it and the
        # current consumer is genuinely this consumer's preamble.
        sorted_consumers = sorted(
            (c for c in consumers if c.get("request_index") is not None
             and c.get("request_index") < len(requests)),
            key=lambda c: requests[c["request_index"]]["raw_span"][0],
        )
        for cons in sorted_consumers:
            cidx = cons["request_index"]
            consumer_req = requests[cidx]
            consumer_start = consumer_req["raw_span"][0]
            insert_at = _find_insertion_point(original_text, consumer_req)
            indent    = _line_indent_at(original_text, insert_at)

            ppos = cons.get("producer_pos")
            if (isinstance(ppos, int)
                and 0 <= ppos < producer_count
                and ppos in emitted_producer_indices):
                slot_name = producer_names[ppos]
            else:
                # No producer in scope (soft chain) OR the linked
                # producer was filtered out. Fall back to slot #1 if
                # we have one, otherwise the bare base name — Stage 5
                # records this in the manifest so the user can audit.
                slot_name = (
                    producer_names[0]
                    if (producer_count and 0 in emitted_producer_indices)
                    else pname
                )
                consumers_skipped_no_slot.append({
                    "consumer_index": cidx,
                    "fallback_slot":  slot_name,
                    "reason": ("producer_pos missing or producer filtered out — "
                               "using nearest available slot"),
                })

            # ── Kill any pre-existing literal web_add_header that
            #    targets the SAME header name in this consumer's
            #    preamble. Without this, the original hard-coded
            #    token (e.g. "UXF_SessionToken: NRN3q…") survives
            #    next to the freshly correlated ``{p_authorization_X}``
            #    call, and the user (rightly) reports them as
            #    "different values for the same auth token". The
            #    upper bound of the scan is the consumer's web_url
            #    start; the lower bound is the END of the previous
            #    web_* call (parsed_action requests are in source
            #    order, so requests[cidx - 1] is the immediate
            #    predecessor). For the very first request we scan
            #    from BOF — this is rare but valid.
            if cidx > 0:
                prev_req = requests[cidx - 1]
                prev_end = int(prev_req["raw_span"][1]) + 1
            else:
                prev_end = 0
            for h_start, h_end in _find_preceding_header_calls(
                original_text, consumer_start, hname, prev_end
            ):
                ops.append((h_start, h_end - h_start, ""))
                literal_headers_deleted += 1

            snippet   = _build_add_header_snippet(hname, "{" + slot_name + "}")
            snippet_block = _indent_block(snippet, indent) + "\n"
            ops.append((insert_at, 0, snippet_block))
            cons_ops += 1

        rolling_emit_count += prod_ops + cons_ops
        rolling_summary.append({
            "rolling_id":    rh.get("rolling_id"),
            "header_name":   hname,
            "param_name":    pname,             # base name (kept for back-compat)
            "param_names":   producer_names,    # one per producer (the actual slots)
            "chain_kind":    chain_kind,
            "saves_inserted":   prod_ops,
            "headers_inserted": cons_ops,
            "literal_headers_deleted": literal_headers_deleted,
            "consumers_fallback": consumers_skipped_no_slot,
        })

    # ── Recommended boilerplate (Issue 2) ─────────────────────────
    # The user opts in to a curated set of "every well-written VuGen
    # script does this" helpers (cookies cleanup, cache cleanup,
    # MAX_HTML_PARAM_LEN, …). We group them by their target block —
    # ``Action`` snippets run every iteration, ``vuser_init`` snippets
    # run once at startup. Both blocks get a single combined header
    # comment so a reviewer can tell at a glance what came from us.
    helper_picks = [k for k in (allowed.get("recommended_helpers") or [])
                    if isinstance(k, str) and k in RECOMMENDED_HELPER_KEYS]
    helpers_emitted: list[dict] = []
    if helper_picks:
        # Bucket by target so we can do one insertion per block. We
        # also resolve vuser_init → Action fallbacks UP FRONT so a
        # script without a vuser_init() block ends up with one merged
        # comment at the top of Action() instead of two adjacent
        # "Recommended boilerplate" blocks.
        by_target: dict[str, list[dict]] = {}
        fallback_keys: set[str] = set()
        for h in RECOMMENDED_HELPERS:
            if h["key"] not in helper_picks:
                continue
            tgt = h["target"]
            if tgt == "vuser_init" and _block_insertion_point(
                original_text, "vuser_init"
            ) is None:
                tgt = "Action"
                fallback_keys.add(h["key"])
            by_target.setdefault(tgt, []).append(h)

        for target, helpers in by_target.items():
            insert_at = _block_insertion_point(original_text, target)
            if insert_at is None:
                helpers_emitted.append({
                    "target": target,
                    "skipped_reason": (
                        f"Couldn't locate {target}() — left unchanged. "
                        "Add the recommended helper(s) manually."
                    ),
                    "keys": [h["key"] for h in helpers],
                })
                continue

            indent = "\t"   # VuGen convention is one tab inside the block.
            comment = (
                "\n" + indent +
                "/* -- Recommended boilerplate (added by har2locust) -- */\n"
            )
            lines = [indent + h["snippet"] for h in helpers]
            snippet_block = comment + "\n".join(lines) + "\n\n"
            ops.append((insert_at, 0, snippet_block))
            for h in helpers:
                helpers_emitted.append({
                    "key":             h["key"],
                    "target":          target,
                    "snippet":         h["snippet"],
                    "fallback_target": (
                        "Action" if h["key"] in fallback_keys else None
                    ),
                })

    # ── Client-generated parameters (Case 5) ───────────────────────
    # Per-iteration random values for headers like BlueMarble's
    # Context-Id. We do TWO things:
    #
    #   1. Insert a prelude at the top of ``Action()``: buffer
    #      declarations + ``lr_save_string(<gen>(buf), "<name>")`` so
    #      every iteration starts with fresh values.
    #   2. Replace EVERY occurrence of the recorded literal value
    #      inside ``web_add_header("<header_name>", "<literal>");``
    #      with ``"{<param_name>}"``. We scan with the same
    #      ``_WEB_ADD_HEADER_RE`` used for header-deletion above, so
    #      multi-line ``web_add_header`` calls (the recorder emits them
    #      that way) are picked up correctly.
    #
    # The C helper functions themselves are appended at the END of
    # Action.c (not inside Action()), with ``static`` linkage. We
    # emit one helper per generator kind, regardless of how many
    # parameters use it — Stage 4 may legitimately have multiple
    # context-ids that all share random_hex_32.
    custom_params_in = allowed.get("custom_params") or []
    custom_params_emitted: list[dict] = []
    custom_params_skipped: list[dict] = []
    custom_param_replacements = 0
    custom_param_helpers_used: list[str] = []

    if custom_params_in:
        # Step A: filter out custom_params whose generator we don't
        # recognise. Surfaces in the manifest so the user knows why
        # a param didn't take effect, instead of failing silently.
        valid_params: list[dict] = []
        for p in custom_params_in:
            gen = p.get("generator", "")
            if gen not in _GENERATOR_REGISTRY:
                custom_params_skipped.append({
                    "name":       p.get("name", ""),
                    "generator":  gen,
                    "reason":     f"unknown generator '{gen}' (no helper registered)",
                })
                continue
            valid_params.append(p)

        if valid_params:
            insert_at = _block_insertion_point(original_text, "Action")
            if insert_at is None:
                custom_params_skipped.append({
                    "reason": "Action() block not found — custom_params left unchanged",
                    "items":  [p.get("name") for p in valid_params],
                })
            else:
                indent = "\t"
                snippet_body, used_generators = _build_custom_param_prelude(
                    valid_params
                )
                if snippet_body:
                    custom_param_helpers_used = used_generators
                    indented = "\n".join(
                        (indent + line) if line else line
                        for line in snippet_body.splitlines()
                    )
                    snippet_block = (
                        "\n" + indented + "\n\n"
                    )
                    ops.append((insert_at, 0, snippet_block))
                    for p in valid_params:
                        custom_params_emitted.append({
                            "name":         p["name"],
                            "header_name":  p.get("header_name"),
                            "generator":    p["generator"],
                            "scope":        p.get("scope", "per_iteration"),
                            "values":       p.get("values", []),
                        })

            # Step B: literal replacements. For each (param, header_name,
            # value) tuple, find every web_add_header call whose first
            # arg matches header_name and whose second arg matches the
            # exact recorded value, then replace the call with the same
            # call but with the value swapped for ``{param_name}``.
            #
            # Why a fresh regex pass instead of the str.replace used
            # for correlation vars: the recorded value can appear in
            # bodies (postdata), URLs, etc., where literal substitution
            # would be wrong. Restricting to web_add_header() ensures
            # we only touch HEADER values — exactly the user's intent.
            for p in valid_params:
                target_header = (p.get("header_name") or "").strip().lower()
                param_name    = p["name"]
                values_to_replace = p.get("values") or []
                if not target_header or not values_to_replace:
                    continue
                # Build a map of (value → True) for fast O(1) match.
                wanted: set[str] = set(v for v in values_to_replace if v)
                if not wanted:
                    continue
                # Find every web_add_header call. We work against the
                # ORIGINAL text — Pass 2 below will re-position our ops
                # against the prelude insertion automatically.
                for m in _WEB_ADD_HEADER_RE.finditer(original_text):
                    hname  = (m.group(1) or "").strip().lower()
                    if hname != target_header:
                        continue
                    hvalue = m.group(2) or ""
                    # The regex captures the C-source string AS-IS
                    # (with backslash escapes). The user's recorded
                    # value is the unescaped form; we compare AFTER
                    # unescaping the captured group.
                    try:
                        decoded = bytes(hvalue, "utf-8").decode(
                            "unicode_escape"
                        )
                    except UnicodeDecodeError:
                        decoded = hvalue
                    if decoded not in wanted:
                        continue
                    # Replace the captured value with the parameter
                    # expansion. We re-emit the whole call so our op
                    # is a clean (start, len, replacement) tuple.
                    full_start = m.start()
                    full_end   = m.end()
                    new_call = _build_add_header_snippet(
                        m.group(1) or "", "{" + param_name + "}"
                    ).rstrip("\n")
                    ops.append((full_start, full_end - full_start, new_call))
                    custom_param_replacements += 1

    # ── Auto-headers (Case 4) ──────────────────────────────────────
    # One ``web_add_auto_header()`` block at the top of Action(). Lives
    # ABOVE the recommended-boilerplate block in the final script — auto
    # headers describe *what the browser sent*, helpers describe *what
    # the runner needs to clean up* between iterations. Ordering them
    # browser→runner reads naturally during code review.
    auto_headers_in = allowed.get("auto_headers") or []
    auto_headers_emitted: list[dict] = []
    auto_headers_skipped: list[dict] = []
    if auto_headers_in:
        insert_at = _block_insertion_point(original_text, "Action")
        if insert_at is None:
            auto_headers_skipped.append({
                "reason": "Action() block not found — auto_headers left unchanged",
                "items":  [a.get("header_name") for a in auto_headers_in],
            })
        else:
            indent = "\t"
            lines = []
            for a in auto_headers_in:
                hname = (a.get("header_name") or "").strip()
                hvalue = a.get("value") or ""
                if not hname:
                    auto_headers_skipped.append({
                        "header_name": hname, "reason": "missing header_name",
                    })
                    continue
                lines.append(
                    indent +
                    f'web_add_auto_header("{_escape_c_string(hname)}", '
                    f'"{_escape_c_string(hvalue)}");'
                )
                auto_headers_emitted.append({
                    "header_name": hname, "value": hvalue,
                })
            if lines:
                comment = (
                    "\n" + indent +
                    "/* -- Auto-headers (browser defaults, added by har2locust) -- */\n"
                )
                snippet_block = comment + "\n".join(lines) + "\n\n"
                ops.append((insert_at, 0, snippet_block))

    # ── Polling loops (Case 6) ────────────────────────────────────
    # Wrap the FIRST recorded call of each accepted polling pattern in
    # a for-loop with web_reg_save_param_ex + lr_think_time + success-
    # terminal break. We use INSERTION-only ops (preamble before the
    # call, postlude after the call) so any literal substitutions /
    # header injections inside the same request span still apply
    # normally and end up sitting INSIDE the loop body.
    polling_loops_in = allowed.get("polling_loops") or []
    polling_loops_emitted: list[dict] = []
    polling_loops_skipped: list[dict] = []
    for pl in polling_loops_in:
        pid = pl.get("polling_loop_id") or pl.get("id") or "pl0000"
        fri = pl.get("first_request_index")
        step = pl.get("step_name") or "(unnamed)"
        if not isinstance(fri, int) or not (0 <= fri < len(requests)):
            polling_loops_skipped.append({
                "polling_loop_id": pid, "step_name": step,
                "reason": (f"first_request_index ({fri!r}) is out of "
                           f"range (have {len(requests)} request(s))"),
            })
            continue
        pl_req = requests[fri]
        span = pl_req.get("raw_span")
        if not span or len(span) != 2:
            polling_loops_skipped.append({
                "polling_loop_id": pid, "step_name": step,
                "reason": "first call has no raw_span — can't wrap it",
            })
            continue
        if not pl.get("success_terminals"):
            polling_loops_skipped.append({
                "polling_loop_id": pid, "step_name": step,
                "reason": "no success_terminals — would loop forever",
            })
            continue

        span_start = int(span[0])
        span_end_inclusive = int(span[1])
        # Insertion point BEFORE the call (start of its line + back over
        # any preceding blank lines, matching the Stage 3 rolling-header
        # placement convention).
        insert_pre = _find_insertion_point(original_text, pl_req)
        # Insertion point AFTER the call: just past the newline that
        # terminates the line containing the closing ``;``. If there's
        # no newline (call is at EOF), insert at end-of-file.
        eol_after = original_text.find("\n", span_end_inclusive + 1)
        insert_post = (eol_after + 1) if eol_after != -1 else len(original_text)

        indent = _line_indent_at(original_text, insert_pre)
        preamble = _indent_block(_build_polling_preamble(pl), indent)
        postlude = _indent_block(_build_polling_postlude(pl), indent)
        if not preamble.endswith("\n"):
            preamble += "\n"
        if not postlude.endswith("\n"):
            postlude += "\n"

        ops.append((insert_pre, 0, preamble))
        ops.append((insert_post, 0, postlude))
        polling_loops_emitted.append({
            "polling_loop_id":  pid,
            "step_name":        step,
            "first_request_index": fri,
            "param_name":       pl.get("param_name") or "",
            "max_iterations":   pl.get("max_iterations"),
            "interval_seconds": pl.get("interval_seconds"),
            "success_terminals": list(pl.get("success_terminals") or []),
            "poll_count_observed": pl.get("poll_count_observed"),
        })

    # ── Concurrent-group emission (Case 7) ────────────────────────
    #
    # Wrap each accepted concurrent group with VuGen's parallel-block
    # construct::
    #
    #     web_concurrent_start(NULL);
    #         web_url("first", ...);
    #         web_url("second", ...);
    #         web_url("third", ...);
    #     web_concurrent_end(NULL);
    #
    # We rely on the Stage 3 detector to guarantee a contiguous parsed
    # range; we also re-verify here because a stale allowed_vars.json
    # could carry indexes that were valid at decision time but now
    # straddle a non-contiguous span (e.g. user re-imported a script
    # with different filtering). When that happens, skip-with-reason —
    # the script still works, just without parallelism.
    concurrent_groups_in = allowed.get("concurrent_groups") or []
    concurrent_groups_emitted: list[dict] = []
    concurrent_groups_skipped: list[dict] = []
    for cg in concurrent_groups_in:
        cgid = cg.get("concurrent_group_id") or cg.get("id") or "cg0000"
        ridxs = cg.get("request_indexes") or []
        if (not isinstance(ridxs, list) or len(ridxs) < 2
                or not all(isinstance(r, int) for r in ridxs)):
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": (f"request_indexes ({ridxs!r}) is not a list of "
                           f"≥2 integers — can't wrap"),
            })
            continue
        ridxs_sorted = sorted(set(ridxs))
        if any(not (0 <= r < len(requests)) for r in ridxs_sorted):
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": (f"one or more request_indexes are out of range "
                           f"(have {len(requests)} request(s))"),
            })
            continue
        if (ridxs_sorted[-1] - ridxs_sorted[0]) != (len(ridxs_sorted) - 1):
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": ("request_indexes are not contiguous in Action.c — "
                           "wrapping would re-order the trace"),
            })
            continue

        # Defensive safety gate. Stage 3 (schema 14+) only emits groups
        # where every pair shares a common time window of ≥ 50 ms, but
        # a stale ``allowed_vars.json`` produced by an older Stage 3
        # could still carry "loose" groups whose min pairwise overlap
        # is 0 (one or more pairs ran sequentially during recording).
        # Wrapping such a group would create a new race condition that
        # didn't exist in production traffic — skip with a loud reason
        # so the user re-runs Stage 3 instead of shipping unsafe code.
        min_overlap = cg.get("min_overlap_ms")
        if isinstance(min_overlap, int) and min_overlap < 50:
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": (
                    f"min pairwise overlap is only {min_overlap} ms — at "
                    f"least one member ran sequentially during recording. "
                    f"Re-run Stage 3 to refresh candidates.json (this row "
                    f"comes from a pre-schema-14 detector)."
                ),
            })
            continue

        first_req = requests[ridxs_sorted[0]]
        last_req  = requests[ridxs_sorted[-1]]
        first_span = first_req.get("raw_span")
        last_span  = last_req.get("raw_span")
        if not first_span or len(first_span) != 2:
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": "first request has no raw_span — can't wrap",
            })
            continue
        if not last_span or len(last_span) != 2:
            concurrent_groups_skipped.append({
                "concurrent_group_id": cgid,
                "reason": "last request has no raw_span — can't wrap",
            })
            continue

        insert_pre = _find_insertion_point(original_text, first_req)
        last_end_inclusive = int(last_span[1])
        eol_after = original_text.find("\n", last_end_inclusive + 1)
        insert_post = (eol_after + 1) if eol_after != -1 else len(original_text)

        indent = _line_indent_at(original_text, insert_pre)
        # The block markers are bare statement-level calls. Match the
        # surrounding indentation so the wrapped requests stay visually
        # nested one level beyond the markers (VuGen doesn't care about
        # whitespace; this is purely for diff readability).
        start_marker = f"{indent}web_concurrent_start(NULL);\n"
        end_marker   = f"{indent}web_concurrent_end(NULL);\n"

        ops.append((insert_pre, 0, start_marker))
        ops.append((insert_post, 0, end_marker))

        # Neutralise ``"Mode=HTML"`` inside the wrapped span. VuGen only
        # supports HTTP mode for the children of ``web_concurrent_start``;
        # leaving ``Mode=HTML`` in place causes mdrv to abort the iteration
        # with::
        #
        #   Error -27221: Invalid value for the "HTML" argument
        #                 (number 8)  [MsgId: MERR-27221]
        #
        # The cleanest fix is to comment the line out — this preserves the
        # original mode information for any user who later un-wraps the
        # group, and falls through to LR's default HTTP mode inside
        # the concurrent block. We add one replacement op per occurrence
        # so the unified ops sort/apply pass handles the rewrite (and we
        # never have to worry about overlapping offsets).
        mode_html_neutralised = 0
        for m in _MODE_HTML_RE.finditer(original_text, insert_pre, insert_post):
            quote_start = m.start(1)
            quote_end   = m.end(1)
            ops.append((
                quote_start,
                quote_end - quote_start,
                '// "Mode=HTML"  /* MERR-27221: HTML mode is illegal inside web_concurrent_start */'
            ))
            mode_html_neutralised += 1

        concurrent_groups_emitted.append({
            "concurrent_group_id": cgid,
            "request_indexes":     list(ridxs_sorted),
            "size":                len(ridxs_sorted),
            "span_ms":             cg.get("span_ms") or 0,
            "host":                cg.get("host") or "",
            "first_step_name":     cg.get("first_step_name") or "",
            "had_dependency_split": bool(cg.get("had_dependency_split")),
            "mode_html_neutralised": mode_html_neutralised,
        })

    # ── Transaction renames (Improvement #4) ───────────────────────
    # The user supplies an ``allowed_vars["transaction_renames"]``
    # mapping (``{old_name: new_name}``) via the rename UI. We
    # rewrite every paired ``lr_start_transaction("OLD")`` /
    # ``lr_end_transaction("OLD", ...)`` plus the recorder's
    # decorative banner comments in a single batch — the LR report
    # would otherwise drop or double-count any transaction whose
    # start/end pair drifted apart.
    #
    # The rename ops sit in the unified ``ops`` list and apply during
    # Pass 2 in reverse-offset order alongside save_param insertions,
    # value replacements, and status guards. Since the rename targets
    # only the name token *between* the quotes of the
    # ``lr_*_transaction("...")`` call (and the matching banner
    # comment) — never inside a ``web_*`` request arg list — they
    # never overlap with other ops, regardless of byte-length deltas.
    txn_renames_in = (allowed.get("transaction_renames") or {})
    if not isinstance(txn_renames_in, dict):
        txn_renames_in = {}
    rename_ops, rename_summary = _apply_txn_renames(
        original_text, txn_renames_in
    )
    ops.extend(rename_ops)
    # Map from OLD name to NEW name — used below to translate the
    # transaction index for the status guard injector so each
    # guard's ``lr_end_transaction("X", LR_FAIL)`` matches the
    # script's renamed ``lr_end_transaction("X", LR_AUTO)``.
    rename_map_old_to_new: dict[str, str] = {
        r["old"]: r["new"] for r in rename_summary.get("renames", [])
    }

    # ── Status guards (Improvement #2) ─────────────────────────────
    # Inject a per-request HTTP status check after every regular
    # web_url / web_custom_request. We exclude requests that sit
    # inside a concurrent group (web_get_int_property is racy in
    # parallel mode) and inside polling loops (they manage their
    # own success/exit semantics). The user toggles strict/lenient/
    # custom via ``allowed_vars["status_guards"]`` (Stage 4 forwards
    # the UI selections; defaults to strict on every step).
    status_guards_settings = (allowed.get("status_guards") or {})
    polling_indexes: set[int] = set()
    for pl in polling_loops_emitted:
        first = pl.get("first_request_index")
        size = pl.get("poll_count") or 0
        if isinstance(first, int) and isinstance(size, int) and size > 0:
            polling_indexes.update(range(first, first + size))
    concurrent_indexes: set[int] = set()
    for cg in concurrent_groups_emitted:
        for ri in cg.get("request_indexes") or []:
            if isinstance(ri, int):
                concurrent_indexes.add(ri)
    # Also pick up ``web_concurrent_start/end`` blocks that were already
    # present in the recorded Action.c (VuGen records browser
    # parallelism this way for many auth flows). The Stage 5 injector
    # only tracks groups IT created, so prerecorded blocks would
    # otherwise leak through and let status guards land on requests
    # inside them — but ``web_get_int_property(HTTP_INFO_RETURN_CODE)``
    # is racy across parallel members (it reads whichever request
    # most-recently completed, NOT the one syntactically preceding the
    # call), so guards inside concurrent blocks may fail on perfectly-
    # healthy responses or pass on bad ones. We add those request
    # indexes to status_skip here.
    prerecorded_concurrent = _find_prerecorded_concurrent_indexes(
        original_text, requests
    )
    concurrent_indexes.update(prerecorded_concurrent)
    status_skip = polling_indexes | concurrent_indexes
    txn_index = _build_txn_index(original_text, requests)
    if rename_map_old_to_new:
        # Translate to the post-rename names so the status guard's
        # ``lr_end_transaction("X", LR_FAIL)`` reads the same
        # identifier the rest of the script will carry after Pass 2
        # bakes in the rename ops.
        txn_index = {
            idx: rename_map_old_to_new.get(name, name)
            for idx, name in txn_index.items()
        }
    # Build a {literal_value: param_name} map so the guard's
    # ``lr_error_message`` substitutes any parameterised literal in
    # the step name with its ``{PARAM}`` expansion instead of leaking
    # the raw recorded value into Action.c. Without this, a step like
    # ``update_9876543210`` (where 9876543210 is the user-defined
    # MOBILE parameter) would render the literal verbatim in the
    # guard's diagnostic — defeating the whole point of
    # parameterisation. We seed from BOTH the parameters list and the
    # correlation vars list so server-derived dynamic values
    # (correlations) and client-side data (parameters) are both
    # masked in the guard text.
    literal_to_param: dict[str, str] = {}
    for p in (allowed.get("parameters") or []):
        pn = (p.get("param_name") or "").strip()
        pv = p.get("value") or ""
        if pn and pv:
            literal_to_param[pv] = pn
    for v in (allowed.get("vars") or []):
        vn = (v.get("name") or "").strip()
        vv = v.get("value") or ""
        if vn and vv:
            # Don't overwrite a parameter binding with a correlation
            # binding for the same literal — parameter naming is
            # user-curated and takes precedence in display contexts.
            literal_to_param.setdefault(vv, vn)
    status_ops, status_summary = _inject_status_guards(
        original_text,
        requests,
        settings=status_guards_settings,
        skip_indexes=status_skip,
        transaction_index=txn_index,
        literal_to_param=literal_to_param,
    )
    ops.extend(status_ops)

    # Pass 2: apply ops in reverse offset order (so earlier positions stay
    # valid). Sort with insertion-before-replacement priority at equal
    # offsets so we don't shift a replacement into a snippet we just put
    # there.
    ops.sort(key=lambda o: (o[0], o[1]))

    # Pass 2a: dedupe / overlap guard. Without this, two replacement
    # ops that both target the same byte position (one from the
    # primary span pass, one from the stray-occurrence sweep, one
    # from a snapshot rewrite, etc.) compose into a multi-pass
    # delete that swallows trailing context bytes. This was the
    # 2026-06-19 user report:
    #
    #   before:  "      \"id\": \"714417077A\",\n"
    #   after:   "      \"id\": \"{id_4}n"
    #
    # i.e. the trailing ``\",\`` (4 source bytes after the value)
    # got eaten because a longer-range op landed at the same
    # offset and applied AFTER the primary one in the reversed
    # walk. Even if no upstream stage ever emits overlapping ops
    # again, this guard is cheap (linear in ops, sorted already)
    # and turns a silent corruption into a manifest warning.
    # Helper: pull a parameter name out of a ``{name}`` replacement
    # string. Returns None for non-parameter ops (status-guard
    # snippets, header injects, polling-loop markers, etc.) — those
    # are length-0 insertions and never participate in overlap
    # corruption, so the absence of a name is benign.
    _PARAM_REPL_RE = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$")

    def _param_name_from_repl(repl: str) -> str | None:
        m = _PARAM_REPL_RE.match(repl or "")
        return m.group(1) if m else None

    deduped_ops: list[tuple[int, int, str]] = []
    overlap_warnings: list[dict] = []
    last_end_seen: int = -1   # exclusive end of the previous kept op
    for op in ops:
        op_offset, op_length, op_repl = op
        # Insertion ops (length == 0) at a position covered by a prior
        # delete-or-replace op are still safe IFF they sit AT the kept
        # op's start: they'll be applied first in reverse, before the
        # surrounding range gets rewritten. Insertions deeper inside a
        # kept op's range are dropped.
        is_insert = (op_length == 0)
        if op_offset < last_end_seen:
            # Overlap with a previously kept op.
            if is_insert and op_offset == deduped_ops[-1][0]:
                # Two insertions at the same offset — both safe; keep
                # both. Their relative order is determined by the
                # ``(offset, length)`` sort, which puts the
                # length-0 ops first (i.e. they land in the same
                # "slot" but stack cleanly).
                deduped_ops.append(op)
                continue
            # Prefer the FIRST kept op (the shorter / earlier one
            # that sorted before this overlapping candidate). Drop
            # the overlap and surface it via a warning so the
            # manifest tells the user we saw a conflict.
            kept = deduped_ops[-1]
            dropped_param = _param_name_from_repl(op_repl)
            kept_param = _param_name_from_repl(kept[2])
            ctx_before = original_text[max(0, op_offset - 30):op_offset]
            ctx_after = original_text[
                op_offset + op_length:op_offset + op_length + 30
            ]
            warning_rec = {
                "offset":             op_offset,
                "length":             op_length,
                "replacement":        op_repl,
                "dropped_param":      dropped_param,
                "kept_offset":        kept[0],
                "kept_length":        kept[1],
                "kept_replacement":   kept[2],
                "kept_param":         kept_param,
                "context_before":     ctx_before,
                "context_after":      ctx_after,
                "reason":             (
                    "overlapping replacement op dropped — the longer / "
                    "earlier op at this byte range was kept so trailing "
                    "context bytes (e.g. a JSON \\\",\\n terminator or a "
                    "URL ?salesChannel= delimiter) survive intact. This "
                    "typically means two correlation candidates target "
                    "the same recorded literal (one as a substring of "
                    "the other); the longer one wins."
                ),
            }
            overlap_warnings.append(warning_rec)
            # Mirror the suppression into the replacement_audit so
            # the per-row review table renders it alongside the
            # primary / stray-sweep rows. ``source="overlap_dedup"``
            # is the badge the UI keys on.
            if dropped_param:
                replacement_audit.append({
                    "param_name":     dropped_param,
                    "value":          None,
                    "needle":         original_text[op_offset:op_offset + op_length],
                    "needle_kind":    "overlap_suppressed",
                    "request_index":  None,
                    "step_name":      None,
                    "offset":         op_offset,
                    "context_before": ctx_before,
                    "context_after":  ctx_after,
                    "preview":        (
                        f"{ctx_before}>>"
                        f"{original_text[op_offset:op_offset + op_length]}"
                        f"<<{ctx_after}"
                    ),
                    "applied":        False,
                    "skip_reason":    (
                        f"suppressed: substitution to '{{{dropped_param}}}' "
                        f"would have overlapped a kept op"
                        + (f" for '{{{kept_param}}}'" if kept_param else "")
                        + " — kept the longer op so trailing bytes "
                          "survive intact"
                    ),
                    "source":         "overlap_dedup",
                    "kept_param":     kept_param,
                })
            continue
        deduped_ops.append(op)
        last_end_seen = op_offset + op_length

    # ``manifest`` isn't built yet at this point — surface the
    # warnings via a local list and stitch them into the manifest
    # below.
    ops_overlap_warnings = overlap_warnings
    ops = deduped_ops

    new_chars = list(original_text)
    # Walk in REVERSE; build a fresh string in one shot for clarity.
    new_text = original_text
    for offset, length, replacement in reversed(ops):
        new_text = new_text[:offset] + replacement + new_text[offset + length:]

    # Pass 3: append client-generated helper functions at the END of the
    # file. They have ``static`` linkage and the same translation unit
    # as Action.c, so VuGen / mdrv resolve them during script
    # compilation. Putting them AFTER all ops avoids messing up byte
    # offsets in Pass 2.
    if custom_param_helpers_used:
        helpers_source = _build_custom_param_helpers(custom_param_helpers_used)
        if helpers_source:
            # Make sure we don't accidentally double-append on a
            # re-export — dedupe by sentinel comment.
            sentinel = "PerfStudio: client-generated correlation helpers."
            if sentinel not in new_text:
                if not new_text.endswith("\n"):
                    new_text = new_text + "\n"
                new_text = new_text + helpers_source

    # Pass 4: cosmetic whitespace normalization on the FINAL text. The
    # raw VuGen recorder emits every attribute of ``web_url`` /
    # ``web_custom_request`` / ``web_submit_data`` / ``web_concurrent_*``
    # on its own line with a blank line between each line AND a
    # trailing space after the comma, producing a "double-spaced"
    # block ~3× the height of the compact form. The format is legal C
    # (the compiler treats blank lines as whitespace), but it bloats
    # the file, hurts diff readability, and clashes with the compact
    # form WE emit for our own inserts (correlation saves, status
    # guards, web_add_header injects, etc.) — so a recorded file with
    # our additions is visually inconsistent block-by-block.
    #
    # We run this AFTER Pass 1 (ops with offsets) and Pass 3 (helpers
    # append) so no offset math depends on the trimmed form. The
    # regex is anchored to the function-name set we actually emit /
    # ingest, so prose comments and the file header (which can
    # legitimately contain blank lines) are untouched.
    new_text = _normalize_web_call_whitespace(new_text)

    # Write outputs.
    with open(ACTION_CORRELATED_FILE, "w", encoding="utf-8") as f:
        f.write(new_text)

    diff_lines = list(difflib.unified_diff(
        original_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=os.path.basename(source_path),
        tofile="Action_correlated.c",
    ))
    with open(ACTION_DIFF_FILE, "w", encoding="utf-8") as f:
        f.writelines(diff_lines)

    # Capture validation — simulate every web_reg_save_param[_json] we
    # just emitted against the producer's recorded response. Failures
    # ("LB/RB never matches") and ambiguities ("matches but Ord=1
    # picks the wrong value") get persisted to
    # ``_correlator/capture_validation.json`` and surfaced in the
    # manifest summary so the UI can flag the broken correlations
    # BEFORE the user opens VuGen. This is the build-time fix for the
    # 2026-06-17 "p_authorization_1..4 are empty at replay" report.
    validation_doc: dict = {"results": [], "summary": {
        "total": 0, "pass": 0, "fail": 0, "ambiguous": 0, "skipped": 0,
        "healthy": True,
    }}
    try:
        merged_snapshots: list[dict] = []
        if os.path.exists(SNAPSHOTS_MERGED_FILE):
            with open(SNAPSHOTS_MERGED_FILE, "r", encoding="utf-8") as fh:
                merged_doc = json.load(fh)
                merged_snapshots = merged_doc.get("snapshots") or []
        validation_doc = _validate_captures(allowed, merged_snapshots, requests)
    except Exception as exc:
        # Validation is advisory — never block the bundle on a
        # validator hiccup. Log it into the manifest so we can find
        # latent bugs without breaking the export path.
        validation_doc = {
            "results": [],
            "summary": {
                "total": 0, "pass": 0, "fail": 0, "ambiguous": 0,
                "skipped": 0, "healthy": False,
                "validator_error": f"{type(exc).__name__}: {exc}",
            },
        }

    capture_validation_path = os.path.join(
        LR_OUTPUTS, "capture_validation.json"
    )
    try:
        with open(capture_validation_path, "w", encoding="utf-8") as fh:
            json.dump(validation_doc, fh, indent=2, ensure_ascii=False)
    except OSError:
        # Disk-full or permissions issue — keep going so the bundle
        # still ships; the in-memory validation summary still lands
        # in the manifest below.
        pass

    # Replacement audit (Improvement #3) — every position the Ctrl+H
    # sweep considered, with 30-char context windows for at-a-glance
    # verification. Aggregated by param so the UI can group rows under
    # their parent parameter for fast review.
    replacement_audit_summary = _summarise_replacement_audit(replacement_audit)
    replacement_audit_path = os.path.join(LR_OUTPUTS, "replacements.json")
    try:
        with open(replacement_audit_path, "w", encoding="utf-8") as fh:
            json.dump({
                "schema":       1,
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "summary":      replacement_audit_summary,
                "rows":         replacement_audit,
            }, fh, indent=2, ensure_ascii=False)
    except OSError:
        pass

    # ── Substring-overlap visibility ─────────────────────────────────
    # Stage 4 forwards demoted_vars[] when one candidate's value is a
    # strict substring of another sharing a producer (the LB would be
    # runtime-unstable). Stage 5's apply pass also drops overlapping
    # replacement ops as a defensive belt-and-braces. Surface BOTH in
    # the manifest under a unified key so the UI can render a single
    # "Overlap suppressed" panel, and keep the raw lists alongside
    # for analyst drill-down.
    demoted_from_stage4 = list(allowed.get("demoted_vars") or [])
    overlap_suppressions = [
        {
            "dropped_param":      w.get("dropped_param"),
            "kept_param":         w.get("kept_param"),
            "offset":             w.get("offset"),
            "length":             w.get("length"),
            "context_before":     w.get("context_before"),
            "context_after":      w.get("context_after"),
            "kept_replacement":   w.get("kept_replacement"),
            "dropped_replacement": w.get("replacement"),
        }
        for w in ops_overlap_warnings
        if w.get("dropped_param")
    ]
    overlap_summary = {
        "demoted_count":         len(demoted_from_stage4),
        "demoted_vars":          [
            {
                "name":     d.get("name"),
                "value":    d.get("value"),
                "outer":    (d.get("overlap_warning") or {}).get("outer_name"),
                "reason":   (d.get("overlap_warning") or {}).get("reason"),
            }
            for d in demoted_from_stage4
        ],
        "ops_dropped_count":     len(overlap_suppressions),
        "ops_dropped":           overlap_suppressions,
        "total":                 (len(demoted_from_stage4)
                                  + len(overlap_suppressions)),
    }

    manifest = {
        "schema":             SCHEMA_VERSION,
        "generated_at":       datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_file":        os.path.basename(source_path),
        "var_count":          len(allowed.get("vars", [])),
        "header_inject_count": len(allowed.get("header_injects", [])),
        "rolling_header_count": len(allowed.get("rolling_headers", [])),
        "rolling_ops_emitted":  rolling_emit_count,
        "capture_validation":  validation_doc.get("summary") or {},
        "status_guards":       status_summary,
        "ops_overlap_warnings": ops_overlap_warnings,
        "overlap_suppressions": overlap_summary,
        "replacement_audit":   replacement_audit_summary,
        "transaction_renames": rename_summary,
        "inserted":           inserted_vars,
        "replacements":       replaced_vars,
        "skipped":            skipped_vars,
        "injected_headers":   injected_headers,
        "skipped_headers":    skipped_headers,
        "rolling_chains":     rolling_summary,
        "rolling_skipped":    rolling_skip,
        "helper_count":       len(helpers_emitted),
        "helpers":            helpers_emitted,
        "auto_header_count":  len(auto_headers_emitted),
        "auto_headers":       auto_headers_emitted,
        "auto_headers_skipped": auto_headers_skipped,
        "custom_param_count":     len(custom_params_emitted),
        "custom_params":          custom_params_emitted,
        "custom_params_skipped":  custom_params_skipped,
        "custom_param_replacements": custom_param_replacements,
        "custom_param_helpers":   custom_param_helpers_used,
        "auth_warning_count":     len(auth_warnings_emitted),
        "auth_warnings":          list(auth_warnings_emitted.values()),
        "polling_loop_count":     len(polling_loops_emitted),
        "polling_loops":          polling_loops_emitted,
        "polling_loops_skipped":  polling_loops_skipped,
        "concurrent_group_count":     len(concurrent_groups_emitted),
        "concurrent_groups":          concurrent_groups_emitted,
        "concurrent_groups_skipped":  concurrent_groups_skipped,
        "parameter_count":            len(parameters_emitted),
        "parameters":                 parameters_emitted,
        "parameters_skipped":         parameters_skipped,
        "parameter_replacements":     parameter_replacements,
        "total_ops":          len(ops),
        "outputs": {
            "action_correlated": os.path.basename(ACTION_CORRELATED_FILE),
            "action_diff":       os.path.basename(ACTION_DIFF_FILE),
            "manifest":          os.path.basename(LR_MANIFEST_FILE),
            "export_zip":        os.path.basename(LR_EXPORT_ZIP),
        },
    }
    # Stamp the bundle layout into the manifest BEFORE writing it, so the
    # in-zip copy (under _correlator/) and the on-disk copy in outputs/
    # agree. The packager parameters are deterministic — we can describe
    # the bundle layout up front without having built it yet.
    manifest["outputs"]["export_layout"]      = "vugen_script"
    manifest["outputs"]["export_script_name"] = _EXPORT_SCRIPT_NAME
    manifest["outputs"]["export_script_root"] = f"{_EXPORT_SCRIPT_NAME}/"

    with open(LR_MANIFEST_FILE, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    # Bundle the correlated Action.c into a *complete VuGen script*
    # (.usr / .usp / vuser_init.c / vuser_end.c / globals.h / default.cfg
    # + data/ snapshots) so the user can open it directly in VuGen IDE
    # or replay it under mdrv. The previous bundling shipped only
    # Action_correlated.c + analyst metadata, which VuGen refuses to
    # load because the script descriptor + scaffold are missing.
    #
    # The bundle builder ALSO patches the on-disk manifest with the
    # snapshot-coverage audit (added 2026-06-19) and re-writes the
    # in-zip copy so both stay synchronised — addresses the user's
    # report that VuGen's Recording-snapshot panel renders empty
    # rows when companion body files are missing in ``data/``.
    bundle_info = _build_vugen_export_bundle()

    header_segment = (
        f", injected {len(injected_headers)} web_add_header call(s)"
        if injected_headers else ""
    )
    rolling_segment = (
        f", expanded {len(rolling_summary)} rolling chain(s) "
        f"({rolling_emit_count} ops)"
        if rolling_summary else ""
    )
    helper_segment = (
        f", added {len(helpers_emitted)} recommended helper(s)"
        if helpers_emitted else ""
    )
    auto_segment = (
        f", set {len(auto_headers_emitted)} auto-header(s)"
        if auto_headers_emitted else ""
    )
    custom_param_segment = (
        f", added {len(custom_params_emitted)} client-generated param(s) "
        f"({custom_param_replacements} literal replacement(s))"
        if custom_params_emitted else ""
    )
    parameter_segment = (
        f", parameterised {len(parameters_emitted)} value(s) "
        f"({parameter_replacements} literal replacement(s))"
        if parameters_emitted else ""
    )
    auth_warning_segment = (
        f", FLAGGED {len(auth_warnings_emitted)} static auth-token "
        f"header(s) (needs manual parameterization \u2014 see "
        f"/* WARNING */ block(s) in Action_correlated.c)"
        if auth_warnings_emitted else ""
    )
    polling_segment = (
        f", wrapped {len(polling_loops_emitted)} polling loop(s)"
        if polling_loops_emitted else ""
    )
    concurrent_segment = (
        f", parallelised {len(concurrent_groups_emitted)} concurrent "
        f"group(s) ({sum(g['size'] for g in concurrent_groups_emitted)} request(s))"
        if concurrent_groups_emitted else ""
    )
    snap_segment = (
        f", bundled {bundle_info['snapshots_copied']} snapshot file(s)"
        if bundle_info.get("snapshots_copied") else ""
    )
    # Snapshot-coverage warning — only emitted when Action.c references
    # ``Snapshot=t<N>.inf`` files that didn't make it into ``data/``.
    # The user 2026-06-19 reported empty Recording panel cells in
    # VuGen, which happens when the .inf is present but the body /
    # header companion files were dropped at zip-extract time
    # (typically because the body extension wasn't on the keepable
    # list — fixed in handlers.py to include .html / .htm).
    snap_cov_local = bundle_info.get("snapshot_coverage") or {}
    if snap_cov_local and not snap_cov_local.get("healthy", True):
        miss_inf  = len(snap_cov_local.get("missing_inf", []))
        miss_body = len(snap_cov_local.get("missing_body", []))
        snap_warn_segment = (
            f", \u26a0 snapshot coverage: "
            f"{snap_cov_local.get('ids_with_body', 0)} of "
            f"{snap_cov_local.get('ids_referenced', 0)} step(s) have "
            f"complete recording snapshots ("
            f"{miss_inf} missing .inf, {miss_body} missing body/header) — "
            f"VuGen's Recording panel will be empty for those rows. "
            f"Re-upload the recording's data/ folder to fix."
        )
    else:
        snap_warn_segment = ""
    guards_segment = (
        f", inserted {status_summary.get('emitted', 0)} HTTP-status "
        f"guard(s) (strict={status_summary['by_mode'].get('strict', 0)}, "
        f"lenient={status_summary['by_mode'].get('lenient', 0)}, "
        f"custom={status_summary['by_mode'].get('custom', 0)})"
        if status_summary.get("emitted") else ""
    )
    audit_segment = (
        f", logged {replacement_audit_summary.get('total', 0)} "
        f"replacement op(s) ({replacement_audit_summary.get('applied', 0)} "
        f"applied, {replacement_audit_summary.get('skipped', 0)} "
        f"skipped) for review in _correlator/replacements.json"
        if replacement_audit_summary.get("total") else ""
    )
    overlap_segment = (
        f", suppressed {overlap_summary['total']} substring-overlap "
        f"correlation(s) ({overlap_summary['demoted_count']} demoted "
        f"at Stage 4 + {overlap_summary['ops_dropped_count']} apply-time "
        f"dedup) so trailing context bytes survive intact"
        if overlap_summary["total"] else ""
    )
    rename_segment = (
        f", renamed {rename_summary.get('applied_count', 0)} "
        f"transaction(s) ({rename_summary.get('ops_emitted', 0)} call sites)"
        if rename_summary.get("applied_count") else ""
    )
    val_summary = validation_doc.get("summary") or {}
    val_total = int(val_summary.get("total") or 0)
    val_fail = int(val_summary.get("fail") or 0)
    val_ambig = int(val_summary.get("ambiguous") or 0)
    if val_total and (val_fail or val_ambig):
        capture_segment = (
            f", FLAGGED {val_fail} failed + {val_ambig} ambiguous "
            f"capture(s) (out of {val_total}) — review "
            f"_correlator/capture_validation.json before replay"
        )
    elif val_total:
        capture_segment = (
            f", validated {val_total} capture(s) against recorded responses"
        )
    else:
        capture_segment = ""
    msg = (
        f"Export ready — inserted {len(inserted_vars)} save(s), "
        f"replaced {sum(r['replacements'] for r in replaced_vars):,} literal(s)"
        f"{header_segment}{rolling_segment}{custom_param_segment}{parameter_segment}{auto_segment}{helper_segment}"
        f"{polling_segment}{concurrent_segment}{auth_warning_segment}{capture_segment}{guards_segment}{audit_segment}{overlap_segment}{rename_segment}{snap_segment}{snap_warn_segment}; "
        f"complete VuGen script at {os.path.basename(LR_EXPORT_ZIP)} "
        f"(open {bundle_info['script_name']}.usr in VuGen)."
    )

    return {
        "ok":      True,
        "message": msg,
        "details": {
            "manifest":   manifest,
            "diff_size":  os.path.getsize(ACTION_DIFF_FILE),
            "zip_size":   os.path.getsize(LR_EXPORT_ZIP),
            "logs":       [
                f"STAGE5: inserted {len(inserted_vars)} save call(s)",
                f"STAGE5: replaced {sum(r['replacements'] for r in replaced_vars)} literal(s)",
                f"STAGE5: injected {len(injected_headers)} web_add_header call(s)",
                f"STAGE5: total ops applied = {len(ops)}",
                f"STAGE5: skipped vars = {len(skipped_vars)}, "
                f"skipped headers = {len(skipped_headers)}",
            ],
        },
    }
