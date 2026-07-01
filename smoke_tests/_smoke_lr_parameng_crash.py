"""Smoke test: VuGen .prm / .usr layout must NOT crash parameng.dll
during per-process-init.

Background
----------
2026-06-24 the user reported the following replay-time failure
*after* the parameter dialog correctly showed both ``<D> p_contactId``
(File) and ``<#> p_name`` (Random) — i.e. the section enumeration
fix landed, but the engine crashed:

    Error: Exception was raised when calling per-process-init function
           in extension parameng.dll: System Exceptions:
           EXCEPTION_ACCESS_VIOLATION
    Error: Thread Context: Call to service of the driver failed,
           reason - thread context wasn't initialized on this thread.

Root cause: the historical ``_render_prm`` prepended a ``[General]``
block to the .prm with::

    [General]
    ParameterFile=loadrunner_correlated.prm
    GlobalParameterFile=loadrunner_correlated.prm

i.e. the .prm pointed BACK AT ITSELF via ``ParameterFile=``. When
parameng.dll loads a .prm and finds a ``[General]`` section with a
``ParameterFile=`` key, it treats the key as a recursive-include
directive — and tries to re-enter its own parser. On the second
entry the loader's stack frame is half-initialised, an internal
pointer is NULL, and the deref produces ``EXCEPTION_ACCESS_VIOLATION``
inside parameng.dll. The cascade "thread context wasn't initialized"
is just every subsequent service call from cci.dll hitting the
half-dead engine.

Layered on top of that, the .usr was setting both ``ParameterFile=``
AND ``GlobalParameterFile=`` to the SAME .prm. ``GlobalParameterFile=``
points at a Controller-side shared pool (different .prm or blank);
duplicating it confuses parameng's parameter table — every parameter
gets registered twice with the same name — and contributes to the
NULL deref.

Canonical contract (verified against real VuGen-recorded scripts:
ogarling/LR-script-demo, PerformIQ Wiki reference, every Sample.zip
inspected):

  * The .prm contains EXCLUSIVELY ``[parameter:NAME]`` sections.
    No ``[General]`` block. No script-level keys.
  * The .usr's ``GlobalParameterFile=`` stays BLANK unless the user
    has an actual Controller-side shared parameter file.

Test surface
------------
This suite pins the structural invariants that prevent the crash.
A future refactor that re-introduces the ``[General]`` block (or
sets GlobalParameterFile= non-blank) will fail here BEFORE the
user has to discover it through a parameng access violation.

  1. ``_render_prm`` returns text with ZERO ``[General]`` sections.
  2. The rendered .prm never references its own filename
     (``loadrunner_correlated.prm``) anywhere — no
     self-include footgun.
  3. The .usr from ``_render_usr`` (and the post-replace path used
     when parameters are present) keeps ``GlobalParameterFile=``
     blank.
  4. The .prm starts with ``[parameter:`` as its very first non-
     empty line (proves no stray header bytes slipped in).
  5. The empty-parameters case still produces an empty .prm (Stage
     5 then skips writing it entirely — no leftover [General]).
"""
from __future__ import annotations

import os
import re
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(THIS_DIR)
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
except Exception:
    pass


_RUN = 0
_FAIL = 0
_FAILURES: list[tuple[str, str]] = []


def _ok(label: str) -> None:
    global _RUN
    _RUN += 1
    print(f"[ok  ] {label}")


def _fail(label: str, why: str = "") -> None:
    global _RUN, _FAIL
    _RUN += 1
    _FAIL += 1
    _FAILURES.append((label, why))
    print(f"[FAIL] {label}\n       {why}")


def _assert(cond: bool, label: str, why: str = "") -> None:
    if cond:
        _ok(label)
    else:
        _fail(label, why)


def _fresh_import():
    if "tools.lr_recorder.vugen_packager" in sys.modules:
        del sys.modules["tools.lr_recorder.vugen_packager"]
    from tools.lr_recorder import vugen_packager as vp
    return vp


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def t_prm_has_no_general_section() -> None:
    """The structural fix: the rendered .prm must NOT contain a
    ``[General]`` block. parameng.dll treats ``[General]`` +
    ``ParameterFile=`` in a .prm as a recursive-include directive
    and crashes during per-process-init when the include points at
    the file currently being parsed."""
    vp = _fresh_import()
    prm = vp._render_prm(
        parameters=[
            {"param_name": "p_contactId", "param_type": "file",
             "value": "5351693", "rows": ["5351693", "1234567"]},
            {"param_name": "p_timestamp", "param_type": "date_time",
             "value": "2026-01-01", "format": "%Y-%m-%dT%H:%M:%S",
             "offset": ""},
        ],
        script_name="loadrunner_correlated",
    )
    _assert("[General]" not in prm,
            ".prm contains ZERO [General] sections (any [General] "
            "section with ParameterFile= would trigger parameng.dll "
            "to recursively reload its own file and crash with "
            "EXCEPTION_ACCESS_VIOLATION at per-process-init)",
            f"prm head:\n{prm[:500]!r}")
    _assert("\n[General]" not in prm and not prm.startswith("[General]"),
            "no [General] header at any line position (defensive — "
            "catches a section header at the very first char)")


def t_prm_does_not_self_reference() -> None:
    """An indirect symptom of the same bug: the .prm must NOT mention
    its own filename anywhere. If a future refactor reintroduces a
    self-reference (e.g. via a comment, a key, a stray ParameterFile=),
    this test catches it."""
    vp = _fresh_import()
    script_name = "loadrunner_correlated"
    prm = vp._render_prm(
        parameters=[
            {"param_name": "p_contactId", "param_type": "file",
             "value": "5351693", "rows": ["5351693"]},
        ],
        script_name=script_name,
    )
    _assert(f"{script_name}.prm" not in prm,
            ".prm never references its own filename (prevents the "
            "self-include footgun in parameng.dll)",
            f"prm:\n{prm!r}")
    _assert("ParameterFile=" not in prm,
            ".prm has no ParameterFile= key anywhere "
            "(that key is .USR-scope only; emitting it in a .prm "
            "is what triggered the recursive-include crash)",
            f"prm:\n{prm!r}")
    _assert("GlobalParameterFile=" not in prm,
            ".prm has no GlobalParameterFile= key either "
            "(same .usr-scope rule)",
            f"prm:\n{prm!r}")


def t_prm_first_non_empty_line_is_parameter_section() -> None:
    """A canonical .prm starts directly with ``[parameter:NAME]`` on
    its first non-empty line (no leading [General], no preamble).
    Pin this so a future refactor that tries to add a banner /
    metadata block at the top doesn't accidentally reintroduce the
    crash trigger."""
    vp = _fresh_import()
    prm = vp._render_prm(
        parameters=[
            {"param_name": "p_timestamp", "param_type": "date_time",
             "value": "2026-01-01", "format": "%Y-%m-%dT%H:%M:%S",
             "offset": ""},
        ],
        script_name="loadrunner_correlated",
    )
    first_nonempty = next(
        (line for line in prm.splitlines() if line.strip()),
        "",
    )
    _assert(first_nonempty.startswith("[parameter:"),
            "the first non-empty line of the .prm is a [parameter:NAME] "
            "section header (canonical layout; no [General] preamble)",
            f"first non-empty line: {first_nonempty!r}")


def t_empty_parameters_yields_empty_prm() -> None:
    """When the user has picked NO parameters, ``_render_prm`` must
    return an empty string (Stage 5 then skips writing the file
    altogether). A non-empty placeholder ([General]-only) was the
    historical bug shape and would still crash parameng even with
    zero [parameter:] sections."""
    vp = _fresh_import()
    _assert(vp._render_prm([], "loadrunner_correlated") == "",
            "zero parameters → empty string (no placeholder .prm "
            "shipped; Stage 5's has_parameters gate then skips the "
            "file entirely)")


def t_usr_keeps_global_parameter_file_blank_with_params() -> None:
    """Even when parameters ARE present, the .usr's
    ``GlobalParameterFile=`` MUST stay blank. ``GlobalParameterFile=``
    points at a CONTROLLER-side shared parameter pool (think
    "central pool of test accounts across multiple scripts"); the
    per-script .prm goes in ``ParameterFile=`` ONLY. Setting both
    to the same .prm makes parameng.dll register every parameter
    twice and triggers a NULL deref during init.

    This drives ``_layout_script_dir`` end-to-end (the integration
    surface), then reads back the .usr file to verify."""
    vp = _fresh_import()
    import tempfile
    with tempfile.TemporaryDirectory(prefix="lr_parameng_smoke_") as tmp:
        script_dir = os.path.join(tmp, "script")
        result = vp._layout_script_dir(
            script_dir=script_dir,
            action_c="Action() {\n    return 0;\n}\n",
            script_name="loadrunner_correlated",
            parameters=[
                {"param_name": "p_contactId", "param_type": "file",
                 "value": "5351693", "rows": ["5351693"]},
            ],
            overwrite=True,
        )
        usr_path = os.path.join(script_dir, "loadrunner_correlated.usr")
        _assert(os.path.isfile(usr_path),
                "the .usr is written to disk",
                f"got result={result!r}")
        with open(usr_path, "r", encoding="cp1252", errors="replace") as f:
            usr_text = f.read()
        usr_lf = usr_text.replace("\r\n", "\n")

        _assert("ParameterFile=loadrunner_correlated.prm\n" in usr_lf,
                ".usr ParameterFile= points at the .prm "
                "(required for parameng to find the parameter table)",
                f"usr head:\n{usr_text[:500]}")
        _assert("\nGlobalParameterFile=\n" in usr_lf,
                ".usr GlobalParameterFile= stays BLANK "
                "(setting it to the same .prm makes parameng "
                "double-load and crash). Canonical convention; "
                "non-blank values are exclusively for Controller-"
                "side shared parameter pools.",
                f"usr head:\n{usr_text[:500]}")
        # Belt-and-braces: also check it's not set to the .prm anywhere
        # in the file (in case a future schema tweak moves the key to
        # a different section).
        _assert("GlobalParameterFile=loadrunner_correlated.prm" not in usr_lf,
                ".usr never points GlobalParameterFile= at the per-"
                "script .prm (regression guard against the historical "
                "double-load bug)",
                f"usr head:\n{usr_text[:500]}")


def t_no_parameters_keeps_both_param_keys_blank() -> None:
    """When the user picks no parameters, BOTH ParameterFile= and
    GlobalParameterFile= stay blank in the .usr (parameng skips
    init entirely)."""
    vp = _fresh_import()
    import tempfile
    with tempfile.TemporaryDirectory(prefix="lr_parameng_smoke_") as tmp:
        script_dir = os.path.join(tmp, "script")
        vp._layout_script_dir(
            script_dir=script_dir,
            action_c="Action() {\n    return 0;\n}\n",
            script_name="loadrunner_correlated",
            parameters=None,
            overwrite=True,
        )
        usr_path = os.path.join(script_dir, "loadrunner_correlated.usr")
        with open(usr_path, "r", encoding="cp1252", errors="replace") as f:
            usr_text = f.read().replace("\r\n", "\n")
        _assert("\nParameterFile=\n" in usr_text,
                "no params → ParameterFile= stays blank",
                f"usr head:\n{usr_text[:500]}")
        _assert("\nGlobalParameterFile=\n" in usr_text,
                "no params → GlobalParameterFile= stays blank too",
                f"usr head:\n{usr_text[:500]}")


def t_prm_section_count_matches_parameter_count() -> None:
    """Defensive: the number of ``[parameter:`` headers in the .prm
    is exactly the number of parameters fed in. A regression that
    silently drops one would also be caught here."""
    vp = _fresh_import()
    params = [
        {"param_name": "p1", "param_type": "file", "value": "x",
         "rows": ["x"]},
        {"param_name": "p2", "param_type": "date_time",
         "value": "2026-01-01", "format": "%Y-%m-%d", "offset": ""},
        {"param_name": "p3", "param_type": "date_time",
         "value": "2026-01-01", "format": "%Y-%m-%dT%H:%M:%S",
         "offset": "+1D"},
        {"param_name": "p4", "param_type": "file", "value": "y",
         "rows": ["y", "z"]},
    ]
    prm = vp._render_prm(params, "loadrunner_correlated")
    section_count = len(re.findall(r"^\[parameter:[^\]]+\]$",
                                   prm, flags=re.MULTILINE))
    _assert(section_count == len(params),
            f"every parameter gets exactly one [parameter:NAME] "
            f"section (expected {len(params)}, got {section_count})",
            f"prm:\n{prm}")


def t_prm_no_section_header_other_than_parameter() -> None:
    """The full structural invariant: every ``[…]`` section header
    in the .prm starts with ``[parameter:``. Anything else (including
    accidentally-added ``[General]``, ``[ParameterDefaults]``,
    ``[Comments]``, etc.) would either be ignored by parameng or
    trigger the recursive-include crash path."""
    vp = _fresh_import()
    prm = vp._render_prm(
        parameters=[
            {"param_name": "p_contactId", "param_type": "file",
             "value": "5351693", "rows": ["5351693"]},
            {"param_name": "p_date", "param_type": "date_time",
             "value": "2026-01-01", "format": "%Y-%m-%d"},
        ],
        script_name="loadrunner_correlated",
    )
    bad_headers: list[str] = []
    for line in prm.splitlines():
        stripped = line.strip()
        if (stripped.startswith("[")
                and stripped.endswith("]")
                and not stripped.startswith("[parameter:")):
            bad_headers.append(stripped)
    _assert(not bad_headers,
            "the .prm contains only [parameter:NAME] section headers "
            "(no [General], [ParameterDefaults], or any other shape)",
            f"unexpected headers: {bad_headers!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS = [
    (".prm has no [General] section",                     t_prm_has_no_general_section),
    (".prm never references its own filename",            t_prm_does_not_self_reference),
    (".prm first non-empty line is a parameter section",  t_prm_first_non_empty_line_is_parameter_section),
    ("empty parameters yields empty .prm",                t_empty_parameters_yields_empty_prm),
    (".usr GlobalParameterFile blank when params present", t_usr_keeps_global_parameter_file_blank_with_params),
    ("no parameters keeps both .usr param keys blank",    t_no_parameters_keeps_both_param_keys_blank),
    (".prm section count matches parameter count",        t_prm_section_count_matches_parameter_count),
    (".prm has no non-parameter section headers",         t_prm_no_section_header_other_than_parameter),
]


def main() -> int:
    print(f"== LR parameng init-crash regression guard ({len(TESTS)} tests) ==\n")
    for label, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            _fail(label, f"unhandled exception: {exc!r}")
    print(f"\n== {_RUN - _FAIL}/{_RUN} passed, {_FAIL} failed ==")
    if _FAILURES:
        for label, why in _FAILURES:
            print(f"   FAIL: {label}\n         {why}")
    return 1 if _FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
