"""Keyword DSL parser for the LR Recorder.

Closes a real recording gap: Playwright captures *network*, not clicks.
If we only feed it a base URL it never drives the UI, so checkboxes,
colour swatches, "Add to cart" buttons that don't change the URL are
invisible to the HAR. The fix is to let the user *describe the journey
in plain words* and we translate each line into a Playwright action
that uses Playwright's semantic locators (``get_by_text``, ``get_by_role``,
``get_by_label``) instead of brittle CSS selectors.

The DSL is intentionally tiny — eight verbs cover almost every recorded
web flow we've seen. One verb per line. Lines starting with ``#`` are
comments. Whitespace and case are forgiving.

Supported verbs
---------------
    goto <url>                     # navigate
    click <visible text>           # click anything that shows this text
    fill <label> = <value>         # type into the input with this label
    select <label> = <value>       # pick option from the select with this label
    type <value>                   # type into the currently focused element
    press <key>                    # Enter, Tab, Escape, ArrowDown, ...
    wait <visible text>            # block until this text appears
    wait_ms <number>               # plain sleep
    screenshot <name>              # snapshot to logs/

Each parsed line becomes a step dict that ``playwright_runner._exec_step``
understands. The new ``click_text``/``fill_label``/``select_label``/
``wait_text``/``press_key``/``type`` actions live there; the parser is
agnostic about how they're executed and is therefore unit-testable
without Playwright installed."""

from __future__ import annotations


_VALID_KEYWORDS = (
    "goto", "click", "fill", "select", "type",
    "press", "wait", "wait_ms", "screenshot",
)


def _strip_inline_comment(s: str) -> str:
    """Drop trailing ``# …`` comment if it's not inside the value.

    We can be naive here because the DSL is tiny: we don't allow ``#``
    inside values. Users who *really* need a literal ``#`` can use the
    JSON mode instead."""
    idx = s.find(" #")
    if idx == -1:
        return s.rstrip()
    return s[:idx].rstrip()


def _strip_nth_suffix(s: str) -> tuple[str, int | None]:
    """Extract a trailing ``[N]`` (1-based) match-index from a DSL
    fragment. Returns ``(s_without_suffix, n_zero_based)`` so callers
    can drop the suffix and feed the index straight to Playwright's
    ``locator.nth()`` (which is 0-based).

    Why 1-based for users: humans always say "click the THIRD button",
    not "click button at index 2". We translate internally.

    Examples::

        'Continue [2]'           → ('Continue',     1)
        'Add to cart  [ 4 ]'     → ('Add to cart',  3)
        'Unlimited data'         → ('Unlimited data', None)
        'Button [0]'             → ('Button [0]',  None)  # 1-based, [0] invalid

    Invalid forms (negative, zero, non-integer) are left alone so the
    full text including the brackets stays as the search target. That
    keeps ``click "Buy [Sale]"`` working when ``[Sale]`` is part of
    the actual button label."""
    if not s or not s.endswith("]"):
        return s, None
    # Find matching '[' for the trailing ']'.
    open_idx = s.rfind("[")
    if open_idx <= 0:
        return s, None
    inside = s[open_idx + 1:-1].strip()
    if not inside.isdigit():
        return s, None
    n = int(inside)
    if n < 1:
        return s, None
    head = s[:open_idx].rstrip()
    if not head:
        return s, None
    return head, n - 1


def _unquote(s: str) -> str:
    """Strip a single layer of matching surrounding quotes.

    Users very often write::

        click "Apple iPhone 17 Pro Max"

    because that's how a human writes a button label they want to
    click. Without this helper the recorder ends up searching the DOM
    for the literal string ``"Apple iPhone 17 Pro Max"`` (with quote
    characters), which never matches anything and times out after 15s.

    Handles both ``"..."`` and ``'...'``. Mismatched quotes are left
    alone so a stray quote inside a label (rare) doesn't get stripped
    silently. Curly/smart quotes are also handled because that's what
    macOS text-replace, Outlook and a lot of Wiki pastes produce."""
    if len(s) < 2:
        return s
    pairs = (
        ('"', '"'),
        ("'", "'"),
        ("\u201c", "\u201d"),  # curly double quotes
        ("\u2018", "\u2019"),  # curly single quotes
    )
    for opener, closer in pairs:
        if s.startswith(opener) and s.endswith(closer):
            return s[len(opener):-len(closer)].strip()
    return s


def _split_kv(rest: str) -> tuple[str, str] | None:
    """Split ``"Label = Value"`` (with flexible whitespace) into a
    ``(label, value)`` pair. Returns ``None`` if no ``=`` was found
    so callers can produce a precise error message.

    Both sides are passed through ``_unquote`` so users can write
    ``fill "Email" = "alice@test.com"`` and the quotes don't leak
    into the locator strings."""
    if "=" not in rest:
        return None
    label, value = rest.split("=", 1)
    label = _unquote(label.strip())
    value = _unquote(value.strip())
    if not label or not value:
        return None
    return label, value


def _parse_one(line: str, *, lineno: int) -> tuple[bool, dict | str]:
    """Parse a single non-blank, non-comment DSL line into a step dict.

    Returns ``(True, step)`` on success or ``(False, "human message")``
    on a recognisable error. The caller decorates the error with the
    line number so the UI can point at the failure."""
    line = _strip_inline_comment(line).strip()
    if not line:
        return False, "empty"

    parts = line.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb not in _VALID_KEYWORDS:
        return False, (
            f"line {lineno}: unknown verb '{parts[0]}'. "
            f"Known verbs: {', '.join(_VALID_KEYWORDS)}."
        )

    if verb == "goto":
        if not rest:
            return False, f"line {lineno}: 'goto' needs a URL."
        # URLs are unlikely to be quoted, but if a user copy-pastes
        # from a chat window they sometimes are. Strip first; the
        # http://https:// check then runs against the actual URL.
        rest = _unquote(rest)
        if not rest.startswith(("http://", "https://")):
            return False, (
                f"line {lineno}: 'goto' URL must start with http:// or https:// "
                f"(got '{rest[:40]}')."
            )
        return True, {"action": "goto", "url": rest, "wait_until": "load"}

    if verb == "click":
        if not rest:
            return False, f"line {lineno}: 'click' needs visible text."
        # ``click "Unlimited data" [3]`` → click the 3rd match.
        # We strip the bracketed index BEFORE _unquote so users can
        # combine the two: ``click "Continue" [2]``.
        body, nth = _strip_nth_suffix(rest)
        step: dict = {"action": "click_text", "text": _unquote(body)}
        if nth is not None:
            step["nth"] = nth
        return True, step

    if verb == "fill":
        kv = _split_kv(rest)
        if kv is None:
            return False, (
                f"line {lineno}: 'fill' needs 'Label = Value' "
                f"(got '{rest[:60]}')."
            )
        label, value = kv
        return True, {"action": "fill_label", "label": label, "value": value}

    if verb == "select":
        kv = _split_kv(rest)
        if kv is None:
            return False, (
                f"line {lineno}: 'select' needs 'Label = Value' "
                f"(got '{rest[:60]}')."
            )
        label, value = kv
        return True, {"action": "select_label", "label": label, "value": value}

    if verb == "type":
        if not rest:
            return False, f"line {lineno}: 'type' needs a value."
        return True, {"action": "type", "value": _unquote(rest)}

    if verb == "press":
        if not rest:
            return False, f"line {lineno}: 'press' needs a key name (Enter, Tab, ...)."
        return True, {"action": "press_key", "key": _unquote(rest)}

    if verb == "wait":
        if not rest:
            return False, f"line {lineno}: 'wait' needs visible text."
        return True, {"action": "wait_text", "text": _unquote(rest)}

    if verb == "wait_ms":
        if not rest.isdigit():
            return False, (
                f"line {lineno}: 'wait_ms' needs a whole number of milliseconds "
                f"(got '{rest[:40]}')."
            )
        return True, {"action": "wait_ms", "ms": int(rest)}

    if verb == "screenshot":
        name = _unquote(rest) if rest else f"step_{lineno}"
        return True, {"action": "screenshot", "name": name}

    return False, f"line {lineno}: verb '{verb}' is recognised but not wired (bug)."


def step_label(step: dict, *, idx: int) -> str:
    """Return a short, VuGen-safe transaction label for ``step``.

    Used by the recorder to wrap every user click / fill / goto in
    its own ``lr_start_transaction("T<idx>_<verb>_<args>")`` so the
    LoadRunner report breaks down response time per UI interaction
    instead of lumping everything into one giant "Action" bucket.

    Constraints we honour:
      * VuGen transaction names are C identifiers in practice — keep
        to ``[A-Za-z0-9_]`` and start with a letter. We slug aggressively.
      * Maximum length 40 chars so the report column stays readable.
      * Always prefix with ``T<idx>_`` so duplicates across steps
        (two ``click "Continue"`` lines) never collide.

    Examples::

        {"action": "goto", "url": "https://x.io/shop/phones"}     -> "T0_goto_shop_phones"
        {"action": "click_text", "text": "Apple iPhone 17"}       -> "T1_click_Apple_iPhone_17"
        {"action": "fill_label", "label": "Email", "value": "a"}  -> "T2_fill_Email"
        {"action": "select_label", "label": "Size", "value": "M"} -> "T3_select_Size"
        {"action": "press_key", "key": "Enter"}                   -> "T4_press_Enter"
        {"action": "wait_ms", "ms": 1500}                         -> "T5_wait_1500ms"
    """
    action = (step.get("action") or "").lower()
    payload = ""
    if action == "goto":
        url = step.get("url") or ""
        # Strip scheme/host so multiple gotos to the same site produce
        # distinguishable labels driven by the PATH rather than 'goto_https'.
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            payload = (parsed.path or "/").strip("/").replace("/", "_")
            if not payload:
                payload = (parsed.netloc or "home").replace(".", "_")
        except Exception:
            payload = url
        verb = "goto"
    elif action == "click_text":
        verb = "click"
        payload = step.get("text") or ""
    elif action == "fill_label":
        verb = "fill"
        payload = step.get("label") or ""
    elif action == "select_label":
        verb = "select"
        payload = step.get("label") or ""
    elif action == "type":
        verb = "type"
        # Don't echo the value (it might be a password). Use a stable
        # placeholder so each ``type`` still gets its own transaction.
        payload = "value"
    elif action == "press_key":
        verb = "press"
        payload = step.get("key") or ""
    elif action == "wait_text":
        verb = "wait"
        payload = step.get("text") or ""
    elif action == "wait_ms":
        verb = "wait"
        payload = f"{int(step.get('ms') or 0)}ms"
    elif action == "screenshot":
        verb = "snap"
        payload = step.get("name") or ""
    elif action == "scroll":
        verb = "scroll"
        payload = step.get("selector") or "page"
    else:
        verb = action or "step"
        payload = ""

    # Slug: keep letters/digits/underscores, fold everything else to '_'.
    slug_chars = []
    for ch in payload:
        if ch.isalnum():
            slug_chars.append(ch)
        elif slug_chars and slug_chars[-1] != "_":
            slug_chars.append("_")
    slug = "".join(slug_chars).strip("_")
    label = f"T{idx}_{verb}"
    if slug:
        label = f"{label}_{slug}"
    # Trim to 40 chars without breaking a trailing underscore.
    if len(label) > 40:
        label = label[:40].rstrip("_")
    return label


def is_keyword_dsl(text: str) -> bool:
    """Cheap sniff: does this look like the keyword DSL?

    Used by ``handlers._coerce_steps`` to pick between URL-list and
    keyword modes when the body is a plain string. We treat a string as
    keyword DSL when at least one non-blank, non-comment line *starts*
    with one of our verbs (other than ``http``/``https`` — those are
    URL-list mode). Conservative on purpose: when in doubt, fall back
    to URL-list mode so the existing behaviour is preserved."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        head = line.split(None, 1)[0].lower()
        if head in _VALID_KEYWORDS and head != "goto":
            return True
        if head == "goto":
            return True
    return False


def parse_keyword_steps(text: str) -> tuple[bool, list[dict] | str]:
    """Parse a multi-line keyword DSL into step dicts.

    On success returns ``(True, [step, ...])``. On the first parse
    error returns ``(False, "human message")`` so the UI can pinpoint
    the bad line.

    Empty input is a success with an empty list — the caller already
    validates "base_url OR at least one step required"."""
    if not isinstance(text, str):
        return False, "keyword DSL: expected a string."

    steps: list[dict] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        ok, payload = _parse_one(line, lineno=lineno)
        if not ok:
            if payload == "empty":
                continue
            return False, payload
        steps.append(payload)  # type: ignore[arg-type]

    return True, steps
