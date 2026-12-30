"""Read a web game's state and console from the simulator's Safari.

Mobile Safari in the iOS Simulator exposes the Web Inspector on a unix socket
(`com.apple.webinspectord_sim.socket`, one per booted simulator).
`ios_webkit_debug_proxy` turns it into the usual `/json` + WebSocket endpoints.
Modern WebKit wraps every page's protocol in `Target.*` messages, which this
class unwraps, so callers just `evaluate("expr")` and read `console`.

Read only: the harness never changes the game through here. What a player can
do, the bot does through taps; this is the oracle's window, not a cheat.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import shutil
import subprocess
import time
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Any

import websockets

log = logging.getLogger("playtest.inspector")


@dataclass
class ConsoleMessage:
    level: str  # "error", "warning", "log", ...
    text: str
    url: str
    line: int
    at: float


def console_text(msg: dict) -> str:
    """Everything a console call was given. WebKit's `text` is its first argument alone, so
    `console.warn('music failed to load', src, code)` lost the file and the code."""

    def one(p: dict) -> str:
        if p.get("subtype") == "null":
            return "null"
        if "value" in p:
            v = p["value"]
            return v if isinstance(v, str) else json.dumps(v)
        props = (p.get("preview") or {}).get("properties") or []
        said = p.get("description") or p.get("type") or "?"
        if p.get("subtype") == "error" or not props:
            return str(said)
        return "{" + ", ".join(f"{q.get('name')}: {q.get('value', q.get('type', '?'))}" for q in props) + "}"

    params = msg.get("parameters") or []
    text = str(msg.get("text", ""))
    return " ".join(one(p) for p in params) if len(params) > 1 else text


class InspectorError(RuntimeError):
    pass


def socket_for(udid: str) -> str:
    """The web inspector socket of the booted simulator `udid`."""
    for path in glob.glob("/private/tmp/com.apple.launchd.*/com.apple.webinspectord_sim.socket"):
        pids = subprocess.run(["lsof", "-t", path], capture_output=True, text=True).stdout.split()
        for pid in pids:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout
            if udid in cmd:
                return path
    raise InspectorError(f"no web inspector socket for simulator {udid} (is it booted, with Safari open?)")


class Inspector:
    def __init__(self, udid: str, *, page_match: str, port: int = 9322):
        self.udid = udid
        self.page_match = page_match
        self.port = port
        self.console: deque[ConsoleMessage] = deque(maxlen=400)
        self.reloads = 0  # how many times the page target changed (reloads, crashes)
        self._proc: subprocess.Popen | None = None
        self._ws: Any = None
        self._target: str | None = None
        self._next_id = 100
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    # -- proxy ---------------------------------------------------------------------

    def start_proxy(self) -> None:
        exe = shutil.which("ios_webkit_debug_proxy")
        if not exe:
            raise InspectorError("ios_webkit_debug_proxy is missing: brew install ios-webkit-debug-proxy")
        sock = socket_for(self.udid)
        list_port = self.port - 1
        self._proc = subprocess.Popen(
            [exe, "-s", f"unix:{sock}", "-c", f"null:{list_port},:{self.port}-{self.port + 10}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log.info("web inspector proxy for %s on :%d (pid %d)", self.udid, self.port, self._proc.pid)
        time.sleep(1.5)

    def stop(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            log.info("web inspector proxy stopped")

    # -- connection ----------------------------------------------------------------

    def _pages(self) -> list[dict]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json", timeout=3) as r:
            return json.loads(r.read())

    async def connect(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        last = "no pages"
        while time.monotonic() < deadline:
            try:
                pages = [p for p in self._pages() if self.page_match in p.get("url", "")]
                if pages:
                    await self._open(pages[-1]["webSocketDebuggerUrl"])
                    return
                last = "no page matching " + self.page_match
            except Exception as e:  # proxy still starting, page reloading
                last = str(e)
            await asyncio.sleep(1.0)
        raise InspectorError(f"could not reach the game page: {last}")

    async def _open(self, ws_url: str) -> None:
        if self._reader:
            self._reader.cancel()
        self._ws = await websockets.connect(ws_url, max_size=None, open_timeout=5)
        self._target = None
        self._reader = asyncio.create_task(self._read())
        for _ in range(50):
            if self._target:
                break
            await asyncio.sleep(0.1)
        if not self._target:
            raise InspectorError("the page announced no target")
        await self._send("Console.enable", {})
        log.info("inspector attached to %s (target %s)", ws_url, self._target)

    @property
    def connected(self) -> bool:
        return (
            self._ws is not None and self._target is not None and self._reader is not None and not self._reader.done()
        )

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                m = json.loads(raw)
                method = m.get("method")
                if method == "Target.targetCreated" and m["params"]["targetInfo"].get("type") == "page":
                    new = m["params"]["targetInfo"]["targetId"]
                    if self._target and new != self._target:
                        self.reloads += 1
                        log.warning("page target changed %s -> %s (reload or crash)", self._target, new)
                        self._target = new
                        asyncio.create_task(self._send("Console.enable", {}))
                    self._target = new
                elif method == "Target.dispatchMessageFromTarget":
                    self._inner(json.loads(m["params"]["message"]))
        except Exception as e:
            log.warning("inspector connection closed: %s", e)
        finally:
            for f in self._pending.values():
                if not f.done():
                    f.set_exception(InspectorError("inspector connection closed"))
            self._pending.clear()

    def _inner(self, m: dict) -> None:
        if "id" in m and m["id"] in self._pending:
            f = self._pending.pop(m["id"])
            if not f.done():
                f.set_result(m)
            return
        if m.get("method") == "Console.messageAdded":
            msg = m["params"]["message"]
            self.console.append(
                ConsoleMessage(
                    level=msg.get("level", "log"),
                    text=console_text(msg)[:2000],
                    url=msg.get("url", ""),
                    line=int(msg.get("line", 0) or 0),
                    at=time.time(),
                )
            )

    async def _send(self, method: str, params: dict, timeout: float = 8.0) -> dict:
        if not self._ws or not self._target:
            raise InspectorError("inspector not connected")
        self._next_id += 1
        mid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        inner = json.dumps({"id": mid, "method": method, "params": params})
        await self._ws.send(
            json.dumps(
                {
                    "id": mid,
                    "method": "Target.sendMessageToTarget",
                    "params": {"targetId": self._target, "message": inner},
                }
            )
        )
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(mid, None)

    async def evaluate(self, expression: str) -> Any:
        """Evaluate in the page and return the value (JSON-able). Raises on a thrown error."""
        if not self.connected:
            await self.connect()
        r = await self._send("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if "error" in r:
            raise InspectorError(str(r["error"]))
        res = r.get("result", {})
        if res.get("wasThrown"):
            raise InspectorError(f"page threw: {res.get('result', {}).get('description', '?')}")
        return res.get("result", {}).get("value")

    def drain_console(self, levels: tuple[str, ...] = ("error", "warning")) -> list[ConsoleMessage]:
        out = [m for m in self.console if m.level in levels]
        self.console.clear()
        return out
