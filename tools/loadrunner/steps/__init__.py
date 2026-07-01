"""LoadRunner pipeline steps.

Each stage exposes a single ``run()`` returning a uniform result dict::

    {"ok": bool, "message"/"error": str, "details": {...}}

The dispatcher in ``tools.loadrunner.handlers`` calls these without knowing
their internals — keeping the HTTP layer thin and the stages independently
testable.

Stages
------
* ``stage0_validate``              — sanity-check Action.c + snapshots dir
* ``stage0_5_filter_hosts``        — catalog hosts, let user pick allow-list,
  rewrite Action.c → ``Action.filtered.c``
* ``stage1_preprocess_snapshots``  — parse XML, base64-decode, content-type
  filter, host filter, snapshot-reference filter,
  emit ``snapshots_merged.json``
* ``stage2_parse_action``          — tokenize every web_* call into
  ``parsed_action.json``
* ``stage3_dependency_analysis``   — literal→prior-response matcher; emit
  ``candidates.json``
* ``stage4_correlation_decision``  — user picks correlations; emit
  ``allowed_vars.json`` (writer + validation runner)
* ``stage5_apply``                 — inject ``web_reg_save_param[_json]``,
  replace literals with ``{paramName}``, emit ``Action_correlated.c`` +
  diff + manifest + zip bundle
"""

from . import (  # noqa: F401
    stage0_validate,
    stage0_5_filter_hosts,
    stage1_preprocess_snapshots,
    stage2_parse_action,
    stage3_dependency_analysis,
    stage4_correlation_decision,
    stage5_apply,
)
