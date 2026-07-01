"""Smoke tests for the LR Pilot recording-status feedback loop.

Pins:
1. The new ``wait_for_recording`` skill is registered, NON-mutating
   (no confirmation gate — it's a read-only sync primitive), and has
   a sane JSON schema with timeout_sec + poll_interval_sec.
2. ``wait_for_recording`` returns done=True with a useful summary as
   soon as the recorder reports a terminal status (finished /
   failed / cancelled).
3. ``wait_for_recording`` honours its timeout — it returns timed_out=
   True without blocking forever when the recorder stays running.
4. The summary string is human-readable and mentions the run_id +
   request count when the recording finished.
5. ``_skill_get_recorder_state`` (Phase 1) still works — we do NOT
   regress it just because we added a polling sibling.
6. The Pilot system prompt now references ``wait_for_recording`` so
   the LLM knows to chain it after start_recording.
7. The Pilot HTML carries the live-status card DOM and the poll
   wiring (``startRecordingPoll`` runs on boot).
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


# ── 1. Skill is registered correctly ─────────────────────────────────────
def test_wait_for_recording_skill_is_registered():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    assert "wait_for_recording" in reg, "missing wait_for_recording skill"
    s = reg["wait_for_recording"]
    assert s.mutating is False, \
        "wait_for_recording must be read-only (no confirmation gate)"
    assert s.spec.parameters.get("type") == "object"
    props = s.spec.parameters.get("properties") or {}
    assert "timeout_sec" in props, "schema missing timeout_sec"
    assert "poll_interval_sec" in props, "schema missing poll_interval_sec"
    # A read skill must NOT be in the 'write' category — that's reserved
    # for things the confirmation gate covers.
    assert s.category != "write"


# ── 2. Skill loops until terminal ────────────────────────────────────────
class _FakeRecorderModule:
    """Stand-in for tools.lr_recorder.handlers — exposes handle_get."""
    __name__ = "fake_recorder_handlers"

    def __init__(self, sequence):
        # ``sequence`` is a list of payloads we'll return on successive
        # /rec/state calls. Once exhausted the last item is reused.
        self.sequence = list(sequence)
        self.calls = 0

    def handle_get(self, path, send_json, raw_handler=None):
        if path != "/rec/state":
            return False
        self.calls += 1
        idx = min(self.calls - 1, len(self.sequence) - 1)
        send_json(self.sequence[idx], 200)
        return True


def _patch_recorder(monkeypatch, fake):
    """Make actions.recorder_handlers() return our fake."""
    from tools.lr_pilot import actions as pa
    monkeypatch.setattr(pa, "_lr_recorder_handlers", fake, raising=True)


def test_wait_for_recording_returns_when_finished(monkeypatch):
    fake = _FakeRecorderModule([
        # Poll #1: still running.
        {"ok": True, "running": True,
         "state": {"status": "recording", "run_id": "r-001",
                   "requests_captured": 0}},
        # Poll #2: still converting (HAR → Action.c).
        {"ok": True, "running": True,
         "state": {"status": "converting", "run_id": "r-001",
                   "requests_captured": 12}},
        # Poll #3: finished.
        {"ok": True, "running": False,
         "state": {"status": "finished", "run_id": "r-001",
                   "requests_captured": 14, "har_size": 32 * 1024,
                   "har_available": True,
                   "artifacts": {"zip_path": "C:/recordings/r-001.zip"}}},
    ])
    _patch_recorder(monkeypatch, fake)

    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("wait_for_recording", {
        "timeout_sec": 10, "poll_interval_sec": 0.5,
    })
    assert out["ok"] is True, out
    assert out["done"] is True, out
    assert out["status"] == "finished", out
    assert out["run_id"] == "r-001"
    assert out["requests_captured"] == 14
    assert out["har_size"] == 32 * 1024
    assert "finished successfully" in (out["summary"] or "").lower()
    assert "14 HTTP requests captured" in (out["summary"] or "")
    assert fake.calls >= 3, "should have polled at least 3 times"


def test_wait_for_recording_returns_when_failed(monkeypatch):
    fake = _FakeRecorderModule([
        {"ok": True, "running": True,
         "state": {"status": "recording", "run_id": "r-002"}},
        {"ok": True, "running": False,
         "state": {"status": "failed", "run_id": "r-002",
                   "error": "Playwright timeout on selector #login"}},
    ])
    _patch_recorder(monkeypatch, fake)

    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("wait_for_recording", {
        "timeout_sec": 5, "poll_interval_sec": 0.3,
    })
    assert out["done"] is True
    assert out["status"] == "failed"
    summary = (out["summary"] or "").lower()
    assert "failed" in summary
    assert "playwright timeout" in summary, out["summary"]


def test_wait_for_recording_respects_timeout(monkeypatch):
    """If the recorder never reaches a terminal state, the skill must
    return ``done=False, timed_out=True`` instead of blocking forever."""
    fake = _FakeRecorderModule([
        {"ok": True, "running": True,
         "state": {"status": "recording", "run_id": "r-003"}},
    ])
    _patch_recorder(monkeypatch, fake)

    from tools.lr_pilot import skills as sk
    import time as _t
    t0 = _t.monotonic()
    out = sk.execute_skill("wait_for_recording", {
        "timeout_sec": 5, "poll_interval_sec": 0.3,
    })
    dt = _t.monotonic() - t0
    assert out["done"] is False
    assert out["timed_out"] is True
    assert out["elapsed_sec"] >= 5
    # Tolerance: the loop sleeps in 0.3s slices — total should land
    # somewhere near 5s, never wildly more.
    assert dt < 8.0, f"wait_for_recording slept too long: {dt}s"
    assert "still" in (out["summary"] or "").lower()


def test_wait_for_recording_handles_missing_recorder(monkeypatch):
    """When the recorder module isn't loaded at all, the skill must
    still return cleanly (with done=False) — never raise."""
    from tools.lr_pilot import actions as pa
    monkeypatch.setattr(pa, "_lr_recorder_handlers", None, raising=True)
    from tools.lr_pilot import skills as sk
    out = sk.execute_skill("wait_for_recording", {
        "timeout_sec": 2, "poll_interval_sec": 0.3,
    })
    assert out["ok"] is True, out
    assert out["done"] is False
    assert out["timed_out"] is True


# ── 3. Phase-1 read skill still works ────────────────────────────────────
def test_get_recorder_state_still_present():
    from tools.lr_pilot import skills as sk
    reg = sk.get_registry()
    assert "get_recorder_state" in reg
    assert reg["get_recorder_state"].mutating is False


# ── 4. System prompt teaches the chain ──────────────────────────────────
def test_system_prompt_mentions_wait_for_recording():
    from tools.lr_pilot import planner
    sp = planner.SYSTEM_PROMPT.lower()
    assert "wait_for_recording" in sp, "system prompt must teach the new skill"
    # And the chain — start_recording → wait_for_recording.
    assert "after the user approves start_recording" in sp \
        or "after start_recording" in sp \
        or 'chain a wait_for_recording' in sp, \
        "system prompt must teach the post-recording follow-up"


# ── 5. UI carries the status card + poller ───────────────────────────────
def test_ui_has_recording_status_card():
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        'id="recCard"',                # DOM container
        '.rec-card',                   # CSS class
        '.rec-card.running',           # running variant has its own style
        'rec-pulse',                   # pulse animation for the running dot
        'function refreshRecording',   # poll loop
        'function startRecordingPoll', # boot wiring
        'startRecordingPoll();',       # called from boot
        '/rec/state',                  # endpoint we actually poll
        'function cancelRecording',    # stop button hook
    ]
    for token in must_have:
        assert token in html, f"UI missing: {token!r}"


def test_ui_recording_card_has_action_links():
    """The success/failed/cancelled cards must offer one-click navigation
    to the LR Recorder / LR Agent / LR Pipeline pages instead of forcing
    the user to navigate manually. The success card must also offer a
    direct 'Send to Agent' button so the user can move the bundle into
    the pipeline without having to ask Pilot in chat."""
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        '/tools/lr-recorder',          # link target on success/failed cards
        '/tools/lr-pipeline',          # link target after Send-to-Agent succeeds
        '📂 Open Recorder',             # button label so it's discoverable
        '▶ Send to Agent',              # one-click pipeline kickoff
        'function sendRecordingToAgent', # handler defined
        'function cancelRecAutoHide',  # hover/click cancels the auto-hide
        '/rec/send_to_agent',          # endpoint the button POSTs to
        'target="_blank"',             # links open in a new tab
    ]
    for token in must_have:
        assert token in html, f"UI missing action button: {token!r}"


def test_ui_handed_to_agent_card_chains_to_full_pipeline():
    """After Send-to-Agent succeeds, the next card must offer a
    one-click 'Run full pipeline' button (so the user can chain
    enhance → scenario → validate → execute → report → verdict
    without leaving Pilot), AND a way to cancel a running pipeline
    from the same banner."""
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        'function renderHandedToAgentCard',  # transition state exists
        'function runFullPipeline',          # one-click pipeline kickoff
        'function cancelPipelineFromBanner', # cancel button hook
        '▶ Run full pipeline',                # button label
        '⏹ Cancel pipeline',                  # cancel-from-banner label
        '/agent/start',                      # endpoint runFullPipeline POSTs to
        '/agent/cancel',                     # endpoint cancelPipelineFromBanner POSTs to
        'Live progress',                     # explainer copy on the running card
    ]
    for token in must_have:
        assert token in html, f"UI missing pipeline-kickoff hook: {token!r}"


# ── Runner ───────────────────────────────────────────────────────────────
class _MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, name, value, raising=True):
        if raising and not hasattr(target, name):
            raise AttributeError(f"{target} has no attribute {name!r}")
        old = getattr(target, name, None)
        self._undo.append((target, name, old))
        setattr(target, name, value)

    def undo(self):
        while self._undo:
            target, name, old = self._undo.pop()
            try:
                setattr(target, name, old)
            except Exception:
                pass


def _run(name, fn):
    try:
        kw = {}
        if "monkeypatch" in fn.__code__.co_varnames:
            kw["monkeypatch"] = _MonkeyPatch()
            fn(**kw)
            kw["monkeypatch"].undo()
        else:
            fn()
        print(f"  PASS  {name}")
        return True
    except Exception as exc:
        import traceback as _tb
        print(f"  FAIL  {name}: {exc}")
        _tb.print_exc()
        return False


if __name__ == "__main__":
    print("=" * 60)
    print(" LR Pilot — recording-status smoke tests")
    print("=" * 60)
    tests = [
        ("wait_for_recording skill registered (read-only)",  test_wait_for_recording_skill_is_registered),
        ("wait_for_recording: returns when finished",        test_wait_for_recording_returns_when_finished),
        ("wait_for_recording: returns when failed",          test_wait_for_recording_returns_when_failed),
        ("wait_for_recording: respects timeout",             test_wait_for_recording_respects_timeout),
        ("wait_for_recording: handles missing recorder",     test_wait_for_recording_handles_missing_recorder),
        ("get_recorder_state still present",                 test_get_recorder_state_still_present),
        ("system prompt teaches the chain",                  test_system_prompt_mentions_wait_for_recording),
        ("UI has live recording status card + poller",       test_ui_has_recording_status_card),
        ("UI recording card has action links + buttons",     test_ui_recording_card_has_action_links),
        ("UI handed-to-agent card chains to full pipeline",  test_ui_handed_to_agent_card_chains_to_full_pipeline),
    ]
    failures = 0
    for n, f in tests:
        if not _run(n, f):
            failures += 1
    print("-" * 60)
    if failures:
        print(f"  {failures} FAILED out of {len(tests)}")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
