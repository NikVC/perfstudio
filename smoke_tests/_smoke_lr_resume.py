"""Tier 3.3 smoke — resume-from-checkpoint via ``/agent/start?from=...``.

Three behaviours pinned:

1. **`runner.start(start_from='execute')` validates the node id**
   and rejects unknown values without launching a thread.

2. **Resume preserves prior-node state, resets the checkpoint and
   downstream nodes to ``pending``.** A user who had ``import_script``
   and ``enhance`` finished can re-run from ``scenario`` without
   losing the upstream stages' bookkeeping.

3. **The HTTP `/agent/start` body accepts ``start_from`` and
   forwards it to ``runner_mod.start``.** Static check on the
   handler so a future refactor doesn't accidentally drop the
   parameter.

We do NOT actually run the graph here — that's exercised end-to-end
in ``_smoke_lr_agent.py``. We only verify the resume *plumbing*: the
state shape after a resume call, the validator's reject path, and
the HTTP signature.

Run::

    python _smoke_lr_resume.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[resume-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: rejects unknown start_from ────────────────────────────────
def test_runner_rejects_unknown_start_from() -> None:
    _say("test_runner_rejects_unknown_start_from …")
    from tools.lr_agent import runner as agent_runner

    res = agent_runner.start(start_from="not_a_real_node")
    _check(res.get("ok") is False,
           "rejected unknown start_from node")
    _check("Unknown start_from" in (res.get("error") or ""),
           f"error message names the rejected node "
           f"(got {res.get('error')!r})")


# ── Test 2: resume preserves prior-node state ─────────────────────────
def test_resume_preserves_upstream_node_state() -> None:
    """Walk through the resume contract by hand: stage state on
    disk to look like a half-done run, then call start() with
    ``start_from='scenario'`` and check that:

      * import_script + enhance keep their 'ok' status
      * scenario / validate / execute / report / verdict are
        reset to 'pending'
      * top-level state.status flips back to 'running'
    """
    _say("test_resume_preserves_upstream_node_state …")
    from tools.lr_agent import runner as agent_runner
    from tools.lr_agent.shared import (
        LR_AGENT_STATE_FILE, default_state)

    # Snapshot disk state to restore on the way out — no other
    # tests should see our half-done fixture.
    if os.path.exists(LR_AGENT_STATE_FILE):
        original = Path(LR_AGENT_STATE_FILE).read_bytes()
    else:
        original = None

    # Make sure no run is in flight before we start (an earlier
    # test in this file or a sibling smoke might have left one).
    try:
        agent_runner.cancel()
    except Exception:
        pass
    agent_runner.force_release()

    try:
        # Fixture: a half-done run with import_script + enhance ok,
        # scenario errored, the rest pending. We want resume to
        # rewrite scenario..verdict to pending without touching the
        # earlier 'ok' stages.
        seed = default_state()
        seed["status"] = "failed"
        seed["nodes"]["import_script"] = {"status": "ok",
                                          "message": "imported"}
        seed["nodes"]["enhance"]       = {"status": "ok",
                                          "message": "11 candidates"}
        seed["nodes"]["scenario"]      = {"status": "error",
                                          "message": "render failed"}
        seed["script"] = {"action_c": "/fake/Action.c"}
        with open(LR_AGENT_STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(seed, fh)

        # Hard-prevent the runner thread from actually executing the
        # graph by monkey-patching ``_run_thread`` to be a no-op.
        # We're only testing the start-time state mutation here;
        # actually running the graph would either fail (fake action.c)
        # or take time we don't need to spend.
        real_run_thread = agent_runner._run_thread
        agent_runner._run_thread = lambda: None

        try:
            res = agent_runner.start(start_from="scenario")
        finally:
            agent_runner._run_thread = real_run_thread
            # The dummy thread will exit immediately; but force_release
            # so the next test doesn't see an "in flight" status.
            agent_runner.force_release()

        _check(res.get("ok") is True,
               f"start(start_from='scenario') accepted "
               f"(got {res.get('error')!r})")

        # Read disk state — the runner thread is a no-op so whatever
        # start() wrote is what's there.
        with open(LR_AGENT_STATE_FILE, "r", encoding="utf-8") as fh:
            after = json.load(fh)

        # Upstream nodes preserved.
        _check(after["nodes"]["import_script"]["status"] == "ok",
               "import_script preserved as 'ok' across resume")
        _check(after["nodes"]["enhance"]["status"] == "ok",
               "enhance preserved as 'ok' across resume")
        _check(after["nodes"]["enhance"]["message"] == "11 candidates",
               "enhance message preserved (state survived intact)")

        # Resume node + downstream reset to pending.
        for nid in ("scenario", "validate", "execute", "report", "verdict"):
            _check(after["nodes"][nid]["status"] == "pending",
                   f"{nid} reset to pending on resume")

        # Top-level run lifecycle reset.
        _check(after.get("status") == "running",
               "state.status flipped to 'running' on resume")
        _check(after.get("ended_at") in ("", None),
               "ended_at cleared on resume")
        _check(after.get("_run_token"),
               "fresh _run_token stamped (Tier 3.2 + 3.3 interplay)")
        _check(after.get("inputs", {}).get("_start_from_node") == "scenario",
               "inputs._start_from_node persisted for the runner thread")
    finally:
        if original is not None:
            Path(LR_AGENT_STATE_FILE).write_bytes(original)
        elif os.path.exists(LR_AGENT_STATE_FILE):
            os.remove(LR_AGENT_STATE_FILE)


# ── Test 3: handler forwards start_from ───────────────────────────────
def test_handler_forwards_start_from() -> None:
    _say("test_handler_forwards_start_from …")
    src = Path(os.path.join(HERE, "tools", "lr_agent", "handlers.py")
              ).read_text(encoding="utf-8")
    needles = [
        ('start_from = inputs.pop("_start_from_node", None)',
         "handler peels _start_from_node off inputs"),
        ('inputs.pop("start_from", None)',
         "handler also accepts public 'start_from' field"),
        ('start_from=start_from',
         "start_from forwarded to runner.start kwargs"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


# ── Test 4: graph stream signature ────────────────────────────────────
def test_graph_stream_accepts_entry_override() -> None:
    _say("test_graph_stream_accepts_entry_override …")
    src = Path(os.path.join(HERE, "tools", "lr_agent", "graph.py")
              ).read_text(encoding="utf-8")
    _check("entry_override: str | None = None" in src,
           "graph.stream takes entry_override kwarg")
    _check("current = entry_override or self._entry" in src,
           "graph.stream uses entry_override when provided")
    _check("not in self._nodes:" in src,
           "graph.stream validates the override is a real node id")


def main() -> int:
    tests = (
        test_runner_rejects_unknown_start_from,
        test_resume_preserves_upstream_node_state,
        test_handler_forwards_start_from,
        test_graph_stream_accepts_entry_override,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[resume-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[resume-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
