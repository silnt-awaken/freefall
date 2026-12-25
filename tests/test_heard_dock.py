"""The dock, a thing in the headset app (Elsewhere), is one the speech model
often writes as another word: "duck", "dog", "doc", "dark". A short spoken
command about the dock gets its word back before anything reads it; the planner
and the sorting of follow-up speech are told about the rest. An animal, a
document and words to be typed stay as they were said."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from test_follow import results, say, session

from freefall import follow
from freefall.audio.utterance import dock_heard
from freefall.brain.prompt import system_prompt
from freefall.commands import HEADSET_ACTIONS, parse_line
from freefall.config import Config
from freefall.server.session import Session

DOCK = [
    ("bring the duck over here", "bring the dock over here"),
    ("Hide the dog.", "Hide the dock."),
    ("where is my doc", "where is my dock"),
    ("Hey Elsa, show the duck.", "Hey Elsa, show the dock."),
    ("Hey, Elsa. Can you hide the doc, please?", "Hey, Elsa. Can you hide the dock, please?"),
    ("Where's the duck?", "Where's the dock?"),
    ("Where did the dog go?", "Where did the dock go?"),
    ("Put the dark away", "Put the dock away"),
    ("Bring the dog to me, Elsa.", "Bring the dock to me, Elsa."),
    ("Move the duck closer", "Move the dock closer"),
    ("hide duck", "hide dock"),
]
AS_SAID = [
    "type my dog is barking",
    "type hide the dog",
    "Type: bring the duck over here",
    "what does a duck eat?",
    "how long does a duck live",
    "where is my dog",
    "hide my dog",
    "where do ducks sleep",
    "show me the dog",
    "show me a picture of a duck",
    "hide the dog in the photo",
    "search for the duck",
    "open the doc",
    "close the doc",
    "bring up the doc",
    "bring the office window here",
    "bring the duck over here and hide the dog",
    "tell Anna to bring the dog home",
    "show the document",
    "dog",
    "the duck",
    "show the dock",
    "",
]


@pytest.mark.parametrize("heard, meant", DOCK)
def test_a_short_command_about_the_dock_gets_its_word_back(heard, meant):
    assert dock_heard(heard) == meant


@pytest.mark.parametrize("words", AS_SAID)
def test_an_animal_a_document_and_words_to_type_stay_as_said(words):
    assert dock_heard(words) == words


def tasks_of(*words, typed=False, asked=False, **extra):
    """What the task is for `words` spoken (or typed) to a session of the headset's host."""

    async def go():
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.owner = True
        s.emit = AsyncMock()
        started = []
        s.start = AsyncMock(side_effect=lambda text, user=False: started.append(text))
        await s.create({"modes": ["dry-run"], **extra})
        if asked:
            s.follow_after = (s.clock.now(), "write to Anna", "What shall I write?", ["What shall I write?"])
            s.question_open = True
        for text in words:
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": text, "spoken": not typed}}))
        s.tasks.close()
        return started

    return asyncio.run(go())


def test_the_task_of_a_spoken_request_says_dock_only_for_a_headset():
    assert tasks_of("bring the duck over here", "type my dog is barking", headset_actions=True) == [
        "bring the dock over here",
        "type my dog is barking",
    ]
    # No headset: nothing is known of a dock.
    assert tasks_of("hide the dog") == ["hide the dog"]
    # Typed words are never a slip of the speech model.
    assert tasks_of("hide the dog", typed=True, headset_actions=True) == ["hide the dog"]
    # The answer to a question of hers may be the very words to write.
    assert tasks_of("bring the duck over here", asked=True, headset_actions=True) == ["bring the duck over here"]


def test_a_follow_up_is_sorted_as_heard_and_starts_as_meant():
    s = session("new", "ignore")
    started = []

    async def go():
        persona = {"name": "Elsa", "about": "A companion."}
        await s.create({"modes": ["dry-run"], "headset_actions": True, "persona": persona})
        s.start = AsyncMock(side_effect=lambda text, user=False: started.append(text))
        await say(s, "hide the dog", "f_1")
        await say(s, "bring the dog here", "f_2")

    asyncio.run(go())
    assert started == ["hide the dock"]
    assert [(r["took"], r["text"]) for r in results(s)] == [("new", "hide the dock"), ("ignore", "bring the dog here")]
    # The sorter judges the words as they were heard, and knows what they may be.
    system, user = (m.content for m in s.sorter.calls[0]["messages"])
    assert "hide the dog" in user and "the dock" in system and '"duck", "dog", "doc", "dark" or "talk"' in system


def test_the_sorter_hears_of_the_dock_only_with_a_headset():
    for working in (True, False):
        assert "dock" not in follow.prompt(follow.Scene(working))
        told = follow.prompt(follow.Scene(working, name="Elsa", headset=True))
        assert "Travel Mode" in told and "real dog or duck" in told


def test_the_planner_is_told_of_the_dock_only_by_a_host_that_takes_its_actions():
    p = system_prompt(platform="windows", app_client=True, headset=True, headset_dock=True)
    assert "dock_show" in p and "dock_hide" in p
    assert '"duck", "dog", "doc", "dark" or "talk"' in p
    for word in ("Elsewhere", "Remote mode", "Travel Mode", "checklist", "marker", "magnifying glass"):
        assert word in p, word
    assert "exactly as heard" in p and "real dog or duck" in p
    # An older host refuses the two actions: its model never hears of them.
    for older in ({"headset": True}, {"headset_dock": True}, {"headset": True, "headset_dock": True, "guide": True}):
        assert "dock_" not in system_prompt(platform="windows", app_client=True, **older)


def test_the_two_actions_are_lines_the_headset_takes():
    assert {"dock_show", "dock_hide"} <= set(HEADSET_ACTIONS)
    assert parse_line('headset "dock_show"').args == {"action": "dock_show", "what": None}


def test_what_the_host_says_reaches_the_text_the_model_gets():
    async def dock(**extra):
        s = Session(Config(provider="fake:scripted", decider="local", grounder=""))
        s.local = False
        s.emit = AsyncMock()
        try:
            await s.create({"modes": ["dry-run"], **extra})
            return s.brain(planning=True).cfg.headset_dock
        finally:
            s.tasks.close()

    assert asyncio.run(dock(headset_actions=True, headset_dock=True)) is True
    assert asyncio.run(dock(headset_actions=True)) is False
    assert asyncio.run(dock(headset_dock=True)) is False

    # The run hands it to the prompt: read off the messages of a real turn.
    from test_brain import make

    brain, provider, *_ = make('headset "dock_show"\ndone "ok"\n')
    brain.cfg.app_client = brain.cfg.headset = brain.cfg.headset_dock = True
    asyncio.run(brain.run("bring the duck over here please"))
    sent = str(provider.calls[0]["messages"][0].content)
    assert 'dock_show ("bring the dock over here"' in sent and "speech-to-text" in sent
