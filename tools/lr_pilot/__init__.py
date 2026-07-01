"""LR Pilot — agentic copilot for the LoadRunner pipeline.

Why this package exists
-----------------------
The existing ``tools/lr_agent/`` is a deterministic 7-node state machine
with one optional LLM call at the end (``verdict``). It is *not* an
agent in the tool-use / ReAct sense — every routing decision is a
hard-coded ``if/elif`` on error codes or form inputs, and the LLM
cannot pick the next action.

LR Pilot is the agentic counterpart, kept fully isolated so the daily
pipeline (``/agent/*``) stays untouched:

* Owns the ``/pilot/*`` URL namespace.
* Owns its own ``state/`` and ``sessions/`` dirs under
  ``tools/lr_pilot/`` — never writes outside its own folder.
* Reuses existing tool state read-only (it imports the LR Runner,
  LR Agent, LoadRunner shared modules to read state.json and
  candidates.json, but never writes them).
* Uses its own LLM transport (``providers/ollama.py``) which targets
  Ollama's native ``/api/chat`` with tool-calling, separate from the
  ``/api/generate`` path used by the existing verdict / correlator.

Architecture (Phase 1 — read-mostly)
------------------------------------
::

    UI (lr_pilot.html)
        │  POST /pilot/chat  { goal, session_id }
        ▼
    handlers.py
        │  invokes
        ▼
    planner.py  (ReAct loop, bounded turns)
        │
        │  ┌── decides next action via providers/ollama.py
        │  │   (chat with tools=[skill schemas])
        │  │
        │  └── invokes the selected skill from skills.py
        │      (read-only by default; kill_pid / kill_all are the
        │       only Phase-1 write actions and they are gated)
        │
        ▼
    memory.py  persists every turn into sessions/<id>.json

Phase 2+ (later)
----------------
* Add execute skills (validate, execute, report) behind a confirmation
  gate so the LLM can drive runs end-to-end.
* Cross-run baseline tool: ``compare_to_baseline(scenario)``.
* Auto-repair loop for Action.c on validate failure.
* SQLite + embedding-based memory recall instead of flat-file JSON.
"""
