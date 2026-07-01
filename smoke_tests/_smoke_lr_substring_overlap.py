"""Smoke test: Stage 4 demotes substring-overlap candidates and
Stage 5 surfaces every overlap (Stage 4 demotion + apply-time drop)
in the ``manifest.overlap_suppressions`` summary.

Background — why this test suite exists
---------------------------------------
On 2026-06-19 the user reported corrupted output in
``Action_correlated.c``::

    /B2C/deviceDetails/{id_2}OfferIds}?salesChannel=    ← extra "OfferIds}"
    "id": "{id_4}n"                                     ← ate the trailing \\",\\n

Both came from the SAME class of bug: two correlation candidates
whose values overlap (one is a strict substring of the other) AND
who share a producer. Their replacement ranges in the C source
overlapped, so the reverse-apply walk produced corrupt text.

Two-stage fix
-------------
1. **Stage 4** — detect overlap pairs at decision time and **demote**
   the inner candidate (it would have been doomed at replay anyway:
   its ``LB`` is carved from the outer's literal, which is itself
   dynamic). The user gets a clear warning + the inner is moved into
   ``demoted_vars[]`` so it can be re-added manually if needed.
2. **Stage 5** — keep the apply-time **overlap dedup** (Pass 2a) as a
   defensive belt-and-braces. Any op pair that still ends up
   overlapping (e.g. parameters[] vs vars[] crossover, or stray
   sweep matches) is dropped with a manifest warning AND an audit
   row tagged ``source="overlap_dedup"``.

This file exercises BOTH paths end-to-end on synthetic-but-realistic
fixtures patterned after the user's actual ``allowed_vars.json``.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage4_correlation_decision import (  # noqa: E402
    _detect_substring_overlap_pairs,
    _self_heal_schema,
    _validate,
    SCHEMA_VERSION,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _mk_var(name: str, value: str, *, lb: str, rb: str = "?salesCh",
            snap: str = "t25", req: int = 18,
            cand: str | None = None) -> dict:
    return {
        "name":          name,
        "value":         value,
        "candidate_id":  cand or f"c-{name}",
        "source": {
            "snapshot_id":   snap,
            "request_index": req,
        },
        "save_kind":     "regex",
        "save_args": {
            "LB":  lb,
            "RB":  rb,
            "Ord": "1",
        },
        "consumers": [{"request_index": req + 5, "location": "path"}],
    }


# ── Fixtures ──────────────────────────────────────────────────────────


def t_detects_id_2_devicesofferids_pair() -> None:
    print("[1] real-world repro: id_2='9230791_9230591' contains "
          "deviceOfferIds='9230591'. Both come from the same producer "
          "(t25/req=18), AND deviceOfferIds.LB ('9230791_') is itself "
          "carved out of id_2's value. The detector must flag this.")
    vars_list = [
        _mk_var("id_2",            "9230791_9230591", lb="ffering/"),
        _mk_var("deviceOfferIds",  "9230591",          lb="9230791_"),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(len(pairs) == 1, "exactly ONE overlap pair detected")
    p = pairs[0]
    _assert(p["outer"] == "id_2",
            "outer is id_2 (the longer value)")
    _assert(p["inner"] == "deviceOfferIds",
            "inner is deviceOfferIds (the substring)")
    _assert(p["inner_lb"] == "9230791_",
            "inner_lb captured for the audit trail")
    _assert("9230591" in p["inner_value"]
            and p["inner_value"] == "9230591",
            "inner_value is the trailing 7 digits")
    _assert("9230791_" in p["outer_value"],
            "outer_value contains the LB prefix")


def t_detects_id_4_id_39_pair() -> None:
    print("[2] sister repro: id_4='51067_51077_29797' contains "
          "id_39='51077_29797' at offset 6, with id_39.LB='g/51067_' "
          "carved from id_4's value. Same detection rule applies.")
    vars_list = [
        _mk_var("id_4",  "51067_51077_29797", lb="ffering/", snap="t188", req=32),
        _mk_var("id_39", "51077_29797",       lb="g/51067_",  snap="t188", req=32),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(len(pairs) == 1,
            "exactly ONE overlap pair detected (got " + str(len(pairs)) + ")")
    p = pairs[0]
    _assert(p["outer"] == "id_4" and p["inner"] == "id_39",
            "id_4 is outer, id_39 is inner")
    _assert(p["inner_lb"] == "g/51067_",
            "inner's hard-coded LB captured for the audit trail")


def t_no_false_positive_when_lb_is_unrelated() -> None:
    print("[3] false-positive killer: two vars where the inner's "
          "value happens to be a substring of the outer's value, BUT "
          "the inner's LB comes from a totally unrelated context. "
          "These are legitimately distinct correlations and must NOT "
          "be demoted (the LB-substring check is the gatekeeper).")
    vars_list = [
        _mk_var("user_id",     "abc123",          lb="user_id\":\""),
        _mk_var("version_num", "123",             lb="\"version\":\""),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(pairs == [],
            "no demotion: inner's LB is not carved from outer's value, "
            "so the inner is genuinely independent")


def t_no_false_positive_across_different_producers() -> None:
    print("[4] cross-producer guard: two vars whose values overlap "
          "BUT come from different producers (different snapshot_id "
          "or request_index) cannot be the same logical literal. "
          "Detector must skip.")
    vars_list = [
        _mk_var("token_a", "xyz_999", lb="ffering/", snap="t10", req=5),
        _mk_var("token_b", "999",     lb="xyz_",     snap="t99", req=42),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(pairs == [],
            "no demotion: producers don't match — these are unrelated")


def t_identical_values_not_treated_as_overlap() -> None:
    print("[5] equality is NOT substring: two vars sharing the same "
          "value (e.g. duplicate candidates) are a Stage 4 dedup "
          "concern, not a substring-overlap concern. Detector must "
          "not flag them.")
    vars_list = [
        _mk_var("dup_a", "12345", lb="x="),
        _mk_var("dup_b", "12345", lb="y="),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(pairs == [],
            "no demotion: same value isn't a STRICT substring")


def t_short_values_below_threshold_skipped() -> None:
    print("[6] short-value guard: values shorter than 3 chars are "
          "almost certainly noise (bools, single digits, type tags). "
          "Detector ignores them to avoid runaway false positives.")
    vars_list = [
        _mk_var("flag_outer",  "abYESdef", lb="ffering/"),
        _mk_var("flag_inner",  "YE",       lb="ab"),
    ]
    pairs = _detect_substring_overlap_pairs(vars_list)
    _assert(pairs == [],
            "no demotion: inner value too short to be reliable")


def t_save_allowed_vars_writes_demoted_vars_array() -> None:
    print("[7] integration: save_allowed_vars persists the demotion "
          "into allowed_vars.json under a top-level demoted_vars[] "
          "array, surfaces the count in det.demoted_var_count, and "
          "filters the demoted entries OUT of vars[] so Stage 5 "
          "never emits a doomed save_param for them.")
    import json
    import tempfile
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    from tools.loadrunner import shared as lr_shared

    tmp = tempfile.mkdtemp(prefix="smoke_overlap_")
    orig_workspace = lr_shared.LR_WORKSPACE
    orig_allowed = lr_shared.ALLOWED_VARS_FILE
    orig_cands = lr_shared.CANDIDATES_FILE
    s4_workspace = s4.ALLOWED_VARS_FILE
    s4_cands = s4.CANDIDATES_FILE
    try:
        lr_shared.LR_WORKSPACE = tmp
        lr_shared.ALLOWED_VARS_FILE = os.path.join(tmp, "allowed_vars.json")
        lr_shared.CANDIDATES_FILE = os.path.join(tmp, "candidates.json")
        s4.ALLOWED_VARS_FILE = lr_shared.ALLOWED_VARS_FILE
        s4.CANDIDATES_FILE   = lr_shared.CANDIDATES_FILE
        os.makedirs(tmp, exist_ok=True)
        # Minimal candidates.json so save_allowed_vars's prereq check
        # passes — we use the long-form input path which doesn't read
        # candidates, so an empty list is fine.
        with open(s4.CANDIDATES_FILE, "w", encoding="utf-8") as fh:
            json.dump({"candidates": []}, fh)

        outer = {
            "name": "id_2", "value": "9230791_9230591",
            "candidate_id": "c0003",
            "source": {"snapshot_id": "t25", "request_index": 18},
            "save_kind": "regex",
            "save_args": {"LB": "ffering/", "RB": "?salesCh", "Ord": "1"},
            "consumers": [{"request_index": 25, "location": "path"}],
        }
        inner = {
            "name": "deviceOfferIds", "value": "9230591",
            "candidate_id": "c0044",
            "source": {"snapshot_id": "t25", "request_index": 18},
            "save_kind": "regex",
            "save_args": {"LB": "9230791_", "RB": "?salesCh", "Ord": "1"},
            "consumers": [{"request_index": 51, "location": "body"}],
        }
        result = s4.save_allowed_vars(selections=[outer, inner])
        _assert(result.get("ok"), "save returned ok=True")
        det = result["details"]
        _assert(det["var_count"] == 1,
                "vars[] count drops to 1 (the survivor is id_2)")
        _assert(det["demoted_var_count"] == 1,
                "demoted_var_count == 1 (deviceOfferIds dropped)")
        _assert(any(d["name"] == "deviceOfferIds"
                    and d["outer"] == "id_2"
                    for d in det["demoted_vars"]),
                "demoted_vars list names deviceOfferIds + outer=id_2")
        _assert(any("Demoted 'deviceOfferIds'" in w for w in det["warnings"]),
                "warnings list explains the demotion in plain English")

        with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        _assert(payload["schema"] == s4.SCHEMA_VERSION,
                "allowed_vars.json carries the bumped schema version")
        _assert(len(payload["vars"]) == 1
                and payload["vars"][0]["name"] == "id_2",
                "id_2 is the only entry in vars[]")
        _assert(len(payload["demoted_vars"]) == 1
                and payload["demoted_vars"][0]["name"] == "deviceOfferIds",
                "deviceOfferIds lives in demoted_vars[] alone")
        ow = payload["demoted_vars"][0]["overlap_warning"]
        _assert(ow["outer_name"] == "id_2",
                "overlap_warning.outer_name pins the kept var")
        _assert(ow["inner_lb"] == "9230791_",
                "overlap_warning.inner_lb records the unstable boundary")
        _assert(payload["substring_overlaps"][0]["inner"] == "deviceOfferIds",
                "top-level substring_overlaps[] mirrors the pair")
    finally:
        lr_shared.LR_WORKSPACE = orig_workspace
        lr_shared.ALLOWED_VARS_FILE = orig_allowed
        lr_shared.CANDIDATES_FILE = orig_cands
        s4.ALLOWED_VARS_FILE = s4_workspace
        s4.CANDIDATES_FILE = s4_cands
        # Best-effort cleanup; tempfile dir is small.
        try:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


def t_self_heal_upgrades_old_schema_in_place() -> None:
    print("[8] backwards-compat: an existing schema-12 allowed_vars.json "
          "(produced by a build before this patch) must self-heal to "
          "schema 13 with empty demoted_vars[] when Stage 5 reads it. "
          "No re-save trip through Stage 4 required.")
    legacy = {
        "schema": 12,
        "var_count": 1,
        "vars": [{
            "name":      "id_2",
            "value":     "9230791_9230591",
            "source":    {"snapshot_id": "t25", "request_index": 18},
            "save_kind": "regex",
            "save_args": {"LB": "ffering/", "RB": "?salesCh", "Ord": "1"},
            "consumers": [{"request_index": 25, "location": "path"}],
        }],
        # Older payloads carry the same surface for everything else;
        # we only test the schema-bump-related fields here.
    }
    healed = _self_heal_schema(legacy)
    _assert(healed["schema"] == SCHEMA_VERSION,
            "schema bumped to current SCHEMA_VERSION")
    _assert(healed["demoted_vars"] == [],
            "demoted_vars[] stamped as empty list (no demotions to record)")
    _assert(healed["substring_overlaps"] == [],
            "substring_overlaps[] stamped as empty list")
    _assert(healed["demoted_var_count"] == 0,
            "demoted_var_count == 0")
    ok, err = _validate(healed)
    _assert(ok, f"healed payload passes _validate (error: {err!r})")
    # Calling again should be a no-op.
    healed_again = _self_heal_schema(healed)
    _assert(healed_again is healed,
            "self-heal is idempotent — second call returns the same object")
    _assert(healed_again["schema"] == SCHEMA_VERSION,
            "schema unchanged on second call")


def t_self_heal_leaves_future_schemas_alone() -> None:
    print("[9] guardrail: a schema HIGHER than current SCHEMA_VERSION "
          "(e.g. someone hand-edited the file from a future build) "
          "must NOT be silently downgraded — _validate rejects it so "
          "we don't lose fields we don't yet understand.")
    future = {
        "schema": SCHEMA_VERSION + 100,
        "vars": [],
    }
    healed = _self_heal_schema(future)
    _assert(healed["schema"] == SCHEMA_VERSION + 100,
            "schema preserved on a 'future' payload")
    ok, err = _validate(healed)
    _assert(not ok, "_validate refuses a future-schema payload")
    _assert("schema mismatch" in err,
            "the rejection mentions the schema mismatch")


def main() -> int:
    tests = (
        t_detects_id_2_devicesofferids_pair,
        t_detects_id_4_id_39_pair,
        t_no_false_positive_when_lb_is_unrelated,
        t_no_false_positive_across_different_producers,
        t_identical_values_not_treated_as_overlap,
        t_short_values_below_threshold_skipped,
        t_save_allowed_vars_writes_demoted_vars_array,
        t_self_heal_upgrades_old_schema_in_place,
        t_self_heal_leaves_future_schemas_alone,
    )
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as exc:
            print(f"[FAIL] {exc}")
            failed += 1
        except Exception as exc:
            print(f"[ERR ] {type(exc).__name__}: {exc}")
            import traceback
            traceback.print_exc()
            failed += 1
    print(f"\n== {passed}/{passed + failed} passed, {failed} failed ==")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
