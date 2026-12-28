"""Start the game's own servers for a run, or reuse ones already listening.

A service already on its port is left exactly as it is (it may be the user's own
session): the harness never stops or restarts what it did not start.

Games share the simulator and often their servers, so a simulator has one run at a time (only_run).
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .profile import ProfileError, Service

log = logging.getLogger("playtest.services")


@contextmanager
def only_run(simulator: str, what: str) -> Iterator[None]:
    """Hold the simulator for one run. A second one would drive the same phone and stop the first one's
    servers, so it is refused with what is running. The lock goes with the process, however it ends."""
    folder = Path.home() / ".freefall" / "playtest" / "locks"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / (re.sub(r"[^A-Za-z0-9-]+", "-", simulator) + ".lock"), "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.seek(0)
            raise ProfileError(f"{simulator} is in use by a run of {f.read().strip() or 'another game'}") from None
        f.truncate(0)
        f.write(f"{what}, since {datetime.now():%H:%M} (pid {os.getpid()})")
        f.flush()
        yield


def listening(port: int) -> bool:
    for host in ("127.0.0.1", "::1"):
        try:
            fam = socket.AF_INET6 if ":" in host else socket.AF_INET
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
    return False


class Running:
    def __init__(self, svc: Service, proc: subprocess.Popen | None, log_path: Path | None):
        self.svc = svc
        self.proc = proc
        self.log_path = log_path
        self.lines: deque[str] = deque(maxlen=5000)  # new output since the oracle last read it
        self._lock = threading.Lock()

    def take_lines(self) -> list[str]:
        with self._lock:
            out = list(self.lines)
            self.lines.clear()
        return out

    def alive(self) -> bool:
        return self.proc is None or self.proc.poll() is None


def start(services: list[Service], run_dir: Path, timeout: float = 90.0) -> list[Running]:
    out: list[Running] = []
    for svc in services:
        if listening(svc.port):
            log.info(
                "service %s: port %d already in use, reusing it as it is (its log is not read)", svc.name, svc.port
            )
            out.append(Running(svc, None, None))
            continue
        log_path = run_dir / f"service-{svc.name}.log"
        env = {**os.environ, **svc.env}
        proc = subprocess.Popen(
            svc.cmd,
            cwd=svc.cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        r = Running(svc, proc, log_path)
        ready = re.compile(svc.ready) if svc.ready else None
        seen = threading.Event()

        def pump(r: Running = r, ready=ready, seen=seen) -> None:
            with open(r.log_path, "a") as f:
                for line in r.proc.stdout:  # type: ignore[union-attr]
                    f.write(line)
                    f.flush()
                    with r._lock:
                        r.lines.append(line.rstrip("\n"))
                    if ready and not seen.is_set() and ready.search(line):
                        seen.set()

        threading.Thread(target=pump, daemon=True, name=f"svc-{svc.name}").start()
        log.info("service %s: started pid %d: %s", svc.name, proc.pid, " ".join(svc.cmd))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"service {svc.name} exited with {proc.returncode}; see {log_path}")
            if (ready is None or seen.is_set()) and listening(svc.port):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"service {svc.name} not ready on port {svc.port} after {timeout:.0f}s; see {log_path}")
        log.info("service %s: ready on port %d", svc.name, svc.port)
        out.append(r)
    return out


def stop(running: list[Running]) -> None:
    for r in reversed(running):
        if r.proc and r.proc.poll() is None:
            log.info("service %s: stopping pid %d", r.svc.name, r.proc.pid)
            # Ctrl+C first, as a person would stop it: some services save on it (the Firebase emulators
            # export their data only on SIGINT), then SIGTERM, then SIGKILL.
            for sig, wait in ((2, 30), (15, 10), (9, 5)):
                try:
                    os.killpg(r.proc.pid, sig)
                    r.proc.wait(timeout=wait)
                    log.info("service %s: stopped (signal %d)", r.svc.name, sig)
                    break
                except subprocess.TimeoutExpired:
                    log.warning("service %s: still running %ds after signal %d", r.svc.name, wait, sig)
                except ProcessLookupError:
                    break
