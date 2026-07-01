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

## Prerequisites

- **Python 3.10+** (3.14 tested)
- **pip** (ships with Python)
- Windows, macOS, or Linux for the core tools. Some tools need extras — see the table below.

## Setup (run from source)

```bash
# 1. Install Python dependencies (locust + playwright)
pip install -r requirements.txt

# 2. Download the Chromium browser Playwright drives (~150 MB, one time).
#    This is the same binary the standalone .exe bundles — you do NOT
#    need to download dist/; this command fetches it on demand.
python -m playwright install chromium

# 3. Start the server and open the UI
python server.py
# → http://127.0.0.1:8000
```

That covers the **core** tools: HAR → Locust pipeline, LoadRunner correlator,
LR API Builder, and the LR Recorder.

### Optional, tool-specific requirements

| Tool / feature | Extra requirement | Notes |
| --- | --- | --- |
| **LR Runner** (executing real LoadRunner scenarios) | Micro Focus **LoadRunner / VuGen** on Windows | Commercial tool. Script *generation & correlation* work without it; only real execution needs it. |
| **LR Pilot** (agentic, natural-language mode) | **Ollama** desktop + a local model | Install from [ollama.com](https://ollama.com); not a pip package. |
| **TLS/JA3 impersonation** (targets with Akamai/Cloudflare bot management) | `pip install curl_cffi>=0.7` | Commented in `requirements.txt`; enable per-run via `HAR2LOCUST_IMPERSONATE`. |
| **Building the standalone `.exe`** | `pip install "pyinstaller>=6.0,<7.0"` | Then `python build_exe.py` — see [`BUILD_EXE.md`](BUILD_EXE.md). |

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
