"""Stage 4 — produce an HTML report from the load-test results.

Two paths, picked from ``state['execution']['mode']``:

  1. **Headless mode (default)** — Stage 3 wrote per-vuser mdrv logs
     and a ``summary.json``. We parse the logs for transactions and
     errors, then render a self-contained HTML report. No
     analysisui.exe required.
  2. **Wlrun mode (opt-in)** — Stage 3 produced a ``.lrr`` file.
     Invoke ``analysisui.exe`` against it to generate the standard
     LR HTML report.

Both paths write to the same canonical location
(``LR_RUNNER_REPORT_HTML``) so the UI iframe and downstream
parsers work uniformly."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import threading
import time
from typing import Optional

from ..chart_render import render_all_charts
from ..lr_proc import run_blocking
from ..result_parser import parse_report_html
from ..shared import (
    LR_RUNNER_REPORT_HTML,
    LR_RUNNER_REPORT_LOG_DIR,
    ensure_lr_runner_dirs,
    history_save,
    mark_stage,
    now_iso,
)


# ── Cooperative-cancel registry ────────────────────────────────────────
#
# Two callers need to be able to abort an in-flight analysis:
#
#   * the LR Agent (via the agent's ``cancel_flag``, which the
#     report node forwards through to :func:`run`), and
#   * a direct HTTP click on the LR Runner page's "Stop analysis"
#     button (no agent involved).
#
# Rather than thread a ``cancel_flag`` through every code path that
# might want to cancel us, we publish ONE shared :class:`threading.Event`
# at module scope while a run is in flight. ``run()`` swaps in a fresh
# event each time it starts, exposes it here for HTTP-driven
# ``cancel()`` to ``set()``, and clears it in a ``finally`` block when
# the run returns. The agent's cancel_flag (when supplied) is mirrored
# onto this event by a tiny watcher thread spawned in ``run()`` —
# that's the single bridge between the two cancel sources.
_active_cancel: Optional[threading.Event] = None
_active_lock   = threading.Lock()
# Pid of the running ``analysisui.exe`` (or whatever Stage 4 child we
# spawned). Published the moment :func:`run_blocking` hands it back.
# Read-only telemetry — actual termination goes through the cancel
# flag, not by killing this pid directly. (Kept for diagnostics: a
# user reporting "analysisui never died" can be told what pid we
# tried to wait on.)
_active_pid: Optional[int] = None


def cancel(state: dict) -> dict:
    """Ask the in-flight Stage 4 (analysisui.exe) to stop.

    Idempotent: setting the flag a second time is a no-op. Returns
    immediately — the actual kill happens inside :func:`run_blocking`'s
    poll loop next time it wakes up (≤ 250 ms). The caller should
    poll ``state['stages']['report']`` for the final ``cancelled``
    status rather than trying to synchronise on the kill.

    Marks the report stage ``cancelled`` here too so the UI's banner
    flips immediately even before the child process has actually
    been reaped — critical UX, otherwise the user clicks Stop and
    the page sits on "Running analysisui.exe…" for another second
    or two while waiting for the poll to surface the new state.
    """
    with _active_lock:
        evt = _active_cancel
        pid = _active_pid
    if evt is None:
        # Nothing in flight. Be friendly to the UI — return ok=True
        # so a stale "Stop" click doesn't render as an error.
        return {"ok": True, "in_flight": False,
                "message": "No analysis in flight."}
    evt.set()
    # Optimistic UI hint; run() will overwrite this with the final
    # status once the child is reaped.
    mark_stage(state, "report", "cancelled",
               "Analysis cancelled by user — winding down…")
    return {"ok": True, "in_flight": True, "pid": pid,
            "message": "Cancel requested. Analysis will stop shortly."}


# Analyses can be slow on big runs — 30 minutes covers typical
# overnight test reports. Anything bigger and the user should be using
# command-line analysisui directly with a custom session file.
REPORT_TIMEOUT_SEC = 30 * 60

# Templates analysisui ships with. We default to PerformanceSummary
# (the broadest single-page report); future work can let the user
# pick from a dropdown.
DEFAULT_TEMPLATE = "PerformanceSummary"


def _find_html_in(out_dir: str) -> Optional[str]:
    """Walk ``out_dir`` for the produced HTML. analysisui's output
    layout varies — some versions write ``<template>.html`` at the
    root, some write a per-run folder with ``index.html`` inside it.
    Take the FIRST .html we find walking depth-first (older versions
    put the canonical report at the root)."""
    if not os.path.isdir(out_dir):
        return None
    # Prefer a top-level .html match over a nested one.
    direct = [f for f in os.listdir(out_dir)
              if f.lower().endswith(".html")]
    if direct:
        return os.path.join(out_dir, sorted(direct)[0])
    for root, _dirs, files in os.walk(out_dir):
        htmls = [f for f in files if f.lower().endswith(".html")]
        if htmls:
            return os.path.join(root, sorted(htmls)[0])
    return None


# ── Headless report (parses mdrv logs, builds self-contained HTML) ─────

# Transactions land in drv.log / output.txt (NOT stdout) with two
# shapes depending on the LR / VuGen build:
#
#   1) Modern (LR 12+ through 2025):
#        Notify: Transaction "name" ended with a "Pass" status
#        (Duration: 1.234 Wasted Time: 0.005). [MsgId: MMSG-16871]
#
#   2) Older / Web Tour-style:
#        Notify: Transaction "name" ended with "Pass" status
#        (Duration: 1.234).
#
# The article ``a`` between ``ended with`` and the opening quote is
# the difference — the older regex assumed shape (2) and silently
# skipped every transaction in modern logs. The fix is to make the
# ``a`` optional via a non-capturing group; both formats now match.
#
# Why this matters: when this regex doesn't match, ``tx_stats``
# stays empty, the report renders ``No transactions found in vuser
# logs.``, and the LLM verdict prompt has nothing to score against.
# We had a real run where the script emitted 11 transactions per
# Vuser × 5 Vusers = 55 transaction events, and the report still
# said ``0 unique transactions``. Pin the fixed shape so a future
# regex tweak can't regress the same way silently.
# Pull the integer step index out of a recorder-generated transaction
# name like ``T7_click_Login`` → 7. Used by ``_tx_sort_key`` below to
# keep the report rows in the user's actual click order rather than
# in lexicographic ``T0, T10, T11, ..., T1, T2, T3`` order.
_RE_TX_INDEX = re.compile(r'^T(\d+)[_\W]')


def _tx_sort_key(name_rec):
    """Sort transactions in the user-visible order: ``T_base_nav``
    first (the implicit base-URL navigation), then ``T0_..., T1_...,
    T2_..., T13_...`` in numeric order, then any non-``T<N>_`` names
    alphabetically at the end.

    The two-tuple ``(bucket, idx, name)`` puts everything in the
    intuitive order without needing two passes over the dict."""
    name, _ = name_rec
    if name == "T_base_nav":
        return (0, -1, name)         # always first — implicit page-load
    m = _RE_TX_INDEX.match(name)
    if m:
        return (0, int(m.group(1)), name)
    return (1, 0, name)               # custom / legacy names → alpha tail


_RE_TX_END = re.compile(
    r'Transaction\s+"(?P<name>[^"]+)"\s+ended\s+with\s+(?:a\s+)?'
    r'"(?P<status>Pass|Fail|Stop)"\s+status'
    r'.*?Duration:\s+(?P<duration>[\d.]+)',
    re.IGNORECASE,
)

# LR errors come in two flavours and we have to recognise both:
#   1. The "dash-code" form:  ``Action.c(42): Error -27728: ...``
#   2. The LR MsgId form:     ``... [MsgId: MERR-19890]``
# The user's silent-crash bug surfaced because we only had (1). The
# real error
#   ``Action.c(16): Error: C interpreter run time error: ... [MsgId: MERR-19890]``
# never matched our regex, so mdrv's exit_code=0 went unchallenged.
_RE_ERROR_LINE_DASHCODE = re.compile(
    r"Error\s+-(?P<code>\d+):\s+(?P<text>.+)",
    re.IGNORECASE,
)
_RE_ERROR_LINE_MERR = re.compile(
    r"(?P<text>.*?Error[^[]+)\[MsgId:\s+M(?:ERR|WAR|TRC)-(?P<code>\d+)\]",
    re.IGNORECASE,
)
# Free-form patterns that ALWAYS indicate a script-level failure even
# when no MsgId is on the line (some older LR builds drop it).
_RE_FREEFORM_FAIL = re.compile(
    r"(?:Unresolved\s+symbol|C\s+interpreter\s+run\s+time\s+error"
    r"|FATAL|fatal\s+error|License.*(?:failed|missing|invalid))",
    re.IGNORECASE,
)

# mdrv writes the same content under different filenames depending on
# the LR version. We use TWO different priority lists for the two parse
# paths because they have different correctness requirements:
#
#  * Transactions  — must NOT double-count. ``drv.log`` and ``output.txt``
#    are byte-identical mirrors on every LR build we've seen (LR 12 →
#    2025); concatenating both gives 2× the real transaction count.
#    We pick the FIRST file in ``_TX_LOG_FILENAMES`` that exists and
#    parse only that one, matching ``stage3_execute._live_tx_log_path``
#    so the live monitor and the final report agree on the numbers.
#
#  * Errors        — must catch every distinct failure. Some LR builds
#    route licence/init errors only to ``mdrv.stdout.log`` and never to
#    ``drv.log``; some route C-interpreter crashes to ``drv.log`` and
#    nothing to stdout. We scan ALL files and dedupe by ``(code, text)``
#    so each unique error surfaces exactly once even if it appears in
#    multiple files.
#
# Ordering: drv.log first because it's the canonical transaction log;
# output.txt second so an LR build that drops drv.log still works.
_TX_LOG_FILENAMES = (
    "drv.log",            # canonical — has every transaction event
    "output.txt",         # mirror of drv.log on some LR versions
    "mdrv.stdout.log",    # last-resort fallback (rare — modern mdrv routes tx to drv.log)
    "mdrv.log",           # alternate name on older LR
)
_ALL_LOG_FILENAMES = (
    "mdrv.stdout.log",   # our captured stdout (header + driver stack on crash)
    "drv.log",           # primary driver log — transactions + errors land here
    "output.txt",        # mirror of drv.log on some LR versions
    "mdrv.log",          # alternate name on older LR
    "vugen.log",         # rare; some LR builds
)
# Back-compat alias so any external import keeps working.
_LOG_FILENAMES = _ALL_LOG_FILENAMES


def _pick_tx_source(vuser_out_dir: str,
                    primary_log_path: str = "") -> str:
    """Return the SINGLE canonical log file for transaction parsing.

    Walks ``_TX_LOG_FILENAMES`` in order and returns the first existing
    file. Falls back to ``primary_log_path`` if nothing is found in the
    out-dir. Returns ``""`` if no log exists yet (new run, vuser hasn't
    produced output)."""
    if vuser_out_dir and os.path.isdir(vuser_out_dir):
        for name in _TX_LOG_FILENAMES:
            p = os.path.join(vuser_out_dir, name)
            if os.path.isfile(p):
                return p
    if primary_log_path and os.path.isfile(primary_log_path):
        return primary_log_path
    return ""


def _collect_vuser_log_text(vuser_out_dir: str,
                           primary_log_path: str = "") -> str:
    """Stitch together all mdrv log files for one vuser for ERROR parsing.

    NOTE: Do NOT use this for transactions — see ``_pick_tx_source``.
    drv.log and output.txt are byte-mirrors on every LR build, so
    concatenating both double-counts every transaction event.

    Returns a single string. We dedupe by absolute file path (not by
    content) because line-order within each file matters for error
    context. Final dedupe is done by the caller via the
    ``(code, text[:120])`` key."""
    chunks: list[str] = []
    seen: set[str] = set()
    candidates: list[str] = []
    if primary_log_path:
        candidates.append(primary_log_path)
    if vuser_out_dir and os.path.isdir(vuser_out_dir):
        for name in _ALL_LOG_FILENAMES:
            candidates.append(os.path.join(vuser_out_dir, name))
    for p in candidates:
        norm = os.path.normcase(os.path.abspath(p)) if p else ""
        if not norm or norm in seen:
            continue
        seen.add(norm)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                chunks.append(fh.read())
        except OSError:
            pass
    return "\n".join(chunks)


# How many log lines back to scan when binding an error to a Fail
# transaction-end event. mdrv typically emits the error and the
# "Transaction ended with Fail" within a handful of lines of each
# other (the script-level handler sees the error, calls
# lr_end_transaction, mdrv prints both). 50 lines is generous enough
# to cover verbose scripts (param-substitution dumps, request bodies)
# and still tight enough that we don't accidentally attribute an
# unrelated earlier error to a later failed transaction.
_TX_ERROR_PROXIMITY_LINES = 50


def _try_parse_error(line: str):
    """Return ``(code, text)`` if ``line`` is an error line we care
    about, else ``None``. Mirrors the same three regex paths used in
    Pass 2's error scan so binding stays consistent with the
    errors-by-code table."""
    e = _RE_ERROR_LINE_DASHCODE.search(line)
    if e:
        return (e.group("code"), e.group("text").strip()[:240])
    e = _RE_ERROR_LINE_MERR.search(line)
    if e:
        return (e.group("code"), e.group("text").strip()[:240])
    if _RE_FREEFORM_FAIL.search(line):
        return ("", line.strip()[:240])
    return None


def _parse_vuser_log(log_path: str, *, out_dir: str = "") -> dict:
    """Return per-vuser transaction stats + errors.

    Two-pass design (intentional — see ``_pick_tx_source`` and
    ``_collect_vuser_log_text`` for why these are different priority
    lists):

      Pass 1 — Transactions: parse the SINGLE canonical drv.log (or
      first available file in ``_TX_LOG_FILENAMES``). Concatenating
      drv.log + output.txt would double-count every transaction
      because LR mirrors them byte-for-byte.

      Pass 2 — Errors: scan ALL log files (mdrv.stdout.log catches
      licence/init errors that drv.log never sees), de-duped by
      ``(code, text[:120])`` so each unique failure surfaces once.

    Shape::

        {
            "transactions": {tx_name: {"pass": n, "fail": n,
                                       "durations": [..],
                                       "statuses": ["pass"|"fail", ..],
                                       "ordinals":  [int, ..],
                                       "fail_reasons": [(code,text),..]}, ...},
            "errors":       [(code, text), ...],
            "total_events": N,    # total transaction-end events parsed
        }

    ``statuses`` is parallel to ``durations`` and ``ordinals`` so a
    consumer can filter pass-only durations (Tier 1.1: percentiles
    must NOT include failed-transaction durations) and assign each
    event an approximate run-relative timestamp via its position in
    the per-vuser stream (Tier 1.1: steady-state windowing).
    ``ordinals`` is the 0-based index of this specific event within
    the **whole vuser log** (across all transaction names) — needed
    so the aggregator can interpolate event-times against the
    vuser's lifetime.

    Tier 1.3: ``fail_reasons`` is the list of ``(code, text)`` pairs
    captured for this transaction's failed events. Each Fail event
    contributes one entry, picked by scanning the prior
    ``_TX_ERROR_PROXIMITY_LINES`` lines of the same canonical log
    for the most recent error line. Pass events contribute nothing.
    Empty list means either the transaction never failed or the
    error happened in a different log file (caught by Pass 2).
    """
    out: dict = {"transactions": {}, "errors": [], "total_events": 0}
    if not out_dir and log_path:
        out_dir = os.path.dirname(log_path)

    # ── Pass 1: transactions from one canonical file ─────────────────
    # Single linear scan that builds two parallel structures:
    #   * recent_errors[]: a sliding window of recent (code, text)
    #     pairs, used to bind error reasons to the next Fail tx-end.
    #     Bounded to PROXIMITY_LINES so memory stays flat regardless
    #     of run length.
    #   * tx events as before (durations / statuses / ordinals).
    tx_source = _pick_tx_source(out_dir, log_path)
    if tx_source:
        try:
            with open(tx_source, "r", encoding="utf-8",
                      errors="replace") as fh:
                tx_text = fh.read()
        except OSError:
            tx_text = ""
        ordinal = 0
        # ``recent_errors`` is a list of ``(line_no, code, text)``.
        # We trim on **line distance** (current_line - earliest <=
        # PROXIMITY) rather than on buffer length, so an isolated
        # error followed by a long stretch of unrelated Notify
        # lines does NOT later bind to a Fail far away. Smoke
        # ``test_distant_error_not_bound`` pins this.
        recent_errors: list[tuple[int, str, str]] = []

        def _trim(line_no: int) -> None:
            """Drop entries older than PROXIMITY_LINES from the head
            of ``recent_errors`` so binding is bounded by file-line
            distance, not by error count."""
            while recent_errors and \
                    (line_no - recent_errors[0][0]) > _TX_ERROR_PROXIMITY_LINES:
                recent_errors.pop(0)

        line_no = 0
        for raw in tx_text.splitlines():
            line_no += 1
            line = raw.rstrip()

            err = _try_parse_error(line)
            if err is not None:
                recent_errors.append((line_no, err[0], err[1]))
                _trim(line_no)
                # Errors and tx-end can't be on the same line, so
                # we can short-circuit the rest of the line.
                continue

            m = _RE_TX_END.search(line)
            if not m:
                continue
            # Trim before reading the buffer — covers the "single
            # ancient error + lots of filler lines + Fail" case.
            _trim(line_no)
            name = m.group("name")
            status = m.group("status").lower()
            try:
                duration = float(m.group("duration"))
            except ValueError:
                duration = 0.0
            rec = out["transactions"].setdefault(
                name, {"pass": 0, "fail": 0, "durations": [],
                       "statuses": [], "ordinals": [],
                       "fail_reasons": []})
            if status == "pass":
                rec["pass"] += 1
                # Pass clears the recent-error buffer too: a Fail
                # AFTER a Pass shouldn't inherit a reason from
                # before the Pass.
                recent_errors = []
            else:
                rec["fail"] += 1
                if recent_errors:
                    _, code, text = recent_errors[-1]
                    rec["fail_reasons"].append((code, text))
                    # Don't reuse the same error for the next Fail.
                    recent_errors = []
            rec["durations"].append(duration)
            rec["statuses"].append("pass" if status == "pass" else "fail")
            rec["ordinals"].append(ordinal)
            ordinal += 1
        out["total_events"] = ordinal

    # ── Pass 2: errors from every log file, deduped ──────────────────
    err_text = _collect_vuser_log_text(out_dir, log_path)
    if not err_text:
        return out

    raw_errors: list[tuple[str, str]] = []
    for raw in err_text.splitlines():
        line = raw.rstrip()

        # Dash-code: "Action.c(42): Error -27728: Step download timeout..."
        e = _RE_ERROR_LINE_DASHCODE.search(line)
        if e:
            raw_errors.append((e.group("code"), e.group("text").strip()[:240]))
            continue

        # MsgId form: "... Error ... [MsgId: MERR-19890]"
        e = _RE_ERROR_LINE_MERR.search(line)
        if e:
            raw_errors.append((e.group("code"),
                              e.group("text").strip()[:240]))
            continue

        # Free-form fatal markers ("Unresolved symbol", "C interpreter
        # run time error", "FATAL", license failures). These don't
        # carry an LR error code so we record code="" and surface the
        # offending line verbatim.
        if _RE_FREEFORM_FAIL.search(line):
            raw_errors.append(("", line.strip()[:240]))

    # De-dupe and cap.
    seen_err: set[tuple[str, str]] = set()
    for code, text in raw_errors:
        key = (code, text[:120])
        if key in seen_err:
            continue
        seen_err.add(key)
        out["errors"].append((code, text))
    return out


# ── Tier 1.1: per-transaction stat helpers ────────────────────────────
#
# All four stats below intentionally use **pass-only durations** for
# the response-time percentiles (avg / min / max / p50 / p90 / p95 /
# p99 / stddev). Industry practice (LR Analysis, Neoload, Gatling) is
# to report response times for SUCCESSFUL transactions only — failed
# transactions terminate at unpredictable points (timeouts, partial
# downloads, abort-on-content-check) and their "duration" is not a
# real RT. Mixing them in flatters or distorts the percentile curve.
# The Pass/Fail counts and Fail % live in separate columns and are
# always computed from the full set, so failure information isn't
# lost — it's just kept off the RT axis.
#
# Failed-only fallback: if a transaction has zero passes (every event
# failed), we fall back to all-event durations so the row still shows
# *something*, but we flag it via ``stats_basis = "all"`` so the
# renderer can mark it (the perf engineer should treat the percentiles
# as diagnostic, not as SLA-grade).

def _percentile(sorted_vals: list[float], q: float) -> float:
    """Floor-index percentile, kept consistent with the existing
    renderer. ``q`` is in [0, 1]. Empty input → 0.0."""
    if not sorted_vals:
        return 0.0
    n = len(sorted_vals)
    return sorted_vals[min(n - 1, int(n * q))]


def _stddev(durs: list[float], avg: float) -> float:
    """Sample standard deviation. Returns 0.0 for n < 2 (population
    of one — no spread defined). Uses ``n - 1`` denominator to match
    LR Analysis' "Standard Deviation" column."""
    n = len(durs)
    if n < 2:
        return 0.0
    var = sum((x - avg) ** 2 for x in durs) / (n - 1)
    return var ** 0.5


def _compute_tx_stat_block(durations_all: list[float],
                           durations_pass: list[float],
                           pass_count: int,
                           fail_count: int) -> dict:
    """Build the stat dict for one transaction across one event window
    (steady-state OR full-run). Percentiles use pass-only durations.

    ``stats_basis`` documents which set drove the percentiles so a
    downstream consumer (UI badge, verdict prompt) can flag rows where
    every event failed and the percentiles came from failures."""
    count = pass_count + fail_count
    fail_pct = (fail_count / count * 100.0) if count else 0.0

    # Choose the source for response-time stats. Prefer pass-only;
    # fall back to all-events only when the transaction has zero
    # passes (still useful as diagnostic).
    if durations_pass:
        durs = durations_pass
        basis = "pass"
    elif durations_all:
        durs = durations_all
        basis = "all"      # diagnostic only — every event failed
    else:
        durs = []
        basis = "none"

    if durs:
        srt = sorted(durs)
        n = len(srt)
        avg = sum(srt) / n
        mn  = srt[0]
        mx  = srt[-1]
        p50 = _percentile(srt, 0.50)
        p90 = _percentile(srt, 0.90)
        p95 = _percentile(srt, 0.95)
        p99 = _percentile(srt, 0.99)
        sd  = _stddev(srt, avg)
    else:
        avg = mn = mx = p50 = p90 = p95 = p99 = sd = 0.0

    return {
        "count":     count,
        "pass":      pass_count,
        "fail":      fail_count,
        "fail_pct":  round(fail_pct, 2),
        "avg_sec":   round(avg, 4),
        "min_sec":   round(mn, 4),
        "max_sec":   round(mx, 4),
        "p50_sec":   round(p50, 4),
        "p90_sec":   round(p90, 4),
        "p95_sec":   round(p95, 4),
        "p99_sec":   round(p99, 4),
        "stddev_sec": round(sd, 4),
        "stats_basis": basis,
    }


def _vuser_event_run_offset(v: dict, ordinal: int, total_events: int,
                            run_started_iso: str) -> float:
    """Return the approximate run-relative second when the vuser's
    ``ordinal``-th transaction event completed.

    mdrv ``drv.log`` lines do not carry wall-clock timestamps (only
    ``Action.c(N): Notify: ...``), so we cannot read event times
    from the log. Instead we use the same uniform-distribution
    approximation as the live-TPS path in stage3_execute: the
    vuser ran for ``[vuser.started_at, vuser.ended_at]``, produced
    ``total_events`` events in that window, and the kth event ended
    approximately at the (k+0.5)/N fraction of that span.

    Subtracting ``run_started_iso`` converts that wall-clock time
    into a run-relative offset — which is what we need to compare
    against ``ramp_up_sec`` for steady-state windowing.

    Edge cases:
      * Missing/bad timestamps → return 0.0 (treats every event as
        ramp-up, conservative).
      * ``total_events == 0`` → unreachable here (caller filters).
      * ``vuser.ended_at`` missing (vuser still running on report
        time) → use ``now`` so the in-flight tail still gets a
        plausible offset.
    """
    if not run_started_iso or total_events <= 0:
        return 0.0
    try:
        from datetime import datetime, timezone
        run_t = datetime.fromisoformat(run_started_iso)
        v_start = v.get("started_at") or run_started_iso
        v_end   = v.get("ended_at")   or ""
        v_t0 = datetime.fromisoformat(v_start)
        if v_end:
            v_t1 = datetime.fromisoformat(v_end)
        else:
            v_t1 = datetime.now(run_t.tzinfo or timezone.utc)
        span = max((v_t1 - v_t0).total_seconds(), 0.0)
        # Centre of the (ordinal)th slice across N slices.
        within_v = span * (ordinal + 0.5) / total_events
        v_offset_in_run = (v_t0 - run_t).total_seconds()
        return max(v_offset_in_run + within_v, 0.0)
    except Exception:
        return 0.0


def _aggregate_vuser_stats(execution: dict,
                           vusers_filter: Optional[list[dict]] = None,
                           scenario: Optional[dict] = None) -> dict:
    """Walk every vuser log and roll the per-vuser stats into a
    per-transaction summary across the whole run.

    ``vusers_filter`` (Checkpoint B) lets the caller scope the
    aggregation to a subset of vusers — used by the per-group
    report path to compute one transactions table per script
    without re-implementing all the windowing / SLA / fail-reason
    logic. ``None`` (default) aggregates every vuser in
    ``execution['vusers']`` exactly as before — pinning byte-identical
    output for the single-script path.

    Tier 1.1 changes:

    * Each vuser's events are split into **ramp** vs **steady-state**
      buckets using ``ramp_up_sec`` and the per-vuser
      started_at/ended_at timestamps. Steady-state stats are the
      *primary* numbers a perf engineer should use for SLA
      acceptance — they exclude cold-start and partial-concurrency
      samples.
    * Percentiles are **pass-only** (failed transaction "durations"
      are unreliable RT signals — see ``_compute_tx_stat_block``).
    * Adds **p99** and **stddev** to every transaction row.
    * Returns BOTH ``transactions`` (steady-state — the headline
      table) and ``transactions_full_run`` (everything, for the
      "include warm-up" toggle and Wlrun parity).

    Peak-load filter (Tier 1.1.1)
    -----------------------------
    The original "steady-state" window only excluded ramp-up. That's
    too generous: during ramp-DOWN the system is also under
    partial-concurrency load (some vusers have already exited, the
    remaining ones see a less-loaded backend), so RT percentiles
    drift downward and flatter the verdict. We now filter on:

        ramp_up_sec <= offset < ramp_up_sec + duration_sec

    i.e. only the configured "Steady state" duration counts toward
    the headline numbers — cold-start AND cool-down are excluded.
    Edge cases:
      * ``duration_sec == 0`` (iteration-bounded test) → we keep the
        original "everything after ramp-up is steady" behaviour
        because there's no meaningful ramp-down boundary.
      * ``ramp_up == ramp_down == 0`` → both windows are identical
        and the renderer collapses to a single table.
    """
    ramp_up_sec     = float(execution.get("ramp_up_sec") or 0)
    duration_sec    = float(execution.get("duration_sec") or 0)
    run_started_iso = execution.get("started_at") or ""
    # When duration_sec == 0 the test is iteration-bounded — there's
    # no meaningful ramp-DOWN cut-off, so we treat "everything after
    # ramp-up" as steady (legacy behaviour). When duration_sec > 0
    # we cut at ramp_up + duration so ramp-down events are excluded.
    steady_end_sec = (ramp_up_sec + duration_sec) if duration_sec > 0 else float("inf")

    # Per-transaction event lists, separately for the steady-state
    # window and the full run. Each value is:
    #   {"pass": int, "fail": int,
    #    "durations": [..], "durations_pass": [..]}
    steady_agg: dict[str, dict] = {}
    full_agg:   dict[str, dict] = {}

    # Tier 1.3: per-tx fail-reason histograms (full-run scope) —
    # ``{tx_name: {(code, text): count}}``. Used downstream to pick
    # a "top_error" string for each row in the table and to surface
    # the single most-helpful triage hint at a glance.
    fail_reasons_by_tx: dict[str, dict[tuple[str, str], int]] = {}

    # Tier 1.3: error-code → message-text histograms. The old shape
    # kept only counts; a perf engineer staring at "code -27728: 142"
    # has no idea what -27728 is. The new shape captures the
    # most-common message text variants per code so the table can
    # show "code: count, top: <text>".
    error_text_by_code: dict[str, dict[str, int]] = {}
    error_counts: dict[str, int] = {}

    total_passed_full = total_failed_full = 0
    total_passed_steady = total_failed_steady = 0

    def _bump(agg: dict, name: str, dur: float, status: str) -> None:
        rec = agg.setdefault(name, {
            "pass": 0, "fail": 0,
            "durations": [], "durations_pass": [],
        })
        rec["durations"].append(dur)
        if status == "pass":
            rec["pass"] += 1
            rec["durations_pass"].append(dur)
        else:
            rec["fail"] += 1

    # vusers_filter is the per-group slice when the caller wants a
    # group-scoped aggregation. Default to the full execution list.
    vusers_iter = (vusers_filter
                   if vusers_filter is not None
                   else execution.get("vusers") or [])
    for v in vusers_iter:
        per = _parse_vuser_log(v.get("log_path") or "",
                              out_dir=v.get("out_dir") or "")
        total_events = int(per.get("total_events") or 0)
        for name, rec in per["transactions"].items():
            durations = rec.get("durations") or []
            statuses  = rec.get("statuses")  or []
            ordinals  = rec.get("ordinals")  or []
            for i, dur in enumerate(durations):
                status = statuses[i] if i < len(statuses) else "pass"
                ord_   = ordinals[i] if i < len(ordinals) else i
                # Always count toward the full-run aggregate.
                _bump(full_agg, name, dur, status)
                if status == "pass":
                    total_passed_full += 1
                else:
                    total_failed_full += 1
                # Peak-load filter: only events that completed inside
                # the configured steady-state window. Excludes both
                # ramp-up (cold-start, partial concurrency) and
                # ramp-down (cool-down, partial concurrency the OTHER
                # direction). When duration_sec == 0 the upper bound
                # is +inf (iteration-bounded run; no ramp-down to cut).
                offset = _vuser_event_run_offset(
                    v, ord_, total_events, run_started_iso)
                if ramp_up_sec <= offset < steady_end_sec:
                    _bump(steady_agg, name, dur, status)
                    if status == "pass":
                        total_passed_steady += 1
                    else:
                        total_failed_steady += 1
            # Per-transaction fail-reason histogram. Indexed by the
            # transaction NAME (across both windows) — the "what's
            # the most common reason this transaction is failing"
            # question is interesting regardless of whether the
            # failure happened during ramp-up or steady state.
            for code, text in (rec.get("fail_reasons") or []):
                key = (str(code or ""), text or "")
                fail_reasons_by_tx.setdefault(name, {})
                fail_reasons_by_tx[name][key] = \
                    fail_reasons_by_tx[name].get(key, 0) + 1
        for code, txt in per["errors"]:
            error_counts[code] = error_counts.get(code, 0) + 1
            # Track message-text variants per code for top-N rendering.
            error_text_by_code.setdefault(code, {})
            if txt:
                error_text_by_code[code][txt] = \
                    error_text_by_code[code].get(txt, 0) + 1

    # Build sorted output rows.
    #
    # Sort key: numeric on the ``T<N>_`` prefix that the recorder's
    # ``step_label`` always produces (``T0_goto``, ``T1_click_Sign_In``,
    # ..., ``T13_click_Return``). A plain ``sorted()`` here gives
    # lexicographic order (``T0, T10, T11, T12, T13, T1, T2, ...``)
    # which is jarring in the report — the user reads transactions
    # top-to-bottom expecting the timeline order, and ``T10`` sitting
    # above ``T1`` makes them think the run is corrupt.
    #
    # The shape we sort:
    #   * ``T<idx>_...``  → bucket 0, sorted by integer ``idx``  ← the common case
    #   * ``T_base_nav``  → bucket 0 with idx=-1, so it floats to the top
    #   * Everything else → bucket 1, alphabetical (custom-named or
    #     legacy transactions without a recogniseable index)
    def _top_error_for(name: str) -> dict:
        """Pick the most-common error CODE for failed events of this
        transaction, then within that code the most-common TEXT
        variant for display.

        Aggregating by code first matches how a perf engineer
        triages: they want to know "is most of this transaction's
        failure -27728 (timeout) or -27780 (network reset)?" The
        URL or query string varies per request, so individual
        ``(code, text)`` pairs would each look rare even when one
        code dominates. We pick the dominant code and then surface
        its most-common message for context.

        Returns ``{}`` when the tx has no recorded fail reasons.
        ``count`` is the total fails matching the chosen code (not
        just the chosen text), and ``share`` is that count divided
        by the total fails-with-a-recorded-reason for this tx.
        """
        hist = fail_reasons_by_tx.get(name) or {}
        if not hist:
            return {}
        # Roll up by code first.
        code_totals: dict[str, int] = {}
        text_per_code: dict[str, dict[str, int]] = {}
        for (code, text), n in hist.items():
            code_totals[code] = code_totals.get(code, 0) + n
            text_per_code.setdefault(code, {})
            text_per_code[code][text] = text_per_code[code].get(text, 0) + n
        top_code = max(code_totals.items(), key=lambda kv: kv[1])[0]
        top_count = code_totals[top_code]
        top_text = max(text_per_code[top_code].items(),
                       key=lambda kv: kv[1])[0]
        total = sum(code_totals.values())
        return {
            "code":  top_code,
            "text":  top_text,
            "count": top_count,
            "share": round(top_count / total, 3) if total else 0.0,
        }

    def _rows_from(agg: dict) -> list[dict]:
        rows = []
        for name, rec in sorted(agg.items(), key=_tx_sort_key):
            block = _compute_tx_stat_block(
                durations_all  = rec["durations"],
                durations_pass = rec["durations_pass"],
                pass_count     = rec["pass"],
                fail_count     = rec["fail"],
            )
            block["name"] = name
            block["top_error"] = _top_error_for(name)
            rows.append(block)
        return rows

    steady_rows = _rows_from(steady_agg)
    full_rows   = _rows_from(full_agg)

    # Build the enriched errors-by-code list. Each entry now carries
    # up to 3 example message texts (most-common first) so a perf
    # engineer can triage without opening drv.log.
    errors_by_code = []
    for code, count in sorted(error_counts.items(), key=lambda x: -x[1]):
        msg_hist = error_text_by_code.get(code) or {}
        top_msgs = sorted(msg_hist.items(), key=lambda x: -x[1])[:3]
        errors_by_code.append({
            "code":         code,
            "count":        count,
            "top_messages": [{"text": t, "count": n} for t, n in top_msgs],
        })

    # If the user configured neither a ramp-up nor a duration cap,
    # the two windows are identical (everything is "steady"). Avoid
    # confusing the renderer with two copies of the same data.
    # ``duration_sec == 0`` means iteration-bounded — we keep legacy
    # "after ramp-up" semantics, so the upper-bound check is moot
    # and only ramp-up vs no-ramp-up determines identity.
    windows_identical = (ramp_up_sec <= 0 and duration_sec <= 0)

    # Derived: ramp-down length, exposed for the chart shading and
    # for the verdict prompt so the LLM understands which slice of
    # the timeline the steady numbers came from. Stage 1 records the
    # planned ramp-down in ``state['scenario']['ramp_down_sec']`` —
    # callers who have that handy pass it via ``scenario``. Stage 3
    # also mirrors duration_sec/ramp_up_sec onto ``execution``, but
    # ramp_down isn't there because headless mode doesn't enforce it
    # (the schedule simply ends when the last vuser exits). Defaults
    # to 0 when scenario isn't supplied.
    sc = scenario or {}
    ramp_down_sec = float(sc.get("ramp_down_sec") or 0)

    return {
        # Primary: steady-state stats (the numbers a perf engineer
        # should use for SLA acceptance).
        "transactions":          steady_rows,
        "total_passed":          total_passed_steady,
        "total_failed":          total_failed_steady,
        # Secondary: everything-included view (for the "include
        # warm-up" expandable section in the report and for Wlrun
        # parity where ramp-down is part of the run).
        "transactions_full_run": full_rows,
        "total_passed_full":     total_passed_full,
        "total_failed_full":     total_failed_full,
        # Window descriptor — surfaced in the report and in the
        # verdict prompt so the LLM knows which numbers are which.
        # ``steady_start_sec`` and ``steady_end_sec`` are the
        # absolute run-relative boundaries the chart layer uses to
        # draw the steady-state shading band.
        "window": {
            "ramp_up_sec":         ramp_up_sec,
            "duration_sec":        duration_sec,
            "ramp_down_sec":       ramp_down_sec,
            "steady_start_sec":    ramp_up_sec,
            "steady_end_sec":      (ramp_up_sec + duration_sec) if duration_sec > 0 else None,
            "steady_state_events": total_passed_steady + total_failed_steady,
            "ramp_events":         (total_passed_full + total_failed_full)
                                   - (total_passed_steady + total_failed_steady),
            "windows_identical":   windows_identical,
            "method":              "uniform-time interpolation per vuser",
        },
        "errors_by_code": errors_by_code,
    }


def _aggregate_per_group_stats(execution: dict, sla_input: dict,
                               scenario: Optional[dict] = None) -> list[dict]:
    """Build one transaction-stats block per group in the execution.

    Returns a list of dicts (one per group) shaped like::

        [
            {
                "group_id":     str,
                "script_id":    str,
                "script_name":  str,
                "vusers":       int,           # vusers in this group
                "passed":       int,           # steady-state pass count
                "failed":       int,           # steady-state fail count
                "transactions": [...],         # per-tx steady-state rows
                "transactions_full_run": [...],
                "errors_by_code":  [...],
                "window":          {...},
                "sla":             {...},
            },
            ...
        ]

    Empty list when ``execution['groups']`` is missing or empty —
    callers can fall back to the single-script (scenario-wide)
    summary in that case.

    Per-group SLA: the same scenario-wide thresholds are applied
    independently to each group's transactions, so a perf engineer
    can see at a glance which group is responsible for an overall
    SLA breach.
    """
    groups = execution.get("groups") or []
    if not groups:
        return []
    out: list[dict] = []
    for gs in groups:
        gv = gs.get("vusers") or []
        # Run the same aggregation on this group's vuser slice.
        # Forwards ``scenario`` so the steady-state window descriptor
        # (ramp_up / duration / ramp_down) is consistent with the
        # whole-run aggregator. Without this every per-group block
        # would silently report ramp_down_sec=0.
        gstats = _aggregate_vuser_stats(execution, vusers_filter=gv,
                                         scenario=scenario)
        # Per-group SLA — same thresholds, scoped metrics.
        sla_metrics_for_eval = {
            "transactions": gstats.get("transactions") or [],
            "passed":       gstats.get("total_passed", 0),
            "failed":       gstats.get("total_failed", 0),
        }
        gstats["sla"] = evaluate_sla(sla_metrics_for_eval, sla_input)
        out.append({
            "group_id":              gs.get("group_id"),
            "script_id":             gs.get("script_id"),
            "script_name":           gs.get("script_name"),
            "vusers":                int(gs.get("vusers_planned") or 0),
            "passed":                gstats.get("total_passed", 0),
            "failed":                gstats.get("total_failed", 0),
            "passed_full_run":       gstats.get("total_passed_full", 0),
            "failed_full_run":       gstats.get("total_failed_full", 0),
            "transactions":          gstats.get("transactions") or [],
            "transactions_full_run": gstats.get("transactions_full_run") or [],
            "errors_by_code":        gstats.get("errors_by_code") or [],
            "window":                gstats.get("window") or {},
            "sla":                   gstats.get("sla") or
                                     {"configured": False, "overall": "pass"},
        })
    return out


def _compute_total_elapsed(execution: dict, summary: dict) -> float:
    """Return the total wall-clock seconds for the run.

    Preference order:
      1. ``execution['ended_at'] - execution['started_at']`` parsed
         as ISO timestamps. This is the wall-clock the user saw on
         the live ELAPSED card.
      2. ``summary['total_elapsed_sec']`` if Stage 3 wrote it.
      3. ``summary['max_elapsed_sec']`` (per-vuser fallback — best
         guess when timestamps are missing).
      4. ``0.0`` if nothing usable.

    We don't import ``datetime.fromisoformat`` lazily — it's stdlib —
    but we DO catch broad exceptions because the timestamps can come
    from older state files where the format isn't guaranteed."""
    try:
        from datetime import datetime
        s = execution.get("started_at") or ""
        e = execution.get("ended_at") or ""
        if s and e:
            ds = datetime.fromisoformat(s.replace("Z", "+00:00"))
            de = datetime.fromisoformat(e.replace("Z", "+00:00"))
            delta = (de - ds).total_seconds()
            if delta >= 0:
                return float(delta)
    except Exception:
        pass
    for key in ("total_elapsed_sec", "max_elapsed_sec"):
        v = summary.get(key)
        if isinstance(v, (int, float)) and v >= 0:
            return float(v)
    return 0.0


def _fmt_duration(sec: float) -> str:
    """Format seconds as ``Xm YYs`` for the report header card.

    Matches the live ELAPSED card on the runner page (e.g. ``1m 04s``)
    so the user sees the same shape in both places."""
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        return "—"
    if s < 60:
        return f"{s}s"
    m, r = divmod(s, 60)
    if m < 60:
        return f"{m}m {r:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m {r:02d}s"


# ── Tier 1.2: SLA evaluation ───────────────────────────────────────
#
# Why a 3-state output (pass / warn / fail) instead of a binary?
# Real perf-testing acceptance is rarely "exact threshold met,
# everything else is a fail". A 5% over-budget result is meaningful
# information ("we're trending into trouble") that a binary gate
# would either silently approve or noisily flunk. Picking the
# threshold:
#
#   * Up to ``WARN_SLACK`` over-budget        → warn  (yellow)
#   * Over ``WARN_SLACK`` over-budget         → fail  (red)
#   * Under-budget                            → pass  (green)
#
# WARN_SLACK is intentionally non-aggressive (25 %) so a mostly-
# healthy run gets a warn rather than a fail when one transaction
# is mildly slow. A perf engineer can tighten the SLAs themselves
# if they want a stricter posture.

_SLA_WARN_SLACK = 0.25  # 25% — fail above this, warn below


def _classify_sla_value(actual: float, ceiling: float) -> str:
    """Return ``pass`` / ``warn`` / ``fail`` for a single
    "actual ≤ ceiling" SLA. ``ceiling`` is the maximum the user
    set; ``actual`` is the measured number."""
    if ceiling is None or ceiling <= 0:
        return "pass"     # no SLA on this axis ⇒ vacuously pass
    if actual <= ceiling:
        return "pass"
    if actual <= ceiling * (1 + _SLA_WARN_SLACK):
        return "warn"
    return "fail"


def _worst(*statuses: str) -> str:
    """Combine multiple ``pass/warn/fail`` results — the worst wins.
    Used to roll up per-axis SLA results into one row-level verdict
    and again to roll all rows into the overall scenario verdict."""
    order = {"pass": 0, "warn": 1, "fail": 2}
    return max(statuses, key=lambda s: order.get(s, -1)) if statuses else "pass"


def evaluate_sla(metrics: dict, sla: dict) -> dict:
    """Compare ``metrics`` (from ``_aggregate_vuser_stats`` or
    parse_report_html) against the user-configured ``sla`` dict.
    Returns a structured verdict::

        {
            "configured":   bool,        # was any SLA set at all?
            "thresholds":   dict,        # echo of the input thresholds
            "overall":      "pass"|"warn"|"fail",
            "rows": [{                   # per-transaction breakdown
                "name":   str,
                "verdict": "pass"|"warn"|"fail",
                "axes": {                # which axis breached
                    "p95":    {actual, ceiling, status},
                    "p99":    {actual, ceiling, status},
                    "avg":    {actual, ceiling, status},
                    "fail_pct": {actual, ceiling, status},
                },
            }, ...],
            "global": {                  # error_rate_max_pct only
                "actual_error_rate_pct": float,
                "ceiling": float,
                "status":  "pass"|"warn"|"fail",
            },
            "summary": str,              # one-line human description
        }

    If no SLA threshold is set (or every threshold is None/0), the
    return is ``{"configured": False, "overall": "pass", ...}``
    and the renderer should NOT show the SLA card / gate.
    """
    sla = sla or {}
    p95_max  = sla.get("p95_max_sec")
    p99_max  = sla.get("p99_max_sec")
    avg_max  = sla.get("avg_max_sec")
    err_max  = sla.get("error_rate_max_pct")
    configured = any(v is not None and float(v) > 0
                     for v in (p95_max, p99_max, avg_max, err_max))

    if not configured:
        return {
            "configured": False,
            "thresholds": {},
            "overall":    "pass",
            "rows":       [],
            "global":     {},
            "summary":    "No SLA thresholds configured.",
        }

    rows_in = metrics.get("transactions") or []
    rows_out = []
    for r in rows_in:
        axes: dict = {}
        if p95_max:
            actual = float(r.get("p95_sec") or 0)
            axes["p95"] = {
                "actual": actual, "ceiling": p95_max,
                "status": _classify_sla_value(actual, p95_max),
            }
        if p99_max:
            actual = float(r.get("p99_sec") or 0)
            axes["p99"] = {
                "actual": actual, "ceiling": p99_max,
                "status": _classify_sla_value(actual, p99_max),
            }
        if avg_max:
            actual = float(r.get("avg_sec") or 0)
            axes["avg"] = {
                "actual": actual, "ceiling": avg_max,
                "status": _classify_sla_value(actual, avg_max),
            }
        # Per-tx fail rate gate is meaningful even when the global
        # error budget is met — one specific transaction at 30 %
        # while the others run clean is a real failure signal.
        if err_max is not None:
            actual = float(r.get("fail_pct") or 0)
            axes["fail_pct"] = {
                "actual": actual, "ceiling": err_max,
                "status": _classify_sla_value(actual, err_max),
            }
        per_tx_verdict = _worst(*[a["status"] for a in axes.values()])
        rows_out.append({
            "name":   r.get("name", ""),
            "verdict": per_tx_verdict,
            "axes":    axes,
        })

    # Global error rate over the steady-state window.
    passed = int(metrics.get("passed") or 0)
    failed = int(metrics.get("failed") or 0)
    total  = passed + failed
    err_pct = (failed / total * 100.0) if total else 0.0
    global_block = {}
    if err_max is not None:
        global_block = {
            "actual_error_rate_pct": round(err_pct, 3),
            "ceiling":               err_max,
            "status":  _classify_sla_value(err_pct, err_max),
        }

    overall = _worst(
        global_block.get("status", "pass"),
        *[r["verdict"] for r in rows_out],
    )

    # Build a one-liner the UI / verdict prompt can quote directly.
    fail_rows = [r["name"] for r in rows_out if r["verdict"] == "fail"]
    warn_rows = [r["name"] for r in rows_out if r["verdict"] == "warn"]
    if overall == "pass":
        summary = "All SLAs met."
    elif overall == "warn":
        bits = []
        if global_block.get("status") == "warn":
            bits.append(
                f"error rate {err_pct:.2f}% close to "
                f"{err_max:.2f}% budget"
            )
        if warn_rows:
            head = ", ".join(warn_rows[:3])
            more = "" if len(warn_rows) <= 3 else f" (+{len(warn_rows)-3} more)"
            bits.append(f"close-call rows: {head}{more}")
        summary = "; ".join(bits) or "Within slack — review."
    else:  # fail
        bits = []
        if global_block.get("status") == "fail":
            bits.append(
                f"error rate {err_pct:.2f}% > "
                f"{err_max:.2f}% budget"
            )
        if fail_rows:
            head = ", ".join(fail_rows[:3])
            more = "" if len(fail_rows) <= 3 else f" (+{len(fail_rows)-3} more)"
            bits.append(f"breaching: {head}{more}")
        summary = "; ".join(bits) or "SLA breach detected."

    return {
        "configured": True,
        "thresholds": {
            "p95_max_sec":        p95_max,
            "p99_max_sec":        p99_max,
            "avg_max_sec":        avg_max,
            "error_rate_max_pct": err_max,
        },
        "overall":  overall,
        "rows":     rows_out,
        "global":   global_block,
        "summary":  summary,
    }


def _render_sla_card(sla_v: dict) -> str:
    """Render the top-of-report SLA acceptance card.

    Returns an empty string when no SLA was configured — the section
    must not appear at all in that case so the report doesn't show
    a misleading "SLA: PASS" for runs that had no acceptance gate.

    Three colour bands: green (pass), yellow (warn), red (fail). The
    card lists the configured thresholds and, on warn/fail, shows
    which transactions breached and why."""
    if not sla_v.get("configured"):
        return ""
    overall = (sla_v.get("overall") or "pass").lower()
    cls = {"pass": "sla-pass", "warn": "sla-warn",
           "fail": "sla-fail"}.get(overall, "sla-pass")
    label = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}.get(
        overall, "PASS")
    summary = html.escape(sla_v.get("summary") or "")
    th = sla_v.get("thresholds") or {}
    th_bits = []
    if th.get("p95_max_sec"):
        th_bits.append(f"p95 ≤ {th['p95_max_sec']}s")
    if th.get("p99_max_sec"):
        th_bits.append(f"p99 ≤ {th['p99_max_sec']}s")
    if th.get("avg_max_sec"):
        th_bits.append(f"avg ≤ {th['avg_max_sec']}s")
    if th.get("error_rate_max_pct") is not None:
        th_bits.append(f"errors ≤ {th['error_rate_max_pct']}%")
    th_str = " · ".join(th_bits) or "(no thresholds)"

    # Bullet-list the rows that breached, for the warn/fail bands.
    breach_html = ""
    if overall in ("warn", "fail"):
        bullets = []
        for r in sla_v.get("rows") or []:
            if r["verdict"] == "pass":
                continue
            axes_bits = []
            for axis_name, axis in (r.get("axes") or {}).items():
                if axis.get("status") == "pass":
                    continue
                actual = axis.get("actual", 0)
                ceiling = axis.get("ceiling", 0)
                # Format error rate as % so the units are obvious.
                if axis_name == "fail_pct":
                    actual_s = f"{actual:.2f}%"
                    ceiling_s = f"{ceiling:.2f}%"
                else:
                    actual_s = f"{actual:.3f}s"
                    ceiling_s = f"{ceiling:.3f}s"
                badge_cls = "sla-fail" if axis["status"] == "fail" else "sla-warn"
                # HTML-escape the ">" so feeds / clipboard copy of
                # the report don't trip downstream parsers. Cosmetic
                # in the browser (renders identically) but cleaner
                # for any tooling that consumes the markup.
                axes_bits.append(
                    f"<span class='sla-axis {badge_cls}'>"
                    f"{html.escape(axis_name)}: {html.escape(actual_s)} "
                    f"&gt; {html.escape(ceiling_s)}"
                    f"</span>"
                )
            if axes_bits:
                bullets.append(
                    f"<li><strong>{html.escape(r['name'])}</strong> "
                    f"{' '.join(axes_bits)}</li>"
                )
        if bullets:
            breach_html = (
                "<ul class='sla-breaches'>" + "".join(bullets) + "</ul>"
            )

    glob = sla_v.get("global") or {}
    glob_html = ""
    if glob:
        gs = (glob.get("status") or "pass").lower()
        gcls = {"pass": "sla-pass", "warn": "sla-warn",
                "fail": "sla-fail"}.get(gs, "sla-pass")
        glob_html = (
            f"<div class='sla-global {gcls}'>"
            f"Error rate: <strong>{glob.get('actual_error_rate_pct', 0):.2f}%</strong> "
            f"(budget: {glob.get('ceiling', 0)}%)"
            f"</div>"
        )

    return f"""
<section class="sla-card {cls}">
  <div class="sla-head">
    <span class="sla-badge">{label}</span>
    <span class="sla-title">SLA acceptance</span>
    <span class="sla-thresholds muted">{th_str}</span>
  </div>
  <div class="sla-summary">{summary}</div>
  {glob_html}
  {breach_html}
</section>
"""


def _render_tx_table(rows: list, *, basis_label: str) -> str:
    """Build the ``<tr>`` rows for a transaction table. Shared by
    the steady-state and full-run renderings so the column shape
    stays consistent.

    Notes:
    * Pass-only stats are flagged with a small superscript ``†``
      when ``stats_basis == "all"`` (failure-only fallback) — tells
      the reader the percentiles came from failed events and aren't
      SLA-grade.
    * Fail % is always rendered, even for 0% rows, so the column
      width doesn't jitter.
    * All optional stat fields are read defensively — legacy
      callers (older state files, hand-rolled smoke fixtures) may
      pass dicts without ``fail_pct``/``p99_sec``/``stddev_sec``;
      we substitute 0 rather than KeyError-ing in the renderer.
    """
    if not rows:
        return ("<tr><td colspan='14' class='muted'>"
                "No transactions found in vuser logs.</td></tr>")
    out = []
    for r in rows:
        # Compute fail_pct on the fly if not provided (legacy shape).
        count    = int(r.get("count") or 0)
        pass_n   = int(r.get("pass") or 0)
        fail_n   = int(r.get("fail") or 0)
        fail_pct = float(r.get("fail_pct")
                         if r.get("fail_pct") is not None
                         else (fail_n / count * 100.0 if count else 0.0))
        avg = float(r.get("avg_sec") or 0)
        mn  = float(r.get("min_sec") or 0)
        mx  = float(r.get("max_sec") or 0)
        p50 = float(r.get("p50_sec") or 0)
        p90 = float(r.get("p90_sec") or 0)
        p95 = float(r.get("p95_sec") or 0)
        p99 = float(r.get("p99_sec") or 0)
        sd  = float(r.get("stddev_sec") or 0)
        marker = ("<sup title='Pass-only durations unavailable; "
                  "stats are diagnostic only'>&dagger;</sup>"
                  if r.get("stats_basis") == "all" else "")
        fail_cls = "bad" if fail_n else ""
        if fail_pct >= 5:
            rate_cls = "bad"
        elif fail_pct > 0:
            rate_cls = "warn"
        else:
            rate_cls = ""
        # Tier 1.3: show the proximate cause for failed events on
        # this row. Empty cell for clean (no-fail) rows so the
        # column doesn't shout. Truncate long messages but keep
        # the full text in the title= tooltip.
        top_err = r.get("top_error") or {}
        if fail_n and (top_err.get("code") or top_err.get("text")):
            code_part = (f"-{html.escape(str(top_err.get('code')))}"
                         if top_err.get("code") else "(no code)")
            full_text = top_err.get("text") or ""
            short = (full_text if len(full_text) <= 80
                     else full_text[:77] + "…")
            share = top_err.get("share") or 0
            top_html = (
                f"<span class='top-err' title='{html.escape(full_text)} "
                f"({top_err.get('count', 0)} of {fail_n} fails)'>"
                f"<strong>{code_part}</strong>"
                f"<span class='muted'> — {html.escape(short)}</span>"
                f"<span class='muted'>"
                f" · {int((share or 0)*100)}% of fails</span>"
                f"</span>"
            )
        else:
            top_html = "<span class='muted'>—</span>"
        out.append(
            f"<tr>"
            f"<td>{html.escape(r.get('name', ''))}{marker}</td>"
            f"<td>{count}</td>"
            f"<td>{pass_n}</td>"
            f"<td class='{fail_cls}'>{fail_n}</td>"
            f"<td class='{rate_cls}'>{fail_pct:.2f}%</td>"
            f"<td>{avg:.3f}</td>"
            f"<td>{mn:.3f}</td>"
            f"<td>{mx:.3f}</td>"
            f"<td>{p50:.3f}</td>"
            f"<td>{p90:.3f}</td>"
            f"<td>{p95:.3f}</td>"
            f"<td>{p99:.3f}</td>"
            f"<td>{sd:.3f}</td>"
            f"<td class='top-err-cell'>{top_html}</td>"
            f"</tr>"
        )
    _ = basis_label  # kept for future per-table caption use
    return "\n".join(out)


def _render_headless_html(execution: dict, summary: dict,
                          tx_stats: dict,
                          per_group_stats: Optional[list[dict]] = None) -> str:
    """Render a single self-contained HTML page with the headline
    numbers + transaction table + error summary. No external assets
    so the iframe-preview endpoint works without any extra plumbing.

    Tier 1.1 surface:
      * Two transaction tables — **Steady-state** (primary, used for
        SLA judgement) and **Full run incl. ramp-up** (collapsed
        ``<details>`` — for diagnostics and Wlrun parity).
      * Pass-only RT stats (avg/min/max/p50..p99/stddev) — flagged
        with a dagger when a row's percentiles came from failures.
      * Fail % column on every row.

    Checkpoint B surface:
      * Per-group breakdown — when ``per_group_stats`` has 2+
        groups, append a "Per-group breakdown" section with one
        ``<details>`` per group containing its own transactions
        table, errors-by-code, and SLA card. Single-group runs
        produce byte-identical output to the pre-Checkpoint-B
        renderer (the section is only injected when 2+ groups).
    """
    sub = lambda s: html.escape(str(s) if s is not None else "")
    run_id   = sub(execution.get("run_id"))
    started  = sub(execution.get("started_at"))
    ended    = sub(execution.get("ended_at"))
    planned  = summary.get("vusers_planned", 0)
    ok_vu    = summary.get("ok_vusers", 0)
    err_vu   = summary.get("error_vusers", 0)
    total_e  = summary.get("total_errors", 0)
    tx_rows_steady = tx_stats.get("transactions") or []
    tx_rows_full   = tx_stats.get("transactions_full_run") or []
    err_rows = tx_stats.get("errors_by_code") or []
    pass_tx  = tx_stats.get("total_passed", 0)
    fail_tx  = tx_stats.get("total_failed", 0)
    total_tx = pass_tx + fail_tx
    win = tx_stats.get("window") or {}
    sla_v = tx_stats.get("sla") or {}
    ramp_up_sec        = float(win.get("ramp_up_sec") or 0)
    duration_sec       = float(win.get("duration_sec") or 0)
    ramp_down_sec      = float(win.get("ramp_down_sec") or 0)
    windows_identical  = bool(win.get("windows_identical"))
    steady_event_count = int(win.get("steady_state_events") or 0)
    ramp_event_count   = int(win.get("ramp_events") or 0)

    total_elapsed_sec = _compute_total_elapsed(execution, summary)
    total_elapsed_str = _fmt_duration(total_elapsed_sec)

    tx_html_steady = _render_tx_table(tx_rows_steady,
                                      basis_label="steady-state")
    tx_html_full   = _render_tx_table(tx_rows_full,
                                      basis_label="full run")
    # Tier 1.3: each errors-by-code row now also surfaces up to 3
    # example message texts (most common first) so a perf engineer
    # can triage without opening drv.log. Codes that we've never
    # seen text for (rare; mostly free-form fatal markers without a
    # code) render an empty cell.
    err_chunks = []
    for e in err_rows:
        code_label = f"-{sub(e['code'])}" if e.get("code") else "(no code)"
        msgs = e.get("top_messages") or []
        if msgs:
            msg_html = "<br>".join(
                f"<span class='muted'>"
                f"<strong>{m['count']}×</strong> "
                f"{sub(m['text'])}"
                f"</span>"
                for m in msgs
            )
        else:
            msg_html = "<span class='muted'>—</span>"
        err_chunks.append(
            f"<tr><td>{code_label}</td><td>{e['count']}</td>"
            f"<td>{msg_html}</td></tr>"
        )
    err_html = "\n".join(err_chunks) or \
        "<tr><td colspan='3' class='muted'>No errors.</td></tr>"

    # Window banner — explains exactly which numbers are which so a
    # perf engineer doesn't have to dig through code or ask which
    # set is the "real" SLA-comparable one. Now mentions BOTH the
    # ramp-up and ramp-down exclusions when configured.
    if windows_identical:
        window_banner = (
            "<div class='window-note muted'>"
            "Ramp-up = 0s and no duration cap configured; full run "
            "is treated as steady-state."
            "</div>"
        )
    else:
        # Build a list of phrases describing what the steady window
        # excludes. ``ramp_down_sec`` is the *configured* ramp-down
        # from Stage 1 — we filter on the duration boundary so the
        # phrase only fires when both duration > 0 AND a ramp-down
        # was configured. (Headless doesn't enforce ramp-down; it
        # just stops scheduling new vusers, but the stats split
        # honours the user's intent here.)
        excluded = []
        if ramp_up_sec > 0:
            excluded.append(
                f"the first <strong>{ramp_up_sec:.0f}s</strong> of ramp-up"
            )
        if duration_sec > 0:
            tail = (f" plus a configured <strong>{ramp_down_sec:.0f}s</strong> "
                    f"ramp-down" if ramp_down_sec > 0 else "")
            excluded.append(
                f"everything after the <strong>{duration_sec:.0f}s</strong> "
                f"steady-state cap{tail}"
            )
        excluded_html = " and ".join(excluded) if excluded else "no events"
        window_banner = (
            f"<div class='window-note'>"
            f"<strong>Peak-load filter:</strong> the steady-state numbers "
            f"below exclude {excluded_html} — leaving "
            f"<strong>{steady_event_count}</strong> steady-state events out "
            f"of <strong>{ramp_event_count + steady_event_count}</strong>. "
            f"Use the toggle to compare against the full run "
            f"(diagnostic)."
            f"</div>"
        )

    # When the two windows are identical (no ramp configured) we
    # don't need the toggle — collapse to a single table without the
    # radio buttons so a simple test still produces a clean report.
    if windows_identical:
        toggle_html = ""
    else:
        toggle_html = """
<div class="window-toggle" role="radiogroup" aria-label="Stats window">
  <label>
    <input type="radio" name="rt-window" value="steady" checked
           onchange="lrSetWindow('steady')">
    <span>Peak load (steady state)</span>
    <small class="muted">recommended for SLA</small>
  </label>
  <label>
    <input type="radio" name="rt-window" value="full"
           onchange="lrSetWindow('full')">
    <span>Full run</span>
    <small class="muted">incl. ramp-up &amp; ramp-down</small>
  </label>
</div>
"""

    full_section = ""
    if not windows_identical:
        # Render the full-run rows in a side-by-side container that
        # the radio toggle flips into view. We keep them in the
        # SAME section as the steady-state table (no separate
        # ``<details>``) so the user sees both the same numbers
        # in the same column layout when they switch.
        full_section = f"""
<table id="lr-tx-table-full" style="display:none">
  <thead><tr>
    <th>Name</th><th>Count</th><th>Pass</th><th>Fail</th><th>Fail %</th>
    <th>Avg (s)</th><th>Min</th><th>Max</th>
    <th>P50</th><th>P90</th><th>P95</th><th>P99</th><th>Std&nbsp;Dev</th>
    <th>Top error</th>
  </tr></thead>
  <tbody>{tx_html_full}</tbody>
</table>
"""

    # Per-group breakdown (Checkpoint B). Only injected for 2+ groups
    # so single-script reports stay byte-identical. Each group gets:
    #   * its own SLA card
    #   * its own steady-state transaction table
    #   * its own errors-by-code table
    # All three reuse the same renderers used at scenario level so the
    # styling and column layout match exactly.
    groups_section = ""
    if per_group_stats and len(per_group_stats) >= 2:
        group_blocks = []
        for gs in per_group_stats:
            gname = sub(gs.get("script_name") or gs.get("group_id") or "?")
            gtx = gs.get("transactions") or []
            gpassed = gs.get("passed", 0)
            gfailed = gs.get("failed", 0)
            gtotal  = gpassed + gfailed
            gtx_html = _render_tx_table(gtx, basis_label="steady-state")
            # Per-group SLA card — same renderer as scenario.
            gsla_card = _render_sla_card(gs.get("sla") or {})
            # Per-group errors-by-code rows.
            ge_chunks = []
            for e in gs.get("errors_by_code") or []:
                code_label = (f"-{sub(e['code'])}"
                              if e.get("code") else "(no code)")
                msgs = e.get("top_messages") or []
                if msgs:
                    msg_html_g = "<br>".join(
                        f"<span class='muted'>"
                        f"<strong>{m['count']}×</strong> "
                        f"{sub(m['text'])}"
                        f"</span>"
                        for m in msgs
                    )
                else:
                    msg_html_g = "<span class='muted'>—</span>"
                ge_chunks.append(
                    f"<tr><td>{code_label}</td><td>{e['count']}</td>"
                    f"<td>{msg_html_g}</td></tr>"
                )
            ge_html = "\n".join(ge_chunks) or \
                "<tr><td colspan='3' class='muted'>No errors.</td></tr>"
            group_blocks.append(f"""
<details open>
  <summary><h3 style="display:inline-block;margin:0;padding:0;border:0">
    Group: {gname}
    <span class="muted" style="font-weight:normal">
      · {gs.get("vusers", 0)} vuser(s) · {gtotal} tx ({gpassed} pass / {gfailed} fail)
    </span>
  </h3></summary>
  {gsla_card}
  <table>
    <thead><tr>
      <th>Name</th><th>Count</th><th>Pass</th><th>Fail</th><th>Fail %</th>
      <th>Avg (s)</th><th>Min</th><th>Max</th>
      <th>P50</th><th>P90</th><th>P95</th><th>P99</th><th>Std&nbsp;Dev</th>
      <th>Top error</th>
    </tr></thead>
    <tbody>{gtx_html}</tbody>
  </table>
  <h4 style="margin-top:14px">Errors by code (this group)</h4>
  <table>
    <thead><tr>
      <th>Code</th><th>Count</th><th>Top messages</th>
    </tr></thead>
    <tbody>{ge_html}</tbody>
  </table>
</details>
""")
        groups_section = (
            "<h2>Per-group breakdown</h2>\n"
            "<p class='muted' style='margin-top:0'>Each group ran "
            "the same scenario-wide ramp / duration but its own "
            "script, vuser count, and per-group RTS overrides. "
            "SLA thresholds are applied independently to every "
            "group so a breach surfaces against the responsible "
            "script.</p>\n"
            + "\n".join(group_blocks)
        )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>LR Headless Report — {run_id}</title>
<style>
  body {{ font: 14px/1.5 -apple-system, Segoe UI, Roboto, sans-serif;
         margin: 24px; color: #222; }}
  h1   {{ margin-top: 0; }}
  h2   {{ margin-top: 28px; padding-bottom: 4px;
         border-bottom: 1px solid #ddd; }}
  .grid {{ display: grid; grid-template-columns: repeat(4, 1fr);
          gap: 12px; margin: 16px 0; }}
  .card {{ padding: 14px 16px; border: 1px solid #e5e5e5;
          border-radius: 8px; background: #fafafa; }}
  .card .label {{ font-size: 12px; text-transform: uppercase;
                 letter-spacing: .04em; color: #666; }}
  .card .value {{ font-size: 22px; font-weight: 600; margin-top: 4px; }}
  .ok    {{ color: #0a7d34; }}
  .warn  {{ color: #b45309; }}
  .bad   {{ color: #c2261c; font-weight: 600; }}
  .muted {{ color: #888; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
  th, td {{ padding: 6px 8px; border-bottom: 1px solid #eee;
           text-align: left; font-size: 13px; }}
  th     {{ background: #f3f3f3; font-weight: 600; }}
  details > summary {{ cursor: pointer; margin-top: 28px;
           border-bottom: 1px solid #ddd; padding-bottom: 4px;
           list-style: none; }}
  details > summary::marker {{ display: none; }}
  details > summary::-webkit-details-marker {{ display: none; }}
  details > summary::before {{ content: "▶  "; color: #888; }}
  details[open] > summary::before {{ content: "▼  "; }}
  .window-note {{ margin: 8px 0 0 0; padding: 10px 12px;
           background: #f0f7ff; border: 1px solid #c7dcf3;
           border-radius: 6px; font-size: 13px; }}
  .window-note.muted {{ background: #f8f8f8; border-color: #e5e5e5; }}
  .window-toggle {{ margin: 12px 0 8px 0; display: flex; gap: 14px;
           flex-wrap: wrap; }}
  .window-toggle label {{ display: inline-flex; align-items: center;
           gap: 6px; padding: 6px 12px; border: 1px solid #e5e5e5;
           border-radius: 999px; cursor: pointer; font-size: 13px;
           background: #fff; transition: border-color .15s, background .15s; }}
  .window-toggle label:hover {{ border-color: #94a3b8; }}
  .window-toggle label:has(input:checked) {{
           border-color: #2563eb; background: #eff6ff;
           color: #1e40af; font-weight: 600; }}
  .window-toggle input[type="radio"] {{ accent-color: #2563eb; }}
  .window-toggle small {{ color: #94a3b8; font-weight: normal;
           font-size: 11px; }}
  sup {{ font-size: 11px; color: #b45309; cursor: help;
         margin-left: 2px; }}
  .top-err-cell {{ max-width: 420px; }}
  .top-err {{ font-size: 12px; line-height: 1.4;
              display: inline-block; max-width: 100%; }}
  .top-err strong {{ color: #c2261c; }}
  .sla-card {{ margin: 18px 0; padding: 14px 18px; border-radius: 10px;
              border: 1px solid; }}
  .sla-card.sla-pass {{ background: #ecfdf5; border-color: #34d399;
              color: #065f46; }}
  .sla-card.sla-warn {{ background: #fffbeb; border-color: #fbbf24;
              color: #92400e; }}
  .sla-card.sla-fail {{ background: #fef2f2; border-color: #f87171;
              color: #991b1b; }}
  .sla-head {{ display: flex; align-items: baseline; gap: 12px;
              flex-wrap: wrap; }}
  .sla-badge {{ font-size: 12px; font-weight: 800; padding: 3px 10px;
              border-radius: 999px; letter-spacing: .05em; color: white;
              background: currentColor; }}
  .sla-card.sla-pass .sla-badge {{ background: #059669; color: white; }}
  .sla-card.sla-warn .sla-badge {{ background: #d97706; color: white; }}
  .sla-card.sla-fail .sla-badge {{ background: #dc2626; color: white; }}
  .sla-title {{ font-weight: 700; font-size: 16px; }}
  .sla-thresholds {{ font-size: 12px; color: inherit; opacity: .85; }}
  .sla-summary {{ margin-top: 8px; font-size: 14px; }}
  .sla-global {{ margin-top: 8px; font-size: 13px;
              padding: 6px 10px; border-radius: 6px;
              background: rgba(255, 255, 255, .55); }}
  .sla-breaches {{ margin: 10px 0 0 18px; padding: 0;
              font-size: 13px; line-height: 1.55; }}
  .sla-axis {{ display: inline-block; padding: 1px 8px; margin-left: 6px;
              border-radius: 4px; font-size: 12px; font-weight: 600; }}
  .sla-axis.sla-warn {{ background: #fef3c7; color: #78350f; }}
  .sla-axis.sla-fail {{ background: #fee2e2; color: #7f1d1d; }}
</style>
</head>
<body>
<h1>LoadRunner Headless Run — <span class="muted">{run_id}</span></h1>
<div class="muted">Started: {started} &nbsp;·&nbsp; Ended: {ended}</div>

{_render_sla_card(sla_v)}

<h2>Vusers</h2>
<div class="grid">
  <div class="card"><div class="label">Planned</div>
       <div class="value">{planned}</div></div>
  <div class="card"><div class="label">OK</div>
       <div class="value ok">{ok_vu}</div></div>
  <div class="card"><div class="label">Errored</div>
       <div class="value {'bad' if err_vu else ''}">{err_vu}</div></div>
  <div class="card"><div class="label">Total errors</div>
       <div class="value {'bad' if total_e else ''}">{total_e}</div></div>
</div>

<h2>Totals</h2>
<div class="grid">
  <div class="card"><div class="label">Total elapsed</div>
       <div class="value">{total_elapsed_str}</div></div>
  <div class="card"><div class="label">Transactions</div>
       <div class="value">{total_tx}</div></div>
  <div class="card"><div class="label">Pass</div>
       <div class="value ok">{pass_tx}</div></div>
  <div class="card"><div class="label">Fail</div>
       <div class="value {'bad' if fail_tx else ''}">{fail_tx}</div></div>
</div>

<h2>Charts</h2>
<p class="muted" style="margin-top:0;font-size:13px">
  Three time-series views over the run timeline. The blue band on
  each chart highlights the configured peak-load
  <strong>steady-state window</strong> (ramp-up &amp; ramp-down
  excluded). Use these to verify the steady-state percentiles in
  the table below come from the slice you intended.
</p>
{render_all_charts(execution, win)}

<h2>Transactions <span id="lr-tx-window-label" class="muted" style="font-size:14px;font-weight:normal">(peak load — steady state)</span></h2>
{window_banner}
{toggle_html}
<table id="lr-tx-table-steady">
  <thead><tr>
    <th>Name</th><th>Count</th><th>Pass</th><th>Fail</th><th>Fail %</th>
    <th>Avg (s)</th><th>Min</th><th>Max</th>
    <th>P50</th><th>P90</th><th>P95</th><th>P99</th><th>Std&nbsp;Dev</th>
    <th>Top error</th>
  </tr></thead>
  <tbody>{tx_html_steady}</tbody>
</table>
{full_section}
<script>
// Peak-load / Full-run radio toggle. Server emits BOTH stat blocks
// in HTML so flipping is instant and offline-safe (no /lrr round-trip).
function lrSetWindow(which) {{
  var steady = document.getElementById('lr-tx-table-steady');
  var full   = document.getElementById('lr-tx-table-full');
  var label  = document.getElementById('lr-tx-window-label');
  if (!steady) return;
  if (which === 'full') {{
    if (steady) steady.style.display = 'none';
    if (full)   full.style.display   = '';
    if (label)  label.textContent    = '(full run incl. ramp-up & ramp-down)';
  }} else {{
    if (steady) steady.style.display = '';
    if (full)   full.style.display   = 'none';
    if (label)  label.textContent    = '(peak load — steady state)';
  }}
}}
</script>

{groups_section}

<h2>Errors by code</h2>
<table>
  <thead><tr>
    <th>Code</th><th>Count</th><th>Top messages</th>
  </tr></thead>
  <tbody>{err_html}</tbody>
</table>

<p class="muted" style="margin-top:24px;font-size:12px">
  Generated by har2locust LR Agent · headless mode · {time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}
  &nbsp;·&nbsp; Response-time stats are pass-only; <sup>&dagger;</sup> marks rows where every event failed and percentiles came from failed durations.
</p>
</body></html>"""


def _run_headless(state: dict) -> dict:
    """Build a self-contained HTML report from headless run artefacts."""
    ensure_lr_runner_dirs()
    execution = state.get("execution") or {}

    # Read or rebuild the summary. Stage 3 writes summary.json next to
    # the per-vuser logs; we re-aggregate if it's missing (e.g. user
    # imported a results dir from somewhere else later).
    summary_path = execution.get("summary_path")
    summary = execution.get("summary") or {}
    if summary_path and os.path.isfile(summary_path) and not summary:
        try:
            with open(summary_path, "r", encoding="utf-8") as fh:
                summary = json.load(fh)
        except Exception:
            pass

    # Pull the saved scenario block FIRST — both the per-tx
    # aggregator (for ramp-down windowing) and the SLA evaluator
    # need it.
    scenario_block = state.get("scenario") or {}
    tx_stats = _aggregate_vuser_stats(execution, scenario=scenario_block)

    # Tier 1.2: pull the SLA from the saved scenario (if any) and
    # evaluate the metrics against it. The result is folded into
    # both the rendered HTML and the metrics block so verdict / UI
    # consumers can read a single ``sla`` field instead of having
    # to re-evaluate.
    sla_input = scenario_block.get("sla") or {}
    sla_metrics_for_eval = {
        "transactions": tx_stats.get("transactions") or [],
        "passed":       tx_stats.get("total_passed", 0),
        "failed":       tx_stats.get("total_failed", 0),
    }
    sla_verdict = evaluate_sla(sla_metrics_for_eval, sla_input)
    tx_stats["sla"] = sla_verdict

    # Per-group breakdown (Checkpoint B). For single-group scenarios
    # this is a 1-element list whose numbers equal the scenario
    # rollup — consumers that don't care about per-group can keep
    # ignoring the field. ``scenario`` is forwarded so per-group
    # window descriptors carry ramp_down_sec.
    per_group_stats = _aggregate_per_group_stats(execution, sla_input,
                                                  scenario=scenario_block)

    html_str = _render_headless_html(execution, summary, tx_stats,
                                     per_group_stats=per_group_stats)

    ts = time.strftime("report_%Y%m%d_%H%M%S", time.gmtime())
    out_dir = os.path.join(LR_RUNNER_REPORT_LOG_DIR, ts)
    os.makedirs(out_dir, exist_ok=True)
    source_html = os.path.join(out_dir, "report.html")
    try:
        with open(source_html, "w", encoding="utf-8") as fh:
            fh.write(html_str)
        shutil.copyfile(source_html, LR_RUNNER_REPORT_HTML)
    except OSError as exc:
        msg = f"Could not write headless report HTML: {exc}"
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg}

    # Total wall-clock elapsed for the run (started → ended). Surfaced
    # so the Pipeline page and verdict prompt can show ONE total
    # number rather than per-vuser min/avg/max which the user found
    # confusing. Falls back gracefully if timestamps are missing.
    total_elapsed_sec = _compute_total_elapsed(execution, summary)

    # Tier 1.1: ``transactions`` is now the **steady-state** view —
    # pass-only RT stats, ramp-up events excluded. ``passed`` and
    # ``failed`` follow the same window. ``transactions_full_run``
    # is exposed alongside for the verdict prompt and any UI that
    # wants the all-events numbers (Wlrun parity, diagnostic mode).
    metrics = {
        "mode":              "headless",
        "vusers_planned":    summary.get("vusers_planned", 0),
        "ok_vusers":         summary.get("ok_vusers", 0),
        "error_vusers":      summary.get("error_vusers", 0),
        "total_errors":      summary.get("total_errors", 0),
        "avg_elapsed_sec":   summary.get("avg_elapsed_sec", 0),
        "total_elapsed_sec": total_elapsed_sec,
        "transactions":      tx_stats.get("transactions") or [],
        "transactions_full_run": tx_stats.get("transactions_full_run") or [],
        "window":            tx_stats.get("window") or {},
        "errors_by_code":    tx_stats.get("errors_by_code") or [],
        "passed":            tx_stats.get("total_passed", 0),
        "failed":            tx_stats.get("total_failed", 0),
        "passed_full_run":   tx_stats.get("total_passed_full", 0),
        "failed_full_run":   tx_stats.get("total_failed_full", 0),
        # Tier 1.2: SLA evaluation result. Empty/configured=False
        # when no SLA is set on the scenario.
        "sla":               tx_stats.get("sla") or {"configured": False,
                                                     "overall": "pass"},
        # Checkpoint B: per-group breakdown for the agent's verdict
        # node and any caller that wants to see "which script broke
        # the SLA". Empty list for legacy single-script runs that
        # have no scenario.groups configured.
        "groups_metrics":    per_group_stats or [],
    }

    state["report"] = {
        "html_path":    LR_RUNNER_REPORT_HTML,
        "log_path":     "",
        "generated_at": now_iso(),
        "exit_code":    0,
        "elapsed_sec":  0.0,
        "source_html":  source_html,
        "mode":         "headless",
        "metrics":      metrics,
    }
    # Build the agent banner / stage message. When an SLA is
    # configured, prepend its outcome so the user sees the verdict
    # without expanding the report. Stage *status* itself stays
    # ``ok`` because the report rendered successfully — the SLA
    # outcome is a SOFT signal that lives in the message and the
    # ``metrics.sla`` block. Promoting it to a ``warn`` / hard fail
    # status is bigger surgery (ripples through every UI's badge
    # logic) and is part of a follow-up change.
    sla_v = metrics.get("sla") or {}
    sla_prefix = ""
    if sla_v.get("configured"):
        verdict = (sla_v.get("overall") or "pass").upper()
        sla_prefix = f"SLA: {verdict} — {sla_v.get('summary', '')} · "
    msg = (f"{sla_prefix}"
           f"Headless report generated. {summary.get('ok_vusers', 0)}/"
           f"{summary.get('vusers_planned', 0)} vusers OK · "
           f"{len(tx_stats.get('transactions') or [])} unique "
           f"transactions · {metrics['total_errors']} error(s).")
    mark_stage(state, "report", "ok", msg)
    return {"ok": True, "message": msg, "html_path": LR_RUNNER_REPORT_HTML,
            "metrics": metrics}


def run(state: dict, *, template: str = DEFAULT_TEMPLATE,
        cancel_flag: Optional[threading.Event] = None) -> dict:
    """Execute Stage 4 — generate the HTML report. Picks headless or
    Wlrun mode based on Stage 3's execution mode.

    ``cancel_flag`` is the agent's cooperative cancel event. When the
    agent's ``/agent/cancel`` fires mid-analysis, we mirror it onto
    the module-level ``_active_cancel`` (which is ALSO settable
    directly via the ``/lrr/report_cancel`` endpoint) and pass that
    forward to ``run_blocking``. Result: clicking Cancel on the
    pipeline view OR clicking Stop on the LR Runner view both kill
    ``analysisui.exe`` within ~250 ms, instead of leaving the agent
    parked for up to 30 minutes."""
    ensure_lr_runner_dirs()

    if state.get("stages", {}).get("execute", {}).get("status") != "ok":
        msg = ("No completed execution to report on. Run Stage 3 first "
               "(or import an existing results directory once that "
               "feature ships).")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg}

    # Headless path — no analysisui needed.
    execution = state.get("execution") or {}
    if (execution.get("mode") or "").lower() == "headless":
        return _run_headless(state)

    lr = state.get("lr_install") or {}
    if not lr.get("detected"):
        msg = ("LoadRunner not detected — Stage 4 needs analysisui.exe. "
               "If you ran the test on another box, copy the results "
               "directory back here and we'll be able to point "
               "analysisui at it once that import path ships.")
        mark_stage(state, "report", "skipped", msg)
        return {"ok": False, "skipped": True, "message": msg}

    analysisui = lr.get("analysisui")
    if not analysisui or not os.path.isfile(analysisui):
        msg = (f"analysisui.exe not found at the detected location "
               f"({analysisui!r}). Re-run Prepare to refresh the LR "
               f"install info.")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg}

    lrr_path = execution.get("lrr_path")
    if not lrr_path or not os.path.isfile(lrr_path):
        msg = (f".lrr file not found ({lrr_path!r}). Stage 3 may have "
               f"failed to produce one — re-run execute.")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg}

    # ── Set up fresh out dir + log path ─────────────────────────────────
    ts = time.strftime("report_%Y%m%d_%H%M%S", time.gmtime())
    out_dir = os.path.join(LR_RUNNER_REPORT_LOG_DIR, ts)
    os.makedirs(out_dir, exist_ok=True)
    stdout_log = os.path.join(out_dir, "analysisui.stdout.log")

    mark_stage(state, "report", "running",
               f"Running analysisui.exe (timeout {REPORT_TIMEOUT_SEC}s)…")

    cmd = [analysisui,
           "-RESULTPATH",   lrr_path,
           "-TEMPLATENAME", template,
           "-REPORTTYPE",   "HTML",
           "-OUTPUTDIR",    out_dir]

    # ── Cancel-flag plumbing ────────────────────────────────────────────
    # Build a single local event that gets fed by EITHER input source
    # (the agent's flag OR the HTTP endpoint's _active_cancel) and is
    # the only thing run_blocking polls. Bridging-via-watcher keeps
    # run_blocking's signature simple (one flag, not two) and avoids
    # us having to re-implement OR-of-events in lr_proc.
    global _active_cancel, _active_pid
    local_evt = threading.Event()
    with _active_lock:
        _active_cancel = local_evt
        _active_pid    = None
    watcher: Optional[threading.Thread] = None
    if cancel_flag is not None:
        def _watch():
            # Tight enough that cancel feels instant, slow enough
            # that the watcher thread is invisible on perf charts.
            while not local_evt.is_set():
                if cancel_flag.is_set():
                    local_evt.set()
                    return
                time.sleep(0.25)
        watcher = threading.Thread(target=_watch, daemon=True,
                                    name="stage4_cancel_watcher")
        watcher.start()

    def _record_pid(pid: int) -> None:
        # on_pid callback from run_blocking. Lets /lrr/report_cancel
        # surface the actual analysisui pid in its diagnostic JSON.
        global _active_pid
        with _active_lock:
            _active_pid = pid

    try:
        result = run_blocking(cmd,
                              cwd=os.path.dirname(lrr_path),
                              timeout_sec=REPORT_TIMEOUT_SEC,
                              log_path=stdout_log,
                              cancel_flag=local_evt,
                              on_pid=_record_pid)
    finally:
        # Stop the watcher (if any) and clear the global registry so a
        # later cancel click after a successful run doesn't poison
        # the next attempt.
        local_evt.set()
        with _active_lock:
            _active_cancel = None
            _active_pid    = None

    # ── Locate the produced HTML ───────────────────────────────────────
    html_path = _find_html_in(out_dir)

    # Cancellation takes precedence over any other failure mode — if
    # we asked the child to die, exit_code != 0 isn't a "real" error,
    # it's the kill we ordered. Surface it as a distinct stage status
    # so the UI can render "Analysis cancelled" instead of "Analysis
    # failed".
    if result.cancelled:
        msg = ("Analysis cancelled — analysisui.exe was killed "
               "before it finished. Click Generate report to retry.")
        mark_stage(state, "report", "cancelled", msg)
        return {"ok": False, "cancelled": True, "message": msg,
                "log_path": stdout_log}

    if result.timed_out:
        msg = (f"analysisui.exe timed out after {REPORT_TIMEOUT_SEC}s. "
               f"Check the log at {stdout_log}.")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg, "log_path": stdout_log}

    if result.exit_code != 0 or not html_path:
        msg = (f"analysisui.exe exited with code {result.exit_code} "
               f"and produced "
               f"{'no HTML' if not html_path else os.path.basename(html_path)}. "
               f"Log: {stdout_log}")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg, "log_path": stdout_log,
                "exit_code": result.exit_code}

    # Copy the report to the canonical path (outputs/report.html) so
    # the UI's iframe doesn't have to chase analysisui's per-run dir
    # naming. We keep the original in place too — that lets the user
    # see the per-run history under workspace/report_logs/.
    try:
        shutil.copyfile(html_path, LR_RUNNER_REPORT_HTML)
    except Exception as exc:
        msg = (f"Report generated at {html_path} but couldn't copy to "
               f"canonical path: {exc}.")
        mark_stage(state, "report", "error", msg)
        return {"ok": False, "message": msg, "html_path": html_path}

    # Parse the report HTML for headline metrics (response time,
    # iterations passed/failed, throughput, HTTP code histogram, ...).
    # Best-effort: if the parser bails or the HTML doesn't have the
    # tables we expect, we still mark the stage ok — the user can
    # always open report.html for the full story.
    metrics = parse_report_html(LR_RUNNER_REPORT_HTML)

    state["report"] = {
        "html_path":    LR_RUNNER_REPORT_HTML,
        "log_path":     stdout_log,
        "generated_at": now_iso(),
        "exit_code":    result.exit_code,
        "elapsed_sec":  round(result.elapsed_sec, 1),
        "source_html":  html_path,
        "metrics":      metrics,
    }

    # ── Auto-archive into the persistent test-history library ────────
    # User requirement (2026-06-05): "in analysis, i need history of
    # previous tests. in case if i need to check/compare old test
    # result. I will have option to just click and check it." Saving
    # automatically (not behind a button) means the history is
    # complete by default — every successful report sticks around
    # under tools/lr_runner/history/<run_dir>/ until the user
    # explicitly deletes it. The folder lives OUTSIDE workspace so
    # /lrr/reset preserves it the same way it preserves library/.
    # Best-effort: a save failure here does NOT fail Stage 4 (the
    # report itself succeeded); we just record the warning in the
    # return payload so the UI can surface it. This is the same
    # discipline as the Enhance library save path.
    archive_warning: Optional[str] = None
    try:
        archive_res = history_save(state, metrics=metrics,
                                   stdout_log_path=stdout_log)
        if not archive_res.get("ok"):
            archive_warning = (
                f"Test history archive failed: {archive_res.get('error')}")
        else:
            # Stash the archive id on the report dict so the UI banner
            # can link "Saved as <name>" without re-listing.
            state["report"]["archived_as"] = archive_res.get("name") or ""
    except Exception as exc:  # pragma: no cover — best-effort
        archive_warning = f"Test history archive raised: {exc!r}"

    msg = (f"Report generated ({result.elapsed_sec:.1f}s, "
           f"template={template}). Open in the preview pane or "
           f"download report.html.")
    if archive_warning:
        msg += f" Note: {archive_warning}"
    mark_stage(state, "report", "ok", msg)
    return {"ok": True, "message": msg,
            "html_path":    LR_RUNNER_REPORT_HTML,
            "log_path":     stdout_log,
            "exit_code":    result.exit_code,
            "elapsed_sec":  result.elapsed_sec,
            "metrics":      metrics,
            "archived_as":  state["report"].get("archived_as", ""),
            "archive_warning": archive_warning}
