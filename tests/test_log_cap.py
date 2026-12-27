"""The log an app keeps of the brain it started stops growing.

The app hands the brain one file as stdout and stderr, open for writing only,
and starts a new one with each brain. A brain that ran for weeks had no limit.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import textwrap

import pytest

from freefall.server import log_cap

HERE = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def run_brain(path, body, *, mode="wb", token="t" * 64, cap=20_000):
    """`body` in a process whose stdout and stderr are `path`, as an app starts it."""
    code = f"""
        import os, sys
        from freefall.server import log_cap
        log_cap.MAX_BYTES, log_cap.HEAD_BYTES, log_cap.TAIL_BYTES = {cap}, 500, 2_000
        print("on", log_cap.cap_app_log(), flush=True)
    """
    env = {k: v for k, v in HERE.items() if k != "FREEFALL_OWNER_TOKEN"}
    if token:
        env["FREEFALL_OWNER_TOKEN"] = token
    with open(path, mode) as fh:
        done = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(code) + textwrap.dedent(body)],
            stdout=fh,
            stderr=fh,
            env=env,
            timeout=60,
        )
    assert done.returncode == 0, path.read_text(encoding="utf-8", errors="replace")[-2000:]
    return path.read_text(encoding="utf-8")


LINES = """
    print("brain listening on ws://127.0.0.1:4000", flush=True)
    for i in range(3000):
        print(f"task {i} failed: caf\\u00e9", file=sys.stderr if i % 2 else sys.stdout, flush=True)
"""


def test_the_log_keeps_its_first_and_its_newest_lines_under_the_limit(tmp_path):
    text = run_brain(tmp_path / "brain.log", LINES)
    assert len(text.encode()) <= 20_000 + 200
    lines = text.splitlines()
    assert lines[:2] == ["on True", "brain listening on ws://127.0.0.1:4000"]
    assert lines[-1] == "task 2999 failed: café"
    assert sum(log_cap.DROPPED in line for line in lines) == 1
    # What follows the mark is whole and in order: no gap, no half line.
    after = lines[lines.index(log_cap.DROPPED) + 1 :]
    first = int(after[0].split()[1])
    assert after == [f"task {i} failed: café" for i in range(first, 3000)]
    assert "\0" not in text


def test_what_the_file_held_before_this_brain_stays(tmp_path):
    path = tmp_path / "brain.log"
    path.write_bytes(b"an earlier brain\n")
    text = run_brain(path, LINES, mode="ab")
    assert text.startswith("an earlier brain\non True\n")
    assert text.endswith("task 2999 failed: café\n") and len(text) < 21_000


def test_a_brain_started_by_hand_keeps_its_whole_output(tmp_path):
    text = run_brain(tmp_path / "mine.log", LINES, token=None)
    assert text.startswith("on False\n") and text.count("\n") == 3002


def test_output_that_is_no_file_is_left_alone(monkeypatch):
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "t" * 64)
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", out)
    assert log_cap.cap_app_log() is False
    assert sys.stdout is out


@pytest.mark.parametrize("name", ["MAX_BYTES", "HEAD_BYTES", "TAIL_BYTES"])
def test_a_trimmed_log_has_room_to_grow(name):
    assert log_cap.HEAD_BYTES + log_cap.TAIL_BYTES < log_cap.MAX_BYTES / 2 and getattr(log_cap, name) > 0


def test_serve_limits_the_log_before_its_first_line():
    """The start-up lines are the ones support needs, so they must be in the kept part."""
    import inspect

    from freefall import cli

    code = inspect.getsource(cli.cmd_serve)
    assert 0 < code.index("cap_app_log()") < code.index("print(")
