"""Smoke tests for the per-stage "Last run" timestamp pill.

What this suite pins:

* Every LR Runner stage banner (``prepareBanner``, ``scenarioBanner``,
  ``validateBanner``, ``executeBanner``, ``reportBanner``) is still
  routed through ``pushStageMessage`` so the timestamp pill is
  attached uniformly without per-stage code.
* ``pushStageMessage`` invokes ``_lrrStageStamp`` and registers the
  banner with the refresh-tick map so the relative time ages
  forward without a full state refetch.
* ``_lrrStageTs`` reads the right source-of-truth field for each
  stage (``script.imported_at``, ``scenario.generated_at``,
  ``validation.run_at``, ``execution.ended_at`` / ``started_at``,
  ``report.generated_at``). Mismatches here would silently show a
  stale or null timestamp on the banner without crashing — exactly
  the bug the user was already hitting before this fix.
* The relative-time formatter declares the expected buckets — the
  reason a perf engineer wants this is so they can tell
  ``2 min ago`` from ``30 min ago`` at a glance, so we make sure all
  the bucket suffixes are wired in.
* The 30-second auto-refresh tick is installed at DOMContentLoaded,
  so a screen left open for half an hour still shows ``30 min ago``
  rather than the stale ``just now`` it was painted with.
* The CSS ``.stage-stamp`` pill class is defined so the banner
  doesn't render as raw inline HTML.
* The LR Agent's node-time renderer is upgraded from raw-ISO slice
  to the same relative + local-clock format. (The user said
  "if I open Enhance I don't know if it's the latest run or an old
  script" — Enhance is an Agent node, not a Runner stage.)
"""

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
sys.path.insert(0, str(HERE))

LR_RUNNER_HTML = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
LR_AGENT_HTML  = HERE / "tools" / "lr_agent"  / "static" / "lr_agent.html"


def _runner_html() -> str:
    return LR_RUNNER_HTML.read_text(encoding="utf-8")


def _agent_html() -> str:
    return LR_AGENT_HTML.read_text(encoding="utf-8")


# ── Banner DOM presence ───────────────────────────────────────────────────
def test_every_stage_panel_has_a_banner_div():
    html = _runner_html()
    for sid in ("prepare", "scenario", "validate", "execute", "report"):
        # The pill is appended to the banner content by pushStageMessage,
        # so every stage MUST have a banner div for the pill to land in.
        assert f'id="{sid}Banner"' in html, f"missing {sid}Banner div"


def test_pushstagemessage_appends_the_stamp_to_every_banner():
    html = _runner_html()
    # pushStageMessage is the single chokepoint for banner content;
    # if the stamp-attaching call falls out of it we lose the pill
    # everywhere at once.
    assert "function pushStageMessage(" in html
    assert "_lrrStageStamp(state, sid)" in html, \
        "pushStageMessage no longer calls _lrrStageStamp — pill won't appear"
    assert "_lrrStampSlots.set(banId, sid)" in html, \
        "banner not registered with the refresh-tick map"


def test_refreshstate_calls_pushstagemessage_for_all_five_stages():
    import re
    html = _runner_html()
    for sid, banId in [
        ("prepare",  "prepareBanner"),
        ("scenario", "scenarioBanner"),
        ("validate", "validateBanner"),
        ("execute",  "executeBanner"),
        ("report",   "reportBanner"),
    ]:
        # If a future refactor splits these calls out, the banner
        # would silently lose its pill. The HTML lines align the
        # calls into a column with variable whitespace, so we
        # match with a flexible regex rather than a literal needle.
        pattern = rf"pushStageMessage\(state,\s*'{sid}',\s*'{banId}'\)"
        assert re.search(pattern, html), \
            f"refreshState no longer paints {sid} via pushStageMessage"


# ── State-field resolver: each stage maps to its canonical timestamp ──────
def test_lrr_stage_ts_resolver_maps_each_stage_to_its_source_of_truth():
    html = _runner_html()
    # Pull out the function body so we can do precise string checks
    # without false positives from elsewhere in the file.
    start = html.index("function _lrrStageTs(state, sid)")
    end   = html.index("\n  }", start) + 2
    body  = html[start:end]
    # These 5 mappings are the source of truth for the user's
    # original ask: "is this the latest enhancement or an old run?"
    # If any one of them goes stale the wrong field renders,
    # silently misleading the user.
    assert "sid === 'prepare'"  in body and "imported_at"  in body
    assert "sid === 'scenario'" in body and "generated_at" in body
    assert "sid === 'validate'" in body and "run_at"       in body
    assert "sid === 'execute'"  in body and "ended_at"     in body and "started_at" in body
    assert "sid === 'report'"   in body and "generated_at" in body


def test_execute_resolver_prefers_ended_at_over_started_at():
    """A finished run's ``ended_at`` should beat its ``started_at`` —
    otherwise the pill says ``Started 5 min ago`` when the more
    informative ``Ended 2 min ago`` is right there."""
    html = _runner_html()
    start = html.index("function _lrrStageTs(state, sid)")
    end   = html.index("\n  }", start) + 2
    body  = html[start:end]
    # We rely on JS short-circuit: ex.ended_at || ex.started_at — so
    # ended_at must literally appear before started_at in the OR.
    ix_ended   = body.index("ended_at")
    ix_started = body.index("started_at")
    assert ix_ended < ix_started, \
        "execute resolver returns started_at first — would show stale value on a finished run"


# ── Relative-time bucket coverage ─────────────────────────────────────────
def test_relative_time_helper_covers_all_age_buckets():
    """The whole point of the pill is the staleness signal — if we
    drop a bucket (say, the ``minutes`` band) the user gets a
    misleading 'just now' for a 10-minute-old run."""
    html = _runner_html()
    start = html.index("function _lrrFmtRel(deltaS)")
    end   = html.index("\n  }", start) + 2
    body  = html[start:end]
    for needle in [
        "'just now'",          # < 15 s
        "' sec ago'",          # < 60 s
        "' min ago'",          # < 60 min
        "' h ago'",            # < 24 h
        "' day ago'",          # 1 day
        "' days ago'",         # 2-6 days
        "' wk ago'",
        "' mo ago'",
        "' yr ago'",
    ]:
        assert needle in body, f"relative-time bucket missing: {needle}"


def test_relative_time_just_now_window_is_15_seconds():
    """We tightened this from a typical 60s ``just now`` because perf
    engineers want a real number: a 30-second-old run is not the
    same as a 5-second-old run when you're triaging a flaky stage."""
    html = _runner_html()
    start = html.index("function _lrrFmtRel(deltaS)")
    end   = html.index("\n  }", start) + 2
    body  = html[start:end]
    assert "if (deltaS < 15)" in body, \
        "just-now window must stay tight (15s) — see test docstring"


# ── Auto-refresh tick ─────────────────────────────────────────────────────
def test_runner_installs_30s_refresh_tick():
    html = _runner_html()
    # Documents the tick interval so a future "let's poll every 5
    # minutes for performance" change has to update this test, not
    # silently leave the pill at "just now" for ages.
    assert "setInterval(_lrrTickStamps, 30 * 1000)" in html
    assert "function _lrrTickStamps()" in html
    # The tick walks the DOM directly so a banner painted AFTER the
    # tick was installed still picks up — pin the selector.
    assert ".stage-stamp[data-stamp-iso]" in html


def test_tick_only_repaints_relative_half_not_absolute():
    """The absolute time in a banner is fixed once and never
    changes — only the relative half ages. Make sure the tick
    function actually updates BOTH (because a date-change at
    midnight can shift sameDay vs not). But it MUST not refetch
    state."""
    html = _runner_html()
    start = html.index("function _lrrTickStamps()")
    end   = html.index("\n  }", start) + 2
    body  = html[start:end]
    assert "querySelector('.stage-stamp-rel')" in body
    assert "querySelector('.stage-stamp-abs')" in body
    # Critically the tick MUST NOT call refreshState — that would
    # poke the server every 30 s for free, and would make the
    # pill jitter when the response races a user click.
    assert "refreshState" not in body, \
        "tick must not refetch state; it just re-renders cached pills"


# ── CSS pill is wired up ──────────────────────────────────────────────────
def test_stage_stamp_css_pill_is_styled():
    html = _runner_html()
    assert ".stage-stamp {" in html
    assert ".stage-stamp-rel" in html
    assert ".stage-stamp-sep" in html
    assert ".stage-stamp-abs" in html
    # Tabular numerals matter — without them a "9 min ago" → "10 min ago"
    # bump would jitter the layout. Don't accept a regression.
    assert "tabular-nums" in html


# ── Agent UI: enhance + every other node now carries a real stamp ─────────
def test_agent_node_time_uses_the_new_helper_not_raw_iso_slice():
    """Before this fix, the agent rendered ``time.replace('T', ' ').slice(0,19)``
    — a raw ISO slice, no relative context, no local-clock formatting.
    The user's original complaint was specifically about Enhance, so
    the upgrade has to land here."""
    html = _agent_html()
    assert "function _agFmtStamp(" in html
    assert "ag-stamp-rel"          in html
    assert "ag-stamp-abs"          in html
    # The old format string MUST be gone — if it sneaks back in, the
    # pill silently falls back to UTC ISO and the user is confused
    # all over again.
    assert "time.replace('T', ' ').slice(0, 19)" not in html, \
        "raw-ISO timestamp slice is back; enhance pill regressed"


def test_agent_installs_its_own_30s_refresh_tick():
    html = _agent_html()
    assert "setInterval(_agTickStamps, 30 * 1000)" in html
    # Agent also walks the DOM by attribute — same pattern as runner.
    assert ".node-time[data-stamp-iso]" in html


def test_agent_stamp_helper_buckets_align_with_runner():
    """We DELIBERATELY copy the relative-time buckets between the two
    UIs (rather than sharing a JS module) — both renderers are
    self-contained HTML files with no shared bundle. The trade-off
    is that they can drift; this test catches that."""
    html = _agent_html()
    start = html.index("function _agFmtStamp(")
    end   = html.index("function _agTickStamps", start)
    body  = html[start:end]
    for needle in [
        "'just now'",
        "' sec ago'",
        "' min ago'",
        "' h ago'",
        "' wk ago'",
        "' mo ago'",
        "' yr ago'",
    ]:
        assert needle in body, f"agent helper missing bucket: {needle}"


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
    print("All stage-timestamp smoke tests passed.")


if __name__ == "__main__":
    _run()
