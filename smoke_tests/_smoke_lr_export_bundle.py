"""Stage 5 export-bundle smoke.

Verifies the user-facing Download zip is a *complete, runnable VuGen
script* — not just ``Action_correlated.c`` + analyst metadata as it was
before. VuGen / mdrv refuse to load a bare action; the engine needs the
``.usr`` descriptor, ``.usp`` run logic, ``vuser_init.c`` /
``vuser_end.c``, ``globals.h``, ``default.cfg`` AND the ``data/``
folder full of ``t<N>.inf`` / header / body files so every
``Snapshot=t<N>.inf`` reference resolves at replay time.

This smoke pins that contract on every run. If any of these files goes
missing from the export, the smoke fails — meaning a regression that
ships a download VuGen can't open is caught before the user clicks
the Download button.

Tests
-----
* ``t_export_zip_carries_full_vugen_scaffold``
    Drives Stage 5 against a synthetic recording with two ``t<N>.inf``
    bundles, opens the resulting ``loadrunner_export.zip`` and asserts
    every VuGen scaffold file + the snapshots directory is present.
* ``t_export_zip_action_c_is_renamed_from_action_correlated``
    Confirms Action.c inside the zip is named ``Action.c`` (what
    VuGen expects), with the correlated content. The historical
    ``Action_correlated.c`` is preserved under ``_correlator/`` for
    audit / diff tooling.
* ``t_export_zip_carries_correlator_audit_files``
    The diff, manifest, allowed_vars and README all live under
    ``<script>/_correlator/`` so they're shipped without polluting
    the script root.
* ``t_export_zip_skips_data_dir_when_no_snapshots``
    When the recording has no snapshots (skip flow), the bundle is
    still a valid VuGen script (scaffold only, no ``data/``).
* ``t_export_message_advertises_full_script``
    The Stage 5 success message names the .usr file so the UI banner
    tells the user how to open the bundle in VuGen.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

PASS = "[ok  ]"
FAIL = "[FAIL]"
fails: list[str] = []


def _ok(label: str) -> None:
    print(f"{PASS} {label}")


def _fail(label: str, why: str) -> None:
    fails.append(f"{label} :: {why}")
    print(f"{FAIL} {label}  ({why})")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

ACTION_C_RAW = """\
Action()
{
    web_url("home",
        "URL=https://example.com/",
        "Resource=0",
        "RecContentType=text/html",
        "Snapshot=t1.inf",
        LAST);

    web_url("api",
        "URL=https://example.com/api/data",
        "Resource=0",
        "RecContentType=application/json",
        "Snapshot=t2.inf",
        LAST);

    return 0;
}
"""


def _build_inf(idx: int, url: str, body_ext: str, content_type: str) -> str:
    sid = f"t{idx}"
    return (
        f"[{sid}]\n"
        f"FileName1={sid}.{body_ext}\n"
        f"URL1={url}\n"
        f"Total=1\n"
        f"RequestHeaderFile={sid}_RequestHeader.txt\n"
        f"ResponseHeaderFile={sid}_ResponseHeader.txt\n"
        f"ContentType={content_type}\n"
        f"[ProtocolInfo]\n"
        f"ProtocolId=QTWeb\n"
    )


def _layout_snapshots(data_dir: str, with_snapshots: bool = True) -> None:
    """Mirror what an extracted snapshots upload looks like on disk."""
    os.makedirs(data_dir, exist_ok=True)
    if not with_snapshots:
        return
    entries = [
        (1, "https://example.com/",         "html", "text/html"),
        (2, "https://example.com/api/data", "json", "application/json"),
    ]
    for idx, url, ext, ctype in entries:
        sid = f"t{idx}"
        with open(os.path.join(data_dir, f"{sid}.inf"), "w", encoding="utf-8") as fh:
            fh.write(_build_inf(idx, url, ext, ctype))
        with open(os.path.join(data_dir, f"{sid}_RequestHeader.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write(f"GET {url} HTTP/1.1\r\nHost: example.com\r\n\r\n")
        with open(os.path.join(data_dir, f"{sid}_ResponseHeader.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write(f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\n\r\n")
        body = "<html></html>" if ext == "html" else '{"ok":true}'
        with open(os.path.join(data_dir, f"{sid}.{ext}"), "w", encoding="utf-8") as fh:
            fh.write(body)


def _drive_stage5(*, with_snapshots: bool) -> tuple[dict, str, str, str]:
    """Run Stage 4 + Stage 5 end-to-end against a scratch workspace.

    Returns ``(result, ws, outputs_dir, export_zip_path)``."""
    ws = tempfile.mkdtemp(prefix="lr_export_smoke_")
    outputs = os.path.join(ws, "outputs")
    snapshots_dir = os.path.join(ws, "snapshots")
    os.makedirs(outputs, exist_ok=True)
    _layout_snapshots(snapshots_dir, with_snapshots=with_snapshots)

    action_c_path = os.path.join(ws, "Action.c")
    action_filt_path = os.path.join(ws, "Action.filtered.c")
    with open(action_c_path,     "w", encoding="utf-8") as fh: fh.write(ACTION_C_RAW)
    with open(action_filt_path, "w", encoding="utf-8") as fh: fh.write(ACTION_C_RAW)

    parsed_doc = {
        "requests": [
            {"step_name": "home", "method": "GET",
             "url": "https://example.com/",         "snap_token": "1",
             "raw_span": [0, 80], "headers": {}, "query": "",
             "path": "/", "body": "", "body_kind": "raw",
             "body_json": None, "existing_params": []},
            {"step_name": "api", "method": "GET",
             "url": "https://example.com/api/data", "snap_token": "2",
             "raw_span": [120, 200], "headers": {}, "query": "",
             "path": "/api/data", "body": "", "body_kind": "raw",
             "body_json": None, "existing_params": []},
        ],
        "auto_headers": [],
    }
    with open(os.path.join(ws, "parsed_action.json"), "w", encoding="utf-8") as fh:
        json.dump(parsed_doc, fh)
    with open(os.path.join(ws, "snapshots_merged.json"), "w", encoding="utf-8") as fh:
        json.dump({"snapshots": []}, fh)
    with open(os.path.join(ws, "candidates.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "schema": 12,
            "candidates": [], "rolling_headers": [], "client_generated": [],
            "missing_headers": [], "auto_headers": [], "auth_warnings": [],
            "polling_loops": [], "concurrent_groups": [],
        }, fh)

    if "tools.loadrunner.steps.stage4_correlation_decision" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage4_correlation_decision"]
    from tools.loadrunner.steps import stage4_correlation_decision as s4
    s4.PARSED_ACTION_FILE = os.path.join(ws, "parsed_action.json")
    s4.CANDIDATES_FILE    = os.path.join(ws, "candidates.json")
    s4.ALLOWED_VARS_FILE  = os.path.join(ws, "allowed_vars.json")
    s4.ensure_lr_dirs     = lambda: None
    s4.save_allowed_vars(selections=[])

    if "tools.loadrunner.steps.stage5_apply" in sys.modules:
        del sys.modules["tools.loadrunner.steps.stage5_apply"]
    from tools.loadrunner import shared as lr_shared
    from tools.loadrunner.steps import stage5_apply as s5

    lr_shared.ACTION_FILE          = action_c_path
    lr_shared.ACTION_FILTERED_FILE = action_filt_path
    s5.ACTION_FILTERED_FILE        = action_filt_path
    s5.ALLOWED_VARS_FILE           = s4.ALLOWED_VARS_FILE
    s5.PARSED_ACTION_FILE          = s4.PARSED_ACTION_FILE
    s5.LR_OUTPUTS                  = outputs
    s5.SNAPSHOTS_DIR               = snapshots_dir
    s5.ACTION_CORRELATED_FILE      = os.path.join(outputs, "Action_correlated.c")
    s5.ACTION_DIFF_FILE            = os.path.join(outputs, "action_changes.diff")
    s5.LR_MANIFEST_FILE            = os.path.join(outputs, "loadrunner.manifest.json")
    s5.LR_EXPORT_ZIP               = os.path.join(outputs, "loadrunner_export.zip")
    s5.ensure_lr_dirs              = lambda: None

    result = s5.run()
    return result, ws, outputs, s5.LR_EXPORT_ZIP


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def t_export_zip_carries_full_vugen_scaffold() -> None:
    result, ws, outputs, zpath = _drive_stage5(with_snapshots=True)
    try:
        _assert(bool(result.get("ok")),
                "stage5.run succeeded",
                f"got {result!r}")
        _assert(os.path.exists(zpath),
                "export zip exists on disk",
                f"missing at {zpath}")

        with zipfile.ZipFile(zpath, "r") as zf:
            names = set(zf.namelist())

        required = {
            "loadrunner_correlated/Action.c",
            "loadrunner_correlated/vuser_init.c",
            "loadrunner_correlated/vuser_end.c",
            "loadrunner_correlated/globals.h",
            "loadrunner_correlated/default.cfg",
            "loadrunner_correlated/default.usp",
            "loadrunner_correlated/loadrunner_correlated.usr",
        }
        for f in sorted(required):
            _assert(f in names, f"export zip carries {f}",
                    f"namelist sample: {sorted(names)[:8]}")

        data_files = [n for n in names
                      if n.startswith("loadrunner_correlated/data/")]
        _assert(len(data_files) >= 6,
                f"export zip ships data/ with the recorded snapshots "
                f"(got {len(data_files)} entries)",
                f"data files: {sorted(data_files)[:5]}")
        _assert(any(n.endswith(".inf") for n in data_files),
                "data/ contains at least one t<N>.inf manifest")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def t_export_zip_action_c_is_renamed_from_action_correlated() -> None:
    result, ws, outputs, zpath = _drive_stage5(with_snapshots=True)
    try:
        _assert(bool(result.get("ok")), "stage5.run succeeded")
        with zipfile.ZipFile(zpath, "r") as zf:
            names = zf.namelist()
            action_c = zf.read("loadrunner_correlated/Action.c").decode("utf-8")

        _assert("loadrunner_correlated/Action.c" in names,
                "the script root carries Action.c (what VuGen expects)",
                f"namelist: {sorted(names)[:8]}")
        _assert("Action()" in action_c and "web_url" in action_c,
                "Action.c carries the correlated content",
                "Action() / web_url markers missing")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def t_export_zip_carries_correlator_audit_files() -> None:
    result, ws, outputs, zpath = _drive_stage5(with_snapshots=True)
    try:
        _assert(bool(result.get("ok")), "stage5.run succeeded")
        with zipfile.ZipFile(zpath, "r") as zf:
            names = set(zf.namelist())

        for f in (
            "loadrunner_correlated/_correlator/Action_correlated.c",
            "loadrunner_correlated/_correlator/action_changes.diff",
            "loadrunner_correlated/_correlator/loadrunner.manifest.json",
            "loadrunner_correlated/_correlator/allowed_vars.json",
            "loadrunner_correlated/_correlator/README.txt",
        ):
            _assert(f in names, f"audit file present: {f}",
                    f"namelist sample: {sorted(names)[:8]}")

        with zipfile.ZipFile(zpath, "r") as zf:
            readme = zf.read(
                "loadrunner_correlated/_correlator/README.txt"
            ).decode("utf-8")
        _assert("VuGen" in readme and "_correlator" in readme,
                "README explains the layout to the analyst",
                "README content unexpectedly truncated")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def t_export_zip_skips_data_dir_when_no_snapshots() -> None:
    """When the recording was uploaded with skip-snapshots, the bundle
    should still be a valid VuGen script — scaffold only, no ``data/``."""
    result, ws, outputs, zpath = _drive_stage5(with_snapshots=False)
    try:
        _assert(bool(result.get("ok")),
                "stage5.run succeeded with no snapshots",
                f"got {result!r}")
        with zipfile.ZipFile(zpath, "r") as zf:
            names = set(zf.namelist())

        scaffold = [n for n in names
                    if n.endswith((".usr", ".usp", ".cfg", "globals.h",
                                   "vuser_init.c", "vuser_end.c", "Action.c"))]
        _assert(len(scaffold) >= 7,
                "scaffold still complete without snapshots "
                f"(found {len(scaffold)} scaffold files)",
                f"scaffold names: {sorted(scaffold)}")
        data_files = [n for n in names
                      if n.startswith("loadrunner_correlated/data/")]
        _assert(len(data_files) == 0,
                "no data/ directory when no snapshots exist on disk",
                f"unexpected data files: {data_files}")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def t_export_message_advertises_full_script() -> None:
    result, ws, outputs, zpath = _drive_stage5(with_snapshots=True)
    try:
        msg = result.get("message", "")
        _assert("VuGen script" in msg,
                "stage5 success banner mentions 'VuGen script'",
                f"message: {msg!r}")
        _assert("loadrunner_correlated.usr" in msg,
                "stage5 success banner names the .usr file the user opens",
                f"message: {msg!r}")
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def main() -> int:
    print("== LR export-bundle smoke (5 tests) ==\n")
    tests = [
        t_export_zip_carries_full_vugen_scaffold,
        t_export_zip_action_c_is_renamed_from_action_correlated,
        t_export_zip_carries_correlator_audit_files,
        t_export_zip_skips_data_dir_when_no_snapshots,
        t_export_message_advertises_full_script,
    ]
    for t in tests:
        try:
            t()
        except Exception as exc:  # pragma: no cover — surfaced as failure
            _fail(t.__name__, f"raised {type(exc).__name__}: {exc}")

    total_passes = sum(1 for line in [] if False)  # placeholder; we count via prints
    print()
    if fails:
        print(f"== {len(fails)} FAILURE(S) ==")
        for f in fails:
            print(f"  - {f}")
        return 1
    print("== ALL EXPORT-BUNDLE CHECKS PASSED ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
