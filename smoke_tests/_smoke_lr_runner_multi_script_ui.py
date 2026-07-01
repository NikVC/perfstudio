"""Smoke tests for the multi-script LR Runner UI surface.

What this suite pins:

* The script-import card in Stage 0 ("Prepare") wears the new
  ``Import mode`` (replace | add) and ``Friendly name`` controls so
  users can build the script library without leaving the runner.
* The scripts library panel renders below ``prepareSummary`` and is
  hidden by default (CSS ``display:none``) — it only fires when the
  state has at least one library entry.
* The Stage 1 ("Build scenario") view contains a hidden
  ``groupsEditor`` block above the legacy form fields. The Add group
  button, the groups list host, and the count badge are all present.
* The legacy form-grid is still in place (``scenarioFormGrid`` id) —
  this is the regression guard for users who haven't opted into
  multi-script. Hiding/showing happens via JS at runtime.
* The JS layer wires up:

  * ``_lrrImportHeaders`` to send ``X-Mode`` + ``X-Script-Name``
    headers on every import (last-correlated AND upload paths).
  * ``_lrrRenderScriptsLibrary`` and ``_lrrRenderGroupsEditor``
    invoked from the existing ``refreshState`` hook so the new
    panels stay live without any extra polling.
  * ``_lrrPersistGroupsIfDirty`` called from the Build button click
    so unsaved group edits flush to the backend before .lrs render.
  * The Remove button on each library row POSTs
    ``/lrr/scripts/remove``; the Save Groups path POSTs
    ``/lrr/groups/update``. (We only assert the route strings are
    present — the actual fetch flow is exercised by the foundation
    smoke suite.)
* No legacy markup was deleted: the existing ``vusers`` /
  ``pacing`` / ``think`` form fields are still there for the
  single-script flow.

The test is purely textual — it greps the HTML file for marker
strings. That's enough to catch the most expensive class of bug
(accidentally dropping a UI element during a refactor) without
requiring a headless-browser harness."""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
LR_RUNNER_HTML = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"


_TESTS_RUN  = 0
_TESTS_FAIL = 0


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    print(f"[FAIL] {label}\n       {why}")


def _has(content: str, needle: str, label: str) -> None:
    if needle in content:
        _ok(label)
    else:
        _fail(label, f"expected substring not found: {needle!r}")


def _absent(content: str, needle: str, label: str) -> None:
    if needle not in content:
        _ok(label)
    else:
        _fail(label, f"unexpected substring still present: {needle!r}")


def main() -> int:
    print(f"== LR Runner multi-script UI smoke ==")
    if not LR_RUNNER_HTML.is_file():
        print(f"[FAIL] lr_runner.html missing at {LR_RUNNER_HTML}")
        return 1
    html = LR_RUNNER_HTML.read_text(encoding="utf-8")

    # ── Stage 0 import controls ──────────────────────────────────────────
    _has(html, 'id="scriptImportControls"',
         "Stage 0: import controls panel exists")
    _has(html, 'id="f-import-mode"',
         "Stage 0: import-mode dropdown")
    # Safer default: "Add to library" is selected so the user's
    # saved library survives every import. The previous default
    # (replace) silently wiped library entries — see the
    # 2026-06-05 fix for "every restart all existing scripts and
    # scenarios are getting deleted which is wrong".
    _has(html, '<option value="add" selected>',
         "Stage 0: add-to-library is the default (preserves library)")
    _has(html, '<option value="replace">',
         "Stage 0: replace option still available as opt-in")
    _has(html, 'id="f-import-name"',
         "Stage 0: friendly-name input present")
    # The wipe path now requires an explicit confirm() when the
    # library is non-empty. Spot-check that the helper exists in
    # the JS and is gated by the import buttons.
    _has(html, '_lrrConfirmReplaceIfNeeded',
         "Stage 0: confirm-before-wipe helper is wired")

    # ── Scripts library panel ───────────────────────────────────────────
    _has(html, 'id="scriptsLibraryPanel"',
         "scripts library panel container")
    _has(html, 'id="scriptsLibList"',
         "scripts library list host")
    _has(html, 'id="scriptsLibCount"',
         "scripts library count badge")
    _has(html, 'display:none',
         "scripts library panel starts hidden (renderer reveals it)")

    # ── Groups editor ──────────────────────────────────────────────────
    _has(html, 'id="groupsEditor"',
         "Stage 1: groups editor container")
    _has(html, 'id="groupsList"',
         "Stage 1: groups list host")
    _has(html, 'id="groupAddBtn"',
         "Stage 1: + Add group button")
    _has(html, 'id="groupsCount"',
         "Stage 1: groups count badge")
    _has(html, 'id="groupsHint"',
         "Stage 1: groups hint line")

    # ── Legacy form-grid still present ─────────────────────────────────
    _has(html, 'id="scenarioFormGrid"',
         "Stage 1: legacy form-grid kept (single-script regression guard)")
    _has(html, 'id="f-vusers"',
         "Stage 1: legacy vusers field present")
    _has(html, 'id="f-pacing"',
         "Stage 1: legacy pacing field present")
    _has(html, 'id="f-think"',
         "Stage 1: legacy think-time field present")

    # ── JS wiring ──────────────────────────────────────────────────────
    _has(html, "function _lrrImportHeaders",
         "JS: import-headers helper defined")
    _has(html, "function _lrrRenderScriptsLibrary",
         "JS: scripts library renderer defined")
    _has(html, "function _lrrRenderGroupsEditor",
         "JS: groups editor renderer defined")
    _has(html, "function _lrrShouldShowGroupsEditor",
         "JS: groups visibility helper defined")
    _has(html, "function _lrrPersistGroupsIfDirty",
         "JS: pre-build groups-save helper defined")
    _has(html, "function _lrrAddGroup",
         "JS: add-group action defined")
    _has(html, "function _lrrToggleLegacyFormFields",
         "JS: legacy form-field toggle defined")

    _has(html, "_lrrRenderScriptsLibrary()",
         "JS: scripts library renderer wired into refresh")
    _has(html, "_lrrRenderGroupsEditor()",
         "JS: groups editor renderer wired into refresh")
    _has(html, "window._lrrLastState = state",
         "JS: state cached on window for renderers")
    _has(html, "_lrrPersistGroupsIfDirty()",
         "JS: groups save called from Build click")

    _has(html, "h['X-Mode']",
         "JS: X-Mode header sent on import")
    _has(html, "h['X-Script-Name']",
         "JS: X-Script-Name header sent when set")

    _has(html, "/lrr/scripts/remove",
         "JS: remove-script POST endpoint referenced")
    _has(html, "/lrr/groups/update",
         "JS: update-groups POST endpoint referenced")
    _has(html, "_lrrImportHeaders()",
         "JS: import headers folded into use_last_correlated")

    # ── Sanity: nothing legacy was dropped ─────────────────────────────
    # The existing build-scenario form still posts the canonical fields.
    _has(html, 'fetch(\'/lrr/build_scenario\'',
         "Stage 1: build_scenario POST still wired")
    _has(html, "scenario_name:",
         "Stage 1: scenario_name field still in build form payload")
    _has(html, "ramp_up_sec:",
         "Stage 1: ramp_up_sec still in build form payload")
    _has(html, "duration_sec:",
         "Stage 1: duration_sec still in build form payload")

    # ── Checkpoint B (Phase 4) — execute view per-group surfaces ───
    # Per-group summary strip markup.
    _has(html, 'id="emGroupStrip"',
         "Execute view: per-group summary strip container")
    _has(html, 'id="emGroupCards"',
         "Execute view: per-group cards host")
    _has(html, '.exec-group-card',
         "Execute view: per-group card CSS class defined")
    _has(html, '.exec-group-card-swatch',
         "Execute view: per-group card colour swatch styled")
    # JS rendering function.
    _has(html, "function _renderGroupStrip",
         "JS: per-group strip renderer defined")
    _has(html, "_renderGroupStrip(ex)",
         "JS: per-group strip wired into render pipeline")
    # Per-group palette — shared between the cards and the chart.
    _has(html, "_LRR_GROUP_PALETTE",
         "JS: per-group colour palette declared once")
    _has(html, "_lrrGroupColour",
         "JS: per-group colour helper defined")
    # Per-group strip is hidden by default until 2+ groups detected.
    _has(html, 'id="emGroupStrip" style="display:none"',
         "Execute view: per-group strip starts hidden (single-group "
         "regression guard)")
    # RT chart accepts the execution dict so it can switch to
    # per-group multi-line mode. The Phase 5 peak-load filter added
    # a 3rd arg ``state`` so the renderer can read the scenario's
    # ramp_down_sec to shade the steady-state band — the per-group
    # path still works because state.execution carries the same
    # group data the chart already consumes.
    _has(html, "_renderRtChart(live, ex, state)",
         "JS: RT chart receives ex+state for per-group lines + steady band")
    _has(html, "function _rtSelectSeriesList(live, txn, ex)",
         "JS: series selector accepts ex for per-group mode")
    _has(html, "rt_buckets_by_group",
         "JS: series selector reads rt_buckets_by_group")
    _has(html, "data-rt-group=",
         "JS: per-group line carries data-rt-group attribute")
    _has(html, "groups.length < 2",
         "JS: per-group strip skips single-group runs")

    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
