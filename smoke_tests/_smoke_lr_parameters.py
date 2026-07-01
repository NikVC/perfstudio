"""Smoke tests for Step 7 — UI-driven parameterisation.

Background
----------
Stage 3 builds an ``unmatched`` list of dynamic-looking values whose
producer the auto-correlator couldn't find. These are typically vuser-
side test data (usernames, mobile numbers, emails, dates) — values the
test driver supplies per iteration, not the server.

The Step 7 UI promotes any of those rows into a real VuGen parameter:
the user picks a type (File / .dat or Date/Time — the surface was
trimmed to these two on 2026-06-25; see ``_VALID_PARAM_TYPES`` in
stage4_correlation_decision.py for the rationale), names it, and
Stage 5 replaces every occurrence of the recorded literal with
``{<param_name>}`` while the export bundle ships:

  - the Action.c rewrite (`{PARAM}` everywhere the literal lived),
  - a runnable ``<script>.prm`` parameter file at the script root,
  - one ``<PARAM>.dat`` per ``param_type='file'`` row,
  - the ``.usr`` updated to point at the .prm,
  - an audit ``parameters.json`` under ``_correlator/``.

What this smoke locks in
------------------------
1.  Stage 4 validation rejects bad rows (invalid identifier, unknown
    type, name collision with an existing var).
2.  Stage 4 round-trips a valid parameter selection into
    ``allowed_vars.json::parameters[]``.
3.  Stage 5 replaces the literal with ``{NAME}`` across every consumer
    of the matching unmatched row, and increments
    ``manifest.parameter_replacements``.
4.  Stage 5 refuses to ship a parameter whose recorded literal isn't
    in any consumer span (e.g. an upstream pass already rewrote it).
5.  The export zip contains ``<script>.prm``, ``<PARAM>.dat`` for file
    types, and ``_correlator/parameters.json``.
6.  The .usr file references the .prm (otherwise VuGen parameg.dll
    fails to initialise the parameter table at replay time).

Run with::

    python smoke_tests/_smoke_lr_parameters.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))


_TESTS_RUN = 0
_TESTS_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _TESTS_RUN
    _TESTS_RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    _TESTS_FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ---------------------------------------------------------------------------
# Fixture builder — one anchor request and two consumer requests that each
# reference a vuser-side literal (``USER_NV`` and ``9876543210``). Stage 3
# treats these as ``unmatched`` because nothing in the recorded responses
# produces them — exactly the scenario Step 7 is designed for.
# ---------------------------------------------------------------------------

def _make_fixture(action_c_text: str, requests: list[dict],
                  snapshots: list[dict]) -> str:
    tmp = tempfile.mkdtemp(prefix="lr_param_smoke_")
    parsed = {"requests": requests, "auto_headers": []}
    with open(os.path.join(tmp, "parsed_action.json"), "w", encoding="utf-8") as f:
        json.dump(parsed, f)
    with open(os.path.join(tmp, "snapshots_merged.json"), "w", encoding="utf-8") as f:
        json.dump({"snapshots": snapshots}, f)
    with open(os.path.join(tmp, "Action.c"), "w", encoding="utf-8") as f:
        f.write(action_c_text)
    with open(os.path.join(tmp, "Action.filtered.c"), "w", encoding="utf-8") as f:
        f.write(action_c_text)
    return tmp


def _login_fixture() -> tuple[str, list[dict], list[dict]]:
    """A 3-request flow:
        R0: GET /home          (anchor — nothing dynamic here)
        R1: POST /login        (body carries the username + mobile)
        R2: GET /profile?mobile=… (query carries the mobile)
    Neither value appears in any recorded response so Stage 3 emits
    both as unmatched rows. Values are chosen to clear Stage 3's
    ``_looks_interesting`` heuristic (≥ 5 chars; short pure-letter
    strings need a digit to qualify, so the username is alphanumeric).
    """
    USERNAME = "testuser20260616"   # 16 chars, mixed letter+digit
    MOBILE   = "9876543210"         # 10-digit pure-numeric
    snapshots = [
        {
            "snapshot_id": "t1", "order": 1, "source_file": "t1.inf",
            "kept_body": True,
            "request":  {"url": "https://shop.example.com/home",
                         "method": "GET", "host": "shop.example.com",
                         "headers": {}, "body": ""},
            "response": {"status_code": 200,
                         "headers": {"Content-Type": "text/html"},
                         "body": "<html>welcome</html>"},
            "timing":   {"started_ts_ms": 1_000_000, "duration_ms": 50},
        },
        {
            "snapshot_id": "t2", "order": 2, "source_file": "t2.inf",
            "kept_body": True,
            "request":  {"url": "https://shop.example.com/login",
                         "method": "POST", "host": "shop.example.com",
                         "headers": {"Content-Type": "application/json"},
                         "body": json.dumps({"username": USERNAME,
                                              "mobile":   MOBILE})},
            "response": {"status_code": 200,
                         "headers": {"Content-Type": "application/json"},
                         "body": json.dumps({"ok": True})},
            "timing":   {"started_ts_ms": 1_000_100, "duration_ms": 80},
        },
        {
            "snapshot_id": "t3", "order": 3, "source_file": "t3.inf",
            "kept_body": True,
            "request":  {"url": f"https://shop.example.com/profile?mobile={MOBILE}",
                         "method": "GET", "host": "shop.example.com",
                         "headers": {}, "body": ""},
            "response": {"status_code": 200,
                         "headers": {"Content-Type": "application/json"},
                         "body": json.dumps({"name": "TestUser"})},
            "timing":   {"started_ts_ms": 1_000_200, "duration_ms": 60},
        },
    ]

    action_c_lines = ["Action() {\n"]
    requests: list[dict] = []
    cursor = len(action_c_lines[0])
    blocks = [
        ('home',
         '    web_url("home",\n'
         '        "URL=https://shop.example.com/home",\n'
         '        LAST);\n',
         "GET", "https://shop.example.com/home", "/home", ""),
        ('login',
         '    web_custom_request("login",\n'
         '        "URL=https://shop.example.com/login",\n'
         '        "Method=POST",\n'
         '        "Body={\\"username\\":\\"' + USERNAME + '\\",'
                 '\\"mobile\\":\\"' + MOBILE + '\\"}",\n'
         '        LAST);\n',
         "POST", "https://shop.example.com/login", "/login",
         '{"username":"' + USERNAME + '","mobile":"' + MOBILE + '"}'),
        ('profile_' + MOBILE,
         '    web_url("profile_' + MOBILE + '",\n'
         '        "URL=https://shop.example.com/profile?mobile=' + MOBILE + '",\n'
         '        LAST);\n',
         "GET", f"https://shop.example.com/profile?mobile={MOBILE}",
         "/profile", ""),
    ]
    for idx, (step_name, line, method, url, path, body) in enumerate(blocks):
        span_start = cursor + line.find('"' + step_name + '"')
        span_end_inclusive = cursor + len(line) - 2  # before the trailing '\n'
        action_c_lines.append(line)
        existing = []
        if step_name == "login":
            body_json = json.loads(body)
        else:
            body_json = None
        requests.append({
            "step_name":       step_name,
            "method":          method,
            "url":             url,
            "snap_token":      str(idx + 1),
            "raw_span":        [span_start, span_end_inclusive],
            "headers":         {},
            "query":           url.split("?", 1)[1] if "?" in url else "",
            "path":            path,
            "body":            body,
            "body_kind":       "json" if body else "raw",
            "body_json":       body_json,
            "existing_params": existing,
        })
        cursor += len(line)
    action_c_lines.append("    return 0;\n}\n")
    return "".join(action_c_lines), requests, snapshots


def _run_stage3(ws: str) -> dict:
    if "tools.loadrunner.steps.stage3_dependency_analysis" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage3_dependency_analysis"]
    from tools.loadrunner.steps import stage3_dependency_analysis as s3
    s3.PARSED_ACTION_FILE    = os.path.join(ws, "parsed_action.json")
    s3.SNAPSHOTS_MERGED_FILE = os.path.join(ws, "snapshots_merged.json")
    s3.CANDIDATES_FILE       = os.path.join(ws, "candidates.json")
    s3.ensure_lr_dirs        = lambda: None
    s3.run()
    with open(s3.CANDIDATES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _bind_stage4(ws: str):
    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE    = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE  = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs     = lambda: None
    return s4


def _bind_stage5(ws: str):
    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply as s5
    lr_shared.ACTION_FILE          = os.path.join(ws, "Action.c")
    lr_shared.ACTION_FILTERED_FILE = os.path.join(ws, "Action.filtered.c")
    s5.ACTION_FILTERED_FILE        = lr_shared.ACTION_FILTERED_FILE
    s5.ALLOWED_VARS_FILE  = os.path.join(ws, "allowed_vars.json")
    s5.PARSED_ACTION_FILE = os.path.join(ws, "parsed_action.json")
    outputs = os.path.join(ws, "outputs")
    os.makedirs(outputs, exist_ok=True)
    s5.LR_OUTPUTS              = outputs
    s5.ACTION_CORRELATED_FILE  = os.path.join(outputs, "Action_correlated.c")
    s5.ACTION_DIFF_FILE        = os.path.join(outputs, "Action_correlated.diff")
    s5.LR_MANIFEST_FILE        = os.path.join(outputs, "loadrunner.manifest.json")
    s5.LR_EXPORT_ZIP           = os.path.join(outputs, "loadrunner_export.zip")
    s5.SNAPSHOTS_DIR           = os.path.join(ws, "_snapshots_unused")
    s5.ensure_lr_dirs          = lambda: None
    return s5


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

# Constants that match the values seeded in _login_fixture(). Keeping
# them at module scope means every test pulls the same literals and a
# typo-fix in the fixture flows through the whole suite.
_USERNAME_LITERAL = "testuser20260616"
_MOBILE_LITERAL   = "9876543210"


def t_stage3_emits_unmatched_for_vuser_data() -> None:
    """Sanity: Stage 3 must surface both vuser-side literals as
    unmatched rows. Without these, Step 7 has nothing to parameterise."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    cdoc = _run_stage3(ws)
    unmatched = cdoc.get("unmatched") or []
    values = {u.get("value") for u in unmatched}
    _assert(_USERNAME_LITERAL in values,
            "Stage 3 emits the username literal as unmatched (vuser-side data)",
            f"got values={values!r}")
    _assert(_MOBILE_LITERAL in values,
            "Stage 3 emits the mobile literal as unmatched (vuser-side data)",
            f"got values={values!r}")


def t_stage4_validates_parameter_rows() -> None:
    """Bad rows must be rejected; valid rows must round-trip."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)

    # Reject: invalid identifier (starts with digit).
    bad = s4.save_allowed_vars(
        selections=[],
        parameter_selections=[{
            "param_type": "file",
            "param_name": "1USERNAME",  # ← invalid
            "value": _USERNAME_LITERAL,
            "location": "body",
            "field": "username",
            "rows": [_USERNAME_LITERAL, "alice", "bob"],
        }],
    )
    _assert(bad.get("ok") is True,
            "save_allowed_vars succeeds even when a parameter row is bad "
            "(it just emits a warning and skips that row)",
            f"got {bad!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    _assert((av.get("parameters") or []) == [],
            "invalid identifier '1USERNAME' is dropped, NOT persisted",
            f"got {av.get('parameters')!r}")

    # Reject: unknown param_type.
    bad2 = s4.save_allowed_vars(
        selections=[],
        parameter_selections=[{
            "param_type": "magic",  # ← unknown
            "param_name": "USERNAME",
            "value": _USERNAME_LITERAL,
            "location": "body",
            "field": "username",
        }],
    )
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    _assert((av.get("parameters") or []) == [],
            "unknown param_type 'magic' is dropped",
            f"got {av.get('parameters')!r}")

    # Accept: a clean File row with rows[].
    good = s4.save_allowed_vars(
        selections=[],
        parameter_selections=[{
            "param_type": "file",
            "param_name": "USERNAME",
            "value": _USERNAME_LITERAL,
            "location": "body",
            "field": "username",
            "rows": [_USERNAME_LITERAL, "alice", "bob", "carol"],
            "select_next_row": "Sequential",
            "update_value_on": "Each iteration",
        }],
    )
    _assert(good.get("ok") is True,
            "save_allowed_vars succeeds with a valid File parameter",
            f"got {good!r}")
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    params = av.get("parameters") or []
    _assert(len(params) == 1 and params[0]["param_name"] == "USERNAME",
            "valid File row round-trips to allowed_vars.parameters[]",
            f"got {params!r}")
    if params:
        p0 = params[0]
        _assert(p0.get("rows") == [_USERNAME_LITERAL, "alice", "bob", "carol"],
                "rows[] preserved verbatim through Stage 4",
                f"got {p0.get('rows')!r}")
        _assert(p0.get("consumers") and len(p0["consumers"]) >= 1,
                "consumer list rebuilt from candidates.json (UI's view "
                "is post-collapse; the canonical list lives in stage 3)")


def t_stage4_validates_name_collision() -> None:
    """A parameter sharing a name with an existing correlation var
    (or another parameter) must be rejected — the .prm + Action.c would
    otherwise alias two different things to the same {PARAM} expansion."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    res = s4.save_allowed_vars(
        selections=[],
        parameter_selections=[
            {"param_type": "file", "param_name": "DUP",
             "value": _USERNAME_LITERAL, "location": "body", "field": "username",
             "rows": [_USERNAME_LITERAL]},
            {"param_type": "date_time", "param_name": "DUP",
             "value": _MOBILE_LITERAL, "location": "query", "field": "mobile",
             "format": "%Y-%m-%d", "offset": ""},
        ],
    )
    # Save still succeeds, but only the FIRST row makes it through —
    # the validator drops subsequent collisions with a warning.
    with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
        av = json.load(f)
    params = av.get("parameters") or []
    _assert(res.get("ok") is True,
            "save_allowed_vars succeeds even with a name-collision row",
            f"got {res!r}")
    _assert(len(params) <= 1,
            "duplicate param_name is dropped (validator + name registry)",
            f"got {len(params)} param(s): {[p.get('param_name') for p in params]!r}")


def t_stage5_replaces_literal_in_action_c() -> None:
    """End-to-end: pick USERNAME (file) and MOBILE (date_time),
    apply, and verify Action.c has the literals rewritten and the
    manifest reports the right counts.

    Both ``file`` and ``date_time`` are the two surviving parameter
    types after the 2026-06-25 trim. Stage 5 doesn't care which
    type the parameter is for the REPLACE step — it walks every
    consumer span and rewrites the literal regardless of type."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    res = s4.save_allowed_vars(
        selections=[],
        parameter_selections=[
            {"param_type": "file", "param_name": "USERNAME",
             "value": _USERNAME_LITERAL, "location": "body", "field": "username",
             "rows": [_USERNAME_LITERAL, "alice", "bob"]},
            {"param_type": "date_time", "param_name": "MOBILE",
             "value": _MOBILE_LITERAL, "location": "query", "field": "mobile",
             "format": "%Y-%m-%d", "offset": ""},
        ],
    )
    _assert(res.get("ok") is True,
            "Stage 4 accepts both parameters",
            f"got {res!r}")

    s5 = _bind_stage5(ws)
    out = s5.run()
    _assert(bool(out.get("ok")),
            "Stage 5 succeeds with two parameters in allowed_vars.json",
            f"got {out!r}")

    with open(s5.ACTION_CORRELATED_FILE, "r", encoding="utf-8") as f:
        rewritten = f.read()
    _assert("{USERNAME}" in rewritten,
            "Action.c carries {USERNAME} expansion (replaces the username literal)",
            "expansion missing")
    _assert("{MOBILE}" in rewritten,
            "Action.c carries {MOBILE} expansion (replaces the mobile literal)",
            "expansion missing")
    _assert(_USERNAME_LITERAL not in rewritten,
            "raw username literal removed from Action.c — no half-correlation",
            "raw literal still present")
    # The mobile number was used in two distinct positions in the
    # profile request (step name + URL query). Both should be rewritten;
    # zero stragglers.
    _assert(_MOBILE_LITERAL not in rewritten,
            "raw mobile literal removed from every position "
            "(step name AND URL query) — multi-position consumer replace works",
            "raw literal still present")

    with open(s5.LR_MANIFEST_FILE, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    _assert(manifest.get("parameter_count") == 2,
            "manifest.parameter_count == 2",
            f"got {manifest.get('parameter_count')}")
    _assert(manifest.get("parameter_replacements", 0) >= 3,
            "manifest.parameter_replacements >= 3 "
            "(username once + mobile in step name + URL = 3 hits min)",
            f"got {manifest.get('parameter_replacements')}")
    pnames = sorted(p["param_name"] for p in manifest.get("parameters", []))
    _assert(pnames == ["MOBILE", "USERNAME"],
            "manifest.parameters lists both rows by name",
            f"got {pnames!r}")


def t_stage5_skips_when_literal_missing() -> None:
    """If a stage upstream of Stage 5 has already rewritten the
    recorded literal (correlation, custom_param, rolling header), the
    parameter row's value won't be in any consumer span. Stage 5 must
    skip-with-reason rather than ship a no-op .prm + .dat that would
    confuse the user ("the parameter exists but does nothing")."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    s4.save_allowed_vars(
        selections=[],
        parameter_selections=[{
            "param_type": "file",
            "param_name": "USERNAME",
            # Literal that does NOT appear anywhere in the recorded
            # Action.c — simulates "already rewritten upstream".
            "value": "GHOST_VALUE_NOT_IN_FIXTURE",
            "location": "body",
            "field": "username",
            "rows": ["alice"],
        }],
    )
    # Stage 4 saves the row with a single-element synthetic consumer
    # list (because the (value, location, field) triple matches no
    # current Stage 3 unmatched entry). Stage 5's defensive gate then
    # finds zero occurrences of the literal anywhere in Action.c and
    # parks the row in parameters_skipped[] with a clear reason — the
    # explicit "skip with reason" beats the alternative of shipping a
    # .dat / .prm pair that does nothing on replay.
    s5 = _bind_stage5(ws)
    out = s5.run()
    _assert(bool(out.get("ok")),
            "Stage 5 still succeeds when a parameter has no matching consumer",
            f"got {out!r}")
    with open(s5.LR_MANIFEST_FILE, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    skipped = manifest.get("parameters_skipped") or []
    _assert(len(skipped) == 1,
            "parameter with missing literal lands in parameters_skipped[]",
            f"got skipped={skipped!r}")


def t_export_zip_ships_prm_and_dat() -> None:
    """The export bundle must include the runnable .prm + .dat at the
    script root, plus the audit JSON under ``_correlator/``. Without
    the .prm, VuGen IDE silently treats the script as parameter-less
    and the {PARAM} expansions in Action.c become literal text on
    replay — every request fires with the literal "{USERNAME}" in the
    payload."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    s4.save_allowed_vars(
        selections=[],
        parameter_selections=[
            {"param_type": "file", "param_name": "USERNAME",
             "value": _USERNAME_LITERAL, "location": "body", "field": "username",
             "rows": [_USERNAME_LITERAL, "alice", "bob", "carol"]},
            {"param_type": "date_time", "param_name": "TIMESTAMP",
             "value": _MOBILE_LITERAL, "location": "query", "field": "mobile",
             "format": "%Y-%m-%dT%H:%M:%S", "offset": ""},
        ],
    )
    s5 = _bind_stage5(ws)
    out = s5.run()
    _assert(bool(out.get("ok")),
            "Stage 5 succeeds with file + date_time params",
            f"got {out!r}")
    with zipfile.ZipFile(s5.LR_EXPORT_ZIP, "r") as zf:
        names = sorted(zf.namelist())
        # Read the .prm + .dat + .usr into memory for content checks.
        prm_text = ""
        dat_text = ""
        usr_text = ""
        audit_text = ""
        for n in names:
            if n.endswith(".prm"):
                prm_text = zf.read(n).decode("utf-8")
            if n.endswith("USERNAME.dat"):
                dat_text = zf.read(n).decode("utf-8")
            if n.endswith(".usr"):
                usr_text = zf.read(n).decode("utf-8")
            if n.endswith("/_correlator/parameters.json"):
                audit_text = zf.read(n).decode("utf-8")

    _assert(any(n.endswith(".prm") for n in names),
            "export zip ships <script>.prm at the script root",
            f"namelist sample: {names[:8]}")
    _assert(any(n.endswith("USERNAME.dat") for n in names),
            "export zip ships USERNAME.dat for the file-type parameter",
            f"namelist sample: {names[:12]}")
    _assert("[parameter:USERNAME]" in prm_text,
            ".prm declares [parameter:USERNAME]",
            f"prm head:\n{prm_text[:400]!r}")
    _assert("Type=Table" in prm_text,
            "USERNAME parameter declared as Type=Table (canonical "
            "single-column data-file token). The VuGen UI dropdown "
            "labels this type 'File', but the underlying .prm "
            "contract VuGen 25's Parameter List dialog enumerator "
            "parses uses ``Type=Table`` as the token. Real recorded "
            ".prm files (ogarling/LR-script-demo and PerformIQ Wiki) "
            "and the Gatling AI extension's loadrunner-conversion "
            "skill all use ``Type=Table`` for this workflow. With "
            "``Type=File`` the section was COMPLETELY ABSENT from "
            "VuGen 25's Parameter List dialog tree on 2026-06-24 — "
            "the enumerator doesn't recognise 'File' as a type token, "
            "so the section is silently dropped. Lock the canonical "
            "token in here so a future refactor can't regress to the "
            "invisible-parameter failure mode.",
            f"prm head:\n{prm_text[:400]!r}")
    _assert("Type=File\n" not in prm_text,
            "USERNAME parameter is NOT declared as Type=File — that "
            "token is the UI dropdown label, not the .prm contract, "
            "and VuGen 25's dialog enumerator drops sections that "
            "carry it.",
            f"prm head:\n{prm_text[:400]!r}")
    _assert("Filename=USERNAME.dat" in prm_text,
            ".prm references USERNAME.dat via the legacy "
            "``Filename=`` alias (preserved for VuGen 12.x / older "
            "compatibility)",
            f"prm head:\n{prm_text[:400]!r}")
    # ── Canonical keys for VuGen 25's dialog auto-populate ──────────
    # The 2026-06-25 user report: "still i do not see auto .dat path
    # is populated". Root cause was that we only emitted the LEGACY
    # ``Filename=`` / ``Column=`` keys — VuGen 25's Parameter List
    # dialog reads ``Table=`` / ``ColumnName=`` (canonical) to
    # populate the "File path:" textbox on first load. Lock the
    # canonical keys in so a future "let's drop the alias mess"
    # refactor can't regress to the blank-textbox failure mode.
    _assert("Table=USERNAME.dat" in prm_text,
            ".prm carries the CANONICAL ``Table=USERNAME.dat`` key "
            "(VuGen 25's dialog reads this on first load to populate "
            "the File path textbox — without it the field stays "
            "blank even though the .dat is right next to the .prm; "
            "bug reported 2026-06-25)",
            f"prm head:\n{prm_text[:400]!r}")
    _assert("ColumnName=USERNAME" in prm_text,
            ".prm carries the CANONICAL ``ColumnName=USERNAME`` key "
            "(VuGen 25's dialog reads this to populate the column "
            "picker dropdown on first load — without it the 'By "
            "name' dropdown stays empty)",
            f"prm head:\n{prm_text[:400]!r}")
    _assert("[parameter:TIMESTAMP]" in prm_text,
            "TIMESTAMP (date_time) section is present",
            f"prm:\n{prm_text}")
    _assert("Type=DateTime" in prm_text,
            "TIMESTAMP carries Type=DateTime (slashless canonical token)",
            f"prm:\n{prm_text}")
    _assert("GenerateNewVal=EachIteration" in prm_text,
            "TIMESTAMP carries GenerateNewVal=EachIteration "
            "(slashless canonical token — bug fix from 2026-06-25 "
            "'Time is not working')",
            f"prm:\n{prm_text}")
    # The .dat now carries a column-name header on row 1 (matching
    # ``Column=USERNAME`` + ``FirstDataLineIsName=True`` in the .prm).
    # Without this, VuGen's "Parameter List" dialog opens to an empty
    # File-path field even when the .dat sits beside the .prm.
    _assert(dat_text.strip().splitlines() ==
            ["USERNAME", _USERNAME_LITERAL, "alice", "bob", "carol"],
            "USERNAME.dat carries the column-name header followed by "
            "every row from the UI textarea, in order",
            f"dat content:\n{dat_text!r}")
    usr_text_lf = usr_text.replace("\r\n", "\n")
    _assert("ParameterFile=loadrunner_correlated.prm\n" in usr_text_lf,
            ".usr ParameterFile= points at the runnable .prm "
            "(not blank — VuGen would otherwise ignore the parameters)",
            f"usr head:\n{usr_text[:600]}")
    _assert(audit_text and "USERNAME" in audit_text,
            "_correlator/parameters.json shipped with the audit data",
            f"audit head:\n{audit_text[:400]}")


def t_prm_dialog_key_contract_for_every_type() -> None:
    """Locks in the VuGen "Parameter List" dialog key contract for
    every supported parameter type.

    ── 2026-06-25: surface trimmed to File + Date/Time ───────────────
    Random Number, Iteration Number, Unique Number, Group Name,
    Vuser ID, and Load Generator Name were removed from the validator
    (see ``_VALID_PARAM_TYPES`` in stage4_correlation_decision.py)
    and their emit branches in ``_render_prm``. They were dead surface
    area — every real recording the user shipped used either File
    (.dat) for username/mobile/contactId/business-day dates, or
    Date/Time for request timestamps. The trimmed scope keeps the
    type picker focused and the smoke surface honest.

    What this test still locks in
    -----------------------------
    Every ``[parameter:NAME]`` section in the rendered .prm needs a
    minimum set of keys for VuGen 12.x..25.x's Parameter List dialog
    to enumerate AND render the row. For File: canonical
    ``Table=``/``ColumnName=`` keys (the legacy ``Filename=``/
    ``Column=`` aliases ride along for back-compat). For Date/Time:
    the full canonical key set (Type=DateTime, Format=,
    Offset=, OffsetType=None, WorkingDaysOnly=No,
    GenerateNewVal=EachIteration, OriginalValue=).

    Background — Date/Time required key set
    ---------------------------------------
    Three bugs that historically broke Date/Time replay:

      1. ``Type=Date/Time`` (slashed): VuGen 25 splits Type on
         non-alphanumerics — slashed form parses as ['Date','Time']
         and matches no registered type → section silently dropped
         from the dialog.
      2. ``GenerateNewVal=Each iteration`` (with space): canonical
         token is the slashless ``EachIteration``. Spaced form
         parses but VuGen's Date/Time engine falls back to the
         default ``EachOccurrence`` policy so {NAME} renders a
         fresh timestamp on every reference (not what the user
         wants when they need ONE timestamp per iteration).
      3. ``Offset=0`` numeric default: legacy VuGen accepted bare
         ``0`` as "zero seconds"; VuGen 25 treats a bare numeric
         Offset as a UNIX epoch literal and silently fails the
         strftime coercion. Canonical default is BLANK.

    This test is the regression guard for all three.
    """
    from tools.lr_recorder.vugen_packager import _render_prm

    parameters = [
        {"param_name": "P_FILE", "param_type": "file",
         "value": "alpha", "rows": ["alpha", "beta", "gamma"],
         "select_next_row": "Sequential",
         "update_value_on": "Each iteration",
         "out_of_range": "Continue with last value"},
        {"param_name": "P_DATE", "param_type": "date_time",
         "value": "2025-12-11T07:00:00.000Z",
         "format": "%Y-%m-%dT%H:%M:%S", "offset": ""},
        {"param_name": "P_DATE_OFFSET", "param_type": "date_time",
         "value": "2026-01-01", "format": "%Y-%m-%d", "offset": "+1D"},
    ]
    prm = _render_prm(parameters, "loadrunner_correlated")

    sections: dict[str, str] = {}
    current_name = None
    current_lines: list[str] = []
    for line in prm.splitlines():
        if line.startswith("[parameter:") and line.endswith("]"):
            if current_name is not None:
                sections[current_name] = "\n".join(current_lines)
            current_name = line[len("[parameter:"):-1]
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_name is not None:
        sections[current_name] = "\n".join(current_lines)

    expected_names = {"P_FILE", "P_DATE", "P_DATE_OFFSET"}
    _assert(set(sections) == expected_names,
            "_render_prm emits one section per parameter (only "
            "File + Date/Time after the 2026-06-25 surface trim)",
            f"got {sorted(sections)!r}")

    for pname, block in sections.items():
        _assert(f"ParamName={pname}" in block,
                f"{pname}: ParamName=<name> emitted")
        _assert(f"OriginalParameterName={pname}" in block,
                f"{pname}: OriginalParameterName=<name> emitted "
                "(dialog enumeration key)",
                f"section:\n{block!r}")
        # Every non-File type now also emits GenerateNewVal — VuGen's
        # canonical key for "when to refresh the value". The historical
        # emit only had UpdateValueOn= (an alias VuGen 12 accepts but
        # 25's dialog ignores).
        if pname != "P_FILE":
            _assert("GenerateNewVal=" in block,
                    f"{pname}: GenerateNewVal= emitted (canonical VuGen "
                    "key for refresh policy)",
                    f"section:\n{block!r}")

    # ── File: must emit Type=Table, NOT Type=File ─────────────────────
    # VuGen 25's "Parameter List" dialog enumerator looks for
    # ``Type=Table`` as the token for the type its UI dropdown LABELS
    # as "File" (single-column .dat substitution). Real recorded .prm
    # files (ogarling/LR-script-demo and the PerformIQ Wiki reference)
    # plus the Gatling AI extension's loadrunner-conversion skill all
    # use ``Type=Table`` for this workflow. When we emit ``Type=File``
    # the section is COMPLETELY ABSENT from VuGen 25's dialog tree —
    # the enumerator doesn't recognise "File" as a type token, so the
    # section is silently dropped (bug reported 2026-06-24 — only
    # ``Random`` was visible, ``File`` and ``DateTime`` weren't). The
    # token name MUST match the canonical .prm contract, NOT the UI
    # dropdown label. Lock the right token in here so a future
    # "let's match the UI label" refactor can't silently regress to
    # the invisible-parameter failure mode.
    file_block = sections["P_FILE"]
    _assert("Type=Table\n" in file_block + "\n",
            "P_FILE: Type=Table emitted (canonical token VuGen 25's "
            "Parameter List dialog enumerator recognises for this "
            "type; the UI dropdown LABELS it 'File' but the .prm "
            "contract uses 'Table' — evidence: ogarling/LR-script-"
            "demo, PerformIQ Wiki, gatling-ai-extensions skill).",
            f"section:\n{file_block!r}")
    _assert("Type=File\n" not in file_block,
            "P_FILE: Type=File is NOT emitted (UI dropdown label, not "
            "the .prm contract token — using it makes VuGen 25's "
            "Parameter List dialog drop the section silently).",
            f"section:\n{file_block!r}")
    # ── File: canonical Table= + ColumnName= keys ─────────────────────
    # These canonical keys are what VuGen 25's Parameter List dialog
    # reads to AUTO-POPULATE the "File path:" textbox and column
    # picker on first load. The legacy ``Filename=`` / ``Column=``
    # aliases parse cleanly but are not what the modern dialog reads
    # for auto-populate, so the textbox stays blank. Bug reported
    # 2026-06-25 — fixed by adding the canonical keys; this
    # assertion locks them in against a future refactor regression.
    _assert("Table=P_FILE.dat" in file_block,
            "P_FILE: canonical ``Table=P_FILE.dat`` key emitted "
            "(VuGen 25's dialog reads this to populate the File path "
            "textbox on first load).",
            f"section:\n{file_block!r}")
    _assert("ColumnName=P_FILE" in file_block,
            "P_FILE: canonical ``ColumnName=P_FILE`` key emitted "
            "(VuGen 25's dialog reads this to populate the column "
            "picker dropdown on first load).",
            f"section:\n{file_block!r}")
    _assert("Filename=P_FILE.dat" in file_block,
            "P_FILE: legacy ``Filename=`` alias kept for VuGen 12.x "
            "back-compat (harmless when modern VuGen reads Table= "
            "first; legacy VuGen reads Filename= and ignores Table=).",
            f"section:\n{file_block!r}")
    # ── 2026-06-26: ``Column=`` now emits the 1-based COLUMN INDEX
    # (not the column name) so VuGen 25's "By number" radio in the
    # Parameter List dialog auto-populates correctly. The column
    # NAME is in ``ColumnName=`` (asserted above). For a singleton
    # File parameter the index is always 1.
    _assert("Column=1" in file_block,
            "P_FILE: ``Column=`` carries the 1-based column index "
            "(canonical for VuGen 25's 'By number' radio; was the "
            "column NAME pre-2026-06-26, but VuGen's dialog reads "
            "ColumnName= for the textual form anyway).",
            f"section:\n{file_block!r}")
    _assert("ColumnsCount=1" in file_block,
            "P_FILE: ``ColumnsCount=1`` for a non-sharing File "
            "parameter (set per-group; 2+ for shared multi-column "
            ".dat files).",
            f"section:\n{file_block!r}")

    # ── Date/Time: full canonical key set ─────────────────────────────
    # Without ALL of these, VuGen 25's Parameter List dialog skips the
    # section even when the .prm parses cleanly. This is the recurring
    # bug the user reported on 2026-06-22.
    for dt_name in ("P_DATE", "P_DATE_OFFSET"):
        block = sections[dt_name]
        _assert("Type=DateTime\n" in block + "\n",
                f"{dt_name}: Type=DateTime emitted (slashless canonical "
                "token; UI dropdown label is 'Date/Time' WITH a slash, "
                "but the .prm contract token has NO slash — VuGen 25's "
                "enumerator splits on non-alphanumerics, so a slashed "
                "token like ``Type=Date/Time`` parses as ['Date', "
                "'Time'] which matches no registered type and the "
                "section is silently dropped from the dialog tree).",
                f"section:\n{block!r}")
        _assert("Type=Date/Time" not in block,
                f"{dt_name}: slashed Type=Date/Time NOT emitted "
                "(would cause the dialog enumerator to drop the "
                "section silently — bug reported 2026-06-24).",
                f"section:\n{block!r}")
        _assert("OffsetType=None" in block,
                f"{dt_name}: OffsetType=None emitted",
                f"section:\n{block!r}")
        _assert("WorkingDaysOnly=No" in block,
                f"{dt_name}: WorkingDaysOnly=No emitted",
                f"section:\n{block!r}")
        # 2026-06-25: canonical token is ``EachIteration`` (no space).
        # The spaced form ``Each iteration`` parses but VuGen 25's
        # Date/Time engine falls back to ``EachOccurrence`` semantics
        # — {NAME} renders a fresh timestamp on every reference
        # instead of caching one per iteration. The user reported
        # "Time is not working" — this was a contributor.
        _assert("GenerateNewVal=EachIteration" in block,
                f"{dt_name}: GenerateNewVal=EachIteration emitted "
                "(slashless canonical token; the spaced form 'Each "
                "iteration' makes VuGen 25's Date/Time engine fall "
                "back to per-occurrence semantics — bug reported "
                "2026-06-25 'Time is not working')",
                f"section:\n{block!r}")
        _assert("GenerateNewVal=Each iteration" not in block,
                f"{dt_name}: spaced 'Each iteration' NOT emitted "
                "(regression guard — that's the broken form)",
                f"section:\n{block!r}")
    # 2026-06-25: Offset= must default to BLANK (not ``0``). Legacy
    # VuGen accepted bare ``0`` as "zero seconds", but VuGen 25
    # treats a bare numeric Offset as a UNIX epoch literal and
    # silently fails the strftime coercion. Blank is the canonical
    # default per the PerformIQ sample.
    _assert("Offset=\n" in sections["P_DATE"]
            or sections["P_DATE"].rstrip().endswith("Offset="),
            "P_DATE: Offset= emitted BLANK when user supplied no "
            "offset (VuGen 25 treats numeric ``0`` as a UNIX epoch "
            "literal and fails the strftime coercion — bug reported "
            "2026-06-25 'Time is not working')",
            f"section:\n{sections['P_DATE']!r}")
    _assert("Offset=0\n" not in sections["P_DATE"],
            "P_DATE: Offset=0 NOT emitted (regression guard against "
            "the historical 'numeric 0 means zero seconds' default)",
            f"section:\n{sections['P_DATE']!r}")
    _assert("Offset=+1D" in sections["P_DATE_OFFSET"],
            "P_DATE_OFFSET: Offset=+1D preserved verbatim from user input",
            f"section:\n{sections['P_DATE_OFFSET']!r}")


def t_dat_file_drops_header_row_from_data() -> None:
    """The .dat must NOT contain the parameter name as a data row.

    Background
    ----------
    On 2026-06-22 the user shipped a script where ``p_email.dat``
    was generated as::

        p_email          ← column header (correct)
        p_email          ← data row 1 (WRONG — repeats the header)
        hello@hi21.com   ← data row 2

    VuGen would then cycle through ``p_email`` (literal string) as
    the first iteration's parameter value — every replay would
    submit ``email={"p_email"}`` to the server, which is essentially
    an undebuggable failure mode for the user.

    Root cause was a stale UI state echoing the param name back into
    the textarea's first line. We fix it defensively in two places:

      1. Stage 4 normalises ``rows[]`` by dropping any row whose
         stripped value equals the parameter name.
      2. ``_render_dat_file`` does the same on the way out, so even
         if a malformed ``allowed_vars.json`` lands on disk the
         shipped .dat is clean.

    This test pins both layers.
    """
    from tools.lr_recorder.vugen_packager import _render_dat_file

    # Case 1: malformed rows[] (header echoed as row 1). Must produce
    # a clean .dat with the header once + the one real value.
    out = _render_dat_file(["p_email", "hello@hi21.com"],
                           column_name="p_email")
    lines = out.splitlines()
    _assert(lines == ["p_email", "hello@hi21.com"],
            "_render_dat_file: drops the header-echo row, keeps real data",
            f"got {lines!r}")

    # Case 2: whitespace variants of the header are also dropped —
    # users routinely paste with trailing newlines / spaces.
    out2 = _render_dat_file(["p_email", "  p_email  ", "alice", "bob"],
                            column_name="p_email")
    _assert(out2.splitlines() == ["p_email", "alice", "bob"],
            "_render_dat_file: strips header rows regardless of whitespace",
            f"got {out2!r}")

    # Case 3: if every data row is the header, the .dat falls back to
    # header-only (still openable in VuGen). Better than shipping the
    # param name as a data row.
    out3 = _render_dat_file(["p_email", "p_email"], column_name="p_email")
    _assert(out3.splitlines() == ["p_email"],
            "_render_dat_file: header-only fallback when every row "
            "is a header-echo (zero data rows is valid in VuGen)",
            f"got {out3!r}")

    # Case 4: empty input still produces a clean header-only file.
    out4 = _render_dat_file([], column_name="p_email")
    _assert(out4 == "p_email\n",
            "_render_dat_file: header-only file for empty input")

    # Case 5: when the column-name itself is empty, fall back to
    # "Column 1" and DO NOT silently filter rows out — there's no
    # header to dedupe against. This protects callers that genuinely
    # want a headerless .dat.
    out5 = _render_dat_file(["a", "b"], column_name="")
    _assert(out5.splitlines() == ["Column 1", "a", "b"],
            "_render_dat_file: 'Column 1' fallback header when "
            "column_name is empty; data rows pass through",
            f"got {out5!r}")


def t_stage4_rejects_removed_param_types() -> None:
    """The 2026-06-25 trim removed Random Number, Iteration Number,
    Unique Number, Group Name, Vuser ID, and Load Generator Name
    from ``_VALID_PARAM_TYPES``. Submitting them now must be
    rejected with a clear warning (so a stale UI payload or a
    direct API caller doesn't silently end up with an unconfigured
    parameter).

    Save still succeeds — the validator drops the offending row
    with a warning and lets the rest of the save flow continue.
    This is the same contract as for any other validation failure
    in ``save_allowed_vars``: never blow up the whole save because
    one row is bad."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    REMOVED_TYPES = (
        # NOTE: random_number was REMOVED on 2026-06-25 and RESTORED
        # on 2026-06-26 after a user request. The rest of the list
        # stays removed — none of them have shown up in real recordings.
        "iteration_number",
        "unique_number",
        "group_name",
        "vuser_id",
        "load_generator_name",
    )
    for removed in REMOVED_TYPES:
        res = s4.save_allowed_vars(
            selections=[],
            parameter_selections=[{
                "param_type": removed,
                "param_name": "X_" + removed.upper(),
                "value": _MOBILE_LITERAL,
                "location": "query",
                "field": "mobile",
                # Type-specific config is irrelevant — the validator
                # rejects based on param_type alone, before any
                # type-specific schema check runs.
                "min": 1, "max": 9,
                "start": 1, "block_size": 100,
                "format": "%d",
            }],
        )
        _assert(res.get("ok") is True,
                f"save_allowed_vars still succeeds when '{removed}' "
                "is submitted (row dropped with warning; the rest "
                "of the save continues)",
                f"got {res!r}")
        with open(s4.ALLOWED_VARS_FILE, "r", encoding="utf-8") as f:
            av = json.load(f)
        _assert((av.get("parameters") or []) == [],
                f"removed type '{removed}' is dropped — NOT persisted "
                "to allowed_vars.parameters[]",
                f"got {av.get('parameters')!r}")


def t_stage4_accepts_supported_types() -> None:
    """The positive complement of ``t_stage4_rejects_removed_param_types``:
    confirm the validator accepts exactly the three supported types
    (file, date_time, random_number) and nothing else. Future PRs
    that add a fourth type need to update both this assertion AND
    _VALID_PARAM_TYPES in lockstep.

    History: surface was trimmed to {file, date_time} on 2026-06-25;
    random_number restored on 2026-06-26 after a user request."""
    from tools.loadrunner.steps.stage4_correlation_decision import _VALID_PARAM_TYPES
    expected = frozenset({"file", "date_time", "random_number"})
    _assert(_VALID_PARAM_TYPES == expected,
            "_VALID_PARAM_TYPES is exactly {'file', 'date_time', 'random_number'}",
            f"got {sorted(_VALID_PARAM_TYPES)!r}")


def t_prm_NumberOfRows_matches_dat_after_dedupe() -> None:
    """If the .prm says ``NumberOfRows=N`` but the .dat ships fewer
    data rows (because the header-echo was stripped), VuGen flags a
    "parameter file integrity error" on load and refuses to populate
    the row preview. We must compute NumberOfRows from the de-duped
    row list, not the raw input.
    """
    from tools.lr_recorder.vugen_packager import _render_prm, _render_dat_file

    parameters = [{
        "param_name": "p_email",
        "param_type": "file",
        "value": "hello@hi21.com",
        # Malformed input: header echoed as row 1 — Stage 4's filter
        # might let this through if upstream code mutates rows[] after
        # validation. Stage 5 / packager must self-heal.
        "rows": ["p_email", "hello@hi21.com"],
        "select_next_row": "Sequential",
        "update_value_on": "Each iteration",
        "out_of_range": "Continue with last value",
    }]
    prm = _render_prm(parameters, "loadrunner_correlated")
    dat = _render_dat_file(parameters[0]["rows"], column_name="p_email")

    # Count data rows in the .dat (everything after the header line).
    data_rows = dat.splitlines()[1:]
    # Extract NumberOfRows= from the .prm.
    import re as _re
    m = _re.search(r"^NumberOfRows=(\d+)$", prm, _re.MULTILINE)
    _assert(m is not None,
            "P_FILE: NumberOfRows= key emitted")
    if m:
        declared = int(m.group(1))
        _assert(declared == len(data_rows),
                f"NumberOfRows in .prm ({declared}) matches actual "
                f"data row count in .dat ({len(data_rows)}) — VuGen "
                "rejects parameter files where these disagree",
                f"prm hint:\n{prm}\ndat:\n{dat!r}")



def t_no_parameters_keeps_legacy_layout() -> None:
    """Recordings without any Step 7 picks must still produce the
    exact bundle they did pre-feature: blank ``ParameterFile=`` in the
    .usr, no .prm, no .dat. This protects users who don't use
    parameterisation from inheriting an empty .prm that VuGen flags."""
    action_c, requests, snapshots = _login_fixture()
    ws = _make_fixture(action_c, requests, snapshots)
    _run_stage3(ws)
    s4 = _bind_stage4(ws)
    s4.save_allowed_vars(selections=[])  # no parameters at all
    s5 = _bind_stage5(ws)
    out = s5.run()
    _assert(bool(out.get("ok")),
            "Stage 5 still succeeds with zero parameters",
            f"got {out!r}")
    with zipfile.ZipFile(s5.LR_EXPORT_ZIP, "r") as zf:
        names = sorted(zf.namelist())
        usr_text = next(
            (zf.read(n).decode("utf-8") for n in names if n.endswith(".usr")),
            "",
        )
    _assert(not any(n.endswith(".prm") for n in names),
            "no .prm written when no parameters were picked",
            f"namelist: {names[:12]}")
    _assert(not any(n.endswith(".dat") for n in names),
            "no parameter .dat files written when no parameters were picked",
            f"namelist: {names[:12]}")
    usr_text_lf = usr_text.replace("\r\n", "\n")
    _assert("\nParameterFile=\n" in usr_text_lf,
            ".usr keeps blank ParameterFile= for parameter-less scripts",
            f"usr head:\n{usr_text[:500]}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    ("stage3 emits unmatched for vuser data",        t_stage3_emits_unmatched_for_vuser_data),
    ("stage4 validates parameter rows",              t_stage4_validates_parameter_rows),
    ("stage4 validates name collision",              t_stage4_validates_name_collision),
    ("stage4 rejects removed param types",           t_stage4_rejects_removed_param_types),
    ("stage4 accepts supported types",               t_stage4_accepts_supported_types),
    ("stage5 replaces literal in Action.c",          t_stage5_replaces_literal_in_action_c),
    ("stage5 skips when literal missing",            t_stage5_skips_when_literal_missing),
    ("export zip ships .prm + .dat + audit",         t_export_zip_ships_prm_and_dat),
    (".prm dialog-key contract for every type",      t_prm_dialog_key_contract_for_every_type),
    (".dat strips param-name echo from data rows",   t_dat_file_drops_header_row_from_data),
    ("NumberOfRows matches dat after header dedupe", t_prm_NumberOfRows_matches_dat_after_dedupe),
    ("no parameters keeps legacy layout",            t_no_parameters_keeps_legacy_layout),
]


def main() -> int:
    print(f"== LR Step 7 parameterisation smoke ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_TESTS_RUN - _TESTS_FAIL}/{_TESTS_RUN} passed, "
          f"{_TESTS_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
