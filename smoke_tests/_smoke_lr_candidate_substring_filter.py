"""Smoke test: substring-overlap inner candidates are FILTERED OUT
of the ``/lr/candidates`` payload before the UI ever renders them,
and surface in a parallel ``substring_overlap_suppressions`` array
with provenance the front-end uses to render its disclosure banner.

Background
==========
2026-06-19 user report: the Stage 4 candidate table was showing
``deviceOfferIds = 9230591`` as a tickable row alongside
``id_2 = 9230791_9230591``. The short value is the trailing
fragment of the long value (same producer, same response), and
ticking the inner candidate produces a doomed correlation at
replay because its left boundary (``9230791_``) is itself dynamic.

Pre-existing fix shipped Stage 4 demotion at SAVE time
(``_detect_substring_overlap_pairs`` in
``stage4_correlation_decision.py``). That worked but the user still
saw the inner row in the picker UI — which is misleading.

This patch adds a candidate-listing-time filter
(``detect_substring_overlap_in_candidates``) that runs in the
``/lr/candidates`` handler and keeps the inner rows OUT of the UI
entirely. They're surfaced under a parallel field so the UI can
render an "N hidden because already covered by X" disclosure.

Tests below pin every invariant the UI relies on.
"""
from __future__ import annotations

import os
import sys

# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.loadrunner.steps.stage4_correlation_decision import (  # noqa: E402
    detect_substring_overlap_in_candidates,
)

_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"  [FAIL] {msg}")


def _cand(*, cid, value, snap, req_idx, kind="text", json_path=None,
          context=None, name=None):
    """Helper: build a candidate dict in the shape stage 3 emits."""
    src = {
        "snapshot_id":   snap,
        "request_index": req_idx,
        "kind":          kind,
        "context":       context or "",
    }
    if json_path is not None:
        src["json_path"] = json_path
    return {
        "id":              cid,
        "value":           value,
        "name_suggestion": name or cid,
        "consumer_count":  1,
        "consumers":       [],
        "consumer":        {"request_index": req_idx + 1,
                            "step_name": f"step_{req_idx + 1}",
                            "location": "url", "field": ""},
        "source":          src,
        "confidence":      0.7,
    }


# ────────────────────────────────────────────────────────────────────
def t_user_repro_id2_devicesofferids() -> None:
    """The exact 2026-06-19 user fixture: one producer emits both
    ``id_2 = 9230791_9230591`` (full literal) and
    ``deviceOfferIds = 9230591`` (trailing fragment). Inner is
    suppressed; outer survives."""
    print("[user repro: deviceOfferIds=9230591 hidden behind id_2=9230791_9230591]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context='"href":"/foo/9230791_9230591?salesChannel=…"',
              name="id_2"),
        _cand(cid="c0002", value="9230591", snap="t25", req_idx=18,
              kind="text",
              context='"href":"/foo/9230791_9230591?salesChannel=…"',
              name="deviceOfferIds"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 1,
            f"exactly 1 candidate survives (got {len(survivors)})")
    _assert(survivors[0]["id"] == "c0001",
            "the surviving candidate is the OUTER (full value)")
    _assert(len(suppressed) == 1,
            f"exactly 1 candidate suppressed (got {len(suppressed)})")
    _assert(suppressed[0]["id"] == "c0002",
            "the suppressed candidate is the INNER (substring fragment)")
    _assert(suppressed[0]["overlap_outer_id"] == "c0001",
            "suppressed row carries outer id for UI cross-reference")
    _assert(suppressed[0]["overlap_outer_value"] == "9230791_9230591",
            "suppressed row carries outer value so the banner can say "
            "'already covered by 9230791_9230591'")
    _assert("9230591" in (suppressed[0].get("overlap_reason") or ""),
            "reason mentions the inner value so the user can audit")


# ────────────────────────────────────────────────────────────────────
def t_no_false_positive_distinct_json_fields() -> None:
    """A response with two genuinely-distinct fields (e.g. orderId
    AND a separate productId that happens to share a substring with
    orderId) must NOT trip the detector. The inner's context will
    NOT contain the outer's full value because the fields are at
    different offsets in the body."""
    print("[no false positive: orderId vs productId from different JSON fields]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="json",
              json_path="$.orderId",
              context='"orderId":"9230791_9230591","other":"x"',
              name="id_2"),
        _cand(cid="c0002", value="9230591", snap="t25", req_idx=18,
              kind="json",
              json_path="$.productId",
              # Inner's context shows it sitting in productId, NOT
              # adjacent to the outer literal — outer.value won't
              # appear in this snippet.
              context='"productId":"9230591","other":"y"',
              name="productId"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 2,
            "BOTH candidates survive — they're at different JSON paths")
    _assert(len(suppressed) == 0,
            "no suppression: outer's value isn't in inner's context")


# ────────────────────────────────────────────────────────────────────
def t_no_false_positive_different_producers() -> None:
    """Two candidates whose values overlap but come from DIFFERENT
    producers (different snapshot_id or request_index) must never
    trip the detector — they're describing different byte streams."""
    print("[no false positive: different producers despite value overlap]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context='"href":"/foo/9230791_9230591?…"'),
        _cand(cid="c0002", value="9230591", snap="t26", req_idx=19,
              kind="text",
              context='"href":"/foo/9230791_9230591?…"'),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 2,
            "BOTH survive — producers differ, so they can't be the "
            "same logical literal")
    _assert(len(suppressed) == 0,
            "no suppression across producer boundaries")


# ────────────────────────────────────────────────────────────────────
def t_no_false_positive_short_value() -> None:
    """Values shorter than 3 chars (single digits, type tags,
    booleans) are noise. The detector must skip them to avoid
    wholesale false positives — every digit-or-letter would
    otherwise look like a substring of every longer literal."""
    print("[no false positive: short values (< 3 chars) skipped]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context="9230791_9230591"),
        _cand(cid="c0002", value="92", snap="t25", req_idx=18,
              kind="text",
              context="9230791_9230591"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 2,
            "short value is kept (detector ignores anything < 3 chars)")
    _assert(len(suppressed) == 0,
            "no suppression of short values")


# ────────────────────────────────────────────────────────────────────
def t_equal_values_not_treated_as_overlap() -> None:
    """Two candidates with IDENTICAL values are a different problem
    (Stage 4 dedup handles those). Substring detection must not
    fire on equality — it requires a STRICT substring."""
    print("[equality is not strict substring — both kept]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context="9230791_9230591"),
        _cand(cid="c0002", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context="9230791_9230591"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 2,
            "identical values both survive (not a substring relationship)")
    _assert(len(suppressed) == 0,
            "no suppression on equality")


# ────────────────────────────────────────────────────────────────────
def t_id4_id39_pattern_also_caught() -> None:
    """Sister pattern from the same user report: the longer
    ``id_4 = 51067_51077_29797`` plus the trailing
    ``id_39 = 51077_29797``. Same response, same producer, same
    extraction context → inner suppressed."""
    print("[sister pattern: id_4 / id_39 trailing-fragment pair]")
    ctx = '"path":"/svc/g/51067_51077_29797?…"'
    cands = [
        _cand(cid="c0040", value="51067_51077_29797", snap="t40", req_idx=33,
              kind="text", context=ctx, name="id_4"),
        _cand(cid="c0041", value="51077_29797", snap="t40", req_idx=33,
              kind="text", context=ctx, name="id_39"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 1, "outer (id_4) survives alone")
    _assert(survivors[0]["id"] == "c0040", "id_4 is the survivor")
    _assert(len(suppressed) == 1, "id_39 suppressed")
    _assert(suppressed[0]["overlap_outer_value"] == "51067_51077_29797",
            "suppression record points back at the canonical full value")


# ────────────────────────────────────────────────────────────────────
def t_empty_input_returns_empty() -> None:
    """Boundary case: empty candidate list → empty survivors +
    suppressed (no exception, no fabricated rows)."""
    print("[empty input: graceful no-op]")
    survivors, suppressed = detect_substring_overlap_in_candidates([])
    _assert(survivors == [], "no survivors from empty input")
    _assert(suppressed == [], "no suppressions from empty input")


# ────────────────────────────────────────────────────────────────────
def t_single_candidate_passes_through() -> None:
    """Boundary case: a single candidate has no peers, so it can't
    be a substring of anything → must pass through untouched."""
    print("[single candidate: no peer to compare with, passes through]")
    cands = [
        _cand(cid="c0001", value="9230791_9230591", snap="t25", req_idx=18,
              kind="text",
              context="9230791_9230591"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    _assert(len(survivors) == 1,
            "lone candidate survives")
    _assert(suppressed == [],
            "no suppressions when there's no peer to overlap with")


# ────────────────────────────────────────────────────────────────────
def t_three_way_chain_only_innermost_dropped() -> None:
    """Three candidates from the same producer where each is a
    strict substring of a longer one. The mid + inner should both
    be suppressed because their contexts contain a longer
    candidate's full value. The outer (longest) survives."""
    print("[three-way chain: longest survives, two shorter suppressed]")
    ctx = '"href":"/foo/AAA_BBB_CCC?param=…"'
    cands = [
        _cand(cid="c0001", value="AAA_BBB_CCC", snap="t1", req_idx=0,
              kind="text", context=ctx, name="full"),
        _cand(cid="c0002", value="BBB_CCC", snap="t1", req_idx=0,
              kind="text", context=ctx, name="mid"),
        _cand(cid="c0003", value="CCC", snap="t1", req_idx=0,
              kind="text", context=ctx, name="tail"),
    ]
    survivors, suppressed = detect_substring_overlap_in_candidates(cands)
    survivor_ids = {s["id"] for s in survivors}
    suppressed_ids = {s["id"] for s in suppressed}
    _assert(survivor_ids == {"c0001"},
            f"only outer survives (got {survivor_ids})")
    _assert(suppressed_ids == {"c0002", "c0003"},
            f"both shorter values suppressed (got {suppressed_ids})")


# ────────────────────────────────────────────────────────────────────
def _main() -> int:
    t_user_repro_id2_devicesofferids()
    t_no_false_positive_distinct_json_fields()
    t_no_false_positive_different_producers()
    t_no_false_positive_short_value()
    t_equal_values_not_treated_as_overlap()
    t_id4_id39_pattern_also_caught()
    t_empty_input_returns_empty()
    t_single_candidate_passes_through()
    t_three_way_chain_only_innermost_dropped()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
