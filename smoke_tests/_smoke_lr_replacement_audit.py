"""Smoke test: stage5_apply emits an auditable replacement journal
to ``_correlator/replacements.json`` so the analyst can review every
Ctrl+H decision (queued + boundary-rejected) post-build, with
40-char context windows for at-a-glance verification.

This implements the user's 2026-06-17 ask:

    "In script post auto correlation, original values are replaced
     by corr_param, how can we be confident that you have replaced
     the value correctly. ... create a table where value is replaced
     and how it looks post replaced. if user observes any
     discrepancy he can correct it."

Each fixture exercises the audit list directly through the
replacement helpers (no full Stage 5 pipeline run) so the assertions
are fast and deterministic.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage5_apply import (
    _replace_all_in_span,
    _replace_stray_occurrences,
    _make_audit_row,
    _summarise_replacement_audit,
    _classify_needle,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _make_request(idx: int, span: tuple[int, int],
                  step_name: str = "step") -> dict:
    return {
        "index":     idx,
        "step_name": step_name,
        "raw_span":  [span[0], span[1]],
    }


# ── Fixtures ──────────────────────────────────────────────────────────

def t_classify_needle_tags_encoding_form() -> None:
    print("[1] _classify_needle tags raw / pct_quote / form_plus correctly")
    _assert(_classify_needle("abc", "abc") == "raw",
            "raw value -> raw")
    _assert(_classify_needle("abc%20def", "abc def") == "pct_quote",
            "url-encoded -> pct_quote")
    _assert(_classify_needle("abc+def", "abc def") == "form_plus",
            "form-encoded (+) -> form_plus")
    _assert(_classify_needle("xyz", "abc") == "other",
            "unrelated string -> other")


def t_audit_row_captures_context_window() -> None:
    print("[2] _make_audit_row captures 30-char context window on each side")
    text = "x" * 50 + "TARGET" + "y" * 50
    pos = 50
    row = _make_audit_row(
        text=text, pos=pos, needle="TARGET",
        value="TARGET", name="p_test",
        request_index=3, step_name="get_thing",
        source="primary", applied=True, skip_reason=None,
    )
    _assert(row["context_before"] == "x" * 30,
            "context_before is exactly 30 chars (clamped to radius)")
    _assert(row["context_after"] == "y" * 30,
            "context_after is exactly 30 chars (clamped to radius)")
    _assert(">>TARGET<<" in row["preview"],
            "preview wraps the matched needle in >> ... <<")


def t_primary_replace_audits_each_hit() -> None:
    print("[3] _replace_all_in_span queues an audit row per hit (applied=True)")
    text = (
        '    web_url("get_71777717A",\n'
        '        "URL=https://api.example.com/cart/71777717A?ref=71777717A",\n'
        '        LAST);\n'
    )
    requests = [_make_request(0, (4, len(text) - 1), "get_71777717A")]
    consumers = [{"request_index": 0}]
    ops: list = []
    audit: list = []
    n = _replace_all_in_span(
        ops, text, consumers, requests,
        "71777717A", "id_2", audit=audit,
    )
    _assert(n >= 2, f"at least 2 replacements queued (got {n})")
    _assert(len(audit) == n,
            f"audit list size matches op count (audit={len(audit)}, ops={n})")
    for row in audit:
        _assert(row["applied"] is True, f"every audited hit applied=True (param={row['param_name']})")
        _assert(row["param_name"] == "id_2", "param_name stamped")
        _assert(row["needle"] == "71777717A", "needle is the raw value")
        _assert(row["needle_kind"] == "raw", "needle_kind=raw")
        _assert(row["source"] == "primary", "source=primary")
        _assert(row["request_index"] == 0, "request_index forwarded")
        _assert(row["step_name"] == "get_71777717A", "step_name forwarded")


def t_short_value_inside_alnum_token_audited_as_skipped() -> None:
    """When the value is < 6 chars and the strict boundary gate
    rejects a hit (because the surrounding chars are alphanumeric),
    the audit list still gets a row so the user can see WHY the
    Ctrl+H pass decided not to touch a particular position."""
    print("[4] short value (<6 chars) inside larger alnum token -> "
          "audit row with applied=False + skip_reason")
    text = '    web_url("step", "URL=https://x/path?id=99999999&n=999&", LAST);\n'
    requests = [_make_request(0, (4, len(text) - 1), "step")]
    consumers = [{"request_index": 0}]
    ops: list = []
    audit: list = []
    _replace_all_in_span(ops, text, consumers, requests, "999", "p_short", audit=audit)
    # We expect at least one row — the substring "999" appears inside
    # "99999999". The boundary gate rejects it (alnum on both sides)
    # but the audit captures the rejection.
    _assert(len(audit) >= 1, f"at least one audit row (got {len(audit)})")
    rejected = [r for r in audit if not r["applied"]]
    _assert(len(rejected) >= 1,
            f"at least one applied=False row from the boundary gate (got {len(rejected)})")
    for r in rejected:
        _assert("boundary" in (r.get("skip_reason") or ""),
                "skip_reason mentions the boundary check")


def t_stray_sweep_audits_rows_with_source_tag() -> None:
    print("[5] _replace_stray_occurrences tags audited rows with source=stray_sweep")
    text = (
        '    web_url("p_a", "URL=https://x/cart/777777ABCD", LAST);\n'  # producer
        '    web_url("p_b", "URL=https://x/q?ctx=Id%3D%3D777777ABCD", LAST);\n'  # consumer
    )
    requests = [
        _make_request(0, (4, text.find("LAST);", 0) + 6), "p_a"),
        _make_request(1, (text.find('"p_b"') - 14, len(text) - 1), "p_b"),
    ]
    ops: list = []
    audit: list = []
    n = _replace_stray_occurrences(
        ops, text, listed_consumer_indexes=set(), requests=requests,
        value="777777ABCD", name="id_x", producer_idx=0,
        audit=audit,
    )
    _assert(n >= 1, f"at least one stray replacement queued (got {n})")
    _assert(len(audit) == n,
            f"audit list size matches op count (audit={len(audit)}, ops={n})")
    for row in audit:
        _assert(row["source"] == "stray_sweep", "source=stray_sweep")
        _assert(row["applied"] is True, "applied=True for queued strays")


def t_summary_aggregates_by_param_and_source() -> None:
    print("[6] _summarise_replacement_audit rolls per-row data into the "
          "manifest summary block")
    text = (
        '    web_url("a_777777ABCD",\n'
        '        "URL=https://x/cart/777777ABCD?ref=777777ABCD",\n'
        '        LAST);\n'
    )
    requests = [_make_request(0, (4, len(text) - 1), "a_777777ABCD")]
    consumers = [{"request_index": 0}]
    ops: list = []
    audit: list = []
    _replace_all_in_span(
        ops, text, consumers, requests,
        "777777ABCD", "id_a", audit=audit,
    )
    _replace_all_in_span(
        ops, text, consumers, requests,
        "MISSINGVAL", "id_b", audit=audit,  # zero hits: doesn't show in audit
    )
    summary = _summarise_replacement_audit(audit)
    _assert(summary["total"] == len(audit), "total matches audit length")
    _assert(summary["applied"] == sum(1 for r in audit if r["applied"]),
            "applied counts queued ops")
    _assert(summary["param_count"] >= 1,
            "at least one param recorded (id_a)")
    _assert("id_a" in (summary.get("by_param") or {}),
            "by_param table includes id_a")


def t_summary_handles_empty_input() -> None:
    print("[7] _summarise_replacement_audit handles empty input gracefully")
    s = _summarise_replacement_audit([])
    _assert(s["total"] == 0, "total=0 on empty input")
    _assert(s["applied"] == 0, "applied=0 on empty input")
    _assert(s["skipped"] == 0, "skipped=0 on empty input")
    _assert(s["param_count"] == 0, "param_count=0 on empty input")


def t_url_encoded_form_tagged_as_pct_quote() -> None:
    print("[8] needle that's URL-encoded (`%20` for space) is tagged "
          "needle_kind=pct_quote in the audit row")
    # value is "hello world", URL-encoded form is "hello%20world"
    text = '    web_url("step", "URL=https://x/q?greet=hello%20world", LAST);\n'
    requests = [_make_request(0, (4, len(text) - 1), "step")]
    consumers = [{"request_index": 0}]
    ops: list = []
    audit: list = []
    _replace_all_in_span(
        ops, text, consumers, requests,
        "hello world", "greet_param", audit=audit,
    )
    _assert(len(audit) == 1, f"one audit row queued (got {len(audit)})")
    row = audit[0]
    _assert(row["needle"] == "hello%20world",
            f"needle is the URL-encoded form (got {row['needle']!r})")
    _assert(row["needle_kind"] == "pct_quote",
            f"needle_kind=pct_quote (got {row['needle_kind']!r})")


def main() -> int:
    tests = (
        t_classify_needle_tags_encoding_form,
        t_audit_row_captures_context_window,
        t_primary_replace_audits_each_hit,
        t_short_value_inside_alnum_token_audited_as_skipped,
        t_stray_sweep_audits_rows_with_source_tag,
        t_summary_aggregates_by_param_and_source,
        t_summary_handles_empty_input,
        t_url_encoded_form_tagged_as_pct_quote,
    )
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"[FAIL] {exc}")
            failures += 1
        except Exception as exc:
            print(f"[ERROR] {type(exc).__name__}: {exc}")
            failures += 1
    print()
    print(f"== {len(tests) - failures}/{len(tests)} passed, {failures} failed ==")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
