"""Starting a thing on the headset's checklist and putting it off: its buttons
Start and Later, as `headset "checklist_start"` and `headset "checklist_later"`.

The owner's day on the checklist (28 Dec): "start the login page", "the dentist
can wait". A host that takes the two actions says `headset_start`. An older one
refuses the lines, so its model never hears of them; it is told to say that it
cannot, and is not made to write another headset line instead.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall import instant
from freefall.brain.loop import headset_task
from freefall.brain.prompt import system_prompt
from freefall.commands import HEADSET_ACTIONS, parse_line
from freefall.config import Config
from freefall.server.session import Session

from test_say_once import _live, _told

WORDS = ["start the login page", "I'm on the dentist now", "put the dentist off", "the login page can wait"]
STARTS = 'headset "checklist_start" "login page"\ndone "started"\n'
CANNOT = 'say "I can\'t start things on your checklist yet."\ndone "said so"\n'
ADDS = 'headset "checklist_add" "login page"\ndone "added"\n'


def _prompt(**extra):
    return system_prompt(platform="windows", app_client=True, headset=True, headset_dock=True, **extra)


def test_the_two_actions_are_lines_the_headset_takes():
    assert {"checklist_start", "checklist_later"} <= set(HEADSET_ACTIONS)
    started = parse_line('headset "checklist_start" "login page"')
    assert started.args == {"action": "checklist_start", "what": "login page"}
    assert parse_line('headset "checklist_later" "2"').args == {"action": "checklist_later", "what": "2"}


def test_the_planner_is_told_of_them_only_by_a_host_that_takes_them():
    p = _prompt(headset_start=True)
    for words in WORDS:
        assert f'"{words}"' in p, words
    assert 'headset "checklist_start" "login page"' in p and 'headset "checklist_later" "dentist"' in p
    assert "You cannot start" not in p
    older = _prompt()
    assert "checklist_start" not in older and "checklist_later" not in older
    assert "cannot start a thing on the checklist or put it off" in older
    for none in ({"headset_start": True}, {"headset": True, "headset_start": True, "guide": True}):
        assert "checklist" not in system_prompt(platform="windows", app_client=True, **none)


def test_what_the_host_says_reaches_the_text_the_model_gets():
    async def told(**extra):
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.local = False
        s.emit = AsyncMock()
        try:
            await s.create({"modes": ["dry-run"], **extra})
            return s.brain(planning=True).cfg.headset_start
        finally:
            s.tasks.close()

    assert asyncio.run(told(headset_actions=True, headset_start=True)) is True
    assert asyncio.run(told(headset_actions=True)) is False
    assert asyncio.run(told(headset_start=True)) is False

    brain, provider, sent = _live([STARTS], headset=True, headset_start=True, app_client=True)
    result = asyncio.run(brain.run("start the login page"))
    assert result.status == "done" and sent.count("headset") == 1 and len(provider.calls) == 1
    assert "checklist_start" in _told(provider, 0)


def test_said_and_not_done_is_refused_once_as_for_any_other_action():
    brain, provider, sent = _live([CANNOT, STARTS], headset=True, headset_start=True)
    result = asyncio.run(brain.run("start the login page on my checklist"))
    assert result.status == "done" and sent.count("headset") == 1 and len(provider.calls) == 2


@pytest.mark.parametrize("task", ["start the login page on my checklist", "put the dentist off on my to-do list"])
def test_an_older_host_is_never_given_another_action_instead(task):
    """Its planner says that it cannot; asked for "that headset line" after
    that, it would add or check off the thing."""
    brain, provider, sent = _live([CANNOT, ADDS], headset=True)
    result = asyncio.run(brain.run(task))
    assert "headset" not in sent and len(provider.calls) == 1
    assert result.status == "done" and result.summary == "I can't start things on your checklist yet."
    # What it does take is still owed.
    brain, provider, sent = _live([CANNOT, ADDS], headset=True)
    asyncio.run(brain.run("add the login page to my checklist"))
    assert sent.count("headset") == 1


@pytest.mark.parametrize(
    "task",
    [
        "the dentist on my list can wait",
        "begin the login page on my checklist",
        "postpone the dentist on my to-do list",
    ],
)
def test_putting_off_is_a_request_for_the_headset(task):
    assert headset_task(task)


def test_no_quick_command_takes_the_words():
    for words in WORDS:
        assert instant.match(words) is None, words
