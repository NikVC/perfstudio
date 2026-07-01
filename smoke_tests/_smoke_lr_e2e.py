"""End-to-end smoke test for the LoadRunner pipeline.

Walks every stage upload → export against a realistic-but-tiny fixture
designed to exercise the bits that matter:

  • Snapshot=t<N>.inf linkage:  Action.c references snapshots by token; some
    referenced snapshots exist on disk (good path), some don't (orphan), and
    some on-disk snapshots are NOT referenced (excluded from merge).
  • Domain filter:              Action.c also touches a 3rd-party host whose
    snapshot is on disk but gets dropped by the host filter.
  • Correlation:                snapshot_1 produces a JSON ``token`` that
    snapshot_2 consumes inside its request body — Stage 3 should find this
    as a high-confidence candidate.
  • Existing parameter:         Action.c uses ``{server}`` so the rewriter
    has the "URL unresolvable → keep" path to honour.
  • Export:                     Stage 5 must produce the zip + diff + manifest
    with the right inserted save-call and the literal replaced by ``{name}``
    in the consumer's body.

~45 assertions in total. Run from the project root:

    python _smoke_lr_e2e.py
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


def _http(method: str, url: str, body: bytes | None = None,
          content_type: str | None = None, raw_bytes: bool = False
          ) -> tuple[int, dict | bytes, dict]:
    """Return (status, payload, headers). ``payload`` is parsed JSON unless
    ``raw_bytes`` is True (used for the export download)."""
    req = urllib.request.Request(url, data=body, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
            hdrs = dict(resp.getheaders())
            if raw_bytes:
                return resp.status, data, hdrs
            return resp.status, json.loads(data.decode("utf-8")), hdrs
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        finally:
            try:
                e.close()
            except Exception:
                pass
        hdrs = dict(e.headers.items()) if hasattr(e, "headers") else {}
        if raw_bytes:
            return e.code, raw, hdrs
        try:
            return e.code, json.loads(raw.decode("utf-8")), hdrs
        except Exception:
            return e.code, {"raw": raw.decode("utf-8", errors="replace")}, hdrs


# ── Fixtures ───────────────────────────────────────────────────────────────
# Action.c that:
#   • touches 3 hosts (api / login.example.com + google-analytics)
#   • references Snapshot=t1.inf .. t4.inf
#   • has a parameterised URL ({server}) the rewriter must keep
#   • the body of the 'submit' call carries the SAME token value that the
#     'login' response is recorded to return, so Stage 3 should correlate.
_ACTION_C = '''\
Action()
{
    web_add_auto_header("Accept-Language", "en-US,en;q=0.9");

    web_url("home",
        "URL=https://api.example.com/v1/home",
        "Snapshot=t1.inf",
        LAST);

    // login — returns the token in JSON.
    web_url("login",
        "URL=https://login.example.com/oauth/token",
        "Snapshot=t2.inf",
        LAST);

    web_custom_request("submit",
        "URL=https://api.example.com/v1/submit",
        "Method=POST",
        "EncType=application/json",
        "Body={\\"data\\":{\\"token\\":\\"AB12-CDEF-3456-XYZ9\\",\\"user\\":{\\"sessionId\\":\\"SID-AA11-BB22\\"}},\\"flag\\":\\"ok\\"}",
        "Snapshot=t3.inf",
        LAST);

    // 3rd-party tracker — filter must drop both this call and its snapshot.
    web_url("track",
        "URL=https://www.google-analytics.com/collect?tid=UA-12345",
        "Snapshot=t4.inf",
        LAST);

    // Parameterised URL — rewriter must KEEP this; host cannot be resolved.
    web_url("param_call",
        "URL={server}/v1/me",
        "Snapshot=t5.inf",
        LAST);

    // Two beacon calls hitting the SAME URL but with DIFFERENT snapshots.
    // The per-URL review screen must let the user drop ONE of these by
    // snap_token without nuking the other.
    web_url("beacon_a",
        "URL=https://api.example.com/v1/beacon",
        "Snapshot=t10.inf",
        LAST);

    web_url("beacon_b",
        "URL=https://api.example.com/v1/beacon",
        "Snapshot=t11.inf",
        LAST);

    return 0;
}
'''


def _snapshot_json(url: str, body: dict, status: int = 200,
                   extra_headers: dict | None = None) -> str:
    body_text = json.dumps(body)
    body_b64 = base64.b64encode(body_text.encode("utf-8")).decode("ascii")
    headers = "HTTP/1.1 %d OK\r\nContent-Type: application/json\r\n" % status
    for k, v in (extra_headers or {}).items():
        headers += f"{k}: {v}\r\n"
    return (
        f'<HTTPSnapshot Version="2">'
        f'  <Request URL="{url}" Method="GET"></Request>'
        f'  <Response StatusCode="{status}">'
        f'    <HTTPAllHeaders>{headers}</HTTPAllHeaders>'
        f'    <Body Encoding="base64">{body_b64}</Body>'
        f'  </Response>'
        f'</HTTPSnapshot>'
    )


def _make_snapshots_zip() -> bytes:
    """Snapshots:
       snapshot_1.xml — {message: 'hello'}                      (t1 home)
       snapshot_2.xml — {token, user.sessionId}                 (t2 login → produces nested values)
       snapshot_3.xml — {result, echo}                          (t3 submit response)
       snapshot_4.xml — google-analytics                        (t4, dropped by host filter)
       snapshot_9.xml — orphan, not referenced                  (dropped by reference filter)
       snapshot_10/11.xml — beacon responses                    (t10/t11 — same URL, different snap_token)
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data/snapshot_1.xml",
                    _snapshot_json("https://api.example.com/v1/home",
                                   {"message": "hello", "version": 1}))
        # login response: nested JSON with both top-level token AND a
        # deeply-nested sessionId. Stage 3 should find BOTH when they're
        # consumed by the submit request body.
        zf.writestr("data/snapshot_2.xml",
                    _snapshot_json("https://login.example.com/oauth/token",
                                   {"token": "AB12-CDEF-3456-XYZ9",
                                    "user": {"id": 42,
                                             "sessionId": "SID-AA11-BB22"},
                                    "ttl": 3600}))
        zf.writestr("data/snapshot_3.xml",
                    _snapshot_json("https://api.example.com/v1/submit",
                                   {"result": "ok", "echo": "AB12-CDEF-3456-XYZ9"}))
        zf.writestr("data/snapshot_4.xml",
                    _snapshot_json("https://www.google-analytics.com/collect",
                                   {"ga": "ack"}))
        zf.writestr("data/snapshot_9.xml",
                    _snapshot_json("https://api.example.com/v1/orphan",
                                   {"orphan": True}))
        zf.writestr("data/snapshot_10.xml",
                    _snapshot_json("https://api.example.com/v1/beacon",
                                   {"beacon": "ack-A"}))
        zf.writestr("data/snapshot_11.xml",
                    _snapshot_json("https://api.example.com/v1/beacon",
                                   {"beacon": "ack-B"}))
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
        print(f"\n-- LR e2e smoke -- server on {base} --")

        # ── 1. Uploads ────────────────────────────────────────────────────
        body = urllib.parse.urlencode({"action_text": _ACTION_C}).encode()
        code, _, _ = _http("POST", f"{base}/lr/upload_action", body,
                           "application/x-www-form-urlencoded")
        _assert(code == 200, "upload_action ok")
        code, _, _ = _http("POST", f"{base}/lr/upload_snapshots",
                           _make_snapshots_zip(), "application/zip")
        _assert(code == 200, "upload_snapshots ok")

        # ── 2. Validate ───────────────────────────────────────────────────
        code, resp, _ = _http("POST", f"{base}/lr/run_stage/validate", b"",
                              "application/json")
        _assert(code == 200 and resp["ok"], "validate ok")

        # ── 3. Filter: keep example.com hosts; drop google-analytics ──────
        code, cat, _ = _http("GET", f"{base}/lr/host_catalog")
        _assert(code == 200 and cat["ok"], "host_catalog ok")
        hosts = {h["host"]: h for h in (cat.get("catalog") or {}).get("hosts", [])}
        _assert("www.google-analytics.com" in hosts, "google-analytics in catalog")
        _assert(hosts["www.google-analytics.com"]["default_keep"] is False,
                "google-analytics pre-unchecked")

        allow = ["api.example.com", "login.example.com"]
        code, apply_resp, _ = _http("POST", f"{base}/lr/apply_filter",
                                    json.dumps({"allow_hosts": allow}).encode(),
                                    "application/json")
        _assert(code == 200 and apply_resp["ok"], "apply_filter (selective) ok")
        details = apply_resp.get("details") or {}
        ref = details.get("referenced_snapshots") or []
        # The kept calls reference t1, t2, t3, t5, t10, t11. snapshot_5
        # does NOT exist on disk → orphan. On-disk files are 1, 2, 3, 4,
        # 9, 10, 11 → ref'd & present = 1, 2, 3, 10, 11. snapshot_9 must
        # NOT be referenced.
        _assert("snapshot_1.xml" in ref, "snapshot_1.xml referenced by kept call")
        _assert("snapshot_2.xml" in ref, "snapshot_2.xml referenced by kept call")
        _assert("snapshot_3.xml" in ref, "snapshot_3.xml referenced by kept call")
        _assert("snapshot_10.xml" in ref, "snapshot_10.xml referenced (beacon_a)")
        _assert("snapshot_11.xml" in ref, "snapshot_11.xml referenced (beacon_b)")
        _assert("snapshot_4.xml" not in ref, "snapshot_4.xml NOT referenced (google-analytics dropped)")
        _assert("snapshot_9.xml" not in ref, "snapshot_9.xml NOT referenced by any kept call")
        _assert("5" in (details.get("orphan_refs") or []),
                "t5.inf reference reported as orphan (no on-disk match)")
        rewrite = details.get("rewrite") or {}
        _assert(rewrite["calls_dropped"] == 1, "rewriter dropped exactly 1 call (google-analytics)")
        _assert(rewrite["calls_unresolved"] == 1, "rewriter kept 1 parameterised call")

        # ── 3.5. URL-level review: list, drop by URL, drop by snap_token ──
        code, urls, _ = _http("GET", f"{base}/lr/filtered_urls")
        _assert(code == 200 and urls["ok"], "filtered_urls endpoint ok")
        rows = urls["details"]["rows"]
        # After host filter: home/login/submit/param_call/beacon_a/beacon_b
        # kept (6 rows). The google-analytics 'track' call was already
        # dropped by host filter so it is NOT in this list.
        _assert(len(rows) == 6,
                f"filtered_urls returns 6 kept calls (got {len(rows)})")
        track_in_rows = any("google-analytics" in (r["url"] or "") for r in rows)
        _assert(not track_in_rows,
                "google-analytics call is not in the per-URL review list")
        # Every row carries the new row_id / row_id_kind helpers the UI
        # uses to pick a drop axis without colliding on shared URLs.
        all_have_ids = all(r.get("row_id") for r in rows)
        _assert(all_have_ids, "every URL row carries a row_id")
        token_rows = [r for r in rows if r["row_id_kind"] == "token"]
        url_rows   = [r for r in rows if r["row_id_kind"] == "url"]
        # Every fixture call carries a Snapshot=t<N>.inf ref so all rows
        # use the token axis. The URL-axis path is still exercised by the
        # explicit `urls_to_drop` POST below (we deliberately don't add
        # the token to the block list — backend should match by URL).
        _assert(len(token_rows) == 6,
                f"6 rows have row_id_kind=token (got {len(token_rows)})")
        _assert(len(url_rows) == 0,
                f"0 rows have row_id_kind=url since every call has a snapshot ref (got {len(url_rows)})")

        # Drop just beacon_a (snap_token '10') — beacon_b ('11') must
        # survive even though both call the same URL literal.
        code, drop_resp, _ = _http("POST", f"{base}/lr/drop_urls",
                                   json.dumps({"snap_tokens_to_drop": ["10"]}).encode(),
                                   "application/json")
        _assert(code == 200 and drop_resp["ok"], "drop_urls by snap_token ok")
        code, urls15, _ = _http("GET", f"{base}/lr/filtered_urls")
        rows15 = urls15["details"]["rows"]
        beacons15 = [r for r in rows15 if r["snap_token"] in ("10", "11")]
        _assert(len(beacons15) == 1,
                f"after snap-token drop, exactly 1 beacon remains (got {len(beacons15)})")
        _assert(beacons15[0]["snap_token"] == "11",
                "beacon_b (t11) survives; beacon_a (t10) was dropped")

        # Drop the 'param_call' URL ({server}/v1/me) — exercises the
        # URL-axis path (the call has snap_token='5' but the UI would send
        # it via urls_to_drop because row_id_kind would be 'url' only when
        # there's no token; here we exercise the URL path directly to keep
        # backward-compat coverage).
        param_url = "{server}/v1/me"
        code, drop_resp2, _ = _http("POST", f"{base}/lr/drop_urls",
                                    json.dumps({"urls_to_drop": [param_url]}).encode(),
                                    "application/json")
        _assert(code == 200 and drop_resp2["ok"], "drop_urls by URL ok (additive)")
        code, urls2, _ = _http("GET", f"{base}/lr/filtered_urls")
        rows2 = urls2["details"]["rows"]
        _assert(not any(r["url"] == param_url for r in rows2),
                "param_call URL removed from filtered Action.c")
        _assert(len(rows2) == 4,
                f"after both drops, 4 calls remain (got {len(rows2)})")
        # /lr/state should still have filter ok (downstream invalidated).
        code, st, _ = _http("GET", f"{base}/lr/state")
        _assert((st.get("stages", {}).get("filter") or {}).get("status") == "ok",
                "filter still ok after both drops")
        # Empty body to drop_urls is rejected.
        code, bad, _ = _http("POST", f"{base}/lr/drop_urls", b"{}",
                              "application/json")
        _assert(code == 400 and not bad.get("ok"),
                "drop_urls with no axes returns 400")

        # Stage 1 prereqs (validate + filter) satisfied.
        # ── 4. Stage 1 honors reference filter ────────────────────────────
        # After drops in 3.5: kept calls = home/login/submit/beacon_b
        # (param_call dropped by URL, beacon_a dropped by snap-token).
        # Referenced snapshots = 1, 2, 3, 11. Snapshot 9, 10, 4 not
        # referenced; reference filter drops 9, 10 (4 was already domain
        # dropped).
        code, s1, _ = _http("POST", f"{base}/lr/run_stage/stage1", b"",
                            "application/json")
        _assert(code == 200 and s1["ok"], "stage1 ok")
        d1 = s1["details"]
        _assert(d1["reference_filter_active"] is True,
                "stage1 reports reference_filter_active")
        _assert(d1["dropped_by_reference"] >= 1,
                f"stage1 dropped_by_reference >=1 (got {d1['dropped_by_reference']})")
        _assert(d1["kept_body_count"] == 4,
                f"stage1 kept exactly 4 JSON bodies (got {d1['kept_body_count']})")

        # ── 5. Stage 2: parse Action.c (filtered copy) ────────────────────
        # After step 3.5: param_call dropped by URL, beacon_a dropped by
        # snap_token → 4 kept calls (home, login, submit, beacon_b).
        code, s2, _ = _http("POST", f"{base}/lr/run_stage/stage2", b"",
                            "application/json")
        _assert(code == 200 and s2["ok"], "stage2 ok")
        d2 = s2["details"]
        _assert(d2["request_count"] == 4,
                f"stage2 parsed 4 web_* calls after URL+token drops "
                f"(got {d2['request_count']})")
        _assert(d2["auto_header_count"] == 1,
                "stage2 captured 1 auto-header")
        # Check parsed_action.json contents — submit body must decode to
        # the NESTED JSON shape (data.token + data.user.sessionId).
        with open(lr_shared.PARSED_ACTION_FILE, "r", encoding="utf-8") as f:
            parsed = json.load(f)
        submit_recs = [r for r in parsed["requests"] if r["step_name"] == "submit"]
        _assert(len(submit_recs) == 1, "submit request found in parsed_action")
        submit = submit_recs[0]
        _assert(submit["method"] == "POST", "submit recorded as POST")
        _assert(submit["body_kind"] == "json", "submit body_kind == 'json'")
        _assert(isinstance(submit.get("body_json"), dict) and
                isinstance(submit["body_json"].get("data"), dict) and
                submit["body_json"]["data"].get("token") == "AB12-CDEF-3456-XYZ9",
                "submit body_json.data.token decoded (nested)")
        _assert(submit["body_json"]["data"]["user"].get("sessionId") == "SID-AA11-BB22",
                "submit body_json.data.user.sessionId decoded (deeply nested)")
        _assert(submit["snap_token"] == "3", "submit snap_token == 3")

        # ── 6. Stage 3: find dependencies ─────────────────────────────────
        code, s3, _ = _http("POST", f"{base}/lr/run_stage/stage3", b"",
                            "application/json")
        _assert(code == 200 and s3["ok"], "stage3 ok")
        d3 = s3["details"]
        # We expect TWO candidates: the top-level "token" and the nested
        # "sessionId" — both flow from snapshot_2 (login response) into
        # the submit body.
        _assert(d3["candidate_count"] >= 2,
                f"stage3 found >=2 candidates (got {d3['candidate_count']})")
        code, cands_resp, _ = _http("GET", f"{base}/lr/candidates")
        _assert(code == 200 and cands_resp["ok"], "candidates endpoint ok")
        cand_doc = cands_resp["candidates"]
        candidates = cand_doc["candidates"]
        _assert(isinstance(cand_doc.get("unmatched"), list),
                "candidates payload carries an unmatched list")
        _assert("unmatched_count" in cand_doc,
                "candidates payload carries unmatched_count")
        token_cand   = next((c for c in candidates if c["value"] == "AB12-CDEF-3456-XYZ9"), None)
        session_cand = next((c for c in candidates if c["value"] == "SID-AA11-BB22"), None)
        _assert(token_cand is not None,
                "top-level token literal surfaced as a candidate")
        _assert(session_cand is not None,
                "deeply-nested sessionId surfaced as a candidate (recursive JSON walker)")
        _assert(token_cand["source"]["snapshot_id"].startswith("snapshot_"),
                "token candidate's source is a snapshot record")
        _assert(token_cand["source"]["kind"] in ("json", "text"),
                f"token candidate kind is json/text (got {token_cand['source']['kind']})")
        _assert(token_cand["confidence"] >= 0.4,
                f"token candidate confidence >= 0.4 (got {token_cand['confidence']})")
        # The nested sessionId should have field='sessionId' (last
        # meaningful JSON key), not 'user' or numeric indices.
        _assert(session_cand["consumer"]["field"] == "sessionId",
                f"nested candidate field is 'sessionId' (got {session_cand['consumer']['field']})")

        # ── 7. Stage 4: save selection (single var: 'token') ──────────────
        body = json.dumps({
            "selections": [{
                "candidate_id": token_cand["id"],
                "name":         "token",
            }],
        }).encode()
        code, s4_save, _ = _http("POST", f"{base}/lr/save_allowed_vars", body,
                                 "application/json")
        _assert(code == 200 and s4_save["ok"], "save_allowed_vars ok")
        _assert(s4_save["details"]["var_count"] == 1, "1 var saved")

        # Stage 4 runner now validates the file.
        code, s4, _ = _http("POST", f"{base}/lr/run_stage/stage4", b"",
                            "application/json")
        _assert(code == 200 and s4["ok"], "stage4 validate ok")

        # ── 8. Stage 5: apply & export ────────────────────────────────────
        code, s5, _ = _http("POST", f"{base}/lr/run_stage/stage5", b"",
                            "application/json")
        _assert(code == 200 and s5["ok"], "stage5 ok")
        m = s5["details"]["manifest"]
        _assert(len(m["inserted"]) == 1, "stage5 inserted exactly 1 save call")
        _assert(m["inserted"][0]["name"] == "token", "inserted save name == 'token'")
        total_repl = sum(r["replacements"] for r in m["replacements"])
        _assert(total_repl >= 1, f"stage5 replaced >=1 literal (got {total_repl})")

        # On-disk artefacts
        _assert(os.path.exists(lr_shared.ACTION_CORRELATED_FILE),
                "Action_correlated.c exists")
        with open(lr_shared.ACTION_CORRELATED_FILE, encoding="utf-8") as f:
            corr_text = f.read()
        _assert("web_reg_save_param_json" in corr_text,
                "web_reg_save_param_json injected into correlated source")
        _assert("\"ParamName=token\"" in corr_text or '"ParamName=token"' in corr_text,
                "ParamName=token present in correlated source")
        _assert("{token}" in corr_text,
                "literal replaced with {token} in correlated source")
        _assert("AB12-CDEF-3456-XYZ9" not in corr_text,
                "raw token value removed from correlated source")

        _assert(os.path.exists(lr_shared.ACTION_DIFF_FILE),
                "action_changes.diff exists")
        _assert(os.path.exists(lr_shared.LR_MANIFEST_FILE),
                "loadrunner.manifest.json exists")
        _assert(os.path.exists(lr_shared.LR_EXPORT_ZIP),
                "loadrunner_export.zip exists")

        # ── 9. /lr/export_download streams the zip ────────────────────────
        code, blob, hdrs = _http("GET", f"{base}/lr/export_download",
                                 raw_bytes=True)
        _assert(code == 200, "export_download returns 200")
        _assert(blob[:2] == b"PK", "export_download body has zip magic (PK)")
        _assert("attachment" in (hdrs.get("Content-Disposition") or ""),
                "export_download has Content-Disposition attachment header")

        # Manifest endpoint
        code, mres, _ = _http("GET", f"{base}/lr/manifest")
        _assert(code == 200 and mres["ok"], "manifest endpoint ok")
        _assert(mres["manifest"]["var_count"] == 1, "manifest reports 1 var")

        # ── 10. allowed_vars round-trip ──────────────────────────────────
        code, av, _ = _http("GET", f"{base}/lr/allowed_vars")
        _assert(code == 200 and av["ok"], "allowed_vars endpoint ok")
        _assert(av["allowed_vars"]["var_count"] == 1, "allowed_vars has 1 entry")

    finally:
        httpd.shutdown()
        httpd.server_close()

    print(f"\nRan {_TESTS_RUN} assertions, {_TESTS_FAIL} failed.")
    if _TESTS_FAIL:
        print("[FAIL] E2E smoke test detected regressions.")
        return 1
    print("[PASS] All LR e2e smoke checks passed.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
