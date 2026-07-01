"""Node: verdict — Ollama writes a pass/fail summary of the run.

We feed the LLM a structured digest (NOT the full HTML report — it's
too long and most of it is boilerplate). Ollama returns JSON with
verdict / score / headline / findings / next_test, and we stash it
into state.verdict for the UI.

If Ollama isn't reachable (server down, model not pulled, timeout),
the node degrades to ``skipped`` rather than failing the whole run —
the test results are already on disk; the verdict is just narration.

Tier 3 (cancel-aware): the Ollama call can take up to 240 s on a
cold-loaded 7B model. Without cancel-awareness the user's "Stop run"
click waits the full 240 s before the agent thread actually exits.
We now run the generate() call on a daemon worker thread and poll
the runner's cancel flag every 0.5 s while waiting — clicking
cancel during a slow verdict drops out within half a second."""

from __future__ import annotations

import threading
import time

from tools.ai_assistant import client as ollama_client, shared as ai_shared
from tools.lr_runner import shared as lrr_shared

from ..shared import append_trace, mark_node
from ..verdict_prompt import (
    SYSTEM_PROMPT,
    build_user_prompt,
    make_unavailable_verdict,
    parse_verdict,
)


# How long we wait between cancel-flag polls. Short enough that the
# user perceives a near-instant cancel (the runner-thread loop sleeps
# in ~250 ms ticks), long enough that we don't spin the CPU on a
# tight Event.is_set() loop. 500 ms is the same cadence ``execute``
# already uses for its mid-stage progress.
_CANCEL_POLL_INTERVAL = 0.5

# Hard deadline ceiling — matches the ``timeout=240.0`` we pass to
# ollama_client.generate(). If the worker is stuck past this, the
# Ollama HTTP timeout will eventually return; we just stop waiting
# and surface the timeout message.
_OLLAMA_HARD_DEADLINE = 240.0


def _ai_ready() -> tuple[bool, str]:
    """Quick liveness probe. Returns ``(ready, why_not)``. We DON'T
    fail the verdict node just because Ollama is down — we mark it
    'skipped' so the user still sees their test results."""
    try:
        h = ollama_client.health()
    except Exception as exc:
        return False, f"AI health check raised: {exc}"
    if not h.get("ok"):
        return False, h.get("error") or "Ollama unreachable."
    if not h.get("model_loaded"):
        return False, (f"Default model '{h.get('default_model')}' not pulled. "
                       f"Run `ollama pull {h.get('default_model')}` and retry.")
    return True, ""


def _generate_with_cancel(
    *,
    model: str,
    prompt: str,
    cancel_flag: threading.Event | None,
) -> dict:
    """Call ``ollama_client.generate`` on a daemon thread and return
    its result, polling ``cancel_flag`` every
    ``_CANCEL_POLL_INTERVAL`` seconds.

    Returns one of:

    * The dict ``ollama_client.generate`` returned (success or
      structured failure — same shape as the direct call).
    * ``{"ok": False, "cancelled": True, "error": "..."}`` when the
      user cancelled while we were waiting.
    * ``{"ok": False, "error": "..."}`` if the worker thread is
      still running past ``_OLLAMA_HARD_DEADLINE`` — should be
      unreachable in practice (the inner HTTP timeout is the same)
      but kept as a belt-and-braces guard against a bug in the
      Ollama client that fails to honour ``timeout=``.

    The worker thread is daemonic; if we abandon it (cancel /
    deadline) it finishes silently in the background and its
    result is dropped. That's the right tradeoff — abandoning a
    stuck Ollama call is exactly what a perf engineer expects when
    they cancel the run."""
    box: dict = {}

    def _do_call() -> None:
        try:
            box["result"] = ollama_client.generate(
                model,
                prompt,
                system=SYSTEM_PROMPT,
                temperature=0.15,        # tight; consistent verdicts
                num_predict=420,         # JSON + a few findings
                timeout=_OLLAMA_HARD_DEADLINE,
            )
        except Exception as exc:        # noqa: BLE001 — defensive
            # Don't let an exception inside the Ollama client crash
            # the worker thread silently — surface it as a structured
            # failure so the verdict node can show the user.
            box["result"] = {
                "ok": False,
                "error": f"Ollama client raised: {type(exc).__name__}: {exc}",
                "model": model,
            }

    t = threading.Thread(target=_do_call, name="verdict-ollama",
                         daemon=True)
    t.start()

    deadline = time.monotonic() + _OLLAMA_HARD_DEADLINE + 5.0
    while True:
        # The inner sleep is ``thread.join(timeout)`` rather than
        # ``time.sleep`` so we wake up the *moment* the call returns
        # (no extra latency from a sleep that just expired).
        t.join(_CANCEL_POLL_INTERVAL)
        if "result" in box:
            return box["result"]
        if cancel_flag is not None and cancel_flag.is_set():
            return {
                "ok": False,
                "cancelled": True,
                "error": "Cancelled before Ollama responded.",
                "model": model,
            }
        if time.monotonic() > deadline:
            return {
                "ok": False,
                "error": (f"Verdict worker did not return within "
                          f"{_OLLAMA_HARD_DEADLINE:.0f}s. The Ollama "
                          f"HTTP call's own timeout should have fired "
                          f"by now — check ollama_client.generate."),
                "model": model,
            }


def run(state: dict, *,
        cancel_flag: threading.Event | None = None) -> dict:
    mark_node(state, "verdict", "running", "Asking Ollama for a verdict…")

    # Bail early if the user clicked cancel between the previous
    # node and us. Saves the round-trip to Ollama's /api/version.
    if cancel_flag is not None and cancel_flag.is_set():
        mark_node(state, "verdict", "skipped",
                  "Verdict skipped — run cancelled.")
        # Tier 4: emit a structured ``unavailable`` verdict instead of
        # a free-form placeholder dict — the UI can branch on
        # ``status == "unavailable"`` to render a distinct banner.
        state["verdict"] = {
            **make_unavailable_verdict(
                "User cancelled the agent run before the verdict step "
                "started.",
                reason_kind="cancelled_pre_call",
            ),
            "model": None,
            "headline": "Verdict skipped — run cancelled.",
        }
        return {}

    ready, why_not = _ai_ready()
    if not ready:
        mark_node(state, "verdict", "skipped",
                  f"Skipped — {why_not}")
        # Tier 4: ``unavailable`` (Ollama down / model missing) is a
        # different state than a model-emitted "warn". Surface the
        # distinction so the UI can show "Verdict unavailable —
        # Ollama not reachable" instead of a yellow banner.
        state["verdict"] = {
            **make_unavailable_verdict(why_not,
                                       reason_kind="ollama_unavailable"),
            "model": None,
            "headline": "Verdict unavailable — Ollama not reachable.",
        }
        # Verdict is non-blocking — don't halt the pipeline.
        return {}

    lrr_state = lrr_shared.load_state()
    prompt = build_user_prompt(
        scenario   = lrr_state.get("scenario")   or {},
        validation = lrr_state.get("validation") or {},
        execution  = lrr_state.get("execution")  or {},
        report     = lrr_state.get("report")     or {},
        # Tier 4: pass the agent state so the prompt can include the
        # enhance node's correlation summary alongside the runner-side
        # scenario / validation / execution / report digest.
        agent_state= state,
    )

    # Use the user-chosen model, or fall back to the AI assistant
    # default. The default is small + code-tuned which is fine for
    # short structured verdicts.
    model = (state.get("inputs") or {}).get("ollama_model") or ai_shared.DEFAULT_MODEL

    # Tier 3: run the call on a worker thread so we can honour the
    # runner's cancel flag every ~500 ms instead of blocking up to
    # 240 s on a single ``ollama_client.generate`` call. The
    # signature still feels synchronous to this node — the worker
    # is just a cancel-poll wrapper.
    result = _generate_with_cancel(
        model=model, prompt=prompt, cancel_flag=cancel_flag,
    )

    # Cancellation path — distinct from "Ollama failed". We mark the
    # node ``skipped`` (not ``error``) so the runner doesn't surface
    # this as a stage failure; the run was simply terminated by the
    # user before this step could complete.
    if result.get("cancelled"):
        mark_node(state, "verdict", "skipped",
                  "Verdict skipped — cancelled while waiting on Ollama.")
        # Tier 4: emit ``status: "unavailable"`` so the UI shows a
        # neutral grey "cancelled" banner rather than a misleading
        # yellow "warn" verdict.
        state["verdict"] = {
            **make_unavailable_verdict(
                "The Ollama generate call was abandoned when the user "
                "clicked Cancel. The worker thread completes silently "
                "in the background; its result is dropped.",
                reason_kind="cancelled_mid_call",
            ),
            "model":   model,
            "headline":
                "Verdict cancelled while waiting on Ollama.",
        }
        return {}
    if not result.get("ok"):
        err = (result.get("error") or "").lower()
        # Render timeouts clearly — they're recoverable (just re-run
        # verdict) and very different from "Ollama is broken".
        if "timed out" in err or "timeout" in err:
            headline = (f"Verdict unavailable — Ollama call to "
                        f"'{model}' didn't respond within the timeout. "
                        f"This is common on first-call cold loads of "
                        f"large models. The test results are already "
                        f"saved; re-running the verdict (or warming "
                        f"the model with `ollama run {model}`) usually "
                        f"works.")
            findings = [
                "Ollama did not respond within the timeout window.",
                f"Model: {model}.",
                "The run's HTML report and per-vuser logs are still on disk.",
                "Action: re-run verdict, or `ollama run <model>` once to "
                "warm the cache.",
            ]
            kind = "ollama_timeout"
        else:
            headline = "Verdict unavailable — Ollama call failed."
            findings = [result.get("error") or "(no error message)"]
            kind = "ollama_error"
        mark_node(state, "verdict", "skipped", headline)
        # Tier 4: ``status: "unavailable"`` lets the UI render a
        # distinct banner (e.g. "Verdict unavailable — Ollama
        # timeout") instead of a yellow "warn" that looks like the
        # model graded the run.
        state["verdict"] = {
            **make_unavailable_verdict(
                findings[0] if findings else "Ollama call failed.",
                reason_kind=kind,
            ),
            "model":    model,
            "headline": headline,
            "findings": findings,
        }
        return {}

    parsed = parse_verdict(result.get("response", ""))
    state["verdict"] = {
        **parsed,
        "model":         model,
        "elapsed_ms":    result.get("elapsed_ms", 0),
        "tokens_per_sec": result.get("tokens_per_sec", 0),
    }
    append_trace(state, "agent.verdict",
                 f"{parsed['verdict'].upper()} ({parsed['score']}/100) — "
                 f"{parsed['headline']}",
                 node="verdict",
                 details={"score": parsed["score"], "verdict": parsed["verdict"]})

    mark_node(state, "verdict", "ok",
              f"{parsed['verdict'].upper()} ({parsed['score']}/100) — "
              f"{parsed['headline']}",
              verdict=parsed["verdict"], score=parsed["score"],
              headline=parsed["headline"],
              findings=parsed["findings"],
              model=model)
    return {}
