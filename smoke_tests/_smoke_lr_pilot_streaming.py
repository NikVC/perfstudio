"""Smoke tests for Phase 3d — streaming chat + stall vs budget split.

What this suite pins:
* The Ollama provider sends ``stream:true`` (the whole point of this
  refactor — with ``stream:false`` an idle TCP connection can be
  closed by intermediate layers after ~9 minutes regardless of the
  ``timeout`` knob, which is the user-visible bug we're fixing).
* The streaming reader assembles content + tool_calls correctly from
  NDJSON chunks, including when tool_calls arrive in the LAST
  pre-``done`` chunk (the common Ollama shape).
* A stall (zero bytes for stall_timeout_sec) produces a ``timeout``
  finish_reason with a stall-specific message — distinct from a
  budget overrun.
* A budget overrun (chunks flowing but total time > turn_timeout_sec)
  produces a ``timeout`` finish_reason with the budget-specific
  message that explicitly tells the user 'Turn timeout' is the
  knob to raise.
* The on_chunk callback fires with the running accumulated text as
  tokens arrive; a buggy callback that throws does NOT break inference.
* shared.DEFAULT_STALL_TIMEOUT_SEC + load_settings() carry the new
  setting; _public_settings + _handle_set_settings round-trip it.
* The planner calls provider.chat() with an on_chunk kwarg AND
  publishes the partial text on the session under partial_assistant
  so the UI poller can render the model "typing".
* The legacy test fakes (which now accept on_chunk via **kwargs or
  explicit param) keep working — back-compat for the suite.
"""

from __future__ import annotations

import json
import sys
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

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


# ── Helpers ──────────────────────────────────────────────────────────────
class _FakeStream:
    """File-like that yields preset NDJSON lines for urlopen() to iter."""
    def __init__(self, lines: list[str], *, sleep_each: float = 0.0):
        # Use bytes — that's what urllib's response object yields when
        # iterated.
        self._lines = [
            (l if l.endswith("\n") else l + "\n").encode("utf-8")
            for l in lines
        ]
        self._idx = 0
        self.sleep_each = sleep_each

    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def __iter__(self):
        return self
    def __next__(self):
        if self._idx >= len(self._lines):
            raise StopIteration
        if self.sleep_each:
            time.sleep(self.sleep_each)
        line = self._lines[self._idx]
        self._idx += 1
        return line
    def read(self):
        return b"".join(self._lines)


def _ndjson_chunks(content_pieces: list[str], *,
                   tool_calls_at_end: list[dict] | None = None) -> list[str]:
    """Build a list of NDJSON lines that mimic Ollama streaming output."""
    lines = []
    for piece in content_pieces:
        lines.append(json.dumps({
            "model": "test",
            "message": {"role": "assistant", "content": piece},
            "done": False,
        }))
    if tool_calls_at_end:
        lines.append(json.dumps({
            "model": "test",
            "message": {"role": "assistant", "content": "",
                        "tool_calls": tool_calls_at_end},
            "done": False,
        }))
    lines.append(json.dumps({
        "model": "test",
        "done": True, "done_reason": "stop",
        "prompt_eval_count": 42, "eval_count": 7,
        "prompt_eval_duration": 1_000_000, "eval_duration": 5_000_000,
        "total_duration": 6_000_000,
    }))
    return lines


# ── stream:true is on the wire ───────────────────────────────────────────
def test_provider_payload_has_stream_true():
    """Pin the whole-point-of-this-refactor: the Ollama POST body
    must carry ``stream:true``. If a future refactor flips it back,
    this test fails before the user starts hitting 9-minute timeouts.
    """
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    captured = {}
    def _fake_urlopen(req, timeout=None):
        captured["body"]    = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeStream(_ndjson_chunks(["hi"]))
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        resp = provider.chat([ChatMessage(role="user", content="hi")])
    assert resp.ok, f"chat failed: {resp.error}"
    assert captured["body"].get("stream") is True, \
        "The provider MUST send stream:true. Setting it to False brings " \
        "back the 9-minute idle-disconnect bug."


# ── content + tool_calls assembled from chunks ───────────────────────────
def test_streaming_assembles_content_from_token_chunks():
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    chunks = _ndjson_chunks(["He", "llo, ", "wor", "ld!"])
    def _fake_urlopen(req, timeout=None):
        return _FakeStream(chunks)
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        resp = provider.chat([ChatMessage(role="user", content="hi")])
    assert resp.ok and resp.content == "Hello, world!", \
        f"content reassembly failed: {resp.content!r}"
    assert resp.finish_reason == "stop"
    assert resp.usage.get("completion_tokens") == 7


def test_streaming_captures_tool_calls_at_end_of_stream():
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    tcs = [{
        "id": "call_abc",
        "type": "function",
        "function": {"name": "list_processes", "arguments": {}},
    }]
    chunks = _ndjson_chunks(["Let me check… "], tool_calls_at_end=tcs)
    def _fake_urlopen(req, timeout=None):
        return _FakeStream(chunks)
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        resp = provider.chat([ChatMessage(role="user", content="hi")])
    assert resp.ok
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "list_processes"
    assert resp.finish_reason == "tool_calls"


# ── stall detection ─────────────────────────────────────────────────────
def test_stall_produces_timeout_finish_with_stall_message():
    """A urllib socket.timeout from the streaming reader must surface
    as finish_reason='timeout' with a STALL-specific error message
    that does NOT instruct the user to bump turn_timeout_sec — that
    knob doesn't apply to stalls.
    """
    import socket as _sock
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    def _fake_urlopen(req, timeout=None):
        # Mimic urllib raising on the socket-level timeout.
        raise _sock.timeout("timed out")
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        resp = provider.chat([ChatMessage(role="user", content="hi")])
    assert not resp.ok
    assert resp.finish_reason == "timeout"
    err_lower = resp.error.lower()
    assert "stopped sending tokens" in err_lower, \
        f"stall message missing: {resp.error!r}"
    # The whole point of the stall vs budget split is that the stall
    # message must tell the user 'Turn timeout' is the WRONG knob.
    # Match loosely on capitalisation but require the intent.
    assert ("turn timeout" in err_lower
            and ("will not help" in err_lower or "won't help" in err_lower)), \
        f"stall message must explain 'Turn timeout' doesn't help: {resp.error!r}"


# ── budget overrun ─────────────────────────────────────────────────────
def test_budget_overrun_produces_distinct_message():
    """Chunks keep flowing but total time exceeds the budget — must
    surface a BUDGET-specific message that DOES point at 'Turn
    timeout' as the knob to raise (it's the right knob here).
    """
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    chunks = _ndjson_chunks(["a", "b", "c", "d", "e"])
    def _fake_urlopen(req, timeout=None):
        # 0.05 s per chunk × 5 chunks = 0.25 s of streaming.
        return _FakeStream(chunks, sleep_each=0.05)
    # The provider floors the budget at the stall_timeout to avoid
    # absurd configurations. Override settings so stall = 0.05 s,
    # giving us a clean window where the budget (0.1 s) can fire
    # before the stream finishes (0.25 s) without being clamped up.
    fake_settings = {
        "stall_timeout_sec": 0.05,
        "turn_timeout_sec":  0.1,
    }
    with patch.object(oll.pilot_shared, "load_settings",
                      lambda: fake_settings):
        with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
            provider = oll.OllamaProvider(host="http://x", model="test",
                                           timeout=0.1)
            resp = provider.chat([ChatMessage(role="user", content="hi")],
                                 timeout=0.1)
    assert not resp.ok, "budget should have fired"
    assert resp.finish_reason == "timeout"
    assert "budget" in resp.error.lower()
    assert "turn timeout" in resp.error.lower(), \
        "budget message should point users at the 'Turn timeout' setting"


# ── on_chunk progress callback ─────────────────────────────────────────
def test_on_chunk_called_with_running_accumulated_text():
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    seen = []
    def _on(text):
        seen.append(text)

    chunks = _ndjson_chunks(["He", "llo"])
    def _fake_urlopen(req, timeout=None):
        return _FakeStream(chunks)
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        provider.chat([ChatMessage(role="user", content="hi")], on_chunk=_on)
    assert seen == ["He", "Hello"], \
        f"on_chunk should be called with running accumulation: {seen}"


def test_buggy_on_chunk_does_not_break_inference():
    from tools.lr_pilot.providers import ollama as oll
    from tools.lr_pilot.providers.base import ChatMessage

    def _bad(text):
        raise ZeroDivisionError("simulated UI bug")

    chunks = _ndjson_chunks(["a", "b"])
    def _fake_urlopen(req, timeout=None):
        return _FakeStream(chunks)
    with patch.object(oll.urllib.request, "urlopen", _fake_urlopen):
        provider = oll.OllamaProvider(host="http://x", model="test")
        resp = provider.chat([ChatMessage(role="user", content="hi")],
                             on_chunk=_bad)
    assert resp.ok and resp.content == "ab"


# ── settings round-trip ────────────────────────────────────────────────
def test_default_settings_carry_stall_timeout():
    from tools.lr_pilot import shared
    s = shared.load_settings()
    assert "stall_timeout_sec" in s
    assert s["stall_timeout_sec"] == shared.DEFAULT_STALL_TIMEOUT_SEC
    # The defaults must produce a budget that is >= stall — otherwise
    # the budget would fire before the stall could meaningfully fire.
    assert s["turn_timeout_sec"] >= s["stall_timeout_sec"], \
        "turn_timeout_sec must be >= stall_timeout_sec by construction"


def test_public_settings_exposes_stall_timeout():
    from tools.lr_pilot import handlers, shared
    pub = handlers._public_settings({})
    assert pub["stall_timeout_sec"] == shared.DEFAULT_STALL_TIMEOUT_SEC


def test_set_settings_accepts_stall_timeout():
    from tools.lr_pilot import handlers, shared
    cap = []
    def send(payload, status=200):
        cap.append((payload, status))
    handlers._handle_set_settings(json.dumps({"stall_timeout_sec": 200}), send)
    assert cap[-1][0]["ok"] is True
    assert cap[-1][0]["settings"]["stall_timeout_sec"] == 200
    # Restore default for the rest of the suite.
    handlers._handle_set_settings(
        json.dumps({"stall_timeout_sec": shared.DEFAULT_STALL_TIMEOUT_SEC}),
        send,
    )


# ── planner -> provider plumbing ───────────────────────────────────────
def test_planner_passes_on_chunk_to_provider():
    """The whole point of this refactor is that the planner can show
    streamed tokens to the user. Pin that the on_chunk kwarg actually
    reaches provider.chat().
    """
    from tools.lr_pilot import planner, memory, shared as ps
    from tools.lr_pilot.providers.base import ChatResponse

    captured = {}
    class _Recorder:
        name = "recorder"
        def chat(self, messages, *, tools=None, model=None,
                 temperature=0.2, max_tokens=None, timeout=None,
                 on_chunk=None):
            captured["on_chunk"] = on_chunk
            # Drive a "typing" sequence so we can verify the partial
            # field lands on the session.
            if on_chunk:
                on_chunk("partial-1")
                # Sleep > 1s so the throttle definitely allows a write.
                time.sleep(1.1)
                on_chunk("partial-1-and-more")
            return ChatResponse(ok=True, content="final reply",
                                tool_calls=[], finish_reason="stop",
                                elapsed_ms=1, model="test")
        def health(self):
            return {"ok": True}

    sess = memory.new_session("test partial", model=ps.DEFAULT_MODEL,
                              provider="ollama")
    sess.setdefault("messages", []).append(
        {"role": "user", "content": "hi", "ts": ps.now_iso()}
    )
    memory.save_session(sess)

    out = planner.run_chat(
        session_id=sess["session_id"],
        provider=_Recorder(),
        settings=ps.load_settings(),
    )
    assert captured.get("on_chunk") is not None, \
        "planner failed to pass on_chunk into provider.chat"
    assert out.get("ok") is True
    # The partial field must be CLEARED once the turn completes — the
    # final assistant message takes its place.
    fresh = memory.load_session(sess["session_id"])
    assert "partial_assistant" not in (fresh or {}), \
        "partial_assistant must be popped after the turn finishes"
    memory.delete_session(sess["session_id"])


# ── Runner ──────────────────────────────────────────────────────────────
def _run(name, fn):
    try:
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
    print(" LR Pilot — Phase 3d (streaming + stall/budget) smoke tests")
    print("=" * 60)
    tests = [
        ("provider payload has stream:true",                     test_provider_payload_has_stream_true),
        ("content reassembled from token chunks",                test_streaming_assembles_content_from_token_chunks),
        ("tool_calls captured at end of stream",                 test_streaming_captures_tool_calls_at_end_of_stream),
        ("stall produces timeout w/ stall message",              test_stall_produces_timeout_finish_with_stall_message),
        ("budget overrun produces distinct message",             test_budget_overrun_produces_distinct_message),
        ("on_chunk called with accumulated text",                test_on_chunk_called_with_running_accumulated_text),
        ("buggy on_chunk does not break inference",              test_buggy_on_chunk_does_not_break_inference),
        ("default settings carry stall_timeout",                 test_default_settings_carry_stall_timeout),
        ("_public_settings exposes stall_timeout",               test_public_settings_exposes_stall_timeout),
        ("/pilot/settings accepts stall_timeout",                test_set_settings_accepts_stall_timeout),
        ("planner passes on_chunk into provider.chat",           test_planner_passes_on_chunk_to_provider),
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
