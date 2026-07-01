"""Smoke tests for the legacy LoadRunner page's "Last run" timestamps.

Why this suite exists
---------------------
The user reported "still I do not see any timestamp" after we shipped
the same feature for the *new* LR Runner (lr_runner.html). The
screenshot showed they were on the **legacy LoadRunner page** at
``/tools/loadrunner`` — a separate HTML file (``loadrunner.html``)
that has its own 7-stage pipeline (Validate → Filter → Stage1-5)
with its own ``setStageStatus`` pill model. That fix was missed.

What this suite pins
--------------------
* ``setStageStatus`` accepts an optional ISO timestamp and emits a
  ``.stage-stamp-inline`` pill when one is supplied.
* All 7 stages (validate, filter, stage1, stage2, stage3, stage4,
  stage5) pass ``stages.<sid>.ts`` through on both the ``ok`` and
  ``error`` branches — that's 14 call sites total.
* The relative-time helper covers all the same age buckets as the
  LR Runner / LR Agent versions (the three pages don't share a JS
  module so they can drift; this catches that).
* The "just-now" window is the tightened 15 s — a perf engineer
  wants to distinguish a 5-second-old run from a 30-second-old run.
* The 30-second auto-refresh tick is registered, walks the DOM by
  attribute selector, and **does not refetch /lr/state** (which
  would beat up the server every half-minute for free).
* CSS for ``.stage-stamp-inline`` is present + uses tabular numerals
  (so the "9 → 10 min ago" bump doesn't jitter the row width).
"""

from __future__ import annotations

import re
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
sys.path.insert(0, str(HERE))

LEGACY_HTML = HERE / "tools" / "loadrunner" / "static" / "loadrunner.html"


def _html() -> str:
    return LEGACY_HTML.read_text(encoding="utf-8")


# ── Plumbing: helpers + tick are present ──────────────────────────────────
def test_setstagestatus_accepts_iso_timestamp_param():
    """The whole feature hinges on this — if the signature drops back to
    three params we silently lose every stamp."""
    html = _html()
    assert "function setStageStatus(elId, kind, text, isoTs)" in html, \
        "setStageStatus signature must accept the optional ISO timestamp"
    # The render path must actually USE the iso, not just accept it.
    assert "stage-stamp-inline" in html
    assert 'data-stamp-iso="' in html


def test_relative_time_helper_covers_all_age_buckets():
    html = _html()
    start = html.index("function _lrFmtStamp(iso)")
    end   = html.index("\n}", start) + 2
    body  = html[start:end]
    for needle in [
        "'just now'",        # < 15 s
        "' sec ago'",        # < 60 s
        "' min ago'",        # < 60 min
        "' h ago'",          # < 24 h
        "'1 day ago'",       # 1 day exact
        "' days ago'",       # 2-6 days
        "' wk ago'",
        "' mo ago'",
        "' yr ago'",
    ]:
        assert needle in body, f"relative-time bucket missing: {needle}"


def test_just_now_window_is_15_seconds_not_60():
    html = _html()
    start = html.index("function _lrFmtStamp(iso)")
    end   = html.index("\n}", start) + 2
    body  = html[start:end]
    # The legacy default would have been < 60 s like a chat app — we
    # tightened to 15 s deliberately so a 30-second-old run reads
    # differently. If someone widens this, the test fires.
    assert "deltaS < 15" in body, \
        "just-now window must stay at 15s — a perf engineer needs the granularity"


def test_30s_refresh_tick_is_installed_and_doesnt_refetch_state():
    html = _html()
    assert "function _lrTickStamps()" in html
    assert "setInterval(_lrTickStamps, 30 * 1000)" in html
    assert ".stage-stamp-inline[data-stamp-iso]" in html
    # The tick must NOT call refreshState — that would poke /lr/state
    # every 30 s for free, race the user's "Run" clicks, and
    # potentially stomp on busy pills mid-run.
    start = html.index("function _lrTickStamps()")
    end   = html.index("\n}", start) + 2
    body  = html[start:end]
    assert "refreshState" not in body, \
        "tick must not refetch /lr/state — just re-render cached pills"


# ── Wire-up: every stage's ok/error branch passes the ts ──────────────────
def test_every_stage_ok_branch_passes_its_ts():
    """If any of these breaks, the stamp silently disappears for that
    stage on a successful run — the user sees "Done" but no time."""
    html = _html()
    for sid in ("validate", "filter", "stage1", "stage2", "stage3",
                "stage4", "stage5"):
        # The ok branch must reference stages.<sid>.ts as the 4th arg.
        # We use a relaxed multi-line regex because line-wrapping varies.
        pattern = rf"setStageStatus\('{sid}Status',\s*'ok'[\s\S]*?stages\.{sid}\.ts\)"
        assert re.search(pattern, html), \
            f"ok branch for {sid} no longer passes stages.{sid}.ts"


def test_every_stage_error_branch_passes_its_ts():
    """Same as ok — a failed run still has a timestamp worth showing,
    so the user can tell "this failed 5 minutes ago" vs "this failed
    yesterday and I forgot about it"."""
    html = _html()
    for sid in ("validate", "filter", "stage1", "stage2", "stage3",
                "stage4", "stage5"):
        pattern = rf"setStageStatus\('{sid}Status',\s*'error'[\s\S]*?stages\.{sid}\.ts\)"
        assert re.search(pattern, html), \
            f"error branch for {sid} no longer passes stages.{sid}.ts"


def test_pending_branches_intentionally_do_not_pass_a_ts():
    """Pending = "this hasn't run yet" — there is no meaningful
    timestamp to show. We keep those calls 3-arg so the pill stays
    clean ("Awaiting both uploads…") without an empty / stale stamp."""
    html = _html()
    # A pending call shouldn't carry a 4th arg pointing at .ts. We
    # just spot-check a representative pair — if a pending branch
    # accidentally starts shipping ts, the regex below would flag it.
    pending_calls = [
        "setStageStatus('validateStatus', '', 'Ready to run')",
        "setStageStatus('filterStatus', '', 'Run validation first…')",
        "setStageStatus('stage1Status', '', 'Ready to run')",
    ]
    for call in pending_calls:
        assert call in html, \
            f"pending call no longer matches expected shape: {call}"


def test_total_stamp_call_count_is_14():
    """7 stages × {ok, error} = 14 wired call sites. Helps catch a
    future "added a new stage but forgot the ts arg" regression in
    the simplest possible way."""
    html = _html()
    matches = re.findall(r"stages\.\w+\.ts\)", html)
    assert len(matches) == 14, \
        f"expected 14 stages.<sid>.ts) call sites, found {len(matches)}"


# ── CSS pill is wired up ──────────────────────────────────────────────────
def test_inline_stamp_pill_has_styling():
    html = _html()
    assert ".stage-stamp-inline {" in html
    assert ".stamp-rel" in html
    assert ".stamp-sep" in html
    assert ".stamp-abs" in html
    # Tabular numerals matter — a "9 min ago" → "10 min ago" bump
    # would jitter the layout otherwise. Don't accept a regression.
    assert "tabular-nums" in html


def test_setstagestatus_emits_data_stamp_iso_attribute():
    """The 30-second tick walks the DOM by ``data-stamp-iso`` to find
    every visible pill — so ``setStageStatus`` MUST emit that
    attribute when given an iso, otherwise the tick is a no-op."""
    html = _html()
    start = html.index("function setStageStatus(elId, kind, text, isoTs)")
    end   = html.index("\n}", start) + 2
    body  = html[start:end]
    assert 'data-stamp-iso="' in body, \
        "setStageStatus must emit data-stamp-iso for the tick to find it"
    assert 'class="stamp-rel"' in body
    assert 'class="stamp-abs"' in body


# ── Test runner ───────────────────────────────────────────────────────────
def _run():
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"OK   {name}")
            except Exception as e:
                failed.append((name, e))
                print(f"FAIL {name}: {e!r}")
    print()
    if failed:
        print(f"{len(failed)} failure(s).")
        sys.exit(1)
    print("All legacy LoadRunner stage-timestamp smoke tests passed.")


if __name__ == "__main__":
    _run()
