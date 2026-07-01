"""One-shot helper to regenerate the headless HTML report + state.json
metrics for the LATEST lr_runner run, using the on-disk version of
``stage4_report``.

Use this when:

  * You edited ``stage4_report.py`` (or any module it imports — e.g. the
    transaction-end regex), but a stale Python server process is still
    serving the UI with the old code in memory and reloading the
    process tree is non-trivial.
  * You don't want to re-run the whole 5-stage pipeline just to verify
    the report-only fix.

What it does:

  1. Loads ``tools/lr_runner/workspace/state.json``.
  2. Calls ``stage4_report.run(state)`` (the same function the agent
     server would call on the "Generate report" button).
  3. Persists the updated state back to ``state.json``.
  4. Prints the headline numbers so you can sanity-check.

After running this, refresh the browser and the Report panel will
show the corrected transactions table + metrics. The Verdict panel
will NOT update on its own — for that you still need a fresh server
process so the new ``verdict_prompt.py`` is loaded.

Safe to run while the agent server is up, but be aware: the server
will overwrite ``state.json`` on the user's next click. Best practice
is to run this AFTER you've killed any stale orphan server processes.
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from tools.lr_runner import shared as lrr_sh    # noqa: E402
from tools.lr_runner.steps import stage4_report  # noqa: E402


def main() -> int:
    state_path = os.path.join(HERE, "tools", "lr_runner", "workspace",
                              "state.json")
    if not os.path.isfile(state_path):
        print(f"[ERROR] state.json not found at {state_path}",
              file=sys.stderr)
        return 1

    with open(state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)

    print(f"[info] loaded state from {state_path}")
    execution = state.get("execution") or {}
    print(f"[info] execution.mode = {execution.get('mode')!r}")
    print(f"[info] execution.run_id = {execution.get('run_id')!r}")
    print(f"[info] vusers = {len(execution.get('vusers') or [])}")

    print("[info] running stage4_report.run(state) ...")
    result = stage4_report.run(state)
    print(f"[info] result = {result.get('ok')!r}  "
          f"message = {result.get('message')!r}")

    metrics = (state.get("report") or {}).get("metrics") or {}
    txs = metrics.get("transactions") or []
    print(f"[result] mode:               {metrics.get('mode')!r}")
    print(f"[result] unique transactions: {len(txs)}")
    print(f"[result] total passed:        {metrics.get('passed')}")
    print(f"[result] total failed:        {metrics.get('failed')}")
    if txs:
        print("[result] top 5 by avg latency:")
        slow = sorted(txs, key=lambda t: -(t.get("avg_sec") or 0))[:5]
        for tx in slow:
            print(f"          {tx.get('name'):40s}  "
                  f"count={tx.get('count', 0):3d}  "
                  f"pass={tx.get('pass', 0):3d}  "
                  f"fail={tx.get('fail', 0):3d}  "
                  f"avg={tx.get('avg_sec', 0):.4f}s  "
                  f"p90={tx.get('p90_sec', 0):.4f}s  "
                  f"max={tx.get('max_sec', 0):.4f}s")

    # Persist using the same helper the server uses, so the file lock
    # / atomic-rename semantics are identical.
    lrr_sh.save_state(state)
    print(f"[info] saved updated state to {state_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
