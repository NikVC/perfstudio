"""Tier 3 smoke — cancel-aware verdict node.

Pins three behaviours:

1. **The verdict node accepts ``cancel_flag``.** Static-source check
   that the signature was updated; otherwise the graph would still
   pass it but the node would ignore it.

2. **Pre-call cancel is honoured.** When the runner sets the cancel
   flag *before* the node runs, the node skips Ollama entirely.

3. **Mid-call cancel is honoured.** When the cancel flag flips while
   the worker thread is "waiting on Ollama", the node returns within
   approximately one poll interval (≤ 1 s), NOT the full 240 s
   timeout. We monkey-patch ``ollama_client.generate`` with a slow
   sleeper to simulate a cold-load and assert the wall-time cost
   of cancel.

Run::

    python _smoke_lr_verdict_cancel.py
"""

from __future__ import annotations

import os
import sys
import threading
import time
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
    print(f"[verdict-cancel-smoke] {msg}", flush=True)


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [ok] {msg}")
    else:
        _FAILURES.append(msg)
        print(f"  [FAIL] {msg}")


# ── Test 1: static — verdict accepts cancel_flag ─────────────────
def test_verdict_signature_accepts_cancel_flag() -> None:
    _say("test_verdict_signature_accepts_cancel_flag …")
    src = Path(os.path.join(HERE, "tools", "lr_agent", "nodes",
                            "verdict.py")).read_text(encoding="utf-8")
    needles = [
        ("def run(state: dict, *,",
         "verdict.run() takes keyword-only args"),
        ("cancel_flag: threading.Event | None = None",
         "cancel_flag kwarg present"),
        ("def _generate_with_cancel(",
         "cancel-poll wrapper helper exists"),
        ("if cancel_flag is not None and cancel_flag.is_set():",
         "cancel flag is checked"),
        ("box[\"result\"] = ollama_client.generate(",
         "Ollama call still happens inside the worker"),
        ('"verdict-ollama"',
         "worker thread is named for diagnosis"),
    ]
    for needle, why in needles:
        _check(needle in src, f"{why}: {needle!r}")


# ── Test 2: pre-call cancel is honoured ──────────────────────────
def test_pre_call_cancel_skips_ollama() -> None:
    """If the cancel flag is set before the node runs, we should
    NEVER call Ollama. This shaves the AI-ready probe + the full
    generate() round-trip off the cancel cost."""
    _say("test_pre_call_cancel_skips_ollama …")
    from tools.ai_assistant import client as ollama_client
    from tools.lr_agent.nodes import verdict

    calls = {"generate": 0, "health": 0}

    def _fake_generate(*a, **kw):
        calls["generate"] += 1
        return {"ok": True, "response": "{}", "elapsed_ms": 0}

    def _fake_health():
        calls["health"] += 1
        return {"ok": True, "model_loaded": True}

    from tools.lr_agent.shared import default_state

    real_gen = ollama_client.generate
    real_health = ollama_client.health
    ollama_client.generate = _fake_generate
    ollama_client.health = _fake_health
    try:
        evt = threading.Event()
        evt.set()                    # cancelled BEFORE the call
        # default_state() shape — mark_node needs ``state['nodes']``
        # to exist; we don't bring up the whole agent because
        # we're only exercising verdict.run().
        state = default_state()
        verdict.run(state, cancel_flag=evt)
    finally:
        ollama_client.generate = real_gen
        ollama_client.health = real_health

    _check(calls["generate"] == 0,
           f"Ollama generate NOT called when pre-cancelled "
           f"(got {calls['generate']} calls)")
    _check(state.get("verdict", {}).get("headline", "").startswith(
        "Verdict skipped — run cancelled"),
           "verdict node marked skipped with the right headline")


# ── Test 3: mid-call cancel returns fast ─────────────────────────
def test_mid_call_cancel_returns_within_one_poll() -> None:
    """Cancel flag flipped while the Ollama worker is still
    blocked. The node must drop out within ~1 poll interval (the
    default is 0.5 s) rather than the 240 s Ollama timeout. We
    simulate a slow Ollama call by sleeping in the fake."""
    _say("test_mid_call_cancel_returns_within_one_poll …")
    from tools.ai_assistant import client as ollama_client
    from tools.lr_agent.nodes import verdict

    sleep_started = threading.Event()
    started_lock = threading.Lock()

    def _slow_generate(*a, **kw):
        # Signal we've started sleeping so the test thread can
        # flip the cancel flag at a deterministic moment.
        with started_lock:
            sleep_started.set()
        # Long sleep — enough that the fail mode (waiting for
        # the full timeout) would obviously time out the test.
        time.sleep(20.0)
        return {"ok": True, "response": "{}", "elapsed_ms": 0}

    def _fake_health():
        return {"ok": True, "model_loaded": True}

    from tools.lr_agent.shared import default_state

    real_gen = ollama_client.generate
    real_health = ollama_client.health
    ollama_client.generate = _slow_generate
    ollama_client.health = _fake_health
    try:
        evt = threading.Event()
        state = default_state()

        # Run verdict.run on a thread so we can flip the cancel
        # flag from outside.
        def _run_verdict():
            verdict.run(state, cancel_flag=evt)

        t = threading.Thread(target=_run_verdict, daemon=True)
        t.start()

        # Wait for the worker to actually start "talking to Ollama".
        # Without this we'd race the early ``cancel_flag.is_set()``
        # branch and accidentally test Test 2 again. We don't
        # measure this part — it includes prompt-build + lrr_shared
        # state-load which are not under the cancel-aware behaviour
        # we're testing.
        assert sleep_started.wait(timeout=10.0), \
            "the slow-Ollama fake never started — test setup broken"
        cancel_t0 = time.monotonic()
        evt.set()
        # Wait for verdict.run to return — measured strictly from
        # cancel-flag-set to return, NOT including startup time.
        t.join(timeout=3.0)
        cancel_elapsed = time.monotonic() - cancel_t0
    finally:
        ollama_client.generate = real_gen
        ollama_client.health = real_health

    _check(not t.is_alive(),
           f"verdict.run returned within 3s of cancel "
           f"(was: blocking ~240s before the fix)")
    _check(cancel_elapsed < 2.0, (
        f"cancel→return cost {cancel_elapsed:.3f}s — must be < 2s "
        f"(typical: ≤ 1 poll interval = 0.5s). The old behaviour "
        f"would block ~240s on the Ollama HTTP timeout."
    ))
    _check(state.get("verdict", {}).get("model") is not None,
           "verdict.model is recorded even on cancel (for diagnostics)")
    headline = state.get("verdict", {}).get("headline", "")
    _check("cancelled" in headline.lower(),
           f"cancel headline is set ({headline!r})")


# ── Driver ───────────────────────────────────────────────────────
def main() -> int:
    tests = (
        test_verdict_signature_accepts_cancel_flag,
        test_pre_call_cancel_skips_ollama,
        test_mid_call_cancel_returns_within_one_poll,
    )
    for fn in tests:
        try:
            fn()
        except Exception as exc:   # noqa: BLE001
            _FAILURES.append(f"{fn.__name__} raised: {exc!r}")
            print(f"  [FAIL] {fn.__name__} raised: {exc!r}")
    if _FAILURES:
        print(f"\n[verdict-cancel-smoke] FAILED ({len(_FAILURES)})")
        for m in _FAILURES:
            print(f"  - {m}")
        return 1
    print(f"\n[verdict-cancel-smoke] OK — all {len(tests)} test functions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
