"""Node: scenario — generate scenario.lrs + bundle from the agent's
saved form values.

In Phase A the agent just uses whatever scenario inputs the user set
on the start screen (defaults are sensible). Phase B+ could have the
LLM pick vusers/duration based on script complexity, target SLA, etc.
We leave that hook as ``inputs['scenario']`` so the future LLM choice
slots in without restructuring the node."""

from __future__ import annotations

from tools.lr_runner import shared as lrr_shared
from tools.lr_runner.steps import stage1_scenario

from ..shared import mark_node


def run(state: dict) -> dict:
    form = (state.get("inputs") or {}).get("scenario") or {}
    mark_node(state, "scenario", "running",
              f"Building scenario for {form.get('vusers', '?')} vusers, "
              f"{form.get('duration_sec', '?')}s steady state…")

    lrr_state = lrr_shared.load_state()
    result = stage1_scenario.run(lrr_state, form=form)
    lrr_shared.save_state(lrr_state)

    if not result.get("ok"):
        mark_node(state, "scenario", "error", result.get("message", "scenario build failed"))
        return {"_halt": True}

    saved = lrr_state.get("scenario") or {}
    mark_node(state, "scenario", "ok",
              result.get("message") or "Scenario built.",
              lrs_path=saved.get("lrs_path"),
              bundle_path=saved.get("bundle_path"),
              results_dir=saved.get("results_dir"))
    return {}
