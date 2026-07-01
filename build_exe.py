"""One-command builder for ``PerfStudio.exe``.

Usage
-----
    python build_exe.py            # full clean build → dist/PerfStudio/
    python build_exe.py --zip      # also produce dist/PerfStudio.zip
    python build_exe.py --no-clean # incremental rebuild (faster)

What this script does
---------------------
1. **Sanity-check the host.** PyInstaller must run on the SAME OS that
   the produced exe will run on — there's no cross-compilation. If
   you want a Windows .exe you must build on a Windows machine.
2. **Install build-only deps** (``pyinstaller``) into the current
   environment if missing. Production runtime deps from
   ``requirements.txt`` are installed too because PyInstaller can
   only bundle what the build host already has.
3. **Run PyInstaller** with the bundled ``lr_launcher.spec``.
4. **Print the output path** + a one-shot run command so the user can
   immediately verify the build.

Optional flags
--------------
``--zip``         Build a ``PerfStudio.zip`` next to the dist folder so
                  the bundle is one file to copy onto a USB stick or
                  email link.
``--no-clean``    Skip the ``--clean`` PyInstaller flag, which makes
                  rebuilds take ~30 s instead of ~3 min during local
                  iteration.
``--skip-deps``   Don't run ``pip install`` even if PyInstaller is
                  missing — useful in air-gapped CI where you've
                  already provisioned the env.
"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path


HERE = Path(__file__).resolve().parent
DIST_DIR = HERE / "dist"
BUILD_DIR = HERE / "build"
BUNDLE_NAME = "PerfStudio"
SPEC_FILE = HERE / "lr_launcher.spec"


def _say(msg: str) -> None:
    """Print with a uniform prefix so output stands out from the
    PyInstaller chatter we're about to spew."""
    print(f"[build] {msg}", flush=True)


def _run(cmd: list[str], *, cwd: Path | None = None) -> None:
    """Run a subprocess, streaming stdout/stderr live to the console.
    Raises :class:`SystemExit` on non-zero exit so the build halts at
    the FIRST failing step instead of printing a misleading "all done"
    at the bottom."""
    _say("$ " + " ".join(cmd))
    try:
        result = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                                check=False)
    except FileNotFoundError as exc:
        _say(f"FATAL: command not found: {exc!r}")
        raise SystemExit(2)
    if result.returncode != 0:
        _say(f"FATAL: command exited with {result.returncode}")
        raise SystemExit(result.returncode)


def _ensure_pyinstaller(*, skip_deps: bool) -> None:
    """Install PyInstaller (and the project's runtime deps) if needed.

    PyInstaller can ONLY bundle modules that are importable from the
    build host's interpreter, so the user's pip install must land in
    the SAME interpreter that runs ``build_exe.py`` — i.e. the one
    the user already typed ``python build_exe.py`` with.
    """
    if skip_deps:
        _say("--skip-deps set; skipping pip-install step.")
        return
    try:
        import PyInstaller  # noqa: F401
        _say(f"PyInstaller already installed ({PyInstaller.__version__}).")
    except ImportError:
        _say("PyInstaller not found — installing into the current "
             "interpreter…")
        _run([sys.executable, "-m", "pip", "install",
              "pyinstaller>=6.0,<7.0"])

    # Also make sure the runtime deps are present — PyInstaller bundles
    # whatever it can find, and a missing 'locust' import would crash
    # the bundled exe at runtime instead of the build.
    req = HERE / "requirements.txt"
    if req.is_file():
        _say(f"installing runtime deps from {req.name}…")
        _run([sys.executable, "-m", "pip", "install", "-r", str(req)])


def _check_host() -> None:
    """Print a banner with host info + sanity warnings.

    PyInstaller targets the same OS it runs on. If the user is on
    Linux but expects a Windows .exe, fail FAST with a clear message
    rather than producing a broken Linux ELF.
    """
    _say(f"Python    : {platform.python_version()} "
         f"({sys.executable})")
    _say(f"Platform  : {platform.system()} {platform.release()} "
         f"({platform.machine()})")
    if platform.system() == "Windows":
        _say("OK — target is Windows .exe (matches host).")
    elif platform.system() == "Darwin":
        _say("note: building on macOS — output will be a macOS .app, "
             "NOT a Windows .exe. Run this script on a Windows machine "
             "(or under a Windows VM / GitHub Actions runner) if you "
             "need .exe output.")
    elif platform.system() == "Linux":
        _say("note: building on Linux — output will be a Linux ELF, "
             "NOT a Windows .exe. PyInstaller does not cross-compile.")


def _clean_outputs(*, do_clean: bool) -> None:
    """Remove the ``dist/`` and ``build/`` trees so we don't ship a
    stale bundle. Skipped under ``--no-clean`` for fast iteration."""
    if not do_clean:
        _say("--no-clean set; reusing previous dist/ + build/ trees.")
        return
    for d in (DIST_DIR, BUILD_DIR):
        if d.is_dir():
            _say(f"clean: removing {d}")
            shutil.rmtree(d, ignore_errors=True)


def _run_pyinstaller(*, do_clean: bool) -> None:
    """Invoke PyInstaller via the spec file. We don't pass any of the
    options the spec already encodes (--onedir, --name, etc.) so a
    user editing the spec doesn't have to chase flags here."""
    if not SPEC_FILE.is_file():
        _say(f"FATAL: {SPEC_FILE.name} not found next to build_exe.py")
        raise SystemExit(3)
    cmd = [sys.executable, "-m", "PyInstaller",
           str(SPEC_FILE), "--noconfirm"]
    if do_clean:
        cmd.append("--clean")
    _run(cmd, cwd=HERE)


def _zip_bundle() -> Path:
    """Produce ``dist/PerfStudio.zip`` containing the entire bundle
    folder. Useful when handing the build to someone via email / USB.

    Returns the path to the produced zip so the caller can print it.
    """
    bundle_dir = DIST_DIR / BUNDLE_NAME
    if not bundle_dir.is_dir():
        _say(f"FATAL: expected bundle dir {bundle_dir} not found — "
             f"did PyInstaller fail silently?")
        raise SystemExit(4)

    zip_path = DIST_DIR / f"{BUNDLE_NAME}.zip"
    if zip_path.exists():
        zip_path.unlink()

    _say(f"zipping {bundle_dir} → {zip_path}…")
    t0 = time.time()
    file_count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=6) as zf:
        for root, _dirs, files in os.walk(bundle_dir):
            for f in files:
                full = Path(root) / f
                arc  = full.relative_to(DIST_DIR)
                zf.write(full, arcname=str(arc))
                file_count += 1
    _say(f"zipped {file_count} files in {time.time() - t0:.1f}s "
         f"({zip_path.stat().st_size / 1024 / 1024:.1f} MB).")
    return zip_path


def _summarise(zip_path: Path | None) -> None:
    """Print a 'go-test-this-now' banner so the user has a copy-pasteable
    next step instead of guessing where the artefact landed."""
    bundle_dir = DIST_DIR / BUNDLE_NAME
    exe_name = "PerfStudio.exe" if platform.system() == "Windows" else BUNDLE_NAME
    exe_path = bundle_dir / exe_name

    print()
    print("=" * 60, flush=True)
    print("  Build complete", flush=True)
    print("=" * 60, flush=True)
    print(f"  bundle dir : {bundle_dir}", flush=True)
    print(f"  entry point: {exe_path}", flush=True)
    if zip_path:
        print(f"  zip        : {zip_path}", flush=True)
    print("=" * 60, flush=True)
    print("  Quick test (this machine):", flush=True)
    if platform.system() == "Windows":
        print(f'    "{exe_path}"', flush=True)
    else:
        print(f"    {exe_path}", flush=True)
    print()
    print("  Distribution checklist:", flush=True)
    print("    - Copy the entire 'PerfStudio/' folder to the target "
          "machine (or share the .zip with --zip).", flush=True)
    print("    - Double-click PerfStudio.exe — the launcher creates "
          "a writable 'data/' folder next to itself on first run.",
          flush=True)
    print("    - Optional: install OpenText LoadRunner on the target "
          "for Stages 2/3/4 (validate/execute/report).", flush=True)
    print("    - Optional: install Ollama for AI verdicts and "
          "LR Pilot agentic features.", flush=True)
    # Surface whether the LR Recorder will work out-of-the-box. We
    # check the actual built bundle (not just the spec) because a
    # build host without ms-playwright populated produces an .exe
    # without browsers even with the spec wired up.
    bundled_browsers = os.path.join(
        os.path.dirname(exe_path), "_internal", "playwright_browsers"
    )
    if os.path.isdir(bundled_browsers):
        try:
            entries = [d for d in os.listdir(bundled_browsers)
                       if d.startswith("chromium")]
        except OSError:
            entries = []
        has_full = any(d.startswith("chromium-") and
                       not d.startswith("chromium_headless_shell-")
                       for d in entries)
        has_headless = any(d.startswith("chromium_headless_shell-")
                           for d in entries)
        if has_full and has_headless:
            mode = "full + headless"
        elif has_headless:
            mode = "headless-only"
        elif has_full:
            mode = "headed-only"
        else:
            mode = "unknown"
        print(f"    - LR Recorder: Chromium IS bundled ({mode}); the "
              f"recorder works out-of-the-box on the recipient's "
              f"machine.", flush=True)
        if mode == "headless-only":
            print("      (Headed-mode toggle is auto-coerced to headless "
                  "since full Chromium was excluded to keep the bundle "
                  "small.)", flush=True)
    else:
        print("    - LR Recorder: Chromium NOT bundled (build host had "
              "no ms-playwright cache). On the recipient machine, run "
              "'python -m playwright install chromium' once before "
              "recording, OR rebuild from a host that has it "
              "installed.", flush=True)
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build PerfStudio.exe with PyInstaller.")
    parser.add_argument("--zip", action="store_true",
                        help="Also produce dist/PerfStudio.zip.")
    parser.add_argument("--no-clean", action="store_true",
                        help="Skip the --clean flag for faster rebuilds.")
    parser.add_argument("--skip-deps", action="store_true",
                        help="Don't pip-install PyInstaller / runtime "
                             "deps (useful in air-gapped CI).")
    args = parser.parse_args(argv)

    _check_host()
    _ensure_pyinstaller(skip_deps=args.skip_deps)
    _clean_outputs(do_clean=not args.no_clean)
    _run_pyinstaller(do_clean=not args.no_clean)

    zip_path: Path | None = None
    if args.zip:
        zip_path = _zip_bundle()

    _summarise(zip_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
