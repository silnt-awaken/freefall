"""A size limit for the log an app keeps of the brain it started.

The app hands the brain one file as stdout and stderr and starts a new one with
each brain, so a brain that runs for weeks would write without end. Past
MAX_BYTES the middle goes: the first lines (interpreter, notes, address,
models: what support needs) and the newest ones stay. The file is open for
writing only, so both parts are kept in memory.

Only for a brain with an owner token whose stdout and stderr are the same
regular file. A brain started by hand, a terminal or a pipe is left alone, and
so is what the file held before this brain.
"""

from __future__ import annotations

import os
import stat
import sys
import threading

MAX_BYTES = 5 << 20
HEAD_BYTES = 64 << 10
TAIL_BYTES = 1 << 20
DROPPED = "... older lines were dropped here: this log has a size limit ..."


def _newest(text: str) -> str:
    """The last TAIL_BYTES of `text`, never beginning inside a line."""
    return text if len(text) <= TAIL_BYTES else text[-TAIL_BYTES:].partition("\n")[2]


class _Capped:
    """The file behind both streams: what was written first and last."""

    def __init__(self, fd: int, start: int, encoding: str):
        self.fd = fd
        self.encoding = encoding
        self.start = start  # where this brain's output begins
        self.lock = threading.RLock()
        self.head = ""
        self.head_full = False
        self.tail = ""

    def keep(self, text: str) -> None:
        if not self.head_full:
            self.head += text
            self.head_full = len(self.head) >= HEAD_BYTES
            return
        self.tail += text
        if len(self.tail) > 2 * TAIL_BYTES:
            self.tail = _newest(self.tail)

    def trim(self) -> None:
        if not self.head_full or os.fstat(self.fd).st_size - self.start <= MAX_BYTES:
            return
        head = self.head if self.head.endswith("\n") else self.head + "\n"
        data = f"{head}{DROPPED}\n{_newest(self.tail)}"
        data = data.replace("\n", os.linesep).encode(self.encoding, "replace")
        # stdout and stderr share one file position, so moving it here moves both.
        os.ftruncate(self.fd, self.start)
        os.lseek(self.fd, self.start, os.SEEK_SET)
        while data:
            data = data[os.write(self.fd, data) :]


class _Stream:
    """stdout or stderr, writing through to the real stream."""

    def __init__(self, stream, log: _Capped):
        self._stream = stream
        self._log = log

    def write(self, text: str) -> int:
        with self._log.lock:
            n = self._stream.write(text)
            self._stream.flush()  # so the file's size counts it, and both streams stay in order
            self._log.keep(text)
            if text.endswith("\n"):
                try:
                    self._log.trim()
                except OSError:
                    pass  # a log that cannot be shortened must not stop the brain
            return n

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def cap_app_log() -> bool:
    """Limit this process's log when an app started it. True when it did."""
    from . import OWNER_TOKEN_ENV

    if not os.environ.get(OWNER_TOKEN_ENV):
        return False
    try:
        out, err = os.fstat(sys.stdout.fileno()), os.fstat(sys.stderr.fileno())
        if not stat.S_ISREG(err.st_mode) or not os.path.samestat(out, err):
            return False
        log = _Capped(sys.stderr.fileno(), err.st_size, sys.stderr.encoding or "utf-8")
    except (OSError, ValueError, AttributeError):  # no such stream, or not a real file
        return False
    sys.stdout, sys.stderr = _Stream(sys.stdout, log), _Stream(sys.stderr, log)
    return True
