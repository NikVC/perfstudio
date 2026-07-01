"""Prompts + parsing for the LLM verdict node.

Kept separate from ``nodes/verdict.py`` so the prompt engineering can
be iterated on without touching the agent control flow. Same pattern
as ``tools/ai_assistant/shared.py``."""

from __future__ import annotations

import json
import os
import re

# System prompt — tells the LLM exactly what shape we want back. We
# enforce JSON so the UI can render structured fields (score, verdict,
# bullet findings) instead of free-form text.
#
# History note: an earlier version of this prompt was hallucinating
# "No .lrr file generated" and "Analysis tool did not generate any
# report" on perfectly-good runs because the user prompt didn't pass
# the report node's success state. We now (a) feed real file-existence
# flags through ``build_user_prompt`` and (b) lock the model down with
# explicit rules below so it can't claim a file is missing unless the
# input says so.
SYSTEM_PROMPT = """\
You are a senior performance engineer reviewing a LoadRunner test result.

Given the run summary that follows, return a STRICT JSON object with
these keys and nothing else:

  {
    "verdict":  "pass" | "warn" | "fail",
    "score":    integer 0-100 (your subjective confidence in pass),
    "headline": "one short sentence summary",
    "findings": [ up to 5 short bullet strings, each <= 120 chars ],
    "next_test": "one short sentence recommending the next test to run"
  }

Output rules:
  * Output ONLY the JSON object. No markdown fences, no preamble.
  * Be honest, terse, and quantitative. Cite actual numbers from the
    summary when you can.

Verdict classification:
  * "pass"  — test ran cleanly, no errors, response times within target.
  * "warn"  — test ran but with concerns (slow tail, isolated errors,
              capacity ceiling reached, partial vuser failures).
  * "fail"  — test cannot be considered successful (high error rate,
              widespread timeouts, run crashed, NO report generated).

Score guidance (anchor your number here, then adjust by ±10):
  * 90-100 — clean pass, all vusers green, headline metrics on target.
  * 70-89  — mostly clean; minor warnings or 1-2 isolated vuser errors.
  * 40-69  — soft-fail: run completed and report exists, but a sizeable
             fraction of vusers errored OR response times are concerning.
  * 20-39  — hard concerns: many vusers errored, error rate is double
             digit %, or report metrics are missing in places.
  * 0-19   — hard-fail: run did not complete OR report.html does not
             exist OR vuser logs show fatal interpreter / license errors.

HARD RULES — never break these, even if they conflict with your prior beliefs:
  1. NEVER claim a file is missing unless the summary's "## Artifacts"
     section explicitly says ``..._exists: false``. If the summary
     marks a file as ``..._exists: true`` (or omits the flag), treat
     the file as present.
  2. In headless mode (``mode: headless``), a missing ``.lrr`` file is
     EXPECTED — mdrv writes per-vuser logs instead. Never cite
     "no .lrr" as a failure signal in headless mode.
  3. A non-zero ``exit_code`` from the execute stage with
     ``softfail_kind: vuser_http_errors`` means SOME vusers had HTTP
     errors but the run completed and a report was generated. This is
     a soft-fail (verdict "warn", score 40-69), NOT a hard-fail.
  4. If ``transactions: 0 unique`` AND vusers ran (``vusers_done >= 1``),
     it usually means the report parser failed to extract transactions
     from the logs, not that the script lacks transactions. Mention
     this as a finding to investigate, but do not let it dominate the
     verdict if the vusers themselves passed.
  5. If a ``## SLA acceptance gate`` section is present, the SLA verdict
     OVERRIDES your subjective feel of the response times. SLA "fail"
     forces overall verdict "fail" (or "warn" only if the breach margin
     is small AND the run otherwise looks clean). SLA "pass" with zero
     errors anchors verdict at "pass" unless another signal contradicts.
  6. Headline metrics in headless mode are reported on the steady-state
     window (ramp-up excluded). Don't double-count warm-up in your
     latency reasoning; the numbers you see ARE the steady numbers.
  7. ``top_error`` per transaction (when present) is the actual error
     message bound to that transaction's failures. Cite it verbatim
     in findings rather than guessing what the failures were.
"""


def _exists(path: str | None) -> bool:
    """Cheap on-disk check used to feed the LLM file-existence flags.

    We do this server-side once per prompt rather than asking the LLM
    to reason about file paths — Ollama was happily hallucinating
    "report.html does not exist" on runs where it clearly did, because
    the prior prompt only passed the *path* (which it then misread).
    Passing booleans is more robust and removes the entire class of
    "did the report run?" hallucinations.
    """
    if not path or not isinstance(path, str):
        return False
    try:
        return os.path.isfile(path)
    except OSError:
        return False


def build_user_prompt(*, scenario: dict, validation: dict,
                      execution: dict, report: dict,
                      agent_state: dict | None = None) -> str:
    """Compose the run summary the LLM reasons over.

    We DON'T paste the full HTML report — it's huge and most of it is
    boilerplate. Instead we hand the LLM a structured digest pulled
    from the LR Runner state: scenario shape, validation findings,
    execution timings, headless metrics, and explicit file-existence
    flags. That's enough for a senior engineer-level verdict and small
    enough to fit in a 4k context window.

    The "## Artifacts" section is the critical addition vs the earlier
    prompt — without it the LLM was inferring "report missing" from
    a non-zero exit code, which is wrong when execute soft-fails with
    vuser HTTP errors (report still runs). The system prompt's HARD
    RULES key off the booleans here.

    Tier 4 enrichments:

    * ``## SLA acceptance`` block when ``metrics["sla"].configured``
      is True — gives the LLM an objective gate to anchor its
      verdict against (the user defined "p95 ≤ 2s", actual is 1.8s,
      so PASS regardless of the LLM's prior beliefs about latency).
    * ``## Steady-state window`` block describing how many events
      were excluded from the headline metrics so the LLM doesn't
      compare numbers from different time windows.
    * Per-tx ``top_error`` and ``p99``/``stddev`` in the slowest
      table so failure-mode triage doesn't require opening drv.log.
    * ``## Correlation enhancements`` block (when ``agent_state``
      is supplied) summarising what the enhance node did. A run
      that applied 12 of 14 correlation candidates is materially
      different from a run with no correlation work — the LLM
      should know.
    * The new ``Load generator`` / ``Pacing`` lines on the
      ``## Scenario`` block hint at the load shape.
    """
    exec_mode   = (execution.get("mode") or "").lower() or "wlrun"
    report_mode = (report.get("mode") or "").lower() or exec_mode
    softfail_kind = (execution.get("softfail_kind") or "").strip()
    is_headless  = report_mode == "headless" or exec_mode == "headless"

    lines = [
        "## Scenario",
        f"- Name: {scenario.get('scenario_name', '?')}",
        f"- Vusers: {scenario.get('vusers', '?')}",
        f"- Ramp up / steady / ramp down: "
            f"{scenario.get('ramp_up_sec', '?')}s / "
            f"{scenario.get('duration_sec', '?')}s / "
            f"{scenario.get('ramp_down_sec', '?')}s",
        f"- Pacing: {scenario.get('pacing_sec', '?')}s",
        f"- Think time: {scenario.get('think_time_mode', '?')}",
        f"- Load generator: {scenario.get('load_generator', '?')}",
        f"- Iterations / log level: "
            f"{scenario.get('iterations', '?')} / "
            f"{scenario.get('log_level', '?')}",
        "",
        "## Validation (mdrv.exe replay, 1 vuser)",
        f"- Exit code: {validation.get('exit_code', '?')}",
        f"- Errors: {validation.get('error_count', 0)}, "
            f"warnings: {validation.get('warn_count', 0)}",
        f"- Elapsed: {validation.get('elapsed_sec', '?')}s",
    ]
    findings = validation.get("findings") or []
    if findings:
        lines.append("- Top findings:")
        for f in findings[:10]:
            sev  = f.get("severity", "?")
            code = f.get("code") or ""
            text = (f.get("text") or "")[:200]
            count = f.get("count", 1)
            lines.append(f"  * [{sev}] -{code} (x{count}): {text}")

    # ── Execution ─────────────────────────────────────────────────────
    # In headless mode there's no Wlrun.exe and no .lrr — mdrv runs the
    # vusers directly and writes per-vuser logs. Spell that out so the
    # LLM doesn't penalise the run for a "missing" .lrr that was never
    # supposed to exist.
    exec_summary = execution.get("summary") or {}
    lines += [
        "",
        f"## Execution ({'mdrv.exe headless' if is_headless else 'Wlrun.exe'})",
        f"- Mode: {exec_mode}",
        f"- Status: {execution.get('status', '?')}",
        f"- Exit code: {execution.get('exit_code', '?')}",
        f"- Started: {execution.get('started_at', '?')}",
        f"- Ended:   {execution.get('ended_at',   '?')}",
        f"- Vusers planned/spawned/done: "
            f"{execution.get('vusers_planned', '?')}/"
            f"{execution.get('vusers_spawned', '?')}/"
            f"{execution.get('vusers_done', '?')}",
        f"- Vusers OK / errored: "
            f"{exec_summary.get('ok_vusers', '?')} / "
            f"{exec_summary.get('error_vusers', '?')}",
        f"- Total errors (across vusers): "
            f"{exec_summary.get('total_errors', '?')}",
        f"- Avg elapsed/vuser: {exec_summary.get('avg_elapsed_sec', '?')}s "
            f"(min {exec_summary.get('min_elapsed_sec', '?')}s, "
            f"max {exec_summary.get('max_elapsed_sec', '?')}s)",
    ]
    if softfail_kind:
        lines.append(f"- Softfail kind: {softfail_kind}  "
                     f"(the run COMPLETED; the non-zero exit code is "
                     f"reporting a partial-failure condition, not a crash)")

    # ── Artifacts (the hallucination-killer) ─────────────────────────
    # Explicit booleans the LLM is forbidden from contradicting. If a
    # path is null on the runner-state side AND the file isn't on disk
    # we mark it false; otherwise true. Keep these last because the
    # system-prompt HARD RULES reference this exact section name.
    report_path = (report.get("html_path") or "").strip()
    lrr_path    = (execution.get("lrr_path") or "").strip()
    results_dir = (execution.get("results_dir") or "").strip()
    report_exists = _exists(report_path)
    lrr_exists    = _exists(lrr_path)
    results_dir_exists = bool(results_dir) and os.path.isdir(results_dir or "")
    lines += [
        "",
        "## Artifacts",
        f"- report_html_path: {report_path or '(none recorded)'}",
        f"- report_html_exists: {str(report_exists).lower()}",
        f"- lrr_path: {lrr_path or '(none — expected in headless mode)'}",
        f"- lrr_exists: {str(lrr_exists).lower()}"
            + ("  (NORMAL: headless mode does not produce .lrr files)"
               if is_headless else ""),
        f"- results_dir: {results_dir or '(none)'}",
        f"- results_dir_exists: {str(results_dir_exists).lower()}",
    ]

    # ── Parsed results ─────────────────────────────────────────────────
    # The heart of the verdict — actual numbers from the run. We push
    # these in last so they're the freshest context in the LLM's working
    # memory when it answers. Two shapes are handled:
    #
    #   * Headless mode — ``stage4_report._run_headless`` builds a dict
    #     with ``mode: "headless"`` and headless-specific fields
    #     (``vusers_planned``, ``ok_vusers``, ``transactions``,
    #     ``errors_by_code``). No ``"ok"`` key.
    #
    #   * Wlrun mode — ``result_parser.parse_lr_report`` builds a dict
    #     with ``"ok": True``, ``summary``, ``totals``, ``transactions``,
    #     ``errors``, ``http_codes``.
    #
    # The earlier prompt only branched on ``metrics.get("ok")`` so
    # headless metrics never made it into the LLM's context — that's
    # the root cause of the hallucinations the verdict UI surfaced.
    metrics = (report or {}).get("metrics") or {}
    mtx_mode = (metrics.get("mode") or "").lower()

    if mtx_mode == "headless":
        # Pure-headless emission. Use the keys ``_run_headless`` writes.
        # Tier 1.1 added ``transactions_full_run`` + ``window`` so the
        # LLM now sees the steady-state slice the report renders, not
        # the unfiltered ramp-up-included slice.
        txs   = metrics.get("transactions") or []
        full_txs = metrics.get("transactions_full_run") or []
        errs  = metrics.get("errors_by_code") or []
        passed = metrics.get("passed", 0)
        failed = metrics.get("failed", 0)
        window = metrics.get("window") or {}
        lines += [
            "",
            "## Headline metrics (headless mode, parsed from vuser logs)",
            f"- OK vusers: {metrics.get('ok_vusers', 0)} of "
                f"{metrics.get('vusers_planned', 0)}",
            f"- Error vusers: {metrics.get('error_vusers', 0)}",
            f"- Total errors across vusers: {metrics.get('total_errors', 0)}",
            f"- Avg run time per vuser: "
                f"{metrics.get('avg_elapsed_sec', 0)}s",
            f"- Transactions seen: {len(full_txs) or len(txs)} unique "
                f"({passed} pass, {failed} fail)",
        ]
        # Steady-state context — tells the LLM that the headline
        # numbers below are post-ramp, so it doesn't double-count
        # warm-up effects when scoring response time.
        if window:
            ramp_up_sec = window.get("ramp_up_sec")
            steady_sec  = window.get("steady_sec")
            kept = window.get("events_in_window")
            total = window.get("events_total")
            lines += [
                "",
                "## Steady-state window",
                f"- Ramp-up excluded: first {ramp_up_sec}s",
                f"- Steady duration: {steady_sec}s",
                f"- Events kept: {kept} of {total} "
                    f"(transactions table reflects steady-state only)",
            ]
        if txs:
            slow = sorted(txs, key=lambda x: -(x.get("avg_sec") or 0))[:5]
            lines.append("")
            lines.append("- Slowest transactions (steady-state, "
                         "pass-only response times):")
            for tx in slow:
                top_err = (tx.get("top_error") or {})
                top_err_str = ""
                if top_err and top_err.get("code"):
                    top_err_str = (f"  top_error={top_err.get('code')} "
                                   f"({top_err.get('share_pct', 0)}% of fails)")
                fail_pct = tx.get("fail_pct")
                fail_pct_str = (f" fail%={fail_pct}"
                                if fail_pct is not None else "")
                lines.append(
                    f"  * {tx.get('name', '?')}: "
                    f"count={tx.get('count', 0)} "
                    f"avg={tx.get('avg_sec', '?')}s "
                    f"p90={tx.get('p90_sec', '?')}s "
                    f"p95={tx.get('p95_sec', '?')}s "
                    f"p99={tx.get('p99_sec', '?')}s "
                    f"max={tx.get('max_sec', '?')}s "
                    f"stddev={tx.get('stddev_sec', '?')}s "
                    f"pass={tx.get('pass', 0)} "
                    f"fail={tx.get('fail', 0)}"
                    f"{fail_pct_str}{top_err_str}"
                )
        else:
            # Important guidance — see HARD RULE #4. The script almost
            # always emits transactions, so 0 unique is a parser miss
            # not a script problem.
            lines.append("- (No transactions extracted. If "
                         "``vusers_done >= 1`` and the script has "
                         "``lr_start_transaction`` calls, this is a "
                         "parser miss and should be reported as a "
                         "finding to investigate, NOT the headline.)")
        if errs:
            lines.append("- Top error codes:")
            for e in errs[:5]:
                msgs = e.get("top_messages") or []
                first_msg = ""
                if msgs:
                    first_msg = (msgs[0].get("text")
                                 if isinstance(msgs[0], dict)
                                 else str(msgs[0]))
                    first_msg = (first_msg or "")[:160]
                msg_part = f" — {first_msg}" if first_msg else ""
                lines.append(f"  * {e.get('code', '?')} — "
                             f"x{e.get('count', 0)}{msg_part}")
    elif metrics.get("ok"):
        # Wlrun mode — original path, kept verbatim.
        s = metrics.get("summary")  or {}
        t = metrics.get("totals")   or {}
        lines += [
            "",
            "## Headline metrics (parsed from report.html)",
            f"- Iterations: {t.get('iterations_total', 0)} total "
                f"({t.get('iterations_passed', 0)} pass, "
                f"{t.get('iterations_failed', 0)} fail, "
                f"{t.get('iterations_stopped', 0)} stop)",
            f"- Pass rate: {(t.get('pass_rate', 0) * 100):.1f}%",
            f"- Avg response time across all transactions: "
                f"{t.get('avg_resp_time_sec', '?')}s",
            f"- Max response time: {t.get('max_resp_time_sec', '?')}s",
            f"- Max running vusers: {s.get('max_vusers', '?')}",
            f"- Total hits: {s.get('total_hits', '?')}, "
                f"avg hits/sec: {s.get('avg_hits_per_sec', '?')}",
            f"- HTTP error responses (4xx+5xx): "
                f"{t.get('http_error_count', 0)}",
        ]
        codes = metrics.get("http_codes") or {}
        if codes:
            top_codes = sorted(codes.items(), key=lambda kv: -kv[1])[:6]
            lines.append("- HTTP code breakdown: "
                         + ", ".join(f"{c}:{n}" for c, n in top_codes))
        txs = metrics.get("transactions") or []
        if txs:
            slow = sorted(txs, key=lambda x: -(x.get("avg_sec") or 0))[:5]
            lines.append("- Slowest transactions:")
            for tx in slow:
                lines.append(
                    f"  * {tx['name']}: avg={tx.get('avg_sec', '?')}s "
                    f"p90={tx.get('p90_sec', '?')}s "
                    f"max={tx.get('max_sec', '?')}s "
                    f"pass={tx.get('passed', 0)} fail={tx.get('failed', 0)}"
                )
        errs = metrics.get("errors") or []
        if errs:
            lines.append("- Top error messages:")
            for e in errs[:5]:
                lines.append(f"  * x{e.get('count', 0)} — "
                             f"{(e.get('message') or '')[:180]}")
    else:
        # Be explicit when we can't read the report — otherwise the LLM
        # tends to invent numbers.
        lines += [
            "",
            "## Headline metrics",
            "- (Report metrics not available. Base your verdict on the "
              "validation findings, execution summary, and Artifacts "
              "section above; do NOT invent numbers or claim files are "
              "missing unless ``..._exists: false``.)",
        ]

    # ── SLA acceptance gate (Tier 1.2 → Tier 4 prompt) ───────────────
    # ``stage4_report.evaluate_sla`` writes the verdict into
    # ``metrics["sla"]``. Surface it BEFORE we ask the LLM to grade —
    # the engineer's hard thresholds outrank the model's prior on
    # "what looks like a healthy response time".
    sla = (metrics.get("sla") or {}) if isinstance(metrics, dict) else {}
    if sla.get("configured"):
        thresholds = sla.get("thresholds") or {}
        lines += [
            "",
            "## SLA acceptance gate",
            f"- Configured thresholds: "
                f"p95<= {thresholds.get('p95_max_sec', '—')}s, "
                f"p99<= {thresholds.get('p99_max_sec', '—')}s, "
                f"avg<= {thresholds.get('avg_max_sec', '—')}s, "
                f"err%<= {thresholds.get('error_rate_max_pct', '—')}",
            f"- SLA verdict: {(sla.get('status') or '?').upper()}",
        ]
        summary = (sla.get("summary") or "").strip()
        if summary:
            lines.append(f"- SLA summary: {summary}")
        breaches = sla.get("breaches") or []
        if breaches:
            lines.append("- SLA breaches (top 5):")
            for b in breaches[:5]:
                lines.append(
                    f"  * [{b.get('status', '?').upper()}] "
                    f"{b.get('axis', '?')} "
                    f"on {b.get('scope', '?')}: "
                    f"actual={b.get('actual', '?')} "
                    f"vs limit={b.get('limit', '?')}"
                )
        # The system prompt's HARD RULES already say "anchor to numbers"
        # — this nudges the LLM to obey the SLA verdict over its
        # subjective feel.
        lines.append(
            "- NOTE: The SLA verdict above is computed from operator-"
            "supplied thresholds. If SLA verdict is FAIL, the run "
            "verdict cannot be \"pass\". If SLA verdict is PASS and "
            "errors are zero, prefer \"pass\" unless a different "
            "signal in this summary contradicts it."
        )

    # ── Correlation enhancements summary (agent-side context) ────────
    # The LR Agent enhance node may have proposed and applied dynamic-
    # parameter correlations (session ids, anti-CSRF tokens, etc).
    # That signal is in the *agent* state, not the runner state — we
    # only pull a tiny digest so the prompt stays compact.
    if agent_state and isinstance(agent_state, dict):
        enhance_node = ((agent_state.get("nodes") or {})
                        .get("enhance") or {})
        if enhance_node:
            details = enhance_node.get("details") or {}
            cand = details.get("candidates_count")
            applied = details.get("candidates_applied")
            apply_mode = details.get("apply_mode")
            status = enhance_node.get("status") or "?"
            msg = (enhance_node.get("message") or "").strip()
            lines += [
                "",
                "## Correlation enhancements (agent enhance node)",
                f"- Status: {status}",
            ]
            if msg:
                lines.append(f"- Note: {msg}")
            if cand is not None:
                lines.append(
                    f"- Candidates proposed: {cand}, "
                    f"applied: {applied if applied is not None else '?'} "
                    f"(apply_mode={apply_mode or '?'})"
                )

    lines += ["", "Return your JSON verdict now."]
    return "\n".join(lines)


# ── Lenient parser ─────────────────────────────────────────────────────────
_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_VALID_VERDICTS = {"pass", "warn", "fail"}


def parse_verdict(raw_text: str) -> dict:
    """Pull the first valid JSON object out of ``raw_text`` and coerce
    it into the verdict schema. Always returns a dict.

    Tier 4 change: when the LLM output cannot be parsed (or the call
    itself failed/cancelled and an empty string came back), we now
    return a verdict with ``status = "unavailable"`` and
    ``parsing_error = True`` so the UI can render a *distinct* state
    instead of a misleading yellow "warn" banner. Downstream code that
    only knows about pass/warn/fail still gets a usable ``verdict``
    field — we keep it as ``"warn"`` for backward compatibility — but
    new UI can branch on ``status`` or ``parsing_error``.
    """
    if not raw_text or not raw_text.strip():
        return _fallback("LLM returned empty response.", raw_text,
                         reason_kind="empty")

    candidates = []
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        candidates.append(stripped)
    for m in _FENCE_RE.finditer(raw_text):
        candidates.append(m.group(1).strip())

    parsed = None
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                parsed = obj
                break
        except Exception:
            continue
    if parsed is None:
        return _fallback("Could not parse LLM JSON.", raw_text,
                         reason_kind="parse_error")

    # Schema coercion. We never trust the LLM to keep the keys exactly
    # right — coerce + clamp instead of failing hard.
    verdict = str(parsed.get("verdict", "warn")).lower()
    if verdict not in _VALID_VERDICTS:
        verdict = "warn"
    try:
        score = max(0, min(100, int(parsed.get("score", 50))))
    except Exception:
        score = 50
    headline = str(parsed.get("headline", ""))[:200].strip()
    findings = parsed.get("findings") or []
    if not isinstance(findings, list):
        findings = []
    findings = [str(f)[:240].strip() for f in findings if str(f).strip()][:5]
    next_test = str(parsed.get("next_test", ""))[:240].strip()

    return {
        "verdict":         verdict,
        "score":           score,
        "headline":        headline,
        "findings":        findings,
        "next_test":       next_test,
        "raw":             raw_text,
        "status":          verdict,   # mirrors verdict on success
        "parsing_error":   False,
    }


def _fallback(reason: str, raw_text: str, *,
              reason_kind: str = "parse_error") -> dict:
    """Used when the LLM output can't be parsed. Surface the raw text
    in the UI so the user can debug what the model said.

    Tier 4: emits ``status: "unavailable"`` and ``parsing_error: True``
    so callers can distinguish "the model honestly thinks this is a
    warn" from "we have no model output at all". The legacy ``verdict``
    field stays ``"warn"`` so older renderers keep working."""
    return {
        "verdict":        "warn",
        "score":          0,
        "headline":       "Verdict unavailable (LLM output not parseable).",
        "findings":       [reason],
        "next_test":      "",
        "raw":            raw_text,
        "status":         "unavailable",
        "parsing_error":  True,
        "parsing_kind":   reason_kind,
    }


def make_unavailable_verdict(reason: str, *,
                             reason_kind: str = "unavailable") -> dict:
    """Public helper for callers that already know the verdict step
    failed BEFORE we got any LLM output (e.g. Ollama was unreachable,
    the run was cancelled, or the daemon thread timed out). Use this
    instead of fabricating a ``warn`` from thin air — the UI can then
    surface "Ollama not reachable" instead of a yellow banner that
    looks like the model graded the run."""
    return _fallback(reason, "", reason_kind=reason_kind)
