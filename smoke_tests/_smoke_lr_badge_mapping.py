"""Smoke — Pipeline badge mapping (Fix 1) + stale-report guard (Fix 2).

User-visible bug it pins
------------------------
After a run was halted by Full Reset mid-execute, the Pipeline page
showed the Execute step as **"Not started"** even though the test
had been live for 49 seconds and produced transactions. Cause: the
``nodeKind``/``nodeLabel`` mapping in ``static/lr_pipeline.html``
only recognised ``ok / running / error``. Anything else — including
``cancelled``, ``skipped``, ``blocked`` — collapsed to an empty
string and the badge said "Not started". The runner state.json had
``execute.status = "cancelled"`` and the agent state had
``execute.status = "cancelled"`` and yet the badge lied to the user.

Companion fix: Step 5 ("Analyze") was lighting up purely on "is
there a report.html?" — yesterday's report from a previous run
made today's cancelled run look like the report stage had
completed. We now require the report timestamp to be at-or-after
the current run's ``execution.started_at`` before promoting Step 5
to Done.

What we pin here
----------------
This is a static-source smoke (no headless browser): we read
``lr_pipeline.html`` and assert the mapping function contains the
right branches. The same approach the existing
``_smoke_lr_tier2_hygiene.py`` uses for poll-backpressure.

  * ``nodeKind`` covers cancelled / skipped / blocked / pending
    explicitly (so they don't fall into the empty-string bucket
    that becomes "Not started").
  * ``nodeLabel`` returns "Cancelled" / "Skipped" / "Blocked"
    rather than re-collapsing to the generic "Not started".
  * ``applyTo`` aggregates a multi-node step's status correctly:
    a cancelled child surfaces as "Cancelled" on the parent step.
  * ``runnerHasReport`` and ``runnerExecuteOk`` only light up
    Step 5 / Step 4 when the on-disk report timestamp is at-or-
    after the current run's ``execution.started_at``. Stale
    reports from yesterday no longer paint Step 5 green.

Run::

    python _smoke_lr_badge_mapping.py
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# Force UTF-8 console so the → arrow renders cleanly on Windows.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[badge-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: cancelled / skipped / blocked render with explicit labels ─
def test_node_kind_handles_cancelled_skipped_blocked() -> None:
    _say("test_node_kind_handles_cancelled_skipped_blocked …")

    pipeline_html = Path(HERE) / "static" / "lr_pipeline.html"
    src = pipeline_html.read_text(encoding="utf-8")

    # nodeKind() switch must cover cancelled / skipped / blocked.
    # Pre-fix the function ended at "if (n.status === 'error') return 'err'"
    # and dropped through to the empty string for everything else.
    _check("case 'cancelled':" in src and "return 'cancelled'" in src,
           "nodeKind handles status='cancelled' → 'cancelled' kind "
           "(was: silent fallthrough to '')")
    _check("case 'skipped':" in src and "return 'skipped'" in src,
           "nodeKind handles status='skipped' → 'skipped' kind")
    _check("case 'blocked':" in src and "return 'blocked'" in src,
           "nodeKind handles status='blocked' → 'blocked' kind")
    _check("case 'pending':" in src and "return 'pending'" in src,
           "nodeKind handles status='pending' → 'pending' kind "
           "(was: pending was indistinguishable from a never-set status)")

    # nodeLabel must produce the human-friendly form for those kinds.
    _check("return 'Cancelled'" in src,
           "nodeLabel returns 'Cancelled' instead of 'Not started' "
           "when the node was halted mid-run — this is the literal "
           "user complaint")
    _check("return 'Skipped'" in src,
           "nodeLabel returns 'Skipped' for skipped nodes")
    _check("return 'Blocked'" in src,
           "nodeLabel returns 'Blocked' for blocked nodes")


# ── Test 2: applyTo aggregates a cancelled child correctly ───────────
def test_apply_to_lifts_cancelled_to_step_level() -> None:
    _say("test_apply_to_lifts_cancelled_to_step_level …")

    pipeline_html = Path(HERE) / "static" / "lr_pipeline.html"
    src = pipeline_html.read_text(encoding="utf-8")

    # applyTo should have an explicit branch that surfaces a
    # cancelled CHILD as a cancelled STEP. Without this the multi-
    # node aggregation collapsed cancelled→Not-started even after
    # nodeKind learned about it.
    _check("anyCanc" in src,
           "applyTo tracks anyCanc across child nodes")
    _check("anySkipped" in src and "anyBlocked" in src,
           "applyTo also tracks anySkipped + anyBlocked")
    # The order of precedence matters: err > running > all-ok > cancelled.
    # We assert the cancelled branch sits AFTER err+running+allOk in the
    # if/else cascade so a partially-failed step still says Failed
    # (not Cancelled) when one of its children errored.
    canc_idx     = src.find("label = 'Cancelled'")
    err_idx      = src.find("label = 'Failed';")
    running_idx  = src.find("label = 'Running…';")
    done_idx     = src.find("label = 'Done';")
    _check(canc_idx > 0 and err_idx > 0 and running_idx > 0 and done_idx > 0,
           "applyTo defines all four labels (Failed/Running/Done/Cancelled)")
    _check(err_idx < canc_idx and running_idx < canc_idx and done_idx < canc_idx,
           "Cancelled comes AFTER Failed/Running/Done in the cascade — "
           "an erroring child still wins the parent label, "
           "matching the user's expectation that a failure is louder")

    # badgeClass must map cancelled-family kinds onto an existing
    # CSS class so the badge actually picks up a colour. We reuse
    # 'warn' (amber) so cancelled/skipped/blocked all share the same
    # "you should look at this, but it's not a hard failure" hue.
    _check("function badgeClass" in src,
           "badgeClass helper exists to bridge logical kind → CSS class")
    _check(re.search(r"badgeClass\([^)]*\)\s*===\s*'warn'", src) is not None
           or "return 'warn'" in src,
           "badgeClass routes cancelled/skipped/blocked onto the "
           "existing 'warn' (amber) palette")


# ── Test 3: Step 5 stale-report guard ───────────────────────────────
def test_stale_report_does_not_promote_step5() -> None:
    _say("test_stale_report_does_not_promote_step5 …")

    pipeline_html = Path(HERE) / "static" / "lr_pipeline.html"
    src = pipeline_html.read_text(encoding="utf-8")

    _check("reportIsFresh" in src,
           "lr_pipeline.html computes a reportIsFresh flag — "
           "without this a yesterday's report.html lights up Step 5 "
           "for today's cancelled run")
    _check("execution" in src and "started_at" in src,
           "fresh-check reads the current run's execution.started_at")
    _check("_reportTs >= _curRunStartedAt" in src,
           "the fresh-check requires the report timestamp to be "
           ">= the run's started_at (older reports are rejected)")
    # Both promotion paths (Step 4 fallback for non-agent runs AND
    # the Step 5 light-up) must respect the staleness gate. The
    # original code had two independent flags (runnerExecuteOk +
    # runnerHasReport); we now AND each with reportIsFresh.
    _check("runnerHasReport = reportIsFresh && !!" in src
           or "runnerHasReport = reportIsFresh && (" in src,
           "runnerHasReport is gated by reportIsFresh")
    _check("runnerExecuteOk = reportIsFresh && (" in src,
           "runnerExecuteOk is also gated by reportIsFresh — without "
           "this Step 4 could still light up from a stale "
           "stages.execute.status='ok' even after Full Reset")


# ── Driver ───────────────────────────────────────────────────────────
def main() -> int:
    test_node_kind_handles_cancelled_skipped_blocked()
    test_apply_to_lifts_cancelled_to_step_level()
    test_stale_report_does_not_promote_step5()

    if _FAILURES:
        print("")
        print(f"[badge-smoke] FAILED — {len(_FAILURES)} assertion(s) "
              f"failed:")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("")
    print("[badge-smoke] OK — all 3 test functions passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
