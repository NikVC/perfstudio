"""Configuration + prompt templates for the local AI assistant.

The whole package follows one rule: **prompts live here, not scattered
across handlers / UIs.** If the user wants a different naming style or
swaps the model, this is the only file they need to touch.

Backend choice
--------------
We target **Ollama** by default because it is the path of least
resistance on Windows / macOS / Linux for a local model. The API
surface we use is just two endpoints:

  * ``GET  /api/version``    → liveness check.
  * ``POST /api/generate``   → one-shot, non-streaming completion.

If a future user wants a different backend (vLLM, LM Studio,
text-generation-webui, OpenAI-compatible proxy, …) only ``client.py``
needs to change — the prompt templates and route handlers stay put.
"""

from __future__ import annotations

import os

# ── Connection settings (override via env vars when needed) ────────────────
OLLAMA_HOST  = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
# Picked so that smoke tests don't sit at the default 30s while waiting on
# a cold model load (first generate-call typically takes 10-30s while the
# weights load into RAM); subsequent calls run in ~1-3s.
# 60s was too tight in practice — a 7B model like qwen2.5-coder:7b can
# take 30-90s on first call (cold load), and ~5-15s once warm. We give
# it 180s so the verdict step doesn't silently time-out and confuse
# users. Override via OLLAMA_TIMEOUT_SEC=NN if you're on a faster GPU
# or running a smaller model.
OLLAMA_TIMEOUT_SEC = float(os.environ.get("OLLAMA_TIMEOUT_SEC", "180"))

# Default model. Choice rationale:
#   * qwen2.5-coder:7b — code-tuned, strong on JSON/XML/C, 128k ctx,
#     fits comfortably on 16-32GB RAM machines, CPU-acceptable.
#   * Override per-task via env or future per-task tuning.
DEFAULT_MODEL = os.environ.get("AI_ASSISTANT_MODEL", "qwen2.5-coder:7b")

# Sampling defaults. Low temperature because every assistant task here
# wants a single deterministic answer (variable name, classification,
# yes/no rationale) rather than creative output.
DEFAULT_TEMPERATURE = 0.15
DEFAULT_NUM_PREDICT = 220        # ≈ a couple of paragraphs / one JSON block


# ── Task registry ─────────────────────────────────────────────────────────
# Each task ships a SYSTEM prompt + a function that builds the USER prompt
# from the ``context`` dict. Keeping the two in lock-step here means we
# can iterate on prompts without touching handlers, UI code, or tests.
#
# The contract every task obeys:
#   * Model output MUST be parseable JSON (we never depend on prose
#     formatting in production code). The system prompt enforces that;
#     ``client._extract_first_json_object`` provides a forgiving parser
#     for cases where the model wraps the JSON in markdown fences.
#   * Required ``context`` keys are documented next to each task. The
#     route handler validates them before calling the model.

def _suggest_variable_name_prompt(ctx: dict) -> str:
    """Build the user message for ``suggest_variable_name``.

    Required context fields:
      value        — the literal string we want to give a name to
      method, url  — the request the literal appeared in (so the model
                     can pick a name that makes sense at the call site)

    Optional fields (all help the model but are not required):
      field        — where in the request the literal was found
                     (``url``, ``query``, ``header:Authorization``,
                     ``body.data.token``, ``cookie:JSESSIONID``, …)
      source_url   — the URL of the response that produced the value,
                     when the dependency analyser found one
      source_field — the JSON path / regex group in the source response

    Output JSON the model MUST emit::
      { "name": "<snake_case identifier>",
        "rationale": "<one short sentence>" }
    """
    return (
        "I'm correlating a load-test recording. A dynamic value has been "
        "detected in a request and I need a short variable name for it.\n\n"
        f"Value: {ctx.get('value', '(unknown)')}\n"
        f"Request: {ctx.get('method', 'GET')} {ctx.get('url', '(unknown)')}\n"
        f"Found in: {ctx.get('field', '(unspecified)')}\n"
        + (f"Source response URL: {ctx['source_url']}\n"
           if ctx.get("source_url") else "")
        + (f"Source response field: {ctx['source_field']}\n"
           if ctx.get("source_field") else "")
        + "\nReturn ONE JSON object with keys 'name' and 'rationale'. "
          "The name must be lowercase snake_case, 1-3 words, "
          "describing what the value REPRESENTS (e.g. 'csrf_token', "
          "'session_id', 'order_id') — NOT generic placeholders like "
          "'value1' or 'token1'. No prose, no markdown fences, just JSON."
    )


TASKS: dict[str, dict] = {
    "suggest_variable_name": {
        "system": (
            "You are a senior performance test engineer reviewing correlation "
            "candidates. You always reply with exactly one JSON object — no "
            "prose, no markdown, no commentary. The JSON has keys 'name' "
            "(snake_case, 1-3 words) and 'rationale' (one short sentence)."
        ),
        "build_user": _suggest_variable_name_prompt,
        # Required context keys; handler returns a clean 400 if missing.
        "required":  ("value",),
        "model":     DEFAULT_MODEL,
        # Per-task overrides — variable naming wants conservative sampling
        # (deterministic answers when the same value is asked twice).
        "temperature": 0.1,
        "num_predict": 80,
    },
}
