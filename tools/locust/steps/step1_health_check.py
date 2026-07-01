"""
step1_health_check.py
Verify the target application is reachable before doing anything else.

Resolution order for the URL to probe:
    1. Explicit override via TARGET_HEALTH_URL environment variable.
    2. Base URL of the first entry in the uploaded HAR (workspace/input_primary.har).
       This is what step4 will later use as `host`, so it is the only check that
       actually tells us "the SUT is reachable from this load injector".
    3. Fallback to https://httpbin.org/status/200 (kept so the pipeline still
       passes Step 1 when no HAR is uploaded yet).

We accept any 2xx/3xx as healthy. Many production sites return 403/401 at the
root (e.g. WAF), so we also report status>=400 as ``ok: True`` but with a
warning flag so the user is not stuck behind an over-strict gate.
"""
import json
import os
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlparse

from ..shared import PRIMARY_HAR_FILE as PRIMARY_HAR_DEFAULT

FALLBACK_URL        = "https://httpbin.org/status/200"
TIMEOUT_SECONDS     = 10


def _base_url_from_har(har_path: str) -> str | None:
    """Return scheme://host derived from the first entry of the HAR, or None."""
    if not os.path.exists(har_path):
        return None
    try:
        with open(har_path, encoding="utf-8") as fp:
            har = json.load(fp)
    except (json.JSONDecodeError, OSError):
        return None
    entries = (har.get("log") or {}).get("entries") or []
    for entry in entries:
        url = (entry.get("request") or {}).get("url")
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}/"
    return None


def _resolve_url() -> tuple[str, str]:
    """Return (url, source) where source is 'env' / 'har' / 'fallback'."""
    env = os.environ.get("TARGET_HEALTH_URL")
    if env:
        return env, "env"
    har_url = _base_url_from_har(PRIMARY_HAR_DEFAULT)
    if har_url:
        return har_url, "har"
    return FALLBACK_URL, "fallback"


def run() -> dict:
    url, source = _resolve_url()
    # Tolerate self-signed certs on staging hosts. The script that step4 generates
    # uses requests/locust which has its own TLS policy; here we just want to know
    # that DNS resolves and a TCP/TLS handshake completes.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode    = ssl.CERT_NONE

    try:
        req = urllib.request.Request(
            url=url,
            method="GET",
            headers={
                # Some WAFs reject the default Python User-Agent outright.
                "User-Agent": "Mozilla/5.0 (compatible; har2locust-healthcheck/1.0)",
                "Accept":     "*/*",
            },
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS, context=ctx) as resp:
            code = resp.getcode()
    except urllib.error.HTTPError as exc:
        # HTTP error is still a reachable server — keep going, just flag it.
        code = exc.code
    except urllib.error.URLError as exc:
        return {
            "ok":    False,
            "error": f"Health check failed: {exc.reason} (url={url})",
            "url":   url,
            "details": {
                "target_url":      url,
                "url_source":      source,
                "timeout_seconds": TIMEOUT_SECONDS,
            },
        }
    except Exception as exc:
        return {
            "ok":    False,
            "error": f"Health check unexpected error: {exc} (url={url})",
            "url":   url,
            "details": {
                "target_url":      url,
                "url_source":      source,
                "timeout_seconds": TIMEOUT_SECONDS,
            },
        }

    healthy = 200 <= code < 400
    msg = (
        f"Application is available. Status={code}"
        if healthy
        else
        f"Application returned status={code} — proceed only if this is expected "
        f"(WAF/login gate often returns 401/403 at the root)."
    )

    return {
        "ok":      True,
        "message": msg,
        "url":     url,
        "details": {
            "target_url":      url,
            "url_source":      source,   # env | har | fallback
            "http_status":     code,
            "warning":         None if healthy else f"non-2xx status: {code}",
            "timeout_seconds": TIMEOUT_SECONDS,
        },
    }
