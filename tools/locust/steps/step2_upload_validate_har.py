"""
step2_upload_validate_har.py
Validate that the uploaded file is a well-formed HAR with at least one entry.
"""
import json
import os

from ..shared import ensure_step_dirs


def _validate_har(har_path: str, label: str) -> dict:
    if not os.path.exists(har_path):
        return {"ok": False, "error": f"{label} HAR file not found. Upload HAR first."}
    try:
        with open(har_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"{label} HAR is not valid JSON: {exc}"}

    if "log" not in data or "entries" not in data["log"]:
        return {"ok": False, "error": f"Invalid {label} HAR: missing log.entries."}

    entries = data["log"]["entries"]
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": f"Invalid {label} HAR: log.entries must be a non-empty list."}

    return {"ok": True, "entries": len(entries)}


def run(primary_har_path: str, mode: str = "partial", secondary_har_path: str = None) -> dict:
    ensure_step_dirs()

    primary = _validate_har(primary_har_path, "Primary")
    if not primary["ok"]:
        return primary

    details = {
        "mode": mode,
        "primary_entry_count": primary["entries"],
        "primary_har_path": primary_har_path,
    }

    if mode == "full":
        if not secondary_har_path:
            return {"ok": False, "error": "Full mode requires a secondary HAR upload."}
        secondary = _validate_har(secondary_har_path, "Secondary")
        if not secondary["ok"]:
            return secondary
        details["secondary_entry_count"] = secondary["entries"]
        details["secondary_har_path"]    = secondary_har_path

    return {
        "ok": True,
        "message": "HAR validation completed successfully.",
        "details": details,
    }
