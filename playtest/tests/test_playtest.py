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


def _run_with_save(tmp_path, save_cmd, uid="u1", emulator="emulator_url = 'http://127.0.0.1:9099'\n"):
    from freefall_playtest.runner import Run

    (tmp_path / "g.toml").write_text(
        f'[game]\nurl = "http://localhost/"\nrepo = "."\n[account]\nemulator = true\n{emulator}{save_cmd}'
        '[[goals]]\ntext = "play"\n'
    )
    (tmp_path / "t.toml").write_text('save = "level-3"\n[[goals]]\ntext = "x"\nuntil = "1"\n')
    task = profile_mod.load_task(tmp_path / "t.toml")
    assert task.save == "level-3"
    run = Run(profile_mod.load(tmp_path / "g.toml"), minutes=1, planner=None, out_root=tmp_path / "runs", task=task)
    run.running = []
    run._place_save(task.save, uid)


def test_a_task_starts_from_its_own_save(tmp_path):
    _run_with_save(tmp_path, "save_cmd = ['sh', '-c', 'echo \"$0 $1\" > placed', '{save}', '{uid}']\n")
    assert (tmp_path / "placed").read_text() == "level-3 u1\n"  # run in the game's own folder


def test_a_save_that_cannot_be_placed_stops_the_run_and_says_why(tmp_path):
    with pytest.raises(profile_mod.ProfileError, match="dist is old"):
        _run_with_save(tmp_path, "save_cmd = ['sh', '-c', 'echo dist is old >&2; exit 1']\n")
    with pytest.raises(profile_mod.ProfileError, match="no-such-program"):
        _run_with_save(tmp_path, "save_cmd = ['no-such-program']\n")
    with pytest.raises(profile_mod.ProfileError, match="no account.save_cmd"):
        _run_with_save(tmp_path, "")
    with pytest.raises(profile_mod.ProfileError, match="not on the auth emulator"):
        _run_with_save(tmp_path, "save_cmd = ['true']\n", uid="")
    with pytest.raises(profile_mod.ProfileError, match="emulator_url"):
        _run_with_save(tmp_path, "save_cmd = ['true']\n", emulator="")


@pytest.mark.parametrize("broken", [False, True])
def test_clearing_the_page_says_whether_it_worked(tmp_path, monkeypatch, broken):
    import asyncio

    from freefall_playtest import runner

    class Page:
        console = ["a download the reload cut off"]

        async def evaluate(self, js):
            if broken:
                raise runner.InspectorError("gone")
            return []

        async def connect(self, timeout):
            pass

    async def no_wait(_):
        pass

    monkeypatch.setattr(runner.asyncio, "sleep", no_wait)
    run = runner.Run.__new__(runner.Run)
    run.inspector = Page()
    assert asyncio.run(run._clear_site_storage()) is not broken
    assert broken or not run.inspector.console


def test_a_console_finding_keeps_every_argument():
    from freefall_playtest.inspector import console_text

    said = console_text(
        {
            "text": "music failed to load",
            "parameters": [
                {"type": "string", "value": "music failed to load"},
                {"type": "string", "value": "theme.mp3"},
                {"type": "number", "value": 3},
                {"type": "object", "subtype": "null", "value": None},
                {"type": "object", "subtype": "error", "description": "TypeError: no"},
                {"type": "object", "description": "Object", "preview": {"properties": [{"name": "a", "value": "1"}]}},
            ],
        }
    )
    assert said == "music failed to load theme.mp3 3 null TypeError: no {a: 1}"
    assert console_text({"text": "plain"}) == "plain"


def test_a_simulator_fault_is_not_the_games_bug(tmp_path):
    from freefall_playtest.inspector import ConsoleMessage
    from freefall_playtest.runner import Run

    (tmp_path / "g.toml").write_text(
        '[game]\nurl = "http://localhost/"\n[oracles]\nsimulator_faults = ["audio device"]\n[[goals]]\ntext = "play"\n'
    )
    run = Run(profile_mod.load(tmp_path / "g.toml"), minutes=1, planner=None, out_root=tmp_path / "runs")
    run.running = []

    class Page:
        def drain_console(self):
            return [ConsoleMessage("error", t, "", 0, 0.0) for t in ("the audio device failed", "x is undefined")]

    run.inspector = Page()
    run._oracles(1, None)
    assert [(f.kind, f.severity) for f in run.findings] == [("simulator", "info"), ("console_error", "bug")]


@pytest.mark.parametrize("done_before", [False, True])
def test_a_goal_done_in_its_first_turn_counts_and_one_done_before_it_does_not(tmp_path, done_before):
    import asyncio

    from freefall_playtest.runner import Run

    (tmp_path / "g.toml").write_text('[game]\nurl = "http://localhost/"\n[[goals]]\ntext = "play"\n')
    (tmp_path / "t.toml").write_text(
        '[[goals]]\ntext = "in"\nuntil = "a"\nalready_ok = true\n[[goals]]\ntext = "open it"\nuntil = "b"\n'
    )
    task = profile_mod.load_task(tmp_path / "t.toml")
    run = Run(profile_mod.load(tmp_path / "g.toml"), minutes=1, planner=None, out_root=tmp_path / "runs", task=task)
    game = {"a": True, "b": done_before}

    class Page:
        async def evaluate(self, js):
            return game[js[3:-1]]

    run.inspector = Page()
    asyncio.run(run._settle_goal(1, None, None, None))
    assert run.goal.text == "open it"
    game["b"] = True  # the bot does it in the very turn the goal began
    asyncio.run(run._settle_goal(2, None, None, None))
    assert run.verdict == (None if done_before else "pass")


def test_commands_joined_on_one_line_are_all_read():
    from freefall_playtest.runner import parse_reply

    cmds, refused = parse_reply('# why: attack; then wait\nclick 94 52; wait 600; note "UX: a; wait 5"; click 1 2', 1280, 600)
    assert [c.raw for c in cmds] == ["click 94 52", "wait 600", 'note "UX: a; wait 5"', "click 1 2"] and not refused
    # Cut short, the unfinished last one is still not run.
    cmds, refused = parse_reply("click 94 52; click 640 3", 1280, 600, cut=True)
    assert [c.raw for c in cmds] == ["click 94 52"] and len(refused) == 1


@pytest.mark.parametrize("time_up", [False, True])
def test_a_run_that_was_stopped_is_not_the_game_failing(tmp_path, time_up, monkeypatch):
    import asyncio

    from freefall_playtest import replay, runner

    (tmp_path / "g.toml").write_text('[game]\nurl = "http://localhost/"\n[[goals]]\ntext = "play"\n')
    (tmp_path / "t.toml").write_text('[[goals]]\ntext = "x"\nuntil = "1"\n')
    task = profile_mod.load_task(tmp_path / "t.toml")
    # No minutes: the loop is over at once, its time up. Never looped: it was stopped.
    run = runner.Run(profile_mod.load(tmp_path / "g.toml"), minutes=0, planner=None, out_root=tmp_path / "runs", task=task)

    class Page:
        reloads = 0

        def stop(self):
            pass

    run.inspector, run.rec, run.running = Page(), None, []
    monkeypatch.setattr(replay, "write_replay", lambda *a, **k: "")
    monkeypatch.setattr(runner, "upload_if_configured", lambda *a: None)

    async def play():
        if time_up:
            await run.loop()
        await run.close()

    asyncio.run(play())
    assert run.verdict == ("fail" if time_up else "error")


def test_keys_a_phone_does_not_have_are_refused():
    from freefall_playtest.runner import parse_reply

    cmds, refused = parse_reply("press return\npress escape\npress Tab\npress space", 1280, 600)
    assert [c.raw for c in cmds] == ["press return", "press space"]
    assert len(refused) == 2 and all("no such key" in r for r in refused)
