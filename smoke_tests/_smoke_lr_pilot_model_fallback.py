"""Smoke tests for LR Pilot's model fallback story.

Pins:
1. ``shared.pick_best_installed_model`` honours the family-preference
   order (qwen2.5 > qwen3 > llama3.1 > llama3.2 > mistral > mixtral > phi3).
2. The Ollama provider's ``chat`` retries on "model not found" with
   the auto-picked fallback, and persists the choice to settings.json.
3. When NO models are installed, the user gets a friendly error that
   explicitly tells them what to ``ollama pull``.
4. ``/pilot/models`` exposes installed_models + suggested_model
   even when Ollama is offline (graceful empty list).
5. ``/pilot/health`` carries ``last_auto_switch`` after a fallback so
   the UI can show the "we switched models for you" banner.
6. The UI HTML carries the picker DOM and the auto-switch banner.
"""

from __future__ import annotations

import json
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


# ── 1. pick_best_installed_model ─────────────────────────────────────────
def test_picker_prefers_qwen25_over_llama31():
    from tools.lr_pilot import shared
    out = shared.pick_best_installed_model([
        "llama3.1:8b", "qwen2.5-coder:7b", "phi3:mini",
    ])
    assert out == "qwen2.5-coder:7b", out


def test_picker_falls_back_to_llama31_when_no_qwen():
    from tools.lr_pilot import shared
    out = shared.pick_best_installed_model([
        "llama3.1:8b", "phi3:mini",
    ])
    assert out == "llama3.1:8b", out


def test_picker_returns_first_when_no_known_family():
    from tools.lr_pilot import shared
    # Random model the user happens to have — we should still pick
    # *something* so chat works, not return None.
    out = shared.pick_best_installed_model(["my-custom-model:latest"])
    assert out == "my-custom-model:latest", out


def test_picker_prefers_explicit_when_installed():
    from tools.lr_pilot import shared
    out = shared.pick_best_installed_model(
        ["qwen2.5:7b", "llama3.1:8b"],
        prefer="llama3.1:8b",
    )
    assert out == "llama3.1:8b", out


def test_picker_returns_none_for_empty_list():
    from tools.lr_pilot import shared
    assert shared.pick_best_installed_model([]) is None


# ── 2. Ollama auto-fallback path ─────────────────────────────────────────
def _isolated_settings(tmp_path, monkeypatch):
    from tools.lr_pilot import shared
    sf = tmp_path / "settings.json"
    monkeypatch.setattr(shared, "SETTINGS_FILE", sf, raising=True)
    monkeypatch.setattr(shared, "LR_PILOT_STATE", tmp_path, raising=True)
    monkeypatch.setattr(shared, "LR_PILOT_SESSIONS", tmp_path / "sessions", raising=True)
    return sf


class _FakeOllamaTransport:
    """Stand in for ``ollama._post_json`` / ``ollama._get`` so we can test
    the retry+fallback logic without touching a real daemon."""

    def __init__(self, installed, *, fail_models=()):
        self.installed = list(installed)
        self.fail_models = set(fail_models)
        self.posts = []        # for inspection

    def post_json(self, host, path, payload, *, timeout=None):
        if path == "/api/chat":
            model = payload.get("model")
            self.posts.append(model)
            if model in self.fail_models:
                return 404, {"error": f"model '{model}' not found, try pulling it first"}
            # Success: pretend the model emitted a plain final answer.
            return 200, {
                "message": {"content": f"hello from {model}"},
                "prompt_eval_count": 12, "eval_count": 8,
                "prompt_eval_duration": 1_000_000, "eval_duration": 2_000_000,
            }
        return 404, "unknown path"

    def get(self, host, path, *, timeout=4.0):
        if path == "/api/tags":
            return 200, {"models": [{"name": n} for n in self.installed]}
        if path == "/api/version":
            return 200, {"version": "0.3.6-fake"}
        return 404, "unknown path"


def _patch_ollama(monkeypatch, transport):
    from tools.lr_pilot.providers import ollama as ollama_mod
    monkeypatch.setattr(ollama_mod, "_post_json",
                        transport.post_json, raising=True)
    monkeypatch.setattr(ollama_mod, "_get",
                        transport.get, raising=True)

    # Phase 3d: chat now goes through _chat_stream, not _post_json.
    # Bridge the stub: when _chat_stream is called, dispatch to the
    # same fake that post_json used to handle so the existing transport
    # contract (200 success / 404 model-not-found) keeps applying.
    def _chat_stream_bridge(host, payload, *, stall_timeout_sec=None,
                             budget_sec=None, on_chunk=None):
        # The streaming helper would set stream:true; the underlying
        # fake doesn't care about that flag, only the model name.
        return transport.post_json(host, "/api/chat", payload,
                                    timeout=budget_sec)
    monkeypatch.setattr(ollama_mod, "_chat_stream",
                        _chat_stream_bridge, raising=True)


def test_chat_auto_falls_back_on_model_not_found(tmp_path, monkeypatch):
    sf = _isolated_settings(tmp_path, monkeypatch)
    transport = _FakeOllamaTransport(
        installed=["qwen2.5-coder:7b", "llama3.1:8b"],
        fail_models=["llama3.1:8b"],          # configured but not pulled
    )
    _patch_ollama(monkeypatch, transport)

    from tools.lr_pilot.providers import ollama as ollama_mod
    from tools.lr_pilot.providers.base import ChatMessage

    prov = ollama_mod.OllamaProvider(model="llama3.1:8b")
    res = prov.chat([ChatMessage(role="user", content="hi")])
    assert res.ok, f"chat should auto-recover; got {res.error}"
    assert res.model == "qwen2.5-coder:7b", res.model
    assert (res.usage or {}).get("auto_switched_from") == "llama3.1:8b"
    # We should have tried twice: once with the broken model, once with
    # the picked fallback.
    assert transport.posts == ["llama3.1:8b", "qwen2.5-coder:7b"], transport.posts
    # Settings should record the change.
    assert sf.exists()
    saved = json.loads(sf.read_text(encoding="utf-8"))
    assert saved["model"] == "qwen2.5-coder:7b", saved
    log = saved.get("auto_switched_log") or []
    assert log and log[-1]["from"] == "llama3.1:8b"
    assert log[-1]["to"] == "qwen2.5-coder:7b"


def test_chat_friendly_error_when_nothing_installed(tmp_path, monkeypatch):
    _isolated_settings(tmp_path, monkeypatch)
    transport = _FakeOllamaTransport(installed=[],
                                     fail_models=["llama3.1:8b"])
    _patch_ollama(monkeypatch, transport)

    from tools.lr_pilot.providers import ollama as ollama_mod
    from tools.lr_pilot.providers.base import ChatMessage
    prov = ollama_mod.OllamaProvider(model="llama3.1:8b")
    res = prov.chat([ChatMessage(role="user", content="hi")])
    assert not res.ok
    err = (res.error or "").lower()
    # The error must tell the user EXACTLY what to do — pulling the
    # model is the actionable next step.
    assert "ollama pull" in err, res.error
    assert "llama3.1:8b" in err, res.error
    # And we should NOT have retried with the same broken model.
    assert transport.posts == ["llama3.1:8b"], transport.posts


def test_chat_does_not_loop_when_fallback_also_fails(tmp_path, monkeypatch):
    _isolated_settings(tmp_path, monkeypatch)
    transport = _FakeOllamaTransport(
        installed=["llama3.1:8b", "qwen2.5-coder:7b"],
        fail_models=["llama3.1:8b", "qwen2.5-coder:7b"],
    )
    _patch_ollama(monkeypatch, transport)

    from tools.lr_pilot.providers import ollama as ollama_mod
    from tools.lr_pilot.providers.base import ChatMessage
    prov = ollama_mod.OllamaProvider(model="llama3.1:8b")
    res = prov.chat([ChatMessage(role="user", content="hi")])
    assert not res.ok
    err = (res.error or "").lower()
    assert "fallback" in err, res.error
    # Two attempts max — we don't loop forever.
    assert len(transport.posts) == 2, transport.posts


# ── 3. /pilot/models endpoint (graceful when daemon offline) ─────────────
def test_models_endpoint_handles_unreachable_daemon(tmp_path, monkeypatch):
    _isolated_settings(tmp_path, monkeypatch)
    # Simulate a daemon that isn't running by making _get return 0.
    from tools.lr_pilot.providers import ollama as ollama_mod
    monkeypatch.setattr(ollama_mod, "_get",
                        lambda *a, **kw: (0, "connection error: refused"),
                        raising=True)

    from tools.lr_pilot import handlers as ph
    captured: dict = {}
    def send(payload, status=200):
        captured["payload"] = payload
        captured["status"]  = status

    ok = ph.handle_get("/pilot/models", send)
    assert ok is True, "GET /pilot/models must be handled"
    body = captured["payload"]
    # We don't blow up — we return ok=False with installed=[].
    assert body.get("ok") is False
    assert body.get("installed_models") == [], body
    # And we still tell the UI which model was configured.
    assert body.get("current_model")


def test_health_endpoint_surfaces_last_auto_switch(tmp_path, monkeypatch):
    sf = _isolated_settings(tmp_path, monkeypatch)
    # Pre-populate a settings.json with an auto-switch audit entry.
    sf.write_text(json.dumps({
        "provider": "ollama", "model": "qwen2.5-coder:7b",
        "host": "http://127.0.0.1:11434",
        "auto_switched_log": [
            {"from": "llama3.1:8b", "to": "qwen2.5-coder:7b",
             "ts": "2026-06-02T07:00:00Z",
             "why": "configured model not installed in Ollama"},
        ],
    }), encoding="utf-8")
    # Daemon offline so we exercise the error branch too.
    from tools.lr_pilot.providers import ollama as ollama_mod
    monkeypatch.setattr(ollama_mod, "_get",
                        lambda *a, **kw: (0, "down"),
                        raising=True)

    from tools.lr_pilot import handlers as ph
    captured: dict = {}
    def send(payload, status=200): captured["payload"] = payload
    ph.handle_get("/pilot/health", send)
    body = captured["payload"]
    assert body.get("last_auto_switch") is not None
    assert body["last_auto_switch"]["from"] == "llama3.1:8b"
    assert body["last_auto_switch"]["to"]   == "qwen2.5-coder:7b"


# ── 4. Settings POST accepts model change cleanly ────────────────────────
def test_set_settings_persists_chosen_model(tmp_path, monkeypatch):
    sf = _isolated_settings(tmp_path, monkeypatch)
    from tools.lr_pilot import handlers as ph
    captured: dict = {}
    def send(payload, status=200): captured["payload"] = payload
    body = json.dumps({"model": "qwen2.5:7b", "max_turns": 6})
    ph.handle_post("/pilot/settings", body.encode(), body, send)
    assert captured["payload"]["ok"] is True
    saved = json.loads(sf.read_text(encoding="utf-8"))
    assert saved["model"] == "qwen2.5:7b"
    assert saved["max_turns"] == 6


# ── 5. UI carries the picker + banner ────────────────────────────────────
def test_ui_html_has_settings_modal_and_banner():
    html = (HERE / "tools" / "lr_pilot" / "static" / "lr_pilot.html").read_text(encoding="utf-8")
    must_have = [
        'id="modelBanner"',
        'id="settingsModal"',
        'id="settingsModelPicker"',
        '/pilot/models',                        # JS hits the new endpoint
        'openSettingsModal',                    # opener wired
        'saveSettings',                         # save handler wired
        'last_auto_switch',                     # banner reads the audit field
    ]
    for token in must_have:
        assert token in html, f"UI missing '{token}'"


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
        co = fn.__code__
        if "tmp_path" in co.co_varnames:
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                kw["tmp_path"] = Path(td)
                if "monkeypatch" in co.co_varnames:
                    kw["monkeypatch"] = _MonkeyPatch()
                fn(**kw)
                if isinstance(kw.get("monkeypatch"), _MonkeyPatch):
                    kw["monkeypatch"].undo()
        else:
            if "monkeypatch" in co.co_varnames:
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
    print(" LR Pilot — model fallback smoke tests")
    print("=" * 60)
    tests = [
        ("picker prefers qwen2.5 over llama3.1",          test_picker_prefers_qwen25_over_llama31),
        ("picker falls back to llama3.1 without qwen",    test_picker_falls_back_to_llama31_when_no_qwen),
        ("picker returns first when family unknown",      test_picker_returns_first_when_no_known_family),
        ("picker honours an explicit valid 'prefer'",     test_picker_prefers_explicit_when_installed),
        ("picker returns None for empty list",            test_picker_returns_none_for_empty_list),
        ("chat auto-falls-back on model not found",       test_chat_auto_falls_back_on_model_not_found),
        ("chat: friendly error when nothing installed",   test_chat_friendly_error_when_nothing_installed),
        ("chat: does not loop when fallback also fails",  test_chat_does_not_loop_when_fallback_also_fails),
        ("/pilot/models handles offline daemon",          test_models_endpoint_handles_unreachable_daemon),
        ("/pilot/health carries last_auto_switch",        test_health_endpoint_surfaces_last_auto_switch),
        ("/pilot/settings persists the picked model",     test_set_settings_persists_chosen_model),
        ("UI HTML has picker + banner",                   test_ui_html_has_settings_modal_and_banner),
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
