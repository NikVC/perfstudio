"""Stage 0 — Validate inputs.

Cheap, deterministic sanity check on what the user uploaded:

  • ``Action.c`` exists, decodes as text, contains ``Action(`` or ``vuser_init``,
    and at least one ``web_*`` call.
  • ``snapshots/`` directory exists and holds at least one ``t<N>.inf``
    manifest (VuGen's per-request recording format).
  • Each manifest parses as INI and references at least one of the
    granular ``*_RequestHeader.txt`` / ``*_ResponseHeader.txt`` files.
    We do NOT crack open the request/response files yet — that's stage 1.

Failure here blocks every later stage. The function always returns a dict in
the same shape the server uses for Locust steps so the UI can render the
same banner / log panel for either pipeline.

The function NEVER mutates state.json — the caller does that based on the
returned ``ok`` flag.
"""

from __future__ import annotations

import configparser
import os
import re

from ..shared import (
    ACTION_FILE,
    SNAPSHOTS_DIR,
    ensure_lr_dirs,
    snapshots_were_skipped,
)

# Heuristics — broad enough to accept any real recording, narrow enough to
# catch "user uploaded the wrong file" cases (e.g. a .txt of notes).
_RE_ACTION_BLOCK   = re.compile(r"\b(Action\s*\(|vuser_init\s*\(|vuser_end\s*\()")
_RE_WEB_CALL       = re.compile(
    r"\bweb_(url|custom_request|submit_data|reg_save_param|reg_save_param_json|reg_save_param_ex)\s*\("
)
_INF_NAME_RE       = re.compile(r"^t(\d+)\.inf$", re.IGNORECASE)
# Manifestless fallback: some VuGen builds emit only the granular files
# without the ``.inf`` manifest. We accept that and synthesize the
# manifest from filename pattern in stage 1.
_REQHDR_NAME_RE    = re.compile(r"^t(\d+)_RequestHeader\.txt$", re.IGNORECASE)


def _scan_action_c() -> dict:
    """Read ``Action.c`` and run heuristic checks. Returns a dict with ``ok``
    plus stat counts; on failure it returns ``ok=False`` and an ``error``."""
    if not os.path.exists(ACTION_FILE):
        return {
            "ok": False,
            "error": "Action.c is missing. Upload it on the inputs card first.",
        }

    try:
        with open(ACTION_FILE, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception as exc:
        return {"ok": False, "error": f"Could not read Action.c: {exc}"}

    size_bytes = len(text.encode("utf-8", errors="replace"))
    line_count = text.count("\n") + (0 if text.endswith("\n") else 1)

    if not text.strip():
        return {"ok": False, "error": "Action.c is empty."}

    has_block = bool(_RE_ACTION_BLOCK.search(text))
    web_calls = len(_RE_WEB_CALL.findall(text))

    warnings: list[str] = []
    if not has_block:
        warnings.append(
            "No Action() / vuser_init() / vuser_end() block found — "
            "this may not be a recorded VuGen script."
        )
    if web_calls == 0:
        return {
            "ok": False,
            "error": (
                "Action.c has no web_url / web_custom_request / web_submit_data "
                "calls. The pipeline has nothing to correlate."
            ),
        }

    return {
        "ok":           True,
        "size_bytes":   size_bytes,
        "line_count":   line_count,
        "web_calls":    web_calls,
        "has_block":    has_block,
        "warnings":     warnings,
    }


def _scan_snapshots() -> dict:
    """Walk ``SNAPSHOTS_DIR`` and tally the VuGen per-request files.

    Validation rules for the new layout:
      • At least one ``t<N>.inf`` manifest must exist.
      • Each manifest must parse as INI.
      • Each manifest must reference at least one of:
          - RequestHeaderFile (the script knows there was a request)
          - ResponseHeaderFile (the script knows there was a response)
          - FileName1         (the script knows where the body lives)
    We deliberately do NOT open the referenced data files yet — that's
    stage 1's job. We only confirm the manifests are well-formed so the
    user gets a fast "you uploaded the wrong zip" signal.

    Skip path: if the user clicked "Skip — no recording yet" on the
    inputs card, ``snapshots_were_skipped()`` is True and we return ok
    with a single explanatory warning. Downstream stages know to short-
    circuit on the same sentinel."""
    if snapshots_were_skipped():
        return {
            "ok":            True,
            "skipped":       True,
            "total_inf":     0,
            "parseable":     0,
            "unparseable":   0,
            "no_refs":       0,
            "other_files":   0,
            "legacy_xml":    0,
            "scanned":       0,
            "warnings": [
                "Recording upload was skipped. The pipeline will run, but "
                "Stage 3 will produce zero correlation candidates and zero "
                "header suggestions — there's nothing to compare Action.c "
                "against. Upload a VuGen data zip anytime to enable correlations."
            ],
        }

    if not os.path.isdir(SNAPSHOTS_DIR):
        return {
            "ok": False,
            "error": "snapshots/ directory is missing. Re-upload the VuGen data folder zip.",
        }

    inf_files: list[str] = []
    # Track ``t<N>`` ids that have a manifest in their own directory so
    # we can correctly count "orphan" RequestHeader files (transactions
    # whose VuGen build didn't emit a ``.inf`` at all).
    manifest_ids_by_dir: dict[str, set[str]] = {}
    reqhdr_ids_by_dir:   dict[str, set[str]] = {}
    other_files = 0
    legacy_xml_count = 0
    for dirpath, _dirs, files in os.walk(SNAPSHOTS_DIR):
        for fn in files:
            m_inf = _INF_NAME_RE.match(fn)
            m_hdr = _REQHDR_NAME_RE.match(fn)
            if m_inf:
                inf_files.append(os.path.join(dirpath, fn))
                manifest_ids_by_dir.setdefault(dirpath, set()).add(m_inf.group(1))
            elif m_hdr:
                reqhdr_ids_by_dir.setdefault(dirpath, set()).add(m_hdr.group(1))
            elif fn.lower().startswith("snapshot_") and fn.lower().endswith(".xml"):
                # Legacy snapshot XMLs may still be present but we don't
                # use them any more. Counted only so the warning message
                # can tell the user we're ignoring them.
                legacy_xml_count += 1
            else:
                other_files += 1

    # Orphans = RequestHeader IDs with no matching .inf in the same dir.
    orphan_count = 0
    for d, ids in reqhdr_ids_by_dir.items():
        manifest_ids = manifest_ids_by_dir.get(d, set())
        orphan_count += len(ids - manifest_ids)

    if not inf_files and orphan_count == 0:
        return {
            "ok": False,
            "error": (
                "No VuGen transactions found inside the uploaded zip. "
                "Expected either ``t<N>.inf`` manifests OR the granular "
                "``t<N>_RequestHeader.txt`` / ``t<N>_ResponseHeader.txt`` "
                "files. Re-zip the recording's ``data/`` folder so those "
                "files are at the top of the archive."
            ),
        }

    parseable = 0
    unparseable: list[str] = []
    no_refs: list[str] = []
    # Cap diagnostics so a 10k-request recording doesn't generate a
    # multi-megabyte error payload on a typo.
    SCAN_LIMIT = 400
    for path in inf_files[:SCAN_LIMIT]:
        cfg = configparser.ConfigParser(interpolation=None, strict=False)
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                cfg.read_file(f)
        except (OSError, configparser.Error) as exc:
            unparseable.append(f"{os.path.basename(path)}: {exc}")
            continue
        # Find the first non-ProtocolInfo section and check that it
        # references at least one of the granular files. (Manifest only
        # files with no payload pointers are useless to us.)
        section = next(
            (s for s in cfg.sections() if s.lower() != "protocolinfo"),
            None,
        )
        if section is None:
            unparseable.append(f"{os.path.basename(path)}: no transaction section")
            continue
        keys = {k.lower() for k in cfg[section]}
        if not (keys & {"requestheaderfile", "responseheaderfile", "filename1"}):
            no_refs.append(os.path.basename(path))
            continue
        parseable += 1

    warnings: list[str] = []
    if legacy_xml_count:
        warnings.append(
            f"{legacy_xml_count} legacy snapshot_*.xml file(s) found and will be ignored "
            "— the pipeline reads the granular .inf + .txt + .json files now."
        )
    if other_files:
        # Other files inside data/ (action.c, globals.h, logs, .ini, etc.)
        # are expected — keep this informational.
        warnings.append(
            f"{other_files} non-recording file(s) inside the zip will be ignored "
            "(action.c, recording logs, settings, etc.)."
        )
    if unparseable:
        sample = "; ".join(unparseable[:3])
        if len(unparseable) > 3:
            sample += f"; ...and {len(unparseable) - 3} more"
        warnings.append(f"{len(unparseable)} manifest(s) could not be parsed: {sample}")
    if no_refs:
        sample = ", ".join(no_refs[:3])
        if len(no_refs) > 3:
            sample += f", …and {len(no_refs) - 3} more"
        warnings.append(
            f"{len(no_refs)} manifest(s) had no request/response/body references: {sample}"
        )
    if orphan_count:
        warnings.append(
            f"{orphan_count} transaction(s) have no ``t<N>.inf`` manifest — "
            "stage 1 will synthesize the manifest from filename pattern "
            "(``t<N>_RequestHeader.txt`` + ``t<N>_ResponseHeader.txt`` + "
            "``t<N>.<ext>`` body). This is normal for some VuGen builds."
        )

    return {
        "ok":            True,
        "total_inf":     len(inf_files),
        "orphan_count":  orphan_count,
        "transaction_count": len(inf_files) + orphan_count,
        "manifestless":  len(inf_files) == 0 and orphan_count > 0,
        "parseable":     parseable,
        "unparseable":   len(unparseable),
        "no_refs":       len(no_refs),
        "other_files":   other_files,
        "legacy_xml":    legacy_xml_count,
        "warnings":      warnings,
        "scanned":       min(len(inf_files), SCAN_LIMIT),
    }


def run() -> dict:
    """Run validation. Returns a uniform result dict::

        {
          "ok": True,
          "message": "Validation passed — 1,243 lines, 47 snapshots ready.",
          "details": {
            "action":    { ...counts... },
            "snapshots": { ...counts... },
            "warnings":  [...],
            "logs":      ["VALIDATE: ..."],
          }
        }
    """
    ensure_lr_dirs()
    logs: list[str] = []
    warnings: list[str] = []

    action_info = _scan_action_c()
    logs.append(f"VALIDATE: Action.c → {'OK' if action_info.get('ok') else 'FAIL'}")
    if not action_info.get("ok"):
        return {
            "ok":      False,
            "error":   action_info.get("error", "Action.c validation failed."),
            "details": {"logs": logs, "action": action_info},
        }
    warnings.extend(action_info.get("warnings", []))

    snap_info = _scan_snapshots()
    logs.append(f"VALIDATE: snapshots/ → {'OK' if snap_info.get('ok') else 'FAIL'}")
    if not snap_info.get("ok"):
        return {
            "ok":      False,
            "error":   snap_info.get("error", "Snapshots validation failed."),
            "details": {"logs": logs, "action": action_info, "snapshots": snap_info},
        }
    warnings.extend(snap_info.get("warnings", []))

    if snap_info.get("skipped"):
        msg = (
            f"Validation passed — Action.c has {action_info['line_count']:,} line(s) "
            f"and {action_info['web_calls']:,} web_* call(s). Recording was skipped: "
            f"the pipeline will run with zero correlation candidates."
        )
    else:
        txn_total = snap_info.get("transaction_count", snap_info.get("total_inf", 0))
        orphans   = snap_info.get("orphan_count", 0)
        if snap_info.get("manifestless"):
            txn_descr = (
                f"{txn_total:,} VuGen transaction(s) ready "
                f"(no ``.inf`` manifests — synthesizing from filename pattern)"
            )
        elif orphans:
            txn_descr = (
                f"{snap_info['total_inf']:,} manifest(s) + {orphans:,} manifestless "
                f"transaction(s) ready ({txn_total:,} total)"
            )
        else:
            txn_descr = f"{snap_info['total_inf']:,} VuGen recording manifest(s) ready"
        msg = (
            f"Validation passed — Action.c has {action_info['line_count']:,} line(s) "
            f"and {action_info['web_calls']:,} web_* call(s); {txn_descr}."
        )
    logs.append("VALIDATE: " + msg)

    return {
        "ok":      True,
        "message": msg,
        "details": {
            "action":    action_info,
            "snapshots": snap_info,
            "warnings":  warnings,
            "logs":      logs,
        },
    }
