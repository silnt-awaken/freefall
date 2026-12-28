"""Offline checks for the playtest harness: no simulator, no model, no network.

Run: PYTHONPATH=playtest .venv/bin/python -m pytest playtest/tests -q   (from the freefall folder)
"""

from pathlib import Path

import pytest

from freefall_playtest import profile as profile_mod
from freefall_playtest.device import SimDevice
from freefall_playtest.runner import extract_reason, parse_reply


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


def test_thinking_fences_and_list_marks_are_read_as_freefall_reads_them():
    reply = (
        "<think>\nwhy: secret plan\nclick 1 1\n</think>\n# why: open the shop\n"
        "```text\nclick 10 20\nlongpress 5 5 99999\n```\n- drag 1 2 3 4 700\n`longpress 6 7 300`"
    )
    cmds, rejected = parse_reply(reply, 800, 368)
    assert [c.verb for c in cmds] == ["click", "longpress", "drag", "longpress"] and not rejected
    assert cmds[0].args["x"] == 10  # the tap inside the thinking did not run
    assert (cmds[1].args["ms"], cmds[2].args["ms"], cmds[3].args) == (10_000, 700, {"x": 6.0, "y": 7.0, "ms": 300})
    assert extract_reason(reply) == "open the shop"
    # A reply that ends inside its thinking runs nothing, and the bot is told why.
    cmds, rejected = parse_reply("<think>\nclick 1 1", 800, 368)
    assert not cmds and any("<think>" in r for r in rejected)


@pytest.mark.parametrize("line", ["longpress 900 10 500", "longpress -1 10 500", "drag 1 2 900 4 700"])
def test_a_hold_or_drag_off_the_screen_is_refused(line):
    cmds, rejected = parse_reply(line, 800, 368)
    assert not cmds and "outside" in rejected[0]


def test_a_line_cut_off_at_the_token_limit_does_not_run():
    cmds, rejected = parse_reply("click 640 300\nclick 640 3", 800, 368, cut=True)
    assert [c.args["y"] for c in cmds] == [300] and "cut off" in rejected[0]
    # A finished last line is kept, and so is an unfinished one when nothing was cut.
    assert len(parse_reply("click 640 300\n", 800, 368, cut=True)[0]) == 1
    assert len(parse_reply("click 640 300\nclick 640 3", 800, 368)[0]) == 2


def test_at_most_six_commands_a_turn():
    cmds, _ = parse_reply("\n".join(f"click {i} {i}" for i in range(10)), 800, 368)
    assert len(cmds) == 6


def test_profile_refuses_real_accounts_and_remote_emulators(tmp_path: Path):
    base = 'name="t"\n[game]\nurl="http://localhost:1/"\n[[goals]]\ntext="x"\n'
    p = tmp_path / "a.toml"
    p.write_text(base + "[account]\nemail='me@example.com'\n")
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
    # The reply's status says it without any words.
    for status in (401, 402, 403, 404):
        assert planner_fatal(ProviderError("api.example refused the request", status=status))
    for status in (408, 429, 500, 503, 529):
        assert not planner_fatal(ProviderError("api.example is busy", status=status))
    assert planner_fatal(ProviderError("no Anthropic API key (set ANTHROPIC_API_KEY)"))


def test_a_struggling_planner_is_waited_for_and_never_blamed_on_the_game():
    import httpx
    from freefall.providers.base import ProviderError
    from freefall_playtest.runner import planner_failed, planner_wait

    busy = ProviderError("busy", status=503)
    assert planner_wait(busy, 1) == 1.0  # a blip: once more at once
    assert [planner_wait(busy, n) for n in (2, 3, 50)] == [10, 15, 60]
    assert planner_wait(ProviderError("slow down", status=429, retry_after=30), 1) == 30  # never sooner than asked
    assert planner_wait(ProviderError("slow down", status=429, retry_after=9999), 1) == 60
    assert planner_wait(ProviderError("odd reply"), 1) == 5
    # A lost connection is the planner's, a broken harness is not.
    assert planner_failed(httpx.ConnectError("refused")) and planner_failed(busy)
    assert not planner_failed(RuntimeError("no screenshot"))


@pytest.mark.parametrize("status, refused", [(401, True), (402, True), (500, False), (None, False)])
def test_a_judge_that_refuses_or_hangs_never_stops_play_and_says_why(monkeypatch, status, refused):
    import asyncio

    from freefall.decide.base import MalformedDecision
    from freefall_playtest import judge as J

    class Backend:
        async def decide(self, *a, **kw):
            if status is None:
                await asyncio.sleep(5)
            raise MalformedDecision(f"Jev answered HTTP {status}", status=status)

    monkeypatch.setattr(J, "get_decider", lambda spec: Backend())
    monkeypatch.setattr(J, "DECIDE_TIMEOUT_S", 0.05)
    j = J.Judge("jev")
    assert asyncio.run(j.goal_done("buy", "bought", None, None)) is None
    assert j.on and j.stats()["failures"] == 1  # still on: a claim it cannot check is never taken as true
    assert (j.stats()["refused"] == f"MalformedDecision: Jev answered HTTP {status}") is refused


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

    cmds, rejected = parse_reply('# why: fix the email\nclick 10 10\nclear\ntype "a@example.com"', 100, 100)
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


class _Page:
    """A text field the simulator types into late: each look at the page lets `rate` more keys land."""

    def __init__(self, password=False, rate=5, drop=0, focused=True, selectable=True):
        self.value, self.queue, self.password, self.rate, self.drop = "", "", password, rate, drop
        self.focused, self.selectable, self.selected, self.keys_sent = focused, selectable, False, 0

    async def evaluate(self, js):
        from freefall_playtest import fields

        self.value, self.queue = self.value + self.queue[: self.rate], self.queue[self.rate :]
        if js == fields.FIELD_INFO_JS:
            return {"len": len(self.value), "password": self.password} if self.focused else None
        if js == fields.SELECT_ALL_JS:
            self.selected = self.selectable
            return self.selectable
        assert not self.password, "a password field's value is never asked for"
        import json
        import re

        want = json.loads(re.search(r"(?:=== |endsWith\()(\".*\")", js).group(1))
        return self.value.endswith(want) if "endsWith" in js else self.value == want

    # the device side
    def text(self, s):
        self.queue += s[: len(s) - self.drop]

    def key(self, name):
        self.keys_sent += 1
        assert name == "backspace"
        self.value = "" if self.selected else self.value[:-1]
        self.selected = False

    def clear_field(self, n=80):
        self.keys_sent += 2 * n
        self.value = self.value[: max(0, len(self.value) - n)]


def _fast(monkeypatch):
    from freefall_playtest import fields

    monkeypatch.setattr(fields, "POLL_S", 0.005)
    monkeypatch.setattr(fields, "STEADY_S", 0.02)
    monkeypatch.setattr(fields, "STALL_S", 0.1)
    return fields


def test_type_waits_until_every_key_has_landed(monkeypatch):
    import asyncio

    fields = _fast(monkeypatch)
    page = _Page(rate=3)
    email = "playtest-9f8617@example.com"
    note = asyncio.run(fields.type_text(page.evaluate, page, email))
    assert page.value == email and not page.queue  # nothing left in flight for the next tap to take
    assert "exactly what you typed" in note


def test_type_reports_lost_keys_and_never_reads_a_password(monkeypatch):
    import asyncio

    fields = _fast(monkeypatch)
    page = _Page(drop=3)
    lost = asyncio.run(fields.type_text(page.evaluate, page, "abcdefgh"))
    assert "only 5 of the 8" in lost and "clear it and type again" in lost
    pw = _Page(password=True)
    note = asyncio.run(fields.type_text(pw.evaluate, pw, "s3cret-throwaway"))
    assert "password field now holds 16 characters" in note and "s3cret" not in note


def test_clear_is_one_backspace_after_select_all_and_checks_the_field(monkeypatch):
    import asyncio

    fields = _fast(monkeypatch)
    page = _Page(rate=100)
    page.value = "playtest-9f8617@ytest-9f8617playt"
    assert asyncio.run(fields.clear(page.evaluate, page)) == "the field is empty"
    assert page.value == "" and page.keys_sent == 1
    stubborn = _Page(selectable=False)
    stubborn.value = "x" * 30
    assert asyncio.run(fields.clear(stubborn.evaluate, stubborn)) == "the field is empty"
    assert stubborn.keys_sent == 2 * 32  # exactly what was there, not 160 blind keys
    nobody = _Page(focused=False)
    assert "tap the field first" in asyncio.run(fields.clear(nobody.evaluate, nobody))
    assert nobody.keys_sent == 0
