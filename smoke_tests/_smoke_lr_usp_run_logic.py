"""Smoke tests for the VuGen .usp run-logic fixes shipped 2026-06-15
in response to the user-reported bug:

    > I have opened script which is recorded and enhanced ... expected
    > is all actions should be enabled in Vugen but still it is greyed
    > out

Root cause
----------
The legacy ``_DEFAULT_USP`` template emitted three Run-Logic root
sections (``[RunLogicInitRoot]`` / ``[RunLogicRunRoot]`` /
``[RunLogicEndRoot]``) where every ``MercIniTreeSons`` line was empty
and the corresponding leaf sections (``[Action]`` / ``[vuser_init]`` /
``[vuser_end]``) were missing entirely. VuGen's IDE walks the tree
depth-first from each root: with no children to recurse into, the
actions declared in the .usr file resolve to "declared but not
scheduled" and the IDE renders them greyed out / read-only.

Fixes locked here
-----------------
1. ``vugen_packager._DEFAULT_USP`` now declares ``MercIniTreeSons``
   for every root AND emits the three leaf sections so a VuGen-loaded
   script has a complete tree.
2. ``vugen_packager.is_broken_default_usp(text)`` is a pure detector
   that recognises the legacy shape (the heuristic deliberately only
   matches when ALL three diagnostic conditions hold so a hand-edited
   .usp with intentional empty roots stays unflagged).
3. ``vugen_packager.repair_default_usp_in_dir(dir)`` is the
   idempotent rewriter — Stage 0 import + Stage 2 validate call it on
   every load so existing in-workspace scripts don't need a re-record.

Run from the project root::

    python smoke_tests/_smoke_lr_usp_run_logic.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# Repo-root import so ``tools.lr_recorder`` resolves the same way Stage
# 0/2 import it.
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


_FAILED = 0


def _ok(label: str) -> None:
    print(f"[ok  ] {label}")


def _fail(label: str, why: str = "") -> None:
    global _FAILED
    _FAILED += 1
    suffix = f" ({why})" if why else ""
    print(f"[FAIL] {label}{suffix}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


# ── Tests ──────────────────────────────────────────────────────────────

def t_default_usp_links_each_root_to_a_leaf() -> None:
    """The canonical template MUST have ``MercIniTreeSons="<leaf>"``
    on every root (no trailing ``;`` — VuGen 25's modern Runtime
    Settings dialog reads ``"Action;"`` as TWO node names and the
    empty-string second one becomes an undefined leaf lookup) and
    a matching ``[<Root>:<Leaf>]`` section for each. The four-root
    schema includes the new ``[RunLogicErrorHandlerRoot]`` LR 25
    introduced — its absence was a contributing input to "Cannot
    read properties of undefined (reading 'Name')"."""
    from tools.lr_recorder.vugen_packager import _DEFAULT_USP

    text = _DEFAULT_USP

    # Roots all linked. Note: NO trailing ``;`` — the sample
    # VuGen-recorded scripts use a bare list.
    _assert('MercIniTreeSons="Action"' in text,
            "RunRoot links to Action (no trailing ;)",
            "MercIniTreeSons missing leaf reference or has stale `;`")
    _assert('MercIniTreeSons="vuser_init"' in text,
            "InitRoot links to vuser_init (no trailing ;)")
    _assert('MercIniTreeSons="vuser_end"' in text,
            "EndRoot links to vuser_end (no trailing ;)")
    _assert('MercIniTreeSons="vuser_errorhandler"' in text,
            "ErrorHandlerRoot links to vuser_errorhandler",
            "LR 25 introduced this root — its absence trips the "
            "Runtime Settings dialog")

    # All four root sections + their [Root:Leaf] children present.
    for root, leaf in (
        ("RunLogicRunRoot", "Action"),
        ("RunLogicInitRoot", "vuser_init"),
        ("RunLogicEndRoot", "vuser_end"),
        ("RunLogicErrorHandlerRoot", "vuser_errorhandler"),
    ):
        _assert(f"[{root}]" in text, f"[{root}] root section present")
        _assert(f"[{root}:{leaf}]" in text,
                f"[{root}:{leaf}] leaf section present "
                "(modern Runtime Settings dialog requires Root:Leaf format)")

    # Leaf sections must declare RunLogicActionType matching their
    # parent root's type — NOT generic "VuserAction" (which the
    # legacy template emitted and the modern dialog can't categorise).
    for root, leaf, expected_type in (
        ("RunLogicRunRoot", "Action", "VuserRun"),
        ("RunLogicInitRoot", "vuser_init", "VuserInit"),
        ("RunLogicEndRoot", "vuser_end", "VuserEnd"),
        ("RunLogicErrorHandlerRoot", "vuser_errorhandler", "VuserErrorHandler"),
    ):
        # Scope: from the leaf header to the next [section] header.
        start = text.find(f"[{root}:{leaf}]")
        end = text.find("\n[", start + 1)
        window = text[start: end if end > 0 else None]
        _assert(f'RunLogicActionType="{expected_type}"' in window,
                f"[{root}:{leaf}] carries RunLogicActionType={expected_type}",
                "modern dialog expects the leaf type to match the root")
        _assert('RunLogicObjectKind="Action"' in window,
                f"[{root}:{leaf}] declares RunLogicObjectKind=Action")
        _assert("MercIniTreeFather=" in window,
                f"[{root}:{leaf}] declares MercIniTreeFather")
        _assert("MercIniTreeSectionName=" in window,
                f"[{root}:{leaf}] declares MercIniTreeSectionName")
        # Leaves must NOT carry RunLogicNumOfIterations / RunLogicRunMode
        # / MercIniTreeSons — the modern dialog only writes the union
        # we keep, and any extras break round-trip serialisation.
        _assert("RunLogicNumOfIterations" not in window,
                f"[{root}:{leaf}] strips legacy RunLogicNumOfIterations",
                "leaves must be minimal under the new schema")
        _assert("RunLogicRunMode" not in window,
                f"[{root}:{leaf}] strips legacy RunLogicRunMode")
        _assert("MercIniTreeSons" not in window,
                f"[{root}:{leaf}] strips legacy empty MercIniTreeSons")


def t_default_usp_has_no_orphan_empty_sons() -> None:
    """No root section may carry the legacy empty Sons line — that
    was the exact byte signature the original (Shape A) broken
    template shipped with. Under the new schema, leaves don't even
    carry ``MercIniTreeSons`` so the whole file should contain
    ZERO empty Sons assignments."""
    from tools.lr_recorder.vugen_packager import _DEFAULT_USP

    text = _DEFAULT_USP
    for root in ("[RunLogicEndRoot]",
                 "[RunLogicInitRoot]",
                 "[RunLogicRunRoot]",
                 "[RunLogicErrorHandlerRoot]"):
        idx = text.find(root)
        if idx < 0:
            _fail(f"{root} not found in template")
            continue
        end = text.find("\n[", idx + 1)
        window = text[idx: end if end > 0 else None]
        _assert('MercIniTreeSons=""' not in window,
                f"{root} has populated MercIniTreeSons",
                "still empty — would re-introduce greyed-out bug")
    # Under the new schema, NO section anywhere has empty Sons.
    _assert('MercIniTreeSons=""' not in text,
            "no section anywhere carries the legacy empty Sons signal",
            "modern dialog interprets empty Sons as 'undefined leaf'")


def t_is_broken_default_usp_detects_legacy_shape() -> None:
    """The detector should return True for the broken template
    we shipped before and False for the canonical template."""
    from tools.lr_recorder.vugen_packager import (
        _DEFAULT_USP,
        is_broken_default_usp,
    )

    legacy = (
        '[RunLogicEndRoot]\r\n'
        'MercIniTreeFather=""\r\n'
        'MercIniTreeSectionName="RunLogicEndRoot"\r\n'
        'MercIniTreeSons=""\r\n'
        'Name="End"\r\n'
        'RunLogicActionType="VuserEnd"\r\n'
        'RunLogicObjectKind="Group"\r\n'
        '[RunLogicInitRoot]\r\n'
        'MercIniTreeFather=""\r\n'
        'MercIniTreeSectionName="RunLogicInitRoot"\r\n'
        'MercIniTreeSons=""\r\n'
        'Name="Init"\r\n'
        'RunLogicActionType="VuserInit"\r\n'
        'RunLogicObjectKind="Group"\r\n'
        '[RunLogicRunRoot]\r\n'
        'MercIniTreeFather=""\r\n'
        'MercIniTreeSectionName="RunLogicRunRoot"\r\n'
        'MercIniTreeSons=""\r\n'
        'Name="Run"\r\n'
        'RunLogicActionType="VuserRun"\r\n'
        'RunLogicObjectKind="Group"\r\n'
        '[Profile Actions]\r\n'
        'Profile Actions name=vuser_init,Action,vuser_end\r\n'
    )
    _assert(is_broken_default_usp(legacy),
            "detector flags legacy empty-Sons + no-leaves shape")
    _assert(not is_broken_default_usp(_DEFAULT_USP),
            "detector clears the canonical template",
            "false positive on canonical template")
    _assert(not is_broken_default_usp(""),
            "empty input is NOT flagged as broken")
    _assert(not is_broken_default_usp("# random non-usp content"),
            "non-.usp text is NOT flagged as broken")


def t_repair_overwrites_legacy_file_idempotently() -> None:
    """``repair_default_usp_in_dir`` rewrites BOTH legacy shapes
    (Shape A — empty Sons + no leaves; Shape B — bare-leaf format
    without ``[RunLogicErrorHandlerRoot]``), leaves canonical files
    alone, and is safe to call twice."""
    from tools.lr_recorder.vugen_packager import (
        _DEFAULT_USP,
        repair_default_usp_in_dir,
    )

    # ── Shape A: empty Sons + no leaves (the original broken template) ──
    work = Path(tempfile.mkdtemp(prefix="lrr_usp_smoke_"))
    try:
        usp = work / "default.usp"
        usp.write_text(
            '[RunLogicEndRoot]\r\n'
            'MercIniTreeFather=""\r\n'
            'MercIniTreeSectionName="RunLogicEndRoot"\r\n'
            'MercIniTreeSons=""\r\n'
            'Name="End"\r\n'
            'RunLogicActionType="VuserEnd"\r\n'
            'RunLogicObjectKind="Group"\r\n'
            '[RunLogicInitRoot]\r\n'
            'MercIniTreeFather=""\r\n'
            'MercIniTreeSectionName="RunLogicInitRoot"\r\n'
            'MercIniTreeSons=""\r\n'
            'Name="Init"\r\n'
            'RunLogicActionType="VuserInit"\r\n'
            'RunLogicObjectKind="Group"\r\n'
            '[RunLogicRunRoot]\r\n'
            'MercIniTreeFather=""\r\n'
            'MercIniTreeSectionName="RunLogicRunRoot"\r\n'
            'MercIniTreeSons=""\r\n'
            'Name="Run"\r\n'
            'RunLogicActionType="VuserRun"\r\n'
            'RunLogicObjectKind="Group"\r\n',
            encoding="utf-8",
        )
        out = repair_default_usp_in_dir(str(work))
        _assert(out["repaired"] is True and out["reason"] ==
                "rewritten_with_leaf_sections",
                "Shape A: first call rewrites the empty-Sons broken file",
                f"unexpected: {out!r}")
        # File now matches the canonical template.
        repaired_text = usp.read_text(encoding="cp1252")
        _assert("[RunLogicRunRoot:Action]" in repaired_text and
                'MercIniTreeSons="Action"' in repaired_text and
                "[RunLogicErrorHandlerRoot]" in repaired_text,
                "rewritten file uses new schema "
                "([Root:Leaf] + ErrorHandler root)")

        # Second call is a no-op — file is already canonical.
        out2 = repair_default_usp_in_dir(str(work))
        _assert(out2["repaired"] is False and
                out2["reason"] == "already_canonical_or_custom",
                "Shape A: second call leaves the canonical file alone",
                f"unexpected: {out2!r}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # ── Shape B: bare-leaf format (the previous packager output) ────
    work2 = Path(tempfile.mkdtemp(prefix="lrr_usp_smoke_b_"))
    try:
        usp = work2 / "default.usp"
        # Synthetic bare-leaf .usp — populated Sons + bare leaves +
        # NO [RunLogicErrorHandlerRoot]. This is exactly what users
        # have on disk from prior packager versions.
        usp.write_text(
            '[RunLogicEndRoot]\r\n'
            'MercIniTreeSons="vuser_end;"\r\n'
            'Name="End"\r\n'
            '[vuser_end]\r\n'
            'MercIniTreeFather="RunLogicEndRoot"\r\n'
            'Name="vuser_end"\r\n'
            'RunLogicActionType="VuserAction"\r\n'
            '[RunLogicInitRoot]\r\n'
            'MercIniTreeSons="vuser_init;"\r\n'
            'Name="Init"\r\n'
            '[vuser_init]\r\n'
            'MercIniTreeFather="RunLogicInitRoot"\r\n'
            'Name="vuser_init"\r\n'
            'RunLogicActionType="VuserAction"\r\n'
            '[RunLogicRunRoot]\r\n'
            'MercIniTreeSons="Action;"\r\n'
            'Name="Run"\r\n'
            '[Action]\r\n'
            'MercIniTreeFather="RunLogicRunRoot"\r\n'
            'Name="Action"\r\n'
            'RunLogicActionType="VuserAction"\r\n',
            encoding="utf-8",
        )
        out = repair_default_usp_in_dir(str(work2))
        _assert(out["repaired"] is True and
                out["reason"] == "rewritten_with_leaf_sections",
                "Shape B: bare-leaf .usp gets upgraded to new schema",
                f"unexpected: {out!r}")
        repaired_text = usp.read_text(encoding="cp1252")
        _assert("[RunLogicRunRoot:Action]" in repaired_text,
                "Shape B: leaves now use [Root:Leaf] format")
        _assert("[RunLogicErrorHandlerRoot]" in repaired_text,
                "Shape B: ErrorHandler root added on upgrade")

        # Hand-edited canonical-with-new-schema file is NOT touched.
        usp.write_text(_DEFAULT_USP, encoding="cp1252")
        out2 = repair_default_usp_in_dir(str(work2))
        _assert(out2["repaired"] is False,
                "canonical new-schema file stays untouched",
                f"unexpected: {out2!r}")
    finally:
        shutil.rmtree(work2, ignore_errors=True)


def t_repair_handles_missing_or_unreadable_files() -> None:
    """Missing files / unreadable dirs return ``repaired=False`` with a
    diagnostic reason rather than raising."""
    from tools.lr_recorder.vugen_packager import repair_default_usp_in_dir

    work = Path(tempfile.mkdtemp(prefix="lrr_usp_smoke_"))
    try:
        out = repair_default_usp_in_dir(str(work))
        _assert(out["repaired"] is False and out["reason"] == "not_present",
                "missing default.usp returns not_present",
                f"unexpected: {out!r}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def t_stage0_imports_repair_helper() -> None:
    """Stage 0 import path references the repair helper — without this
    the user's existing scripts wouldn't get the leaf-section fix on
    next import."""
    src = (Path(_ROOT) / "tools" / "lr_runner" / "steps" /
           "stage0_prepare.py").read_text(encoding="utf-8")
    _assert("repair_default_usp_in_dir" in src,
            "stage0_prepare imports repair_default_usp_in_dir",
            "import or call site missing")


def t_stage2_validate_calls_repair_helper() -> None:
    """Stage 2 validate also calls the repair helper so a script that
    skipped Stage 0 (e.g. dropped into the workspace by hand) still
    gets the leaf-section fix before mdrv runs."""
    src = (Path(_ROOT) / "tools" / "lr_runner" / "steps" /
           "stage2_validate.py").read_text(encoding="utf-8")
    _assert("repair_default_usp_in_dir" in src,
            "stage2_validate imports repair_default_usp_in_dir",
            "import or call site missing")


def t_lrs_uses_per_group_sections_with_usr_path() -> None:
    """``_render_lrs`` emits per-group ``[Group_N]`` sections and
    points ``ScriptPath`` at the .usr FILE rather than a directory.
    Pinned 2026-06-15 in response to user's 'no scenario is loaded'
    report — the legacy indexed-key format silently dropped the group
    in Controller's loader."""
    from tools.lr_runner.steps.stage1_scenario import _render_lrs

    work = Path(tempfile.mkdtemp(prefix="lrr_lrs_smoke_"))
    try:
        script = work / "script_dir"
        script.mkdir()
        (script / "my_script.usr").write_text("[General]\nType=Multi\n")

        text = _render_lrs(
            scenario_name="S",
            groups=[{
                "group_name": None,
                "script_name": "my_script",
                "script_dir":  str(script),
                "vusers": 5,
                "pacing_sec": 1,
                "think_time_mode": "as_recorded",
                "log_level": "brief",
                "run_mode": "Continuous",
            }],
            results_dir=str(work / "results"),
            ramp_up_sec=10, duration_sec=60, ramp_down_sec=5,
            load_generator="localhost",
            pacing_sec=1, think_time_mode="as_recorded",
            log_level="brief",
        )
        _assert("[Group_0]" in text,
                "per-group [Group_0] section present")
        _assert("[Group_0_RTS]" in text and "[ScheduleByGroup_0]" in text,
                "per-group RTS + Schedule sections present")
        _assert("ScriptPath=" in text and "my_script.usr" in text,
                "ScriptPath resolves to the .usr file")
        _assert("[Vuser]" in text,
                "[Vuser] section present (Controller loader requires it)")
        _assert("ScriptName1=" not in text and "ScriptPath1=" not in text,
                "legacy indexed keys are gone")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ── Runner ─────────────────────────────────────────────────────────────

TESTS = [
    ("default.usp template wires every root to a leaf",
     t_default_usp_links_each_root_to_a_leaf),
    ("default.usp template has no empty Sons on roots",
     t_default_usp_has_no_orphan_empty_sons),
    ("is_broken_default_usp recognises legacy shape",
     t_is_broken_default_usp_detects_legacy_shape),
    ("repair_default_usp_in_dir rewrites + idempotent",
     t_repair_overwrites_legacy_file_idempotently),
    ("repair_default_usp_in_dir handles missing files",
     t_repair_handles_missing_or_unreadable_files),
    ("Stage 0 import calls repair helper",
     t_stage0_imports_repair_helper),
    ("Stage 2 validate calls repair helper",
     t_stage2_validate_calls_repair_helper),
    ("scenario.lrs uses per-group [Group_N] sections + .usr ScriptPath",
     t_lrs_uses_per_group_sections_with_usr_path),
]


def main() -> int:
    print(f"== LR runner .usp run-logic + .lrs format smoke "
          f"({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"raised {type(exc).__name__}: {exc}")
    print()
    if _FAILED:
        print(f"== {len(TESTS) - _FAILED} passed, {_FAILED} failed ==")
        return 1
    print(f"== {len(TESTS)}/{len(TESTS)} passed ==")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
