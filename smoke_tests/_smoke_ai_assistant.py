"""End-to-end smoke test for the AI assistant integration.

Boots the project's HTTP server on a free port and exercises both
endpoints against the *real* local Ollama service. Designed to fail
loudly if Ollama is reachable but misbehaving, and to skip gracefully
when Ollama isn't running at all (so this can run in CI environments
without a model).

Coverage:

  1. GET  /ai/health                    → 200, reports model + version
  2. POST /ai/assist (good context)     → returns a JSON object with
                                          a snake_case 'name' field
  3. POST /ai/assist (unknown task)     → 400 with clear error
  4. POST /ai/assist (missing required) → 400 with clear error
  5. POST /ai/assist (bad JSON body)    → 400 with parse error

The "good context" assertion is intentionally lenient — we don't pin
the exact suggested name (models drift). We just verify it looks like
a snake_case identifier and the response shape is correct.

Run from the project root::

    python _smoke_ai_assistant.py

Exits 0 on pass, 1 on fail, 2 when Ollama is unavailable (skip).
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import server as srv                                              # noqa: E402
from tools.ai_assistant import client as ai_client                # noqa: E402


def _free_port() -> int:
    """Pick an OS-assigned free port so parallel test runs don't collide."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(method: str, url: str, body=None,
               *, accept_error: bool = False,
               timeout: float = 120.0) -> tuple[int, dict]:
    """Return ``(status, parsed_json)``. HTTPError responses are read
    instead of raised when ``accept_error`` is True (so we can assert
    on the explicit error envelopes the handlers emit)."""
    if isinstance(body, (dict, list)):
        body_bytes = json.dumps(body).encode("utf-8")
        ct = "application/json"
    elif isinstance(body, bytes):
        body_bytes = body
        ct = None
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
        ct = "application/json"
    elif body is None:
        body_bytes = None
        ct = None
    else:
        raise TypeError(f"Unsupported body type: {type(body)}")
    req = urllib.request.Request(url, data=body_bytes, method=method)
    if ct:
        req.add_header("Content-Type", ct)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            txt = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        if not accept_error:
            print(f"[FAIL] unexpected HTTP {exc.code} for {method} {url}: {txt}")
            raise SystemExit(1)
        try:
            return exc.code, json.loads(txt)
        except Exception:
            return exc.code, {"ok": False, "error": txt}


def _assert(cond: bool, msg: str) -> None:
    """ASCII-only output so Windows cp1252 terminals don't blow up on
    Unicode characters."""
    if not cond:
        print(f"[FAIL] {msg}")
        raise SystemExit(1)
    print(f"  [ok] {msg}")


def main() -> int:
    # Sanity: is Ollama even reachable? If not, exit code 2 (skip) so
    # CI environments without GPU/Ollama can opt out cleanly.
    pre = ai_client.health()
    if not pre.get("ok"):
        print(f"\n[SKIP] AI assistant smoke skipped — Ollama unreachable: {pre.get('error')}\n")
        return 2
    if not pre.get("model_loaded"):
        print(f"\n[SKIP] AI assistant smoke skipped — default model "
              f"{pre.get('default_model')!r} not pulled. Run "
              f"'ollama pull {pre.get('default_model')}' first.\n")
        return 2

    port  = _free_port()
    httpd = srv.HTTPServer(("127.0.0.1", port), srv.AppHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        time.sleep(0.2)
        print(f"\n-- AI assistant smoke -- server on {base} --")

        # 1. /ai/health → 200, reports the model is loaded.
        code, h = _http_json("GET", f"{base}/ai/health")
        _assert(code == 200,                       "/ai/health returns 200")
        _assert(h.get("ok") is True,               "health envelope ok=true")
        _assert(isinstance(h.get("version"), str), "health reports a version string")
        _assert(h.get("model_loaded") is True,
                f"health reports default model {h.get('default_model')!r} is loaded")
        _assert(isinstance(h.get("models"), list) and len(h["models"]) >= 1,
                "health enumerates >=1 local model")

        # 2. /ai/assist with a realistic LR correlation candidate.
        ctx = {
            "value":  "abc-123-def-session",
            "method": "POST",
            "url":    "https://api.example.com/orders",
            "field":  "body.sessionId",
            "source_url":   "https://api.example.com/login",
            "source_field": "data.sessionId",
        }
        code, r = _http_json("POST", f"{base}/ai/assist",
                             {"task": "suggest_variable_name", "context": ctx})
        _assert(code == 200,                       "/ai/assist returns 200")
        _assert(r.get("ok") is True,               "assist envelope ok=true")
        _assert(isinstance(r.get("response_text"), str) and r["response_text"].strip(),
                "assist carries non-empty response_text")
        _assert(isinstance(r.get("response_json"), dict),
                "assist parsed the model output as JSON")
        suggested = r["response_json"].get("name", "")
        _assert(isinstance(suggested, str) and suggested.strip(),
                f"suggested name is a non-empty string (got {suggested!r})")
        _assert(re.match(r"^[a-z][a-z0-9_]*$", suggested) is not None,
                f"suggested name is snake_case (got {suggested!r})")
        # The model occasionally returns something like 'token' but the
        # context here is clearly session-flavoured — assert *something*
        # session-related shows up so a regression in the prompt template
        # would be caught.
        _assert(any(kw in suggested for kw in ("session", "sess", "token", "id")),
                f"suggested name is plausibly session-related (got {suggested!r})")
        # Performance: just print, don't fail. CPU-only boxes are slow.
        print(f"  [info] elapsed_ms={r['elapsed_ms']}  "
              f"tokens={r['eval_count']}  tok/s={r['tokens_per_sec']}")

        # 3. Unknown task → 400 with a clear error.
        code, r = _http_json("POST", f"{base}/ai/assist",
                             {"task": "no_such_task", "context": {}},
                             accept_error=True)
        _assert(code == 400,                       "unknown task returns 400")
        _assert("Unknown task" in (r.get("error") or ""),
                "unknown task error message is clear")

        # 4. Missing required context field → 400.
        code, r = _http_json("POST", f"{base}/ai/assist",
                             {"task": "suggest_variable_name", "context": {}},
                             accept_error=True)
        _assert(code == 400,                       "missing required field returns 400")
        _assert("Missing required" in (r.get("error") or ""),
                "missing-field error message is clear")

        # 5. Malformed JSON body → 400 (the handler should not 500).
        code, r = _http_json("POST", f"{base}/ai/assist",
                             body="{not-json",
                             accept_error=True)
        _assert(code == 400,                       "malformed JSON returns 400")
        _assert("Invalid JSON" in (r.get("error") or ""),
                "malformed-JSON error message is clear")

        # 6. Missing 'task' key → 400.
        code, r = _http_json("POST", f"{base}/ai/assist",
                             {"context": {"value": "x"}},
                             accept_error=True)
        _assert(code == 400,                       "missing task key returns 400")
        _assert("'task'" in (r.get("error") or ""),
                "missing-task error message is clear")

        print("\n[PASS] All AI assistant smoke checks passed.\n")
        return 0
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
