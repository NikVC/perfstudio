# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for ``PerfStudio.exe``.

This spec produces a ``--onedir`` build:

    dist/PerfStudio/
        PerfStudio.exe
        _internal/
            (Python runtime + bundled libs + the source tree)

We deliberately **do not** use ``--onefile`` because:

* The app reads & writes its own workspace folders (state.json,
  scripts library, results, logs). With ``--onefile`` the bundle is
  re-extracted to a temp dir on every launch, which is slow, breaks
  Windows Defender heuristics on locked-down corporate boxes, and
  makes "where do I look at the log files?" harder than it needs to
  be.
* ``--onedir`` ships as a folder you can zip up; users still
  double-click ``PerfStudio.exe`` exactly the same way.

Build it with:

    python build_exe.py

or directly:

    pyinstaller lr_launcher.spec --noconfirm --clean

The launcher (lr_launcher.py) handles the runtime concern of mirroring
the bundled source tree to a writable ``data/`` folder next to the
exe so per-tool ``workspace/`` directories survive across launches.
"""

from PyInstaller.utils.hooks import collect_submodules, collect_data_files
import os

# ── Source tree to bundle as DATA (not bytecode) ──────────────────────────
#
# We ship the .py files verbatim because the launcher needs to mirror
# them to a writable location and import from there. PyInstaller would
# normally compile to .pyc inside its archive, but that prevents the
# mirror trick we rely on for path-relative state directories.

# (src_path, dest_dir_inside_bundle)
_DATAS = [
    ("server.py",                 "."),
    ("requirements.txt",          "."),
    ("README.md",                 "."),
    ("static",                    "static"),
    ("tools",                     "tools"),
]

# ── Filter out any per-tool workspace/outputs files from the bundle ─────
#
# Those are runtime state — bundling a developer's local state.json
# would (a) bloat the exe, (b) leak any in-flight test data into the
# distribution, and (c) confuse first-run UX because the launcher
# treats existing files in user-state dirs as sacrosanct.
#
# We also skip ``__pycache__`` and ``.pyc`` files because the launcher
# imports from the writable mirror, not from compiled caches.

def _expand_data_tree(src: str, dst: str) -> list[tuple[str, str]]:
    """Walk ``src`` and produce a list of (file, dest_subdir) tuples
    that PyInstaller's ``datas`` list expects, applying our
    workspace/__pycache__/.pyc exclusion rules along the way."""
    out: list[tuple[str, str]] = []
    if os.path.isfile(src):
        out.append((src, dst))
        return out
    for root, dirs, files in os.walk(src):
        # Hard-skip volatile / generated folders.
        dirs[:] = [d for d in dirs
                   if d not in ("__pycache__", ".pytest_cache",
                                ".vscode", ".idea")
                   and not d.endswith(".egg-info")]
        # Compute the destination subdir relative to the spec layout.
        rel = os.path.relpath(root, src)
        rel = "" if rel == "." else rel
        dst_subdir = os.path.join(dst, rel) if rel else dst
        for f in files:
            if f.endswith((".pyc", ".pyo")):
                continue
            # Don't bundle a developer's in-flight state — the user's
            # first run starts with a clean workspace.
            full = os.path.join(root, f)
            parts = os.path.relpath(full, src).split(os.sep)
            # User-state directories — never ship a developer's
            # runtime data with the .exe.
            #   * workspace / outputs / reports / library — per-tool
            #     dirs every tool already manages.
            #   * history — LR Runner's saved past test runs.
            #   * sessions — LR Pilot's saved agentic session
            #     transcripts (privacy: contains URLs / steps / API
            #     keys the dev was testing locally).
            # NOTE: we do NOT exclude ``state`` (the parent folder of
            # ``state/sessions/``) because LR Pilot ships its
            # ``state/settings.json`` as a default config that the
            # runtime needs at first launch. We exclude only the
            # privacy-sensitive ``state.json`` files individually.
            if any(p in ("workspace", "outputs", "reports", "library",
                          "history", "sessions")
                   for p in parts):
                continue
            # ``state.json`` files anywhere in the tree are per-user
            # runtime state — bundling a dev's state.json would
            # confuse the recipient's first-run UX (resumed wizards,
            # half-finished pipelines, etc.). ``settings.json`` is
            # explicitly KEPT because tools (lr_pilot in particular)
            # use it as a first-run default.
            if f == "state.json":
                continue
            out.append((full, dst_subdir))
    return out


datas: list[tuple[str, str]] = []
for src, dst in _DATAS:
    datas.extend(_expand_data_tree(src, dst))


# ── Playwright browser cache (Chromium) ──────────────────────────────────
#
# Bundling the Chromium binaries is what makes the LR Recorder work on a
# fresh recipient machine without them having to run
# ``python -m playwright install chromium``. The launcher (``_bundle_root``
# at runtime) sets ``PLAYWRIGHT_BROWSERS_PATH`` to point inside this
# bundled cache so Playwright skips its on-disk lookup entirely.
#
# What we ship vs. what we skip
# -----------------------------
# Build host's local Playwright cache lives at ``%LOCALAPPDATA%/ms-playwright``.
# We copy ONLY the dirs the recorder actually needs:
#
#   ✅ chromium_headless_shell-XXXX/  (~267 MB) — variant Playwright uses
#                                                 when ``headless=True``
#                                                 (the recorder default)
#   ✅ ffmpeg-XXXX/                   (~3 MB)  — used when ``record_video=True``
#   ✅ winldd-XXXX/                   (~0.2 MB) — Windows DLL helper
#
#   ❌ chromium-XXXX (~412 MB)        — full Chromium needed for
#                                       ``headless=False``; explicitly skipped
#                                       to keep the bundle ~545 MB instead of
#                                       ~820 MB. The recorder coerces a UI
#                                       request for ``headless=False`` to
#                                       ``True`` when running on a
#                                       headless-only bundle (see
#                                       ``playwright_runner.py``).
#   ❌ firefox-XXXX, webkit-XXXX (~490 MB combined) — recorder is hard-coded
#                                                     to ``p.chromium.launch``
#   ❌ .links / .settings — runtime metadata Playwright regenerates as needed
#
# Total bundle weight: ~140 MB (Python + tools) → ~545 MB (with headless
# Chromium only). Yes, still chunky — but the alternative is a recipient
# who has to install Python AND run ``playwright install`` before they
# can record. The whole point of the .exe is to avoid those steps.
#
# If the build host doesn't have ``ms-playwright`` populated, we print a
# loud warning and ship the slim bundle anyway — the spec stays buildable
# on bare-metal CI, but the resulting .exe won't be able to record. Run
# ``python -m playwright install chromium`` first to get the full bundle.

def _collect_playwright_browsers() -> list[tuple[str, str]]:
    """Walk the build host's Playwright browser cache and add the
    Chromium-family binaries to the bundle datas list. Returns
    ``(src_file, dst_subdir_inside_bundle)`` tuples.

    Keep prefixes
    -------------
    Anything starting with one of ``KEEP_PREFIXES`` survives. Everything
    else (firefox, webkit, .links, .settings) is dropped. We match by
    prefix instead of exact name so the spec keeps working as Playwright
    bumps its browser revisions (chromium-1223 → chromium-1234 → …).

    Bundle layout
    -------------
    Files land at ``<bundle>/playwright_browsers/<browser_dir>/<rel_path>``.
    The launcher points ``PLAYWRIGHT_BROWSERS_PATH`` at
    ``<bundle>/playwright_browsers``. Playwright then resolves binaries
    using its existing per-browser-dir convention (e.g.
    ``<browsers_path>/chromium-1223/chrome-win/chrome.exe``).
    """
    out: list[tuple[str, str]] = []
    cache = os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright")
    if not os.path.isdir(cache):
        print("[spec] WARNING: %LOCALAPPDATA%\\ms-playwright not found — "
              "skipping Playwright browser bundle.")
        print("[spec]          Run: python -m playwright install chromium")
        print("[spec]          before re-running build_exe.py to enable "
              "the recorder out-of-the-box.")
        return out

    # Headless-only bundle: ship the smaller ``chromium_headless_shell``
    # variant Playwright picks when ``headless=True``. The recorder's
    # default is headless, and a runtime guard in
    # ``playwright_runner.py`` coerces ``headless=False`` requests back
    # to True when the bundle lacks full Chromium. To re-enable headed
    # recording in the .exe, add ``"chromium-"`` to the tuple below and
    # rebuild.
    KEEP_PREFIXES = (
        "chromium_headless_shell-",
        "ffmpeg-",
        "winldd-",
    )
    bundled_count = 0
    skipped: list[str] = []
    for entry in sorted(os.listdir(cache)):
        if not entry.startswith(KEEP_PREFIXES):
            skipped.append(entry)
            continue
        src_dir = os.path.join(cache, entry)
        if not os.path.isdir(src_dir):
            continue
        for root, _dirs, files in os.walk(src_dir):
            rel = os.path.relpath(root, src_dir)
            for f in files:
                full = os.path.join(root, f)
                # Inside-the-bundle subdir mirrors the cache layout —
                # Playwright walks it the same way it walks the user's
                # ``%LOCALAPPDATA%/ms-playwright``.
                dst_subdir = os.path.join("playwright_browsers", entry)
                if rel and rel != ".":
                    dst_subdir = os.path.join(dst_subdir, rel)
                out.append((full, dst_subdir))
                bundled_count += 1

    print(f"[spec] Playwright: bundling {bundled_count} files from "
          f"{cache}")
    if skipped:
        print(f"[spec] Playwright: skipped (firefox/webkit/metadata): "
              f"{', '.join(skipped)}")
    return out


datas.extend(_collect_playwright_browsers())

# ── Hidden imports ────────────────────────────────────────────────────────
#
# PyInstaller's static analyser misses a few things we know we need:
#
# * Per-tool subpackages discovered via ``importlib`` at runtime
#   (server.py imports several optional handlers wrapped in try/except
#   so the analyser flags them as "maybe unused" and drops them).
# * Locust internals — locust uses gevent + dynamic imports
#   ("locust.user.users" etc.) that PyInstaller doesn't follow without
#   help.
# * Standard-library modules referenced only by string (e.g.
#   ``http.server``, ``urllib.request``) are normally fine; we still
#   list them for clarity.

hiddenimports: list[str] = []
hiddenimports += collect_submodules("tools")
hiddenimports += collect_submodules("locust")
hiddenimports += [
    # Stdlib bits that some tools poke at by name.
    "http.server",
    "http.client",
    "urllib.request",
    "urllib.parse",
    "urllib.error",
    "configparser",
    "html.parser",
    "xml.etree.ElementTree",
    "xml.parsers.expat",
    "csv",
    "zipfile",
    "tarfile",
    "uuid",
    "base64",
    "secrets",
    "socketserver",
    # Optional 3rd-party that's listed in requirements.txt — only
    # bundled if the build host has them installed.
]
# Only pull in playwright when it's installed — it's optional at
# runtime (only the recorder uses it) and dragging it in unconditionally
# would force the build host to have it.
try:
    import playwright  # noqa: F401
    hiddenimports += collect_submodules("playwright")
    datas += collect_data_files("playwright")
except ImportError:
    pass

# Same story for curl_cffi — used only when impersonation is enabled.
try:
    import curl_cffi  # noqa: F401
    hiddenimports += collect_submodules("curl_cffi")
    datas += collect_data_files("curl_cffi")
except ImportError:
    pass


# ── Excludes — keep the bundle slim ───────────────────────────────────────
#
# Locust pulls in a lot of optional integrations (Flask, FastAPI in
# some versions) that we don't use from the launcher itself. The
# subprocess that actually runs the load test reaches for them on its
# own, so we shouldn't strip locust internals — but we CAN strip the
# heavy test runners and dev tooling that PyInstaller would otherwise
# package up.

excludes = [
    "tkinter",          # No GUI — saves ~25 MB
    "unittest",         # We ship custom smoke tests, not pytest
    "pytest",
    "pip",              # Frozen exe doesn't need pip at runtime
    "setuptools",
    "wheel",
    "IPython",
    "ipykernel",
    "notebook",
    "matplotlib",
    "numpy",            # Not used directly; locust pulls geventhttpclient
                        # which doesn't need numpy
    "pandas",
    "scipy",
    "PIL",
    "PyQt5", "PyQt6", "PySide2", "PySide6",
]


# ── Build graph ───────────────────────────────────────────────────────────

block_cipher = None  # No bytecode obfuscation; we ship .py as data anyway.

a = Analysis(
    ["lr_launcher.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PerfStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,           # UPX often triggers Windows Defender; not worth it
    console=True,        # Keep the console — server logs go there + Ctrl-C works
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # icon="path/to/icon.ico",   # Add when you have a brand asset
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="PerfStudio",
)
