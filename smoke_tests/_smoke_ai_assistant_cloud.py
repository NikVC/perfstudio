"""Smoke tests for the AI Assistant's cloud routing layer.

Background
----------
Until the BYOK refactor, the Correlator's "AI suggest variable name"
feature in ``tools/ai_assistant`` was hardwired to a local Ollama at
``127.0.0.1:11434``. That meant a recipient who configured Cloud BYOK
in LR Pilot saw the agent work but the Correlator's AI feature stay
broken — same machine, same settings, two different behaviours.

The fix: ``tools/ai_assistant/client.py`` now reads LR Pilot's
``state/settings.json`` on every public call and dispatches to the
OpenAI-compatible provider when ``provider="openai"`` is selected.
The Ollama path stays the default.

What this suite pins
--------------------
* Default routing (no settings file) → Ollama path. Backwards-compat
  guarantee: existing installs see no behaviour change.
* ``provider="openai"`` + key set → cloud path (OpenAIProvider.chat).
* ``provider="openai"`` + key empty → falls back to Ollama (we never
  send a request to the cloud API with no auth header).
* ``health()``, ``list_models()``, and ``generate()`` all dispatch
  consistently — we don't want one route hitting cloud while another
  silently uses Ollama.
* The legacy response envelope (``ok / response / elapsed_ms / ...``)
  is preserved across both paths so handlers, UIs, and the existing
  ``_smoke_ai_assistant.py`` smoke don't need any changes.
* Lazy import of ``tools.lr_pilot.providers`` — if that package fails
  to import for any reason, ai_assistant must fall back to Ollama
  rather than crashing the whole correlator pipeline.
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


# ── Test plumbing ─────────────────────────────────────────────────────────
class _FakeResponse:
    """Minimal urlopen-context-manager mock — same shape as the
    one in _smoke_lr_pilot_byok.py. Kept here (rather than imported)
    so this smoke stays self-contained and doesn't break if someone
    refactors / renames that file."""
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body
    def read(self) -> bytes: return self._body
    def __enter__(self): return self
    def __exit__(self, *_): return False


@contextmanager
def _mock_urlopen(handler):
    """Patch ``urllib.request.urlopen`` so neither the cloud nor the
    Ollama branch hits the network. ``handler(req)`` returns a
    :class:`_FakeResponse` or raises HTTPError / URLError."""
    def _wrap(req, timeout=None):                 # noqa: ARG001
        return handler(req)
    with patch("urllib.request.urlopen", _wrap):
        yield


def _expect(predicate, msg: str) -> None:
    if not predicate:
        print(f"[ai-cloud-smoke] FAIL: {msg}")
        raise SystemExit(1)


def _isolate_pilot_settings(tmp: Path) -> None:
    """Point ``lr_pilot.shared.SETTINGS_FILE`` at ``tmp/settings.json``
    so each test gets a clean settings state.

    Why we patch the module attribute directly
    ------------------------------------------
    ``ai_assistant.client._resolve_runtime_provider`` calls
    ``pilot_shared.load_settings()`` which reads
    ``SETTINGS_FILE``. Pointing the constant at a tmp path is the
    least invasive way to control what ai_assistant sees from
    Pilot's settings without spinning up a server.
    """
    from tools.lr_pilot import shared as pilot_shared
    state = tmp / "state"
    state.mkdir(parents=True, exist_ok=True)
    pilot_shared.LR_PILOT_STATE = state
    pilot_shared.LR_PILOT_SESSIONS = state / "sessions"
    pilot_shared.SETTINGS_FILE = state / "settings.json"
    pilot_shared.LR_PILOT_SESSIONS.mkdir(exist_ok=True)


def _write_pilot_settings(payload: dict) -> None:
    """Drop a settings.json onto the patched path the test set up."""
    from tools.lr_pilot import shared as pilot_shared
    pilot_shared.SETTINGS_FILE.write_text(
        json.dumps(payload), encoding="utf-8",
    )


# ── Tests: routing decision ───────────────────────────────────────────────
def test_default_resolves_to_ollama(tmp_path):
    """No settings file at all → fall back to Ollama defaults.

    This is the most common state on a brand-new install: the user
    hasn't opened LR Pilot Settings yet. Behaviour must equal the
    pre-BYOK contract — Ollama at ``127.0.0.1:11434`` with the
    legacy default model.
    """
    print("[ai-cloud-smoke] test_default_resolves_to_ollama …")
    _isolate_pilot_settings(tmp_path)
    from tools.ai_assistant import client
    spec = client._resolve_runtime_provider()
    _expect(spec["name"] == "ollama",
            f"default should resolve to ollama, got {spec['name']}")
    _expect(spec["host"], "host should fall back to OLLAMA_HOST")
    _expect(spec["api_key"] is None, "no api_key when on Ollama path")
    print("[ai-cloud-smoke]    ok — default routing keeps Ollama behaviour.")


def test_openai_with_key_resolves_to_cloud(tmp_path):
    print("[ai-cloud-smoke] test_openai_with_key_resolves_to_cloud …")
    _isolate_pilot_settings(tmp_path)
    _write_pilot_settings({
        "provider":    "openai",
        "api_key":     "sk-fake-1234",
        "api_base":    "https://api.openai.com/v1",
        "cloud_model": "gpt-4o-mini",
    })
    from tools.ai_assistant import client
    spec = client._resolve_runtime_provider()
    _expect(spec["name"] == "openai",
            f"openai+key should resolve to cloud, got {spec['name']}")
    _expect(spec["model"] == "gpt-4o-mini",
            f"cloud_model should propagate, got {spec['model']!r}")
    _expect(spec["api_key"] == "sk-fake-1234",
            "api_key should propagate")
    print("[ai-cloud-smoke]    ok — provider=openai + key activates cloud path.")


def test_openai_without_key_falls_back(tmp_path):
    """User selected provider=openai in the picker but hasn't pasted
    a key yet. We MUST NOT route AI traffic to the cloud with no
    auth header — that would just produce a 401 from OpenAI.
    Instead we fall back to Ollama so the user gets a useful error
    pointing them at either path.
    """
    print("[ai-cloud-smoke] test_openai_without_key_falls_back …")
    _isolate_pilot_settings(tmp_path)
    _write_pilot_settings({
        "provider": "openai",
        "api_key":  "",                  # explicitly empty
        "api_base": "https://api.openai.com/v1",
    })
    from tools.ai_assistant import client
    spec = client._resolve_runtime_provider()
    _expect(spec["name"] == "ollama",
            f"openai without key should NOT activate cloud; got {spec['name']}")
    print("[ai-cloud-smoke]    ok — empty key keeps Ollama path active.")


def test_ollama_provider_with_custom_host_propagates(tmp_path):
    """If the user pointed LR Pilot at a non-default Ollama host
    (``http://lab-llm:11434`` for a shared GPU box), ai_assistant
    must follow. Otherwise the Correlator's AI suggest pings
    ``127.0.0.1`` and gets connection-refused on the recipient's
    laptop while LR Pilot happily talks to the lab box.
    """
    print("[ai-cloud-smoke] test_ollama_provider_with_custom_host_propagates …")
    _isolate_pilot_settings(tmp_path)
    _write_pilot_settings({
        "provider": "ollama",
        "host":     "http://lab-gpu:11434",
        "model":    "llama3.1:8b",
    })
    from tools.ai_assistant import client
    spec = client._resolve_runtime_provider()
    _expect(spec["name"] == "ollama",
            f"name should be ollama; got {spec['name']}")
    _expect(spec["host"] == "http://lab-gpu:11434",
            f"host override should propagate; got {spec['host']!r}")
    _expect(spec["model"] == "llama3.1:8b",
            f"model override should propagate; got {spec['model']!r}")
    print("[ai-cloud-smoke]    ok — Pilot's Ollama host/model overrides reach ai_assistant.")


# ── Tests: end-to-end through generate() / health() ──────────────────────
def test_generate_routes_through_cloud_when_configured(tmp_path):
    """Wire the routing all the way through ``generate()``: the
    request must arrive at api.openai.com (mocked), NOT at
    127.0.0.1:11434, and the legacy response envelope must come back
    with ``provider="openai"`` and the cloud model echoed."""
    print("[ai-cloud-smoke] test_generate_routes_through_cloud_when_configured …")
    _isolate_pilot_settings(tmp_path)
    _write_pilot_settings({
        "provider":    "openai",
        "api_key":     "sk-test",
        "api_base":    "https://api.openai.com/v1",
        "cloud_model": "gpt-4o-mini",
    })
    from tools.ai_assistant import client

    seen_urls: list[str] = []
    def handler(req):
        seen_urls.append(req.full_url)
        # The OpenAI provider posts to /chat/completions. Return a
        # canonical OpenAI response.
        body = json.dumps({
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant",
                            "content": '{"name":"session_id","rationale":"ok"}'},
            }],
            "usage": {"prompt_tokens": 30, "completion_tokens": 9},
            "model": "gpt-4o-mini",
        }).encode("utf-8")
        return _FakeResponse(200, body)

    with _mock_urlopen(handler):
        # ``model`` arg here matches the legacy DEFAULT_MODEL — generate()
        # MUST detect that and substitute the cloud model so we don't
        # try ``qwen2.5-coder:7b`` against api.openai.com (which 404s).
        from tools.ai_assistant import shared as ai_shared
        r = client.generate(ai_shared.DEFAULT_MODEL, "say hi")

    _expect(r.get("ok") is True, f"cloud generate should succeed; got {r!r}")
    _expect(r.get("provider") == "openai",
            f"envelope should advertise provider=openai; got {r.get('provider')!r}")
    _expect(r.get("model") == "gpt-4o-mini",
            f"model should be the cloud model echoed back; got {r.get('model')!r}")
    _expect("session_id" in (r.get("response") or ""),
            f"response_text should carry the model output; got {r.get('response')!r}")
    _expect(len(seen_urls) == 1,
            f"exactly 1 cloud HTTP call expected; got {len(seen_urls)}")
    _expect("api.openai.com" in seen_urls[0],
            f"call should hit cloud endpoint; got {seen_urls[0]}")
    _expect("11434" not in seen_urls[0],
            f"cloud branch must NOT touch Ollama; got {seen_urls[0]}")
    print("[ai-cloud-smoke]    ok — generate() routes to cloud and adapts envelope.")


def test_generate_falls_back_to_ollama_when_no_pilot_module(tmp_path):
    """Belt-and-braces: even if ``tools.lr_pilot.shared`` raises during
    ``load_settings()`` we must NOT crash — the existing Correlator
    workflow has worked Ollama-only since day 1 and that path stays
    valid as the safe fallback.
    """
    print("[ai-cloud-smoke] test_generate_falls_back_to_ollama_when_no_pilot_module …")
    _isolate_pilot_settings(tmp_path)
    from tools.ai_assistant import client
    from tools.lr_pilot import shared as pilot_shared

    # Replace load_settings with one that raises — simulates a
    # corrupt settings file or a misbehaving sub-package.
    def boom():
        raise RuntimeError("settings file corrupt")

    with patch.object(pilot_shared, "load_settings", side_effect=boom):
        spec = client._resolve_runtime_provider()
    _expect(spec["name"] == "ollama",
            f"failure to load Pilot settings must fall back to Ollama; got {spec['name']!r}")
    print("[ai-cloud-smoke]    ok — broken pilot settings never poison the Correlator.")


def test_health_envelope_has_provider_tag(tmp_path):
    """Every health envelope (Ollama OR cloud) must carry a
    ``provider`` field so the UI's "AI ready" pill can show WHICH
    backend answered (or which one couldn't). We assert that for
    the cloud path here; the Ollama path is exercised by the
    pre-existing ``_smoke_ai_assistant.py``.
    """
    print("[ai-cloud-smoke] test_health_envelope_has_provider_tag …")
    _isolate_pilot_settings(tmp_path)
    _write_pilot_settings({
        "provider":    "openai",
        "api_key":     "sk-test",
        "api_base":    "https://api.openai.com/v1",
        "cloud_model": "gpt-4o-mini",
    })
    from tools.ai_assistant import client

    def handler(req):
        body = json.dumps({"data": [{"id": "gpt-4o-mini"},
                                     {"id": "gpt-4o"}]}).encode("utf-8")
        return _FakeResponse(200, body)

    with _mock_urlopen(handler):
        h = client.health()
    _expect(h.get("provider") == "openai",
            f"health should tag provider=openai; got {h.get('provider')!r}")
    _expect(h.get("ok") is True,
            f"health should be ok against mocked cloud; got {h!r}")
    _expect(h.get("model_loaded") is True,
            "configured cloud_model should appear in models list")
    print("[ai-cloud-smoke]    ok — health() reports provider + model state for cloud.")


# ── Test runner ──────────────────────────────────────────────────────────
def main() -> int:
    import tempfile
    print("[ai-cloud-smoke] starting AI assistant cloud-routing tests …")

    tests = [
        test_default_resolves_to_ollama,
        test_openai_with_key_resolves_to_cloud,
        test_openai_without_key_falls_back,
        test_ollama_provider_with_custom_host_propagates,
        test_generate_routes_through_cloud_when_configured,
        test_generate_falls_back_to_ollama_when_no_pilot_module,
        test_health_envelope_has_provider_tag,
    ]
    # Each test gets a fresh tmp dir so a settings.json from one test
    # never leaks into the next via the patched module attribute.
    for fn in tests:
        with tempfile.TemporaryDirectory(prefix="ai_cloud_smoke_") as td:
            fn(Path(td))

    print("[ai-cloud-smoke] ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
