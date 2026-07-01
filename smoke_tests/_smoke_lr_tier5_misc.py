"""Tier 5 smoke — misc hardening.

Pins the four Tier 5 contract changes:

5.1 **Validate retry actually extends the mdrv timeout.** The agent's
    ``validate.py`` MUST compute a longer timeout for attempt 2 than
    attempt 1, and ``stage2_validate.run`` MUST honour a
    ``timeout_sec_override`` keyword. Without this fix the retry
    message lied — "longer timeout" was UI-only and the second call
    blew up at the same wall-clock cap.

5.2 **.lrs LogLevel mirrors the form.** ``_render_lrs(log_level=…)``
    MUST emit ``LogLevel=Disabled`` / ``Brief`` / ``Extended``
    matching the user's form choice instead of the historical
    hardcoded ``Brief``. Unknowns fall back to ``Brief`` so a stale
    state.json doesn't silently flip a 2-hour soak to extended
    request/response tracing.

5.3 **Folder-import strips a single top-level wrapper.** When a zip
    wraps everything under ``MyScript/`` (the default ZIP layout
    Windows produces from a script folder), the importer MUST
    flatten it so ``LR_RUNNER_SCRIPT_DIR/Action.c`` exists at the
    expected depth. We assert the helper directly (so we don't
    have to scaffold a real zip).

5.4 **Wlrun ok-gate has a .lrr size sanity check.** Source-level
    check that ``stage3_execute._poll_wlrun`` (a) defines an
    ``_LRR_MIN_OK_BYTES`` threshold and (b) marks a softfail when
    Wlrun exits 0 but the .lrr is suspiciously small.

Run::

    python _smoke_lr_tier5_misc.py
"""

from __future__ import annotations

import inspect
import os
import shutil
import sys
import tempfile
from pathlib import Path
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# UTF-8 stdout/stderr shim — see _smoke_io_utf8.py.
import _smoke_io_utf8  # noqa: F401,E402 — side-effect import

_FAILURES: list[str] = []


def _say(msg: str) -> None:
    print(f"[tier5-misc-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 5.1: validate retry timeout actually extends ────────────────
def test_validate_retry_extends_mdrv_timeout() -> None:
    _say("test_validate_retry_extends_mdrv_timeout …")

    from tools.lr_agent.nodes import validate as v

    # Helper exists and computes a longer timeout per attempt.
    _check(hasattr(v, "_retry_timeout_for"),
           "_retry_timeout_for helper exists in agent validate node")

    base = v._retry_timeout_for(1)
    bumped = v._retry_timeout_for(2)
    _check(bumped > base,
           f"attempt 2 timeout ({bumped}s) is strictly larger than "
           f"attempt 1 ({base}s) — the message no longer lies")
    _check(bumped <= getattr(v, "_VALIDATE_TIMEOUT_CEILING_SEC", 1800),
           "attempt 2 timeout is capped at the ceiling — no unbounded wait")

    # stage2_validate accepts the override.
    from tools.lr_runner.steps import stage2_validate as s2
    sig = inspect.signature(s2.run)
    _check("timeout_sec_override" in sig.parameters,
           "stage2_validate.run() accepts a timeout_sec_override kwarg")

    src = Path(s2.__file__).read_text(encoding="utf-8")
    _check("timeout_sec=replay_timeout" in src,
           "stage2_validate uses the resolved timeout (override-aware) "
           "when invoking run_blocking, not the legacy constant")


# ── Test 5.2: .lrs LogLevel reflects form choice ─────────────────────
def test_lrs_log_level_mirrors_form_choice() -> None:
    _say("test_lrs_log_level_mirrors_form_choice …")

    from tools.lr_runner.steps.stage1_scenario import (
        _lrs_log_level_token,
        _render_lrs,
    )

    _check(_lrs_log_level_token("disabled") == "Disabled",
           "log_level='disabled' → LogLevel=Disabled in the .lrs")
    _check(_lrs_log_level_token("brief") == "Brief",
           "log_level='brief' → LogLevel=Brief in the .lrs")
    _check(_lrs_log_level_token("extended") == "Extended",
           "log_level='extended' → LogLevel=Extended in the .lrs")
    _check(_lrs_log_level_token("nonsense") == "Brief",
           "unknown log_level falls back to Brief (safe default)")
    _check(_lrs_log_level_token(None) == "Brief",
           "None log_level falls back to Brief")
    _check(_lrs_log_level_token("EXTENDED") == "Extended",
           "log_level token lookup is case-insensitive")

    # Render and assert it lands in the right [RTS] section.
    # NOTE: Checkpoint A reshaped _render_lrs to take a ``groups`` list
    # instead of flat ``script_name``/``script_dir``/``vusers`` kwargs
    # so the same code path can render multi-script scenarios. We
    # build a single-element groups list here to keep the byte-shape
    # identical to the pre-Checkpoint-A single-script .lrs.
    common = dict(
        scenario_name="t",
        groups=[{
            "script_name": "t",
            "script_dir":  ".",
            "vusers":      1,
            "run_mode":    "Continuous",
        }],
        results_dir=".",
        ramp_up_sec=0,      duration_sec=1,
        ramp_down_sec=0,    pacing_sec=0,
        think_time_mode="ignore",
        load_generator="localhost",
    )
    txt_brief = _render_lrs(**common, log_level="brief")
    txt_ext   = _render_lrs(**common, log_level="extended")
    txt_off   = _render_lrs(**common, log_level="disabled")

    _check("LogLevel=Brief" in txt_brief,
           "rendered .lrs has LogLevel=Brief when form picks 'brief'")
    _check("LogLevel=Extended" in txt_ext,
           "rendered .lrs has LogLevel=Extended when form picks "
           "'extended'")
    _check("LogLevel=Disabled" in txt_off,
           "rendered .lrs has LogLevel=Disabled when form picks "
           "'disabled'")


# ── Test 5.3: folder-import flattens single top-level wrapper ────────
def test_folder_import_strips_wrapper_dir() -> None:
    _say("test_folder_import_strips_wrapper_dir …")

    from tools.lr_runner.steps import stage0_prepare as s0
    from tools.lr_runner import shared as lrr_shared

    # Patch LR_RUNNER_SCRIPT_DIR to a tempdir for the duration of
    # this test so we don't poison the real workspace.
    orig_script_dir   = s0.LR_RUNNER_SCRIPT_DIR
    orig_shared_dir   = lrr_shared.LR_RUNNER_SCRIPT_DIR

    with tempfile.TemporaryDirectory(prefix="tier5_flatten_") as tmp:
        s0.LR_RUNNER_SCRIPT_DIR = tmp
        lrr_shared.LR_RUNNER_SCRIPT_DIR = tmp
        try:
            wrapper = os.path.join(tmp, "MyScript")
            os.makedirs(os.path.join(wrapper, "data"), exist_ok=True)
            Path(wrapper, "Action.c").write_text("// stub", encoding="utf-8")
            Path(wrapper, "default.usr").write_text("[General]\n",
                                                     encoding="utf-8")
            Path(wrapper, "data", "params.dat").write_text(
                "user1\nuser2\n", encoding="utf-8")

            # Pass the patched dir explicitly: the helper's default
            # arg is bound to LR_RUNNER_SCRIPT_DIR at def-time and
            # won't see our monkey-patch.
            s0._flatten_single_top_level_dir(tmp)

            _check(os.path.isfile(os.path.join(tmp, "Action.c")),
                   "Action.c is now at the script root after flatten")
            _check(os.path.isfile(os.path.join(tmp, "default.usr")),
                   "default.usr is at the script root after flatten")
            _check(os.path.isfile(os.path.join(tmp, "data", "params.dat")),
                   "data/ subdirectory is preserved at the script root")
            _check(not os.path.isdir(wrapper),
                   "the MyScript/ wrapper directory was removed")

            # Idempotency — second call shouldn't change anything.
            s0._flatten_single_top_level_dir(tmp)
            _check(os.path.isfile(os.path.join(tmp, "Action.c")),
                   "second flatten call is a no-op (Action.c still there)")

            # Mixed top-level layout MUST be left intact (we don't
            # silently merge two siblings).
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp, exist_ok=True)
            os.makedirs(os.path.join(tmp, "Scripts"))
            os.makedirs(os.path.join(tmp, "Misc"))
            Path(tmp, "Scripts", "Action.c").write_text("//", encoding="utf-8")
            Path(tmp, "Misc",    "readme.txt").write_text("hi",
                                                            encoding="utf-8")
            s0._flatten_single_top_level_dir(tmp)
            _check(os.path.isdir(os.path.join(tmp, "Scripts"))
                   and os.path.isdir(os.path.join(tmp, "Misc")),
                   "mixed top-level layout (>1 entry) is left intact — "
                   "no accidental sibling merge")
        finally:
            s0.LR_RUNNER_SCRIPT_DIR = orig_script_dir
            lrr_shared.LR_RUNNER_SCRIPT_DIR = orig_shared_dir


# ── Test 5.4: Wlrun ok-gate has a .lrr size sanity check ─────────────
def test_wlrun_ok_gate_has_lrr_size_check() -> None:
    _say("test_wlrun_ok_gate_has_lrr_size_check …")

    from tools.lr_runner.steps import stage3_execute as s3

    _check(hasattr(s3, "_LRR_MIN_OK_BYTES"),
           "_LRR_MIN_OK_BYTES threshold constant exists in stage3_execute")
    _check(getattr(s3, "_LRR_MIN_OK_BYTES", 0) >= 1024,
           "threshold is at least 1 KB so a real .lrr always passes")

    src = Path(s3.__file__).read_text(encoding="utf-8")
    _check("suspicious_lrr" in src,
           "_poll_wlrun computes a `suspicious_lrr` flag from .lrr size")
    _check("wlrun_empty_lrr" in src,
           "softfail kind 'wlrun_empty_lrr' is surfaced when Wlrun "
           "reports success but the .lrr is below threshold")
    _check("os.path.getsize(found_lrr)" in src,
           "_poll_wlrun reads the .lrr's size on disk to compute the gate")


# ── Driver ───────────────────────────────────────────────────────────
def main() -> int:
    test_validate_retry_extends_mdrv_timeout()
    test_lrs_log_level_mirrors_form_choice()
    test_folder_import_strips_wrapper_dir()
    test_wlrun_ok_gate_has_lrr_size_check()

    if _FAILURES:
        print("")
        print(f"[tier5-misc-smoke] FAILED — {len(_FAILURES)} "
              f"assertion(s) failed:")
        for f in _FAILURES:
            print(f"  - {f}")
        return 1
    print("")
    print("[tier5-misc-smoke] OK — all 4 test functions passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
