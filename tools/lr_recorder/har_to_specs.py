"""HAR → request-spec converter.

Bridges the recorded HAR file (Playwright's output) and the
``loadrunner_api_builder.builder.build_action_c`` function (which
already knows how to emit valid ``web_url`` / ``web_custom_request``
calls). The bridge is intentionally thin:

  * One HAR ``entry`` becomes one ``spec`` dict.
  * ``spec`` keys mirror the builder's vocabulary: ``method``, ``url``,
    ``headers``, ``payload_kind``, ``payload_body``, ``step_name``.
  * We do NOT correlate dynamic values here — that's still the
    correlation tool's job. This module is a verbatim transcriber.

Design choices
--------------
* **Skip static resources by default.** Recording a single page-load
  produces 50-200 HAR entries; 90% are CSS/images/JS that don't need
  individual ``web_url`` calls (VuGen's ``EXTRARES`` keyword handles
  them in one line — Phase B-3 will add that). For B-2 we just drop
  them via a content-type / extension filter.
* **Skip non-load-meaningful HTTP methods.** Browsers emit ``OPTIONS``
  (CORS preflight) and ``HEAD`` (cache-validation / existence probe)
  requests automatically. VuGen's ``web_url`` doesn't model them
  natively, the LR engine sends preflights itself when the replay
  hits a CORS-protected endpoint, and they don't carry any payload
  the load test needs to replay. Drop them here and count them in
  the summary so the user knows what got excluded — never raise.
* **Trim noisy headers.** Headers VuGen sets automatically (``Host``,
  ``Content-Length``, ``Accept-Encoding``, ``Connection``, etc.)
  are dropped; emitting them confuses the LR engine because it
  rewrites them anyway."""

from __future__ import annotations

import json
import os
import re
from typing import Iterable
from urllib.parse import urlparse


# ── Static-resource detection ──────────────────────────────────────────────
# Filtered by extension (cheap, no body inspection). The MIME-type
# fallback below catches edge cases like URL-rewritten assets.
_STATIC_EXTS = {
    ".css", ".js", ".mjs", ".map",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp", ".avif",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".webm", ".ogg", ".wav",
    ".pdf",
}
_STATIC_MIME_PREFIXES = (
    "image/", "font/", "audio/", "video/",
)
# Specific MIMEs that look textual but are still static assets.
_STATIC_MIMES_EXACT = {
    "text/css", "application/javascript", "application/x-javascript",
    "text/javascript",
}


# ── API-path allow-list (overrides the static filter) ──────────────────────
# Some endpoints LOOK like static assets (URL ends in ``.js``, MIME is
# ``application/javascript``) but are actually servlets / JSONP-style
# APIs hitting application servers. Dropping them silently makes the
# recorded script miss real backend hits that the load test needs.
#
# The override is intentionally CONSERVATIVE — false positives are
# expensive (they pollute the script with JS bundles + asset CDN
# requests, and inflate the script size without adding load-meaningful
# calls). False negatives just bring us back to the pre-fix behaviour.
# We therefore require BOTH:
#
#   1. A high-confidence API marker in the URL path, AND
#   2. An extension that *could* plausibly hide an API response —
#      i.e. ``.js``/``.mjs``/``.json``/``.html``/``.htm``/``.xml``
#      /``.txt`` or no extension at all. We never rescue
#      ``.css``/``.png``/``.svg``/``.woff2``/``.mp4``/etc. because
#      those formats can't carry API data, period.
#
# Markers below are checked as substring matches against the URL path
# (case-insensitive). We deliberately omit weak signals (``/api/``,
# versioned ``/v1/`` paths) because they collide with CDN distribution
# paths for third-party SDKs (Bazaarvoice's ``apps.bazaarvoice.com/
# apps/api/api-0.8.2.js`` is a static file; ``assets.sitescdn.net/
# answers-search-bar/v1.6/answers.min.js`` likewise). Adding those
# back would drag tens of asset-CDN bundles into Action.c.
_API_PATH_MARKERS: tuple[str, ...] = (
    "/bin/",          # AEM/Adobe Experience Manager servlet convention
    "/servlet",       # generic Java EE-style servlet endpoints
    "servlet/",       # ditto, allow the marker as a path segment
    "/rest/",
    "/rpc/",
    "/graphql",
    "/services/",
    "/svc/",
    "/_api/",         # leading-underscore is a strong convention
    "rp-server",      # customer-specific REST gateway (example.com)
)

# ``Servlet`` embedded in the basename of a static-looking URL — AEM /
# Adobe Experience Manager style endpoints (``getCatalgDeviceURLServlet.js``)
# emit JSON wrapped in JS. They are functionally APIs even though the
# URL extension is ``.js``.
_SERVLET_BASENAME_RE = re.compile(r"servlet", re.IGNORECASE)

# Extensions where an override is plausible. Binary / styling / font
# formats CANNOT carry API responses, so we never rescue them — that's
# the single biggest source of false positives in the previous pass.
_API_RESCUEABLE_EXTS = frozenset({
    "",            # no extension at all — almost always an API endpoint
    ".js", ".mjs", # JSONP / servlet-as-JS
    ".json", ".jsonp", ".ndjson",
    ".xml",
    ".html", ".htm",
    ".txt",
    ".do",         # Struts-style action URL
    ".action",     # Spring MVC action mapping
})


def _looks_api_like(url: str) -> bool:
    """Return True when the URL path contains a strong API marker AND
    the URL's extension is one that could plausibly carry API data.

    The dual check (marker + extension) is intentional: a marker alone
    would over-fire on CDN paths like ``apps.bazaarvoice.com/apps/api/
    api-0.8.2.js`` (which IS a real static JS bundle) and asset CDNs
    that publish ``/v1.6/answers.min.js`` style versioned paths. By
    additionally requiring the extension to be one of
    ``_API_RESCUEABLE_EXTS`` we drop those false positives while still
    rescuing AEM servlets (``/bin/.../getFooServlet.js``) and
    extension-less REST endpoints (``/rp-server-b2c/.../shoppingCart``).

    Designed to be cheap — no body inspection, no DNS, just two string
    ops on the URL. The dropper consults this BEFORE the
    extension/MIME check so a rescue-eligible URL survives the filter
    and lands in the generated Action.c.
    """
    if not url:
        return False
    try:
        path = (urlparse(url).path or "").lower()
    except Exception:
        return False
    if not path:
        return False

    # Extension first — cheap reject for binary/style/font assets that
    # cannot carry API data regardless of how the path looks.
    _root, ext = os.path.splitext(path)
    if ext and ext not in _API_RESCUEABLE_EXTS:
        return False

    # Strong path markers (most APIs in the wild hit one of these).
    if any(m in path for m in _API_PATH_MARKERS):
        return True

    # Last-resort heuristic: the basename literally contains "servlet".
    # Catches AEM/Adobe endpoints whose URLs don't sit under ``/bin/``
    # (some sites publish them directly under ``/digital/getFooServlet.js``).
    basename = path.rsplit("/", 1)[-1]
    if basename and _SERVLET_BASENAME_RE.search(basename):
        return True
    return False


# Headers VuGen manages itself. Emitting these confuses replay because
# the LR engine rewrites them based on the request shape. Comparison is
# case-insensitive — header keys are lowercased before lookup.
_HEADER_BLACKLIST = {
    "host", "content-length", "accept-encoding", "connection",
    "transfer-encoding", "keep-alive", "upgrade-insecure-requests",
    "user-agent",      # let LR set this; user can override later if needed
    "cookie",          # VuGen has its own cookie jar — don't double up
    # HTTP/2 pseudo-headers that show up in HAR exports from Chromium:
    ":method", ":scheme", ":authority", ":path",
    # CORS / fetch metadata — replay doesn't need them and they often
    # confuse server-side bot checks.
    "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user",
    "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
}


# Map HAR ``postData.mimeType`` to the builder's ``payload_kind``
# vocabulary. Unknown MIMEs fall back to "raw".
_MIME_TO_PAYLOAD_KIND = {
    "application/json":                "json",
    "application/x-www-form-urlencoded": "form",
    "application/xml":                 "xml",
    "text/xml":                        "xml",
    "text/plain":                      "raw",
}


# HTTP methods we deliberately drop from the spec list before handing
# off to the api builder. Tracked alongside the static-skip count so
# the summary can show "8 preflight skipped" alongside "31 static skipped".
#
# * ``OPTIONS`` — CORS preflight, automatically issued by the browser
#                 before cross-origin POSTs/PUTs etc. LR's web engine
#                 issues these on its own when needed; the user's
#                 script shouldn't try to replay them explicitly.
# * ``HEAD``    — cache validation / existence probe. No body, no
#                 effect, and VuGen's web_url() doesn't take a method
#                 override — using web_custom_request() for these
#                 would inflate the script without adding signal.
_NON_LOAD_METHODS = frozenset(("OPTIONS", "HEAD"))


def _is_static(entry: dict) -> bool:
    """Best-effort filter — drop entries that are clearly static
    resources VuGen doesn't need a dedicated step for.

    The static check runs *after* an API-path override so that endpoints
    masquerading as static files (e.g. servlets ending in ``.js``,
    JSONP responses with ``application/javascript`` MIME) survive the
    filter. Without that override, entire backend APIs would silently
    vanish from the recorded script. See ``_looks_api_like`` for the
    marker list."""
    req = entry.get("request") or {}
    url = (req.get("url") or "").lower()

    # API-shaped paths win, even if the extension/MIME looks static.
    if _looks_api_like(url):
        return False

    path = urlparse(url).path
    _root, ext = os.path.splitext(path)
    if ext in _STATIC_EXTS:
        return True

    resp = entry.get("response") or {}
    content = resp.get("content") or {}
    mime = ((content.get("mimeType") or "").split(";")[0]).strip().lower()
    if not mime:
        return False
    if mime in _STATIC_MIMES_EXACT:
        return True
    return any(mime.startswith(p) for p in _STATIC_MIME_PREFIXES)


def _autoname_from_url(method: str, url: str) -> str:
    """Build a short, debuggable step name from the request. The
    builder also has its own autoname helper, but we run ours first
    so the resulting names mention the meaningful path segment, not
    the host. Falls back to the builder's logic for empty paths."""
    try:
        parts = urlparse(url)
    except Exception:
        return f"{method.lower()}_req"
    path = (parts.path or "/").strip("/")
    last = path.rsplit("/", 1)[-1] if path else "root"
    # Strip query, hash, version-numbers-in-path; collapse non-name chars.
    last = re.sub(r"[^A-Za-z0-9_]+", "_", last)[:32].strip("_") or "req"
    return f"{method.lower()}_{last}"


def _classify_payload(post_data: dict) -> tuple[str, str]:
    """Return ``(payload_kind, body)`` for a HAR ``postData`` block.

    HAR represents form bodies in TWO ways: either ``params`` (list of
    name/value) when the browser sent the form pre-encoded, or ``text``
    (raw body) when it didn't. We normalise to ``text`` because the
    builder emits the body verbatim."""
    if not post_data:
        return "none", ""

    mime = (post_data.get("mimeType") or "").split(";")[0].strip().lower()
    kind = _MIME_TO_PAYLOAD_KIND.get(mime, "raw")

    text = post_data.get("text") or ""
    if not text and post_data.get("params"):
        # Re-encode params into urlencoded text. Browsers usually fill
        # text= already, but Safari/old Chrome HAR exports occasionally
        # only fill params=.
        from urllib.parse import urlencode
        text = urlencode(
            [(p.get("name", ""), p.get("value", ""))
             for p in post_data["params"]]
        )
        kind = "form"

    # Pretty-print JSON for readability of the generated Action.c.
    # Builder will re-prettify too, but doing it here makes the
    # intermediate spec dict nicer to debug.
    if kind == "json" and text:
        try:
            text = json.dumps(json.loads(text), indent=2)
        except Exception:
            # Malformed JSON shouldn't break the conversion — emit raw.
            pass

    return kind, text


def _filter_headers(har_headers: list[dict]) -> list[dict]:
    """Drop the headers VuGen manages itself; keep the rest in the
    order they appeared. Order matters because some servers care
    (e.g. AWS signature canonicalisation)."""
    out: list[dict] = []
    seen: set[str] = set()
    for h in har_headers or []:
        name  = (h.get("name") or "").strip()
        value = (h.get("value") or "")
        if not name:
            continue
        key = name.lower()
        if key.startswith(":") or key in _HEADER_BLACKLIST:
            continue
        # De-dup repeated headers from cookie/set-cookie multi-emits.
        sig = (key, value)
        if sig in seen:
            continue
        seen.add(sig)
        out.append({"name": name, "value": value})
    return out


# ── Public API ─────────────────────────────────────────────────────────────

def _parse_iso(ts: str) -> float:
    """Parse a HAR / Playwright ISO timestamp to a Unix epoch float.

    HAR uses ``"YYYY-MM-DDTHH:MM:SS.sssZ"`` (UTC); our step timeline
    uses ``datetime.isoformat()`` (``+00:00`` suffix). Both are
    handled. Returns ``float('inf')`` for unparseable input so the
    timestamp can be ordered without explicit None-checks downstream
    (an unparseable entry naturally sorts to the end).
    """
    if not ts:
        return float("inf")
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        from datetime import datetime
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return float("inf")


def _bucket_step(epoch: float, timeline: list[dict]) -> dict | None:
    """Return the timeline entry whose ``[started_at, …)`` window covers
    ``epoch``. The "last step started <= entry start" wins so late-fire
    AJAX from step N that completes during step N+1 still gets billed
    against step N — which is what a human would expect from a
    transaction breakdown.

    ``None`` when ``epoch`` predates the FIRST timeline entry; the
    caller can choose to drop those entries (pre-recording chatter)
    or bucket them into a synthetic 'setup' label."""
    if not timeline or epoch == float("inf"):
        return None
    chosen: dict | None = None
    for row in timeline:
        ts = _parse_iso(row.get("started_at") or "")
        if ts == float("inf"):
            continue
        if ts <= epoch:
            chosen = row
        else:
            break
    return chosen


def har_to_specs(har_doc: dict, *,
                 ignore_static: bool = True,
                 step_timeline: list[dict] | None = None) -> list[dict]:
    """Convert a parsed HAR document to a list of request-spec dicts
    in the builder's vocabulary. The returned list can be fed straight
    into ``loadrunner_api_builder.builder.build_action_c`` via::

        build_action_c({"requests": specs})

    Each spec dict has the following shape::

        {
            "step_name":         "post_login",
            "method":            "POST",
            "url":               "https://example.test/api/login",
            "headers":           [{"name": "Accept", "value": "application/json"}, ...],
            "payload_kind":      "json",
            "payload_body":      "{...}",
            "auth":              {"kind": "none"},
            "transaction_name":  "T2_click_Login",   # optional (see below)
            "step_idx":          2,                   # optional (see below)
        }

    ``step_timeline`` is the optional output of the recorder's per-step
    wall-clock log (``state.step_timeline``). When supplied, every spec
    is tagged with the transaction label of the user click that
    triggered it; ``build_action_c`` can then wrap each contiguous run
    of requests in its own ``lr_start_transaction``/``lr_end_transaction``
    so the load-test report shows response time *per UI interaction*
    instead of one giant Action bucket.
    """
    entries = (((har_doc or {}).get("log") or {}).get("entries")) or []
    timeline = step_timeline or []
    specs: list[dict] = []
    seen_names: dict[str, int] = {}

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if ignore_static and _is_static(entry):
            continue

        req = entry.get("request") or {}
        method = (req.get("method") or "GET").upper()
        url    = (req.get("url") or "").strip()
        if not url:
            continue
        # WebSocket handshakes appear in the HAR as ws:// / wss:// URLs.
        # VuGen's web_url() doesn't speak that — it would refuse the URL
        # or worse, send a malformed request. Skip here; the summary
        # already counts WS handshakes separately so the user sees them.
        if url.lower().startswith(("ws://", "wss://")):
            continue
        # Drop non-load-meaningful methods (OPTIONS/HEAD) BEFORE handing
        # off to the api builder — its ALLOWED_METHODS list rejects them,
        # and forcing the user to delete each one by hand defeats the
        # whole point of auto-recording. The summary counts them so the
        # user sees, e.g., "1 preflight (HEAD) skipped".
        if method in _NON_LOAD_METHODS:
            continue

        payload_kind, body = _classify_payload(req.get("postData") or {})
        headers = _filter_headers(req.get("headers") or [])

        # Pull two extra fields the LoadRunner builder needs to emit
        # ``Referer=`` and ``RecContentType=`` as ATTRIBUTES of the
        # ``web_custom_request`` call (not as ``web_add_header()``
        # entries). VuGen's HAR-import wizard writes them this way and
        # the IDE's snapshot panel won't bind a snapshot manifest to a
        # request unless these two attributes are present — this is the
        # reason snapshots showed up after a manual HAR-open but not
        # after our pipeline ran.
        #
        # We capture them from the *original* (unfiltered) headers and
        # the response Content-Type so blacklist trimming of the
        # request header list doesn't lose them. ``referer`` stays as a
        # case-insensitive lookup because Playwright sometimes emits
        # it as ``Referer`` and sometimes lowercase. ``rec_content_type``
        # is the MIME of the *response* (what VuGen recorded coming
        # back from the server) — the request's Content-Type already
        # lives in ``payload_kind``/``EncType``.
        referer = ""
        for h in (req.get("headers") or []):
            name = (h.get("name") or "").strip().lower()
            if name == "referer":
                referer = (h.get("value") or "").strip()
                break

        resp = entry.get("response") or {}
        resp_content = resp.get("content") or {}
        rec_content_type = (
            (resp_content.get("mimeType") or "")
            .split(";", 1)[0]
            .strip()
            .lower()
        )

        step_name = _autoname_from_url(method, url)
        # Disambiguate duplicates: post_login, post_login_2, post_login_3.
        n = seen_names.get(step_name, 0) + 1
        seen_names[step_name] = n
        if n > 1:
            step_name = f"{step_name}_{n}"

        spec: dict = {
            "step_name":         step_name,
            "method":            method,
            "url":               url,
            "headers":           headers,
            "payload_kind":      payload_kind,
            "payload_body":      body,
            "auth":              {"kind": "none"},
            # Optional emission hints — empty string when absent, which
            # the builder treats as "skip this attribute". Empty
            # strings are intentionally kept (rather than dropping the
            # keys) so downstream code can rely on a stable schema.
            "referer":           referer,
            "rec_content_type":  rec_content_type,
        }

        # Transaction attribution. We use the HAR entry's
        # ``startedDateTime`` (the moment the BROWSER sent the request)
        # rather than the response time so a slow API doesn't get
        # billed against whichever step happened to be running when
        # the response finally came back.
        if timeline:
            started = _parse_iso(entry.get("startedDateTime") or "")
            row = _bucket_step(started, timeline)
            if row is not None:
                spec["step_idx"]         = int(row.get("idx", -1))
                spec["transaction_name"] = row.get("label") or ""

        specs.append(spec)

    return specs


def summary(har_doc: dict) -> dict:
    """One-pass stats over a HAR document.

    The richer breakdown (``by_method``, ``hosts``, ``kept_by_kind``,
    ``has_iframes``) exists so the UI can PROVE to the user that the
    recorder picked up iframes, XHR/fetch calls, and cross-host
    backend APIs — not just the top-level URL the user typed.

    Returns::

        {
          "total_entries":   54,
          "static_skipped":  31,
          "non_load_methods_skipped":      2,
          "non_load_methods_skipped_by_method": {"OPTIONS": 1, "HEAD": 1},
          "kept":            21,
          "by_method":       {"GET": 14, "POST": 8, "PUT": 1, "OPTIONS": 1, "HEAD": 1},
          "kept_by_method":  {"GET":  9, "POST": 8, "PUT": 1},
          "kept_by_kind":    {"json": 8, "form": 1, "none": 9},
          "hosts":           ["api.example.com", "auth.example.com", ...],
          "kept_hosts":      [...],
          "has_iframes":     true,
          "websocket_handshakes": 1,
        }
    """
    entries = (((har_doc or {}).get("log") or {}).get("entries")) or []

    total = 0
    static = 0
    # Entries the old "extension/MIME" rule WOULD have dropped but that
    # the API-path override rescued. Counted so the UI can show e.g.
    # "5 servlet endpoint(s) kept (looked static, behave API-like)".
    api_rescued = 0
    api_rescued_examples: list[str] = []
    non_load_skipped = 0
    non_load_by_method: dict[str, int] = {}
    kept = 0
    by_method: dict[str, int] = {}
    kept_by_method: dict[str, int] = {}
    kept_by_kind: dict[str, int] = {}
    hosts: set[str] = set()
    kept_hosts: set[str] = set()
    has_iframes = False
    ws_handshakes = 0

    # HAR exports from Chromium carry per-page entries in ``log.pages``.
    # Anything with a pageref other than the FIRST page is either a
    # popup window OR an iframe loaded later in the session — either
    # way it's evidence the recorder captured more than the top URL.
    pages = (((har_doc or {}).get("log") or {}).get("pages")) or []
    first_pageref = pages[0].get("id") if pages else None

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        total += 1
        req = entry.get("request") or {}
        method = (req.get("method") or "GET").upper()
        url    = (req.get("url") or "")
        try:
            host = urlparse(url).hostname or ""
        except Exception:
            host = ""
        if host:
            hosts.add(host)

        by_method[method] = by_method.get(method, 0) + 1

        # WebSocket handshake — request URL starts ws:// or wss://, or the
        # HAR entry sets resourceType to "websocket". Chromium also marks
        # the entry response as "Switching Protocols" (101).
        rtype = (entry.get("_resourceType") or "").lower()
        is_ws = rtype == "websocket" or url.lower().startswith(("ws://", "wss://"))
        if is_ws:
            ws_handshakes += 1
            continue   # WS is not translated to Action.c; tracked separately

        # Iframe detection. Two heuristics, either is sufficient:
        #   (a) pageref differs from the first page (popup OR subframe page),
        #   (b) Chromium HAR's ``_resourceType`` is "subdocument" — that's
        #       a fresh iframe document request.
        page_ref = entry.get("pageref")
        if (first_pageref and page_ref and page_ref != first_pageref) \
                or rtype in ("subdocument", "sub_frame"):
            has_iframes = True

        if _is_static(entry):
            static += 1
            continue

        # If the API-path override rescued the request from the static
        # filter, surface that in the summary so the user sees why an
        # extension-looking-static URL still landed in Action.c.
        if _looks_api_like(url):
            # Only count it as "rescued" when the extension/MIME alone
            # *would* have flagged it static. Otherwise it's a regular
            # API call that happens to match the marker — not interesting.
            req_path = ""
            try:
                req_path = (urlparse(url).path or "").lower()
            except Exception:
                pass
            _root, ext = os.path.splitext(req_path)
            resp_for_check  = entry.get("response") or {}
            content = resp_for_check.get("content") or {}
            mime = ((content.get("mimeType") or "").split(";")[0]).strip().lower()
            looked_static = (
                ext in _STATIC_EXTS
                or mime in _STATIC_MIMES_EXACT
                or any(mime.startswith(p) for p in _STATIC_MIME_PREFIXES)
            )
            if looked_static:
                api_rescued += 1
                if len(api_rescued_examples) < 5:
                    api_rescued_examples.append(url)

        # Match the spec-builder's filter so the summary counts agree
        # with the actual specs list. Without this, "kept" would be 1
        # higher than the number of requests the builder receives.
        if method in _NON_LOAD_METHODS:
            non_load_skipped += 1
            non_load_by_method[method] = non_load_by_method.get(method, 0) + 1
            continue

        kept += 1
        kept_by_method[method] = kept_by_method.get(method, 0) + 1
        if host:
            kept_hosts.add(host)

        # Classify the kept entry by body kind so the UI can show
        # "8 JSON, 1 form, 9 GET (no body)".
        post = req.get("postData") or {}
        if not post or not (post.get("text") or post.get("params")):
            kept_by_kind["none"] = kept_by_kind.get("none", 0) + 1
        else:
            mime = (post.get("mimeType") or "").split(";")[0].strip().lower()
            kind = _MIME_TO_PAYLOAD_KIND.get(mime, "raw")
            kept_by_kind[kind] = kept_by_kind.get(kind, 0) + 1

    return {
        "total_entries":         total,
        "static_skipped":        static,
        "non_load_methods_skipped":            non_load_skipped,
        "non_load_methods_skipped_by_method":  non_load_by_method,
        # How many static-looking URLs the API-path override rescued.
        # Equivalent to "without this override, we would have dropped
        # N additional servlet/API calls from the script."
        "api_path_rescued":               api_rescued,
        "api_path_rescued_examples":      api_rescued_examples,
        "kept":                  kept,
        "by_method":             by_method,
        "kept_by_method":        kept_by_method,
        "kept_by_kind":          kept_by_kind,
        "hosts":                 sorted(hosts),
        "kept_hosts":            sorted(kept_hosts),
        "has_iframes":           has_iframes,
        "websocket_handshakes":  ws_handshakes,
    }
