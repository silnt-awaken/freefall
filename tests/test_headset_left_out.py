"""What only the headset can do is done by a `headset` line, never by saying so.

The owner, 28 Dec: Elsa was asked twice to put something on the checklist. Both
times the model wrote a say line ("Sure thing ...") and done, and no headset
line. Nothing on the computer had changed, so the run counted as a question
answered aloud, and the person was told it was done.

The rules: such a done is refused once, and the next turn is told which line is
missing; without it a second time the run ends unverified, never done.
"""

import asyncio

import pytest

from freefall.brain.loop import headset_task
from freefall.brain.prompt import PERSONA_ANSWER, system_prompt

from test_say_once import _live, _told

ASKED = "Elsa, can you add record the demo to my checklist?"
SURE = 'say "Sure thing, adding that now."\ndone "answered"\n'
ADDS = 'headset "checklist_add" "record the demo"\ndone "added"\n'


def _run(script, task=ASKED, **cfg):
    brain, provider, sent = _live(script, **{"headset": True, **cfg})
    return asyncio.run(brain.run(task)), brain, provider, sent


def test_the_owners_sure_thing_is_not_done_until_the_headset_line_ran():
    result, brain, provider, sent = _run([SURE, ADDS])
    assert sent.count("headset") == 1 and result.status == "done" and result.error is None
    assert len(provider.calls) == 2 and brain.said == ["Sure thing, adding that now."]
    assert "no headset line ran, so nothing happened" in _told(provider, 1)


def test_twice_without_the_line_is_never_reported_as_done():
    result, _, provider, sent = _run([SURE, SURE, ADDS])
    assert "headset" not in sent and len(provider.calls) == 2
    assert result.status == "unverified" and "wrote no headset line" in result.error
    assert "returned no verdict" not in result.error  # the host tells this apart


def test_a_done_alone_or_on_the_last_turn_is_no_success_either():
    result, _, provider, _ = _run(['done "added"\n', ADDS])
    assert result.status == "done" and len(provider.calls) == 2
    result, _, provider, _ = _run([SURE], max_turns=1)
    assert result.status == "unverified" and len(provider.calls) == 1


def test_the_line_written_at_once_ends_the_run_in_one_turn():
    result, _, provider, sent = _run([ADDS])
    assert result.status == "done" and sent.count("headset") == 1 and len(provider.calls) == 1


def test_a_headset_action_is_not_looked_for_on_the_computers_screen():
    """step_done sees the computer, never the headset: its "not done" ran the
    same line in every turn, and the checklist got the same thing each time."""
    result, _, provider, sent = _run([ADDS], p=0.0, max_turns=6)
    assert sent.count("headset") == 1 and len(provider.calls) == 1
    assert result.status == "done" and result.verified_p is None
    three = "".join(f'headset "checklist_add" "{x}"\n' for x in ("milk", "eggs", "bread")) + 'done "added"\n'
    result, _, _, sent = _run([three], "add milk, eggs and bread to my checklist", p=0.0)
    assert sent.count("headset") == 3 and result.status == "done"


def test_a_run_that_also_worked_on_the_computer_is_still_checked():
    result, _, _, _ = _run(['click 10 10\nheadset "checklist_add" "milk"\ndone "both"\n'], p=0.1, max_turns=1)
    assert result.status == "unverified" and result.verified_p == 0.1


def test_a_question_back_a_chat_and_a_client_without_a_headset_are_left_alone():
    result, _, provider, _ = _run(['say "What should I put on it?"\ndone "asked"\n'], "add something to my checklist")
    assert result.status == "done" and len(provider.calls) == 1
    result, _, provider, _ = _run(
        ['say "It holds what you want to get done."\ndone "answered"\n'], "what is the checklist for?"
    )
    assert result.status == "done" and len(provider.calls) == 1
    result, _, provider, _ = _run([SURE], headset=False)
    assert result.status == "done" and len(provider.calls) == 1


def test_a_list_worked_on_in_an_app_needs_no_headset_line():
    result, _, _, sent = _run(
        ['click 10 10\ntype "milk"\ndone "added"\n'], "add milk to the list in this window", p=0.9
    )
    assert "headset" not in sent and result.status == "done"


def test_a_wish_said_while_it_works_is_owed_too():
    brain, provider, sent = _live([SURE, ADDS], headset=True)
    brain.task = "what is this?"
    brain.follow("and add milk to my checklist", change=False)
    assert brain._headset_owed and not brain._headset_refused


@pytest.mark.parametrize(
    "task",
    [
        ASKED,
        "add milk to my checklist",
        "Hey Elsa, please put call the dentist on my to-do list.",
        "could you write buy eggs on the check list",
        "I need you to check off the milk on my list",
        "Elsa, show me my checklist",
        "turn on travel mode",
        "bring the dock over here",
        "I asked you to add milk to my checklist and you didn't",
    ],
)
def test_requests_for_the_headset(task):
    assert headset_task(task)


@pytest.mark.parametrize(
    "task",
    [
        "what is a checklist?",
        "Hey Elsa, how does travel mode work?",
        "did you add milk to my checklist?",
        "tell me a joke",
        "open Safari",
        "who are you?",
        "add a row to this table",
    ],
)
def test_questions_and_other_work(task):
    assert not headset_task(task)


def test_the_planner_is_told_that_saying_it_does_nothing():
    p = system_prompt(platform="macos", app_client=True, headset=True, headset_dock=True)
    assert "Only a headset line does any of this" in p
    assert "on the computer or anywhere else" in PERSONA_ANSWER
