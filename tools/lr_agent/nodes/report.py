"""Node: report — generate the HTML report via analysisui.exe AND parse
its headline metrics into the agent state.

Stage 4 in the LR Runner does the heavy lifting (running analysisui +
locating the HTML + copying it to the canonical path AND parsing the
report for metrics). This node just calls it, forwards the metrics
into the agent state so the UI / verdict prompt can use them, and
builds a one-line headline message ("12 iters / 100% pass / avg 245ms")
so the user sees results inline without opening report.html.

Cancellation
------------
Like the execute and verdict nodes, this node accepts a
``cancel_flag`` (threading.Event) that the runner wires to the
``/agent/cancel`` button. We forward it straight into
``stage4_report.run`` — its run_blocking call polls the flag every
~250 ms and kills the running ``analysisui.exe`` if it fires.
Without this, ``/agent/cancel`` was silently ignored during the
report stage, parking the agent thread for up to 30 minutes.
"""

from __future__ import annotations

import threading

from tools.lr_runner import shared as lrr_shared
from tools.lr_runner.steps import stage4_report

from ..shared import mark_node


def _fmt_ms(sec) -> str:
    """0.345 → '345ms' / 2.5 → '2.5s'. Empty string for None so we can
    blank-out missing fields without polluting the headline."""
    if sec is None:
        return ""
    try:
        s = float(sec)
    except (TypeError, ValueError):
        return ""
    return f"{s*1000:.0f}ms" if s < 1 else f"{s:.2f}s"


def _build_headline(metrics: dict, fallback: str) -> str:
    """Compose a single-line summary the UI shows next to the Report
    row. Looks like: "12 iters · 11 pass / 1 fail · avg 245ms · max
    2.1s · 12.3 hits/s · HTTP 200×11, 500×1"."""
    if not isinstance(metrics, dict) or not metrics.get("ok"):
        return fallback
    t  = metrics.get("totals") or {}
    s  = metrics.get("summary") or {}
    bits: list[str] = []

    total = t.get("iterations_total") or 0
    if total:
        bits.append(f"{total} iters")
        passed = t.get("iterations_passed") or 0
        failed = t.get("iterations_failed") or 0
        stopped = t.get("iterations_stopped") or 0
        pf = f"{passed} pass / {failed} fail"
        if stopped:
            pf += f" / {stopped} stop"
        bits.append(pf)

    avg = _fmt_ms(t.get("avg_resp_time_sec"))
    if avg:
        bits.append(f"avg {avg}")
    mx = _fmt_ms(t.get("max_resp_time_sec"))
    if mx:
        bits.append(f"max {mx}")

    hps = s.get("avg_hits_per_sec")
    if hps:
        bits.append(f"{hps:.1f} hits/s")

    codes = metrics.get("http_codes") or {}
    if codes:
        # Show top 3 codes by count.
        top = sorted(codes.items(), key=lambda kv: -kv[1])[:3]
        bits.append("HTTP " + ", ".join(f"{c}×{n}" for c, n in top))

    return " · ".join(bits) if bits else fallback


def run(state: dict, *,
        cancel_flag: "threading.Event | None" = None) -> dict:
    # Pre-check: the runner sets this between nodes too, but checking
    # here gives a tighter "you cancelled" path that reports the
    # correct stage in the trace (instead of erroring out inside
    # analysisui startup).
    if cancel_flag is not None and cancel_flag.is_set():
        mark_node(state, "report", "cancelled",
                  "Cancelled before analysis started.")
        return {"_halt": True}

    mark_node(state, "report", "running", "Running analysisui.exe…")

    lrr_state = lrr_shared.load_state()
    result = stage4_report.run(lrr_state, cancel_flag=cancel_flag)
    lrr_shared.save_state(lrr_state)

    # User-driven cancel — mirror the runner-level status into our
    # node so the UI shows "cancelled" instead of "error" or
    # "running". Halts the graph; the verdict node won't run on a
    # cancelled report (verdict needs metrics, which we don't have).
    if result.get("cancelled"):
        mark_node(state, "report", "cancelled",
                  result.get("message", "Analysis cancelled."))
        return {"_halt": True}

    if not result.get("ok"):
        mark_node(state, "report", "error",
                  result.get("message", "report failed"))
        return {"_halt": True}

    r = lrr_state.get("report") or {}
    metrics = r.get("metrics") or result.get("metrics") or {}

    headline = _build_headline(
        metrics,
        fallback=result.get("message") or "Report generated.",
    )

    mark_node(state, "report", "ok", headline,
              html_path=r.get("html_path"),
              log_path=r.get("log_path"),
              elapsed_sec=r.get("elapsed_sec"),
              exit_code=r.get("exit_code"),
              metrics=metrics)
    return {}
