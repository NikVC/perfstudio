# Building a standalone `HAR2Locust.exe`

This produces a **double-clickable Windows executable** that bundles
the entire HAR-to-Locust + LR Runner + LR Pilot toolchain. End users
copy one folder onto their machine and run it — no Python install,
no `pip install`, no virtualenv.

> **TL;DR**
>
> ```powershell
> python build_exe.py
> # → dist\HAR2Locust\HAR2Locust.exe
> ```
>
> Copy the entire `dist\HAR2Locust\` folder to the target machine
> and double-click `HAR2Locust.exe`. Browser opens automatically at
> `http://127.0.0.1:8000`.

---

## What you build vs. what users still install

| Component | Bundled in the .exe? | User must install? |
| --- | :-: | :-: |
| Python interpreter (3.12) | ✓ | ✗ |
| `locust` (load runner) | ✓ | ✗ |
| `playwright` Python lib | ✓ | ✗ |
| All `tools/` source + `static/` HTML | ✓ | ✗ |
| OpenText **LoadRunner** (mdrv/Wlrun/analysisui) | ✗ — licensed | ✓ if Stages 2/3/4 are needed |
| **Ollama** + LLM model weights | ✗ — multi-GB | ✓ if AI features are wanted |
| **Chromium** for Playwright recorder | ✗ — ~150 MB | ✓ if the recorder is used (one command) |

Everything that *can* be bundled, *is* bundled. The three exclusions
are licensed software / huge binary distributions whose installers we
shouldn't replicate.

---

## Prerequisites on the **build** machine

You need these on the machine where you run `build_exe.py`:

1. **Windows** (matches the target). PyInstaller does **not** cross-compile
   — to produce a Windows `.exe` you must build on Windows.
2. **Python 3.11+**, with `pip` working.
3. The project's runtime deps already importable from your interpreter
   (the build script will install them automatically if they're
   missing).

> macOS / Linux users: PyInstaller will produce a native binary for
> *that* OS, not a Windows .exe. If you need a Windows build from a
> non-Windows host, run the build inside a Windows VM, GitHub Actions
> `windows-latest` runner, or a Windows-on-ARM box.

---

## Build it

From the repo root (`har2locust/`):

```powershell
python build_exe.py
```

That command:

1. Verifies the host OS and prints a banner.
2. `pip install`s PyInstaller (build-time only) plus everything in
   `requirements.txt` (so PyInstaller can see them to bundle).
3. Wipes `dist/` and `build/` for a clean run.
4. Runs `pyinstaller lr_launcher.spec --noconfirm --clean`.
5. Prints the output path + a quick-test command.

Build time on a typical laptop: **2–4 minutes** for the first run
(downloads PyInstaller bootloaders) and **~1 minute** for incremental
rebuilds.

### Useful flags

```powershell
python build_exe.py --zip       # also produces dist\HAR2Locust.zip
python build_exe.py --no-clean  # incremental rebuild (faster)
python build_exe.py --skip-deps # don't run pip install (air-gapped CI)
```

---

## Layout of the produced bundle

```
dist/
└── HAR2Locust/
    ├── HAR2Locust.exe            ← the entry point users double-click
    └── _internal/                ← Python runtime + bundled libs + source mirror
        ├── python312.dll
        ├── locust/...
        ├── playwright/...
        ├── tools/...             ← bundled source (read-only)
        ├── static/...
        └── server.py
```

On **first launch** the launcher creates a sibling `data/` folder:

```
HAR2Locust/
├── HAR2Locust.exe
├── _internal/                     ← read-only bundled payload
└── data/                          ← writable mirror — appears on first run
    ├── server.py
    ├── static/
    └── tools/
        ├── locust/
        │   ├── workspace/         ← user state
        │   ├── outputs/
        │   └── reports/
        ├── lr_runner/
        │   ├── workspace/
        │   │   ├── state.json
        │   │   ├── scripts/
        │   │   └── library/
        │   └── outputs/
        └── lr_pilot/
            └── state/
```

Everything inside any `workspace/`, `outputs/`, `reports/`, or
`library/` directory is **the user's data** and survives across .exe
upgrades. Replacing `HAR2Locust.exe` with a newer version refreshes
the code in `data/` but leaves user state alone.

---

## Distribute it

Three common shapes:

1. **Copy the folder** — simplest. Users get `HAR2Locust\` (entire
   folder, ~80–250 MB depending on bundled deps) and double-click
   `HAR2Locust.exe`.
2. **Ship as a zip** — produced by `python build_exe.py --zip`, then
   email / Slack / shared drive the resulting `dist\HAR2Locust.zip`.
   Users unzip and double-click.
3. **Wrap in an installer** (optional, advanced). Tools like
   [Inno Setup](https://jrsoftware.org/isinfo.php) or NSIS can wrap
   the `dist\HAR2Locust\` folder + a Start-menu shortcut +
   uninstaller. Not needed for an internal tool, useful for a
   polished external rollout.

---

## What the user sees on first run

```
============================================================
  HAR → Locust + LR Runner — standalone launcher
============================================================
  frozen     : True
  bundle     : C:\Users\<user>\Downloads\HAR2Locust\_internal
  data root  : C:\Users\<user>\Downloads\HAR2Locust\data
============================================================
[launcher] OK: Ollama reachable on :11434 — AI features enabled.
[launcher] note: LoadRunner not detected. The Locust pipeline + LR
           Pilot still work; LR Runner Stages 2/3/4 …
[launcher] opening http://127.0.0.1:8000 once the server is ready…
=======================================================
  HAR → Locust Automation Server
  http://127.0.0.1:8000
=======================================================
```

The default browser opens to the landing page; closing the console
window (or pressing **Ctrl+C** in it) stops the server and frees the
port.

If port 8000 is busy the launcher walks 8001..8020 until it finds a
free one and prints the actual URL it picked.

---

## Optional post-install steps for richer features

These three items are **deliberately not bundled** because each is
either licensed, multi-GB, or has its own installer. Install them on
the target machine separately:

### LoadRunner (for LR Runner Stages 2/3/4)

Install **OpenText LoadRunner** (Community Edition is free for up to
50 vusers). The launcher auto-detects it via the standard install
paths or the `LR_BIN` environment variable.

### Ollama (for AI verdicts + LR Pilot)

Install [Ollama](https://ollama.com) and pull at least one model:

```powershell
ollama pull qwen2.5-coder:7b
```

The launcher prints whether Ollama is reachable on `:11434`.

### Playwright Chromium (for the LR Recorder)

```powershell
python -m playwright install chromium
```

Run from a machine that has Python + Playwright (you can run this
once on a build machine and copy the browser cache to the target
machine if the target is offline; the cache lives at
`%USERPROFILE%\AppData\Local\ms-playwright\`).

---

## Build-time warnings you can safely ignore

PyInstaller will print a stream of "WARNING: …" lines about hidden
imports, version mismatches, and missing optional dependencies.
Most of those are harmless — the spec file already declares the
imports we actually need. Worry only if the **final exit code is
non-zero** or the `dist\HAR2Locust\HAR2Locust.exe` file isn't
produced.

If you do hit a runtime ImportError after launch, the fix is almost
always to add the missing module to `hiddenimports` in
`lr_launcher.spec` and rebuild. The launcher prints a clear
`[launcher] FATAL: could not import …` line that tells you which
module to add.

---

## Troubleshooting

**"Windows Defender flagged the .exe as suspicious."**
PyInstaller exes occasionally trigger heuristic detection. Two options:

- Sign the exe with an Authenticode certificate (rebuilds need a
  new signature; this is the right answer for external users).
- Submit the exe to Microsoft via the
  [false-positive form](https://www.microsoft.com/en-us/wdsi/filesubmission)
  for internal use.

**"The exe is huge!"**
The default build is ~80–250 MB. To shrink:

- Add more entries to the `excludes` list in `lr_launcher.spec`
  (current excludes already strip Tk, Qt, NumPy, pandas, matplotlib,
  notebook, IPython).
- Skip `playwright` if you don't need the recorder: comment out the
  `playwright` block in `lr_launcher.spec` and rebuild.

**"It runs on my machine but not on the colleague's."**
Almost always one of:

- Missing **Visual C++ Redistributable** on the target Windows box
  (older corporate images). Install
  [VC redist](https://aka.ms/vs/17/release/vc_redist.x64.exe) once
  per machine.
- The colleague is on Windows 7 (PyInstaller 6.x dropped support).
  Use PyInstaller 5.x and rebuild, or upgrade their OS.
- Antivirus quarantined the exe — see the Defender note above.

**"How do I rebuild after changing source code?"**
For fast iteration:

```powershell
python build_exe.py --no-clean
```

For a clean build that's safe to distribute, drop the `--no-clean`
flag.
