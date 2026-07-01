"""VuGen folder packager.

Wraps a generated ``Action.c`` in the minimum scaffold a VuGen script
needs to replay under ``mdrv.exe``: ``vuser_init.c``, ``vuser_end.c``,
a ``.usr`` descriptor file, and a ``default.cfg`` runtime config.

Why a minimal scaffold (not a full VuGen export)?
-------------------------------------------------
A VuGen IDE-exported folder is ~50 files including parameter files,
result snapshots, IDE metadata, and Bookmarks.xml. None of those are
needed for mdrv replay — the engine only loads ``.usr`` + the action
sources + the ``.cfg`` runtime config. Producing a 4-file folder
keeps the zip <10 KB and avoids dragging in IDE state we'd just
strip again at the LR Agent's upload-folder step."""

from __future__ import annotations

import io
import os
import shutil
import zipfile


# Boilerplate ``vuser_init.c`` — runs once per vuser at startup. We
# keep it empty by default; the agent's enhancement step (or the
# correlation tool) is where any setup boilerplate should land.
_VUSER_INIT = """\
vuser_init()
{
\treturn 0;
}
"""

_VUSER_END = """\
vuser_end()
{
\treturn 0;
}
"""

# Empty ``globals.h`` — VuGen scripts include it from every .c file
# by convention. Real scripts use it for shared declarations; ours
# doesn't need any.
_GLOBALS_H = """\
#ifndef _GLOBALS_H
#define _GLOBALS_H

#include "lrun.h"
#include "web_api.h"
#include "lrw_custom_body.h"

#endif /* _GLOBALS_H */
"""

# Runtime config — verified byte-for-byte against a Sample.zip the
# user produced from VuGen 25 "Open HAR as VuGen". The previous
# template (mixed-case ``[Web]`` + missing ``[Iterations]`` keys +
# blank ``[General]``) parsed cleanly for mdrv but the modern
# Electron-based Runtime Settings dialog couldn't deserialise it,
# triggering "Cannot read properties of undefined (reading 'Name')"
# the moment the user clicked "Runtime Settings".
#
# Section names + key names below MUST match the sample exactly
# (the dialog's parser is case-sensitive — ``[Web]`` and ``[WEB]``
# are different keys to it). HttpVer (not HttpVersion) is the key
# the Web protocol bundle reads.
#
# Keep ``Encoding=ANSI`` here even though the .c files are written
# UTF-8 — the sample uses ANSI in the .cfg too despite the .c files
# being plain ASCII (they happen to be UTF-8 compatible). The
# Encoding= field on the .cfg refers to the script's *recording
# encoding*, not the on-disk byte format; mdrv treats it as
# advisory only.
_DEFAULT_CFG = """\
[General]
XlBridgeTimeout=120
DefaultRunLogic=default.usp
automatic_nested_transactions=1
AutomaticTransactions=1
Encoding=ANSI
[ThinkTime]
Options=NOTHINK
Factor=1
LimitFlag=0
Limit=1
[Iterations]
NumOfIterations=1
IterationPace=IterationASAP
StartEvery=60
RandomMin=60
RandomMax=90
[Log]
LogOptions=LogBrief
MsgClassData=0
MsgClassParameters=0
MsgClassFull=0
[WEB]
SearchForImages=1
WebRecorderVersion=10
MaxConnections=0
LogFileWriteTraceToFile=0
LogFileWrite=0
NavigatorBrowserLanguage=en-US
NavigatorSystemLanguage=en-US
NavigatorUserLanguage=en-US
ScreenWidth=1920
ScreenHeight=1080
ScreenAvailWidth=1920
ScreenAvailHeight=1032
UserHomePage=
BrowserType=Microsoft Internet Explorer 4.0
HttpVer=1.1
CustomUserAgent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36 Edg/146.0.0.0
ResetContext=True
UseBrowserAgent=0
UseCustomAgent=1
KeepAlive=Yes
EnableChecks=0
AnalogMode=0
ProxyUseBrowser=0
ProxyUseProxy=0
ProxyHTTPHost=
ProxyHTTPSHost=
ProxyHTTPPort=0
ProxyHTTPSPort=0
ProxyUseSame=0
ProxyNoLocal=0
ProxyBypass=
ProxyUserName=
ProxyPassword=
ProxyUseAutoConfigScript=0
ProxyAutoConfigScriptURL=
ProxyUseProxyServer=0
SaveSnapshotResources=1
UTF8InputOutput=No
SupportCharset=None
BrowserAcceptLanguage=en-US,en;q=0.9
BrowserAcceptEncoding=gzip, deflate, br, zstd
RecorderWinCodePage=1252
UseDataFormatExtensions=FALSE
"""


# Map of common UTF-8 typographic characters → their ASCII fall-backs.
# These are the only non-ASCII glyphs our boilerplate / generators
# legitimately produce (em-dash in comment headers, smart quotes in
# AI-generated step descriptions, etc.). Keeping the table small and
# explicit means we never silently mangle real script content.
_ASCII_FALLBACKS: dict[str, str] = {
    "\u2014": "--",   # em dash —
    "\u2013": "-",    # en dash –
    "\u2212": "-",    # minus sign −
    "\u2018": "'",    # left single quote ‘
    "\u2019": "'",    # right single quote ’
    "\u201c": '"',    # left double quote “
    "\u201d": '"',    # right double quote ”
    "\u2026": "...",  # ellipsis …
    "\u00a0": " ",    # non-breaking space (NBSP)
    "\u00b7": ".",    # middle dot ·
    "\u2022": "*",    # bullet •
    "\u00ab": "<<",   # «
    "\u00bb": ">>",   # »
    "\u00d7": "x",    # multiplication sign ×
}


def _normalise_to_ascii(text: str) -> str:
    """Replace common UTF-8 typographic characters with ASCII fallbacks
    so the file can be written with ``encoding="cp1252"`` cleanly.

    Why this exists
    ---------------
    The .usr file declares ``Encoding=ANSI`` (matching every VuGen-
    recorded sample we've seen). VuGen 25's IDE honours that
    declaration and reads the .c bodies through a CP1252 decoder. If
    we wrote UTF-8 high bytes under that contract, multi-byte
    sequences would render as mojibake AND the Solution Explorer
    would classify the script as "imported externally" and grey out
    the Action node. Stripping the typographic glyphs we emit in
    boilerplate (em-dash etc.) keeps the bytes round-trippable.

    Anything not in the fallback table falls through to the file
    writer's ``errors="replace"`` so genuinely exotic content
    (Chinese, Cyrillic, etc. embedded in payloads) becomes ``?``
    rather than crashing the IDE. Real recordings rarely hit this
    path because URLs are URL-encoded and JSON payloads are usually
    ASCII; if a user has a multilingual recording they can
    parameterise the literal post-export.
    """
    if not text:
        return text
    if all(ord(c) < 128 for c in text):
        return text  # fast path: already ASCII, no allocation needed
    for src, dst in _ASCII_FALLBACKS.items():
        if src in text:
            text = text.replace(src, dst)
    return text


def _render_script_upload_metadata(script_name: str) -> str:
    """Render the ``ScriptUploadMetadata.xml`` file VuGen 25 expects at
    the script root. Without it the Solution Explorer can't classify
    the script as "owned by VuGen" and falls back to read-only
    rendering — one of the inputs that produces the greyed-out
    Action node the user has been hitting.

    Schema mirrors what VuGen itself writes when "Open HAR as VuGen"
    creates a Web - HTTP/HTML script: an ordered list of
    ``FileEntry`` rows partitioned by Filter level
    (2=action, 4=config, 1=metadata).
    """
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<VugenScriptMetadata>\n'
        f'  <ScriptName>{script_name}</ScriptName>\n'
        f'  <Protocol>Web - HTTP/HTML</Protocol>\n'
        f'  <ActionFiles>\n'
        f'    <FileEntry Name="vuser_init.c" Filter="2" />\n'
        f'    <FileEntry Name="Action.c" Filter="2" />\n'
        f'    <FileEntry Name="vuser_end.c" Filter="2" />\n'
        f'  </ActionFiles>\n'
        f'  <GeneralFiles>\n'
        f'    <FileEntry Name="{script_name}.usr" Filter="4" />\n'
        f'    <FileEntry Name="default.cfg" Filter="4" />\n'
        f'    <FileEntry Name="default.usp" Filter="4" />\n'
        f'    <FileEntry Name="globals.h" Filter="2" />\n'
        f'    <FileEntry Name="Bookmarks.xml" Filter="1" />\n'
        f'    <FileEntry Name="Breakpoints.xml" Filter="1" />\n'
        f'    <FileEntry Name="ScriptUploadMetadata.xml" Filter="1" />\n'
        f'    <FileEntry Name="UserTasks.xml" Filter="1" />\n'
        f'    <FileEntry Name="data\\" Filter="1" />\n'
        f'  </GeneralFiles>\n'
        f'</VugenScriptMetadata>\n'
    )


def _render_usr() -> str:
    """The ``.usr`` file is VuGen's script descriptor — mdrv.exe parses
    it to discover the script's Vuser type, actions, and runtime config.

    Schema notes (verified against a real OpenText LoadRunner 25.3
    VuGen-recorded script — ``Type=QuickTest`` is the OLD pre-12.x
    schema; modern mdrv.dat does NOT contain a ``[QuickTest]`` section
    so it rejects the script with ``MERR-10769``).

    Modern schema (LR 12+ through 25+):
        ``Type=Multi`` — multi-protocol container
        ``ActiveTypes=QTWeb`` — the actual protocol(s); ``QTWeb`` is the
                                Web - HTTP/HTML protocol's mdrv.dat key.
        ``GenerateTypes`` / ``AdditionalTypes`` — must mirror
                                ``ActiveTypes`` for code generation.
        ``RunType=cci``       — the C interpreter (compiled-C-interpreter)
                                runtime that replays Action.c at speed.
        ``DevelopTool=Vugen`` — identifies the script source (Vugen vs
                                an external tool exporter).

    The ``[Interpreters]`` and ``[RunLogicFiles]`` sections aren't
    strictly required by mdrv for replay but VuGen's loader expects
    them — without ``[RunLogicFiles]`` referencing a ``.usp`` the
    Controller fails to schedule iterations correctly.

    ── "Action.c shows as greyed-out / read-only in VuGen" ─────────────
    Root cause of Gap 6a: VuGen's loader compares the ``Encoding=``
    declared here against the actual byte signature of each ``.c`` file.
    When the declared encoding (previously ``ANSI``) does NOT match what
    we actually wrote (UTF-8, see ``_layout_script_dir`` which opens
    every file with ``encoding='utf-8'``), VuGen opens the file in
    PROTECTED mode — the editor renders the contents but disables
    Save and the Solution Explorer marks the action as "read-only".
    The fix is to declare ``Encoding=UTF-8`` so VuGen agrees with what
    we wrote. We also pair this with a CRLF write in
    ``_layout_script_dir`` because the VuGen IDE further flags scripts
    with LF-only line endings as "external/imported", which is a second
    independent path to the same read-only state on Windows.
    """
    # ``ParameterFile=`` is intentionally EMPTY (not ``{script_name}.prm``).
    # Real VuGen-recorded scripts ship the field blank unless the user
    # has actually defined parameters; pointing at a non-existent ``.prm``
    # makes mdrv's parameng.dll fail to initialise with MERR-13985,
    # which then cascades into MERR-10176 (thread context not
    # initialised) — both reported as "errors" in the replay log.
    # When the LR Agent's enhancement step later adds parameters, it
    # will write a real ``.prm`` and update this field.
    return (
        "[General]\n"
        "Type=Multi\n"
        "DefaultCfg=default.cfg\n"
        "ParameterFile=\n"
        "GlobalParameterFile=\n"
        "NewFunctionHeader=1\n"
        "RunType=cci\n"
        "ActionLogicExt=action_logic\n"
        "LastActiveAction=Action\n"
        "MajorVersion=25\n"
        "MinorVersion=3\n"
        "ActiveTypes=QTWeb\n"
        "GenerateTypes=QTWeb\n"
        "AdditionalTypes=QTWeb\n"
        "DevelopTool=Vugen\n"
        "LastModifyVer=25.3.0.0\n"
        # The next three keys are emitted by VuGen 25's recorder and
        # the modern Solution Explorer expects them when classifying
        # a script as "owned by VuGen vs imported externally". With
        # them absent the IDE silently treats the script as foreign,
        # which manifests as the Action node showing greyed-out (the
        # bug the user has been reporting across iterations).
        "DFERebrandFlag=Done\n"
        "ParamLeftBrace={\n"
        "ParamRightBrace=}\n"
        "ScriptLanguage=C\n"
        "LastCodeGenerationVer=25.3.0.0\n"
        "DisableRegenerate=0\n"
        # NOTE on Encoding= : the sample VuGen-recorded .usr declares
        # ``ANSI`` even when the .c files are written as UTF-8. Earlier
        # iterations of this packager flipped this to ``UTF-8`` on the
        # theory that mismatched declared-vs-actual encodings caused
        # the editor to lock files read-only. The Sample.zip evidence
        # contradicts that — modern VuGen treats Encoding= here as
        # *recording* metadata, not file-encoding metadata, and
        # ``ANSI`` is what every VuGen-recorded script uses. Keep it
        # to match the Solution Explorer's "owned by VuGen" check.
        "Encoding=ANSI\n"
        "Description=\n"
        "ScriptLocale=en-US\n"
        # NOTE — earlier iterations emitted ``ProtectedScript=0`` here
        # as an explicit "no, the file is NOT write-protected" hint.
        # The Sample.zip evidence shows VuGen's own recorder OMITS
        # the key entirely (it relies on per-file Windows ACLs
        # instead). Keeping a key the canonical recorder doesn't
        # emit was a contributor to the "imported from foreign tool"
        # classification — modern VuGen 25 uses the EXACT key set
        # below as one of its "owned by VuGen" fingerprints.
        "[Actions]\n"
        "vuser_init=vuser_init.c\n"
        "Action=Action.c\n"
        "vuser_end=vuser_end.c\n"
        "[RunLogicFiles]\n"
        "Default Profile=default.usp\n"
        "[VuserProfiles]\n"
        "Profiles=Default Profile\n"
        "[CfgFiles]\n"
        "Default Profile=default.cfg\n"
        "[ExtraFiles]\n"
        "globals.h=\n"
        "[Modified Actions]\n"
        "vuser_init=0\n"
        "Action=1\n"
        "vuser_end=0\n"
        "[Recorded Actions]\n"
        "vuser_init=0\n"
        "Action=1\n"
        "vuser_end=0\n"
        # New in VuGen 25 — the IDE writes a ``[Replayed Actions]``
        # block alongside ``[Recorded Actions]`` to mark which actions
        # have been exercised by a previous replay run. Keeping it
        # present (with all-zero values for a fresh script) lets the
        # Solution Explorer render the per-action "replay status"
        # icons cleanly. Its absence is one of the inputs the modern
        # Runtime Settings dialog dereferences and was a contributor
        # to the "Cannot read properties of undefined (reading
        # 'Name')" stack trace the user hit.
        "[Replayed Actions]\n"
        "vuser_init=0\n"
        "Action=0\n"
        "vuser_end=0\n"
        "[Interpreters]\n"
        "vuser_init=cci\n"
        "Action=cci\n"
        "vuser_end=cci\n"
    )


# Run Logic Profile — drives how many iterations of each action run and
# in what order. mdrv reads this AFTER the .usr to schedule the replay.
#
# IMPORTANT — schema this MUST match (VuGen 25.x — verified byte-for-byte
# against a Sample.zip the user produced from "Open HAR as VuGen"):
#
#   The legacy bare-leaf format (``[Action]`` directly underneath
#   ``[RunLogicRunRoot]``) was tolerated by mdrv but the modern
#   Electron-based Runtime Settings dialog REJECTS it with::
#
#       RUNTIME SETTINGS ERROR
#       Cannot read properties of undefined (reading 'Name')
#
#   Root cause: the dialog walks each root's ``MercIniTreeSons`` list
#   and looks the children up as ``[<Root>:<Leaf>]`` sections. With
#   bare ``[Action]``, the lookup returns ``undefined`` and the next
#   ``.Name`` deref throws. The fix is to:
#
#     1. Rename leaves from ``[Action]`` → ``[RunLogicRunRoot:Action]``
#        (and the same for Init/End).
#     2. Drop the trailing ``;`` from ``MercIniTreeSons`` — VuGen 25
#        treats "Action" and "Action;" as different node names, and
#        the empty-string fragment after ``;`` becomes an undefined
#        leaf lookup. Real VuGen-recorded .usp files use a bare list
#        without the trailing separator.
#     3. Set leaf ``RunLogicActionType`` equal to the parent root's
#        type (``VuserRun`` / ``VuserInit`` / ``VuserEnd``) — NOT
#        the generic ``VuserAction`` we used to emit. The dialog
#        uses this field to decide which "phase" the leaf belongs to
#        and a generic value lands it in an undefined bucket.
#     4. Strip ``RunLogicActionOrder`` / ``RunLogicNumOfIterations``
#        / ``RunLogicRunMode`` / ``MercIniTreeSons`` from leaves —
#        the modern UI only writes the union we keep below, and any
#        extra keys interact with its serialiser to produce shapes
#        the deserialiser can't round-trip.
#     5. Add ``[RunLogicErrorHandlerRoot]`` + leaf — LR 25 introduced
#        an error-handler vuser phase; the dialog now expects 4 root
#        sections, not 3. Skipping it leaves the dialog dereferencing
#        ``cfg.usp.RunLogicErrorHandlerRoot.Name`` on undefined.
#     6. ``[Profile Actions]`` MUST come FIRST and carry MercIniTree
#        metadata of its own (``MercIniTreeFather=""`` +
#        ``MercIniTreeSectionName="Profile Actions"``).
#
# Keep ``RunLogicNumOfIterations="1"`` on the Run root by default —
# the LR Agent's scenario step overwrites it with the user's chosen
# iteration count (see ``stage1_scenario._patch_script_runtime``,
# which scopes the rewrite to ``[RunLogicRunRoot]`` so Init/End/
# ErrorHandler are not affected).
_DEFAULT_USP = """\
[Profile Actions]
MercIniTreeFather=""
MercIniTreeSectionName="Profile Actions"
Profile Actions name=vuser_init,Action,vuser_end
[RunLogicEndRoot]
MercIniTreeFather=""
MercIniTreeSectionName="RunLogicEndRoot"
MercIniTreeSons="vuser_end"
Name="End"
RunLogicActionOrder="vuser_end"
RunLogicActionType="VuserEnd"
RunLogicNumOfIterations="1"
RunLogicObjectKind="Group"
RunLogicRunMode="Sequential"
[RunLogicEndRoot:vuser_end]
MercIniTreeFather="RunLogicEndRoot"
MercIniTreeSectionName="vuser_end"
Name="vuser_end"
RunLogicActionType="VuserEnd"
RunLogicObjectKind="Action"
[RunLogicErrorHandlerRoot]
MercIniTreeFather=""
MercIniTreeSectionName="RunLogicErrorHandlerRoot"
MercIniTreeSons="vuser_errorhandler"
Name="ErrorHandler"
RunLogicActionOrder="vuser_errorhandler"
RunLogicActionType="VuserErrorHandler"
RunLogicNumOfIterations="1"
RunLogicObjectKind="Group"
RunLogicRunMode="Sequential"
[RunLogicErrorHandlerRoot:vuser_errorhandler]
MercIniTreeFather="RunLogicErrorHandlerRoot"
MercIniTreeSectionName="vuser_errorhandler"
Name="vuser_errorhandler"
RunLogicActionType="VuserErrorHandler"
RunLogicObjectKind="Action"
[RunLogicInitRoot]
MercIniTreeFather=""
MercIniTreeSectionName="RunLogicInitRoot"
MercIniTreeSons="vuser_init"
Name="Init"
RunLogicActionOrder="vuser_init"
RunLogicActionType="VuserInit"
RunLogicNumOfIterations="1"
RunLogicObjectKind="Group"
RunLogicRunMode="Sequential"
[RunLogicInitRoot:vuser_init]
MercIniTreeFather="RunLogicInitRoot"
MercIniTreeSectionName="vuser_init"
Name="vuser_init"
RunLogicActionType="VuserInit"
RunLogicObjectKind="Action"
[RunLogicRunRoot]
MercIniTreeFather=""
MercIniTreeSectionName="RunLogicRunRoot"
MercIniTreeSons="Action"
Name="Run"
RunLogicActionOrder="Action"
RunLogicActionType="VuserRun"
RunLogicNumOfIterations="1"
RunLogicObjectKind="Group"
RunLogicRunMode="Sequential"
[RunLogicRunRoot:Action]
MercIniTreeFather="RunLogicRunRoot"
MercIniTreeSectionName="Action"
Name="Action"
RunLogicActionType="VuserRun"
RunLogicObjectKind="Action"
"""


# ── In-place .usp repair ───────────────────────────────────────────────────
# Existing scripts on disk (recorded or imported before the leaf-section fix
# landed) carry the legacy template where every root has
# ``MercIniTreeSons=""`` and the leaf [Action] / [vuser_init] / [vuser_end]
# sections are missing. VuGen opens these files but renders the actions as
# greyed-out / read-only because the tree walker can't find any children
# under the three Group roots.
#
# We don't want to force users to re-record or re-import every time a
# template fix lands — too brittle and the user has been bitten by this
# enough times. So we ship a deterministic detector + rewriter that the
# pipeline calls on every script-load (Stage 0 import + Stage 2 validate).
# The detector's heuristic is conservative — it only repairs files that
# look UNAMBIGUOUSLY broken, so a hand-edited .usp with deliberate empty
# roots stays untouched.
def is_broken_default_usp(text: str) -> bool:
    """Return True when ``text`` is one of the two legacy .usp shapes
    that need rewriting to the VuGen 25 schema:

    Shape A — "empty roots, no leaves" (the original broken template):
      * has at least one of the three ``RunLogic*Root`` headers
      * AND every ``MercIniTreeSons`` line in those root sections is
        empty (``MercIniTreeSons=""``)
      * AND none of the leaf ``[Action]`` / ``[vuser_init]`` /
        ``[vuser_end]`` headers are present anywhere in the file.

    Shape B — "bare-leaf format" (the previous packager output):
      * has all three legacy roots populated AND
      * has bare ``[Action]`` / ``[vuser_init]`` / ``[vuser_end]``
        leaf sections (NOT the new ``[RunLogicRunRoot:Action]`` /
        ``[RunLogicInitRoot:vuser_init]`` / ``[RunLogicEndRoot:vuser_end]``
        format the modern Runtime Settings dialog requires) AND
      * is missing ``[RunLogicErrorHandlerRoot]`` (LR 25 added it).
      Bare-leaf scripts replay fine on mdrv, but the modern Electron
      Runtime Settings dialog throws "Cannot read properties of
      undefined (reading 'Name')" — see ``_DEFAULT_USP``'s comment
      block for the full root-cause analysis.

    ``text`` may be ``None``/``""``; both yield False so callers can
    pipe straight from a tolerant file read.

    A hand-edited .usp with the new ``[Root:Leaf]`` format is left
    alone — we only rewrite files we can confidently identify as
    machine-generated under one of the two known-bad templates.
    """
    if not text:
        return False
    has_root = (
        "[RunLogicRunRoot]"  in text
        or "[RunLogicInitRoot]" in text
        or "[RunLogicEndRoot]"  in text
    )
    if not has_root:
        return False

    # Shape B detection runs first — it's a stricter, more specific
    # match (every condition is positive) so it can't accidentally
    # catch hand-edited files.
    has_new_format = (
        "[RunLogicRunRoot:Action]"        in text
        or "[RunLogicInitRoot:vuser_init]" in text
        or "[RunLogicEndRoot:vuser_end]"   in text
    )
    has_bare_leaves = (
        "\n[Action]"     in text
        or "\n[vuser_init]" in text
        or "\n[vuser_end]"  in text
        # Also check the start-of-file edge in case [Action] is the
        # very first section header (it isn't in our templates, but
        # legacy hand-rolled files might).
        or text.startswith("[Action]")
        or text.startswith("[vuser_init]")
        or text.startswith("[vuser_end]")
    )
    has_error_handler = "[RunLogicErrorHandlerRoot]" in text
    if has_bare_leaves and not has_new_format and not has_error_handler:
        return True

    # Shape A detection — every Sons= line empty AND no leaves.
    sons_lines = [
        ln.strip() for ln in text.splitlines()
        if ln.strip().startswith("MercIniTreeSons=")
    ]
    if not sons_lines:
        return False
    if not all(ln == 'MercIniTreeSons=""' for ln in sons_lines):
        return False
    return (
        "[Action]"     not in text
        and "[vuser_init]" not in text
        and "[vuser_end]"  not in text
    )


def repair_default_usp_in_dir(script_dir: str) -> dict:
    """Idempotent in-place repair of ``script_dir/default.usp``. Returns
    ``{"repaired": bool, "reason": str, "path": str}``.

    Safe to call on every script-load — it's a no-op when the file is
    missing, already correct, or hand-edited. Writes CRLF + UTF-8 (no
    BOM) to match what the recorder produces, so a follow-up byte
    comparison against a freshly-recorded script stays clean.

    We deliberately overwrite the WHOLE file rather than surgically
    inserting the four leaf sections. Reason: the broken template's
    keys are byte-identical to the canonical template's root sections
    apart from ``MercIniTreeSons`` — any partial patch would have to
    re-write those root keys anyway, and a full overwrite eliminates
    a class of "partially repaired, still broken" outcomes if a future
    template tweak adds another field.

    Non-invasive: returns ``repaired=False`` with a reason string when
    we choose NOT to touch the file (missing, already canonical,
    looks hand-edited). Callers can log the reason without treating it
    as an error."""
    path = os.path.join(script_dir, "default.usp")
    if not os.path.isfile(path):
        return {"repaired": False, "reason": "not_present", "path": path}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            existing = fh.read()
    except OSError as exc:
        return {"repaired": False, "reason": f"read_error: {exc}",
                "path": path}
    if not is_broken_default_usp(existing):
        return {"repaired": False, "reason": "already_canonical_or_custom",
                "path": path}
    # Match the byte format the packager itself uses for fresh
    # exports — CP1252 + CRLF — so a follow-up byte comparison
    # against a freshly-recorded script stays clean. Earlier we wrote
    # this in UTF-8, but the .usr declares ``Encoding=ANSI`` and the
    # modern Solution Explorer reads .usp through a CP1252 decoder.
    # The .usp body is ASCII-only so this is lossless.
    try:
        with open(path, "w", encoding="cp1252", newline="\r\n",
                  errors="replace") as fh:
            fh.write(_DEFAULT_USP)
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
    except OSError as exc:
        return {"repaired": False, "reason": f"write_error: {exc}",
                "path": path}
    return {"repaired": True, "reason": "rewritten_with_leaf_sections",
            "path": path}


# ── Shared lookup tables for parameter emit branches ───────────────
#
# ``_UPDATE_TOKEN_MAP`` translates the spaced display tokens the UI
# sends (which mirror what VuGen's "Update value on" dropdown shows
# users — "Each iteration" / "Each occurrence" / "Once") into the
# canonical slashless VuGen tokens the .prm dialog parser actually
# expects (EachIteration / EachOccurrence / Once).
#
# The spaced form parses but causes VuGen 25's Date/Time engine to
# fall back to per-occurrence semantics — see the 2026-06-25 bug
# discussion in ``_render_prm``'s date_time branch. The mapping
# accepts both spaced and slashless input so a hand-crafted API
# call with the canonical token already baked in still works.
#
# Unknown tokens fall back to EachIteration (the most common policy)
# rather than emitting garbage — VuGen's parser is strict about
# valid GenerateNewVal values and rejects unknown ones outright.
_UPDATE_TOKEN_MAP = {
    "Each iteration":  "EachIteration",
    "each iteration":  "EachIteration",
    "EachIteration":   "EachIteration",
    "Each occurrence": "EachOccurrence",
    "each occurrence": "EachOccurrence",
    "EachOccurrence":  "EachOccurrence",
    "Once":            "Once",
    "once":            "Once",
}


def _compile_datetime_offset(p: dict) -> tuple[str, str]:
    """Translate a Date/Time parameter's structured offset fields
    (``offset_enabled``, ``offset_days``, ``offset_time``,
    ``offset_prior``) into the canonical VuGen ``.prm`` keys.

    Returns ``(offset_value, offset_type)`` where:

    * ``offset_value`` goes into ``Offset=<value>`` — either a
      VuGen offset token (``+1D`` / ``-3D`` for days-only offsets)
      or an integer-seconds count (when an HH:MM:SS time component
      is also configured), or the empty string when there's no
      offset.
    * ``offset_type`` goes into ``OffsetType=<type>`` — either
      ``None`` (the canonical no-offset / time-shifted case) or
      ``WorkdayOffset`` (the business-day mode). ``OffsetType``
      MUST be present or VuGen 25's dialog ignores ``Offset=``.

    Back-compat fallback: when the structured fields are absent
    (``offset_enabled`` missing or False) but a legacy ``offset``
    text field is present and non-blank, we pass that through
    verbatim. This keeps old saves rendering identically to before
    the 2026-06-26 structured-offset refactor.

    Sign handling: ``offset_prior=True`` inverts the sign so the
    user's stated "3 days prior" renders as ``-3D``. ``offset_days``
    is treated as the MAGNITUDE — the UI's number input accepts
    only non-negative values, the prior-flag controls direction.
    """
    enabled = bool(p.get("offset_enabled"))
    legacy = (p.get("offset") or "").strip()

    if not enabled:
        # No structured offset configured. Pass legacy text through
        # if present (covers older saved payloads + hand-crafted
        # API calls).
        return (legacy, "None")

    days_raw = p.get("offset_days") or 0
    try:
        days = max(0, int(days_raw))
    except (TypeError, ValueError):
        days = 0
    time_raw = (p.get("offset_time") or "00:00:00").strip()
    hh, mm, ss = 0, 0, 0
    try:
        parts = time_raw.split(":")
        if len(parts) >= 1:
            hh = max(0, int(parts[0]))
        if len(parts) >= 2:
            mm = max(0, min(59, int(parts[1])))
        if len(parts) >= 3:
            ss = max(0, min(59, int(parts[2])))
    except (TypeError, ValueError):
        hh, mm, ss = 0, 0, 0

    sign = -1 if p.get("offset_prior") else 1
    has_time = (hh, mm, ss) != (0, 0, 0)
    has_days = days > 0

    if not has_days and not has_time:
        # Checkbox is on but values are all zero — emit blank
        # offset, ``OffsetType=None``. Same as not-enabled.
        return ("", "None")

    wd = bool(p.get("working_days_only"))
    offset_type = "WorkdayOffset" if wd else "None"

    if has_days and not has_time:
        # Days-only — emit the readable +ND / -ND token (matches
        # the canonical samples).
        return (f"{'-' if sign < 0 else '+'}{days}D", offset_type)

    # Has a time component (with or without days) — fall back to
    # integer seconds, which VuGen accepts on the Offset= key.
    total_seconds = (days * 86400) + (hh * 3600) + (mm * 60) + ss
    return (str(sign * total_seconds), offset_type)


# ── Shared lookup tables for File-parameter dropdowns ──────────────
#
# ``_SELECT_NEXT_ROW_TOKEN_MAP`` and ``_OUT_OF_VALUES_TOKEN_MAP``
# translate the human-friendly display tokens the UI sends
# ("Sequential" / "Continue with last value") into the canonical
# .prm tokens VuGen 25's Parameter List dialog enumerator parses.
#
# Most VuGen builds accept BOTH forms (the spaced display string
# AND the canonical CamelCase token), but a few legacy builds
# stumble on the spaced form for ``SelectNextRow=`` and silently
# fall back to "Sequential" — so we normalise to canonical at
# emit time. The display tokens are kept as the wire format so
# the UI doesn't have to learn the canonical names.
#
# "Same line as <X>" gets special handling — the UI sends
# ``Same line as p_username`` (display form); the canonical .prm
# token is ``SameLineAs:p_username`` (colon-separated, no spaces).
_SELECT_NEXT_ROW_TOKEN_MAP = {
    "Sequential": "Sequential",
    "sequential": "Sequential",
    "Random":     "Random",
    "random":     "Random",
    "Unique":     "Unique",
    "unique":     "Unique",
}

_OUT_OF_VALUES_TOKEN_MAP = {
    "Continue with last value": "ContinueWithLastValue",
    "Continue cyclic":            "ContinueCyclic",
    "Abort":                       "Abort",
    "Abort vuser":                 "Abort",  # UI alias
    # Already-canonical forms pass through (for hand-crafted callers):
    "ContinueWithLastValue":       "ContinueWithLastValue",
    "ContinueCyclic":              "ContinueCyclic",
}


def _canonicalize_select_next_row(raw: str) -> str:
    """Translate the UI's display form of "Select next row" into
    the canonical .prm token VuGen's enumerator parses.

    Accepts:
      * "Sequential" / "Random" / "Unique" (display)
      * "Same line as <param>" (display) → "SameLineAs:<param>"
      * Already-canonical "SameLineAs:..." passes through
      * Unknown → "Sequential" (safe default)
    """
    s = (raw or "Sequential").strip()
    if s.lower().startswith("same line as "):
        sibling = s[len("same line as "):].strip()
        if sibling:
            return f"SameLineAs:{sibling}"
        return "Sequential"
    if s.startswith("SameLineAs:"):
        return s
    return _SELECT_NEXT_ROW_TOKEN_MAP.get(s, "Sequential")


def _resolve_dat_root(p: dict, params_by_name: dict) -> str:
    """Walk the ``share_with_param`` chain to find the root owner
    of the .dat file. Returns the root's ``param_name``.

    Cycles are impossible at this point (Stage 4 strips them in
    its post-pass), but we cap the walk at 50 hops as a defensive
    safety net — a corrupted payload shouldn't loop us forever.

    Self-resolution: if a parameter has no ``share_with_param``,
    it IS the root (returns its own name).
    """
    cur = p
    for _ in range(50):
        ref = (cur.get("share_with_param") or "").strip()
        if not ref:
            return cur.get("param_name") or ""
        nxt = params_by_name.get(ref)
        if nxt is None or nxt is cur:
            # Broken reference (validator should have cleared this)
            # — treat as own-.dat to avoid emitting a section that
            # points to a non-existent file.
            return cur.get("param_name") or ""
        cur = nxt
    return cur.get("param_name") or ""


def _build_dat_groups(parameters: list[dict]) -> dict:
    """Group File parameters by their resolved root .dat owner.

    Returns ``{root_name: [param, ...]}`` where each list is
    ordered with the root first, then siblings in the input
    order they appeared in ``parameters``. Non-file parameters
    are skipped.
    """
    file_params = [p for p in parameters
                   if (p.get("param_type") or "").strip() == "file"]
    params_by_name = {
        (p.get("param_name") or "").strip(): p for p in file_params
        if (p.get("param_name") or "").strip()
    }
    groups: dict = {}
    for p in file_params:
        root = _resolve_dat_root(p, params_by_name)
        if not root:
            continue
        groups.setdefault(root, [])
        if p not in groups[root]:
            groups[root].append(p)
    # Move the root to the front of each list so the .dat header
    # line ordering matches "root column first".
    for root, members in groups.items():
        members.sort(key=lambda m: 0 if (m.get("param_name") or "") == root else 1)
    return groups


def _csv_escape(v: str) -> str:
    """Minimal RFC-4180-ish CSV escaping. VuGen's table parser is
    tolerant of unquoted commas inside values when no other field
    on the row has a comma, but quoting is the safe bet — it lets
    a user paste comma-bearing values (e.g. "Smith, John") without
    accidentally splitting them across columns.
    """
    s = "" if v is None else str(v)
    if "," in s or '"' in s or "\n" in s or "\r" in s:
        return '"' + s.replace('"', '""') + '"'
    return s


def _dedupe_rows_for_count(rows: list, column_name: str) -> list:
    """Apply the same de-duplication / header-echo hygiene that
    ``_render_multi_column_dat`` and ``_render_dat_file`` use when
    actually writing the .dat. We need this externally so the
    ``NumberOfRows=`` key in the .prm agrees with the data row
    count VuGen will see in the file — otherwise the dialog flags
    a "parameter file integrity error" on load.
    """
    out = []
    seen = set()
    for r in (rows or []):
        s = "" if r is None else str(r).strip()
        if not s:
            continue
        if s == column_name:
            continue
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def _render_multi_column_dat(columns: list[tuple]) -> str:
    """Render a multi-column .dat file from a list of
    ``(column_name, rows)`` tuples (one tuple per parameter
    sharing the .dat).

    Row alignment: the longest column dictates the row count. Shorter
    columns are PADDED with their last non-empty value (mirroring
    VuGen's runtime "Continue with last value" out-of-values
    policy — the .dat itself shouldn't need padding under that
    policy, but we add it anyway so column N's row K is always
    well-defined even when the user supplies different-length
    row lists).

    Returns the rendered file content (header row + data rows,
    CRLF line endings handled by the caller).
    """
    if not columns:
        return ""
    # Header row.
    header = ",".join(_csv_escape(name) for name, _ in columns)
    # Align: find max row count, dedupe + drop header-echo per column
    # (same per-column hygiene as the single-column ``_render_dat_file``
    # so a column whose recorded value coincides with the column name
    # doesn't double-echo).
    cleaned = []
    for name, rows in columns:
        out = []
        seen = set()
        for r in (rows or []):
            s = "" if r is None else str(r).strip()
            if not s:
                continue
            if s == name:
                continue
            if s in seen:
                continue
            seen.add(s)
            out.append(s)
        cleaned.append(out)
    max_rows = max((len(c) for c in cleaned), default=0)
    if max_rows == 0:
        # No data rows — emit just the header line + one blank
        # data row so VuGen's "Loaded N rows" counter doesn't show
        # 0 (some 25.x builds show "no data file" in that case).
        body = ",".join("" for _ in columns)
        return header + "\n" + body + "\n"
    lines = [header]
    for i in range(max_rows):
        cells = []
        for col_idx, col_rows in enumerate(cleaned):
            if i < len(col_rows):
                cells.append(_csv_escape(col_rows[i]))
            elif col_rows:
                # Pad with the column's last value.
                cells.append(_csv_escape(col_rows[-1]))
            else:
                cells.append("")
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


def _render_prm(parameters: list[dict], script_name: str) -> str:
    """Render a VuGen ``.prm`` parameter file from the Stage 4
    ``parameters[]`` list. Each entry becomes one
    ``[parameter:<NAME>]`` section; the keys we emit per type match
    what VuGen IDE writes when a user creates the parameter through
    the UI.

    The ``.prm`` format is a quirky INI dialect:
      * Section names are case-sensitive (``[parameter:NAME]``, lower
        ``parameter:`` literal).
      * Boolean keys use ``True`` / ``False`` (not ``true``/``false``).
      * File-type rows reference ``Filename=<NAME>.dat`` — relative to
        the script dir.

    We keep the emitted keys to the union of what VuGen 12.x..25.x
    actually reads; unknown keys are ignored by older builds, so the
    ``.prm`` stays forward-compatible.

    ── NO ``[General]`` SECTION ───────────────────────────────────────
    Earlier iterations of this emitter prefixed the file with a
    ``[General]`` block carrying ``ParameterFile=<this-very-file>.prm``
    + ``GlobalParameterFile=<this-very-file>.prm``. That was a copy-
    paste of the .usr's schema, but the .prm has its own contract:
    parameng.dll (the LoadRunner Parameter Engine) treats a
    ``[General]`` section inside a .prm as a directive to RECURSIVELY
    LOAD the file named by ``ParameterFile=``. When that key points
    BACK AT THE SAME .prm we just opened, parameng tries to re-enter
    its own parser, blows out the loader stack, and per-process-init
    crashes with ``EXCEPTION_ACCESS_VIOLATION`` in parameng.dll.
    The follow-up "thread context wasn't initialized" error is just
    the cascade — every subsequent service call from cci.dll fails
    because parameng never finished its init handshake.

    Real VuGen-recorded .prm files (e.g. ogarling/LR-script-demo on
    GitHub, the PerformIQ Wiki reference, every Sample.zip I've
    inspected) contain EXCLUSIVELY ``[parameter:NAME]`` sections —
    no leading ``[General]`` block, no script-level keys. The
    ``[General]`` block + ``ParameterFile=`` / ``GlobalParameterFile=``
    keys all live in the .USR (the script descriptor), not the .prm.
    Bug reported by the user 2026-06-24 with two screenshots showing
    ``parameng.dll`` access-violating at per-process-init the moment
    Action.c references ``{p_contactId}``; fix verified by re-running
    the same script after this change.
    """
    if not parameters:
        return ""
    out: list[str] = []
    for p in parameters:
        pname = (p.get("param_name") or "").strip()
        ptype = (p.get("param_type") or "").strip()
        if not pname or not ptype:
            continue
        out.append(f"[parameter:{pname}]\n")
        # VuGen 12.x..25.x's "Parameter List" dialog enumerates the
        # ``[parameter:NAME]`` sections it shows in its left-pane list by
        # looking for the ``OriginalParameterName=`` key. Sections that
        # only carry ``ParamName=`` parse cleanly but are SILENTLY
        # DROPPED from the dialog enumeration — the parameter is
        # technically defined in the .prm and the {param} expansion in
        # Action.c still resolves, but the user can't see / edit /
        # reconfigure it through the IDE. This was exactly the bug
        # the user reported for Date/Time parameters: the .prm had the
        # right ``[parameter:expectedDeliverydate]`` block but the
        # Parameter List dialog only showed the File-type rows (which
        # were the only sections that emitted ``OriginalParameterName``
        # historically). The keys ``ParamName`` + ``OriginalParameterName``
        # are paired on EVERY type now, top of every section, so the
        # dialog enumeration is bullet-proof regardless of which type
        # the user picks.
        out.append(f"ParamName={pname}\n")
        out.append(f"OriginalParameterName={pname}\n")
        if ptype == "file":
            # ── 2026-06-26: multi-column .dat support ────────────────
            # Build the share-group map once per ``_render_prm`` call
            # (idempotent / O(N) so caching is fine). Each File
            # parameter either OWNS its .dat (group of 1) or SHARES
            # another parameter's .dat (group of >= 2). The root of
            # the group dictates:
            #   * the .dat filename (``Table=<root>.dat``);
            #   * the column ordering (root column first);
            #   * the total ``ColumnsCount`` in the section.
            #
            # Each parameter still gets its own ``[parameter:NAME]``
            # section — the share is at the FILE level, not the
            # section level. Two sections both saying
            # ``Table=credentials.dat`` with different
            # ``ColumnName=`` is exactly how VuGen represents a
            # multi-column shared-row setup.
            if "_dat_groups_cache" not in locals():
                _dat_groups_cache = _build_dat_groups(parameters)
                _params_by_name_cache = {
                    (q.get("param_name") or "").strip(): q
                    for q in parameters
                    if (q.get("param_type") or "").strip() == "file"
                }
            root_pname = _resolve_dat_root(p, _params_by_name_cache) or pname
            group = _dat_groups_cache.get(root_pname, [p])
            # Column position within the group (1-based, matching
            # VuGen's Column= numbering).
            try:
                column_index_1based = next(
                    i for i, m in enumerate(group, start=1)
                    if (m.get("param_name") or "") == pname
                )
            except StopIteration:
                column_index_1based = 1
            columns_count = len(group)
            column_name = (p.get("column_name") or "").strip() or pname

            # Build the de-duplicated row list (drop any row that
            # equals the column header). For sharing parameters
            # the column header is the parameter's column_name,
            # NOT the root's. ``NumberOfRows=`` must agree with
            # what _render_multi_column_dat actually writes, so
            # we apply the SAME hygiene used in the .dat renderer.
            _raw_rows = p.get("rows") or [p.get("value") or ""]
            _dat_rows = [str(r).strip() for r in _raw_rows
                         if str(r).strip() and str(r).strip() != column_name]
            rows = _dat_rows or [p.get("value") or ""]
            # Write the canonical key set that VuGen 25's "Parameter
            # List" dialog reads to populate the File path / Column
            # selector. The previous emit was missing a few keys
            # (the explicit "first line is the column name" toggle)
            # which left the dialog showing an empty File path field
            # even though the .dat file was next to the .prm — exactly
            # the bug the user reported ("No file path"). The fix below
            # mirrors the .prm a VuGen-recorded script writes when the
            # user creates the parameter through the IDE.
            #
            # CRITICAL — Type token: ``Type=Table`` (NOT ``Type=File``).
            # The MicroFocus VuGen UI calls this type "File" in its
            # dropdown, but the underlying .prm contract VuGen's
            # "Parameter List" dialog enumerator parses uses
            # ``Type=Table`` as the token. Evidence:
            #
            #   * Real recorded .prm files (ogarling/LR-script-demo and
            #     PerformIQ Wiki reference) use ``Type="Table"`` for
            #     all single-column data-file parameters — i.e. the
            #     exact UI workflow we generate here.
            #   * The Gatling AI extension's loadrunner-conversion
            #     skill (gatling/gatling-ai-extensions) reads
            #     ``ColumnName=`` / ``Delimiter=`` / ``SelectNextRow=``
            #     under the same section without referencing a
            #     ``Type=File`` token.
            #   * Empirical: with ``Type=File`` the user reported the
            #     section was COMPLETELY ABSENT from VuGen 25's
            #     Parameter List dialog tree on 2026-06-24 — the
            #     enumerator doesn't recognise "File" as a type token,
            #     so the section is silently dropped.
            #
            # The earlier failure mode ("data file does not exist" with
            # ``Type=Table``) had a DIFFERENT root cause — a stale
            # ``Filename=``/``Column=`` key pair that the dialog
            # couldn't reconcile with the .dat. That's now fixed by
            # writing both keys + the matching header row in the .dat.
            # Keep ``Type=Table`` here to stay aligned with the
            # canonical VuGen recording convention so the enumerator
            # picks the section up. SAP-GUI multi-cell array fills
            # are an entirely separate workflow that doesn't share
            # this code path (they use ``sapgui_table_fill_data``
            # with a dedicated multi-column table structure).
            out.append("Type=Table\n")
            # ── CANONICAL KEYS: ``Table=`` + ``ColumnName=`` ──────────
            # These are what VuGen 25's Parameter List dialog actually
            # reads to populate the "File path:" textbox and the
            # column picker on FIRST LOAD. Evidence:
            #
            #   * PerformIQ Wiki sample (Generating_LoadRunner_PRM_file):
            #     ``Table="Users.dat"`` + ``ColumnName="FirstName"``
            #   * Real-user .prm on StackOverflow (35226586):
            #     ``Table=...`` + ``ColumnName="Col 1"`` +
            #     ``Delimiter="|"`` + ``TableLocation="C:\\temp"``
            #   * MicroFocus VuGen 26.1 docs ("Parameter types"):
            #     "Each column holds the data for one parameter"
            #
            # User reported 2026-06-25 that the "File path" stayed
            # blank in VuGen's dialog even after the parameng init
            # crash was fixed — the cause was that we were emitting
            # only ``Filename=`` / ``Column=`` (the legacy aliases),
            # which VuGen 25's dialog ignores during first-load
            # auto-populate. The fix is to lead with the canonical
            # keys so the textbox is pre-filled with ``p_contactId.dat``
            # without the user having to click "Browse".
            # ``Table=<root>.dat`` — all members of a sharing group
            # point to the SAME .dat file. ``ColumnName=`` is the
            # user-chosen header for THIS parameter's column.
            out.append(f"Table={root_pname}.dat\n")
            out.append(f"ColumnName={column_name}\n")

            # ── LEGACY ALIASES (back-compat for VuGen 12.x / older) ──
            # ``Filename=`` mirrors ``Table=``; ``Column=`` accepts
            # either a column name (12.x) or a column NUMBER (modern).
            # We emit the NUMBER form so VuGen 25's "By number" radio
            # in the Parameter List dialog gets a definite default.
            out.append(f"Filename={root_pname}.dat\n")
            out.append(f"Column={column_index_1based}\n")

            out.append("ColumnType=string\n")
            # ── Canonical SelectNextRow translation. The UI sends
            # "Sequential" / "Random" / "Unique" / "Same line as <P>";
            # the canonical .prm form uses "SameLineAs:<P>" (no
            # spaces). Some VuGen builds fall back to "Sequential"
            # when they encounter the spaced form, which silently
            # breaks the multi-column row alignment.
            select_next_canon = _canonicalize_select_next_row(
                p.get("select_next_row") or "Sequential"
            )
            out.append(f"SelectNextRow={select_next_canon}\n")
            out.append(f"UpdateValueOn={p.get('update_value_on') or 'Each iteration'}\n")
            # ``OutOfRangePolicy=`` — accept BOTH the new
            # ``when_out_of_values`` wire field AND the legacy
            # ``out_of_range`` for back-compat, then translate the
            # display token to canonical CamelCase.
            oov_raw = (
                p.get("when_out_of_values")
                or p.get("out_of_range")
                or "Continue with last value"
            )
            oov_canon = _OUT_OF_VALUES_TOKEN_MAP.get(
                oov_raw, "ContinueWithLastValue"
            )
            out.append(f"OutOfRangePolicy={oov_canon}\n")
            # ``StartRow=2`` because row 1 is now the column header
            # (matching VuGen's own behaviour when the user creates a
            # table parameter from the IDE).
            out.append("StartRow=2\n")
            # ``TableLocation=Local`` tells VuGen the .dat is shipped
            # alongside the .prm in the script directory (resolve
            # ``Table=`` relative to the .prm's folder). Without it
            # VuGen falls back to an absolute-path heuristic and the
            # File path textbox stays blank in some 25.x builds.
            out.append("TableLocation=Local\n")
            out.append(f"ColumnsCount={columns_count}\n")
            out.append("Delimiter=,\n")
            # First line of the .dat IS the column name.
            out.append("FirstDataLineIsName=True\n")
            # NumberOfRows counts data rows only — the header row is
            # excluded by VuGen's row counter when FirstDataLineIsName
            # is True. Mirroring that convention here keeps the IDE
            # status bar's "Loaded N rows" hint accurate.
            #
            # For sharing parameters, NumberOfRows must reflect the
            # MAX rows across all columns (matches what
            # _render_multi_column_dat actually writes after padding
            # shorter columns with their last value). Otherwise the
            # dialog shows "Loaded N rows" but the file has more —
            # not a runtime error, but confusing on the status bar.
            if columns_count > 1:
                group_max_rows = max(
                    (len(_dedupe_rows_for_count(
                        m.get("rows") or [m.get("value") or ""],
                        (m.get("column_name") or "").strip() or m.get("param_name") or "",
                    )) for m in group),
                    default=len(rows),
                )
                out.append(f"NumberOfRows={group_max_rows}\n")
            else:
                out.append(f"NumberOfRows={len(rows)}\n")
            # ``OriginalValue=`` is a canonical key the PerformIQ
            # sample carries on every type. VuGen uses it as a
            # "fallback if the .dat is missing" — emitting it blank
            # is fine; emitting it absent occasionally trips legacy
            # VuGen builds when ``TableLocation=Local`` is set.
            out.append("OriginalValue=\n")
        elif ptype == "random_number":
            # VuGen's canonical Random parameter section. Keys observed
            # in real VuGen-recorded .prm files (e.g.
            # ogarling/LR-script-demo). The dialog enumerator reads
            # ``Type=Random`` + ``MinValue=`` + ``MaxValue=``; the
            # historical ``Type=Random Number`` / ``Min=`` / ``Max=``
            # form parses but leaves the Min/Max boxes blank in the
            # dialog (the user reported this back in 2026-06-22), so
            # we emit the canonical names first and the legacy aliases
            # afterwards as a back-compat safety net.
            #
            # ``Format`` defaults to ``%lu`` (unsigned long) to match
            # the example the user showed from VuGen's dialog. The
            # UI exposes %01lu..%08lu zero-padded variants for fields
            # that need a fixed width.
            #
            # ``GenerateNewVal`` is mapped from the spaced display
            # token the UI sends ("Each iteration" etc.) to the
            # canonical slashless VuGen token via
            # ``_UPDATE_TOKEN_MAP`` (shared with Date/Time so the
            # contract is consistent across both types).
            mn = int(p.get("min") or 1)
            mx = int(p.get("max") or 4_294_967_295)
            uv_raw = (p.get("update_value_on") or "Each iteration").strip()
            uv_canon = _UPDATE_TOKEN_MAP.get(uv_raw, "EachIteration")
            out.append("Type=Random\n")
            out.append(f"Format={p.get('format') or '%lu'}\n")
            out.append(f"MinValue={mn}\n")
            out.append(f"MaxValue={mx}\n")
            out.append(f"GenerateNewVal={uv_canon}\n")
            out.append("OriginalValue=\n")
            # Legacy aliases — harmless when the parsing VuGen build
            # doesn't recognise them.
            out.append(f"Min={mn}\n")
            out.append(f"Max={mx}\n")
        elif ptype == "date_time":
            # VuGen's canonical Date/Time section.
            #
            # ── Canonical key set (verified against real VuGen-recorded
            #    .prm files + the public PerformIQ / MicroFocus
            #    community samples) ──
            #
            #     Type=DateTime               (slashless token; NOT "Date/Time")
            #     Format=<strftime mask>      (e.g. %Y-%m-%d, %H:%M:%S)
            #     Offset=                     (blank by default; tokens like +1D / -2H)
            #     OffsetType=None             (canonical when offset is blank)
            #     WorkingDaysOnly=No          (we have no business-day logic)
            #     GenerateNewVal=EachIteration  (NO SPACE — canonical token)
            #     OriginalValue=              (blank; PerformIQ canonical)
            #
            # CRITICAL — three bugs that historically broke Date/Time
            # in VuGen 25 are guarded against here:
            #
            #   1. ``Type=Date/Time`` (slashed): VuGen 25's enumerator
            #      splits Type values on non-alphanumerics, so the
            #      slashed form parses as ``["Date", "Time"]`` which
            #      doesn't match any registered type — the section is
            #      silently dropped from the dialog. Always use the
            #      slashless ``DateTime`` token (the UI dropdown LABEL
            #      has the slash, the .prm CONTRACT does not).
            #   2. ``GenerateNewVal=Each iteration`` (with space):
            #      Real VuGen-recorded .prm files use the slashless,
            #      spaceless ``EachIteration`` token. The spaced form
            #      "Each iteration" parses but VuGen's Date/Time
            #      engine treats the trailing word as a separate
            #      enum value and falls back to the default
            #      ``EachOccurrence`` policy — so {paramName} renders
            #      a fresh timestamp on every reference instead of
            #      caching one per iteration. The user reported
            #      2026-06-25: "Time is not working" — this was a
            #      contributor.
            #   3. ``Offset=0`` numeric default: legacy VuGen builds
            #      accepted bare ``0`` as "zero seconds", but VuGen 25
            #      treats a bare numeric Offset as a UNIX-timestamp
            #      epoch literal and tries to coerce it through
            #      strftime — which silently fails. Canonical samples
            #      leave the key BLANK when there's no offset. We
            #      pass the user's input through verbatim when given
            #      (so ``+1D`` / ``-2H`` survive), default to blank
            #      when absent.
            # ── 2026-06-26: Offset is now STRUCTURED — replaces the
            # historical free-form text input. The UI sends:
            #   offset_enabled    — bool, checkbox
            #   offset_days       — int, number of days
            #   offset_time       — "HH:MM:SS" string
            #   offset_prior      — bool, "Prior to current date"
            #                       (inverts the sign)
            #   working_days_only — bool, "Working days only"
            # The historical ``offset`` text field is preserved for
            # back-compat: when ``offset_enabled`` is missing AND
            # ``offset`` is non-blank, we pass ``offset`` through
            # verbatim (covers old saves and any hand-crafted API
            # callers).
            offset_str, offset_type = _compile_datetime_offset(p)
            wd_flag = bool(p.get("working_days_only"))
            uv_raw = (p.get("update_value_on") or "Each iteration").strip()
            uv_canon = _UPDATE_TOKEN_MAP.get(uv_raw, "EachIteration")
            out.append("Type=DateTime\n")
            out.append(f"Format={p.get('format') or '%Y-%m-%d'}\n")
            out.append(f"Offset={offset_str}\n")
            out.append(f"OffsetType={offset_type}\n")
            out.append(f"WorkingDaysOnly={'Yes' if wd_flag else 'No'}\n")
            out.append(f"GenerateNewVal={uv_canon}\n")
            out.append("OriginalValue=\n")
        out.append("\n")
    return "".join(out)


def _render_dat_file(rows: list[str], column_name: str = "") -> str:
    """Render a single-column .dat file. VuGen .dat files are CSV-ish
    plain text — one row per line, terminated with the platform's
    newline. The FIRST line MUST be the column name (matching the
    ``Column=<name>`` and ``FirstDataLineIsName=True`` keys we emit
    in the .prm). Subsequent lines are the data values.

    Without the header row, VuGen's "Parameter List" dialog opens to
    a "the data file does not exist" panel even when the file is
    sitting right next to the .prm — VuGen's loader treats a
    headerless .dat as malformed under a ``FirstDataLineIsName=True``
    .prm contract.

    Defensive de-dup of the column-name row
    ---------------------------------------
    Stage 4 (and the UI's textarea) sometimes hand us a ``rows[]``
    array whose first element is the parameter name itself — typically
    because the user typed it into the textarea thinking they had to
    add the column header manually, or because a downstream
    serialisation round-trip merged the header row back into the
    data rows. We strip ANY row that exactly equals the column name
    here so the rendered .dat never has the param name reappear as a
    data value (which would otherwise replay as the literal string
    "<param_name>" the first time VuGen cycles through the file —
    exactly the bug the user hit on 2026-06-22 with ``p_email.dat``
    containing ``p_email\\np_email\\nhello@hi21.com``).

    We emit LF inside the body; the caller writes the file with the
    same CRLF convention used for the rest of the script files. When
    ``column_name`` is empty we fall back to "Column 1" so the file
    is still openable in older VuGen builds that don't read the
    header row.
    """
    rows = list(rows or [])
    header = column_name.strip() or "Column 1"
    # Drop any row that exactly equals the column header — that's a
    # data-row reflection of the header, not a real value. Compared
    # case-sensitively and after stripping whitespace, mirroring how
    # VuGen's CSV reader normalises rows on load.
    cleaned: list[str] = []
    for r in rows:
        s = str(r).strip()
        if s == header:
            continue
        cleaned.append(s)
    # If de-duplication emptied the file, leave it header-only. A
    # zero-data .dat is still a valid VuGen file (the dialog opens
    # cleanly) — much better UX than shipping the param name itself
    # as the sole data row.
    if not cleaned:
        return f"{header}\n"
    body = "\n".join(cleaned)
    return f"{header}\n{body}\n"


def _layout_script_dir(script_dir: str, action_c: str, script_name: str,
                       *, data_src_dir: str | None = None,
                       parameters: list[dict] | None = None,
                       overwrite: bool = True) -> dict:
    """Write the 5-file VuGen scaffold into ``script_dir``. Returns a
    summary dict the caller can log.

    If ``data_src_dir`` is given, every ``t<N>.*`` file already written
    there is copied into ``script_dir/data/`` so the script folder
    matches what VuGen IDE expects (Action.c + snapshots + manifests
    living side-by-side). The original ``data_src_dir`` is left
    intact — the packager treats it as read-only."""
    if overwrite and os.path.isdir(script_dir):
        shutil.rmtree(script_dir, ignore_errors=True)
    os.makedirs(script_dir, exist_ok=True)

    # When the user has parameterised values via Step 7, swap the
    # default empty ``ParameterFile=`` line in the .usr for one that
    # points at ``<script>.prm``. Older recorder zips (pre-Step-7)
    # ship ``parameters=None`` and keep the field blank — VuGen
    # tolerates a blank field cleanly, the line we replace is still
    # present, just unset. Centralising the toggle here keeps
    # _render_usr() declarative and _render_prm() purely a
    # transformation of allowed_vars.parameters[].
    has_parameters = bool(parameters)
    usr_text = _render_usr()
    if has_parameters:
        usr_text = usr_text.replace(
            "ParameterFile=\n",
            f"ParameterFile={script_name}.prm\n",
            1,
        )
        # NOTE — ``GlobalParameterFile=`` MUST stay BLANK. It points
        # at a SHARED parameter file used across multiple scripts in
        # a Controller scenario (think "central pool of test
        # accounts"), NOT at the same .prm we just emitted. Pointing
        # both keys at the same file makes parameng.dll load it
        # twice for a single vuser — once via ParameterFile= and
        # once via GlobalParameterFile= — which conflicts the
        # parameter-table entries (each parameter gets registered
        # twice with the same name) and trips a NULL deref during
        # per-process-init. The user reported the resulting crash
        # 2026-06-24:
        #
        #   Exception was raised when calling per-process-init
        #   function in extension parameng.dll: System Exceptions:
        #   EXCEPTION_ACCESS_VIOLATION
        #
        # Leaving the key blank matches every VuGen-recorded .usr
        # I've inspected (the canonical convention; a non-empty
        # GlobalParameterFile= is exclusively a Controller-side
        # opt-in for shared parameter pools).

    # NOTE — earlier iterations of this packager auto-prepended
    # ``#include "globals.h"`` to Action.c on the (untested) hypothesis
    # that VuGen's Solution Explorer used the include as a "real
    # action" marker. A side-by-side comparison against a script that
    # VuGen 25 itself produced (Sample.zip) showed the recorded
    # Action.c / vuser_init.c / vuser_end.c carry NO ``#include``
    # directives — the include is implicit via [ExtraFiles] in the
    # .usr. Keeping the prepend on top of an Action.c that came from
    # the recorder was creating a hybrid file that VuGen 25's modern
    # Runtime Settings parser couldn't categorise, which (combined
    # with the legacy bare-leaf .usp section names below) is what
    # produced "Cannot read properties of undefined (reading 'Name')".
    # We now ship Action.c exactly as the upstream supplied it.
    #
    # We DO normalise common UTF-8 typographic characters (em-dash,
    # smart quotes, ellipsis) to their ASCII equivalents in the .c
    # files so the on-disk bytes match the ``Encoding=ANSI`` we
    # declare in the .usr. The sample VuGen-recorded scripts ship
    # ANSI-encoded ASCII content; declaring ANSI while writing UTF-8
    # high bytes was what made the IDE classify the script as
    # "imported from external tool" and lock the editor.
    files: dict[str, str] = {
        "Action.c":           _normalise_to_ascii(action_c),
        "vuser_init.c":       _VUSER_INIT,
        "vuser_end.c":        _VUSER_END,
        "globals.h":          _GLOBALS_H,
        "default.cfg":        _DEFAULT_CFG,
        "default.usp":        _DEFAULT_USP,
        f"{script_name}.usr": usr_text,
        # IDE-state stub files — VuGen 25's Solution Explorer reads
        # these on script-load and a missing file (especially
        # ScriptUploadMetadata.xml) is what triggers the "external
        # tool" classification that greys out the Action node. Empty
        # / minimal valid XML satisfies the parser without mocking
        # state we don't actually have. ``Sample.zip`` ships the
        # exact bytes we copy below.
        "Bookmarks.xml": (
            '<?xml version="1.0" encoding="utf-8"?><Bookmarks />'
        ),
        "Breakpoints.xml": '<BreakpointsRoot Version="1" />',
        "UserTasks.xml": (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<App Name="Virtual User Generator">\n'
            '  <Tasks />\n'
            '</App>'
        ),
        "ScriptUploadMetadata.xml": _render_script_upload_metadata(script_name),
        # ``combined_<script>.c`` is the single-translation-unit roll-up
        # the C interpreter compiles. mdrv generates it on first replay
        # if missing, but VuGen 25's Solution Explorer reads it eagerly
        # to populate the "Combined Script" preview tab — a missing
        # file leaves the tab blank and is one of the inputs the
        # Runtime Settings dialog dereferences when populating its
        # action picker.
        f"combined_{script_name}.c": (
            '#include "lrun.h"\n'
            '#include "globals.h"\n'
            '#include "vuser_init.c"\n'
            '#include "Action.c"\n'
            '#include "vuser_end.c"\n'
        ),
    }
    if has_parameters:
        # The .prm file goes alongside Action.c at the script root.
        files[f"{script_name}.prm"] = _render_prm(parameters, script_name)
        # ── 2026-06-26: emit ONE .dat per share-group ──────────────
        # Historically we wrote one .dat per File parameter (named
        # ``<param_name>.dat``). With sibling sharing (e.g. P2 says
        # ``share_with_param=P1``), N parameters now share ONE
        # multi-column .dat named after the GROUP ROOT.
        #
        # Singleton groups (no ``share_with_param``) still emit
        # ``<param_name>.dat`` — the file name and content are
        # IDENTICAL to the pre-2026-06-26 behaviour because the
        # multi-column renderer collapses to a single header +
        # single-column rows when ``len(columns) == 1``.
        groups = _build_dat_groups(parameters)
        for root_pname, members in groups.items():
            if not root_pname:
                continue
            columns = []
            for m in members:
                col_name = (
                    (m.get("column_name") or "").strip()
                    or (m.get("param_name") or "").strip()
                )
                col_rows = m.get("rows") or [m.get("value") or ""]
                columns.append((col_name, col_rows))
            files[f"{root_pname}.dat"] = _render_multi_column_dat(columns)
    written: list[str] = []
    total_bytes = 0
    # CRLF line endings + ANSI/CP1252 encoding for source files. The
    # earlier "Encoding=UTF-8 + utf-8 file write" path matched on
    # paper but VuGen 25's modern Solution Explorer reads the
    # declared ``Encoding=ANSI`` in the .usr (matching every sample
    # we've seen produced by VuGen itself) and tries to decode the
    # .c bodies as CP1252. Writing UTF-8 high bytes under that
    # contract produces mojibake AND causes the "Action greyed out"
    # classification. Since ``_normalise_to_ascii`` above strips the
    # only common non-ASCII content we generate (typographic chars in
    # comment headers), encoding="cp1252" with errors="replace" is
    # safe — anything truly exotic falls back to ``?`` rather than
    # crashing the IDE.
    line_sep = "\r\n"
    for name, body in files.items():
        path = os.path.join(script_dir, name)
        # XML files must stay UTF-8 (they declare so explicitly in
        # their prolog). Source / config files use CP1252 to match
        # the ``Encoding=ANSI`` declared in the .usr.
        file_encoding = "utf-8" if name.endswith(".xml") else "cp1252"
        with open(path, "w", encoding=file_encoding,
                  newline=line_sep, errors="replace") as fh:
            fh.write(body)
        # Belt-and-braces: explicitly clear any read-only attribute
        # the file system may have inherited from a parent directory
        # snapshot, antivirus quarantine, etc. ``os.chmod`` is a no-op
        # on Windows when the file is already writable but cures the
        # rare case where ``shutil.copy2`` inherited a read-only flag
        # from the source.
        try:
            os.chmod(path, 0o644)
        except OSError:
            pass
        written.append(name)
        total_bytes += len(body.encode("utf-8"))

    # Optional: copy the snapshots produced by ``snapshot_writer`` into
    # the script's data/ subfolder. We use copytree-style semantics but
    # without copytree() — the source might not exist (when no snapshots
    # were written, e.g. all WS / static) and copytree() throws on that.
    #
    # The source directory layout varies by upload path:
    #
    #   (a) Recorder path: ``data_src_dir`` itself contains the
    #       ``t<N>.inf`` files at top level (the recorder writes them
    #       flat into ``outputs/data/``).
    #
    #   (b) Correlator upload path: the user uploads a VuGen-exported
    #       ``data/`` zip, which we extract into
    #       ``workspace/snapshots/``. The zip's INTERNAL root happens
    #       to be ``data/`` (VuGen's convention), so files actually
    #       land at ``workspace/snapshots/data/t<N>.inf`` — one level
    #       deeper than the recorder path.
    #
    # The historical ``os.listdir`` + ``os.path.isfile`` filter only
    # covered case (a) — case (b) saw a single ``data/`` entry, failed
    # the ``isfile`` check, and silently skipped EVERY snapshot. That
    # left the VuGen Recording Snapshot pane empty for every step the
    # ``Snapshot=t<N>.inf`` attribute pointed at — the exact bug the
    # user reported repeatedly ("snapshots are missing from data").
    #
    # We now resolve the effective source dir before copying: prefer a
    # ``data/`` subfolder when it carries ``t<N>.inf`` files, otherwise
    # use ``data_src_dir`` itself when it has them at top level. If
    # neither layout matches we walk recursively as a last resort so
    # the export is robust to future repackaging quirks.
    def _has_inf_files(path: str) -> bool:
        if not os.path.isdir(path):
            return False
        try:
            for entry in os.listdir(path):
                if entry.lower().endswith(".inf") and os.path.isfile(
                    os.path.join(path, entry)
                ):
                    return True
        except OSError:
            return False
        return False

    snapshots_copied = 0
    if data_src_dir and os.path.isdir(data_src_dir):
        nested = os.path.join(data_src_dir, "data")
        if _has_inf_files(data_src_dir):
            src_root = data_src_dir
            walk_recursive = False
        elif _has_inf_files(nested):
            src_root = nested
            walk_recursive = False
        else:
            # Last resort: walk recursively to find every snapshot file
            # under data_src_dir. Flatten on copy — VuGen wants
            # ``script_dir/data/t<N>.inf``, not nested subdirs.
            src_root = data_src_dir
            walk_recursive = True
        dst_data = os.path.join(script_dir, "data")
        os.makedirs(dst_data, exist_ok=True)
        # Track copied basenames so a deeper sibling with the same
        # file name (rare, but possible if extraction races) doesn't
        # overwrite or duplicate-emit in the manifest.
        seen: set[str] = set()
        if walk_recursive:
            iterator = (
                (root, name)
                for root, _dirs, files in os.walk(src_root)
                for name in files
            )
        else:
            iterator = (
                (src_root, name)
                for name in os.listdir(src_root)
                if os.path.isfile(os.path.join(src_root, name))
            )
        for root, name in iterator:
            if name in seen:
                continue
            seen.add(name)
            src = os.path.join(root, name)
            dst = os.path.join(dst_data, name)
            if os.path.isfile(src):
                shutil.copy2(src, dst)
                written.append(f"data/{name}")
                try:
                    total_bytes += os.path.getsize(dst)
                except OSError:
                    pass
                snapshots_copied += 1

    return {
        "script_dir":       script_dir,
        "files":            written,
        "total_bytes":      total_bytes,
        "script_name":      script_name,
        "snapshots_copied": snapshots_copied,
    }


def _zip_script_dir(script_dir: str, zip_path: str, *,
                    script_name: str) -> dict:
    """Zip the script folder so the LR Agent's existing upload endpoint
    accepts it. The zip's INTERNAL root is the script name, mirroring
    what File-Explorer's "Send to → Compressed folder" produces — that
    way Stage 0 of the LR Runner extracts to a sensible directory.

    Writes are wrapped in ``retry_on_file_lock`` because on Windows
    the destination zip is routinely held momentarily by Explorer's
    preview pane, antivirus mid-scan, or a stale archive viewer —
    producing the ``WinError 32`` the user kept seeing in the
    failure modal. Five short retries cover the common 0.1-1.0s
    contention window without disguising real bugs (we only retry
    sharing-violation / access-denied errors)."""
    from .shared import retry_on_file_lock                    # local: avoid cycle

    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if os.path.isfile(zip_path):
        retry_on_file_lock(os.remove, zip_path)

    def _write_zip() -> None:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _dirs, files in os.walk(script_dir):
                for name in files:
                    abs_path = os.path.join(root, name)
                    rel = os.path.relpath(abs_path, script_dir).replace(os.sep, "/")
                    arc = f"{script_name}/{rel}"
                    zf.write(abs_path, arc)
    retry_on_file_lock(_write_zip)
    return {
        "zip_path":  zip_path,
        "zip_bytes": os.path.getsize(zip_path),
    }


# ── Public entry point ─────────────────────────────────────────────────────

def package_action_c(action_c: str, *,
                     script_name: str,
                     script_dir: str,
                     zip_path: str,
                     data_src_dir: str | None = None,
                     snapshots_zip_path: str | None = None,
                     parameters: list[dict] | None = None) -> dict:
    """Lay out a runnable VuGen script folder + zip.

    Parameters
    ----------
    action_c : str
        The full ``Action()`` source emitted by
        ``loadrunner_api_builder.builder.build_action_c``.
    script_name : str
        Base name (no extension) for the ``.usr`` descriptor and the
        zip's internal root folder. Sanitised to be filesystem-safe.
    script_dir : str
        Absolute path where the scaffold files get written.
    zip_path : str
        Absolute path for the main script bundle zip (VuGen folder +
        data/ snapshots). Parent dirs are created.
    data_src_dir : str, optional
        Folder containing ``t<N>.*`` files written by
        :mod:`snapshot_writer`. When given, those files are copied
        into ``script_dir/data/`` AND emitted as a flat
        ``snapshots.zip`` ready to upload to the LoadRunner
        correlator's ``/lr/upload_snapshots`` endpoint.
    snapshots_zip_path : str, optional
        Where to write the standalone snapshots zip. Defaults to
        ``<dirname(zip_path)>/snapshots.zip`` when ``data_src_dir`` is
        given. Ignored when there are no snapshots.

    Returns ``{ok, script_dir, zip_path, zip_bytes, files, total_bytes,
                script_name, snapshots_copied, snapshots_zip_path,
                snapshots_zip_bytes}``.
    """
    safe_name = "".join(c if (c.isalnum() or c in "_-") else "_"
                        for c in (script_name or "recorded_script"))
    if not safe_name:
        safe_name = "recorded_script"

    layout = _layout_script_dir(script_dir, action_c, safe_name,
                                data_src_dir=data_src_dir,
                                parameters=parameters,
                                overwrite=True)
    zinfo  = _zip_script_dir(script_dir, zip_path, script_name=safe_name)

    snap_zip_info: dict = {}
    if data_src_dir and os.path.isdir(data_src_dir) and layout["snapshots_copied"]:
        # Default the snapshots-only zip next to the main bundle.
        if not snapshots_zip_path:
            snapshots_zip_path = os.path.join(
                os.path.dirname(zip_path), "snapshots.zip")
        snap_zip_info = _zip_data_dir(data_src_dir, snapshots_zip_path)

    return {
        "ok":                   True,
        **layout,
        **zinfo,
        "snapshots_zip_path":   snap_zip_info.get("zip_path"),
        "snapshots_zip_bytes":  snap_zip_info.get("zip_bytes"),
    }


def _zip_data_dir(data_dir: str, zip_path: str) -> dict:
    """Zip just the snapshot files (flat — no top-level folder), ready
    to upload to the correlator's ``/lr/upload_snapshots`` endpoint.

    Wrapped in ``retry_on_file_lock`` for the same reason as
    ``_zip_script_dir`` — Windows file-handle contention during the
    zip rewrite is a transient, recoverable failure mode."""
    from .shared import retry_on_file_lock                    # local: avoid cycle

    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    if os.path.isfile(zip_path):
        retry_on_file_lock(os.remove, zip_path)
    import zipfile

    def _write_zip() -> None:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _dirs, files in os.walk(data_dir):
                for name in files:
                    abs_path = os.path.join(root, name)
                    rel = os.path.relpath(abs_path, data_dir).replace(os.sep, "/")
                    zf.write(abs_path, rel)
    retry_on_file_lock(_write_zip)
    return {
        "zip_path":  zip_path,
        "zip_bytes": os.path.getsize(zip_path),
    }
