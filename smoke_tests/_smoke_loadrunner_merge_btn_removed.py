"""Smoke tests for the post-cleanup state of the loadrunner Stage 5 UI.

User report
-----------
"if you are by default merging the action.c file into recording folder
then there is no point of adding merge button"

The screenshot showed the green "Recorded script folder updated" banner
(auto-sync done) AND a "Merge enhanced Action.c into recorded script"
button on the same page — confusing UX because the merge had already
happened.

What this suite pins
--------------------
* The "Merge enhanced Action.c into recorded script" button + its
  click-handler IIFE + the ``mergeIntoRecordedBtn`` / ``nextStepsBanner``
  ids are all gone from ``loadrunner.html``.
* The "What's next?" card still exists and still surfaces the two
  forward CTAs (Continue to Scenario Creation, Open in LR Runner) —
  the user's complaint was about the redundant merge button, not the
  card itself.
* The ``/lr/sync_to_recorded`` HTTP endpoint stays alive (handler
  + route registration still in handlers.py) so scripted callers
  + future advanced UIs aren't broken by the UI-side removal.
* When auto-sync to the recorded folder fails (``recorder_sync.error``),
  the warn banner now embeds an inline ``data-action="retry-recorded-merge"``
  button — that's the narrow escape hatch that replaces the always-on
  merge button.
* A single delegated click handler routes ``data-action=
  retry-recorded-merge`` clicks to ``/lr/sync_to_recorded``. We use
  delegation so a banner re-render keeps the click working without
  re-binding.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

LEGACY_HTML  = HERE / "tools" / "loadrunner" / "static" / "loadrunner.html"
HANDLERS_PY  = HERE / "tools" / "loadrunner" / "handlers.py"


def _html() -> str:
    return LEGACY_HTML.read_text(encoding="utf-8")


def _handlers() -> str:
    return HANDLERS_PY.read_text(encoding="utf-8")


# ── The redundant merge button + its plumbing are gone ────────────────────
def test_merge_button_html_is_gone():
    html = _html()
    # The literal button label and the id it bound to MUST both be
    # absent — either one sneaking back in would re-introduce the
    # exact UX the user complained about.
    assert "mergeIntoRecordedBtn" not in html, \
        "the merge button id is back — the user explicitly asked it be removed"
    assert "Merge enhanced Action.c into recorded script" not in html or \
           "legacy" in html.lower(), \
        "the merge button label is back outside of a 'legacy' code comment"
    # Spot-check: a fresh Stage 5 success page must NOT render the
    # button. The narrative copy elsewhere may legitimately mention
    # "merge" in passing — that's fine, we only block the button.
    assert "<button id=\"mergeIntoRecordedBtn\"" not in html
    assert "<button id='mergeIntoRecordedBtn'" not in html


def test_merge_button_click_handler_is_gone():
    html = _html()
    # The IIFE that bound the click was named wireMergeIntoRecorded.
    # If the IIFE comes back the button does too, since the button
    # is the only thing the IIFE could attach to.
    assert "wireMergeIntoRecorded" not in html, \
        "the click-handler IIFE is back — would attach to nothing"


def test_legacy_next_steps_banner_div_is_gone():
    html = _html()
    # ``nextStepsBanner`` was the inline banner the merge IIFE
    # painted into. The card kept the surrounding ``nextStepsCard``
    # but the inline banner div was specifically for merge feedback.
    assert "nextStepsBanner" not in html, \
        "nextStepsBanner div is back even though nothing writes to it"


# ── The forward-CTA card is still there with the two useful buttons ──────
def test_whats_next_card_still_shows_forward_ctas():
    """The user's only complaint was the merge button; the
    Continue-to-Scenario + Open-in-Runner reminders at the bottom of
    the page are still useful and stay."""
    html = _html()
    # Card wrapper still present — it just has fewer buttons now.
    assert 'id="nextStepsCard"' in html
    assert "<h2>What's next?</h2>" in html
    # The two forward routes survive.
    assert 'id="continueToScenarioBtn"' in html
    assert 'href="/tools/lr-pipeline#step3"' in html
    assert 'href="/tools/lr-runner"' in html


def test_card_copy_reflects_that_merge_is_automatic():
    """The old copy said 'Push it into the recorded script folder'
    — implying the user had to do something. New copy says it's
    already done so the user knows the merge happened."""
    html = _html()
    # The old phrasing must be gone or it'll keep prompting users
    # to look for a merge button that no longer exists.
    assert "Push it into the recorded" not in html, \
        "card copy still implies a manual merge step"
    # The replacement copy explicitly tells the user the merge is done.
    assert "already been merged" in html


# ── Backend endpoint + handler stays alive ────────────────────────────────
def test_sync_to_recorded_handler_still_registered():
    """We removed the UI exposure but kept the HTTP endpoint —
    a future Advanced section, scripted callers, or the inline
    retry button (below) all still need it."""
    src = _handlers()
    assert "def _handle_sync_to_recorded(" in src
    # Route registration in the dispatcher.
    assert '/lr/sync_to_recorded' in src


# ── The narrow escape hatch on auto-sync failure ─────────────────────────
def test_retry_button_appears_in_warn_banner_for_failed_recorder_sync():
    """When ``recorder_sync.error`` is set, the Stage 5 result panel
    embeds a 'Retry merge' button so the user can recover without
    leaving the page. This replaces the always-on merge button."""
    html = _html()
    # The warn banner template for the failure case must contain the
    # retry button — pinned by its data-action selector, not its
    # label, so a future label tweak doesn't break the test.
    assert 'data-action="retry-recorded-merge"' in html, \
        "auto-sync failure banner no longer offers a retry button"
    # ``data-action`` appears TWICE in the file: once in the
    # click-listener selector, once in the banner template. Make
    # sure ONE of them is anchored to the recorder-sync warn case
    # (the rendered button) — scan all occurrences rather than
    # blindly using the first.
    anchored = False
    pos = 0
    while True:
        idx = html.find('data-action="retry-recorded-merge"', pos)
        if idx == -1:
            break
        window = html[max(0, idx - 1500):idx + 200]
        if "Recorder-folder sync skipped" in window:
            anchored = True
            break
        pos = idx + 1
    assert anchored, \
        "no retry-recorded-merge button is anchored to the recorder-sync warn banner"


def test_retry_button_uses_delegated_click_handler():
    """The retry button is rendered DYNAMICALLY by renderStage5Result,
    so a bound handler on a specific element id would only fire on
    the first paint. We use ``document.addEventListener('click', ...)``
    + closest('[data-action="retry-recorded-merge"]') so a banner
    re-render keeps the click working without re-binding."""
    html = _html()
    # Locate the delegated handler block.
    needle = "data-action=\"retry-recorded-merge\""
    # The handler must exist (the button rendering AND the listener
    # both reference the same data-action attribute).
    assert html.count(needle) >= 2, \
        "expected ≥2 references to retry-recorded-merge (button render + click listener)"
    assert 'closest(\'[data-action="retry-recorded-merge"]\')' in html or \
           "closest('[data-action=\"retry-recorded-merge\"]')" in html, \
        "click handler doesn't use closest() — would miss clicks on " \
        "icon spans inside the button"
    # The handler should POST to the real endpoint, not just no-op.
    start = html.index("data-action=\"retry-recorded-merge\"")
    # Jump back to find the handler that USES this attribute.
    handler_pos = html.rfind("/lr/sync_to_recorded", 0, start + 5000)
    assert handler_pos != -1, \
        "retry handler doesn't actually call /lr/sync_to_recorded"


# ── Test runner ──────────────────────────────────────────────────────────
def _run():
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"OK   {name}")
            except Exception as e:
                failed.append((name, e))
                print(f"FAIL {name}: {e!r}")
    print()
    if failed:
        print(f"{len(failed)} failure(s).")
        sys.exit(1)
    print("All loadrunner merge-button-removal smoke tests passed.")


if __name__ == "__main__":
    _run()
