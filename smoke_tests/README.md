# Smoke tests

Every `_smoke_*.py` script for the PerfStudio toolchain lives in this
folder. Each smoke is a **standalone, self-contained Python file** —
no pytest, no fixtures, no shared conftest. Run any single one with:

```powershell
python smoke_tests\_smoke_lr_runner_multi_script.py
```

Or run the whole suite via the bundled runner:

```powershell
python smoke_tests\run_all.py
python smoke_tests\run_all.py -k pilot     # only pilot smokes
python smoke_tests\run_all.py --fast       # stop on first failure
python smoke_tests\run_all.py --quiet      # only the dashboard
python smoke_tests\run_all.py --list       # don't run; just enumerate
```

The runner returns exit code 0 when every smoke passes, 1 if any
fails — wire it into CI directly.

> **Run from the project root.** The smokes resolve `tools/...` paths
> against the project root (their `HERE` constant deliberately points
> one level *above* this folder). `run_all.py` does that automatically;
> direct `python smoke_tests/<file>.py` invocations also work because
> the smokes manipulate `sys.path` themselves on import.

## What's in here

| Family | Pattern | What they cover |
| --- | --- | --- |
| Multi-script (Checkpoint A + B) | `_smoke_lr_runner_multi_script*.py` | Library CRUD, multi-group `.lrs`, per-group execution + report + UI |
| Pilot / agentic | `_smoke_lr_pilot*.py` | Skill registry, persona prompts, streaming chat, model fallback, scenario/recording confirmation |
| LR Runner stages | `_smoke_lr_runner_*.py`, `_smoke_lr_headless_execute.py`, `_smoke_lr_report_*.py` | Stage 0/1/3/4 wiring, RT chart, timestamps, tokens |
| LR Agent (LangGraph nodes) | `_smoke_lr_agent*.py`, `_smoke_lr_*_guards.py` | Graph wiring, blocked stages, resume |
| LoadRunner correlator | `_smoke_loadrunner_*.py`, `_smoke_lr_filter.py`, `_smoke_lr_stage1.py` | Stage 0-5 of the original LR pipeline |
| HAR → Locust pipeline | `_smoke_lr_e2e.py`, `_smoke_lr_uploads.py` | Original 6-step Locust automation |
| Misc cross-cutting | `_smoke_lr_sla.py`, `_smoke_lr_steady_state.py`, `_smoke_lr_processes.py`, … | SLA, steady-state, process management, etc. |
| AI assistant + Ollama | `_smoke_ai_assistant.py`, `_smoke_lr_chrome.py` | AI verdict prompts, Ollama liveness |

> The `_LIVE_ONLY` set in `run_all.py` is empty today — every smoke
> guards itself when external state (Ollama, LoadRunner) is missing.
> Add a filename there if a future smoke turns out to need real
> infra.

## How `HERE` works after the move

Every smoke has a banner that explains why `HERE` is doubled-parented:

```python
# NOTE: this file lives under smoke_tests/, but HERE deliberately
# resolves to the PROJECT ROOT (one extra .parent) so every existing
# `HERE / "tools/..."` lookup keeps pointing at the same place it
# did when the smoke lived at the project root. Touch with care.

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
```

The trick is that `HERE` continues to mean *project root*, just like
when the smoke lived at the top level. That's why the migration
needed a single per-file edit rather than a scatter-shot rewrite of
every internal path lookup.

If you write a NEW smoke from scratch in this folder, follow the
same idiom. Don't bind `HERE` to the smoke folder itself — every
existing smoke uses `HERE / "tools/<x>/static/<y>.html"` patterns
and you want yours to slot into the same convention.

## Adding a new smoke

1. Drop a file named `_smoke_<topic>.py` into this folder. The
   leading underscore keeps it sorted apart from helper modules and
   matches the existing naming convention.
2. Use this opening:

   ```python
   from __future__ import annotations
   import os, sys
   from pathlib import Path

   HERE = Path(__file__).resolve().parent.parent  # project root
   sys.path.insert(0, str(HERE))

   from tools.lr_runner import shared as lrr_shared  # whatever you need
   ```
3. Print one final summary line that one of the patterns in
   `run_all.py::_SUMMARY_PATTERNS` recognises (e.g.
   `== 12/12 passed, 0 failed ==` or `All 7 smoke tests PASSED.`)
   so the dashboard at the end of `run_all.py` shows numbers, not
   just "OK".
4. Exit with `sys.exit(0)` on success and `sys.exit(1)` (or any
   non-zero) on failure. The runner relies on the process exit code,
   not on parsing stdout.

## Running individual smokes

Direct invocation works exactly like before — paths and imports are
unchanged thanks to the `HERE = …parent.parent` rebinding:

```powershell
python smoke_tests\_smoke_lr_pilot.py
python smoke_tests\_smoke_lr_runner_multi_script.py
python smoke_tests\_smoke_lr_runner_multi_script_ui.py
```

## Migration script

The one-shot migration that moved every smoke into this folder is at
`har2locust\_migrate_smoke_tests.py`. It's idempotent (safe to re-run)
but you should never need to — it's checked in as documentation of
what changed.
