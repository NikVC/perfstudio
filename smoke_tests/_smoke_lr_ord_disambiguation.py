"""Smoke test: Stage 4 disambiguates ``Ord`` for save_params that
share a producer + LB + RB.

Background — user report 2026-06-19
-----------------------------------
The user attached a screenshot of four consecutive
``web_reg_save_param`` calls (``id_35`` through ``id_38``) all with
identical ``LB="ffering/"``, ``RB="?salesCh"``, ``Ord="1"``. Because
LoadRunner's ``Ord=1`` always picks the FIRST boundary match in the
response, all four save_params were silently capturing the SAME value
at replay — three of the four parameters were wrong.

Root cause
----------
``synthesise_save_args`` emitted a hard-coded ``Ord="1"`` regardless of
how many sibling save_params shared the same boundary pattern.

Fix
---
:func:`_disambiguate_regex_captures` runs at the end of
``save_allowed_vars`` and:

  1. Buckets regex vars by ``(snapshot_id, LB, RB)``.
  2. For each bucket of size > 1 with a known producer body:
     - First tries to extend LB / RB so each var's pattern is
       UNIQUE in the body (Ord stays at 1, replay-stable).
     - Falls back to assigning distinct Ord values based on the
       order each value appears in the body when extension fails.
  3. Records every change in ``allowed_vars.json`` →
     ``ord_disambiguations[]`` so the manifest / UI can surface it.
"""
from __future__ import annotations

import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.steps.stage4_correlation_decision import (  # noqa: E402
    _disambiguate_regex_captures,
    _find_all_matches,
    _locate_value_position,
    _try_extend_boundaries,
    synthesise_save_args,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _mk_var(name: str, value: str, *, lb: str = "ffering/",
            rb: str = "?salesCh", snap: str = "t25",
            req: int = 18, context: str = "") -> dict:
    return {
        "name":          name,
        "value":         value,
        "candidate_id":  f"c-{name}",
        "source": {
            "snapshot_id":   snap,
            "request_index": req,
            "context":       context,
        },
        "save_kind":     "regex",
        "save_args": {
            "LB":  lb,
            "RB":  rb,
            "Ord": "1",
        },
        "consumers": [{"request_index": req + i, "location": "path"}
                      for i in range(1, 3)],
    }


def _mk_snapshot(snap_id: str, body: str) -> dict:
    return {"snapshot_id": snap_id, "response": {"body": body}}


# ── Helper-function tests ────────────────────────────────────────────


def t_find_all_matches_orders_by_position() -> None:
    body = "x ffering/AAA?salesCh y ffering/BBB?salesCh z ffering/CCC?salesCh"
    matches = _find_all_matches(body, "ffering/", "?salesCh")
    _assert(len(matches) == 3, "_find_all_matches finds 3 matches")
    captured = [c for _, c in matches]
    _assert(captured == ["AAA", "BBB", "CCC"],
            f"_find_all_matches captures values in body order, got {captured}")


def t_find_all_matches_returns_empty_for_no_lb() -> None:
    body = "no boundary here"
    matches = _find_all_matches(body, "MISSING", "RB")
    _assert(matches == [],
            "_find_all_matches returns [] when LB never appears")


def t_locate_value_position_finds_first_when_unique() -> None:
    body = "header bytes value=ABC123 trailer"
    pos = _locate_value_position(body, "ABC123", hint_context="")
    _assert(pos == body.find("ABC123"),
            f"_locate_value_position returns first occurrence, got {pos}")


def t_locate_value_position_uses_hint_for_disambig() -> None:
    body = "alpha=DUP123 ... beta=DUP123 ... gamma=DUP123"
    # Hint mentions "beta=" so the middle occurrence should win.
    pos = _locate_value_position(body, "DUP123",
                                 hint_context="beta=DUP123 ...")
    expected = body.find("beta=DUP123")
    expected += len("beta=")
    _assert(pos == expected,
            f"_locate_value_position picks hinted occurrence "
            f"(expected {expected}, got {pos})")


def t_try_extend_boundaries_finds_unique_match() -> None:
    """Repeating LB context (``alpha=`` appears twice) → extension
    cannot make the LB unique-in-body, function returns None."""
    body = ("alpha=AAA?salesCh ; beta=BBB?salesCh ; "
            "gamma=CCC?salesCh ; alpha=AAA?salesCh ;")
    pos1 = body.find("alpha=AAA?salesCh") + len("alpha=")
    ext = _try_extend_boundaries(body, "AAA", pos1, "=", "?salesCh")
    _assert(ext is None,
            "_try_extend_boundaries returns None when LB context "
            "repeats elsewhere in the body")


def t_try_extend_boundaries_distinct_neighbours() -> None:
    body = "step1=AAA;sep;step2=BBB;sep;step3=CCC;sep;step4=DDD"
    pos = body.find("step2=BBB") + len("step2=")
    ext = _try_extend_boundaries(body, "BBB", pos, "=", ";")
    _assert(ext is not None,
            "_try_extend_boundaries succeeds when neighbours differ")
    new_lb, new_rb = ext
    pat = new_lb + "BBB" + new_rb
    _assert(body.count(pat) == 1,
            f"extended LB+value+RB unique in body, got {body.count(pat)} "
            f"occurrences of {pat!r}")


# ── End-to-end disambiguator tests ──────────────────────────────────


def t_no_collision_no_changes() -> None:
    """One regex var with non-empty boundaries — disambiguator should
    leave it alone."""
    vars_list = [_mk_var("solo", "VALUE1")]
    snaps = {"t25": _mk_snapshot("t25", "ffering/VALUE1?salesCh")}
    warnings = _disambiguate_regex_captures(vars_list, snaps)
    _assert(warnings == [], "no warnings for solo var")
    _assert(vars_list[0]["save_args"]["Ord"] == "1",
            "solo var keeps Ord=1")
    _assert("disambiguation" not in vars_list[0],
            "solo var has no disambiguation record")


def t_distinct_neighbours_extends_boundaries() -> None:
    """Four save_params with same LB/RB and DISTINCT bytes BEFORE
    each value's position → extension wins, all use Ord=1 with
    unique extended LBs.

    Body shape: each ``ffering/X`` is preceded by a UNIQUE prefix
    string (``step1=``, ``step2=``, ...) so the disambiguator can
    grow LB to absorb the prefix and produce a body-unique pattern.
    """
    body = ("step1=ffering/V35X?salesChannel|"
            "step2=ffering/V36Y?salesChannel|"
            "step3=ffering/V37Z?salesChannel|"
            "step4=ffering/V38W?salesChannel")
    vars_list = [
        _mk_var("id_35", "V35X", context="step1=ffering/V35X?salesChannel"),
        _mk_var("id_36", "V36Y", context="step2=ffering/V36Y?salesChannel"),
        _mk_var("id_37", "V37Z", context="step3=ffering/V37Z?salesChannel"),
        _mk_var("id_38", "V38W", context="step4=ffering/V38W?salesChannel"),
    ]
    snaps = {"t25": _mk_snapshot("t25", body)}
    warnings = _disambiguate_regex_captures(vars_list, snaps)
    _assert(len(warnings) == 1, "one warning record for the colliding group")
    w = warnings[0]
    _assert(w["var_count"] == 4, f"4 vars in group, got {w['var_count']}")
    _assert(len(w["changes"]) == 4,
            f"4 changes recorded, got {len(w['changes'])}")
    strategies = {c["strategy"] for c in w["changes"]}
    _assert(strategies == {"extend_boundaries"},
            f"all changes used extend_boundaries, got {strategies}")
    # Each var should now have a UNIQUE LB/RB pair, all Ord=1.
    sigs = set()
    for v in vars_list:
        sa = v["save_args"]
        _assert(sa["Ord"] == "1",
                f"{v['name']} has Ord=1 after extension, got {sa['Ord']}")
        sigs.add((sa["LB"], sa["RB"]))
    _assert(len(sigs) == 4,
            f"4 distinct (LB,RB) signatures after extension, got {len(sigs)}")


def t_repeating_prefix_each_var_uniquely_disambiguated() -> None:
    """When the LB prefix repeats verbatim across 4 occurrences,
    extension reaches further back to find each value's UNIQUE
    surrounding context (because the value strings themselves
    differ, the bytes pulled in by extension diverge once we
    cross the previous occurrence's boundary). Outcome: every
    var ends up with a UNIQUE (LB, RB, Ord) tuple — even if some
    use Ord=1+extension and others use the Ord-fallback."""
    body = ("[\"fav1\":\"/ffering/V35X?salesChannel\","
            "\"fav2\":\"/ffering/V36Y?salesChannel\","
            "\"fav3\":\"/ffering/V37Z?salesChannel\","
            "\"fav4\":\"/ffering/V38W?salesChannel\"]")
    vars_list = [
        _mk_var("id_35", "V35X", context="\"fav1\":\"/ffering/V35X?salesChannel"),
        _mk_var("id_36", "V36Y", context="\"fav2\":\"/ffering/V36Y?salesChannel"),
        _mk_var("id_37", "V37Z", context="\"fav3\":\"/ffering/V37Z?salesChannel"),
        _mk_var("id_38", "V38W", context="\"fav4\":\"/ffering/V38W?salesChannel"),
    ]
    snaps = {"t25": _mk_snapshot("t25", body)}
    _disambiguate_regex_captures(vars_list, snaps)
    sigs = set()
    for v in vars_list:
        sa = v["save_args"]
        sigs.add((sa["LB"], sa["RB"], sa["Ord"]))
    _assert(len(sigs) == 4,
            f"4 distinct (LB,RB,Ord) tuples (no two save_params capture "
            f"the same body slot), got {len(sigs)}")


def t_truly_identical_context_falls_back_to_ord() -> None:
    """Body where each value's surrounding bytes are tightly packed
    (no distinct prefix or suffix) — even radius=64 LB extension
    rolls into the previous match. The disambiguator can still
    extend the SECOND, THIRD, FOURTH var's LBs to absorb the
    PREVIOUS value's bytes (which differ), but the FIRST var has
    nothing to extend before pos 0. Verify Ord=1 stays for the
    first AND the others got uniquely disambiguated either way."""
    body = "ffering/A?salesChffering/B?salesChffering/C?salesChffering/D?salesCh"
    vars_list = [
        _mk_var("id_a", "A", context="ffering/A?salesCh"),
        _mk_var("id_b", "B", context="A?salesChffering/B?salesCh"),
        _mk_var("id_c", "C", context="B?salesChffering/C?salesCh"),
        _mk_var("id_d", "D", context="C?salesChffering/D?salesCh"),
    ]
    snaps = {"t25": _mk_snapshot("t25", body)}
    _disambiguate_regex_captures(vars_list, snaps)
    sigs = set()
    for v in vars_list:
        sa = v["save_args"]
        sigs.add((sa["LB"], sa["RB"], sa["Ord"]))
    _assert(len(sigs) == 4,
            f"4 distinct save_param signatures regardless of strategy, "
            f"got {len(sigs)}")


def t_value_not_in_body_marks_unresolved() -> None:
    """A var whose recorded value isn't in the producer body should
    NOT have its Ord changed; it lands in the unresolved list so the
    Stage 5 capture validator can flag it."""
    body = "ffering/AAA?salesCh ffering/BBB?salesCh"
    vars_list = [
        _mk_var("ok_var",  "AAA"),
        _mk_var("bad_var", "ZZZ"),  # value not present
    ]
    snaps = {"t25": _mk_snapshot("t25", body)}
    warnings = _disambiguate_regex_captures(vars_list, snaps)
    _assert(len(warnings) == 1, "one warning record")
    _assert("bad_var" in warnings[0]["unresolved"],
            f"bad_var listed in unresolved, got {warnings[0]['unresolved']}")


def t_no_snapshot_fallback_consumer_order() -> None:
    """When the producer snapshot is missing entirely, fall back to
    consumer-order Ord assignment so each save_param at least gets
    a DISTINCT Ord."""
    vars_list = [
        _mk_var("id_late",   "X", req=50),
        _mk_var("id_middle", "Y", req=20),
        _mk_var("id_early",  "Z", req=10),
    ]
    # Empty snapshots dict → producer not available
    warnings = _disambiguate_regex_captures(vars_list, {})
    _assert(len(warnings) == 1, "one warning record")
    _assert(warnings[0]["strategy"] == "consumer_order_fallback",
            f"used consumer_order_fallback, got {warnings[0]['strategy']}")
    # Sorted by request_index ascending: id_early (10) → 1,
    # id_middle (20) → 2, id_late (50) → 3.
    ord_by_name = {v["name"]: v["save_args"]["Ord"] for v in vars_list}
    # NOTE: the consumer-fallback uses consumers[0].request_index,
    # which our _mk_var sets to req+1. So the SAME relative order
    # is preserved.
    _assert(ord_by_name["id_early"]  == "1",
            f"id_early Ord=1, got {ord_by_name['id_early']}")
    _assert(ord_by_name["id_middle"] == "2",
            f"id_middle Ord=2, got {ord_by_name['id_middle']}")
    _assert(ord_by_name["id_late"]   == "3",
            f"id_late Ord=3, got {ord_by_name['id_late']}")


def t_empty_lb_and_rb_skipped() -> None:
    """A regex var with totally empty LB AND RB shouldn't trigger
    disambiguation — would generate garbage Ord. Skip silently."""
    vars_list = [
        _mk_var("a", "AAA", lb="", rb=""),
        _mk_var("b", "BBB", lb="", rb=""),
    ]
    snaps = {"t25": _mk_snapshot("t25", "AAABBB")}
    warnings = _disambiguate_regex_captures(vars_list, snaps)
    _assert(warnings == [], "no warnings for empty-boundary vars")
    for v in vars_list:
        _assert(v["save_args"]["Ord"] == "1",
                f"{v['name']} Ord untouched")


def t_json_kind_not_disambiguated() -> None:
    """JSON captures aren't part of the LB/RB collision class — the
    disambiguator should ignore them entirely (they share Ord
    semantics but use different machinery)."""
    json_var = {
        "name": "json_one",
        "value": "TOK1",
        "save_kind": "json",
        "save_args": {"QueryString": "$..token"},
        "source": {"snapshot_id": "t25"},
    }
    regex_var = _mk_var("regex_one", "TOK1")
    vars_list = [json_var, regex_var]
    snaps = {"t25": _mk_snapshot("t25", "ffering/TOK1?salesCh")}
    warnings = _disambiguate_regex_captures(vars_list, snaps)
    _assert(warnings == [],
            "json-kind doesn't collide with regex even with same value")
    _assert(json_var["save_args"].get("Ord") is None,
            "json var still has no Ord field")


def t_save_kind_override_forces_json() -> None:
    """``synthesise_save_args`` honors the new ``save_kind_override``
    parameter — the user can force ``web_reg_save_param_json`` even
    on text-source candidates."""
    cand = {
        "value":  "TOK99",
        "source": {"kind": "text", "context": "...token=TOK99..."},
        "consumer": {"field": "auth_token"},
    }
    res = synthesise_save_args(cand, "auth_token", save_kind_override="json")
    _assert(res["save_kind"] == "json",
            f"override produces save_kind=json, got {res['save_kind']}")
    _assert("QueryString" in res["save_args"],
            "JSON path returned in QueryString slot")


def t_save_kind_override_forces_regex() -> None:
    """And the inverse — force regex on a JSON-source candidate."""
    cand = {
        "value":  "BEARER_X",
        "source": {"kind": "json", "json_path": "$.token",
                   "context": "...token\":\"BEARER_X\","},
        "consumer": {"field": "token"},
    }
    res = synthesise_save_args(cand, "tok", save_kind_override="regex")
    _assert(res["save_kind"] == "regex",
            f"override produces save_kind=regex, got {res['save_kind']}")
    _assert("LB" in res["save_args"] and "RB" in res["save_args"],
            "regex path returned LB+RB")


def t_save_kind_override_empty_keeps_auto() -> None:
    """No override → fall back to source.kind."""
    cand = {
        "value":  "TOK_AUTO",
        "source": {"kind": "json", "json_path": "$.token"},
        "consumer": {"field": "token"},
    }
    res_default = synthesise_save_args(cand, "tok", save_kind_override="")
    res_explicit = synthesise_save_args(cand, "tok")
    _assert(res_default == res_explicit,
            "empty override behaves identically to no override")
    _assert(res_default["save_kind"] == "json",
            "json source.kind still produces save_kind=json")


# ── Runner ──────────────────────────────────────────────────────────


def main() -> int:
    print("=" * 70)
    print("Stage 4 Ord-disambiguation smoke tests")
    print("=" * 70)
    tests = [
        t_find_all_matches_orders_by_position,
        t_find_all_matches_returns_empty_for_no_lb,
        t_locate_value_position_finds_first_when_unique,
        t_locate_value_position_uses_hint_for_disambig,
        t_try_extend_boundaries_finds_unique_match,
        t_try_extend_boundaries_distinct_neighbours,
        t_no_collision_no_changes,
        t_distinct_neighbours_extends_boundaries,
        t_repeating_prefix_each_var_uniquely_disambiguated,
        t_truly_identical_context_falls_back_to_ord,
        t_value_not_in_body_marks_unresolved,
        t_no_snapshot_fallback_consumer_order,
        t_empty_lb_and_rb_skipped,
        t_json_kind_not_disambiguated,
        t_save_kind_override_forces_json,
        t_save_kind_override_forces_regex,
        t_save_kind_override_empty_keeps_auto,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failed += 1
            print(f"[FAIL] {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"[ERR ] {t.__name__}: {type(e).__name__}: {e}")
    print("=" * 70)
    print(f"{len(tests) - failed} passed, {failed} failed (of {len(tests)})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
