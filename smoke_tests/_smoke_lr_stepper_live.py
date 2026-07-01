"""Live-fire smoke for the stepper assets.

Boots an actual server.AppHandler in a background thread on a free
port, fetches each route the stepper depends on, and checks the
content-types and bytes match the on-disk files. This catches:

  * The /static/ allowlist not being wired into do_GET
  * Wrong Content-Type (would break stylesheet / script execution
    in strict-MIME browsers)
  * The on-disk file being shadowed by a route higher in the chain

Runs in ~2s. Doesn't need any LoadRunner binaries.
"""

from __future__ import annotations

import http.client
import os
import socket
import sys
import threading
import time
from http.server import HTTPServer
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import server  # noqa: E402


def _say(msg: str) -> None:
    print(f"[stepper-live] {msg}", flush=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _start_server(port: int) -> HTTPServer:
    httpd = HTTPServer(("127.0.0.1", port), server.AppHandler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    # Brief settle so the first connect doesn't race the listener.
    time.sleep(0.1)
    return httpd


def _get(port: int, path: str) -> tuple[int, dict, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path)
    resp = conn.getresponse()
    body = resp.read()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, headers, body


def main() -> int:
    port = _free_port()
    _say(f"booting AppHandler on 127.0.0.1:{port}")
    httpd = _start_server(port)
    try:
        # ── Asset 1: lr_stepper.css ────────────────────────────────
        _say("GET /static/lr_stepper.css")
        status, hdrs, body = _get(port, "/static/lr_stepper.css")
        assert status == 200, f"  expected 200, got {status}"
        ctype = hdrs.get("content-type", "")
        assert "text/css" in ctype, f"  wrong content-type: {ctype!r}"
        on_disk = _read(os.path.join(HERE, "static", "lr_stepper.css"))
        assert body == on_disk, "  served bytes don't match on-disk file"
        _say(f"  ok — {len(body)} bytes, content-type={ctype!r}")

        # ── Asset 2: lr_stepper.js ─────────────────────────────────
        _say("GET /static/lr_stepper.js")
        status, hdrs, body = _get(port, "/static/lr_stepper.js")
        assert status == 200, f"  expected 200, got {status}"
        ctype = hdrs.get("content-type", "")
        assert "javascript" in ctype, f"  wrong content-type: {ctype!r}"
        on_disk = _read(os.path.join(HERE, "static", "lr_stepper.js"))
        assert body == on_disk, "  served bytes don't match on-disk file"
        _say(f"  ok — {len(body)} bytes, content-type={ctype!r}")

        # ── Path traversal guard ───────────────────────────────────
        # The allowlist must reject anything that isn't an exact match.
        # If a future refactor swaps to a generic /static/<x> mount
        # without sanitisation, this test will fail loudly.
        _say("GET /static/landing.html (must NOT leak)")
        status, _, _ = _get(port, "/static/landing.html")
        assert status == 404, (
            f"  expected 404 for non-allowlisted asset, got {status} — "
            "path traversal regression?"
        )
        _say("  ok — non-allowlisted /static/* paths return 404")

        # ── Pipeline page still loads ──────────────────────────────
        # (Belt-and-braces: confirms the route table didn't get
        # hijacked by the new /static/ prefix check.)
        _say("GET /tools/lr-pipeline (must still serve HTML)")
        status, hdrs, body = _get(port, "/tools/lr-pipeline")
        assert status == 200, f"  expected 200, got {status}"
        assert b'id="lrStepperMount"' in body, (
            "  Pipeline page no longer contains the stepper mount div"
        )
        _say(f"  ok — Pipeline HTML served ({len(body)} bytes) with stepper mount")

        _say("ALL OK — live-fire stepper smoke passed")
        return 0
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    sys.exit(main())
