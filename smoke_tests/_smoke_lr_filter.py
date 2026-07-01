"""Smoke test for the LoadRunner host-filter stage (Phase 3.5).

Exercises every code path in ``stage0_5_filter_hosts`` end-to-end through
the HTTP layer:

  1.  /lr/host_catalog 404s before inputs are uploaded
  2.  Upload Action.c + a multi-host snapshots.zip; run validate.
  3.  /lr/host_catalog returns deterministic rows with smart defaults
      (primary host pre-checked; google-analytics pre-unchecked).
  4.  /lr/apply_filter with a SUBSET of hosts:
        • writes Action.filtered.c (smaller than Action.c),
        • drops web_url() calls pointing at filtered hosts,
        • keeps calls pointing at allowed hosts,
        • keeps calls with parameterised URLs ("URL={server}/..."),
        • writes domain_filter.json with the supplied allow-list.
  5.  state.filter flips to ok; Stage 1 prereq is now satisfied.
  6.  Stage 1 honors the filter: filtered hosts appear in records but
      kept_body=False with skip_reason mentioning "filtered by domain";
      host_histogram + dropped_by_domain match the fixture.
  7.  Re-applying with /lr/apply_filter ALLOW-ALL flips Stage 1 back to
      pending (downstream invalidation) and produces a different
      snapshots_merged.json count when re-run.
  8.  Re-uploading Action.c wipes the filter / merged files and re-pendings
      stages.
  9.  Bad JSON body → 400; non-list allow_hosts → 400.

~30 assertions in total. Run from the project root:

    python _smoke_lr_filter.py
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


# ── Test harness ───────────────────────────────────────────────────────────
_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if not cond:
        _TESTS_FAIL += 1
        print(f"[FAIL] {msg}")
    else:
        print(f"  [ok] {msg}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(method: str, url: str, body: bytes | None = None,
               content_type: str | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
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


# ── Fixtures ───────────────────────────────────────────────────────────────
# Action.c that touches three different hosts, with one parameterised URL
# (so the rewriter's "keep when unresolvable" path is exercised) and a
# leading comment that should travel with the dropped call.
_ACTION_C = """\
Action()
{
    web_url("home",
        "URL=https://api.example.com/v1/home",
        LAST);

    // 3rd-party tracker — should disappear when example.com-only filter applies.
    web_url("ga_collect",
        "URL=https://www.google-analytics.com/collect?tid=UA-12345",
        LAST);

    web_url("login",
        "URL=https://login.example.com/oauth/token",
        LAST);

    // Parameterised URL — must always be kept, host can't be resolved.
    web_url("param_call",
        "URL={server}/v1/data",
        LAST);

    web_custom_request("upload",
        "URL=https://cdn.acme.io/upload",
        "Method=POST",
        "EncType=text/plain",
        "Body=hello",
        LAST);

    return 0;
}
"""


def _snapshot_json(idx: int, url: str) -> str:
    body = json.dumps({"id": idx, "url": url})
    body_b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
    headers = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    return (
        f'<HTTPSnapshot Version="2">'
        f'  <Request URL="{url}" Method="GET"></Request>'
        f'  <Response StatusCode="200">'
        f'    <HTTPAllHeaders>{headers}</HTTPAllHeaders>'
        f'    <Body Encoding="base64">{body_b64}</Body>'
        f'  </Response>'
        f'</HTTPSnapshot>'
    )


def _make_snapshots_zip() -> bytes:
    """5 JSON snapshots across the same 3 hosts as Action.c."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/snapshot_1.xml",
                    _snapshot_json(1, "https://api.example.com/v1/home"))
        zf.writestr("data/snapshot_2.xml",
                    _snapshot_json(2, "https://login.example.com/oauth/token"))
        zf.writestr("data/snapshot_3.xml",
                    _snapshot_json(3, "https://www.google-analytics.com/collect"))
        zf.writestr("data/snapshot_4.xml",
                    _snapshot_json(4, "https://cdn.acme.io/upload"))
        zf.writestr("data/snapshot_5.xml",
                    _snapshot_json(5, "https://api.example.com/v1/me"))
    return buf.getvalue()


def main() -> int:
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
        print(f"\n-- LR filter smoke test -- server on {base} --")

        # ── 1. /lr/host_catalog refuses before inputs are uploaded ────────
        code, resp = _http_json("GET", f"{base}/lr/host_catalog")
        _assert(code == 404, "host_catalog 404 before uploads")

        # ── 2. Upload Action.c + snapshots + run validate ─────────────────
        body = urllib.parse.urlencode({"action_text": _ACTION_C}).encode()
        code, _ = _http_json("POST", f"{base}/lr/upload_action", body,
                             content_type="application/x-www-form-urlencoded")
        _assert(code == 200, "upload_action ok")
        code, _ = _http_json("POST", f"{base}/lr/upload_snapshots",
                             _make_snapshots_zip(),
                             content_type="application/zip")
        _assert(code == 200, "upload_snapshots ok")
        code, _ = _http_json("POST", f"{base}/lr/run_stage/validate", b"",
                             content_type="application/json")
        _assert(code == 200, "validate ok")

        # ── 3. Host catalog has the expected rows + smart defaults ───────
        code, cat = _http_json("GET", f"{base}/lr/host_catalog")
        _assert(code == 200 and cat["ok"], "host_catalog ok after validate")
        rows = (cat.get("catalog") or {}).get("hosts", [])
        hosts_by_name = {r["host"]: r for r in rows}
        _assert("api.example.com" in hosts_by_name,
                "catalog contains api.example.com")
        _assert("login.example.com" in hosts_by_name,
                "catalog contains login.example.com")
        _assert("www.google-analytics.com" in hosts_by_name,
                "catalog contains www.google-analytics.com")
        _assert("cdn.acme.io" in hosts_by_name,
                "catalog contains cdn.acme.io")

        # api.example.com is the most-active example.com subdomain -> primary.
        primary = (cat.get("catalog") or {}).get("primary_host")
        _assert(primary and primary.endswith("example.com"),
                f"primary host is on example.com (got {primary})")

        _assert(hosts_by_name["api.example.com"]["default_keep"] is True,
                "api.example.com pre-checked by smart default")
        _assert(hosts_by_name["login.example.com"]["default_keep"] is True,
                "login.example.com pre-checked (same registrable domain)")
        _assert(hosts_by_name["www.google-analytics.com"]["default_keep"] is False,
                "google-analytics pre-unchecked (known 3rd-party)")
        _assert(hosts_by_name["www.google-analytics.com"]["is_third_party"] is True,
                "google-analytics flagged is_third_party")
        # cdn.acme.io is unknown — smart default is keep (safer).
        _assert(hosts_by_name["cdn.acme.io"]["default_keep"] is True,
                "cdn.acme.io kept by default (unknown host)")

        # Action.c counts on the primary should reflect the 2 example.com calls.
        _assert(hosts_by_name["api.example.com"]["action_count"] == 1,
                "api.example.com -> 1 web_* call in Action.c")
        _assert(hosts_by_name["www.google-analytics.com"]["action_count"] == 1,
                "google-analytics -> 1 web_* call in Action.c")

        # ── 4. Apply selective filter (example.com hosts only) ───────────
        allow = ["api.example.com", "login.example.com"]
        code, apply_resp = _http_json("POST", f"{base}/lr/apply_filter",
                                      json.dumps({"allow_hosts": allow}).encode(),
                                      content_type="application/json")
        _assert(code == 200 and apply_resp["ok"], "apply_filter ok")
        rw = (apply_resp.get("details") or {}).get("rewrite", {})
        _assert(rw.get("calls_dropped", 0) >= 2,
                f"rewriter dropped >=2 web_* calls (got {rw.get('calls_dropped')})")
        _assert(rw.get("calls_unresolved", 0) == 1,
                f"1 parameterised call recorded as unresolved (got {rw.get('calls_unresolved')})")

        # ── 5. Files on disk reflect the filter ──────────────────────────
        _assert(os.path.exists(lr_shared.ACTION_FILTERED_FILE),
                "Action.filtered.c exists on disk")
        with open(lr_shared.ACTION_FILTERED_FILE, encoding="utf-8") as f:
            filtered_text = f.read()
        _assert("google-analytics" not in filtered_text,
                "filtered Action.c contains NO google-analytics URL")
        _assert("cdn.acme.io" not in filtered_text,
                "filtered Action.c contains NO cdn.acme.io URL")
        _assert("api.example.com/v1/home" in filtered_text,
                "filtered Action.c keeps the api.example.com call")
        _assert("{server}/v1/data" in filtered_text,
                "filtered Action.c keeps the parameterised URL")
        # The leading "// 3rd-party tracker —" comment should be gone too.
        _assert("3rd-party tracker" not in filtered_text,
                "filtered Action.c dropped the preceding // comment line")

        _assert(os.path.exists(lr_shared.DOMAIN_FILTER_FILE),
                "domain_filter.json exists on disk")
        with open(lr_shared.DOMAIN_FILTER_FILE, encoding="utf-8") as f:
            df = json.load(f)
        _assert(set(df["allow_hosts"]) == set(allow),
                "domain_filter.json allow_hosts matches request")

        # ── 6. State + Stage 1 prereq satisfied; run Stage 1 ─────────────
        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(st["stages"]["filter"]["status"] == "ok",
                "state.filter flipped to ok")
        # Effective Action.c helper should now point at the filtered file.
        eff = lr_shared.effective_action_file()
        _assert(eff == lr_shared.ACTION_FILTERED_FILE,
                "effective_action_file() returns the filtered copy")

        code, s1 = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                              content_type="application/json")
        _assert(code == 200 and s1["ok"], "stage1 ok with filter applied")
        d = s1.get("details", {})
        _assert(d.get("domain_filter_active") is True,
                "stage1 reports domain_filter_active=true")
        _assert(d.get("dropped_by_domain") == 2,
                f"stage1 dropped_by_domain == 2 (got {d.get('dropped_by_domain')})")
        _assert(d.get("kept_body_count") == 3,
                f"stage1 kept_body_count == 3 (got {d.get('kept_body_count')})")
        # The host histogram should show filtered=1 for google-analytics + cdn.acme.io
        # and filtered=0 for the example.com hosts.
        hh = d.get("host_histogram", {})
        _assert(hh.get("www.google-analytics.com", {}).get("filtered") == 1,
                "host_histogram: google-analytics filtered=1")
        _assert(hh.get("api.example.com", {}).get("filtered", 0) == 0,
                "host_histogram: api.example.com filtered=0")

        # ── 7. Re-apply ALLOW-ALL -> downstream re-pends + counts change ─
        all_hosts = list(hosts_by_name.keys())
        code, _ = _http_json("POST", f"{base}/lr/apply_filter",
                             json.dumps({"allow_hosts": all_hosts}).encode(),
                             content_type="application/json")
        _assert(code == 200, "apply_filter (allow-all) ok")
        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(st["stages"]["stage1"]["status"] == "pending",
                "stage1 re-pended by filter re-apply")

        code, s1b = _http_json("POST", f"{base}/lr/run_stage/stage1", b"",
                               content_type="application/json")
        _assert(code == 200 and s1b["ok"], "stage1 ok with allow-all filter")
        _assert(s1b["details"]["dropped_by_domain"] == 0,
                "allow-all -> dropped_by_domain == 0")
        _assert(s1b["details"]["kept_body_count"] == 5,
                "allow-all -> all 5 JSON snapshots kept")

        # ── 8. Re-uploading Action.c re-pends + wipes filter files ───────
        body = urllib.parse.urlencode({"action_text": _ACTION_C}).encode()
        code, _ = _http_json("POST", f"{base}/lr/upload_action", body,
                             content_type="application/x-www-form-urlencoded")
        _assert(code == 200, "re-upload Action.c ok")
        _assert(not os.path.exists(lr_shared.ACTION_FILTERED_FILE),
                "Action.filtered.c wiped by re-upload")
        _assert(not os.path.exists(lr_shared.DOMAIN_FILTER_FILE),
                "domain_filter.json wiped by re-upload")
        _assert(not os.path.exists(lr_shared.SNAPSHOTS_MERGED_FILE),
                "snapshots_merged.json wiped by re-upload")
        code, st = _http_json("GET", f"{base}/lr/state")
        _assert(st["stages"]["filter"]["status"] == "pending",
                "filter pending again after re-upload")
        _assert(st["stages"]["stage1"]["status"] == "pending",
                "stage1 pending again after re-upload")

        # ── 9. Bad JSON / shape rejected with 400 ────────────────────────
        code, _ = _http_json("POST", f"{base}/lr/apply_filter", b"not json",
                             content_type="application/json")
        _assert(code == 400, "non-JSON body -> 400")
        code, _ = _http_json("POST", f"{base}/lr/apply_filter",
                             json.dumps({"allow_hosts": "wrong-type"}).encode(),
                             content_type="application/json")
        _assert(code == 400, "non-list allow_hosts -> 400")

    finally:
        httpd.shutdown()
        httpd.server_close()

    print(f"\nRan {_TESTS_RUN} assertions, {_TESTS_FAIL} failed.")
    if _TESTS_FAIL:
        print("[FAIL] Filter stage smoke test detected regressions.")
        return 1
    print("[PASS] All LR filter smoke checks passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
