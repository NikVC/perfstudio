"""Smoke tests for Phase 3c — async chat / confirm execution.

Pins:
* POST /pilot/chat returns within milliseconds (NOT blocked on the LLM).
* The planner runs on a daemon thread; the response carries a session
  with status='running' so the existing UI poller picks up turns
  as the planner persists them.
* POST /pilot/confirm follows the same async pattern.
* A second concurrent Send to the same session is refused (HTTP 409)
  instead of stepping on the in-flight runner.
* The planner now honours ``status='cancelled'`` between turns —
  /pilot/cancel actually stops a long run cooperatively.
* The /pilot/chat thread runs even when the LLM call hangs forever
  (the browser's HTTP request still completes immediately).
"""

from __future__ import annotations

import sys
import threading
import time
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


# ── Helpers: fake provider that never returns ────────────────────────────
class _NeverReturnsProvider:
    """A ChatProvider whose ``chat()`` blocks until told to release.

    Lets us prove the HTTP endpoint returns IMMEDIATELY even when the
    LLM is taking 9 minutes — without ever actually waiting 9 min.
    """
    name = "never"

    def __init__(self):
        self.release = threading.Event()
        self.entered = threading.Event()

    def chat(self, messages, *, tools=None, model=None,
             temperature=0.2, max_tokens=None, timeout=None,
             on_chunk=None):
        from tools.lr_pilot.providers import ChatResponse
        self.entered.set()
        # Block until the test releases us OR a timeout. We cap at 5 s
        # so a runaway test never wedges the suite — the production
        # provider has no such cap (which is the whole problem).
        self.release.wait(timeout=5.0)
        return ChatResponse(
            ok=True, content="(released)", tool_calls=[],
            finish_reason="stop", elapsed_ms=1, model="never",
        )

    def health(self):
        return {"ok": True}


def _patch_provider(monkeypatch, fake):
    from tools.lr_pilot import handlers as h
    from tools.lr_pilot import planner as p
    monkeypatch.setattr(h, "get_provider",
                        lambda *a, **k: fake, raising=True)
    monkeypatch.setattr(p, "get_provider",
                        lambda *a, **k: fake, raising=True)


def _capture_send_json():
    """Helper: build a (capture_fn, holder) pair the way handlers expect."""
    holder = {}
    def capture(payload, status=200):
        holder["payload"] = payload
        holder["status"]  = status
    return capture, holder


# ── /pilot/chat returns within milliseconds ──────────────────────────────
def test_chat_returns_immediately_even_when_llm_hangs(monkeypatch):
    from tools.lr_pilot import handlers as h
    fake = _NeverReturnsProvider()
    _patch_provider(monkeypatch, fake)

    # Use a unique session-id space so this test never collides with a
    # session left behind by the user's real chats.
    cap, holder = _capture_send_json()
    started = time.monotonic()
    h._handle_chat('{"goal": "hello async world"}', cap)
    elapsed_ms = int((time.monotonic() - started) * 1000)

    assert elapsed_ms < 1500, \
        f"_handle_chat must return promptly; took {elapsed_ms} ms"
    payload = holder["payload"]
    assert payload["ok"] is True
    assert payload.get("_async") is True
    assert "session" in payload
    sess = payload["session"]
    assert sess["status"] == "running"
    assert sess["session_id"]
    # The user message must have been appended synchronously so the
    # browser's first render shows it immediately.
    msgs = sess.get("messages") or []
    assert any(m.get("role") == "user" and m.get("content") == "hello async world"
               for m in msgs), "user message should be on the seeded session"

    # Let the fake provider finish so the daemon thread doesn't dangle
    # for the rest of the suite.
    fake.release.set()
    # Give the bg thread a moment to wind down.
    time.sleep(0.1)


def test_confirm_returns_immediately_with_async_flag(monkeypatch):
    from tools.lr_pilot import handlers as h
    from tools.lr_pilot import memory
    from tools.lr_pilot import shared as ps

    fake = _NeverReturnsProvider()
    _patch_provider(monkeypatch, fake)

    # Pre-seed a session with a parked confirmation. We synthesise it
    # the way the planner would.
    sess = memory.new_session("confirm me",
                               model=ps.DEFAULT_MODEL, provider="ollama")
    sess["status"]  = "pending_confirmation"
    sess["pending"] = {"call_id": "call_xyz", "name": "kill_pid",
                       "arguments": {"pid": 1234}, "ts": ps.now_iso()}
    memory.save_session(sess)

    cap, holder = _capture_send_json()
    started = time.monotonic()
    h._handle_confirm(
        f'{{"session_id": "{sess["session_id"]}", "call_id": "call_xyz"}}',
        cap,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    assert elapsed_ms < 1500, \
        f"_handle_confirm must return promptly; took {elapsed_ms} ms"
    p = holder["payload"]
    assert p["ok"] is True
    assert p.get("_async") is True
    assert p["session"]["status"] == "running"
    # The pending block must be cleared so the UI stops showing the banner.
    assert "pending" not in p["session"] or not p["session"]["pending"]

    fake.release.set()
    memory.delete_session(sess["session_id"])
    time.sleep(0.1)


# ── Concurrent Send is refused, not silently dropped ─────────────────────
def test_concurrent_send_returns_409(monkeypatch):
    from tools.lr_pilot import handlers as h
    from tools.lr_pilot import memory
    from tools.lr_pilot import shared as ps

    fake = _NeverReturnsProvider()
    _patch_provider(monkeypatch, fake)

    # First chat — fires off the bg thread, leaves status=running.
    cap1, holder1 = _capture_send_json()
    h._handle_chat('{"goal": "first"}', cap1)
    sid = holder1["payload"]["session"]["session_id"]
    # Wait until the bg thread has actually entered the provider so
    # there's no race window where the second call wins.
    assert fake.entered.wait(timeout=2.0), \
        "background planner never reached provider.chat"

    # Second chat for the SAME session must refuse.
    cap2, holder2 = _capture_send_json()
    h._handle_chat(
        f'{{"goal": "second", "session_id": "{sid}"}}', cap2,
    )
    p2 = holder2["payload"]
    assert p2["ok"] is False
    assert holder2["status"] == 409
    assert "already" in p2["error"].lower() or "running" in p2["error"].lower()

    fake.release.set()
    memory.delete_session(sid)
    time.sleep(0.1)


# ── /pilot/cancel actually stops the planner between turns ───────────────
def test_planner_honours_cancellation_between_turns():
    """The planner reloads the session file at the top of every turn
    loop iteration. A status='cancelled' write made via /pilot/cancel
    must cause the loop to exit cleanly without firing another
    provider.chat() call.
    """
    from tools.lr_pilot import planner, memory, shared as ps

    sess = memory.new_session("cancel mid-run",
                               model=ps.DEFAULT_MODEL, provider="ollama")
    sess.setdefault("messages", []).append({
        "role": "user", "content": "do something long", "ts": ps.now_iso(),
    })
    memory.save_session(sess)

    # Pre-mark the session as cancelled BEFORE the loop runs. The first
    # iteration's cancellation check must catch this and exit.
    sess["status"] = "cancelled"
    memory.save_session(sess)

    # Build a provider that would loop forever via tool calls if asked.
    class _LoopProvider:
        name = "loop"
        chat_calls = 0
        def chat(self, messages, *, tools=None, model=None,
                 temperature=0.2, max_tokens=None, timeout=None,
                 on_chunk=None):
            from tools.lr_pilot.providers import ChatResponse
            type(self).chat_calls += 1
            return ChatResponse(
                ok=True, content="should never reach this",
                tool_calls=[], finish_reason="stop",
                elapsed_ms=1, model="loop",
            )
        def health(self):
            return {"ok": True}

    out = planner.run_chat(
        session_id=sess["session_id"],
        provider=_LoopProvider(),
        settings=ps.load_settings(),
    )
    assert out.get("cancelled") is True
    assert _LoopProvider.chat_calls == 0, \
        "planner must NOT call provider.chat after a pre-cancellation"
    fresh = memory.load_session(sess["session_id"])
    assert fresh and fresh.get("status") == "cancelled"
    memory.delete_session(sess["session_id"])


def test_planner_keeps_running_when_session_is_not_cancelled():
    """Inverse pin: if the session is NOT cancelled, the planner does
    NOT short-circuit. Stops the previous test from accidentally
    masking a real bug where the cancellation check is too eager.
    """
    from tools.lr_pilot import planner, memory, shared as ps

    sess = memory.new_session("keep running",
                               model=ps.DEFAULT_MODEL, provider="ollama")
    sess.setdefault("messages", []).append({
        "role": "user", "content": "say hi", "ts": ps.now_iso(),
    })
    memory.save_session(sess)

    class _OneShotProvider:
        name = "oneshot"
        chat_calls = 0
        def chat(self, messages, *, tools=None, model=None,
                 temperature=0.2, max_tokens=None, timeout=None,
                 on_chunk=None):
            from tools.lr_pilot.providers import ChatResponse
            type(self).chat_calls += 1
            return ChatResponse(
                ok=True, content="hello back",
                tool_calls=[], finish_reason="stop",
                elapsed_ms=1, model="oneshot",
            )
        def health(self):
            return {"ok": True}

    out = planner.run_chat(
        session_id=sess["session_id"],
        provider=_OneShotProvider(),
        settings=ps.load_settings(),
    )
    assert out.get("ok") is True
    assert out.get("cancelled") is None
    assert _OneShotProvider.chat_calls == 1
    memory.delete_session(sess["session_id"])


# ── The bg runner does NOT hang the suite when the planner crashes ──────
def test_planner_crash_marks_session_error(monkeypatch):
    """When the background planner crashes (provider returns garbage,
    skill explodes, etc.) the session must end up with status='error'
    so the UI's "running…" spinner stops eventually.
    """
    from tools.lr_pilot import handlers as h
    from tools.lr_pilot import memory

    class _CrashingProvider:
        name = "crash"
        def chat(self, *a, **k):
            raise RuntimeError("simulated provider explosion")
        def health(self):
            return {"ok": True}

    _patch_provider(monkeypatch, _CrashingProvider())

    cap, holder = _capture_send_json()
    h._handle_chat('{"goal": "boom"}', cap)
    sid = holder["payload"]["session"]["session_id"]

    # Poll up to 3 s for the crash bookkeeping to land. Local CI is
    # slow on cold caches; the real bg thread completes in <100 ms.
    final = None
    for _ in range(30):
        time.sleep(0.1)
        final = memory.load_session(sid)
        if final and final.get("status") == "error":
            break
    assert final and final.get("status") == "error", \
        f"planner crash should mark session as error, got {final and final.get('status')!r}"
    assert "Planner crashed" in final.get("final_answer", "")
    memory.delete_session(sid)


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
    print(" LR Pilot — Phase 3c (async chat / cancel) smoke tests")
    print("=" * 60)
    tests = [
        ("/pilot/chat returns immediately even when LLM hangs", test_chat_returns_immediately_even_when_llm_hangs),
        ("/pilot/confirm returns immediately with _async flag", test_confirm_returns_immediately_with_async_flag),
        ("Concurrent Send returns 409",                          test_concurrent_send_returns_409),
        ("planner honours cancellation between turns",           test_planner_honours_cancellation_between_turns),
        ("planner keeps running when session NOT cancelled",     test_planner_keeps_running_when_session_is_not_cancelled),
        ("planner crash marks session status=error",             test_planner_crash_marks_session_error),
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
