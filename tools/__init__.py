"""Tool-specific automation pipelines.

Each load-testing tool lives in its own self-contained subpackage:

* ``tools.locust``     — HAR → Locust script generator. Owns its workspace,
  outputs, reports, and the per-tool UI HTML.
* ``tools.loadrunner`` — VuGen Web HTTP/HTML correlation & parameterisation.
* ``tools.jmeter``     — *(planned)* placeholder for the JMeter pipeline.

Per-tool isolation
------------------
There is **no** shared workspace/outputs/reports directory at the project
root. Every tool's runtime artefacts (uploaded HARs, candidates.json,
generated scripts, snapshot caches, etc.) live entirely inside its own
``tools/<tool>/`` folder. The only thing shared at the project root is
``static/landing.html`` (the tool-picker) and ``static/jmeter.html``
(the "coming soon" stub).

The ``server.py`` dispatcher mediates between HTTP and each subpackage:
Locust routes call into ``tools.locust.steps.*`` directly; LoadRunner
routes are forwarded to ``tools.loadrunner.handlers.handle_*``.
"""
