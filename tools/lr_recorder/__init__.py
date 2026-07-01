"""LoadRunner Recorder — Phase B of the autonomous pipeline.

What it does
------------
Drives a real browser (Chromium via Playwright) through a sequence of
user-supplied steps, captures every HTTP request/response into a HAR
file, then converts the HAR into a runnable VuGen script that the LR
Agent (Phase A) picks up and runs end-to-end.

Why a separate tool
-------------------
* Recording is fundamentally different from the rest of the pipeline:
  it talks to a browser, not to LR binaries. Keeping it in its own
  package means the LR Agent / LR Runner / Correlation tool don't
  pick up Playwright as a transitive dependency.
* The output is a zipped VuGen script folder — exactly the shape the
  LR Agent's existing ``/agent/upload_script`` endpoint accepts. No
  new integration code required on the agent side.

Phases shipped here
-------------------
* **B-1**: Playwright-driven recording, JSON-step DSL, HAR capture,
  background thread orchestration with cancel.
* **B-2**: HAR → request specs (via ``tools.loadrunner_api_builder``
  which already speaks the spec dict format) → ``Action.c`` →
  minimal VuGen folder (Action.c + vuser_init.c + vuser_end.c +
  *.usr + *.cfg) → zip → handoff to LR Agent.

Phase B-3 (later)
-----------------
* ``${VAR}`` placeholders pulled from OS keyring so secrets never
  land in the steps JSON.
* ``EXTRARES`` grouping for static resources (CSS/images/JS).
* Ollama-driven natural-language step generation."""
