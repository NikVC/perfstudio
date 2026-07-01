"""LoadRunner (VuGen Web HTTP/HTML) automation pipeline.

Five stages, mirroring the spec the user gave us:

1. ``steps.stage1_preprocess_snapshots`` — unzip + parse + filter snapshots,
   merge into ``workspace/lr/snapshots_merged.json``.
2. ``steps.stage2_parse_action``         — deterministic parser for ``Action.c``
   (web_url / web_custom_request / headers / existing correlations).
3. ``steps.stage3_dependency_analysis``  — find first-occurrence of every
   hard-coded literal in earlier responses and decide which values are truly
   reused downstream.
4. ``steps.stage4_correlation_decision`` — present candidates, gate
   substitutions behind an ``allowed_vars`` list edited by the user.
5. ``steps.stage5_apply``                — modify the original ``Action.c`` in
   place (preserving existing correlations) and package the output zip
   bundle.

This package is currently a skeleton — Phase 2+ will fill it in. The HTTP
server already serves ``/tools/loadrunner`` and the placeholder UI from
``static/loadrunner.html``.
"""

GENERATOR_VERSION = "0.1.0-phase0"
