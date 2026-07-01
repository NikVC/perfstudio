"""Smoke: parse the generated .prm through a strict INI-ish parser and
assert every section + key the VuGen 25 Parameter List dialog reads is
present, well-formed, and free of the historical regression footguns
(self-referential [General], slashed Type=Date/Time, spaced
GenerateNewVal, blank Offset trip-wires, etc.).

The point of this test is to fail FAST when a future refactor changes
``_render_prm`` in a way that LOOKS structurally fine to the existing
smokes (which check for specific substrings) but breaks the .prm's
parse-ability for VuGen. The historical bugs we hit:

  * 2026-06-23  ``[General]`` self-referential block → parameng.dll
                EXCEPTION_ACCESS_VIOLATION on per-process init.
  * 2026-06-24  ``Type=Date/Time`` slashed → dialog enumerator drops
                the section silently; section parses but never shows.
  * 2026-06-25  ``GenerateNewVal=Each iteration`` (with space) →
                Date/Time engine falls back to per-occurrence policy;
                {NAME} renders a fresh timestamp on EVERY reference
                instead of one per iteration ("Time is not working").
  * 2026-06-25  ``Offset=0`` numeric default → VuGen 25 reads bare 0
                as a UNIX epoch literal and silently fails strftime
                coercion.

We model VuGen's .prm grammar minimally:
  * Sections are ``[section_name]`` on a line by themselves.
  * Keys are ``Key=Value`` (no quotes around value, value extends to
    end-of-line, BLANK values are valid for things like Offset= or
    OriginalValue=).
  * Comments and blank lines are tolerated.

The parser is intentionally STRICTER than VuGen's — anything it
rejects, VuGen might still accept, but it's the kind of input that's
caused real production bugs and we don't want it back."""

from __future__ import annotations

import os
import sys
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_REPO = os.path.dirname(_HERE)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

# UTF-8 stdout/stderr shim — see _smoke_io_utf8.py.
import _smoke_io_utf8  # noqa: F401,E402 — side-effect import

from tools.lr_recorder.vugen_packager import _render_prm  # noqa: E402

# ── Minimal .prm parser ─────────────────────────────────────────────


_SECTION_RE = re.compile(r"^\[(?P<name>[^\]]+)\]\s*$")
_KEY_VAL_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>.*)$")


def _parse_prm(text: str) -> tuple[list[tuple[str, list[tuple[str, str]]]], list[str]]:
    """Return ``(sections, parse_errors)``.

    ``sections`` preserves order — VuGen reads the .prm top-to-bottom
    and a downstream key can override an upstream one, so order
    matters for round-trip fidelity. Each section's KV list is also
    order-preserving for the same reason.
    """
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    errors: list[str] = []
    current: list[tuple[str, str]] | None = None
    current_name: str = ""
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue
        # Comment lines — VuGen tolerates leading ; and #
        if stripped.startswith(";") or stripped.startswith("#"):
            continue
        m_sec = _SECTION_RE.match(line)
        if m_sec:
            if current is not None:
                sections.append((current_name, current))
            current_name = m_sec.group("name")
            current = []
            continue
        m_kv = _KEY_VAL_RE.match(line)
        if not m_kv:
            errors.append(f"line {lineno}: unparseable: {line!r}")
            continue
        if current is None:
            errors.append(
                f"line {lineno}: key {m_kv.group('key')!r} found before any "
                f"section header — VuGen requires every key be inside "
                f"a [section]."
            )
            continue
        current.append((m_kv.group("key"), m_kv.group("val")))
    if current is not None:
        sections.append((current_name, current))
    return sections, errors


# ── Test harness ────────────────────────────────────────────────────


def _assert(cond: bool, label: str, ctx: str = "") -> None:
    if cond:
        print(f"[ok  ] {label}")
    else:
        print(f"[FAIL] {label}")
        if ctx:
            print(f"        ↳ {ctx}")
        raise SystemExit(1)


# ── Fixture parameter sets ──────────────────────────────────────────


_PARAMS_FILE_AND_DATE = [
    {"param_name": "p_contactId", "param_type": "file",
     "value": "5351693", "rows": ["5351693", "1234567", "2345678"],
     "select_next_row": "Sequential",
     "update_value_on": "Each iteration",
     "out_of_range": "Continue with last value"},
    {"param_name": "p_now", "param_type": "date_time",
     "value": "2026-06-25T15:30:00.000Z",
     "format": "%Y-%m-%dT%H:%M:%S.000Z", "offset": ""},
    {"param_name": "p_tomorrow", "param_type": "date_time",
     "value": "2026-06-26", "format": "%Y-%m-%d", "offset": "+1D",
     "update_value_on": "Each occurrence"},
    {"param_name": "p_in_3_hours", "param_type": "date_time",
     "value": "2026-06-25T18:30:00", "format": "%Y-%m-%dT%H:%M:%S",
     "offset": "+3H", "update_value_on": "Once"},
]


def t_prm_parses_with_zero_errors() -> None:
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, errors = _parse_prm(prm)
    _assert(errors == [],
            "rendered .prm parses with zero structural errors",
            f"errors:\n  " + "\n  ".join(errors))
    _assert(len(sections) == len(_PARAMS_FILE_AND_DATE),
            f"exactly {len(_PARAMS_FILE_AND_DATE)} [parameter:*] section(s) emitted "
            f"(got {len(sections)})",
            f"sections: {[s[0] for s in sections]}")
    for name, _kvs in sections:
        _assert(name.startswith("parameter:"),
                f"section '{name}': name starts with 'parameter:' (VuGen "
                f"requires every non-General section be named that way)")


def t_prm_has_no_self_referential_general() -> None:
    """2026-06-23 regression guard — parameng.dll crash."""
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    section_names = [s[0] for s in sections]
    _assert("General" not in section_names,
            "no [General] section — historical [General] block contained "
            "ParameterFile=<self.prm> which triggered EXCEPTION_ACCESS_VIOLATION "
            "in parameng.dll during per-process init (2026-06-23 bug)",
            f"sections: {section_names}")
    for sec_name, kvs in sections:
        for k, _v in kvs:
            _assert(k != "ParameterFile",
                    f"[{sec_name}]: no ParameterFile= key (self-reference "
                    f"would re-trigger the parameng.dll crash)")
            _assert(k != "GlobalParameterFile",
                    f"[{sec_name}]: no GlobalParameterFile= key in .prm "
                    f"(belongs in .usr, never .prm)")


def t_date_time_canonical_token_contract() -> None:
    """2026-06-25 regression guard — slashless DateTime, slashless
    EachIteration, blank Offset (not numeric 0)."""
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt_sections = [(n, kvs) for n, kvs in sections
                   if n.startswith("parameter:p_now")
                   or n.startswith("parameter:p_tomorrow")
                   or n.startswith("parameter:p_in_3_hours")]
    _assert(len(dt_sections) == 3,
            f"3 Date/Time sections present (got {len(dt_sections)})")
    for sec_name, kvs in dt_sections:
        kd = dict(kvs)
        _assert(kd.get("Type") == "DateTime",
                f"[{sec_name}]: Type=DateTime (slashless canonical token; "
                f"slashed 'Date/Time' would silently drop the section)",
                f"got Type={kd.get('Type')!r}")
        _assert(kd.get("OffsetType") == "None",
                f"[{sec_name}]: OffsetType=None (canonical when no offset)",
                f"got OffsetType={kd.get('OffsetType')!r}")
        _assert(kd.get("WorkingDaysOnly") == "No",
                f"[{sec_name}]: WorkingDaysOnly=No")
        gnv = kd.get("GenerateNewVal", "")
        _assert(gnv in ("EachIteration", "EachOccurrence", "Once"),
                f"[{sec_name}]: GenerateNewVal in canonical slashless set "
                f"(no 'Each iteration' with space — that form makes VuGen's "
                f"Date/Time engine fall back to per-occurrence policy)",
                f"got GenerateNewVal={gnv!r}")


def t_date_time_offset_blank_by_default() -> None:
    """2026-06-25 regression guard — Offset must NEVER default to 0
    (numeric) because VuGen 25 treats bare 0 as a UNIX epoch literal."""
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    # p_now has no offset configured; should emit blank
    p_now = next((kvs for n, kvs in sections if n == "parameter:p_now"), None)
    _assert(p_now is not None, "p_now section is present")
    kd = dict(p_now)
    _assert(kd.get("Offset") == "",
            "p_now: Offset emitted BLANK when user supplied no offset "
            "(VuGen 25 treats numeric 0 as a UNIX epoch literal and "
            "fails strftime coercion — bug reported 2026-06-25)",
            f"got Offset={kd.get('Offset')!r}")
    # p_tomorrow has +1D — should preserve verbatim
    p_tom = next((kvs for n, kvs in sections if n == "parameter:p_tomorrow"), None)
    _assert(p_tom is not None, "p_tomorrow section is present")
    kd = dict(p_tom)
    _assert(kd.get("Offset") == "+1D",
            "p_tomorrow: Offset=+1D preserved verbatim from user input",
            f"got Offset={kd.get('Offset')!r}")


def t_file_dialog_keys_for_path_autopopulate() -> None:
    """File parameters must carry Table= + ColumnName= (canonical
    keys VuGen 25 reads to auto-populate the File Path field) AND
    the legacy Filename= + Column= aliases for back-compat."""
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    p_file = next((kvs for n, kvs in sections if n == "parameter:p_contactId"), None)
    _assert(p_file is not None, "p_contactId section is present")
    kd = dict(p_file)
    _assert(kd.get("Table") == "p_contactId.dat",
            "p_contactId: canonical Table=p_contactId.dat emitted "
            "(VuGen 25 reads Table= to auto-populate the File Path field)",
            f"got Table={kd.get('Table')!r}")
    _assert(kd.get("ColumnName") == "p_contactId",
            "p_contactId: canonical ColumnName=p_contactId emitted "
            "(VuGen 25 reads ColumnName= to auto-populate the Column dropdown)",
            f"got ColumnName={kd.get('ColumnName')!r}")
    # Legacy aliases — older VuGen builds use these.
    _assert(kd.get("Filename") == "p_contactId.dat",
            "p_contactId: legacy Filename= alias preserved for back-compat")
    _assert(kd.get("Column") in ("p_contactId", "1"),
            "p_contactId: legacy Column= alias preserved for back-compat",
            f"got Column={kd.get('Column')!r}")
    _assert(kd.get("Type") == "Table",
            "p_contactId: Type=Table (canonical token for File-type — "
            "VuGen's UI label says 'File' but the .prm wire token is "
            "'Table')",
            f"got Type={kd.get('Type')!r}")


def t_update_value_on_for_date_time_round_trips() -> None:
    """Date/Time's new Update-value-on control round-trips through
    the packager. The UI sends the spaced display form; the packager
    maps to the canonical slashless VuGen token."""
    prm = _render_prm(_PARAMS_FILE_AND_DATE, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    # p_now → default "Each iteration" → EachIteration
    kd_now = dict(next(kvs for n, kvs in sections if n == "parameter:p_now"))
    _assert(kd_now.get("GenerateNewVal") == "EachIteration",
            "p_now: default 'Each iteration' maps to EachIteration",
            f"got {kd_now.get('GenerateNewVal')!r}")
    # p_tomorrow → user picked "Each occurrence" → EachOccurrence
    kd_tom = dict(next(kvs for n, kvs in sections if n == "parameter:p_tomorrow"))
    _assert(kd_tom.get("GenerateNewVal") == "EachOccurrence",
            "p_tomorrow: 'Each occurrence' maps to EachOccurrence",
            f"got {kd_tom.get('GenerateNewVal')!r}")
    # p_in_3_hours → user picked "Once" → Once
    kd_3h = dict(next(kvs for n, kvs in sections if n == "parameter:p_in_3_hours"))
    _assert(kd_3h.get("GenerateNewVal") == "Once",
            "p_in_3_hours: 'Once' maps to Once",
            f"got {kd_3h.get('GenerateNewVal')!r}")


def t_unknown_update_value_on_falls_back_to_each_iteration() -> None:
    """Defensive: a malformed update_value_on (typo, junk, etc.)
    should fall back to EachIteration rather than emit garbage."""
    p = [{"param_name": "P", "param_type": "date_time",
          "value": "2026-06-25", "format": "%Y-%m-%d",
          "offset": "", "update_value_on": "Per request"}]  # not a real token
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    kd = dict(sections[0][1])
    _assert(kd.get("GenerateNewVal") == "EachIteration",
            "unknown update_value_on 'Per request' falls back to EachIteration "
            "(defensive default — never emit garbage)",
            f"got {kd.get('GenerateNewVal')!r}")


def t_only_supported_types_render_a_section() -> None:
    """The supported set is {file, date_time, random_number} after
    the 2026-06-26 Random Number restoration. A rogue param_type
    slipping past the validator (shouldn't happen, but defensive)
    must produce ZERO section content rather than half-formed
    garbage that confuses VuGen.

    We use ``iteration_number`` as the rogue probe since it stays
    on the removed list — its emit branch is gone from the
    packager."""
    p = [
        {"param_name": "P_OK", "param_type": "file",
         "value": "x", "rows": ["x", "y"]},
        # Simulating an upstream bug where a still-removed type
        # slipped through the validator. Random Number is now
        # supported again, so this probe uses iteration_number
        # instead (which is genuinely removed and stays that way).
        {"param_name": "P_BAD", "param_type": "iteration_number",
         "value": "x"},
    ]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _errors = _parse_prm(prm)
    bad = next((kvs for n, kvs in sections if n == "parameter:P_BAD"), None)
    if bad is not None:
        kd = dict(bad)
        _assert("Type" not in kd or kd.get("Type") in ("",),
                "P_BAD (rogue removed type 'iteration_number'): no "
                "Type= key emitted (the renderer's branch for the "
                "removed type is gone, so the section is empty save "
                "for the universal ParamName / OriginalParameterName "
                "scaffolding)",
                f"got keys: {list(kd)}")


# ── Auto-detect smoke (Stage 3 _classify_value_shape) ─────────────


def t_value_shape_classifier_recognises_timestamps() -> None:
    """Stage 3's _classify_value_shape pre-selects the parameter
    type dropdown in the UI. It must recognise the common timestamp
    shapes so users don't have to manually pick Date/Time + paste
    the format for every recorded timestamp."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _classify_value_shape,
    )
    cases = [
        ("2025-12-11T07:00:00.000Z", "date_time", "%Y-%m-%dT%H:%M:%S.000Z"),
        ("2025-12-11T07:00:00Z",     "date_time", "%Y-%m-%dT%H:%M:%S"),
        ("2025-12-11T07:00:00",      "date_time", "%Y-%m-%dT%H:%M:%S"),
        ("2025-12-11 07:00:00",      "date_time", "%Y-%m-%d %H:%M:%S"),
        ("2025-12-11",               "date_time", "%Y-%m-%d"),
        ("12/11/2025",               "date_time", "%m/%d/%Y"),
        ("20251211",                 "date_time", "%Y%m%d"),
        ("1782920400",               "date_time", "%s"),
        ("1782920400000",            "date_time", "%s000"),
        # Non-timestamps → File fallback
        ("alice@example.com",        "file",      ""),
        ("john_doe",                 "file",      ""),
        ("9876543210",               "file",      ""),  # 10-digit but doesn't start with 1
        ("",                         "file",      ""),
    ]
    for value, want_type, want_format in cases:
        got_type, got_format = _classify_value_shape(value)
        _assert(got_type == want_type and got_format == want_format,
                f"value {value!r} → ({want_type!r}, {want_format!r})",
                f"got ({got_type!r}, {got_format!r})")


def t_value_shape_classifier_handles_garbage_gracefully() -> None:
    """Defensive: classifier must NEVER raise. Any unexpected input
    falls through to the ``("file", "")`` fallback."""
    from tools.loadrunner.steps.stage3_dependency_analysis import (
        _classify_value_shape,
    )
    weird = [None, 42, [], {}, b"bytes",
             "\x00\x01\x02", "   ", "\t\n", "999999999"]
    for v in weird:
        try:
            t, f = _classify_value_shape(v)  # type: ignore[arg-type]
        except Exception as e:
            _assert(False, f"classifier raised on {v!r}: {e}")
            return
        _assert(isinstance(t, str) and isinstance(f, str),
                f"classifier returns (str, str) for {v!r}",
                f"got ({type(t).__name__}, {type(f).__name__})")


def t_random_number_canonical_section() -> None:
    """Restored on 2026-06-26 after a user request. Assert that the
    .prm carries the canonical Random Number keys the VuGen 25
    dialog reads:

      * ``Type=Random``       (the dialog enumerator filter)
      * ``MinValue=`` / ``MaxValue=`` (the dialog's Min / Max boxes —
        the historical ``Min=`` / ``Max=`` alias parses but leaves
        the boxes BLANK in the dialog)
      * ``Format=``           (the printf-style mask)
      * ``GenerateNewVal=``   (Update-value-on; same canonical token
        contract as Date/Time)

    Also verify the legacy ``Min=`` / ``Max=`` aliases are emitted
    as a back-compat safety net for parsing VuGen builds that
    still recognise them."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_VUSER_ID",
        "param_type": "random_number",
        "value":      "1234567890",
        "min":        1000000,
        "max":        4294967295,
        "format":     "%lu",
        "update_value_on": "Each iteration",
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _errors = _parse_prm(prm)
    rn = dict(next(kvs for n, kvs in sections if n == "parameter:P_VUSER_ID"))
    _assert(rn.get("Type") == "Random",
            "Type=Random (canonical — dialog enumerator filter)",
            f"got Type={rn.get('Type')!r}")
    _assert(rn.get("MinValue") == "1000000",
            "MinValue=1000000 (canonical dialog key)",
            f"got MinValue={rn.get('MinValue')!r}")
    _assert(rn.get("MaxValue") == "4294967295",
            "MaxValue=4294967295 (canonical dialog key)",
            f"got MaxValue={rn.get('MaxValue')!r}")
    _assert(rn.get("Format") == "%lu",
            "Format=%lu (printf-style mask)",
            f"got Format={rn.get('Format')!r}")
    _assert(rn.get("GenerateNewVal") == "EachIteration",
            "GenerateNewVal=EachIteration (slashless canonical token)",
            f"got GenerateNewVal={rn.get('GenerateNewVal')!r}")
    _assert(rn.get("Min") == "1000000",
            "legacy alias Min= present (back-compat safety net)",
            f"got Min={rn.get('Min')!r}")
    _assert(rn.get("Max") == "4294967295",
            "legacy alias Max= present (back-compat safety net)",
            f"got Max={rn.get('Max')!r}")


def t_random_number_update_value_on_round_trips() -> None:
    """Random Number gained the same Update-value-on plumbing as
    Date/Time on 2026-06-26. The display token translates through
    the shared ``_UPDATE_TOKEN_MAP`` to the canonical slashless
    form ('Each occurrence' -> 'EachOccurrence')."""
    from tools.lr_recorder.vugen_packager import _render_prm

    for ui_token, canon in [
        ("Each iteration",  "EachIteration"),
        ("Each occurrence", "EachOccurrence"),
        ("Once",            "Once"),
    ]:
        p = [{"param_name": "P", "param_type": "random_number",
              "value": "1", "min": 1, "max": 9, "format": "%lu",
              "update_value_on": ui_token}]
        prm = _render_prm(p, "loadrunner_correlated")
        sections, _ = _parse_prm(prm)
        rn = dict(next(kvs for n, kvs in sections if n == "parameter:P"))
        _assert(rn.get("GenerateNewVal") == canon,
                f"Random Number GenerateNewVal: {ui_token!r} → {canon!r}",
                f"got {rn.get('GenerateNewVal')!r}")


def t_date_time_structured_offset_days_only() -> None:
    """Days-only offset emits the readable +ND token (matches the
    canonical VuGen samples) plus ``OffsetType=None`` when working
    days are off."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_DELIVERY_DATE",
        "param_type": "date_time",
        "value":      "2026-06-26",
        "format":     "%Y-%m-%d",
        "offset_enabled":    True,
        "offset_days":       3,
        "offset_time":       "00:00:00",
        "offset_prior":      False,
        "working_days_only": False,
        "update_value_on":   "Each iteration",
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt = dict(next(kvs for n, kvs in sections if n == "parameter:P_DELIVERY_DATE"))
    _assert(dt.get("Offset") == "+3D",
            "structured +3 days emits Offset=+3D (canonical token form)",
            f"got Offset={dt.get('Offset')!r}")
    _assert(dt.get("OffsetType") == "None",
            "OffsetType=None when working_days_only is False",
            f"got OffsetType={dt.get('OffsetType')!r}")
    _assert(dt.get("WorkingDaysOnly") == "No",
            "WorkingDaysOnly=No when the checkbox is off",
            f"got WorkingDaysOnly={dt.get('WorkingDaysOnly')!r}")


def t_date_time_structured_offset_prior_inverts_sign() -> None:
    """The "Prior to current date" checkbox flips the sign of the
    days-offset so 3-days-prior renders as Offset=-3D."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_BIRTHDATE",
        "param_type": "date_time",
        "value":      "2020-01-01",
        "format":     "%Y-%m-%d",
        "offset_enabled":    True,
        "offset_days":       3,
        "offset_time":       "00:00:00",
        "offset_prior":      True,
        "working_days_only": False,
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt = dict(next(kvs for n, kvs in sections if n == "parameter:P_BIRTHDATE"))
    _assert(dt.get("Offset") == "-3D",
            "prior_to_current_date flips sign: 3 prior → Offset=-3D",
            f"got Offset={dt.get('Offset')!r}")


def t_date_time_structured_offset_with_time_uses_seconds() -> None:
    """When the offset has an HH:MM:SS component, the canonical
    days-only +ND token can't express it — fall back to integer
    seconds, which VuGen also accepts on the Offset= key."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_SOON",
        "param_type": "date_time",
        "value":      "2026-06-26T07:53:29Z",
        "format":     "%Y-%m-%dT%H:%M:%SZ",
        "offset_enabled":    True,
        "offset_days":       1,
        "offset_time":       "02:30:00",
        "offset_prior":      False,
        "working_days_only": False,
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt = dict(next(kvs for n, kvs in sections if n == "parameter:P_SOON"))
    expected = str(1 * 86400 + 2 * 3600 + 30 * 60)  # 95400
    _assert(dt.get("Offset") == expected,
            f"days+time offset falls back to seconds: Offset={expected}",
            f"got Offset={dt.get('Offset')!r}")


def t_date_time_working_days_only_emits_workday_offset_type() -> None:
    """Working-days-only sets OffsetType=WorkdayOffset (some VuGen
    builds need this paired with WorkingDaysOnly=Yes for the
    business-day arithmetic to engage)."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_SLA",
        "param_type": "date_time",
        "value":      "2026-06-26",
        "format":     "%Y-%m-%d",
        "offset_enabled":    True,
        "offset_days":       5,
        "offset_time":       "00:00:00",
        "offset_prior":      False,
        "working_days_only": True,
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt = dict(next(kvs for n, kvs in sections if n == "parameter:P_SLA"))
    _assert(dt.get("OffsetType") == "WorkdayOffset",
            "working_days_only=True → OffsetType=WorkdayOffset",
            f"got OffsetType={dt.get('OffsetType')!r}")
    _assert(dt.get("WorkingDaysOnly") == "Yes",
            "WorkingDaysOnly=Yes when the checkbox is on",
            f"got WorkingDaysOnly={dt.get('WorkingDaysOnly')!r}")


def t_file_share_emits_single_dat_with_multi_columns() -> None:
    """2026-06-26: when two File parameters share a .dat (P2 says
    ``share_with_param=P1``), the packager emits ONE .dat file
    named after P1 with TWO columns, and BOTH .prm sections
    reference ``Table=P1.dat`` with their respective Column= /
    ColumnName= keys.

    This is the foundation for credentials.dat-style multi-column
    parameter files where username + password + email all draw
    from the same row index."""
    from tools.lr_recorder.vugen_packager import (
        _render_prm, _build_dat_groups, _render_multi_column_dat,
    )

    p = [
        {"param_name": "p_username", "param_type": "file",
         "value": "alice", "rows": ["alice", "bob", "carol"],
         "column_name": "username"},
        {"param_name": "p_password", "param_type": "file",
         "value": "pwd1", "rows": ["pwd1", "pwd2", "pwd3"],
         "column_name": "password",
         "share_with_param": "p_username",
         "select_next_row": "Same line as p_username"},
    ]
    # Group resolution
    groups = _build_dat_groups(p)
    _assert(list(groups) == ["p_username"],
            "share group rooted on owner: groups = {'p_username': [...]}",
            f"got {list(groups)}")
    _assert(len(groups["p_username"]) == 2,
            "share group has 2 members (owner + sibling)",
            f"got {len(groups['p_username'])}")

    # .prm contents: both sections point to the same .dat
    prm = _render_prm(p, "demo")
    sections, _ = _parse_prm(prm)
    sec_user = dict(next(kvs for n, kvs in sections if n == "parameter:p_username"))
    sec_pass = dict(next(kvs for n, kvs in sections if n == "parameter:p_password"))
    _assert(sec_user.get("Table") == "p_username.dat" and
            sec_pass.get("Table") == "p_username.dat",
            "both sections Table= point to the owner's .dat",
            f"got user={sec_user.get('Table')}, pass={sec_pass.get('Table')}")
    _assert(sec_user.get("Filename") == "p_username.dat" and
            sec_pass.get("Filename") == "p_username.dat",
            "both legacy Filename= aliases agree with Table=",
            f"got user={sec_user.get('Filename')}, pass={sec_pass.get('Filename')}")
    _assert(sec_user.get("Column") == "1" and sec_pass.get("Column") == "2",
            "Column= indexes are 1-based and distinct per parameter",
            f"got user={sec_user.get('Column')}, pass={sec_pass.get('Column')}")
    _assert(sec_user.get("ColumnName") == "username" and
            sec_pass.get("ColumnName") == "password",
            "ColumnName= reflects the user's chosen column header",
            f"got user={sec_user.get('ColumnName')}, pass={sec_pass.get('ColumnName')}")
    _assert(sec_user.get("ColumnsCount") == "2" and
            sec_pass.get("ColumnsCount") == "2",
            "ColumnsCount=2 on BOTH sections (matches the .dat schema)",
            f"got user={sec_user.get('ColumnsCount')}, pass={sec_pass.get('ColumnsCount')}")
    _assert(sec_pass.get("SelectNextRow") == "SameLineAs:p_username",
            "Same line as <X> canonicalises to SameLineAs:<X> on emit",
            f"got SelectNextRow={sec_pass.get('SelectNextRow')!r}")
    _assert(sec_user.get("NumberOfRows") == "3" and
            sec_pass.get("NumberOfRows") == "3",
            "NumberOfRows agrees across both sections in a share group",
            f"got user={sec_user.get('NumberOfRows')}, pass={sec_pass.get('NumberOfRows')}")

    # .dat contents: 2 columns, 3 data rows
    dat = _render_multi_column_dat([
        ("username", ["alice", "bob", "carol"]),
        ("password", ["pwd1", "pwd2", "pwd3"]),
    ])
    lines = dat.rstrip("\n").split("\n")
    _assert(lines[0] == "username,password",
            "multi-column .dat header is comma-joined column names",
            f"got header={lines[0]!r}")
    _assert(lines[1:] == ["alice,pwd1", "bob,pwd2", "carol,pwd3"],
            "multi-column .dat data rows are zipped row-by-row",
            f"got data={lines[1:]!r}")


def t_file_share_self_reference_is_cleared() -> None:
    """Self-shares (P → P) are stripped by the Stage 4 validator
    post-pass. The packager-level resolver also defends against
    them — even if a corrupted payload reaches the packager, the
    .dat name falls back to the parameter's own name and the
    parameter behaves like a singleton (no share)."""
    from tools.lr_recorder.vugen_packager import _resolve_dat_root

    p = {"param_name": "P_SELF", "param_type": "file",
         "rows": ["x"], "share_with_param": "P_SELF"}
    root = _resolve_dat_root(p, {"P_SELF": p})
    _assert(root == "P_SELF",
            "self-share resolves to the parameter's own name "
            "(no infinite loop)",
            f"got root={root!r}")


def t_file_share_unknown_reference_falls_back_to_own_dat() -> None:
    """If ``share_with_param`` references a parameter that doesn't
    exist (UI typo / stale state), the packager treats THIS
    parameter as the root of a singleton group — its .dat is
    named after itself and ColumnsCount=1."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{"param_name": "P_ORPHAN", "param_type": "file",
          "value": "x", "rows": ["x", "y"],
          "share_with_param": "P_DOES_NOT_EXIST"}]
    prm = _render_prm(p, "demo")
    sections, _ = _parse_prm(prm)
    sec = dict(next(kvs for n, kvs in sections if n == "parameter:P_ORPHAN"))
    _assert(sec.get("Table") == "P_ORPHAN.dat",
            "unknown share reference falls back to own-.dat naming",
            f"got Table={sec.get('Table')!r}")
    _assert(sec.get("ColumnsCount") == "1",
            "unknown share reference produces a singleton group",
            f"got ColumnsCount={sec.get('ColumnsCount')!r}")


def t_file_when_out_of_values_canonicalises() -> None:
    """The new ``when_out_of_values`` field on the wire maps
    display tokens to canonical .prm tokens
    (ContinueWithLastValue / ContinueCyclic / Abort)."""
    from tools.lr_recorder.vugen_packager import _render_prm

    for display, canon in [
        ("Continue with last value", "ContinueWithLastValue"),
        ("Continue cyclic",            "ContinueCyclic"),
        ("Abort",                       "Abort"),
        ("Abort vuser",                 "Abort"),
    ]:
        p = [{"param_name": "P", "param_type": "file", "value": "x",
              "rows": ["x", "y"], "when_out_of_values": display}]
        prm = _render_prm(p, "demo")
        sections, _ = _parse_prm(prm)
        sec = dict(next(kvs for n, kvs in sections if n == "parameter:P"))
        _assert(sec.get("OutOfRangePolicy") == canon,
                f"when_out_of_values={display!r} → OutOfRangePolicy={canon!r}",
                f"got OutOfRangePolicy={sec.get('OutOfRangePolicy')!r}")


def t_file_share_padded_with_last_value() -> None:
    """When the share group's rows have UNEQUAL lengths, shorter
    columns are padded with their LAST value (matches VuGen's
    "Continue with last value" runtime semantics, so the .dat
    has a well-defined value for every (row, column) pair)."""
    from tools.lr_recorder.vugen_packager import _render_multi_column_dat
    dat = _render_multi_column_dat([
        ("username", ["alice", "bob", "carol", "dan"]),
        ("password", ["p1", "p2"]),  # only 2 rows
    ])
    lines = dat.rstrip("\n").split("\n")
    _assert(lines == ["username,password",
                      "alice,p1", "bob,p2", "carol,p2", "dan,p2"],
            "shorter column padded with last value across all rows",
            f"got {lines!r}")


def t_file_csv_escape_for_comma_values() -> None:
    """Values containing commas / quotes / newlines must be CSV-
    quoted so the .dat parser doesn't mis-split them across
    columns."""
    from tools.lr_recorder.vugen_packager import _render_multi_column_dat
    dat = _render_multi_column_dat([
        ("name", ["Smith, John", 'O"Brien', "regular"]),
        ("city", ["NYC", "Boston", "LA"]),
    ])
    lines = dat.rstrip("\n").split("\n")
    _assert(lines[1] == '"Smith, John",NYC',
            "value with comma is double-quoted",
            f"got line={lines[1]!r}")
    _assert(lines[2] == '"O""Brien",Boston',
            "value with quote has doubled inner quotes",
            f"got line={lines[2]!r}")
    _assert(lines[3] == "regular,LA",
            "regular value is unquoted",
            f"got line={lines[3]!r}")


def t_date_time_legacy_offset_text_still_works() -> None:
    """Back-compat: older saved payloads that carry only the
    free-form ``offset`` text field (and no structured fields) must
    keep rendering identically to before the 2026-06-26 refactor.
    Specifically: an older save with offset='+1D' and no
    ``offset_enabled`` flag should produce Offset=+1D."""
    from tools.lr_recorder.vugen_packager import _render_prm

    p = [{
        "param_name": "P_LEGACY",
        "param_type": "date_time",
        "value":      "2026-06-27",
        "format":     "%Y-%m-%d",
        "offset":     "+1D",
        # No offset_enabled / offset_days / offset_time / etc. —
        # mimics an older save crafted before the structured fields
        # existed.
    }]
    prm = _render_prm(p, "loadrunner_correlated")
    sections, _ = _parse_prm(prm)
    dt = dict(next(kvs for n, kvs in sections if n == "parameter:P_LEGACY"))
    _assert(dt.get("Offset") == "+1D",
            "legacy offset text passes through verbatim when "
            "structured fields are absent",
            f"got Offset={dt.get('Offset')!r}")


TESTS = [
    (".prm parses with zero structural errors", t_prm_parses_with_zero_errors),
    (".prm has no self-referential [General]",   t_prm_has_no_self_referential_general),
    ("Date/Time canonical token contract",       t_date_time_canonical_token_contract),
    ("Date/Time Offset blank by default",        t_date_time_offset_blank_by_default),
    ("File dialog keys present",                 t_file_dialog_keys_for_path_autopopulate),
    ("Update value on round-trips",              t_update_value_on_for_date_time_round_trips),
    ("Unknown update_value_on falls back",       t_unknown_update_value_on_falls_back_to_each_iteration),
    ("Removed types render empty section",       t_only_supported_types_render_a_section),
    ("Random Number canonical section",          t_random_number_canonical_section),
    ("Random Number Update-value-on round-trip", t_random_number_update_value_on_round_trips),
    ("DT structured offset (days only)",         t_date_time_structured_offset_days_only),
    ("DT structured offset (prior = sign flip)", t_date_time_structured_offset_prior_inverts_sign),
    ("DT structured offset (days + time = sec)", t_date_time_structured_offset_with_time_uses_seconds),
    ("DT structured offset (working days)",      t_date_time_working_days_only_emits_workday_offset_type),
    ("DT legacy offset text back-compat",        t_date_time_legacy_offset_text_still_works),
    ("File share emits multi-column .dat",       t_file_share_emits_single_dat_with_multi_columns),
    ("File share: self-reference cleared",       t_file_share_self_reference_is_cleared),
    ("File share: unknown ref → own .dat",       t_file_share_unknown_reference_falls_back_to_own_dat),
    ("File when_out_of_values canonicalises",    t_file_when_out_of_values_canonicalises),
    ("File share: padded with last value",       t_file_share_padded_with_last_value),
    ("File CSV-escape for commas/quotes",        t_file_csv_escape_for_comma_values),
    ("Value-shape classifier (timestamps)",      t_value_shape_classifier_recognises_timestamps),
    ("Value-shape classifier (garbage input)",   t_value_shape_classifier_handles_garbage_gracefully),
]


def main() -> int:
    passed = 0
    failed = 0
    for name, fn in TESTS:
        print(f"\n--- {name} ---")
        try:
            fn()
            passed += 1
        except SystemExit:
            failed += 1
    print(f"\n== {passed}/{passed + failed} passed, {failed} failed ==")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
