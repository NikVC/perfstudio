"""Smoke tests for the audit-driven alignment fixes (2026-06-23).

Background
----------
A targeted audit (driven by user-reported "snapshots not visible in
VuGen" + a follow-up "validate every function we emit") surfaced
three concrete bugs that this suite locks in:

1.  Snapshot files were never copied into the export's ``data/``
    folder when the workspace source layout had them nested one level
    deep (``workspace/snapshots/data/t*.inf``) — the case for every
    correlator-driven upload, which is the user's primary flow.
    Fix: ``_layout_script_dir`` now resolves the effective source
    dir (top-level OR nested ``data/`` OR recursive walk) before
    copying. See ``vugen_packager._layout_script_dir``.

2.  Header / body LB+RB correlations lacked ``Search=`` attributes,
    so VuGen's default ``Search=ALL`` would scan both headers and
    body — wider than what the Stage 5 capture validator simulates
    (it defaults to ``Body``). Worst case: a body capture matches
    on a header byte sequence and the validator passes but replay
    fails (or vice versa). Fix: ``synthesise_save_args`` now pins
    ``Search=Headers`` for ``kind="header"`` and ``Search=Body``
    for the LB/RB text fallback.

3.  Status guards landed on requests inside ``web_concurrent_start/
    end`` blocks that were already present in the recorded
    ``Action.c`` (Stage 5 only knew about the concurrent groups IT
    created). Inside a concurrent block,
    ``web_get_int_property(HTTP_INFO_RETURN_CODE)`` reads "the
    PREVIOUS request to complete by clock", not by source order, so
    the guard reads the wrong response and can fail / pass
    incorrectly. Fix: ``_find_prerecorded_concurrent_indexes`` scans
    the original text and feeds the request indexes into
    ``status_skip``.

Run with::

    python smoke_tests/_smoke_lr_audit_alignments.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


_TESTS_RUN = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ---------------------------------------------------------------------------
# 1. Snapshot copy — nested ``data/`` layout
# ---------------------------------------------------------------------------

def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _make_fake_snapshot(root: str, ids: list[str]) -> None:
    """Write fake ``t<N>.inf`` + header + body files at ``root``.
    Mirrors what ``snapshot_writer`` ships for a real recording."""
    for sid in ids:
        body_name = f"{sid}.htm"
        _write(os.path.join(root, body_name), f"<html>{sid}</html>")
        _write(os.path.join(root, f"{sid}_RequestHeader.txt"),
               f"GET /{sid} HTTP/1.1\r\nHost: example.com\r\n\r\n")
        _write(os.path.join(root, f"{sid}_ResponseHeader.txt"),
               "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n")
        _write(os.path.join(root, f"{sid}.inf"),
               f"[{sid}]\n"
               f"FileName1={body_name}\n"
               f"URL1=https://example.com/{sid}\n"
               "Total=1\n"
               "ContentType=text/html\n"
               f"RequestHeaderFile={sid}_RequestHeader.txt\n"
               "RequestBodyFile=NONE\n"
               f"ResponseHeaderFile={sid}_ResponseHeader.txt\n"
               "[ProtocolInfo]\n"
               "ProtocolId=QTWeb\n")


def t_snapshot_copy_handles_flat_layout() -> None:
    """Recorder path: ``data_src_dir`` itself contains ``t<N>.inf`` files.
    Must copy them all into ``script_dir/data/``."""
    from tools.lr_recorder.vugen_packager import _layout_script_dir
    tmp = tempfile.mkdtemp(prefix="lr_audit_flat_")
    src = os.path.join(tmp, "recorder_data")
    _make_fake_snapshot(src, ["t1", "t2", "t3"])

    script_dir = os.path.join(tmp, "script_out")
    result = _layout_script_dir(
        script_dir, "Action(){}", "loadrunner_correlated",
        data_src_dir=src, parameters=None, overwrite=True,
    )
    _assert(result.get("snapshots_copied") == 12,
            "flat layout: 4 files × 3 snapshots = 12 copies",
            f"got snapshots_copied={result.get('snapshots_copied')}")
    dst_data = os.path.join(script_dir, "data")
    for sid in ("t1", "t2", "t3"):
        _assert(os.path.isfile(os.path.join(dst_data, f"{sid}.inf")),
                f"flat layout: {sid}.inf landed in script_dir/data/")
        _assert(os.path.isfile(os.path.join(dst_data, f"{sid}.htm")),
                f"flat layout: {sid}.htm body landed in script_dir/data/")


def t_snapshot_copy_handles_nested_data_layout() -> None:
    """Correlator-upload path: VuGen-exported ``data/`` zip extracts
    into ``snapshots/data/t<N>.inf`` (one level deep). This is the
    layout the user's flow uses, and was the case the historical
    ``os.listdir + os.path.isfile`` filter silently dropped.

    Fix MUST detect the nested layout and still flatten on copy
    (the export wants ``script_dir/data/t1.inf``, NOT
    ``script_dir/data/data/t1.inf``).
    """
    from tools.lr_recorder.vugen_packager import _layout_script_dir
    tmp = tempfile.mkdtemp(prefix="lr_audit_nested_")
    # Snapshots live one level deeper than what data_src_dir points at.
    src_root = os.path.join(tmp, "workspace_snapshots")
    nested   = os.path.join(src_root, "data")
    _make_fake_snapshot(nested, ["t10", "t20"])

    script_dir = os.path.join(tmp, "script_out")
    result = _layout_script_dir(
        script_dir, "Action(){}", "loadrunner_correlated",
        data_src_dir=src_root, parameters=None, overwrite=True,
    )
    _assert(result.get("snapshots_copied") == 8,
            "nested layout: 4 files × 2 snapshots = 8 copies "
            "(the historical bug was 0 copies — listdir saw only "
            "the 'data' subdirectory and skipped it)",
            f"got snapshots_copied={result.get('snapshots_copied')}")
    dst_data = os.path.join(script_dir, "data")
    # Files must land flat — no doubled "data/data/" path.
    _assert(os.path.isfile(os.path.join(dst_data, "t10.inf")),
            "nested layout: t10.inf flattened into script_dir/data/")
    _assert(os.path.isfile(os.path.join(dst_data, "t20.htm")),
            "nested layout: t20.htm flattened into script_dir/data/")
    _assert(not os.path.isdir(os.path.join(dst_data, "data")),
            "nested layout: no doubled 'data/data/' subdirectory in export",
            f"contents: {sorted(os.listdir(dst_data))!r}")


def t_snapshot_copy_walks_recursively_as_last_resort() -> None:
    """Pathological: ``data_src_dir`` contains snapshot files spread
    across arbitrary subdirectories (no .inf at top OR at ``data/``).
    The fallback walk must find them all and flatten on copy."""
    from tools.lr_recorder.vugen_packager import _layout_script_dir
    tmp = tempfile.mkdtemp(prefix="lr_audit_walk_")
    src = os.path.join(tmp, "weird_src")
    # Spread two snapshots across unexpected subdirs — no flat root,
    # no top-level ``data/`` either.
    _make_fake_snapshot(os.path.join(src, "alpha"), ["t1"])
    _make_fake_snapshot(os.path.join(src, "beta", "deeper"), ["t2"])

    script_dir = os.path.join(tmp, "script_out")
    result = _layout_script_dir(
        script_dir, "Action(){}", "loadrunner_correlated",
        data_src_dir=src, parameters=None, overwrite=True,
    )
    _assert(result.get("snapshots_copied") == 8,
            "recursive fallback: still finds 8 files when layout is unexpected",
            f"got {result.get('snapshots_copied')}")
    dst_data = os.path.join(script_dir, "data")
    _assert(os.path.isfile(os.path.join(dst_data, "t1.inf")),
            "recursive fallback: t1.inf flattened from subdir")
    _assert(os.path.isfile(os.path.join(dst_data, "t2.inf")),
            "recursive fallback: t2.inf flattened from deeper subdir")


def t_snapshot_copy_no_src_dir_keeps_legacy_behavior() -> None:
    """When ``data_src_dir`` is None (no snapshots available), the
    packager must still produce a valid script — just without
    ``data/``. Catches regressions where the new code path crashes
    on None."""
    from tools.lr_recorder.vugen_packager import _layout_script_dir
    tmp = tempfile.mkdtemp(prefix="lr_audit_nosrc_")
    script_dir = os.path.join(tmp, "script_out")
    result = _layout_script_dir(
        script_dir, "Action(){}", "loadrunner_correlated",
        data_src_dir=None, parameters=None, overwrite=True,
    )
    _assert(result.get("snapshots_copied") == 0,
            "no source: 0 snapshots copied")
    _assert(not os.path.isdir(os.path.join(script_dir, "data")),
            "no source: no data/ folder created when there's nothing to put in it")
    _assert(os.path.isfile(os.path.join(script_dir, "Action.c")),
            "no source: Action.c still written")


# ---------------------------------------------------------------------------
# 2. ``Search=`` defaults on correlations
# ---------------------------------------------------------------------------

def t_synthesise_save_args_pins_search_for_header_kind() -> None:
    """Stage 4 must emit ``Search=Headers`` for ``kind="header"``
    captures so the LB/RB scan can't accidentally hit body bytes."""
    from tools.loadrunner.steps.stage4_correlation_decision import (
        synthesise_save_args,
    )
    candidate = {
        "source": {"kind": "header", "header": "X-Auth-Token"},
        "value":  "abc123",
    }
    out = synthesise_save_args(candidate, "token")
    args = out.get("save_args") or {}
    _assert(out.get("save_kind") == "regex",
            "header capture stays save_kind=regex",
            f"got {out!r}")
    _assert(args.get("Search") == "Headers",
            "header capture emits Search=Headers "
            "(without this, VuGen defaults to Search=ALL — body matches "
            "would falsely satisfy the capture)",
            f"got {args!r}")
    _assert(args.get("LB") == "X-Auth-Token: ",
            "header capture LB is '<header-name>: '",
            f"got LB={args.get('LB')!r}")
    _assert(args.get("RB") == "\r\n",
            "header capture RB is CR+LF (the HTTP header line terminator)",
            f"got RB={args.get('RB')!r}")


def t_synthesise_save_args_pins_search_for_body_fallback() -> None:
    """The text fallback (LB/RB from recorded context) must pin
    ``Search=Body`` so emitted scope matches what the Stage 5
    capture validator simulates."""
    from tools.loadrunner.steps.stage4_correlation_decision import (
        synthesise_save_args,
    )
    candidate = {
        "source": {"kind": "text", "context": '..."authToken":"xyz123",...'},
        "value":  "xyz123",
    }
    out = synthesise_save_args(candidate, "token")
    args = out.get("save_args") or {}
    _assert(args.get("Search") == "Body",
            "body LB/RB fallback emits Search=Body "
            "(aligns emit scope with stage5_validate_captures default)",
            f"got {args!r}")


def t_synthesise_save_args_json_no_search() -> None:
    """JSON path captures don't carry ``Search=`` — VuGen routes
    them through SEARCH_FILTERS / Scope. Adding ``Search=`` here
    would emit an unknown attribute that VuGen rejects at replay."""
    from tools.loadrunner.steps.stage4_correlation_decision import (
        synthesise_save_args,
    )
    candidate = {
        "source": {"kind": "json", "json_path": "$.id"},
        "value":  "abc",
    }
    out = synthesise_save_args(candidate, "token")
    args = out.get("save_args") or {}
    _assert(out.get("save_kind") == "json",
            "JSON capture flows through json branch",
            f"got {out!r}")
    _assert("Search" not in args,
            "JSON capture does NOT emit Search= (would be rejected by "
            "web_reg_save_param_json's attribute validator)",
            f"got {args!r}")
    _assert(args.get("QueryString") == "$.id",
            "JSON capture uses producer-provided JSONPath",
            f"got {args!r}")


# ---------------------------------------------------------------------------
# 3. Pre-recorded ``web_concurrent_start/end`` skip
# ---------------------------------------------------------------------------

def t_find_prerecorded_concurrent_indexes_basic() -> None:
    """A single ``web_concurrent_start/end`` block in the recorded
    Action.c must surface every request inside it as a skip
    candidate so status guards don't land on racy reads."""
    from tools.loadrunner.steps.stage5_apply import (
        _find_prerecorded_concurrent_indexes,
    )
    # Synthesise an Action.c excerpt where requests at indexes 1 and
    # 2 sit inside a concurrent block, and indexes 0 / 3 do not.
    text_parts: list[str] = []
    spans: list[tuple[int, int]] = []
    text_parts.append("Action() {\n")
    cur = len(text_parts[0])

    def emit(call: str) -> tuple[int, int]:
        nonlocal cur
        start = cur
        text_parts.append(call)
        cur += len(call)
        return (start, cur - 1)

    # r0: regular request (outside any concurrent block)
    s0 = emit('    web_url("home", "URL=https://x/home", LAST);\n')
    # web_concurrent_start opens
    emit('    web_concurrent_start(NULL);\n')
    # r1, r2 — inside the concurrent block
    s1 = emit('    web_url("a", "URL=https://x/a", LAST);\n')
    s2 = emit('    web_url("b", "URL=https://x/b", LAST);\n')
    emit('    web_concurrent_end(NULL);\n')
    # r3: regular request (outside, after the block)
    s3 = emit('    web_url("after", "URL=https://x/after", LAST);\n')
    text_parts.append("}\n")
    text = "".join(text_parts)
    spans = [s0, s1, s2, s3]
    requests = [{"raw_span": [s, e]} for (s, e) in spans]

    skipped = _find_prerecorded_concurrent_indexes(text, requests)
    _assert(skipped == {1, 2},
            "requests inside web_concurrent_start/end are flagged "
            "(indexes 1 and 2); outside requests are not",
            f"got skipped={sorted(skipped)!r}")


def t_find_prerecorded_concurrent_indexes_no_blocks() -> None:
    """No concurrent blocks → empty skip set. Catches false-positives
    on a flat recording."""
    from tools.loadrunner.steps.stage5_apply import (
        _find_prerecorded_concurrent_indexes,
    )
    text = "Action() {\n    web_url(\"home\", \"URL=https://x/home\", LAST);\n}\n"
    requests = [{"raw_span": [text.find('web_url'),
                              text.find(';', text.find('web_url'))]}]
    skipped = _find_prerecorded_concurrent_indexes(text, requests)
    _assert(skipped == set(),
            "no concurrent blocks → empty skip set",
            f"got {skipped!r}")


def t_find_prerecorded_concurrent_indexes_handles_missing_span() -> None:
    """Requests with no / malformed ``raw_span`` are silently skipped
    (degrades to no false positives) rather than crashing the
    helper. Critical for live pipelines where synthesised stubs may
    lack a span."""
    from tools.loadrunner.steps.stage5_apply import (
        _find_prerecorded_concurrent_indexes,
    )
    text = (
        "Action() {\n"
        "    web_concurrent_start(NULL);\n"
        "    web_url(\"a\", \"URL=https://x/a\", LAST);\n"
        "    web_concurrent_end(NULL);\n"
        "}\n"
    )
    requests = [
        {},                       # no raw_span at all
        {"raw_span": "garbage"},  # not iterable as offsets
        {"raw_span": [text.find('web_url("a"'),
                       text.find(';', text.find('web_url("a"'))]},
    ]
    skipped = _find_prerecorded_concurrent_indexes(text, requests)
    _assert(skipped == {2},
            "only index 2 is flagged; index 0/1 silently skipped",
            f"got {sorted(skipped)!r}")


def t_find_prerecorded_concurrent_indexes_multiple_blocks() -> None:
    """Multiple non-overlapping concurrent blocks each contribute
    their inner request indexes to the skip set."""
    from tools.loadrunner.steps.stage5_apply import (
        _find_prerecorded_concurrent_indexes,
    )
    text_parts: list[str] = []
    text_parts.append("Action() {\n")
    cur = len(text_parts[0])

    def emit(call: str) -> tuple[int, int]:
        nonlocal cur
        start = cur
        text_parts.append(call)
        cur += len(call)
        return (start, cur - 1)

    s0 = emit('    web_url("warmup", "URL=https://x/w", LAST);\n')
    emit('    web_concurrent_start(NULL);\n')
    s1 = emit('    web_url("a", "URL=https://x/a", LAST);\n')
    emit('    web_concurrent_end(NULL);\n')
    s2 = emit('    web_url("mid", "URL=https://x/m", LAST);\n')
    emit('    web_concurrent_start(NULL);\n')
    s3 = emit('    web_url("b", "URL=https://x/b", LAST);\n')
    s4 = emit('    web_url("c", "URL=https://x/c", LAST);\n')
    emit('    web_concurrent_end(NULL);\n')
    s5 = emit('    web_url("tail", "URL=https://x/t", LAST);\n')
    text_parts.append("}\n")
    text = "".join(text_parts)
    requests = [{"raw_span": [s, e]}
                for (s, e) in (s0, s1, s2, s3, s4, s5)]
    skipped = _find_prerecorded_concurrent_indexes(text, requests)
    _assert(skipped == {1, 3, 4},
            "indexes 1, 3, 4 are inside concurrent blocks; "
            "0 (warmup), 2 (mid), 5 (tail) are not",
            f"got skipped={sorted(skipped)!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    ("snapshot copy: flat layout (recorder path)",
     t_snapshot_copy_handles_flat_layout),
    ("snapshot copy: nested data/ layout (correlator upload path)",
     t_snapshot_copy_handles_nested_data_layout),
    ("snapshot copy: recursive walk as last-resort",
     t_snapshot_copy_walks_recursively_as_last_resort),
    ("snapshot copy: no source dir keeps legacy behavior",
     t_snapshot_copy_no_src_dir_keeps_legacy_behavior),
    ("Search=Headers pinned for header captures",
     t_synthesise_save_args_pins_search_for_header_kind),
    ("Search=Body pinned for body LB/RB fallback",
     t_synthesise_save_args_pins_search_for_body_fallback),
    ("Search= NOT emitted for JSON path captures",
     t_synthesise_save_args_json_no_search),
    ("prerecorded concurrent: basic block detection",
     t_find_prerecorded_concurrent_indexes_basic),
    ("prerecorded concurrent: no blocks → empty skip set",
     t_find_prerecorded_concurrent_indexes_no_blocks),
    ("prerecorded concurrent: malformed raw_span handled gracefully",
     t_find_prerecorded_concurrent_indexes_handles_missing_span),
    ("prerecorded concurrent: multiple blocks all picked up",
     t_find_prerecorded_concurrent_indexes_multiple_blocks),
]


def main() -> int:
    print(f"== LR audit-alignments smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
