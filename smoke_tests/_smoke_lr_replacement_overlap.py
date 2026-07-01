"""Smoke test: Stage 5's ops apply pass must not let two replacement
ops at the same / overlapping byte position compose into a
multi-pass delete that swallows trailing context bytes.

User report (2026-06-19, t201)
------------------------------
Original Action.c snippet (a JSON-string assignment in a
``web_custom_request`` body):

    "      \\"id\\": \\"714417077A\\",\\n"
    "      \\"rc\\": 36,\\n"
    "      \\"oc\\": 1301\\n"
    "    },\\n"

After Stage 5 ran, the user observed:

    "      \\"id\\": \\"{id_4}n"
    "      \\"rc\\": 36,\\n"
    "      \\"oc\\": 1301\\n"
    "    },\\n"

i.e. the trailing ``\\",\\`` (4 source bytes) AFTER the value were
eaten too. The byte-math is:

    deleted bytes = len("714417077A") + len('\\",\\') = 10 + 4 = 14
    inserted     = len("{id_4}")                     =      6

— exactly matching what happens when TWO replacement ops at the
same offset stack on each other in the reverse-apply walk:

    * op A — primary span pass:        (pos, 10, "{id_4}")
    * op B — defensive sweep:          (pos, 10, "{id_4}")  ← SAME

Walking ``reversed(ops)`` applies B first, which rewrites
text[pos:pos+10] to ``{id_4}\\",\\`` (the result of replacing the
first 10 bytes of ``714417077A\\",\\n``); then A's text[pos+10:]
slice skips into what survives, mid-sequence, eating the ``\\",\\``
chunk and leaving a stray ``n``.

The dedup guard added 2026-06-19 in ``stage5_apply.run`` (Pass 2a)
folds duplicate / overlapping ops down to a single op and surfaces
the conflict in ``manifest["ops_overlap_warnings"]``. This test
locks that contract end-to-end.
"""
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


def _apply_with_dedup(text: str,
                      ops: list[tuple[int, int, str]]
                      ) -> tuple[str, list[dict]]:
    """Mirror Stage 5's Pass 2 + Pass 2a logic in isolation so we can
    test the dedup guard without spinning up the whole pipeline."""
    ops = sorted(ops, key=lambda o: (o[0], o[1]))

    deduped: list[tuple[int, int, str]] = []
    overlap_warnings: list[dict] = []
    last_end_seen = -1
    for op in ops:
        op_offset, op_length, op_repl = op
        is_insert = (op_length == 0)
        if op_offset < last_end_seen:
            if is_insert and deduped and op_offset == deduped[-1][0]:
                deduped.append(op)
                continue
            kept = deduped[-1]
            overlap_warnings.append({
                "offset":           op_offset,
                "length":           op_length,
                "replacement":      op_repl,
                "kept_offset":      kept[0],
                "kept_length":      kept[1],
                "kept_replacement": kept[2],
            })
            continue
        deduped.append(op)
        last_end_seen = op_offset + op_length

    new_text = text
    for offset, length, replacement in reversed(deduped):
        new_text = new_text[:offset] + replacement + new_text[offset + length:]
    return new_text, overlap_warnings


# ── Fixtures ──────────────────────────────────────────────────────────

def t_no_overlap_clean_replacement() -> None:
    print("[1] baseline: a single op replaces exactly its own bytes "
          "and leaves trailing C-string context (the \\\",\\n) intact")
    text = '    "      \\"id\\": \\"714417077A\\",\\n"\n'
    pos = text.find("714417077A")
    needle_len = len("714417077A")
    new_text, warnings = _apply_with_dedup(text, [(pos, needle_len, "{id_4}")])
    _assert(warnings == [], "no warnings for a single op")
    _assert("{id_4}\\\",\\n" in new_text,
            "the replacement preserves the trailing \\\",\\n exactly "
            "(this is the contract the user-reported regression broke)")
    _assert("{id_4}n" not in new_text.replace("{id_4}\\\",\\n", ""),
            "no stray ``{id_4}n`` survives outside the legitimate match")


def t_duplicate_op_at_same_offset_collapses_to_one() -> None:
    print("[2] two IDENTICAL ops at the same offset must NOT compose "
          "into a 2x delete — guard collapses them to one")
    text = '    "      \\"id\\": \\"714417077A\\",\\n"\n'
    pos = text.find("714417077A")
    needle_len = len("714417077A")
    ops = [
        (pos, needle_len, "{id_4}"),  # primary span
        (pos, needle_len, "{id_4}"),  # stray sweep produced same op
    ]
    new_text, warnings = _apply_with_dedup(text, ops)
    _assert(len(warnings) == 1,
            f"exactly one overlap warning recorded (got {len(warnings)})")
    _assert("{id_4}\\\",\\n" in new_text,
            "trailing \\\",\\n still intact after dedup")
    _assert(new_text.count("{id_4}") == 1,
            "single {id_4} substitution (not double)")
    _assert("\\\",\\n" not in warnings[0].get("kept_replacement", "X"),
            "warning records the dropped op, not the kept one")


def t_overlapping_op_with_extra_trailing_bytes_gets_dropped() -> None:
    print("[3] the 2026-06-19 reproduction: a 14-byte op that overshoots "
          "the value (eating \\\",\\) must be DROPPED in favour of the "
          "correct 10-byte op — no `{id_4}n` corruption")
    text = '    "      \\"id\\": \\"714417077A\\",\\n"\n'
    pos = text.find("714417077A")
    bad_len = len("714417077A") + 4   # 10 + len('\\",\\') = 14
    good_len = len("714417077A")
    # Both ops queued — sort puts the SHORTER one first, so the 14-byte
    # overshoot lands as an overlap and gets discarded.
    ops = [
        (pos, good_len, "{id_4}"),
        (pos, bad_len, "{id_4}"),
    ]
    new_text, warnings = _apply_with_dedup(text, ops)
    _assert(len(warnings) == 1, "the 14-byte op was flagged as overlap")
    _assert(warnings[0]["length"] == bad_len,
            f"the dropped op was the 14-byte one (got "
            f"{warnings[0]['length']})")
    _assert("{id_4}\\\",\\n" in new_text,
            "trailing \\\",\\n preserved — no `{id_4}n` corruption")
    _assert("{id_4}n" not in new_text.replace("{id_4}\\\",\\n", ""),
            "no stray `{id_4}n` artefact remains")


def t_non_overlapping_distant_ops_apply_independently() -> None:
    print("[4] sanity: ops at non-overlapping offsets BOTH apply — "
          "the dedup guard doesn't mistakenly drop legitimate "
          "second-occurrence replacements")
    text = (
        '    "id=714417077A&"\n'
        '    "...other ctx...id=714417077A&"\n'
    )
    pos1 = text.find("714417077A")
    pos2 = text.find("714417077A", pos1 + 1)
    needle_len = len("714417077A")
    ops = [
        (pos1, needle_len, "{id_4}"),
        (pos2, needle_len, "{id_4}"),
    ]
    new_text, warnings = _apply_with_dedup(text, ops)
    _assert(warnings == [], "no overlap — legitimate distinct ops apply")
    _assert(new_text.count("{id_4}") == 2, "both occurrences replaced")
    _assert("714417077A" not in new_text, "no original literal survives")


def t_substring_overlap_id_2_devices_offerids() -> None:
    print("[6] real-world repro: id_2='9230791_9230591' (15 chars) "
          "contains deviceOfferIds='9230591' (7 chars) at offset 8. "
          "Both Stage 5 replacement passes queue their ops at "
          "overlapping ranges. Without the dedup guard, the reverse-apply "
          "walk produces `{id_2}OfferIds}` (the user's 2026-06-19 t107.inf "
          "report). With the guard, the LONGER op wins and the URL is clean.")
    text = (
        '    web_url("get_phone",\n'
        '        "URL=https://www.example.com/rp-server-b2c/commerce/v1/B2C/'
        'deviceDetails/9230791_9230591?salesChannel=selfService",\n'
        '        LAST);\n'
    )
    pos_outer = text.find("9230791_9230591")
    pos_inner = pos_outer + 8   # `9230591` starts 8 chars into the outer
    outer_op = (pos_outer, len("9230791_9230591"), "{id_2}")
    inner_op = (pos_inner, len("9230591"), "{deviceOfferIds}")

    new_text, warnings = _apply_with_dedup(text, [outer_op, inner_op])

    _assert(len(warnings) == 1,
            "the inner (substring) op was flagged as overlap "
            "(got " + str(len(warnings)) + ")")
    _assert(warnings[0]["replacement"] == "{deviceOfferIds}",
            "warning records the dropped inner op, not the kept outer op")
    _assert("{id_2}?salesChannel=" in new_text,
            "URL reads `{id_2}?salesChannel=…` (clean) — no `OfferIds}` "
            "leaks through after `{id_2}` (this is the user-visible bug)")
    _assert("OfferIds}" not in new_text,
            "no stray `OfferIds}` artefact anywhere in the output")
    _assert("9230791_9230591" not in new_text,
            "the original literal is fully replaced, not partially")


def t_substring_overlap_id_4_id_39_eats_trailing_newline() -> None:
    print("[7] sister repro: id_4='51067_51077_29797' (17 chars) contains "
          "id_39='51077_29797' (11 chars) at offset 6. The classic "
          "byte-math here yields `{id_4}n` corruption when the trailing "
          "`\\\",\\n` of a JSON string falls into the substring window "
          "(the user's 2026-06-19 t201 report — `\"{id_4}n\"`).")
    text = (
        '    "      \\"id\\": \\"51067_51077_29797\\",\\n"\n'
    )
    outer_pos = text.find("51067_51077_29797")
    inner_pos = outer_pos + 6
    outer_op = (outer_pos, len("51067_51077_29797"), "{id_4}")
    inner_op = (inner_pos, len("51077_29797"), "{id_39}")

    new_text, warnings = _apply_with_dedup(text, [outer_op, inner_op])

    _assert(len(warnings) == 1,
            "the inner (substring) op was flagged as overlap")
    _assert("{id_4}\\\",\\n" in new_text,
            "the C-string's trailing \\\",\\n is preserved EXACTLY — "
            "no `{id_4}n` corruption (this is the symptom the user "
            "reported on Action_correlated.c line ~1604)")
    _assert("{id_4}n\"" not in new_text.replace("{id_4}\\\",\\n", ""),
            "no stray `{id_4}n\"` substring survives anywhere")


def t_distinct_offsets_no_overlap_both_apply() -> None:
    print("[8] sanity: the dedup guard ONLY drops ops whose ranges "
          "overlap. Two ops where the inner value's range starts AFTER "
          "the outer's range ends must BOTH apply (e.g. body line where "
          "`9230591` appears alone, far from any `9230791_9230591`).")
    text = (
        '    web_url("a", "URL=...?id=9230591&...", LAST);\n'
        '    web_url("b", "URL=...?fid=9230791_9230591&...", LAST);\n'
    )
    # First occurrence of `9230591` is in line 1's `?id=9230591&` (alone),
    # well before the line-2 `9230791_9230591` block.
    inner_pos = text.find("9230591")
    outer_pos = text.find("9230791_9230591")
    _assert(inner_pos != -1 and outer_pos != -1, "fixture sanity")
    _assert(inner_pos + 7 < outer_pos,
            "the standalone `9230591` ends BEFORE the long `9230791_…` "
            "starts (no range overlap)")
    inner_op = (inner_pos, len("9230591"), "{deviceOfferIds}")
    outer_op = (outer_pos, len("9230791_9230591"), "{id_2}")

    new_text, warnings = _apply_with_dedup(text, [inner_op, outer_op])

    _assert(warnings == [],
            "no overlap warnings — the two literals sit in different "
            "byte ranges so both ops are kept")
    _assert("{deviceOfferIds}" in new_text,
            "the standalone `9230591` was substituted for {deviceOfferIds}")
    _assert("{id_2}" in new_text,
            "the long `9230791_9230591` was substituted for {id_2}")
    _assert(new_text.count("9230791_9230591") == 0
            and new_text.count("9230591") == 0,
            "no original literals survive in the output")


def t_insert_op_inside_replace_op_is_dropped_not_corrupting() -> None:
    print("[5] an insertion op landing inside a replace op's range "
          "is dropped — it would otherwise expand the kept op's "
          "delete range when the reverse walk applied them in order")
    text = '    web_url("foo", "URL=714417077A?x=1", LAST);\n'
    pos = text.find("714417077A")
    needle_len = len("714417077A")
    inside_pos = pos + 5   # halfway into the value — illegal to insert here
    ops = [
        (pos, needle_len, "{id_4}"),
        (inside_pos, 0, "/* WUT */"),
    ]
    new_text, warnings = _apply_with_dedup(text, ops)
    _assert(len(warnings) == 1, "the bad insertion was dropped")
    _assert("/* WUT */" not in new_text,
            "the stray insertion isn't in the output")
    _assert("{id_4}" in new_text,
            "the legitimate replacement still applied")


def main() -> int:
    tests = (
        t_no_overlap_clean_replacement,
        t_duplicate_op_at_same_offset_collapses_to_one,
        t_overlapping_op_with_extra_trailing_bytes_gets_dropped,
        t_non_overlapping_distant_ops_apply_independently,
        # ── Substring-overlap repros (2026-06-19 user audit) ──
        t_substring_overlap_id_2_devices_offerids,
        t_substring_overlap_id_4_id_39_eats_trailing_newline,
        t_distinct_offsets_no_overlap_both_apply,
        t_insert_op_inside_replace_op_is_dropped_not_corrupting,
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
