"""Locust (HAR → Locust script) automation pipeline.

Lives entirely under ``tools/locust/`` — package code, runtime workspace,
outputs, reports, and the UI HTML all share this root. There are no
project-root-level Locust folders any more.

Package layout
--------------
::

    tools/locust/
    ├── __init__.py        ← you are here
    ├── shared.py          ← path constants + ensure_step_dirs()
    ├── static/            ← index.html (Locust UI)
    ├── steps/             ← step1..step6 pipeline modules
    ├── workspace/         ← input_primary.har, candidates.json, state.json, …
    ├── outputs/           ← final_locust.py, param_files/, locust logs
    └── reports/           ← run reports

Public entry point
------------------
``server.py`` imports the step modules via ``from tools.locust.steps import …``
and orchestrates them. Step modules deliberately do not know anything about
HTTP — they take input paths and return result dicts in the standard
``{ok, message/error, details}`` shape.
"""

from . import shared       # noqa: F401 — convenience for ``tools.locust.shared``
from . import steps        # noqa: F401 — convenience for ``tools.locust.steps``
