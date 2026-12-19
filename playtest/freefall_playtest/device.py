"""An iOS Simulator device driven without the Mac's mouse or keyboard.

Frames come from `simctl io screenshot` (no Screen Recording needed, works while
the window is covered or minimised). Input goes through idb's HID injection
(`idb ui tap/swipe/text/key`), so the user's pointer never moves and the
Simulator never has to be in front.

Coordinates: everything the planner sees and sends is in the *upright* frame
(the picture as a person holding the phone sees it). `simctl` always returns
the raw portrait buffer and idb always takes portrait points, so this class
owns the rotation both ways.
"""

from __future__ import annotations

import io
import json
import logging
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

log = logging.getLogger("playtest.device")

# HID usage codes idb understands for `ui key`.
HID_KEYS = {
    "return": 40,
    "enter": 40,
    "escape": 41,
    "esc": 41,
    "backspace": 42,
    "delete": 42,
    "tab": 43,
    "space": 44,
    "right": 79,
    "left": 80,
    "down": 81,
    "up": 82,
}
FORWARD_DELETE = 76  # HID: deletes to the right of the cursor
SAFARI = "com.apple.mobilesafari"
# Safari's open tabs and window state, in the simulator's own data folder. Removing them closes
# every tab; the pages' own storage (cookies, IndexedDB, a signed-in account) is elsewhere and kept.
SAFARI_TAB_FILES = ("SafariTabs.db", "BrowserState.db")


class DeviceError(RuntimeError):
    pass


@dataclass
class Shot:
    image: Image.Image  # upright, full device resolution
    taken_at: float


def _run(argv: list[str], timeout: float = 20.0) -> str:
    log.debug("run %s", " ".join(argv))
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise DeviceError(f"timed out after {timeout}s: {' '.join(argv[:4])}") from e
    if p.returncode != 0:
        raise DeviceError(f"{' '.join(argv[:4])} failed ({p.returncode}): {(p.stderr or p.stdout).strip()[:400]}")
    return p.stdout


class SimDevice:
    def __init__(self, udid: str, *, idb: str, scale: float = 3.0, rotation: int = 0):
        """`rotation`: degrees clockwise that turn the raw portrait screenshot upright
        (0 portrait, 270 after the device was rotated left, 90 after rotated right)."""
        if rotation not in (0, 90, 180, 270):
            raise ValueError(f"rotation must be 0, 90, 180 or 270, not {rotation}")
        if not Path(idb).exists() and not shutil.which(idb):
            raise DeviceError(f"idb client not found at {idb}: run `make playtest-setup` in the freefall folder")
        self.udid = udid
        self.idb = idb
        self.scale = scale
        self.rotation = rotation
        self._raw_points: tuple[float, float] | None = None  # portrait (w, h) in points

    # -- lifecycle -----------------------------------------------------------------

    @staticmethod
    def find_or_create(name: str, device_type: str, runtime: str) -> str:
        """The udid of the simulator called `name`, created if missing."""
        data = json.loads(_run(["xcrun", "simctl", "list", "devices", "--json"]))
        for rt, devices in data["devices"].items():
            for d in devices:
                if d["name"] == name and d.get("isAvailable", True):
                    log.info("simulator %r is %s (%s, %s)", name, d["udid"], rt.rsplit(".", 1)[-1], d["state"])
                    return d["udid"]
        udid = _run(["xcrun", "simctl", "create", name, device_type, runtime]).strip()
        log.info("created simulator %r: %s", name, udid)
        return udid

    def boot(self) -> None:
        state = self.state()
        if state != "Booted":
            log.info("booting simulator %s (was %s)", self.udid, state)
            _run(["xcrun", "simctl", "boot", self.udid], timeout=120)
        _run(["xcrun", "simctl", "bootstatus", self.udid, "-b"], timeout=300)

    def state(self) -> str:
        data = json.loads(_run(["xcrun", "simctl", "list", "devices", "--json"]))
        for devices in data["devices"].values():
            for d in devices:
                if d["udid"] == self.udid:
                    return d["state"]
        raise DeviceError(f"no simulator with udid {self.udid}")

    def data_path(self) -> Path:
        data = json.loads(_run(["xcrun", "simctl", "list", "-j", "devices"]))
        for devices in data["devices"].values():
            for d in devices:
                if d["udid"] == self.udid and d.get("dataPath"):
                    return Path(d["dataPath"])
        raise DeviceError(f"no data folder for simulator {self.udid}")

    def fresh_safari(self) -> int:
        """Quit Safari and close all its tabs, so the next open_url is the only page.

        Old tabs of the game are not harmless: each is another connection for the test account (the
        server keeps one per account and drops the other), and the inspector could read either.
        Returns how many files were removed. Never raises: a run with an old tab beats no run.
        """
        try:
            subprocess.run(["xcrun", "simctl", "terminate", self.udid, SAFARI], capture_output=True, timeout=20)
            folder = self.data_path() / "Library" / "Safari"
            removed = 0
            for name in SAFARI_TAB_FILES:
                for suffix in ("", "-wal", "-shm"):
                    f = folder / (name + suffix)
                    if f.exists():
                        f.unlink()
                        removed += 1
            log.info("Safari closed with all its tabs (%d tab files removed)", removed)
            return removed
        except Exception as e:  # noqa: BLE001
            log.warning("could not close Safari's old tabs (%s): %s", type(e).__name__, e)
            return 0

    def open_url(self, url: str) -> None:
        log.info("open %s", url)
        _run(["xcrun", "simctl", "openurl", self.udid, url])

    def rotate(self, direction: str) -> None:
        """Rotate through the Simulator's own menu (there is no simctl or idb command for it).

        This is the one step that needs the Simulator app: it is brought to the front for a
        moment so the menu acts on this device's window. Done once at setup, never mid-run.
        """
        item = {"left": "Rotate Left", "right": "Rotate Right"}[direction]
        script = f'''
        tell application "Simulator" to activate
        delay 0.4
        tell application "System Events" to tell process "Simulator"
            set wins to every window whose name contains "{self._name_for_window()}"
            if (count of wins) > 0 then perform action "AXRaise" of item 1 of wins
            delay 0.2
            click menu item "{item}" of menu "Device" of menu bar 1
        end tell'''
        log.info("rotating %s via the Simulator menu (%s)", self.udid, item)
        _run(["osascript", "-e", script], timeout=20)
        time.sleep(1.5)

    def _name_for_window(self) -> str:
        data = json.loads(_run(["xcrun", "simctl", "list", "devices", "--json"]))
        for devices in data["devices"].values():
            for d in devices:
                if d["udid"] == self.udid:
                    return d["name"]
        return ""

    # -- frames --------------------------------------------------------------------

    def screenshot(self) -> Shot:
        raw = subprocess.run(
            ["xcrun", "simctl", "io", self.udid, "screenshot", "--type=png", "-"],
            capture_output=True,
            timeout=20,
        )
        if raw.returncode != 0 or not raw.stdout:
            raise DeviceError(f"screenshot failed: {raw.stderr.decode(errors='replace')[:300]}")
        img = Image.open(io.BytesIO(raw.stdout)).convert("RGB")
        self._raw_points = (img.width / self.scale, img.height / self.scale)
        if self.rotation:
            # PIL rotates counter-clockwise; `rotation` is clockwise.
            img = img.rotate(-self.rotation, expand=True)
        return Shot(image=img, taken_at=time.time())

    # -- input (all coordinates are upright *points*) ------------------------------

    def _to_raw(self, x: float, y: float) -> tuple[float, float]:
        if self._raw_points is None:
            self.screenshot()
        w, h = self._raw_points  # type: ignore[misc]
        r = self.rotation
        if r == 0:
            return x, y
        if r == 270:  # upright = raw turned 90° counter-clockwise
            return w - y, x
        if r == 90:
            return y, h - x
        return w - x, h - y

    def upright_points(self) -> tuple[float, float]:
        if self._raw_points is None:
            self.screenshot()
        w, h = self._raw_points  # type: ignore[misc]
        return (h, w) if self.rotation in (90, 270) else (w, h)

    def tap(self, x: float, y: float, duration: float | None = None) -> None:
        rx, ry = self._to_raw(x, y)
        argv = [self.idb, "ui", "tap", "--udid", self.udid, f"{rx:.0f}", f"{ry:.0f}"]
        if duration:
            argv += ["--duration", f"{duration:.2f}"]
        _run(argv)

    def swipe(self, x1: float, y1: float, x2: float, y2: float, duration: float = 0.4) -> None:
        a = self._to_raw(x1, y1)
        b = self._to_raw(x2, y2)
        _run(
            [
                self.idb,
                "ui",
                "swipe",
                "--udid",
                self.udid,
                "--duration",
                f"{duration:.2f}",
                f"{a[0]:.0f}",
                f"{a[1]:.0f}",
                f"{b[0]:.0f}",
                f"{b[1]:.0f}",
            ],
            timeout=30,
        )

    def text(self, s: str) -> None:
        _run([self.idb, "ui", "text", "--udid", self.udid, s])

    def clear_field(self, n: int = 80) -> None:
        """Empty the focused text field wherever its cursor is: deletes right of it, then left of it."""
        keys = [str(FORWARD_DELETE)] * n + ["42"] * n
        _run([self.idb, "ui", "key-sequence", "--udid", self.udid, *keys], timeout=20.0 + 0.2 * len(keys))

    def key(self, name: str) -> None:
        code = HID_KEYS.get(name.lower())
        if code is None:
            raise DeviceError(f"no key {name!r} on the simulator (known: {', '.join(sorted(HID_KEYS))})")
        _run([self.idb, "ui", "key", "--udid", self.udid, str(code)])
