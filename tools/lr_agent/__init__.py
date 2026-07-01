"""LoadRunner Pipeline Agent — a LangGraph-driven orchestrator for the
existing LR Runner pipeline plus an LLM-written verdict at the end.

What it does (Phase A — no recording yet)
-----------------------------------------
A single "Run pipeline" button drives the full lifecycle:

    import_script  → bring in the last correlated script (or upload one)
    scenario       → build the .lrs + bundle with default/agent-chosen values
    validate       → run mdrv.exe replay (gated; on failure the agent
                     decides between retry-with-longer-timeout or stop)
    execute        → kick off Wlrun.exe headless, monitor to completion
    report         → run analysisui.exe → HTML
    verdict        → Ollama reads the report metrics and writes a
                     1-paragraph pass/fail verdict + top findings

What's reused vs new
--------------------
* **REUSED**: every step under ``tools/lr_runner/steps/`` is called
  in-process — no HTTP loopback. The agent owns its own ``state.json``
  (separate from the LR Runner's) and forwards relevant slices.
* **REUSED**: ``tools/ai_assistant/client.py`` is the Ollama HTTP
  client. The agent adds prompt templates but no new transport code.
* **NEW**: a LangGraph state machine, a background thread orchestrator,
  and a tiny UI page so the user can see live progress.

Phase B+ scope (later)
----------------------
* Step 1 (recording) — Playwright + Ollama, then HAR → Action.c.
* True branching agency — multiple repair strategies for known
  failure modes (`-27728` timeout, `-26607` 5xx, etc.).
* Persistent memory — past runs in SQLite so the agent can say
  "this script failed last week with the same error; try X"."""
