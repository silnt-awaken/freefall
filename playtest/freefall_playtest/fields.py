"""Typing into a page's text fields reliably, and telling the bot what a field really holds.

`idb ui text` returns once it has queued the keys, not once the page has them. On a busy page (a
game drawing WebGL behind its sign-in form) they arrive up to seconds later, so a tap on the next
field sent at once took the rest of them: an email field once read `playtest-9f8617@ytest-9f8617playt`.
So every `type` waits until the focused field has taken every key, and every `clear` checks the
field is empty. The bot then hears what the field holds (its length, and for a field that is not a
password whether it is exactly what was typed), because a long entry scrolls inside a narrow field
and a screenshot shows only part of it: the bot re-typed a correct email it could not see whole.

A field's value never leaves the page: only lengths and yes/no come back, so a password is never
read, logged or shown.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger("playtest.fields")

Evaluate = Callable[[str], Awaitable[Any]]

# The focused text field: its length and whether it is a password. None when no text field has focus.
FIELD_INFO_JS = """(() => {
  const e = document.activeElement;
  if (!e || !('value' in e) || !/^(INPUT|TEXTAREA)$/.test(e.tagName)) return null;
  if (e.tagName === 'INPUT' && /^(button|submit|checkbox|radio|range|color|file|hidden|image|reset)$/.test(e.type)) return null;
  return { len: String(e.value).length, password: e.type === 'password' };
})()"""

# Select everything in the focused field (select() also works on email fields, which have no
# selection range), so one Backspace deletes it all.
SELECT_ALL_JS = """(() => {
  const e = document.activeElement;
  if (!e || typeof e.select !== 'function') return false;
  try { e.select(); return true; } catch (x) { return false; }
})()"""

SETTLE_TIMEOUT_S = 8.0  # the longest a type waits for its keys
STALL_S = 1.5  # no new key for this long, short of the whole text: some were lost
STEADY_S = 0.25  # the whole text in and unchanged for this long: done
POLL_S = 0.08


async def field_info(evaluate: Evaluate) -> dict | None:
    """The focused text field's {len, password}, or None (no field focused, or the page is unreachable)."""
    try:
        info = await evaluate(FIELD_INFO_JS)
    except Exception as e:  # noqa: BLE001 - the page reloading or the inspector down is not a failed command
        log.debug("field info unavailable: %s", e)
        return None
    return info if isinstance(info, dict) and isinstance(info.get("len"), int) else None


async def settle(evaluate: Evaluate, target: int, *, timeout: float = SETTLE_TIMEOUT_S) -> tuple[int | None, float]:
    """Wait until the focused field holds `target` characters and is steady. Returns (its length, seconds waited)."""
    t0 = time.monotonic()
    last: int | None = None
    changed = t0
    while True:
        info = await field_info(evaluate)
        now = time.monotonic()
        if info is None:
            return None, now - t0
        n = info["len"]
        if n != last:
            last, changed = n, now
        if n >= target and now - changed >= STEADY_S:
            return n, now - t0
        if n < target and now - changed >= STALL_S:
            return n, now - t0
        if now - t0 >= timeout:
            return n, now - t0
        await asyncio.sleep(POLL_S)


async def type_text(evaluate: Evaluate, device, text: str) -> str:
    """Type into the focused field, wait for every key to land, and say what the field holds now."""
    before = await field_info(evaluate)
    await asyncio.to_thread(device.text, text)
    if before is None:
        # Nothing to watch: give the keys a moment, as a person would see them appear.
        await asyncio.sleep(min(3.0, 0.4 + 0.03 * len(text)))
        log.info("typed %d characters with no text field focused", len(text))
        return "no text field had focus when you typed: tap the field first, then type"
    want = before["len"] + len(text)
    n, waited = await settle(evaluate, want)
    log.info("typed %d characters: field %d -> %s of %d in %.2fs", len(text), before["len"], n, want, waited)
    if n is None:
        return "the text field lost focus while typing: look before typing again"
    what = "the password field" if before["password"] else "the field"
    if n == want and not before["password"]:
        exact = await _holds_exactly(evaluate, text, appended=before["len"] > 0)
        if exact:
            return f"{what} now holds exactly what you typed ({n} characters; a long entry scrolls, so trust this)"
    if n == want:
        extra = f", after the {before['len']} it already had" if before["len"] else ""
        return f"{what} now holds {n} characters, all you typed{extra}"
    if n < want:
        return f"{what} took only {n - before['len']} of the {len(text)} characters you typed: clear it and type again"
    return f"{what} holds {n} characters, more than the {want} expected: clear it and type again"


async def _holds_exactly(evaluate: Evaluate, text: str, appended: bool) -> bool:
    """Whether the focused (non-password) field is exactly `text`, or ends with it after earlier text."""
    js_text = json.dumps(text)
    test = f"v.endsWith({js_text})" if appended else f"v === {js_text}"
    try:
        return bool(
            await evaluate(
                f"(() => {{ const e = document.activeElement; const v = e ? String(e.value) : ''; return {test}; }})()"
            )
        )
    except Exception:  # noqa: BLE001
        return False


async def clear(evaluate: Evaluate, device) -> str:
    """Empty the focused field: select all and one Backspace (a real key), then, if anything is left,
    Delete and Backspace for exactly what is left. Checks the field is empty and says so."""
    info = await field_info(evaluate)
    if info is None:
        return "no text field had focus, so nothing was cleared: tap the field first"
    if info["len"] == 0:
        return "the field was already empty"
    t0 = time.monotonic()
    if await _try(evaluate, SELECT_ALL_JS):
        await asyncio.to_thread(device.key, "backspace")
        n, _ = await _until_empty(evaluate, 2.0)
    else:
        n = info["len"]
    if n:
        await asyncio.to_thread(device.clear_field, n + 2)
        n, _ = await _until_empty(evaluate, 4.0 + 0.15 * n)
    log.info("cleared a field of %d characters: %s left after %.2fs", info["len"], n, time.monotonic() - t0)
    if n is None:
        return "the field lost focus while clearing: look before typing"
    if n:
        return f"the field still holds {n} characters after clearing"
    return "the field is empty"


async def _try(evaluate: Evaluate, js: str) -> bool:
    try:
        return bool(await evaluate(js))
    except Exception:  # noqa: BLE001
        return False


async def _until_empty(evaluate: Evaluate, timeout: float) -> tuple[int | None, float]:
    t0 = time.monotonic()
    while True:
        info = await field_info(evaluate)
        n = None if info is None else info["len"]
        if not n or time.monotonic() - t0 >= timeout:
            return n, time.monotonic() - t0
        await asyncio.sleep(POLL_S)
