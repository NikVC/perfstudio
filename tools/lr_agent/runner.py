"""Background thread that drives the agent graph.

The HTTP handler calls ``start()`` to kick off a run and returns
immediately. The UI then polls ``GET /agent/state`` to see the
per-node status and the final verdict. ``cancel()`` sets a flag the
graph and the execute node both honour.

Threading model
---------------
A single in-process thread runs at a time. ``start()`` refuses a
second concurrent run — re-running the agent while one is in flight
would clobber the LR Runner state and is almost always a user
mistake. Cancel + restart is the supported pattern.

State persistence
-----------------
After every node yield from the compiled graph we save the agent's
state.json. That means a server crash mid-run leaves the user with
an accurate picture of what completed, what was in progress, and
what failed — no in-memory truth that gets lost on shutdown."""

from __future__ import annotations

import threading
import time
import traceback
import uuid
from datetime import datetime, timezone

from .graph import build_graph
from .shared import (
    LR_AGENT_STATE_FILE,
    append_trace,
    default_state,
    ensure_lr_agent_dirs,
    load_state,
    mark_node,
    now_iso,
    save_state,
)


# Module-level singletons. We use a plain Lock (not RLock) because no
# critical section here re-enters the same lock.
_lock         = threading.Lock()
_runner_th:   threading.Thread | None = None
_cancel_evt:  threading.Event | None = None
# Tier 3.2: cooperative cleanup token. Each ``start()`` mints a fresh
# ``_active_token`` and stamps it onto the state. The runner thread
# captures its OWN value at startup; later ``save_state`` calls in
# the runner thread first compare the in-memory token with the on-
# disk token, and bail when they diverge — that's the signal that a
# subsequent ``force_release()`` + ``start()`` produced a new run
# and the old thread should NOT stomp on it.
#
# Why a uuid and not the run_id? run_id has 1-second granularity
# (``YYYYMMDD_HHMMSS``); two clicks within the same second collide.
# uuid4 is unique-by-design and only ever stamps the in-memory
# state, so the on-the-wire schema is unaffected.
_active_token: str | None = None


# ── Public API (called from handlers.py) ───────────────────────────────────

def is_running() -> bool:
    with _lock:
        return _runner_th is not None and _runner_th.is_alive()


_VALID_NODES = (
    "import_script", "enhance", "scenario", "validate",
    "execute", "report", "verdict",
)


# Tier 3.3: graph topology shorthand for resume-from-checkpoint.
# Listed in execution order. The ``validate`` retry edge isn't part
# of this list (it's an internal recursion of the validate node);
# the linear order corresponds to the user's mental model of "stages".
_PIPELINE_ORDER = (
    "import_script", "enhance", "scenario", "validate",
    "execute", "report", "verdict",
)


def start(inputs_override: dict | None = None,
          stop_after: str | None = None,
          start_from: str | None = None) -> dict:
    """Kick off a new agent run in a background thread. Returns
    ``{ok, run_id, message}``. Refuses if another run is already in
    flight — caller should hit /agent/cancel first.

    Parameters
    ----------
    inputs_override : dict, optional
        Shallow-merged onto the default state's ``inputs`` so the user
        can override e.g. ``scenario.vusers`` or ``apply_mode``.
    stop_after : str, optional
        Name of a node to halt after (e.g. ``"enhance"`` to run only
        ``import_script -> enhance`` for the "Run Enhance only" button
        on Step 2 of the unified pipeline). Must be one of the seven
        registered node ids; invalid names produce a clear error
        without starting a run.
    start_from : str, optional
        Tier 3.3: resume-from-checkpoint. When set, we KEEP the
        existing on-disk state for nodes prior to ``start_from``
        and only reset ``start_from`` and downstream nodes back to
        ``pending``. Useful for "the validate stage worked, but I
        want to re-run the execute stage with different vusers"
        without re-importing the script and re-running enhance.
        Must be one of the seven registered node ids.
        Mutually exclusive with the default fresh-start path
        (``start_from`` overrides ``default_state()``)."""
    with _lock:
        global _runner_th, _cancel_evt, _active_token
        if _runner_th is not None and _runner_th.is_alive():
            return {"ok": False,
                    "error": "An agent run is already in progress. "
                             "Cancel it first or wait for it to finish."}

        if stop_after is not None and stop_after not in _VALID_NODES:
            return {"ok": False,
                    "error": f"Unknown stop_after node {stop_after!r}. "
                             f"Valid: {', '.join(_VALID_NODES)}."}
        if start_from is not None and start_from not in _VALID_NODES:
            return {"ok": False,
                    "error": f"Unknown start_from node {start_from!r}. "
                             f"Valid: {', '.join(_VALID_NODES)}."}
        if start_from == "import_script":
            # Resuming "from the start" is the same as a fresh run;
            # silently coerce to None so we take the simpler path.
            start_from = None

        ensure_lr_agent_dirs()

        if start_from is None:
            # Default path — start from a fresh default state so a
            # previous failed run doesn't leave nodes marked
            # ok-incorrectly. We DO carry over the user's input
            # overrides if provided.
            state = default_state()
        else:
            # Resume path — preserve the disk state so prior
            # nodes' bookkeeping survives, then mark ``start_from``
            # and downstream as ``pending`` so the runner sees
            # them as work-to-do. We don't ask the user to also
            # provide inputs_override on a resume; whatever's on
            # disk is the source of truth (with the explicit
            # override merge below as a final pass).
            try:
                idx = _PIPELINE_ORDER.index(start_from)
            except ValueError:
                # Defended above, but mypy/safety belt-and-braces.
                return {"ok": False,
                        "error": f"start_from {start_from!r} not in "
                                 f"pipeline order."}
            state = load_state()
            # Reset ``start_from`` and every downstream node to
            # ``pending`` so the graph executes them. Earlier nodes
            # keep whatever their last run produced.
            nodes_block = state.setdefault("nodes", {})
            for nid in _PIPELINE_ORDER[idx:]:
                nodes_block[nid] = {"status": "pending", "message": ""}
            # Reset the top-level run lifecycle fields so the UI's
            # "Running" badge doesn't show stale ended_at / status.
            state["status"]    = "running"
            state["ended_at"]  = ""
        state["run_id"]      = "agent_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        if "started_at" not in state or not state.get("started_at") \
                or start_from is None:
            state["started_at"]  = now_iso()
        # Tier 3.2: stamp a fresh cleanup token so any orphaned
        # thread from a previous force_release() can detect that
        # the disk state has moved on and stop writing.
        new_token = uuid.uuid4().hex
        state["_run_token"] = new_token
        _active_token = new_token

        if inputs_override:
            # Shallow-merge user-supplied inputs over the defaults so
            # a partial override (e.g. just vusers) keeps the rest.
            base = state.setdefault("inputs", {})
            for k, v in inputs_override.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    base[k].update(v)
                else:
                    base[k] = v

        # Persist the stop_after target on the state so it survives the
        # state.json round-trip in _run_thread (which reloads from disk
        # between yields). Living under ``inputs`` keeps the schema flat.
        if stop_after is not None:
            state.setdefault("inputs", {})["_stop_after_node"] = stop_after
        # Same for start_from: stash it on inputs so the runner
        # thread can pull it out after load_state.
        if start_from is not None:
            state.setdefault("inputs", {})["_start_from_node"] = start_from
        else:
            # Defensive: clear a stale resume marker from a previous run.
            (state.get("inputs") or {}).pop("_start_from_node", None)

        msg = f"Run {state['run_id']} starting."
        if start_from is not None:
            msg += f" (resuming from {start_from!r})"
        if stop_after is not None:
            msg += f" (will halt after {stop_after!r})"
        append_trace(state, "agent.start", msg,
                     details={"inputs": state.get("inputs")})
        save_state(state)

        _cancel_evt = threading.Event()
        _runner_th  = threading.Thread(
            target=_run_thread,
            name=f"lr_agent_{state['run_id']}",
            daemon=True,
        )
        _runner_th.start()
        return {"ok": True, "run_id": state["run_id"],
                "message": "Agent started.", "state": state}


def cancel() -> dict:
    """Ask the running agent to stop. Cooperative — the graph and the
    execute node both check the cancel flag. Returns immediately; the
    UI should poll /agent/state to see the run wind down."""
    with _lock:
        if _runner_th is None or not _runner_th.is_alive():
            return {"ok": True, "message": "No agent run in flight."}
        if _cancel_evt is not None:
            _cancel_evt.set()
        return {"ok": True, "message": "Cancel requested."}


def force_release() -> dict:
    """Hard-reset the in-memory thread tracker so ``is_running()``
    returns False even if the previous runner thread is wedged.

    This is the agent-side half of the panic-button flow. It does NOT
    join or kill the thread (you can't safely terminate a Python
    thread from outside) — it simply abandons the bookkeeping so the
    HTTP layer stops refusing follow-up actions like
    "upload a new script" or "start a fresh run". The thread will
    eventually wake up and exit on its own (most stuck calls are
    Ollama / mdrv / file-IO and respond to the cancel flag we set
    here).

    Returns a structured dict the handler can pass to the UI::

        {
          "ok":           True,
          "thread_alive": True,        # was the old thread still alive?
          "cancel_set":   True,        # did we manage to set the flag?
          "message":      "Released stuck agent thread; cancel flag set."
        }
    """
    with _lock:
        global _runner_th, _cancel_evt, _active_token
        was_alive = _runner_th is not None and _runner_th.is_alive()
        cancel_was_set = False
        if _cancel_evt is not None:
            try:
                _cancel_evt.set()
                cancel_was_set = True
            except Exception:
                pass
        # Drop the bookkeeping so subsequent ``is_running()`` calls
        # return False. The thread keeps running on its own; once it
        # observes the cancel flag (or finishes its current node) it
        # will exit, save state, and silently terminate.
        _runner_th  = None
        _cancel_evt = None
        # Tier 3.2: invalidating the active token here means any
        # save_state inside the orphaned thread that goes through
        # the _maybe_save() helper below will become a no-op once
        # the user kicks off a new run (which mints a fresh token).
        # We don't clear it to None here — we simply let the next
        # ``start()`` overwrite it; clearing too early would cause
        # the orphan's NEXT save to be a no-op when it should still
        # be the latest writer (no new run yet).
        # _active_token is intentionally left as-is.
        if was_alive:
            msg = ("Released stuck agent thread; cancel flag set. The "
                   "old thread will exit when it next checks the cancel "
                   "flag or finishes its current node.")
        else:
            msg = "No live agent thread to release."
        return {"ok": True,
                "thread_alive": was_alive,
                "cancel_set":   cancel_was_set,
                "message":      msg}


# ── Internals ──────────────────────────────────────────────────────────────

def _disk_token() -> str | None:
    """Read just the ``_run_token`` field from the on-disk state
    without rebuilding the whole structure. Used by ``_maybe_save``
    on the runner's hot path."""
    try:
        from .shared import LR_AGENT_STATE_FILE
        import json, os
        if not os.path.exists(LR_AGENT_STATE_FILE):
            return None
        with open(LR_AGENT_STATE_FILE, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc.get("_run_token")
    except Exception:
        return None


def _maybe_save(state: dict, my_token: str | None) -> bool:
    """Persist ``state`` only if the on-disk token still matches
    ``my_token`` — i.e. no fresh ``start()`` has happened since
    this thread began. Returns ``True`` if the save went through,
    ``False`` if we detected an orphan-clobber attempt and bailed.

    Tier 3.2: this is the cooperative half of force_release race
    prevention. The new run has already overwritten state.json
    with its own token; an orphaned thread that wakes up and tries
    to save would otherwise stomp on the new run. With this guard
    the orphan detects the mismatch and silently aborts.
    """
    if my_token is not None:
        disk = _disk_token()
        if disk is not None and disk != my_token:
            # Someone else owns the state file now. Drop our write.
            return False
    save_state(state)
    return True


def _run_thread() -> None:
    """Body of the runner thread. Always saves state on the way out
    so an exception inside a node doesn't leave the agent stuck
    showing 'running' forever.

    Tier 3.2 changes:

    * Captures ``my_token`` at start so subsequent saves are gated
      on "do we still own the state file?" — protects against a
      ``force_release()`` followed by a fresh ``start()``.
    * Differentiates between the natural "finished" terminal
      status and the user-requested "stopped_after" status from
      the ``Run Enhance only`` button — the latter is NOT a
      successful end-of-pipeline, it's a clean partial halt.
    """
    state = load_state()
    cancel_evt = _cancel_evt or threading.Event()
    stop_after = (state.get("inputs") or {}).get("_stop_after_node")
    start_from = (state.get("inputs") or {}).get("_start_from_node")
    # Capture the token assigned by start(). Stored in module
    # state so a force_release between start() and here still
    # leaves us with the right ownership marker.
    my_token = state.get("_run_token")
    halted_via_stop_after = False

    try:
        graph = build_graph()
        # Pass the cancel flag through to nodes that accept it (only
        # the execute node opts in via its keyword-arg signature).
        # Tier 3.3: ``entry_override`` resumes the graph at the
        # named node when the caller passed start_from. If absent,
        # the graph starts at its registered entry (import_script).
        for step in graph.stream(state, cancel_flag=cancel_evt,
                                 extra_kwargs={"cancel_flag": cancel_evt},
                                 entry_override=start_from):
            # Reload from disk between yields so any direct state
            # mutation by an LR Runner endpoint (e.g. user cancels
            # Wlrun via /lrr/execute_cancel directly) is visible to
            # the running agent. We merge our in-memory updates ON
            # TOP of the disk state since the nodes mutate ``state``
            # in place during their run.
            if not _maybe_save(state, my_token):
                # Orphaned: the user did force_release + start.
                # Stop quietly to avoid stomping the new run.
                return
            if step.get("halted"):
                break
            # "Run enhance only" mode: caller asked us to stop right
            # after a named node. We honour it *after* the node yields
            # so the node's state delta is fully persisted first. No
            # graph-rewrite needed; the rest of the pipeline simply
            # never runs.
            if stop_after and step.get("node") == stop_after:
                append_trace(state, "agent.stop_after",
                             f"Halting cleanly after {stop_after!r} "
                             f"as requested.")
                _maybe_save(state, my_token)
                halted_via_stop_after = True
                break
    except Exception as exc:
        # Defensive: the in-house graph runner already catches per-node
        # exceptions, but the build/compile step itself could raise.
        state["status"]   = "failed"
        state["ended_at"] = now_iso()
        append_trace(state, "agent.exception",
                     f"{type(exc).__name__}: {exc}",
                     details={"trace": traceback.format_exc()[-1600:]})
        _maybe_save(state, my_token)
        return

    # Decide final run status by looking at the leaf nodes. Any node
    # in {error, cancelled} = bad outcome. ``blocked`` is a separate
    # "needs user action" terminal status (e.g. seed scenario.lrs
    # waiting to be saved in Controller) so the UI can render a
    # dedicated panel instead of a generic failure banner.
    bad     = [nid for nid, n in state["nodes"].items()
               if n.get("status") in ("error", "cancelled")]
    blocked = [nid for nid, n in state["nodes"].items()
               if n.get("status") == "blocked"]
    if cancel_evt.is_set():
        state["status"] = "cancelled"
        append_trace(state, "agent.end", "Run cancelled.")
    elif bad:
        state["status"] = "failed"
        append_trace(state, "agent.end",
                     f"Run failed; nodes with bad status: {', '.join(bad)}")
    elif blocked:
        state["status"] = "blocked"
        append_trace(state, "agent.end",
                     f"Run blocked; needs user action on: "
                     f"{', '.join(blocked)}")
    elif halted_via_stop_after:
        # Tier 3.2: distinct status for "user asked us to stop after
        # node X". Calling this "finished" misleads the UI into
        # showing a green check on the WHOLE pipeline when only an
        # explicitly-requested prefix completed.
        state["status"] = "stopped"
        append_trace(state, "agent.end",
                     f"Run stopped cleanly after {stop_after!r} "
                     f"(user-requested partial run).")
    else:
        state["status"] = "finished"
        append_trace(state, "agent.end", "Run finished cleanly.")
    state["ended_at"] = now_iso()
    _maybe_save(state, my_token)
