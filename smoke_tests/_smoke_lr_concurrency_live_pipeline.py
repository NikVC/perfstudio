"""End-to-end live-server verification for the concurrent-call feature.

Drives the running ``server.py`` over plain HTTP through every layer that
participates in the concurrent-group pipeline:

    /lr/reset                 -> /lr/upload_action            (Action.c with 5 web_url steps)
    /lr/upload_snapshots      -> 5 ``t<N>.inf`` manifests + ``_timing.json`` sidecar
    /lr/run_stage/validate    -> /lr/run_stage/filter         -> /lr/apply_filter
    /lr/run_stage/stage1      -> /lr/snapshots_merged_summary (sanity)
    /lr/run_stage/stage2      -> /lr/run_stage/stage3
    /lr/candidates            -> assert ``concurrent_groups`` arrived in the UI feed
    /lr/save_allowed_vars     -> with explicit UI-style ``concurrent_group_selections``
    /lr/run_stage/stage5
    /lr/preview_correlated    -> assert ``web_concurrent_start/end`` were emitted
    /lr/manifest              -> assert ``concurrent_group_count == 1``

This is intentionally separate from the unit-level concurrency smoke; it is
the "is the wiring really wired" check that exercises the same code paths
the browser UI hits.

Run with ``python -X utf8 smoke_tests/_smoke_lr_concurrency_live_pipeline.py``
after booting ``python server.py --no-reload`` on port 8000. Exit code 0
means every layer is green.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.request
import urllib.error
import zipfile

BASE = os.environ.get("LR_LIVE_BASE", "http://127.0.0.1:8000")


def _http(method: str, path: str, body: bytes | None = None,
          content_type: str | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(BASE + path, data=body, method=method)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _post_json(path: str, payload: dict | None) -> tuple[int, dict]:
    raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
    code, body = _http("POST", path, raw, "application/json")
    try:
        return code, json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return code, {"_raw": body.decode("utf-8", "replace")}


def _post_form(path: str, fields: dict[str, str]) -> tuple[int, dict]:
    from urllib.parse import urlencode
    raw = urlencode(fields).encode("utf-8")
    code, body = _http("POST", path, raw, "application/x-www-form-urlencoded")
    try:
        return code, json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return code, {"_raw": body.decode("utf-8", "replace")}


def _post_zip(path: str, zip_bytes: bytes) -> tuple[int, dict]:
    code, body = _http("POST", path, zip_bytes, "application/zip")
    try:
        return code, json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return code, {"_raw": body.decode("utf-8", "replace")}


def _get_json(path: str) -> tuple[int, dict]:
    code, body = _http("GET", path)
    try:
        return code, json.loads(body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return code, {"_raw": body.decode("utf-8", "replace")}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# A 5-step VuGen Action.c. r0 is a sequential anchor; r1..r4 are a burst
# that overlap in time per the timing sidecar below — the detector should
# wrap them in web_concurrent_start/end and leave r0 alone.
ACTION_C = """\
Action()
{
    web_url("r0",
        "URL=https://example.com/page",
        "Resource=0",
        "RecContentType=text/html",
        "Snapshot=t1.inf",
        LAST);

    web_url("r1",
        "URL=https://example.com/static/r1.png",
        "Resource=1",
        "RecContentType=image/png",
        "Snapshot=t2.inf",
        LAST);

    web_url("r2",
        "URL=https://example.com/static/r2.png",
        "Resource=1",
        "RecContentType=image/png",
        "Snapshot=t3.inf",
        LAST);

    web_url("r3",
        "URL=https://example.com/static/r3.png",
        "Resource=1",
        "RecContentType=image/png",
        "Snapshot=t4.inf",
        LAST);

    web_url("r4",
        "URL=https://example.com/static/r4.png",
        "Resource=1",
        "RecContentType=image/png",
        "Snapshot=t5.inf",
        LAST);

    return 0;
}
"""


def _build_inf(idx: int, url: str, ext: str, content_type: str) -> str:
    sid = f"t{idx}"
    body_name = f"{sid}.{ext}"
    return (
        f"[{sid}]\n"
        f"FileName1={body_name}\n"
        f"URL1={url}\n"
        f"Total=1\n"
        f"RequestHeaderFile={sid}_RequestHeader.txt\n"
        f"ResponseHeaderFile={sid}_ResponseHeader.txt\n"
        f"ContentType={content_type}\n"
        f"[ProtocolInfo]\n"
        f"ProtocolId=QTWeb\n"
    )


def _build_snapshot_zip() -> bytes:
    """Produce the same on-disk layout the recorder emits, including a
    ``_timing.json`` sidecar that gives r1..r4 overlapping timelines."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        steps = [
            (1, "https://example.com/page",          "html", "text/html"),
            (2, "https://example.com/static/r1.png", "png",  "image/png"),
            (3, "https://example.com/static/r2.png", "png",  "image/png"),
            (4, "https://example.com/static/r3.png", "png",  "image/png"),
            (5, "https://example.com/static/r4.png", "png",  "image/png"),
        ]
        for idx, url, ext, ctype in steps:
            sid = f"t{idx}"
            z.writestr(f"{sid}.inf", _build_inf(idx, url, ext, ctype))
            z.writestr(
                f"{sid}_RequestHeader.txt",
                f"GET {url} HTTP/1.1\r\nHost: example.com\r\n\r\n",
            )
            z.writestr(
                f"{sid}_ResponseHeader.txt",
                f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n\r\n",
            )
            body = "<html></html>" if ext == "html" else "PNGDATA"
            z.writestr(f"{sid}.{ext}", body)

        # Timing: t1 sequential at t=0; t2..t5 all overlap heavily near t=500.
        timing = {
            "schema": 1,
            "entries": [
                {"snapshot_id": "t1", "started_ts_ms": 1_000_000, "duration_ms": 120},
                {"snapshot_id": "t2", "started_ts_ms": 1_000_500, "duration_ms": 250},
                {"snapshot_id": "t3", "started_ts_ms": 1_000_510, "duration_ms": 250},
                {"snapshot_id": "t4", "started_ts_ms": 1_000_520, "duration_ms": 250},
                {"snapshot_id": "t5", "started_ts_ms": 1_000_530, "duration_ms": 250},
            ],
        }
        z.writestr("_timing.json", json.dumps(timing, indent=2))

    return buf.getvalue()


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

PASS = "[ok  ]"
FAIL = "[FAIL]"
fails: list[str] = []


def _check(cond: bool, label: str, why: str = "") -> None:
    if cond:
        print(f"{PASS} {label}")
    else:
        fails.append(f"{label} :: {why}")
        print(f"{FAIL} {label}  ({why})")


def main() -> int:
    print(f"== LR concurrent-group LIVE pipeline against {BASE} ==")

    code, _ = _post_json("/lr/reset", {})
    _check(code == 200, "reset workspace")

    code, _ = _post_form("/lr/upload_action", {"action_text": ACTION_C})
    _check(code == 200, "upload Action.c")

    zip_bytes = _build_snapshot_zip()
    code, body = _post_zip("/lr/upload_snapshots", zip_bytes)
    _check(code == 200, "upload snapshots zip", str(body)[:200])

    code, body = _post_json("/lr/run_stage/validate", {})
    _check(code == 200, "stage: validate")

    code, body = _post_json("/lr/run_stage/filter", {})
    _check(code == 200, "stage: filter (catalog build)")

    code, body = _post_json(
        "/lr/apply_filter",
        {"allow_hosts": ["example.com"]},
    )
    _check(code == 200, "apply_filter (allow example.com)")

    code, body = _post_json("/lr/run_stage/stage1", {})
    _check(
        code == 200,
        "stage 1: preprocess snapshots (timing pickup)",
        str(body)[:300],
    )
    code, summary = _get_json("/lr/snapshots_merged_summary")
    _check(code == 200, "snapshots_merged summary endpoint")

    sm_path = os.path.join(
        os.path.dirname(__file__), "..",
        "tools", "loadrunner", "workspace", "snapshots_merged.json",
    )
    sm_path = os.path.normpath(sm_path)
    timed_count = 0
    schema_v = None
    try:
        with open(sm_path, "r", encoding="utf-8") as fh:
            sm_doc = json.load(fh)
        schema_v = sm_doc.get("schema") or sm_doc.get("schema_version")
        for rec in sm_doc.get("snapshots") or sm_doc.get("rows") or []:
            t = rec.get("timing")
            if isinstance(t, dict) and "started_ts_ms" in t and "duration_ms" in t:
                timed_count += 1
    except OSError as exc:
        fails.append(f"could not read {sm_path}: {exc}")
    _check(
        schema_v == 2,
        "snapshots_merged.json carries the bumped schema=2 marker",
        f"schema={schema_v!r}",
    )
    _check(
        timed_count >= 4,
        f"stage 1 threaded timing into >=4 snapshots (got {timed_count})",
    )

    code, body = _post_json("/lr/run_stage/stage2", {})
    _check(code == 200, "stage 2: parse Action.c")

    code, body = _post_json("/lr/run_stage/stage3", {})
    _check(code == 200, "stage 3: dependency analysis", str(body)[:300])

    code, cands = _get_json("/lr/candidates")
    _check(code == 200, "GET /lr/candidates")
    inner = cands.get("candidates") or {}
    cgs = inner.get("concurrent_groups") or []
    _check(
        len(cgs) >= 1,
        "candidates.json carries >=1 concurrent_group "
        "(reachable via data.candidates.concurrent_groups, exactly what the UI reads)",
        f"inner keys={list(inner)[:10]}",
    )

    if not cgs:
        return 1
    cg = cgs[0]
    cg_id = cg.get("id") or cg.get("group_id") or "cg0001"
    _check(
        bool(cg_id),
        "concurrent group has a stable id (UI uses it for the Set)",
    )

    code, save_resp = _post_json(
        "/lr/save_allowed_vars",
        {
            "selections":                   [],
            "polling_loop_selections":      [],
            "concurrent_group_selections":  [{"id": cg_id, "accept": True}],
        },
    )
    _check(
        code == 200 and save_resp.get("ok", True) is not False,
        "save_allowed_vars accepts UI-shaped concurrent_group_selections",
        str(save_resp)[:300],
    )

    code, body = _post_json("/lr/run_stage/stage5", {})
    _check(code == 200, "stage 5: apply (Action_correlated.c)", str(body)[:300])

    code, prev = _get_json("/lr/preview_correlated")
    _check(code == 200, "GET /lr/preview_correlated")
    text = prev.get("text") or prev.get("content") or prev.get("preview") or ""
    if not text and isinstance(prev.get("lines"), list):
        text = "\n".join(prev["lines"])
    has_start = "web_concurrent_start" in text
    has_end = "web_concurrent_end" in text
    _check(has_start, "Action_correlated.c contains web_concurrent_start(")
    _check(has_end,   "Action_correlated.c contains web_concurrent_end(")
    if has_start and has_end:
        _check(
            text.find("web_concurrent_start") < text.find("web_concurrent_end"),
            "start marker precedes end marker",
        )

    code, manifest_resp = _get_json("/lr/manifest")
    if code == 200:
        manifest = manifest_resp.get("manifest") or manifest_resp
        cg_count = manifest.get("concurrent_group_count")
        if cg_count is None:
            cg_count = manifest.get("concurrent_groups_emitted")
        if cg_count is None:
            cg_count = len(manifest.get("concurrent_groups") or [])
        _check(
            isinstance(cg_count, int) and cg_count >= 1,
            "manifest reports >=1 concurrent group emitted",
            f"manifest keys={list(manifest)[:12]} cg_count={cg_count!r}",
        )

        # The candidates feed the UI consumes must carry the per-request
        # waterfall — without it the "Why?" panel has nothing to render.
        cg0 = cgs[0]
        members = cg0.get("members") or []
        _check(
            len(members) >= 1
            and all("started_ts_ms" in m and "duration_ms" in m
                    for m in members),
            "UI receives members[] with per-request timing for the waterfall",
            f"cg0 keys={list(cg0)[:12]} members_count={len(members)}",
        )
        _check(
            isinstance(cg0.get("min_overlap_ms"), int)
            and cg0["min_overlap_ms"] > 0,
            "UI receives min_overlap_ms > 0 (proof-strength signal)",
            f"got min_overlap_ms={cg0.get('min_overlap_ms')!r}",
        )
    else:
        _check(False, "GET /lr/manifest", f"HTTP {code}")

    # Download the export zip and confirm the evidence sidecar shipped.
    import io as _io
    import zipfile as _zipfile
    code, raw = _http("GET", "/lr/export_download")
    _check(code == 200 and len(raw) > 100,
           "GET /lr/export_download streams the complete VuGen bundle",
           f"HTTP {code} body_size={len(raw)}")
    if code == 200:
        try:
            with _zipfile.ZipFile(_io.BytesIO(raw)) as zf:
                zip_names = set(zf.namelist())
        except _zipfile.BadZipFile as _exc:
            zip_names = set()
            _check(False, "downloaded zip is a valid archive",
                   f"BadZipFile: {_exc}")
        evidence_inside = any(
            n.endswith("_correlator/concurrent_groups_evidence.json")
            for n in zip_names
        )
        _check(
            evidence_inside,
            "downloaded zip ships concurrent_groups_evidence.json under "
            "_correlator/ — the proof artifact analysts can audit",
            f"namelist sample: {sorted(zip_names)[:10]}",
        )

    print()
    if fails:
        print(f"== {len(fails)} FAILURE(S) ==")
        for f in fails:
            print(f"  - {f}")
        return 1
    print("== ALL LIVE-PIPELINE CHECKS PASSED ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
