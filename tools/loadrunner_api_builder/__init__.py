"""LoadRunner API Builder — a second LoadRunner-flavoured tool.

The existing ``tools/loadrunner`` package converts a real VuGen recording
(``Action.c`` + snapshots) into a correlated script. This package solves a
*different* problem: the user wants to hand-author a VuGen script from
scratch by entering URL / method / headers / body in a form.

The two tools share NO state — each lives entirely under its own
``tools/<name>/`` directory so they can be developed, tested, and reset
independently."""
