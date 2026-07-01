"""LoadRunner Runner — Phase-2 tool that picks up where ``tools/loadrunner``
leaves off and drives the rest of the load-test lifecycle.

The existing ``tools/loadrunner`` package converts a raw VuGen recording
(``Action.c`` + supporting files) into a *correlated* script. This package
does NOT touch correlation. Instead, it takes a finished script — either
the last export from ``tools/loadrunner`` or one the user uploads as a
zip — and runs the four remaining stages of a real load-test pipeline:

    1. ``scenario``  — build a ``.lrs`` scenario file from form inputs
                       (vusers, ramp-up, duration, pacing, think time)
    2. ``validate``  — replay the script under ``mdrv.exe`` (1 vuser) to
                       catch runtime errors before scheduling load
    3. ``execute``   — kick off ``Wlrun.exe`` in headless mode and stream
                       the results to ``workspace/results/``
    4. ``report``    — invoke ``analysisui.exe`` to produce an HTML
                       report from the results directory

The tool is *defensive* about LoadRunner being installed locally: every
stage that needs an LR binary first calls
:func:`shared.detect_lr_install`. If no LR is found, that stage degrades
to a clear "LR not detected" message rather than crashing, and the
scenario builder still works (so users on a non-LR box can build the
``.lrs`` + bundle, then take it to a real Controller machine to run).

Workspace layout follows the per-tool convention used everywhere else in
the project: ``tools/lr_runner/workspace/`` for in-flight state,
``tools/lr_runner/outputs/`` for downloadable artefacts. No state is
shared with any other tool — a reset here NEVER touches the Locust hub
or the correlation pipeline."""
