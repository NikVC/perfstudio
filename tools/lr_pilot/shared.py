"""Paths, defaults, and dir helpers for the LR Pilot package.

Every other module in the package reads its filesystem layout from
here so a future relocation (e.g. moving sessions to a SQLite DB)
only requires touching one file.

Isolation rules
---------------
* Everything LR Pilot writes goes under ``tools/lr_pilot/``.
* We never write under ``tools/lr_agent/``, ``tools/lr_runner/``, etc.
  When we need to *read* those tools' state we import their shared
  modules and call their loaders — so the existing pipeline keeps
  full ownership of its own files.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

# ── Filesystem layout ─────────────────────────────────────────────────────
HERE             = Path(__file__).resolve().parent
LR_PILOT_ROOT    = HERE
LR_PILOT_STATIC  = HERE / "static"
LR_PILOT_STATE   = HERE / "state"            # per-tool runtime state
LR_PILOT_SESSIONS = LR_PILOT_STATE / "sessions"   # one JSON per chat session

# Single rolling settings file (provider choice, default model, etc.).
SETTINGS_FILE = LR_PILOT_STATE / "settings.json"


def ensure_lr_pilot_dirs() -> None:
    """Create every directory the package writes to. Called by the
    server's startup hook (``server.ensure_dirs``). Idempotent."""
    for d in (LR_PILOT_STATE, LR_PILOT_SESSIONS, LR_PILOT_STATIC):
        d.mkdir(parents=True, exist_ok=True)


# ── Defaults ─────────────────────────────────────────────────────────────
# We read OLLAMA_HOST from the same env var the existing ai_assistant
# package uses, so users only configure one place. We keep our own
# DEFAULT_MODEL because Pilot wants a model that supports tool-calling
# (the existing assistant uses qwen2.5-coder:7b for short JSON answers,
# which works fine for variable-naming but is not what we want for an
# agent loop).
DEFAULT_OLLAMA_HOST = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")

# Tool-calling on Ollama works best with instruct-tuned chat models that
# have been trained on function-calling. Reasonable defaults, fall back
# to whatever's installed:
#   * llama3.1:8b     — broadly available, good tool calls
#   * qwen2.5:7b      — strong tool calls, smaller memory footprint
#   * qwen2.5-coder:7b — already preloaded for the existing assistant
# The user can override via env or via the /pilot/settings endpoint.
DEFAULT_MODEL = os.environ.get("LR_PILOT_MODEL", "llama3.1:8b")

# How long a single chat-turn (one /api/chat call) is allowed to run
# before we abort. The whole ReAct loop has a separate hard ceiling
# defined in planner.py.
#
# Why 240 s by default
# --------------------
# * Cold-start cost: when the Ollama daemon hasn't served this model in
#   ``OLLAMA_KEEP_ALIVE`` minutes (default 5), the first /api/chat call
#   also has to load the weights from disk into RAM/VRAM. On a typical
#   laptop that's 20–60 s for a 7 B model before inference even starts.
# * Inference cost: with the full LR Pilot system prompt + 27 tool
#   schemas + the user's message, generating a tool-call response takes
#   another 10–40 s on consumer GPUs / CPU-only machines.
# * Total cold-start budget: ~30–100 s, comfortably inside 240 s, with
#   room for slow disks / older hardware.
# * Warm follow-ups stay snappy: the timeout doesn't slow them down.
#
# Set ``LR_PILOT_TURN_TIMEOUT_SEC`` to override, or change "Turn timeout"
# in the Pilot settings dialog (saved to ``state/settings.json``).
DEFAULT_TURN_TIMEOUT_SEC = float(os.environ.get("LR_PILOT_TURN_TIMEOUT_SEC", "240"))

# Per-recv stall window for streaming chat (Phase 3d).
#
# How this differs from DEFAULT_TURN_TIMEOUT_SEC
# ----------------------------------------------
# DEFAULT_TURN_TIMEOUT_SEC is the OVERALL budget for one /api/chat call
# — "the model is allowed to keep generating for at most this long
# before we give up". With streaming enabled, a healthy generation
# emits a chunk every <100 ms — so on a working setup we never come
# anywhere near this cap.
#
# DEFAULT_STALL_TIMEOUT_SEC, by contrast, is the per-chunk silence
# budget — "we tolerate at most this many seconds of zero bytes from
# the daemon before we conclude the connection is dead". This is
# exactly what fires on the failure mode the user kept hitting
# pre-Phase-3d:
#
#   * stream=False mode: ZERO bytes for the entire generation, so an
#     intermediate proxy / VPN / antivirus closes the idle connection
#     after ~9 minutes regardless of the timeout knob you set.
#   * Now that we stream, that "9 min of silence" never happens —
#     tokens flow continuously, the connection stays warm, and the
#     stall window only fires when something is genuinely broken
#     (daemon hung, OOM, network cut).
#
# Default 120 s is generous: enough for a cold-load first chunk on a
# slow CPU machine, snappy enough to surface a dead connection
# without the user wondering for 9 minutes. Override with
# ``LR_PILOT_STALL_TIMEOUT_SEC`` or in the Settings modal.
DEFAULT_STALL_TIMEOUT_SEC = float(os.environ.get("LR_PILOT_STALL_TIMEOUT_SEC", "120"))

# Phase-1 hard ceiling on tool-call turns. The LLM gets at most this
# many "decide a skill, run it" iterations before we cut it off and
# ask it to summarise. Keeps a confused model from pinging the
# pipeline forever.
DEFAULT_MAX_TURNS = int(os.environ.get("LR_PILOT_MAX_TURNS", "8"))


# ── Common helpers ───────────────────────────────────────────────────────
def now_iso() -> str:
    """ISO-8601 UTC timestamp suitable for JSON (uses ``Z`` suffix)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_session_id() -> str:
    """A short, sortable session id: ``<unix_ts>-<uuid4-hex[:8]>``.

    The leading timestamp lets ``ls`` show the newest session first
    without needing to read each file's mtime.
    """
    return f"{int(time.time())}-{uuid.uuid4().hex[:8]}"


def load_settings() -> dict:
    """Read ``settings.json`` if present; return defaults otherwise.

    Defaults are intentionally picked so a fresh install Just Works
    against a stock Ollama (port 11434, llama3.1:8b — the most common
    locally-available tool-calling model).
    """
    defaults = {
        "provider":   "ollama",
        "model":      DEFAULT_MODEL,
        "host":       DEFAULT_OLLAMA_HOST,
        # Cloud / OpenAI-compatible BYOK config.
        # ``provider="openai"`` activates the cloud path; until then
        # these stay empty and the agent uses local Ollama exactly
        # like before. ``api_base`` defaults to OpenAI's URL but any
        # OpenAI-compatible endpoint works (OpenRouter, Groq,
        # Together AI, vLLM, LM Studio, …).  ``cloud_model`` is
        # tracked separately from ``model`` so a user can keep their
        # local Ollama model selection AND a cloud model selection
        # simultaneously, switching between providers without losing
        # either configuration.
        "api_key":    "",
        "api_base":   "https://api.openai.com/v1",
        "cloud_model": "gpt-4o-mini",
        "max_turns":  DEFAULT_MAX_TURNS,
        "turn_timeout_sec":  DEFAULT_TURN_TIMEOUT_SEC,
        "stall_timeout_sec": DEFAULT_STALL_TIMEOUT_SEC,
        # Confirmation gate: when True, the planner will only execute a
        # skill flagged ``mutating=True`` after the user explicitly
        # confirms via /pilot/confirm. Phase 1 leaves this on by default
        # so kill_pid / kill_all never fire without a user click.
        "require_confirm_for_writes": True,
        # Persona identifier — drives which voice / discipline block
        # the planner inserts at the top of the system prompt. Valid
        # keys live in :mod:`tools.lr_pilot.personas` (PERSONAS dict).
        # Default is the senior-engineer voice — opinionated,
        # evidence-first, percentile-aware. Users who prefer terse
        # answers can switch to "concise"; users learning perf testing
        # can switch to "coach". Unknown values silently fall back to
        # the default so a typo can never wedge chat.
        "persona":    "performance_expert",
    }
    if not SETTINGS_FILE.exists():
        return defaults
    try:
        loaded = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return defaults
    if not isinstance(loaded, dict):
        return defaults
    merged = dict(defaults)
    merged.update({k: v for k, v in loaded.items() if v is not None})
    return merged


def save_settings(settings: dict) -> None:
    """Persist a settings dict atomically (write-temp, rename)."""
    ensure_lr_pilot_dirs()
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


# ── Model fallback ───────────────────────────────────────────────────────
# Ollama is BYO-model: nothing's installed by default. If the user just
# ran ``ollama pull qwen2.5-coder:7b`` for the existing AI Assistant
# but never grabbed our default, the first /api/chat call dies with
# "model 'llama3.1:8b' not found, try pulling it first". That's a
# terrible first impression — auto-pick the best installed alternative
# so the agent Just Works.
#
# Preference order is tuned for tool-calling quality on Ollama:
# - qwen2.5(:7b/:14b/:32b/-coder:7b) — strongest tool calls in the
#   ≤14 B class, and we know the assistant already pulled the coder
#   variant for the verdict node.
# - qwen3 family — newer, also tool-friendly.
# - llama3.1(:8b/:70b) — Meta's tool-tuned chat model.
# - llama3.2(:3b/:8b) — smaller but supports tools.
# - mistral / mixtral / phi-3 — last resort, tool support is hit-and-miss.
# Anything else: we still pick *something* so chat works at all,
# the user just gets a warning that quality may suffer.
_MODEL_PREFERENCE = (
    "qwen2.5",
    "qwen3",
    "llama3.1",
    "llama3.2",
    "mistral",
    "mixtral",
    "phi3",
)


def pick_best_installed_model(installed: list[str],
                              prefer: str | None = None) -> str | None:
    """Return the best model from ``installed`` for a tool-calling agent.

    * If ``prefer`` is given AND is installed verbatim, return it.
    * Otherwise iterate :data:`_MODEL_PREFERENCE` in order and return
      the first installed model whose name *contains* the family slug.
    * If nothing matches, return the first installed model so chat
      can at least *try*. Returns ``None`` if the list is empty.
    """
    if not installed:
        return None
    if prefer and prefer in installed:
        return prefer
    for slug in _MODEL_PREFERENCE:
        for name in installed:
            if slug in (name or "").lower():
                return name
    return installed[0]
