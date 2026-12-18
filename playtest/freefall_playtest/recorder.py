"""Record a run's simulator screen into an upright, small replay video, a few minutes at a time.

`simctl io recordVideo` writes the raw display buffer (portrait, full resolution, about 150 MB a
minute), the input marks included since they are drawn in the page. To keep the disk safe on long
runs it records in segments of `SEGMENT_S`: each finished segment is turned upright and shrunk by
ffmpeg in the background and its raw file deleted, so only one raw segment exists at a time. The
segments are joined into `replay.mp4` at the end. Recording stops (the run goes on) when free disk
space falls under `MIN_FREE_GB`.

Each segment keeps the wall-clock time of its first frame, so `video_time(wall)` places any event
on the joined video's clock, across the short gaps between segments.
"""

from __future__ import annotations

import logging
import queue
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("playtest.recorder")

SEGMENT_S = 180
MIN_FREE_GB = 3.0
TRANSPOSE = {0: "", 90: "transpose=1,", 180: "transpose=1,transpose=1,", 270: "transpose=2,"}


@dataclass
class Segment:
    index: int
    raw: Path
    out: Path
    wall_start: float
    wall_end: float = 0.0
    duration: float = 0.0  # of the encoded segment, from ffprobe (falls back to wall time)
    ok: bool = False


def _free_gb(path: Path) -> float:
    return shutil.disk_usage(path).free / 1e9


class Recorder:
    def __init__(self, udid: str, folder: Path, rotation: int):
        self.udid = udid
        self.folder = folder
        self.rotation = rotation
        self.out = folder / "replay.mp4"
        self.segments: list[Segment] = []
        self.started_at: float | None = None
        self.stopped_reason = ""
        self._proc: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._jobs: queue.Queue[Segment | None] = queue.Queue()
        self._ff = shutil.which("ffmpeg")
        self._probe = shutil.which("ffprobe")
        self._rotator: threading.Thread | None = None
        self._encoder: threading.Thread | None = None

    # -- recording ------------------------------------------------------------------

    def _begin(self, timeout: float = 15.0) -> Segment | None:
        if _free_gb(self.folder) < MIN_FREE_GB:
            self.stopped_reason = f"free disk space under {MIN_FREE_GB:.0f} GB"
            log.warning("not recording: %s", self.stopped_reason)
            return None
        i = len(self.segments)
        seg = Segment(i, self.folder / f"seg{i:03d}-raw.mp4", self.folder / f"seg{i:03d}.mp4", 0.0)
        proc = subprocess.Popen(
            ["xcrun", "simctl", "io", self.udid, "recordVideo", "--codec=hevc", "--force", str(seg.raw)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = threading.Event()

        def watch() -> None:
            for line in proc.stderr:  # type: ignore[union-attr]
                if "Recording started" in line and not ready.is_set():
                    seg.wall_start = time.time()
                    ready.set()

        threading.Thread(target=watch, daemon=True).start()
        if not ready.wait(timeout):
            log.warning("recording segment %d did not start within %.0fs", i, timeout)
            proc.kill()
            return None
        self._proc = proc
        self.segments.append(seg)
        return seg

    def _end(self) -> None:
        proc, self._proc = self._proc, None
        if not proc or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGINT)  # simctl finishes the file on Ctrl+C
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            log.warning("recordVideo did not finish its file in 30s; killing it")
            proc.kill()
        seg = self.segments[-1]
        seg.wall_end = time.time()
        self._jobs.put(seg)

    def start(self) -> bool:
        seg = self._begin()
        if not seg:
            return False
        self.started_at = seg.wall_start
        log.info("recording the simulator in %d-minute segments into %s", SEGMENT_S // 60, self.folder)
        self._encoder = threading.Thread(target=self._encode_loop, daemon=True, name="recorder-encode")
        self._encoder.start()
        self._rotator = threading.Thread(target=self._rotate_loop, daemon=True, name="recorder-rotate")
        self._rotator.start()
        return True

    def _rotate_loop(self) -> None:
        while not self._stop.wait(SEGMENT_S):
            self._end()
            if not self._begin():
                log.warning("recording stopped early: %s", self.stopped_reason or "a segment did not start")
                return

    def stop(self) -> None:
        self._stop.set()
        if self._rotator:
            self._rotator.join(timeout=60)
        self._end()
        self._jobs.put(None)
        log.info("recording stopped after %d segment(s)", len(self.segments))

    # -- encoding -------------------------------------------------------------------

    def _encode_loop(self) -> None:
        while True:
            seg = self._jobs.get()
            if seg is None:
                return
            self._encode(seg)

    def _encode(self, seg: Segment) -> None:
        if not seg.raw.exists() or seg.raw.stat().st_size == 0:
            log.warning("segment %d is empty", seg.index)
            return
        if not self._ff:
            log.warning("ffmpeg missing (brew install ffmpeg): segment %d stays raw", seg.index)
            seg.out = seg.raw
            seg.ok = True
            seg.duration = seg.wall_end - seg.wall_start
            return
        vf = f"{TRANSPOSE[self.rotation]}scale=-2:720"
        p = subprocess.run(
            [
                self._ff,
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(seg.raw),
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-an",
                str(seg.out),
            ],
            capture_output=True,
            text=True,
        )
        if p.returncode != 0 or not seg.out.exists():
            log.warning("ffmpeg failed on segment %d (%s); keeping it raw", seg.index, p.stderr.strip()[:200])
            seg.out = seg.raw
        else:
            seg.raw.unlink()
        seg.duration = self._duration(seg.out) or (seg.wall_end - seg.wall_start)
        seg.ok = True
        log.info("segment %d: %.0fs, %.1f MB", seg.index, seg.duration, seg.out.stat().st_size / 1e6)

    def _duration(self, f: Path) -> float:
        if not self._probe:
            return 0.0
        p = subprocess.run(
            [self._probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
            capture_output=True,
            text=True,
        )
        try:
            return float(p.stdout.strip())
        except ValueError:
            return 0.0

    # -- the joined video ---------------------------------------------------------

    def make_replay(self) -> Path | None:
        if self._encoder:
            self._encoder.join(timeout=900)
        segs = [s for s in self.segments if s.ok]
        if not segs:
            return None
        if not self._ff:
            return segs[0].out  # raw and sideways: the replay page turns it; later segments are listed beside it
        if len(segs) == 1:
            segs[0].out.rename(self.out)
            return self.out
        listing = self.folder / "segments.txt"
        listing.write_text("".join(f"file '{s.out.name}'\n" for s in segs))
        p = subprocess.run(
            [
                self._ff,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(listing),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(self.out),
            ],
            capture_output=True,
            text=True,
        )
        if p.returncode != 0 or not self.out.exists():
            log.warning("joining segments failed (%s); the segments are kept", p.stderr.strip()[:200])
            return segs[0].out
        for s in segs:
            s.out.unlink(missing_ok=True)
        listing.unlink(missing_ok=True)
        log.info("replay video %s (%.1f MB, %d segments)", self.out.name, self.out.stat().st_size / 1e6, len(segs))
        return self.out

    def video_time(self, wall: float) -> float:
        """Where a wall-clock moment falls on the joined video (a moment in a gap goes to the next segment)."""
        offset = 0.0
        for s in self.segments:
            if not s.ok:
                continue
            if wall < s.wall_start:
                return offset
            if wall <= s.wall_start + s.duration:
                return offset + (wall - s.wall_start)
            offset += s.duration
        return offset
