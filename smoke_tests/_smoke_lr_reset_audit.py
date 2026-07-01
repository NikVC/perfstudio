"""Smoke test: ``write_lr_state`` captures a forensic audit row every
time state.json transitions ``action_uploaded`` True → False without
an explicit Reset.

Background
==========
2026-06-22 user report: "I am observing one issue while shifting to
next page. Bottom right side we get a pop up stating would you like
to stay or move to next page. After 2-3 min the pop-up shows,
auto-dismisses, and the page reloads — every completed stage card
resets to pending and I have to re-upload Action.c."

The only intentional path to wipe action_uploaded is
``_handle_reset`` (which is bound to the Reset button + a
``window.confirm`` dialog). Any OTHER path that turns
action_uploaded from True → False is suspicious and we need a
papertrail.

This smoke pins the BACKEND half:

  1. A True → False transition triggers ``_capture_reset_audit`` and
     the audit row is stamped into ``state['reset_audit']`` BEFORE
     the atomic rename, so the trail survives the wipe.
  2. The row includes ``ts``, ``prev_action_size``,
     ``prev_stages_ok``, and a truncated caller chain.
  3. The explicit Reset button stamps ``last_reset_source =
     "explicit_user_reset"`` so the UI can distinguish a deliberate
     wipe (no warning banner) from a mysterious one (loud banner).
  4. An audit cap (``LR_RESET_AUDIT_CAP``) bounds growth.
  5. Ordinary upserts that DON'T flip action_uploaded → False leave
     ``reset_audit`` untouched (no spurious entries on every state
     write).

The FRONTEND half (``loadrunner.html`` renders the banner) is
tested by ``_smoke_lr_chrome.py`` regression smokes.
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

# Force UTF-8 console on Windows so the test header arrows render.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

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
    lr_handlers._LR_STATE_LAST_GOOD = None


def _with_sandbox(test_fn):
    """Redirect ``LR_STATE_FILE`` to a fresh temp dir for ``test_fn``
    so the user's real workspace is never touched."""
    sandbox = tempfile.mkdtemp(prefix="lr_reset_audit_")
    original_handlers = lr_handlers.LR_STATE_FILE
    original_shared = getattr(lr_shared, "LR_STATE_FILE", None)
    original_lr_dir = getattr(lr_shared, "LR_DIR", None)
    try:
        lr_handlers.LR_STATE_FILE = os.path.join(sandbox, "state.json")
        if hasattr(lr_shared, "LR_STATE_FILE"):
            lr_shared.LR_STATE_FILE = lr_handlers.LR_STATE_FILE
        if hasattr(lr_shared, "LR_DIR"):
            lr_shared.LR_DIR = sandbox
        if hasattr(lr_handlers, "LR_DIR"):
            lr_handlers.LR_DIR = sandbox
        _reset_cache()
        test_fn(sandbox)
    finally:
        lr_handlers.LR_STATE_FILE = original_handlers
        if original_shared is not None:
            lr_shared.LR_STATE_FILE = original_shared
        if original_lr_dir is not None:
            lr_shared.LR_DIR = original_lr_dir
            if hasattr(lr_handlers, "LR_DIR"):
                lr_handlers.LR_DIR = original_lr_dir
        shutil.rmtree(sandbox, ignore_errors=True)


def _populated_state() -> dict:
    """A 'mid-pipeline' state: Action.c uploaded, snapshots ingested,
    a couple of stages finished. This mirrors what state.json looks
    like for a user halfway through the wizard."""
    s = lr_shared.default_lr_state()
    s["action_uploaded"] = True
    s["action_size"]     = 12_345
    s["action_lines"]    = 678
    s["snapshots_uploaded"] = True
    s["snapshots_count"]    = 42
    s["stages"]["validate"] = {"status": "ok", "message": "Validated", "ts": "t1"}
    s["stages"]["filter"]   = {"status": "ok", "message": "Filter applied", "ts": "t2"}
    return s


# ────────────────────────────────────────────────────────────────────
def test_audit_captured_on_true_to_false_transition() -> None:
    """The canonical bug repro: state was 'rich' (action_uploaded=True
    with completed stages); a second write resets it to default.
    The wipe write MUST stamp ``reset_audit`` so the user has
    evidence on disk."""
    print("[True->False wipe stamps reset_audit on disk]")

    def _body(sandbox: str) -> None:
        rich = _populated_state()
        lr_handlers.write_lr_state(rich)
        _assert(os.path.isfile(lr_handlers.LR_STATE_FILE),
                "state.json persisted before wipe")

        # Now wipe — write a fresh default. This is what _handle_reset
        # does (minus the workspace rmtree); same code path otherwise.
        fresh = lr_shared.default_lr_state()
        lr_handlers.write_lr_state(fresh)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        audit = on_disk.get("reset_audit") or []
        _assert(len(audit) == 1, "exactly one audit row stamped on disk")
        row = audit[0]
        _assert(bool(row.get("ts")), "audit row has a UTC timestamp")
        _assert(row.get("prev_action_size") == 12_345,
                "previous action_size captured (12,345)")
        _assert(row.get("prev_snapshots") == 42,
                "previous snapshot count captured (42)")
        _assert(row.get("prev_stages_ok") == 2,
                "previous stage_ok count captured (validate + filter)")
        callers = row.get("callers") or []
        _assert(isinstance(callers, list) and len(callers) > 0,
                "caller chain captured (at least one frame)")
        # The row should include our test function name somewhere
        # in the trail — proves we point at the actual caller, not
        # just lr_handlers internals.
        joined = "\n".join(callers)
        _assert("test_audit_captured_on_true_to_false_transition" in joined
                or "_body" in joined,
                "caller chain points at the actual code that wiped state")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_no_audit_on_normal_state_upsert() -> None:
    """Writing state.json with action_uploaded still True (e.g. a
    stage status update) MUST NOT spuriously append a reset_audit
    row. Otherwise every legitimate stage write would leave noise
    in the trail."""
    print("[normal upsert does NOT stamp reset_audit]")

    def _body(sandbox: str) -> None:
        rich = _populated_state()
        lr_handlers.write_lr_state(rich)

        # Modify a stage but keep action_uploaded=True.
        rich2 = json.loads(json.dumps(rich))
        rich2["stages"]["stage1"] = {"status": "ok", "message": "Preproc done",
                                     "ts": "t3"}
        lr_handlers.write_lr_state(rich2)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        _assert(on_disk["stages"]["stage1"]["status"] == "ok",
                "stage update persisted")
        _assert(not on_disk.get("reset_audit"),
                "no reset_audit on a benign upsert")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_no_audit_on_first_write() -> None:
    """First-ever ``write_lr_state`` (with action_uploaded=False
    because no upload has happened yet) MUST NOT stamp an audit —
    there's no 'previous rich state' to wipe."""
    print("[first-ever write with action_uploaded=False stamps no audit]")

    def _body(sandbox: str) -> None:
        _assert(not os.path.exists(lr_handlers.LR_STATE_FILE),
                "no state.json on disk yet (true first visit)")
        fresh = lr_shared.default_lr_state()
        lr_handlers.write_lr_state(fresh)
        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        _assert(not on_disk.get("reset_audit"),
                "first-write does not stamp an audit row")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_audit_history_accumulates_with_cap() -> None:
    """Repeated wipes should accumulate audit rows (so the user can
    see whether it happened once or many times), but the list is
    capped at ``LR_RESET_AUDIT_CAP`` so state.json never grows
    unbounded."""
    print("[audit history grows with cap]")

    def _body(sandbox: str) -> None:
        cap = lr_handlers.LR_RESET_AUDIT_CAP
        _assert(isinstance(cap, int) and cap > 0,
                f"LR_RESET_AUDIT_CAP is a positive int ({cap})")

        # Trigger cap+5 wipes; audit list should be exactly `cap`
        # at the end with the oldest rows dropped.
        for i in range(cap + 5):
            rich = _populated_state()
            rich["action_size"] = 1000 + i
            lr_handlers.write_lr_state(rich)
            fresh = lr_shared.default_lr_state()
            lr_handlers.write_lr_state(fresh)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        audit = on_disk.get("reset_audit") or []
        _assert(len(audit) == cap,
                f"audit list capped at {cap} (saw {len(audit)})")
        # The MOST RECENT entry should have action_size 1000+cap+4
        # (the last iteration's prev_action_size).
        _assert(audit[-1].get("prev_action_size") == 1000 + cap + 4,
                "newest audit row reflects the most recent wipe")
        # The oldest entry should be ~ index 5 (we kept cap newest).
        _assert(audit[0].get("prev_action_size") >= 1000 + 5,
                "oldest audit rows dropped per cap")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_explicit_reset_marks_source() -> None:
    """``_handle_reset`` MUST stamp ``last_reset_source =
    "explicit_user_reset"`` so the UI can suppress the suspicious-
    wipe banner. Mysterious wipes leave the marker absent."""
    print("[explicit Reset stamps last_reset_source for UI]")

    def _body(sandbox: str) -> None:
        # Seed a rich state.
        rich = _populated_state()
        lr_handlers.write_lr_state(rich)

        # Drive _handle_reset directly. It's a closure over send_json;
        # capture into a list so we can introspect.
        captured: list[dict] = []

        def _send_json(payload):
            captured.append(payload)

        # The handler does shutil.rmtree on LR_WORKSPACE/LR_OUTPUTS;
        # patch those to no-op so the smoke doesn't try to delete
        # the user's real workspace.
        import shutil as _shutil
        orig_rmtree = _shutil.rmtree
        try:
            _shutil.rmtree = lambda *a, **kw: None
            lr_handlers._handle_reset(_send_json)
        finally:
            _shutil.rmtree = orig_rmtree

        _assert(captured and captured[0].get("ok") is True,
                "_handle_reset reported ok=True")
        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        _assert(on_disk.get("last_reset_source") == "explicit_user_reset",
                "explicit Reset stamps last_reset_source on state.json")
        _assert(bool(on_disk.get("last_reset_ts")),
                "explicit Reset stamps last_reset_ts on state.json")
        # The audit row is ALSO present (the wipe is a real wipe),
        # but the UI uses last_reset_source to suppress the banner.
        _assert((on_disk.get("reset_audit") or []) != [],
                "audit row still recorded for explicit reset (paper trail)")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_audit_inherits_prior_rows() -> None:
    """If an existing state.json already has audit history, a fresh
    wipe must APPEND to it (subject to cap), not replace. Otherwise
    a repeated-wipe scenario would lose all but the latest row."""
    print("[audit history carries across multiple wipe events]")

    def _body(sandbox: str) -> None:
        # First wipe.
        rich1 = _populated_state()
        lr_handlers.write_lr_state(rich1)
        fresh1 = lr_shared.default_lr_state()
        lr_handlers.write_lr_state(fresh1)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            first = json.load(fh)
        _assert(len(first.get("reset_audit") or []) == 1,
                "first wipe yields one audit row")

        # User uploads again (rich state) then a second wipe happens.
        rich2 = _populated_state()
        rich2["action_size"] = 99_999
        lr_handlers.write_lr_state(rich2)
        fresh2 = lr_shared.default_lr_state()
        lr_handlers.write_lr_state(fresh2)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            second = json.load(fh)
        audit = second.get("reset_audit") or []
        _assert(len(audit) == 2,
                "second wipe appends (now 2 audit rows)")
        _assert(audit[-1].get("prev_action_size") == 99_999,
                "most recent row reflects the second wipe's prior size")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def test_audit_uses_cache_when_disk_unreadable() -> None:
    """If the on-disk state.json is briefly unreadable
    (mid-rename / AV lock), the audit MUST still fire as long as
    the in-memory cache shows the previous state had
    action_uploaded=True. Otherwise the wipe would slip through
    undocumented."""
    print("[audit falls back to in-memory cache when disk read fails]")

    def _body(sandbox: str) -> None:
        rich = _populated_state()
        lr_handlers.write_lr_state(rich)
        # Wipe the file from disk so the read in write_lr_state sees
        # nothing, but the in-memory cache still has the rich state.
        os.remove(lr_handlers.LR_STATE_FILE)
        _assert(isinstance(lr_handlers._LR_STATE_LAST_GOOD, dict),
                "in-memory cache holds the previous rich state")

        # Now a wipe write. The previous-state lookup falls through
        # to _LR_STATE_LAST_GOOD and detects the True → False flip.
        fresh = lr_shared.default_lr_state()
        lr_handlers.write_lr_state(fresh)

        with open(lr_handlers.LR_STATE_FILE, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        audit = on_disk.get("reset_audit") or []
        _assert(len(audit) == 1,
                "audit fires even when disk read was missing")
        _assert(audit[0].get("prev_action_size") == 12_345,
                "cache-driven audit preserves previous metrics")

    _with_sandbox(_body)


# ────────────────────────────────────────────────────────────────────
def _main() -> int:
    test_audit_captured_on_true_to_false_transition()
    test_no_audit_on_normal_state_upsert()
    test_no_audit_on_first_write()
    test_audit_history_accumulates_with_cap()
    test_explicit_reset_marks_source()
    test_audit_inherits_prior_rows()
    test_audit_uses_cache_when_disk_unreadable()
    print(f"\nRan {_TESTS_RUN} assertions; {_TESTS_FAIL} failed.")
    return 1 if _TESTS_FAIL else 0


if __name__ == "__main__":
    sys.exit(_main())
