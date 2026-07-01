"""
step4_generate_final.py  —  HAR → Locust script generator

All fixes from previous versions plus:
  FIX 1 — Strip HTTP/2 pseudo-headers (:authority etc.)
  FIX 2 — URL path/QS substitution at segment boundaries
  FIX 3 — Rolling header capture after every response (Pattern C)
  FIX 4 — Per-request header injection (Pattern B)
  FIX 5 — Embedded payload substitution
           'shoppingCart.Id==686777238A' → f'shoppingCart.Id=={self.corr_id}'
  FIX 6 — Transaction names include API endpoint; correlated URL IDs use parent segment (e.g. …/shoppingCart/{id} → req_N_GET_shoppingCart)
  FIX 7 — x-dtpc stripped (Dynatrace page-timing; changes every request,
           cannot be correlated, must not be sent as a stale value)
  FIX 8 — Error logging: stderr handler + flush-print + append locust_failures.log beside script (works when UI hides console)
  FIX 9 — Parameters injected from CSV data loaded in on_start()
  FIX 10 — Strip stale session-bearing headers from HAR (cookie/content-length/host).
           cookie: Locust's HttpSession cookie jar already replays Set-Cookie correctly;
                   replaying a HAR cookie on top of a live jar is a common 403 cause (WAF).
           content-length: requests recomputes this; HAR value is unreliable.
           host: derived from --host or request URL by requests; HAR value collides on host override.
  FIX 11 — Header VALUE substitution. Any string header (e.g. Referer/Origin) that
           embeds a correlated URL id is rewritten to an f-string that picks up
           self.c_<var> at runtime. Previously only the request URL was templated.
  FIX 12 — Row-aligned CSV reads. Within ONE @task iteration, every p_* property
           returns columns from the SAME CSV row (per file). Without this,
           {"username": p_user, "password": p_pass} from one row would pull
           username from row N and password from row N+1.
  FIX 13 — Stop-on-critical-failure. A request that produces a URL-injected
           correlation reused by >=3 later requests is "critical". If it fails,
           the rest of replay_har() is aborted (cascade 4xx with None ids
           would otherwise pollute the failure log).
  FIX 14 — events.test_stop summary: top-N failing request names + audit path.
  FIX 15 — Optional curl_cffi/JA3 impersonation. Set HAR2LOCUST_IMPERSONATE=chrome120
           (or any browser profile curl_cffi supports) BEFORE launching Locust.
           If curl_cffi is installed, generated User class uses a curl_cffi-backed
           client that mimics Chrome's TLS handshake & header order — the most
           common remaining cause of 403s from sites with bot management (Akamai,
           Cloudflare, Imperva, etc.). Falls back silently to standard HttpUser
           if the env var is empty or curl_cffi is missing.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlparse, unquote

from ..shared import (
    CANDIDATES_FILE,
    FINAL_LOCUST_FILE,
    FINAL_MANIFEST_FILE,
    PARAM_CSV_PLAN_FILE,
    PARAMETERS_FILE,
    TRANSACTION_GROUPS_FILE,
    ensure_step_dirs,
    load_json,
)

# Bump when the generator's emitted-script contract changes in a way that
# affects reproducibility (variable naming, marker shape, casts, header
# stripping, etc.). Read from the manifest by anyone trying to reproduce
# a run with an older HAR2LOCUST checkout.
GENERATOR_VERSION = "1.1.0"
PSEUDO_HEADERS   = frozenset({":authority", ":method", ":path", ":scheme", ":status"})
# Headers that MUST NOT be replayed verbatim from the HAR:
#   x-dtpc          - Dynatrace RUM timing, unique per page paint
#   cookie          - replaying stale cookies on top of Locust's live cookie jar
#                     is one of the most common 403 causes (WAFs flag duplicate/stale sessions)
#   content-length  - requests/locust recomputes this; HAR value is wrong after substitution
#   host            - derived from URL/--host by requests; HAR value collides on host override
STRIP_HEADERS    = frozenset({"x-dtpc", "cookie", "content-length", "host"})

def _tx_name(idx, method, raw_url, raw_path, full_path_expr, url_candidates, group_name=None):
    """Build a readable transaction name: req_0_GET_configuration.

    When the last URL path segment was replaced via correlation (f-string path/QS),
    use the parent segment (resource name) instead of embedding the raw HAR id in the label.

    If `group_name` is supplied (this request belongs to a user-defined
    transaction group / "page"), the name is prefixed with "<group> > " so
    Locust's stats panel naturally groups related requests together.
    """
    path = urlparse(raw_url).path or "/"
    segments = [s for s in path.split("/") if s]
    api = segments[-1] if segments else "root"

    url_vals = frozenset(c["value"] for c in url_candidates)
    correlated_url = isinstance(full_path_expr, str) and full_path_expr.startswith('f"')

    if correlated_url and segments and segments[-1] in url_vals and len(segments) >= 2:
        api = segments[-2]
    elif len(api) > 20 and api.replace("-", "").replace("_", "").isalnum():
        api = segments[-2] if len(segments) >= 2 else api

    base = f"req_{idx}_{method}_{api}"
    if group_name:
        return f"{group_name} > {base}"
    return base


def run(primary_har_path, selected_candidate_ids=None, selected_param_ids=None):
    ensure_step_dirs()

    try:
        with open(primary_har_path, encoding="utf-8") as f:
            har = json.load(f)
    except Exception as exc:
        return {"ok": False, "error": f"Failed to read HAR: {exc}"}

    entries = har.get("log", {}).get("entries", [])
    if not entries:
        return {"ok": False, "error": "HAR has no entries"}

    try:
        all_candidates = load_json(CANDIDATES_FILE)["candidates"]
    except Exception:
        return {"ok": False, "error": "candidates.json missing — run Step 3 first."}

    all_params = []
    try:
        pd = load_json(PARAMETERS_FILE)
        all_params = pd.get("parameters", [])
    except Exception:
        pass

    # Optional CSV layout plan written by /select_params. Tells us, per safe_var,
    # which (file, column) pair to read at runtime. When absent we fall back to
    # the legacy convention "<safe_var>.csv" with column "<safe_var>".
    param_plan = {}
    param_layout = "split"
    try:
        with open(PARAM_CSV_PLAN_FILE, "r", encoding="utf-8") as _fp:
            _plan_doc = json.load(_fp)
        param_plan   = _plan_doc.get("params", {}) or {}
        param_layout = _plan_doc.get("layout", "split")
    except Exception:
        pass

    # Optional transaction-group definitions written by /transaction_groups.
    # Each group bundles a set of request indices under a single page name.
    # We compute:
    #   • idx_to_group     {req_idx: group_name}  — drives name prefixing
    #   • group_meta       [{name, start_idx, end_idx, indices}, ...]
    #     used to wrap each group's request range with a perf_counter and emit
    #     a synthetic Locust event on the last request in the range.
    transaction_groups: list[dict] = []
    try:
        with open(TRANSACTION_GROUPS_FILE, "r", encoding="utf-8") as _fp:
            transaction_groups = (json.load(_fp) or {}).get("groups", []) or []
    except Exception:
        pass
    idx_to_group: dict[int, str] = {}
    group_meta: list[dict] = []
    for _g in transaction_groups:
        _name = (_g or {}).get("name")
        _idxs = sorted((_g or {}).get("request_indices") or [])
        if not _name or not _idxs:
            continue
        for _i in _idxs:
            idx_to_group[int(_i)] = _name
        group_meta.append({
            "name":      _name,
            "indices":   [int(i) for i in _idxs],
            "start_idx": int(_idxs[0]),
            "end_idx":   int(_idxs[-1]),
        })
    # idx -> group whose end_idx == idx (used to fire the aggregate event)
    end_idx_to_group = {g["end_idx"]: g for g in group_meta}
    # idx -> group whose start_idx == idx (used to start the timer)
    start_idx_to_group = {g["start_idx"]: g for g in group_meta}
    # Sanity warning: group references indices outside the HAR range. We don't
    # mutate the plan here (server-side /transaction_groups already filters);
    # this is a defensive check in case the HAR shrunk after the user saved.
    _stale_group_indices = sorted({
        i for g in group_meta for i in g["indices"]
        if not (0 <= i < len(entries))
    })

    # ── Candidate selection ───────────────────────────────────────────────────
    # Only user-selected values are applied.
    candidate_ids = selected_candidate_ids or []
    known_candidate_ids = {c["id"] for c in all_candidates}
    candidates = [c for c in all_candidates if c["id"] in candidate_ids]
    stale_candidate_ids = sorted(set(candidate_ids) - known_candidate_ids)

    # ── Parameter selection ───────────────────────────────────────────────────
    # Only user-selected parameters are applied.
    param_ids = selected_param_ids or []
    known_param_keys = {p["key"] for p in all_params}
    params = [p for p in all_params if p["key"] in param_ids]
    stale_param_keys = sorted(set(param_ids) - known_param_keys)

    # ── Lookup tables ─────────────────────────────────────────────────────────
    # Keep first-seen mapping stable if duplicate values exist.
    value_to_var = {}
    for c in candidates:
        value_to_var.setdefault(c["value"], c["safe_var"])

    # Param value → list of (safe_var, key) tuples
    # We keep a list because two params CAN have the same sample_value
    # (e.g. two fields both equal "value") — we handle them all
    param_val_to_entries = {}   # sample_value -> [(safe_var, key), ...]
    for p in params:
        param_val_to_entries.setdefault(p["sample_value"], []).append(
            (p["safe_var"], p["key"])
        )
    # For simple exact-match payload sub, use first match (all have unique safe_var)
    param_val_to_var = {sv: entries[0][0] for sv, entries in param_val_to_entries.items()}

    # Keep corr and param maps SEPARATE — merged map caused param values to emit
    # __corr__ sentinel instead of __param__ sentinel, breaking CSV substitution.
    # _sub_payload handles priority internally: correlations checked before params.

    url_candidates = sorted(
        [c for c in candidates if c.get("inject_as") == "url"],
        key=lambda c: -len(c["value"]),
    )

    always_send_cands = [c for c in candidates if c.get("always_send")]

    req_header_inject = {}
    for c in candidates:
        if c.get("inject_as") == "request_header" and not c.get("always_send"):
            for ridx in c.get("reused_in_request_entries", []):
                req_header_inject.setdefault(ridx, []).append(c)

    extract_once   = {}
    extract_always = []
    for c in candidates:
        if c.get("always_send"):
            extract_always.append(c)
        else:
            extract_once.setdefault(c["response_entry_index"], []).append(c)

    # FIX 13 — identify "critical" requests. A request is critical when it
    # produces a URL-injected correlation that downstream requests rely on.
    # Threshold = 3 reused-in entries (configurable). Lower = more aggressive
    # short-circuiting; higher = more cascading failures allowed.
    CRITICAL_REUSE_THRESHOLD = 3
    critical_indices = set()
    for idx, extracts in extract_once.items():
        for c in extracts:
            if c.get("inject_as") == "url" and len(c.get("reused_in_request_entries", [])) >= CRITICAL_REUSE_THRESHOLD:
                critical_indices.add(idx)
                break

    p = urlparse(entries[0]["request"]["url"])
    base_url = f"{p.scheme}://{p.netloc}"

    # ── Emit ──────────────────────────────────────────────────────────────────
    L = []
    def emit(s=""): L.append(s)

    # File-level provenance comment so anyone reading the script can trace it
    # back to the exact inputs that produced it.
    _manifest_basename = os.path.basename(FINAL_MANIFEST_FILE)
    _har_basename      = os.path.basename(primary_har_path) if primary_har_path else "?"
    emit(f"# Generated by har2locust step4 v{GENERATOR_VERSION}")
    emit(f"# Source HAR : {_har_basename} ({len(entries)} entries)")
    emit(f"# Correlations applied: {len(candidates)}   Parameters applied: {len(params)}")
    emit(f"# Reproducibility manifest (sha256 of inputs + selections): {_manifest_basename}")
    emit("")
    emit("import csv")
    emit("import itertools")
    emit("import json")
    emit("import logging")
    emit("import os")
    emit("import sys")
    emit("import time as _time")
    emit("from datetime import datetime, timezone")
    emit("from locust import HttpUser, User, task, between, events")
    emit("")
    emit("_FAILURE_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'locust_failures.log')")
    emit("")
    emit("def _append_failure_log(line):")
    emit("    \"\"\"Always persist failures to disk — Locust is often started without a visible stdout/stderr.\"\"\"")
    emit("    try:")
    emit("        with open(_FAILURE_LOG_PATH, 'a', encoding='utf-8') as _fail_fp:")
    emit("            _fail_fp.write(line.rstrip('\\n') + '\\n')")
    emit("            _fail_fp.flush()")
    emit("            try:")
    emit("                os.fsync(_fail_fp.fileno())")
    emit("            except Exception:")
    emit("                pass")
    emit("    except Exception:")
    emit("        pass")
    emit("")
    emit("_LOG = logging.getLogger(__name__)")
    emit("# Locust replaces logging setup — attach our own handler so ERROR lines always reach stderr.")
    emit("if not _LOG.handlers:")
    emit("    _stderr_h = logging.StreamHandler(sys.stderr)")
    emit("    _stderr_h.setLevel(logging.INFO)")
    emit("    _stderr_h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(name)s] %(message)s'))")
    emit("    _LOG.addHandler(_stderr_h)")
    emit("    _LOG.setLevel(logging.INFO)")
    emit("    _LOG.propagate = False")
    emit("")
    emit("# In-memory failure counters keyed by request name; flushed at test_stop.")
    emit("_FAILURE_COUNTS = {}")
    emit("_FAILURE_FIRST_SEEN = {}")
    emit("")
    emit("@events.request.add_listener")
    emit("def _har2locust_mirror_failure_to_locust_logger(**kw):")
    emit("    \"\"\"Echo CatchResponseError into Locust's logger — visible where `locust` runs (--loglevel INFO).\"\"\"")
    emit("    if kw.get('exception') is None:")
    emit("        return")
    emit("    nm = kw.get('name') or '?'")
    emit("    _FAILURE_COUNTS[nm] = _FAILURE_COUNTS.get(nm, 0) + 1")
    emit("    _FAILURE_FIRST_SEEN.setdefault(nm, str(kw.get('exception')))")
    emit("    try:")
    emit("        logging.getLogger('locust').error(")
    emit("            '[HAR2LOCUST] failure name=%s | exc=%s | audit=%s',")
    emit("            nm,")
    emit("            kw.get('exception'),")
    emit("            _FAILURE_LOG_PATH,")
    emit("        )")
    emit("    except Exception:")
    emit("        pass")
    emit("")
    emit("@events.test_stop.add_listener")
    emit("def _har2locust_test_stop_summary(**_):")
    emit("    \"\"\"Print a top-N failure summary at the end of every test run.\"\"\"")
    emit("    log = logging.getLogger('locust')")
    emit("    if not _FAILURE_COUNTS:")
    emit("        log.info('[HAR2LOCUST] test_stop: no per-request failures captured.')")
    emit("        return")
    emit("    ranked = sorted(_FAILURE_COUNTS.items(), key=lambda kv: kv[1], reverse=True)")
    emit("    log.error('[HAR2LOCUST] test_stop: %d distinct failing request(s). Top offenders:', len(ranked))")
    emit("    for nm, cnt in ranked[:15]:")
    emit("        log.error('  %-50s  count=%d  first_seen=%s', nm, cnt, _FAILURE_FIRST_SEEN.get(nm, '?'))")
    emit("    log.error('[HAR2LOCUST] Full per-request detail: %s', _FAILURE_LOG_PATH)")
    emit("")
    # ── FIX 15 — Optional curl_cffi (JA3 impersonation) adapter ───────────────
    emit("# FIX 15 — Optional curl_cffi (JA3 / TLS impersonation) layer.")
    emit("# Enable by exporting HAR2LOCUST_IMPERSONATE=<profile> (e.g. chrome120, chrome131, safari17_0)")
    emit("# BEFORE running locust. Requires `pip install curl_cffi`.")
    emit("_IMPERSONATE = os.environ.get('HAR2LOCUST_IMPERSONATE', '').strip()")
    emit("_HAS_CURL_CFFI = False")
    emit("if _IMPERSONATE:")
    emit("    try:")
    emit("        from curl_cffi.requests import Session as _CcSession")
    emit("        _HAS_CURL_CFFI = True")
    emit("    except Exception as _cc_exc:")
    emit("        logging.getLogger('locust').warning(")
    emit("            '[HAR2LOCUST] HAR2LOCUST_IMPERSONATE=%s set but curl_cffi unavailable (%s). '")
    emit("            'Install with: pip install curl_cffi. Falling back to standard HttpUser.',")
    emit("            _IMPERSONATE, _cc_exc,")
    emit("        )")
    emit("")
    emit("if _IMPERSONATE and _HAS_CURL_CFFI:")
    emit("    class _CurlCatchResponse:")
    emit("        \"\"\"catch_response=True context manager backed by curl_cffi.\"\"\"")
    emit("        def __init__(self, resp, name, method, url, env, exc, elapsed_ms, length):")
    emit("            self._resp = resp")
    emit("            self._name = name")
    emit("            self._method = method")
    emit("            self._url = url")
    emit("            self._env = env")
    emit("            self._transport_exc = exc")
    emit("            self._elapsed_ms = elapsed_ms")
    emit("            self._length = length")
    emit("            self._verdict = None  # None | 'success' | ('failure', msg)")
    emit("            # Mirror requests.Response surface used by the generator template.")
    emit("            self.url = url")
    emit("            self.status_code = resp.status_code if resp is not None else 0")
    emit("            try: self.text = resp.text if resp is not None else ''")
    emit("            except Exception: self.text = ''")
    emit("            self.headers = dict(resp.headers) if resp is not None else {}")
    emit("            self.content = resp.content if resp is not None else b''")
    emit("            self.error = exc")
    emit("        def __enter__(self): return self")
    emit("        def __exit__(self, exc_type, exc_val, exc_tb):")
    emit("            from locust.exception import CatchResponseError as _CRE")
    emit("            verdict_exc = self._transport_exc")
    emit("            if isinstance(self._verdict, tuple) and self._verdict[0] == 'failure':")
    emit("                verdict_exc = _CRE(self._verdict[1])")
    emit("            elif self._verdict == 'success':")
    emit("                verdict_exc = None")
    emit("            self._env.events.request.fire(")
    emit("                request_type=self._method,")
    emit("                name=self._name,")
    emit("                response_time=self._elapsed_ms,")
    emit("                response_length=self._length,")
    emit("                exception=verdict_exc,")
    emit("                context={},")
    emit("                response=self._resp,")
    emit("                url=self._url,")
    emit("            )")
    emit("            return False  # don't suppress")
    emit("        def success(self): self._verdict = 'success'")
    emit("        def failure(self, msg): self._verdict = ('failure', str(msg))")
    emit("")
    emit("    _CC_ALLOWED_KW = {'headers', 'params', 'data', 'json', 'cookies', 'timeout', 'allow_redirects', 'verify'}")
    emit("")
    emit("    class _CurlCffiClient:")
    emit("        \"\"\"Drop-in replacement for locust.HttpSession that uses curl_cffi for transport.\"\"\"")
    emit("        def __init__(self, base_url, environment, impersonate):")
    emit("            self.base_url = (base_url or '').rstrip('/')")
    emit("            self.environment = environment")
    emit("            self.impersonate = impersonate")
    emit("            self._sess = _CcSession(impersonate=impersonate)")
    emit("        @property")
    emit("        def cookies(self):")
    emit("            return self._sess.cookies")
    emit("        def _absolute(self, url):")
    emit("            return url if url.startswith('http') else f\"{self.base_url}/{url.lstrip('/')}\"")
    emit("        def request(self, method, url, name=None, catch_response=False, **kwargs):")
    emit("            absolute = self._absolute(url)")
    emit("            display_name = name or absolute")
    emit("            cc_kw = {k: v for k, v in kwargs.items() if k in _CC_ALLOWED_KW}")
    emit("            start = _time.time()")
    emit("            exc = None; resp = None")
    emit("            try:")
    emit("                resp = self._sess.request(method, absolute, **cc_kw)")
    emit("            except Exception as e:")
    emit("                exc = e")
    emit("            elapsed_ms = (_time.time() - start) * 1000")
    emit("            length = len(resp.content) if (resp is not None and resp.content) else 0")
    emit("            if catch_response:")
    emit("                return _CurlCatchResponse(resp, display_name, method, absolute, self.environment, exc, elapsed_ms, length)")
    emit("            self.environment.events.request.fire(")
    emit("                request_type=method, name=display_name,")
    emit("                response_time=elapsed_ms, response_length=length,")
    emit("                exception=exc, context={}, response=resp, url=absolute,")
    emit("            )")
    emit("            if exc: raise exc")
    emit("            return resp")
    emit("        # Convenience shorthands used by some hooks; mirror requests.Session.")
    emit("        def get(self, url, **kw):    return self.request('GET', url, **kw)")
    emit("        def post(self, url, **kw):   return self.request('POST', url, **kw)")
    emit("        def put(self, url, **kw):    return self.request('PUT', url, **kw)")
    emit("        def delete(self, url, **kw): return self.request('DELETE', url, **kw)")
    emit("        def patch(self, url, **kw):  return self.request('PATCH', url, **kw)")
    emit("")
    emit("    class _CurlCffiUserBase(User):")
    emit("        abstract = True")
    emit("        def __init__(self, environment):")
    emit("            super().__init__(environment)")
    emit("            self.client = _CurlCffiClient(self.host, environment, _IMPERSONATE)")
    emit("    _USER_BASE = _CurlCffiUserBase")
    emit("    logging.getLogger('locust').info('[HAR2LOCUST] curl_cffi enabled (impersonate=%s)', _IMPERSONATE)")
    emit("else:")
    emit("    _USER_BASE = HttpUser")
    emit("")
    emit("class GeneratedUser(_USER_BASE):")
    emit(f"    host = {base_url!r}")
    emit("    wait_time = between(1, 2)")
    emit("    # FIX 13 — abort replay_har() iteration if a request that produces a key correlation")
    emit("    # (e.g. cart-creating POST) fails. Set False to measure partial-failure behavior.")
    emit("    _stop_on_critical_failure = True")
    emit("")
    emit("    def on_start(self):")

    # Correlation variables (c_ prefix = dynamic/correlated)
    for c in candidates:
        emit(f"        self.c_{c['safe_var']} = None")
    emit("        # CSV row alignment state (FIX 12):")
    emit("        self._param_iters = {}         # file_name -> itertools.cycle over rows")
    emit("        self._param_current_row = {}   # file_name -> current row dict (cleared each iteration)")
    emit("        # FIX 16 — transaction-group (page) aggregate timing:")
    emit("        #   group_name -> {'start': perf_counter(), 'failed': bool}")
    emit("        # Populated by _txn_start, drained by _txn_end / _txn_flush_all.")
    emit("        self._txn_in_flight = {}")
    emit("        logging.getLogger('locust').info('[HAR2LOCUST] Detailed HTTP failures appended to: %s', _FAILURE_LOG_PATH)")
    emit("")
    emit("    def _advance_param_rows(self):")
    emit("        \"\"\"FIX 12 — call at the start of every @task iteration so every p_* property reads")
    emit("        from a freshly-advanced row. Prevents column misalignment when a CSV provides multiple")
    emit("        related params (e.g. username + password from the same row).\"\"\"")
    emit("        self._param_current_row = {}")
    emit("")
    emit("    def _txn_start(self, group_name):")
    emit("        \"\"\"FIX 16 — start the wall-clock timer for a transaction group (\"page\").\"\"\"")
    emit("        self._txn_in_flight[group_name] = {'start': _time.perf_counter(), 'failed': False}")
    emit("")
    emit("    def _txn_mark_failed(self, group_name):")
    emit("        \"\"\"Mark the in-flight transaction group as failed so the aggregate event is red.\"\"\"")
    emit("        info = self._txn_in_flight.get(group_name)")
    emit("        if info is not None:")
    emit("            info['failed'] = True")
    emit("")
    emit("    def _txn_end(self, group_name, abort_reason=None):")
    emit("        \"\"\"Fire a synthetic Locust event aggregating the group's wall-clock time and failure flag.\"\"\"")
    emit("        info = self._txn_in_flight.pop(group_name, None)")
    emit("        if info is None:")
    emit("            return")
    emit("        elapsed_ms = (_time.perf_counter() - info['start']) * 1000")
    emit("        failed = info['failed'] or bool(abort_reason)")
    emit("        exc = None")
    emit("        if failed:")
    emit("            exc = Exception(abort_reason or 'one or more requests in this group failed')")
    emit("        try:")
    emit("            events.request.fire(")
    emit("                request_type='TXN',")
    emit("                name=group_name,")
    emit("                response_time=elapsed_ms,")
    emit("                response_length=0,")
    emit("                exception=exc,")
    emit("                context={},")
    emit("            )")
    emit("        except Exception as _exc:")
    emit("            _LOG.warning('[HAR2LOCUST] could not fire TXN event for %s: %s', group_name, _exc)")
    emit("")
    emit("    def _txn_flush_all(self, abort_reason='aborted: critical request failed'):")
    emit("        \"\"\"Close every in-flight group at once (used when replay_har aborts early).\"\"\"")
    emit("        for name in list(self._txn_in_flight.keys()):")
    emit("            self._txn_end(name, abort_reason=abort_reason)")
    emit("")
    emit("    def _extract_json_at_path(self, obj, path):")
    emit("        current = obj")
    emit("        path = path.replace(']', '')")
    emit("        for token in path.split('.'):")
    emit("            for part in token.split('['):")
    emit("                if not part:")
    emit("                    continue")
    emit("                if part.isdigit():")
    emit("                    try:")
    emit("                        current = current[int(part)]")
    emit("                    except (IndexError, TypeError):")
    emit("                        return None")
    emit("                else:")
    emit("                    if not isinstance(current, dict):")
    emit("                        return None")
    emit("                    current = current.get(part)")
    emit("                if current is None:")
    emit("                    return None")
    emit("        return current")
    emit("")
    emit("    def _next_param(self, file_name, column, default):")
    emit("        \"\"\"Return a CSV-driven parameter value.")
    emit("        Row alignment (FIX 12): within ONE @task iteration, repeated calls for the same")
    emit("        file return columns from the SAME row. _advance_param_rows() (called at the top")
    emit("        of replay_har) clears the cache so the next iteration sees the next row.\"\"\"")
    emit("        if file_name not in self._param_iters:")
    emit("            # Look first under outputs/param_files/ (when running via Step 6 from repo root),")
    emit("            # then under the directory next to this script (when running ad-hoc).")
    emit("            candidates_paths = [")
    emit("                os.path.join('param_files', file_name),")
    emit("                os.path.join(os.path.dirname(os.path.abspath(__file__)), 'param_files', file_name),")
    emit("            ]")
    emit("            csv_path = next((p for p in candidates_paths if os.path.exists(p)), None)")
    emit("            if csv_path is not None:")
    emit("                with open(csv_path, newline='', encoding='utf-8') as f:")
    emit("                    rows = list(csv.DictReader(f))")
    emit("                self._param_iters[file_name] = itertools.cycle(rows) if rows else itertools.repeat({})")
    emit("            else:")
    emit("                self._param_iters[file_name] = itertools.repeat({})")
    emit("        if file_name not in self._param_current_row:")
    emit("            self._param_current_row[file_name] = next(self._param_iters[file_name], {}) or {}")
    emit("        return self._param_current_row[file_name].get(column, default)")
    emit("")
    emit("    def _fail_response(self, req_name, resp, body_preview_len=1200):")
    emit("        \"\"\"Log failed HTTP responses and attach useful context to Locust failure output.\"\"\"")
    emit("        try:")
    emit("            raw = resp.text")
    emit("            body_preview = (raw[:body_preview_len] if raw else '') or '(empty)'")
    emit("        except Exception:")
    emit("            body_preview = '(unreadable)'")
    emit("        url = getattr(resp, 'url', '(unknown URL)')")
    emit("        status = getattr(resp, 'status_code', '?')")
    emit("        transport_err = getattr(resp, 'error', None)")
    emit("        sid = resp.headers.get('session-id') if getattr(resp, 'headers', None) else None")
    emit("        tx = resp.headers.get('transaction-id') if getattr(resp, 'headers', None) else None")
    emit("        corr_snapshot = {k: v for k, v in vars(self).items() if k.startswith('c_') and v is not None}")
    emit("        corr_txt_parts = []")
    emit("        for _ck, _cv in sorted(corr_snapshot.items()):")
    emit("            _s = str(_cv)")
    emit("            if len(_s) > 160:")
    emit("                _s = _s[:160] + '…'")
    emit("            corr_txt_parts.append(f'{_ck}={_s}')")
    emit("        corr_txt = ', '.join(corr_txt_parts) if corr_txt_parts else '(no c_* set)'")
    emit("        _LOG.error(")
    emit("            \"[%s] HTTP %s %s | corr[%s] | session-id=%s transaction-id=%s | transport=%s | body=%s\",")
    emit("            req_name,")
    emit("            status,")
    emit("            url,")
    emit("            corr_txt,")
    emit("            sid,")
    emit("            tx,")
    emit("            transport_err,")
    emit("            body_preview,")
    emit("        )")
    emit("        try:")
    emit("            print(")
    emit("                f\"[HAR2LOCUST FAIL] {req_name} HTTP {status} {url} | corr[{corr_txt}] | body={body_preview[:300]}{'…' if len(body_preview) > 300 else ''}\",")
    emit("                file=sys.stderr,")
    emit("                flush=True,")
    emit("            )")
    emit("        except Exception:")
    emit("            pass")
    emit("        _ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')")
    emit("        _append_failure_log(")
    emit("            f'{_ts}\\t{req_name}\\t{status}\\t{repr(url)}\\tsession_id={sid}\\ttransaction_id={tx}\\tcorr={corr_txt}\\tbody={repr(body_preview[:2000])}'")
    emit("        )")
    emit("        snippet = body_preview.replace('\\n', ' ').strip()")
    emit("        if len(snippet) > 400:")
    emit("            snippet = snippet[:400] + '…'")
    emit("        msg = f'HTTP {status}'")
    emit("        if snippet and snippet != '(empty)':")
    emit("            msg = f'{msg} | {snippet}'")
    emit("        resp.failure(msg)")
    emit("")

    # Parameter properties (p_ prefix = parameterised / CSV-driven)
    # Each property reads its column from the CSV chosen by /select_params.
    # When `layout == "split"` (default): file = "<safe_var>.csv", column = safe_var.
    # When `layout == "merged"`         : every property reads the same merged
    #                                     CSV; row-alignment in `_next_param`
    #                                     ensures one task iteration consumes
    #                                     exactly one row across all params.
    seen_props = set()
    for p_item in params:
        sv     = p_item["safe_var"]
        sample = p_item["sample_value"]
        col    = p_item["csv_column"]
        if sv in seen_props:
            continue
        seen_props.add(sv)

        plan_entry = param_plan.get(sv) or {}
        file_name  = plan_entry.get("file")   or f"{sv}.csv"
        col_name   = plan_entry.get("column") or col

        emit(f"    @property")
        emit(f"    def p_{sv}(self):")
        emit(f"        # PARAM [{p_item['value_type']}] path='{p_item['key']}'"
             f"  file=param_files/{file_name}  column={col_name}")
        emit(f"        return self._next_param({file_name!r}, {col_name!r}, {sample!r})")
        emit("")

    emit("")
    emit("    @task")
    emit("    def replay_har(self):")
    emit("        # FIX 12 — start a fresh CSV row for parameter values so multi-column rows stay aligned.")
    emit("        self._advance_param_rows()")
    emit("")
    if not candidates:
        emit("        # NOTE: Generated with ZERO correlation candidates — URLs/payloads are literal HAR values.")
        emit("        # Re-run Step 4 after selecting candidates (e.g. shopping cart id from POST /shoppingCart).")
        emit("")

    for idx, entry in enumerate(entries):
        req     = entry["request"]
        method  = req.get("method", "GET")
        raw_url = req.get("url", "")
        pu      = urlparse(raw_url)
        raw_path = pu.path or "/"
        raw_qs   = pu.query

        # FIX 2: path + QS substitution
        path_expr = _sub_segment(raw_path, url_candidates)
        if raw_qs:
            qs_expr        = _sub_segment(unquote(raw_qs), url_candidates)
            full_path_expr = _merge_path_qs(path_expr, qs_expr)
        else:
            full_path_expr = path_expr

        group_name = idx_to_group.get(idx)
        tx_name = _tx_name(idx, method, raw_url, raw_path, full_path_expr, url_candidates, group_name)  # FIX 6 / FIX 16

        # FIX 16 — open the page-level timer right before this group's first request.
        if idx in start_idx_to_group:
            _grp = start_idx_to_group[idx]
            emit(f"        # ── BEGIN TRANSACTION GROUP: {_grp['name']!r} "
                 f"(requests {_grp['start_idx']}..{_grp['end_idx']}) ──")
            emit(f"        self._txn_start({_grp['name']!r})")

        emit(f"        # ── {tx_name} ──")

        # ── Headers ──────────────────────────────────────────────────────────
        raw_headers = {
            h["name"]: h["value"]
            for h in req.get("headers", [])
            if h.get("name") and h.get("value")
            and h["name"].lower() not in PSEUDO_HEADERS   # FIX 1
            and h["name"].lower() not in STRIP_HEADERS    # FIX 7 (x-dtpc)
        }

        extra = {}
        existing_lower = {k.lower() for k in raw_headers}

        for c in always_send_cands:
            if idx > c["response_entry_index"]:
                if c["key"].lower() not in existing_lower:
                    extra[c["key"]] = c["safe_var"]

        for c in req_header_inject.get(idx, []):
            if c["key"].lower() not in existing_lower:
                extra[c["key"]] = c["safe_var"]

        has_headers = bool(raw_headers or extra)
        if has_headers:
            # raw_headers preserves HAR insertion order (Python 3.7+ dicts) — important for
            # WAF/bot-manager fingerprinting that scores on header order.
            emit(f"        headers_{idx} = {{}}")
            for hname, hval in raw_headers.items():
                if hval in value_to_var:
                    # Whole header value is a tracked correlation token — use the variable directly.
                    emit(f"        headers_{idx}[{hname!r}] = self.c_{value_to_var[hval]}")
                else:
                    # FIX 11 — try partial substitution (Referer/Origin/etc. embedding cart ids etc.)
                    expr = _sub_segment(hval, url_candidates)
                    emit(f"        headers_{idx}[{hname!r}] = {expr}")
            for hname, safe_var in extra.items():
                emit(f"        headers_{idx}[{hname!r}] = self.c_{safe_var}  # correlated")

        # ── Payload ──────────────────────────────────────────────────────────
        post_text   = req.get("postData", {}).get("text", "")
        has_payload = False
        if post_text:
            try:
                cooked = _sub_payload(json.loads(post_text), value_to_var, params)
                emit(f"        payload_{idx} = {_payload_code(cooked)}")
                has_payload = True
            except Exception:
                pass

        # ── Request call ──────────────────────────────────────────────────────
        call = f"        with self.client.request({method!r}, {full_path_expr}"
        if has_headers:
            call += f", headers=headers_{idx}"
        if has_payload:
            call += f", json=payload_{idx}"
        call += f", name={tx_name!r}, catch_response=True) as resp_{idx}:"
        emit(call)

        # FIX 8 — error logging (+ FIX 13 critical-failure short-circuit, FIX 16 group failure flag)
        emit(f"            if resp_{idx}.status_code >= 400:")
        emit(f"                self._fail_response({tx_name!r}, resp_{idx})")
        if group_name:
            emit(f"                self._txn_mark_failed({group_name!r})")
        if idx in critical_indices:
            emit(f"                if self._stop_on_critical_failure:")
            emit(f"                    _LOG.error('[HAR2LOCUST] Critical request %s failed — aborting iteration to avoid cascade.', {tx_name!r})")
            emit(f"                    self._txn_flush_all('aborted: critical request {tx_name} failed')")
            emit(f"                    return")
        emit(f"            else:")
        emit(f"                resp_{idx}.success()")

        # ── Capture from response ─────────────────────────────────────────────
        for c in extract_once.get(idx, []):
            var = f"self.c_{c['safe_var']}"
            # Emit a human-readable comment explaining what is being captured
            src_label = "response header" if c["source"] == "response_header" else "response body"
            emit(f"            # c_ CORRELATE [{c['pattern']}] capture {c['key']!r} = {c['value']!r}  from {src_label}")
            emit(f"            # Used in: {', '.join(c.get('consumer_request_names', [])[:3])}")
            if c["source"] == "response_header":
                emit(f"            _v = resp_{idx}.headers.get({c['key']!r})")
                emit(f"            if _v is not None: {var} = _v")
            else:
                emit(f"            try:")
                emit(f"                _body = json.loads(resp_{idx}.text)")
                emit(f"                _v = self._extract_json_at_path(_body, {c['key']!r})")
                emit(f"                if _v is not None: {var} = _v")
                emit(f"            except Exception: pass")

        for c in extract_always:
            var = f"self.c_{c['safe_var']}"
            emit(f"            # CORRELATE [C] rolling header {c['key']!r} — capture latest after every response")
            emit(f"            _v = resp_{idx}.headers.get({c['key']!r})")
            emit(f"            if _v is not None: {var} = _v  # rolling — always use latest")

        # FIX 16 — close the page-level timer after this group's last request.
        if idx in end_idx_to_group:
            _grp = end_idx_to_group[idx]
            emit(f"        self._txn_end({_grp['name']!r})")
            emit(f"        # ── END TRANSACTION GROUP: {_grp['name']!r} ──")

        emit("")

    # FIX 16 — defensive: flush any still-in-flight groups when replay_har
    # finishes normally. Should be a no-op when every group has a matching
    # end_idx in range, but protects against edge cases (e.g. malformed plan).
    if group_meta:
        emit("        # FIX 16 — safety net: close any unfinished transaction groups.")
        emit("        if self._txn_in_flight:")
        emit("            self._txn_flush_all('replay_har completed with open groups')")
        emit("")

    script = "\n".join(L)
    with open(FINAL_LOCUST_FILE, "w", encoding="utf-8") as f:
        f.write(script)

    warnings = []
    if stale_candidate_ids:
        warnings.append(
            f"{len(stale_candidate_ids)} previously-selected correlation id(s) no longer exist "
            f"in candidates.json (HAR likely re-uploaded). Ignored: {stale_candidate_ids[:5]}"
            f"{'…' if len(stale_candidate_ids) > 5 else ''}. Re-run Step 3 + reselect in the UI."
        )
    if stale_param_keys:
        warnings.append(
            f"{len(stale_param_keys)} previously-selected parameter key(s) no longer exist "
            f"in parameters.json. Ignored: {stale_param_keys[:5]}"
            f"{'…' if len(stale_param_keys) > 5 else ''}."
        )
    if not candidates and candidate_ids:
        warnings.append(
            "Generated WITHOUT any correlations: every selected candidate id was stale. "
            "URLs / payloads will use HAR literals; expect 4xx on session-dependent endpoints."
        )
    if _stale_group_indices:
        warnings.append(
            f"{len(_stale_group_indices)} transaction-group index/indices outside the current HAR "
            f"range were ignored: {_stale_group_indices[:5]}"
            f"{'…' if len(_stale_group_indices) > 5 else ''}. Re-save the groups in the UI."
        )

    # ── Manifest sidecar (reproducibility) ────────────────────────────────────
    # Records the exact inputs and selections used to produce this final_locust.py.
    # Useful for diffing/git history, support tickets, and re-creating the same
    # script after the HAR or candidates are regenerated.
    manifest = _build_manifest(
        primary_har_path=primary_har_path,
        entries=entries,
        all_candidates=all_candidates,
        all_params=all_params,
        candidate_ids=candidate_ids,
        param_ids=param_ids,
        candidates=candidates,
        params=params,
        url_candidates=url_candidates,
        always_send_cands=always_send_cands,
        critical_indices=critical_indices,
        stale_candidate_ids=stale_candidate_ids,
        stale_param_keys=stale_param_keys,
        warnings=warnings,
        script_text=script,
        param_layout=param_layout,
        param_plan=param_plan,
        transaction_groups=group_meta,
    )
    try:
        with open(FINAL_MANIFEST_FILE, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
    except Exception as exc:
        # Manifest is best-effort — never fail script generation because of it.
        warnings.append(f"Manifest write failed: {exc}")

    msg = (
        f"Script generated — {len(candidates)} correlations, "
        f"{len(params)} parameters, {len(entries)} requests."
    )
    if warnings:
        msg += f" ({len(warnings)} warning(s).)"

    return {
        "ok":     True,
        "message": msg,
        "details": {
            "output":               FINAL_LOCUST_FILE,
            "manifest":             FINAL_MANIFEST_FILE,
            "generator_version":    GENERATOR_VERSION,
            "total_requests":       len(entries),
            "correlations_applied": len(candidates),
            "parameters_applied":   len(params),
            "url_substitutions":    len(url_candidates),
            "rolling_headers":      [c["key"] for c in always_send_cands],
            "stripped_headers":     list(STRIP_HEADERS | PSEUDO_HEADERS),
            "critical_requests":    sorted(critical_indices),
            "warnings":             warnings,
            "stale_candidate_ids":  stale_candidate_ids,
            "stale_param_keys":     stale_param_keys,
        },
    }


# ── Manifest builder ──────────────────────────────────────────────────────────

def _sha256_file(path):
    if not path or not os.path.exists(path):
        return None
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
    except Exception:
        return None
    return h.hexdigest()


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else None


def _build_manifest(*, primary_har_path, entries, all_candidates, all_params,
                    candidate_ids, param_ids, candidates, params,
                    url_candidates, always_send_cands, critical_indices,
                    stale_candidate_ids, stale_param_keys, warnings, script_text,
                    param_layout="split", param_plan=None,
                    transaction_groups=None):
    """Capture every input + decision needed to reproduce this generation."""
    selected_candidate_summary = [
        {
            "id":            c["id"],
            "key":           c.get("key"),
            "safe_var":      c.get("safe_var"),
            "pattern":       c.get("pattern"),
            "inject_as":     c.get("inject_as"),
            "always_send":   bool(c.get("always_send")),
            "source":        c.get("source"),
            "reuse_count":   len(c.get("reused_in_request_entries", [])),
            "gen_request":   c.get("gen_request_name"),
        }
        for c in candidates
    ]
    selected_param_summary = [
        {
            "key":       p.get("key"),
            "safe_var":  p.get("safe_var"),
            "source":    p.get("source"),
            "file":      p.get("file"),
            "column":    p.get("column"),
        }
        for p in params
    ]

    return {
        "generator_version":  GENERATOR_VERSION,
        "generated_at_utc":   datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_har": {
            "path":     primary_har_path,
            "sha256":   _sha256_file(primary_har_path),
            "entries":  len(entries),
        },
        "inputs": {
            "candidates_file":         CANDIDATES_FILE,
            "candidates_file_sha256":  _sha256_file(CANDIDATES_FILE),
            "candidates_available":    len(all_candidates),
            "parameters_file":         PARAMETERS_FILE,
            "parameters_file_sha256":  _sha256_file(PARAMETERS_FILE),
            "parameters_available":    len(all_params),
        },
        "selection": {
            "selected_candidate_ids": sorted(candidate_ids),
            "selected_param_keys":    sorted(param_ids),
            "stale_candidate_ids":    stale_candidate_ids,
            "stale_param_keys":       stale_param_keys,
        },
        "applied": {
            "correlations":           selected_candidate_summary,
            "parameters":             selected_param_summary,
            "url_substitutions":      len(url_candidates),
            "rolling_headers":        [c["key"] for c in always_send_cands],
            "critical_request_idx":   sorted(critical_indices),
            "stripped_headers":       sorted(STRIP_HEADERS | PSEUDO_HEADERS),
            "param_csv_layout":       param_layout,
            "param_csv_plan":         param_plan or {},
            "transaction_groups":     transaction_groups or [],
        },
        "output": {
            "script":           FINAL_LOCUST_FILE,
            "script_sha256":    _sha256_text(script_text),
        },
        "warnings": warnings,
    }


# ── URL / path helpers ────────────────────────────────────────────────────────

def _sub_segment(s, url_candidates):
    """Replace dynamic values at segment boundaries. Returns Python expression."""
    result  = s
    changed = False
    DELIMS  = frozenset("/=&?,")

    for c in url_candidates:
        val = c["value"]
        if val not in result:
            continue
        ref = "{self.c_" + c["safe_var"] + "}"
        out = []
        i   = 0
        while i < len(result):
            if result[i:i+len(val)] == val:
                lo = (i == 0) or (result[i-1] in DELIMS)
                ro = (i+len(val) == len(result)) or (result[i+len(val)] in DELIMS)
                if lo and ro:
                    out.append(ref)
                    i += len(val)
                    changed = True
                    continue
            out.append(result[i])
            i += 1
        result = "".join(out)

    if changed:
        return 'f"' + result.replace("\\", "\\\\") + '"'
    return repr(s)


def _merge_path_qs(path_expr, qs_expr):
    pf = path_expr.startswith('f"')
    qf = qs_expr.startswith('f"')
    if pf or qf:
        pi = path_expr[2:-1] if pf else path_expr[1:-1]
        qi = qs_expr[2:-1]   if qf else qs_expr[1:-1]
        return f'f"{pi}?{qi}"'
    return repr(path_expr[1:-1] + "?" + qs_expr[1:-1])


# ── Payload helpers ───────────────────────────────────────────────────────────

def _sub_payload(obj, value_to_var, params):
    """
    Recursively substitute in payload.
    Key-aware substitution: when multiple params share the same sample_value,
    the one whose key suffix matches the current JSON key is preferred.
    - Exact match   → {__corr__: safe_var, __type__: leaf_type}
    - Exact param   → {__param__: safe_var, __type__: leaf_type}
    - Embedded match → {__embed__: parts}

    __type__ records the consumer-side JSON leaf type ("str", "int", "float",
    "bool"). _payload_code uses it to coerce the captured runtime value back
    into the type the original HAR consumer expected. This is required when
    a numeric correlation captured from the response (int) is later embedded
    as a quoted string in another request body, or vice versa.
    """
    def _leaf_type(v):
        if isinstance(v, bool):
            return "bool"
        if isinstance(v, int):
            return "int"
        if isinstance(v, float):
            return "float"
        return "str"
    # Build: sample_value -> list of (safe_var, full_key)
    # Sorted longest-key-first so more-specific paths match before shorter ones
    param_val_index = {}
    for p in params:
        param_val_index.setdefault(p["sample_value"], []).append(
            (p["safe_var"], p["key"])
        )

    def _best_param(val, current_json_key):
        """Return safe_var for best matching param for this value+key context."""
        entries = param_val_index.get(val)
        if not entries:
            return None
        if len(entries) == 1:
            return entries[0][0]
        # Multiple params share the same sample value.
        # Prefer the one whose key ends with current_json_key.
        for sv, full_key in entries:
            leaf = full_key.split(".")[-1].split("[")[0]
            if leaf == current_json_key:
                return sv
        # Fallback: first match
        return entries[0][0]

    # Track which corr values have already been substituted in this payload tree.
    # For arrays, only the FIRST element matching a corr var gets replaced;
    # subsequent identical elements keep their literal value so you don't end up
    # with ['self.c_skus', 'self.c_skus', 'self.c_skus'] for a skus array.
    used_corr_in_array = set()

    def _sub(obj, current_key="", inside_list=False):
        if isinstance(obj, dict):
            return {k: _sub(v, k, False) for k, v in obj.items()}
        if isinstance(obj, list):
            result_list = []
            seen_in_this_list = set()
            for item in obj:
                s_item = str(item) if not isinstance(item, str) else item
                # If this value already used as corr in this list, keep as literal
                if s_item in value_to_var and s_item in seen_in_this_list:
                    result_list.append(item)
                else:
                    if s_item in value_to_var:
                        seen_in_this_list.add(s_item)
                    result_list.append(_sub(item, current_key, True))
            return result_list
        if not isinstance(obj, (str, int, float, bool)):
            return obj
        s = str(obj) if not isinstance(obj, str) else obj
        t = _leaf_type(obj)

        # Exact match — correlation takes priority over param
        if s in value_to_var:
            return {"__corr__": value_to_var[s], "__type__": t}
        best_sv = _best_param(s, current_key)
        if best_sv:
            return {"__param__": best_sv, "__type__": t}

        # Embedded match — search for both corr and param values within the string
        # Build flat param_vals for embedded matching (value -> safe_var, first match)
        flat_param_vals = {v: entries[0][0] for v, entries in param_val_index.items()}
        all_subs = sorted(
            list(value_to_var.items()) + list(flat_param_vals.items()),
            key=lambda x: -len(x[0])
        )
        working = s
        changed = False
        SENT    = "\x00"
        markers = {}   # marker_key -> (type, safe_var)
        for val, var in all_subs:
            if val in working:
                kind   = "corr" if val in value_to_var else "param"
                marker = f"{SENT}{kind}:{var}{SENT}"
                markers[f"{kind}:{var}"] = (kind, var)
                working = working.replace(val, marker)
                changed = True

        if not changed:
            return obj

        parts = []
        for seg in working.split(SENT):
            if ":" in seg and seg in markers:
                kind, var = markers[seg]
                parts.append({f"__{kind}__": var})
            elif seg:
                parts.append(seg)
        return {"__embed__": parts}

    return _sub(obj)


def _payload_code(obj, indent=0):
    pad  = "    " * indent
    pad1 = "    " * (indent + 1)

    def _cast(expr, target_type):
        # Coerce captured runtime value back into the type the original HAR
        # consumer used. No-op when already correct type.
        if target_type == "str":
            return f"str({expr})"
        if target_type == "int":
            return f"int({expr})"
        if target_type == "float":
            return f"float({expr})"
        if target_type == "bool":
            return f"bool({expr})"
        return expr

    if isinstance(obj, dict):
        # Marker dicts now carry both the variable name AND the consumer-side
        # leaf type (__type__) so we can coerce on injection.
        if "__corr__" in obj:
            var = obj["__corr__"]
            t   = obj.get("__type__", "str")
            return _cast(f"self.c_{var}", t)
        if "__param__" in obj:
            var = obj["__param__"]
            t   = obj.get("__type__", "str")
            # CSV params are always read as strings; only cast away from str
            # when the consumer expected a non-string type.
            if t == "str":
                return f"self.p_{var}"
            return _cast(f"self.p_{var}", t)
        if "__embed__" in obj:
            fstr = ""
            for p in obj["__embed__"]:
                if isinstance(p, dict) and "__corr__" in p:
                    fstr += "{self.c_" + p["__corr__"] + "}"
                elif isinstance(p, dict) and "__param__" in p:
                    fstr += "{self.p_" + p["__param__"] + "}"
                else:
                    fstr += str(p).replace("{","{{").replace("}","}}")
            return 'f"' + fstr + '"'
        if not obj:
            return "{}"
        items = [f"{pad1}{k!r}: {_payload_code(v, indent+1)}" for k, v in obj.items()]
        return "{" + "\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(obj, list):
        if not obj:
            return "[]"
        return "[" + "\n" + ",\n".join(f"{pad1}{_payload_code(v, indent+1)}" for v in obj) + "\n" + pad + "]"
    return repr(obj)
