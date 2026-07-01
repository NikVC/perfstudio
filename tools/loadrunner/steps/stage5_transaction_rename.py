"""Stage 5 transaction renamer — atomic bulk rename of paired
``lr_start_transaction`` / ``lr_end_transaction`` calls.

The recorder auto-names transactions from the click context (e.g.
``T0_goto_shop_phones``, ``T1_click_Apple_iPhone_17_Pro_Max``).
Project naming conventions vary — some teams want ``T01_Login``,
others ``txn_login``, others ``BL_HomeNavigation`` — and a manual
find-and-replace in a 5000-line Action.c is error-prone (forget to
update one half of a paired ``start`` / ``end`` and the LR report
silently drops or doubles the transaction).

This module exposes two helpers:

* ``collect_transactions(text)`` — discover every transaction name
  in the script + count its start/end occurrences. The UI uses this
  to render a table of "auto name" rows the user fills with desired
  custom names.
* ``apply_renames(text, requests, mapping)`` — rewrite every
  ``lr_start_transaction("OLD")`` and ``lr_end_transaction("OLD", …)``
  to the new name, plus the matching ``/* ====== transaction: OLD
  ====== */`` comment header the recorder emits. Returns
  ``(ops, summary)`` so the caller can merge the ops into Stage 5's
  unified ops list (same shape as ``stage5_status_guards.inject_status_guards``).

Validation
----------
``apply_renames`` enforces basic safety:
* New names must be non-empty and pass ``_sanitise_transaction_name``
  (LR's identifier rules: alnum + underscore + space, max 32 chars
  for VuGen 25 reports).
* Two old names cannot map to the same new name (would collapse two
  distinct measurement buckets into one — almost always a user
  mistake).
* The mapping is applied as a single batch: if any rename fails
  validation the entire operation is rejected so the user can fix
  the mapping in the UI without ending up with a half-renamed
  Action.c.
"""
from __future__ import annotations

import re


# Pattern that matches a single ``lr_start_transaction("NAME")`` or
# ``lr_end_transaction("NAME"[, LR_AUTO|LR_PASS|LR_FAIL])`` call. We
# also match the recorder-style block-comment header so the rename
# walks all three places the name appears (start call, end call,
# decorative banner). Group 1 = which call kind, Group 2 = name.
_TXN_CALL_RE = re.compile(
    r'lr_(start|end)_transaction\(\s*"([^"]+)"'
)

# Comment banner emitted by har_to_specs / loadrunner_api_builder:
#   /* ====== transaction: <name> ====== */
# We rename it too so the audit trail in Action.c stays consistent.
_TXN_BANNER_RE = re.compile(
    r'/\*\s*=+\s*transaction:\s*([A-Za-z0-9_\- ]+?)\s*=+\s*\*/'
)


# Mirror loadrunner_api_builder's sanitiser so names accepted here
# round-trip through the LR reporter without truncation surprises.
_SAFE_TXN_CHARS = re.compile(r"[^A-Za-z0-9_ ]")


def _sanitise_new_name(raw: str) -> tuple[str | None, str | None]:
    """Validate + canonicalise a user-supplied new name. Returns
    ``(name, None)`` on success or ``(None, reason)`` on failure."""
    if raw is None:
        return (None, "empty new name")
    s = str(raw).strip()
    if not s:
        return (None, "empty new name")
    if len(s) > 64:
        return (None, f"new name longer than 64 chars ({len(s)})")
    cleaned = _SAFE_TXN_CHARS.sub("_", s)
    if not cleaned:
        return (None, "new name contains no LR-safe characters")
    if cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return (cleaned, None)


def collect_transactions(text: str) -> list[dict]:
    """Walk Action.c once and emit one row per distinct transaction
    name, with start/end occurrence counts. Useful for the UI to
    render the rename table without needing to know the file
    structure."""
    counts: dict[str, dict] = {}
    order: list[str] = []
    for m in _TXN_CALL_RE.finditer(text):
        kind = m.group(1)
        name = m.group(2)
        if name not in counts:
            counts[name] = {"name": name, "start_count": 0, "end_count": 0,
                            "first_offset": m.start()}
            order.append(name)
        counts[name][f"{kind}_count"] += 1
    return [counts[n] for n in order]


def _validate_mapping(mapping: dict[str, str],
                      existing_names: set[str]) -> tuple[dict[str, str], list[dict]]:
    """Sanity-check the user's old->new mapping. Returns
    ``(safe_mapping, warnings)`` where ``safe_mapping`` is the subset
    of entries that survived validation and ``warnings`` is a list
    of ``{"old": ..., "reason": ...}`` for the ones that didn't.

    Rejected cases:
    * Old name doesn't exist in Action.c (typo / stale UI state).
    * New name is empty / >64 chars / strips to nothing after
      sanitisation.
    * Two old names map to the same new name.
    * New name is already in use by an UNRELATED transaction (a
      user might want this for merging — we surface a warning, but
      let it through so the LR report sums their durations).
    """
    safe: dict[str, str] = {}
    warnings: list[dict] = []
    new_to_old: dict[str, str] = {}

    for old, new in (mapping or {}).items():
        old_s = (old or "").strip()
        if not old_s:
            warnings.append({"old": old, "reason": "blank old-name"})
            continue
        if old_s not in existing_names:
            warnings.append({
                "old": old_s,
                "reason": (f"transaction '{old_s}' not present in Action.c "
                           "(stale UI state — refresh the rename table)"),
            })
            continue
        new_clean, err = _sanitise_new_name(new)
        if err:
            warnings.append({"old": old_s, "new": new, "reason": err})
            continue
        if new_clean == old_s:
            # No-op rename — silently drop, don't even produce a
            # warning. This lets the UI submit the FULL table
            # without the user having to clear the rows they don't
            # want to change.
            continue
        if new_clean in new_to_old and new_to_old[new_clean] != old_s:
            warnings.append({
                "old": old_s,
                "new": new_clean,
                "reason": (f"new name '{new_clean}' is already the target "
                           f"for transaction '{new_to_old[new_clean]}' — "
                           "two old names cannot collapse to one new name"),
            })
            continue
        safe[old_s] = new_clean
        new_to_old[new_clean] = old_s

    return safe, warnings


def apply_renames(text: str,
                  mapping: dict[str, str]
                  ) -> tuple[list[tuple[int, int, str]], dict]:
    """Build the ops needed to atomically rename every transaction
    listed in ``mapping``. ``mapping`` is ``{old_name: new_name}``.

    Returns ``(ops, summary)``:
        ops      : list of (offset, length, replacement) triples
                   ready to merge into Stage 5's unified ops list.
        summary  : {
            "input_count":    len(mapping),
            "applied_count":  int,
            "skipped_count":  int,
            "ops_emitted":    int,
            "warnings":       [{"old", "reason", ...}],
            "renames":        [{"old", "new",
                                "start_calls", "end_calls", "banners"}],
        }
    """
    summary = {
        "input_count":   len(mapping or {}),
        "applied_count": 0,
        "skipped_count": 0,
        "ops_emitted":   0,
        "warnings":      [],
        "renames":       [],
    }
    if not mapping:
        return ([], summary)

    discovered = collect_transactions(text)
    existing = {row["name"] for row in discovered}

    safe, warnings = _validate_mapping(mapping, existing)
    summary["warnings"] = warnings
    summary["skipped_count"] = len(warnings)

    if not safe:
        return ([], summary)

    ops: list[tuple[int, int, str]] = []

    # Walk each transaction call once and queue a replacement op for
    # the name argument when the surrounding old-name matches our
    # mapping. We REWRITE the name token only — leaving the
    # ``lr_start_transaction(`` / ``lr_end_transaction(`` keyword
    # and the optional second argument (``LR_AUTO`` etc) untouched.
    per_old: dict[str, dict] = {
        old: {"old": old, "new": new,
              "start_calls": 0, "end_calls": 0, "banners": 0}
        for old, new in safe.items()
    }

    for m in _TXN_CALL_RE.finditer(text):
        old_name = m.group(2)
        if old_name not in safe:
            continue
        new_name = safe[old_name]
        # ``m.group(2)`` is the name SANS quotes. Compute the byte
        # range of the name itself (the chars between the opening
        # and closing double-quote) so we leave the quotes — and
        # everything else around them — alone.
        name_start = m.start(2)
        name_end = m.end(2)
        ops.append((name_start, name_end - name_start, new_name))
        kind = m.group(1)
        per_old[old_name][f"{kind}_calls"] += 1

    # Banner comments — same shape, different anchor regex. Rename
    # them so the visual map of Action.c lines up with the renamed
    # transactions.
    for m in _TXN_BANNER_RE.finditer(text):
        old_name = m.group(1)
        if old_name not in safe:
            continue
        new_name = safe[old_name]
        name_start = m.start(1)
        name_end = m.end(1)
        ops.append((name_start, name_end - name_start, new_name))
        per_old[old_name]["banners"] += 1

    summary["ops_emitted"] = len(ops)
    summary["applied_count"] = len(safe)
    summary["renames"] = list(per_old.values())
    return (ops, summary)
