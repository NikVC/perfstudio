# PerfStudio — Performance Testing Suite

A multi-tool performance-testing workbench: record real user flows,
correlate them into LoadRunner / Locust scripts, execute load, analyse
results, and let an LLM agent drive the whole pipeline.

## What's inside

| Tool | What it does |
| --- | --- |
| **HAR → Locust pipeline** | Browser HAR → fully correlated, parameterised Locust script in 6 guided steps |
| **LoadRunner correlator** | VuGen Action.c → correlated Action.c with token bindings + dependency analysis |
| **LR Runner** | Multi-script scenario builder + headless / Wlrun execution + Analysis HTML report |
| **LR Pilot** | Agentic mode (Ollama-driven) that runs the full pipeline from natural-language prompts |
| **LR Recorder** | Playwright-driven browser recorder that produces a HAR + DSL flow |
| **LR API Builder** | Hand-build / edit a VuGen Action.c without touching VuGen |

## Quick start (developer mode)

```bash
pip install -r requirements.txt
python server.py
# open http://127.0.0.1:8000
```

## Quick start (standalone executable)

```powershell
python build_exe.py
# → dist\PerfStudio\PerfStudio.exe
```

Copy the entire `dist\PerfStudio\` folder onto any Windows machine and
double-click `PerfStudio.exe`. Browser opens automatically. No Python
install needed on the target. Full guide in [`BUILD_EXE.md`](BUILD_EXE.md).

## HAR → Locust pipeline (the original 6-step flow)

| Step | What it does |
|------|-------------|
| 1 | Health-check the target application |
| 2 | Validate the uploaded HAR file |
| 3 | Scan responses for dynamic values (tokens, IDs, CSRF, etc.) |
| 4 | Generate `outputs/final_locust.py` with correlation code |
| 5 | Validate the generated script (syntax + initialisation check) |
| 6 | Launch Locust web UI on http://localhost:8089 |

## Project layout

Each automation tool is **fully self-contained** under `tools/<tool>/` — no
shared workspace/outputs at the project root. Adding a new tool means
dropping another sibling package under `tools/`; nothing else changes.

```
har2locust/
├── server.py              # HTTP server + dispatcher
├── requirements.txt
├── static/                # Cross-tool pages only
│   ├── landing.html       # Tool picker
│   └── jmeter.html        # "Coming soon" stub
└── tools/
    ├── __init__.py
    ├── locust/                          # HAR → Locust pipeline
    │   ├── __init__.py
    │   ├── shared.py                    # All path constants + helpers
    │   ├── static/
    │   │   └── index.html               # Locust pipeline UI
    │   ├── steps/
    │   │   ├── __init__.py
    │   │   ├── step1_health_check.py
    │   │   ├── step2_upload_validate_har.py
    │   │   ├── step3_analyze_har.py
    │   │   ├── step4_generate_final.py
    │   │   ├── step5_validate_locust.py
    │   │   └── step6_launch_locust.py
    │   ├── workspace/                   # Runtime intermediates (auto-created)
    │   ├── outputs/                     # final_locust.py + param_files/
    │   └── reports/                     # Run reports
    └── loadrunner/                      # VuGen correlation pipeline
        ├── __init__.py
        ├── shared.py                    # All path constants + stage metadata
        ├── handlers.py                  # /lr/* HTTP endpoints
        ├── static/
        │   └── loadrunner.html          # LoadRunner pipeline UI
        ├── steps/                       # stage0_validate, stage1_preprocess_snapshots, …
        ├── workspace/                   # Action.c, snapshots/, snapshots_merged.json
        └── outputs/                     # Action_correlated.c, export bundle
```

## Candidate selection

After Step 3 the UI shows a table of detected dynamic values.
Only values you explicitly select and save are applied in Step 4.
Unselected values stay literal in URLs, headers, and payloads.

## Bugs fixed vs original

1. **Schema mismatch** — step3 `"key"` field is now used consistently everywhere
2. **Parallel pipelines** — step4 generates; step5 validates only (no double generation)
3. **String-literal variable refs** — headers/payloads now emit real Python variable references
4. **Early-return inside loop** — confidence check now runs after the full candidate loop
5. **Unsanitized var names** — `sanitize_var_name()` lives in `shared.py`, used by both step3 and step4
6. **Dead placeholder system** — `__DYN_*__` mechanism removed; direct substitution used instead
7. **List mutation while iterating** — generation is a single forward pass; no in-place list mutation
