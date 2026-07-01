"""End-to-end smoke test for the LoadRunner API Builder.

Spins up ``server.py`` on a free port and exercises every ``/lr_api/*``
endpoint against synthetic fixtures:

  1.  GET  /lr_api/state                          → fresh state, no requests
  2.  POST /lr_api/requests (GET)                 → web_url snippet emitted
  3.  POST /lr_api/requests (POST + JSON body)    → web_custom_request emitted
  4.  POST /lr_api/requests (PUT + XML body)      → XML pretty-printed + EncType set
  5.  POST /lr_api/requests/<id> (update)         → in-place edit
  6.  POST /lr_api/reorder                        → permutation persists
  7.  GET  /lr_api/preview_action                 → all 3 calls present in Action.c
  8.  GET  /lr_api/download_action                → file streamed with .c attachment
  9.  POST /lr_api/validate_payload               → JSON parse error reported clearly
  10. POST /lr_api/preview_request (ephemeral)    → snippet without saving
  11. Bearer + Basic auth shortcuts               → Authorization header synthesised
  12. POST /lr_api/requests/<id>/delete           → removed from sequence
  13. POST /lr_api/reset                          → empty state again

Run from the project root with::

    python _smoke_lr_api_builder.py

Exits non-zero on any assertion failure.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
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
from tools.loadrunner_api_builder import shared as lr_api_shared  # noqa: E402


# ── HTTP plumbing ──────────────────────────────────────────────────────────
def _free_port() -> int:
    """Pick an OS-assigned free port so parallel test runs can't collide."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(method: str, url: str, body=None,
               content_type: str | None = None,
               accept_error: bool = False) -> tuple[int, dict]:
    """Return ``(status_code, parsed_json)`` so callers can assert both.
    HTTPError responses are read instead of raised so we can verify the
    explicit error envelopes the handlers emit."""
    if isinstance(body, (dict, list)):
        body_bytes = json.dumps(body).encode("utf-8")
        if content_type is None:
            content_type = "application/json"
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
    elif isinstance(body, bytes):
        body_bytes = body
    elif body is None:
        body_bytes = None
    else:
        raise TypeError(f"Unsupported body type: {type(body)}")

    req = urllib.request.Request(url, data=body_bytes, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Read + close so the connection doesn't linger and the test
        # process exits cleanly on Windows.
        try:
            text = exc.read().decode("utf-8")
        finally:
            try: exc.close()
            except Exception: pass
        if accept_error:
            try:
                return exc.code, json.loads(text)
            except Exception:
                return exc.code, {"ok": False, "error": text}
        raise


def _http_bytes(method: str, url: str) -> tuple[int, dict, bytes]:
    """Like ``_http_json`` but returns the raw body too — used for the
    ``download_action`` endpoint which serves ``text/plain``."""
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return (
            resp.status,
            dict(resp.getheaders()),
            resp.read(),
        )


# ── Asserts ───────────────────────────────────────────────────────────────
def _assert(cond: bool, msg: str) -> None:
    """ASCII-only output so this works under Windows cp1252 terminals
    where Unicode arrows would crash the print."""
    if not cond:
        print(f"[FAIL] {msg}")
        raise SystemExit(1)
    print(f"  [ok] {msg}")


# ── Test driver ───────────────────────────────────────────────────────────
def main() -> int:
    # Reset disk state so a previous run can't poison this one.
    for d in (lr_api_shared.LR_API_WORKSPACE, lr_api_shared.LR_API_OUTPUTS):
        shutil.rmtree(d, ignore_errors=True)
    lr_api_shared.ensure_lr_api_dirs()

    port = _free_port()
    httpd = srv.HTTPServer(("127.0.0.1", port), srv.AppHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        time.sleep(0.2)
        print(f"\n-- LR API Builder smoke -- server on {base} --")

        # 1. Initial state is empty.
        code, st = _http_json("GET", f"{base}/lr_api/state")
        _assert(code == 200,                         "GET /lr_api/state returns 200")
        _assert(st["ok"] is True,                    "state envelope ok")
        _assert(st["state"]["requests"] == [],       "empty request list on fresh state")

        # 2. Add a GET request — should render as web_url.
        get_req = {
            "step_name":    "list users",
            "method":       "GET",
            "url":          "https://api.example.com/users?page=1",
            "payload_kind": "none",
            "payload_body": "",
            "headers":      [{"name": "Accept", "value": "application/json"}],
            "auth":         {"kind": "none"},
        }
        code, resp = _http_json("POST", f"{base}/lr_api/requests", get_req)
        _assert(code == 200 and resp["ok"],          "add GET request ok")
        _assert(len(resp["state"]["requests"]) == 1, "sequence now has 1 request")
        get_id = resp["state"]["requests"][0]["id"]

        # 3. Preview the GET snippet — must be a web_url, no body.
        code, snip = _http_json("POST", f"{base}/lr_api/requests/{get_id}/preview", {})
        _assert(code == 200 and snip["ok"],          "preview one (GET) ok")
        _assert(snip["kind"] == "web_url",           "GET renders as web_url")
        _assert('web_url("list users"' in snip["snippet"],
                "snippet starts with web_url and includes step name")
        _assert('web_add_header("Accept"' in snip["snippet"],
                "Accept header is emitted via web_add_header")

        # 4. Add a POST request with a JSON body. The body has nested keys
        #    so we also verify the pretty-printer ran (multi-line literal).
        post_req = {
            "step_name":    "create user",
            "method":       "POST",
            "url":          "https://api.example.com/users",
            "payload_kind": "json",
            "payload_body": '{"name":"alice","meta":{"role":"admin"}}',
            "headers":      [],
            "auth":         {"kind": "bearer", "token": "ABC123"},
        }
        code, resp = _http_json("POST", f"{base}/lr_api/requests", post_req)
        _assert(code == 200 and resp["ok"],          "add POST(JSON) request ok")
        post_id = resp["state"]["requests"][1]["id"]

        code, snip = _http_json("POST", f"{base}/lr_api/requests/{post_id}/preview", {})
        _assert(snip["kind"] == "web_custom_request",
                "POST(JSON) renders as web_custom_request")
        _assert('"EncType=application/json"' in snip["snippet"],
                "EncType is auto-set to application/json")
        _assert('web_add_header("Authorization"' in snip["snippet"],
                "Bearer auth synthesised an Authorization header")
        _assert("Bearer ABC123" in snip["snippet"],
                "Bearer token is embedded in the Authorization header")
        # The pretty-printed JSON gets C-escaped before emission, so `"`
        # becomes `\"` in the source. Verify the escaped form is present.
        _assert(r'\"name\"' in snip["snippet"],
                "JSON body was pretty-printed AND C-escaped into the snippet")
        _assert(r'\"alice\"' in snip["snippet"],
                "JSON body value 'alice' present (escaped) in the snippet")
        # Pretty-printing also adds newlines which the chunker splits into
        # adjacent string literals — verify we see more than one literal.
        _assert(snip["snippet"].count('"Body=') == 1 and snip["snippet"].count('\\n') >= 1,
                "Body attribute spans multiple C-string literals (pretty-print + chunker)")

        # 5. Add a PUT request with an XML body + Basic auth.
        xml_req = {
            "step_name":    "update widget",
            "method":       "PUT",
            "url":          "https://api.example.com/widgets/42",
            "payload_kind": "xml",
            "payload_body": '<widget><name>foo</name><qty>3</qty></widget>',
            "headers":      [{"name": "X-Trace", "value": "abc"}],
            "auth":         {"kind": "basic", "username": "u", "password": "p"},
        }
        code, resp = _http_json("POST", f"{base}/lr_api/requests", xml_req)
        _assert(code == 200 and resp["ok"],         "add PUT(XML) request ok")
        xml_id = resp["state"]["requests"][2]["id"]

        code, snip = _http_json("POST", f"{base}/lr_api/requests/{xml_id}/preview", {})
        _assert('"EncType=application/xml"' in snip["snippet"],
                "EncType is auto-set to application/xml")
        _assert('web_add_header("X-Trace"' in snip["snippet"],
                "Custom X-Trace header is emitted")
        # Basic auth encodes user:pass as base64 — verify the exact value
        # so a future bug in the synthesiser fails this assertion.
        expected_basic = "Basic " + base64.b64encode(b"u:p").decode("ascii")
        _assert(expected_basic in snip["snippet"],
                f"Basic auth header is base64-encoded ({expected_basic})")

        # 6. Update an existing request — change the URL.
        get_req["url"] = "https://api.example.com/users?page=2"
        code, resp = _http_json("POST",
                                f"{base}/lr_api/requests/{get_id}",
                                get_req)
        _assert(code == 200 and resp["ok"],         "update GET request ok")
        updated_url = resp["state"]["requests"][0]["url"]
        _assert("page=2" in updated_url,            "update was persisted (page=2)")

        # 7. Reorder: move the XML PUT to the front.
        order = [xml_id, get_id, post_id]
        code, resp = _http_json("POST", f"{base}/lr_api/reorder",
                                {"order": order})
        _assert(code == 200 and resp["ok"],         "reorder ok")
        order_now = [r["id"] for r in resp["state"]["requests"]]
        _assert(order_now == order,                 f"sequence reordered ({order_now})")

        # 8. Full Action.c preview — every step name should appear.
        code, prev = _http_json("GET", f"{base}/lr_api/preview_action")
        _assert(code == 200 and prev["ok"],         "preview_action ok")
        _assert(prev["request_count"] == 3,         "preview_action reports 3 requests")
        body = prev["action_c"]
        _assert('"list users"'    in body,          "preview contains 'list users' step")
        _assert('"create user"'   in body,          "preview contains 'create user' step")
        _assert('"update widget"' in body,          "preview contains 'update widget' step")
        _assert("Action()"        in body,          "preview wraps calls inside Action()")
        _assert("return 0;"       in body,          "preview ends with return 0")

        # 9. Download endpoint streams text/plain attachment.
        code, headers, raw = _http_bytes("GET", f"{base}/lr_api/download_action")
        _assert(code == 200,                        "download_action HTTP 200")
        # Headers are case-insensitive; normalise to lowercase keys.
        hdr_lc = {k.lower(): v for k, v in headers.items()}
        _assert("text/plain" in (hdr_lc.get("content-type") or "").lower(),
                "download_action Content-Type is text/plain")
        _assert('attachment; filename="Action.c"' in (hdr_lc.get("content-disposition") or ""),
                "download_action sets Content-Disposition attachment")
        _assert(raw.startswith(b"/*"),              "downloaded body begins with the file header comment")
        # Disk copy must also exist.
        _assert(os.path.exists(lr_api_shared.LR_API_ACTION_C),
                "Action.c persisted to outputs/")

        # 10. Validate payload endpoint — JSON parse error has a clear message.
        code, vr = _http_json("POST", f"{base}/lr_api/validate_payload",
                              {"kind": "json", "body": '{"broken": '})
        _assert(vr["ok"] is False,                  "broken JSON rejected")
        _assert("JSON parse error" in vr["error"],  "JSON error envelope is clear")
        _assert("line" in vr and "column" in vr,    "JSON error carries line/column")

        # Pretty-printer reformats compact JSON.
        code, vr = _http_json("POST", f"{base}/lr_api/validate_payload",
                              {"kind": "json", "body": '{"a":1,"b":[2,3]}'})
        _assert(vr["ok"] is True,                   "valid JSON validated ok")
        _assert("\n" in vr["pretty"],               "valid JSON was pretty-printed (newlines added)")

        # 11. XML validation catches malformed XML.
        code, vr = _http_json("POST", f"{base}/lr_api/validate_payload",
                              {"kind": "xml", "body": "<a><b></a>"})
        _assert(vr["ok"] is False,                  "malformed XML rejected")
        _assert("XML parse error" in vr["error"],   "XML error envelope is clear")

        # 12. Ephemeral preview for an unsaved request.
        code, snip = _http_json("POST", f"{base}/lr_api/preview_request", {
            "method":       "DELETE",
            "url":          "https://api.example.com/widgets/7",
            "payload_kind": "none",
            "headers":      [],
            "auth":         {"kind": "none"},
        })
        _assert(code == 200 and snip["ok"],         "ephemeral preview ok")
        _assert(snip["kind"] == "web_custom_request",
                "DELETE renders as web_custom_request (not web_url)")
        _assert('"Method=DELETE"' in snip["snippet"],
                "DELETE method attribute set correctly")

        # 13. Add-request validation catches missing URL up front.
        code, vr = _http_json("POST", f"{base}/lr_api/requests",
                              {"method": "GET", "url": "", "payload_kind": "none"},
                              accept_error=True)
        _assert(code == 400,                        "missing URL rejected with 400")
        _assert(vr.get("ok") is False,              "missing URL has ok=False envelope")
        _assert("URL is required" in (vr.get("error") or ""),
                "missing URL error message is clear")

        # 14. Delete one request.
        code, resp = _http_json("POST",
                                f"{base}/lr_api/requests/{post_id}/delete", {})
        _assert(code == 200 and resp["ok"],         "delete request ok")
        _assert(len(resp["state"]["requests"]) == 2,
                "sequence now has 2 requests after delete")

        # 15. Reset wipes the whole thing.
        code, resp = _http_json("POST", f"{base}/lr_api/reset", {})
        _assert(code == 200 and resp["ok"],         "reset ok")
        code, st = _http_json("GET", f"{base}/lr_api/state")
        _assert(st["state"]["requests"] == [],      "state empty after reset")

        # 16. Auto-step-name when user leaves step_name blank.
        code, resp = _http_json("POST", f"{base}/lr_api/requests", {
            "method": "GET",
            "url":    "https://api.example.com/orders/42",
            "step_name": "",
            "payload_kind": "none",
            "headers": [], "auth": {"kind": "none"},
        })
        _assert(resp["ok"],                          "add request with empty step_name ok")
        auto_id = resp["state"]["requests"][0]["id"]
        code, snip = _http_json("POST",
                                f"{base}/lr_api/requests/{auto_id}/preview", {})
        _assert(snip["step_name"] == "GET_42",
                f"step name auto-derived as GET_42 (got {snip['step_name']!r})")

        # 17. Duplicate step name → second occurrence gets suffixed in
        #     the full Action.c rendering.
        _http_json("POST", f"{base}/lr_api/reset", {})
        for _ in range(2):
            _http_json("POST", f"{base}/lr_api/requests", {
                "method": "GET",
                "url":    "https://api.example.com/ping",
                "step_name": "ping_check",
                "payload_kind": "none",
                "headers": [], "auth": {"kind": "none"},
            })
        code, prev = _http_json("GET", f"{base}/lr_api/preview_action")
        _assert(prev["ok"],                          "preview with duplicate names ok")
        _assert('"ping_check"'   in prev["action_c"], "first ping_check kept original name")
        _assert('"ping_check_2"' in prev["action_c"], "second ping_check renamed to ping_check_2")
        _assert(any("ping_check" in w and "renamed" in w
                    for w in prev.get("warnings", [])),
                "renaming was surfaced as a warning")

        print("\n[PASS] All LR API Builder smoke checks passed.\n")
        return 0

    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
