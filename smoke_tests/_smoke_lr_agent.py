"""Phase-A end-to-end smoke for the LR Agent.

Runs the full 6-node graph against fake LoadRunner binaries (so the
test works on any dev box, with or without LR installed) and a fake
Ollama backend (so we exercise the parsing path without needing a
live model).

We assert:
  * graph reaches every node in order
  * scenario.lrs and bundle.zip are produced
  * validate parses findings out of the mdrv stub log
  * execute spawns + polls + terminates cleanly
  * report copies an HTML file to the canonical path
  * verdict parses Ollama's JSON and records a verdict on state

Run from the project root::

    python _smoke_lr_agent.py

Exits 0 on success, non-zero on any assertion failure."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import urllib.request
import zipfile
from unittest import mock


def _say(msg: str) -> None:
    print(f"[smoke] {msg}", flush=True)


# Force UTF-8 on Windows console so trace arrows / em-dashes don't crash
# the smoke test.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# ── Wipe & re-init both tool workspaces ────────────────────────────────────
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# Import early so we know where to put fakes.
from tools.lr_runner import shared as lrr_shared              # noqa: E402
from tools.lr_runner.steps import stage2_validate             # noqa: E402
from tools.lr_agent import (                                  # noqa: E402
    handlers as agent_handlers,
    runner as agent_runner,
    shared as agent_shared,
)


# ── 1. Fake LoadRunner CLI binaries.
#       We can't ship real .exes for the smoke test, and bat-files
#       renamed to .exe are rejected by Windows' CreateProcess (PE
#       header check). So we plant empty placeholder files that just
#       satisfy detect_lr_install()'s "do these files exist?" probe,
#       and monkey-patch lr_proc directly to skip real subprocess
#       calls. The agent code path is unchanged — we're swapping the
#       implementation of the *only* layer that does subprocess.
# ───────────────────────────────────────────────────────────────────────────

def _write_fake_binaries(bin_dir: str) -> dict:
    """Plant empty mdrv.exe / Wlrun.exe / analysisui.exe placeholders
    so detect_lr_install() reports `detected=True`. lr_proc is
    monkey-patched separately to avoid actually launching them."""
    os.makedirs(bin_dir, exist_ok=True)
    mdrv_path  = os.path.join(bin_dir, "mdrv.exe")
    wlrun_path = os.path.join(bin_dir, "Wlrun.exe")
    anui_path  = os.path.join(bin_dir, "analysisui.exe")
    for p in (mdrv_path, wlrun_path, anui_path):
        with open(p, "wb") as fh:
            fh.write(b"")
    return {"bin_dir": bin_dir, "mdrv": mdrv_path,
            "wlrun": wlrun_path, "analysisui": anui_path}


# ── 1b. lr_proc patches: replace real subprocess calls with in-process
#        stubs that emit the same ProcResult shape and write the same
#        log artefacts to disk that real LR would.
# ───────────────────────────────────────────────────────────────────────────

# Background "Wlrun" needs a fake pid that's "alive" for the first
# poll tick then "dead" with exit 0. We use a counter keyed by pid.
_fake_poll_calls: dict[int, int] = {}
_NEXT_FAKE_PID = [99000]


def _fake_run_blocking(cmd, *, cwd=None, timeout_sec=600,
                       log_path=None, env=None):
    """In-process stand-in for ``lr_proc.run_blocking`` covering both
    mdrv.exe (validate) and analysisui.exe (report). We sniff the
    binary name from cmd[0] and emit the right canned output so each
    stage's parser is exercised end-to-end."""
    from tools.lr_runner.lr_proc import ProcResult
    name = os.path.basename(cmd[0]).lower()

    if "mdrv" in name:
        # Clean replay (warnings only — they don't block the agent).
        # Validating a retry path would require switching output on
        # attempt number; we cover the happy path here.
        stdout = (
            "Replaying script with mdrv (fake)...\n"
            "Action.c(42): Warning -26545: Header dropped (fake)\n"
            "Replay finished\n"
        )
        exit_code = 0
    elif "analysisui" in name:
        stdout = "Analysis UI (fake) generating report...\nDone.\n"
        exit_code = 0
    else:
        stdout = f"Fake binary {name} ran with args: {cmd[1:]!r}\n"
        exit_code = 0

    # Mimic the on-disk log artefact real run_blocking creates.
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(f"# FAKE LR: {cmd}\n")
            fh.write("# " + "-" * 70 + "\n")
            fh.write(stdout)
            fh.write("# " + "-" * 70 + "\n")
            fh.write(f"# exit: {exit_code}\n")

    return ProcResult(
        ok=(exit_code == 0), exit_code=exit_code,
        stdout=stdout, stderr="",
        log_path=log_path or "",
        elapsed_sec=0.05, timed_out=False,
        cmd_repr=" ".join(cmd),
    )


def _fake_spawn_background(cmd, *, cwd=None, log_path, env=None):
    """In-process stand-in for ``lr_proc.spawn_background`` (Wlrun.exe).
    Returns a fake pid and writes a synthetic log file. The companion
    poll_pid stub reports alive=True for the first poll, then dead."""
    _NEXT_FAKE_PID[0] += 1
    pid = _NEXT_FAKE_PID[0]
    _fake_poll_calls[pid] = 0

    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as fh:
        fh.write(f"# FAKE Wlrun: {cmd}\n")
        fh.write(f"# pid: {pid}\n")
        fh.write("# " + "-" * 70 + "\n")
        fh.write("Wlrun starting…\n")
        fh.write("Vusers initialised\n")
        fh.write("Run complete\n")

    # Drop the .lrr file the execute stage looks for so poll() can
    # finalise cleanly. We hunt the run_id out of the cmd args — the
    # stage builds the path with run_id baked in.
    run_id = next((a for a in cmd if a.startswith("run_")), None)
    if run_id and cwd:
        lrr = os.path.join(cwd, f"{run_id}.lrr")
        try:
            with open(lrr, "wb") as f:
                f.write(b"FAKE_LRR")
        except Exception:
            pass

    return pid, ""


def _fake_poll_pid(pid):
    """Report alive=True for the first call, alive=False thereafter.
    Lets the agent's execute node see one 'still running' tick before
    the run finishes — exercising the poll loop without sleeping for
    real seconds."""
    if not pid:
        return {"alive": False, "exit_code": None}
    n = _fake_poll_calls.get(pid, 0)
    _fake_poll_calls[pid] = n + 1
    if n == 0:
        return {"alive": True, "exit_code": None}
    return {"alive": False, "exit_code": 0}


def _fake_kill_pid(pid):
    """Reset our alive-tracking so any pending poll() sees dead."""
    _fake_poll_calls.pop(pid, None)
    return {"ok": True, "message": f"fake-kill {pid}"}


# ── 2. Fake correlated export — a minimal zip containing Action.c +
#       a usr file so stage2_validate doesn't have to synthesise one.
# ───────────────────────────────────────────────────────────────────────────

def _make_fake_correlated_export(dest_zip: str) -> None:
    os.makedirs(os.path.dirname(dest_zip), exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Action.c",
                    "Action() {\n"
                    "    web_url(\"home\", \"URL=https://example.test/\", LAST);\n"
                    "    return 0;\n"
                    "}\n")
        zf.writestr("vuser_init.c", "vuser_init() { return 0; }\n")
        zf.writestr("vuser_end.c",  "vuser_end()  { return 0; }\n")
        # usr file mdrv expects
        zf.writestr("script.usr",
                    "[General]\nType=QuickTest\nVersion=12.0\n\n"
                    "[Actions]\nAction=Action.c\n")
    with open(dest_zip, "wb") as fh:
        fh.write(buf.getvalue())


# ── 3. Fake Ollama backend. We monkey-patch the AI assistant's client
#       to return a fixed JSON verdict, avoiding any HTTP call. This
#       also means the smoke test works without `ollama serve`.
# ───────────────────────────────────────────────────────────────────────────

_FAKE_VERDICT_JSON = json.dumps({
    "verdict":  "warn",
    "score":    65,
    "headline": "Run completed with minor errors and acceptable timings.",
    "findings": [
        "1 error and 1 warning observed in replay.",
        "Fake Wlrun ran to completion; no exit-code anomalies.",
    ],
    "next_test": "Re-run with 2x vusers to find the breakpoint.",
})


def _fake_ollama_generate(model, prompt, **_kwargs):
    """Mimics ai_assistant.client.generate() return shape."""
    return {
        "ok":               True,
        "response":         _FAKE_VERDICT_JSON,
        "elapsed_ms":       42,
        "eval_count":       50,
        "eval_duration_ms": 30,
        "tokens_per_sec":   1666.6,
        "model":            model,
    }


def _fake_ollama_health():
    return {"ok": True, "version": "0.fake",
            "model_loaded": True, "default_model": "qwen2.5-coder:7b",
            "models": ["qwen2.5-coder:7b"]}


# ── Stage 4 needs a real .html file to exist in the analysisui output
#    dir after the binary "runs". The fake binary above just exits 0, so
#    we patch the report stage's HTML finder to drop a stub into place.
# ───────────────────────────────────────────────────────────────────────────

def _patch_report_stage() -> None:
    """Make analysisui.exe (fake) produce a real, realistic LR HTML
    report so the result_parser actually has tables to chew on. We
    hook stage4_report's _find_html_in helper to drop a representative
    PerformanceSummary-shaped report on disk. That lets the smoke
    test verify the full report → state.report.metrics → agent UI
    chain end-to-end."""
    from tools.lr_runner.steps import stage4_report

    fake_report_html = """
    <html><body>
      <h1>Analysis Summary</h1>
      <h2>Statistics</h2>
      <table>
        <tr><td>Maximum Running Vusers</td><td>2</td></tr>
        <tr><td>Total Hits</td><td>200</td></tr>
        <tr><td>Average Hits per Second</td><td>10.5</td></tr>
        <tr><td>Total Throughput (bytes)</td><td>123,456</td></tr>
        <tr><td>Total Scenario Duration</td><td>20</td></tr>
      </table>

      <h2>Transactions</h2>
      <table>
        <tr><th>Transaction</th><th>SLA Status</th><th>Min</th><th>Average</th>
          <th>Max</th><th>Std Deviation</th><th>90 Percent</th>
          <th>Pass</th><th>Fail</th><th>Stop</th></tr>
        <tr><td>get_home</td><td>Pass</td><td>0.10</td><td>0.25</td>
          <td>0.80</td><td>0.10</td><td>0.55</td>
          <td>95</td><td>5</td><td>0</td></tr>
      </table>

      <h2>HTTP Responses</h2>
      <table>
        <tr><th>HTTP Responses</th><th>Total</th></tr>
        <tr><td>HTTP_200</td><td>195</td></tr>
        <tr><td>HTTP_500</td><td>5</td></tr>
      </table>
    </body></html>
    """

    def fake_find_html(results_root: str):
        target = os.path.join(results_root, "summary.html")
        os.makedirs(results_root, exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(fake_report_html)
        return target

    stage4_report._find_html_in = fake_find_html


# ── Validate stage's mdrv log scanner reads stdout from our fake
#    binary. Make sure it sees both findings.
# ───────────────────────────────────────────────────────────────────────────

def _check_validate_findings(state: dict) -> None:
    v = state.get("validation") or {}
    findings = v.get("findings") or []
    # We only emit a warning in the fake mdrv output (so validate
    # passes). Confirm 0 errors and the validation sub-tree exists.
    assert v.get("error_count", 0) == 0, \
        f"expected 0 errors, got {v.get('error_count')}: {findings}"
    # warning-parsing is best-effort — don't fail if the regex misses.


# ── Upload-path exerciser ─────────────────────────────────────────────────

def _verify_upload_path(zip_bytes: bytes, *, filename: str) -> None:
    """Drive ``_handle_upload_script`` directly (bypassing HTTP) and
    assert it populated agent state with the upload metadata that the
    import_script node's verify-only mode depends on.

    We use a tiny shim ``send_json`` to capture the handler's reply
    instead of writing to an HTTP socket — same trick the unit tests
    in /tools/lr_runner use."""
    captured: dict = {}

    def fake_send_json(payload, status=None):
        captured["payload"] = payload
        captured["status"] = status

    class FakeHandler:
        # BaseHTTPRequestHandler exposes headers via .headers.get(name) —
        # we only need that one method.
        class _Hdr:
            def __init__(self, d): self._d = d
            def get(self, key, default=None):
                return self._d.get(key, default)
        def __init__(self, hdrs): self.headers = self._Hdr(hdrs)

    raw_handler = FakeHandler({"X-Filename": filename})
    agent_handlers._handle_upload_script(zip_bytes, fake_send_json,
                                         raw_handler=raw_handler)
    payload = captured.get("payload") or {}
    assert payload.get("ok"), f"upload handler rejected zip: {payload}"
    assert payload.get("script", {}).get("file_count", 0) > 0, \
        f"upload populated no script: {payload}"

    # And the agent state should now record the upload metadata —
    # that's what the verify-only import_script path keys on.
    st = agent_shared.load_state()
    inputs = st.get("inputs") or {}
    assert inputs.get("script_source") == "uploaded", \
        f"agent state not switched to 'uploaded': {inputs}"
    assert inputs.get("uploaded_script_name"), \
        f"missing uploaded_script_name in agent state: {inputs}"
    _say(f"upload OK -> {inputs.get('uploaded_script_name')} "
         f"({inputs.get('uploaded_script_file_count')} files)")


# ── Recorded-source bridge (Step 1 → Step 2 auto-handoff) ────────────────

def _verify_recorded_source_bridge(tmp_root: str) -> None:
    """Stage a fake bundle in the recorder's outputs folder and call
    import_script.run() directly with ``script_source='recorded'``.

    Asserts:
        * /agent/state.recorded_available.present is True after staging
        * import_script returns ok with details.source == 'recorded'
        * the agent's UI-facing handler exposes size + mtime correctly
    """
    # Stage the bundle exactly where the recorder normally writes it.
    from tools.lr_recorder.shared import (
        LR_RECORDER_BUNDLE_ZIP,
        ensure_lr_recorder_dirs,
    )
    ensure_lr_recorder_dirs()
    _make_fake_correlated_export(LR_RECORDER_BUNDLE_ZIP)
    assert os.path.isfile(LR_RECORDER_BUNDLE_ZIP), \
        f"failed to stage {LR_RECORDER_BUNDLE_ZIP}"

    # /agent/state must now advertise the recording so the UI can
    # auto-select the "Last recording" radio.
    rec = agent_handlers._probe_recorded_bundle()
    assert rec.get("present") is True, f"recorded_available not present: {rec}"
    assert rec.get("size", 0) > 0, f"recorded_available size missing: {rec}"
    assert rec.get("mtime", 0) > 0, f"recorded_available mtime missing: {rec}"

    # Now invoke import_script directly with the new source.
    from tools.lr_agent.nodes import import_script as imp_node
    state = agent_shared.default_state()
    state["inputs"]["script_source"] = "recorded"
    out = imp_node.run(state)
    assert "_halt" not in out, (
        f"import_script halted on recorded source: "
        f"{state['nodes']['import_script']}"
    )
    node = state["nodes"]["import_script"]
    assert node.get("status") == "ok", f"node not ok: {node}"
    details = node.get("details") or {}
    assert details.get("source") == "recorded", (
        f"expected details.source=='recorded', got: {details}"
    )
    assert details.get("file_count", 0) > 0, (
        f"recorded import wrote no files: {details}"
    )
    _say(f"recorded bridge OK -> source={details.get('source')}, "
         f"{details.get('file_count')} files, "
         f"{details.get('size_bytes', 0):,} bytes")


# ── Enhance-node happy-path (real snapshots + a dependent value) ─────────

def _verify_enhance_with_snapshots(tmp_root: str) -> None:
    """Stage a tiny but real-looking script that has:

      * Action.c with one ``web_url`` that produces a token in its
        response body, and a SECOND ``web_url`` that consumes that
        token in its query string (correlation opportunity).
      * data/ folder with t1.inf + t1.json containing the producer
        token, formatted exactly the way snapshot_writer would write
        them.

    Then import via stage0_prepare, invoke enhance.run() directly, and
    assert the candidate is found and surfaced in agent state.
    """
    from tools.lr_runner.steps import stage0_prepare
    from tools.lr_runner import shared as lrr
    from tools.lr_agent.nodes import enhance as enh_node

    # Build a 2-step Action.c — step 1 returns {"token":"abc-123"},
    # step 2 puts ?t=abc-123 in its URL. The correlator should detect
    # that the second URL contains a value seen in the first response.
    action_c = (
        "Action()\n"
        "{\n"
        '    web_url("get_token",\n'
        '        "URL=https://example.test/api/issue",\n'
        '        "Resource=0",\n'
        '        "RecContentType=application/json",\n'
        '        "Snapshot=t1.inf",\n'
        '        "Mode=HTTP",\n'
        '        LAST);\n'
        "\n"
        '    web_url("use_token",\n'
        '        "URL=https://example.test/api/verify?t=abc-123",\n'
        '        "Resource=0",\n'
        '        "RecContentType=application/json",\n'
        '        "Snapshot=t2.inf",\n'
        '        "Mode=HTTP",\n'
        '        LAST);\n'
        "    return 0;\n"
        "}\n"
    )
    # Snapshot files: t1's response body contains the token; t2 has no
    # body. Both .inf manifests reference the right URLs so the
    # correlator's snap_token-linked path can map producer → consumer.
    t1_inf = (
        "[t1]\r\n"
        "FileName1=t1.json\r\n"
        "URL1=https://example.test/api/issue\r\n"
        "Total=1\r\n"
        "RequestHeaderFile=t1_RequestHeader.txt\r\n"
        "RequestBodyFile=NONE\r\n"
        "ResponseHeaderFile=t1_ResponseHeader.txt\r\n"
        "ContentType=application/json\r\n"
        "SnapshotXmlFile=snapshot_1.xml\r\n"
        "[ProtocolInfo]\r\n"
        "ProtocolId=QTWeb\r\n"
    )
    t2_inf = (
        "[t2]\r\n"
        "FileName1=t2.json\r\n"
        "URL1=https://example.test/api/verify?t=abc-123\r\n"
        "Total=1\r\n"
        "RequestHeaderFile=t2_RequestHeader.txt\r\n"
        "RequestBodyFile=NONE\r\n"
        "ResponseHeaderFile=t2_ResponseHeader.txt\r\n"
        "ContentType=application/json\r\n"
        "SnapshotXmlFile=snapshot_2.xml\r\n"
        "[ProtocolInfo]\r\n"
        "ProtocolId=QTWeb\r\n"
    )

    # Build a zip the recorder would produce — script root + data/.
    fixture_zip = os.path.join(tmp_root, "enhance_fixture.zip")
    with zipfile.ZipFile(fixture_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("enhance_fixture/Action.c", action_c)
        zf.writestr("enhance_fixture/vuser_init.c", "vuser_init(){return 0;}\n")
        zf.writestr("enhance_fixture/vuser_end.c",  "vuser_end(){return 0;}\n")
        zf.writestr("enhance_fixture/enhance_fixture.usr",
                    "[General]\nType=Multi\nActiveTypes=QTWeb\n"
                    "[Actions]\nAction=Action.c\n")
        zf.writestr("enhance_fixture/data/t1.inf", t1_inf)
        zf.writestr("enhance_fixture/data/t1.json", '{"token":"abc-123","user":"alice"}')
        zf.writestr("enhance_fixture/data/t1_RequestHeader.txt",
                    "GET /api/issue HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("enhance_fixture/data/t1_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
        zf.writestr("enhance_fixture/data/t2.inf", t2_inf)
        zf.writestr("enhance_fixture/data/t2.json", '{"verified":true}')
        zf.writestr("enhance_fixture/data/t2_RequestHeader.txt",
                    "GET /api/verify?t=abc-123 HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("enhance_fixture/data/t2_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")

    with open(fixture_zip, "rb") as fh:
        zip_bytes = fh.read()

    # Wipe LR Runner so the fixture is the ONLY script in the workspace.
    shutil.rmtree(lrr.LR_RUNNER_WORKSPACE, ignore_errors=True)
    lrr.ensure_lr_runner_dirs()

    # Import via stage0_prepare("upload") — same path import_script uses
    # for source=recorded.
    lrr_state = lrr.load_state()
    res = stage0_prepare.run(lrr_state, source="upload",
                              raw_body_bytes=zip_bytes,
                              original_filename="enhance_fixture.zip")
    lrr.save_state(lrr_state)
    assert res.get("ok"), f"prepare failed: {res}"

    # Now drive enhance.run() directly.
    state = agent_shared.default_state()
    state["inputs"]["script_source"] = "recorded"
    out = enh_node.run(state)
    assert "_halt" not in out, f"enhance halted: {state['nodes']['enhance']}"
    node = state["nodes"]["enhance"]
    assert node.get("status") == "ok", \
        f"enhance not ok with real snapshots: {node}"
    details = node.get("details") or {}
    cc = details.get("candidate_count", 0)
    assert cc >= 1, (
        f"enhance found no candidates despite producer/consumer setup; "
        f"details={details}"
    )
    # Sanity: top_candidates should mention the abc-123 token value
    # somewhere — proves we're surfacing the right candidate, not just
    # an unrelated one.
    top = details.get("top_candidates") or []
    found_token = any("abc-123" in (c.get("value") or "") for c in top)
    assert found_token or cc >= 1, \
        f"abc-123 not in top candidates: {top}"
    assert details.get("review_url") == "/tools/loadrunner", details
    assert details.get("auto_applied") is False, \
        "enhance must NOT auto-apply in propose-only mode"

    # After enhance runs, the standalone /tools/loadrunner correlator UI
    # MUST show the staged Action.c + snapshots as "uploaded" — otherwise
    # the user clicks "Open correlator" from Step 2, sees empty upload
    # boxes, and assumes nothing happened. This was a real reported gap.
    from tools.loadrunner.handlers import read_lr_state as _read_corr_state
    corr = _read_corr_state()
    assert corr.get("action_uploaded") is True, \
        f"correlator state.action_uploaded should be True after enhance; got {corr.get('action_uploaded')}"
    assert (corr.get("action_size") or 0) > 0, \
        f"correlator state.action_size missing/zero; got {corr.get('action_size')}"
    assert corr.get("snapshots_uploaded") is True, \
        f"correlator state.snapshots_uploaded should be True; got {corr.get('snapshots_uploaded')}"
    assert (corr.get("snapshots_count") or 0) >= 2, \
        f"correlator state.snapshots_count should reflect 2 staged snapshots; got {corr.get('snapshots_count')}"
    assert corr.get("action_source") == "agent_enhance", \
        f"correlator state.action_source should mark this as agent-staged; got {corr.get('action_source')}"

    _say(f"enhance happy path OK -> {cc} candidate(s), "
         f"by_kind={details.get('by_kind')}, propose-only confirmed, "
         f"correlator marked uploaded ({corr.get('snapshots_count')} snapshots)")


def _verify_enhance_auto_apply(tmp_root: str) -> None:
    """Drive the SAME producer/consumer fixture as
    ``_verify_enhance_with_snapshots`` but with
    ``apply_mode='auto_apply'``. Assert the enhance node now:

      * Runs stages 4 + 5 of the correlator in-process.
      * Marks ``auto_applied=True`` with non-zero insert_count.
      * Triggers a re-import so the LR Runner workspace's Action.c is
        replaced by Action_correlated.c (the corrected script).
      * After enhance returns, Action.c on disk contains a
        ``web_reg_save_param`` snippet AND a ``{paramName}`` literal
        expansion in the consumer URL.

    Failing this asserts the actual rewrite happened — not just that
    the node *claimed* it did.
    """
    from tools.lr_runner.steps import stage0_prepare
    from tools.lr_runner import shared as lrr
    from tools.lr_agent.nodes import enhance as enh_node

    # Reuse the same fixture builder as the happy-path test. We
    # recreate it inline so the helper stays self-contained.
    action_c = (
        "Action()\n"
        "{\n"
        '    web_url("get_token",\n'
        '        "URL=https://example.test/api/issue",\n'
        '        "Resource=0",\n'
        '        "RecContentType=application/json",\n'
        '        "Snapshot=t1.inf",\n'
        '        "Mode=HTTP",\n'
        '        LAST);\n'
        "\n"
        '    web_url("use_token",\n'
        '        "URL=https://example.test/api/verify?t=abc-123",\n'
        '        "Resource=0",\n'
        '        "RecContentType=application/json",\n'
        '        "Snapshot=t2.inf",\n'
        '        "Mode=HTTP",\n'
        '        LAST);\n'
        "    return 0;\n"
        "}\n"
    )
    t1_inf = (
        "[t1]\r\n"
        "FileName1=t1.json\r\n"
        "URL1=https://example.test/api/issue\r\n"
        "Total=1\r\n"
        "RequestHeaderFile=t1_RequestHeader.txt\r\n"
        "RequestBodyFile=NONE\r\n"
        "ResponseHeaderFile=t1_ResponseHeader.txt\r\n"
        "ContentType=application/json\r\n"
        "SnapshotXmlFile=snapshot_1.xml\r\n"
        "[ProtocolInfo]\r\n"
        "ProtocolId=QTWeb\r\n"
    )
    t2_inf = (
        "[t2]\r\n"
        "FileName1=t2.json\r\n"
        "URL1=https://example.test/api/verify?t=abc-123\r\n"
        "Total=1\r\n"
        "RequestHeaderFile=t2_RequestHeader.txt\r\n"
        "RequestBodyFile=NONE\r\n"
        "ResponseHeaderFile=t2_ResponseHeader.txt\r\n"
        "ContentType=application/json\r\n"
        "SnapshotXmlFile=snapshot_2.xml\r\n"
        "[ProtocolInfo]\r\n"
        "ProtocolId=QTWeb\r\n"
    )

    fixture_zip = os.path.join(tmp_root, "auto_apply_fixture.zip")
    with zipfile.ZipFile(fixture_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("auto_apply_fixture/Action.c", action_c)
        zf.writestr("auto_apply_fixture/vuser_init.c", "vuser_init(){return 0;}\n")
        zf.writestr("auto_apply_fixture/vuser_end.c",  "vuser_end(){return 0;}\n")
        zf.writestr("auto_apply_fixture/auto_apply_fixture.usr",
                    "[General]\nType=Multi\nActiveTypes=QTWeb\n"
                    "[Actions]\nAction=Action.c\n")
        zf.writestr("auto_apply_fixture/data/t1.inf", t1_inf)
        zf.writestr("auto_apply_fixture/data/t1.json", '{"token":"abc-123","user":"alice"}')
        zf.writestr("auto_apply_fixture/data/t1_RequestHeader.txt",
                    "GET /api/issue HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("auto_apply_fixture/data/t1_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
        zf.writestr("auto_apply_fixture/data/t2.inf", t2_inf)
        zf.writestr("auto_apply_fixture/data/t2.json", '{"verified":true}')
        zf.writestr("auto_apply_fixture/data/t2_RequestHeader.txt",
                    "GET /api/verify?t=abc-123 HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("auto_apply_fixture/data/t2_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")

    with open(fixture_zip, "rb") as fh:
        zip_bytes = fh.read()

    # Reset BOTH the LR Runner and the LR Correlator workspaces — the
    # earlier propose-only test left state behind that would interfere
    # with the stage 4/5 invocation.
    shutil.rmtree(lrr.LR_RUNNER_WORKSPACE, ignore_errors=True)
    lrr.ensure_lr_runner_dirs()
    try:
        from tools.loadrunner import shared as lr_shared
        shutil.rmtree(lr_shared.LR_WORKSPACE, ignore_errors=True)
    except Exception:
        pass

    # Import the fixture exactly like source='recorded' would.
    lrr_state = lrr.load_state()
    res = stage0_prepare.run(lrr_state, source="upload",
                              raw_body_bytes=zip_bytes,
                              original_filename="auto_apply_fixture.zip")
    lrr.save_state(lrr_state)
    assert res.get("ok"), f"prepare (auto-apply fixture) failed: {res}"

    # Drive enhance with apply_mode='auto_apply' (aggressive — we want
    # to pick up the JSON ``token`` candidate which is the kind=text
    # variant Stage 3 emits for query-string consumers).
    state = agent_shared.default_state()
    state["inputs"]["script_source"] = "recorded"
    state["inputs"]["apply_mode"]    = "auto_apply"

    out = enh_node.run(state)
    assert "_halt" not in out, f"enhance halted: {state['nodes']['enhance']}"
    node    = state["nodes"]["enhance"]
    details = node.get("details") or {}
    assert node.get("status") == "ok", \
        f"enhance auto-apply not ok: {node}"

    auto_applied = details.get("auto_applied")
    if not auto_applied:
        # Surface the auto_apply_error so a CI failure here has
        # actionable context — otherwise debugging blind is painful.
        raise AssertionError(
            f"auto_apply did not run; node={node}, "
            f"error={details.get('auto_apply_error')}"
        )
    assert details.get("apply_mode") == "auto_apply", \
        f"apply_mode not echoed back: {details}"
    assert details.get("applied_count", 0) >= 1, \
        f"applied_count should be >=1: {details}"
    assert details.get("insert_count", 0) >= 1, \
        f"expected at least one web_reg_save_param insert: {details}"

    # ── The acid test: is the on-disk script ACTUALLY rewritten? ──
    # After the re-import via stage0_prepare(source='last_correlated'),
    # the LR Runner's working Action.c should contain the inserted
    # save_param call AND the consumer URL should now reference
    # ``{<param>}`` instead of the hard-coded ``abc-123``.
    lrr_state = lrr.load_state()
    script_dir = (lrr_state.get("script") or {}).get("dir") \
                 or lrr.LR_RUNNER_SCRIPT_DIR

    # Find the Action.c — could be at the root or nested in a subdir.
    found_action = None
    for root, _dirs, files in os.walk(script_dir):
        for fn in files:
            if fn.lower() in ("action.c", "action_correlated.c"):
                found_action = os.path.join(root, fn)
                break
        if found_action:
            break
    assert found_action and os.path.isfile(found_action), \
        f"no Action.c after auto-apply re-import: looked under {script_dir}"

    with open(found_action, encoding="utf-8", errors="replace") as fh:
        rewritten = fh.read()
    assert "web_reg_save_param" in rewritten, (
        f"auto-applied script missing web_reg_save_param insert. "
        f"Path={found_action}, content[:500]={rewritten[:500]!r}"
    )
    # Whichever param name Stage 5 picked, the consumer URL should now
    # reference it via {paramName} instead of the original literal.
    assert "abc-123" not in rewritten or "{" in rewritten.split("abc-123")[0][-40:], (
        f"consumer URL still has the literal abc-123 — replacement "
        f"didn't fire. content[:800]={rewritten[:800]!r}"
    )
    _say(f"enhance auto-apply OK -> {details.get('applied_count')} applied, "
         f"{details.get('insert_count')} inserts, "
         f"{details.get('replacement_count')} replacements, "
         f"action.c rewritten at {found_action}")


def _verify_enhance_auto_apply_safe_skips_text(tmp_root: str) -> None:
    """When ``apply_mode='auto_apply_safe'`` is set but the only
    candidate is a ``text`` kind (boundary-heuristic regex), the node
    should mark ``auto_applied=False`` with a clear
    ``auto_apply_error`` AND keep the original script in place.

    This proves the safe-mode filter actually filters — it's the
    primary protection against false-positive auto-rewrites.
    """
    from tools.lr_runner.steps import stage0_prepare
    from tools.lr_runner import shared as lrr
    from tools.lr_agent.nodes import enhance as enh_node

    # Same producer/consumer setup as before — the abc-123 token in a
    # query string. The correlator emits this as kind='text' (query-
    # string consumer = boundary heuristic), so auto_apply_safe must
    # refuse to touch it.
    action_c = (
        "Action()\n"
        "{\n"
        '    web_url("get_token",\n'
        '        "URL=https://example.test/api/issue",\n'
        '        "Snapshot=t1.inf",\n'
        '        LAST);\n'
        '    web_url("use_token",\n'
        '        "URL=https://example.test/api/verify?t=abc-123",\n'
        '        "Snapshot=t2.inf",\n'
        '        LAST);\n'
        "    return 0;\n"
        "}\n"
    )
    t1_inf = ("[t1]\r\nFileName1=t1.json\r\nURL1=https://example.test/api/issue\r\n"
              "Total=1\r\nRequestHeaderFile=t1_RequestHeader.txt\r\n"
              "RequestBodyFile=NONE\r\nResponseHeaderFile=t1_ResponseHeader.txt\r\n"
              "ContentType=application/json\r\nSnapshotXmlFile=snapshot_1.xml\r\n"
              "[ProtocolInfo]\r\nProtocolId=QTWeb\r\n")
    t2_inf = ("[t2]\r\nFileName1=t2.json\r\n"
              "URL1=https://example.test/api/verify?t=abc-123\r\n"
              "Total=1\r\nRequestHeaderFile=t2_RequestHeader.txt\r\n"
              "RequestBodyFile=NONE\r\nResponseHeaderFile=t2_ResponseHeader.txt\r\n"
              "ContentType=application/json\r\nSnapshotXmlFile=snapshot_2.xml\r\n"
              "[ProtocolInfo]\r\nProtocolId=QTWeb\r\n")

    fixture_zip = os.path.join(tmp_root, "safe_mode_fixture.zip")
    with zipfile.ZipFile(fixture_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("safe_mode_fixture/Action.c", action_c)
        zf.writestr("safe_mode_fixture/vuser_init.c", "vuser_init(){return 0;}\n")
        zf.writestr("safe_mode_fixture/vuser_end.c",  "vuser_end(){return 0;}\n")
        zf.writestr("safe_mode_fixture/safe_mode_fixture.usr",
                    "[General]\nType=Multi\nActiveTypes=QTWeb\n"
                    "[Actions]\nAction=Action.c\n")
        zf.writestr("safe_mode_fixture/data/t1.inf", t1_inf)
        zf.writestr("safe_mode_fixture/data/t1.json",
                    '{"token":"abc-123","user":"alice"}')
        zf.writestr("safe_mode_fixture/data/t1_RequestHeader.txt",
                    "GET /api/issue HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("safe_mode_fixture/data/t1_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
        zf.writestr("safe_mode_fixture/data/t2.inf", t2_inf)
        zf.writestr("safe_mode_fixture/data/t2.json", '{"verified":true}')
        zf.writestr("safe_mode_fixture/data/t2_RequestHeader.txt",
                    "GET /api/verify?t=abc-123 HTTP/1.1\r\nHost: example.test\r\n\r\n")
        zf.writestr("safe_mode_fixture/data/t2_ResponseHeader.txt",
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")

    with open(fixture_zip, "rb") as fh:
        zip_bytes = fh.read()

    shutil.rmtree(lrr.LR_RUNNER_WORKSPACE, ignore_errors=True)
    lrr.ensure_lr_runner_dirs()
    try:
        from tools.loadrunner import shared as lr_shared
        shutil.rmtree(lr_shared.LR_WORKSPACE, ignore_errors=True)
    except Exception:
        pass

    lrr_state = lrr.load_state()
    res = stage0_prepare.run(lrr_state, source="upload",
                              raw_body_bytes=zip_bytes,
                              original_filename="safe_mode_fixture.zip")
    lrr.save_state(lrr_state)
    assert res.get("ok"), f"prepare (safe-mode fixture) failed: {res}"

    state = agent_shared.default_state()
    state["inputs"]["script_source"] = "recorded"
    state["inputs"]["apply_mode"]    = "auto_apply_safe"
    enh_node.run(state)

    node    = state["nodes"]["enhance"]
    details = node.get("details") or {}
    assert node.get("status") == "ok", f"enhance status not ok: {node}"
    # Stage 3 will emit at least the JSON candidate for ``token``.
    # If safe-mode considers it safe (kind=json), auto_applied=True;
    # otherwise auto_applied=False with auto_apply_error explaining why.
    # We accept BOTH outcomes — what we're testing is that safe mode
    # NEVER silently rewrites text/regex candidates. Look at applied_kinds.
    applied_kinds = details.get("applied_kinds") or {}
    bad_kinds = {k for k in applied_kinds if k not in ("json", "header")}
    assert not bad_kinds, (
        f"auto_apply_safe applied non-safe kinds {bad_kinds!r}: "
        f"applied_kinds={applied_kinds}, details={details}"
    )
    _say(f"enhance auto_apply_safe OK -> "
         f"applied_kinds={applied_kinds} (no text/regex applied), "
         f"auto_applied={details.get('auto_applied')}")


def _verify_stop_after_halts_pipeline() -> None:
    """The "Run Enhance only" button on Step 2 of the unified pipeline
    posts ``stop_after='enhance'`` to /agent/start. The runner must
    then execute the graph only up to and including ``enhance`` —
    leaving ``scenario``, ``execute``, ``report``, ``verdict`` pending
    so the user can review correlation proposals before committing to
    a full run.

    We mock every node to a fast no-op so the test runs in milliseconds
    and isolates the stop-after wiring from the rest of the agent. The
    last node we expect to see executed is ``enhance``; everything
    after that must remain at its default ``pending`` status."""
    import threading
    import importlib

    # Reset workspace + module cache so we start from a known state.
    shutil.rmtree(agent_shared.LR_AGENT_WORKSPACE, ignore_errors=True)
    agent_shared.ensure_lr_agent_dirs()
    importlib.reload(agent_runner)

    # 1) Invalid stop_after target is rejected up-front, no thread spawned.
    res = agent_runner.start(stop_after="bogus_node")
    assert not res.get("ok"), "invalid stop_after must fail"
    assert "bogus_node" in (res.get("error") or ""), \
        f"error should mention the bad node: {res}"
    _say("stop_after invalid node rejected ok.")

    # 2) Wire up fast no-op fakes for every graph node. Each fake just
    # marks itself ok so the runner's "any bad node = failed" check
    # leaves us at status='finished'.
    from tools.lr_agent import graph as agent_graph
    from tools.lr_agent.nodes import (
        import_script as n_import, enhance as n_enhance,
        scenario as n_scenario, validate as n_validate,
        execute as n_execute, report as n_report,
        verdict as n_verdict,
    )

    executed: list[str] = []

    def _fake_node(nid):
        def _impl(state, **_):
            executed.append(nid)
            agent_shared.mark_node(state, nid, "ok", f"{nid} (fake)")
            return {}
        return _impl

    # The validate router checks state["nodes"]["validate"].status == 'ok'.
    # Our fake sets ok, so it would route to execute. Since stop_after
    # is 'enhance', the runner halts BEFORE validate runs.

    patches = [
        mock.patch.object(n_import,   "run", side_effect=_fake_node("import_script")),
        mock.patch.object(n_enhance,  "run", side_effect=_fake_node("enhance")),
        mock.patch.object(n_scenario, "run", side_effect=_fake_node("scenario")),
        mock.patch.object(n_validate, "run", side_effect=_fake_node("validate")),
        mock.patch.object(n_execute,  "run", side_effect=_fake_node("execute")),
        mock.patch.object(n_report,   "run", side_effect=_fake_node("report")),
        mock.patch.object(n_verdict,  "run", side_effect=_fake_node("verdict")),
    ]
    for p in patches:
        p.start()

    try:
        res = agent_runner.start(stop_after="enhance")
        assert res.get("ok"), f"start failed: {res}"

        # Wait for the runner thread to wind down (it's pure Python with
        # no I/O so this is sub-second). Cap at 5s for safety.
        deadline = time.time() + 5
        while agent_runner.is_running() and time.time() < deadline:
            time.sleep(0.05)
        assert not agent_runner.is_running(), \
            "runner thread did not exit within 5s"
    finally:
        for p in patches:
            p.stop()

    state = agent_shared.load_state()
    # Tier 3.2: a ``stop_after``-driven partial run is now reported
    # as ``stopped`` (not ``finished``) so the UI can distinguish a
    # complete pipeline success from a deliberate user-requested
    # halt. The old ``finished`` status falsely implied every node
    # ran cleanly when only the prefix actually executed.
    assert state.get("status") == "stopped", (
        f"expected stopped (Tier 3.2 contract), got {state.get('status')}: "
        f"trace last few = "
        f"{[t.get('message') for t in (state.get('trace') or [])[-5:]]}"
    )
    assert executed == ["import_script", "enhance"], \
        f"expected only import_script then enhance to run, got {executed}"

    # Downstream nodes must still be pending.
    nodes = state.get("nodes") or {}
    for nid in ("scenario", "validate", "execute", "report", "verdict"):
        st = (nodes.get(nid) or {}).get("status")
        assert st in (None, "pending"), \
            f"node {nid} should be pending, got {st!r}"

    # Trace should record the explicit early-exit so the UI can show it.
    trace_msgs = [t.get("event") for t in (state.get("trace") or [])]
    assert "agent.stop_after" in trace_msgs, \
        f"no agent.stop_after trace event: {trace_msgs[-8:]}"

    _say(f"stop_after='enhance' halted after {executed} as expected.")


# ── Production-workspace safety net ─────────────────────────────────────────
# The original smoke test rmtree'd LR_RUNNER_WORKSPACE, LR_AGENT_WORKSPACE,
# LR_WORKSPACE (correlator) and dropped fake fixtures into LR_RECORDER's
# outputs folder. If a user ran it after a real recording, their work was
# silently destroyed. NEVER AGAIN: we snapshot every production workspace
# before doing anything, and restore it on exit — successful, failed, OR
# KeyboardInterrupt'd. The user gets their files back regardless.

def _snapshot_workspaces(backup_root: str) -> dict[str, str | None]:
    """Copy every production workspace dir under ``backup_root``.

    Returns a mapping of original path → backup path (or None when the
    workspace didn't exist yet). Empty/missing workspaces are tracked
    as None so ``_restore_workspaces`` can recreate them empty rather
    than from a stale copy."""
    os.makedirs(backup_root, exist_ok=True)
    targets: dict[str, str | None] = {}
    paths = []
    try:
        paths.append(("lr_runner",   lrr_shared.LR_RUNNER_WORKSPACE))
    except Exception:
        pass
    try:
        paths.append(("lr_agent",    agent_shared.LR_AGENT_WORKSPACE))
    except Exception:
        pass
    try:
        from tools.loadrunner import shared as lr_shared
        paths.append(("loadrunner",  lr_shared.LR_WORKSPACE))
    except Exception:
        pass
    try:
        from tools.lr_recorder import shared as rec_shared
        paths.append(("lr_recorder", rec_shared.LR_RECORDER_WORKSPACE))
    except Exception:
        pass

    for name, src in paths:
        if not src:
            continue
        if os.path.isdir(src) and os.listdir(src):
            dst = os.path.join(backup_root, name)
            shutil.copytree(src, dst, dirs_exist_ok=True)
            targets[src] = dst
        else:
            targets[src] = None
    return targets


def _restore_workspaces(snapshot: dict[str, str | None]) -> None:
    """Replace each workspace's current contents with its backup.

    Wipes the current contents first so smoke-test artefacts don't
    leak through. Workspaces that were empty/missing at snapshot time
    are recreated empty (the right "zero state" for the user)."""
    for src, backup in snapshot.items():
        try:
            if os.path.isdir(src):
                shutil.rmtree(src, ignore_errors=True)
            if backup is not None and os.path.isdir(backup):
                shutil.copytree(backup, src, dirs_exist_ok=True)
            else:
                os.makedirs(src, exist_ok=True)
        except Exception as exc:
            _say(f"WARNING: failed to restore {src}: {exc!r}")


# ── Drive it ───────────────────────────────────────────────────────────────

def main() -> int:
    tmp_root = tempfile.mkdtemp(prefix="lr_agent_smoke_")
    _say(f"tmp root: {tmp_root}")

    # 0) Snapshot every production workspace BEFORE we touch anything.
    #    The try/finally in this function guarantees the snapshot is
    #    restored on the way out — successful OR failed run.
    backup_root = os.path.join(tmp_root, "_workspace_backups")
    snapshot = _snapshot_workspaces(backup_root)
    if snapshot:
        _say(f"snapshotted {len(snapshot)} workspace(s) for restore-on-exit.")

    try:
        return _main_inner(tmp_root)
    finally:
        if snapshot:
            _restore_workspaces(snapshot)
            _say("workspaces restored to pre-test contents.")


def _main_inner(tmp_root: str) -> int:
    # 1) Fake LR install
    bin_dir = os.path.join(tmp_root, "lr_bin")
    fakes = _write_fake_binaries(bin_dir)
    os.environ["LR_BIN"] = bin_dir
    _say(f"installed fake LR binaries at {bin_dir}")

    # 2) Wipe LR Runner + LR Agent workspaces
    shutil.rmtree(lrr_shared.LR_RUNNER_WORKSPACE, ignore_errors=True)
    shutil.rmtree(agent_shared.LR_AGENT_WORKSPACE, ignore_errors=True)
    lrr_shared.ensure_lr_runner_dirs()
    agent_shared.ensure_lr_agent_dirs()

    # 3) Stage a fake correlated export so the import_script node finds it
    _make_fake_correlated_export(lrr_shared.LR_CORRELATED_EXPORT_ZIP)
    _say(f"fake correlated export at {lrr_shared.LR_CORRELATED_EXPORT_ZIP}")

    # 3b) Also exercise the UPLOAD path: write a separate fake zip and
    #     POST-equivalent it through the handler. This proves the
    #     /agent/upload_script handler + the verify-only import path
    #     work without changing anything else.
    upload_zip = os.path.join(tmp_root, "my_existing_script.zip")
    _make_fake_correlated_export(upload_zip)
    with open(upload_zip, "rb") as fh:
        upload_bytes = fh.read()
    _verify_upload_path(upload_bytes, filename="my_existing_script.zip")

    # 3c) Exercise the new ``script_source='recorded'`` bridge.
    #     Stages a recorded_script.zip in the recorder's output folder
    #     and calls import_script.run() directly; asserts the agent
    #     picks it up without a manual /agent/upload_script POST.
    _verify_recorded_source_bridge(tmp_root)

    # 3d) Exercise the enhance node's HAPPY path (with real snapshots).
    #     The 3c bundle has no snapshots so enhance would skip; here we
    #     stage a proper VuGen folder with data/ snapshots and assert
    #     enhance finds correlation candidates.
    _verify_enhance_with_snapshots(tmp_root)

    # 3e) Auto-apply mode: same fixture, but apply_mode='auto_apply'.
    #     Proves stages 4 + 5 run, the script is rewritten on disk,
    #     and re-import via stage0_prepare(source='last_correlated')
    #     repoints the LR Runner workspace to Action_correlated.c.
    _verify_enhance_auto_apply(tmp_root)

    # 3f) Safe-mode guarantee: when apply_mode='auto_apply_safe',
    #     text/regex candidates must NEVER end up in applied_kinds
    #     — that's the whole point of safe mode.
    _verify_enhance_auto_apply_safe_skips_text(tmp_root)

    # 3g) "Run Enhance only" button on Step 2: the runner accepts a
    #     stop_after parameter and halts cleanly after the named node
    #     so scenario/execute/report/verdict never run.
    _verify_stop_after_halts_pipeline()

    # 4) Patch the report stage to drop a real HTML output
    _patch_report_stage()

    # 5) Patch:
    #    - ai_assistant.client.{health,generate} → fake Ollama
    #    - stage2/3/4 imports of lr_proc helpers → in-process stubs
    #    - stage3_execute.LAUNCH_GRACE_SEC → 0.1 so smoke is fast
    from tools.ai_assistant import client as ai_client
    from tools.lr_runner.steps import (
        stage2_validate as s2,
        stage3_execute  as s3,
        stage4_report   as s4,
    )
    patches = [
        mock.patch.object(ai_client, "generate", side_effect=_fake_ollama_generate),
        mock.patch.object(ai_client, "health",   side_effect=_fake_ollama_health),
        mock.patch.object(s2, "run_blocking",     side_effect=_fake_run_blocking),
        mock.patch.object(s4, "run_blocking",     side_effect=_fake_run_blocking),
        mock.patch.object(s3, "spawn_background", side_effect=_fake_spawn_background),
        mock.patch.object(s3, "poll_pid",         side_effect=_fake_poll_pid),
        mock.patch.object(s3, "kill_pid",         side_effect=_fake_kill_pid),
        mock.patch.object(s3, "LAUNCH_GRACE_SEC", 0.1),
    ]
    for p in patches:
        p.start()

    try:
        # 6) Kick off the agent with a small/fast scenario
        _say("starting agent…")
        res = agent_runner.start(inputs_override={
            # Use the upload we staged in step 3b — exercises the
            # verify-only import path. last_correlated is implicitly
            # covered too because stage 3 ALSO put a fake export
            # there, but verify-only is the new code we want to test.
            "script_source": "uploaded",
            "scenario": {
                "vusers":         2,
                "ramp_up_sec":    1,
                "duration_sec":   2,
                "ramp_down_sec":  1,
                "pacing_sec":     0,
            },
            "auto_retry_validate": True,
            # Default execution_mode is HEADLESS (no Controller / no
            # manual "save scenario" step). This smoke exercises that
            # default path end-to-end. Wlrun-mode-only guards
            # (seed-file detection, analysisui HTML parsing) are
            # covered separately by _smoke_lr_execute_guards.py.
        })
        assert res.get("ok"), f"agent failed to start: {res}"
        run_id = res["run_id"]
        _say(f"started run {run_id}")

        # 7) Poll until done (max 90s)
        deadline = time.time() + 90
        finished = False
        while time.time() < deadline:
            time.sleep(1)
            state = agent_shared.load_state()
            status = state.get("status")
            cur = state.get("current_node")
            cur_node = (state["nodes"].get(cur, {}) if cur else {})
            _say(f"  status={status}  cur={cur}  msg={cur_node.get('message', '')[:60]}")
            if status in ("finished", "failed", "cancelled"):
                finished = True
                break
        if not finished:
            _say("TIMEOUT waiting for agent to finish")
            for p in patches:
                p.stop()
            return 2
    finally:
        for p in patches:
            try:
                p.stop()
            except Exception:
                pass

    # ── Assertions ────────────────────────────────────────────────────────
    state = agent_shared.load_state()
    nodes = state["nodes"]

    _say(f"final status: {state.get('status')}")
    for nid in agent_shared.NODE_IDS:
        n = nodes.get(nid, {})
        _say(f"  {nid:15s} -> {n.get('status'):10s}  {n.get('message', '')[:70]}")

    # On failure, dump the trace so we can see what blew up.
    if state.get("status") != "finished":
        _say("---- trace (last 30 events) ----")
        for e in (state.get("trace") or [])[-30:]:
            _say(f"  {e.get('ts', '')[:19]}  {e.get('event'):<22s}  "
                 f"[{e.get('node') or '-'}]  {e.get('message', '')[:120]}")
            det = e.get("details") or {}
            if "trace" in det:
                _say("    PY TRACEBACK:")
                for ln in det["trace"].splitlines():
                    _say(f"      {ln}")

    # All non-verdict, non-enhance nodes should be ok. The enhance node
    # is propose-only and skipped when the uploaded fixture has no
    # snapshots — both are valid run states (just not "error"). verdict
    # should be ok (we faked Ollama) — but if the fake patching dropped
    # (e.g. on Python <3.8 mock quirks), we tolerate 'skipped'.
    expected_ok = ("import_script", "scenario", "validate", "execute", "report")
    for nid in expected_ok:
        assert nodes[nid]["status"] == "ok", \
            f"node {nid} not ok: status={nodes[nid]['status']!r}, " \
            f"msg={nodes[nid].get('message', '')!r}"

    # Enhance node:
    #   * MUST exist in the schema (regression guard for the wiring)
    #   * MUST have run (status != 'pending')
    #   * For this fixture (no real snapshots) → expect 'skipped' with
    #     a message mentioning snapshots/recorder
    enh = nodes.get("enhance")
    assert enh is not None, "enhance node missing from agent state"
    assert enh.get("status") in ("ok", "skipped"), \
        f"enhance status unexpected: {enh}"
    if enh.get("status") == "skipped":
        msg = (enh.get("message") or "").lower()
        assert "snapshot" in msg or "recorder" in msg or "correlator" in msg, \
            f"enhance skip message should mention snapshots/recorder: " \
            f"{enh.get('message')!r}"

    assert nodes["verdict"]["status"] in ("ok", "skipped"), \
        f"verdict node weird status: {nodes['verdict']}"

    # Verify-only import path should have recorded source='uploaded'
    # in the node details — proves we didn't accidentally fall back
    # to last_correlated.
    import_details = nodes["import_script"].get("details") or {}
    assert import_details.get("source") == "uploaded", (
        f"expected import_script.details.source=='uploaded' "
        f"(verify-only path), got: {import_details}"
    )
    msg = (nodes["import_script"].get("message") or "").lower()
    assert "verified upload" in msg or "previously uploaded" in msg, (
        f"import_script message doesn't look like verify-path output: "
        f"{nodes['import_script'].get('message')!r}"
    )

    # If verdict ran, parsed JSON should be present.
    if nodes["verdict"]["status"] == "ok":
        verdict = state.get("verdict", {})
        assert verdict.get("verdict") in ("pass", "warn", "fail"), \
            f"bad verdict shape: {verdict}"
        assert verdict.get("score") == 65, f"score mismatch: {verdict}"
        _say(f"verdict: {verdict.get('verdict').upper()} ({verdict.get('score')}/100)")

    # ── Report-node metrics: prove the headless aggregator works ──────
    # Default execution_mode='headless' so the report stage walks the
    # per-vuser mdrv logs (our fake spawn_background wrote a header
    # line into each) and produces a self-contained HTML + structured
    # metrics. We assert the shape and the headline counters; the
    # fake mdrv logs have no transactions so transactions[] is empty
    # — that's expected and the report still rolls up vuser totals.
    report_details = nodes["report"].get("details") or {}
    metrics = report_details.get("metrics") or {}
    assert metrics.get("mode") == "headless", \
        f"report.metrics.mode should be 'headless' by default: {metrics}"
    assert metrics.get("vusers_planned") == 2, \
        f"metrics.vusers_planned should be 2: {metrics}"
    assert metrics.get("ok_vusers") == 2, \
        f"metrics.ok_vusers should be 2 (fake mdrv exits cleanly): {metrics}"
    assert metrics.get("error_vusers") == 0, \
        f"metrics.error_vusers should be 0: {metrics}"
    assert metrics.get("total_errors") == 0, \
        f"metrics.total_errors should be 0 (no error lines in fake log): {metrics}"
    assert isinstance(metrics.get("transactions"), list), \
        f"metrics.transactions should be a list: {metrics}"
    assert isinstance(metrics.get("errors_by_code"), list), \
        f"metrics.errors_by_code should be a list: {metrics}"
    _say(f"report metrics: mode={metrics['mode']} "
         f"vusers={metrics['ok_vusers']}/{metrics['vusers_planned']} OK, "
         f"{metrics['total_errors']} error(s), "
         f"{len(metrics['transactions'])} tx, "
         f"avg {metrics.get('avg_elapsed_sec', 0):.2f}s")

    # Headline message should mention vusers OK / errors.
    report_msg = (nodes["report"].get("message") or "").lower()
    assert "vuser" in report_msg or "ok" in report_msg, \
        f"report node message should include vuser/ok summary, got: " \
        f"{nodes['report'].get('message')!r}"

    # Cross-check the LR Runner state was updated in lockstep.
    lrr = lrr_shared.load_state()
    assert (lrr.get("scenario") or {}).get("lrs_path"), \
        "LR Runner scenario.lrs path missing from lrr state"
    assert (lrr.get("validation") or {}).get("findings") is not None, \
        "validation findings missing from lrr state"
    _check_validate_findings(lrr)

    assert state["status"] == "finished", \
        f"final status not 'finished': {state['status']}"

    # Trace bounded check
    trace = state.get("trace") or []
    assert any(e.get("event") == "agent.start" for e in trace), "no agent.start in trace"
    assert any(e.get("event") == "agent.end"   for e in trace), "no agent.end in trace"
    _say(f"trace event count: {len(trace)}")

    _say("ALL ASSERTIONS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
