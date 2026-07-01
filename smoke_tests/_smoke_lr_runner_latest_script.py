"""Smoke tests for ``resolve_scenario_groups`` legacy-fallback ordering.

Background — the bug this suite locks in
----------------------------------------
The runner's library catalogue (``state.scripts[]``) is APPEND-ordered:
oldest entry first, newest entry last. Until this fix the legacy
fallback in ``resolve_scenario_groups`` (which kicks in when the user
hasn't built explicit ``state.scenario.groups``) picked ``lib[0]`` —
i.e. the OLDEST script. That produced a confusing user experience:

    User imports a freshly-recorded script via Stage 0
    Stage 0 banner: "Cleared downstream stages — re-run them for the new script."
    User clicks Build scenario, Validate, Execute
    Execute fires the FIRST script the user ever imported, not the new one
    Real-time chart shows transactions from the wrong recording

Reported in the field as: "I see different script is run, not the latest
recording" — the runner picked ``scr_ab077bd4`` (June 11) when the
state library held seven scripts ending in ``scr_84427c75`` (June 15
— the just-recorded one).

What this smoke pins
--------------------
1.  When ``state.scenario.groups == []`` and ``state.scripts[]`` has
    multiple entries, the resolver picks the entry with the LATEST
    ``imported_at`` — not the first one in the list.
2.  When ``imported_at`` is missing on every entry (legacy v2
    manifests), the resolver falls back to ``lib[-1]`` (last
    appended) so behaviour stays sensible without crashing.
3.  When the library has one entry, that entry is picked regardless
    of timestamps.
4.  When the library is empty AND no legacy ``state.script.action_c``
    is on disk, the resolver returns ``[]`` (caller surfaces "no
    scripts loaded" to the user).
5.  Explicit ``state.scenario.groups`` are still authoritative — the
    new behaviour only changes the legacy / single-script flow.

Run from the project root::

    python smoke_tests/_smoke_lr_runner_latest_script.py
"""

from __future__ import annotations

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


_TESTS_RUN  = 0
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


def _scr(idx: int, ts: str | None = None) -> dict:
    """Build a minimal library entry. ``imported_at`` is None when
    the test wants to exercise the legacy v2 fallback."""
    out = {
        "id":          f"scr_{idx:04d}",
        "name":        f"recording_{idx}",
        "source":      "upload",
        "zip_path":    f"/tmp/scr_{idx}.zip",
        "script_dir":  f"/tmp/scripts/scr_{idx:04d}",
        "action_c":    f"/tmp/scripts/scr_{idx:04d}/Action.c",
        "size":        100,
        "file_count":  4,
    }
    if ts is not None:
        out["imported_at"] = ts
    return out


def _state_with_library(entries: list[dict]) -> dict:
    """Build a state.json-shaped dict with the given library and an
    empty scenario.groups (the case where the bug lived)."""
    return {
        "schema":   3,
        "scripts":  entries,
        "scenario": {
            "vusers":          1,
            "pacing_sec":      0,
            "iterations":      1,
            "log_level":       "brief",
            "think_time_mode": "as_recorded",
            "groups":          [],
        },
        "script": {},
    }


# ── Tests ────────────────────────────────────────────────────────────────

def t_picks_latest_imported_at_not_first_in_list() -> None:
    """The headline regression: state lists 7 scripts, oldest first.
    Resolver MUST pick the newest by ``imported_at``."""
    from tools.lr_runner import shared as lrs
    library = [
        _scr(1, "2026-06-11T11:44:18+00:00"),  # oldest
        _scr(2, "2026-06-11T11:45:31+00:00"),
        _scr(3, "2026-06-11T12:37:59+00:00"),
        _scr(4, "2026-06-15T07:24:11+00:00"),
        _scr(5, "2026-06-15T07:24:15+00:00"),
        _scr(6, "2026-06-15T07:25:23+00:00"),
        _scr(7, "2026-06-15T07:26:24+00:00"),  # newest
    ]
    groups = lrs.resolve_scenario_groups(_state_with_library(library))
    _assert(len(groups) == 1,
            "exactly one synthetic group emitted",
            f"got {len(groups)}")
    if not groups:
        return
    _assert(groups[0]["script_id"] == "scr_0007",
            "resolver picks the latest-imported script (scr_0007)",
            f"got script_id={groups[0]['script_id']!r}")
    _assert(groups[0]["script_dir"].endswith("scr_0007"),
            "synthesised group carries the latest script's directory",
            f"got script_dir={groups[0]['script_dir']!r}")


def t_picks_latest_even_when_appended_out_of_order() -> None:
    """If a future ``Pin to top`` UI ever reorders the manifest, we
    want the picker to STILL prefer the timestamp, not the position."""
    from tools.lr_runner import shared as lrs
    library = [
        _scr(7, "2026-06-15T07:26:24+00:00"),  # newest, listed FIRST
        _scr(1, "2026-06-11T11:44:18+00:00"),
        _scr(4, "2026-06-15T07:24:11+00:00"),
    ]
    groups = lrs.resolve_scenario_groups(_state_with_library(library))
    _assert(groups and groups[0]["script_id"] == "scr_0007",
            "timestamp wins even when the latest is at position 0",
            f"got groups={groups!r}")


def t_falls_back_to_last_appended_when_no_timestamps() -> None:
    """Legacy v2 manifests don't carry ``imported_at`` on library
    entries. The resolver should fall back to ``lib[-1]`` so the
    user still gets the most recent append."""
    from tools.lr_runner import shared as lrs
    library = [_scr(1), _scr(2), _scr(3)]  # no imported_at on any
    groups = lrs.resolve_scenario_groups(_state_with_library(library))
    _assert(groups and groups[0]["script_id"] == "scr_0003",
            "fallback to lib[-1] when imported_at is universally absent",
            f"got groups={groups!r}")


def t_single_entry_library() -> None:
    """One-script library is the most common case. The picker MUST
    work with or without an imported_at timestamp."""
    from tools.lr_runner import shared as lrs
    g_with_ts = lrs.resolve_scenario_groups(_state_with_library(
        [_scr(42, "2026-06-15T00:00:00+00:00")]
    ))
    _assert(g_with_ts and g_with_ts[0]["script_id"] == "scr_0042",
            "single library entry picked when timestamped",
            f"got {g_with_ts!r}")
    g_no_ts = lrs.resolve_scenario_groups(_state_with_library([_scr(99)]))
    _assert(g_no_ts and g_no_ts[0]["script_id"] == "scr_0099",
            "single library entry picked when un-timestamped",
            f"got {g_no_ts!r}")


def t_empty_library_and_no_legacy_script_returns_empty_list() -> None:
    """No scripts at all + no legacy on-disk file = caller surfaces
    'no scripts loaded — run Stage 0' to the user.

    NB: ``library_list_scripts`` falls back to the on-disk
    ``scripts.json`` manifest when the in-memory state list is empty,
    which is exactly what the runner needs in production but pollutes
    the test if someone runs the suite against a populated workspace.
    Monkey-patch it to mimic a fresh install."""
    from tools.lr_runner import shared as lrs
    saved = lrs.library_list_scripts
    lrs.library_list_scripts = lambda _state: []  # type: ignore[assignment]
    try:
        state = _state_with_library([])
        state["script"] = {}  # explicit: no legacy slot either
        groups = lrs.resolve_scenario_groups(state)
        _assert(groups == [],
                "empty library + no legacy script = empty resolution",
                f"got groups={groups!r}")
    finally:
        lrs.library_list_scripts = saved  # type: ignore[assignment]


def t_explicit_groups_still_authoritative() -> None:
    """The fix MUST NOT change the multi-script flow. When the user
    has explicitly built ``state.scenario.groups``, those win — even
    if the latest library import would otherwise be picked."""
    from tools.lr_runner import shared as lrs
    library = [
        _scr(1, "2026-06-11T11:44:18+00:00"),
        _scr(7, "2026-06-15T07:26:24+00:00"),  # latest by timestamp
    ]
    state = _state_with_library(library)
    state["scenario"]["groups"] = [
        {"id": "grp_a", "script_id": "scr_0001",
         "vusers": 3, "pacing_sec": 5},
    ]
    groups = lrs.resolve_scenario_groups(state)
    _assert(len(groups) == 1 and groups[0]["script_id"] == "scr_0001",
            "explicit groups still pick scr_0001 (NOT the latest)",
            f"got groups={groups!r}")
    _assert(groups[0]["vusers"] == 3,
            "explicit group's vusers/pacing forwarded verbatim",
            f"got vusers={groups[0].get('vusers')}")


def t_user_actual_workspace_state_resolves_to_latest_recording() -> None:
    """Cross-check against the real ``state.json`` snapshot from the
    user's workspace. If this assertion ever fails, the user's bug
    has come back."""
    from tools.lr_runner import shared as lrs
    workspace_state = (
        Path(HERE) / "tools" / "lr_runner" / "workspace" / "state.json"
    )
    if not workspace_state.is_file():
        # Workspace is clean (CI runs); skip silently — the synthetic
        # tests above already cover the bug.
        _ok("user workspace state.json absent (skipped)")
        return
    import json
    with open(workspace_state, "r", encoding="utf-8") as f:
        st = json.load(f)
    groups = lrs.resolve_scenario_groups(st)
    if not groups:
        _ok("user workspace has no library yet (skipped)")
        return
    # Find the actually-latest imported_at.
    lib = st.get("scripts") or []
    if not lib:
        _ok("user workspace library empty (skipped)")
        return
    latest_id = max(lib, key=lambda s: s.get("imported_at") or "").get("id")
    _assert(groups[0]["script_id"] == latest_id,
            f"resolver picks latest-imported script ({latest_id!r}) "
            "from real workspace",
            f"got groups[0].script_id={groups[0]['script_id']!r}")


# ── Runner ───────────────────────────────────────────────────────────────

TESTS = [
    ("picks latest imported_at, not first in list",      t_picks_latest_imported_at_not_first_in_list),
    ("picks latest even when out-of-order in manifest",  t_picks_latest_even_when_appended_out_of_order),
    ("falls back to lib[-1] when no timestamps",         t_falls_back_to_last_appended_when_no_timestamps),
    ("single-entry library always picks that entry",     t_single_entry_library),
    ("empty library + no legacy = empty resolution",     t_empty_library_and_no_legacy_script_returns_empty_list),
    ("explicit scenario.groups remain authoritative",    t_explicit_groups_still_authoritative),
    ("user's real workspace resolves to latest",         t_user_actual_workspace_state_resolves_to_latest_recording),
]


def main() -> int:
    print(f"== LR runner latest-script smoke ({len(TESTS)} tests) ==\n")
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
