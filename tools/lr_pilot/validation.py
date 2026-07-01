"""Backend-neutral argument coercion + validation for LR Pilot skills.

Why this exists
---------------
The LLM is *trusted* by the JSON schema we ship in each ``ToolSpec``,
but in practice small models (and even large ones under quantisation)
emit malformed argument values constantly. The most common shapes:

* ``vusers="5"``      — int as string
* ``vusers=true``     — bool where int expected
* ``vusers=-1``       — out-of-range int
* ``ramp_up_sec=null``— null where number expected
* ``execution_mode="HEADLESS"`` — case-mangled enum
* ``sla={"p95_ms":"500"}`` — nested int as string
* ``vusers=5, scenario={"vusers": 50}`` — duplicate keys at two levels

If we forward those untouched into the Runner / Agent / (soon) Locust
backends, the user gets a 30-line stack trace from the wrong layer.
This module catches them at the Pilot boundary and returns a clean
``{"ok": False, "error": "..."}`` envelope the LLM can recover from.

Design rules
------------
* **No backend imports.** This module is plain stdlib. The same
  helpers will be used by the LR skills today and the Locust skills
  in Phase 3b.
* **Coerce before validate.** ``"5"`` → ``5`` is friendly; ``-1`` →
  hard-error is correct. We do both in :func:`coerce_int` /
  :func:`coerce_float`.
* **Pin defaults at the spec level, not here.** This module's job is
  to refuse garbage, not to invent values. If the LLM omits a field,
  we hand a None back to the caller — let the backend's own defaults
  apply (or let the system prompt's "scenario-parameter discipline"
  rule force the LLM to fill it in).
* **All errors are user-readable.** No "TypeError: ..." leaks.
"""

from __future__ import annotations

from typing import Any


# ── Sentinel error envelope ──────────────────────────────────────────────
class ArgError(Exception):
    """Raised by helpers when a value can't be coerced or violates a rule.

    Skills catch this and return ``{"ok": False, "error": str(exc)}``,
    which lands in the LLM's tool-result message and lets it retry
    with a corrected value next turn.
    """


# ── Primitive coercers ───────────────────────────────────────────────────
def coerce_int(
    value: Any,
    *,
    field: str,
    minimum: int | None = None,
    maximum: int | None = None,
    allow_none: bool = True,
) -> int | None:
    """Coerce ``value`` to an int and bounds-check it.

    Accepts: ints, floats whose value is integer (e.g. ``5.0``),
    digit-only strings, and ``None`` (when ``allow_none``). Anything
    else raises :class:`ArgError`.
    """
    if value is None:
        if allow_none:
            return None
        raise ArgError(f"{field!r} is required.")
    # Reject bools BEFORE the int check — Python treats True/False as
    # ints and would silently coerce them to 1/0. That's almost never
    # what the LLM meant when it emitted ``vusers: true``.
    if isinstance(value, bool):
        raise ArgError(f"{field!r} must be an integer, got a boolean ({value!r}).")
    if isinstance(value, int):
        out = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise ArgError(
                f"{field!r} must be a whole integer, got {value!r}."
            )
        out = int(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            if allow_none:
                return None
            raise ArgError(f"{field!r} is required.")
        try:
            # Allow ``"5"`` and ``"5.0"``; reject ``"5e3"`` because the
            # LLM rarely means scientific notation in this domain and
            # accepting it tends to mask typos.
            if "." in s:
                f = float(s)
                if not f.is_integer():
                    raise ArgError(
                        f"{field!r} must be a whole integer, got {value!r}."
                    )
                out = int(f)
            else:
                out = int(s, 10)
        except ValueError:
            raise ArgError(
                f"{field!r} must be an integer, got {value!r}."
            )
    else:
        raise ArgError(
            f"{field!r} must be an integer, got {type(value).__name__}."
        )
    if minimum is not None and out < minimum:
        raise ArgError(f"{field!r} must be ≥ {minimum}, got {out}.")
    if maximum is not None and out > maximum:
        raise ArgError(f"{field!r} must be ≤ {maximum}, got {out}.")
    return out


def coerce_float(
    value: Any,
    *,
    field: str,
    minimum: float | None = None,
    maximum: float | None = None,
    allow_none: bool = True,
) -> float | None:
    """Coerce ``value`` to a float and bounds-check it."""
    if value is None:
        if allow_none:
            return None
        raise ArgError(f"{field!r} is required.")
    if isinstance(value, bool):
        raise ArgError(f"{field!r} must be a number, got a boolean ({value!r}).")
    if isinstance(value, (int, float)):
        out = float(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            if allow_none:
                return None
            raise ArgError(f"{field!r} is required.")
        try:
            out = float(s)
        except ValueError:
            raise ArgError(
                f"{field!r} must be a number, got {value!r}."
            )
    else:
        raise ArgError(
            f"{field!r} must be a number, got {type(value).__name__}."
        )
    if minimum is not None and out < minimum:
        raise ArgError(f"{field!r} must be ≥ {minimum}, got {out}.")
    if maximum is not None and out > maximum:
        raise ArgError(f"{field!r} must be ≤ {maximum}, got {out}.")
    return out


def coerce_enum(
    value: Any,
    *,
    field: str,
    choices: tuple[str, ...],
    allow_none: bool = True,
    case_insensitive: bool = True,
) -> str | None:
    """Coerce ``value`` to one of ``choices``.

    With ``case_insensitive`` (the default) we normalise the LLM's
    quirks — ``"HEADLESS"``, ``"Headless"``, ``" headless "`` all
    become ``"headless"``. The canonical-case version from
    ``choices`` is what we return.
    """
    if value is None:
        if allow_none:
            return None
        raise ArgError(f"{field!r} is required.")
    if not isinstance(value, str):
        raise ArgError(
            f"{field!r} must be one of {list(choices)}, got "
            f"{type(value).__name__}."
        )
    cand = value.strip()
    if not cand:
        if allow_none:
            return None
        raise ArgError(f"{field!r} is required.")
    if case_insensitive:
        cand_l = cand.lower()
        for c in choices:
            if c.lower() == cand_l:
                return c
    elif cand in choices:
        return cand
    raise ArgError(
        f"{field!r} must be one of {list(choices)}, got {value!r}."
    )


def coerce_bool(
    value: Any,
    *,
    field: str,
    default: bool | None = None,
) -> bool | None:
    """Coerce ``value`` to a bool. Accepts the typical LLM-emitted shapes:
    real bools, ``"true"``/``"false"`` (any case), ``"yes"``/``"no"``,
    ``1``/``0``.
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
        raise ArgError(f"{field!r} must be a boolean, got {value!r}.")
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "yes", "y", "1", "on"):
            return True
        if s in ("false", "no", "n", "0", "off"):
            return False
        if not s:
            return default
    raise ArgError(f"{field!r} must be a boolean, got {value!r}.")


# ── Composite validators (PE-domain) ─────────────────────────────────────
# These are the shapes Pilot skills use most often. They live HERE (and
# not in ``skills.py``) so the upcoming Locust skills reuse them
# verbatim — the LR Runner and Locust both have a "scenario" concept
# with the same logical knobs (vusers, ramp, duration, pacing).

# Inclusive bounds. We refuse loads outside these on the Pilot boundary
# even if the underlying backend would accept them — most "LLM hallucinated
# 100000 vusers" failures happen at this layer. The user can still drive
# extreme values directly via the LR Pipeline UI; Pilot stays sensible.
SCENARIO_LIMITS: dict[str, tuple[int, int]] = {
    "vusers":         (1,      1000),
    "ramp_up_sec":    (0,    24*3600),
    "duration_sec":   (5,    24*3600),     # 5s minimum so we never run a 0-second test
    "ramp_down_sec":  (0,    24*3600),
    "pacing_sec":     (0,        600),
    "iterations":     (0,    1_000_000),
}

# Enums must match what the underlying backend accepts. Pin the LR
# Runner / Agent values here — the upcoming Locust skills will get
# their own enum tuples (Locust uses wait_time functions, not a
# think_time_mode enum).
EXECUTION_MODES   = ("headless", "wlrun")
THINK_TIME_MODES  = ("as_recorded", "ignore", "random")
LOG_LEVELS        = ("disabled", "brief", "extended")
APPLY_MODES       = ("propose", "auto_apply_safe", "auto_apply")
SCRIPT_SOURCES    = ("recorded", "uploaded", "upload", "last_correlated")


def coerce_scenario(args: dict[str, Any]) -> dict[str, Any]:
    """Coerce + validate a scenario block.

    Accepts a flat dict OR a dict with a nested ``"scenario": {...}``
    sub-block (the agent's on-disk shape). Returns a flat dict with
    ONLY validated, typed fields — extras are silently dropped so the
    LLM can't smuggle unsupported keys past us.
    """
    flat: dict[str, Any] = {}
    if isinstance(args.get("scenario"), dict):
        flat.update(args["scenario"])
    for k, v in args.items():
        if k == "scenario":
            continue
        flat[k] = v

    out: dict[str, Any] = {}
    for key, (lo, hi) in SCENARIO_LIMITS.items():
        if key in flat:
            out[key] = coerce_int(
                flat[key], field=key, minimum=lo, maximum=hi,
            )
            if out[key] is None:
                # The LLM passed ``"" / null`` — drop it so backend
                # defaults apply. Don't shadow a saved value.
                out.pop(key)

    if "execution_mode" in flat:
        v = coerce_enum(flat["execution_mode"], field="execution_mode",
                        choices=EXECUTION_MODES)
        if v is not None:
            out["execution_mode"] = v
    if "think_time_mode" in flat:
        v = coerce_enum(flat["think_time_mode"], field="think_time_mode",
                        choices=THINK_TIME_MODES)
        if v is not None:
            out["think_time_mode"] = v
    if "log_level" in flat:
        v = coerce_enum(flat["log_level"], field="log_level",
                        choices=LOG_LEVELS)
        if v is not None:
            out["log_level"] = v
    if "apply_mode" in flat:
        v = coerce_enum(flat["apply_mode"], field="apply_mode",
                        choices=APPLY_MODES)
        if v is not None:
            out["apply_mode"] = v
    if "script_source" in flat:
        v = coerce_enum(flat["script_source"], field="script_source",
                        choices=SCRIPT_SOURCES)
        if v is not None:
            out["script_source"] = v
    # Free-text strings — accept verbatim (we don't second-guess
    # whether 'LG-01' is a valid load generator name; the backend
    # decides). But strip and reject empties.
    for free in ("scenario_name", "load_generator"):
        if free in flat and flat[free] is not None:
            s = str(flat[free]).strip()
            if s:
                out[free] = s
    return out


# ── SLA validator ────────────────────────────────────────────────────────
# Backend-neutral. Both LR (runner_state.json) and Locust (web /stats)
# expose the same trio of metrics:  error_rate_pct, p95_ms, throughput_rps.
SLA_LIMITS: dict[str, tuple[float, float]] = {
    "error_rate_pct":  (0.0,    100.0),
    "p95_ms":          (1.0,  3600_000.0),  # up to 1 hour
    "p99_ms":          (1.0,  3600_000.0),
    "avg_response_ms": (1.0,  3600_000.0),
    "throughput_rps":  (0.0,  1_000_000.0),
}


def coerce_sla(value: Any) -> dict[str, float]:
    """Coerce + validate an SLA dict. Returns ``{}`` if ``value`` is
    None or empty so callers can simply omit the key when no SLA was
    given. Raises :class:`ArgError` on any malformed field.
    """
    if value is None or value == {} or value == "":
        return {}
    if not isinstance(value, dict):
        raise ArgError(
            f"'sla' must be an object with fields like p95_ms / "
            f"error_rate_pct, got {type(value).__name__}."
        )
    out: dict[str, float] = {}
    for key, (lo, hi) in SLA_LIMITS.items():
        if key not in value:
            continue
        f = coerce_float(
            value[key], field=f"sla.{key}", minimum=lo, maximum=hi,
        )
        if f is not None:
            out[key] = f
    # Cross-field sanity. p95 ≤ p99 always.
    if "p95_ms" in out and "p99_ms" in out and out["p95_ms"] > out["p99_ms"]:
        raise ArgError(
            f"'sla.p95_ms' ({out['p95_ms']:.0f} ms) cannot be greater "
            f"than 'sla.p99_ms' ({out['p99_ms']:.0f} ms)."
        )
    return out


# ── Smoke-first guard ────────────────────────────────────────────────────
# Best-practice PE workflow: ALWAYS validate a script at 1 vuser first
# before scaling up. Otherwise a single broken correlation / hard-coded
# session id silently inflates errors across all vusers and the verdict
# is meaningless. We codify this rule at the Pilot boundary.
#
# Backend-neutral on purpose. Each backend supplies a tiny "has this
# script been validated successfully?" probe and the rule does the
# rest — same code path for LR today and for Locust in Phase 3b.
SMOKE_FIRST_VUSER_THRESHOLD = 1


def check_smoke_first(
    *,
    vusers: int | None,
    has_clean_validation: bool,
    backend_label: str = "LR",
    validate_skill_name: str = "run_validate",
    smoke_pipeline_hint: str = "run_full_pipeline with vusers=1",
) -> str | None:
    """Return ``None`` when the proposed load is safe, or an error
    string when the smoke-first rule should refuse the call.

    Rules:
    * vusers == 1 (or None) → always allowed.
    * vusers > 1 with no clean validation on record → REFUSED.
    * vusers > 1 with clean validation on record → allowed.

    The error string is shaped for the LLM: short, actionable,
    names the next skill the LLM should call instead. This keeps
    the agent's recovery path clean — the LLM sees a refusal and
    re-proposes the smoke run automatically.
    """
    if vusers is None or vusers <= SMOKE_FIRST_VUSER_THRESHOLD:
        return None
    if has_clean_validation:
        return None
    return (
        f"Refusing to start a {vusers}-vuser run on a script that has "
        f"never been validated successfully on this {backend_label} "
        f"workspace. Performance-testing best practice is to run a "
        f"single-vuser smoke first to catch broken correlations, "
        f"hard-coded session ids, and missing parameterisation — "
        f"otherwise errors silently inflate across every vuser and "
        f"the verdict is meaningless. Either: (1) call "
        f"'{validate_skill_name}' first to run the smoke, or "
        f"(2) re-propose the same call with vusers=1 (which is the "
        f"{smoke_pipeline_hint} shape) and approve it; once the "
        f"smoke passes, re-issue your {vusers}-vuser run."
    )
