"""One-shot migration: move every ``_smoke_*.py`` file at the project
root into the new ``smoke_tests/`` folder, rewriting each script's
``HERE`` constant so it keeps pointing at the project root (which is
how 90 % of the smokes use it — to locate ``tools/<x>/static/<y>.html``
or to set ``sys.path`` for ``import tools.lr_runner.shared``).

Why the rewrite is the only change we need
------------------------------------------
Every smoke at the top level today opens with::

    HERE = Path(__file__).resolve().parent
    sys.path.insert(0, str(HERE))

After the move the file lives at ``smoke_tests/_smoke_x.py``, so
``Path(__file__).resolve().parent`` becomes ``…/smoke_tests`` —
breaking every ``HERE / "tools" / ...`` lookup AND the sys.path
prepend. Bumping the resolution to ``.parent.parent`` (i.e. the
GRANDPARENT of the file) restores the original meaning, with NO
other change to the file body. That's the migration in one line.

Idempotency
-----------
If ``HERE`` has already been rewritten (the file is already in
``smoke_tests/``) we skip it. Re-running the script is therefore
safe — it will report every file as "already migrated".

Usage
-----
    python _migrate_smoke_tests.py                # dry run, prints plan
    python _migrate_smoke_tests.py --apply        # actually move + rewrite
    python _migrate_smoke_tests.py --apply --keep # rewrite + copy (don't delete original)

The --keep flag is the safety net for paranoid first runs: it leaves
the original file in place so a quick ``git status`` shows you both
the new and old copies and you can diff them by eye before deleting.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path


HERE_FILE  = Path(__file__).resolve()
PROJECT    = HERE_FILE.parent
SMOKE_DIR  = PROJECT / "smoke_tests"


# ── Patterns we know how to rewrite ─────────────────────────────────────
#
# Two flavours appear across the suite. We pin them with anchored
# regexes so we never silently mis-edit a similar-looking line in the
# middle of a function body.
#
# Form A (Path-based, used by ~58 of the 63 smokes):
#     HERE = Path(__file__).resolve().parent
#
# Form B (os.path-based, used by tier5_misc):
#     HERE = os.path.dirname(os.path.abspath(__file__))
#
# Each pattern is a (compiled regex, replacement) pair. We require
# that exactly one match exists per file so a misformatted variant
# (e.g. someone declared HERE twice) fails loudly instead of
# silently rewriting only the first occurrence.

_REWRITES = [
    (re.compile(r"^(\s*HERE\s*=\s*)Path\(__file__\)\.resolve\(\)\.parent(\s*)$",
                re.MULTILINE),
     r"\1Path(__file__).resolve().parent.parent\2"),
    (re.compile(r"^(\s*HERE\s*=\s*)"
                r"os\.path\.dirname\(os\.path\.abspath\(__file__\)\)(\s*)$",
                re.MULTILINE),
     r"\1os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\2"),
    # Form C — inline ``sys.path.insert(0, str(Path(__file__).parent))``,
    # no separate HERE binding. Used by the three "literal" / filelock
    # smokes that don't otherwise reference HERE. We just push the
    # parent up one level so the inserted path remains the project
    # root after the file is moved.
    (re.compile(r"^(\s*sys\.path\.insert\(0,\s*str\(Path\(__file__\)\.parent)"
                r"(\)\)\s*)$",
                re.MULTILINE),
     r"\1.parent\2"),
]

# Marker we drop in once the rewrite happens — the migration script
# uses it to skip already-migrated files. Living as a banner comment
# also tells future readers why HERE is doubly-parented; without it
# someone refactoring later might "simplify" .parent.parent back to
# .parent and silently break every smoke.
_MIGRATION_BANNER = (
    "# NOTE: this file lives under smoke_tests/, but HERE deliberately\n"
    "# resolves to the PROJECT ROOT (one extra .parent) so every existing\n"
    "# `HERE / \"tools/...\"` lookup keeps pointing at the same place it\n"
    "# did when the smoke lived at the project root. Touch with care.\n"
)
_MIGRATION_MARKER = "# NOTE: this file lives under smoke_tests/"


def _find_smokes(root: Path) -> list[Path]:
    """Smokes live at ``root/_smoke_*.py``. We deliberately ignore any
    that already migrated into ``smoke_tests/`` so re-running is a
    no-op."""
    return sorted(p for p in root.glob("_smoke_*.py")
                  if p.is_file() and p.parent == root
                  and p.name != HERE_FILE.name)


def _rewrite_text(text: str, *, label: str) -> tuple[str, str]:
    """Apply our two known HERE rewrites. Returns (new_text, status)
    where status is one of:

      "rewritten"       — exactly one match was applied; file changed.
      "already-migrated" — banner already present; nothing to do.
      "no-match"        — no HERE assignment matched our patterns. The
                          caller should report this as a soft failure
                          and keep the file at the project root.
    """
    if _MIGRATION_MARKER in text:
        return text, "already-migrated"

    total_subs = 0
    new_text = text
    for pat, repl in _REWRITES:
        new_text, n = pat.subn(repl, new_text, count=1)
        total_subs += n

    if total_subs == 0:
        return text, "no-match"
    if total_subs > 1:
        # We only ever expect to rewrite ONE HERE assignment per file.
        # Anything else means the file declared HERE in two flavours,
        # which is weird enough to bail and let the user resolve by hand.
        raise RuntimeError(
            f"{label}: more than one HERE assignment matched a rewrite "
            f"rule ({total_subs} subs). Inspect manually before "
            f"re-running --apply.")

    # Inject the banner above the (now rewritten) HERE line so future
    # readers see WHY the .parent.parent dance is there. Try the
    # HERE anchor first (covers forms A + B); fall back to anchoring
    # on the inline ``sys.path.insert(0, str(Path(__file__).parent
    # .parent))`` line that form-C produces.
    banner_text, banner_subs = re.subn(
        r"(^\s*HERE\s*=\s*[^\n]+\n)",
        _MIGRATION_BANNER + r"\1",
        new_text,
        count=1,
        flags=re.MULTILINE,
    )
    if banner_subs == 0:
        banner_text, banner_subs = re.subn(
            r"(^\s*sys\.path\.insert\(0, ?str\(Path\(__file__\)"
            r"\.parent\.parent\)\)\s*\n)",
            _MIGRATION_BANNER + r"\1",
            new_text,
            count=1,
            flags=re.MULTILINE,
        )
    if banner_subs > 0:
        new_text = banner_text
    return new_text, "rewritten"


def _migrate_one(src: Path, *, apply: bool, keep: bool) -> tuple[str, str]:
    """Migrate one smoke. Returns ``(filename, action)`` for the
    summary table. ``action`` is one of:

      "would-move"          (dry run; --apply not set)
      "moved"               (file rewritten + moved + original removed)
      "moved-keep-original" (file rewritten + copied; original kept)
      "skipped-no-match"    (no HERE rewrite found — left at root for
                             manual triage)
    """
    text = src.read_text(encoding="utf-8")
    new_text, status = _rewrite_text(text, label=src.name)

    if status == "already-migrated":
        # Edge case: original at root still exists somehow. Just drop it.
        if apply and not keep:
            src.unlink()
        return (src.name, "already-migrated")

    if status == "no-match":
        return (src.name, "skipped-no-match")

    dst = SMOKE_DIR / src.name
    if not apply:
        return (src.name, "would-move")

    SMOKE_DIR.mkdir(exist_ok=True)
    dst.write_text(new_text, encoding="utf-8")
    if keep:
        return (src.name, "moved-keep-original")
    src.unlink()
    return (src.name, "moved")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Move every _smoke_*.py at the project root into "
                    "smoke_tests/, rewriting HERE to keep pointing at "
                    "the project root.")
    parser.add_argument("--apply", action="store_true",
                        help="Actually perform the move + rewrite. "
                             "Without this flag the script just prints "
                             "the planned actions.")
    parser.add_argument("--keep", action="store_true",
                        help="Keep the original file at the project "
                             "root after the rewrite (writes a copy "
                             "into smoke_tests/ instead of moving). "
                             "Useful for diffing the two before the "
                             "final cleanup.")
    args = parser.parse_args(argv)

    smokes = _find_smokes(PROJECT)
    print(f"[migrate] found {len(smokes)} smoke files at {PROJECT}",
          flush=True)
    if not smokes:
        print("[migrate] nothing to do.", flush=True)
        return 0

    if args.apply:
        SMOKE_DIR.mkdir(exist_ok=True)

    actions: list[tuple[str, str]] = []
    for s in smokes:
        try:
            actions.append(_migrate_one(s, apply=args.apply, keep=args.keep))
        except Exception as exc:               # noqa: BLE001
            actions.append((s.name, f"error: {exc!r}"))

    # ── Summary table ───────────────────────────────────────────────────
    width = max(len(a[0]) for a in actions)
    for name, action in actions:
        print(f"  {name.ljust(width)}  {action}", flush=True)

    moved      = sum(1 for _, a in actions if a in ("moved", "moved-keep-original"))
    already    = sum(1 for _, a in actions if a == "already-migrated")
    skipped    = sum(1 for _, a in actions if a == "skipped-no-match")
    errors     = sum(1 for _, a in actions if a.startswith("error:"))
    would_move = sum(1 for _, a in actions if a == "would-move")

    print("", flush=True)
    print(f"[migrate] summary:", flush=True)
    print(f"           {moved} migrated", flush=True)
    print(f"           {already} already-migrated", flush=True)
    print(f"           {skipped} skipped (HERE pattern not recognised)",
          flush=True)
    print(f"           {would_move} planned (run with --apply to execute)",
          flush=True)
    print(f"           {errors} error(s)", flush=True)

    if not args.apply:
        print("", flush=True)
        print("[migrate] dry-run: re-run with --apply to actually move + "
              "rewrite the files.", flush=True)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
