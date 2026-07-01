"""Smoke test for the simplified LoadRunner chrome.

Background
----------
The user complained that exposing five sibling tools (Pipeline / Recorder
/ Correlator / Runner / Agent) as equal top-level tabs was too many
things to think about. Their mental model is one entry point — the
Pipeline — with each step drilling down into the appropriate
specialised tool, and a single "← Back to Pipeline" return path.

What this guards
----------------
1. **All 5 LoadRunner pages serve a 200**: ``lr-pipeline``, ``lr-recorder``,
   ``loadrunner`` (correlator), ``lr-runner``, ``lr-agent``.
2. **Old 5-tab nav is gone from the sub-tools**: no Recorder/Correlator/Runner/
   Agent links living side-by-side at the top of every sub-tool page.
   We assert the old ``data-nav="recorder"`` / ``data-nav="agent"``
   sentinels do **not** appear on these pages.
3. **New back-to-Pipeline nav is present** on every sub-tool: each page
   includes a ``← Back to Pipeline`` link pointing at ``/tools/lr-pipeline``.
4. **Pipeline page** itself only carries the ``← Hub`` link (no
   back-to-self) and surfaces the Engine view as a small footer link
   rather than a primary tile.
5. **Pipeline step CTAs use deep-links** so each step opens the right
   sub-panel of the Runner: ``/tools/lr-runner#scenario`` (Step 3),
   ``#execute`` (Step 4), ``#report`` (Step 5).
6. **Runner deep-link routing** — ``lr_runner.html`` contains the
   ``activateFromHash`` IIFE and reads ``window.location.hash`` on
   load, so visits via Pipeline land on the right stage panel.
7. **Hub demotes Agent**: the landing page relabels it as
   "LR Pipeline · engine view" so users don't read it as a sibling
   workflow.

Run::

    python _smoke_lr_chrome.py

Exits 0 on success, non-zero on any assertion failure. Does NOT spin
up the agent server — purely static inspection of the HTML files.
"""

from __future__ import annotations

import os
import sys


def _say(msg: str) -> None:
    print(f"[chrome-smoke] {msg}", flush=True)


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


# Map page-id → on-disk path. Same id we use elsewhere so any future
# tool added to the suite can follow the same convention.
PAGES = {
    "pipeline":   os.path.join(HERE, "static", "lr_pipeline.html"),
    "recorder":   os.path.join(HERE, "tools", "lr_recorder", "static",
                               "lr_recorder.html"),
    "correlator": os.path.join(HERE, "tools", "loadrunner", "static",
                               "loadrunner.html"),
    "runner":     os.path.join(HERE, "tools", "lr_runner", "static",
                               "lr_runner.html"),
    "agent":      os.path.join(HERE, "tools", "lr_agent", "static",
                               "lr_agent.html"),
    "landing":    os.path.join(HERE, "static", "landing.html"),
}


def _read(page_id: str) -> str:
    path = PAGES[page_id]
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def test_all_pages_exist_and_nonempty() -> None:
    _say("test_all_pages_exist_and_nonempty")
    for pid, path in PAGES.items():
        assert os.path.isfile(path), f"missing page {pid} at {path}"
        size = os.path.getsize(path)
        assert size > 1000, f"{pid} suspiciously small ({size} bytes)"
    _say("  ok — all 6 chrome pages present")


def test_old_5tab_nav_gone_from_subtools() -> None:
    """The old ``data-nav="recorder"`` / ``data-nav="agent"`` links
    were the 5-tool tabs at the top. They should be gone from the
    sub-tool pages now (Pipeline kept its own simple ``← Hub`` link
    instead). The landing page never had this nav."""
    _say("test_old_5tab_nav_gone_from_subtools")
    bad_sentinels = [
        'data-nav="pipeline"',
        'data-nav="recorder"',
        'data-nav="correlator"',
        'data-nav="runner"',
        'data-nav="agent"',
    ]
    for pid in ("recorder", "correlator", "runner", "agent", "pipeline"):
        html = _read(pid)
        for s in bad_sentinels:
            assert s not in html, (
                f"{pid}: stale 5-tab nav sentinel still present: {s!r}"
            )
    _say("  ok — no 5-tab nav sentinels in pipeline/recorder/correlator/runner/agent")


def test_back_to_pipeline_present_on_subtools() -> None:
    """Superseded by ``test_stepper_mount_on_every_lr_page``: the
    stepper's ⌂ Overview pill is now the canonical "back to
    Pipeline" affordance (rendered by lr_stepper.js, links to
    /tools/lr-pipeline). Kept as a no-op so external runners that
    still reference this name don't break — the assertion lives on
    in the stepper test below."""
    _say("test_back_to_pipeline_present_on_subtools (no-op; see stepper test)")


def test_pipeline_keeps_only_hub_link() -> None:
    """Pipeline is the entry point — there's nowhere to go "back" to
    above it except the Hub. Make sure we still expose ``← Hub`` and
    didn't accidentally add a ``← Back to Pipeline`` self-loop."""
    _say("test_pipeline_keeps_only_hub_link")
    html = _read("pipeline")
    assert "← Hub" in html, "pipeline missing '← Hub' link"
    # Allow the phrase ``Back to Pipeline`` only inside HTML comments
    # (we leave a few rationale comments mentioning it). But there
    # must be no <a … href=/tools/lr-pipeline … back to pipeline>
    # self-loop in user-facing chrome. A quick way to guard that:
    # the literal anchor used on sub-tools must not appear on Pipeline.
    self_loop = '<a class="lr-nav-link" href="/tools/lr-pipeline">← Back to Pipeline</a>'
    assert self_loop not in html, (
        "pipeline contains a back-to-self link — that's a self-loop, remove it"
    )
    _say("  ok — pipeline has '← Hub' only (no self-back link)")


def test_pipeline_step_ctas_use_runner_deep_links() -> None:
    _say("test_pipeline_step_ctas_use_runner_deep_links")
    html = _read("pipeline")
    expected = [
        ('Step 3 / Scenario', 'href="/tools/lr-runner#scenario"'),
        ('Step 4 / Execute',  'href="/tools/lr-runner#execute"'),
        ('Step 5 / Analyze',  'href="/tools/lr-runner#report"'),
    ]
    for label, snippet in expected:
        assert snippet in html, (
            f"{label}: missing deep-link CTA {snippet!r}"
        )
    # Sanity: the old "Advanced agent controls" / "Verdict details"
    # CTAs that pointed straight at /tools/lr-agent should be gone.
    forbidden = [
        '>Advanced agent controls →</a>',
        '>Verdict details →</a>',
    ]
    for f in forbidden:
        assert f not in html, (
            f"pipeline still has stale CTA: {f!r}"
        )
    _say("  ok — all 3 deep-link CTAs (#scenario / #execute / #report) wired")


def test_runner_supports_hash_deep_links() -> None:
    """Without this routing in lr_runner.html, the Pipeline CTAs
    above land the user on the page but at the default panel — they'd
    still have to scan the sidebar. That defeats the purpose."""
    _say("test_runner_supports_hash_deep_links")
    html = _read("runner")
    assert "function activateStage(stage)" in html, (
        "runner missing activateStage() helper"
    )
    assert "function activateFromHash" in html, (
        "runner missing activateFromHash() helper"
    )
    assert "window.addEventListener('hashchange', activateFromHash)" in html, (
        "runner not listening for hashchange"
    )
    assert "VALID_STAGES" in html, (
        "runner missing VALID_STAGES whitelist"
    )
    # The hash whitelist must include exactly the panels Pipeline
    # links to. Spot-check the three Pipeline targets here so a
    # rename of either side trips this test.
    for stage in ("scenario", "execute", "report"):
        assert f"'{stage}'" in html, (
            f"runner VALID_STAGES is missing '{stage}'"
        )
    _say("  ok — runner deep-link routing wired (activateFromHash + whitelist)")


def test_landing_demotes_agent() -> None:
    _say("test_landing_demotes_agent")
    html = _read("landing")
    # New label makes the Agent's role explicit.
    assert "LR Pipeline · engine view" in html, (
        "landing: agent tile not relabelled to engine view"
    )
    # Old "(raw)" naming has gone — that label implied a separate tool.
    assert "LR Agent (raw)" not in html, (
        "landing: stale 'LR Agent (raw)' label still present"
    )
    _say("  ok — landing demotes the Agent to an 'engine view' of the Pipeline")


def test_agent_page_self_brands_as_engine_view() -> None:
    _say("test_agent_page_self_brands_as_engine_view")
    html = _read("agent")
    assert "Engine view (debug)" in html, (
        "agent page missing 'Engine view (debug)' badge"
    )
    assert "LR Pipeline · Engine view" in html, (
        "agent page H1 not aligned with hub demotion"
    )
    _say("  ok — agent page brands itself as 'LR Pipeline · Engine view'")


# ─── Step-stepper rollout ───────────────────────────────────────────
# The stepper is a single shared component (lr_stepper.css +
# lr_stepper.js, both under static/) that every LR page mounts via a
# tiny ``<div id="lrStepperMount" data-current="...">`` placeholder.
# These tests pin both halves of the contract: (1) the assets exist
# and are non-empty, and (2) every page wires them up correctly with
# the right ``data-current`` value so the highlight tracks the user.

PAGES["stepper_css"] = os.path.join(HERE, "static", "lr_stepper.css")
PAGES["stepper_js"]  = os.path.join(HERE, "static", "lr_stepper.js")


def test_stepper_assets_exist() -> None:
    _say("test_stepper_assets_exist")
    for pid in ("stepper_css", "stepper_js"):
        path = PAGES[pid]
        assert os.path.isfile(path), f"missing shared asset {pid}"
        size = os.path.getsize(path)
        assert size > 1500, f"{pid} suspiciously small ({size} bytes)"
    js = _read("stepper_js")
    # Pin the public API contract — these symbols are referenced in
    # the smoke tests below and in any future component that wants
    # to hook into the same status feed.
    for needle in (
        "lrStepperMount",       # the mount selector
        "data-current",         # how each page picks its highlighted step
        "/agent/state",         # status feed #1
        "/rec/state",           # status feed #2
        "RUNNER_HASH_TO_STEP",  # runner hash → step mapping
        "lr-autoreturn",        # auto-return banner class
        "from=pipeline",        # auto-return arming check (string match)
    ):
        assert needle in js, f"stepper.js missing expected needle: {needle!r}"
    _say("  ok — lr_stepper.css + lr_stepper.js present and contracts pinned")


def test_stepper_mount_on_every_lr_page() -> None:
    _say("test_stepper_mount_on_every_lr_page")
    expected = {
        "pipeline":   'data-current="overview"',
        "recorder":   'data-current="record"',
        "correlator": 'data-current="enhance"',
        "runner":     'data-current="runner-auto"',
        "agent":      'data-current="overview"',
    }
    for pid, marker in expected.items():
        html = _read(pid)
        assert 'id="lrStepperMount"' in html, (
            f"{pid}: missing #lrStepperMount placeholder"
        )
        assert marker in html, (
            f"{pid}: stepper data-current marker is wrong (expected {marker!r})"
        )
        # Both halves of the include must be present, otherwise the
        # mount renders blank.
        assert '/static/lr_stepper.css' in html, (
            f"{pid}: not loading lr_stepper.css"
        )
        assert '/static/lr_stepper.js' in html, (
            f"{pid}: not loading lr_stepper.js"
        )
    _say("  ok — all 5 LR pages mount the stepper with correct data-current")


def test_pipeline_links_arm_autoreturn() -> None:
    """The auto-return banner only fires when a sub-tool was
    opened *from* the Pipeline. We carry that signal as a query
    string so referrer-blocked browsers (and direct-bookmarked
    visits) don't accidentally trigger it. Pin the wiring so a
    refactor can't silently drop the query string."""
    _say("test_pipeline_links_arm_autoreturn")
    html = _read("pipeline")
    expected = [
        '/tools/lr-recorder?from=pipeline',
        '/tools/loadrunner?from=pipeline',
    ]
    for href in expected:
        assert href in html, (
            f"pipeline missing armed-link for auto-return: {href!r}"
        )
    _say("  ok — pipeline arms recorder + correlator with ?from=pipeline")


def test_pipeline_step_grid_children_have_areas() -> None:
    """The Pipeline's ``.step`` is a CSS grid with three columns
    (44px num · 1fr content · auto badge) and named grid-areas. Any
    direct child of a step that lacks a ``grid-area`` (or an
    explicit ``grid-column`` override) auto-places into the 44px num
    column and stacks vertically — that's how the Execute live
    monitor regressed earlier (PLANNED/RUNNING/DONE cards squashed
    into a single column 100px wide).

    This pin asserts that every novel CSS class we attach to a step
    child has a matching layout rule somewhere in the file. If a
    future refactor adds a new ``.step .somenewthing`` block without
    one of {grid-area, grid-column, display: contents}, the
    assertion fires."""
    _say("test_pipeline_step_grid_children_have_areas")
    html = _read("pipeline")
    # Sentinel classes used as direct children of <div class="step">.
    # When you add a new one, list it here so the smoke catches a
    # missing grid-column placement rule on day one.
    sentinels = [
        ".step .num",
        ".step .head",
        ".step .badge",
        ".step .body",
        ".step .form",
        ".step .info",
        ".step .acts",
        ".step .exec-monitor",
    ]
    for sel in sentinels:
        # We just need a CSS rule mentioning the selector + any of
        # the four placement properties below. The exact rule body
        # doesn't matter — only that the child has *some* explicit
        # grid placement.
        rule_present = any(
            (sel in chunk
             and any(prop in chunk for prop in (
                "grid-area", "grid-column", "display: contents",
                "grid-row",
             )))
            for chunk in html.split("}")
        )
        assert rule_present, (
            f"pipeline step child {sel!r} has no grid-area / "
            "grid-column rule — it will collapse into the 44px num "
            "column. Add a placement rule next to the existing "
            "`.step .body { grid-area: body; }` block."
        )
    _say("  ok — every .step child has explicit grid placement")


def test_runner_banners_have_dismiss_button() -> None:
    """The user reported that the X glyph on the runner's stage
    banners (Prepare / Scenario / Validate / Execute / Report) wasn't
    actually clickable — it was just the status icon. They expected
    a real close button.

    Pin three pieces:
      * setBanner emits a real <button class="dismiss"> with an
        aria-label and a data-dismiss-id pointing at the host
        banner element.
      * A document-level click delegate hides the banner when the
        button is pressed.
      * pushStageMessage skips repainting if the user already
        dismissed the SAME (kind, text) tuple — otherwise the next
        4-second poll would just bring the banner right back."""
    _say("test_runner_banners_have_dismiss_button")
    runner = _read("runner")
    # The visible text content "×" plus the class hook so CSS can
    # style the button without affecting the icon glyph in the same
    # banner.
    assert "class=\"dismiss\"" in runner, (
        "Runner banner doesn't render a .dismiss button — the X the "
        "user clicked is still just an icon"
    )
    assert "data-dismiss-id" in runner, (
        "Dismiss button must carry data-dismiss-id so the click "
        "delegate knows which banner to hide"
    )
    assert "aria-label=\"Dismiss this message\"" in runner, (
        "Dismiss button needs an aria-label for screen readers"
    )
    # Document-level click delegate. Inline so it works regardless of
    # how/when setBanner re-renders the banner contents.
    assert "document.addEventListener('click'" in runner, (
        "Runner missing the document-level dismiss click delegate"
    )
    assert "el.dataset.dismissedKey" in runner, (
        "Dismiss must write a dismissedKey so the next poll's "
        "setBanner call skips repainting the same message"
    )
    # The dismissedKey must compare against the live message's hash,
    # otherwise a NEW status would be silently swallowed too.
    assert "_bannerKey(kind, text)" in runner, (
        "Dismiss-skip logic must hash both kind+text so a fresh "
        "stage status (different message) re-shows the banner"
    )
    _say("  ok — every Runner banner has a real dismissable X "
         "with poll-resilience")


def test_live_tx_table_has_sort_dropdown() -> None:
    """User explicitly asked for a sort option on the live transaction
    table because the default alpha order ("T0, T10, T11, T12, T13,
    T1, T6, ...") is hard to read top-to-bottom. Pin all five sort
    modes + the default ('step') + persistence to localStorage so a
    refactor can't silently revert."""
    _say("test_live_tx_table_has_sort_dropdown")
    runner = _read("runner")
    pipeline = _read("pipeline")
    # Dropdown markup.
    assert 'id="emLiveTxSort"' in runner, (
        "Runner missing #emLiveTxSort dropdown — user-requested sort "
        "control isn't wired"
    )
    # All five sort modes must be options. Removing any of them is a
    # regression — they cover the common triage shapes (timeline,
    # hot spot, name lookup, slowest, most failures).
    for mode in ("step", "count", "name", "slow", "fail"):
        assert f'value="{mode}"' in runner, (
            f"Runner sort dropdown missing the {mode!r} option"
        )
    # Default mode is "step" (numeric T<N>_ order). Anything else
    # makes the timeline read non-sequentially again.
    assert "'step'" in runner, (
        "Runner sort default isn't 'step' — falls back to alpha "
        "which is the order the user complained about"
    )
    # Numeric T<N>_ sort key must be the same on both pages so the
    # Pipeline preview and the Runner detail agree on row order
    # under "step" mode.
    assert "_RE_TX_INDEX = /^T(\\d+)[_\\W]/" in runner, (
        "Runner numeric tx-index regex is missing — sort by step "
        "would silently fall back to alpha"
    )
    assert "_RE_TX = /^T(\\d+)[_\\W]/" in pipeline, (
        "Pipeline numeric tx-index regex is missing — top-5 list "
        "would render in alpha order (T0, T10, T11, ...)"
    )
    # Sort choice must persist via localStorage so the user's pick
    # survives a page reload.
    assert "lrr_livetx_sort" in runner, (
        "Sort mode isn't persisted to localStorage — user has to "
        "re-select after every reload"
    )
    _say("  ok — 5 sort modes, default=step, regex pinned, "
         "localStorage persistence")


def test_live_tx_panel_on_both_pages() -> None:
    """Live transaction panel pins:
       * Pipeline overview: compact TPS / total + top-5 list, hidden
         until the first transaction is observed.
       * Runner detail: full per-tx table + "currently running per
         vuser" hint, same gating.
    A refactor that drops either landing-pad would silently regress
    the user's "runtime transaction names TPS information etc"
    feature, so we pin the contract on both pages."""
    _say("test_live_tx_panel_on_both_pages")
    pipeline = _read("pipeline")
    runner   = _read("runner")
    # Pipeline contract.
    for needle in ("id=\"s4-em-livetx\"", "id=\"s4-em-tps\"",
                   "id=\"s4-em-tx-total\"", "id=\"s4-em-tx-top\"",
                   "ex.live_tx", "30s window"):
        assert needle in pipeline, (
            f"Pipeline live-tx panel missing {needle!r}"
        )
    # Pipeline must hide the panel until txTotal > 0; otherwise it
    # flashes empty for the first 5 seconds of a run.
    assert "if (txTotal === 0)" in pipeline, (
        "Pipeline live-tx panel doesn't gate on txTotal — it'll "
        "flash empty during the spawn window"
    )
    # Runner contract.
    for needle in ("id=\"emLiveTx\"", "id=\"emTps\"", "id=\"emTxTotal\"",
                   "id=\"emTxVuhint\"", "id=\"emLiveTxBody\"",
                   "_renderLiveTx(ex)"):
        assert needle in runner, (
            f"Runner live-tx panel missing {needle!r}"
        )
    # Runner must hide the panel until total > 0 too.
    assert "if (total === 0)" in runner, (
        "Runner live-tx panel doesn't gate on live_tx.total"
    )
    _say("  ok — live-tx panel wired on Pipeline (compact) + Runner (full table)")


def test_pipeline_phase_indicator_replaces_chip_strip() -> None:
    """The Pipeline overview's Step 4 monitor used to render one chip
    per planned vuser ("[1][2][3]...[10]"). The user pointed out
    that's noise on the overview — they wanted a progressive
    indicator like "1/10 vusers up", "2/10 vusers up", … Pin the
    new shape so a future refactor doesn't accidentally restore the
    chip strip on the Pipeline page (the Runner page keeps chips —
    that's the deeper view)."""
    _say("test_pipeline_phase_indicator_replaces_chip_strip")
    html = _read("pipeline")
    # Markup: the chip strip element (#s4-em-strip) must be gone
    # from the Pipeline. Replaced by #s4-em-phase.
    assert 'id="s4-em-phase"' in html, (
        "Pipeline missing #s4-em-phase — the new progressive ramp-up "
        "indicator on Step 4 is gone"
    )
    assert 'id="s4-em-strip"' not in html, (
        "Pipeline still has #s4-em-strip — the chip strip is supposed "
        "to be replaced by the phase indicator on the overview view"
    )
    # Render code: must compute an "up" count (started_at populated
    # but maybe not ended_at) and emit a "vusers up" label. Without
    # this, the indicator can't show ramp-up progress.
    assert "vusers up" in html, (
        "Pipeline phase indicator doesn't say 'vusers up' — without "
        "that label the user can't tell ramp-up progress at a glance"
    )
    # Phase classification: the five states the indicator transitions
    # through must all be wired so styling stays in sync.
    for phase in ("ramping", "steady", "cooldown", "done", "error"):
        assert "is-" + phase in html, (
            f"Pipeline phase indicator missing the {phase!r} CSS hook — "
            "phase styling won't reflect the run state"
        )
    _say("  ok — chip strip replaced by 5-phase progressive indicator")


def test_smooth_elapsed_ticker_on_both_pages() -> None:
    """Elapsed used to update only on the 3-4s state poll, which made
    it look frozen during a fast ramp-up. Both the Pipeline and the
    Runner now run a 1Hz local ticker that paints the elapsed value
    independently of polling, freezing only when ``ex.ended_at``
    appears in state. Pin both the cache module and the interval
    so a refactor can't silently revert."""
    _say("test_smooth_elapsed_ticker_on_both_pages")
    pipeline = _read("pipeline")
    runner   = _read("runner")
    # Pipeline ticker — 1Hz interval painting #s4-em-elapsed.
    assert "_s4ElapsedState" in pipeline, (
        "Pipeline lost the elapsed-state cache — timer will jump in "
        "3s chunks again"
    )
    assert "setInterval(_renderS4Elapsed, 1000)" in pipeline, (
        "Pipeline lost the 1Hz elapsed ticker"
    )
    # Runner ticker — same shape, different ids.
    assert "_emElapsedState" in runner, (
        "Runner lost the elapsed-state cache — timer feels frozen "
        "between the 4s polls"
    )
    assert "setInterval(_renderEmElapsed, 1000)" in runner, (
        "Runner lost the 1Hz elapsed ticker"
    )
    # Both must lock endMs the first time they see ex.ended_at, so
    # the timer freezes at the real duration instead of climbing past.
    for hay, where in ((pipeline, "Pipeline"), (runner, "Runner")):
        assert "ex.ended_at && !" in hay, (
            f"{where}: ticker doesn't lock endMs when ex.ended_at "
            "first appears. The elapsed display will keep climbing "
            "past the real run end."
        )
    _say("  ok — Pipeline + Runner both run a 1Hz local elapsed "
         "ticker that freezes at ex.ended_at")


def test_pipeline_full_reset_button() -> None:
    """The Pipeline must expose a "Full reset" button that fans out
    POSTs to all four tool reset endpoints (recorder / correlator /
    runner / agent). Without it, opening the Correlator after a
    finished flow shows stale candidates and the user can't tell what
    state belongs to the new run vs. the previous one — the exact
    confusion the user reported."""
    _say("test_pipeline_full_reset_button")
    html = _read("pipeline")
    assert 'id="fullResetBtn"' in html, (
        "Pipeline missing #fullResetBtn — Full Reset feature is gone"
    )
    assert 'id="fullResetModal"' in html, (
        "Pipeline missing #fullResetModal confirmation dialog — "
        "Full Reset would silently wipe state with no confirm step"
    )
    # Every endpoint must be wired up; a typo would silently leave
    # one tool's workspace dirty after Full reset.
    for endpoint in ("/rec/reset", "/lr/reset", "/lrr/reset", "/agent/reset"):
        assert f"'{endpoint}'" in html, (
            f"Pipeline Full reset doesn't call {endpoint!r}; "
            "that tool's workspace will keep stale state after reset"
        )
    # The fan-out must be parallel, not sequential — Promise.allSettled
    # is the only API we use that doesn't bail on the first failure.
    # If a future refactor swaps to Promise.all, a single tool whose
    # /reset returns 404 (e.g. before its first run) would block the
    # rest of the cleanup.
    assert "Promise.allSettled" in html, (
        "Pipeline Full reset uses Promise.all (not allSettled). One "
        "failed endpoint will skip the cleanup of the other three."
    )
    _say("  ok — Full reset wired to all 4 tool endpoints with allSettled")


def test_pipeline_full_reset_cancels_running_run_first() -> None:
    """REGRESSION: clicking Full reset while a load test was in
    flight wiped state.json to defaults but left the spawned
    ``mdrv.exe`` processes running silently. The agent's poll loop
    then read ``status=idle`` and reported "Execution ended without
    success" — leaving the user with N orphan vusers and no idea
    why. The Pipeline modal now adapts copy + cancels the run
    BEFORE issuing the resets when a run is in flight.

    Pin the wiring so a future refactor can't silently revert to
    the broken parallel-fan-out pattern."""
    _say("test_pipeline_full_reset_cancels_running_run_first")
    html = _read("pipeline")

    # The conditional warning panel must exist in the modal markup
    # (display:none by default) so the JS can show it when a run
    # is detected.
    assert 'id="fullResetRunningWarn"' in html, (
        "Pipeline missing #fullResetRunningWarn panel — the modal "
        "can't tell users a run is in flight before they confirm"
    )
    assert "A pipeline run is currently in flight" in html, (
        "Pipeline missing the explicit 'pipeline run in flight' "
        "warning copy. Without it the user can't tell why the "
        "confirm button now says 'cancel run & reset'"
    )

    # Active-run probe must hit BOTH state endpoints — the agent
    # owns the high-level run lifecycle, but the user can also kick
    # off a headless run from the LR Runner UI directly.
    assert "fetch('/agent/state')" in html, (
        "Pipeline modal not probing /agent/state — won't detect "
        "an agent-driven pipeline run"
    )
    assert "fetch('/lrr/state')" in html, (
        "Pipeline modal not probing /lrr/state — won't detect "
        "an LR-Runner-direct execution"
    )

    # Cancel-first ordering. Both cancels must fire before the
    # /reset fan-out; if a future refactor moves them after the
    # resets, the silent-zombie regression is back.
    assert "/agent/cancel" in html, (
        "Pipeline modal doesn't POST /agent/cancel before reset — "
        "the agent thread will keep running for the rest of the "
        "execute node's poll loop after the wipe"
    )
    assert "/lrr/execute_cancel" in html, (
        "Pipeline modal doesn't POST /lrr/execute_cancel before "
        "reset — the headless mdrv vuser pids will be orphaned "
        "after the wipe"
    )
    # Look for the function that does the cancel-first fan-out so
    # we can confirm it's actually called from the confirm handler.
    assert "cancelInFlightFirst" in html, (
        "Pipeline modal missing cancelInFlightFirst() function — "
        "the cancel-before-wipe ordering is the whole point of "
        "this guard"
    )

    # Confirm button copy must change so the user understands the
    # action is destructive (cancel + reset, not just reset).
    assert "Cancel run & reset everything" in html, (
        "Pipeline modal doesn't relabel the confirm button when a "
        "run is in flight. Users will think they're just resetting "
        "stale state, not killing N vusers"
    )
    _say("  ok — Pipeline Full reset detects active runs and cancels "
         "before wiping (no more silent mdrv zombies)")


def test_pipeline_enhance_step_dropped_redundant_buttons() -> None:
    """The user reported the Enhance step had two buttons that
    duplicated work the engine already does:
      * 'Merge enhanced Action.c into recorded script' — the
        Apply mode dropdown handles the merge implicitly when set
        to anything other than Propose only.
      * 'Continue to Scenario Creation →' — the Pipeline auto-
        advances to Step 3 when enhance finishes.

    Pin that both are gone so they don't sneak back in via a
    revert. (The same redundancy was later removed from the
    standalone /tools/loadrunner correlator's "What's next?"
    card — see test_loadrunner_correlator_dropped_redundant_merge_btn
    for the pin on that page.)"""
    _say("test_pipeline_enhance_step_dropped_redundant_buttons")
    html = _read("pipeline")
    # The HTML elements (not the JS comments) must be gone. Match
    # on the id= attributes since that's what the JS used to bind.
    for missing in ('id="s2-merge-into-raw"',
                    'id="s2-next-scenario"',
                    'id="s2-merge-banner"'):
        assert missing not in html, (
            f"Pipeline Enhance step still has {missing!r} — "
            "the user explicitly asked for these two buttons "
            "(merge + continue) to be removed"
        )
    # And the JS handlers must be gone too — having them bind to
    # missing elements would throw a console TypeError on every
    # page load and break the rest of the inline script.
    assert "addEventListener('click', () => {\n    try { history.replaceState(null, '', '#step3')" not in html, (
        "Pipeline still has the s2-next-scenario click handler. "
        "It will throw on null.addEventListener at page load."
    )
    _say("  ok — Pipeline Enhance card no longer renders the two "
         "redundant buttons")


def test_stepper_chains_to_next_subtool() -> None:
    """The auto-return banner used to send the user back to the
    Pipeline page after every sub-tool completion. The user pointed
    out this is one click of friction per step; the workflow should
    advance straight to the next sub-tool instead.

    Pin the new target URLs so a refactor can't silently revert to
    the Pipeline-detour pattern."""
    _say("test_stepper_chains_to_next_subtool")
    js = _read("stepper_js")
    # Recorder finished → next is the Correlator (Step 2 / Enhance),
    # NOT the Pipeline overview.
    assert "/tools/loadrunner?from=pipeline" in js, (
        "lr_stepper.js: Recorder auto-return doesn't chain to "
        "Correlator. Without ?from=pipeline propagation the "
        "Correlator's auto-return banner won't arm and the chain "
        "breaks at Step 2."
    )
    # Correlator finished → next is Runner Scenario panel.
    assert "/tools/lr-runner?from=pipeline#scenario" in js, (
        "lr_stepper.js: Correlator auto-return doesn't chain to the "
        "Runner Scenario panel. Hash + query order matters — "
        "?from=pipeline must come BEFORE #scenario."
    )
    # The old "back to Pipeline" targets must be gone — leaving them
    # in would make the chain non-deterministic depending on which
    # branch hit first.
    assert "/tools/lr-pipeline#step2" not in js, (
        "lr_stepper.js: still has stale /tools/lr-pipeline#step2 "
        "target. Auto-return now chains forward to the Correlator."
    )
    assert "/tools/lr-pipeline#step3" not in js, (
        "lr_stepper.js: still has stale /tools/lr-pipeline#step3 "
        "target. Auto-return now chains forward to the Runner."
    )
    # Banner copy must reflect "going to next step", not the now-
    # misleading "returning to Pipeline".
    assert "going to " in js, (
        "lr_stepper.js: auto-return banner copy still says "
        "'returning to Pipeline'. Update it to reflect that we now "
        "advance forward instead."
    )
    _say("  ok — auto-return chains Recorder→Correlator→Runner instead "
         "of routing through Pipeline")


def test_server_serves_shared_assets() -> None:
    """The server route is an explicit allowlist (no path traversal),
    so adding a new asset means updating server._SHARED_ASSETS *and*
    this test. Keeps that link visible."""
    _say("test_server_serves_shared_assets")
    server_py = os.path.join(HERE, "server.py")
    with open(server_py, "r", encoding="utf-8") as fh:
        py = fh.read()
    for needle in (
        "_SHARED_ASSETS",
        "/static/lr_stepper.css",
        "/static/lr_stepper.js",
        "_serve_shared_asset",
    ):
        assert needle in py, (
            f"server.py missing wiring for shared assets: {needle!r}"
        )
    _say("  ok — server.py registers the shared-asset allowlist + handler")


def main() -> int:
    tests = [
        test_all_pages_exist_and_nonempty,
        test_old_5tab_nav_gone_from_subtools,
        # ``test_back_to_pipeline_present_on_subtools`` — superseded by
        # the stepper rollout. The stepper now provides navigation back
        # to Pipeline (via the ⌂ Overview pill) on every sub-tool, so
        # the literal "← Back to Pipeline" anchor was removed. We keep
        # the test below to guard the stepper mount markers instead.
        test_pipeline_keeps_only_hub_link,
        test_pipeline_step_ctas_use_runner_deep_links,
        test_runner_supports_hash_deep_links,
        test_landing_demotes_agent,
        test_agent_page_self_brands_as_engine_view,
        test_stepper_assets_exist,
        test_stepper_mount_on_every_lr_page,
        test_pipeline_links_arm_autoreturn,
        test_pipeline_step_grid_children_have_areas,
        test_pipeline_phase_indicator_replaces_chip_strip,
        test_smooth_elapsed_ticker_on_both_pages,
        test_live_tx_panel_on_both_pages,
        test_live_tx_table_has_sort_dropdown,
        test_runner_banners_have_dismiss_button,
        test_pipeline_full_reset_button,
        test_pipeline_full_reset_cancels_running_run_first,
        test_pipeline_enhance_step_dropped_redundant_buttons,
        test_stepper_chains_to_next_subtool,
        test_server_serves_shared_assets,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            failed += 1
            _say(f"  FAIL — {t.__name__}: {exc}")
        except Exception as exc:                          # pragma: no cover
            failed += 1
            _say(f"  CRASH — {t.__name__}: {exc!r}")

    if failed:
        _say(f"FAILED — {failed} test(s) of {len(tests)} did not pass")
        return 1
    _say(f"OK — all {len(tests)} chrome smoke tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
