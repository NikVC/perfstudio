"""LangGraph-shaped state machine for the LR Agent.

Why not import LangGraph directly?
----------------------------------
For Phase A (6 sequential nodes + one conditional retry edge) the
LangGraph runtime would pull in ~10 transitive dependencies (langchain
-core, pydantic, jsonpatch, …) for a pattern that fits in ~100 lines
of pure Python. We adopt LangGraph's *mental model* — ``StateGraph``,
``add_node``, ``add_edge``, ``add_conditional_edges``, ``END`` — but
implement it in this file so the agent works out-of-the-box with no
``pip install`` step.

When to swap in real LangGraph
------------------------------
The API surface here is *intentionally* a subset of LangGraph's. The
day we need any of these — parallel/branching execution, async tools,
multi-agent supervision, SQLite checkpointing, distributed tracing —
we replace this file with::

    from langgraph.graph import StateGraph, END

and the rest of the agent code is unchanged."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Iterator


# Sentinel returned by routing functions to mean "end the run."
END = "__END__"


class StateGraph:
    """Minimal subset of langgraph.graph.StateGraph.

    Supports: ``add_node``, ``add_edge``, ``add_conditional_edges``,
    ``set_entry_point``, ``compile``. Sufficient for a sequential
    pipeline with conditional retry/halt edges."""

    def __init__(self, state_schema: type = dict) -> None:
        self._schema    = state_schema   # documented; not enforced here
        self._nodes:    dict[str, Callable[..., dict]] = {}
        # ``_edges[src]`` is either a string (next node) or a callable
        # returning a string. We resolve it at run time so a node can
        # also route based on the state delta it just produced.
        self._edges:    dict[str, Any] = {}
        self._entry:    str | None = None

    def add_node(self, name: str, fn: Callable[..., dict]) -> None:
        if name in self._nodes:
            raise ValueError(f"Node already registered: {name!r}")
        self._nodes[name] = fn

    def add_edge(self, src: str, dst: str) -> None:
        self._edges[src] = dst

    def add_conditional_edges(self, src: str,
                              router: Callable[[dict], str]) -> None:
        """``router(state) -> next-node-name or END``. Called after the
        ``src`` node returns; whatever it returns is taken as the next
        node id (must exist) or :data:`END`."""
        self._edges[src] = router

    def set_entry_point(self, name: str) -> None:
        if name not in self._nodes:
            raise ValueError(f"Entry node not registered: {name!r}")
        self._entry = name

    def compile(self) -> "CompiledGraph":
        if self._entry is None:
            raise ValueError("Entry point not set.")
        # Sanity-check edges. We don't require every node to have one
        # — missing edges are treated as END.
        for src, edge in self._edges.items():
            if src not in self._nodes:
                raise ValueError(f"Edge source unknown: {src!r}")
            if isinstance(edge, str) and edge != END and edge not in self._nodes:
                raise ValueError(f"Edge target unknown: {edge!r}")
        return CompiledGraph(self._nodes, self._edges, self._entry)


class CompiledGraph:
    """Result of :meth:`StateGraph.compile`. Provides ``stream`` so the
    runner can persist state after each node — the only LangGraph-
    parity method we actually need."""

    def __init__(self, nodes: dict[str, Callable[..., dict]],
                 edges: dict[str, Any],
                 entry: str) -> None:
        self._nodes = nodes
        self._edges = edges
        self._entry = entry

    def stream(self, state: dict, *,
               cancel_flag: threading.Event | None = None,
               extra_kwargs: dict | None = None,
               entry_override: str | None = None) -> Iterator[dict]:
        """Walk the graph node by node, yielding ``{"node": name,
        "state": state, "halted": bool}`` after each node completes.

        ``state`` is mutated in place by the nodes — that's the
        convention this agent uses (it lets nodes call helper
        functions that update sub-trees without us having to thread
        every delta back through a reducer). The yielded ``state`` is
        the same object so the caller can save it after every step.

        ``cancel_flag`` is a threading.Event. If set, the loop bails
        between nodes (not within a node — nodes opt-in to cancel via
        the same flag passed through ``extra_kwargs``).

        Tier 3.3: ``entry_override`` lets callers resume mid-graph
        (``/agent/start?from=execute``). Must be a known node id;
        the caller is responsible for ensuring the prior nodes'
        state is sensible (we don't re-validate dependencies — the
        runner clears the resume node and downstream nodes back to
        ``pending`` before invoking us, but anything further back
        is preserved as-is).
        """
        extra_kwargs = extra_kwargs or {}
        current = entry_override or self._entry
        if entry_override and entry_override not in self._nodes:
            raise RuntimeError(
                f"entry_override={entry_override!r} is not a registered "
                f"node. Valid: {sorted(self._nodes.keys())}"
            )
        while current != END:
            if cancel_flag is not None and cancel_flag.is_set():
                yield {"node": current, "state": state, "halted": True,
                       "reason": "cancelled"}
                return

            node_fn = self._nodes[current]

            # Run the node. Errors inside a node should NOT crash the
            # graph — we surface them as a halted step so the runner
            # can mark the agent run as 'failed' and persist state.
            try:
                # Pass cancel_flag through kwargs only if the node
                # accepts it — we keep the function signature loose
                # so each node decides whether it needs cancel mid-
                # execution (only the execute node does in Phase A).
                kwargs = dict(extra_kwargs)
                delta = node_fn(state, **kwargs) or {}
            except TypeError:
                # Node didn't accept the cancel kwarg; retry without.
                delta = node_fn(state) or {}
            except Exception as exc:
                # Catch-all: surface as a halt with the message in trace.
                from .shared import append_trace, mark_node
                mark_node(state, current, "error", f"Node raised: {exc!r}")
                append_trace(state, "node.exception",
                             f"{type(exc).__name__}: {exc}", node=current)
                yield {"node": current, "state": state, "halted": True,
                       "reason": "exception"}
                return

            # Merge the delta (shallow — same as LangGraph's default).
            # Our nodes mostly mutate state in place and return ``{}``
            # so this is a no-op in practice; we keep it for parity.
            for k, v in delta.items():
                if k.startswith("_"):
                    continue
                state[k] = v

            halt = bool(delta.get("_halt"))
            yield {"node": current, "state": state, "halted": halt}
            if halt:
                return

            # Decide the next node. Edges can be static (string) or
            # dynamic (router function).
            edge = self._edges.get(current)
            if edge is None or edge == END:
                return
            if callable(edge):
                next_id = edge(state)
            else:
                next_id = edge
            if next_id == END:
                return
            if next_id not in self._nodes:
                raise RuntimeError(f"Router returned unknown node: {next_id!r}")
            current = next_id


# ── Build the LR Agent graph ───────────────────────────────────────────────

def build_graph() -> CompiledGraph:
    """Wire the 7-node pipeline plus the conditional retry edge.

    Topology::

        import_script ── enhance ── scenario ── validate ──┐
                                                            │
                                          ┌─────────────────┘
                                          ▼
                                      (router)
                                          │
                            ┌─────────────┴─────────────┐
                            │                           │
                            ▼                           ▼
                          execute ── report ── verdict ── END
                                                        │
                                                      (if validate
                                                       failed: END)

    The ``enhance`` node is propose-only: it analyses the imported
    script against its snapshots and surfaces correlation candidates
    for the user to review at ``/tools/loadrunner``, but does NOT
    modify Action.c. Any failure inside enhance is non-fatal —
    pipeline continues with the original script (no different from
    the pre-enhance behaviour).

    The router after ``validate`` chooses ``execute`` on success and
    ``END`` on hard fail. The retry-with-longer-timeout logic lives
    *inside* the validate node (it calls itself recursively); the
    graph only sees the final outcome."""
    # Import here so users importing the package without the lr_runner
    # tree on path still get a meaningful error from the node, not a
    # baffling import error from this file.
    from .nodes import (
        import_script as n_import,
        enhance       as n_enhance,
        scenario      as n_scenario,
        validate      as n_validate,
        execute       as n_execute,
        report        as n_report,
        verdict       as n_verdict,
    )

    g = StateGraph(dict)
    g.add_node("import_script", n_import.run)
    g.add_node("enhance",       n_enhance.run)
    g.add_node("scenario",      n_scenario.run)
    g.add_node("validate",      n_validate.run)
    g.add_node("execute",       n_execute.run)
    g.add_node("report",        n_report.run)
    g.add_node("verdict",       n_verdict.run)

    g.set_entry_point("import_script")
    g.add_edge("import_script", "enhance")
    g.add_edge("enhance",       "scenario")
    g.add_edge("scenario",      "validate")
    g.add_conditional_edges("validate", _route_after_validate)
    g.add_edge("execute", "report")
    g.add_edge("report",  "verdict")
    g.add_edge("verdict", END)
    return g.compile()


def _route_after_validate(state: dict) -> str:
    """Hard fail = end the run; anything else = continue to execute."""
    status = state["nodes"]["validate"].get("status")
    if status == "ok":
        return "execute"
    # 'error' / 'cancelled' — stop the pipeline cleanly. The validate
    # node has already set up state with the failure message.
    return END
