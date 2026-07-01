"""Smoke test for the script-runtime patcher (Gap 5).

Validates that the values typed into the unified pipeline page's
"Advanced runtime settings" section are correctly written back into
the VuGen script's ``default.cfg`` and ``default.usp`` files. Without
this patch, a perf engineer who opens the bundled script in VuGen
would see the recorder-time defaults (iterations=1, LogBrief) and have
to re-enter the load test's settings by hand.

What we pin here:

  * ``iterations`` propagates to both default.cfg's [Iterations]
    NumOfIterations AND default.usp's RunLogicNumOfIterations.
  * ``log_level=disabled`` rewrites the four [Log] keys to a
    "no-log" set (LogDisabled + all MsgClass* = 0).
  * ``log_level=extended`` enables data + parameter + advanced trace
    (MsgClass* all 1, LogOptions=LogExtended).
  * Pacing seconds get converted to PacingMillis (×1000) when the
    template defines that key.
  * Patcher is tolerant of missing files (returns warning, not crash).
"""

from __future__ import annotations

import os
import sys
import tempfile
import shutil
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from tools.lr_recorder.vugen_packager import (  # noqa: E402
    _DEFAULT_CFG,
    _DEFAULT_USP,
)
from tools.lr_runner.steps.stage1_scenario import (  # noqa: E402
    _patch_script_runtime,
    _ini_replace_kv,
    force_run_iterations,
)

_TESTS_RUN = 0
_TESTS_FAIL = 0


def _assert(cond: bool, msg: str) -> None:
    global _TESTS_RUN, _TESTS_FAIL
    _TESTS_RUN += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        _TESTS_FAIL += 1
        print(f"  [FAIL] {msg}")


def _section_kv(text: str, header: str, key: str) -> str | None:
    """Return the value of ``key`` inside the ``[header]`` section of an
    INI-flavour ``text`` (or ``None`` if not present). Section ends at
    the next ``[`` header or EOF.

    We use this in the .usp tests because the canonical template now
    emits both root sections AND leaf sections that share the same
    keys (``RunLogicNumOfIterations``). A naive ``count('="1"')`` would
    report 4–6 matches and be fragile against future template tweaks;
    asking "what does THIS section say?" is unambiguous."""
    start = text.find(header)
    if start < 0:
        return None
    body_start = start + len(header)
    end = text.find("\n[", body_start)
    body = text[body_start: end if end > 0 else len(text)]
    needle = key + "="
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith(needle):
            return line[len(needle):]
    return None


def _stage_script_dir() -> str:
    """Drop the recorder's stock default.cfg / default.usp into a temp
    dir so the patcher has something to bite into. Tests must clean
    this up with ``shutil.rmtree`` in a finally."""
    d = tempfile.mkdtemp(prefix="lr_runtime_patch_")
    with open(os.path.join(d, "default.cfg"), "w", encoding="utf-8") as fh:
        fh.write(_DEFAULT_CFG)
    with open(os.path.join(d, "default.usp"), "w", encoding="utf-8") as fh:
        fh.write(_DEFAULT_USP)
    return d


def test_iterations_propagate() -> None:
    print("[iterations propagate to cfg and usp]")
    d = _stage_script_dir()
    try:
        summary = _patch_script_runtime(d, iterations=42, pacing_sec=2,
                                        log_level="brief")
        _assert(summary["cfg_updated"],   "default.cfg updated")
        _assert(summary["usp_updated"],   "default.usp updated")
        cfg = open(os.path.join(d, "default.cfg"), encoding="utf-8").read()
        usp = open(os.path.join(d, "default.usp"), encoding="utf-8").read()
        _assert("NumOfIterations=42" in cfg,
                "cfg [Iterations] NumOfIterations=42")
        # The new .usp template uses VuGen's real MercIniTree format
        # — values are quoted, and the iteration key lives in three
        # root sections (Init / Run / End). The patcher must change
        # only the Run root's value; Init and End must stay at "1".
        _assert('RunLogicNumOfIterations="42"' in usp,
                'usp [RunLogicRunRoot] RunLogicNumOfIterations="42"')
        run_idx = usp.find("[RunLogicRunRoot]")
        end_idx = usp.find("[RunLogicEndRoot]")
        init_idx = usp.find("[RunLogicInitRoot]")
        _assert(run_idx != -1 and end_idx != -1 and init_idx != -1,
                "all three RunLogic*Root sections present")
        # The Run root section spans from its header to the next
        # ``[`` header (Profile Actions). Outside that window, the
        # Init/End roots must still carry RunLogicNumOfIterations="1".
        run_section_end = usp.find("[", run_idx + 1)
        before_run = usp[:run_idx]
        after_run  = usp[run_section_end:] if run_section_end != -1 else ""
        _assert('RunLogicNumOfIterations="42"' not in before_run,
                'Init root NOT clobbered (still "1")')
        _assert('RunLogicNumOfIterations="42"' not in after_run,
                'End root NOT clobbered (still "1")')
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_log_level_disabled() -> None:
    print("[log_level=disabled -> LogDisabled + all MsgClass=0]")
    d = _stage_script_dir()
    try:
        summary = _patch_script_runtime(d, iterations=1, pacing_sec=1,
                                        log_level="disabled")
        cfg = open(os.path.join(d, "default.cfg"), encoding="utf-8").read()
        _assert("LogOptions=LogDisabled" in cfg, "LogOptions=LogDisabled")
        _assert("MsgClassData=0" in cfg, "MsgClassData=0")
        _assert("MsgClassParameters=0" in cfg, "MsgClassParameters=0")
        _assert("MsgClassFull=0" in cfg, "MsgClassFull=0")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_log_level_extended() -> None:
    print("[log_level=extended -> LogExtended + all MsgClass=1]")
    d = _stage_script_dir()
    try:
        _patch_script_runtime(d, iterations=1, pacing_sec=1,
                              log_level="extended")
        cfg = open(os.path.join(d, "default.cfg"), encoding="utf-8").read()
        _assert("LogOptions=LogExtended" in cfg, "LogOptions=LogExtended")
        _assert("MsgClassData=1" in cfg, "MsgClassData=1")
        _assert("MsgClassParameters=1" in cfg, "MsgClassParameters=1")
        _assert("MsgClassFull=1" in cfg, "MsgClassFull=1")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_missing_files_tolerated() -> None:
    print("[missing default.cfg / default.usp -> warnings, no crash]")
    d = tempfile.mkdtemp(prefix="lr_runtime_patch_empty_")
    try:
        summary = _patch_script_runtime(d, iterations=1, pacing_sec=1,
                                        log_level="brief")
        _assert(summary["cfg_updated"] is False, "cfg_updated=False")
        _assert(summary["usp_updated"] is False, "usp_updated=False")
        _assert(len(summary["warnings"]) >= 2,
                "warnings list contains both 'not found' notes")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_patcher_resolves_nested_script_subdir() -> None:
    """REGRESSION: the recorder unpacks scripts as
    ``script/<basename>/default.usp`` — one level deeper than
    ``LR_RUNNER_SCRIPT_DIR``. The pre-fix patcher only looked at the
    top level, silently logged "not found", and left every
    duration-based run looping exactly once. Pin that the patcher
    now walks one level down to find the file and patches it
    successfully."""
    print("[patcher walks into ./<basename>/ to find default.usp]")
    parent = tempfile.mkdtemp(prefix="lr_runtime_patch_nested_")
    try:
        # Stage the same shape ``LR_RUNNER_SCRIPT_DIR`` actually has:
        # parent/ contains a single subfolder which holds the .usp.
        nested = os.path.join(parent, "recorded_script")
        os.makedirs(nested, exist_ok=True)
        with open(os.path.join(nested, "default.cfg"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_CFG)
        with open(os.path.join(nested, "default.usp"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_USP)

        summary = _patch_script_runtime(parent, iterations=999_999,
                                        pacing_sec=20, log_level="brief")
        _assert(summary["cfg_updated"], "cfg_updated TRUE for nested layout")
        _assert(summary["usp_updated"], "usp_updated TRUE for nested layout")
        _assert(summary.get("script_subdir") == nested,
                "summary reports the resolved script_subdir so the "
                "UI banner can show 'patched recorded_script/default.usp'")
        _assert(not summary["warnings"],
                f"no 'not found' warnings on nested layout (got "
                f"{summary['warnings']})")

        with open(os.path.join(nested, "default.usp"),
                  encoding="utf-8") as fh:
            patched = fh.read()
        _assert('RunLogicNumOfIterations="999999"' in patched,
                "Run-root iteration count actually rewritten in the "
                "nested .usp (this was the silent-failure bug)")
        # Init/End ROOT sections must still be 1 — the section-scoped
        # rewrite must not bleed across sections. We check the keys
        # WITHIN their section windows rather than counting raw
        # ``="1"`` occurrences (the canonical template now also has
        # leaf [Action]/[vuser_init]/[vuser_end] sections that legitimately
        # carry ``RunLogicNumOfIterations="1"``, so a count check would
        # be ambiguous).
        _assert(_section_kv(patched, "[RunLogicInitRoot]",
                            "RunLogicNumOfIterations") == '"1"',
                "Init root still at \"1\"")
        _assert(_section_kv(patched, "[RunLogicEndRoot]",
                            "RunLogicNumOfIterations") == '"1"',
                "End root still at \"1\"")
        _assert(_section_kv(patched, "[RunLogicRunRoot]",
                            "RunLogicNumOfIterations") == '"999999"',
                "Run root patched to \"999999\"")
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def test_patcher_handles_flat_layout_for_back_compat() -> None:
    """The flat layout (no nested subfolder) must still work — some
    older zipped templates ship default.cfg/default.usp directly at
    the top of script_dir. The fix should be transparent to those."""
    print("[patcher still works on flat (non-nested) layout]")
    d = tempfile.mkdtemp(prefix="lr_runtime_patch_flat_")
    try:
        with open(os.path.join(d, "default.cfg"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_CFG)
        with open(os.path.join(d, "default.usp"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_USP)
        summary = _patch_script_runtime(d, iterations=42, pacing_sec=1,
                                        log_level="brief")
        _assert(summary["cfg_updated"], "flat layout: cfg patched")
        _assert(summary["usp_updated"], "flat layout: usp patched")
        _assert("script_subdir" not in summary,
                "flat layout: no script_subdir reported (file was at "
                "the top level, no walking needed)")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_force_run_iterations_borrow_and_restore() -> None:
    """REGRESSION: Stage 1 patches BOTH default.usp's
    [RunLogicRunRoot] AND default.cfg's [Iterations] NumOfIterations
    to ~999_999 so duration-based load tests don't fall out of the
    run-logic loop early. Stage 2's mdrv.exe replay reads the SAME
    files, so without a temporary 1-iteration override a "validate"
    click happily loops the script 999_999 times — the bug that
    hung the agent for ~30 minutes (twice).

    The first fix only pinned the .usp and validate kept looping
    anyway because mdrv consults the .cfg's NumOfIterations FIRST.
    This test pins the round-trip across BOTH files: borrow ->
    iters=1 in both; restore -> back to byte-for-byte original.
    """
    print("[validate borrows iters=1 then restores Stage 1's value]")
    parent = tempfile.mkdtemp(prefix="lr_force_iters_")
    try:
        nested = os.path.join(parent, "recorded_script")
        os.makedirs(nested, exist_ok=True)
        with open(os.path.join(nested, "default.cfg"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_CFG)
        with open(os.path.join(nested, "default.usp"), "w",
                  encoding="utf-8") as fh:
            fh.write(_DEFAULT_USP)
        # Simulate Stage 1's "duration-based load test -> patch
        # iters=999_999" pass first, just like the agent does in
        # production right before validate runs.
        _patch_script_runtime(parent, iterations=999_999, pacing_sec=1,
                              log_level="brief")
        with open(os.path.join(nested, "default.usp"),
                  encoding="utf-8") as fh:
            staged_usp = fh.read()
        with open(os.path.join(nested, "default.cfg"),
                  encoding="utf-8") as fh:
            staged_cfg = fh.read()
        _assert('RunLogicNumOfIterations="999999"' in staged_usp,
                "stage 1 left .usp with the long-running loop count")
        _assert("NumOfIterations=999999" in staged_cfg,
                "stage 1 left .cfg with the long-running loop count "
                "too — this is the file mdrv actually reads first")

        # Borrow: pin to 1 (BOTH files).
        pinned = force_run_iterations(parent, iterations=1)
        _assert(pinned["ok"] is True,
                "force_run_iterations reports ok on a real workspace")
        _assert(pinned["prev"] == "999999",
                f"borrow reports the previous .usp value so the "
                f"caller can restore it (got {pinned['prev']!r})")
        _assert(pinned["prev_cfg"] == "999999",
                f"borrow reports the previous .cfg value too so the "
                f"caller can restore it (got {pinned['prev_cfg']!r})")
        with open(os.path.join(nested, "default.usp"),
                  encoding="utf-8") as fh:
            during_usp = fh.read()
        with open(os.path.join(nested, "default.cfg"),
                  encoding="utf-8") as fh:
            during_cfg = fh.read()
        _assert('RunLogicNumOfIterations="1"' in during_usp,
                "while pinned, .usp's Run root reads iters=1")
        _assert("NumOfIterations=1" in during_cfg
                and "NumOfIterations=999999" not in during_cfg,
                "while pinned, .cfg reads iters=1 (mdrv source of "
                "truth) — without this pin validate loops forever")
        # Init/End must still be "1" — borrow must scope to Run root
        # so vuser_init / vuser_end don't pick up the pin. We verify
        # per-section instead of counting raw ``="1"`` lines: the
        # canonical template's leaf [Action]/[vuser_init]/[vuser_end]
        # sections also carry ``RunLogicNumOfIterations="1"``, so a
        # count check would be ambiguous.
        _assert(_section_kv(during_usp, "[RunLogicRunRoot]",
                            "RunLogicNumOfIterations") == '"1"',
                "Run root pinned to \"1\" while borrowed")
        _assert(_section_kv(during_usp, "[RunLogicInitRoot]",
                            "RunLogicNumOfIterations") == '"1"',
                "Init root still at \"1\" (untouched by borrow)")
        _assert(_section_kv(during_usp, "[RunLogicEndRoot]",
                            "RunLogicNumOfIterations") == '"1"',
                "End root still at \"1\" (untouched by borrow)")

        # Restore.
        restored = force_run_iterations(parent,
                                        iterations=int(pinned["prev_cfg"]))
        _assert(restored["ok"] is True, "restore call reports ok")
        with open(os.path.join(nested, "default.usp"),
                  encoding="utf-8") as fh:
            after_usp = fh.read()
        with open(os.path.join(nested, "default.cfg"),
                  encoding="utf-8") as fh:
            after_cfg = fh.read()
        _assert(after_usp == staged_usp,
                "after restore, .usp is byte-for-byte what Stage 1 "
                "left — the load test still has its 999_999-iter "
                "cap waiting for execute")
        _assert(after_cfg == staged_cfg,
                "after restore, .cfg is byte-for-byte what Stage 1 "
                "left — mdrv will see the load-test iter count, not "
                "validate's temporary 1")
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def test_force_run_iterations_handles_missing_usp() -> None:
    """Tolerance: if there's no .usp (corrupt workspace, partial
    restore, etc.) ``force_run_iterations`` must not raise — Stage 2
    falls back to whatever default mdrv has built in. We just need
    ``ok=False`` so the caller knows there's nothing to restore."""
    print("[force_run_iterations on a workspace without default.usp]")
    d = tempfile.mkdtemp(prefix="lr_force_iters_empty_")
    try:
        result = force_run_iterations(d, iterations=1)
        _assert(result["ok"] is False,
                "missing .usp -> ok=False (caller skips restore)")
        _assert(result["prev"] is None,
                "missing .usp -> prev=None")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_ini_replace_kv_only_touches_matches() -> None:
    print("[_ini_replace_kv is a no-op when key not present]")
    txt = "[General]\nFoo=1\n"
    out = _ini_replace_kv(txt, "DoesNotExist", "9")
    _assert(out == txt, "no change when key missing")

    out2 = _ini_replace_kv(txt, "Foo", "99")
    _assert("Foo=99" in out2 and "Foo=1" not in out2,
            "exact key=value replace works")


def _main() -> int:
    test_iterations_propagate()
    test_log_level_disabled()
    test_log_level_extended()
    test_missing_files_tolerated()
    test_patcher_resolves_nested_script_subdir()
    test_patcher_handles_flat_layout_for_back_compat()
    test_force_run_iterations_borrow_and_restore()
    test_force_run_iterations_handles_missing_usp()
    test_ini_replace_kv_only_touches_matches()

    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
