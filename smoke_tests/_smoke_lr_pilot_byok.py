"""Smoke tests for the LR Pilot cloud BYOK ("bring your own key") path.

What this suite pins
--------------------
* The provider dispatch table accepts ``"openai"`` and returns an
  :class:`OpenAIProvider` instance.
* Both providers accept-and-ignore the OTHER provider's kwargs, so
  ``handlers._provider_from_settings`` can forward ``api_key`` /
  ``api_base`` / ``host`` uniformly without per-provider branching.
* Health check surfaces a clean "no API key configured" error when
  the user hasn't set one yet — never crashes, never leaks.
* A successful ``chat()`` round-trip returns the assistant's content
  + parsed tool calls in the same envelope the Ollama provider uses,
  so the planner doesn't need provider-specific handling.
* The settings round-trip:
    * ``POST /pilot/settings`` with a key → key persists to disk.
    * ``GET  /pilot/settings`` → returns ``api_key_set: true`` plus a
      4-char hint, but NEVER the cleartext key.
    * Saving without ``api_key`` field → existing key is preserved
      (the UI sends only edited fields).
    * Saving with ``api_key: ""`` → key is explicitly cleared.
* Provider validation rejects an unknown ``provider`` value with
  HTTP 400 (so a typo can't poison the saved settings).

The OpenAI HTTP layer is mocked at the urllib level — these tests
never actually touch the network. That keeps them fast (<2s) and
deterministic (no API key required to run smoke).
"""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


# ── Test helpers ──────────────────────────────────────────────────────────
class _FakeResponse:
    """Mimics the urllib.request.urlopen() context-manager response.

    Only the fields the provider actually reads are populated:
    ``status`` and ``read()``. Everything else is left out so the
    test surfaces any accidental dependency on extra response fields
    (we want the provider to work against vendors that don't ship
    headers we don't care about).
    """

    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@contextmanager
def _mock_urlopen(handler):
    """Patch ``urllib.request.urlopen`` with a function that receives
    the prepared :class:`urllib.request.Request` and returns either a
    :class:`_FakeResponse` or raises an HTTPError / URLError.

    ``handler`` signature: ``(req, *, timeout) -> _FakeResponse``.

    We patch the module attribute the provider imports — anyone using
    ``from urllib.request import urlopen`` somewhere else is unaffected.
    """
    def _wrap(req, timeout=None):           # noqa: ARG001 — provider passes timeout=
        return handler(req)
    with patch("urllib.request.urlopen", _wrap):
        yield


def _expect(predicate, msg: str) -> None:
    if not predicate:
        print(f"[byok-smoke] FAIL: {msg}")
        raise SystemExit(1)


# ── Tests ─────────────────────────────────────────────────────────────────
def test_provider_dispatch_resolves_openai():
    print("[byok-smoke] test_provider_dispatch_resolves_openai …")
    from tools.lr_pilot.providers import get_provider
    from tools.lr_pilot.providers.openai import OpenAIProvider
    p = get_provider("openai", api_key="sk-fake", api_base="https://x.example/v1")
    _expect(isinstance(p, OpenAIProvider),
            f"get_provider('openai') returned {type(p).__name__}")
    print("[byok-smoke]    ok — dispatch returns OpenAIProvider.")


def test_provider_dispatch_unknown_raises():
    print("[byok-smoke] test_provider_dispatch_unknown_raises …")
    from tools.lr_pilot.providers import get_provider
    raised = False
    try:
        get_provider("anthropic")    # not yet wired
    except ValueError as exc:
        raised = "anthropic" in str(exc).lower() or "ollama" in str(exc).lower()
    _expect(raised, "Unknown provider should raise ValueError mentioning the name")
    print("[byok-smoke]    ok — unknown provider raises clean ValueError.")


def test_both_providers_swallow_each_others_kwargs():
    """Cross-provider construction
    ----------------------------
    ``handlers._provider_from_settings`` always passes ``host`` (Ollama),
    ``api_key`` / ``api_base`` (OpenAI), and ``model`` (both) so the
    call site doesn't have to branch on provider name. That contract
    only holds if each provider IGNORES the kwargs it doesn't use.
    """
    print("[byok-smoke] test_both_providers_swallow_each_others_kwargs …")
    from tools.lr_pilot.providers import get_provider
    # Ollama with cloud kwargs — must not raise.
    p = get_provider(
        "ollama",
        host="http://127.0.0.1:11434",
        model="llama3.1:8b",
        api_base="https://api.openai.com/v1",   # cloud
        api_key="sk-fake",                       # cloud
    )
    _expect(p.name == "ollama", "expected Ollama instance")
    # OpenAI with Ollama kwargs — must not raise.
    p = get_provider(
        "openai",
        host="http://127.0.0.1:11434",          # ollama
        model="gpt-4o-mini",
        api_base="https://api.openai.com/v1",
        api_key="sk-fake",
    )
    _expect(p.name == "openai", "expected OpenAI instance")
    print("[byok-smoke]    ok — both providers tolerate the merged kwargs surface.")


def test_health_no_key_is_clean_error():
    """Most common first-run state: provider=openai, key still empty.
    The health endpoint must not crash and must surface an
    actionable error string (UI shows it verbatim)."""
    print("[byok-smoke] test_health_no_key_is_clean_error …")
    from tools.lr_pilot.providers.openai import OpenAIProvider
    p = OpenAIProvider(api_key="", api_base="https://api.openai.com/v1")
    h = p.health()
    _expect(h.get("ok") is False, "health should report ok=False")
    _expect("api key" in (h.get("error") or "").lower(),
            f"error should mention API key, got: {h.get('error')!r}")
    _expect(h.get("provider") == "openai", "provider tag should round-trip")
    print("[byok-smoke]    ok — empty key produces friendly error envelope.")


def test_health_bad_key_returns_401_error_text():
    print("[byok-smoke] test_health_bad_key_returns_401_error_text …")
    from tools.lr_pilot.providers.openai import OpenAIProvider

    def handler(req):
        # Simulate OpenAI's actual rejection: HTTP 401, JSON body.
        body = b'{"error":{"message":"Invalid API key"}}'
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(body),
        )

    p = OpenAIProvider(api_key="sk-bad", api_base="https://api.openai.com/v1")
    with _mock_urlopen(handler):
        h = p.health()
    _expect(h.get("ok") is False, "401 should produce ok=False")
    err = (h.get("error") or "").lower()
    _expect("rejected" in err and "401" in err,
            f"error should mention rejection + 401, got: {err!r}")
    print("[byok-smoke]    ok — bad key produces 401-aware error.")


def test_chat_happy_path():
    """Successful chat with a tool call. We mock OpenAI's response
    shape exactly (choices[0].message.tool_calls with arguments as
    JSON-encoded string) so we know our parser handles the canonical
    case."""
    print("[byok-smoke] test_chat_happy_path …")
    from tools.lr_pilot.providers.base import ChatMessage, ToolSpec
    from tools.lr_pilot.providers.openai import OpenAIProvider

    def handler(req):
        _expect(req.method == "POST",
                f"chat call should be POST; got {req.method}")
        sent = json.loads(req.data.decode("utf-8"))
        _expect(sent["model"] == "gpt-4o-mini",
                f"requested model should round-trip; got {sent.get('model')}")
        _expect(sent["stream"] is False,
                "we run cloud chat with stream=False today")
        _expect(any(t["function"]["name"] == "say_hello"
                    for t in (sent.get("tools") or [])),
                "tools array should reach the wire")
        body = json.dumps({
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "model": "gpt-4o-mini",
            "choices": [{
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_xyz",
                        "type": "function",
                        "function": {
                            "name": "say_hello",
                            "arguments": json.dumps({"who": "world"}),
                        },
                    }],
                },
            }],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4},
        }).encode("utf-8")
        return _FakeResponse(200, body)

    p = OpenAIProvider(
        api_key="sk-test", api_base="https://api.openai.com/v1",
        model="gpt-4o-mini",
    )
    tool = ToolSpec(name="say_hello",
                    description="Greet someone",
                    parameters={"type": "object",
                                "properties": {"who": {"type": "string"}},
                                "required": ["who"]})
    with _mock_urlopen(handler):
        r = p.chat([ChatMessage(role="user", content="Hi")], tools=[tool])
    _expect(r.ok, f"chat should succeed; error={r.error!r}")
    _expect(r.finish_reason == "tool_calls",
            f"expected tool_calls; got {r.finish_reason!r}")
    _expect(len(r.tool_calls) == 1, "exactly one tool call expected")
    tc = r.tool_calls[0]
    _expect(tc.name == "say_hello", f"tool name; got {tc.name!r}")
    _expect(tc.arguments == {"who": "world"},
            f"arguments should parse from JSON string; got {tc.arguments!r}")
    _expect(r.usage.get("prompt_tokens") == 12, "usage round-trip")
    print("[byok-smoke]    ok — tool-calling chat round-trips end to end.")


def test_chat_no_key_short_circuits():
    """Even if the user clicks Send before configuring a key, the
    provider must NOT attempt an HTTP call (which would either hang
    or 401 against api.openai.com)."""
    print("[byok-smoke] test_chat_no_key_short_circuits …")
    from tools.lr_pilot.providers.base import ChatMessage
    from tools.lr_pilot.providers.openai import OpenAIProvider
    p = OpenAIProvider(api_key="", api_base="https://api.openai.com/v1")
    called = {"n": 0}
    def handler(req):                          # noqa: ARG001
        called["n"] += 1
        return _FakeResponse(200, b"{}")
    with _mock_urlopen(handler):
        r = p.chat([ChatMessage(role="user", content="hi")])
    _expect(called["n"] == 0,
            "no key should NEVER hit the network; got "
            f"{called['n']} calls")
    _expect(r.ok is False, "ok should be False without a key")
    _expect("api key" in (r.error or "").lower(),
            f"error should mention API key; got {r.error!r}")
    print("[byok-smoke]    ok — empty key short-circuits before network.")


def test_settings_round_trip_redacts_key(tmp_state):
    """Save a key, read it back, confirm the cleartext NEVER round-trips.
    Read APIs only ever expose ``api_key_set`` + a 4-char hint."""
    print("[byok-smoke] test_settings_round_trip_redacts_key …")
    from tools.lr_pilot import shared
    from tools.lr_pilot.handlers import _public_settings, _handle_set_settings

    captured = {}
    def send_json(payload, status=None):       # noqa: ARG001
        captured.clear()
        captured.update(payload)

    raw = json.dumps({
        "provider":    "openai",
        "api_key":     "sk-1234567890abcd",
        "api_base":    "https://openrouter.ai/api/v1",
        "cloud_model": "anthropic/claude-3-haiku",
    })
    _handle_set_settings(raw, send_json)
    _expect(captured.get("ok") is True,
            f"set_settings should succeed; got {captured!r}")

    # Disk should hold the cleartext key.
    on_disk = shared.load_settings()
    _expect(on_disk.get("api_key") == "sk-1234567890abcd",
            "cleartext key should persist to disk for later HTTP calls")
    _expect(on_disk.get("provider") == "openai",
            f"provider should round-trip; got {on_disk.get('provider')!r}")
    _expect(on_disk.get("api_base") == "https://openrouter.ai/api/v1",
            "api_base should normalise without trailing slash")

    # ``_public_settings`` redacts the key.
    pub = _public_settings(on_disk)
    _expect("api_key" not in pub,
            "public settings must NOT contain the raw key")
    _expect(pub.get("api_key_set") is True, "presence flag should be True")
    _expect(pub.get("api_key_hint") == "abcd",
            f"hint should be last 4 chars; got {pub.get('api_key_hint')!r}")

    # Saving WITHOUT api_key field — existing key must survive.
    raw2 = json.dumps({"max_turns": 12})
    _handle_set_settings(raw2, send_json)
    _expect(shared.load_settings().get("api_key") == "sk-1234567890abcd",
            "missing api_key field should NOT erase the saved key")

    # Saving WITH api_key="" — explicit clear.
    raw3 = json.dumps({"api_key": ""})
    _handle_set_settings(raw3, send_json)
    _expect(shared.load_settings().get("api_key") == "",
            "empty api_key string should clear the saved key")

    print("[byok-smoke]    ok — settings round-trip preserves disk, redacts UI, honours clear semantics.")


def test_settings_dialog_skips_models_in_cloud_mode(tmp_state):
    """The Settings dialog used to ALWAYS call ``GET /pilot/models`` on
    open — even in cloud mode where the result is unused. On a
    recipient with no local Ollama running, that produced a 5-second
    connection-refused timeout + a flickering "AI down" pill every
    time the dialog opened.

    Fix: openSettingsModal() now reads settings first and only fetches
    /pilot/models when ``provider`` is NOT ``"openai"``. We pin that
    behaviour via a static JS-source check — the dialog is hard to
    drive in a smoke without a browser, so we assert the source has
    the right shape instead. This catches regressions like someone
    accidentally moving the fetch back ahead of the settings read.
    """
    print("[byok-smoke] test_settings_dialog_skips_models_in_cloud_mode …")
    from pathlib import Path
    HERE = Path(__file__).resolve().parent.parent
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")

    # 1. The fetch is gated on provider!=openai. A regression that
    #    re-introduces the unconditional fetch will fail this.
    _expect("provNow !== 'openai'" in html,
            "openSettingsModal should gate /pilot/models on provNow !== 'openai'")

    # 2. The lazy on-toggle path exists in onProviderPickerChange so
    #    flipping FROM cloud TO Ollama populates the picker without
    #    requiring a dialog reopen.
    _expect("_localModelsCache === null" in html,
            "onProviderPickerChange should lazy-fetch when toggling to Ollama")
    _expect("Loading Ollama models" in html,
            "the lazy-fetch path should show a 'Loading' indicator")

    # 3. The renderer copes with the null-models case (cloud mode
    #    deferred the fetch). Without this branch the picker would
    #    crash on null.
    _expect("switch to Ollama and click Refresh" in html,
            "_renderLocalModelPicker should have a no-models neutral state")

    # 4. closeSettingsModal clears the cache so the next open in
    #    Ollama mode re-fetches (in case the user pulled new models
    #    in the meantime).
    _expect("_localModelsCache = null" in html,
            "closeSettingsModal should reset _localModelsCache")

    print("[byok-smoke]    ok — settings dialog defers Ollama probe in cloud mode.")


def test_settings_unknown_provider_rejected(tmp_state):
    print("[byok-smoke] test_settings_unknown_provider_rejected …")
    from tools.lr_pilot.handlers import _handle_set_settings

    captured = {}
    def send_json(payload, status=None):
        captured["status"] = status
        captured["payload"] = payload

    _handle_set_settings(json.dumps({"provider": "anthropic"}), send_json)
    _expect(captured.get("status") == 400,
            f"unknown provider should return HTTP 400; got "
            f"{captured.get('status')!r}")
    err = (captured.get("payload") or {}).get("error") or ""
    _expect("anthropic" in err.lower(),
            f"error should mention the rejected name; got {err!r}")
    print("[byok-smoke]    ok — unknown provider rejected at save time.")


# ── Test runner ──────────────────────────────────────────────────────────
def _isolate_state_dir(tmp_path: Path):
    """Point lr_pilot's settings file at an empty tmp dir so each
    test starts with a clean slate. Patches the module-level Path
    constants so handlers / shared.load_settings see the new home."""
    from tools.lr_pilot import shared
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    shared.LR_PILOT_STATE   = state
    shared.LR_PILOT_SESSIONS = state / "sessions"
    shared.SETTINGS_FILE     = state / "settings.json"
    shared.LR_PILOT_SESSIONS.mkdir(exist_ok=True)


def main() -> int:
    import tempfile
    print("[byok-smoke] starting BYOK provider tests …")

    # Tests that don't need fs isolation
    test_provider_dispatch_resolves_openai()
    test_provider_dispatch_unknown_raises()
    test_both_providers_swallow_each_others_kwargs()
    test_health_no_key_is_clean_error()
    test_health_bad_key_returns_401_error_text()
    test_chat_happy_path()
    test_chat_no_key_short_circuits()

    # Tests that need an isolated settings file. We run each in a
    # fresh temp dir so a leak from one test can't contaminate the
    # next (the redact test would otherwise read state from the
    # round-trip test).
    for fn in (test_settings_round_trip_redacts_key,
               test_settings_unknown_provider_rejected,
               test_settings_dialog_skips_models_in_cloud_mode):
        with tempfile.TemporaryDirectory(prefix="lr_pilot_byok_") as td:
            _isolate_state_dir(Path(td))
            fn(Path(td))                    # tmp_state arg unused but kept for clarity

    print("[byok-smoke] ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
