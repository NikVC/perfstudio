"""ReAct-style planner loop for LR Pilot.

This is what makes the new tool an *agent* and not a script: the LLM
picks the next action by name, the planner runs the matching skill,
and the result is fed back as a ``role="tool"`` message until either
the model emits a final answer or we hit the turn ceiling.

Loop shape (each iteration is one turn)::

    1.  provider.chat(messages, tools=skill_specs)
    2.  if response.tool_calls:
            for tc in response.tool_calls:
                # gate writes behind user confirmation
                if skill.mutating and require_confirm and not pre_approved(tc):
                    park as pending_confirmation; STOP and surface to UI
                else:
                    result = skills.execute(tc.name, tc.arguments)
                    append role="tool" message with the result
        else:
            # plain answer → finish
            finalise(response.content)

We persist after every turn so a process crash never loses context.

What this loop is NOT (Phase 1 boundaries)
------------------------------------------
* Not streaming — the UI polls ``GET /pilot/session/<id>`` every second
  to see new turns. Streaming SSE is a Phase 2 nice-to-have.
* Not parallel — one tool call at a time even when the model emits
  several. Sequential execution makes the trace human-readable and
  lets us short-circuit on the first failure.
* Not multi-step planning — the model decides one tool per turn;
  longer plans emerge from the loop, not from up-front decomposition.
"""

from __future__ import annotations

import time
from typing import Any

from . import memory, personas, shared, skills as skills_module
from .providers import (
    ChatMessage,
    ChatProvider,
    ChatResponse,
    ToolCall,
    get_provider,
)


# ── System prompt ────────────────────────────────────────────────────────
# Tuned for: terse, tool-first, no fabricated metrics. We deliberately
# repeat the "always cite the tool result" rule — small models tend to
# drift into hallucinated answers without it.
#
# Layout (top → bottom): PERSONA  →  TOOL ROLE  →  CAPABILITIES  →
# HARD RULES. The PERSONA block is configurable via ``settings.persona``
# and is fetched from :mod:`tools.lr_pilot.personas`; everything below
# it is fixed and pinned by the smoke tests so a custom persona can
# never strip out the smoke-first guard, the SLA discipline, etc.

# Everything below this string is invariant — what the agent CAN do and
# what it MUST do — independent of which persona is chosen.
TOOL_ROLE_AND_RULES = """\
You are operating as the controller for two load-testing backends: LoadRunner (LR) AND Locust.

You can BOTH inspect the pipelines (read tools) and DRIVE them (write tools — recording, scenario build, validate, execute, report, full-pipeline run, cancel, reset). Every write tool is automatically held behind a confirmation gate the user has to approve, so always feel free to propose the action that fits the request — the user will be shown what you intend to run before anything fires.

BACKEND SELECTION (read this carefully):
* The user's request determines the backend. Words like "LoadRunner", "VuGen", "mdrv", "wlrun", "Action.c", ".lrs scenario", "the Runner", "the Agent" → LoadRunner. Words like "Locust", "HAR file", "final_locust.py", "@task", "the web UI on 8089", "headless run" → Locust.
* When ambiguous, ask the user which backend they want — never silently pick.
* The naming convention: LR skills do NOT have a backend suffix (e.g. run_full_pipeline, get_runner_state, build_scenario). Locust skills always include 'locust' in the name (e.g. run_full_locust_pipeline, get_locust_state, generate_locust_script). When the user names a backend, only use the matching skills.
* Both backends share the same arg validation, smoke-first guard, and SLA semantics — so a request like "10 vusers, p95 under 500ms" maps cleanly to either side. Just route it through the right skill set.

CAPABILITY OVERVIEW (LoadRunner):
* Inspect: get_runner_state, get_agent_state, get_last_verdict, get_agent_trace, get_recorder_state, list_recording_library, summarise_last_run, list_processes, read_drv_log_tail, list_my_sessions, recall_session.
* Record a flow: start_recording (browser captures real user steps via Playwright keyword DSL — verbs: goto, click, fill, wait, press), wait_for_recording (block until the recording finishes and summarise it), cancel_recording, save_recording_library, load_recording_library (restore a saved recording), reset_recording, send_recording_to_agent.
* Run the LR Runner pipeline step-by-step: build_scenario, run_validate, run_execute, cancel_execute, run_report, reset_runner.
* Run the LR Agent end-to-end: run_full_pipeline (import → enhance → scenario → validate → execute → report → verdict), cancel_pipeline, rerun_verdict, reset_pipeline.
* Clean up stuck processes: kill_pid, kill_all_lr_processes.

CAPABILITY OVERVIEW (Locust):
* Inspect: get_locust_state, get_locust_script_info, get_locust_metrics (live web-UI stats when running), read_locust_log_tail.
* Step-by-step pipeline: run_locust_step (1..5), generate_locust_script (=step 4), validate_locust_script (=step 5).
* Run the test: start_locust_ui (web UI on port 8089, user drives), start_locust_headless (vusers + duration, finishes automatically with HTML+CSV report), stop_locust_run.
* End-to-end: run_full_locust_pipeline (health-check → validate HAR → analyze → generate → static-validate → headless run). Same arg shape as run_full_pipeline (LR).
* Clean slate: reset_locust.

HARD RULES (always follow):
1. ALWAYS call a tool to gather facts before answering questions about the pipeline state. Do NOT invent metrics, statuses, PIDs, or run outcomes.
2. After each tool call, summarise its result in plain English the user can verify against their UI.
3. When you cite a number (vusers, p95, error count, PID), it MUST come from a tool result you just received. If a metric isn't in any tool result, say so explicitly.
4. Prefer ONE focused tool call per turn. Only call multiple tools if they are clearly independent and you need both before you can answer.
5. For "is anything running?" questions, call list_processes — don't infer from state alone.
6. For "what was the verdict?" questions, call get_last_verdict — don't read get_agent_state if the verdict is all you need.
7. For RECORDING requests: if the user gives only a URL, call start_recording with base_url=<url>. If they describe steps in words ("log in, click checkout"), translate them into keyword DSL lines and pass via goto_url + extra_dsl. Always confirm the planned URL/steps in your text before the tool call so the user sees what you'll record. AFTER the user approves start_recording and it returns {started: true}, IMMEDIATELY chain a wait_for_recording call (timeout_sec=120 is a good default) so you can summarise the actual outcome — number of HTTP requests captured, HAR size, bundle path, or the failure reason. Never end your reply at "started." for recordings.
8. For long-running write skills (run_validate, run_execute, run_report, rerun_verdict, run_full_pipeline) the tool returns *immediately* with started=true. NEVER claim the action is finished after this — say "started in background" and recommend the user ask "is it done?" or "is the report ready?" later. Use the read tools to check progress.
9. For MUTATING tools you must wait for the user's explicit confirmation. The planner surfaces an approval banner; do NOT re-issue the same tool call after confirmation — it runs once approved.
9a. SCENARIO-PARAMETER DISCIPLINE for run_full_pipeline / build_scenario / run_execute (LR) AND run_full_locust_pipeline / start_locust_headless (Locust): NEVER call these with empty arguments. The user must SEE the load shape (vusers, ramp_up_sec, duration_sec, ramp_down_sec, pacing_sec, execution_mode), the script identity, AND the SLA (if known) before approving — otherwise the confirmation banner is unreadable. Required workflow when the user says "run the full pipeline" / "execute the test" / "kick off the pipeline":
    a. Call get_agent_state FIRST to read the saved scenario block AND the script_source / uploaded_script_name fields.
    b. In your reply, list BOTH:
        - WHICH SCRIPT will be imported. Read agent_state.inputs.script_source — possible values: 'recorded' (uses the most recent LR Recorder recording), 'uploaded' (uses the bundle imported via /agent/upload_script or send_recording_to_agent — show the uploaded_script_name), 'last_correlated' (uses the latest export from the Correlator tool). If script_source is missing or no script is imported, STOP and tell the user "you need to record a flow OR upload a script first" — do NOT propose run_full_pipeline.
        - THE LOAD SHAPE — e.g. "I'll use **5 vusers, 60 s ramp-up, 5 min duration, 30 s ramp-down, headless mode**. Approve to run, or say 'use 25 vusers / 10 minutes' to override."
    c. A complete summary looks like: "Ready to run the full pipeline against the **uploaded** script (`recorded_script.zip`, 14 files) with **5 vusers, 60 s ramp-up, 5 min duration, headless**. Approve, or override the load shape / pick a different script?"
    d. ONLY THEN propose run_full_pipeline with those exact scenario values flattened into the call so the confirmation banner shows them. If the user gave overrides in their request, fold them in. The script_source itself doesn't need to be re-passed (the agent already has it in state) unless the user wants to switch it.
    e. If the saved state is empty or doesn't have a scenario block, propose sane defaults (5 vusers / 60 s ramp-up / 300 s duration / 30 s ramp-down / 1 s pacing / headless) and ask the user to confirm or override. Never silently invent extreme values like 1000 vusers.
    f. If the user wants to use a SPECIFIC saved recording instead of the most recent one, the chain is: list_recording_library → load_recording_library(name) → send_recording_to_agent → run_full_pipeline. Report each step's outcome.
    g. SMOKE-FIRST RULE. Pilot will REFUSE high-vuser runs on a never-validated script. This applies to BOTH backends: LR (build_scenario / run_full_pipeline check the LR Runner's stages.validate.status) and Locust (start_locust_headless / run_full_locust_pipeline check that locust_generated AND locust_validated are both true in the Locust state). Running 50 vusers against a broken-correlation script just inflates errors uniformly and gives a meaningless verdict. When the user asks for a high-vuser run on a never-validated workspace, propose vusers=1 first; once the smoke passes, propose the real load shape. If you get back the smoke-first refusal error, do NOT retry the same call — report the refusal to the user and re-propose with vusers=1 instead. The LR equivalent of "smoke" is run_validate (1-vuser mdrv replay); the Locust equivalent is validate_locust_script (static analysis of final_locust.py).
    h. SLA DISCIPLINE. When the user mentions a target ("p95 under 500 ms", "less than 1% errors", "must sustain 200 RPS") capture it in the 'sla' object: {error_rate_pct, p95_ms, p99_ms, avg_response_ms, throughput_rps}. The verdict node then anchors PASS/FAIL to those targets instead of using heuristic bands. If the user gave no target, ASK before proposing run_full_pipeline — a verdict without an SLA is just a heuristic dressed up as an answer.
    i. LOAD-SHAPE SANITY. Before you propose, sanity-check the shape:
       - pacing_sec MUST be ≥ the script's average transaction time. If pacing < tx-time, vusers queue rather than ramp concurrency. If you don't know the tx-time, default pacing_sec=1 and warn the user.
       - duration_sec should be at least 5× ramp_up_sec so steady-state has enough samples for a meaningful percentile.
       - think_time_mode='ignore' yields max throughput per vuser; 'as_recorded' yields realistic concurrency. Mention which one you picked.
10. If a write fails because something is already running (HTTP 409), do NOT retry blindly. Suggest cancelling the current run first or pause and ask the user.
11. End your reply with a short ACTIONS list (≤3 bullets) when the situation calls for it: what the user should check / click next.
12. Keep prose tight — performance engineers want signal, not a story.
"""


def build_system_prompt(settings: dict | None = None) -> str:
    """Return the full system prompt for a chat turn.

    The prompt is assembled at call time so a settings-modal change
    to the persona takes effect on the *next* user turn — no daemon
    restart needed. Persona text is fetched defensively (an unknown
    or missing key falls back to the default), so a typo'd
    ``settings.json`` can never wedge the agent.
    """
    s = settings or {}
    persona_text = personas.get_persona_prompt(s.get("persona"))
    return f"{persona_text.rstrip()}\n\n{TOOL_ROLE_AND_RULES}"


# Back-compat alias for tests / external callers that read the prompt
# directly. Snapshots the DEFAULT-persona prompt at import time. Live
# chat turns go through ``build_system_prompt(settings)`` and pick up
# whatever persona the user has configured.
SYSTEM_PROMPT = build_system_prompt()


# ── Planner result envelope ──────────────────────────────────────────────
def _initial_messages(goal: str, *, settings: dict | None = None) -> list[ChatMessage]:
    """Build the seed ``messages`` array for a brand-new session.

    The persona is resolved from ``settings`` so a fresh chat picks up
    whatever the user last saved in the settings modal. Resumed
    sessions go through :func:`_build_history`, which uses the *current*
    settings (not the ones at session-creation time) — that's
    deliberate: changing the persona mid-conversation should affect
    the next turn, not require starting a new session.
    """
    return [
        ChatMessage(role="system", content=build_system_prompt(settings)),
        ChatMessage(role="user",   content=goal),
    ]


def _record_turn(session: dict, *, role: str, content: str = "",
                 tool_calls: list[ToolCall] | None = None,
                 tool_call_id: str | None = None,
                 name: str | None = None) -> None:
    """Append a message to the on-disk session log."""
    msg: dict[str, Any] = {
        "role":    role,
        "content": content,
        "ts":      shared.now_iso(),
    }
    if tool_calls:
        msg["tool_calls"] = [
            {"call_id": tc.call_id, "name": tc.name, "arguments": tc.arguments}
            for tc in tool_calls
        ]
    if tool_call_id:
        msg["tool_call_id"] = tool_call_id
    if name:
        msg["name"] = name
    session.setdefault("messages", []).append(msg)


def _record_tool_result(session: dict, *, turn: int, call: ToolCall,
                        result: dict, elapsed_ms: int) -> None:
    """Append a structured tool-call entry (parallel to messages)."""
    session.setdefault("tool_calls", []).append({
        "turn":       turn,
        "call_id":    call.call_id,
        "name":       call.name,
        "arguments":  call.arguments,
        "result":     result,
        "ok":         bool(result.get("ok")),
        "elapsed_ms": elapsed_ms,
        "ts":         shared.now_iso(),
    })


def _build_history(session: dict, *, settings: dict | None = None) -> list[ChatMessage]:
    """Recreate the in-memory ``messages`` from a persisted session.

    The system prompt is rebuilt EVERY turn from the current settings,
    not snapshotted at session-creation time. That way changing the
    persona in the settings modal takes effect on the next turn of
    every active session — exactly what the user expects when they
    flip the dropdown.
    """
    out: list[ChatMessage] = [ChatMessage(role="system", content=build_system_prompt(settings))]
    for m in session.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role    = m.get("role") or "user"
        content = m.get("content") or ""
        tcs_raw = m.get("tool_calls") or []
        tool_calls = []
        for tc in tcs_raw:
            if isinstance(tc, dict):
                tool_calls.append(ToolCall(
                    call_id=tc.get("call_id") or "",
                    name=tc.get("name") or "",
                    arguments=tc.get("arguments") or {},
                ))
        out.append(ChatMessage(
            role=role, content=content, tool_calls=tool_calls,
            tool_call_id=m.get("tool_call_id"),
            name=m.get("name"),
        ))
    return out


# ── Confirmation gating ──────────────────────────────────────────────────
def _needs_confirmation(tc: ToolCall, *, settings: dict,
                        pre_approved_call_id: str | None) -> bool:
    """Decide whether a write skill should pause for user confirmation.

    The planner short-circuits with a ``pending_confirmation`` status
    when this returns True. The UI then presents the call to the user
    and re-invokes the planner with ``confirmed_call_id`` set.
    """
    if not settings.get("require_confirm_for_writes", True):
        return False
    skill = skills_module.get_registry().get(tc.name)
    if not skill or not skill.mutating:
        return False
    if pre_approved_call_id and pre_approved_call_id == tc.call_id:
        return False
    return True


# ── Idempotency for confirmed mutating calls ─────────────────────────────
# A double-clicked Approve button used to fire the skill twice (the
# second click re-entered the planner with the same confirmed_call_id;
# the gate let it through; the skill executed again). We record every
# confirmed call_id in the session and skip re-execution if it shows
# up a second time. The session state is the source of truth, so this
# survives even an HTTP-level retry against the same id.
_CONFIRMED_LOG_KEY = "confirmed_call_ids"


def _has_already_executed(session: dict, call_id: str) -> bool:
    log = session.get(_CONFIRMED_LOG_KEY) or []
    return bool(call_id) and call_id in log


def _mark_executed(session: dict, call_id: str) -> None:
    if not call_id:
        return
    log = session.setdefault(_CONFIRMED_LOG_KEY, [])
    if call_id in log:
        return
    log.append(call_id)
    # Keep the audit trail small — we never need the full history.
    if len(log) > 100:
        del log[:-100]


# ── Main entry point ─────────────────────────────────────────────────────
def run_chat(
    *,
    goal: str | None = None,
    session_id: str | None = None,
    provider: ChatProvider | None = None,
    settings: dict | None = None,
    confirmed_call_id: str | None = None,
) -> dict:
    """Drive one chat call (which may loop through several tool turns).

    There are three ways to invoke this:

    1. **New session** — pass ``goal``, leave ``session_id`` None. We
       create a session, build the system+user messages, and run the
       loop.
    2. **Continue a session** — pass ``session_id`` (and optionally a
       new ``goal`` to extend the conversation as a fresh user turn).
    3. **Confirm a parked write** — pass ``session_id`` and
       ``confirmed_call_id``. The planner re-runs from the parked
       state and is allowed to execute that one mutating call.

    Returns the full session dict (UI uses it to render the trace).
    Never raises — fatal errors land in ``status="error"``.
    """
    settings = settings or shared.load_settings()
    if provider is None:
        # Same dispatch rule as ``handlers._provider_from_settings``:
        # cloud mode reads ``cloud_model`` so the user can carry both
        # a local-Ollama model AND a cloud model at once. Inlined
        # rather than imported because planner.py is also imported
        # by smoke tests that don't set up the handlers module.
        _provider_name = (settings.get("provider") or "ollama").lower().strip()
        _model = (settings.get("cloud_model") if _provider_name == "openai"
                  else settings.get("model"))
        provider = get_provider(
            _provider_name,
            host=settings.get("host"),
            model=_model,
            api_base=settings.get("api_base"),
            api_key=settings.get("api_key"),
        )

    # ── Load or create session ─────────────────────────────────────────
    session: dict
    if session_id:
        session = memory.load_session(session_id) or memory.new_session(
            goal or "(resumed)",
            model=settings.get("model") or shared.DEFAULT_MODEL,
            provider=settings.get("provider") or "ollama",
        )
    else:
        if not goal or not goal.strip():
            return {"ok": False, "error": "A goal is required to start a new session."}
        session = memory.new_session(
            goal,
            model=settings.get("model") or shared.DEFAULT_MODEL,
            provider=settings.get("provider") or "ollama",
        )
        _record_turn(session, role="user", content=goal)

    # If this is a continuation with a NEW user message, append it.
    if session_id and goal and goal.strip() and not confirmed_call_id:
        _record_turn(session, role="user", content=goal)
        # Reset status — we're driving the loop again from the user's new turn.
        session["status"] = "running"
        session["final_answer"] = ""

    # If we're confirming a parked write, the planner picks back up
    # from where it stopped. We do NOT add a fresh user message.

    # Persist before the loop so partial state survives a crash.
    memory.save_session(session)

    # ── Build the running messages list ────────────────────────────────
    messages   = _build_history(session, settings=settings)
    tool_specs = skills_module.list_tool_specs()
    max_turns  = int(settings.get("max_turns") or shared.DEFAULT_MAX_TURNS)
    turns_used = int(session.get("turns_used") or 0)

    # ── Loop ───────────────────────────────────────────────────────────
    final_answer = ""
    status       = "ok"
    while turns_used < max_turns:
        # Cooperative cancellation check (Phase 3c). The planner now
        # runs on a daemon thread spawned by handlers._handle_chat,
        # which means the user can hit Cancel mid-flight via
        # /pilot/cancel. That endpoint marks status='cancelled' on
        # disk; we honour it at the top of every turn so the loop
        # exits cleanly without firing another LLM call.
        try:
            fresh = memory.load_session(session.get("session_id") or "")
        except Exception:
            fresh = None
        if isinstance(fresh, dict) and fresh.get("status") == "cancelled":
            session["status"] = "cancelled"
            session["final_answer"] = (
                final_answer or "Cancelled by the user before turn "
                                f"{turns_used + 1}."
            )
            session["turns_used"] = turns_used
            session.pop("pending", None)
            memory.save_session(session)
            return {"ok": True, "session": session, "cancelled": True}

        turn_idx = turns_used + 1

        # ── Live partial-progress hook ────────────────────────────────
        # Phase 3d: with streaming chat, we receive tokens as they
        # arrive. Surface them on the session so the UI poller can
        # render a "thinking — partial reply" view. Throttled to one
        # disk write per second (small-model token rates push 50+
        # tokens/sec; writing every chunk would beat up the SSD and
        # blow up the JSON file size). The partial field is cleared
        # when the turn completes so it doesn't stick around.
        sid = session.get("session_id") or ""
        last_persist = [0.0]    # mutable closure for the throttle
        def _on_chunk(text: str, _turn=turn_idx, _sid=sid):
            now = time.monotonic()
            if now - last_persist[0] < 1.0:
                return
            last_persist[0] = now
            try:
                # Reload-merge-save: the cancellation check, the user
                # message, and tool-call results all touch the same
                # file from different threads on a busy session, so
                # we always write back ON TOP of the latest disk
                # state to avoid clobbering a concurrent update.
                disk = memory.load_session(_sid) or session
                disk["partial_assistant"] = {
                    "turn":        _turn,
                    "text":        text[-2000:],   # cap so the file stays small
                    "ts":          shared.now_iso(),
                }
                memory.save_session(disk)
            except Exception:
                pass

        resp: ChatResponse = provider.chat(
            messages,
            tools=tool_specs,
            model=settings.get("model"),
            temperature=0.2,
            timeout=settings.get("turn_timeout_sec"),
            on_chunk=_on_chunk,
        )
        # The turn completed (success OR error); the partial preview
        # is no longer relevant.
        session.pop("partial_assistant", None)
        session["elapsed_ms"] = int(session.get("elapsed_ms") or 0) + int(resp.elapsed_ms)
        if not resp.ok:
            _record_turn(session, role="assistant", content=f"[provider error] {resp.error}")
            status = "error"
            session["status"] = status
            session["final_answer"] = f"Provider error: {resp.error}"
            session["turns_used"] = turns_used
            memory.save_session(session)
            return {"ok": False, "session": session, "error": resp.error}

        # Record the assistant message (could carry tool calls and/or text).
        _record_turn(
            session,
            role="assistant",
            content=resp.content,
            tool_calls=resp.tool_calls or None,
        )
        messages.append(ChatMessage(
            role="assistant", content=resp.content, tool_calls=resp.tool_calls,
        ))
        memory.save_session(session)
        turns_used += 1
        session["turns_used"] = turns_used

        if not resp.tool_calls:
            # Plain final answer.
            final_answer = resp.content or ""
            status = "ok"
            break

        # ── Run each emitted tool call (sequential) ────────────────────
        loop_should_break = False
        for tc in resp.tool_calls:
            # Idempotency: if this call_id was already executed in
            # this session (double-clicked Approve, network retry,
            # planner re-entry…) skip the work and tell the LLM what
            # we already know. This MUST be checked BEFORE the
            # confirmation gate or a second confirm round-trip would
            # re-fire the skill.
            if _has_already_executed(session, tc.call_id):
                already_msg = _safe_json({
                    "ok":      True,
                    "skipped": True,
                    "reason":  "already_executed",
                    "message": (
                        f"{tc.name} (call_id={tc.call_id}) was already "
                        "executed in this session; skipping the duplicate."
                    ),
                })
                _record_turn(
                    session, role="tool", content=already_msg,
                    tool_call_id=tc.call_id, name=tc.name,
                )
                messages.append(ChatMessage(
                    role="tool", content=already_msg,
                    tool_call_id=tc.call_id, name=tc.name,
                ))
                memory.save_session(session)
                if confirmed_call_id and tc.call_id == confirmed_call_id:
                    confirmed_call_id = None
                continue

            if _needs_confirmation(tc, settings=settings,
                                   pre_approved_call_id=confirmed_call_id):
                session["status"] = "pending_confirmation"
                session["pending"] = {
                    "call_id":   tc.call_id,
                    "name":      tc.name,
                    "arguments": tc.arguments,
                    "ts":        shared.now_iso(),
                }
                memory.save_session(session)
                return {
                    "ok":      True,
                    "session": session,
                    "pending": session["pending"],
                }
            t0 = time.monotonic()
            result = skills_module.execute_skill(tc.name, tc.arguments or {})
            dt = int((time.monotonic() - t0) * 1000)
            _record_tool_result(session, turn=turn_idx, call=tc,
                                result=result, elapsed_ms=dt)
            # Mark mutating skills as executed so a second pass with
            # the same call_id no-ops. Read skills are safe to repeat
            # but we record them too — costs nothing and keeps the
            # trace honest.
            _mark_executed(session, tc.call_id)
            tool_msg_content = _safe_json(result)
            _record_turn(
                session, role="tool", content=tool_msg_content,
                tool_call_id=tc.call_id, name=tc.name,
            )
            messages.append(ChatMessage(
                role="tool", content=tool_msg_content,
                tool_call_id=tc.call_id, name=tc.name,
            ))
            memory.save_session(session)
            # Only the first parked-confirmation flag clears once consumed.
            if confirmed_call_id and tc.call_id == confirmed_call_id:
                confirmed_call_id = None
        if loop_should_break:
            break
        # After running tool calls, loop back so the model can
        # continue (it normally emits the final summary on the next turn).

    else:
        # Hit max_turns without a non-tool reply.
        status = "halt_max_turns"

    session["status"]       = status
    session["final_answer"] = final_answer
    session["turns_used"]   = turns_used
    session.pop("pending", None)
    memory.save_session(session)
    return {"ok": True, "session": session, "final_answer": final_answer}


# ── Helpers ──────────────────────────────────────────────────────────────
def _safe_json(obj: Any) -> str:
    """Serialise a tool result for inclusion in the next ``role="tool"`` message.

    Hard-cap at ~4 KB so a chatty skill can't blow the context window.
    """
    import json
    try:
        s = json.dumps(obj, default=str)
    except Exception as exc:
        s = json.dumps({"ok": False, "error": f"unserialisable result: {exc}"})
    return s if len(s) <= 4000 else s[:3990] + "...TRUNC"
