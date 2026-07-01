"""Smoke test: snapshot-coverage audit + HTML body retention.

Background — user report 2026-06-19
-----------------------------------
"I see snapshots are missing in data due to which we are unable to
view recording snapshot in the script. it will be very hard to
compare the request and response during reply and every time it's
TDS task to user to run manual flow and compare the difference."

Two root causes addressed by this test suite:

1. **Body files dropped at upload time** — ``_classify_zip_entry``
   in ``handlers.py`` was rejecting ``t<N>_*.html`` and
   ``t<N>_*.htm`` files as ``page_asset``, silently pruning them
   from ``snapshots/`` before Stage 5 could copy them into the
   exported script's ``data/`` folder. VuGen's
   ``Snapshot → Recording`` panel needs those bodies; without
   them the panel renders empty path / start-time / response-time
   for the affected steps.

2. **No coverage feedback in the UI** — even when the user noticed
   the empty Recording panel they had no way to know WHICH steps
   were affected without painstakingly diffing ``Action.c``
   ``Snapshot=t<N>.inf`` references against the ``data/`` directory
   listing. Stage 5 now emits a ``snapshot_coverage`` block in the
   manifest and a banner in the result panel.

This file pins the regression so we don't reintroduce it.
"""
from __future__ import annotations

import os
import sys
import tempfile

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from tools.loadrunner.handlers import (  # noqa: E402
    _classify_zip_entry,
    _KEEPABLE_BODY_EXTS,
)
from tools.loadrunner.steps.stage5_apply import (  # noqa: E402
    _check_snapshot_coverage,
)


def _assert(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"[ok  ] {label}")


# ── Body-extension whitelist tests ──────────────────────────────────


def t_html_body_extension_now_keepable() -> None:
    _assert("html" in _KEEPABLE_BODY_EXTS,
            "html ext is in _KEEPABLE_BODY_EXTS")
    _assert("htm" in _KEEPABLE_BODY_EXTS,
            "htm ext is in _KEEPABLE_BODY_EXTS")


def t_html_body_files_kept_at_upload() -> None:
    """``t12_login.html`` is a transaction's recorded HTML body —
    keep it (was previously dropped as page_asset)."""
    keep, category = _classify_zip_entry("data/t12_login.html")
    _assert(keep, f"t12_login.html kept (category={category})")
    _assert(category == "response_body",
            f"t12_login.html classified as response_body, got {category}")


def t_htm_body_files_kept_at_upload() -> None:
    keep, category = _classify_zip_entry("data/t007_landing.htm")
    _assert(keep, f"t007_landing.htm kept (category={category})")
    _assert(category == "response_body",
            f"t007_landing.htm classified as response_body, got {category}")


def t_random_html_still_dropped() -> None:
    """``screenshot.html`` (no ``t<N>_`` prefix) is NOT a transaction
    body — must still be dropped as page_asset."""
    keep, category = _classify_zip_entry("misc/screenshot.html")
    _assert(not keep,
            f"screenshot.html dropped (category={category})")
    _assert(category == "page_asset",
            f"screenshot.html classified as page_asset, got {category}")


def t_inf_manifest_kept() -> None:
    keep, category = _classify_zip_entry("data/t12.inf")
    _assert(keep and category == "manifest",
            f"t12.inf kept as manifest, got keep={keep} category={category}")


def t_request_header_kept() -> None:
    keep, category = _classify_zip_entry("data/t12_RequestHeader.txt")
    _assert(keep and category == "request_header",
            f"t12_RequestHeader.txt kept, got keep={keep} category={category}")


def t_response_header_kept() -> None:
    keep, category = _classify_zip_entry("data/t12_ResponseHeader.txt")
    _assert(keep and category == "response_header",
            f"t12_ResponseHeader.txt kept, got keep={keep} category={category}")


# ── Snapshot-coverage audit tests ──────────────────────────────────


def _setup_script_dir(file_names: list[str]) -> str:
    """Create a temp ``script_dir/data/`` populated with ``file_names``
    so :func:`_check_snapshot_coverage` has a real filesystem layout
    to inspect."""
    tmp = tempfile.mkdtemp(prefix="lr_smoke_")
    data_dir = os.path.join(tmp, "data")
    os.makedirs(data_dir, exist_ok=True)
    for name in file_names:
        with open(os.path.join(data_dir, name), "w", encoding="utf-8") as f:
            f.write("smoke")
    return tmp


def t_full_coverage_healthy() -> None:
    script_dir = _setup_script_dir([
        "t1.inf", "t1_RequestHeader.txt", "t1_ResponseHeader.txt", "t1_response.json",
        "t2.inf", "t2_RequestHeader.txt", "t2_response.html",
    ])
    action_c = """
    web_url("home", "URL=...", LAST,
        "Snapshot=t1.inf", LAST);
    web_url("login", "URL=...", LAST,
        "Snapshot=t2.inf", LAST);
    """
    cov = _check_snapshot_coverage(script_dir, action_c)
    _assert(cov["healthy"] is True,
            f"healthy=True with both snapshots present, got {cov}")
    _assert(cov["ids_referenced"] == 2,
            f"2 ids referenced, got {cov['ids_referenced']}")
    _assert(cov["ids_with_inf"] == 2,
            f"2 ids have .inf, got {cov['ids_with_inf']}")
    _assert(cov["ids_with_body"] == 2,
            f"2 ids have body companion, got {cov['ids_with_body']}")
    _assert(not cov["missing_inf"],
            f"no missing_inf, got {cov['missing_inf']}")
    _assert(not cov["missing_body"],
            f"no missing_body, got {cov['missing_body']}")


def t_missing_inf_flagged() -> None:
    script_dir = _setup_script_dir([
        "t1.inf", "t1_RequestHeader.txt", "t1_response.json",
        # t2 entirely absent — not even the .inf
    ])
    action_c = (
        'web_url("home", "Snapshot=t1.inf", LAST);\n'
        'web_url("login", "Snapshot=t2.inf", LAST);\n'
    )
    cov = _check_snapshot_coverage(script_dir, action_c)
    _assert(cov["healthy"] is False,
            "healthy=False when an .inf is missing")
    _assert("t2" in cov["missing_inf"],
            f"t2 in missing_inf, got {cov['missing_inf']}")
    _assert(cov["ids_with_inf"] == 1,
            f"1 id has .inf, got {cov['ids_with_inf']}")


def t_missing_body_flagged() -> None:
    """``.inf`` exists but no body / header companion files — VuGen
    will show Path/Time row but the body pane will be empty."""
    script_dir = _setup_script_dir([
        "t1.inf",   # only the manifest, no companions
    ])
    action_c = 'web_url("home", "Snapshot=t1.inf", LAST);\n'
    cov = _check_snapshot_coverage(script_dir, action_c)
    _assert(cov["healthy"] is False,
            "healthy=False when body is missing")
    _assert("t1" in cov["missing_body"],
            f"t1 in missing_body, got {cov['missing_body']}")
    _assert(cov["ids_with_inf"] == 1, "ids_with_inf still tallies the .inf")
    _assert(cov["ids_with_body"] == 0, "ids_with_body=0 (no companion)")


def t_no_data_dir() -> None:
    """``data/`` doesn't exist (snapshots fully skipped) — every
    referenced id lands in missing_inf."""
    tmp = tempfile.mkdtemp(prefix="lr_smoke_")
    action_c = (
        'web_url("home", "Snapshot=t1.inf", LAST);\n'
        'web_url("login", "Snapshot=t2.inf", LAST);\n'
    )
    cov = _check_snapshot_coverage(tmp, action_c)
    _assert(cov["healthy"] is False,
            "healthy=False when data/ is absent")
    _assert(set(cov["missing_inf"]) == {"t1", "t2"},
            f"both ids in missing_inf, got {cov['missing_inf']}")
    _assert(cov["ids_with_inf"] == 0, "no ids resolved when data/ absent")


def t_no_snapshot_refs_healthy() -> None:
    """Action.c with NO Snapshot=...inf references — coverage
    audit treats this as healthy (nothing to check)."""
    script_dir = _setup_script_dir([])
    action_c = 'web_url("home", "URL=...", LAST);\n'
    cov = _check_snapshot_coverage(script_dir, action_c)
    _assert(cov["healthy"] is True,
            "healthy=True when there are no snapshot references")
    _assert(cov["ids_referenced"] == 0,
            f"0 ids referenced, got {cov['ids_referenced']}")


def t_html_body_completes_coverage() -> None:
    """The user's actual scenario: a transaction whose response is
    HTML. With the new keep-list including .html, the coverage
    audit recognises t2 as fully covered."""
    script_dir = _setup_script_dir([
        "t1.inf", "t1_response.json",
        "t2.inf", "t2_login.html",  # HTML body — was dropped before fix
    ])
    action_c = (
        'web_url("api_call", "Snapshot=t1.inf", LAST);\n'
        'web_url("login_page", "Snapshot=t2.inf", LAST);\n'
    )
    cov = _check_snapshot_coverage(script_dir, action_c)
    _assert(cov["healthy"] is True,
            f"healthy=True when HTML body is preserved, got {cov}")
    _assert("t2" not in cov["missing_body"],
            f"t2 NOT in missing_body once .html is kept, got {cov}")


def main() -> int:
    print("=" * 70)
    print("Snapshot coverage + HTML body keep-list smoke tests")
    print("=" * 70)
    tests = [
        t_html_body_extension_now_keepable,
        t_html_body_files_kept_at_upload,
        t_htm_body_files_kept_at_upload,
        t_random_html_still_dropped,
        t_inf_manifest_kept,
        t_request_header_kept,
        t_response_header_kept,
        t_full_coverage_healthy,
        t_missing_inf_flagged,
        t_missing_body_flagged,
        t_no_data_dir,
        t_no_snapshot_refs_healthy,
        t_html_body_completes_coverage,
    ]
    failed = 0
    for t in tests:
        try:
            t()
        except AssertionError as e:
            failed += 1
            print(f"[FAIL] {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"[ERR ] {t.__name__}: {type(e).__name__}: {e}")
    print("=" * 70)
    print(f"{len(tests) - failed} passed, {failed} failed (of {len(tests)})")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
