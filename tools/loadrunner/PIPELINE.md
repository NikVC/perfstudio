# LoadRunner Pipeline — Architecture Note

This is a quick map of how a VuGen recording flows through the pipeline,
which stage owns which transformation, and where to look when something
breaks. Aimed at new contributors and at "future me" trying to remember
why a 7-line function is sitting where it is.

## End-to-end flow

```text
upload  →  stage0  →  stage0.5  →  stage1  →  stage2  →  stage3
                                                            │
                                                            ▼
        export ←  packager  ←  stage5_apply  ←  stage4
        (.usr +    (bundles    (rewrites      (validates
         .prm +     .c + .prm    Action.c      user picks,
         .dat +     + .dat into  with chosen   freezes
         .cfg +     a single     params,       allowed_vars
         data/)     export dir)  captures,     for stage 5)
                                  guards, etc.)
```

Each stage runs as a discrete server endpoint (`/lr/run_stage/stageN`)
so the UI can iterate without re-running upstream work.

## Stage map

| Stage | File | What it does |
|---|---|---|
| 0 | `steps/stage0_validate.py` | Ingest the user-uploaded zip; surface "no transactions found" early. |
| 0.5 | `steps/stage0_5_filter_hosts.py` | Drop noise hosts (analytics, CDN beacons). User-driven keep/drop list. |
| 1 | `steps/stage1_preprocess_snapshots.py` | Extract per-transaction snapshots: `t<N>.inf`, request/response headers, body. |
| 2 | `steps/stage2_parse_action.py` | Parse `Action.c` into a structured request list: URL, headers, body, step name. |
| 3 | `steps/stage3_dependency_analysis.py` | Find correlation candidates: dynamic-looking values in request N that appear in response M's body or headers. Also: auto-header detection, rolling header chains, client-generated values, polling loops, concurrent groups, and (since 2026-06-25) value-shape classification for parameter-type suggestions. |
| 4 | `steps/stage4_correlation_decision.py` | Validate the user's picks (correlation choices, auto-headers, parameters) and freeze them into `allowed_vars.json` for stage 5 to consume. The schema's invariants are enforced here; downstream code can trust the shape. |
| 5 | `steps/stage5_apply.py` | Rewrite `Action.c`: inject `web_reg_save_param` calls, replace correlated literals with `{varname}`, replace parameter literals with `{paramname}`, wrap transactions, inject status guards, normalise whitespace. The biggest file in the pipeline (~3.4k lines); broken into sub-modules. |
| 5a | `steps/stage5_status_guards.py` | HTTP status-code guards (`lr_exit` on 4xx/5xx). Skipped inside `web_concurrent_start/end` blocks. |
| 5b | `steps/stage5_transaction_rename.py` | Normalise transaction names so the report groups cleanly. |
| 5c | `steps/stage5_validate_captures.py` | Pre-flight every `web_reg_save_param` against the recorded snapshot — if the LB/RB wouldn't capture, surface a warning before export. |
| packager | `../lr_recorder/vugen_packager.py` | Assemble the export bundle: `Action.c` + `.usr` + `.prm` + per-parameter `.dat` files + `.cfg` + `data/` snapshots. The `.prm` shape is fragile — see "Known footguns" below. |

## Front-end

The Step-1 → Step-8 UI is a single-file SPA: `tools/loadrunner/static/loadrunner.html` (~7k lines). The relevant sections for parameters:

- **Step 7 — "Dynamic-looking values with no traceable source"**: the editable table where users pick a parameter type and configure rows / format. Lives around lines 5900-6100. Talks to `/lr/save_allowed_vars` (which feeds stage 4) on save.
- **Step 8 — Export**: triggers the packager via `/lr/export_zip` after stage 5 has run.

## Parameter pipeline

The two parameter types we support after the 2026-06-25 surface trim:

- **`file`** (`.dat`-backed): user supplies rows; emitted as `[parameter:NAME]` with `Type=Table` + canonical `Table=` / `ColumnName=` keys for the VuGen dialog's File Path auto-populate. Legacy `Filename=` / `Column=` aliases ride along for back-compat.
- **`date_time`**: VuGen built-in; emitted as `[parameter:NAME]` with `Type=DateTime` (slashless), `Format=<strftime mask>`, `Offset=<token or blank>`, `OffsetType=None`, `WorkingDaysOnly=No`, `GenerateNewVal=<EachIteration|EachOccurrence|Once>`.

Other VuGen parameter types (Random Number, Iteration Number, etc.) used to be selectable but were removed as dead surface area — every real recording used File or Date/Time. Re-enabling a type is a 2-line change in `_VALID_PARAM_TYPES` + an emit branch in `vugen_packager._render_prm` + a UI dropdown option. See `_smoke_lr_parameters::t_stage4_rejects_removed_param_types` for the regression guard.

## Known footguns

### `.prm` file shape
VuGen 25's Parameter List dialog is STRICTER than the .prm parser. A section can parse cleanly and still be dropped from the dialog enumeration. Documented production bugs:

| Date | Bug | Fix |
|---|---|---|
| 2026-06-23 | `[General]` self-referential block → `parameng.dll` crash | No `[General]` section in `.prm`. `GlobalParameterFile=` stays blank in `.usr`. |
| 2026-06-24 | `Type=Date/Time` (slashed) → dialog drops section silently | Use slashless `Type=DateTime`. |
| 2026-06-25 | `GenerateNewVal=Each iteration` (with space) → per-occurrence semantics | Use slashless canonical token `EachIteration`. |
| 2026-06-25 | `Offset=0` numeric default → VuGen reads as UNIX epoch | Leave `Offset=` BLANK when no offset configured. |

All four are now locked in via `_smoke_lr_prm_parse_roundtrip.py`.

### Status guards and concurrent blocks
Status guards (`lr_exit` on non-2xx) MUST NOT be injected inside `web_concurrent_start/end` blocks — VuGen evaluates concurrent calls out of order and an `lr_exit` from one can kill the whole group. See `stage5_apply._find_prerecorded_concurrent_indexes`.

### Parameter literal replacement
`stage5_apply._replace_all_in_span` walks every consumer span and rewrites the literal, plus `_replace_stray_occurrences` catches any other embedded copies elsewhere in `Action.c`. This is by design: when the user defines `p_contactId`, EVERY occurrence of the recorded value becomes `{p_contactId}`, not just the first.

### LB/RB word-boundary extension
For correlation captures, `stage4_correlation_decision._extend_lb_rb_to_word_boundary` extends partial-word LB/RB strings to a full word boundary, capped at 16 characters. This is what fixes the "LB=ource" → "LB=Source" issue.

## Smoke coverage

Parameter-relevant smokes:

- `_smoke_lr_parameters.py` — full Step 7 round-trip; rejects-removed-types guard.
- `_smoke_lr_prm_parse_roundtrip.py` — strict `.prm` parser + the four 2026-06-2x regression guards.
- `_smoke_lr_parameng_crash.py` — structural invariants that prevent the `parameng.dll` crash.
- `_smoke_lr_export_bundle.py` — full export-bundle layout check.
- `_smoke_lr_audit_alignments.py` — capture/status-guard/concurrent-block invariants.
- `_smoke_lr_lb_word_extend.py` — LB/RB word-boundary extension.
- `_smoke_lr_whitespace_normalize.py` — Action.c whitespace compaction.
- `_smoke_lr_boundary_crlf.py` — CRLF/escape handling in boundaries.
- `_smoke_lr_literal_replace_all.py` — replace-every-occurrence guarantee.

The `_smoke_io_utf8.py` helper at the top of each smoke fixes the Windows PowerShell `UnicodeEncodeError` when output contains arrows (→) or check marks. Import is a side-effect; no public API.

## Where to start when something breaks

| Symptom | First place to look |
|---|---|
| "Time is not working" / Date/Time renders blank | `vugen_packager._render_prm` Date/Time branch + `_smoke_lr_prm_parse_roundtrip` |
| Parameter not in VuGen dialog | `.prm` `Type=` token + canonical keys (`Table=`, `ColumnName=`, `GenerateNewVal=`) |
| `parameng.dll` crash on replay | `.prm` has `[General]` section? `.usr` has non-blank `GlobalParameterFile=`? |
| Correlation captures empty string | `stage5_validate_captures` should have warned at apply-time. LB/RB likely needs word-boundary extension. |
| Status guard inside a polling loop | `stage5_apply._find_prerecorded_concurrent_indexes` — guards skip these. |
| Snapshot not visible | `vugen_packager._layout_script_dir` snapshot copy; check `data/` is present in upload zip. |

Updated 2026-06-25.
