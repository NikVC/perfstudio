"""
step5_validate_locust.py
Validate the Locust script that step4 generated.

Responsibilities (validation ONLY — no code generation):
  1. Parse the script with ast.parse() — syntax must be clean.
  2. Check that every self.c_* correlation variable used in the task body
     is also initialised in on_start().
     (Historical note: an older generator used the `corr_` prefix; the current
      generator emits `c_<safe_var>`. This validator tracks the generator.)
  3. Report any uninitialised c_ variables as warnings (not hard errors)
     so the user can still proceed.

Why this is separate from step4:
  step4 generates; step5 proves the output is safe to run.
  Keeping them separate means step4 can be re-run with different candidate
  selections without touching validation logic.
"""
import ast
import os
import re

from ..shared import FINAL_LOCUST_FILE, ensure_step_dirs


# ── Helpers ───────────────────────────────────────────────────────────────────

def _collect_corr_vars(source: str) -> tuple[set, set]:
    """
    Return (initialised, used) sets of correlation variable names found in source.

    The generator emits ``self.c_<safe_var>`` (correlation) and ``self.p_<safe_var>``
    (parameter). Only correlation variables must be initialised in on_start(); parameters
    are computed dynamically via @property and never need a ``self.p_x = None`` line.

    Initialised: lines of the form   self.c_<name> = None
    Used:        any occurrence of   self.c_<name>  in the file (excluding parameters).
    """
    init_pattern = re.compile(r"self\.(c_\w+)\s*=\s*None")
    # Negative lookbehind so we don't accidentally match `self.cookies` / `self.client` etc.
    # The generator's correlation vars all use the literal prefix `c_` (single 'c').
    use_pattern  = re.compile(r"self\.(c_[A-Za-z0-9_]+)")

    initialised = set(init_pattern.findall(source))
    used        = set(use_pattern.findall(source))
    # Filter out attribute names that happen to start with 'c_' but aren't correlation vars.
    # In practice the generator only emits real correlations with this prefix, so this is a
    # safety net for hand-edited scripts.
    reserved = {"c_session", "c_client"}
    initialised -= reserved
    used        -= reserved
    return initialised, used


def _check_class_structure(tree: ast.Module) -> list[str]:
    """
    Walk the AST and verify:
      • There is exactly one class that inherits from a recognised Locust
        user base (HttpUser, User, or the generator's `_USER_BASE` alias used
        when the optional curl_cffi/JA3 layer is conditionally enabled).
      • That class has an on_start method and at least one @task method.
    Returns a list of warning strings (empty = all good).
    """
    warnings = []

    # Accept any of these names as a "Locust user" base class. The generator
    # currently emits `class GeneratedUser(_USER_BASE):` where _USER_BASE
    # resolves at import time to HttpUser or a curl_cffi-backed equivalent.
    USER_BASE_NAMES = {"HttpUser", "User", "_USER_BASE", "_CurlCffiUserBase"}

    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    user_classes = [
        c for c in classes
        # Skip private helper classes (e.g. `_CurlCffiUserBase`). The runnable
        # Locust user class is conventionally public-named.
        if not c.name.startswith("_")
        and any(
            (isinstance(b, ast.Attribute) and b.attr in USER_BASE_NAMES) or
            (isinstance(b, ast.Name)      and b.id  in USER_BASE_NAMES)
            for b in c.bases
        )
    ]

    if not user_classes:
        warnings.append(
            "No public class inheriting from HttpUser / User / _USER_BASE found."
        )
        return warnings

    for cls in user_classes:
        method_names = {n.name for n in ast.walk(cls) if isinstance(n, ast.FunctionDef)}
        if "on_start" not in method_names:
            warnings.append(f"Class '{cls.name}' has no on_start() method.")

        task_methods = [
            n for n in ast.walk(cls)
            if isinstance(n, ast.FunctionDef)
            and any(
                (isinstance(d, ast.Attribute) and d.attr == "task") or
                (isinstance(d, ast.Name)      and d.id  == "task")
                for d in n.decorator_list
            )
        ]
        if not task_methods:
            warnings.append(f"Class '{cls.name}' has no @task methods.")

    return warnings


# ── Public entry point ────────────────────────────────────────────────────────

def run() -> dict:
    ensure_step_dirs()

    if not os.path.exists(FINAL_LOCUST_FILE):
        return {
            "ok":    False,
            "error": "final_locust.py not found — run Step 4 first.",
        }

    source = open(FINAL_LOCUST_FILE, encoding="utf-8").read()

    # 1. Syntax check
    try:
        tree = ast.parse(source, filename=FINAL_LOCUST_FILE)
    except SyntaxError as exc:
        return {
            "ok":    False,
            "error": f"Syntax error in generated script: {exc}",
            "details": {
                "line":   exc.lineno,
                "offset": exc.offset,
                "text":   exc.text,
            },
        }

    # 2. Class structure check
    struct_warnings = _check_class_structure(tree)

    # 3. Corr variable initialisation check
    initialised, used = _collect_corr_vars(source)
    uninitialised = sorted(used - initialised)

    warnings = struct_warnings + (
        [f"correlation variable used but never initialised in on_start: self.{v}" for v in uninitialised]
    )

    if struct_warnings:
        # Structural issues are hard errors — the script won't run
        return {
            "ok":      False,
            "error":   "Generated script has structural problems.",
            "details": {"warnings": warnings},
        }

    if uninitialised:
        # Uninitialised corr vars are a soft warning — script can still run
        # but correlation may silently fail at runtime
        return {
            "ok":      True,
            "message": "Script is valid but has uninitialised correlation variable(s).",
            "details": {
                "warnings":           warnings,
                "initialised_corr":   sorted(initialised),
                "used_corr":          sorted(used),
                "uninitialised_corr": uninitialised,
                "output":             FINAL_LOCUST_FILE,
            },
        }

    return {
        "ok":      True,
        "message": (
            f"Script validated successfully. "
            f"{len(initialised)} correlation variable(s) properly initialised and used."
        ),
        "details": {
            "warnings":         warnings,
            "initialised_corr": sorted(initialised),
            "used_corr":        sorted(used),
            "output":           FINAL_LOCUST_FILE,
        },
    }
