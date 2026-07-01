"""Smoke tests for LR Pilot's timeout / warmup story.

Pins:
1. Default turn timeout is now 240 s (was 120 s).
2. ``_is_timeout`` correctly classifies the three shapes a urlopen
   timeout can take (TimeoutError, socket.timeout, URLError(reason=
   TimeoutError)).
3. A timeout inside ``chat()`` produces a friendly, actionable error
   that mentions the seconds waited AND tells the user to either warm
   up or raise 'Turn timeout' in Settings — NOT the cryptic
   "unexpected error: timed out".
4. ``warmup()`` returns ok=True on success and ok=False with a
   useful error on its own timeout / failure.
5. The new ``POST /pilot/warmup`` endpoint dispatches.
6. The UI HTML carries the warmup button and updated copy.
"""

from __future__ import annotations

import json
import socket
import sys
import urllib.error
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


def test_default_turn_timeout_is_240():
    from tools.lr_pilot import shared
    assert shared.DEFAULT_TURN_TIMEOUT_SEC == 240.0, \
        f"Expected 240, got {shared.DEFAULT_TURN_TIMEOUT_SEC}"


def test_is_timeout_recognises_timeouterror():
    from tools.lr_pilot.providers import ollama as O
    assert O._is_timeout(TimeoutError("read timed out"))
    assert O._is_timeout(socket.timeout("recv timed out"))


def test_is_timeout_recognises_urlerror_wrapping_timeout():
    from tools.lr_pilot.providers import ollama as O
    inner = TimeoutError("connect timed out")
    err = urllib.error.URLError(inner)
    assert O._is_timeout(err)
    # And the string-reason variant some Python versions emit.
    err2 = urllib.error.URLError("The read operation timed out")
    assert O._is_timeout(err2)


def test_is_timeout_says_no_to_other_errors():
    from tools.lr_pilot.providers import ollama as O
    assert not O._is_timeout(ValueError("nope"))
    assert not O._is_timeout(urllib.error.URLError("connection refused"))
    assert not O._is_timeout(ConnectionError("boom"))


def test_chat_timeout_produces_actionable_error():
    """Simulate Ollama stalling (zero bytes for the stall window) →
    chat() must surface a message that names the seconds waited AND
    tells the user the right knob to change. Phase 3d split this into
    STALL vs BUDGET; this test pins the STALL path because that's what
    actually fired when users hit the 9-minute idle-disconnect bug.
    """
    from tools.lr_pilot.providers import ollama as O
    from tools.lr_pilot.providers.base import ChatMessage

    # The stub takes the streaming helper's signature.
    class _Stub:
        def __init__(self):
            self.calls = 0
        def __call__(self, host, payload, *, stall_timeout_sec=None,
                     budget_sec=None, on_chunk=None):
            self.calls += 1
            return 0, f"{O._STALL_MARKER}{int(stall_timeout_sec or 0)}"

    stub = _Stub()
    orig = O._chat_stream
    O._chat_stream = stub
    try:
        prov = O.OllamaProvider(model="qwen2.5-coder:7b", timeout=240.0)
        # Skip the auto-fallback path: tags lookup also returns nothing,
        # so the chat method's "is it a model-not-found" check fails and
        # we keep the original timeout error.
        O._get_orig = O._get
        O._get = lambda host, path, *, timeout=4.0: (200, {"models": []})
        try:
            r = prov.chat([ChatMessage(role="user", content="hi")])
        finally:
            O._get = O._get_orig
            del O._get_orig
    finally:
        O._chat_stream = orig

    assert not r.ok, "chat() must surface the timeout"
    assert r.finish_reason == "timeout", f"finish_reason={r.finish_reason!r}"
    err = (r.error or "").lower()
    # Must name the seconds the stall window waited
    assert "120" in err or "240" in err, \
        f"error should mention the stall seconds: {r.error!r}"
    # Must tell the user the right diagnosis path. Phase 3d: stall
    # message points at warmup / 'ollama serve' health, NOT at raising
    # the turn-timeout knob (which used to be the stock advice but is
    # the wrong knob for stalls).
    assert "warmup" in err or "warm up" in err or "ollama serve" in err, \
        r.error
    # Stall message must explicitly say turn-timeout doesn't help here.
    assert ("will not help" in err or "won't help" in err), r.error
    # Must NOT be the cryptic original message
    assert "unexpected error" not in err, r.error


def test_warmup_returns_ok_on_success():
    """A working /api/generate response → warmup returns ok=True with
    elapsed_ms and a friendly message naming the model + the keep-alive
    window."""
    from tools.lr_pilot.providers import ollama as O

    class _Stub:
        def __init__(self):
            self.last_payload = None
        def __call__(self, host, path, payload, *, timeout=None):
            self.last_payload = payload
            assert path == "/api/generate"
            return 200, {"response": "ok", "done": True}

    stub = _Stub()
    orig = O._post_json
    O._post_json = stub
    try:
        prov = O.OllamaProvider(model="qwen2.5-coder:7b")
        out = prov.warmup(timeout=10)
    finally:
        O._post_json = orig

    assert out["ok"] is True, out
    assert out["model"] == "qwen2.5-coder:7b"
    assert "10 min" in out["message"] or "10 minutes" in out["message"]
    # Confirm we asked the daemon to pin the model
    assert stub.last_payload["keep_alive"] == "10m"
    assert stub.last_payload["options"]["num_predict"] == 1


def test_warmup_returns_friendly_error_on_timeout():
    from tools.lr_pilot.providers import ollama as O

    def _timeout_post(host, path, payload, *, timeout=None):
        return 0, f"{O._TIMEOUT_MARKER}{int(timeout or 0)}"

    orig = O._post_json
    O._post_json = _timeout_post
    try:
        prov = O.OllamaProvider(model="llama3.1:70b")
        out = prov.warmup(timeout=12)
    finally:
        O._post_json = orig

    assert out["ok"] is False
    err = (out["error"] or "").lower()
    assert "12s" in err or "12 s" in err or "12 " in err, out["error"]
    assert "still loading" in err or "loading" in err, out["error"]


def test_warmup_endpoint_dispatches():
    """POST /pilot/warmup should run handle_post and return a payload."""
    from tools.lr_pilot import handlers as ph
    from tools.lr_pilot.providers import ollama as O

    def _ok_post(host, path, payload, *, timeout=None):
        return 200, {"done": True, "response": "ok"}
    orig = O._post_json
    O._post_json = _ok_post
    try:
        captured: dict = {}
        def send(payload, status=200):
            captured["payload"] = payload
            captured["status"]  = status
        body = ""
        handled = ph.handle_post("/pilot/warmup",
                                 body.encode(), body, send)
        assert handled is True
        assert captured["payload"]["ok"] is True
        assert captured["status"] == 200
    finally:
        O._post_json = orig


def test_warmup_endpoint_handles_provider_error():
    from tools.lr_pilot import handlers as ph
    from tools.lr_pilot.providers import ollama as O

    def _fail_post(host, path, payload, *, timeout=None):
        return 502, {"error": "model not found"}
    orig = O._post_json
    O._post_json = _fail_post
    try:
        captured: dict = {}
        def send(payload, status=200):
            captured["payload"] = payload
            captured["status"]  = status
        ph.handle_post("/pilot/warmup", b"", "", send)
        assert captured["payload"]["ok"] is False
        assert "model not found" in str(captured["payload"]["error"]).lower()
        assert captured["status"] == 502
    finally:
        O._post_json = orig


def test_ui_has_warmup_button_and_updated_timeout_copy():
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        'id="warmupBtn"',                # topbar button
        '/pilot/warmup',                  # JS hits the endpoint
        'function warmUpModel',           # JS function exists
        '🔥 Warm up',                     # button label so it's discoverable
        '240',                            # new default in modal / settings JS
    ]
    for token in must_have:
        assert token in html, f"UI missing: {token!r}"
    # And the explainer copy: at least one cold-* phrase must appear
    # somewhere so the user knows why the warm-up button exists.
    assert any(p in html for p in ("cold load", "cold daemon", "cold-start")), \
        "UI should explain WHY the warmup button exists"


def test_existing_smokes_still_pass_at_module_import():
    """Importing the module should not trigger any network call or
    raise just from defining the new helpers/methods."""
    from tools.lr_pilot import shared, planner, handlers          # noqa: F401
    from tools.lr_pilot.providers import ollama                    # noqa: F401
    # Check that the new method exists with the right shape.
    assert hasattr(ollama.OllamaProvider, "warmup")
    sig = ollama.OllamaProvider.warmup.__code__.co_varnames
    assert "timeout" in sig


# ── Runner ───────────────────────────────────────────────────────────────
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
    print(" LR Pilot — timeout / warmup smoke tests")
    print("=" * 60)
    tests = [
        ("default turn timeout is 240 s",                test_default_turn_timeout_is_240),
        ("_is_timeout: TimeoutError / socket.timeout",   test_is_timeout_recognises_timeouterror),
        ("_is_timeout: URLError wrapping a timeout",     test_is_timeout_recognises_urlerror_wrapping_timeout),
        ("_is_timeout: rejects non-timeout errors",      test_is_timeout_says_no_to_other_errors),
        ("chat() timeout → actionable error message",    test_chat_timeout_produces_actionable_error),
        ("warmup(): ok on success + pins keep_alive=10m",test_warmup_returns_ok_on_success),
        ("warmup(): friendly error on timeout",          test_warmup_returns_friendly_error_on_timeout),
        ("/pilot/warmup endpoint dispatches",            test_warmup_endpoint_dispatches),
        ("/pilot/warmup forwards provider HTTP errors",  test_warmup_endpoint_handles_provider_error),
        ("UI has warmup button + 240s copy",             test_ui_has_warmup_button_and_updated_timeout_copy),
        ("module imports clean & warmup() exposed",      test_existing_smokes_still_pass_at_module_import),
    ]
    failures = 0
    for name, fn in tests:
        if not _run(name, fn):
            failures += 1
    print("-" * 60)
    if failures:
        print(f"  {failures} FAILED out of {len(tests)}")
        sys.exit(1)
    print(f"  All {len(tests)} smoke tests PASSED.")
