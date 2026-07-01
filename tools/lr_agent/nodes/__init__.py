"""LangGraph node implementations for the LR Agent.

Each node is a pure function ``fn(state: dict) -> dict`` that returns
a state delta. LangGraph merges the delta into the existing state by
shallow-update. Side effects (LR Runner state mutation, on-disk log
writes) happen inside the node — that's by design, because the LR
Runner's state.json IS the durable record of what we did.

The agent's own ``state`` carries only:
  * progress tracking (which node is running, retries, traces)
  * the user's input choices (scenario form values, retry policy)
  * the final LLM verdict

The actual artefacts (Action.c, scenario.lrs, results dir, report.html)
live in the LR Runner workspace and are visible at /tools/lr-runner."""
