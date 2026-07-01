"""Stage 2 — replay the script under ``mdrv.exe`` (1 vuser) and parse the
log for runtime errors.

What we do:

    1. Locate (or synthesise) the ``.usr`` file mdrv needs as input.
       Real VuGen exports always ship one; for scripts produced by our
       correlation tool we may need to write one from scratch.
    2. Pick a fresh log dir under ``workspace/replay_logs/<ts>/`` so
       repeated validation runs don't clobber each other.
    3. Invoke
            mdrv.exe -usr <usr> -out <log_dir>
                     -drv_log_file <log_dir>/drv.log
       blocking up to a configurable timeout (default 5 min).
    4. Walk the on-disk output for ``output.txt`` / ``mdrv.log`` /
       ``drv.log`` (LR's naming varies by version) and the stdout
       stream we captured; tally ``Error -NNNNN: ...`` lines and
       collect a structured list of findings.
    5. Mark Stage 2 ``ok`` iff exit_code == 0 AND zero error findings.
       Anything else is ``error`` with the first ~30 findings surfaced
       to the UI so the user can fix them without opening the log file.

What we deliberately DON'T do:

    * No SSE streaming — replay of a single vuser is short enough
      (seconds to a couple of minutes for normal scripts) that the UI
      can stay on a polling 'Running…' banner. SSE is on the wishlist
      for the Wlrun-driven Stage 3 where replays can run for hours.
    * No "auto-fix" of common errors. Surfacing the error code +
      offending request is more useful than guessing at corrections."""

from __future__ import annotations

import os
import re
import shutil
import time
from typing import Optional

from ..lr_proc import run_blocking
from ..shared import (
    LR_RUNNER_REPLAY_LOG_DIR,
    LR_RUNNER_SCRIPT_DIR,
    ensure_lr_runner_dirs,
    mark_stage,
    now_iso,
    resolve_scenario_groups,
)


# Hard wall-clock cap for mdrv.exe. A 1-vuser replay should never need
# more than 10 minutes; if it does the script is doing something we
# don't want to debug from a 'validate' button.
REPLAY_TIMEOUT_SEC = 600


# LR error / warning lines we know how to parse. mdrv's log format is
# stable across versions in the relevant bits:
#
#   "Action.c(NN): Error -27728: Step download timeout..."
#   "Action.c(NN): warning: ..."
#   "Error: missing extra include file: /something.h"
#
# We capture (severity, code, file, line, text). Anything that doesn't
# match falls through into the generic regexes at the bottom.
_RE_ERROR_WITH_CODE = re.compile(
    r"(?:Action(?:_\w+)?\.c|vuser_init\.c|vuser_end\.c)"
    r"\((?P<line>\d+)\):\s+"
    r"(?P<sev>Error|error)\s+-(?P<code>\d+):\s+(?P<text>.+)",
)
_RE_WARN = re.compile(
    r"(?:Action(?:_\w+)?\.c|vuser_init\.c|vuser_end\.c)"
    r"\((?P<line>\d+)\):\s+"
    r"(?P<sev>Warning|warning):\s+(?P<text>.+)",
)
_RE_GENERIC_ERROR = re.compile(
    r"^(?P<sev>Error|ERROR):\s+(?P<text>.+)$"
)
# Cap on findings we keep in state.json — the full log is always on disk
# at ``LR_RUNNER_REPLAY_LOG_DIR``; the structured cap keeps state.json
# small enough to render and round-trip quickly.
MAX_FINDINGS = 200


def _find_usr_file(script_dir: str = LR_RUNNER_SCRIPT_DIR) -> Optional[str]:
    """Return path to a ``.usr`` file under ``script_dir``.
    Walks the tree because VuGen's layout puts it at the top of the
    script folder but exports may add one or two parent levels.

    Multi-group support (Checkpoint B): ``script_dir`` defaults to the
    legacy single-script slot so existing single-script callers stay
    byte-compatible. The per-group validate loop passes each group's
    own ``script_dir`` so every group resolves its OWN .usr — no
    cross-talk between groups even when 10 scripts share the same
    workspace.
    """
    if not os.path.isdir(script_dir):
        return None
    for root, _dirs, files in os.walk(script_dir):
        for f in files:
            if f.lower().endswith(".usr"):
                return os.path.join(root, f)
    return None


def _synthesise_usr(action_c_path: str) -> str:
    """Materialise a COMPLETE, runnable VuGen scaffold next to
    ``action_c_path`` whenever the script bundle on disk is missing
    pieces. Returns the path to the ``.usr`` file mdrv.exe should load.

    Why this is more than just writing a .usr file
    ──────────────────────────────────────────────
    Earlier versions of this function emitted a single ``default.usr``
    declaring ``Type=QuickTest`` (the obsolete pre-12.x schema). On
    OpenText LoadRunner 2025.3 that triggers two cascading problems:

      1. **VuGen IDE marks ``Action`` as disabled / read-only.** The
         loader can't find a ``QuickTest`` protocol section in
         ``mdrv.dat`` so it shows the action icon grayed out — the user
         literally cannot replay or edit the script inside the IDE.
      2. **mdrv.exe runs the script without registering a web vuser.**
         No protocol means no ``lr_start_transaction`` book-keeping, so
         the run "completes" with zero transactions in the report. The
         user sees ``LR_report.html`` claim 0 errors AND 0 transactions
         — superficially "passing" while having actually executed
         nothing of value.

    The fix is to mirror what a real VuGen-recorded ``Web - HTTP/HTML``
    bundle looks like. That includes:

      * ``default.usr`` with ``Type=Multi``, ``ActiveTypes=QTWeb``,
        ``RunType=cci`` and BOTH a ``[RunLogicFiles]`` pointer to
        ``default.usp`` and an ``[Actions]`` section enumerating all
        three actions (``vuser_init`` / ``Action`` / ``vuser_end``).
      * ``default.usp`` declaring Init/Run/End groups so the runner
        actually invokes Action() once per iteration.
      * ``default.cfg`` so log level / iteration count don't fall back
        to mdrv's hidden defaults.
      * Stub ``vuser_init.c`` / ``vuser_end.c`` / ``globals.h`` so the
        cci compiler can resolve the actions referenced by the .usr.

    The whole scaffold is **idempotent** — every file is written only
    when it does not already exist, so legitimate VuGen recordings with
    a full bundle on disk are left untouched.

    The canonical templates live in ``tools/lr_recorder/vugen_packager``;
    importing them keeps the synthesised scaffold and the recorder
    output byte-for-byte equivalent so VuGen treats both as
    first-class scripts.
    """
    script_dir = os.path.dirname(action_c_path)
    usr_path = os.path.join(script_dir, "default.usr")
    if os.path.isfile(usr_path):
        # Repair-in-place: if a previous (broken) synthesis already left
        # a ``Type=QuickTest`` stub on disk we'd still hit the IDE+mdrv
        # cascade above. Detect that exact failure mode and overwrite,
        # but only when the user has not added [Actions] for both
        # vuser_init AND vuser_end (proxy: real recordings always have
        # both; the QuickTest stub only has Action=Action.c).
        try:
            with open(usr_path, "r", encoding="utf-8", errors="replace") as fh:
                existing = fh.read()
        except OSError:
            existing = ""
        looks_broken = (
            "Type=QuickTest" in existing
            and "vuser_init=vuser_init.c" not in existing
        )
        if not looks_broken:
            return usr_path
        # Falls through to overwrite the stub below.

    # Import the recorder's canonical templates lazily so this module
    # remains usable even if the recorder package is absent (e.g. a
    # standalone LR Runner deploy that never ships Playwright).
    try:
        from tools.lr_recorder.vugen_packager import (
            _render_usr, _DEFAULT_CFG, _DEFAULT_USP,
            _VUSER_INIT, _VUSER_END, _GLOBALS_H,
        )
    except Exception:
        # Last-resort fallback — still mdrv-compatible but minimal. We
        # avoid the obsolete ``Type=QuickTest`` keyword either way.
        usr_text = (
            "[General]\r\n"
            "Type=Multi\r\n"
            "DefaultCfg=default.cfg\r\n"
            "RunType=cci\r\n"
            "ActiveTypes=QTWeb\r\n"
            "GenerateTypes=QTWeb\r\n"
            "AdditionalTypes=QTWeb\r\n"
            "DevelopTool=Vugen\r\n"
            "MajorVersion=25\r\n"
            "MinorVersion=3\r\n"
            "ScriptLanguage=C\r\n"
            "Encoding=UTF-8\r\n"
            "ProtectedScript=0\r\n"
            "\r\n"
            "[Actions]\r\n"
            "vuser_init=vuser_init.c\r\n"
            "Action=Action.c\r\n"
            "vuser_end=vuser_end.c\r\n"
            "\r\n"
            "[RunLogicFiles]\r\n"
            "Default Profile=default.usp\r\n"
            "\r\n"
            "[CfgFiles]\r\n"
            "Default Profile=default.cfg\r\n"
            "\r\n"
            "[Interpreters]\r\n"
            "vuser_init=cci\r\n"
            "Action=cci\r\n"
            "vuser_end=cci\r\n"
        )
        with open(usr_path, "w", encoding="utf-8", newline="") as fh:
            fh.write(usr_text)
        return usr_path

    # Companion files — created only when they don't already exist so
    # any partial bundle the user dropped in keeps its own copies.
    companions = {
        "default.cfg":   _DEFAULT_CFG,
        "default.usp":   _DEFAULT_USP,
        "vuser_init.c":  _VUSER_INIT,
        "vuser_end.c":   _VUSER_END,
        "globals.h":     _GLOBALS_H,
    }
    for name, content in companions.items():
        path = os.path.join(script_dir, name)
        if os.path.isfile(path):
            continue
        try:
            # CRLF + UTF-8 matches what the recorder writes so VuGen's
            # "imported from foreign tool → read-only" heuristic does
            # not fire when the user opens this script in the IDE.
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(content.replace("\n", "\r\n")
                         if not content.endswith("\r\n") else content)
        except OSError:
            # Best-effort — if we can't write a companion file the worst
            # case is the existing degraded experience. We still try to
            # land the .usr below.
            pass

    with open(usr_path, "w", encoding="utf-8", newline="") as fh:
        fh.write(_render_usr().replace("\n", "\r\n"))

    # Belt-and-braces: if the script directory already had a .usp on
    # disk (user-supplied or from a stale recorder build) we left it
    # untouched in the loop above. Run the in-place repair pass so the
    # leaf-section fix applies to imported-from-elsewhere bundles too,
    # not just the templates we synthesise here. Idempotent on already-
    # canonical files.
    try:
        from tools.lr_recorder.vugen_packager import repair_default_usp_in_dir
        repair_default_usp_in_dir(script_dir)
    except Exception:
        pass
    return usr_path


def _scan_for_findings(text: str) -> list[dict]:
    """Walk ``text`` line by line and pull out structured error/warn
    rows. Each finding is a dict the UI can render directly. We dedupe
    on (file, line, code, sev, text) so a 30-iteration replay that
    fires the same error 30 times collapses to one row with count=30."""
    seen: dict[tuple, dict] = {}
    for raw in text.splitlines():
        line = raw.rstrip()
        match = _RE_ERROR_WITH_CODE.search(line)
        if match:
            key = ("err", match.group("line"), match.group("code"),
                   match.group("text")[:160])
            seen.setdefault(key, {
                "severity": "error",
                "code":     match.group("code"),
                "line":     int(match.group("line")),
                "text":     match.group("text").strip()[:300],
                "count":    0,
                "first_seen": line[:300],
            })["count"] += 1
            continue
        match = _RE_WARN.search(line)
        if match:
            key = ("warn", match.group("line"), "",
                   match.group("text")[:160])
            seen.setdefault(key, {
                "severity": "warning",
                "code":     "",
                "line":     int(match.group("line")),
                "text":     match.group("text").strip()[:300],
                "count":    0,
                "first_seen": line[:300],
            })["count"] += 1
            continue
        match = _RE_GENERIC_ERROR.match(line)
        if match:
            key = ("gen", "", "", match.group("text")[:160])
            seen.setdefault(key, {
                "severity": "error",
                "code":     "",
                "line":     0,
                "text":     match.group("text").strip()[:300],
                "count":    0,
                "first_seen": line[:300],
            })["count"] += 1
            continue
    findings = list(seen.values())
    # Sort errors first, then by count desc — the loudest problem is
    # almost always the one to fix first.
    findings.sort(key=lambda f: (0 if f["severity"] == "error" else 1,
                                 -f["count"]))
    return findings[:MAX_FINDINGS]


def _pick_log_text(log_path: str, stdout_capture: str) -> tuple[str, int]:
    """Return ``(text, line_count)`` to feed into the findings scanner.

    Most useful info is in the lr_proc-captured stdout (which is what
    mdrv prints during replay). But mdrv ALSO writes auxiliary files
    into the ``-out`` dir for some versions — we append those if they
    exist so we don't miss anything."""
    chunks = [stdout_capture]
    out_dir = os.path.dirname(log_path) if log_path else ""
    if out_dir and os.path.isdir(out_dir):
        for fname in ("output.txt", "mdrv.log", "drv.log", "vugen.log"):
            p = os.path.join(out_dir, fname)
            if os.path.isfile(p):
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        chunks.append(f.read())
                except Exception:
                    pass
    blob = "\n".join(chunks)
    return blob, blob.count("\n")


def _replay_one_group(*, mdrv: str, group_label: str,
                      script_dir: str, action_c: Optional[str],
                      replay_timeout: int) -> dict:
    """Replay ONE script under mdrv.exe and return its result dict.

    Extracted from the original :func:`run` body so the multi-group
    Checkpoint-B path can fan out across every scenario group.
    Single-group runs still call this once with the legacy script
    slot, producing byte-identical findings to the pre-refactor
    behaviour.

    Returns::

        {
            "ok":          bool,    # exit_code==0 AND no error findings
            "skipped":     bool,    # only true on missing inputs
            "message":     str,
            "log_path":    str,
            "exit_code":   int | None,
            "elapsed_sec": float,
            "timed_out":   bool,
            "error_count": int,
            "warn_count":  int,
            "findings":    [{...}, ...],
            "out_dir":     str,
            "iter_pin":    {ok, prev, prev_cfg, new},
        }

    The ``group_label`` argument is folded into log paths and any
    error message so a perf engineer reading the validate banner
    can tell which group failed without expanding the JSON.
    """
    # ── Pre-flight: does the script even exist on disk? ────────────────
    # When the user re-imports a script via Stage 0 in "replace" mode,
    # the previous library slot is wiped — but in some race conditions
    # (or when the validation block in state survives an upstream bug)
    # we end up calling mdrv.exe against a script_dir that no longer
    # exists. mdrv silently exits with code 1 and zero stdout, and the
    # user sees the unhelpful banner "replay surfaced 0 error(s). Exit
    # code 1." This pre-flight catches that case and surfaces the real
    # root cause: the script slot is missing, so re-run Prepare.
    if not script_dir or not os.path.isdir(script_dir):
        return {
            "ok": False, "skipped": True,
            "message": (f"Group {group_label}: script directory "
                        f"'{script_dir}' does not exist on disk. The "
                        f"library slot was probably deleted by a "
                        f"re-import — re-run Stage 0 (Prepare) with the "
                        f"current script and try again."),
            "log_path": "", "exit_code": None,
            "elapsed_sec": 0.0, "timed_out": False,
            "error_count": 0, "warn_count": 0, "findings": [],
            "out_dir": "", "iter_pin": {},
        }

    # ── Locate .usr + log dir ───────────────────────────────────────────
    usr_path = _find_usr_file(script_dir)
    if not usr_path:
        if not action_c or not os.path.isfile(action_c):
            return {
                "ok": False, "skipped": True,
                "message": (f"Group {group_label}: no .usr file under "
                            f"{script_dir} and no Action.c to build "
                            f"one from. Re-run Prepare with a complete "
                            f"script."),
                "log_path": "", "exit_code": None,
                "elapsed_sec": 0.0, "timed_out": False,
                "error_count": 0, "warn_count": 0, "findings": [],
                "out_dir": "", "iter_pin": {},
            }
        usr_path = _synthesise_usr(action_c)

    run_id = time.strftime(f"replay_%Y%m%d_%H%M%S_{group_label}",
                           time.gmtime())
    out_dir = os.path.join(LR_RUNNER_REPLAY_LOG_DIR, run_id)
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, "mdrv.stdout.log")

    # ── Force iterations=1 for the replay (BOTH .cfg and .usp) ──────────
    # mdrv consults .cfg's [Iterations] NumOfIterations first; the
    # .usp's RunLogicNumOfIterations is only honoured when the .cfg
    # value is absent. We pin BOTH and report the previous values
    # back so the finally block can restore them in lock-step.
    from .stage1_scenario import force_run_iterations
    iter_pin = force_run_iterations(script_dir, iterations=1)

    # ── Run mdrv.exe ────────────────────────────────────────────────────
    cmd = [mdrv,
           "-usr", usr_path,
           "-out", out_dir,
           "-drv_log_file", os.path.join(out_dir, "drv.log")]
    try:
        result = run_blocking(cmd, cwd=os.path.dirname(usr_path),
                              timeout_sec=replay_timeout,
                              log_path=log_path)
    finally:
        # Restore whatever Stage 1 had baked in so the next stage
        # (execute) sees the load-test iteration count, not our 1.
        prev = (iter_pin.get("prev_cfg")
                or iter_pin.get("prev"))
        if iter_pin.get("ok") and prev is not None and prev != "1":
            try:
                force_run_iterations(script_dir, iterations=int(prev))
            except (TypeError, ValueError):
                pass

    # ── Parse findings ─────────────────────────────────────────────────
    blob, trace_count = _pick_log_text(log_path, result.stdout)
    findings = _scan_for_findings(blob)
    error_count = sum(f["count"] for f in findings if f["severity"] == "error")
    warn_count  = sum(f["count"] for f in findings if f["severity"] == "warning")

    # ── Verdict ─────────────────────────────────────────────────────────
    if result.timed_out:
        msg = (f"Group {group_label}: mdrv.exe timed out after "
               f"{replay_timeout}s. Either the script is genuinely "
               f"slow (split into smaller transactions) or the target "
               f"endpoint is hanging. Full log: {log_path}")
        return {
            "ok": False, "skipped": False, "message": msg,
            "log_path": log_path,
            "exit_code": result.exit_code,
            "elapsed_sec": round(result.elapsed_sec, 1),
            "timed_out": True,
            "error_count": error_count, "warn_count": warn_count,
            "findings": findings, "out_dir": out_dir,
            "iter_pin": {"ok": iter_pin.get("ok"),
                         "prev": iter_pin.get("prev"),
                         "prev_cfg": iter_pin.get("prev_cfg"),
                         "new": iter_pin.get("new")},
        }

    if result.exit_code != 0 or error_count > 0:
        sample = ", ".join(f"-{f['code']}" for f in findings
                           if f["severity"] == "error" and f["code"])[:80]

        # ── Silent-failure diagnostic ───────────────────────────────────
        # The frustrating case: mdrv.exe returned a non-zero exit code
        # but produced ZERO stdout / drv.log content, so we have no
        # parseable error findings to surface. The user sees only "0
        # error(s). Exit code N." with no actionable hint. Walk the
        # known failure modes and append the best diagnostic we can
        # construct from on-disk state.
        diag_hints: list[str] = []
        if result.exit_code != 0 and error_count == 0:
            # Did the .usr point at a script that's now corrupt /
            # missing key files? mdrv refuses to start (exit 1, no
            # output) when the .usr references a script_dir that's
            # gone or when default.cfg is missing.
            if not os.path.isfile(usr_path):
                diag_hints.append(
                    f"the .usr file at '{usr_path}' is missing — the "
                    f"script slot may have been wiped between Stage 1 "
                    f"and Stage 2")
            else:
                if not action_c:
                    diag_hints.append(
                        "no Action.c was registered for this group; "
                        "re-run Prepare to re-import the script")
                elif not os.path.isfile(action_c):
                    diag_hints.append(
                        f"Action.c at '{action_c}' is missing on disk — "
                        f"re-run Prepare to re-import the script")
                cfg_path = os.path.join(script_dir, "default.cfg")
                usp_path = os.path.join(script_dir, "default.usp")
                if not os.path.isfile(cfg_path):
                    diag_hints.append(f"default.cfg missing in {script_dir}")
                if not os.path.isfile(usp_path):
                    diag_hints.append(f"default.usp missing in {script_dir}")

            # Was the log truly empty? If yes, the user has nothing
            # actionable in the file we point them at. Tell them so
            # they don't waste time opening it.
            try:
                blob_len = len((blob or "").strip())
            except Exception:
                blob_len = 0
            if blob_len == 0 and not diag_hints:
                diag_hints.append(
                    "mdrv produced no log output — common causes: "
                    "(a) wrong PATH (run on a machine with LoadRunner "
                    "fully installed), (b) missing 64-bit MSVC runtime, "
                    "(c) license server unreachable, (d) script_dir "
                    "permissions denied for the LR_HOST_USER")

        diag_suffix = ""
        if diag_hints:
            diag_suffix = " — " + "; ".join(diag_hints)

        msg = (f"Group {group_label}: replay surfaced {error_count} "
               f"error(s)"
               + (f" ({sample})" if sample else "")
               + (f", warnings: {warn_count}" if warn_count else "")
               + f". Exit code {result.exit_code}"
               + diag_suffix
               + f". Log: {log_path}")
        return {
            "ok": False, "skipped": False, "message": msg,
            "log_path": log_path,
            "exit_code": result.exit_code,
            "elapsed_sec": round(result.elapsed_sec, 1),
            "timed_out": False,
            "error_count": error_count, "warn_count": warn_count,
            "findings": findings, "out_dir": out_dir,
            "iter_pin": {"ok": iter_pin.get("ok"),
                         "prev": iter_pin.get("prev"),
                         "prev_cfg": iter_pin.get("prev_cfg"),
                         "new": iter_pin.get("new")},
        }

    msg = (f"Group {group_label}: replay clean. {warn_count} "
           f"warning(s), exit code {result.exit_code}, "
           f"{result.elapsed_sec:.1f}s elapsed. Log: {log_path}")
    return {
        "ok": True, "skipped": False, "message": msg,
        "log_path": log_path,
        "exit_code": result.exit_code,
        "elapsed_sec": round(result.elapsed_sec, 1),
        "timed_out": False,
        "error_count": error_count, "warn_count": warn_count,
        "findings": findings, "out_dir": out_dir,
        "iter_pin": {"ok": iter_pin.get("ok"),
                     "prev": iter_pin.get("prev"),
                     "prev_cfg": iter_pin.get("prev_cfg"),
                     "new": iter_pin.get("new")},
    }


def run(state: dict, *, force: bool = False,
        timeout_sec_override: int | None = None) -> dict:
    """Execute Stage 2 — replay each script under mdrv.exe and surface
    findings.

    Multi-group support (Checkpoint B)
    ----------------------------------
    When ``scenario.groups[]`` has 2+ entries, every group's script is
    replayed sequentially. Stage 2 is marked ``ok`` only if EVERY
    group's replay was clean (exit_code == 0 AND no error findings).
    Per-group findings live on ``state['validation']['groups'][i]``;
    the top-level ``state['validation']`` keeps the legacy shape
    (mirrors groups[0] for single-group runs) so consumers that only
    read the flat fields keep working byte-identically.

    ``timeout_sec_override`` lets the agent's validate retry path
    actually pass a *longer* mdrv timeout instead of just lying in
    the UI message. The default :data:`REPLAY_TIMEOUT_SEC` (600 s)
    is the cap PER GROUP; for a 10-group scenario the worst-case
    wall-clock is ``10 × replay_timeout`` (sequential — parallel
    replay is a follow-up).
    """
    ensure_lr_runner_dirs()
    # Resolve effective wall-clock cap: override wins, else default.
    # Negative / nonsense values fall back to the default so a
    # mis-typed integer doesn't make us wait until the heat death
    # of the universe (or, worse, return immediately).
    try:
        replay_timeout = int(timeout_sec_override) if timeout_sec_override else REPLAY_TIMEOUT_SEC
    except (TypeError, ValueError):
        replay_timeout = REPLAY_TIMEOUT_SEC
    if replay_timeout <= 0:
        replay_timeout = REPLAY_TIMEOUT_SEC

    if state.get("stages", {}).get("scenario", {}).get("status") != "ok":
        msg = "Build the scenario first (Stage 1)."
        mark_stage(state, "validate", "error", msg)
        return {"ok": False, "message": msg}

    lr = state.get("lr_install") or {}
    if not lr.get("detected"):
        msg = (
            "LoadRunner not detected on this machine — Stage 2 needs "
            "mdrv.exe to replay the script. Move to a Windows box with "
            "LR Controller installed (or set the LR_BIN env var to "
            "point at your custom install) and re-run Prepare."
        )
        mark_stage(state, "validate", "skipped", msg)
        return {"ok": False, "skipped": True, "message": msg}

    mdrv = lr.get("mdrv")
    if not mdrv or not os.path.isfile(mdrv):
        msg = (f"mdrv.exe not found at the detected location "
               f"({mdrv!r}). Re-run Prepare to refresh the LR install info.")
        mark_stage(state, "validate", "error", msg)
        return {"ok": False, "message": msg}

    # ── Resolve the list of groups to validate ──────────────────────────
    # ``resolve_scenario_groups`` returns a list of {id, name,
    # script_id, script_dir, action_c, vusers, ...} entries, one per
    # group declared in ``state.scenario.groups``. For legacy
    # single-script runs (no library / no groups[] yet) the helper
    # synthesises a single entry pointing at the legacy
    # ``LR_RUNNER_SCRIPT_DIR`` slot, so this loop runs exactly once
    # and the whole stage stays byte-compatible.
    try:
        scenario_groups = resolve_scenario_groups(state) or []
    except Exception as exc:
        msg = (f"Stage 2: could not enumerate scenario groups "
               f"({exc!r}). Re-run Prepare and the scenario builder.")
        mark_stage(state, "validate", "error", msg)
        return {"ok": False, "message": msg}

    if not scenario_groups:
        # Last-resort legacy fallback: a single synthetic group at the
        # classic single-script slot. We only hit this when the
        # resolver returned an empty list AND there's no scenario.groups
        # configured — which usually means the user is running the
        # tool against a state.json from before Checkpoint A landed.
        scenario_groups = [{
            "id":         "grp_legacy",
            "name":       "Group1",
            "script_id":  "legacy",
            "script_dir": LR_RUNNER_SCRIPT_DIR,
            "action_c":   state.get("script", {}).get("action_c"),
            "vusers":     int(state.get("scenario", {}).get("vusers", 1) or 1),
        }]

    mark_stage(state, "validate", "running",
               (f"Replaying {len(scenario_groups)} script"
                f"{'s' if len(scenario_groups) > 1 else ''} via "
                f"mdrv.exe (timeout {replay_timeout}s each)…"))

    # ── Replay each group sequentially ──────────────────────────────────
    # Sequential because:
    #   1. mdrv.exe is single-threaded inside its own process, but
    #      spawning N concurrent mdrv replays would compete for the
    #      same target endpoint and report misleading errors.
    #   2. The script_dir slot on disk is currently per-group, but
    #      stage1's bundle layout shares one ``Script/`` parent —
    #      parallel replays would collide on log-file names.
    # Parallel replay can land later if validate ever becomes the
    # bottleneck for big scenarios.
    group_results: list[dict] = []
    overall_ok = True
    skipped_all = True
    started_at = now_iso()

    for idx, grp in enumerate(scenario_groups):
        label = grp.get("name") or grp.get("id") or f"Group{idx + 1}"
        # Sanitise the label for use in filenames (replay log dirs).
        safe_label = re.sub(r"[^A-Za-z0-9._-]+", "_", label)[:32] or f"grp{idx}"
        try:
            res = _replay_one_group(
                mdrv=mdrv,
                group_label=safe_label,
                script_dir=grp.get("script_dir") or LR_RUNNER_SCRIPT_DIR,
                action_c=grp.get("action_c"),
                replay_timeout=replay_timeout,
            )
        except Exception as exc:
            res = {
                "ok": False, "skipped": False,
                "message": (f"Group {safe_label}: replay raised "
                            f"{exc!r}. See the worker logs for the "
                            f"full traceback."),
                "log_path": "", "exit_code": None,
                "elapsed_sec": 0.0, "timed_out": False,
                "error_count": 0, "warn_count": 0, "findings": [],
                "out_dir": "", "iter_pin": {},
            }
        # Annotate the per-group result with identity so the UI/report
        # can render "Group: <name> (<script>)" without re-resolving.
        res["group_id"]    = grp.get("id") or f"grp_{idx}"
        res["group_name"]  = grp.get("name") or label
        res["script_id"]   = grp.get("script_id")
        res["script_dir"]  = grp.get("script_dir")
        group_results.append(res)
        if not res.get("skipped"):
            skipped_all = False
        if not res.get("ok"):
            overall_ok = False

    # ── Aggregate per-group results into state["validation"] ────────────
    # The TOP-LEVEL fields (log_path, exit_code, error_count, etc.)
    # mirror groups[0] so legacy single-script consumers keep working
    # byte-identically. The new ``groups`` array is the source of
    # truth for multi-group runs.
    primary = group_results[0] if group_results else {}
    aggregate_error_count = sum(g.get("error_count", 0) for g in group_results)
    aggregate_warn_count  = sum(g.get("warn_count", 0) for g in group_results)
    aggregate_elapsed     = round(sum(g.get("elapsed_sec", 0.0)
                                      for g in group_results), 1)

    state["validation"] = {
        "run_at":      started_at,
        # Legacy flat fields — mirror group[0] so older code paths
        # that read state['validation']['log_path'] etc. keep working.
        "log_path":    primary.get("log_path", ""),
        "exit_code":   primary.get("exit_code"),
        "elapsed_sec": aggregate_elapsed,
        "timed_out":   any(g.get("timed_out") for g in group_results),
        "error_count": aggregate_error_count,
        "warn_count":  aggregate_warn_count,
        "findings":    primary.get("findings", []),
        "trace_count": 0,  # legacy field; per-group has its own log
        "out_dir":     primary.get("out_dir", ""),
        "iter_pin":    primary.get("iter_pin", {}),
        # NEW (Checkpoint B): per-group breakdown. Always present;
        # for single-group runs it has length 1 and just mirrors the
        # flat fields above. UI / smoke tests should prefer this.
        "groups":      group_results,
    }

    # ── Verdict ─────────────────────────────────────────────────────────
    if skipped_all:
        msg = ("Stage 2 skipped — no script was available to replay. "
               "Re-run Prepare with a complete script bundle.")
        mark_stage(state, "validate", "skipped", msg)
        return {"ok": False, "skipped": True, "message": msg,
                "groups": group_results}

    if not overall_ok:
        # First-failure summary — UI shows the rest in the per-group panel.
        first_fail = next((g for g in group_results if not g.get("ok")), None)
        n_fail = sum(1 for g in group_results if not g.get("ok"))
        if len(group_results) == 1:
            msg = first_fail.get("message", "Replay failed.") if first_fail else "Replay failed."
        else:
            head = first_fail.get("message", "Replay failed.") if first_fail else "Replay failed."
            msg = (f"{n_fail} of {len(group_results)} groups failed "
                   f"validation. First failure → {head}")
        mark_stage(state, "validate", "error", msg)
        return {"ok": False, "message": msg,
                "log_path":  primary.get("log_path", ""),
                "findings":  primary.get("findings", []),
                "exit_code": primary.get("exit_code"),
                "groups":    group_results}

    if len(group_results) == 1:
        msg = primary.get("message", "Replay clean.")
    else:
        msg = (f"All {len(group_results)} groups replayed clean. "
               f"Total elapsed {aggregate_elapsed:.1f}s, "
               f"{aggregate_warn_count} warning(s) across groups.")
    mark_stage(state, "validate", "ok", msg)
    return {"ok": True, "message": msg,
            "log_path":    primary.get("log_path", ""),
            "findings":    primary.get("findings", []),
            "exit_code":   primary.get("exit_code"),
            "elapsed_sec": aggregate_elapsed,
            "groups":      group_results}
