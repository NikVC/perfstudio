"""Node: validate — run mdrv.exe replay and route based on the result.

This is the first node where the agent has actual *decision* logic
worth calling out. After mdrv.exe runs, three outcomes are possible:

  1. **ok** — exit code 0, zero error findings. Proceed to execute.
  2. **soft-fail with retryable cause** — e.g. only timeout-related
     errors (-27728). Retry once with a longer mdrv timeout before
     giving up. Controlled by ``inputs.auto_retry_validate``.
  3. **hard-fail** — exit non-zero OR any non-timeout errors. Stop
     the pipeline; the user must fix the script before re-running.

The repair-strategy lookup is deliberately a tiny rule table here;
when Phase C lands the table is what the LLM gets to choose from
(via tool-call style nodes)."""

from __future__ import annotations

from tools.lr_runner import shared as lrr_shared
from tools.lr_runner.steps import stage2_validate

from ..shared import append_trace, mark_node


# LR error codes the agent considers retryable. Timeouts come back
# clean after a longer wait; 5xxs and connection refused do not.
_RETRYABLE_CODES = {"27728", "27772", "27725"}

# HTTP response codes that prove the SCRIPT ran end-to-end and the
# *server* answered with a 4xx / 5xx / unexpected status. These are
# not script defects — they are real test signal that belongs in
# ``LR_report.html``, not a reason to halt the agent before the
# execute stage runs.
#
# Treating them as warnings lets the pipeline progress to
# execute → report → verdict so the user actually gets the per-URL
# failure breakdown they need to fix correlation gaps. The findings
# are still surfaced on the validate card with full counts + URL
# previews so the user immediately sees why some transactions
# fail without having to crack open the drv.log file.
#
# Lookup of every code we treat this way:
#   -26627  HTTP Status-Code=4xx for URL (server rejected the request)
#   -26628  HTTP Status-Code=5xx for URL (server-side fault)
#   -26630  HTTP Status-Code= (no status line)
#   -26607  Connection or response failure short of a TCP-level error
#   -26612  Body did not contain expected text / pattern miss
#   -26615  ContentCheck failed
#   -26622  HTTP/SSL handshake failure mid-session
_HTTP_RUNTIME_CODES = {
    "26627", "26628", "26630", "26607",
    "26612", "26615", "26622",
}

# Maximum number of times this node will re-run before declaring
# hard-fail. Counts BOTH the initial attempt and the retry.
MAX_ATTEMPTS = 2

# Tier 5.1: the retry path actually extends the mdrv wall-clock cap.
# Earlier the message said "longer timeout" but the timeout passed to
# stage2_validate was identical, so a 600 s timeout that fired once
# would just fire again. We now multiply on each subsequent attempt
# (1× → 1.5× → 2× …) up to a hard ceiling, which gives a stuck server
# more breathing room without unbounded wait.
_VALIDATE_RETRY_BACKOFF = 1.5
_VALIDATE_TIMEOUT_CEILING_SEC = 1800   # 30 min ceiling


def _retry_timeout_for(attempt_no: int) -> int:
    """Return the mdrv wall-clock cap for ``attempt_no`` (1-indexed).
    Attempt 1 uses the stage-2 default; subsequent attempts multiply
    by :data:`_VALIDATE_RETRY_BACKOFF` per attempt and clamp to
    :data:`_VALIDATE_TIMEOUT_CEILING_SEC`."""
    from tools.lr_runner.steps import stage2_validate as _s2
    base = int(getattr(_s2, "REPLAY_TIMEOUT_SEC", 600) or 600)
    if attempt_no <= 1:
        return base
    bumped = base * (_VALIDATE_RETRY_BACKOFF ** (attempt_no - 1))
    return int(min(bumped, _VALIDATE_TIMEOUT_CEILING_SEC))


def _categorise(findings: list[dict]) -> tuple[bool, bool, list[str]]:
    """Return ``(only_retryable, only_http_runtime, unique_error_codes)``.

    * ``only_retryable``    — all errors are timeouts / transient codes
      and a single retry has a real chance of clearing them.
    * ``only_http_runtime`` — all errors are HTTP response codes the
      *server* produced. The script itself ran successfully, so the
      agent should keep going (with a warning) rather than halt.
    * ``unique_error_codes`` — sorted set used in user-facing messages.
    """
    err_codes = sorted({(f.get("code") or "")
                        for f in findings
                        if f.get("severity") == "error" and (f.get("code") or "")})
    if not err_codes:
        return False, False, []
    only_retryable    = all(c in _RETRYABLE_CODES for c in err_codes)
    only_http_runtime = all(c in _HTTP_RUNTIME_CODES for c in err_codes)
    return only_retryable, only_http_runtime, err_codes


def _collect_http_failing_urls(findings: list[dict]) -> list[dict]:
    """Pull a compact ``{code, line, url, count}`` summary out of the
    HTTP-runtime findings so the UI can list which URLs failed without
    asking the user to read the raw log. Keeps the top 10 to bound
    state.json size — the full list is on disk under the replay log."""
    rows = []
    seen = set()
    for f in findings:
        code = f.get("code") or ""
        if code not in _HTTP_RUNTIME_CODES:
            continue
        text = f.get("text") or ""
        # Pull the first "https?://…" substring out of the finding text
        # so the UI has a clickable URL instead of the whole mdrv
        # message. Defensive — if no URL is found we still surface the
        # truncated finding text.
        url = ""
        for token in text.split('"'):
            t = token.strip()
            if t.startswith(("http://", "https://")):
                url = t.split()[0]
                break
        key = (code, url or text[:120])
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "code":  code,
            "line":  f.get("line"),
            "url":   url,
            "count": f.get("count", 1),
            "text":  text[:240],
        })
        if len(rows) >= 10:
            break
    return rows


def run(state: dict) -> dict:
    auto_retry = (state.get("inputs") or {}).get("auto_retry_validate", True)

    # Track per-run attempt count in the node's own details (the
    # global state.attempts counter incremented by mark_node also
    # works, but per-detail is clearer for the UI).
    node_state = state["nodes"]["validate"]
    attempt_no = node_state.get("attempts", 0) + 1

    # Tier 5.1: actually pass a longer mdrv timeout on retry attempts.
    # First attempt uses stage2_validate's default; second+ attempts
    # multiply by 1.5×/attempt up to a 1800 s ceiling so the message
    # "Retrying with longer timeout" no longer lies.
    timeout_for_attempt = _retry_timeout_for(attempt_no)

    mark_node(state, "validate", "running",
              f"Running mdrv.exe (attempt {attempt_no}/{MAX_ATTEMPTS}, "
              f"timeout {timeout_for_attempt}s)…")

    lrr_state = lrr_shared.load_state()
    result = stage2_validate.run(
        lrr_state, timeout_sec_override=timeout_for_attempt,
    )
    lrr_shared.save_state(lrr_state)

    if result.get("ok"):
        v = lrr_state.get("validation") or {}
        mark_node(state, "validate", "ok",
                  result.get("message") or "Replay clean.",
                  error_count=v.get("error_count"),
                  warn_count=v.get("warn_count"),
                  elapsed_sec=v.get("elapsed_sec"),
                  attempts=attempt_no)
        return {}

    # Failure path. Look at findings and decide whether to retry,
    # tolerate, or halt.
    v = lrr_state.get("validation") or {}
    findings = v.get("findings") or []
    only_retryable, only_http_runtime, codes = _categorise(findings)

    can_retry = (
        auto_retry
        and only_retryable
        and attempt_no < MAX_ATTEMPTS
        and not result.get("skipped")
    )

    if can_retry:
        next_timeout = _retry_timeout_for(attempt_no + 1)
        append_trace(
            state, "agent.decision",
            f"Validate failed with only retryable codes "
            f"({', '.join('-'+c for c in codes)}). "
            f"Retrying (attempt {attempt_no + 1}) with mdrv timeout "
            f"bumped to {next_timeout}s.",
            node="validate",
            details={"codes": codes, "retried": True,
                     "next_timeout_sec": next_timeout},
        )
        # Tier 5.1: the message now matches the behaviour. The
        # bumped timeout is read on the recursive call's first line
        # (``_retry_timeout_for(attempt_no)`` above).
        mark_node(state, "validate", "pending",
                  f"Retrying with mdrv timeout {next_timeout}s "
                  f"(was {timeout_for_attempt}s)…")
        return run(state)

    # HTTP-runtime soft-fail path. The script ran end-to-end, the
    # server just returned 4xx/5xx for one or more URLs (typically a
    # correlation gap — a session token / cart-id the recording bound
    # to is no longer valid). Surface the findings on the validate
    # card BUT keep going — the user wants to see the full per-URL
    # breakdown in ``LR_report.html``, not a pipeline halt that hides
    # the 10+ passing transactions before the first 4xx.
    if only_http_runtime and not result.get("skipped"):
        failing_urls = _collect_http_failing_urls(findings)
        n_err = v.get("error_count") or len(findings)
        # Build a one-line headline the UI can render in the validate
        # card — concise enough for a banner, detailed enough to point
        # the user at the exact correlation gap to fix.
        first_url = failing_urls[0]["url"] if failing_urls else ""
        url_hint  = f" First failing URL: {first_url}" if first_url else ""
        msg = (
            f"Replay surfaced {n_err} HTTP error(s) "
            f"({', '.join('-'+c for c in codes)}) but the script ran "
            f"end-to-end. Pipeline continues; review failing URLs in "
            f"LR_report.html and apply more correlations if needed."
            f"{url_hint}"
        )
        append_trace(
            state, "agent.decision",
            f"Validate has only HTTP runtime errors ({', '.join('-'+c for c in codes)}); "
            f"treating as warning and proceeding to execute. "
            f"{len(failing_urls)} unique failing URL(s) captured.",
            node="validate",
            details={"codes": codes, "softfail": True,
                     "http_runtime_failures": len(failing_urls)},
        )
        # Status ``ok`` keeps the agent.runner from flagging the run
        # as failed, but we stash the full failure context in the
        # node details so the UI can render a yellow caveat banner
        # ("Validate passed with warnings — N HTTP errors detected").
        mark_node(state, "validate", "ok", msg,
                  error_count=v.get("error_count"),
                  warn_count=v.get("warn_count"),
                  elapsed_sec=v.get("elapsed_sec"),
                  codes=codes,
                  attempts=attempt_no,
                  softfail_kind="http_runtime",
                  http_failing_urls=failing_urls,
                  findings=findings[:10])
        return {}

    # Hard fail — surface why we didn't retry so the user understands.
    why_not = []
    if not auto_retry:                    why_not.append("auto-retry disabled in inputs")
    if not only_retryable:                why_not.append(f"non-retryable codes present: {','.join('-'+c for c in codes)}")
    if attempt_no >= MAX_ATTEMPTS:        why_not.append(f"max attempts ({MAX_ATTEMPTS}) reached")
    msg = (result.get("message") or "Replay failed.") + \
          f"  Not retrying because: {'; '.join(why_not) or 'unknown'}."
    # Surface the first ~10 structured findings into the agent state so
    # the UI can show "what failed" inline (failing URL + line + code)
    # instead of forcing the user to crack open the log file. The full
    # set is always on disk under LR_RUNNER_REPLAY_LOG_DIR.
    findings_preview = findings[:10]
    mark_node(state, "validate", "error", msg,
              error_count=v.get("error_count"),
              warn_count=v.get("warn_count"),
              codes=codes,
              attempts=attempt_no,
              retry_blocked_by=why_not,
              findings=findings_preview)
    return {"_halt": True}
