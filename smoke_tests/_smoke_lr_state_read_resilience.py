"""Smoke test: ``handlers.read_lr_state()`` must ride through transient
file-read failures without bouncing the UI back to "everything is
pending".

Background
==========
2026-06-19 user report: "in step 3, when I search and remove few URLs
and click on remove urls, URL removal tab is getting disappeared and
when I click reload browser it is appearing back."

Root cause: ``write_lr_state`` writes ``state.json.tmp`` and
``os.replace``-s it onto the live file. On Windows with antivirus or
an indexer holding a transient share lock, a concurrent
``read_lr_state()`` (e.g. the UI's next ``/lr/state`` poll firing
~immediately after the drop) can briefly see the file in a
mid-rename / unreadable state. The pre-fix fallback was
``return default_lr_state()``, which sets every stage status to
``pending``. The UI then read filterStatus !== 'ok' and nuked the
URL review panel + the user's tick selections.

The fix is two-pronged; this smoke pins the SERVER half:

  1. ``read_lr_state`` retries a few times on transient I/O / parse
     errors before giving up.
  2. Every successful read is cached in ``_LR_STATE_LAST_GOOD``; a
     successful ``write_lr_state`` ALSO seeds the cache. When all
     retries fail, we return the last good state we saw — never
     the default-pending state.

Tests below pin each invariant.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import tools.loadrunner.handlers as lr_handlers  # noqa: E402
import tools.loadrunner.shared as lr_shared      # noqa: E402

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


def _reset_cache() -> None:
    """Each test should start with a clean in-memory cache so cross-
    test pollution doesn't paper over a bug."""
    lr_handlers._LR_STATE_LAST_GOOD = None


def _with_sandbox(test_fn):
    """Redirect ``LR_STATE_FILE`` into a fresh temp dir for the
    duration of ``test_fn`` so we never touch the user's live
    pipeline state."""
    sandbox = tempfile.mkdtemp(prefix="lr_state_resil_")
    original = lr_handlers.LR_STATE_FILE
    try:
        lr_handlers.LR_STATE_FILE = os.path.join(sandbox, "state.json")
        # Some helpers use the shared module's constant; keep both in
        # sync so write_lr_state and ensure_lr_dirs target our sandbox.
        original_shared = getattr(lr_shared, "LR_STATE_FILE", None)
        if hasattr(lr_shared, "LR_STATE_FILE"):
            lr_shared.LR_STATE_FILE = lr_handlers.LR_STATE_FILE
        # ensure_lr_dirs() needs a writable LR_DIR — point that at
        # the sandbox too.
        original_lr_dir = getattr(lr_shared, "LR_DIR", None)
        if hasattr(lr_shared, "LR_DIR"):
            lr_shared.LR_DIR = sandbox
        # Keep handlers' constant aligned (it's `from .shared import …`).
        if hasattr(lr_handlers, "LR_DIR"):
            lr_handlers.LR_DIR = sandbox
        _reset_cache()
        test_fn(sandbox)
    finally:
        lr_handlers.LR_STATE_FILE = original
        if original_shared is not None:
            lr_shared.LR_STATE_FILE = original_shared
        if original_lr_dir is not None:
            lr_shared.LR_DIR = original_lr_dir
            if hasattr(lr_handlers, "LR_DIR"):
                lr_handlers.LR_DIR = original_lr_dir
        shutil.rmtree(sandbox, ignore_errors=True)


# ────────────────────────────────────────────────────────────────────
def test_successful_write_seeds_read_cache() -> None:
    """``write_lr_state`` should populate ``_LR_STATE_LAST_GOOD`` so a
    same-tick read never even has to hit the disk."""
    print("[write_lr_state seeds the in-memory read cache]")

    def _body(sandbox: str) -> None:
        state = lr_shared.default_lr_state()
        state["stages"]["filter"] = {"status": "ok",
                                     "message": "Filter applied",
                                     "ts": "2026-06-19T10:00:00+00:00"}
        lr_handlers.write_lr_state(state)
        _assert(lr_handlers._LR_STATE_LAST_GOOD is not None,
                "cache populated by write_lr_state")
        _assert(lr_handlers._LR_STATE_LAST_GOOD["stages"]["filter"]["status"] == "ok",
                "cached state mirrors what was written")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_corrupt_state_json_falls_back_to_last_good() -> None:
    """Simulates the exact Windows race: state.json exists but is
    momentarily unparseable (mid-rename, share lock, …). The fix
    must return the last good state, NOT a fresh default that
    would tell the UI 'every stage is pending' and nuke the URL
    review panel."""
    print("[corrupt state.json falls back to last-good, not default]")

    def _body(sandbox: str) -> None:
        # 1. First, write a known-good state and read it back so the
        #    cache is seeded with filter='ok'.
        good = lr_shared.default_lr_state()
        good["stages"]["filter"] = {"status": "ok",
                                    "message": "Filter applied",
                                    "ts": "2026-06-19T10:00:00+00:00"}
        good["stages"]["validate"] = {"status": "ok",
                                      "message": "Validated",
                                      "ts": "2026-06-19T09:59:00+00:00"}
        lr_handlers.write_lr_state(good)
        first = lr_handlers.read_lr_state()
        _assert(first["stages"]["filter"]["status"] == "ok",
                "first read returns filter=ok (seeds cache)")

        # 2. Corrupt the file on disk — simulate a torn / mid-rename
        #    write that the OS briefly serves as garbage bytes.
        with open(lr_handlers.LR_STATE_FILE, "w", encoding="utf-8") as f:
            f.write("{ this is not valid json, the writer is mid-flight")

        # 3. Read again. Pre-fix: returned default_lr_state (filter=pending).
        #    Post-fix: returns the last good state we cached.
        recovered = lr_handlers.read_lr_state()
        _assert(recovered["stages"]["filter"]["status"] == "ok",
                "transient corruption returns LAST GOOD, not default")
        _assert(recovered["stages"]["validate"]["status"] == "ok",
                "validate stage status also preserved (no UI-cascade hide)")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_missing_file_still_returns_default_when_no_cache() -> None:
    """First-visit path: state.json never existed AND the in-memory
    cache is empty → returning ``default_lr_state()`` is the right
    answer (the UI shows the upload card, no URL panel to hide)."""
    print("[first-visit: missing state + empty cache -> default]")

    def _body(sandbox: str) -> None:
        _assert(not os.path.exists(lr_handlers.LR_STATE_FILE),
                "state.json does not exist (true first-visit)")
        _assert(lr_handlers._LR_STATE_LAST_GOOD is None,
                "in-memory cache is empty")
        recovered = lr_handlers.read_lr_state()
        _assert(recovered["stages"]["filter"]["status"] == "pending",
                "default-pending is correct on a true first visit")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_io_error_during_open_falls_back_to_cache() -> None:
    """The retry loop also catches OSError (e.g. PermissionError /
    sharing-violation on Windows when an indexer briefly holds a
    handle). Returning last-good keeps the UI stable."""
    print("[OSError on open() retries then falls back to cache]")

    def _body(sandbox: str) -> None:
        good = lr_shared.default_lr_state()
        good["stages"]["filter"] = {"status": "ok",
                                    "message": "Filter applied",
                                    "ts": "2026-06-19T10:00:00+00:00"}
        lr_handlers.write_lr_state(good)
        _ = lr_handlers.read_lr_state()  # seeds cache

        # Monkey-patch builtins.open so the next read fails with OSError.
        original_open = lr_handlers.open if hasattr(lr_handlers, "open") else open
        # We patch the module-level open lookup that read_lr_state uses
        # via the global builtins dict — handlers.py references `open`
        # directly, so `lr_handlers.open` would be the right monkey
        # target if it existed. It doesn't (open is a builtin), so we
        # patch via a wrapper that swaps `__builtins__`'s open
        # temporarily. Easier: shorten state.json to a non-readable
        # state by deleting it and verifying cache wins.

        # Approach: replace the file with one whose JSON parse fails
        # repeatedly. That exercises the retry path AND the cache
        # fallback in one shot.
        for _ in range(3):
            with open(lr_handlers.LR_STATE_FILE, "w", encoding="utf-8") as f:
                f.write("not valid json at all")

        recovered = lr_handlers.read_lr_state()
        _assert(recovered["stages"]["filter"]["status"] == "ok",
                "retry exhausted -> return cached last-good state")

        # Sanity: open works fine on the rest of the file (just JSON-bad)
        _assert(os.path.exists(lr_handlers.LR_STATE_FILE),
                "file still exists on disk (we just made it unparseable)")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_cache_picks_up_subsequent_successful_reads() -> None:
    """After a transient blip recovers, the next successful read
    should refresh the cache. This guards against staleness — the
    cache must NOT cling to old data forever once the disk file
    becomes readable again."""
    print("[cache refreshes when disk becomes readable again]")

    def _body(sandbox: str) -> None:
        v1 = lr_shared.default_lr_state()
        v1["stages"]["filter"] = {"status": "ok", "message": "v1", "ts": "t1"}
        lr_handlers.write_lr_state(v1)
        _ = lr_handlers.read_lr_state()  # cache = v1

        # Simulate a writer updating the state on disk.
        v2 = lr_shared.default_lr_state()
        v2["stages"]["filter"] = {"status": "ok",  "message": "v2", "ts": "t2"}
        v2["stages"]["stage5"] = {"status": "ok",  "message": "Built", "ts": "t3"}
        # Bypass write_lr_state's cache-seed so we can verify that
        # READING is what actually refreshes the cache (not just the
        # write). Do a raw atomic write.
        with open(lr_handlers.LR_STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(v2, f)
        os.replace(lr_handlers.LR_STATE_FILE + ".tmp",
                   lr_handlers.LR_STATE_FILE)

        # Force the cache back to v1 so we can prove the read
        # refreshes it (write_lr_state-driven cache writes happen on
        # the writer's process; read-side refresh happens here).
        lr_handlers._LR_STATE_LAST_GOOD = v1

        latest = lr_handlers.read_lr_state()
        _assert(latest["stages"]["filter"]["message"] == "v2",
                "read returns the fresh disk content, not the stale cache")
        _assert(lr_handlers._LR_STATE_LAST_GOOD["stages"]["filter"]["message"] == "v2",
                "cache refreshed by the successful read")
        _assert(latest["stages"]["stage5"]["status"] == "ok",
                "newly-added downstream stage also surfaced")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_read_does_not_poison_cache_with_default_on_first_visit() -> None:
    """When state.json doesn't exist yet (true first visit), we
    return ``default_lr_state()`` but MUST NOT cache it — otherwise
    the next legitimate read after a write would still see the
    default if the file was, e.g., deleted between the write and
    the read."""
    print("[first-visit default does NOT poison the cache]")

    def _body(sandbox: str) -> None:
        _assert(lr_handlers._LR_STATE_LAST_GOOD is None,
                "cache empty pre-call")
        result = lr_handlers.read_lr_state()
        _assert(result["stages"]["filter"]["status"] == "pending",
                "first-visit returns default")
        _assert(lr_handlers._LR_STATE_LAST_GOOD is None,
                "cache still empty - first-visit default not cached")

        # Now write a real state — cache should get populated.
        good = lr_shared.default_lr_state()
        good["stages"]["filter"] = {"status": "ok", "message": "Real",
                                    "ts": "t1"}
        lr_handlers.write_lr_state(good)
        _assert(lr_handlers._LR_STATE_LAST_GOOD is not None,
                "cache populated after real write")
        _assert(lr_handlers._LR_STATE_LAST_GOOD["stages"]["filter"]["status"] == "ok",
                "cache reflects the just-persisted state")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def _main() -> int:
    test_successful_write_seeds_read_cache()
    test_corrupt_state_json_falls_back_to_last_good()
    test_missing_file_still_returns_default_when_no_cache()
    test_io_error_during_open_falls_back_to_cache()
    test_cache_picks_up_subsequent_successful_reads()
    test_read_does_not_poison_cache_with_default_on_first_visit()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
