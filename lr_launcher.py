"""Standalone executable entry point — produces a double-clickable
``PerfStudio.exe`` via PyInstaller.

Why this exists
---------------
Operators on field machines should NOT need to install Python, pip
packages, or anything else just to run the LR Runner / HAR-to-Locust /
LR Pilot tools. The build pipeline freezes this launcher into a single
folder (``dist/PerfStudio/PerfStudio.exe`` + sidecar ``_internal/``)
that anyone can copy onto a Windows box and double-click.

What the launcher does on every start-up
----------------------------------------
1. **Locates the writable data root.** When frozen, that's
   ``<exe_dir>/data/``. In dev mode (``python lr_launcher.py``) it's
   the repo root, so existing developer workflows stay byte-identical.
2. **Mirrors the bundled source tree** (``server.py``, ``static/``,
   ``tools/``) into the writable data root *the first time* the exe
   runs. Subsequent launches refresh code-only files but NEVER
   overwrite anything inside per-tool ``workspace/`` or ``outputs/``
   directories — that's the user's state (state.json, recorded
   scripts, results, library entries) and must persist across upgrades.
3. **Inserts the writable data root at the front of ``sys.path``** so
   every ``__file__`` for the bundled modules resolves to the writable
   mirror. This is what lets the existing path constants (which all
   pin themselves to ``os.path.dirname(__file__)``) keep working
   without any code change inside the tools packages.
4. **Picks a free port.** Default is 8000, but if it's taken the
   launcher walks 8001..8020 until it finds an unbound socket. The
   chosen port is printed to the console AND used for the browser
   tab.
5. **Auto-opens the browser** at ``http://127.0.0.1:<port>`` after a
   short delay so the server has time to bind. Tab opens in the user's
   default browser via :mod:`webbrowser`.
6. **Runs the server in the foreground** so the console window doubles
   as the live log; closing the console (or hitting Ctrl-C) shuts the
   server down cleanly via the existing ``atexit`` / signal handlers.

What this DOES NOT bundle (and why)
-----------------------------------
* **OpenText LoadRunner** (mdrv.exe / Wlrun.exe / analysisui.exe).
  Licensed software, multi-GB install — must be installed separately
  on the target Windows machine. The runner auto-detects it via
  ``Program Files`` probing or the ``LR_BIN`` env var. Stages 2/3/4
  show "skipped" in the UI on machines without LR.
* **Ollama** (LLM runtime + model weights). 5-10 GB per model, has
  its own installer + service. The launcher prints a one-line hint
  if Ollama isn't reachable on ``http://127.0.0.1:11434`` — the rest
  of the app keeps working, just without AI features.
* **Playwright Chromium**. Installed via
  ``python -m playwright install chromium`` after first run (the
  recorder UI tells the user where to click). Bundling it would add
  ~150 MB to every distribution; we'd rather keep the exe small.
"""

from __future__ import annotations

import os
import shutil
import socket
import sys
import threading
import time
import webbrowser
from typing import Optional


# ── Frozen / dev mode detection ───────────────────────────────────────────

def _is_frozen() -> bool:
    """True when running inside a PyInstaller bundle. Detects both
    --onedir and --onefile builds (``sys.frozen`` is set in both)."""
    return bool(getattr(sys, "frozen", False))


def _bundle_root() -> str:
    """Where PyInstaller stashed our bundled source tree.

    * ``--onefile``: extracted into a temp dir at startup, exposed as
      ``sys._MEIPASS``.
    * ``--onedir``:  same ``_MEIPASS`` attr points at
      ``<exe_dir>/_internal/`` since PyInstaller 6.0.

    In dev mode there's no bundle, so we return the directory holding
    this source file — i.e. the repo root.
    """
    if _is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass and os.path.isdir(meipass):
            return meipass
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _writable_data_root() -> str:
    """Stable, writable directory next to the executable. Used for:

    * The mirrored source tree (so ``__file__`` resolves to writable).
    * Per-tool workspace/, outputs/, library/ folders the tools
      already manage themselves.
    * state.json and runtime logs.

    In dev mode this is the repo root (so ``python lr_launcher.py``
    behaves identically to ``python server.py``).
    """
    if _is_frozen():
        return os.path.join(os.path.dirname(sys.executable), "data")
    return os.path.dirname(os.path.abspath(__file__))


# ── Source-tree mirroring (frozen mode only) ──────────────────────────────
#
# When frozen we ship the entire source tree as a *data* payload, not
# Python bytecode. That sounds wasteful but buys two big things:
#   1. The path constants in shared.py / lr_runner/shared.py / etc.
#      keep working unchanged — they walk ``os.path.dirname(__file__)``
#      and we mirror those files to a writable location, so they
#      resolve to writable paths.
#   2. Per-tool workspace/outputs directories the tools already carve
#      out (``tools/lr_runner/workspace/state.json`` etc.) end up
#      inside the user's data dir, so state survives across upgrades.

# Folders inside the bundled tree that hold USER STATE. We never
# overwrite files under these paths once they exist on disk —
# upgrading the .exe must NOT clobber a recorded scenario, a script
# library entry, or a saved state.json.
_USER_STATE_DIRS = ("workspace", "outputs", "reports", "library")

# Directories inside the bundle that should NOT be mirrored to the
# writable data root at all. Why we skip:
#   * playwright_browsers/ — 270+ MB of immutable Chromium binaries.
#     Copying them would double on-disk footprint for zero benefit
#     (we point ``PLAYWRIGHT_BROWSERS_PATH`` at the read-only bundle
#     copy already; nothing writes back here). Skipping saves ~270 MB
#     of disk + ~3-5s on first launch.
_BUNDLE_ONLY_DIRS = ("playwright_browsers",)


def _mirror_source_tree(*, src_root: str, dst_root: str) -> None:
    """Copy the bundled source tree into the writable data root.

    First-run behaviour:
        Every file under ``src_root`` gets copied verbatim.

    Subsequent runs:
        Code files (.py / .html / .css / .js / .json templates) are
        refreshed so users get the latest fixes when they replace the
        .exe. Files under any directory listed in :data:`_USER_STATE_DIRS`
        are NEVER touched — those are owned by the user.
    """
    os.makedirs(dst_root, exist_ok=True)

    # Walk the bundle. Skip the launcher itself (already loaded) and
    # the PyInstaller-internal ``_pyi``/``__pycache__`` clutter.
    for root, dirs, files in os.walk(src_root):
        rel = os.path.relpath(root, src_root)
        parts = [] if rel == "." else rel.split(os.sep)

        # Don't recurse into __pycache__ or PyInstaller internals.
        # Also skip bundle-only directories (immutable browser cache,
        # etc.) — at the bundle ROOT we drop the dir entirely; nested
        # directories with the same name aren't expected but the rule
        # is simple enough to apply uniformly.
        dirs[:] = [d for d in dirs
                   if d != "__pycache__"
                   and not d.startswith(".pyi")
                   and d != "_internal"
                   and d not in _BUNDLE_ONLY_DIRS]

        # If any path component is a user-state dir, treat the whole
        # subtree as "user owned": create the directory but copy
        # files only when missing.
        is_user_state = any(p in _USER_STATE_DIRS for p in parts)

        dst_dir = os.path.join(dst_root, rel) if rel != "." else dst_root
        os.makedirs(dst_dir, exist_ok=True)

        for f in files:
            src_path = os.path.join(root, f)
            dst_path = os.path.join(dst_dir, f)
            if is_user_state:
                # User state — never overwrite.
                if os.path.exists(dst_path):
                    continue
            try:
                shutil.copy2(src_path, dst_path)
            except OSError as exc:
                # Best-effort: on a locked file (rare, e.g. an editor
                # is open), log and keep going. Missing one file is
                # usually fine — Python will surface a clearer
                # ImportError if it actually mattered.
                print(f"[launcher] WARN: could not refresh {dst_path}: "
                      f"{exc!r}", flush=True)


def _wire_bundled_playwright_browsers() -> None:
    """Point Playwright at the Chromium binaries shipped inside the
    bundle so the LR Recorder works without ``playwright install``.

    Behaviour
    ---------
    * **Frozen + bundle has browsers** → set ``PLAYWRIGHT_BROWSERS_PATH``
      to ``<_internal>/playwright_browsers`` so every ``p.chromium.launch``
      resolves to the bundled Chromium. The recipient never needs to
      ``playwright install`` anything.
    * **Frozen + bundle is missing browsers** (built from a host with no
      ``ms-playwright`` cache) → leave the env var unset so Playwright
      falls back to its default lookup. The recorder will then surface a
      clean "browsers not installed" error instead of a confusing one
      pointing inside the bundle.
    * **Dev mode (``python lr_launcher.py``)** → no-op. Devs use their
      host's regular Playwright cache.

    Order matters
    -------------
    This MUST run BEFORE we import ``server.py`` (which transitively
    imports the recorder which imports playwright). Setting the env var
    after Playwright has been imported is a no-op for the running
    process — Playwright reads it at module load time. Hence the
    explicit early call from ``main()`` ahead of the server import.
    """
    if not _is_frozen():
        return
    bundle = _bundle_root()
    browsers_dir = os.path.join(bundle, "playwright_browsers")
    if not os.path.isdir(browsers_dir):
        # Bundled without browsers — likely the build host didn't have
        # ms-playwright populated. Don't poison the env var; let
        # Playwright fall back to its normal lookup so the user sees
        # the standard "Executable doesn't exist" error from
        # Playwright itself, which links to the install command.
        return
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = browsers_dir
    # Diagnostic: surface what we did so a curious user grepping the
    # console can see why Chromium "just works" without an install.
    print(f"[launcher] PLAYWRIGHT_BROWSERS_PATH -> {browsers_dir}",
          flush=True)


def _bootstrap_paths() -> str:
    """Set up the writable data root and put it at ``sys.path[0]``.

    Returns the data root so the caller can ``os.chdir`` into it (some
    tools resolve relative paths against the CWD, e.g. when shelling
    out to ``locust -f final_locust.py``).
    """
    data_root = _writable_data_root()
    if _is_frozen():
        _mirror_source_tree(src_root=_bundle_root(), dst_root=data_root)
    # Putting the writable root FIRST means our mirrored modules win
    # over anything PyInstaller might have stashed in its frozen
    # importer. This is crucial — without it, ``from tools.lr_runner
    # import shared`` would resolve to the read-only bundle copy and
    # ``shared.LR_RUNNER_WORKSPACE`` would point inside _MEIPASS.
    if data_root not in sys.path:
        sys.path.insert(0, data_root)
    return data_root


# ── Port selection ────────────────────────────────────────────────────────

def _find_free_port(preferred: int = 8000,
                    fallback_range: tuple[int, int] = (8001, 8020)
                    ) -> int:
    """Return a TCP port that's free for binding on 127.0.0.1.

    Tries the preferred port first (so the URL stays predictable
    across launches when nothing else is using it). Falls back to the
    inclusive range ``[fallback_range[0], fallback_range[1]]``.
    Raises :class:`RuntimeError` only if every candidate is taken,
    which would suggest something pathological.
    """
    candidates = [preferred] + list(range(fallback_range[0],
                                          fallback_range[1] + 1))
    for port in candidates:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError(
        f"No free port in range [{preferred}, {fallback_range[1]}] — "
        f"close one of the apps holding these ports and try again.")


# ── Browser auto-open ─────────────────────────────────────────────────────

def _open_browser_when_ready(url: str, *, max_wait_sec: float = 10.0,
                             poll_interval_sec: float = 0.25) -> None:
    """Wait until the server's port is accepting connections, then open
    the browser. Polling keeps the launch tight — we don't sleep a
    fixed 2 s "just in case" because cold-start can take 0.3 s on a
    fast box and 4 s on a tired laptop.

    Runs in a background daemon thread; failure to open the browser is
    not fatal — the URL is also printed to the console.
    """
    host, _, port_str = url.rsplit("/", 1)[-1].partition(":")
    if not port_str:
        # Fallback: parse from the full URL when host:port wasn't on
        # the last segment.
        from urllib.parse import urlparse
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 8000
    else:
        host = host or "127.0.0.1"
        try:
            port = int(port_str)
        except ValueError:
            port = 8000

    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            try:
                sock.connect((host, port))
                # Give the request handler one extra tick to settle
                # before we ask the browser for "/", which would
                # otherwise sometimes 500 with "module not yet loaded"
                # on very slow boxes.
                time.sleep(0.15)
                break
            except OSError:
                time.sleep(poll_interval_sec)
    try:
        webbrowser.open_new_tab(url)
    except Exception as exc:                       # pragma: no cover
        print(f"[launcher] could not auto-open browser: {exc!r}",
              flush=True)


# ── Optional sanity check: warn (don't fail) when external deps are absent
#
# We deliberately don't BLOCK startup on these checks — the tools
# pages already show "AI down" / "LR not detected" banners — but a
# console hint up front saves the user from clicking around looking
# for the cause.

def _warn_on_missing_optional_deps() -> None:
    """One-line hints printed to the console for missing AI / LR
    backends. Each check is wrapped in a broad except because the
    whole point is to be best-effort diagnostic — never crash."""
    # Ollama
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            try:
                sock.connect(("127.0.0.1", 11434))
                print("[launcher] OK: Ollama reachable on :11434 - "
                      "AI features enabled (local mode).", flush=True)
            except OSError:
                # No local Ollama. Two ways to enable AI:
                #   1. Install Ollama (private, free, but needs install
                #      + 4-7 GB model pull).
                #   2. Open the Pilot settings panel and switch to
                #      'Cloud (OpenAI-compatible)' with a BYOK key —
                #      works without any local install. Same with
                #      OpenRouter / Groq / Together AI / vLLM / etc.
                # Document both so the user picks based on their
                # privacy / convenience trade-off.
                print("[launcher] note: Ollama not running on :11434. "
                      "AI features have TWO ways to enable:", flush=True)
                print("[launcher]   (a) install Ollama "
                      "(https://ollama.com) and 'ollama serve', then "
                      "'ollama pull qwen2.5-coder:7b' for local mode, "
                      "OR", flush=True)
                print("[launcher]   (b) open the LR Pilot page -> "
                      "Settings -> AI provider -> 'Cloud "
                      "(OpenAI-compatible)' and paste a key from "
                      "OpenAI / OpenRouter / Groq for cloud mode "
                      "(no install).", flush=True)
                print("[launcher] Everything else still works without "
                      "either.", flush=True)
    except Exception:
        pass
    # LoadRunner — only relevant on Windows.
    if os.name == "nt":
        for root in (
            r"C:\Program Files\OpenText\LoadRunner",
            r"C:\Program Files\Micro Focus\LoadRunner",
            r"C:\Program Files (x86)\OpenText\LoadRunner",
            r"C:\Program Files (x86)\Micro Focus\LoadRunner",
        ):
            if os.path.isfile(os.path.join(root, "bin", "mdrv.exe")):
                print(f"[launcher] OK: LoadRunner detected at {root} — "
                      f"LR Runner Stages 2/3/4 enabled.", flush=True)
                break
            env_bin = os.environ.get("LR_BIN")
            if env_bin and os.path.isfile(os.path.join(env_bin, "mdrv.exe")):
                print(f"[launcher] OK: LoadRunner detected at {env_bin} "
                      f"(via LR_BIN) — LR Runner Stages 2/3/4 enabled.",
                      flush=True)
                break
        else:
            print("[launcher] note: LoadRunner not detected. The Locust "
                  "pipeline + LR Pilot still work; LR Runner Stages 2/3/4 "
                  "(validate/execute/report) need OpenText LoadRunner "
                  "installed locally. Set LR_BIN if you have a custom "
                  "install path.", flush=True)


# ── Main entry point ──────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> int:
    """Standalone launcher entry. Returns an exit code so PyInstaller
    can propagate it to the OS shell."""
    argv = list(argv if argv is not None else sys.argv[1:])

    # Allow ``--port N`` on the command line for users who want a
    # specific port even when frozen. Anything we don't understand is
    # silently ignored — we don't want a typo to crash the launcher.
    preferred_port = 8000
    for i, arg in enumerate(argv):
        if arg in ("--port", "-p") and i + 1 < len(argv):
            try:
                preferred_port = int(argv[i + 1])
            except ValueError:
                pass

    # Best-effort: switch stdout/stderr to UTF-8 so non-ASCII glyphs in
    # log lines (banner em-dashes, downstream tools' status arrows,
    # ANSI fallbacks etc.) don't crash the launcher when the recipient
    # pipes the output to a file or runs the exe under a service host
    # which defaults to cp1252. ``reconfigure`` is a no-op when the
    # encoding is already UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError):
            pass

    print("=" * 60, flush=True)
    print("  PerfStudio - performance testing suite", flush=True)
    print("  (HAR -> Locust + LoadRunner correlator + LR Runner +",
          flush=True)
    print("   LR Pilot agent + LR Recorder + LR API Builder)",
          flush=True)
    print("=" * 60, flush=True)
    print(f"  frozen     : {_is_frozen()}", flush=True)
    print(f"  bundle     : {_bundle_root()}", flush=True)
    print(f"  data root  : {_writable_data_root()}", flush=True)
    print("=" * 60, flush=True)

    # 0. Point Playwright at the bundled Chromium BEFORE anything
    #    that might transitively import playwright (server.py imports
    #    tools.lr_recorder.handlers which imports playwright). The env
    #    var has to be set at module-import time, not after — Playwright
    #    caches its browser lookup on first import.
    _wire_bundled_playwright_browsers()

    # 1. Mirror the source tree to the writable data root + sys.path
    #    has the writable copy first.
    data_root = _bootstrap_paths()
    # Some tools (locust subprocess) resolve relative paths against
    # the CWD; chdir into the data root so a frozen run produces the
    # same on-disk layout as a dev run.
    try:
        os.chdir(data_root)
    except OSError as exc:
        print(f"[launcher] WARN: could not chdir to {data_root}: "
              f"{exc!r}", flush=True)

    _warn_on_missing_optional_deps()

    # 2. Pick a free port.
    try:
        port = _find_free_port(preferred=preferred_port)
    except RuntimeError as exc:
        print(f"[launcher] FATAL: {exc}", flush=True)
        return 1
    if port != preferred_port:
        print(f"[launcher] note: port {preferred_port} was busy; "
              f"using {port} instead.", flush=True)

    url = f"http://127.0.0.1:{port}"

    # 3. Schedule the browser-open in a background thread so it can
    #    poll the socket while the server is starting up.
    threading.Thread(target=_open_browser_when_ready,
                     args=(url,), daemon=True).start()

    # 4. Import and run the server. Note the import happens AFTER
    #    bootstrap so it picks up the writable mirror of server.py.
    try:
        import server  # type: ignore[import-not-found]
    except ImportError as exc:
        print(f"[launcher] FATAL: could not import server.py "
              f"({exc!r}). Is the bundle complete?", flush=True)
        return 2

    print(f"[launcher] opening {url} once the server is ready…",
          flush=True)
    try:
        server.run_server(host="127.0.0.1", port=port)
    except KeyboardInterrupt:
        print("[launcher] keyboard interrupt — shutting down.",
              flush=True)
        return 0
    except SystemExit as se:
        return int(se.code) if isinstance(se.code, int) else 0
    except Exception as exc:                       # pragma: no cover
        import traceback
        traceback.print_exc()
        print(f"[launcher] FATAL: server crashed: {exc!r}", flush=True)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
