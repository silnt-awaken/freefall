"""`open "<address>" in "<App>"`: the app the user named, never the default one
(an Elsewhere host says it runs the form with session.create `open_in`)."""

from __future__ import annotations

import asyncio

import pytest

from freefall.brain.loop import same_app
from freefall.brain.prompt import system_prompt
from freefall.commands import HEADSET_ACTIONS, Command, Rejected, parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import Session
from brain_host import as_brain_host
from test_brain import make


def test_open_in_parses_with_the_app_and_keeps_the_raw_line():
    cmd = parse_line('open "netflix.com" in "Google Chrome"')
    assert isinstance(cmd, Command)
    assert cmd.verb == "open"
    assert cmd.args == {"text": "netflix.com", "app": "Google Chrome"}
    # The client gets the line as written: it resolves the app itself.
    assert cmd.raw == 'open "netflix.com" in "Google Chrome"'
    assert parse_line("open 'https://a.b/c' WITH 'Edge'").args == {"text": "https://a.b/c", "app": "Edge"}
    # A plain open is unchanged.
    assert parse_line('open "Safari"').args == {"text": "Safari"}


def test_open_in_refuses_what_cannot_be_an_app_or_a_link():
    for line in (
        'open "netflix.com" in ""',
        'open "netflix.com" in "C:\\\\x\\\\chrome.exe"',
        'open "netflix.com" in "/Applications/Safari.app"',
        'open "javascript:alert(1)" in "Chrome"',
        f'open "netflix.com" in "{"a" * 65}"',
    ):
        assert isinstance(parse_line(line), Rejected), line


def test_the_prompt_teaches_open_in_only_to_a_client_that_runs_it():
    win = system_prompt(platform="windows", app_client=True, open_in=True)
    assert 'open "netflix.com" in "Chrome"' in win
    assert "never the default browser" in win
    assert "This is the user's Windows PC" in win
    # Windows clients get the plain open lines with it (an Elsewhere host runs them).
    assert 'open "Name"               (open an app or folder, or switch to an app)' in win
    mac = system_prompt(platform="macos", app_client=True, open_in=True)
    assert "This is the user's Mac" in mac and mac.count('open "Name"') >= 1
    # Without the client's word, nothing changes.
    assert system_prompt(platform="windows", app_client=True) == system_prompt(platform="windows", app_client=True, open_in=False)
    assert "in \"Chrome\"" not in system_prompt(platform="windows", app_client=True)
    # Guide mode never acts.
    assert 'in "Chrome"' not in system_prompt(platform="windows", app_client=True, open_in=True, guide=True)


def test_the_prompt_says_what_a_name_is_and_that_what_shows_is_not_opened_again():
    # "Go to YouTube account" opened an app of that name, and "scroll down"
    # with Netflix in front opened Netflix again (2026-12-24).
    for platform in ("windows", "macos", "linux"):
        p = system_prompt(platform=platform, app_client=True, open_in=True)
        assert "A Name is an installed app or a folder, nothing else" in p
        assert 'A website is opened by its address (open "https://youtube.com")' in p
        assert "An account, tab, button or link on the page in front is clicked, never opened" in p
        assert "act on the window in front: never open an app or a site that is already in front" in p
        # In a headset several windows show at once: showing is not being in front.
        assert 'An app that is open but behind is brought forward with open "Name"' in p and "already showing" not in p
        # A failed open may only have been slow (the host answers one error for every reason).
        assert "app is not on this computer" not in p
    # A phone opens apps by its own list (phone_section), and never by a web address.
    phone = system_prompt(platform="linux", app_client=True, open_in=True, phone_apps=("X",))
    assert "is clicked, never opened" in phone and "that is already in front" in phone
    assert "youtube.com" not in phone
    # Only a client that runs these lines, and never in Guide mode.
    for other in (dict(app_client=True), dict(app_client=True, open_in=True, guide=True)):
        assert "never opened" not in system_prompt(platform="windows", **other)


def test_after_open_in_the_named_app_is_the_one_that_must_be_in_front(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    script = 'open "{what}" in "{app}"\ndone "opened"\n'
    for what, app, front, right in (
        ("netflix.com", "Chrome", "chrome", True),  # a correct done was refused: "netflix.com is not in front"
        # The names people use for a browser; Windows reports its program.
        *(("netflix.com", app, "chrome", True) for app in ("Google", "google chrome")),
        *(("netflix.com", app, "msedge", True) for app in ("Edge", "MS Edge", "Edge browser")),
        *(("netflix.com", app, "firefox", True) for app in ("Firefox", "Mozilla", "Mozilla Firefox")),
        *(("netflix.com", app, "brave", True) for app in ("Brave", "Brave browser")),
        # Another browser, or a folder window, never stands for the one named.
        ("netflix.com", "Chrome", "msedge", False),
        ("Downloads", "Chrome", "explorer", False),
        ("netflix.com", "Google Chrome", "chrome", True),
        ("https://netflix.com", "Microsoft Edge", "msedge", True),  # Windows names the program
        ("Downloads", "File Explorer", "explorer", True),
        ("netflix.com", "Chrome", "Spotify", False),
        ("https://netflix.com", "Chrome", "Spotify", False),
    ):
        brain, *_ = make(script.format(what=what, app=app), dry_run=False, verify_done=False, platform="windows")
        brain.frontmost_app = lambda front=front: front
        asyncio.run(brain.run("open Netflix"))
        why = brain._app_check()
        assert (why is None) is right, (what, app, front, why)
        assert right or why.startswith('"Chrome" is not in front')


@pytest.mark.parametrize(
    "platform, what, front, right",
    [
        # Windows: these programs show other apps' windows and folders, so they say nothing about what was opened.
        ("windows", "Downloads", "explorer", True),
        ("windows", "Netflix", "msedge", True),
        ("windows", "YouTube Music", "chrome", True),
        ("windows", "Calculator", "ApplicationFrameHost", True),
        # But a browser asked for by name is that browser, and any other program is what it is.
        ("windows", "Google Chrome", "msedge", False),
        ("windows", "Opera", "explorer", False),
        ("windows", "Netflix", "Spotify", False),
        # A Mac and a phone report the app itself.
        ("macos", "Netflix", "Google Chrome", False),
        ("linux", "Netflix", "Chrome", False),
        ("macos", "MS Edge", "Microsoft Edge", True),
    ],
)
def test_a_program_that_shows_other_apps_is_no_proof_against_one(monkeypatch, platform, what, front, right):
    as_brain_host(monkeypatch, platform)
    brain, *_ = make(f'open "{what}"\ndone "opened"\n', dry_run=False, verify_done=False, platform=platform)
    brain.frontmost_app = lambda: front
    asyncio.run(brain.run("open it"))
    assert (brain._app_check() is None) is right


def test_on_a_phone_google_is_an_app_of_its_own():
    assert same_app("Google", "Chrome") and not same_app("Google", "Chrome", phone=True)


@pytest.mark.parametrize("platform", ["windows", "macos"])
def test_a_done_with_another_app_in_front_never_asks_for_a_second_open(monkeypatch, platform):
    as_brain_host(monkeypatch, platform)
    # Told only "check the screen and continue", a model opened Netflix again
    # and again. On Windows the program's name is a weak witness: one doubt for
    # each opened thing, then the picture decides. Elsewhere the report stands.
    decider = FakeDecider({"risk": 0, "step_done": 0.95})
    brain, provider, *_ = make(
        ['open "Netflix"\ndone "Netflix is open"\n', 'done "Netflix is open"\n'],
        decider=decider,
        dry_run=False,
        platform=platform,
        max_turns=2,
        app_response_timeout_s=0.05,
        early_done_threshold=None,
    )
    brain.frontmost_app = lambda: "Spotify"
    result = asyncio.run(brain.run("open Netflix"))
    told = provider.calls[1]["messages"][1].content
    assert '"Netflix" is not in front' in told
    assert "If what was asked is showing, go on or write done" in told and "Do not open it again" in told
    # Nothing beside it that sends the model back to the same line.
    assert "Verifier thinks" not in told and "did not take effect" not in told
    assert result.status == ("done" if platform == "windows" else "unverified")


def test_an_address_without_a_scheme_is_no_apps_name():
    for what, name in (("netflix.com", None), ("github.com/trending", None), ("Notes", "Notes"), ("Notes.app", "Notes.app")):
        brain, *_ = make(f'open "{what}"\ndone "opened"\n', dry_run=False, verify_done=False)
        brain.frontmost_app = lambda: "Notes"
        asyncio.run(brain.run("open it"))
        assert brain._opened == name


def test_session_create_reads_open_in():
    async def create(**extra):
        s = Session(Config(provider="fake", decider="fake"))
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], **extra})
            return s.open_in
        finally:
            s.tasks.close()

    assert asyncio.run(create(open_in=True)) is True
    assert asyncio.run(create()) is False
    assert asyncio.run(create(open_in="yes")) is False


def test_headset_lines_parse_and_are_taught_only_to_a_client_that_takes_them():
    cmd = parse_line('headset "lock"')
    assert isinstance(cmd, Command) and cmd.args == {"action": "lock", "what": None}
    assert parse_line('headset "bring_window" "office"').args == {"action": "bring_window", "what": "office"}
    assert parse_line('headset "read_notices" "Anna"').args == {"action": "read_notices", "what": "Anna"}
    assert parse_line("headset 'RECENTER'").args["action"] == "recenter"
    for line in ('headset "lock_the_pc"', "headset", 'headset "lock" "a\\nb"', f'headset "lock" "{"x" * 201}"'):
        assert isinstance(parse_line(line), Rejected), line
    # The checklist: a thing to do is longer than a window's name.
    long = "x" * 200
    assert parse_line(f'headset "checklist_add" "{long}"').args == {"action": "checklist_add", "what": long}
    assert parse_line('headset "checklist_change" "milk -> oat milk"').args["what"] == "milk -> oat milk"
    p = system_prompt(platform="windows", app_client=True, headset=True)
    for action in HEADSET_ACTIONS:
        assert action in p, action
    assert 'headset "action" "what"' in p
    assert "never lock its screen (never win+l" in p
    assert "headset" not in system_prompt(platform="windows", app_client=True)
    assert "headset \"action\"" not in system_prompt(platform="windows", app_client=True, headset=True, guide=True)


def test_the_hand_off_replaces_the_advice_to_focus_the_other_computer():
    # The two rules never stand side by side, or the model may take the old one.
    old = system_prompt(platform="windows", app_client=True, open_in=True, headset=True)
    assert "they can focus the other computer and ask again" in old
    p = system_prompt(platform="windows", app_client=True, open_in=True, headset=True, room=True, hand=True)
    assert "they can focus the other computer and ask again" not in p
    assert "hand it over (see below)" in p and 'hand "Computer name" "the request"' in p


def test_a_phone_is_never_called_a_linux_computer():
    # "open X on my phone", said to the phone, is for the phone.
    for extra in ({}, {"headset": True, "room": True, "hand": True}):
        p = system_prompt(platform="linux", app_client=True, open_in=True, phone_apps=("X",), **extra)
        assert "This is the user's Android phone" in p and "Linux computer" not in p
    assert "This is the user's Linux computer" in system_prompt(platform="linux", app_client=True, open_in=True)


def test_session_create_reads_headset_actions():
    async def create(**extra):
        s = Session(Config(provider="fake", decider="fake"))
        try:
            await s.create({"mode": "dry-run", "modes": ["dry-run"], **extra})
            return s.headset
        finally:
            s.tasks.close()

    assert asyncio.run(create(headset_actions=True)) is True
    assert asyncio.run(create()) is False
