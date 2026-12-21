"""The hand-off: a request meant for another computer of the room note goes
there instead of being refused. The planner answers `hand "Computer"
"request"`, a computer.commands line the app carries to that computer, and
the run ends like done, unchecked. Offered only to an app that said `hand` in
session.create, only with a room note, and never for a request that was
itself handed over (no ping-pong). The run log keeps sizes only: the line
names a computer and carries the user's request."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from brain_host import as_brain_host

from freefall.brain.prompt import HAND_PROMPT, system_prompt
from freefall.commands import MAX_HAND_NAME_CHARS, MAX_HAND_TEXT_CHARS, Command, Rejected, parse_line
from freefall.config import Config
from freefall.server.session import Session

ELSA = ("Elsa", "The user's companion in the Elsewhere headset app.")
NOTE = 'This request goes to "PC".\nComputer "PC" (Windows): connected, voice on.\nComputer "Mac" (macOS): connected, voice on.'


def test_a_hand_line_parses_into_a_name_and_a_request_on_one_canonical_line():
    cmd = parse_line('hand "Mac"   "open the \\"Plan\\" in Pages"')
    assert isinstance(cmd, Command) and cmd.verb == "hand"
    assert cmd.args == {"to": "Mac", "text": 'open the "Plan" in Pages'}
    assert cmd.raw == 'hand "Mac" "open the \\"Plan\\" in Pages"'
    # Smart quotes and a bullet are what models write; spaces in the name collapse.
    cmd = parse_line("- hand “Office   PC” “mute the call”")
    assert cmd.args == {"to": "Office PC", "text": "mute the call"} and cmd.raw == 'hand "Office PC" "mute the call"'


def test_a_bad_hand_line_is_rejected_and_prose_is_prose():
    for bad in (
        'hand "Mac"',
        "hand Mac open it",
        'hand "" "open it"',
        'hand "Mac" ""',
        'hand "Mac" "open it" "again"',
        'hand "Mac" "open',
        f'hand "{"m" * (MAX_HAND_NAME_CHARS + 1)}" "open it"',
        f'hand "Mac" "{"x" * (MAX_HAND_TEXT_CHARS + 1)}"',
        'hand "Mac" "two\\nlines"',
    ):
        assert isinstance(parse_line(bad), Rejected), bad
    assert parse_line(f'hand "{"m" * MAX_HAND_NAME_CHARS}" "{"x" * MAX_HAND_TEXT_CHARS}"').verb == "hand"
    assert parse_line("Hand the file to the Mac when it is ready.") is None


def test_the_prompt_offers_hand_only_when_asked_and_without_it_nothing_changes():
    plain = system_prompt(persona=ELSA, room=True, platform="windows")
    assert HAND_PROMPT not in plain
    offered = system_prompt(persona=ELSA, room=True, platform="windows", hand=True)
    assert offered == plain + HAND_PROMPT
    assert 'hand "Computer name" "the request"' in HAND_PROMPT
    assert "Never the computer this request goes to" in HAND_PROMPT
    assert "write nothing after it" in HAND_PROMPT
    # Guide never acts and never hands over.
    assert HAND_PROMPT not in system_prompt(guide=True, hand=True)


def _session(hand=True, owner=True):
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    s.owner = owner
    s.local = False  # an app's session (a CLI session runs its lines itself and never hands over)
    s.emit = AsyncMock()
    data = {"modes": ["dry-run"], "persona": {"name": "Elsa", "about": "A companion."}}
    if hand is not None:
        data["hand"] = hand
    asyncio.run(s.create(data))
    return s


def _receive(s, kind, data):
    asyncio.run(s.receive(json.dumps({"type": kind, "data": data})))


def test_the_brain_says_it_offers_hand_and_keeps_it_only_from_the_app_that_started_it():
    s = _session()
    created = next(c for c in s.emit.call_args_list if c.args[0] == "session.created")
    assert created.kwargs["hand"] is True
    assert s.hand is True
    assert _session(owner=False).hand is False
    assert _session(hand=None).hand is False
    with pytest.raises(ValueError):
        _session(hand="yes")


def test_hand_is_offered_with_a_note_and_never_for_a_handed_request():
    s = _session()
    assert s.brain(planning=True).cfg.hand is False  # no room note yet
    _receive(s, "room.set", {"text": NOTE})
    assert s.brain(planning=True).cfg.hand is True
    assert s.brain().cfg.hand is False  # direct commands never hand over
    s.start = AsyncMock()
    _receive(s, "input.text.append", {"text": "open the plan", "handed": True})
    assert s.handed is True
    assert s.brain(planning=True).cfg.hand is False  # a handed request is never handed on
    _receive(s, "input.text.append", {"text": "open the plan"})
    assert s.handed is False and s.brain(planning=True).cfg.hand is True
    for bad in ("yes", 1, None):
        with pytest.raises(ValueError):
            _receive(s, "input.text.append", {"text": "x", "handed": bad})
    with pytest.raises(ValueError):
        _receive(s, "input.text.append", {"text": "x", "handed": True, "replay": True})
    # Without the app's `hand` it is never offered.
    s = _session(hand=False)
    _receive(s, "room.set", {"text": NOTE})
    assert s.brain(planning=True).cfg.hand is False


def test_a_phone_takes_a_handed_request_with_its_apps_and_both_reach_the_prompt(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    # The owner's case: the Android phone's host (phone_apps) is the computer a
    # request was handed to. Its apps and the hand-off live side by side.
    s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
    s.owner = True
    s.local = False
    s.emit = AsyncMock()
    asyncio.run(s.create({"modes": ["dry-run"], "platform": "linux", "phone_apps": ["Maps", "Chrome"], "hand": True}))
    assert s.phone_apps == ("Maps", "Chrome") and s.hand is True
    _receive(s, "room.set", {"text": NOTE})
    cfg = s.brain(planning=True).cfg
    assert cfg.phone_apps == ("Maps", "Chrome") and cfg.hand is True
    assert HAND_PROMPT in system_prompt(platform="linux", hand=True, phone_apps=cfg.phone_apps)
    s.start = AsyncMock()
    _receive(s, "input.text.append", {"text": "open Maps", "handed": True})
    cfg = s.brain(planning=True).cfg
    assert cfg.phone_apps == ("Maps", "Chrome") and cfg.hand is False  # never handed on


def _run(script, **cfg):
    from test_brain import make

    brain, provider, backend, _ = make(script, **cfg)
    logged, printed = [], []
    log = brain._log
    brain._log = lambda kind, log=log, **kw: (logged.append((kind, kw)), log(kind, **kw))
    brain.print = printed.append
    result = asyncio.run(brain.run("open the secret plan on the Mac"))
    return result, provider, logged, printed


def test_a_hand_line_ends_the_run_like_done_with_no_check_and_nothing_after_it_runs():
    result, provider, logged, printed = _run(
        'say "Asking the Mac."\nhand "Mac" "open the Secret Plan"\nclick 10 10\ndone "ok"\n', hand=True
    )
    assert result.status == "done" and result.summary == "handed to another computer"
    assert result.turns == 1 and len(provider.calls) == 1
    assert [t.command for t in result.timings][:2] == ['say "Asking the Mac."', "hand line, 33 chars"]
    assert len(result.timings) == 2  # the click and the done after it never ran
    assert ("handed", {"turn": 1, "to_chars": 3, "text_chars": 20}) in logged
    assert not any(kind == "step_done" for kind, _ in logged)
    # Sizes only, in the log and on the console.
    assert not any("Secret" in str(kw) for _, kw in logged)
    assert not any("Secret" in p for p in printed), [p for p in printed if "Secret" in p]


def test_a_hand_line_not_offered_is_refused_with_feedback_and_the_run_goes_on():
    result, provider, logged, printed = _run(['hand "Mac" "open the Secret Plan"\n', 'say "I cannot."\ndone "no"\n'])
    assert result.status == "done" and result.summary != "handed to another computer"
    assert len(provider.calls) == 2
    told = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "Your hand line was not used: no other computer can take this request" in told
    refused = [kw for kind, kw in logged if kind == "hand_refused"]
    assert refused == [{"to_chars": 3, "text_chars": 20, "reason": "no other computer can take this request"}]
    assert not any("Secret" in p for p in printed)


def test_only_one_hand_line_goes_out_in_a_run():
    result, provider, logged, _ = _run('hand "Mac" "one"\nhand "PC" "two"\n', hand=True)
    assert result.status == "done" and result.summary == "handed to another computer"
    # The second line came after the first: ignored like lines after done.
    assert [kw.get("verb") for kind, kw in logged if kind == "after_done"] == ["hand"]
