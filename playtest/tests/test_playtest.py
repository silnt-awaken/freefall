"""Offline checks for the playtest harness: no simulator, no model, no network.

Run: PYTHONPATH=playtest .venv/bin/python -m pytest playtest/tests -q   (from the freefall folder)
"""

from pathlib import Path

import pytest

from freefall_playtest import profile as profile_mod
from freefall_playtest.device import SimDevice
from freefall_playtest.runner import parse_reply


def _dev(rotation: int) -> SimDevice:
    d = SimDevice.__new__(SimDevice)
    d.rotation = rotation
    d._raw_points = (402.0, 874.0)  # iPhone 17 Pro, portrait points
    return d


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_corners_map_inside_the_portrait_screen(rotation):
    d = _dev(rotation)
    w, h = d.upright_points()
    for x, y in [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), (w / 2, h / 2)]:
        rx, ry = d._to_raw(x, y)
        assert 0 <= rx <= 402 and 0 <= ry <= 874


def test_landscape_left_matches_the_measured_tap():
    # Measured on the simulator: after Rotate Left, portrait point (55, 644) hit the link
    # drawn at upright (644, 347).
    d = _dev(270)
    assert d.upright_points() == (874.0, 402.0)
    assert d._to_raw(644, 347) == (55, 644)


def test_parse_reply_keeps_phone_commands_and_refuses_the_rest():
    cmds, rejected = parse_reply(
        'click 10 20\nlongpress 5 5 1200\ndrag 1 2 3 4 700\nwait 500\nopen "Safari"\nclick 9999 1\nhello there\n'
        'note "BUG: x"\ndone "ok"',
        800,
        368,
    )
    verbs = [c.verb for c in cmds]
    assert verbs == ["click", "longpress", "drag", "wait", "note", "done"]
    assert cmds[2].args["ms"] == 700
    assert any("not available" in r for r in rejected)  # open
    assert any("outside" in r for r in rejected)  # 9999


def test_at_most_six_commands_a_turn():
    cmds, _ = parse_reply("\n".join(f"click {i} {i}" for i in range(10)), 800, 368)
    assert len(cmds) == 6


def test_profile_refuses_real_accounts_and_remote_emulators(tmp_path: Path):
    base = 'name="t"\n[game]\nurl="http://localhost:1/"\n[[goals]]\ntext="x"\n'
    p = tmp_path / "a.toml"
    p.write_text(base + "[account]\nemail='me@real.com'\n")
    with pytest.raises(profile_mod.ProfileError):
        profile_mod.load(p)
    p.write_text(
        base.replace('name="t"', 'name="t2"') + "[account]\nemulator=true\nemulator_url='http://example.com:9099'\n"
    )
    with pytest.raises(profile_mod.ProfileError):
        profile_mod.load(p)


def test_video_time_spans_segment_gaps(tmp_path: Path):
    from freefall_playtest.recorder import Recorder, Segment

    r = Recorder("x", tmp_path, 270)
    r.segments = [
        Segment(0, tmp_path / "a", tmp_path / "a", 100.0, 280.0, 180.0, True),
        Segment(1, tmp_path / "b", tmp_path / "b", 281.5, 400.0, 118.5, True),
    ]
    assert r.video_time(100.0) == 0.0
    assert r.video_time(190.0) == 90.0
    assert r.video_time(280.8) == 180.0  # in the gap: the start of the next segment
    assert r.video_time(291.5) == 190.0
    assert r.video_time(999.0) == 298.5  # after the end: the end


def test_include_merges_tables_and_profile_wins(tmp_path):
    from freefall_playtest import profile as P

    (tmp_path / "common.toml").write_text(
        '[device]\nname = "Phone"\norientation = "landscape-left"\n'
        '[bot]\nplanner = "chatgpt:"\nnotes = "common"\n'
        '[[services]]\nname = "srv"\ncmd = ["true"]\nport = 9\n'
    )
    (tmp_path / "game.toml").write_text(
        'include = ["common.toml"]\n[game]\nurl = "http://localhost/"\n[bot]\nnotes = "mine"\n[[goals]]\ntext = "play"\n'
    )
    p = P.load(tmp_path / "game.toml")
    assert (p.planner, p.notes, p.orientation, [s.name for s in p.services]) == (
        "chatgpt:",
        "mine",
        "landscape-left",
        ["srv"],
    )


def test_include_loop_and_missing_are_refused(tmp_path):
    import pytest
    from freefall_playtest import profile as P

    (tmp_path / "a.toml").write_text('include = ["b.toml"]\n[game]\nurl = "x"\n')
    (tmp_path / "b.toml").write_text('include = ["a.toml"]\n')
    with pytest.raises(P.ProfileError, match="loop"):
        P.load(tmp_path / "a.toml")
    (tmp_path / "c.toml").write_text('include = ["nope.toml"]\n[game]\nurl = "x"\n')
    with pytest.raises(P.ProfileError, match="nope.toml"):
        P.load(tmp_path / "c.toml")


def test_planner_fatal_only_for_errors_waiting_will_not_fix():
    from freefall.providers.base import ProviderError
    from freefall_playtest.runner import planner_fatal

    codex = (
        "Codex error: You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), "
        "visit https://chatgpt.com/settings/usage to purchase more credits or try again at 12:56 PM."
    )
    assert planner_fatal(ProviderError(codex))
    assert planner_fatal(ProviderError("HTTP 401: invalid_api_key"))
    assert planner_fatal(ProviderError("Your credit balance is too low"))
    assert not planner_fatal(ProviderError("HTTP 529: overloaded"))
    assert not planner_fatal(ProviderError("connection reset by peer"))
    assert not planner_fatal(TimeoutError("usage limit"))  # only the planner's own errors count


def test_claude_planner_sends_effort_only_when_set():
    from freefall.providers.anthropic import build_payload
    from freefall.types import Message

    msgs = [Message("system", "rules"), Message("user", "go")]
    assert "output_config" not in build_payload("claude-haiku-5-5", msgs, [], 600)
    p = build_payload("claude-haiku-5-5", msgs, [], 600, "low")
    assert p["output_config"] == {"effort": "low"} and p["system"] == "rules"


def test_env_keys_come_from_several_files_and_never_override(tmp_path, monkeypatch):
    from freefall_playtest.profile import load_env_keys

    a, b = tmp_path / "a.env", tmp_path / "b.env"
    a.write_text("ONE=1\n# OTHER=x\n")
    b.write_text("export TWO='2'\nONE=not-this\n")
    monkeypatch.delenv("ONE", raising=False)
    monkeypatch.delenv("TWO", raising=False)
    monkeypatch.setenv("THREE", "kept")
    assert load_env_keys([str(a), str(b), str(tmp_path / "missing.env")], ["ONE", "TWO", "THREE"]) == ["ONE", "TWO"]
    import os

    assert (os.environ["ONE"], os.environ["TWO"], os.environ["THREE"]) == ("1", "2", "kept")


def test_clear_is_a_bot_command():
    from freefall_playtest.runner import parse_reply

    cmds, rejected = parse_reply('# why: fix the email\nclick 10 10\nclear\ntype "a@b.test"', 100, 100)
    assert [c.verb for c in cmds] == ["click", "clear", "type"] and not rejected


def test_fresh_safari_removes_only_tab_files(tmp_path, monkeypatch):
    import subprocess
    from freefall_playtest import device as D

    safari = tmp_path / "Library" / "Safari"
    safari.mkdir(parents=True)
    for n in ("SafariTabs.db", "SafariTabs.db-wal", "BrowserState.db-shm", "Bookmarks.db", "PerSitePreferences.db"):
        (safari / n).write_text("x")
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: ran.append(argv))
    dev = D.SimDevice("UDID", idb="/bin/echo")
    monkeypatch.setattr(dev, "data_path", lambda: tmp_path)
    assert dev.fresh_safari() == 3
    assert sorted(p.name for p in safari.iterdir()) == ["Bookmarks.db", "PerSitePreferences.db"]
    assert ran and ran[0][:3] == ["xcrun", "simctl", "terminate"]
    monkeypatch.setattr(dev, "data_path", lambda: (_ for _ in ()).throw(D.DeviceError("gone")))
    assert dev.fresh_safari() == 0  # never raises
