"""HTTP client for the AI assistant backend.

Originally this file only knew how to talk to a local Ollama instance.
Since the BYOK refactor it ALSO routes to whatever provider LR Pilot
is currently configured for — so a recipient who set up cloud BYOK
in LR Pilot Settings (OpenAI / OpenRouter / Groq / etc.) gets the
Correlator's "AI suggest variable name" feature working without any
local Ollama install.

Routing rules
-------------
Every public helper below calls :func:`_resolve_runtime_provider` to
figure out which backend to use. The decision tree is:

    LR Pilot settings.json says provider="openai" AND api_key is set
        → route through the OpenAI-compatible provider.
    Otherwise (provider="ollama", or settings file unreadable, or no key)
        → use the legacy Ollama path (preserves prior behaviour exactly).

We import LR Pilot's provider lazily so a broken lr_pilot package can
never take ai_assistant down — if the import fails, we fall through
to the Ollama path and the user sees the same behaviour they had
before BYOK existed.

Public surface (unchanged)
--------------------------
* :func:`health`          — liveness probe; never raises (returns dict).
* :func:`list_models`     — enumerate available models so the
                            UI can render a picker if we ever expose one.
* :func:`generate`        — one-shot, non-streaming completion. Returns
                            the raw text plus eval-timing metadata so
                            handlers can surface model performance.
* :func:`run_task`        — high-level helper: look up a task in
                            :data:`shared.TASKS`, build the prompt, run
                            it, and (best-effort) parse the JSON reply.

Response-shape contract for cloud mode
--------------------------------------
``generate()`` always returns the same dict keys regardless of provider.
Cloud responses don't report per-token timing the way Ollama does, so
``eval_duration_ms`` may be 0 and ``tokens_per_sec`` may be 0 when
cloud is active. The UI already handles 0 gracefully (renders
"-" instead of "0 tok/s") so no caller change was needed.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from . import shared


# ── Cross-package routing ─────────────────────────────────────────────────
def _resolve_runtime_provider() -> dict[str, Any]:
    """Read LR Pilot's persisted settings to decide where AI traffic goes.

    Why we look at LR Pilot's settings instead of having our own
    -----------------------------------------------------------
    The user shouldn't have to configure their cloud key TWICE — once
    for Pilot and once for the Correlator. Both are "AI features"
    from the user's perspective. So LR Pilot owns the source-of-truth
    settings file and ai_assistant follows along.

    Failure mode
    ------------
    If LR Pilot isn't importable (malformed install, dev-mode test
    that mocks only ai_assistant, etc.) we fall through to Ollama
    defaults. ai_assistant has worked Ollama-only since day 1 — that's
    a guaranteed safe fallback, never breaks behaviour for users who
    haven't opted into BYOK.

    Returns a dict shaped like::

        { "name": "openai" | "ollama",
          "model":     str,        # the active model name
          "api_base":  str | None, # set when name=="openai"
          "api_key":   str | None, # set when name=="openai"
          "host":      str }       # set when name=="ollama"
    """
    # Defaults: Ollama on the legacy assistant config (preserves the
    # behaviour every existing caller / smoke test depends on).
    default = {
        "name":     "ollama",
        "model":    shared.DEFAULT_MODEL,
        "api_base": None,
        "api_key":  None,
        "host":     shared.OLLAMA_HOST,
    }
    try:
        # Lazy import — keeps ai_assistant usable even if lr_pilot
        # has an import error (e.g. missing optional dep). The cost
        # of one import per call is negligible against a 1-3s LLM
        # round-trip.
        from tools.lr_pilot import shared as pilot_shared          # noqa: PLC0415
    except Exception:
        return default
    try:
        s = pilot_shared.load_settings()
    except Exception:
        return default
    provider = (s.get("provider") or "ollama").lower().strip()
    if provider == "openai" and (s.get("api_key") or "").strip():
        return {
            "name":     "openai",
            "model":    (s.get("cloud_model")
                         or "gpt-4o-mini"),
            "api_base": (s.get("api_base")
                         or "https://api.openai.com/v1"),
            "api_key":  s.get("api_key"),
            "host":     None,
        }
    # Honour the user's local-Ollama choices too — host overrides + model
    # picked in Pilot UI propagate to the Correlator's "AI suggest" feature.
    return {
        "name":     "ollama",
        "model":    s.get("model") or shared.DEFAULT_MODEL,
        "api_base": None,
        "api_key":  None,
        "host":     s.get("host") or shared.OLLAMA_HOST,
    }


def _cloud_provider(spec: dict[str, Any]):
    """Build a fresh :class:`OpenAIProvider` from a resolved spec.

    Reused by the three entry points (health / list_models / generate)
    so we have one place to keep the kwarg-forwarding consistent.
    Returns ``None`` if the LR Pilot package is unavailable — callers
    treat that the same as "fall back to Ollama".
    """
    try:
        from tools.lr_pilot.providers.openai import OpenAIProvider   # noqa: PLC0415
    except Exception:
        return None
    return OpenAIProvider(
        api_base=spec.get("api_base"),
        api_key=spec.get("api_key"),
        model=spec.get("model"),
    )


# ── Low-level HTTP plumbing ────────────────────────────────────────────────
def _post_json(path: str, payload: dict, *,
               timeout: float | None = None,
               host: str | None = None) -> tuple[int, dict | str]:
    """POST a JSON body to ``<host>+path`` and return
    ``(status_code, parsed_json_or_text)``.

    ``host`` defaults to ``shared.OLLAMA_HOST`` so existing callers and
    legacy tests don't change. The Correlator's "AI suggest" path
    passes the LR-Pilot-resolved host so a user who set a custom
    OLLAMA_HOST in Pilot settings sees their override honoured.

    HTTP errors are *not* raised — we read the body and return it as a
    string so callers can build a clean error envelope without an
    additional try/except. This matches the contract our other HTTP
    helpers use across the project.
    """
    data = json.dumps(payload).encode("utf-8")
    url  = (host or shared.OLLAMA_HOST).rstrip("/") + path
    req  = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout or shared.OLLAMA_TIMEOUT_SEC) as r:
            body = r.read().decode("utf-8")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        try:
            return exc.code, json.loads(txt)
        except Exception:
            return exc.code, txt
    except urllib.error.URLError as exc:
        return 0, f"connection error: {exc.reason}"
    except Exception as exc:                                       # pragma: no cover
        # Defensive — we never want a malformed Ollama response to take
        # down the calling handler. Surface the underlying error verbatim.
        return 0, f"unexpected error: {exc}"


def _get(path: str, *, timeout: float = 5.0,
         host: str | None = None) -> tuple[int, dict | str]:
    """GET helper mirroring :func:`_post_json`; used for liveness / list.

    Same ``host`` override semantics as :func:`_post_json`.
    """
    url = (host or shared.OLLAMA_HOST).rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read().decode("utf-8")
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        return exc.code, txt
    except urllib.error.URLError as exc:
        return 0, f"connection error: {exc.reason}"
    except Exception as exc:                                       # pragma: no cover
        return 0, f"unexpected error: {exc}"


# ── Public API ─────────────────────────────────────────────────────────────
def health() -> dict:
    """Return ``{ok, version, model_loaded, error}``.

    Never raises — designed to be called on every page load so the UI
    can render an "AI ready / AI down" pill. ``model_loaded`` reports
    whether the configured default model is present locally; the UI
    can then prompt the user to ``ollama pull`` if it isn't.

    Cloud-mode dispatch
    -------------------
    When LR Pilot's settings select cloud BYOK, we probe the cloud
    endpoint via :class:`OpenAIProvider` and translate its response to
    the legacy envelope shape so existing callers (UI pills, smoke
    tests) keep working unchanged.
    """
    spec = _resolve_runtime_provider()

    if spec["name"] == "openai":
        provider = _cloud_provider(spec)
        if provider is None:
            return {
                "ok":             False,
                "host":           spec.get("api_base") or "(cloud)",
                "error":          "AI cloud provider unavailable (lr_pilot import failed).",
                "model_loaded":   False,
                "default_model":  spec["model"],
                "provider":       "openai",
            }
        h = provider.health()
        # Translate OpenAIProvider's health envelope into ai_assistant's
        # legacy shape. Keys we map:
        #   ok / host / error / model_loaded / default_model / models
        return {
            "ok":             bool(h.get("ok")),
            "host":           h.get("host") or spec.get("api_base") or "(cloud)",
            "version":        h.get("version") or "openai-compat",
            "model_loaded":   bool(h.get("model_loaded")),
            "default_model":  h.get("default_model") or spec["model"],
            "models":         list(h.get("models") or []),
            "provider":       "openai",
            "error":          h.get("error") or "",
        }

    # Local Ollama path. Honour host override from Pilot settings so a
    # user who pointed Pilot at a remote Ollama gets the same routing
    # for variable-name suggestions.
    host = spec.get("host") or shared.OLLAMA_HOST
    model_for_check = spec.get("model") or shared.DEFAULT_MODEL
    status, version = _get("/api/version", host=host)
    if status != 200 or not isinstance(version, dict):
        return {
            "ok":             False,
            "host":           host,
            "error":          version if isinstance(version, str) else "Ollama unreachable.",
            "model_loaded":   False,
            "default_model":  model_for_check,
            "provider":       "ollama",
        }
    models = list_models()
    have_default = any(
        m.get("name") == model_for_check for m in models.get("models", [])
    )
    return {
        "ok":             True,
        "host":           host,
        "version":        version.get("version") or "unknown",
        "model_loaded":   have_default,
        "default_model":  model_for_check,
        "models":         [m.get("name") for m in models.get("models", [])],
        "provider":       "ollama",
    }


def list_models() -> dict:
    """Return the available model list as ``{models: [{name: ...}, ...]}``.

    Cloud mode returns whatever the configured endpoint exposes via
    ``GET /models`` (most OpenAI-compatible servers support this).
    Some enterprise gateways disable the listing — in that case we
    return an empty list and the UI's free-text model field still
    works for chat / suggest calls.

    Ollama mode is unchanged: ``GET /api/tags``.
    """
    spec = _resolve_runtime_provider()
    if spec["name"] == "openai":
        provider = _cloud_provider(spec)
        if provider is None:
            return {"models": []}
        h = provider.health()
        return {
            "models": [{"name": n} for n in (h.get("models") or [])],
        }
    # Local Ollama path — respect host override from Pilot settings.
    host = spec.get("host") or shared.OLLAMA_HOST
    status, body = _get("/api/tags", host=host)
    if status != 200 or not isinstance(body, dict):
        return {"models": []}
    return body


def generate(model: str, prompt: str, *,
             system: str | None = None,
             temperature: float = shared.DEFAULT_TEMPERATURE,
             num_predict: int = shared.DEFAULT_NUM_PREDICT,
             timeout: float | None = None) -> dict:
    """One-shot, non-streaming generate. Returns::

        { ok, response, elapsed_ms,
          eval_count, eval_duration_ms, tokens_per_sec,
          model, error }

    Backend dispatch: when LR Pilot is configured for cloud BYOK we
    route through the OpenAI-compatible provider; otherwise we use the
    legacy Ollama ``/api/generate`` endpoint. The return dict shape is
    identical regardless — cloud responses just have 0 for the timing
    fields cloud APIs don't report (``eval_duration_ms`` /
    ``tokens_per_sec``).

    Streaming would be a nicer UX for long outputs but adds a lot of
    server-side plumbing (SSE / chunked-transfer); for the assistant
    tasks we run today (variable naming, short rationales) the answers
    are well under 200 tokens, so a single ``stream=false`` call is the
    right tradeoff.
    """
    spec = _resolve_runtime_provider()

    # ── Cloud branch ────────────────────────────────────────────────
    if spec["name"] == "openai":
        return _generate_via_cloud(
            spec=spec,
            # Caller passed ``model``; if it equals the LEGACY default
            # (qwen2.5-coder:7b) the user almost certainly didn't pick
            # a cloud-specific model — use the cloud-side default
            # instead so we don't try ``qwen2.5-coder:7b`` against
            # OpenAI (which would 404).
            model=(model
                   if model and model != shared.DEFAULT_MODEL
                   else spec["model"]),
            prompt=prompt,
            system=system,
            temperature=temperature,
            num_predict=num_predict,
            timeout=timeout,
        )

    # ── Local Ollama branch (unchanged) ─────────────────────────────
    host = spec.get("host") or shared.OLLAMA_HOST
    payload: dict[str, Any] = {
        "model":   model,
        "prompt":  prompt,
        "stream":  False,
        "options": {
            "temperature": temperature,
            "num_predict": num_predict,
        },
    }
    if system:
        payload["system"] = system

    started = time.monotonic()
    status, body = _post_json("/api/generate", payload,
                              timeout=timeout, host=host)
    elapsed = int((time.monotonic() - started) * 1000)

    if status == 0:
        return {
            "ok": False,
            "error": body if isinstance(body, str) else "Ollama unreachable.",
            "elapsed_ms": elapsed,
            "model": model,
            "provider": "ollama",
        }
    if status >= 400 or not isinstance(body, dict):
        return {
            "ok": False,
            "error": (body.get("error") if isinstance(body, dict) else None)
                     or (body if isinstance(body, str) else f"HTTP {status}"),
            "status": status,
            "elapsed_ms": elapsed,
            "model": model,
            "provider": "ollama",
        }

    eval_count    = int(body.get("eval_count")    or 0)
    eval_duration = int(body.get("eval_duration") or 0)         # nanoseconds
    tps = (eval_count / (eval_duration / 1e9)) if eval_duration > 0 else 0.0
    return {
        "ok":               True,
        "response":         (body.get("response") or "").strip(),
        "elapsed_ms":       elapsed,
        "eval_count":       eval_count,
        "eval_duration_ms": int(eval_duration / 1e6),
        "tokens_per_sec":   round(tps, 1),
        "model":            model,
        "provider":         "ollama",
    }


def _generate_via_cloud(*, spec: dict[str, Any], model: str, prompt: str,
                        system: str | None, temperature: float,
                        num_predict: int,
                        timeout: float | None) -> dict:
    """Cloud-path implementation of :func:`generate`.

    Builds a minimal chat conversation (one system + one user message)
    and adapts the resulting :class:`ChatResponse` to the legacy
    ``generate()`` envelope. Why a separate function instead of inline:
    the cloud branch needs ~30 lines of glue; pulling it out keeps
    ``generate()`` readable and gives smoke tests a focused target to
    monkey-patch.
    """
    provider = _cloud_provider(spec)
    if provider is None:
        return {
            "ok":         False,
            "error":      "AI cloud provider unavailable (lr_pilot import failed).",
            "elapsed_ms": 0,
            "model":      model,
            "provider":   "openai",
        }
    # Lazy import — same rationale as in _resolve_runtime_provider:
    # don't drag lr_pilot.providers.base into module load.
    from tools.lr_pilot.providers.base import ChatMessage             # noqa: PLC0415

    messages: list[ChatMessage] = []
    if system:
        messages.append(ChatMessage(role="system", content=system))
    messages.append(ChatMessage(role="user", content=prompt))

    started = time.monotonic()
    resp = provider.chat(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=num_predict,
        timeout=timeout,
    )
    elapsed = int((time.monotonic() - started) * 1000)

    if not resp.ok:
        return {
            "ok":         False,
            "error":      resp.error or "Cloud provider returned no response.",
            "elapsed_ms": resp.elapsed_ms or elapsed,
            "model":      model,
            "provider":   "openai",
        }
    # Cloud usage fields when present. ``eval_duration_ms`` is reported
    # as 0 — cloud APIs (OpenAI / OpenRouter / Groq) don't expose
    # token-level timing the way Ollama does. The UI already treats
    # 0 as "unknown" and renders a dash rather than "0 tok/s", so
    # this preserves UX without leaking provider differences.
    completion_tokens = int((resp.usage or {}).get("completion_tokens") or 0)
    return {
        "ok":               True,
        "response":         (resp.content or "").strip(),
        "elapsed_ms":       resp.elapsed_ms or elapsed,
        "eval_count":       completion_tokens,
        "eval_duration_ms": 0,
        "tokens_per_sec":   0.0,
        "model":            resp.model or model,
        "provider":         "openai",
    }


# ── JSON extraction ────────────────────────────────────────────────────────
_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def extract_first_json_object(text: str) -> dict | None:
    """Forgiving parser that pulls the first JSON object out of model
    output.

    Real-world model output for a "return JSON only" prompt is
    surprisingly varied — sometimes plain JSON, sometimes wrapped in a
    \\`\\`\\`json fence, occasionally preceded by a one-line preface. We
    handle the three common shapes in order:

      1. Plain JSON: ``{...}``
      2. Fenced:     ``\\`\\`\\`json\\n{...}\\n\\`\\`\\```
      3. Inline:     "Sure, here it is: ``{...}``"

    Returns ``None`` if nothing parsed cleanly so the caller can fall
    back to surfacing the raw text to the user.
    """
    if not text:
        return None
    candidates: list[str] = []
    text_stripped = text.strip()
    if text_stripped.startswith("{"):
        candidates.append(text_stripped)
    for m in _FENCE_RE.finditer(text):
        candidates.append(m.group(1).strip())
    # Last resort: pull from the first '{' to the matching '}' using a
    # balance counter (handles nested objects). Skips strings to avoid
    # being fooled by braces inside JSON values.
    if "{" in text:
        first = text.find("{")
        depth = 0
        in_str = False
        esc = False
        for i in range(first, len(text)):
            c = text[i]
            if esc:
                esc = False
                continue
            if c == "\\":
                esc = True
                continue
            if c == '"' and not esc:
                in_str = not in_str
                continue
            if in_str:
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[first:i + 1])
                    break
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def run_task(task_id: str, context: dict, *,
             model: str | None = None) -> dict:
    """High-level helper used by the HTTP handlers.

    Resolves the task definition from :data:`shared.TASKS`, validates
    required context keys, runs the model, and best-effort parses the
    JSON response. The return envelope is intentionally uniform so the
    UI can render it without per-task branching::

        { ok, response_text, response_json, model, elapsed_ms,
          tokens_per_sec, error }

    ``response_text`` is always present (the raw model output) so the
    UI can show the model's reasoning even when JSON parsing failed.
    """
    spec = shared.TASKS.get(task_id)
    if spec is None:
        return {"ok": False, "error": f"Unknown task '{task_id}'."}
    missing = [k for k in spec.get("required", ()) if not context.get(k)]
    if missing:
        return {
            "ok":    False,
            "error": f"Missing required context fields: {missing}",
        }
    prompt = spec["build_user"](context)
    used_model = model or spec.get("model") or shared.DEFAULT_MODEL
    result = generate(
        used_model,
        prompt,
        system=spec.get("system"),
        temperature=spec.get("temperature", shared.DEFAULT_TEMPERATURE),
        num_predict=spec.get("num_predict", shared.DEFAULT_NUM_PREDICT),
    )
    if not result.get("ok"):
        return result
    response_text = result.get("response", "")
    response_json = extract_first_json_object(response_text)
    return {
        "ok":              True,
        "task":            task_id,
        "model":           result["model"],
        "elapsed_ms":      result["elapsed_ms"],
        "tokens_per_sec":  result["tokens_per_sec"],
        "eval_count":      result["eval_count"],
        "response_text":   response_text,
        "response_json":   response_json,
    }
