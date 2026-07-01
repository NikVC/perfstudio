"""Playwright-driven recorder.

Runs in a daemon thread, drives a headless Chromium through the
user-supplied step DSL, captures the network into a HAR file, then
post-processes:

   1. HAR  →  request specs   (har_to_specs.har_to_specs)
   2. Specs →  Action.c       (loadrunner_api_builder.builder.build_action_c)
   3. Action.c → VuGen folder (vugen_packager.package_action_c)
   4. Zip ready at workspace/outputs/recorded_script.zip — handed off to
      the LR Agent via its existing /agent/upload_script path.

The HTTP layer just calls ``start_async()`` and returns; the UI polls
``GET /rec/state`` for live progress.

Step DSL
--------
A step is a JSON object with an ``action`` field. Supported actions:

    # Low-level (CSS/text-locator) actions
    {"action": "goto",        "url": "https://…", "wait_until": "load"}
    {"action": "click",       "selector": "css|text=…", "button": "left"}
    {"action": "fill",        "selector": "…", "value": "…"}
    {"action": "press",       "selector": "…", "key": "Enter"}
    {"action": "wait",        "selector": "…", "timeout": 10000}
    {"action": "wait_ms",     "ms": 1000}
    {"action": "wait_url",    "url_contains": "…", "timeout": 10000}
    {"action": "scroll",      "selector": "…"}
    {"action": "screenshot",  "name": "after_login"}   (saved next to HAR)

    # High-level semantic actions (produced by the Keyword DSL)
    {"action": "click_text",   "text": "Continue"}            # get_by_text
    {"action": "fill_label",   "label": "Email", "value": "…"} # get_by_label
    {"action": "select_label", "label": "Country", "value": "India"}
    {"action": "type",         "value": "iPhone 16"}          # types into focused
    {"action": "press_key",    "key": "Enter"}                # global key press
    {"action": "wait_text",    "text": "Success"}             # wait for text

Unknown actions are skipped with a trace warning so the recording
doesn't abort on a typo."""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Callable

from .shared import (
    LR_RECORDER_ACTION_C,
    LR_RECORDER_BUNDLE_ZIP,
    LR_RECORDER_DATA_DIR,
    LR_RECORDER_HAR_FILE,
    LR_RECORDER_LIVE_DIR,
    LR_RECORDER_LIVE_PNG,
    LR_RECORDER_LOGS,
    LR_RECORDER_SCRIPT_DIR,
    LR_RECORDER_SNAPSHOTS_ZIP,
    LR_RECORDER_TRACE_FILE,
    LR_RECORDER_VIDEO_DIR,
    append_trace,
    ensure_lr_recorder_dirs,
    load_state,
    now_iso,
    probe_playwright,
    save_state,
)

# Module-level singletons. Same pattern as tools/lr_agent/runner.py —
# only one recording allowed at a time (a second concurrent browser
# would race on the HAR file).
_lock         = threading.Lock()
_runner_th:   threading.Thread | None = None
_cancel_evt:  threading.Event | None = None


# ── Public API (called from handlers.py) ───────────────────────────────────

def is_running() -> bool:
    with _lock:
        return _runner_th is not None and _runner_th.is_alive()


def retry_convert() -> dict:
    """Public entry point: re-run HAR → Action.c → bundle without
    re-recording. Used by the failure modal's "Retry conversion now"
    button.

    Why this exists
    ---------------
    Recording itself can succeed (HAR file written, all clicks executed)
    while the POST-recording conversion fails with ``WinError 32``
    because Explorer / VuGen / antivirus briefly holds the destination
    zip. The HAR is durable — it sits in the recorder workspace until
    the next run wipes it — so the user shouldn't have to throw away
    a 10-minute recording for a 1-second file lock. This helper picks
    up exactly where ``_convert_and_package`` left off and returns
    the same envelope ``_thread_body`` would have produced.

    Returns
    -------
    ``{"ok": True,  "convert": {...}}``  — conversion succeeded; state
                                           transitions to ``finished``
                                           and the bundle is ready.
    ``{"ok": False, "error": "...", "lock_diagnostic": {...}}``
                                         — failed AGAIN; state stays
                                           ``failed`` with refreshed
                                           diagnostics. UI can ask the
                                           user to close the offending
                                           process and retry once more.
    ``{"ok": False, "error": "no recording on disk to retry"}``
                                         — no HAR file present, user
                                           must re-record.
    """
    from .shared import is_transient_lock_error, diagnose_locked_path  # noqa: PLC0415

    if not os.path.isfile(LR_RECORDER_HAR_FILE):
        return {"ok": False,
                "error": "No HAR file on disk to convert. The recording "
                         "produced no captured output — re-record the "
                         "flow."}

    state = load_state()
    inputs = state.get("inputs") or {}
    script_name   = inputs.get("script_name")   or "recorded_script"
    ignore_static = bool(inputs.get("ignore_static", True))

    state["status"] = "converting"
    append_trace(state, "rec.retry_convert",
                 "Re-running HAR → Action.c after file-lock failure…")
    save_state(state)

    try:
        result = _convert_and_package(state=state,
                                      script_name=script_name,
                                      ignore_static=ignore_static)
    except Exception as exc:
        after = load_state()
        after["status"]   = "failed"
        after["ended_at"] = now_iso()
        after["convert"]  = (after.get("convert") or {})
        after["convert"]["error"] = f"{type(exc).__name__}: {exc}"
        diag: dict = {}
        if is_transient_lock_error(exc):
            diag = diagnose_locked_path(exc)
            after["convert"]["lock_diagnostic"] = diag
            after["convert"]["retryable"]      = True
            append_trace(after, "rec.retry_convert_failed",
                         f"Retry failed (still locked): {exc}",
                         details={"lock_diagnostic": diag})
        else:
            after["convert"]["retryable"] = False
            append_trace(after, "rec.retry_convert_failed",
                         f"Retry failed: {exc}")
        save_state(after)
        return {"ok": False, "error": str(exc), "lock_diagnostic": diag}

    after = load_state()
    after["status"]   = "finished"
    after["ended_at"] = now_iso()
    after["convert"]  = result
    append_trace(after, "rec.retry_convert_ok",
                 f"Retry succeeded — {result.get('request_count', 0)} "
                 f"request(s), {result.get('action_c_lines', 0)} "
                 f"Action.c lines.")
    save_state(after)
    return {"ok": True, "convert": result}


def start_async(*, base_url: str,
                steps: list[dict],
                headless: bool,
                viewport_w: int,
                viewport_h: int,
                wait_after_ms: int,
                ignore_static: bool,
                script_name: str,
                auto_dismiss_consent: bool = True,
                record_trace: bool = True,
                record_video: bool = False,
                wrap_transactions: bool = True,
                inter_step_wait_ms: int = 0) -> dict:
    """Kick off a recording in a background thread. Returns immediately
    with ``{ok, run_id, ...}``. Refuses if a recording is already in
    flight. Refuses if Playwright isn't installed.

    ``auto_dismiss_consent`` (default True) tells the executor to
    look for OneTrust / Cookiebot / TrustArc / Quantcast banners
    after every ``goto`` and click the accept button if found, so
    follow-up user clicks aren't blocked by a modal overlay
    ("subtree intercepts pointer events" timeout). Users who want
    the consent click to be an explicit step in the script can pass
    False from the UI checkbox."""
    with _lock:
        global _runner_th, _cancel_evt
        if _runner_th is not None and _runner_th.is_alive():
            return {"ok": False,
                    "error": "A recording is already in progress. "
                             "Cancel it first or wait for it to finish."}

        probe = probe_playwright()
        if not probe.get("ok"):
            return {"ok": False, "error": probe.get("error") or "Playwright unavailable."}

        ensure_lr_recorder_dirs()

        run_id = "rec_" + time.strftime("%Y%m%d_%H%M%S", time.gmtime())

        # Persist the run config into state so the UI can reflect it.
        st = load_state()
        st["run_id"]      = run_id
        st["status"]      = "recording"
        st["started_at"]  = now_iso()
        st["ended_at"]    = None
        st["inputs"]["base_url"]      = base_url
        st["inputs"]["steps_parsed"]  = steps
        st["inputs"]["headless"]      = bool(headless)
        st["inputs"]["viewport_w"]    = int(viewport_w)
        st["inputs"]["viewport_h"]    = int(viewport_h)
        st["inputs"]["wait_after_ms"] = int(wait_after_ms)
        # Auto-wait inserted by the runner *between* user steps so the
        # user doesn't have to scatter ``wait_ms`` verbs through their
        # DSL just to give SPAs time to settle. Crucially, this wait
        # is NOT a step — it never gets its own transaction name in
        # Action.c, so the report is named after the user's actual
        # action ("click Login") rather than the polluting
        # ``Step N: wait_ms`` we used to see. See ``_do_record`` for
        # the timeline-window placement that ensures lazy network
        # traffic during the wait is attributed to the just-finished
        # step's transaction. 0 = off (preserves old behaviour).
        st["inputs"]["inter_step_wait_ms"] = int(inter_step_wait_ms or 0)
        st["inputs"]["ignore_static"] = bool(ignore_static)
        st["inputs"]["auto_dismiss_consent"] = bool(auto_dismiss_consent)
        st["inputs"]["record_trace"] = bool(record_trace)
        st["inputs"]["record_video"] = bool(record_video)
        st["inputs"]["wrap_transactions"] = bool(wrap_transactions)
        st["stats"] = {"captured_requests": 0, "current_step": None,
                       "current_step_label": None, "har_bytes": 0}
        # Per-step wall-clock boundaries. Populated by ``_append_step_timeline``
        # as the recorder advances. Consumed by ``har_to_specs.py`` to map
        # each HAR entry → the step that triggered it (so the Action.c
        # rewriter can wrap each step in its own lr_start/end_transaction).
        st["step_timeline"] = []
        st["convert"] = {"ok": False, "request_count": 0, "action_c_lines": 0,
                         "bundle_path": None, "warnings": [], "error": None}
        st["artifacts"] = {"trace_path": None, "trace_bytes": 0,
                           "video_path": None, "video_bytes": 0}
        st["playwright_available"] = True
        st["playwright_error"]     = None
        append_trace(st, "rec.start", f"Recording {run_id} starting.",
                     details={"steps": len(steps), "headless": headless,
                              "base_url": base_url})
        save_state(st)

        _cancel_evt = threading.Event()
        _runner_th  = threading.Thread(
            target=_thread_body,
            name=f"lr_recorder_{run_id}",
            kwargs=dict(script_name=script_name,
                        cancel_evt=_cancel_evt),
            daemon=True,
        )
        _runner_th.start()
        return {"ok": True, "run_id": run_id,
                "message": "Recording started.",
                "state": load_state()}


def cancel() -> dict:
    """Set the cancel flag. The recorder thread checks between steps
    and (best-effort) between page events; full mid-step cancel is
    not possible because Playwright's sync API blocks until the
    current action finishes."""
    with _lock:
        if _runner_th is None or not _runner_th.is_alive():
            return {"ok": True, "message": "No recording in flight."}
        if _cancel_evt is not None:
            _cancel_evt.set()
        return {"ok": True, "message": "Cancel requested."}


# ── Consent-banner auto-dismiss ────────────────────────────────────────────
# Cookie/consent overlays (OneTrust, Cookiebot, TrustArc, Quantcast, ...)
# are the single biggest cause of mid-recording timeouts: Playwright
# correctly refuses to click *through* an overlay that intercepts
# pointer events, so the user's first ``click <product>`` step times out
# with a "subtree intercepts pointer events" error. This helper tries
# the well-known accept-button selectors after every navigation and
# dismisses the banner silently. The cookie-banner click itself IS
# recorded (it issues real network calls to the consent API), so the
# load-test script remains realistic.
#
# Selectors are in priority order: vendor-specific IDs first (highly
# reliable), then class-based fallbacks, then a text fallback for the
# long tail. We stop after the first match so a page that uses two
# consent libraries doesn't get spammed with clicks.
_CONSENT_BANNER_SELECTORS: tuple[tuple[str, str], ...] = (
    # OneTrust — by far the most common
    ("css", "#onetrust-accept-btn-handler"),
    ("css", "#accept-recommended-btn-handler"),
    # Cookiebot
    ("css", "#CybotCookiebotDialogBodyButtonAccept"),
    ("css", "#CybotCookiebotDialogBodyLevelButtonAcceptAll"),
    # TrustArc / TRUSTe
    ("css", ".truste-button1"),
    ("css", ".truste-consent-button"),
    # Quantcast Choice
    ("css", ".qc-cmp2-summary-buttons button[mode='primary']"),
    # didomi
    ("css", "#didomi-notice-agree-button"),
    # Termly
    ("css", "#termly-code-snippet-support button.t-accept-all-cookies"),
    ("css", ".t-accept-all-cookies"),
    # Iubenda
    ("css", ".iubenda-cs-accept-btn"),
    ("css", "#iubenda-cs-banner button.iubenda-cs-accept-btn"),
    # Osano
    ("css", ".osano-cm-accept-all"),
    ("css", "button.osano-cm-button--type_accept"),
    # Klaro
    ("css", ".klaro .cm-btn-accept-all"),
    # Usercentrics (UC)
    ("css", "button[data-testid='uc-accept-all-button']"),
    ("css", "#uc-btn-accept-banner"),
    # Sourcepoint (IAB CMP)
    ("css", "button.sp_choice_type_11"),  # "Accept" in sp dialog
    ("css", "button.message-component[title*='Accept' i]"),
    # Civic
    ("css", "button.ccc-notify-accept"),
    ("css", "button#ccc-recommended-settings"),
    # Cookielaw / generic accept buttons by ID/class
    ("css", "button#accept-cookies"),
    ("css", "button.cookie-accept-all"),
    ("css", "button[aria-label*='Accept' i]"),
    ("css", "button[data-cy*='accept' i]"),
    ("css", "button[data-testid*='accept' i]"),
    # Last-resort text-based fallback — Playwright's get_by_role
    # narrows to <button> / <a role="button">, avoiding paragraphs
    # that happen to contain the word "Accept".
    ("text", "Accept All Cookies"),
    ("text", "Accept all cookies"),
    ("text", "Accept all"),
    ("text", "I accept"),
    ("text", "Agree and continue"),
    ("text", "Agree and close"),
    ("text", "Got it"),
    ("text", "OK, got it"),
)


# Generic non-cookie popups: newsletter signup, app-install promo, region
# selector, "are you 18+?", chat widget, "leaving so soon?" exit-intent,
# etc. These don't block the WHOLE page like a cookie banner, but they
# do block clicks on whatever's behind them. Different vendors, so we
# look for the close button by class/aria-label rather than the body.
_GENERIC_POPUP_CLOSE_SELECTORS: tuple[str, ...] = (
    # Klaviyo / Mailchimp / Privy / Sumo style newsletter popups
    "button[aria-label*='Close' i]",
    "button[aria-label*='Dismiss' i]",
    "button[aria-label*='No thanks' i]",
    "button[title*='Close' i]",
    "[role='dialog'] button[aria-label='Close']",
    "[role='alertdialog'] button[aria-label='Close']",
    # Common "X" buttons on overlays
    ".modal-close",
    ".popup-close",
    ".dialog-close",
    "button.close-button",
    "button.close",
    "[data-testid='close-button']",
    "[data-testid='modal-close']",
    "[data-cy='close']",
    # "Maybe later" / "No thanks" CTA fallbacks
    "button.no-thanks",
    "button.maybe-later",
)


def _dismiss_generic_popups(page, *, state: dict, idx: int) -> bool:
    """Close newsletter / region-selector / app-install / age-gate
    style popups that are NOT cookie banners but still block clicks.

    Probes each known close-button selector once with a tight 250ms
    visibility check, then clicks the first visible match. Returns
    True if anything was closed; designed to be cheap and quiet on
    popup-free pages."""
    closed = False
    for sel in _GENERIC_POPUP_CLOSE_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if not loc.is_visible(timeout=250):
                continue
        except Exception:
            continue
        try:
            loc.click(timeout=1000)
            append_trace(state, "rec.popup.dismissed",
                         f"Step {idx}: closed popup via '{sel[:60]}'.")
            closed = True
            # Don't ``return`` immediately — a page may have stacked
            # popups (e.g. newsletter on top of region selector).
        except Exception:
            continue
    return closed

# Overlay/backdrop containers that vendor banners leave in the DOM
# *during* their fade-out animation. Even after the accept button is
# clicked, these elements continue to intercept pointer events for
# 500-1500ms. We explicitly wait for them to be hidden/removed
# before we declare the dismissal complete — otherwise the user's
# next click lands in the same second and gets blocked by the
# tail of the animation.
_CONSENT_OVERLAY_SELECTORS: tuple[str, ...] = (
    "#onetrust-consent-sdk",
    ".onetrust-pc-dark-filter",
    "#onetrust-banner-sdk",
    "#CybotCookiebotDialog",
    "#CybotCookiebotDialogBody",
    ".truste_box_overlay",
    ".truste_overlay",
    "#qc-cmp2-container",
    "#didomi-popup",
    "#didomi-host",
)


def _wait_consent_overlay_gone(page, *, state: dict, idx: int,
                               timeout_ms: int = 5000) -> None:
    """After clicking an accept button, wait for the actual modal
    *overlay* element to be hidden or removed.

    Vendor banners (OneTrust especially) animate their backdrop OUT
    rather than removing it immediately, so for ~1 second after the
    click the dark backdrop ``.onetrust-pc-dark-filter`` is still
    in the DOM intercepting pointer events. Skipping this wait was
    the exact cause of the user's "subtree intercepts pointer events"
    timeout right after an explicit ``click Accept all cookies``."""
    deadline_per_sel = max(500, timeout_ms // max(1, len(_CONSENT_OVERLAY_SELECTORS)))
    for sel in _CONSENT_OVERLAY_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            # ``state='hidden'`` matches either ``display:none``,
            # ``visibility:hidden``, OR the element being removed
            # from the DOM — covers every flavour of exit animation.
            loc.wait_for(state="hidden", timeout=deadline_per_sel)
            append_trace(state, "rec.consent.overlay_gone",
                         f"Step {idx}: overlay '{sel}' is gone.")
        except Exception:
            # Overlay is still hanging around. Not fatal — the next
            # click will retry-with-force if it gets intercepted.
            pass


# Text fragments that almost always identify a cookie/consent button.
# When ``auto_dismiss_consent`` is on AND the auto-dismiss has already
# fired AND the user's manual ``click_text`` matches one of these, we
# skip the step rather than waste 15s clicking a now-invisible div.
_CONSENT_TEXT_KEYWORDS: tuple[str, ...] = (
    "accept all cookies",
    "accept cookies",
    "accept all",
    "i accept",
    "agree and continue",
    "agree and close",
    "agree and proceed",
    "i agree",
    "allow all",
    "allow cookies",
    "cookie settings",
    "manage cookies",
    "consent",
)


def _looks_like_consent_text(text: str) -> bool:
    if not text:
        return False
    t = text.strip().lower()
    return any(kw in t for kw in _CONSENT_TEXT_KEYWORDS)


def _dismiss_consent_banners(page, *, state: dict, idx: int) -> bool:
    """Try each known consent-banner selector and click the first one
    that resolves. Returns True if a banner was dismissed.

    Designed to be CHEAP and SAFE — every locator has a tight timeout
    (~250ms each) so a banner-free page costs <1 second of probe time.
    Errors are swallowed: if the click fails (e.g. the banner is mid-
    animation), we log a trace event and continue — the user's next
    explicit step will fail with the same overlay error and they can
    add a manual ``click Accept All Cookies`` line.

    On a successful dismissal we explicitly wait for the overlay
    container to be hidden before returning. Without that wait, the
    user's NEXT click runs in the same second and is intercepted by
    the still-animating backdrop — exactly what happens on the
    example.com OneTrust integration."""
    for kind, sel in _CONSENT_BANNER_SELECTORS:
        try:
            if kind == "css":
                loc = page.locator(sel).first
            else:
                loc = page.get_by_role("button", name=sel, exact=False).first
            # A short wait — banners typically render <500ms after page
            # load. We don't want to slow down non-banner pages by 15s
            # apiece, so each probe is tight.
            if loc.count() == 0:
                continue
            loc.wait_for(state="visible", timeout=500)
        except Exception:
            continue
        try:
            loc.click(timeout=2000)
            append_trace(state, "rec.consent.dismissed",
                         f"Step {idx}: dismissed consent banner via {kind} "
                         f"selector '{sel[:60]}'.")
            # Critical: wait for the overlay to FULLY disappear before
            # we report success. Animations on OneTrust/Cookiebot can
            # take 1-2 seconds and the dark filter intercepts clicks
            # for the entire duration.
            _wait_consent_overlay_gone(page, state=state, idx=idx)
            # Record success so any later manual ``click "Accept ..."``
            # step can skip itself instead of timing out against the
            # privacy-policy paragraph that still contains that text.
            state["_consent_dismissed"] = True
            return True
        except Exception as exc:
            append_trace(state, "rec.consent.skip",
                         f"Step {idx}: matched consent selector "
                         f"'{sel[:60]}' but click failed ({exc!r}); "
                         f"trying next.")
            continue
    return False


def _nearby_clickable_labels(page, *, want: str, limit: int = 8) -> list[str]:
    """Return up to ``limit`` accessible-name strings of currently
    visible clickable elements (links and buttons), prioritising
    labels that share words with ``want``.

    Used to power "did you mean?" hints when ``click_text`` times
    out — the user gets a list of *what was actually on the page*
    instead of a bare TimeoutError. Site-agnostic: no hard-coded
    selectors, just the standard role queries every page supports."""
    try:
        # Pull every visible link and button label off the page in a
        # single JS round-trip. Doing this in-browser is far cheaper
        # than per-element Playwright probes for a 200-button page.
        labels: list[str] = page.evaluate(
            """() => {
                const out = new Set();
                const seen = (s) => {
                    if (!s) return;
                    const t = s.trim().replace(/\\s+/g, ' ');
                    if (t.length >= 1 && t.length <= 80) out.add(t);
                };
                const isVisible = (el) => {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) return false;
                    const s = window.getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden'
                        && s.opacity !== '0';
                };
                document.querySelectorAll(
                    'a, button, [role=button], [role=link], [role=tab], '
                    + '[role=menuitem], [role=option]'
                ).forEach(el => {
                    if (!isVisible(el)) return;
                    seen(el.getAttribute('aria-label'));
                    seen(el.innerText);
                });
                return Array.from(out);
            }"""
        ) or []
    except Exception:
        labels = []
    want_lc = (want or "").lower()
    want_words = {w for w in want_lc.split() if len(w) >= 3}
    def _score(s: str) -> tuple[int, int]:
        slc = s.lower()
        if want_lc and want_lc in slc:
            return (0, len(s))
        overlap = sum(1 for w in want_words if w in slc)
        return (1 if overlap > 0 else 2, -overlap)
    labels.sort(key=_score)
    return labels[:limit]


def _pre_click_settle(page, *, timeout_ms: int = 2500) -> None:
    """Best-effort 'is the page settled enough to click?' wait.

    Real-world recordings die in two recurring ways even when the
    target locator is correct:

      1. The previous click triggered a navigation that hasn't
         finished — clicking the new locator races against a
         partial-DOM teardown and Playwright times out.
      2. A spinner / fly-out modal is animating in. Our normal
         actionability checks pass (visible + enabled) but the
         element is sliding into position and the synthetic click
         lands one frame early on whatever is behind it.

    A short wait_for_load_state('domcontentloaded') solves (1)
    cheaply, and a tiny `wait_for_load_state('networkidle')` with
    a hard cap solves (2) without paying for the full 30s
    Playwright networkidle timeout on chatty sites that never go
    idle (example.com: hello).

    Failures are swallowed because this is a courtesy wait — if
    it doesn't help, the click that follows will produce the
    real diagnostic. Bounded by ``timeout_ms`` so a 30-step
    recording can't pay 5 minutes here on a site with persistent
    long-poll connections."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except Exception:
        pass
    # networkidle is genuinely fragile on sites with WebSockets /
    # SSE / analytics beacons. We use a tighter cap (half the
    # budget) so a chatty site never blocks the recording.
    try:
        page.wait_for_load_state("networkidle", timeout=max(800, timeout_ms // 2))
    except Exception:
        pass


def _wait_with_cancel(page, ms: int, cancel_evt: threading.Event) -> None:
    """Sleep up to ``ms`` milliseconds, returning early if
    ``cancel_evt`` fires. Polls in 200ms slices so a Cancel click
    doesn't hang the shutdown by the full inter-step wait.

    Uses ``page.wait_for_timeout`` rather than ``time.sleep`` to
    match the existing ``wait_after_ms`` pattern — Playwright's
    sync API needs the event loop to keep pumping during the wait
    so the network capture flushes properly into the HAR. (A bare
    ``time.sleep`` works too in the current sync-Playwright build,
    but the timeout helper is the documented contract and survives
    any future Playwright async-mode swap.)

    A 200ms slice means worst-case cancellation latency is one
    slice — a user clicking Cancel mid-wait gets a response in
    well under a second regardless of how large ``ms`` is."""
    if ms <= 0:
        return
    end = time.monotonic() + (ms / 1000.0)
    while True:
        if cancel_evt.is_set():
            return
        remaining_ms = int((end - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            return
        page.wait_for_timeout(min(200, remaining_ms))


def _append_step_timeline(*, idx: int, label: str, started_iso: str,
                          status: str, state: dict | None = None) -> None:
    """Append one row to ``state["step_timeline"]``.

    The timeline is the ONLY way ``har_to_specs`` can attribute a
    network request to the user click that triggered it: HAR entries
    carry an absolute ``startedDateTime`` but no notion of "the user
    just clicked Continue". We pair this with the recorded label so
    Stage 5 (``build_action_c``) can emit
    ``lr_start_transaction("T0_click_Continue")`` around the right
    sub-set of requests.

    Read-modify-write to keep the timeline accumulating across
    failures: if a step raises mid-flow we still want a partial
    entry so the trace and the transaction wrapping match up. The
    ``ended_at_iso`` is the wall-clock time **right now**, which
    is always after the started_iso even when the step failed.

    ── Race-condition fix (Gap 3 v2) ────────────────────────────────
    ``state`` is the IN-MEMORY copy held by the recording thread.
    Without it we'd only update the on-disk copy via load→append→
    save, and the next ``save_state(thread_state)`` in the main
    loop — which still has an empty ``step_timeline`` — would
    silently clobber the row. By appending to BOTH the disk copy
    AND the caller's in-memory dict we keep them in sync so the
    final ``_convert_and_package`` sees every appended step.
    """
    ended_iso = datetime.now(timezone.utc).isoformat()
    row = {
        "idx":           idx,
        "label":         label,
        "started_at":    started_iso,
        "ended_at":      ended_iso,
        "status":        status,
    }
    # ── Append to caller's in-memory state FIRST. This is the load-
    # bearing line for transaction wrapping: even if the disk write
    # below races / clobbers, the thread's own state object now
    # carries the row, and ``_convert_and_package`` reads from there.
    if isinstance(state, dict):
        timeline = state.setdefault("step_timeline", [])
        timeline.append(row)

    # Then mirror to disk for the UI and for any recovery-path
    # readers (retry_convert, partial-conversion on exception, etc).
    try:
        s = load_state()
    except Exception:
        return
    timeline = s.setdefault("step_timeline", [])
    timeline.append(row)
    try:
        save_state(s)
    except Exception:
        # Same rationale as ``_on_request``'s save_state guard: a
        # cosmetic write failure is never worth aborting a 5-minute
        # capture. The next successful save will catch up.
        pass


def _click_with_overlay_retry(do_click, *, page, state: dict, idx: int,
                              label: str) -> None:
    """Run a click callable with one automatic recovery attempt if a
    consent-banner overlay intercepted the click.

    ``do_click()`` is a closure that performs the actual Playwright
    call (e.g. ``lambda: loc.click(button='left', timeout=15000)``).
    Using a callable lets every caller pass its own action-specific
    parameters (button, force, position) without bloating this
    helper's signature.

    The recovery flow is:
      1. First attempt — normal click, full actionability checks.
      2. On 'subtree intercepts pointer events' OR a plain click
         timeout, try once more after:
           (a) running the consent dismissal probe again (a banner
               may have appeared mid-flow, e.g. a soft re-consent
               prompt after a profile change), and
           (b) waiting up to 5s for any known overlay container to
               disappear.
      3. If that still fails, raise so the user gets the full
         Playwright trace and can fix their script.

    We deliberately do NOT fall back to ``force=True``: forcing a
    click through an overlay would be a *fake* click — the page's
    React handlers wouldn't fire, the AJAX wouldn't go out, and the
    load test would be wrong. Better to fail loudly than silently lie."""
    try:
        do_click()
        return
    except Exception as first_exc:
        msg = str(first_exc)
        looks_like_overlay = (
            "intercepts pointer events" in msg
            or ("Timeout" in msg and "click" in msg.lower())
        )
        if not looks_like_overlay:
            # Frame the failure so the user immediately sees the
            # actual screen state when their click went wrong.
            _capture_live_frame(page, state=state, idx=idx,
                                reason="click_failed")
            _emit_click_hint(page, state=state, idx=idx, want=label)
            raise
        append_trace(state, "rec.click.overlay_retry",
                     f"Step {idx}: click '{label[:60]}' blocked by an "
                     f"overlay; re-running consent dismissal and retrying.")
        # Capture the BLOCKED frame so the user can see exactly what
        # overlay was on screen (cookie banner, modal, loading spinner)
        # without waiting for the recording to finish.
        _capture_live_frame(page, state=state, idx=idx,
                            reason="click_blocked")
        try:
            _dismiss_consent_banners(page, state=state, idx=idx)
            _dismiss_generic_popups(page, state=state, idx=idx)
            _wait_consent_overlay_gone(page, state=state, idx=idx,
                                       timeout_ms=5000)
        except Exception:
            pass
        # Second (and final) attempt.
        try:
            do_click()
        except Exception:
            _capture_live_frame(page, state=state, idx=idx,
                                reason="click_failed_retry")
            _emit_click_hint(page, state=state, idx=idx, want=label)
            raise


def _emit_click_hint(page, *, state: dict, idx: int, want: str) -> None:
    """When a click times out, emit a single trace event listing the
    actual visible clickable labels found on the page. Turns the
    bare ``TimeoutError`` into an actionable "did you mean X?" hint
    without forcing the user to download trace.zip.

    Cheap (one JS evaluate); errors are swallowed because this is a
    diagnostic shoulder-trip, not a critical path."""
    try:
        candidates = _nearby_clickable_labels(page, want=want)
    except Exception:
        candidates = []
    if not candidates:
        return
    preview = "  /  ".join(c[:60] for c in candidates)
    append_trace(state, "rec.click.suggestions",
                 f"Step {idx}: click '{want[:60]}' failed. Visible "
                 f"clickables on this page: {preview}",
                 details={"want": want, "candidates": candidates})


# ── Live screenshot stream ─────────────────────────────────────────────────
# Writes ``workspace/live/latest.png`` atomically so the recorder UI can
# poll ``/rec/live_screenshot`` and SHOW each step in real time. Replaces
# the "unzip a trace afterwards" workflow with "watch it happen now".

def _capture_live_frame(page, *, state: dict | None = None,
                        idx: int | None = None,
                        reason: str = "step") -> None:
    """Take a non-blocking PNG screenshot of the current viewport and
    overwrite ``workspace/live/latest.png`` atomically.

    Designed to be CHEAP so we can call it after every step plus
    mid-click. We use ``full_page=False`` (viewport only) — that
    typically completes in 40-120ms even on headless Chromium. We
    skip animations to avoid the worst-case 5s wait that
    ``page.screenshot(animations='allow')`` can produce.

    All errors are swallowed: a missed frame is not worth crashing a
    long recording over. The next step will overwrite ``latest.png``
    so the gap is invisible to the user."""
    try:
        os.makedirs(LR_RECORDER_LIVE_DIR, exist_ok=True)
        tmp_path = LR_RECORDER_LIVE_PNG + ".tmp"
        # ``animations='disabled'`` freezes CSS transitions so a click
        # in mid-flight doesn't capture a blurry intermediate frame.
        # ``timeout=3000`` keeps the screenshot itself from blocking a
        # recording when the page is doing something heavy.
        page.screenshot(path=tmp_path, type="png", full_page=False,
                        animations="disabled", timeout=3000)
        os.replace(tmp_path, LR_RECORDER_LIVE_PNG)
        if state is not None:
            # No append_trace here — that would flood state.json with
            # one event per frame. The mtime of latest.png is what the
            # UI uses to detect freshness. We only track the most
            # recent frame's reason so the failure-state hint is
            # accurate.
            state.setdefault("live", {})
            state["live"]["last_frame_reason"] = reason
            state["live"]["last_frame_step"]   = idx
    except Exception:
        # Don't pollute trace with frame-capture errors. The recorder
        # works fine without live frames.
        return


# ── Smart click_text resolution ────────────────────────────────────────────
# Real human users don't click "the paragraph that says X" — they click
# "the link/button labelled X" that's actually visible on screen. So
# ``click_text`` cascades through a series of strategies, each more
# permissive than the last, and at every step prefers VISIBLE, ENABLED
# elements over hidden/disabled DOM debris. This is what makes the
# recorder site-agnostic instead of example.com-specific.

def _first_actionable(locator):
    """Return the FIRST candidate that is visible, enabled AND actually
    clickable (the top of the stacking context at its centroid).

    Hidden / disabled / aria-hidden matches are extremely common on
    SPAs: a "Continue" button might exist 3 times in the DOM (one per
    page in a tab strip), with only one mounted as visible. The naïve
    ``.first`` picks the first DOM match regardless of visibility,
    which is exactly how recordings end up clicking a hidden tab
    button instead of the live one and silently going nowhere.

    Bounded by tight per-candidate probes — we don't want a banner-free
    page to pay 15s waiting on this helper. Falls through to ``None``
    so the caller can try its next strategy.

    Why two passes?
    ---------------
    Some sites pre-render a modal button (e.g. "Empty basket" inside
    a hidden confirm dialog) as DOM-visible but stacking-occluded —
    the element passes ``is_visible`` because it has bounding box +
    non-zero opacity, but ``elementFromPoint(centroid)`` returns the
    modal backdrop, not the button. Clicking that locator times out.
    The first pass prefers candidates where the centroid actually
    belongs to the element; the second pass falls back to the legacy
    "visible + enabled" behaviour so we don't get stricter than
    before on simple pages."""
    try:
        n = locator.count()
    except Exception:
        return None
    if n <= 0:
        return None
    # Hard cap at 12 candidates — we don't need to probe a 300-item list.
    cap = min(n, 12)

    # Pass 1 — strictest: visible, enabled, AND top of stack.
    for i in range(cap):
        try:
            cand = locator.nth(i)
            if (cand.is_visible(timeout=400) and cand.is_enabled(timeout=400)
                    and _is_topmost_at_center(cand)):
                return cand
        except Exception:
            continue

    # Pass 2 — original looser check. Keeps every existing recipe
    # working, just (slightly) less precise when a modal pre-renders.
    for i in range(cap):
        try:
            cand = locator.nth(i)
            if cand.is_visible(timeout=400) and cand.is_enabled(timeout=400):
                return cand
        except Exception:
            continue
    return None


def _is_topmost_at_center(loc) -> bool:
    """``True`` if a click at the candidate's centroid would actually
    HIT the candidate (or one of its descendants).

    Implementation runs a single ``evaluate`` on the element so we
    pay one round-trip per candidate. The JS reads the bounding box,
    asks the document for ``elementFromPoint`` at the centre, and
    walks up the parent chain comparing it to the candidate node.

    Returns ``False`` on any error (no element, off-screen, document
    lost) so callers fall through to the looser pass without
    crashing the resolver. ~5ms per call in practice on Chromium —
    cheap enough to run for every candidate in the cascade.
    """
    try:
        return bool(loc.evaluate(
            """
            (el) => {
              const r = el.getBoundingClientRect();
              if (!r || r.width === 0 || r.height === 0) return false;
              const x = Math.floor(r.left + r.width  / 2);
              const y = Math.floor(r.top  + r.height / 2);
              if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) {
                // Off-screen — strictly speaking we'd scroll first,
                // but the caller already does that. Treat as not
                // topmost for THIS frame.
                return false;
              }
              let hit = document.elementFromPoint(x, y);
              while (hit) {
                if (hit === el) return true;
                hit = hit.parentElement;
              }
              return false;
            }
            """
        ))
    except Exception:
        return False


def _resolve_clickable(page, *, text: str, state: dict, idx: int):
    """Return a (locator, resolution_kind) pair targeting the most
    sensible clickable element with the given visible text.

    Strategy cascade (first match wins). Each strategy is gated on
    a VISIBILITY check so we never pick a hidden DOM match over the
    real on-screen button:

      1. ``role=link``  exact=True  → exact accessible name link
      2. ``role=button`` exact=True → exact accessible name button
      3. ``role=link``  exact=False → substring match (typical for
         long aria-labels that concatenate visible text + icon labels)
      4. ``role=button`` exact=False
      5. ``role=tab`` / ``role=menuitem`` / ``role=option`` → covers
         segmented controls, dropdowns, radio-style pickers.
      6. Walk up from ``get_by_text`` to nearest <a>/<button>/[role].
      7. Fallback: plain ``get_by_text(text).first`` — original
         behaviour, kept so generic recipes still work.

    Logged as ``rec.click.resolved`` so the trace shows EXACTLY which
    strategy matched on which page — useful for debugging unfamiliar
    sites without reading the source."""

    candidates: tuple[tuple[str, Callable[[], Any]], ...] = (
        ("role=link[exact]",
         lambda: page.get_by_role("link",   name=text, exact=True)),
        ("role=button[exact]",
         lambda: page.get_by_role("button", name=text, exact=True)),
        ("role=link",
         lambda: page.get_by_role("link",   name=text, exact=False)),
        ("role=button",
         lambda: page.get_by_role("button", name=text, exact=False)),
        ("role=tab",
         lambda: page.get_by_role("tab",      name=text, exact=False)),
        ("role=menuitem",
         lambda: page.get_by_role("menuitem", name=text, exact=False)),
        ("role=option",
         lambda: page.get_by_role("option",   name=text, exact=False)),
    )
    for label, factory in candidates:
        try:
            actionable = _first_actionable(factory())
            if actionable is not None:
                return actionable, label
        except Exception:
            continue

    # 6. Walk up from any visible text node to its clickable ancestor.
    #    Catches the "<p>X</p> wrapped in <a>" pattern that React
    #    sites use heavily.
    try:
        text_loc = page.get_by_text(text, exact=False)
        text_first_visible = _first_actionable(text_loc)
        if text_first_visible is not None:
            ancestor = text_first_visible.locator(
                "xpath=ancestor-or-self::a "
                "| ancestor-or-self::button "
                "| ancestor-or-self::*[@role='button' or @role='link']"
            ).first
            if ancestor.count() > 0:
                return ancestor, "ancestor=a|button|[role]"
    except Exception:
        pass

    # 7. Last resort — plain ``.first``. This matches the historical
    #    behaviour so an existing recipe that depended on it keeps
    #    working, but the trace label makes it obvious we fell through.
    return page.get_by_text(text, exact=False).first, "text-only"


# ── Step DSL execution ─────────────────────────────────────────────────────

def _exec_step(page, step: dict, *, idx: int, state: dict,
               auto_dismiss_consent: bool = True) -> None:
    """Execute one step from the DSL against the live Playwright page.

    Unknown actions are skipped with a warning rather than raising —
    we don't want a single typo to nuke a 30-step recording.

    ``auto_dismiss_consent`` (default True) makes the helper run a
    cookie-banner probe after every ``goto`` so the user's next click
    doesn't time out against an OneTrust / Cookiebot overlay. The
    probe is silent on banner-free pages (~1s cost) and logs a
    ``rec.consent.dismissed`` trace event when it does fire."""
    action = (step.get("action") or "").lower()
    if action == "goto":
        url = step.get("url") or ""
        if not url:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: goto with no url, skipping.")
            return
        wait_until = step.get("wait_until") or "load"
        page.goto(url, wait_until=wait_until,
                  timeout=int(step.get("timeout") or 30000))
        if auto_dismiss_consent:
            _dismiss_consent_banners(page, state=state, idx=idx)
            # Newsletter / region / app-promo popups need handling
            # whether or not the site uses a CMP. Always try.
            _dismiss_generic_popups(page, state=state, idx=idx)
    elif action == "click":
        selector = step.get("selector") or ""
        button = step.get("button") or "left"
        timeout = int(step.get("timeout") or 15000)
        loc = page.locator(selector)
        _click_with_overlay_retry(
            lambda: loc.click(button=button, timeout=timeout),
            page=page, state=state, idx=idx, label=selector,
        )
    elif action == "fill":
        selector = step.get("selector") or ""
        value = step.get("value") or ""
        page.locator(selector).fill(value,
                                    timeout=int(step.get("timeout") or 15000))
    elif action == "press":
        selector = step.get("selector") or ""
        key = step.get("key") or "Enter"
        page.locator(selector).press(key,
                                     timeout=int(step.get("timeout") or 15000))
    elif action == "wait":
        selector = step.get("selector") or ""
        page.locator(selector).wait_for(
            timeout=int(step.get("timeout") or 15000))
    elif action == "wait_ms":
        ms = int(step.get("ms") or 1000)
        time.sleep(ms / 1000.0)
    elif action == "wait_url":
        url_part = step.get("url_contains") or ""
        page.wait_for_url(lambda u: url_part in (u or ""),
                          timeout=int(step.get("timeout") or 15000))
    elif action == "scroll":
        selector = step.get("selector") or ""
        if selector:
            page.locator(selector).scroll_into_view_if_needed(
                timeout=int(step.get("timeout") or 5000))
        else:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    elif action == "screenshot":
        name = step.get("name") or f"step_{idx}"
        ssfile = os.path.join(LR_RECORDER_LOGS, f"{name}.png")
        page.screenshot(path=ssfile)

    # ── Semantic / Keyword DSL actions ─────────────────────────────
    # These rely on Playwright's user-facing locators so the recipe
    # survives DOM/CSS churn — exactly what the keyword DSL needs.
    elif action == "click_text":
        text = step.get("text") or ""
        if not text:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: click_text with no text, skipping.")
            return
        # Auto-dismiss already accepted the cookies banner earlier? Then
        # a manual ``click "Accept all cookies"`` (or similar) almost
        # always resolves to a hidden privacy-policy paragraph that still
        # contains those words — which times out for 15s. Skip cleanly
        # instead of failing the whole recording.
        if (auto_dismiss_consent
                and state.get("_consent_dismissed")
                and _looks_like_consent_text(text)):
            append_trace(state, "rec.consent.skip_manual",
                         f"Step {idx}: skipping click_text '{text[:60]}' "
                         f"because the consent banner was already "
                         f"auto-dismissed.")
            return
        timeout = int(step.get("timeout") or 15000)
        # Brief stability probe: if the previous step triggered a
        # navigation or modal animation, give the page up to ~2.5s
        # to settle before we start resolving the click target.
        # Massively reduces flake on multi-step checkout flows
        # (basket → review → confirm → empty basket) where each
        # click swaps a major portion of the DOM.
        _pre_click_settle(page, timeout_ms=2500)
        nth = step.get("nth")
        if isinstance(nth, int) and nth >= 0:
            # User explicitly asked for the Nth match (e.g. when
            # converting a Playwright recording with ``.nth(N)``).
            # Skip the smart role resolution and match Playwright's
            # semantics 1:1 so the recorded script is reproducible.
            loc  = page.get_by_text(text, exact=False).nth(nth)
            kind = f"text[nth={nth}]"
        else:
            loc, kind = _resolve_clickable(page, text=text,
                                            state=state, idx=idx)
        append_trace(state, "rec.click.resolved",
                     f"Step {idx}: '{text[:60]}' resolved via {kind}.")

        # Scroll the candidate into view BEFORE clicking. Sticky-footer
        # CTAs (Continue, Add to basket, Buy now) and "below the fold"
        # buttons are extremely common; without this, ``.click()`` can
        # time out even when the element exists in the DOM. Bounded by
        # a short timeout so a missed scroll never blocks the whole
        # step.
        try:
            loc.scroll_into_view_if_needed(timeout=2000)
        except Exception:
            # Not fatal — Playwright's click() will try to scroll
            # again if needed. We just lose the early-fail.
            pass

        _click_with_overlay_retry(
            lambda: loc.click(timeout=timeout),
            page=page, state=state, idx=idx, label=text,
        )
    elif action == "fill_label":
        label = step.get("label") or ""
        value = step.get("value") or ""
        if not label:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: fill_label without a label, skipping.")
            return
        page.get_by_label(label, exact=False).first.fill(
            value, timeout=int(step.get("timeout") or 15000))
    elif action == "select_label":
        label = step.get("label") or ""
        value = step.get("value") or ""
        if not label:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: select_label without a label, skipping.")
            return
        loc = page.get_by_label(label, exact=False).first
        # Try a real <select> first; fall back to clicking the option
        # text (covers segmented controls / colour swatches).
        try:
            loc.select_option(value,
                              timeout=int(step.get("timeout") or 15000))
        except Exception:  # pragma: no cover - depends on page shape
            append_trace(state, "rec.step.fallback",
                         f"Step {idx}: select_label fell back to click_text "
                         f"for value '{value}'.")
            page.get_by_text(value, exact=False).first.click(
                timeout=int(step.get("timeout") or 15000))
    elif action == "type":
        value = step.get("value") or ""
        if not value:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: type with empty value, skipping.")
            return
        page.keyboard.type(value)
    elif action == "press_key":
        key = step.get("key") or "Enter"
        page.keyboard.press(key)
    elif action == "wait_text":
        text = step.get("text") or ""
        if not text:
            append_trace(state, "rec.step.skip",
                         f"Step {idx}: wait_text with no text, skipping.")
            return
        page.get_by_text(text, exact=False).first.wait_for(
            timeout=int(step.get("timeout") or 15000))
    else:
        append_trace(state, "rec.step.unknown",
                     f"Step {idx}: unknown action '{action}', skipping.")


# ── Thread body ────────────────────────────────────────────────────────────

def _thread_body(*, script_name: str, cancel_evt: threading.Event) -> None:
    """Workhorse. Captures everything in the recorder workspace; on
    exit (clean OR failed) writes final state so the UI never sees a
    stuck 'recording' status."""
    state = load_state()
    inputs = state.get("inputs") or {}
    base_url = inputs.get("base_url") or ""
    steps    = inputs.get("steps_parsed") or []
    headless = bool(inputs.get("headless", True))
    # Headless-only-bundle guard
    # ──────────────────────────
    # The frozen .exe ships ONLY the ``chromium_headless_shell`` variant
    # to keep the download under 600 MB. Full Chromium (needed for
    # ``headless=False``) is excluded. If the user toggles "watch the
    # browser" in the UI on such a build, Playwright would otherwise
    # raise ``Executable doesn't exist at .../chromium-XXXX/...``,
    # which is opaque and looks like a corrupted install.
    #
    # Detect the situation early and coerce headless=True with a clear
    # log line so the trace explains exactly why the toggle was
    # ignored. Detection rule: ``PLAYWRIGHT_BROWSERS_PATH`` is set (we
    # are inside a frozen bundle) AND no ``chromium-XXXX`` directory
    # exists alongside the headless shell.
    if not headless:
        bp = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or ""
        if bp and os.path.isdir(bp):
            try:
                has_full = any(
                    name.startswith("chromium-") and not name.startswith(
                        "chromium_headless_shell-"
                    )
                    for name in os.listdir(bp)
                )
            except OSError:
                has_full = True  # benefit of the doubt
            if not has_full:
                append_trace(
                    state, "rec.headless_forced",
                    "Headed mode requested but this PerfStudio build "
                    "ships only the headless Chromium variant (saves "
                    "~412 MB). Forcing headless=True. To enable "
                    "headed recording, rebuild with full Chromium "
                    "(see lr_launcher.spec -> KEEP_PREFIXES).",
                    details={"requested_headless": False,
                             "browsers_path": bp},
                )
                save_state(state)
                headless = True
    viewport_w = int(inputs.get("viewport_w") or 1280)
    viewport_h = int(inputs.get("viewport_h") or 800)
    wait_after_ms = int(inputs.get("wait_after_ms") or 1500)
    # Default 0 = off, matching the new UI field's default. Older
    # browser tabs that haven't been refreshed won't send this key
    # so they keep behaving exactly as before — the user has to
    # opt in to auto-wait.
    inter_step_wait_ms = int(inputs.get("inter_step_wait_ms") or 0)
    ignore_static = bool(inputs.get("ignore_static", True))
    # Default ON: most e-commerce / SaaS sites pop a OneTrust /
    # Cookiebot banner that intercepts ALL pointer events and breaks
    # the first user click. Users can opt out via the UI checkbox if
    # they specifically want the banner click in the recorded script.
    #
    # When the key is *missing entirely* (vs. explicitly False), the
    # user is almost certainly running a stale browser tab that
    # predates the auto-dismiss feature. Log a hint so the trace
    # makes the diagnosis obvious — far easier than chasing a
    # second "subtree intercepts pointer events" timeout.
    if "auto_dismiss_consent" not in inputs:
        append_trace(state, "rec.consent.flag_missing",
                     "auto_dismiss_consent flag not present in inputs — "
                     "your browser may be running a stale copy of the "
                     "recorder UI. Hard-refresh (Ctrl+Shift+R) to pick up "
                     "the new 'Auto-dismiss cookie / consent banners' "
                     "checkbox. Defaulting to ON for this run.")
        auto_dismiss_consent = True
    else:
        auto_dismiss_consent = bool(inputs.get("auto_dismiss_consent"))
    # Trace/video flags default safely (trace ON, video OFF) so an
    # older browser tab that doesn't send them still gets the killer
    # debugging artifact without paying for a multi-MB video.
    record_trace = bool(inputs.get("record_trace", True))
    record_video = bool(inputs.get("record_video", False))

    # Best-effort cleanup of last run's artefacts so the UI always
    # shows fresh outputs. Includes the snapshots data dir and zip
    # added in the snapshot-capture work, plus the trace/video artifacts
    # AND the live-frame PNG (so the UI doesn't show the previous run's
    # last screen while waiting for the first new frame).
    for p in (LR_RECORDER_HAR_FILE, LR_RECORDER_ACTION_C,
              LR_RECORDER_BUNDLE_ZIP, LR_RECORDER_SNAPSHOTS_ZIP,
              LR_RECORDER_TRACE_FILE, LR_RECORDER_LIVE_PNG):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    # Clear the data/ folder too — stale t<N>.* files would otherwise
    # leak into the next recording's snapshots zip. Same for the video
    # dir which Playwright writes a fresh ``<random>.webm`` into.
    import shutil as _shutil
    if os.path.isdir(LR_RECORDER_DATA_DIR):
        _shutil.rmtree(LR_RECORDER_DATA_DIR, ignore_errors=True)
    if os.path.isdir(LR_RECORDER_VIDEO_DIR):
        _shutil.rmtree(LR_RECORDER_VIDEO_DIR, ignore_errors=True)
    os.makedirs(LR_RECORDER_VIDEO_DIR, exist_ok=True)
    # Live-screenshot dir is per-run too — guarantees a clean slate.
    os.makedirs(LR_RECORDER_LIVE_DIR, exist_ok=True)

    try:
        _do_record(state=state, base_url=base_url, steps=steps,
                   headless=headless, viewport_w=viewport_w,
                   viewport_h=viewport_h, wait_after_ms=wait_after_ms,
                   inter_step_wait_ms=inter_step_wait_ms,
                   cancel_evt=cancel_evt,
                   auto_dismiss_consent=auto_dismiss_consent,
                   record_trace=record_trace,
                   record_video=record_video)
    except Exception as exc:
        # Re-load from disk before mutating — _do_record's finally
        # block writes the trace + video + HAR artifact paths on its
        # way out, and we MUST NOT clobber them with our stale
        # in-memory ``state`` snapshot from before _do_record ran.
        # This is exactly the case where the user needs trace.zip
        # most, so losing the artifact pointer would be a debugging
        # disaster.
        fail_state = load_state()
        fail_state["status"]   = "failed"
        fail_state["ended_at"] = now_iso()
        append_trace(fail_state, "rec.exception",
                     f"{type(exc).__name__}: {exc}",
                     details={"trace": traceback.format_exc()[-1600:]})
        save_state(fail_state)
        # ── Best-effort partial conversion ────────────────────────────────
        # Even when the click loop dies, Playwright has already written
        # everything it captured up to that point into the HAR. Try to
        # convert that partial HAR into Action.c + bundle so the user
        # can RESCUE the run from the failure popup ("Use what was
        # captured for enhancement") instead of having to re-record
        # the whole flow from scratch. We mark the convert result with
        # ``partial=True`` so the UI / agent can clearly label it.
        from .shared import is_transient_lock_error, diagnose_locked_path  # noqa: PLC0415
        try:
            partial = _convert_and_package(
                state=fail_state,
                script_name=script_name,
                ignore_static=ignore_static,
            )
            after = load_state()
            after["convert"] = partial
            after["convert"]["partial"] = True
            # Even when partial.ok is False, the HAR file is still on
            # disk — flag retryability so the failure modal shows the
            # "Retry conversion now" button. The retry endpoint will
            # try the conversion fresh; by then antivirus / explorer /
            # VuGen may have released the locks that doomed the first
            # attempt.
            if not partial.get("ok"):
                after["convert"]["retryable"] = True
            append_trace(after, "rec.partial.convert",
                         f"Partial Action.c assembled from the HAR captured "
                         f"before the failure ({partial.get('request_count', 0)} "
                         f"request(s) survived).")
            save_state(after)
        except Exception as conv_exc:
            after = load_state()
            after["convert"] = (after.get("convert") or {})
            after["convert"]["partial"] = False
            after["convert"]["error"] = (
                f"Partial conversion also failed: "
                f"{type(conv_exc).__name__}: {conv_exc}"
            )
            # File-lock failures here are the same WinError 32 family
            # the main convert path can hit — surface the diagnostic
            # so the UI can show a concrete "close VuGen / antivirus"
            # checklist alongside the retry button.
            if is_transient_lock_error(conv_exc):
                diag = diagnose_locked_path(conv_exc)
                after["convert"]["lock_diagnostic"] = diag
                after["convert"]["retryable"]      = True
                append_trace(after, "rec.partial.convert_failed",
                             f"Could not assemble partial bundle "
                             f"(file locked): {conv_exc}",
                             details={"lock_diagnostic": diag})
            else:
                # Even non-lock failures are retryable when the HAR
                # exists — disk contention, antivirus blocking a
                # transient zip rewrite, etc. all clear within
                # seconds and the retry path is one click instead
                # of re-recording 10 minutes.
                after["convert"]["retryable"] = True
                append_trace(after, "rec.partial.convert_failed",
                             f"Could not assemble partial bundle: {conv_exc}")
            save_state(after)
        return

    # ── Post-processing: HAR → Action.c → zip ─────────────────────────────
    if cancel_evt.is_set():
        state["status"] = "cancelled"
        state["ended_at"] = now_iso()
        append_trace(state, "rec.cancelled", "Recording cancelled by user.")
        save_state(state)
        return

    state["status"] = "converting"
    append_trace(state, "rec.converting",
                 "Recording complete; converting HAR to Action.c…")
    save_state(state)

    # ── Gap 3 fix: re-hydrate the in-memory state from disk before
    # conversion. ``_append_step_timeline`` is the ONLY writer of
    # ``state.step_timeline`` and it uses its own load-modify-save
    # cycle (so the timeline survives even when a step raises). The
    # ``state`` variable held by this thread was created BEFORE the
    # recording loop and therefore has an empty ``step_timeline``. If
    # we pass that stale object to ``_convert_and_package`` the
    # transaction-bucketing branch in ``har_to_specs`` sees an empty
    # timeline, sets no ``transaction_name`` on the specs, and
    # ``build_action_c`` then emits zero ``lr_start_transaction``
    # calls. That's exactly the "no transaction names in new
    # recordings" gap the user reported.
    try:
        state = load_state()
        state["status"] = "converting"  # preserve the transition above
    except Exception:
        # If disk read fails for any reason, fall back to the in-mem
        # object so we still produce SOMETHING; an empty-timeline
        # bundle is better than crashing here.
        pass

    # Diagnostic trace so we can confirm transaction wrapping is
    # actually being applied from the live trace stream. Visible
    # under recorder events → "convert.tx_decision".
    _tl = state.get("step_timeline") or []
    _wrap_input = bool((state.get("inputs") or {})
                       .get("wrap_transactions", True))
    append_trace(state, "rec.convert.tx_decision",
                 f"wrap_transactions input={_wrap_input}, "
                 f"step_timeline rows={len(_tl)} "
                 f"(transactions {'WILL' if (_wrap_input and _tl) else 'will NOT'} be emitted)")
    save_state(state)

    try:
        result = _convert_and_package(state=state,
                                      script_name=script_name,
                                      ignore_static=ignore_static)
    except Exception as exc:
        from .shared import is_transient_lock_error, diagnose_locked_path  # noqa: PLC0415
        state["status"]   = "failed"
        state["ended_at"] = now_iso()
        state["convert"]["error"] = f"{type(exc).__name__}: {exc}"
        # When the failure is a file-lock (the WinError 32 family),
        # surface an actionable diagnostic so the UI can show a
        # concrete checklist ("close VuGen, antivirus mid-scan, …")
        # AND offer a "Retry conversion now" button — the HAR is
        # still on disk so a fresh attempt can reuse it without
        # re-recording the whole flow.
        if is_transient_lock_error(exc):
            diag = diagnose_locked_path(exc)
            state["convert"]["lock_diagnostic"]    = diag
            state["convert"]["retryable"]          = True
            append_trace(state, "rec.convert_failed",
                         f"Conversion failed (file locked): {exc}",
                         details={"trace": traceback.format_exc()[-1200:],
                                  "lock_diagnostic": diag})
        else:
            state["convert"]["retryable"] = False
            append_trace(state, "rec.convert_failed",
                         f"Conversion failed: {exc}",
                         details={"trace": traceback.format_exc()[-1600:]})
        save_state(state)
        return

    state["status"]   = "finished"
    state["ended_at"] = now_iso()
    state["convert"]  = result
    append_trace(state, "rec.finished",
                 f"Recorded {state['stats'].get('captured_requests', 0)} requests; "
                 f"generated {result.get('request_count', 0)}-step Action.c "
                 f"({result.get('action_c_lines', 0)} lines).")
    save_state(state)


# ── The actual Playwright session ──────────────────────────────────────────

def _do_record(*, state: dict, base_url: str, steps: list[dict],
               headless: bool, viewport_w: int, viewport_h: int,
               wait_after_ms: int, cancel_evt: threading.Event,
               auto_dismiss_consent: bool = True,
               record_trace: bool = True,
               record_video: bool = False,
               inter_step_wait_ms: int = 0) -> None:
    """Run Playwright sync. Imported lazily so the rest of the module
    works (state, handlers, UI) on machines where Playwright isn't
    installed yet.

    ``auto_dismiss_consent`` makes ``_exec_step`` probe for cookie /
    consent banners (OneTrust, Cookiebot, TrustArc, ...) after each
    ``goto`` and click the accept button if found, so user clicks that
    follow aren't intercepted by the overlay. See
    ``_dismiss_consent_banners`` for the selector list."""
    from playwright.sync_api import sync_playwright           # noqa: PLC0415

    captured: dict = {"count": 0}

    def _on_request(req):
        captured["count"] += 1
        # Throttle state writes — updating state.json on every request
        # would be too chatty for 200+ request pages. Update every 5.
        #
        # IMPORTANT: this callback runs *inside* Playwright's event loop
        # for whatever ``page.*`` call is in flight. If ``save_state``
        # raises (e.g. Windows ``WinError 5`` against state.json after
        # exhausting retries), the exception bubbles out as a misleading
        # ``Page.goto: PermissionError ...`` and aborts the entire
        # recording. The progress counter is purely cosmetic — never
        # worth crashing a 5-minute capture over. So swallow & continue.
        if captured["count"] % 5 == 0:
            try:
                s = load_state()
                s["stats"]["captured_requests"] = captured["count"]
                save_state(s)
            except Exception:
                # No trace here either — appending to the trace would
                # require another save and we'd just hit the same race.
                # The next successful save will update the counter.
                pass

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        try:
            ctx_kwargs: dict = dict(
                viewport={"width": viewport_w, "height": viewport_h},
                record_har_path=LR_RECORDER_HAR_FILE,
                # ``embed`` puts response bodies INSIDE the HAR (base64 for
                # binary, raw text otherwise). We need this so the snapshot
                # writer can create the t<N>.<ext> response files VuGen and
                # our own correlator both rely on. The HAR file gets bigger
                # (often 2-10× larger than ``omit``), but the trade is
                # mandatory: without bodies, ``Snapshot=t<N>.inf`` would
                # point at empty files and the correlation tool wouldn't
                # find any dynamic values.
                record_har_content="embed",
                ignore_https_errors=True,
            )
            if record_video:
                # Playwright writes a <random>.webm per page; we point
                # it at the dedicated video subdir so the on-disk layout
                # stays predictable and the download endpoint can find
                # the first .webm without globbing the whole workspace.
                ctx_kwargs["record_video_dir"] = LR_RECORDER_VIDEO_DIR
                ctx_kwargs["record_video_size"] = {
                    "width": viewport_w, "height": viewport_h,
                }
                append_trace(state, "rec.video.start",
                             f"Recording video to {LR_RECORDER_VIDEO_DIR} "
                             f"({viewport_w}x{viewport_h}).")
            context = browser.new_context(**ctx_kwargs)
            # Start tracing BEFORE the first page so the trace.zip
            # contains every navigation, click, network call, and
            # console message from the very start. ``screenshots`` +
            # ``snapshots`` give the Trace Viewer its time-travel
            # DOM inspector; ``sources`` includes a stack trace for
            # every step so you can click straight from the timeline
            # to the line of your script that caused it.
            tracing_started = False
            if record_trace:
                try:
                    context.tracing.start(
                        screenshots=True, snapshots=True, sources=True,
                        name="lr_recorder",
                    )
                    tracing_started = True
                    append_trace(state, "rec.trace.start",
                                 "Playwright trace started "
                                 "(screenshots + snapshots + sources).")
                except Exception as exc:  # pragma: no cover - very rare
                    append_trace(state, "rec.trace.unavailable",
                                 f"Could not start trace: {exc!r}. "
                                 f"Recording continues without it.")
            try:
                page = context.new_page()
                page.on("request", _on_request)

                # If the user gave a base_url AND the first step isn't a
                # goto, navigate there ourselves so the recording always
                # starts on the target site.
                first_action = (steps[0].get("action") or "").lower() \
                               if steps else ""
                if base_url and first_action != "goto":
                    base_started = datetime.now(timezone.utc).isoformat()
                    page.goto(base_url, wait_until="load")
                    append_trace(state, "rec.nav.base",
                                 f"Navigated to base URL: {base_url}")
                    if auto_dismiss_consent:
                        _dismiss_consent_banners(page, state=state, idx=-1)
                    save_state(state)
                    _capture_live_frame(page, state=state, idx=-1,
                                        reason="base_navigated")
                    # Tag the base nav so its associated requests land
                    # in a dedicated ``T_base_nav`` transaction instead
                    # of being silently absorbed into step 0's bucket.
                    _append_step_timeline(idx=-1, label="T_base_nav",
                                          started_iso=base_started,
                                          status="ok",
                                          state=state)

                # Defer the label import so the parser stays optional
                # for callers that build the step list by hand.
                from .keyword_parser import step_label                  # noqa: PLC0415

                for idx, step in enumerate(steps):
                    if cancel_evt.is_set():
                        append_trace(state, "rec.cancel.in_step",
                                     f"Cancelled before step {idx}.")
                        save_state(state)
                        break
                    label = step_label(step, idx=idx)
                    started_iso = datetime.now(timezone.utc).isoformat()
                    s = load_state()
                    s["stats"]["current_step"] = idx
                    s["stats"]["current_step_label"] = label
                    save_state(s)
                    append_trace(state, "rec.step",
                                 f"Step {idx}: {step.get('action', '?')} "
                                 f"{(step.get('selector') or step.get('url') or '')[:80]}")
                    save_state(state)
                    try:
                        _exec_step(page, step, idx=idx, state=state,
                                   auto_dismiss_consent=auto_dismiss_consent)
                    except Exception:
                        # Critical: capture the EXACT screen state at
                        # the moment of failure so the user can SEE
                        # what was on the page when the click /
                        # navigation timed out. Without this the live
                        # view goes stale and the most useful debug
                        # frame is lost.
                        _capture_live_frame(page, state=state, idx=idx,
                                            reason="exception")
                        # Record the partial timeline entry so any HAR
                        # entries captured up to the failure still get
                        # bucketed under their transaction.
                        _append_step_timeline(idx=idx, label=label,
                                              started_iso=started_iso,
                                              status="failed",
                                              state=state)
                        raise
                    # Post-step frame so the UI updates after every
                    # successful step. Cheap (<150ms) so the recording
                    # speed is unaffected on long flows.
                    _capture_live_frame(page, state=state, idx=idx,
                                        reason="step_done")

                    # Auto-wait between steps. Done BEFORE we close
                    # this step's timeline window so any lazy / async
                    # network calls (deferred XHRs, analytics beacons,
                    # background images, late web-vitals payloads)
                    # land *inside* the just-finished step's
                    # transaction in Action.c. If we closed the
                    # timeline first and then slept, those requests
                    # would be orphaned ("no step active") and either
                    # leak into the next step's transaction or get
                    # dropped from the per-step breakdown entirely.
                    #
                    # The wait is intentionally NOT a Playwright step
                    # — it has no entry in ``steps`` and no call to
                    # ``step_label``, so it never produces a
                    # ``T<n>_wait_<ms>ms`` transaction. The user gets
                    # meaningful transaction names ("click Login")
                    # instead of polluted ones ("Step 4: wait_ms").
                    is_last = idx == len(steps) - 1
                    if (inter_step_wait_ms > 0
                            and not is_last
                            and not cancel_evt.is_set()):
                        _wait_with_cancel(page,
                                          inter_step_wait_ms,
                                          cancel_evt)

                    _append_step_timeline(idx=idx, label=label,
                                          started_iso=started_iso,
                                          status="ok",
                                          state=state)

                # Quiet period — gives lazy-loaded assets a chance to
                # fire so the HAR captures them too. Bounded by the
                # user-set wait_after_ms. This is separate from
                # ``inter_step_wait_ms``: this one fires ONCE at the
                # very end (after the last step) to flush trailing
                # async work; ``inter_step_wait_ms`` fires between
                # each pair of steps to give the user a "feel safe"
                # global pacing knob.
                if wait_after_ms > 0 and not cancel_evt.is_set():
                    page.wait_for_timeout(wait_after_ms)

            finally:
                # Stop the trace BEFORE closing the context — calling
                # tracing.stop after context.close() raises a
                # "context already closed" error and we lose the whole
                # trace.zip. Wrap in try/except so a tracing failure
                # never masks the real exception from inside the
                # session.
                #
                # CRITICAL: every write here re-loads state from disk
                # first, so we never clobber updates appended by the
                # outer thread (rec.exception, rec.cancelled). The
                # earlier version held a stale in-memory ``state`` here
                # and the artifacts dict got overwritten by
                # ``_thread_body``'s except clause — which is exactly
                # when the user needs trace.zip most.
                if tracing_started:
                    try:
                        context.tracing.stop(path=LR_RECORDER_TRACE_FILE)
                        try:
                            sz = os.path.getsize(LR_RECORDER_TRACE_FILE)
                        except OSError:
                            sz = 0
                        s2 = load_state()
                        s2.setdefault("artifacts", {})
                        s2["artifacts"]["trace_path"]  = LR_RECORDER_TRACE_FILE
                        s2["artifacts"]["trace_bytes"] = sz
                        save_state(s2)
                        append_trace(s2, "rec.trace.written",
                                     f"Trace written: trace.zip "
                                     f"({sz:,} bytes). Open with "
                                     f"`python -m playwright show-trace "
                                     f"trace.zip`.")
                        save_state(s2)
                    except Exception as exc:
                        s_err = load_state()
                        append_trace(s_err, "rec.trace.failed",
                                     f"Failed to write trace: {exc!r}")
                        save_state(s_err)
                # Closing the context flushes the HAR file AND the
                # video (.webm). This is the ONLY place the HAR file
                # is finalised — closing the browser without closing
                # the context first can result in a truncated HAR on
                # Windows.
                try:
                    context.close()
                except Exception:
                    # Even if the context was already torn down by the
                    # exception that's about to propagate, the trace
                    # update we made above is what matters most.
                    pass
                # Surface the video file (if any). Playwright writes a
                # single ``<random>.webm`` into the video dir,
                # finalised by ``context.close()`` above. Do this
                # INSIDE the finally so it runs even when a click
                # timed out — exactly the scenario the user needs the
                # video for. The same pattern (load_state → mutate →
                # save_state) preserves any updates the outer thread
                # made.
                if record_video and os.path.isdir(LR_RECORDER_VIDEO_DIR):
                    s_vid = load_state()
                    s_vid.setdefault("artifacts", {})
                    for entry in sorted(os.listdir(LR_RECORDER_VIDEO_DIR)):
                        if entry.lower().endswith(".webm"):
                            vp = os.path.join(LR_RECORDER_VIDEO_DIR, entry)
                            try:
                                vsz = os.path.getsize(vp)
                            except OSError:
                                vsz = 0
                            s_vid["artifacts"]["video_path"]  = vp
                            s_vid["artifacts"]["video_bytes"] = vsz
                            save_state(s_vid)
                            append_trace(s_vid, "rec.video.written",
                                         f"Video written: {entry} "
                                         f"({vsz:,} bytes).")
                            save_state(s_vid)
                            break
                # Stats + HAR size also need to land BEFORE the
                # exception propagates, otherwise we'd report 0
                # captured requests on every failure even though the
                # HAR was written successfully.
                s_har = load_state()
                s_har.setdefault("stats", {})
                s_har["stats"]["captured_requests"] = captured["count"]
                try:
                    s_har["stats"]["har_bytes"] = (
                        os.path.getsize(LR_RECORDER_HAR_FILE)
                        if os.path.isfile(LR_RECORDER_HAR_FILE) else 0
                    )
                except OSError:
                    s_har["stats"]["har_bytes"] = 0
                save_state(s_har)
                append_trace(s_har, "rec.har_written",
                             f"HAR written ({captured['count']} requests, "
                             f"{s_har['stats']['har_bytes']:,} bytes).")
                save_state(s_har)
        finally:
            browser.close()


# ── Convert + package step ─────────────────────────────────────────────────

def _convert_and_package(*, state: dict, script_name: str,
                         ignore_static: bool) -> dict:
    """Run HAR → snapshots → Action.c → zip. Pure post-processing; no
    Playwright dependency here so we can unit-test it without the
    browser.

    Pipeline (each stage feeds the next):

        1. Parse HAR file
        2. ``har_to_specs``        — kept entries as builder spec dicts
        3. ``snapshot_writer``     — write t<N>.{inf, headers, body}
                                      files into ``data/``. Returns a
                                      list of snapshot IDs aligned 1:1
                                      with the specs.
        4. Attach ``snapshot=tN.inf`` to each spec so the builder emits
           the ``"Snapshot=...",`` attribute.
        5. ``build_action_c``      — produce Action.c source
        6. ``package_action_c``    — VuGen folder + bundle zip +
                                      standalone snapshots.zip
    """
    from .har_to_specs    import har_to_specs, summary as har_summary
    from .snapshot_writer import write_snapshots
    from .vugen_packager  import package_action_c

    # Defer the builder import to keep the package importable even if
    # the LR API Builder hasn't been touched in years (it has, but
    # keeping the defensive style).
    try:
        from tools.loadrunner_api_builder.builder import build_action_c
    except Exception as exc:
        return {"ok": False, "request_count": 0, "action_c_lines": 0,
                "bundle_path": None, "warnings": [],
                "error": f"loadrunner_api_builder unavailable: {exc}"}

    if not os.path.isfile(LR_RECORDER_HAR_FILE):
        return {"ok": False, "request_count": 0, "action_c_lines": 0,
                "bundle_path": None, "warnings": [],
                "error": "HAR file missing — recording did not produce output."}

    with open(LR_RECORDER_HAR_FILE, encoding="utf-8", errors="replace") as fh:
        har_doc = json.load(fh)

    summary = har_summary(har_doc)
    # The step timeline (built up over the recording loop) lets us
    # bucket each HAR entry into the user click that triggered it,
    # so the generated Action.c can wrap each click in its own
    # ``lr_start_transaction``/``lr_end_transaction`` pair.
    step_timeline = (state.get("step_timeline") or []) if isinstance(state, dict) else []
    specs   = har_to_specs(har_doc, ignore_static=ignore_static,
                           step_timeline=step_timeline)

    # Belt-and-suspenders: even if har_to_specs ever regresses, the final
    # hand-off to the api builder must NEVER contain a method the builder
    # rejects. The builder enforces a closed allow-list and raises a
    # blocking error, so without this guard a single browser-generated
    # HEAD/OPTIONS would abort the entire convert step. Track the count
    # in the summary so the user still sees what was dropped.
    from .har_to_specs import _NON_LOAD_METHODS
    pre_count = len(specs)
    rescued_methods: dict[str, int] = {}
    kept_specs = []
    for s in specs:
        m = (s.get("method") or "").upper()
        if m in _NON_LOAD_METHODS:
            rescued_methods[m] = rescued_methods.get(m, 0) + 1
        else:
            kept_specs.append(s)
    specs = kept_specs
    rescued = pre_count - len(specs)
    if rescued:
        summary["non_load_methods_skipped"] = (
            summary.get("non_load_methods_skipped", 0) + rescued)
        append_trace(state, "rec.convert.rescue",
                     f"Dropped {rescued} non-load-meaningful method(s) at "
                     f"the convert hand-off (HEAD/OPTIONS).",
                     details={"by_method": rescued_methods})

    if not specs:
        return {"ok": False, "request_count": 0, "action_c_lines": 0,
                "bundle_path": None,
                "warnings": [f"HAR had {summary['total_entries']} entries but "
                             f"none survived the filter — try unticking "
                             f"'ignore static resources'."],
                "error": "No HTTP requests survived filtering."}

    # ── Step 3: write snapshot files ──────────────────────────────────────
    snap = write_snapshots(har_doc, data_dir=LR_RECORDER_DATA_DIR,
                           ignore_static=ignore_static)
    snap_ids = snap.get("ids") or []

    # Sanity: the snapshot writer applies the same filter as
    # ``har_to_specs``, so the lists should align 1:1. If they don't
    # (which would mean a filter mismatch — a regression), bail loudly
    # rather than silently mis-numbering snapshots.
    if len(snap_ids) != len(specs):
        return {"ok": False, "request_count": len(specs),
                "action_c_lines": 0, "bundle_path": None,
                "warnings": [
                    f"snapshot id count ({len(snap_ids)}) does not "
                    f"match spec count ({len(specs)}) — refusing to "
                    f"emit a misaligned Action.c."],
                "error": "Snapshot/spec count mismatch."}

    # ── Step 4: attach snapshot reference to each spec ───────────────────
    for spec, sid in zip(specs, snap_ids):
        spec["snapshot"] = f"{sid}.inf"

    # ── Step 5: render Action.c ──────────────────────────────────────────
    # Enable transaction wrapping whenever the recorder produced a
    # timeline — even one user click should get its own transaction
    # so the LR report is useful. Users can opt out via
    # ``state['inputs']['wrap_transactions'] = False`` at start time.
    inputs = (state.get("inputs") or {}) if isinstance(state, dict) else {}
    wrap_transactions = bool(inputs.get("wrap_transactions", True)) \
        and bool(step_timeline)
    built = build_action_c({
        "requests":           specs,
        "wrap_transactions":  wrap_transactions,
    })
    if not built.get("ok"):
        return {"ok": False, "request_count": len(specs),
                "action_c_lines": 0,
                "bundle_path": None,
                "warnings": [],
                "error": built.get("error") or "build_action_c failed."}

    action_c = built["action_c"]

    # Wrap the Action.c write in the same retry loop as the bundle
    # zips. VuGen / editors holding a previous Action.c open is one
    # of the top causes of the "[WinError 32] cannot access the
    # file" failures users hit on Windows — a few sub-second
    # retries make the conversion robust without disguising
    # real disk-full / permission issues (those propagate).
    from .shared import retry_on_file_lock                    # noqa: PLC0415

    def _write_action_c() -> None:
        with open(LR_RECORDER_ACTION_C, "w",
                  encoding="utf-8", newline="\n") as fh:
            fh.write(action_c)
    retry_on_file_lock(_write_action_c)

    # ── Step 6: package everything ──────────────────────────────────────
    pkg = package_action_c(
        action_c,
        script_name=script_name,
        script_dir=LR_RECORDER_SCRIPT_DIR,
        zip_path=LR_RECORDER_BUNDLE_ZIP,
        data_src_dir=LR_RECORDER_DATA_DIR,
        snapshots_zip_path=LR_RECORDER_SNAPSHOTS_ZIP,
    )

    # Combine summary fields the UI surfaces.
    enriched_summary = dict(summary)
    enriched_summary.update({
        "snapshots_written":   snap.get("written", 0),
        "snapshots_by_ext":    snap.get("by_ext", {}),
        "snapshots_bytes":     snap.get("total_bytes", 0),
        "snapshots_truncated": snap.get("truncated", 0),
    })

    warnings = list(built.get("warnings") or [])
    if snap.get("truncated"):
        warnings.append(
            f"{snap['truncated']} response body/bodies exceeded 10 MB and were "
            f"truncated in the snapshot files (the correlator still finds "
            f"tokens in the leading portion).")
    if snap.get("errors"):
        warnings.extend(snap["errors"])

    return {
        "ok":                  True,
        "request_count":       len(specs),
        "action_c_lines":      action_c.count("\n") + 1,
        "bundle_path":         pkg["zip_path"],
        "zip_bytes":           pkg.get("zip_bytes", 0),
        "snapshots_zip_path":  pkg.get("snapshots_zip_path"),
        "snapshots_zip_bytes": pkg.get("snapshots_zip_bytes"),
        "snapshots_count":     len(snap_ids),
        "script_name":         pkg.get("script_name") or script_name,
        "warnings":            warnings,
        "summary":             enriched_summary,
        "error":               None,
    }
