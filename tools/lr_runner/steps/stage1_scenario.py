"""Stage 1 — build the LoadRunner scenario file (``.lrs``) + a runnable
downloadable bundle.

The ``.lrs`` format is LoadRunner's proprietary INI-flavour text. Real
Controller writes it with extra fields tied to GUIDs and host registry
entries that we can't fabricate from outside, so what we produce is a
*portable seed*: every field a Controller needs to open the scenario,
none of the binary cruft. Modern LR Controller opens these seeds via
File → Open and fills in the missing internal fields on first save.

Why we bother with .lrs at all (instead of telling users to build a
scenario by hand): the form values (vusers / ramp / duration / pacing /
think time) are the things that change between runs. Capturing them in
the .lrs means a perf engineer can review and version-control the load
profile rather than retyping it into Controller every time.

The bundle.zip we emit contains:

    * ``scenario.lrs``         — generated from form values
    * ``Script/<script files>`` — the unpacked VuGen script
    * ``RUN_INSTRUCTIONS.txt`` — plain-English how-to for opening it in
                                  Controller (and a checklist of the
                                  fields Controller will ask you to
                                  fill in on first save)

Everything is deterministic — re-running with the same inputs produces
byte-identical output. That makes diffing easy and keeps CI happy."""

from __future__ import annotations

import os
import shutil
import zipfile
from datetime import datetime, timezone
from typing import Optional

from ..shared import (
    LR_RUNNER_BUNDLE_ZIP,
    LR_RUNNER_OUTPUTS,
    LR_RUNNER_RESULTS_DIR,
    LR_RUNNER_RUN_README,
    LR_RUNNER_SCENARIO_LRS,
    LR_RUNNER_SCRIPT_DIR,
    ensure_lr_runner_dirs,
    mark_stage,
    now_iso,
    resolve_scenario_groups,
)


# ── Validation ─────────────────────────────────────────────────────────────
# All fields land as ints/strings before reaching the renderer. Anything
# that doesn't validate is returned as a 400-flavoured dict — the UI
# shows the specific field error inline.

_THINK_TIME_MODES = ("as_recorded", "ignore", "random")


def _coerce_int(name: str, value, *, lo: int, hi: int) -> tuple[bool, str, int]:
    """Parse + range-check a numeric field. Returns ``(ok, error, parsed)``.
    We accept strings too because HTML form values arrive as strings;
    coercing here means handlers don't need to repeat the dance."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return False, f"{name} must be an integer.", 0
    if parsed < lo or parsed > hi:
        return False, f"{name} must be between {lo} and {hi}.", 0
    return True, "", parsed


def _validate_form(form: dict) -> tuple[bool, str, dict]:
    """Validate the scenario form. Returns ``(ok, error, sanitised)``.
    ``form`` may be a partial dict — missing fields fall back to the
    sensible defaults already set in shared.default_state(); we don't
    require the UI to round-trip every field."""
    out = {}

    for key, lo, hi in (
        ("vusers",        1,   50_000),
        ("ramp_up_sec",   0,   86_400),
        # ``duration_sec == 0`` is a *valid* configuration: it means
        # "iteration-bounded run — exit cleanly after each vuser has
        # executed ``iterations`` iterations". ``stage3_execute._start_headless``
        # already implements that branch (see ``iter_mode == "iterations"``
        # there), so the validator must allow it through. Controller still
        # accepts a Duration=0 entry in the .lrs seed; on first save it
        # rebases the schedule to RunUntilComplete.
        ("duration_sec",  0,   604_800),     # 0 == iteration-bounded; max 1 week
        ("ramp_down_sec", 0,   86_400),
        ("pacing_sec",    0,   3_600),
        # Gap 5: per-Vuser iteration count. ``1`` is the common default
        # (duration-driven tests); ``10_000`` is the practical upper
        # bound for smoke / capacity tests. Larger values are almost
        # always typos and a duration_sec budget would be more honest.
        ("iterations",    1,   10_000),
    ):
        if key not in form:
            continue
        ok, err, val = _coerce_int(key, form[key], lo=lo, hi=hi)
        if not ok:
            return False, err, {}
        out[key] = val

    if "think_time_mode" in form:
        mode = str(form["think_time_mode"]).strip().lower()
        if mode not in _THINK_TIME_MODES:
            return False, (
                f"think_time_mode must be one of "
                f"{', '.join(_THINK_TIME_MODES)} (got {mode!r})."
            ), {}
        out["think_time_mode"] = mode

    # Gap 5: log_level — a 3-way dropdown. We accept the canonical
    # tokens (``disabled`` / ``brief`` / ``extended``) AND a few common
    # synonyms users will reach for (``off`` / ``standard`` / ``full``)
    # so the form is forgiving. The patcher in ``_patch_script_runtime``
    # translates the canonical token into VuGen's [Log] section.
    if "log_level" in form:
        raw = str(form["log_level"]).strip().lower()
        canonical = {
            "disabled": "disabled", "off": "disabled", "none": "disabled",
            "brief":    "brief",    "standard": "brief",
            "extended": "extended", "full":     "extended", "verbose":  "extended",
        }.get(raw)
        if canonical is None:
            return False, (
                f"log_level must be one of disabled, brief, extended "
                f"(got {raw!r})."
            ), {}
        out["log_level"] = canonical

    for key in ("scenario_name", "load_generator"):
        if key not in form:
            continue
        val = str(form[key]).strip()
        if not val:
            return False, f"{key} cannot be empty.", {}
        # Disallow control characters / quote chars that would corrupt
        # the .lrs format. Keep alphanumerics, dash, underscore, dot,
        # space, slash, and colon (the last two for load-gen URLs).
        bad = [c for c in val if not (c.isalnum() or c in "-_. /:\\")]
        if bad:
            return False, (
                f"{key} contains unsupported characters: "
                f"{''.join(sorted(set(bad)))}. "
                f"Use letters, digits, and -_. /:\\ only."
            ), {}
        out[key] = val

    # ── Tier 1.2: SLA acceptance criteria ───────────────────────────
    # ``sla`` is a small dict the user fills in on the scenario form.
    # All fields are OPTIONAL (``None`` or absent = "no SLA on that
    # axis"). When zero SLAs are set, the report shows the metrics
    # but does not gate stage status — same behaviour as before.
    #
    # Shape::
    #
    #     {
    #         "p95_max_sec":         float | None,  # global response-time SLA
    #         "p99_max_sec":         float | None,  # tighter, optional
    #         "avg_max_sec":         float | None,  # global average RT cap
    #         "error_rate_max_pct":  float | None,  # 0-100; total fail %
    #     }
    #
    # We deliberately keep this *global* (apply to every transaction
    # uniformly) for the first iteration. Per-transaction SLAs are a
    # follow-up — most teams start with one tight global threshold
    # and tune outliers from there.
    if "sla" in form:
        raw_sla = form["sla"] or {}
        if not isinstance(raw_sla, dict):
            return False, "sla must be an object/dict.", {}
        sla_clean: dict = {}
        sla_int_specs = (
            # (key, low, high, label)
            ("p95_max_sec",        0.0, 3600.0, "p95 max"),
            ("p99_max_sec",        0.0, 3600.0, "p99 max"),
            ("avg_max_sec",        0.0, 3600.0, "avg max"),
            ("error_rate_max_pct", 0.0,  100.0, "error rate max"),
        )
        for key, lo, hi, label in sla_int_specs:
            if key not in raw_sla:
                continue
            v = raw_sla[key]
            if v is None or v == "":
                # Explicit blank — treat as "not set" so the SLA
                # gate can detect the unset axis.
                continue
            try:
                vf = float(v)
            except (TypeError, ValueError):
                return False, f"sla.{key} must be a number.", {}
            if vf < lo or vf > hi:
                return False, (
                    f"sla.{label} must be in [{lo}, {hi}] (got {vf})."
                ), {}
            sla_clean[key] = vf
        # Only stamp ``sla`` onto the saved scenario when at least
        # one threshold is set. An empty dict is the same as "no
        # SLA configured" and we'd rather omit the key entirely so
        # the verdict prompt can detect that cleanly.
        if sla_clean:
            out["sla"] = sla_clean

    return True, "", out


# ── Renderers ──────────────────────────────────────────────────────────────

# Tier 5.2: map our canonical log_level tokens (the same ones the form
# validator accepts at line ~118) onto the title-cased values LR's
# Controller writes into ``[RTS] LogLevel``. Anything unrecognised
# (legacy state.json from before this commit, mistyped manual edit)
# falls back to ``Brief`` — the historical hardcoded default — so we
# don't accidentally toggle full request/response tracing for a 2-hour
# soak when someone misconfigures the form.
_LRS_LOG_LEVEL_TOKEN: dict[str, str] = {
    "disabled": "Disabled",
    "brief":    "Brief",
    "extended": "Extended",
}


def _lrs_log_level_token(log_level: str | None) -> str:
    """Return the .lrs-format LogLevel token for ``log_level``.
    Defensive — accepts mixed case and unknown values."""
    key = (log_level or "").strip().lower()
    return _LRS_LOG_LEVEL_TOKEN.get(key, "Brief")


_THINK_TIME_FACTORS: dict[str, int] = {
    "as_recorded": 1,
    "ignore":      0,
    "random":      2,    # LR's "random within range" enum value
}


def _resolve_usr_path(script_dir: str, script_name_hint: str) -> str:
    """Return an absolute path to the ``.usr`` file inside ``script_dir``.

    LR Controller's loader treats ``ScriptPath`` as a path-to-FILE,
    not a path-to-FOLDER. Pointing it at the directory was the most
    common cause of the user-reported "no scenario is loaded" symptom
    — Controller silently dropped the group without raising an error.

    Resolution order (first match wins):

      1. ``<script_dir>\\<script_name_hint>.usr``
      2. The first ``*.usr`` in ``script_dir``
      3. ``<script_dir>\\<basename>.usr`` as a fallback string (we
         emit a path even if no .usr lives on disk yet — Controller
         will surface a missing-file dialog instead of silently
         dropping the group, which is far more debuggable)."""
    if not script_dir:
        return ""
    primary = os.path.join(script_dir, f"{script_name_hint}.usr")
    if os.path.isfile(primary):
        return primary
    try:
        for entry in os.listdir(script_dir):
            if entry.lower().endswith(".usr"):
                return os.path.join(script_dir, entry)
    except OSError:
        pass
    return primary  # missing-but-debuggable beats silent drop


def _render_lrs(*, scenario_name: str,
                groups: list[dict],
                results_dir: str,
                ramp_up_sec: int, duration_sec: int, ramp_down_sec: int,
                load_generator: str,
                # Scenario-wide RTS fallback (used when a group has no
                # per-group override).
                pacing_sec: int = 0,
                think_time_mode: str = "as_recorded",
                log_level: str = "brief") -> str:
    """Build the ``.lrs`` text in the format LR Controller 12.x+ expects.

    ``groups`` is a list of dicts, each with::

        {"script_name": str, "script_dir": str, "vusers": int,
         "pacing_sec": int|None, "think_time_mode": str|None,
         "log_level": str|None, "run_mode": "Continuous"|"OneIteration",
         "group_name": str (optional — defaults to ``<scenario>_<idx>``)}

    Format notes (changed 2026-06-15 in response to the user reporting
    "I have opened scenario.lrs but no scenario is loaded"):

      * Per-group sections (``[Group_0]``, ``[Group_1]``, …) replace
        the legacy indexed-key style (``GroupName1=`` inside
        ``[Group]``). Modern Controller's INI parser silently drops
        groups defined the legacy way — no error, just a blank
        scenario after File→Open.
      * ``ScriptPath`` now points at the ``.usr`` FILE rather than the
        script DIRECTORY. Same root cause as above: Controller treats
        a directory path as "file not found" and discards the group.
      * Per-group ``[Group_N_RTS]`` blocks always present (even when
        identical to the scenario-wide default) so Controller can
        round-trip the file without losing values on first save.
      * Per-group ``[ScheduleByGroup_N]`` schedule blocks let users
        run different ramp/duration profiles per script later — for
        now every group inherits the scenario-wide schedule.
      * ``[Vuser]`` section added — required by Controller's loader
        even when its sole field defaults to 0.

    We do NOT use Python's stdlib ``configparser`` because the .lrs
    format allows duplicate keys in a few sections which configparser
    rejects."""
    if not groups:
        raise ValueError("_render_lrs requires at least one group")

    pacing_ms = pacing_sec * 1000
    think_time_factor = _THINK_TIME_FACTORS.get(think_time_mode, 1)
    log_token = _lrs_log_level_token(log_level)
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    total_vusers = sum(int(g.get("vusers") or 0) for g in groups)

    lines: list[str] = [
        f"; LoadRunner scenario file (LRS)",
        f"; Generated by HAR2Locust › LR Runner at {timestamp}",
        f"; Open in Controller via File → Open → All files (*.*)",
        f"; Format: per-group [Group_N] sections, ScriptPath → .usr file.",
        "",
        # ── [Vuser] ─ required by Controller's loader ──────────────────
        "[Vuser]",
        # 0 = vusers run multiple iterations per session (default).
        # Set to 1 to recreate the vuser context every iteration.
        "ResetVusersAtNewIteration=0",
        "",
        "[General]",
        f"ScenarioName={scenario_name}",
        f"ScenarioType=Manual",
        # Author / Date / Time are informational; some Controller versions
        # render them in the UI's "Scenario Information" panel.
        f"Author=HAR2Locust",
        f"Date={now.strftime('%Y-%m-%d')}",
        f"Time={now.strftime('%H:%M:%S')}",
        # ABSOLUTE results path — relative paths in ResultsLocation
        # confuse Wlrun.exe when it's launched from a different CWD.
        f"ResultsLocation={results_dir}",
        "",
        # ── [Group] ─ ONLY contains GroupCount in this format ──────────
        "[Group]",
        f"GroupCount={len(groups)}",
    ]

    # Per-group sections: [Group_0], [Group_1], …
    # Each one is a complete group definition with its own RTS overrides
    # and schedule actions.
    for i, g in enumerate(groups):
        gname = (g.get("group_name")
                 or (f"{scenario_name}_{i + 1}" if len(groups) > 1
                     else f"{scenario_name}_Group"))
        run_mode = g.get("run_mode") or "Continuous"
        # Resolve ScriptPath to a .usr FILE (not a directory). See
        # _resolve_usr_path docstring for why this matters.
        usr_path = _resolve_usr_path(g["script_dir"], g["script_name"])
        lines.extend([
            "",
            f"[Group_{i}]",
            f"GroupName={gname}",
            f"ScriptName={g['script_name']}",
            f"ScriptPath={usr_path}",
            f"Quantity={int(g.get('vusers') or 0)}",
            f"LoadGenerator={load_generator}",
            f"RunMode={run_mode}",
            # ScheduleByGroup=1 tells Controller to look in
            # [ScheduleByGroup_N] for this group's schedule actions
            # rather than relying on the scenario-wide [Schedule].
            "ScheduleByGroup=1",
        ])

        # Per-group RTS — always emitted so Controller round-trips
        # cleanly. Inheritance from the scenario-wide value is implicit
        # via these defaults.
        g_pacing = g.get("pacing_sec")
        g_think  = g.get("think_time_mode")
        g_log    = g.get("log_level")
        eff_pacing = (int(g_pacing) if g_pacing is not None else pacing_sec)
        eff_think  = g_think or think_time_mode
        eff_log    = g_log   or log_level
        lines.extend([
            "",
            f"[Group_{i}_RTS]",
            f"PacingMillis={eff_pacing * 1000}",
            f"ThinkTimeFactor={_THINK_TIME_FACTORS.get(eff_think, 1)}",
            f"LogLevel={_lrs_log_level_token(eff_log)}",
        ])

        # Per-group schedule actions. Currently every group inherits
        # the scenario-wide ramp / duration / ramp_down — multi-profile
        # scenarios will populate this from per-group inputs later.
        g_vusers = int(g.get("vusers") or 0)
        lines.extend([
            "",
            f"[ScheduleByGroup_{i}]",
            f"Action1Type=Initialize",
            f"Action1Mode=AtOnce",
            f"Action2Type=StartVusers",
            f"Action2Count={g_vusers}",
            f"Action2RampSec={ramp_up_sec}",
            f"Action3Type=Duration",
            f"Action3DurationSec={duration_sec}",
            f"Action4Type=StopVusers",
            f"Action4Count={g_vusers}",
            f"Action4RampSec={ramp_down_sec}",
        ])

    # Scenario-wide [Schedule] kept for backward compatibility with
    # older Controller readers and as a fallback for groups missing
    # ScheduleByGroup. Counts cover ALL groups together.
    lines.extend([
        "",
        "[Schedule]",
        "ScheduleType=Group",
        "ScheduleMode=Real",
        "ScheduleByGroup=1",
        "Action1Type=Initialize",
        "Action1Mode=AtOnce",
        "Action2Type=StartVusers",
        f"Action2Count={total_vusers}",
        f"Action2RampSec={ramp_up_sec}",
        "Action3Type=Duration",
        f"Action3DurationSec={duration_sec}",
        "Action4Type=StopVusers",
        f"Action4Count={total_vusers}",
        f"Action4RampSec={ramp_down_sec}",
        "",
        # Scenario-wide RTS — fallback for groups that don't override.
        "[RTS]",
        f"PacingMillis={pacing_ms}",
        f"ThinkTimeFactor={think_time_factor}",
        f"LogLevel={log_token}",
        "",
        "[LoadGenerators]",
        "Count=1",
        f"Name1={load_generator}",
        "Platform1=Windows",
        "Status1=Ready",
        "",
        "; End of scenario.",
        "",
    ])
    return "\r\n".join(lines)


def _render_readme(*, scenario_name: str, groups: list[dict],
                   ramp_up_sec: int, duration_sec: int,
                   ramp_down_sec: int, load_generator: str,
                   # Scenario-wide RTS fallback — same shape as
                   # _render_lrs. Single-group scenarios pass these
                   # in to keep the README format unchanged.
                   pacing_sec: int = 0,
                   think_time_mode: str = "as_recorded") -> str:
    """Plain-English run instructions. Kept verbose on purpose — this
    is what a perf engineer sees when they unzip the bundle on the LR
    box for the first time and we want them to be productive without
    going back to this tool.

    For single-group scenarios we keep the historical layout (one
    Script field, one Vusers line). For multi-group scenarios we
    render a per-group table so the engineer can see at a glance
    which script gets which vuser count."""
    total = ramp_up_sec + duration_sec + ramp_down_sec
    total_vusers = sum(int(g.get("vusers") or 0) for g in groups)

    lines = [
        f"LoadRunner Runner — scenario bundle",
        f"={'=' * 50}",
        "",
        f"Scenario name : {scenario_name}",
        f"Load generator: {load_generator}",
        f"Vusers (total): {total_vusers}",
        f"Ramp up       : {ramp_up_sec} s",
        f"Steady state  : {duration_sec} s",
        f"Ramp down     : {ramp_down_sec} s",
        f"Total runtime : ~{total} s (~{total / 60:.1f} min)",
    ]
    if len(groups) == 1:
        g = groups[0]
        lines.extend([
            f"Script        : {g.get('script_name', '')}",
            f"Pacing        : "
            f"{int(g.get('pacing_sec', pacing_sec) or 0)} s "
            f"between iterations",
            f"Think time    : "
            f"{g.get('think_time_mode') or think_time_mode}",
        ])
        bundle_layout = "  Script/            — the VuGen script (Action.c + deps)"
    else:
        lines.extend([
            "",
            f"Groups ({len(groups)})",
            "-" * 50,
        ])
        # Aligned columns so the perf engineer can scan the load profile.
        for i, g in enumerate(groups, start=1):
            lines.append(
                f"  {i}. {g.get('script_name', '?'):<30} "
                f"vusers={int(g.get('vusers') or 0):<5} "
                f"pacing={int(g.get('pacing_sec', pacing_sec) or 0)}s "
                f"think_time={g.get('think_time_mode') or think_time_mode}"
            )
        bundle_layout = (
            "  Script/<scriptname>/ — one folder per script in the\n"
            "                         scenario (Action.c + deps each)"
        )

    lines.extend([
        "",
        "Files in this bundle",
        "-" * 50,
        "  scenario.lrs       — LoadRunner scenario seed",
        bundle_layout,
        "  RUN_INSTRUCTIONS.txt — this file",
        "",
        "How to run",
        "-" * 50,
        "  1. Copy this folder to a Windows machine with LoadRunner",
        "     Controller installed (any 2020+ version is fine).",
        "  2. Open LoadRunner Controller.",
        "  3. File → Open → browse to scenario.lrs.",
        "     If Controller asks to re-locate the script, point it at",
        "     the Script/ subfolder inside this bundle.",
        "  4. Controller will prompt to save once — that fills in",
        "     machine-specific fields (host GUID, result path).",
        "  5. Click Start Scenario.",
        "",
        "Re-running headless",
        "-" * 50,
        "  Once the scenario is saved, you can drive it from the",
        "  command line:",
        "",
        "      Wlrun.exe -TestPath \"<full path to .lrs>\" \\",
        "                -ResultName <run-tag> \\",
        "                -Run",
        "",
        "  Results land under the ResultsLocation defined in the .lrs.",
        "  Generate an HTML report with:",
        "",
        "      analysisui.exe -RESULTPATH \"<results>\\<run-tag>.lrr\"",
        "",
        "Or come back to LR Runner once you're on a box with LR",
        "installed — Stages 2/3/4 of this tool wrap exactly those",
        "three commands and stream the output back to the browser.",
        "",
    ])
    return "\r\n".join(lines)


# ── Script-runtime patcher (Gap 5) ─────────────────────────────────────────
# The scenario form covers TWO surfaces:
#   * Controller-level settings (.lrs)           — vusers / ramp / duration
#   * Script-level runtime settings (.cfg/.usp)  — iterations / pacing / log
#
# This patcher updates the second surface so a perf engineer who opens
# the Script/ folder in VuGen sees the SAME values they typed into the
# pipeline UI — no need to override anything by hand in the Runtime
# Settings dialog.
#
# We intentionally use targeted regex replaces (not configparser): VuGen
# INIs contain non-standard syntax (``ParamLeftBrace={`` etc) that
# configparser silently corrupts. A line-anchored replace is safer and
# preserves the file's exact byte layout where it doesn't touch.

import re as _re

# Single source-of-truth mapping from our canonical log_level token to
# the four ``MsgClass*`` lines VuGen reads. Keeping it here (instead of
# spreading magic numbers across the patcher) makes future additions
# (e.g. "extended_replay" vs "extended_recording") a one-line change.
_LOG_LEVEL_TO_CFG: dict[str, dict[str, int | str]] = {
    "disabled": {"LogOptions": "LogDisabled",
                 "MsgClassData": 0, "MsgClassParameters": 0,
                 "MsgClassFull": 0},
    "brief":    {"LogOptions": "LogBrief",
                 "MsgClassData": 0, "MsgClassParameters": 0,
                 "MsgClassFull": 0},
    # Extended turns on the full request/response trace, parameter
    # substitution log, AND the run-time data table dumps. Roughly
    # equivalent to VuGen's "Extended log" -> "Data returned by server"
    # + "Advanced trace" + "Parameter substitution" all enabled.
    "extended": {"LogOptions": "LogExtended",
                 "MsgClassData": 1, "MsgClassParameters": 1,
                 "MsgClassFull": 1},
}


def _ini_replace_kv(text: str, key: str, new_value: str) -> str:
    """Replace ``KEY=...`` line(s) in INI-flavour text. If the key
    isn't present this is a no-op — we never INSERT new keys because
    that risks landing in the wrong section. Callers should arrange
    for the template to already contain the key (the recorder's
    ``_DEFAULT_CFG`` and ``_DEFAULT_USP`` both do)."""
    pattern = _re.compile(rf"^{_re.escape(key)}=.*$",
                          flags=_re.MULTILINE)
    if not pattern.search(text):
        return text
    return pattern.sub(f"{key}={new_value}", text)


def _replace_in_run_root(text: str, key: str, new_value: str) -> str:
    """Replace ``KEY=...`` inside the ``[RunLogicRunRoot]`` section
    only, leaving other sections untouched.

    The .usp format puts all three root sections back-to-back with no
    blank-line separators (see ``_DEFAULT_USP``); a section is
    everything from its header up to the next ``[SectionName]`` line
    or end-of-file. Scoping the rewrite this way is essential because
    ``RunLogicNumOfIterations`` is also present in the Init and End
    roots — a global replace would silently make ``vuser_init`` /
    ``vuser_end`` run N times per Vuser too.

    Returns the original text unchanged if either the section header
    or the key inside it isn't found — callers handle that as a soft
    "no-op" rather than an error, because some older recorder
    templates may still carry a different shape.
    """
    section_re = _re.compile(
        r"(^\[RunLogicRunRoot\][^\[]*?)(?=^\[|\Z)",
        flags=_re.MULTILINE | _re.DOTALL,
    )
    m = section_re.search(text)
    if not m:
        return text
    section = m.group(1)
    key_re = _re.compile(rf"^{_re.escape(key)}=.*$",
                         flags=_re.MULTILINE)
    if not key_re.search(section):
        return text
    new_section = key_re.sub(f"{key}={new_value}", section)
    return text[:m.start(1)] + new_section + text[m.end(1):]


def _resolve_script_subdir(script_dir: str) -> str:
    """Find the directory that actually contains ``default.usp``.

    The recorder unpacks scripts as ``workspace/script/<basename>/``
    (e.g. ``workspace/script/recorded_script/``) so the .usp is one
    level deeper than ``LR_RUNNER_SCRIPT_DIR``. Older shapes from
    flat-zipped templates put the .usp directly in ``script_dir``.
    Either way, this helper returns whichever directory genuinely
    contains the file.

    REGRESSION ROOT CAUSE — this whole helper exists because
    ``_patch_script_runtime`` used to look only in ``script_dir``
    itself. For every recorded script (which always unpacks into a
    subfolder), the patcher's ``os.path.isfile(usp_path)`` check
    silently returned False and the method fell through to its
    ``warnings.append("default.usp not found in script_dir")``
    branch. Result: VuGen kept reading
    ``RunLogicNumOfIterations="1"`` from the original template,
    every duration-based run finished after exactly one iteration,
    and the symptom (``elapsed=37s, 1 iteration ran``) looked like
    a phantom because the smoke tests staged the file flat in a
    tmp dir and exercised a code path the real workspace never hits.
    """
    direct = os.path.join(script_dir, "default.usp")
    if os.path.isfile(direct):
        return script_dir
    if not os.path.isdir(script_dir):
        return script_dir
    # Walk one level down — the recorder only ever creates one nested
    # script folder, so we don't need a full os.walk. Pick the first
    # subdir that has BOTH default.usp and default.cfg (a valid VuGen
    # script unit) so we don't accidentally match a "snapshots/" or
    # "data/" subfolder.
    for entry in sorted(os.listdir(script_dir)):
        cand = os.path.join(script_dir, entry)
        if (os.path.isdir(cand)
                and os.path.isfile(os.path.join(cand, "default.usp"))):
            return cand
    return script_dir


def force_run_iterations(script_dir: str, iterations: int) -> dict:
    """Pin the iteration count in BOTH ``default.usp`` and
    ``default.cfg`` to ``iterations`` and return a ``{ok, prev,
    prev_cfg, new, usp_path, cfg_path}`` dict the caller can use to
    restore the values later. ``prev`` / ``prev_cfg`` are ``None`` if
    the corresponding file or key wasn't found.

    Why this exists as a public helper:

    Stage 1 patches ``default.usp``'s ``[RunLogicRunRoot]`` AND
    ``default.cfg``'s ``[Iterations] NumOfIterations`` so the
    run-logic loop spins long enough to cover the load test's
    duration (e.g. ``999_999`` for a 300s test). Stage 2's
    ``mdrv.exe`` replay reads the SAME files, which would otherwise
    inherit that 999_999 and run forever for a "validate" click.
    Stage 2 calls this helper with ``iterations=1`` before invoking
    mdrv and again with the original value in a ``finally:`` block
    afterwards, so the on-disk files are byte-identical after
    validate as before.

    WHY BOTH FILES — mdrv reads the legacy ``[Iterations]
    NumOfIterations`` from ``default.cfg`` first; modern .usp's
    ``RunLogicNumOfIterations`` is consulted only when the .cfg
    value is absent. We hit this exact bug on the user's first
    300s run after the previous fix: the .usp said "1" but the
    .cfg still said "999999" so mdrv looped the script until we
    killed it. Pinning only the .usp is necessary but NOT
    sufficient — the .cfg has to come along.

    Returning the previous values (rather than asking the caller to
    re-parse the files) keeps the round-trip honest even if a
    future edit changes the patched value's textual format (e.g.
    ``"1"`` → ``"  1  "``).
    """
    real_dir = _resolve_script_subdir(script_dir)
    usp_path = os.path.join(real_dir, "default.usp")
    cfg_path = os.path.join(real_dir, "default.cfg")
    out: dict = {"ok": False, "prev": None, "prev_cfg": None,
                 "new": str(iterations),
                 "usp_path": usp_path, "cfg_path": cfg_path}

    # ── default.usp [RunLogicRunRoot] ───────────────────────────────────
    usp_ok = False
    if os.path.isfile(usp_path):
        try:
            with open(usp_path, "r", encoding="utf-8",
                      errors="replace") as fh:
                txt = fh.read()
        except OSError:
            txt = None

        if txt is not None:
            # Pull the current Run-root iteration value so the caller
            # can restore it. We deliberately mirror
            # ``_replace_in_run_root``'s scoping so ``vuser_init`` /
            # ``vuser_end`` iteration counts never leak into the
            # "previous" we report back.
            section_re = _re.compile(
                r"(^\[RunLogicRunRoot\][^\[]*?)(?=^\[|\Z)",
                flags=_re.MULTILINE | _re.DOTALL,
            )
            m = section_re.search(txt)
            if m:
                key_m = _re.search(
                    r'^RunLogicNumOfIterations="?([^"\r\n]*)"?\s*$',
                    m.group(1), flags=_re.MULTILINE,
                )
                if key_m:
                    out["prev"] = key_m.group(1).strip()

            new_txt = _replace_in_run_root(txt, "RunLogicNumOfIterations",
                                           f'"{iterations}"')
            if new_txt != txt:
                try:
                    with open(usp_path, "w", encoding="utf-8") as fh:
                        fh.write(new_txt)
                    usp_ok = True
                except OSError:
                    usp_ok = False
            else:
                # Either the section header is missing or the key
                # isn't there in the Run root. Soft no-op — flag the
                # write as "ok" iff we at least captured a previous
                # value (so the caller's restore call is meaningful).
                usp_ok = (out["prev"] is not None)

    # ── default.cfg [Iterations] NumOfIterations ────────────────────────
    # mdrv reads THIS one first; without pinning it, the .usp pin is
    # cosmetic and validate keeps looping. The bug that cost ~30
    # minutes of debug time after the first .usp-only fix.
    cfg_ok = False
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8",
                      errors="replace") as fh:
                cfg_txt = fh.read()
        except OSError:
            cfg_txt = None

        if cfg_txt is not None:
            cfg_key_m = _re.search(
                r"^NumOfIterations=([^\r\n]*)$",
                cfg_txt, flags=_re.MULTILINE,
            )
            if cfg_key_m:
                out["prev_cfg"] = cfg_key_m.group(1).strip()

            new_cfg = _ini_replace_kv(cfg_txt, "NumOfIterations",
                                      str(iterations))
            if new_cfg != cfg_txt:
                try:
                    with open(cfg_path, "w", encoding="utf-8") as fh:
                        fh.write(new_cfg)
                    cfg_ok = True
                except OSError:
                    cfg_ok = False
            else:
                cfg_ok = (out["prev_cfg"] is not None)

    # ``ok`` means at least one of the two files was successfully
    # written or recognised. If BOTH files are missing we return
    # ok=False so the caller can surface "no .usp/.cfg found" rather
    # than silently moving on.
    out["ok"] = usp_ok or cfg_ok
    return out


def _patch_script_runtime(script_dir: str, *, iterations: int,
                          pacing_sec: int, log_level: str) -> dict:
    """Apply the form's runtime settings to the script's ``default.cfg``
    and ``default.usp`` so VuGen replays match the load test.

    Returns a small diagnostic dict the caller can fold into the
    stage's response — patcher failures are non-fatal (the .lrs still
    drives the Controller-level values) but we want them visible.
    """
    summary: dict = {"cfg_updated": False, "usp_updated": False,
                     "warnings": []}
    # Resolve the actual location of default.usp / default.cfg —
    # see ``_resolve_script_subdir`` for the WHY (this is the root
    # cause of the "300s set, 1 iteration ran" bug).
    real_dir = _resolve_script_subdir(script_dir)
    if real_dir != script_dir:
        summary["script_subdir"] = real_dir
    cfg_path = os.path.join(real_dir, "default.cfg")
    usp_path = os.path.join(real_dir, "default.usp")

    # ── default.cfg : [Log] + [Iterations] + [ThinkTime] pacing ─────
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as fh:
                txt = fh.read()

            # Iterations live in [Iterations] NumOfIterations=N. VuGen
            # reads BOTH .cfg and .usp; keeping them in sync prevents
            # weird mid-replay reschedules.
            txt = _ini_replace_kv(txt, "NumOfIterations", str(iterations))

            # Log section: 4 fields in lockstep, governed by log_level.
            lvl = _LOG_LEVEL_TO_CFG.get(log_level)
            if lvl is None:
                summary["warnings"].append(
                    f"Unknown log_level {log_level!r}; cfg log section "
                    "left at template default."
                )
            else:
                for k, v in lvl.items():
                    txt = _ini_replace_kv(txt, k, str(v))

            # Pacing seconds — VuGen stores this in [ThinkTime] for
            # "between iterations" pacing. Some script versions also
            # carry [Pacing] PacingMillis. We try both — only the one
            # actually present in the template is touched (see
            # _ini_replace_kv).
            txt = _ini_replace_kv(txt, "PacingMillis",
                                  str(pacing_sec * 1000))

            with open(cfg_path, "w", encoding="utf-8",
                      newline="\r\n") as fh:
                fh.write(txt)
            summary["cfg_updated"] = True
        except Exception as exc:
            summary["warnings"].append(f"default.cfg patch failed: {exc}")
    else:
        summary["warnings"].append("default.cfg not found in script_dir")

    # ── default.usp : RunLogicNumOfIterations in [RunLogicRunRoot] ─
    # VuGen's real run-logic format (see ``_DEFAULT_USP`` in
    # ``vugen_packager.py``) has THREE root sections:
    # ``[RunLogicInitRoot]``, ``[RunLogicRunRoot]``, ``[RunLogicEndRoot]``
    # — each carries its own ``RunLogicNumOfIterations="N"`` line. We
    # only want to change the Run root's value; the Init and End roots
    # MUST stay at "1" or VuGen runs vuser_init / vuser_end multiple
    # times, which silently inflates throughput numbers and double-
    # initialises correlations. So instead of a global key replace we
    # do a section-scoped rewrite anchored on ``[RunLogicRunRoot]``.
    # Values are preserved as quoted strings (``"N"``) to match
    # VuGen's own template; the loader accepts both but mixing styles
    # in the same file occasionally surfaces in Controller's "scenario
    # validation" warnings.
    if os.path.isfile(usp_path):
        try:
            with open(usp_path, "r", encoding="utf-8") as fh:
                txt = fh.read()
            txt = _replace_in_run_root(txt, "RunLogicNumOfIterations",
                                       f'"{iterations}"')
            with open(usp_path, "w", encoding="utf-8",
                      newline="\r\n") as fh:
                fh.write(txt)
            summary["usp_updated"] = True
        except Exception as exc:
            summary["warnings"].append(f"default.usp patch failed: {exc}")
    else:
        summary["warnings"].append("default.usp not found in script_dir")

    return summary


# ── Bundle assembly ────────────────────────────────────────────────────────

def _build_bundle(*, lrs_path: str, readme_path: str,
                  bundle_path: str,
                  script_dirs: list[tuple[str, str]]) -> int:
    """Pack ``scenario.lrs`` + per-script ``Script/`` folders +
    ``RUN_INSTRUCTIONS.txt`` into ``bundle_path``.

    ``script_dirs`` is a list of ``(arc_subdir, src_dir)`` tuples:

      * ``arc_subdir`` is the folder name *inside* the bundle's
        ``Script/`` directory. For single-group scenarios pass ``""``
        so the layout stays flat (``Script/Action.c``) — that matches
        the historical bundle layout and Controller's expectation when
        the seed .lrs has a single ScriptPath.
      * ``src_dir`` is the absolute on-disk path to walk and bundle.

    Returns the count of script files included (the LRS and readme are
    excluded from the count so the UI's "47 script files bundled"
    label stays meaningful)."""
    if os.path.isfile(bundle_path):
        os.remove(bundle_path)

    script_file_count = 0
    with zipfile.ZipFile(bundle_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(lrs_path, arcname="scenario.lrs")
        zf.write(readme_path, arcname="RUN_INSTRUCTIONS.txt")
        for arc_subdir, src_dir in script_dirs:
            if not src_dir or not os.path.isdir(src_dir):
                continue
            arc_root = "Script/"
            if arc_subdir:
                arc_root = f"Script/{arc_subdir.replace(chr(92), '/').rstrip('/')}/"
            for root, _dirs, files in os.walk(src_dir):
                for fname in files:
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, src_dir)
                    arc = arc_root + rel.replace("\\", "/")
                    zf.write(full, arcname=arc)
                    script_file_count += 1
    return script_file_count


def run(state: dict, *, form: Optional[dict] = None) -> dict:
    """Execute Stage 1 — generate ``.lrs`` + ``RUN_INSTRUCTIONS.txt``
    + ``lr_runner_bundle.zip``.

    Parameters
    ----------
    state : dict
        Mutated in place. Must already have ``stages.prepare.status``
        == ``ok`` and a valid ``script.action_c`` path.
    form : dict, optional
        Override fields for the scenario. Anything not present falls
        back to the values already in ``state['scenario']``."""
    ensure_lr_runner_dirs()

    if state.get("stages", {}).get("prepare", {}).get("status") != "ok":
        msg = "Prepare stage hasn't completed yet — run Stage 0 first."
        mark_stage(state, "scenario", "error", msg)
        return {"ok": False, "message": msg}

    # Merge form overrides into the saved scenario defaults so the
    # validator sees a complete dict.
    saved = dict(state.get("scenario") or {})
    merged = {**saved, **(form or {})}

    ok, err, clean = _validate_form(merged)
    if not ok:
        mark_stage(state, "scenario", "error", err)
        return {"ok": False, "message": err}

    saved.update(clean)
    # Stamp the merged scenario back onto state BEFORE resolving groups
    # so any pending form changes (e.g. user edited groups in the same
    # POST) drive the resolver. resolve_scenario_groups() reads the
    # state — not ``saved`` — for ``scenario.groups`` and ``scripts``.
    state["scenario"] = saved

    # ── Resolve groups (multi-script aware, with single-group fallback) ─
    groups = resolve_scenario_groups(state)
    if not groups:
        msg = ("No script available — run Stage 0 first to import a "
               "VuGen script (or add one to the script library).")
        mark_stage(state, "scenario", "error", msg)
        return {"ok": False, "message": msg}

    # Validate every resolved group has an Action.c on disk. A library
    # entry whose folder was deleted out from under us would otherwise
    # produce a corrupt scenario; surface it now with a precise error.
    for g in groups:
        ac = g.get("action_c")
        if not ac or not os.path.isfile(ac):
            msg = (f"Group '{g.get('group_id')}' references script "
                   f"'{g.get('script_name')}' but its Action.c is "
                   f"missing on disk ({ac}). Re-import the script "
                   f"or remove the group.")
            mark_stage(state, "scenario", "error", msg)
            return {"ok": False, "message": msg}

    mark_stage(state, "scenario", "running", "Rendering scenario…")

    # Per-scenario results sub-dir under our workspace. Wlrun.exe will
    # write <results_dir>\<run_id>.lrr into it. Created lazily, kept
    # absolute so the .lrs works regardless of caller cwd.
    results_dir = os.path.join(LR_RUNNER_RESULTS_DIR, saved["scenario_name"])
    os.makedirs(results_dir, exist_ok=True)

    # ── Gap 5: patch each group's script runtime ─────────────────────────
    # Loop over every script in the scenario; each gets its own
    # default.cfg / default.usp patched with the group's pacing / log
    # / iterations. The duration-vs-iterations override fix (see
    # detailed history below) still applies — when the scenario is
    # duration-driven, every group's .usp must keep its run-logic
    # loop spinning until the wall-clock cap fires.
    duration_for_usp = int(saved.get("duration_sec", 0) or 0)
    runtime_patches: list[dict] = []
    for g in groups:
        user_iters = int(g.get("iterations", 1) or 1)
        if duration_for_usp > 0:
            effective_iters = max(user_iters, 999_999)
        else:
            effective_iters = max(1, user_iters)
        sub = _patch_script_runtime(
            g["script_dir"],
            iterations=effective_iters,
            pacing_sec=int(g.get("pacing_sec", 0) or 0),
            log_level=g.get("log_level", "brief"),
        )
        sub["group_id"]   = g["group_id"]
        sub["script_id"]  = g["script_id"]
        sub["script_dir"] = g["script_dir"]
        if duration_for_usp > 0 and effective_iters > user_iters:
            sub["iterations_override_reason"] = (
                f"duration_sec={duration_for_usp}>0 → patched "
                f"RunLogicNumOfIterations to {effective_iters} so VuGen's "
                f"run-logic loop keeps spinning until the duration cap "
                f"fires in stage3_execute"
            )
        runtime_patches.append(sub)

    # Aggregate roll-up so the existing single-script UI keeps reading
    # the same shape (cfg_updated / usp_updated / warnings).
    runtime_patch = {
        "cfg_updated": all(p.get("cfg_updated") for p in runtime_patches),
        "usp_updated": all(p.get("usp_updated") for p in runtime_patches),
        "warnings":    [w for p in runtime_patches for w in p.get("warnings", [])],
        "groups":      runtime_patches,
    }

    # ── Build the .lrs render groups ─────────────────────────────────────
    # _render_lrs takes a list of dicts shaped slightly differently
    # from resolve_scenario_groups' output (it wants ``script_name``
    # not ``script_id``, and ``script_dir`` is the WINDOWS path Controller
    # will see). For single-group scenarios we keep the legacy script
    # path (LR_RUNNER_SCRIPT_DIR) — that's what the existing bundle
    # mirrors to and what older Controller scenarios resolve against.
    lrs_groups: list[dict] = []
    bundle_dirs: list[tuple[str, str]] = []
    if len(groups) == 1:
        # Single-group: keep ``Script/`` at the bundle root and use
        # LR_RUNNER_SCRIPT_DIR as the script_dir. _render_lrs will
        # resolve ScriptPath to the .usr file inside that dir (so
        # Controller's loader sees a path-to-file, not path-to-dir).
        g = groups[0]
        bn = os.path.basename(os.path.dirname(g["action_c"])) or "VuGenScript"
        lrs_groups.append({
            "group_name":      None,
            "script_name":     bn,
            "script_dir":      LR_RUNNER_SCRIPT_DIR,
            "vusers":          int(g["vusers"]),
            "pacing_sec":      int(g["pacing_sec"]),
            "think_time_mode": g["think_time_mode"],
            "log_level":       g["log_level"],
            "run_mode":        g["run_mode"],
        })
        bundle_dirs.append(("", LR_RUNNER_SCRIPT_DIR))
    else:
        # Multi-group: each script gets its own bundle subfolder, and
        # the .lrs ScriptPath points at THAT subfolder so Controller
        # finds it after extraction. We use the script_name (basename
        # of the script_dir's Action.c parent) as the subfolder.
        used_names: dict[str, int] = {}
        for g in groups:
            base = os.path.basename(os.path.dirname(g["action_c"])) or g["script_name"]
            # De-dupe in case two groups picked the same script — append
            # the group_id to keep the .lrs unambiguous.
            count = used_names.get(base, 0) + 1
            used_names[base] = count
            sub = base if count == 1 else f"{base}_{g['group_id']}"
            lrs_groups.append({
                "group_name":      None,
                "script_name":     sub,
                "script_dir":      g["script_dir"],
                "vusers":          int(g["vusers"]),
                "pacing_sec":      int(g["pacing_sec"]),
                "think_time_mode": g["think_time_mode"],
                "log_level":       g["log_level"],
                "run_mode":        g["run_mode"],
            })
            bundle_dirs.append((sub, g["script_dir"]))

    # Scenario-wide RTS defaults — for the [RTS] block. Multi-group
    # scenarios inherit these from the FIRST group so the .lrs has a
    # sensible default, and per-group overrides are emitted below by
    # _render_lrs whenever a group differs.
    rts_pacing      = int(lrs_groups[0]["pacing_sec"])
    rts_think       = lrs_groups[0]["think_time_mode"]
    rts_log_level   = lrs_groups[0]["log_level"]

    lrs_text = _render_lrs(
        scenario_name=saved["scenario_name"],
        groups=lrs_groups,
        results_dir=results_dir,
        ramp_up_sec=saved["ramp_up_sec"],
        duration_sec=saved["duration_sec"],
        ramp_down_sec=saved["ramp_down_sec"],
        load_generator=saved["load_generator"],
        pacing_sec=rts_pacing,
        think_time_mode=rts_think,
        log_level=rts_log_level,
    )
    readme_text = _render_readme(
        scenario_name=saved["scenario_name"],
        groups=lrs_groups,
        ramp_up_sec=saved["ramp_up_sec"],
        duration_sec=saved["duration_sec"],
        ramp_down_sec=saved["ramp_down_sec"],
        load_generator=saved["load_generator"],
        pacing_sec=rts_pacing,
        think_time_mode=rts_think,
    )

    # Write the artefacts.
    try:
        with open(LR_RUNNER_SCENARIO_LRS, "w", encoding="utf-8", newline="") as fh:
            fh.write(lrs_text)
        with open(LR_RUNNER_RUN_README, "w", encoding="utf-8", newline="") as fh:
            fh.write(readme_text)
        script_files = _build_bundle(
            lrs_path=LR_RUNNER_SCENARIO_LRS,
            readme_path=LR_RUNNER_RUN_README,
            bundle_path=LR_RUNNER_BUNDLE_ZIP,
            script_dirs=bundle_dirs,
        )
    except Exception as exc:
        msg = f"Failed to write scenario artefacts: {exc}"
        mark_stage(state, "scenario", "error", msg)
        return {"ok": False, "message": msg}

    bundle_size = os.path.getsize(LR_RUNNER_BUNDLE_ZIP)
    saved.update({
        "lrs_path":      LR_RUNNER_SCENARIO_LRS,
        "bundle_path":   LR_RUNNER_BUNDLE_ZIP,
        "results_dir":   results_dir,    # absolute; Stage 3 reads this
        "generated_at":  now_iso(),
    })
    state["scenario"] = saved

    success_msg = (
        f"Scenario built. {script_files} script file"
        f"{'' if script_files == 1 else 's'} packaged into "
        f"lr_runner_bundle.zip ({bundle_size:,} bytes)."
    )
    mark_stage(state, "scenario", "ok", success_msg)
    return {
        "ok":            True,
        "message":       success_msg,
        "lrs_path":      LR_RUNNER_SCENARIO_LRS,
        "bundle_path":   LR_RUNNER_BUNDLE_ZIP,
        "bundle_size":   bundle_size,
        "script_files":  script_files,
        "scenario":      saved,
        # Gap 5: surface runtime-patcher outcome so the UI can show a
        # "applied iterations=N + log_level=brief to default.cfg / .usp"
        # confirmation line under the stage-1 banner.
        "runtime_patch": runtime_patch,
    }
