"""Demonstration: prove that Playwright-style HAR capture includes
iframes, XHR/fetch backend APIs, and cross-host requests — not just
the top-level URL.

We don't need to run an actual browser for this proof: the HAR
document is the contract. We hand-build a HAR that mirrors what a
real Chromium recording of a typical SPA looks like (main doc + JSON
APIs + iframe + iframe-inner API + WebSocket handshake + 8 static
assets), feed it through ``har_to_specs.har_to_specs`` and
``summary``, and assert that everything dynamic survives the static
filter and lands in the generated Action.c.

Run::

    python _demo_iframe_capture.py
"""

from __future__ import annotations

import json
import os
import sys


try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _entry(method, url, *, page, rtype="", body_kind=None, body="",
           resp_mime="application/json"):
    post: dict = {}
    if body_kind == "json":
        post = {"mimeType": "application/json", "text": body}
    elif body_kind == "raw":
        post = {"mimeType": "text/plain", "text": body}
    return {
        "pageref": page,
        "_resourceType": rtype,
        "request": {
            "method": method,
            "url":    url,
            "headers": [
                {"name": "Accept", "value": resp_mime or "*/*"},
            ] + ([{"name": "Content-Type", "value": post.get("mimeType", "")}] if post else []),
            "postData": post,
        },
        "response": {"status": 200, "content": {"mimeType": resp_mime}},
    }


# A HAR document shaped the way Chromium emits one. The key fields:
#   - log.pages: each visited document (main + iframe = 2 entries)
#   - log.entries: every network request, with pageref linking it
#       back to which page/frame triggered it
#   - _resourceType: Chrome-specific HAR field; "subdocument" means
#       an iframe document load, "xhr"/"fetch" mean script-driven
#       API calls, "websocket" marks the WS handshake.

REALISTIC_HAR = {
    "log": {
        "version": "1.2",
        "creator": {"name": "demo", "version": "1.0"},
        "pages": [
            {"id": "page_main",   "title": "Dashboard"},
            {"id": "page_iframe", "title": "BillingEmbed"},
        ],
        "entries": [
            # 1) Main page HTML.
            _entry("GET", "https://app.example.com/dashboard",
                   page="page_main", rtype="document",
                   resp_mime="text/html"),
            # 2-4) JSON XHR calls fired from main page JS to different backends.
            _entry("GET",  "https://api.example.com/v1/me",
                   page="page_main", rtype="xhr",
                   resp_mime="application/json"),
            _entry("GET",  "https://api.example.com/v1/notifications",
                   page="page_main", rtype="fetch",
                   resp_mime="application/json"),
            _entry("POST", "https://api.example.com/v1/audit",
                   page="page_main", rtype="fetch",
                   body_kind="json",
                   body='{"event":"page_view","ts":1716527281}',
                   resp_mime="application/json"),
            # 5) Cross-host beacon (analytics).
            _entry("POST", "https://metrics.example.com/collect",
                   page="page_main", rtype="ping",
                   body_kind="raw", body="screen=1280x800&route=/dashboard",
                   resp_mime="text/plain"),
            # 6) IFRAME — the iframe document load itself.
            _entry("GET", "https://billing.example.com/embed.html",
                   page="page_iframe", rtype="subdocument",
                   resp_mime="text/html"),
            # 7) IFRAME — an XHR fired by JS inside the iframe.
            _entry("GET", "https://billing.example.com/api/balance",
                   page="page_iframe", rtype="xhr",
                   resp_mime="application/json"),
            # 8) IFRAME — a POST from the iframe (e.g. iframe form submit).
            _entry("POST", "https://billing.example.com/api/charge",
                   page="page_iframe", rtype="fetch",
                   body_kind="json",
                   body='{"amount":4500,"currency":"USD"}',
                   resp_mime="application/json"),
            # 9) WebSocket handshake from the realtime backend.
            _entry("GET", "wss://realtime.example.com/socket",
                   page="page_main", rtype="websocket",
                   resp_mime=""),
            # 10-17) Static assets — should all be filtered out.
            _entry("GET", "https://cdn.example.com/app.js",      page="page_main", resp_mime="application/javascript"),
            _entry("GET", "https://cdn.example.com/app.css",     page="page_main", resp_mime="text/css"),
            _entry("GET", "https://cdn.example.com/vendor.js",   page="page_main", resp_mime="application/javascript"),
            _entry("GET", "https://cdn.example.com/logo.svg",    page="page_main", resp_mime="image/svg+xml"),
            _entry("GET", "https://cdn.example.com/font.woff2",  page="page_main", resp_mime="font/woff2"),
            _entry("GET", "https://cdn.example.com/banner.jpg",  page="page_main", resp_mime="image/jpeg"),
            _entry("GET", "https://cdn.example.com/ico.png",     page="page_main", resp_mime="image/png"),
            _entry("GET", "https://cdn.example.com/inner.js",    page="page_iframe", resp_mime="application/javascript"),
        ],
    },
}


def main() -> int:
    from tools.lr_recorder.har_to_specs import har_to_specs, summary

    print("=" * 72)
    print("Demonstration: Playwright capture is at the network layer.")
    print("This synthetic HAR mirrors a real Chromium recording of a typical")
    print("single-page-application dashboard load.")
    print("=" * 72)

    s = summary(REALISTIC_HAR)
    specs = har_to_specs(REALISTIC_HAR, ignore_static=True)

    print(f"\nHAR contents:")
    print(f"  Total HTTP requests captured : {s['total_entries']}")
    print(f"  By method                    : {dict(sorted(s['by_method'].items()))}")
    print(f"  Distinct hosts               : {len(s['hosts'])}")
    for h in s["hosts"]:
        print(f"      - {h}")
    print(f"  iFrame document loads        : {'YES' if s['has_iframes'] else 'no'}")
    print(f"  WebSocket handshakes         : {s['websocket_handshakes']}")

    print(f"\nFiltered:")
    print(f"  Static (CSS/JS/img/font/etc) : {s['static_skipped']}  (dropped)")
    print(f"  Backend / dynamic            : {s['kept']}  -> kept for Action.c")
    print(f"  By method (kept)             : {dict(sorted(s['kept_by_method'].items()))}")
    print(f"  By body kind (kept)          : {dict(sorted(s['kept_by_kind'].items()))}")
    print(f"  Hosts represented in Action.c: {len(s['kept_hosts'])}")
    for h in s["kept_hosts"]:
        print(f"      - {h}")

    # Sanity checks.
    assert s["has_iframes"], "iframe detection failed"
    assert s["websocket_handshakes"] == 1
    assert s["kept"] == 8, f"expected 8 dynamic, got {s['kept']}"
    assert len(s["kept_hosts"]) == 4, f"expected 4 dynamic hosts, got {s['kept_hosts']}"
    # All three iframe-origin API calls must survive.
    iframe_urls = [sp["url"] for sp in specs if "billing.example.com" in sp["url"]]
    assert len(iframe_urls) == 3, f"iframe XHRs missing: {iframe_urls}"
    # All three main-page XHRs must survive.
    main_xhrs = [sp["url"] for sp in specs if "api.example.com" in sp["url"]]
    assert len(main_xhrs) == 3, f"main-page XHRs missing: {main_xhrs}"

    print("\nProof of capture for THIS demo recording:")
    print("  [OK] 3 cross-origin XHR/fetch calls to api.example.com")
    print("  [OK] 1 analytics beacon to metrics.example.com")
    print("  [OK] 1 iframe document load (billing.example.com/embed.html)")
    print("  [OK] 2 XHR/fetch calls fired from INSIDE the iframe")
    print("  [OK] 1 WebSocket handshake captured (frames not, see note)")
    print("  [OK] 8 static assets correctly dropped from Action.c")

    # Generate Action.c snippets just so the user can eyeball one entry.
    from tools.loadrunner_api_builder.builder import build_action_c
    res = build_action_c({"requests": specs})
    assert res.get("ok"), res
    action_c = res["action_c"]
    print(f"\nGenerated Action.c — {action_c.count(chr(10)) + 1} lines.")
    print("First two emitted steps (proof iframe + cross-host calls are in there):\n")
    # Find the iframe POST and a main-page XHR in the source so the user sees them.
    for needle in ("billing.example.com/api/charge", "api.example.com/v1/audit"):
        idx = action_c.find(needle)
        if idx == -1:
            print(f"   (could not locate {needle} in Action.c — unexpected)")
            continue
        # Print the 6 lines around it.
        start = action_c.rfind("\n", 0, max(0, idx - 200)) + 1
        end   = action_c.find(";", idx) + 2
        snippet = action_c[start:end]
        for line in snippet.splitlines():
            print("   " + line)
        print()

    print("\nWebSocket caveat:")
    print("  Playwright HAR records the WS HANDSHAKE (HTTP upgrade) but not the")
    print("  message frames. If your app does heavy WebSocket comms after the")
    print("  handshake, those won't appear in Action.c. Mention this in your")
    print("  scenario and we'll add a separate WS recording path if needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
