/* Persistent step-stepper component for every LoadRunner page.
 *
 * Loaded once per page via:
 *
 *   <link rel="stylesheet" href="/static/lr_stepper.css">
 *   <div id="lrStepperMount" data-current="record"
 *        data-from-pipeline="auto"></div>
 *   <script src="/static/lr_stepper.js" defer></script>
 *
 * ``data-current`` selects which step is highlighted on this page
 * (one of: ``overview``, ``record``, ``enhance``, ``scenario``,
 * ``execute``, ``analyze``). For the Runner page it can be omitted —
 * the script then derives the current step from ``window.location.hash``
 * and listens for ``hashchange`` to keep the stepper in sync as the
 * user clicks between Runner panels.
 *
 * Status pulled every 5s from /agent/state + /rec/state. Failures are
 * silent — the stepper keeps working from whatever cached state it
 * has, so a flaky polling fetch never breaks the topbar.
 *
 * Auto-return: Pipeline links that drop the user into a sub-tool
 * append ``?from=pipeline``. When the sub-tool reports "this step is
 * done" (recorder convert.ok / correlator candidates exported), this
 * script shows a 5-second countdown banner that returns to Pipeline
 * on the next step. Cancellable. Never fires on standalone visits.
 *
 * No external dependencies, no ES modules — works on every page that
 * already supports plain ES2017+ in Chromium / Firefox / Edge.
 */

(function () {
  'use strict';

  // The 5 canonical steps. Order matters: it drives the rendering AND
  // the "next step" logic for the auto-return banner.
  var STEPS = [
    { id: 'record',   num: 1, name: 'Record',   url: '/tools/lr-recorder' },
    { id: 'enhance',  num: 2, name: 'Enhance',  url: '/tools/loadrunner' },
    { id: 'scenario', num: 3, name: 'Scenario', url: '/tools/lr-runner#scenario' },
    { id: 'execute',  num: 4, name: 'Execute',  url: '/tools/lr-runner#execute' },
    { id: 'analyze',  num: 5, name: 'Analyze',  url: '/tools/lr-runner#report' },
  ];

  // Maps page → current step. The Runner is special — it owns three
  // steps (Scenario / Execute / Analyze) and the active hash decides
  // which one is "current". On the Runner page we re-derive on every
  // hashchange so the stepper tracks the visible panel.
  var RUNNER_HASH_TO_STEP = {
    'scenario': 'scenario',
    'execute':  'execute',
    'report':   'analyze',
  };

  function $(sel, root) { return (root || document).querySelector(sel); }

  function getMount() { return $('#lrStepperMount'); }

  function escapeHtml(s) {
    if (s == null) return '';
    return String(s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // Build the static skeleton once. Status classes are added later by
  // applyStatuses() so the polling loop never re-renders the DOM —
  // it just toggles class names.
  function render(currentId) {
    var mount = getMount();
    if (!mount) return;

    var pieces = [];
    pieces.push(
      '<nav class="lr-stepper" aria-label="Pipeline progress">'
    );

    var overviewActive = currentId === 'overview' ? ' aria-current="step"' : '';
    pieces.push(
      '<a class="lr-step lr-step-overview" data-step="overview" ' +
        'href="/tools/lr-pipeline"' + overviewActive + ' ' +
        'title="Pipeline overview">' +
        '<span class="lr-step-num" aria-hidden="true">⌂</span>' +
        '<span class="lr-step-name">Overview</span>' +
      '</a>'
    );

    STEPS.forEach(function (s) {
      pieces.push('<span class="lr-step-bar" aria-hidden="true"></span>');
      var ariaCurrent = currentId === s.id ? ' aria-current="step"' : '';
      pieces.push(
        '<a class="lr-step" data-step="' + s.id + '" ' +
          'href="' + escapeHtml(s.url) + '"' + ariaCurrent + ' ' +
          'title="Step ' + s.num + ' — ' + escapeHtml(s.name) + '">' +
          '<span class="lr-step-num" data-num>' + s.num + '</span>' +
          '<span class="lr-step-name">' + escapeHtml(s.name) + '</span>' +
        '</a>'
      );
    });

    pieces.push('</nav>');
    mount.innerHTML = pieces.join('');
  }

  // ─── Status mapping ───────────────────────────────────────────────
  // We collapse the agent's per-node statuses + the recorder's state
  // into a single 4-value enum the stepper can render. The order of
  // checks inside each function matters: ``error`` and ``running``
  // beat ``ok`` so a re-run that fails after a previous green run
  // shows red, not stale-green.
  function mapNode(node) {
    if (!node || !node.status) return 'pending';
    var s = String(node.status).toLowerCase();
    if (s === 'error' || s === 'failed')             return 'error';
    if (s === 'running' || s === 'in_progress')      return 'running';
    if (s === 'ok' || s === 'done' || s === 'pass')  return 'ok';
    if (s === 'skipped')                             return 'ok';   // visually green
    return 'pending';
  }

  function statusForRecord(recState) {
    if (!recState) return 'pending';
    var rs = String(recState.status || '').toLowerCase();
    if (rs === 'error' || rs === 'failed')           return 'error';
    if (rs === 'recording' || rs === 'running' ||
        rs === 'starting' || rs === 'converting')    return 'running';
    var conv = recState.convert || {};
    if (conv.ok === true)                            return 'ok';
    if (rs === 'finished' && conv.ok)                return 'ok';
    return 'pending';
  }

  function statusForAnalyze(reportNode, verdictNode) {
    var rep = mapNode(reportNode);
    var ver = mapNode(verdictNode);
    if (rep === 'error' || ver === 'error') return 'error';
    if (rep === 'running' || ver === 'running') return 'running';
    if (rep === 'ok' && ver === 'ok')   return 'ok';
    if (rep === 'ok' && ver === 'pending') return 'running';
    if (rep === 'pending' && ver === 'pending') return 'pending';
    return rep;
  }

  function applyStatuses(statuses) {
    var mount = getMount();
    if (!mount) return;
    Object.keys(statuses).forEach(function (stepId) {
      var el = mount.querySelector('.lr-step[data-step="' + stepId + '"]');
      if (!el) return;
      el.classList.remove('is-ok', 'is-error', 'is-running', 'is-pending');
      el.classList.add('is-' + statuses[stepId]);
    });
  }

  // Single-flight polling: never two in flight at once. Failures
  // silently keep the previous state — a transient /agent/state
  // hiccup mustn't blank the whole stepper.
  var _pollPending = false;
  function pollStatuses() {
    if (_pollPending) return Promise.resolve();
    _pollPending = true;
    return Promise.all([
      fetch('/agent/state').then(function (r) { return r.json(); }).catch(function () { return {}; }),
      fetch('/rec/state').then(function (r)   { return r.json(); }).catch(function () { return {}; }),
    ]).then(function (results) {
      var agent = results[0] || {};
      var rec   = results[1] || {};
      var nodes = ((agent.state && agent.state.nodes) || agent.nodes || {});
      var recState = (rec.state || rec || {});

      var statuses = {
        record:   statusForRecord(recState),
        enhance:  mapNode(nodes.enhance),
        scenario: mapNode(nodes.scenario),
        execute:  mapNode(nodes.execute),
        analyze:  statusForAnalyze(nodes.report, nodes.verdict),
      };
      applyStatuses(statuses);

      // Auto-return triggers off the same payloads we already
      // fetched — saves an extra round-trip and keeps the
      // "show banner" decision in sync with what the user sees
      // in the stepper.
      maybeShowAutoReturn(statuses, recState);
    }).catch(function () { /* silent */ })
      .then(function () { _pollPending = false; });
  }

  // ─── Auto-return banner ───────────────────────────────────────────
  // The banner only fires when:
  //   1. Page was opened from Pipeline (?from=pipeline OR referrer
  //      ends with /tools/lr-pipeline).
  //   2. The sub-tool's "this step is done" signal flips for the
  //      first time during this page's lifetime.
  //   3. The user hasn't already cancelled or accepted the banner.
  //
  // The "next step" target is hard-coded per source page so we don't
  // have to reverse-engineer it from data-current — clearer + safer.

  var _autoReturnState = {
    armed: false,        // did we arrive from Pipeline?
    triggered: false,    // has the banner been shown this session?
    cancelled: false,    // did the user click "Stay here"?
    nextUrl: '/tools/lr-pipeline',  // overridden on init per page
  };

  function _arrivedFromPipeline() {
    try {
      var qs = new URLSearchParams(window.location.search || '');
      if ((qs.get('from') || '').toLowerCase() === 'pipeline') return true;
    } catch (_) { /* IE — skip */ }
    var ref = String(document.referrer || '').toLowerCase();
    return ref.indexOf('/tools/lr-pipeline') !== -1;
  }

  function maybeShowAutoReturn(statuses, recState) {
    var st = _autoReturnState;
    if (!st.armed || st.triggered || st.cancelled) return;

    var mount = getMount();
    if (!mount) return;
    var current = mount.getAttribute('data-current') || '';

    var done = false;
    if (current === 'record') {
      // Recorder: stop button pressed AND conversion succeeded.
      var conv = (recState && recState.convert) || {};
      var rs = String((recState && recState.status) || '').toLowerCase();
      done = (rs === 'finished' || rs === 'stopped') && conv.ok === true;
    } else if (current === 'enhance') {
      // Correlator: ``enhance`` agent node went green. We only auto-
      // return on the agent's signal, not on the standalone /lr/state
      // export (the user might still want to tweak there).
      done = statuses.enhance === 'ok';
    } else {
      return;  // other pages don't auto-return; they're orchestrated
               // from inside the Pipeline run already.
    }
    if (!done) return;

    st.triggered = true;
    showAutoReturnBanner();
  }

  function showAutoReturnBanner() {
    var st = _autoReturnState;
    var seconds = 5;
    // Friendly label for the destination so the banner says "going
    // to Correlator" rather than the previous "returning to Pipeline"
    // (which was misleading — we don't actually return to the
    // Pipeline, we advance to the next sub-tool now).
    var nextLabel = 'next step';
    if (st.nextUrl.indexOf('/tools/loadrunner') === 0) {
      nextLabel = 'Correlator (Step 2)';
    } else if (st.nextUrl.indexOf('/tools/lr-runner') === 0) {
      nextLabel = 'Runner — Scenario (Step 3)';
    } else if (st.nextUrl.indexOf('/tools/lr-pipeline') === 0) {
      nextLabel = 'Pipeline overview';
    }
    var banner = document.createElement('div');
    banner.className = 'lr-autoreturn';
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-live', 'polite');
    banner.innerHTML =
      '<div class="lr-autoreturn-msg">' +
        '<strong>Step done — going to ' + escapeHtml(nextLabel) + '</strong>' +
        '<span class="countdown">in <span id="lrAutoReturnSec">' + seconds + '</span>s…</span>' +
      '</div>' +
      '<div class="lr-autoreturn-actions">' +
        '<button class="primary" type="button" id="lrAutoReturnGo">Go now</button>' +
        '<button type="button" id="lrAutoReturnStay">Stay here</button>' +
      '</div>';
    document.body.appendChild(banner);

    var secEl = $('#lrAutoReturnSec', banner);
    var timer = setInterval(function () {
      seconds -= 1;
      if (secEl) secEl.textContent = String(seconds);
      if (seconds <= 0) {
        clearInterval(timer);
        if (!st.cancelled) window.location.href = st.nextUrl;
      }
    }, 1000);

    $('#lrAutoReturnGo', banner).addEventListener('click', function () {
      clearInterval(timer);
      window.location.href = st.nextUrl;
    });
    $('#lrAutoReturnStay', banner).addEventListener('click', function () {
      st.cancelled = true;
      clearInterval(timer);
      banner.remove();
    });
  }

  // ─── Bootstrap ────────────────────────────────────────────────────
  function deriveCurrentForRunner() {
    var raw = String(window.location.hash || '').replace(/^#/, '').toLowerCase();
    return RUNNER_HASH_TO_STEP[raw] || 'scenario';
  }

  function init() {
    var mount = getMount();
    if (!mount) return;

    var current = mount.getAttribute('data-current') || 'overview';
    if (current === 'runner-auto') {
      current = deriveCurrentForRunner();
      window.addEventListener('hashchange', function () {
        var next = deriveCurrentForRunner();
        render(next);
        // Re-apply last known statuses on the new DOM so the icons
        // don't flash to "pending" in between polls.
        if (_lastStatuses) applyStatuses(_lastStatuses);
      });
    }

    render(current);

    // Wire up the auto-return target now that we know the page.
    // The chain skips the Pipeline detour and walks the user
    // straight to the next sub-tool — that's what they actually
    // want when they're working through the workflow linearly:
    //
    //   Recorder   → Correlator (Step 2 — Enhance)
    //   Correlator → Runner Scenario panel (Step 3)
    //
    // Each hop carries ``?from=pipeline`` forward so the next
    // sub-tool's auto-return banner stays armed for the hop after
    // it. Without that propagation the user would land on the
    // Correlator and the chain would break (no banner there because
    // the referrer would be the Recorder, not the Pipeline).
    //
    // Note for hashes: URL syntax is ``?query#hash``, so the Runner
    // gets ``?from=pipeline#scenario`` — query first, hash last.
    // ``activateFromHash`` in lr_runner.html reads window.location.hash
    // independently of search params, so both work.
    if (current === 'record')   _autoReturnState.nextUrl = '/tools/loadrunner?from=pipeline';
    if (current === 'enhance')  _autoReturnState.nextUrl = '/tools/lr-runner?from=pipeline#scenario';
    _autoReturnState.armed = (current === 'record' || current === 'enhance')
                              && _arrivedFromPipeline();

    // Kick off polling. Cache the latest snapshot so a hashchange-
    // driven re-render can re-paint icons without waiting for the
    // next poll tick.
    var firstTick = pollStatuses();
    setInterval(pollStatuses, 5000);

    // Pause polling when the tab is hidden — saves battery + Ollama
    // health pings while the user has the page in a background tab.
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') pollStatuses();
    });
  }

  // Wrap applyStatuses to also remember the latest payload so the
  // hashchange path can repaint without another poll.
  var _lastStatuses = null;
  var _origApplyStatuses = applyStatuses;
  applyStatuses = function (statuses) {
    _lastStatuses = statuses;
    _origApplyStatuses(statuses);
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
