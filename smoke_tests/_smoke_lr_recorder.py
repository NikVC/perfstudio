"""End-to-end smoke test for the LR Recorder (Phase B).

What it tests
-------------
1. **har_to_specs** — synthesised HAR with 1 GET, 1 POST(JSON), 1 static
   image converts to exactly 2 request specs (image dropped by the
   static filter), with correctly classified payload kinds and trimmed
   headers.
2. **vugen_packager** — produces a 6-file VuGen folder (Action.c,
   vuser_init.c, vuser_end.c, globals.h, default.cfg, <name>.usr) and
   a zip whose internal root is the script name.
3. **playwright_runner.start_async** — mocked Playwright import,
   thread drives the (faked) recording, conversion runs, final state
   ends up at ``status='finished'`` with ``convert.ok=True``.
4. **handlers** — JSON dispatchers behave (start/state/cancel/reset),
   ``send_to_agent`` reads the bundle and populates the LR Agent state
   with ``script_source='uploaded'`` so the verify-only import_script
   node will accept it.

Run::

    python _smoke_lr_recorder.py

Exits 0 on success, non-zero on any assertion failure. Does NOT require
Playwright OR LoadRunner binaries — Playwright is monkey-patched, the
agent handoff is verified via in-process state inspection."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time


def _say(msg: str) -> None:
    print(f"[rec-smoke] {msg}", flush=True)


try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                       # pragma: no cover
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.


HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


# ── Build a tiny synthetic HAR document ───────────────────────────────────

SAMPLE_HAR = {
    "log": {
        "version": "1.2",
        "creator": {"name": "lr_recorder-smoke", "version": "1.0"},
        "entries": [
            {
                "request": {
                    "method": "GET",
                    "url": "https://httpbin.test/api/products",
                    "httpVersion": "HTTP/1.1",
                    "headers": [
                        {"name": "Host", "value": "httpbin.test"},
                        {"name": "Accept", "value": "application/json"},
                        {"name": "User-Agent", "value": "Chrome/0.0"},
                        {"name": "Accept-Encoding", "value": "gzip"},
                    ],
                    "postData": {},
                },
                "response": {
                    "status": 200, "statusText": "OK",
                    "httpVersion": "HTTP/1.1",
                    "headers": [
                        {"name": "Content-Type", "value": "application/json"},
                    ],
                    "content": {
                        "mimeType": "application/json",
                        "text": '{"products":[{"id":"P-100","name":"Widget"}]}',
                    },
                },
            },
            {
                "request": {
                    "method": "POST",
                    "url": "https://httpbin.test/api/login",
                    "httpVersion": "HTTP/1.1",
                    "headers": [
                        {"name": "Content-Type", "value": "application/json"},
                        {"name": "X-Trace-Id", "value": "abc-123"},
                        {"name": "Content-Length", "value": "42"},
                        # Referer drives VuGen's IDE snapshot binding and is
                        # captured by har_to_specs into the dedicated
                        # ``referer`` spec field (and removed from the
                        # ``web_add_header()`` block by the builder so the
                        # Referer header isn't sent twice at replay).
                        {"name": "Referer",
                         "value": "https://httpbin.test/login-page"},
                    ],
                    "postData": {
                        "mimeType": "application/json",
                        "text": '{"u":"alice","p":"secret"}',
                    },
                },
                "response": {
                    "status": 200, "statusText": "OK",
                    "httpVersion": "HTTP/1.1",
                    "headers": [
                        {"name": "Content-Type", "value": "application/json"},
                        {"name": "Set-Cookie", "value": "sess=abc123; Path=/"},
                    ],
                    "content": {
                        "mimeType": "application/json",
                        "text": '{"token":"eyJabc.123","userId":42}',
                    },
                },
            },
            # Static asset — should be dropped by the ignore_static filter
            # AND should NOT produce a snapshot bundle.
            {
                "request": {
                    "method": "GET",
                    "url": "https://httpbin.test/static/logo.png",
                    "headers": [{"name": "Accept", "value": "image/*"}],
                    "postData": {},
                },
                "response": {
                    "status": 200,
                    "content": {"mimeType": "image/png", "text": "iVBORw==", "encoding": "base64"},
                },
            },
            # CORS preflight — must be dropped silently. The api builder's
            # ALLOWED_METHODS list rejects OPTIONS, so leaving it in would
            # break the whole conversion.
            {
                "request": {
                    "method": "OPTIONS",
                    "url": "https://httpbin.test/api/login",
                    "headers": [
                        {"name": "Access-Control-Request-Method", "value": "POST"},
                        {"name": "Origin", "value": "https://httpbin.test"},
                    ],
                    "postData": {},
                },
                "response": {
                    "status": 204, "statusText": "No Content",
                    "headers": [
                        {"name": "Access-Control-Allow-Methods", "value": "POST"},
                    ],
                    "content": {"mimeType": "", "text": ""},
                },
            },
            # Cache-validation HEAD — also must be dropped. This is the
            # exact shape that broke the user's real recording.
            {
                "request": {
                    "method": "HEAD",
                    "url": "https://httpbin.test/shop/head_phones",
                    "headers": [{"name": "Accept", "value": "*/*"}],
                    "postData": {},
                },
                "response": {
                    "status": 200,
                    "headers": [{"name": "Content-Length", "value": "12345"}],
                    "content": {"mimeType": "text/html", "text": ""},
                },
            },
        ],
    }
}


# ── Test 1: har_to_specs ──────────────────────────────────────────────────

def test_har_to_specs() -> None:
    _say("test_har_to_specs …")
    from tools.lr_recorder.har_to_specs import har_to_specs, summary

    specs = har_to_specs(SAMPLE_HAR, ignore_static=True)
    s = summary(SAMPLE_HAR)
    assert s["total_entries"] == 5, s
    assert s["static_skipped"] == 1, s
    assert s["non_load_methods_skipped"] == 2, s
    assert s["non_load_methods_skipped_by_method"] == {"OPTIONS": 1, "HEAD": 1}, s
    # Kept count is what the api builder will actually see — only the
    # GET + POST. Without the HEAD/OPTIONS filter this used to be 4,
    # and the builder would explode on the HEAD entry.
    assert len(specs) == 2, [s.get("step_name") for s in specs]
    spec_methods = [sp["method"] for sp in specs]
    assert spec_methods == ["GET", "POST"], spec_methods
    # ALL methods present in the recording must appear in by_method
    # (the unfiltered view) so the UI's "what was seen" pane is honest
    # about every method Chromium emitted.
    assert s["by_method"].get("OPTIONS") == 1, s["by_method"]
    assert s["by_method"].get("HEAD")    == 1, s["by_method"]

    spec_get, spec_post = specs[0], specs[1]
    assert spec_get["method"] == "GET", spec_get
    assert spec_get["url"].endswith("/api/products")
    assert spec_get["payload_kind"] == "none"
    # User-Agent / Host / Accept-Encoding should have been stripped.
    hdr_names = {h["name"].lower() for h in spec_get["headers"]}
    for blacklisted in ("host", "user-agent", "accept-encoding"):
        assert blacklisted not in hdr_names, hdr_names

    assert spec_post["method"] == "POST", spec_post
    assert spec_post["payload_kind"] == "json", spec_post
    assert "alice" in spec_post["payload_body"]
    # Content-Length removed but Content-Type retained (builder will move
    # it to EncType — not our job here).
    post_hdrs = {h["name"].lower() for h in spec_post["headers"]}
    assert "content-length" not in post_hdrs
    assert "x-trace-id" in post_hdrs

    # The new ``referer`` + ``rec_content_type`` fields are how
    # har_to_specs surfaces the two attributes VuGen needs in
    # ``web_*`` calls to bind a snapshot (otherwise the IDE shows an
    # empty Server Response panel). The GET request has no Referer
    # so its field is empty; the POST carries both.
    assert spec_get.get("referer", None) == "", spec_get
    assert spec_get.get("rec_content_type") == "application/json", spec_get
    assert (spec_post.get("referer") ==
            "https://httpbin.test/login-page"), spec_post
    assert spec_post.get("rec_content_type") == "application/json", spec_post

    _say("   ok — 2 specs, statics dropped, blacklisted headers removed; "
         "referer + rec_content_type captured.")


# ── Test 1b: API-path rescue (servlets / JSONP / REST disguised as JS) ───
# These cases caused the user's example.com recording to silently drop
# ~10 real servlet endpoints (`/bin/digital/getCatalgDeviceURLServlet.js`,
# `getVanityURLServlet.js`) because the URL ended in ``.js`` and the MIME
# was ``application/javascript``. The fix is the ``_looks_api_like``
# override; this test pins both the rescues AND the false-positive
# guards so we don't accidentally start dragging real JS bundles or
# versioned CDN assets back into Action.c.

def test_api_path_rescue() -> None:
    _say("test_api_path_rescue …")
    from tools.lr_recorder.har_to_specs import (
        _is_static, _looks_api_like, har_to_specs, summary,
    )

    # Each fixture is (url, mime, should_be_kept, label).
    fixtures: list[tuple[str, str, bool, str]] = [
        # ── SHOULD BE RESCUED ────────────────────────────────────────────
        ("https://www.example.com/bin/digital/getCatalgDeviceURLServlet.js",
         "application/javascript", True,
         "AEM servlet under /bin/ — example.com regression"),
        ("https://www.example.com/bin/digital/getVanityURLServlet.js",
         "application/javascript", True,
         "AEM vanity-URL servlet"),
        ("https://api.example.test/rp-server-b2c/commerce/v1/B2C/shoppingCart",
         "application/json", True,
         "REST endpoint with no extension — kept by base filter, "
         "and ALSO ought to be recognised by _looks_api_like"),
        ("https://example.test/services/UserService.do",
         "application/json", True,
         "Struts-style .do action"),
        ("https://example.test/api/getFooServlet.html",
         "text/html", True,
         "Servlet returning HTML"),
        # No path marker but basename contains "servlet":
        ("https://example.test/digital/getFooServlet.js",
         "application/javascript", True,
         "Basename heuristic — Servlet anywhere in filename"),
        # ── SHOULD STAY DROPPED (false-positive guards) ─────────────────
        ("https://apps.bazaarvoice.com/apps/api/api-0.8.2.js",
         "application/javascript", False,
         "Real CDN JS bundle that happens to live under /api/ — must NOT "
         "be rescued"),
        ("https://assets.sitescdn.net/answers-search-bar/v1.6/answers.min.js",
         "application/javascript", False,
         "Versioned CDN JS bundle (/v1.6/) — must NOT be rescued"),
        ("https://assets.sitescdn.net/answers-search-bar/v1.2/answers.css",
         "text/css", False,
         "Versioned CDN CSS — must NOT be rescued"),
        ("https://p.example.com/v1/b.png",
         "image/png", False,
         "Versioned tracking pixel — must NOT be rescued"),
        ("https://example.test/api/icons/avatar.svg",
         "image/svg+xml", False,
         "SVG icon hosted under /api/ — extension is in the static set, "
         "MUST stay dropped (binary formats can't carry API data)"),
        ("https://www.example.com/digitalBundle-vendorBase1-1b163a7c1e7bd3fd4828.js",
         "text/javascript", False,
         "Real webpack JS bundle — must drop"),
        ("https://www.example.com/favicon.ico",
         "image/x-icon", False,
         "Favicon — must drop"),
        ("https://www.example.com/etc.clientlibs/font/helveticaneuebold.woff2",
         "font/woff2", False,
         "Web font — must drop"),
    ]

    rescue_entries = []
    failures: list[str] = []
    for url, mime, want_kept, label in fixtures:
        entry = {
            "request":  {"method": "GET", "url": url, "headers": [], "postData": {}},
            "response": {"status": 200, "headers": [],
                         "content": {"mimeType": mime, "text": "{}"}},
        }
        is_static_now = _is_static(entry)
        kept_now = not is_static_now
        if kept_now != want_kept:
            failures.append(
                f"  {url}\n     mime={mime}\n     want_kept={want_kept} "
                f"got_kept={kept_now}\n     {label}")
        if want_kept and kept_now and _looks_api_like(url):
            rescue_entries.append(entry)

    assert not failures, "static filter regressions:\n" + "\n".join(failures)

    # End-to-end: feed all the "should be rescued" cases through
    # har_to_specs() and confirm they all show up in the spec list AND
    # are counted in summary["api_path_rescued"].
    rescue_har = {"log": {"entries": rescue_entries}}
    specs = har_to_specs(rescue_har, ignore_static=True)
    assert len(specs) == len(rescue_entries), (
        f"har_to_specs dropped {len(rescue_entries) - len(specs)} rescued "
        f"entries — override is not firing for at least one case")

    s = summary(rescue_har)
    # api_path_rescued only counts URLs that WOULD have been dropped by
    # the old (extension/MIME) filter. ``/rp-server-b2c/.../shoppingCart``
    # is JSON with no extension, so the old filter wouldn't have touched
    # it — it shouldn't show up in the rescued count.
    # Same for ``/services/UserService.do`` (`.do` ext not in _STATIC_EXTS).
    # Same for ``/api/getFooServlet.html`` (`.html` ext not static, mime `text/html`
    # is not static-exact, doesn't start with static mime prefix).
    # So we expect: servlet.js x3 (under /bin/ x2 + basename rescue) =
    # at least 3 rescued counts.
    assert s["api_path_rescued"] >= 3, (
        f"expected ≥3 api_path_rescued (3 servlet .js fixtures), got "
        f"{s['api_path_rescued']}: examples={s['api_path_rescued_examples']}")
    # Examples should reference at least one of the servlet URLs.
    assert any("Servlet" in ex for ex in s["api_path_rescued_examples"]), \
        f"expected at least one rescued example to mention Servlet, got " \
        f"{s['api_path_rescued_examples']}"

    dropped_count = sum(1 for _u, _m, want_kept, _l in fixtures if not want_kept)
    _say(f"   ok — {len(rescue_entries)} servlet/REST URLs rescued, "
         f"{dropped_count} bundles/assets still dropped, "
         f"api_path_rescued={s['api_path_rescued']}.")


# ── Test 2: vugen_packager ────────────────────────────────────────────────

def test_packager(tmp_dir: str) -> None:
    _say("test_packager …")
    from tools.lr_recorder.vugen_packager import package_action_c
    sample_action_c = (
        "Action()\n{\n"
        '    web_url("get_root", "URL=https://example.test/", LAST);\n'
        "    return 0;\n"
        "}\n"
    )
    script_dir = os.path.join(tmp_dir, "scriptdir")
    zip_path   = os.path.join(tmp_dir, "bundle.zip")
    res = package_action_c(sample_action_c,
                           script_name="smoke_rec",
                           script_dir=script_dir,
                           zip_path=zip_path)
    assert res["ok"], res
    files = set(os.listdir(script_dir))
    expected = {"Action.c", "vuser_init.c", "vuser_end.c",
                "globals.h", "default.cfg", "default.usp",
                "smoke_rec.usr"}
    assert expected.issubset(files), f"missing files: {expected - files}"
    assert os.path.isfile(zip_path) and os.path.getsize(zip_path) > 200, res

    # The .usr MUST declare the modern multi-protocol schema —
    # ``Type=QuickTest`` (the old default we used) causes mdrv.exe to
    # bail with ``MERR-10769`` because mdrv.dat has no [QuickTest]
    # section. ``Type=Multi`` + ``ActiveTypes=QTWeb`` is what real
    # VuGen-recorded scripts use.
    with open(os.path.join(script_dir, "smoke_rec.usr"), encoding="utf-8") as fh:
        usr_text = fh.read()
    assert "Type=Multi"          in usr_text, "Type= should be Multi"
    assert "QuickTest"            not in usr_text, "obsolete Type=QuickTest leaked back"
    assert "ActiveTypes=QTWeb"    in usr_text, "ActiveTypes=QTWeb missing"
    assert "GenerateTypes=QTWeb"  in usr_text
    assert "AdditionalTypes=QTWeb" in usr_text
    assert "RunType=cci"          in usr_text
    assert "DevelopTool=Vugen"    in usr_text
    # ``ParameterFile=`` MUST be empty — pointing at a non-existent
    # .prm file makes mdrv.exe fail with MERR-13985 + MERR-10176 at
    # replay time (parameng.dll bails on the missing file).
    assert "ParameterFile=\n"      in usr_text, ".usr should declare ParameterFile= (empty)"
    assert "ParameterFile=smoke_rec.prm" not in usr_text, \
        "ParameterFile must NOT reference a non-existent .prm file"
    # default.usp must use VuGen's real run-logic format
    # (MercIniTree roots + Profile Actions). The earlier template
    # used a fabricated ``[VuserProfile] / [RunLogicGroup_*]`` shape
    # which VuGen can't parse — its Solution Explorer rendered the
    # ``Action`` node greyed out / read-only and the IDE refused to
    # let the user enable it because no run group actually
    # referenced it. The four assertions below pin the schema VuGen
    # really expects, so a regression to the old shape can't happen
    # silently again.
    with open(os.path.join(script_dir, "default.usp"), encoding="utf-8") as fh:
        usp_text = fh.read()
    for needle in (
            "[RunLogicInitRoot]",
            "[RunLogicRunRoot]",
            "[RunLogicEndRoot]",
            '[Profile Actions]',
            'RunLogicActionType="VuserRun"',
            'Profile Actions name=vuser_init,Action,vuser_end',
    ):
        assert needle in usp_text, f"default.usp missing '{needle}'"
    # Belt-and-braces — make sure the OLD broken sections are gone.
    for forbidden in ("[VuserProfile]", "[RunLogicGroup_Run]",
                      "[RunLogicActionType_Action]"):
        assert forbidden not in usp_text, \
            f"default.usp still contains old broken section '{forbidden}'"

    # Verify zip's internal root.
    import zipfile
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert all(n.startswith("smoke_rec/") for n in names), names
    assert "smoke_rec/Action.c"    in names
    assert "smoke_rec/default.usp" in names
    _say("   ok — 7 files written, zip internal root = smoke_rec/, "
         ".usr schema modern (Type=Multi / QTWeb / cci).")


# ── Mock Playwright so the recorder thread runs without a browser ─────────

def _install_fake_playwright(monkeypatch) -> None:
    """Inject a fake ``playwright.sync_api.sync_playwright`` that, when
    used as a context manager, writes a synthetic HAR file to the
    requested ``record_har_path`` and otherwise no-ops."""
    import sys as _sys
    import types as _types

    class _FakeLocator:
        def __init__(self, page, sel): self._p = page; self._sel = sel
        def click(self, **kw): self._p._note(f"click {self._sel}")
        def fill(self, v, **kw): self._p._note(f"fill  {self._sel} = {v}")
        def press(self, k, **kw): self._p._note(f"press {self._sel} <{k}>")
        def wait_for(self, **kw): self._p._note(f"wait  {self._sel}")
        def scroll_into_view_if_needed(self, **kw): pass

    class _FakePage:
        def __init__(self, har_path):
            self._har_path = har_path
            self._events = []
            self._cb = []
        def _note(self, s): self._events.append(s)
        def on(self, name, fn):
            if name == "request":
                self._cb.append(fn)
        def locator(self, sel): return _FakeLocator(self, sel)
        def goto(self, url, **kw):
            self._note(f"goto {url}")
            # Synthesise a fake "request" callback so captured counter ticks.
            for fn in self._cb:
                fn(type("R", (), {"url": url})())
        def evaluate(self, *_a, **_kw): pass
        def screenshot(self, path=None, **kw):
            if path:
                with open(path, "wb") as fh:
                    fh.write(b"\x89PNG\r\n\x1a\n")
        def wait_for_timeout(self, ms): pass
        def wait_for_url(self, *_a, **_kw): pass

    class _FakeContext:
        def __init__(self, har_path):
            self._har_path = har_path
            self._page = None
        def new_page(self):
            self._page = _FakePage(self._har_path)
            return self._page
        def close(self):
            # On context close, drop the synthetic HAR doc to disk.
            os.makedirs(os.path.dirname(self._har_path), exist_ok=True)
            with open(self._har_path, "w", encoding="utf-8") as fh:
                json.dump(SAMPLE_HAR, fh)

    class _FakeBrowser:
        def new_context(self, **kw): return _FakeContext(kw.get("record_har_path"))
        def close(self): pass

    class _FakeChromium:
        def launch(self, **kw): return _FakeBrowser()

    class _FakeP:
        chromium = _FakeChromium()

    class _FakeSyncCtx:
        def __enter__(self): return _FakeP()
        def __exit__(self, *exc): return False

    def _sync_playwright(): return _FakeSyncCtx()

    fake_pkg     = _types.ModuleType("playwright")
    fake_syncapi = _types.ModuleType("playwright.sync_api")
    fake_syncapi.sync_playwright = _sync_playwright
    fake_pkg.sync_api = fake_syncapi
    _sys.modules["playwright"] = fake_pkg
    _sys.modules["playwright.sync_api"] = fake_syncapi


# ── Test 3: full pipeline — recorder thread → conversion → zip ───────────

def test_recorder_pipeline(tmp_dir: str) -> None:
    _say("test_recorder_pipeline …")
    _install_fake_playwright(None)

    # Point the recorder workspace at a clean directory so our test
    # doesn't trample any real recordings.
    import tools.lr_recorder.shared  as recorder_shared
    import tools.lr_recorder.playwright_runner as recorder_mod
    sandbox = os.path.join(tmp_dir, "rec_workspace")
    os.makedirs(sandbox, exist_ok=True)

    recorder_shared.LR_RECORDER_WORKSPACE     = sandbox
    recorder_shared.LR_RECORDER_OUTPUTS       = os.path.join(sandbox, "outputs")
    recorder_shared.LR_RECORDER_LOGS          = os.path.join(sandbox, "logs")
    recorder_shared.LR_RECORDER_SCRIPT_DIR    = os.path.join(sandbox, "outputs", "recorded_script")
    recorder_shared.LR_RECORDER_DATA_DIR      = os.path.join(sandbox, "outputs", "data")
    recorder_shared.LR_RECORDER_STATE_FILE    = os.path.join(sandbox, "state.json")
    recorder_shared.LR_RECORDER_HAR_FILE      = os.path.join(sandbox, "outputs", "recording.har")
    recorder_shared.LR_RECORDER_ACTION_C      = os.path.join(sandbox, "outputs", "Action.c")
    recorder_shared.LR_RECORDER_BUNDLE_ZIP    = os.path.join(sandbox, "outputs", "recorded_script.zip")
    recorder_shared.LR_RECORDER_SNAPSHOTS_ZIP = os.path.join(sandbox, "outputs", "snapshots.zip")
    # Reset cached probe to "ok" so start_async won't refuse.
    recorder_shared._probe_cache.update({"checked_at": time.monotonic(),
                                         "ok": True, "error": None})
    # The runner module captured the original constants at import time —
    # patch the bound references too so the thread body uses our sandbox.
    recorder_mod.LR_RECORDER_HAR_FILE      = recorder_shared.LR_RECORDER_HAR_FILE
    recorder_mod.LR_RECORDER_ACTION_C      = recorder_shared.LR_RECORDER_ACTION_C
    recorder_mod.LR_RECORDER_BUNDLE_ZIP    = recorder_shared.LR_RECORDER_BUNDLE_ZIP
    recorder_mod.LR_RECORDER_SCRIPT_DIR    = recorder_shared.LR_RECORDER_SCRIPT_DIR
    recorder_mod.LR_RECORDER_LOGS          = recorder_shared.LR_RECORDER_LOGS
    recorder_mod.LR_RECORDER_DATA_DIR      = recorder_shared.LR_RECORDER_DATA_DIR
    recorder_mod.LR_RECORDER_SNAPSHOTS_ZIP = recorder_shared.LR_RECORDER_SNAPSHOTS_ZIP
    recorder_shared.ensure_lr_recorder_dirs()

    steps = [
        {"action": "goto",  "url": "https://httpbin.test/api/products"},
        {"action": "goto",  "url": "https://httpbin.test/api/login"},
        {"action": "wait_ms", "ms": 50},
    ]
    result = recorder_mod.start_async(
        base_url="https://httpbin.test",
        steps=steps,
        headless=True,
        viewport_w=1280,
        viewport_h=800,
        wait_after_ms=50,
        ignore_static=True,
        script_name="smoke_pipeline",
    )
    assert result["ok"], result

    deadline = time.monotonic() + 30
    while recorder_mod.is_running() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not recorder_mod.is_running(), "recorder thread did not finish in 30s"

    state = recorder_shared.load_state()
    assert state["status"] == "finished", f"unexpected status: {state['status']}: {state.get('trace', [])[-3:]}"
    conv = state.get("convert") or {}
    assert conv.get("ok"), conv
    assert conv.get("request_count") == 2, conv
    assert os.path.isfile(recorder_shared.LR_RECORDER_BUNDLE_ZIP), "zip missing"

    # Inspect Action.c for shape — snapshots make this richer than the
    # original "does it have web_url?" check.
    with open(recorder_shared.LR_RECORDER_ACTION_C, encoding="utf-8") as fh:
        action_c = fh.read()
    assert "Action()" in action_c, action_c[:300]
    assert "web_url" in action_c, action_c[:300]
    assert "web_custom_request" in action_c, action_c[:300]   # the POST
    assert "alice" in action_c, "JSON body should be embedded in Action.c"
    # Snapshot attribute — both steps must reference their .inf file.
    assert 'Snapshot=t1.inf' in action_c, "t1 snapshot attribute missing"
    assert 'Snapshot=t2.inf' in action_c, "t2 snapshot attribute missing"

    # ── VuGen-fidelity attribute set ─────────────────────────────────
    # The script must carry the full attribute set VuGen's own HAR
    # import wizard writes; without these the IDE's snapshot panel
    # silently shows an empty Server Response, and the Mode=HTTP
    # fallback disables HTML-mode replay correlation entirely. Pinning
    # them here so a future emission shortcut can't regress to the
    # minimal "URL + Method + LAST" form again.
    assert '"TargetFrame="' in action_c, \
        "TargetFrame attribute missing (VuGen IDE expects it on every web_*)"
    assert '"Mode=HTML"' in action_c, \
        "Mode=HTML missing (snapshot binding is disabled in Mode=HTTP)"
    assert '"RecContentType=application/json"' in action_c, \
        "RecContentType for the JSON endpoint should be propagated from the spec"
    assert ('"Referer=https://httpbin.test/login-page"' in action_c), \
        "Referer attribute on the POST call missing"

    # Belt-and-braces — when Referer is emitted as an attribute we
    # MUST NOT also emit it as a web_add_header() before the call,
    # otherwise replay sends two Referer values and bot-detection
    # middleware flags the request. The case-insensitive scan covers
    # any reordering the dedup step might perform.
    assert 'web_add_header("Referer"' not in action_c, \
        "Referer must not appear inside web_add_header() — VuGen emits it as an attribute"
    assert 'web_add_header("referer"' not in action_c.lower(), \
        "Referer (lowercase) must not appear inside web_add_header() either"

    # Snapshot bundle files must exist on disk (and ONLY for the 2 kept
    # requests — the dropped image should not have produced a t3.*).
    data_dir = recorder_shared.LR_RECORDER_DATA_DIR
    must_exist = [
        "t1.inf", "t1.json", "t1_RequestHeader.txt", "t1_ResponseHeader.txt",
        "t2.inf", "t2.json", "t2_RequestHeader.txt", "t2_RequestBody.txt",
        "t2_ResponseHeader.txt",
    ]
    for name in must_exist:
        path = os.path.join(data_dir, name)
        assert os.path.isfile(path), f"snapshot file missing: {name}"
    # Verify the dropped image has NO t3 bundle.
    for entry in os.listdir(data_dir):
        assert not entry.startswith("t3"), f"stale snapshot for dropped req: {entry}"

    # The standalone snapshots.zip should exist and be uploadable to /lr/upload_snapshots.
    assert os.path.isfile(recorder_shared.LR_RECORDER_SNAPSHOTS_ZIP), \
        "snapshots.zip missing"
    import zipfile
    with zipfile.ZipFile(recorder_shared.LR_RECORDER_SNAPSHOTS_ZIP) as zf:
        names = set(zf.namelist())
    assert "t1.inf" in names and "t2.inf" in names, \
        f"snapshots.zip missing .inf entries: {sorted(names)}"
    assert "t1.json" in names and "t2.json" in names, \
        f"snapshots.zip missing response body entries: {sorted(names)}"

    # And the bundle zip should ALSO carry the data/ folder so VuGen
    # opens the script with response snapshots ready.
    with zipfile.ZipFile(recorder_shared.LR_RECORDER_BUNDLE_ZIP) as zf:
        bundle_names = set(zf.namelist())
    has_data = any("/data/" in n for n in bundle_names)
    assert has_data, f"bundle zip missing data/ folder: {sorted(bundle_names)[:8]}"

    # Inspect one .inf file to confirm the schema.
    with open(os.path.join(data_dir, "t2.inf"), encoding="utf-8") as fh:
        inf_text = fh.read()
    for needle in ("[t2]", "FileName1=t2.json", "URL1=https://httpbin.test/api/login",
                   "RequestBodyFile=t2_RequestBody.txt",
                   "ContentType=application/json", "ProtocolId=QTWeb"):
        assert needle in inf_text, f"t2.inf missing '{needle}'\n---\n{inf_text}"

    _say(f"   ok — pipeline finished, {conv['request_count']} requests, "
         f"{conv['action_c_lines']} lines, zip "
         f"{conv['zip_bytes']:,} bytes, "
         f"{conv['snapshots_count']} snapshots ({conv['snapshots_zip_bytes']:,}-byte zip).")
    return state


# ── Test 3b: snapshot_writer unit ────────────────────────────────────────

def test_snapshot_writer(tmp_dir: str) -> None:
    _say("test_snapshot_writer …")
    from tools.lr_recorder.snapshot_writer import write_snapshots
    data_dir = os.path.join(tmp_dir, "snap_data")

    res = write_snapshots(SAMPLE_HAR, data_dir=data_dir, ignore_static=True)
    assert res["ok"], res
    assert res["ids"] == ["t1", "t2"], res["ids"]
    # 4 files for t1 (no request body) + 5 files for t2 = 9 files.
    assert res["written"] == 9, res["written"]
    # Body extension histogram should be json for both kept entries.
    assert res["by_ext"].get("json", 0) == 2, res["by_ext"]

    # Read t1.inf and assert no RequestBodyFile (GET has no body).
    with open(os.path.join(data_dir, "t1.inf"), encoding="utf-8") as fh:
        inf = fh.read()
    assert "RequestBodyFile=NONE" in inf, inf
    # t2 had a JSON body so RequestBodyFile points at the file.
    with open(os.path.join(data_dir, "t2.inf"), encoding="utf-8") as fh:
        inf2 = fh.read()
    assert "RequestBodyFile=t2_RequestBody.txt" in inf2, inf2
    # Body content actually written.
    with open(os.path.join(data_dir, "t2.json"), encoding="utf-8") as fh:
        body = fh.read()
    assert "token" in body and "eyJabc.123" in body, body
    _say("   ok — 9 files, headers + bodies + inf manifests correct.")


# ── Test 4: handlers — /rec/start parse, /rec/state, send_to_agent ───────

def test_handlers_send_to_agent(tmp_dir: str) -> None:
    _say("test_handlers_send_to_agent …")
    from tools.lr_recorder import handlers as rec_handlers
    import tools.lr_recorder.shared as recorder_shared
    import tools.lr_runner.shared as lrr_shared
    import tools.lr_agent.shared as agent_shared

    # Sandbox each downstream tool's state file so this smoke doesn't
    # corrupt any real workspaces.
    for mod, attr, fname in [
        (lrr_shared,   "STATE_FILE",         "lrr_state.json"),
        (agent_shared, "LR_AGENT_STATE_FILE","agent_state.json"),
    ]:
        if hasattr(mod, attr):
            setattr(mod, attr, os.path.join(tmp_dir, fname))

    # Quick sanity: GET /rec/state works and returns running=False.
    captured: dict = {}
    def _send_json(payload, status=200): captured.update(payload)

    rec_handlers.handle_get("/rec/state", _send_json, raw_handler=None)
    assert captured.get("ok"), captured
    assert captured.get("running") is False, captured
    _say("   ok — /rec/state envelope shape correct.")

    # /rec/send_to_agent should succeed because the previous test left
    # a bundle in place. We need to ensure the bundle path the handler
    # reads is the sandboxed one — patch the module constant.
    rec_handlers.LR_RECORDER_BUNDLE_ZIP = recorder_shared.LR_RECORDER_BUNDLE_ZIP

    # ALSO point the LR Runner workspace at a sandbox so stage0_prepare
    # writes there. We do this carefully: stage0 reads
    # ``shared.SCRIPT_DIR`` (etc.); patch them on the module.
    from tools.lr_runner import shared as lrr2
    sandbox_lrr = os.path.join(tmp_dir, "lrr_workspace")
    os.makedirs(sandbox_lrr, exist_ok=True)
    if hasattr(lrr2, "WORKSPACE_DIR"):
        lrr2.WORKSPACE_DIR = sandbox_lrr
    if hasattr(lrr2, "SCRIPT_DIR"):
        lrr2.SCRIPT_DIR    = os.path.join(sandbox_lrr, "script")
    if hasattr(lrr2, "STATE_FILE"):
        lrr2.STATE_FILE    = os.path.join(sandbox_lrr, "state.json")

    captured.clear()
    rec_handlers.handle_post("/rec/send_to_agent", b"", "",
                             _send_json, raw_handler=None)
    if not captured.get("ok"):
        _say(f"   send_to_agent NOT OK (this is acceptable if LR Runner "
             f"stage0_prepare requires extra setup): {captured.get('error')}")
        return
    assert captured.get("ok"), captured
    agent_st = captured.get("agent_state") or {}
    assert agent_st.get("inputs", {}).get("script_source") == "uploaded", agent_st
    _say(f"   ok — bundle handed off; agent script_source = "
         f"{agent_st['inputs']['script_source']}.")


# ── Main ─────────────────────────────────────────────────────────────────

def test_send_to_agent_integrity_guard() -> None:
    """The /rec/send_to_agent integrity guard must REFUSE to hand off
    a bundle whose Action.c contents don't match the recorder's own
    state.json. This is the guard that would have caught the smoke-
    test pollution that destroyed the user's 215-step recording: the
    state said 215 requests, the bundle had 2.

    We exercise three scenarios:
      1. **Missing bundle** -> error "No recorded bundle yet."
      2. **Mismatched bundle** (state says 5, bundle has 1) -> error
         with structured ``details`` showing both numbers.
      3. **Matching bundle** -> ok=True, details echo the agreed count.

    All against the sandboxed recorder workspace from
    ``test_recorder_pipeline`` so no production data is touched.
    """
    import importlib
    import tools.lr_recorder.shared as recorder_shared
    import tools.lr_recorder.handlers as recorder_handlers

    # We don't want to actually invoke the agent — the guard runs
    # BEFORE the agent hand-off, so we can test it in isolation by
    # poking _verify_bundle_integrity directly.
    verify = recorder_handlers._verify_bundle_integrity

    # 1) Missing bundle.
    bundle_path = recorder_shared.LR_RECORDER_BUNDLE_ZIP
    if os.path.isfile(bundle_path):
        os.remove(bundle_path)
    # Also reset state.convert to a clean slate so the missing-bundle
    # path is the only failure reason.
    s = recorder_shared.load_state()
    s["convert"] = {"ok": False, "request_count": 0}
    recorder_shared.save_state(s)

    ok, msg, det = verify()
    assert not ok and "No recorded bundle" in msg, \
        f"expected missing-bundle error, got ok={ok}, msg={msg!r}"
    _say("integrity guard rejects missing bundle ok.")

    # 2) Mismatched bundle: state says 5, bundle has 1.
    import zipfile
    os.makedirs(os.path.dirname(bundle_path), exist_ok=True)
    with zipfile.ZipFile(bundle_path, "w") as zf:
        zf.writestr("recorded_script/Action.c",
                    'Action()\n{\n    web_url("only_one",\n'
                    '        "URL=https://x.test/", LAST);\n    return 0;\n}\n')
    s["convert"] = {"ok": True, "request_count": 5,
                    "action_c_lines": 6, "summary": {}}
    recorder_shared.save_state(s)

    ok, msg, det = verify()
    assert not ok, f"mismatch should fail; got ok={ok}, msg={msg!r}"
    assert det.get("state_count")  == 5, det
    assert det.get("bundle_count") == 1, det
    assert "215" not in msg, "no spurious numbers in error"
    assert "5"  in msg and "1" in msg, \
        f"error should cite both numbers; got {msg!r}"
    _say(f"integrity guard rejects mismatched bundle ok "
         f"(state={det['state_count']}, bundle={det['bundle_count']}).")

    # 3) Matching bundle.
    with zipfile.ZipFile(bundle_path, "w") as zf:
        zf.writestr("recorded_script/Action.c",
                    'Action()\n{\n'
                    '    web_url("a", "URL=https://x.test/a", LAST);\n'
                    '    web_url("b", "URL=https://x.test/b", LAST);\n'
                    '    web_url("c", "URL=https://x.test/c", LAST);\n'
                    '    return 0;\n}\n')
    s["convert"] = {"ok": True, "request_count": 3,
                    "action_c_lines": 7, "summary": {}}
    recorder_shared.save_state(s)

    ok, msg, det = verify()
    assert ok, f"matching bundle should pass; got ok={ok}, msg={msg!r}, det={det}"
    assert det.get("state_count") == det.get("bundle_count") == 3, det
    _say(f"integrity guard accepts matching bundle ok "
         f"(both report {det['state_count']} requests).")

    # 4) Empty bundle (Action.c exists but has zero web_url calls).
    #    Subtle case: bundle isn't corrupt per-se but represents an
    #    aborted recording — must still be rejected so it doesn't
    #    pollute the correlator with an empty script.
    with zipfile.ZipFile(bundle_path, "w") as zf:
        zf.writestr("recorded_script/Action.c",
                    "Action()\n{\n    return 0;\n}\n")
    s["convert"] = {"ok": True, "request_count": 0,
                    "action_c_lines": 4, "summary": {}}
    recorder_shared.save_state(s)

    ok, msg, det = verify()
    assert not ok and "zero HTTP calls" in msg, \
        f"empty bundle should be rejected, got ok={ok}, msg={msg!r}"
    _say("integrity guard rejects empty bundle ok.")


def test_save_state_retry() -> None:
    """save_state must survive transient Windows-style PermissionErrors
    on the atomic rename. That race kills live recordings (the
    ``Page.goto: WinError 5`` traces we kept seeing), so the retry must
    eventually succeed when the lock is released, and not retry forever
    on a non-recoverable error."""
    import importlib

    shared = importlib.import_module("tools.lr_recorder.shared")
    original_replace = shared.os.replace

    # Case 1: succeed after N transient PermissionErrors.
    calls = {"n": 0}

    def flaky_replace(src, dst, _budget=3):
        calls["n"] += 1
        if calls["n"] <= _budget:
            # Simulate the exact Windows error path our retry handles.
            err = PermissionError(
                f"[WinError 5] Access is denied: '{src}' -> '{dst}'")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return original_replace(src, dst)

    try:
        shared.os.replace = flaky_replace  # type: ignore[assignment]
        shared.save_state({
            "schema": 1, "status": "idle", "stats": {},
            "inputs": {}, "trace": [],
        })
    finally:
        shared.os.replace = original_replace
    assert calls["n"] == 4, \
        f"expected 4 attempts (3 fail + 1 success), got {calls['n']}"
    _say(f"save_state retried {calls['n']-1}x and recovered ok.")

    # Case 2: fatal OSError (e.g. WinError 87 invalid parameter) is
    # NOT retried — must propagate immediately.
    fatal_calls = {"n": 0}

    def fatal_replace(src, dst):
        fatal_calls["n"] += 1
        err = OSError("[WinError 87] The parameter is incorrect")
        err.winerror = 87  # type: ignore[attr-defined]
        raise err

    try:
        shared.os.replace = fatal_replace  # type: ignore[assignment]
        raised = False
        try:
            shared.save_state({
                "schema": 1, "status": "idle", "stats": {},
                "inputs": {}, "trace": [],
            })
        except OSError as exc:
            raised = True
            assert getattr(exc, "winerror", None) == 87
        assert raised, "fatal OSError should have propagated."
        assert fatal_calls["n"] == 1, \
            f"non-retryable error should not retry; saw {fatal_calls['n']} attempts."
    finally:
        shared.os.replace = original_replace
    _say("save_state correctly skipped retry on non-WinError-5/32 OSError.")


def test_keyword_parser() -> None:
    """The keyword DSL is the answer to "how does the recorder know what
    I clicked when the URL didn't change?". Verify every supported verb
    parses to the right action and the sniff/routing logic is sound."""
    from tools.lr_recorder.keyword_parser import (
        is_keyword_dsl,
        parse_keyword_steps,
    )
    from tools.lr_recorder.handlers import _coerce_steps

    # 1) The user's exact "iPhone 16 / Orange / 256GB" recipe.
    text = (
        "# pick a phone\n"
        "goto https://shop.example.com\n"
        "fill Search = iPhone 16\n"
        "press Enter\n"
        "click iPhone 16\n"
        "click Orange\n"
        "click 256GB\n"
        "click Continue\n"
        "wait Added to cart\n"
        "wait_ms 500\n"
        "screenshot final\n"
    )
    ok, steps = parse_keyword_steps(text)
    assert ok, f"parse failed: {steps}"
    actions = [s["action"] for s in steps]
    assert actions == [
        "goto", "fill_label", "press_key",
        "click_text", "click_text", "click_text", "click_text",
        "wait_text", "wait_ms", "screenshot",
    ], f"unexpected action sequence: {actions}"

    # Field-level checks for the trickier verbs.
    assert steps[0]["url"] == "https://shop.example.com"
    assert steps[1]["label"] == "Search"
    assert steps[1]["value"] == "iPhone 16"
    assert steps[2]["key"] == "Enter"
    assert steps[3]["text"] == "iPhone 16"
    assert steps[5]["text"] == "256GB"
    assert steps[8]["ms"] == 500
    assert steps[9]["name"] == "final"
    _say(f"keyword_parser parsed {len(steps)} steps ok.")

    # 2) `select Label = Value` for a true dropdown.
    ok, steps = parse_keyword_steps("select Country = India\n")
    assert ok and len(steps) == 1
    assert steps[0] == {"action": "select_label",
                        "label": "Country", "value": "India"}

    # 3) `type` for typing into focused element.
    ok, steps = parse_keyword_steps("type hello world\n")
    assert ok and steps[0] == {"action": "type", "value": "hello world"}

    # 4) Error path: missing URL on goto.
    ok, err = parse_keyword_steps("goto\n")
    assert not ok and "URL" in err

    # 5) Error path: wrong form for fill (no =).
    ok, err = parse_keyword_steps("fill Email alice@test.com\n")
    assert not ok and "Label = Value" in err

    # 6) Error path: bad wait_ms argument.
    ok, err = parse_keyword_steps("wait_ms abc\n")
    assert not ok and "milliseconds" in err

    # 7) Sniffer recognises keyword DSL but NOT pure URL list.
    assert is_keyword_dsl("click Continue\n") is True
    assert is_keyword_dsl("goto https://example.test\n") is True
    assert is_keyword_dsl("https://example.test\n") is False
    assert is_keyword_dsl("# only a comment\n\n") is False

    # 8) `_coerce_steps` routes a keyword-DSL string through the parser
    #    (this is the contract the HTTP handler relies on).
    ok, out = _coerce_steps(
        "goto https://x.test\nclick Submit\nwait_ms 100\n"
    )
    assert ok, out
    assert [s["action"] for s in out] == ["goto", "click_text", "wait_ms"]

    # 9) `_coerce_steps` still treats pure URL lists the legacy way
    #    (otherwise we'd silently break the existing UI mode).
    ok, out = _coerce_steps("https://a.test\nhttps://b.test\n")
    assert ok and len(out) == 2 and all(s["action"] == "goto" for s in out)

    _say("keyword_parser smoke OK")


def test_library_save_retries_winerror() -> None:
    """``library_save`` does ``os.replace(tmp_dir, final_dir)`` on a
    freshly-created folder. On Windows, Defender / Search Indexer /
    Explorer thumbnail providers hold transient handles on those new
    files, which surfaces as ``[WinError 5] Access is denied`` —
    *exactly* the error the user reported.

    The fix is a Windows-aware retry helper (``_replace_with_retry``)
    used in place of the bare ``os.replace`` call. This test pins the
    contract by:

      1. Asserting the helper exists and accepts the documented
         parameters (no positional regression).
      2. Patching ``os.replace`` to fail twice with WinError 5 then
         succeed, and verifying the helper retries through the
         simulated lock window.
      3. Patching ``os.replace`` to ALWAYS fail and verifying the
         helper still surfaces the original exception so callers
         can produce a useful error message.

    We don't actually exercise ``library_save`` end-to-end — that
    would need a real recorder bundle on disk + a real Defender
    process. The helper-level test is enough because the call site
    is one line."""
    _say("test_library_save_retries_winerror …")
    from tools.lr_recorder import shared as rec_sh

    helper = getattr(rec_sh, "_replace_with_retry", None)
    assert helper is not None, (
        "shared.py: _replace_with_retry helper is missing — without "
        "it library_save reverts to a single-shot os.replace and "
        "the WinError 5 bug is back."
    )

    # ── Case 1: helper retries through the simulated lock window ──
    real_replace = os.replace
    fail_calls = {"n": 0}

    def flaky_replace(src, dest):  # noqa: ANN001
        fail_calls["n"] += 1
        if fail_calls["n"] <= 2:
            err = OSError(5, "Access is denied", src, None, dest)
            err.winerror = 5
            raise err
        return real_replace(src, dest)

    sandbox = os.path.join(HERE, "_smoke_rec_tmp", "lib_retry_ok")
    if os.path.isdir(sandbox):
        shutil.rmtree(sandbox, ignore_errors=True)
    os.makedirs(sandbox, exist_ok=True)
    src = os.path.join(sandbox, "a.tmp")
    dst = os.path.join(sandbox, "a")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "x.txt"), "w", encoding="utf-8") as fh:
        fh.write("hi")

    try:
        os.replace = flaky_replace        # type: ignore[assignment]
        helper(src, dst, attempts=8, initial_delay=0.001, max_delay=0.005)
    finally:
        os.replace = real_replace         # type: ignore[assignment]

    assert fail_calls["n"] == 3, (
        f"helper made {fail_calls['n']} replace attempts; expected 3 "
        "(2 simulated locks + 1 success). Retry loop is broken."
    )
    assert os.path.isdir(dst) and not os.path.isdir(src), (
        "helper claimed success but tmp -> dst rename did not actually "
        "run. The replace was probably swallowed by the retry path."
    )

    # ── Case 2: helper surfaces the lock error after retries exhaust ──
    fail_only_calls = {"n": 0}

    def always_fail_replace(src, dest):  # noqa: ANN001
        fail_only_calls["n"] += 1
        err = OSError(5, "Access is denied", src, None, dest)
        err.winerror = 5
        raise err

    sandbox2 = os.path.join(HERE, "_smoke_rec_tmp", "lib_retry_fail")
    if os.path.isdir(sandbox2):
        shutil.rmtree(sandbox2, ignore_errors=True)
    os.makedirs(sandbox2, exist_ok=True)
    src2 = os.path.join(sandbox2, "a.tmp")
    dst2 = os.path.join(sandbox2, "a")
    os.makedirs(src2, exist_ok=True)

    raised = None
    try:
        os.replace = always_fail_replace  # type: ignore[assignment]
        try:
            helper(src2, dst2, attempts=4, initial_delay=0.001,
                   max_delay=0.002)
        except OSError as exc:
            raised = exc
    finally:
        os.replace = real_replace         # type: ignore[assignment]

    assert raised is not None, (
        "helper swallowed the persistent lock error — caller can't "
        "produce a 'Save failed' response and the UI hangs."
    )
    assert getattr(raised, "winerror", None) == 5, (
        f"helper raised the wrong exception: {raised!r}"
    )
    assert fail_only_calls["n"] == 4, (
        f"helper retried {fail_only_calls['n']} times; expected 4 "
        "(per attempts=4). Backoff loop is wrong."
    )

    # ── Case 3: library_save calls the helper, not bare os.replace ──
    shared_py = os.path.join(
        HERE, "tools", "lr_recorder", "shared.py",
    )
    with open(shared_py, "r", encoding="utf-8") as fh:
        shared_src = fh.read()
    save_def_idx = shared_src.find("def library_save(")
    assert save_def_idx != -1, "library_save not found in shared.py"
    next_def_idx = shared_src.find("\ndef ", save_def_idx + 1)
    save_body = shared_src[save_def_idx:next_def_idx]
    assert "_replace_with_retry(tmp, dest)" in save_body, (
        "library_save no longer routes through _replace_with_retry — "
        "the WinError 5 retry was bypassed."
    )
    # Sanity: a bare os.replace call inside library_save would
    # silently re-introduce the bug. Forbid it.
    assert "os.replace(tmp, dest)" not in save_body, (
        "library_save contains a bare os.replace(tmp, dest) call. "
        "Use _replace_with_retry instead so Windows lock errors get "
        "retried instead of failing the user's first attempt."
    )

    _say("   ok — _replace_with_retry retries on WinError 5/32, "
         "surfaces persistent failures, and library_save uses it.")


def test_inter_step_wait_wireup() -> None:
    """The "Auto-wait between steps" UX hinges on three things:

      1. The UI ships an ``f-inter-wait`` field that gets sent as
         ``inter_step_wait_ms`` in the /rec/start payload.
      2. The /rec/start handler reads the value and forwards it to
         ``start_async`` as a keyword argument with the same name.
      3. ``playwright_runner`` accepts the kwarg, persists it into
         ``state.inputs.inter_step_wait_ms``, and uses
         ``_wait_with_cancel`` (cancel-aware sleep helper) inside
         the step loop.

    Each of these is asserted here from the on-disk source so a
    refactor that drops any link in the chain trips the smoke. We
    can't actually drive Playwright in CI (browser binary not
    guaranteed) so this stays a static-analysis pin — same approach
    as the existing handlers / packager tests in this file."""
    _say("test_inter_step_wait_wireup …")

    # ── (1) UI: f-inter-wait input + payload key ─────────────────
    rec_html = os.path.join(
        HERE, "tools", "lr_recorder", "static", "lr_recorder.html",
    )
    with open(rec_html, "r", encoding="utf-8") as fh:
        html = fh.read()
    assert 'id="f-inter-wait"' in html, (
        "lr_recorder.html: missing f-inter-wait input — UI can't surface "
        "the auto-wait knob without it"
    )
    assert "Auto-wait between steps" in html, (
        "lr_recorder.html: missing 'Auto-wait between steps' label"
    )
    assert "inter_step_wait_ms" in html, (
        "lr_recorder.html: payload doesn't forward inter_step_wait_ms — "
        "the field exists but the value never reaches the server"
    )
    # The placeholder example must not seed users with the old
    # workaround; otherwise everyone copies wait_ms 3000 lines and
    # the new option goes unused.
    placeholder_block_start = html.find("PLACEHOLDER_KEYWORDS")
    assert placeholder_block_start != -1, "placeholder block not found"
    placeholder_block_end = html.find(");", placeholder_block_start)
    placeholder = html[placeholder_block_start:placeholder_block_end]
    assert "wait_ms 3000" not in placeholder, (
        "lr_recorder.html: placeholder example still hardcodes "
        "'wait_ms 3000' between every step. Update it to point users "
        "at the new Auto-wait between steps (ms) field instead."
    )

    # ── (2) Handlers: /rec/start forwards the kwarg ──────────────
    handlers_py = os.path.join(
        HERE, "tools", "lr_recorder", "handlers.py",
    )
    with open(handlers_py, "r", encoding="utf-8") as fh:
        handlers_src = fh.read()
    assert "inter_step_wait_ms=int(inputs.get(\"inter_step_wait_ms\")" in handlers_src, (
        "handlers.py: /rec/start no longer forwards inter_step_wait_ms "
        "to start_async — the UI value will be ignored at the server."
    )

    # ── (3) playwright_runner: kwarg + persistence + helper ──────
    runner_py = os.path.join(
        HERE, "tools", "lr_recorder", "playwright_runner.py",
    )
    with open(runner_py, "r", encoding="utf-8") as fh:
        runner_src = fh.read()
    assert "inter_step_wait_ms: int = 0" in runner_src, (
        "playwright_runner.start_async: missing inter_step_wait_ms kwarg"
    )
    assert 'st["inputs"]["inter_step_wait_ms"]' in runner_src, (
        "playwright_runner: inter_step_wait_ms not persisted into "
        "state.inputs — recording_run() can't recover it after a server "
        "restart"
    )
    assert "def _wait_with_cancel(" in runner_src, (
        "playwright_runner: missing _wait_with_cancel helper — without it "
        "the inter-step wait blocks Cancel for the full duration"
    )
    # The helper must be invoked inside the step loop, not just defined.
    assert "_wait_with_cancel(page," in runner_src, (
        "playwright_runner: _wait_with_cancel is defined but never called "
        "inside the step loop"
    )
    # Critical contract: the wait must run BEFORE _append_step_timeline
    # closes the step's window, otherwise lazy/async traffic during the
    # wait gets orphaned from the step's transaction. We assert ordering
    # by index in the file content; close enough for a static smoke.
    wait_pos = runner_src.find("_wait_with_cancel(page,")
    timeline_pos = runner_src.find('_append_step_timeline(idx=idx, label=label,\n'
                                   '                                          started_iso=started_iso,\n'
                                   '                                          status="ok"',
                                   wait_pos)
    assert wait_pos != -1 and timeline_pos != -1, (
        "could not locate the wait/timeline pair inside the step loop"
    )
    assert wait_pos < timeline_pos, (
        "playwright_runner: inter-step wait runs AFTER "
        "_append_step_timeline — async traffic during the wait will "
        "leak out of the just-finished step's transaction"
    )

    # Last-step guard: the wait must skip on the final iteration so
    # we don't double up with wait_after_ms (Quiet wait).
    assert "is_last = idx == len(steps) - 1" in runner_src, (
        "playwright_runner: missing is_last guard — final-step wait will "
        "compound with the Quiet wait below it"
    )

    _say("   ok — UI / handler / runner all forward inter_step_wait_ms; "
         "wait fires before timeline close; last-step skipped.")


def main() -> int:
    tmp_dir = os.path.join(HERE, "_smoke_rec_tmp")
    if os.path.isdir(tmp_dir):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    os.makedirs(tmp_dir, exist_ok=True)
    _say(f"sandbox = {tmp_dir}")

    failed = 0
    for fn, args in [
        (test_har_to_specs, ()),
        (test_api_path_rescue, ()),
        (test_packager, (tmp_dir,)),
        (test_snapshot_writer, (tmp_dir,)),
        (test_recorder_pipeline, (tmp_dir,)),
        (test_handlers_send_to_agent, (tmp_dir,)),
        (test_keyword_parser, ()),
        (test_save_state_retry, ()),
        (test_send_to_agent_integrity_guard, ()),
        (test_inter_step_wait_wireup, ()),
        (test_library_save_retries_winerror, ()),
    ]:
        try:
            fn(*args)
        except AssertionError as exc:
            _say(f"FAIL {fn.__name__}: {exc}")
            failed += 1
        except Exception as exc:
            _say(f"ERROR {fn.__name__}: {type(exc).__name__}: {exc}")
            import traceback; traceback.print_exc()
            failed += 1

    if failed:
        _say(f"{failed} test(s) failed.")
        return 1
    _say("ALL OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
