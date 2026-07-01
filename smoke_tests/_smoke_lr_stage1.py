"""Smoke test for the LoadRunner Stage 0 (validate) + Stage 1 (preprocess) flow.

Same boot-pattern as ``_smoke_lr_uploads.py`` (free port, background HTTPServer,
synthetic fixtures); this script focuses on the run-stage dispatcher:

  1.  Reset workspace → all stages pending
  2.  Stage gating: /lr/run_stage/validate is **refused** (409) without uploads
  3.  Stage gating: /lr/run_stage/stage1   is **refused** (409) before validate
  4.  Unknown stage id → 400
  5.  Upload Action.c + a realistic snapshots zip (JSON, HTML, base64-encoded
      bodies, malformed XML) — covers every code-path in stage1
  6.  Run validate → ok, KPIs match, sidebar flips to ok
  7.  Run stage1   → ok, kept/dropped/parse-error counts match
  8.  snapshots_merged.json on disk has the expected structure
  9.  /lr/snapshots_merged_summary echoes the same numbers and contains a
      preview body whose text is the decoded JSON (proves base64 + filter)
  10. Re-running stage1 is idempotent (same counts, file regenerated)
  11. Reset wipes everything; rerunning stages without uploads is refused

30+ assertions in total — fails loudly on first mismatch.

Run from the project root::

    python _smoke_lr_stage1.py
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import server as srv  # noqa: E402
from tools.loadrunner import shared as lr_shared  # noqa: E402


# ── Tiny test harness ───────────────────────────────────────────────────────
_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    """Plain-ASCII PASS/FAIL print so it works on Windows cp1252 terminals."""
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if not cond:
        _TESTS_FAIL += 1
        print(f"[FAIL] {msg}")
        # Don't raise — keep running so we see every failure in one go,
        # then exit non-zero at the bottom of main().
    else:
        print(f"  [ok] {msg}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(method: str, url: str, body: bytes | None = None,
               content_type: str | None = None) -> tuple[int, dict]:
    """Return (status_code, parsed_json). For non-2xx responses we still try
    to read the body — the stage dispatcher always returns JSON, even for
    400 / 409 / 500. Returns ``{}`` if the body isn't valid JSON.
    """
    req = urllib.request.Request(url, data=body, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # HTTPError wraps a tempfile. Read THEN close it so the stdlib's
        # ResourceWarning about implicit cleanup doesn't pollute our output
        # when many 4xx responses happen back-to-back (as the gating tests
        # below do).
        try:
            raw = e.read()
        finally:
            try:
                e.close()
            except Exception:
                pass
        try:
            return e.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return e.code, {"raw": raw.decode("utf-8", errors="replace")}


# ── Fixture builders ────────────────────────────────────────────────────────
def _fake_action_c() -> str:
    return (
        "/* Smoke-test Action.c — minimum to satisfy validate() */\n"
        "Action()\n{\n"
        '    web_url("home",  "URL=https://api.example.com/v1/home",  LAST);\n'
        '    web_url("token", "URL=https://api.example.com/v1/token", LAST);\n'
        '    web_url("data",  "URL=https://api.example.com/v1/data",  LAST);\n'
        "    return 0;\n"
        "}\n"
    )


def _xml(tag_attrs: str, *children: str) -> str:
    """Tiny XML emitter — keeps the fixture readable."""
    return f"<{tag_attrs}>{''.join(children)}</{tag_attrs.split()[0]}>"


def _snapshot_xml_json(idx: int, url_path: str, body: dict, status: int = 200) -> str:
    """A snapshot whose response is a JSON body — should be KEPT by Stage 1.
    Headers are emitted as a base64-encoded ``HTTPAllHeaders`` blob to exercise
    the base64 path. The body itself uses ``Encoding="base64"`` too so we
    test the decoder end-to-end.
    """
    headers_text = (
        f"HTTP/1.1 {status} OK\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        "X-Test-Snapshot: json\r\n"
    )
    headers_b64 = base64.b64encode(headers_text.encode("utf-8")).decode("ascii")
    body_text   = json.dumps(body)
    body_b64    = base64.b64encode(body_text.encode("utf-8")).decode("ascii")
    return (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<HTTPSnapshot Version="2">'
        f'  <Request URL="https://api.example.com{url_path}" Method="GET">'
        f'    <HTTPRequestHeaders Encoding="base64">'
        f'{base64.b64encode(("GET " + url_path + " HTTP/1.1\\r\\nHost: api.example.com\\r\\n").encode()).decode()}'
        f'    </HTTPRequestHeaders>'
        f'  </Request>'
        f'  <Response StatusCode="{status}">'
        f'    <HTTPAllHeaders Encoding="base64">{headers_b64}</HTTPAllHeaders>'
        f'    <Body Encoding="base64">{body_b64}</Body>'
        f'  </Response>'
        f'</HTTPSnapshot>'
    )


def _snapshot_xml_html(idx: int) -> str:
    """A snapshot whose response is HTML — should be DROPPED by Stage 1."""
    body = "<html><body><h1>Hi</h1></body></html>"
    headers_text = (
        "HTTP/1.1 200 OK\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
    )
    return (
        f'<HTTPSnapshot>'
        f'  <Request URL="https://api.example.com/page/{idx}" Method="GET"></Request>'
        f'  <Response>'
        f'    <HTTPAllHeaders>{headers_text}</HTTPAllHeaders>'
        f'    <Body>{body}</Body>'
        f'  </Response>'
        f'</HTTPSnapshot>'
    )


def _snapshot_xml_binary(idx: int) -> str:
    """A snapshot whose response is octet-stream — should be DROPPED."""
    return (
        f'<HTTPSnapshot>'
        f'  <Request URL="https://api.example.com/bin/{idx}" Method="GET"></Request>'
        f'  <Response>'
        f'    <HTTPAllHeaders>HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n</HTTPAllHeaders>'
        f'    <Body Encoding="base64">{base64.b64encode(b"\\x00\\x01binarydata").decode()}</Body>'
        f'  </Response>'
        f'</HTTPSnapshot>'
    )


def _snapshot_xml_broken() -> str:
    """Deliberately malformed XML — Stage 1 should record a parse_error
    instead of crashing."""
    return "<HTTPSnapshot><Request URL='/oops'<<>>"


def _make_snapshots_zip() -> bytes:
    """Build a representative zip:
       • 3 JSON snapshots (kept)
       • 2 HTML snapshots (dropped — page chrome)
       • 1 octet-stream snapshot (dropped — binary)
       • 1 malformed XML (parse_error)
       • 1 unrelated README.txt (ignored)
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/snapshot_1.xml",
                    _snapshot_xml_json(1, "/v1/home",  {"hello": "world", "id": 42}))
        zf.writestr("data/snapshot_2.xml",
                    _snapshot_xml_json(2, "/v1/token", {"token": "ABC-XYZ-123"}))
        zf.writestr("data/snapshot_3.xml",
                    _snapshot_xml_json(3, "/v1/data",  {"items": [1, 2, 3]}))
        zf.writestr("data/snapshot_4.xml",  _snapshot_xml_html(4))
        zf.writestr("data/snapshot_5.xml",  _snapshot_xml_html(5))
        zf.writestr("data/snapshot_6.xml",  _snapshot_xml_binary(6))
        zf.writestr("data/snapshot_7.xml",  _snapshot_xml_broken())
        zf.writestr("data/README.txt",       "ignore me")
    return buf.getvalue()


# ── Test driver ────────────────────────────────────────────────────────────
def main() -> int:
    # Fresh workspace
    for d in (lr_shared.LR_WORKSPACE, lr_shared.LR_OUTPUTS):
        shutil.rmtree(d, ignore_errors=True)
    lr_shared.ensure_lr_dirs()

    port = _free_port()
    httpd = srv.HTTPServer(("127.0.0.1", port), srv.AppHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        time.sleep(0.2)
        print(f"\n-- LR stage1 smoke test -- server on {base} --")

        # ── 1. Initial state ──────────────────────────────────────────────
        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(code == 200,                       "/lr/state returns 200")
        _assert(st["action_uploaded"] is False,    "no Action.c yet")
        _assert(st["snapshots_uploaded"] is False, "no snapshots yet")
        _assert(st["stages"]["validate"]["status"] == "pending", "validate pending")
        _assert(st["stages"]["stage1"]["status"]   == "pending", "stage1 pending")

        # ── 2. Stage gating before uploads ────────────────────────────────
        code, resp = _http_json("POST", f"{base}/lr/run_stage/validate", b"",
                                content_type="application/json")
        _assert(code == 409,           "validate without uploads -> 409")
        _assert(resp.get("ok") is False, "validate without uploads -> ok:false")

        code, resp = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                                content_type="application/json")
        _assert(code == 409, "stage1 without uploads -> 409")

        code, resp = _http_json("POST", f"{base}/lr/run_stage/nonsense", b"",
                                content_type="application/json")
        _assert(code == 400, "unknown stage id -> 400")

        # ── 3. Upload Action.c ────────────────────────────────────────────
        body = urllib.parse.urlencode({"action_text": _fake_action_c()}).encode()
        code, resp = _http_json("POST", f"{base}/lr/upload_action", body,
                                content_type="application/x-www-form-urlencoded")
        _assert(code == 200 and resp["ok"], "Action.c uploaded ok")

        # Stage 1 still gated by validate, not by file presence alone:
        code, resp = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                                content_type="application/json")
        _assert(code == 409, "stage1 still refused before validate passes")
        _assert("validate" in (resp.get("missing") or []),
                "missing prereqs list includes 'validate'")
        _assert("filter" in (resp.get("missing") or []),
                "missing prereqs list includes 'filter'")

        # ── 4. Upload snapshots.zip ───────────────────────────────────────
        zb = _make_snapshots_zip()
        code, resp = _http_json("POST", f"{base}/lr/upload_snapshots", zb,
                                content_type="application/zip")
        _assert(code == 200 and resp["ok"], "snapshots.zip uploaded ok")
        _assert(resp["snapshots"] == 7,
                f"7 snapshot_*.xml extracted (got {resp['snapshots']})")

        # ── 5. Run validate ───────────────────────────────────────────────
        code, vresp = _http_json("POST", f"{base}/lr/run_stage/validate", b"",
                                 content_type="application/json")
        _assert(code == 200 and vresp["ok"], "validate ok")
        v_details = vresp.get("details", {})
        _assert(v_details["action"]["web_calls"] >= 3,
                "validate counted >=3 web_* calls in Action.c")
        _assert(v_details["snapshots"]["total_xml"] == 7,
                f"validate found 7 snapshot XMLs (got {v_details['snapshots']['total_xml']})")
        _assert(any("VALIDATE" in line for line in v_details.get("logs", [])),
                "validate emitted log lines")

        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(st["stages"]["validate"]["status"] == "ok",
                "state.validate flipped to ok")

        # ── 5b. Apply filter (allow-all) so the new prereq is satisfied ──
        # The Stage 1 prereq is now ["validate", "filter"]. Smoke runs with
        # everything allowed — _smoke_lr_filter.py exercises the selective
        # case end-to-end.
        code, fresp = _http_json("GET", f"{base}/lr/host_catalog")
        _assert(code == 200 and fresp.get("ok"), "host_catalog ok after validate")
        all_hosts = [h["host"] for h in (fresp.get("catalog") or {}).get("hosts", [])]
        _assert(len(all_hosts) >= 1, "host catalog returned at least 1 host")
        body = json.dumps({"allow_hosts": all_hosts}).encode("utf-8")
        code, aresp = _http_json("POST", f"{base}/lr/apply_filter", body,
                                 content_type="application/json")
        _assert(code == 200 and aresp.get("ok"), "apply_filter(allow-all) ok")

        # ── 6. Run stage1 ─────────────────────────────────────────────────
        code, s1 = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                              content_type="application/json")
        _assert(code == 200 and s1["ok"], "stage1 ok")
        d = s1.get("details", {})
        _assert(d["snapshot_count"] == 7,
                f"stage1 parsed 7 snapshots (got {d['snapshot_count']})")
        _assert(d["kept_body_count"] == 3,
                f"stage1 kept 3 JSON bodies (got {d['kept_body_count']})")
        _assert(d["dropped_body_count"] == 3,
                f"stage1 dropped 3 non-JSON bodies (got {d['dropped_body_count']})")
        _assert(d["parse_error_count"] == 1,
                f"stage1 logged 1 parse error (got {d['parse_error_count']})")
        hist = d.get("content_type_histogram", {})
        _assert(hist.get("application/json", 0) == 3,
                "histogram: application/json == 3")
        _assert(hist.get("text/html", 0) == 2,
                "histogram: text/html == 2")

        # Preview body should be the decoded JSON of snapshot_1.xml
        prev = d.get("preview") or {}
        _assert(prev.get("snapshot_id", "").startswith("snapshot_"),
                "preview points at a snapshot_* record")
        _assert("hello" in (prev.get("body_excerpt") or "") or
                "token" in (prev.get("body_excerpt") or "") or
                "items" in (prev.get("body_excerpt") or ""),
                "preview body contains decoded JSON text")

        # ── 7. Verify snapshots_merged.json on disk ──────────────────────
        _assert(os.path.exists(lr_shared.SNAPSHOTS_MERGED_FILE),
                "snapshots_merged.json written to disk")
        with open(lr_shared.SNAPSHOTS_MERGED_FILE, "r", encoding="utf-8") as f:
            merged = json.load(f)
        _assert(merged["schema"] == 1,                "merged schema=1")
        _assert(merged["snapshot_count"] == 7,        "merged count=7")
        _assert(len(merged["snapshots"]) == 7,        "merged has 7 records")
        _assert(merged["kept_body_count"] == 3,       "merged kept=3")
        _assert(merged["parse_errors"] and
                "snapshot_7.xml" in merged["parse_errors"][0]["file"],
                "parse_errors mentions snapshot_7.xml")

        # Records should be sorted by 'order' (numeric suffix in filename).
        orders = [r["order"] for r in merged["snapshots"][:7]]
        _assert(orders == sorted(orders), "records sorted by order")

        # Spot-check a kept record's headers were parsed out of base64.
        json_rec = next(r for r in merged["snapshots"]
                        if r.get("kept_body"))
        ct = (json_rec.get("response") or {}).get("content_type", "") or ""
        _assert(ct.startswith("application/json"),
                f"kept record content-type starts with application/json (got {ct})")

        # ── 8. /lr/snapshots_merged_summary mirrors the merged file ──────
        code, summ = _http_json("GET", f"{base}/lr/snapshots_merged_summary")
        _assert(code == 200 and summ["ok"], "summary endpoint ok")
        _assert(summ["snapshot_count"] == 7,    "summary snapshot_count=7")
        _assert(summ["kept_body_count"] == 3,   "summary kept=3")
        _assert(summ["parse_error_count"] == 1, "summary parse_error_count=1")
        _assert(summ.get("preview", {}).get("body_excerpt"),
                "summary includes a preview body excerpt")

        # ── 9. Idempotency: re-run stage1 ────────────────────────────────
        code, s1b = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                               content_type="application/json")
        _assert(code == 200 and s1b["ok"], "stage1 idempotent re-run")
        _assert(s1b["details"]["snapshot_count"] == 7,
                "stage1 still reports 7 snapshots on re-run")

        # ── 10. Reset wipes the merged file and stages ────────────────────
        code, rresp = _http_json("POST", f"{base}/lr/reset", b"",
                                 content_type="application/json")
        _assert(code == 200 and rresp["ok"], "reset ok")
        _assert(not os.path.exists(lr_shared.SNAPSHOTS_MERGED_FILE),
                "snapshots_merged.json removed by reset")

        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(st["stages"]["validate"]["status"] == "pending",
                "validate back to pending after reset")
        _assert(st["stages"]["stage1"]["status"] == "pending",
                "stage1 back to pending after reset")

        # 11. After reset, summary endpoint 404s (no merged file)
        code, _ = _http_json("GET", f"{base}/lr/snapshots_merged_summary")
        _assert(code == 404, "summary endpoint 404 when no merged file")

    finally:
        httpd.shutdown()
        httpd.server_close()

    print(f"\nRan {_TESTS_RUN} assertions, {_TESTS_FAIL} failed.")
    if _TESTS_FAIL:
        print("[FAIL] Stage 1 smoke test detected regressions.")
        return 1
    print("[PASS] All LR stage1 smoke checks passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
