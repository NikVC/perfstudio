"""Parser for the HTML report produced by ``analysisui.exe``.

Why this exists
---------------
``analysisui.exe -TEMPLATENAME PerformanceSummary -REPORTTYPE HTML``
produces a static HTML page packed with the run's results: max
vusers, throughput, per-transaction response times, HTTP status code
counts, error summaries. Until now the agent has just stored the
path to that HTML and called it a day — which means the LR Agent
UI shows "Report generated" but doesn't tell the user how many
iterations passed, what the average response time was, or whether
errors fired.

This module turns that HTML into a structured dict the agent can
render inline AND feed into the LLM verdict prompt.

Schema
------
:func:`parse_report_html` returns::

    {
      "ok":            bool,                       # parse succeeded
      "summary":       {                           # one-shot run stats
        "max_vusers":          int | None,
        "total_hits":          int | None,
        "avg_hits_per_sec":    float | None,
        "total_throughput":    int | None,         # bytes
        "avg_throughput":      float | None,       # bytes/sec
        "duration_sec":        float | None,
      },
      "transactions":  [                           # per-tx breakdown
        {
          "name":      str,
          "sla":       str | None,                 # "Pass" / "Fail" / None
          "min_sec":   float,
          "avg_sec":   float,
          "max_sec":   float,
          "p90_sec":   float | None,
          "std_dev_sec": float | None,
          "passed":    int,
          "failed":    int,
          "stopped":   int,
        }, ...
      ],
      "http_codes":    { "200": int, "500": int, ... },
      "errors":        [ { "message": str, "count": int }, ... ],
      "totals": {                                  # rolled up for verdict
        "iterations_passed":   int,
        "iterations_failed":   int,
        "iterations_stopped":  int,
        "pass_rate":           float,              # 0.0 - 1.0
        "avg_resp_time_sec":   float | None,       # mean across all tx
        "max_resp_time_sec":   float | None,
        "http_error_count":    int,                # sum of 5xx + 4xx
      },
      "warnings":      [str, ...],                 # parse hiccups
    }

When the report is missing tables we expected (some LR versions emit
slightly different HTML), individual fields are ``None`` and a
human-readable string is appended to ``warnings``. Callers should
treat any field being ``None`` as "couldn't determine."

Design notes
------------
* No ``BeautifulSoup`` dependency — we use stdlib ``html.parser``.
  Real LR reports are well-formed enough that this works fine, and
  we don't want to add ~2 MB of transitive deps for one stage.
* Heuristic table classification: we look at each table's *header row*
  (or first row when there's no <th>) to decide "this looks like
  Transactions" / "this looks like HTTP codes" / etc. More robust
  than fragile regex on the raw HTML.
* Numbers come in with thousand-separators (``1,234,567``) and
  occasional percentage signs. The ``_to_int`` / ``_to_float`` helpers
  strip those before parsing.
"""

from __future__ import annotations

import html
import os
import re
import shutil
from html.parser import HTMLParser
from typing import Optional


# ── Number normalisation ──────────────────────────────────────────────

def _strip_html(text: str) -> str:
    """Remove inline tags + decode entities. Cheap because the cells
    we read are short (number, label, transaction name)."""
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(cleaned).strip()


_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def _to_int(text: str) -> int | None:
    """Pull the first integer-ish number out of a cell, stripping commas
    and any surrounding label text. Returns None when no number found."""
    m = _NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _to_float(text: str) -> float | None:
    """Like _to_int but for fractional values. Common analysisui formats:
    ``0.345``, ``1,234.5``, ``1.234`` (response time in seconds)."""
    m = _NUM_RE.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


# ── HTML walker: produce a list of (table_idx, row_idx, cells) tuples ──

class _TableWalker(HTMLParser):
    """Collects every <table>'s rows into a flat list. Each row is a
    list of cleaned text cells. We don't need to preserve attributes
    or nesting beyond the table structure itself.

    Output: ``self.tables`` = list[list[list[str]]]
            outer = tables, middle = rows, inner = cells.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        # State stack — we only care about the depth of <table> / <tr> /
        # <td|th>; everything else passes through.
        self._in_table = 0           # supports nested tables
        self._current_table: list[list[str]] | None = None
        self._current_row:   list[str] | None = None
        self._current_cell:  list[str] | None = None

    # ── Tag handlers ────────────────────────────────────────────────

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == "table":
            self._in_table += 1
            self._current_table = []
            self.tables.append(self._current_table)
        elif t == "tr" and self._current_table is not None:
            self._current_row = []
            self._current_table.append(self._current_row)
        elif t in ("td", "th") and self._current_row is not None:
            self._current_cell = []

    def handle_endtag(self, tag):
        t = tag.lower()
        if t in ("td", "th") and self._current_cell is not None:
            text = "".join(self._current_cell).strip()
            self._current_row.append(text)
            self._current_cell = None
        elif t == "tr":
            self._current_row = None
        elif t == "table":
            self._in_table = max(0, self._in_table - 1)
            self._current_table = None

    def handle_data(self, data):
        if self._current_cell is not None:
            self._current_cell.append(data)


# ── Table classifiers ─────────────────────────────────────────────────

# Header-text signals. The header strings analysisui uses vary across
# LR versions but the keywords are stable.
_TX_HEADER_KEYWORDS  = ("transaction", "average", "pass")
_HTTP_HEADER_KEYWORDS = ("http", "total")
# LR versions vary: some say "Occurrences", some say "Count", some say
# "Total". Either way the table also always has the literal "error" in
# its header. We classify if BOTH "error" appears AND any of the
# common count column names appear.
_ERROR_HEADER_TOKENS = ("error",)
_ERROR_COUNT_TOKENS  = ("occurrences", "occurrence", "count", "total")

# Single-keyword scenario-summary labels we look for in a key/value
# table's first column. The list is intentionally broad — different LR
# versions phrase the same metric differently (e.g. "Maximum Running
# Vusers" vs "Max Vusers" vs "Max Running Vusers").
_SUMMARY_LABEL_PATTERNS: list[tuple[str, str]] = [
    ("max_vusers",       r"(maximum|max).*vusers?"),
    ("total_hits",       r"^total hits$"),
    ("avg_hits_per_sec", r"(average|avg)\s*hits.*sec(ond)?"),
    ("total_throughput", r"^total throughput"),
    ("avg_throughput",   r"(average|avg)\s*throughput"),
    ("duration_sec",     r"(total|scenario)?\s*duration"),
]


def _classify_table(rows: list[list[str]]) -> str:
    """Inspect a table's header row + first data rows to decide which
    bucket it belongs to. Returns one of: 'transactions', 'http_codes',
    'errors', 'summary', or 'other'."""
    if not rows:
        return "other"
    # Combine header + first data row text — some LR versions use <th>
    # for the header, some use <td> with bold styling we don't see.
    header_text = " ".join(rows[0]).lower()
    body_text   = " ".join(rows[1][0:1] if len(rows) > 1 else []).lower()
    blob = header_text + " " + body_text

    if all(k in header_text for k in _TX_HEADER_KEYWORDS):
        return "transactions"
    if all(k in header_text for k in _HTTP_HEADER_KEYWORDS) \
            or "http_" in body_text:
        return "http_codes"
    if any(k in header_text for k in _ERROR_HEADER_TOKENS) \
            and any(k in header_text for k in _ERROR_COUNT_TOKENS):
        return "errors"
    # Two-column key/value tables: label in col 0, number in col 1.
    if all(len(r) >= 2 for r in rows[:3]):
        first_col_labelish = sum(
            1 for r in rows[:5]
            if re.search(r"[A-Za-z]", r[0]) and not _NUM_RE.fullmatch(r[0] or "")
        )
        if first_col_labelish >= 2:
            return "summary"
    return "other"


# ── Per-table extractors ──────────────────────────────────────────────

def _extract_summary(rows: list[list[str]], out: dict) -> None:
    """Populate ``out['summary']`` from a key/value table by matching
    column-0 labels against ``_SUMMARY_LABEL_PATTERNS``."""
    for row in rows:
        if len(row) < 2:
            continue
        label = row[0].lower()
        for field, pattern in _SUMMARY_LABEL_PATTERNS:
            if re.search(pattern, label):
                # We allow ANY summary table to contribute — last one
                # wins on duplicates, which is what LR's report format
                # would do too (later tables refine earlier ones).
                if field in ("max_vusers", "total_hits"):
                    val = _to_int(row[1])
                else:
                    val = _to_float(row[1])
                if val is not None:
                    out["summary"][field] = val
                break


def _extract_transactions(rows: list[list[str]], out: dict) -> None:
    """Parse a Transaction Summary table. Header order varies by LR
    version, so we map header text → column index instead of trusting
    positions."""
    if not rows:
        return
    headers = [h.lower() for h in rows[0]]
    def col(*needles) -> int | None:
        for i, h in enumerate(headers):
            for n in needles:
                if n in h:
                    return i
        return None

    name_c    = col("transaction") or 0
    sla_c     = col("sla")
    min_c     = col("min")
    avg_c     = col("average", "avg")
    max_c     = col("max")
    std_c     = col("std")
    p90_c     = col("90", "percent")
    pass_c    = col("pass")
    fail_c    = col("fail")
    stop_c    = col("stop")

    def cell(row, idx, parser):
        if idx is None or idx >= len(row):
            return None
        return parser(row[idx])

    for row in rows[1:]:
        if not row or not row[name_c].strip():
            continue
        name = row[name_c].strip()
        # Skip pure "TOTAL" / aggregate rows — they confuse per-tx stats
        # but their data is already in the summary table.
        if name.upper() in ("TOTAL", "TOTALS"):
            continue
        tx = {
            "name":        name,
            "sla":         (row[sla_c].strip() if sla_c is not None
                            and sla_c < len(row) else None) or None,
            "min_sec":     cell(row, min_c,  _to_float),
            "avg_sec":     cell(row, avg_c,  _to_float),
            "max_sec":     cell(row, max_c,  _to_float),
            "std_dev_sec": cell(row, std_c,  _to_float),
            "p90_sec":     cell(row, p90_c,  _to_float),
            "passed":      cell(row, pass_c, _to_int) or 0,
            "failed":      cell(row, fail_c, _to_int) or 0,
            "stopped":     cell(row, stop_c, _to_int) or 0,
        }
        out["transactions"].append(tx)


def _extract_http_codes(rows: list[list[str]], out: dict) -> None:
    """HTTP Responses Summary: two columns, ``HTTP_NNN`` then count."""
    if not rows:
        return
    for row in rows[1:]:    # skip header
        if len(row) < 2:
            continue
        label = row[0].strip().upper()
        # Match HTTP_NNN, HTTPS_NNN, or just a bare 3-digit code.
        m = re.search(r"(\d{3})", label)
        if not m:
            continue
        code = m.group(1)
        n = _to_int(row[1])
        if n is None:
            continue
        out["http_codes"][code] = out["http_codes"].get(code, 0) + n


def _extract_errors(rows: list[list[str]], out: dict) -> None:
    """Errors Summary: error message + count. LR reports either a 2-col
    (message, count) or 3-col (id, message, count) layout."""
    if not rows:
        return
    headers = [h.lower() for h in rows[0]]
    msg_c, cnt_c = 0, len(headers) - 1
    for i, h in enumerate(headers):
        if "message" in h or "description" in h:
            msg_c = i
        if "count" in h or "occur" in h or "total" in h:
            cnt_c = i
    for row in rows[1:]:
        if len(row) <= max(msg_c, cnt_c):
            continue
        msg = row[msg_c].strip()
        cnt = _to_int(row[cnt_c]) or 0
        if msg and cnt:
            out["errors"].append({"message": msg[:300], "count": cnt})


# ── Public entry point ────────────────────────────────────────────────

def parse_report_html(html_path: str) -> dict:
    """Read ``html_path`` and produce the structured-metrics dict (see
    module docstring for schema)."""
    out: dict = {
        "ok":           False,
        "summary":      {"max_vusers": None, "total_hits": None,
                         "avg_hits_per_sec": None,
                         "total_throughput": None,
                         "avg_throughput": None,
                         "duration_sec": None},
        "transactions": [],
        "http_codes":   {},
        "errors":       [],
        "totals":       {},
        "warnings":     [],
        "source_html":  html_path,
    }

    if not html_path or not os.path.isfile(html_path):
        out["warnings"].append(f"Report HTML not found: {html_path!r}")
        return out

    try:
        with open(html_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        out["warnings"].append(f"Couldn't read report HTML: {exc}")
        return out

    walker = _TableWalker()
    try:
        walker.feed(text)
    except Exception as exc:
        out["warnings"].append(f"HTML parser bailed: {exc}")
        return out

    tables = walker.tables
    if not tables:
        out["warnings"].append("Report HTML contained no <table> elements "
                               "— possibly a malformed analysisui output.")
        return out

    for rows in tables:
        kind = _classify_table(rows)
        if kind == "summary":
            _extract_summary(rows, out)
        elif kind == "transactions":
            _extract_transactions(rows, out)
        elif kind == "http_codes":
            _extract_http_codes(rows, out)
        elif kind == "errors":
            _extract_errors(rows, out)

    out["totals"] = _rollup_totals(out)
    out["ok"] = True
    return out


def _rollup_totals(out: dict) -> dict:
    """Compute the "headline" numbers verdict + UI care about. Done after
    all tables are extracted so we can mix transaction + http data."""
    tx        = out["transactions"]
    iters_pass = sum(t["passed"]  for t in tx)
    iters_fail = sum(t["failed"]  for t in tx)
    iters_stop = sum(t["stopped"] for t in tx)
    iters_total = iters_pass + iters_fail + iters_stop

    avg_times = [t["avg_sec"] for t in tx if t["avg_sec"] is not None]
    max_times = [t["max_sec"] for t in tx if t["max_sec"] is not None]
    avg_rt = (sum(avg_times) / len(avg_times)) if avg_times else None
    max_rt = max(max_times) if max_times else None

    http_err = sum(n for code, n in out["http_codes"].items()
                   if code.startswith(("4", "5")))

    pass_rate = (iters_pass / iters_total) if iters_total else 0.0

    return {
        "iterations_passed":  iters_pass,
        "iterations_failed":  iters_fail,
        "iterations_stopped": iters_stop,
        "iterations_total":   iters_total,
        "pass_rate":          round(pass_rate, 4),
        "avg_resp_time_sec":  round(avg_rt, 4) if avg_rt is not None else None,
        "max_resp_time_sec":  round(max_rt, 4) if max_rt is not None else None,
        "http_error_count":   http_err,
    }


# ─────────────────────────────────────────────────────────────────────────
# Chart extraction
# ─────────────────────────────────────────────────────────────────────────
#
# Why this lives here
# -------------------
# The Test History view wants to surface every visible chart from a
# completed run as a first-class artefact (gallery + side-by-side
# compare) so a perf engineer can scan trends without re-opening the
# full report iframe per run. Both report flavours we generate carry
# charts but in different shapes:
#
#   * **Headless mode** — we build ``report.html`` ourselves and inline
#     a single ``<svg>`` line chart for response time over time. No
#     external assets.
#   * **Wlrun mode** — ``analysisui.exe`` produces a folder containing
#     ``<template>.html`` plus per-chart PNG/GIF images sitting in
#     subfolders (``images/``, ``Files/``). The HTML references those
#     via ``<img src="...">``.
#
# :func:`extract_chart_assets` handles both cases. It walks the report
# HTML, captures every inline ``<svg>`` block and every ``<img>`` tag
# whose ``src`` resolves to a file on disk near the report, and
# returns a structured manifest. The history-save path uses the
# manifest to copy/inline the assets into the archived run folder so
# they survive a workspace wipe.

# Self-closing tags + nested groups make a regex-only SVG capture
# brittle, so we use a small stateful HTML parser. ``<svg>`` opens a
# capture buffer; everything between (including children) goes into
# the buffer; ``</svg>`` closes it. Same trick for ``<img>`` (which
# is void — only the start tag carries data).
class _ChartCollector(HTMLParser):
    """Collect every ``<svg>...</svg>`` block + every ``<img src=...>``
    found in an HTML document.

    The collector keeps source-order so the gallery renders charts in
    the same sequence the user would see them by scrolling through
    the original report.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        # Each entry is one of:
        #   {"kind": "svg",   "markup": str}      — the full <svg>...</svg>
        #   {"kind": "img",   "src": str,
        #                     "alt": str | None,
        #                     "title": str | None}
        self.charts: list[dict] = []
        # SVG capture state: when >0 we're inside one or more nested
        # <svg> tags and feeding the buffer.
        self._svg_depth: int = 0
        self._svg_buf:   list[str] = []

    # The base class normalises tags to lowercase but preserves attr
    # values, so attr lookup is straightforward.
    def handle_starttag(self, tag: str,
                         attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag == "svg":
            self._svg_depth += 1
            self._svg_buf.append(self.get_starttag_text() or "<svg>")
            return
        if self._svg_depth > 0:
            # We're inside a chart — accumulate the raw markup. ``get_starttag_text``
            # gives us back exactly what was in the source (preserving
            # attributes, whitespace, even unrecognised attrs).
            self._svg_buf.append(self.get_starttag_text() or f"<{tag}>")
            return
        if tag == "img":
            attr = {k.lower(): v for k, v in attrs}
            src = (attr.get("src") or "").strip()
            # Always record the entry — even when ``src`` is empty —
            # so the gallery can render a "missing" placeholder
            # rather than silently dropping the chart. The downstream
            # ``extract_chart_assets`` flips the ``missing`` flag
            # based on whether the src resolves to a file on disk.
            self.charts.append({
                "kind":  "img",
                "src":   src,
                "alt":   attr.get("alt") or None,
                "title": attr.get("title") or None,
            })

    def handle_startendtag(self, tag: str,
                            attrs: list[tuple[str, Optional[str]]]) -> None:
        # Self-closing tags inside an <svg> (``<rect/>``, ``<path/>``)
        # need to be preserved verbatim in the buffer.
        if self._svg_depth > 0:
            self._svg_buf.append(self.get_starttag_text() or f"<{tag}/>")
            return
        # XHTML-style ``<img />`` outside SVG.
        if tag == "img":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "svg" and self._svg_depth > 0:
            self._svg_buf.append("</svg>")
            self._svg_depth -= 1
            if self._svg_depth == 0:
                self.charts.append({
                    "kind":   "svg",
                    "markup": "".join(self._svg_buf),
                })
                self._svg_buf = []
            return
        if self._svg_depth > 0:
            self._svg_buf.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._svg_depth > 0:
            self._svg_buf.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._svg_depth > 0:
            # Preserve the raw entity reference rather than expanding
            # so the SVG round-trips identically.
            self._svg_buf.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._svg_depth > 0:
            self._svg_buf.append(f"&#{name};")


def _human_chart_label(idx: int, hint: Optional[str], src: str) -> str:
    """Build a human-readable label for a chart in the gallery.

    Priority: explicit alt/title text → filename stem → "Chart N".
    """
    for cand in (hint, os.path.splitext(os.path.basename(src or ""))[0]):
        if cand and cand.strip():
            return cand.strip()
    return f"Chart {idx + 1}"


def extract_chart_assets(report_html_path: str, *,
                          dest_dir: Optional[str] = None) -> dict:
    """Walk ``report_html_path`` and return a manifest of every chart.

    Parameters
    ----------
    report_html_path
        Absolute path to the report's HTML file (either the headless
        ``report.html`` or the analysisui-produced summary HTML).
    dest_dir
        Optional. When given, ``<img>`` files referenced by relative
        paths are COPIED into ``dest_dir`` (creating the dir if
        needed). The returned manifest's ``copied_path`` field then
        holds the in-archive location. SVG charts are inline so they
        don't need copying — they're written as
        ``dest_dir/svg_<n>.svg`` for direct ``<img>`` rendering by the
        Test History gallery.

    Returns
    -------
    dict
        ::

            {
              "ok":      bool,        # extraction succeeded
              "charts":  [
                {
                  "kind":         "svg" | "img",
                  "label":        str,            # alt/title/filename stem
                  "source_url":   str | None,     # original src from HTML
                  "copied_path":  str | None,     # filesystem path inside dest_dir
                  "missing":      bool,           # True if src couldn't be resolved
                },
                ...
              ],
              "warnings": [str, ...],
            }

    The function never raises — a malformed report yields ``ok=False``
    and a warning describing what went wrong. Callers can still use
    a partial ``charts`` list when extraction was best-effort.
    """
    out = {
        "ok":       False,
        "charts":   [],
        "warnings": [],
    }
    if not report_html_path or not os.path.isfile(report_html_path):
        out["warnings"].append(
            f"Report HTML not found: {report_html_path!r}"
        )
        return out
    try:
        with open(report_html_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        out["warnings"].append(f"Couldn't read report HTML: {exc}")
        return out

    collector = _ChartCollector()
    try:
        collector.feed(text)
        collector.close()
    except Exception as exc:                                      # noqa: BLE001
        # Malformed HTML / unbalanced SVG / etc. — keep whatever we
        # collected so far and surface the error.
        out["warnings"].append(f"HTML parser bailed: {exc}")
    raw = collector.charts

    if dest_dir:
        os.makedirs(dest_dir, exist_ok=True)
    report_dir = os.path.dirname(report_html_path)

    next_svg_idx = 0
    next_img_idx = 0
    for i, c in enumerate(raw):
        kind = c["kind"]
        if kind == "svg":
            label = _human_chart_label(i, None, f"chart_{i}.svg")
            entry = {
                "kind":        "svg",
                "label":       label,
                "source_url":  None,
                "copied_path": None,
                "missing":     False,
            }
            if dest_dir:
                # Wrap with a minimal <?xml prolog so the file works as
                # a standalone resource (the headless renderer's <svg>
                # has all its dimensions inline so no further patching
                # needed).
                fname = f"svg_{next_svg_idx:03d}.svg"
                next_svg_idx += 1
                disk_path = os.path.join(dest_dir, fname)
                try:
                    with open(disk_path, "w", encoding="utf-8") as fh:
                        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                        fh.write(c["markup"])
                    entry["copied_path"] = disk_path
                except OSError as exc:
                    out["warnings"].append(
                        f"Couldn't write SVG chart {fname}: {exc}"
                    )
            out["charts"].append(entry)
            continue

        # img branch — try to resolve the src to a real file we can
        # copy. Skips data: URLs (already inlined) and absolute http
        # URLs (we don't want network hits at archive time).
        src = (c.get("src") or "").strip()
        hint = c.get("alt") or c.get("title")
        label = _human_chart_label(i, hint, src)
        entry = {
            "kind":        "img",
            "label":       label,
            "source_url":  src,
            "copied_path": None,
            "missing":     False,
        }
        if not src:
            entry["missing"] = True
            out["charts"].append(entry)
            continue
        if src.startswith(("data:", "http://", "https://")):
            # External / inlined — keep as-is. An external URL is
            # inert from the gallery's perspective (we don't download
            # at archive time), so flag missing=True so the renderer
            # shows a placeholder.
            entry["missing"] = src.startswith(("http://", "https://"))
            out["charts"].append(entry)
            continue
        # Resolve a relative or absolute filesystem path.
        candidate = src if os.path.isabs(src) else os.path.join(report_dir, src)
        if not os.path.isfile(candidate):
            entry["missing"] = True
            out["warnings"].append(
                f"Chart asset referenced but not found on disk: {src!r}"
            )
            out["charts"].append(entry)
            continue
        if dest_dir:
            stem, ext = os.path.splitext(os.path.basename(candidate))
            ext = ext or ".png"
            fname = f"img_{next_img_idx:03d}_{stem}{ext}"[:96]
            next_img_idx += 1
            disk_path = os.path.join(dest_dir, fname)
            try:
                shutil.copyfile(candidate, disk_path)
                entry["copied_path"] = disk_path
            except OSError as exc:
                out["warnings"].append(
                    f"Couldn't copy chart asset {fname}: {exc}"
                )
                entry["missing"] = True
        else:
            # No dest_dir — manifest still useful for in-place
            # rendering when the original report is still around.
            entry["copied_path"] = candidate
        out["charts"].append(entry)

    out["ok"] = True
    return out
