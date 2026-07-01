"""Time-series chart renderer for the headless report.

Why inline SVG (not PNG / canvas / a charting library)
-----------------------------------------------------
The headless report is a single self-contained HTML file the user
emails to managers / opens on machines without LoadRunner installed.
SVG inlines cleanly into HTML, scales without pixel artefacts, and
needs zero runtime JS — opening the file in any browser since 2010
just works. Building PNGs would require Pillow (one more dep, plus
a font file shipped in the bundle), and a JS chart lib would mean
external assets the recipient might not have.

Why we built our own renderer
-----------------------------
Same reasoning as the live RT chart in ``lr_runner.html``: we already
have all the maths (xOf, yOf, axis ticks) and the design tradeoffs
match this app's UX language (1.6 px stroke, dashed gridlines,
muted axis labels, blue steady-state band). Reusing that mental
model across "live during execution" and "static in the archived
report" lets a perf engineer learn one chart and read all of them.

Output contract
---------------
Each public ``render_*`` function returns a string of valid SVG
markup that the headless report renderer drops into the document.
The viewBox is always ``0 0 600 180`` so:
  * the chart fits naturally next to the transaction tables
  * the gallery extractor (result_parser.extract_chart_assets) picks
    up exactly one ``<svg>`` per chart with its own dimensions
  * print stylesheets see a consistent aspect ratio

Steady-state shading
--------------------
Every chart accepts ``window_meta`` (the dict returned in
``tx_stats['window']`` with ``ramp_up_sec`` / ``duration_sec`` /
``steady_start_sec`` / ``steady_end_sec``). When the configured
window overlaps the visible domain, we paint a translucent blue
band so a reader can SEE which slice of the timeline drove the
headline percentiles. Same colour as the live chart so a screenshot
of either reads identically.
"""

from __future__ import annotations

import html as _htmllib
from datetime import datetime, timezone
from typing import Optional


# ── Plot geometry ──────────────────────────────────────────────────────
# Same numbers as the live chart — kept in sync deliberately so the two
# chart types feel like siblings, not cousins.
_W, _H = 600, 180
_PAD_L, _PAD_R, _PAD_T, _PAD_B = 36, 8, 8, 22
_INNER_W = _W - _PAD_L - _PAD_R
_INNER_H = _H - _PAD_T - _PAD_B


# ── Helpers ────────────────────────────────────────────────────────────
def _iso_to_epoch(iso: str) -> Optional[float]:
    """Parse an ISO-8601 timestamp into epoch seconds; None on failure.

    The execution dict carries timestamps as ``datetime.isoformat()``
    output, which Python's ``fromisoformat`` round-trips natively.
    External callers (manual edits, future imports) might use the
    Z-suffix variant — handle that too.
    """
    if not iso or not isinstance(iso, str):
        return None
    s = iso.strip().rstrip("Z")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _nice_max(v: float) -> float:
    """Round ``v`` UP to a human-friendly axis ceiling.

    Plots that top out at 873.4 ms are harder to read than ones that
    top out at 1000 ms. Same heuristic as the live chart so every
    chart in the app uses the same mental model for "sensible
    upper bound".
    """
    if v <= 0:
        return 1.0
    if v <= 1:
        return 1.0
    if v <= 5:
        return 5.0
    if v <= 10:
        return 10.0
    # Above 10, pick the next power-of-10 multiple of {1, 2, 5}.
    import math
    exp  = math.floor(math.log10(v))
    base = 10 ** exp
    for mult in (1, 2, 5, 10):
        cap = mult * base
        if cap >= v:
            return float(cap)
    return float(10 * base)


def _format_short(v: float) -> str:
    """Compact axis labels: 1234 → "1.2k", 1_500_000 → "1.5M"."""
    if v >= 1_000_000:
        return f"{v/1_000_000:.1f}M".rstrip("0").rstrip(".") + "M".replace("MM", "M")
    if v >= 1_000:
        return f"{v/1_000:.1f}k".rstrip("0").rstrip(".") + "k".replace("kk", "k")
    if v >= 10:
        return f"{int(round(v))}"
    if v >= 1:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _esc(s: str) -> str:
    return _htmllib.escape(s or "", quote=True)


# ── Layer builders (shared by every chart) ────────────────────────────
def _x_of(t: float, t0: float, span: float) -> float:
    return _PAD_L + (_INNER_W * (t - t0) / max(1.0, span))


def _y_of(v: float, y_max: float) -> float:
    return _PAD_T + _INNER_H * (1 - (v / y_max if y_max > 0 else 0))


def _build_grid_and_axis(t0: float, t1: float,
                          y_max: float,
                          y_label: str) -> str:
    """Render the dashed gridlines + tick labels for one chart.

    5 horizontal gridlines (0, 25%, 50%, 75%, 100%) keep the chart
    readable without crowding. The bottom ticks show 0s, mid, end —
    enough for a perf engineer to map any peak back to a clock time.
    """
    parts: list[str] = []
    # Y gridlines
    for frac in (0, 0.25, 0.5, 0.75, 1.0):
        y = _PAD_T + _INNER_H * (1 - frac)
        parts.append(
            f'<line class="rt-grid-line" x1="{_PAD_L}" y1="{y:.1f}" '
            f'x2="{_PAD_L + _INNER_W}" y2="{y:.1f}"/>'
        )
        v = y_max * frac
        parts.append(
            f'<text class="rt-axis-text" x="{_PAD_L - 4}" y="{y + 3:.1f}" '
            f'text-anchor="end">{_esc(_format_short(v))}</text>'
        )
    # X axis: 0, mid, end (in seconds-into-run, not epoch)
    span = max(1.0, t1 - t0)
    for frac in (0, 0.5, 1.0):
        x = _PAD_L + _INNER_W * frac
        secs = span * frac
        parts.append(
            f'<text class="rt-axis-text" x="{x:.1f}" y="{_H - 6}" '
            f'text-anchor="middle">{_esc(_fmt_secs(secs))}</text>'
        )
    # Y-axis label
    parts.append(
        f'<text class="rt-axis-text rt-axis-y-label" '
        f'x="6" y="{_PAD_T + _INNER_H/2:.1f}" '
        f'transform="rotate(-90 6,{_PAD_T + _INNER_H/2:.1f})" '
        f'text-anchor="middle">{_esc(y_label)}</text>'
    )
    return "\n".join(parts)


def _fmt_secs(s: float) -> str:
    """0..60 → '12s', 60..3600 → '12m 5s', 3600+ → '1h 12m'."""
    s = max(0, int(s))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        m, sec = divmod(s, 60)
        return f"{m}m {sec:02d}s"
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    return f"{h}h {m:02d}m"


def _build_steady_band(window_meta: dict, run_start_epoch: float,
                        t0: float, t1: float) -> str:
    """Paint the steady-state shading rect + edge lines.

    Returns an empty string when the window doesn't apply (no
    ramp/duration configured, or the window doesn't overlap the
    visible chart). Caller can splice the result unconditionally.
    """
    if not isinstance(window_meta, dict):
        return ""
    ramp_up = float(window_meta.get("ramp_up_sec") or 0)
    duration = float(window_meta.get("duration_sec") or 0)
    if ramp_up <= 0 and duration <= 0:
        return ""
    if not run_start_epoch:
        return ""
    s_start = run_start_epoch + ramp_up
    s_end   = (run_start_epoch + ramp_up + duration) if duration > 0 else t1
    # Clamp to the visible domain.
    vs = max(t0, min(t1, s_start))
    ve = max(t0, min(t1, s_end))
    if ve <= vs:
        return ""
    span = max(1.0, t1 - t0)
    xs = _PAD_L + (_INNER_W * (vs - t0) / span)
    xe = _PAD_L + (_INNER_W * (ve - t0) / span)
    parts = [
        f'<rect class="rt-steady-band" x="{xs:.1f}" y="{_PAD_T}" '
        f'width="{xe - xs:.1f}" height="{_INNER_H}"/>',
    ]
    if t0 <= s_start <= t1:
        parts.append(
            f'<line class="rt-steady-edge" x1="{xs:.1f}" y1="{_PAD_T}" '
            f'x2="{xs:.1f}" y2="{_PAD_T + _INNER_H}"/>'
        )
    if t0 <= s_end <= t1:
        parts.append(
            f'<line class="rt-steady-edge" x1="{xe:.1f}" y1="{_PAD_T}" '
            f'x2="{xe:.1f}" y2="{_PAD_T + _INNER_H}"/>'
        )
    return "\n".join(parts)


_CHART_CSS = """\
<style>
  .rt-chart-wrap { margin: 14px 0 24px 0; }
  .rt-chart-wrap h3 { margin: 0 0 4px 0; font-size: 14px; font-weight: 600; }
  .rt-chart-wrap p.rt-chart-cap { margin: 0 0 6px 0; font-size: 12px;
                                    color: #6b7280; }
  .rt-chart {
    width: 100%; max-width: 720px; height: auto;
    background: #f8fafc; border: 1px solid #e5e7eb; border-radius: 6px;
    font-size: 10px; font-family: inherit;
  }
  .rt-chart .rt-grid-line { stroke: #cbd5e1; stroke-width: 1;
                             stroke-dasharray: 2 3; opacity: .6; }
  .rt-chart .rt-axis-text { fill: #64748b; font-size: 10px;
                             font-variant-numeric: tabular-nums; }
  .rt-chart .rt-axis-y-label { font-size: 10px; fill: #64748b;
                                font-weight: 500; }
  .rt-chart .rt-line { fill: none; stroke: #2563eb; stroke-width: 1.6;
                        stroke-linejoin: round; stroke-linecap: round; }
  .rt-chart .rt-area { fill: #2563eb; opacity: .12; }
  .rt-chart .rt-steady-band { fill: #2563eb; opacity: .07;
                                pointer-events: none; }
  .rt-chart .rt-steady-edge { stroke: #2563eb; stroke-width: 1;
                                stroke-dasharray: 3 3; opacity: .5; }
  .rt-chart .rt-empty { fill: #94a3b8; font-size: 12px; }
</style>
"""


def _build_chart_svg(*, title: str, caption: str,
                      points: list[tuple[float, float]],
                      y_max: float, y_label: str,
                      window_meta: dict,
                      run_start_epoch: float) -> str:
    """Compose one chart from a list of (epoch_t, value) points."""
    if not points:
        return f"""
<div class="rt-chart-wrap">
  <h3>{_esc(title)}</h3>
  {f'<p class="rt-chart-cap">{_esc(caption)}</p>' if caption else ''}
  <svg class="rt-chart" viewBox="0 0 {_W} {_H}" role="img"
       aria-label="{_esc(title)}">
    <text class="rt-empty" x="50%" y="50%" text-anchor="middle"
          dominant-baseline="middle">No data</text>
  </svg>
</div>
"""
    t0 = points[0][0]
    t1 = points[-1][0]
    span = max(1.0, t1 - t0)
    if y_max <= 0:
        y_max = _nice_max(max((p[1] for p in points), default=1))

    grid_axis = _build_grid_and_axis(t0, t1, y_max, y_label)
    band = _build_steady_band(window_meta, run_start_epoch, t0, t1)

    # Path: the single line + a translucent area fill underneath
    # so a small dataset still reads as a chart and not as a hairline.
    line_d = []
    area_d = []
    for i, (t, v) in enumerate(points):
        x = _x_of(t, t0, span)
        y = _y_of(v, y_max)
        cmd = "M" if i == 0 else "L"
        line_d.append(f"{cmd}{x:.1f},{y:.1f}")
        area_d.append(f"{cmd}{x:.1f},{y:.1f}")
    # Close the area path along the baseline.
    if area_d:
        bx_first = _x_of(t0, t0, span)
        bx_last  = _x_of(t1, t0, span)
        baseline = _PAD_T + _INNER_H
        area_d.append(f"L{bx_last:.1f},{baseline:.1f}")
        area_d.append(f"L{bx_first:.1f},{baseline:.1f}")
        area_d.append("Z")
    line_str = " ".join(line_d)
    area_str = " ".join(area_d)

    return f"""
<div class="rt-chart-wrap">
  <h3>{_esc(title)}</h3>
  {f'<p class="rt-chart-cap">{_esc(caption)}</p>' if caption else ''}
  <svg class="rt-chart" viewBox="0 0 {_W} {_H}" role="img"
       aria-label="{_esc(title)}" preserveAspectRatio="none">
    {grid_axis}
    {band}
    <path class="rt-area" d="{area_str}"/>
    <path class="rt-line" d="{line_str}"/>
  </svg>
</div>
"""


# ── Public chart builders ─────────────────────────────────────────────
def render_hits_per_sec(execution: dict, window_meta: dict) -> str:
    """Hits/sec line chart from ``execution.live_tx.rt_buckets``.

    Each bucket carries ``count`` (events ended this second), so the
    raw count IS the hits/sec value for that second. We don't smooth
    — a perf engineer reading the report wants to see real spikes.
    """
    live = (execution.get("live_tx") or {})
    buckets = live.get("rt_buckets") or []
    pts = [(float(b.get("t") or 0), float(b.get("count") or 0))
           for b in buckets if (b.get("t") is not None)]
    pts.sort(key=lambda p: p[0])
    y_max = _nice_max(max((p[1] for p in pts), default=1))
    started_iso = execution.get("started_at") or ""
    return _build_chart_svg(
        title="Hits per second",
        caption="Total transaction-end events per 1-second bucket. "
                "Steady-state band shaded; spikes outside the band "
                "are typically ramp-up/down artefacts.",
        points=pts, y_max=y_max, y_label="hits/s",
        window_meta=window_meta,
        run_start_epoch=_iso_to_epoch(started_iso) or 0,
    )


def render_avg_rt_over_time(execution: dict, window_meta: dict) -> str:
    """Average response time over the run (ms).

    Computed as ``sum_ms / count`` per bucket. Buckets with zero
    events are skipped — drawing them as 0 ms would imply ultra-fast
    responses during quiet seconds, which is misleading.
    """
    live = (execution.get("live_tx") or {})
    buckets = live.get("rt_buckets") or []
    pts: list[tuple[float, float]] = []
    for b in buckets:
        cnt = float(b.get("count") or 0)
        sum_ms = float(b.get("sum_ms") or 0)
        if cnt > 0:
            pts.append((float(b.get("t") or 0), sum_ms / cnt))
    pts.sort(key=lambda p: p[0])
    y_max = _nice_max(max((p[1] for p in pts), default=1))
    started_iso = execution.get("started_at") or ""
    return _build_chart_svg(
        title="Average response time",
        caption="Mean transaction-end duration per second (ms). "
                "Steady-state band shows the SLA-relevant slice.",
        points=pts, y_max=y_max, y_label="ms",
        window_meta=window_meta,
        run_start_epoch=_iso_to_epoch(started_iso) or 0,
    )


def render_active_vusers(execution: dict, window_meta: dict) -> str:
    """Active vusers over time, computed from per-vuser timestamps.

    For each second in the run, counts vusers whose
    ``[started_at, ended_at]`` interval covers that second. Hand-
    rolled rather than off ``live_tx`` because live_tx counts
    ENDED events, not concurrent vusers.

    Sampling at 1-second resolution to keep parity with hits/sec
    (so the two charts line up vertically when stacked).
    """
    started_iso = execution.get("started_at") or ""
    ended_iso   = execution.get("ended_at")   or ""
    run_start   = _iso_to_epoch(started_iso)
    run_end     = _iso_to_epoch(ended_iso)
    vusers = execution.get("vusers") or []
    if not run_start or not vusers:
        return _build_chart_svg(
            title="Active vusers", caption="",
            points=[], y_max=1, y_label="vusers",
            window_meta=window_meta, run_start_epoch=run_start or 0,
        )
    # Convert vuser timestamps to epoch once.
    intervals: list[tuple[float, float]] = []
    for v in vusers:
        s = _iso_to_epoch(v.get("started_at") or "")
        e = _iso_to_epoch(v.get("ended_at")   or "") or run_end or run_start
        if s and e and e >= s:
            intervals.append((s, e))
    if not intervals:
        return _build_chart_svg(
            title="Active vusers", caption="",
            points=[], y_max=1, y_label="vusers",
            window_meta=window_meta, run_start_epoch=run_start or 0,
        )
    # Compute the run domain.
    earliest = min(s for s, _ in intervals)
    latest   = run_end or max(e for _, e in intervals)
    # Safety cap on bucket count — at 24h max wall-clock, that's
    # 86 400 buckets. Cap to ~300 so the SVG path stays light.
    domain = max(1.0, latest - earliest)
    bucket_sec = max(1.0, domain / 300.0)
    # Sweep-line: instead of O(N*B) (vusers x buckets) do O(N + B).
    deltas: dict[int, int] = {}
    for s, e in intervals:
        # Bucket each vuser's start/end. +1 at bucket(s), -1 at bucket(e+1).
        start_bk = int((s - earliest) / bucket_sec)
        end_bk   = int((e - earliest) / bucket_sec) + 1
        deltas[start_bk] = deltas.get(start_bk, 0) + 1
        deltas[end_bk]   = deltas.get(end_bk,   0) - 1
    n_buckets = int(domain / bucket_sec) + 1
    pts: list[tuple[float, float]] = []
    active = 0
    for bk in range(n_buckets):
        active += deltas.get(bk, 0)
        t = earliest + bk * bucket_sec
        pts.append((t, float(max(0, active))))
    y_max = _nice_max(max((p[1] for p in pts), default=1))
    return _build_chart_svg(
        title="Active vusers",
        caption="Concurrent vusers per second. Ramp-up / ramp-down "
                "show as the rising and falling shoulders flanking "
                "the peak-load steady-state band.",
        points=pts, y_max=y_max, y_label="vusers",
        window_meta=window_meta,
        run_start_epoch=run_start,
    )


def render_all_charts(execution: dict, window_meta: dict) -> str:
    """Concatenate every time-series chart into one HTML chunk.

    Order is intentional: vusers first (sets the load context), then
    hits/sec (system throughput), then avg RT (system response).
    A perf engineer reading top-to-bottom gets "what we drove → what
    happened" without scrolling back.
    """
    return (
        _CHART_CSS
        + render_active_vusers(execution, window_meta)
        + render_hits_per_sec(execution, window_meta)
        + render_avg_rt_over_time(execution, window_meta)
    )
