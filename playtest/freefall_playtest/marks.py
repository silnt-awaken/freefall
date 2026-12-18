"""Draw what the bot does on the game page itself, so it shows live and in the recording.

A ring where it tapped (numbered within the turn), a held ring for a long press, a line with an
arrow for a drag, a caption for typed text and keys, and a small feed at the top with the turn's
reason and commands. The layer is one fixed element with `pointer-events: none` at the top of the
page: it never takes a touch from the game. It is hidden while the planner's screenshot is taken,
so the bot never reads its own marks.

This is the only thing the harness writes into the page, and it is drawing only.
"""

from __future__ import annotations

import json
import logging

from .inspector import Inspector, InspectorError

log = logging.getLogger("playtest.marks")

INSTALL = r"""
(() => {
  if (window.__ffpt) return 'ok';
  const root = document.createElement('div');
  root.id = 'ffpt-overlay';
  root.setAttribute('aria-hidden', 'true');
  root.style.cssText = 'position:fixed;inset:0;z-index:2147483647;pointer-events:none;overflow:hidden;font:600 11px -apple-system,system-ui,sans-serif;';
  const svgNS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(svgNS, 'svg');
  svg.setAttribute('width', '100%'); svg.setAttribute('height', '100%');
  svg.style.cssText = 'position:absolute;inset:0;overflow:visible';
  svg.innerHTML = '<defs><marker id="ffpt-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#38e1ff"/></marker></defs>';
  root.appendChild(svg);
  const feed = document.createElement('div');
  feed.style.cssText = 'position:absolute;left:50%;top:4px;transform:translateX(-50%);max-width:46%;background:rgba(8,12,20,.72);color:#e8f6ff;border:1px solid rgba(56,225,255,.5);border-radius:8px;padding:4px 8px;line-height:1.35;white-space:pre-wrap;transition:opacity .4s;opacity:0';
  root.appendChild(feed);
  const cap = document.createElement('div');
  cap.style.cssText = 'position:absolute;left:50%;bottom:10px;transform:translateX(-50%);background:rgba(8,12,20,.8);color:#fff;border-radius:999px;padding:3px 10px;font-size:12px;transition:opacity .3s;opacity:0';
  root.appendChild(cap);
  document.documentElement.appendChild(root);
  const style = document.createElement('style');
  style.textContent = '@keyframes ffpt-pop{0%{transform:translate(-50%,-50%) scale(.4);opacity:1}70%{opacity:.9}100%{transform:translate(-50%,-50%) scale(1.25);opacity:0}}' +
    '@keyframes ffpt-fade{0%{opacity:1}75%{opacity:.85}100%{opacity:0}}';
  document.head.appendChild(style);
  let feedTimer = 0, capTimer = 0;
  const ring = (x, y, label, color, ms) => {
    const d = document.createElement('div');
    d.style.cssText = `position:absolute;left:${x}px;top:${y}px;width:34px;height:34px;border-radius:50%;border:3px solid ${color};box-shadow:0 0 8px ${color};transform:translate(-50%,-50%);animation:ffpt-pop ${ms}ms ease-out forwards;display:flex;align-items:center;justify-content:center;color:#fff;text-shadow:0 0 3px #000`;
    d.textContent = label || '';
    root.appendChild(d);
    setTimeout(() => d.remove(), ms + 50);
  };
  window.__ffpt = {
    tap(x, y, label) { ring(x, y, label, '#38e1ff', 1300); },
    hold(x, y, label, ms) { ring(x, y, label, '#ffb02e', Math.max(900, ms + 600)); },
    drag(x1, y1, x2, y2, label, ms) {
      const l = document.createElementNS(svgNS, 'line');
      for (const [k, v] of [['x1', x1], ['y1', y1], ['x2', x2], ['y2', y2]]) l.setAttribute(k, v);
      l.setAttribute('stroke', '#38e1ff'); l.setAttribute('stroke-width', '4'); l.setAttribute('stroke-linecap', 'round');
      l.setAttribute('marker-end', 'url(#ffpt-arrow)');
      l.style.animation = `ffpt-fade ${ms + 1200}ms ease-out forwards`;
      svg.appendChild(l);
      setTimeout(() => l.remove(), ms + 1300);
      ring(x1, y1, label, '#38e1ff', ms + 900);
    },
    caption(text) {
      cap.textContent = text; cap.style.opacity = '1';
      clearTimeout(capTimer); capTimer = setTimeout(() => { cap.style.opacity = '0'; }, 2200);
    },
    feed(text) {
      feed.textContent = text; feed.style.opacity = '1';
      clearTimeout(feedTimer); feedTimer = setTimeout(() => { feed.style.opacity = '0'; }, 9000);
    },
    hide() { root.style.visibility = 'hidden'; },
    show() { root.style.visibility = 'visible'; },
  };
  return 'ok';
})()
"""


class Marks:
    """Thin async wrapper; every call is best effort and never stops play."""

    def __init__(self, inspector: Inspector, *, enabled: bool = True, page_top: float | None = None):
        self.i = inspector
        self.enabled = enabled
        self.page_top = page_top  # points from the top of the upright screen to the page's top
        self.ox = 0.0
        self.oy = 0.0
        self.installed_reloads = -1

    async def ensure(self, screen_w: float, screen_h: float) -> None:
        """Install after every reload, and work out where the page sits on the screen."""
        if not self.enabled or self.installed_reloads == self.i.reloads and self.i.connected:
            return
        try:
            await self.i.evaluate(INSTALL)
            iw, ih = await self.i.evaluate("[innerWidth, innerHeight]")
            self.ox = (screen_w - iw) / 2
            # Safari's own bars sit above the page in landscape; a profile can say otherwise (page_top).
            self.oy = self.page_top if self.page_top is not None else screen_h - ih
            self.installed_reloads = self.i.reloads
            log.info("marks installed; page at +%.0f,+%.0f points (page %sx%s)", self.ox, self.oy, iw, ih)
        except (InspectorError, TypeError, ValueError) as e:
            log.info("marks not installed: %s", e)

    async def _call(self, js: str) -> None:
        if not self.enabled:
            return
        try:
            await self.i.evaluate(f"window.__ffpt && window.__ffpt.{js}")
        except Exception as e:  # a mark is decoration: a slow or lost page must never cost the bot a turn
            log.debug("mark failed (%s): %s", type(e).__name__, e)

    def _xy(self, x: float, y: float) -> tuple[float, float]:
        return round(x - self.ox, 1), round(y - self.oy, 1)

    async def tap(self, x: float, y: float, label: str = "") -> None:
        px, py = self._xy(x, y)
        await self._call(f"tap({px},{py},{json.dumps(label)})")

    async def hold(self, x: float, y: float, ms: int, label: str = "") -> None:
        px, py = self._xy(x, y)
        await self._call(f"hold({px},{py},{json.dumps(label)},{int(ms)})")

    async def drag(self, x1: float, y1: float, x2: float, y2: float, ms: int, label: str = "") -> None:
        a, b = self._xy(x1, y1), self._xy(x2, y2)
        await self._call(f"drag({a[0]},{a[1]},{b[0]},{b[1]},{json.dumps(label)},{int(ms)})")

    async def caption(self, text: str) -> None:
        await self._call(f"caption({json.dumps(text[:120])})")

    async def feed(self, text: str) -> None:
        await self._call(f"feed({json.dumps(text[:600])})")

    async def hide(self) -> None:
        await self._call("hide()")

    async def show(self) -> None:
        await self._call("show()")
