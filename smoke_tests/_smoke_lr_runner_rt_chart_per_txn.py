"""Smoke tests for per-transaction response-time chart filtering.

Phase 4b: the original chart (Phase 4a) plotted ONE aggregate line
across every transaction in the run, which hides which named
transaction is actually slow. The user said:
    "graph is good. but it is showing overall response time. No
     transaction level"

We now ALSO maintain per-transaction bucket series in
``live_tx.rt_buckets_by_name`` and the UI carries a picker dropdown
that toggles the chart between "All transactions" (the original
aggregate) and any individual transaction.

What this suite pins
--------------------
* ``_add_rt_sample`` updates BOTH overall ``rt_buckets`` AND
  ``rt_buckets_by_name[name]`` when a name is supplied; the per-
  name series uses the same bucket math (same-second fold, tail
  append, out-of-order backfill).
* Without a name, only the overall series is touched (backwards
  compatibility for callers that pre-date the per-name field).
* ``_update_live_tx`` initialises ``rt_buckets_by_name`` so the
  renderer never KeyErrors on older state files.
* ``_update_live_tx`` passes the transaction name through to
  ``_add_rt_sample`` so a real drv.log tail produces per-name
  buckets, not just an aggregate.
* The per-name dict is bounded to ``RT_NAMES_CAP``: when a
  brand-new name would exceed the cap, the entry whose tail-bucket
  timestamp is oldest is evicted.
* The per-tick trim drops per-name buckets older than the
  history window AND removes a name entirely when its series is
  emptied (so the picker doesn't list dead transactions).
* The HTML carries the new picker DOM + renderer symbols
  (``emRtTxnPicker``, ``_RT_TXN_LS_KEY``, ``_rtRefreshPicker``,
  ``_rtSelectBuckets``) and the change handler that re-renders
  on selection.
* The CSS for the picker ships with the page.
"""

from __future__ import annotations

import sys
import time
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


# ── Per-transaction bucketing ───────────────────────────────────────────
def test_named_sample_writes_to_both_overall_and_per_name():
    """One sample with a name should fold into BOTH the overall
    series (so 'All transactions' keeps working) AND the per-name
    series (so the picker has data to filter by)."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     600,
    }
    st._add_rt_sample(live, event_t=1000.4, duration_sec=0.250, name="Login")

    # Overall — same shape as before this change.
    assert live["rt_buckets"] == [{
        "t": 1000, "count": 1,
        "sum_ms": 250.0, "max_ms": 250.0, "min_ms": 250.0,
    }]
    # Per-name — independent list under the transaction's key.
    assert "Login" in live["rt_buckets_by_name"]
    series = live["rt_buckets_by_name"]["Login"]
    assert series == [{
        "t": 1000, "count": 1,
        "sum_ms": 250.0, "max_ms": 250.0, "min_ms": 250.0,
    }]


def test_two_names_keep_separate_series():
    """Different transaction names must NOT mix in the per-name
    dict — that's the entire point of the picker. The overall view
    sums both, but Login's series shouldn't have Search's samples."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     600,
    }
    st._add_rt_sample(live, event_t=2000.1, duration_sec=0.100, name="Login")
    st._add_rt_sample(live, event_t=2000.5, duration_sec=0.500, name="Search")
    st._add_rt_sample(live, event_t=2000.9, duration_sec=0.200, name="Login")

    # Overall: 3 events fold into a single bucket — sum=800ms,
    # max=500ms, min=100ms.
    assert len(live["rt_buckets"]) == 1
    overall = live["rt_buckets"][0]
    assert overall["count"]  == 3
    assert abs(overall["sum_ms"] - 800.0) < 0.001
    assert abs(overall["max_ms"] - 500.0) < 0.001
    assert abs(overall["min_ms"] - 100.0) < 0.001

    # Login: 2 events (100, 200ms). Search: 1 event (500ms).
    by = live["rt_buckets_by_name"]
    assert sorted(by.keys()) == ["Login", "Search"]
    login = by["Login"][0]
    assert login["count"]  == 2
    assert abs(login["sum_ms"] - 300.0) < 0.001
    assert abs(login["max_ms"] - 200.0) < 0.001
    search = by["Search"][0]
    assert search["count"]  == 1
    assert abs(search["sum_ms"] - 500.0) < 0.001
    assert abs(search["max_ms"] - 500.0) < 0.001


def test_anonymous_sample_only_touches_overall():
    """Backwards-compat: callers that don't provide a name (or pass
    None) should still update the overall series; the per-name
    dict stays empty so we don't accidentally bucket every event
    under a synthetic 'unknown' key."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     600,
    }
    st._add_rt_sample(live, event_t=3000.0, duration_sec=0.123)
    st._add_rt_sample(live, event_t=3000.0, duration_sec=0.456, name=None)
    st._add_rt_sample(live, event_t=3000.0, duration_sec=0.789, name="")

    # Overall got all three.
    assert live["rt_buckets"][0]["count"] == 3
    # Per-name got none (None and "" both treated as "no name").
    assert live["rt_buckets_by_name"] == {}


def test_per_name_uses_same_history_window_as_overall():
    """A history-window trim on the overall series must equally
    trim per-name buckets. Otherwise a long-running transaction
    would carry stale history past the window."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     5,    # tiny window for the test
    }
    # Three samples for "Login" at t=100, 101, 102 …
    for offset in range(3):
        st._add_rt_sample(live, event_t=100 + offset + 0.5,
                          duration_sec=0.1, name="Login")
    # …then a single sample 1000s later. Both overall and Login's
    # series should drop the older buckets (cutoff = 1100 - 5 = 1095).
    st._add_rt_sample(live, event_t=1100.5, duration_sec=0.2, name="Login")

    overall_ts = [b["t"] for b in live["rt_buckets"]]
    login_ts   = [b["t"] for b in live["rt_buckets_by_name"]["Login"]]
    assert overall_ts == [1100], overall_ts
    assert login_ts   == [1100], login_ts


# ── _update_live_tx integrates the new field ────────────────────────────
def test_update_live_tx_initialises_rt_buckets_by_name_field():
    """Fresh execution dicts must come back with the per-name
    bucket dict already materialised so the renderer's
    ``live.rt_buckets_by_name`` lookup never returns undefined."""
    from tools.lr_runner.steps import stage3_execute as st
    ex = {"vusers": []}
    st._update_live_tx(ex)
    live = ex["live_tx"]
    assert "rt_buckets_by_name" in live, live.keys()
    assert isinstance(live["rt_buckets_by_name"], dict)
    assert live["rt_buckets_by_name"] == {}


def test_update_live_tx_backfills_legacy_state_without_per_name():
    """Older state.json (written before this change) won't have
    ``rt_buckets_by_name`` on disk. The first poll after upgrade
    should backfill it without nuking unrelated fields.

    We seed the existing bucket at ``now - 1s`` so it's well inside
    the rolling history window — otherwise the per-tick trim
    correctly drops it (it's older than rt_history_sec) and the
    "untouched" assertion fires for the wrong reason.
    """
    from tools.lr_runner.steps import stage3_execute as st
    fresh_t = int(time.time()) - 1
    ex = {
        "vusers": [],
        "live_tx": {
            "by_name":         {},
            "recent":          [],
            "tps":             0.0,
            "tps_window_sec":  30,
            "total":           42,
            "current_per_vuser": {},
            "rt_buckets":      [{"t": fresh_t, "count": 1, "sum_ms": 100.0,
                                 "max_ms": 100.0, "min_ms": 100.0}],
            "rt_history_sec":  600,
            "updated_at":      "",
            # Note: rt_buckets_by_name is intentionally MISSING.
        },
    }
    st._update_live_tx(ex)
    live = ex["live_tx"]
    assert "rt_buckets_by_name" in live
    assert isinstance(live["rt_buckets_by_name"], dict)
    # Pre-existing fields untouched.
    assert live["total"] == 42
    assert live["rt_buckets"][0]["t"] == fresh_t


# ── LRU eviction when the names dict overflows ──────────────────────────
def test_evict_least_recent_drops_the_name_with_oldest_tail():
    """When the per-name dict is full and a new name shows up, we
    must drop the name whose tail bucket is oldest (least
    recently active) so the high-traffic transactions stay."""
    from tools.lr_runner.steps import stage3_execute as st
    by_name = {
        "Old":  [{"t": 100, "count": 1, "sum_ms": 1.0,
                  "max_ms": 1.0, "min_ms": 1.0}],
        "Mid":  [{"t": 500, "count": 1, "sum_ms": 1.0,
                  "max_ms": 1.0, "min_ms": 1.0}],
        "New":  [{"t": 999, "count": 1, "sum_ms": 1.0,
                  "max_ms": 1.0, "min_ms": 1.0}],
    }
    st._rt_evict_least_recent_name(by_name)
    assert "Old" not in by_name
    assert "Mid" in by_name
    assert "New" in by_name


def test_evict_prefers_empty_series_first():
    """An empty series is dead weight (no plottable data) and
    should be evicted first regardless of the dict order."""
    from tools.lr_runner.steps import stage3_execute as st
    by_name = {
        "HasData": [{"t": 100, "count": 1, "sum_ms": 1.0,
                     "max_ms": 1.0, "min_ms": 1.0}],
        "Ghost":   [],   # somehow ended up empty
    }
    st._rt_evict_least_recent_name(by_name)
    assert "Ghost" not in by_name
    assert "HasData" in by_name


def test_add_rt_sample_evicts_when_cap_exceeded():
    """End-to-end: pump RT_NAMES_CAP+1 distinct names through
    ``_add_rt_sample`` and verify the dict size never exceeds
    the cap. The very-first name should be the one evicted
    because its tail bucket is the oldest."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     6000,   # way bigger than test span
    }
    cap = st.RT_NAMES_CAP
    # Add cap names at increasing timestamps.
    for i in range(cap):
        st._add_rt_sample(live, event_t=1000 + i,
                          duration_sec=0.1, name=f"Txn{i:03d}")
    assert len(live["rt_buckets_by_name"]) == cap
    # One more — the oldest (Txn000) should be evicted.
    st._add_rt_sample(live, event_t=1000 + cap,
                      duration_sec=0.1, name=f"Txn{cap:03d}")
    assert len(live["rt_buckets_by_name"]) == cap
    assert "Txn000" not in live["rt_buckets_by_name"]
    assert f"Txn{cap:03d}" in live["rt_buckets_by_name"]


# ── End-of-tick trim drops aged-out names entirely ──────────────────────
def test_per_tick_trim_drops_dead_transaction_names():
    """If a transaction has no samples for longer than
    rt_history_sec, the per-tick trim should remove its key from
    the dict so the picker stops listing it as a choice."""
    from tools.lr_runner.steps import stage3_execute as st
    ex = {"vusers": []}
    st._update_live_tx(ex)
    live = ex["live_tx"]
    live["rt_history_sec"] = 5
    live["rt_buckets_by_name"] = {
        "Stale": [{
            "t":      int(time.time()) - 3600,
            "count":  1, "sum_ms": 100.0, "max_ms": 100.0, "min_ms": 100.0,
        }],
    }
    st._update_live_tx(ex)
    assert ex["live_tx"]["rt_buckets_by_name"] == {}


# ── HTML carries the new UI surface ─────────────────────────────────────
def test_html_carries_picker_dom_and_renderer_symbols():
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")
    must_contain = [
        # Picker DOM
        'id="emRtTxnPicker"',
        'id="emRtTxnPickerHint"',
        '<option value="">All transactions</option>',
        # JS surface — picker key + helpers must be present so the
        # change handler / refresher can find them.
        '_RT_TXN_LS_KEY',
        '_rtRefreshPicker',
        '_rtSelectSeriesList',
        '_rtPickTxn',
        # The picker change handler must persist to localStorage and
        # re-render off the cached state. Without that the chart
        # would only switch on the next 4-second poll.
        "localStorage.setItem(_RT_TXN_LS_KEY",
        # CSS hooks for the picker so it's visually distinct.
        '.exec-rt-chart-picker',
    ]
    missing = [t for t in must_contain if t not in html]
    assert not missing, f"HTML missing picker hooks: {missing}"


def test_html_renderer_uses_per_name_series_list():
    """Pin that the renderer routes through ``_rtSelectSeriesList`` —
    that's the helper that returns one entry per transaction (for
    the multi-line "All" view) or a single entry (for a picked
    transaction). If a future refactor restores a direct
    ``live.rt_buckets`` read, the multi-line view silently
    collapses back to a single combined line and this test catches
    it."""
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")

    # Checkpoint B (Phase 4) extended the helper with an ``ex`` arg so
    # it can switch into per-group multi-line mode when the run has
    # 2+ groups. Either signature is fine for this regression — the
    # important invariant is that the renderer doesn't bypass the
    # series-selector and read ``live.rt_buckets`` directly.
    assert ("_rtSelectSeriesList(live, txn, ex)" in html
            or "_rtSelectSeriesList(live, txn)" in html), \
        "renderer must route through _rtSelectSeriesList for multi-line mode"
    assert "rt_buckets_by_name" in html, \
        "renderer must reference the per-name dict the picker filters on"


# ── Multi-line "All transactions" surface ───────────────────────────────
def test_html_carries_multi_line_palette_and_legend_dom():
    """The multi-line view ships an 8-colour palette (so each
    transaction line is visually distinct) plus a per-series legend
    container the renderer fills with one row per visible
    transaction. Pin both so a future CSS sweep can't quietly drop
    them."""
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")

    # 8-colour palette (Tableau 10 minus grey + cyan); each class is
    # what the renderer pastes onto the per-transaction <path>.
    for i in range(8):
        cls = f".rt-line.rt-line-c{i}"
        assert cls in html, f"missing palette class {cls!r}"

    # Per-series legend DOM + style hooks.
    must_contain = [
        'id="emRtSeriesLegend"',
        'id="emRtSeriesOverflow"',
        '.exec-rt-series-legend',
        '.rt-series-swatch',
        '.rt-series-name',
        '.rt-series-val',
        # The dynamic <g class="rt-lines"> container — that's what
        # the renderer rip-and-replaces with N <path>s in
        # multi-line mode.
        'class="rt-lines"',
        # Multi-line CSS marker the renderer flips on the SVG so the
        # thinner-stroke styles activate only with multiple series.
        '.exec-rt-svg.is-multi',
    ]
    missing = [t for t in must_contain if t not in html]
    assert not missing, f"HTML missing multi-line UI hooks: {missing}"


def test_select_series_list_returns_one_entry_per_transaction_when_all():
    """Pin the JS-side helper at the data level via the live_tx
    payload: 3 distinct transactions in ``rt_buckets_by_name`` →
    the renderer must see 3 series in "All" mode, sorted by sample
    count desc. We can't run the JS here, but we can assert the
    backend produces the input shape the helper relies on."""
    from tools.lr_runner.steps import stage3_execute as st
    live = {
        "rt_buckets":         [],
        "rt_buckets_by_name": {},
        "rt_history_sec":     600,
    }
    # Login: 5 samples, Search: 2 samples, Checkout: 10 samples.
    for _ in range(5):
        st._add_rt_sample(live, event_t=1000.5, duration_sec=0.1, name="Login")
    for _ in range(2):
        st._add_rt_sample(live, event_t=1000.5, duration_sec=0.1, name="Search")
    for _ in range(10):
        st._add_rt_sample(live, event_t=1000.5, duration_sec=0.1, name="Checkout")

    by = live["rt_buckets_by_name"]
    assert sorted(by.keys()) == ["Checkout", "Login", "Search"]
    # Each transaction has its own bucket list — the JS helper sorts
    # by total samples descending; we mirror that math here so the
    # ordering contract is pinned both sides.
    counts = {n: sum(b["count"] for b in by[n]) for n in by}
    assert counts == {"Login": 5, "Search": 2, "Checkout": 10}
    expected = sorted(counts.keys(), key=lambda n: (-counts[n], n))
    assert expected == ["Checkout", "Login", "Search"]


def test_html_renderer_caps_visible_series_for_readability():
    """The renderer caps "All transactions" at top-N visible series
    so an experiment with hundreds of unique transaction names
    doesn't render an unreadable thicket. Pin the cap and the
    overflow message."""
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")

    # The cap constant must exist and match our palette size (8).
    assert "RT_MAX_VISIBLE_SERIES = 8" in html, \
        "RT_MAX_VISIBLE_SERIES = 8 must be set so palette and cap stay in sync"

    # The overflow footnote — visible whenever total_names > visible.
    assert "Showing top " in html
    assert "Use the picker above to" in html


def test_html_renderer_skips_area_fill_in_multi_mode():
    """Area fills (translucent polygons under the line) are great
    for one line but turn into a muddy smear when 8 of them
    overlap. Pin that the renderer clears the area path when
    isMulti."""
    html_path = HERE / "tools" / "lr_runner" / "static" / "lr_runner.html"
    html = html_path.read_text(encoding="utf-8")

    # The exact branch: "if (isMulti …) areaPath.setAttribute('d', '');"
    # We assert both halves of the condition appear so the empty-d
    # path is reachable even when a multi-series run lands.
    assert "isMulti" in html, "renderer must distinguish multi vs single-series"
    assert "areaPath.setAttribute('d', '')" in html or \
           'areaPath.setAttribute("d", "")' in html, \
        "renderer must blank the area path in multi-line mode"


# ── Runner ──────────────────────────────────────────────────────────────
def _run(name, fn):
    try:
        fn()
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Runner — per-transaction RT chart smoke tests")
    print("=" * 60)
    tests = [
        ("named sample writes to overall + per-name",         test_named_sample_writes_to_both_overall_and_per_name),
        ("two names keep separate series",                    test_two_names_keep_separate_series),
        ("anonymous sample only touches overall",             test_anonymous_sample_only_touches_overall),
        ("per-name uses same history window as overall",      test_per_name_uses_same_history_window_as_overall),
        ("_update_live_tx initialises rt_buckets_by_name",    test_update_live_tx_initialises_rt_buckets_by_name_field),
        ("_update_live_tx backfills legacy state",            test_update_live_tx_backfills_legacy_state_without_per_name),
        ("LRU eviction picks oldest tail",                    test_evict_least_recent_drops_the_name_with_oldest_tail),
        ("LRU eviction prefers empty series",                 test_evict_prefers_empty_series_first),
        ("_add_rt_sample evicts when cap exceeded",           test_add_rt_sample_evicts_when_cap_exceeded),
        ("per-tick trim drops dead transaction names",        test_per_tick_trim_drops_dead_transaction_names),
        ("HTML carries picker DOM + renderer symbols",        test_html_carries_picker_dom_and_renderer_symbols),
        ("renderer routes through _rtSelectSeriesList",       test_html_renderer_uses_per_name_series_list),
        ("HTML carries multi-line palette + legend",          test_html_carries_multi_line_palette_and_legend_dom),
        ("series-list ordering is sample-count desc",         test_select_series_list_returns_one_entry_per_transaction_when_all),
        ("renderer caps visible series at RT_MAX_VISIBLE_SERIES", test_html_renderer_caps_visible_series_for_readability),
        ("renderer blanks area fill in multi-line mode",      test_html_renderer_skips_area_fill_in_multi_mode),
    ]
    fails = 0
    for label, fn in tests:
        if not _run(label, fn):
            fails += 1
    if fails:
        print(f"\n  {fails} of {len(tests)} smoke tests FAILED.")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
