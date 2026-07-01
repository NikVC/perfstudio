"""Pipeline stage implementations for the LR Runner tool.

Each stage is a pure function: ``run(state, **kwargs) -> dict``. The
returned dict always has at minimum ``ok`` (bool) and ``message`` (str);
specific stages add their own keys (paths to generated files, capture
of stdout, etc.). Callers in ``handlers.py`` are responsible for
persisting ``state`` and mapping the result onto an HTTP response.

Stages NEVER read or write ``state.json`` directly — they mutate the
in-memory dict only. That keeps them easy to unit-test (pass in a
fixture dict, assert on the mutation) and means the on-disk file is
always written by exactly one place (``shared.save_state``)."""
