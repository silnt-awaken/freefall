"""Within one request the person hears a thing once, and a check that cannot
see an action's effect does not make the brain do the action over and over.

The owner's first try (20 Dec): "refresh my X feed". The model pressed F5,
said "I refreshed your X home feed" and wrote done; a refreshed feed looks
like the old one, so step_done said "not done", the loop said "continue",
and the model pressed F5 and said its report again, eight turns in a row.

The rules: a report said in the turn of a refused done ends the run; a
refused done without one tells the next turn what already ran (nothing is
skipped for it); the same lines written again around a second refused done
end the run. Ordinary repeats (a wizard's Next, Tab in a form) still run.
"""

import asyncio

from freefall.decide.fake import FakeDecider

from freefall.types import Frame

from test_brain import DISPLAY, _screen_moves_after_each_action, make

REPORT = 'press f5\nsay "I refreshed your X home feed."\ndone "refreshed the feed"\n'


class StepDone(FakeDecider):
    """step_done answers in order (the last one repeats); risk is 0."""

    def __init__(self, *ps: float):
        super().__init__({"risk": 0})
        self.ps = list(ps)

    async def decide(self, questions, **kwargs):
        if questions and questions[0].name == "step_done":
            self.answers["step_done"] = self.ps.pop(0) if len(self.ps) > 1 else self.ps[0]
        return await super().decide(questions, **kwargs)


def _live(script, p=0.1, decider=None, **cfg):
    brain, provider, backend, _ = make(
        script,
        decider=decider or FakeDecider({"risk": 0, "step_done": p}),
        dry_run=False,
        **{"app_response_timeout_s": 0.01, "max_turns": 10, "early_done_threshold": None, **cfg},
    )
    _screen_moves_after_each_action(brain)  # every action redraws the screen
    sent: list[str] = []
    run = brain.executor.execute

    async def execute(cmd, frame):
        sent.append(cmd.raw.split()[0] if cmd.verb != "press" else cmd.raw)
        return await run(cmd, frame)

    brain.executor.execute = execute
    return brain, provider, sent


def _told(provider, call: int) -> str:
    return "\n".join(str(m.content) for m in provider.calls[call]["messages"])


def test_the_owners_refresh_presses_once_says_once_and_ends():
    brain, provider, sent = _live(REPORT)
    result = asyncio.run(brain.run("refresh my X feed"))
    assert len(provider.calls) == 1 and result.turns == 1
    assert sent.count("press f5") == 1 and sent.count("say") == 1
    assert brain.said == ["I refreshed your X home feed."]
    assert result.status == "unverified" and result.verified_p == 0.1
    assert result.summary == "refreshed the feed"
    assert "returned no verdict" not in result.error  # the host tells this apart


def test_a_report_ends_the_run_when_the_screen_did_not_move():
    # The settle check ("your last action changed nothing on screen") is the
    # other way a done is refused; a reported done ends there too.
    brain, provider, backend, _ = make(
        'click 10 10\nsay "I opened it."\ndone "opened"\n',
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        dry_run=False,
        app_response_timeout_s=0.01,
        max_turns=10,
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("open it"))
    assert len(provider.calls) == 1 and result.status == "unverified"
    assert sum(e.kind == "mouse_down" for e in backend.posted) == 1
    assert brain.said == ["I opened it."]


def test_a_report_the_check_confirms_is_done():
    brain, provider, sent = _live(REPORT, p=0.9)
    result = asyncio.run(brain.run("refresh my X feed"))
    assert result.status == "done" and len(provider.calls) == 1 and sent.count("say") == 1


def test_a_wizard_clicks_next_again_after_a_refused_done_and_finishes():
    # Page 1: Next, and a done too early. Page 2: the same Next runs again.
    # Then Finish, and the check agrees.
    brain, provider, sent = _live(
        ['click 10 10\ndone "set up"\n', "click 10 10\n", 'click 20 20\ndone "set up"\n'],
        decider=StepDone(0.1, 0.9),
    )
    result = asyncio.run(brain.run("finish the setup wizard"))
    assert sent.count("click") == 3
    assert result.status == "done" and len(provider.calls) == 3
    told = _told(provider, 1)
    assert "already ran" in told and "click 10 10" in told


def test_a_form_can_press_tab_and_type_the_same_text_again_after_a_refused_done():
    brain, provider, sent = _live(
        ['press tab\ntype "Secret Plan"\ndone "filled"\n', 'press tab\ntype "Secret Plan"\npress return\ndone "sent"\n'],
        decider=StepDone(0.1, 0.9),
    )
    result = asyncio.run(brain.run("fill both fields and send"))
    assert sent.count("press tab") == 2 and sent.count("type") == 2 and sent.count("press return") == 1
    assert result.status == "done" and len(provider.calls) == 2
    # What already ran is told with typed text as its size only.
    told = [f for f in _told(provider, 1).splitlines() if "already ran" in f]
    assert told and "Secret Plan" not in told[0] and "type [11 chars]" in told[0]


def test_the_same_lines_around_a_second_refused_done_end_the_run():
    # No report: the next turn may run the lines again once; written again
    # with a second refused done, the run ends (an identical step runs at
    # most twice around refused checks).
    brain, provider, sent = _live('press f5\ndone "refreshed the feed"\n')
    result = asyncio.run(brain.run("refresh my X feed"))
    assert sent.count("press f5") == 2 and len(provider.calls) == 2
    assert result.status == "unverified" and "same actions" in result.error


def test_a_model_doing_new_things_keeps_going():
    brain, provider, sent = _live(
        ['click 10 10\ndone "opened"\n', 'click 30 30\ndone "opened"\n', 'click 50 50\ndone "opened"\n'],
        max_turns=3,
    )
    result = asyncio.run(brain.run("open it"))
    assert sent.count("click") == 3 and len(provider.calls) == 3
    assert result.status == "unverified" and "no turns left" in result.error


def test_a_progress_note_in_an_earlier_turn_is_not_the_report():
    # "Searching now" with the action, then a bare done the check refuses:
    # that done was not reported, so the run goes on.
    brain, provider, sent = _live(['press f5\nsay "Searching now"\n', 'done "ok"\n', 'click 10 10\ndone "ok"\n'])
    result = asyncio.run(brain.run("search"))
    assert len(provider.calls) >= 3


def test_the_same_words_are_said_once_per_request():
    # Case, spacing and punctuation aside, a sentence already said in this
    # request is not sent again; the model is told it was not.
    brain, provider, sent = _live(
        ['say "Refreshing your feed."\npress f5\n', 'say "refreshing your  feed"\nwait 100\n', 'done "ok"\n'],
        p=0.9,
    )
    result = asyncio.run(brain.run("refresh my X feed"))
    assert result.status == "done"
    assert sent.count("say") == 1 and brain.said == ["Refreshing your feed."]
    assert "already said" in _told(provider, 2)


def test_an_answer_with_no_action_is_still_said_once():
    brain, provider, sent = _live('say "I am Elsa."\ndone "answered"\n')
    result = asyncio.run(brain.run("who are you?"))
    assert result.status == "done" and sent.count("say") == 1 and len(provider.calls) == 1


def test_the_skipped_say_is_logged_by_size_only():
    lines: list[str] = []
    brain, provider, sent = _live(['say "Secret words here."\npress f5\n', 'say "secret words here"\ndone "ok"\n'], p=0.9)
    brain.print = lines.append
    asyncio.run(brain.run("t"))
    # The planner trace ("cmd 1.1 ...") is the CLI's own; what this change prints is sizes only.
    assert lines and not [line for line in lines if "ecret" in line and not line.startswith("cmd ")]


# The owner's phone (22 Dec): "open X on my phone". X opened, the model said
# so and wrote done, and the one look the check took was the first frame of
# the opening animation: "Sorry, that didn't work" over an open X.
OPENED = 'open "X"\nsay "Opening X on your phone."\ndone "X is open"\n'


def _after_the_first_look(brain, later):
    """`later()` happens a moment after the first check of a done."""
    look, looks = brain._verify_done, []

    async def verify(summary, *a):
        p = await look(summary, *a)
        if not looks:
            asyncio.get_running_loop().call_later(0.05, later)
        looks.append(p)
        return p

    brain._verify_done = verify
    return looks


def _new_picture(brain):
    brain.ring.push(Frame(b"\xff\xd8the app", 1280, 831, brain.clock.now(), display=DISPLAY))


def test_an_app_still_opening_at_the_first_look_is_done_once_its_picture_comes():
    brain, provider, sent = _live(OPENED, decider=StepDone(0.0, 0.9), app_response_timeout_s=0.2)
    looks = _after_the_first_look(brain, lambda: _new_picture(brain))
    result = asyncio.run(brain.run("open X"))
    assert result.status == "done" and looks == [0.0, 0.9]
    assert len(provider.calls) == 1 and sent.count("open") == 1 and sent.count("say") == 1


def test_an_app_reported_in_front_a_moment_late_is_done():
    # The client's report of the app in front comes after the first frame,
    # and no new picture comes with it.
    brain, provider, sent = _live(OPENED, p=0.9, app_response_timeout_s=0.2)
    front = ["Elsewhere"]
    brain.frontmost_app = lambda: front[0]
    looks = _after_the_first_look(brain, lambda: front.__setitem__(0, "X"))
    result = asyncio.run(brain.run("open X"))
    assert result.status == "done" and looks == [0.0, 0.9] and len(provider.calls) == 1 and sent.count("open") == 1


def test_an_app_that_never_comes_is_still_not_done():
    brain, provider, sent = _live(OPENED, p=0.9, app_response_timeout_s=0.1)
    brain.frontmost_app = lambda: "Elsewhere"
    result = asyncio.run(brain.run("open X"))
    assert result.status == "unverified" and result.verified_p == 0.0
    assert "the opened app is not in front" in result.error and "told the user" in result.error
    assert len(provider.calls) == 1 and sent.count("open") == 1


def test_the_same_picture_is_not_asked_about_again():
    decider = StepDone(0.0)
    asked = []
    decide = decider.decide

    async def counted(questions, **kwargs):
        asked.extend(q.name for q in questions)
        return await decide(questions, **kwargs)

    decider.decide = counted
    brain, _, _ = _live(OPENED, decider=decider, app_response_timeout_s=0.1)
    result = asyncio.run(brain.run("open X"))
    assert result.status == "unverified" and asked.count("step_done") == 1


def test_a_run_that_does_not_finish_says_what_each_turn_tried_without_its_words():
    brain, _, _ = _live(
        ['type "Secret Plan"\nswipe up on Secret\n', "press f5\nclick 99999 10\n", 'press f6\ndone "Secret"\n'],
        max_turns=3,
    )
    result = asyncio.run(brain.run("Secret task"))
    assert result.status == "unverified"
    # A rejected line is noted as the reply streams in, before the lines that run.
    assert result.trace == "1: type, swipe (no command); 2: click (rejected), press; 3: press, done, check (0.10)"


# "Go to my messages on X" (22 Dec): Jev, whose image input is experimental,
# scored the open messages 0.02, and overruled the model's own done.


def _jev_like(*ps):
    decider = StepDone(*ps)
    decider.images_experimental = True
    return decider


def test_a_done_the_planner_wrote_after_seeing_the_result_stands():
    brain, provider, sent = _live(
        ["click 10 10\n", 'say "Your messages are open."\ndone "messages open"\n'], decider=_jev_like(0.05)
    )
    result = asyncio.run(brain.run("go to my messages"))
    assert result.status == "done" and result.verified_p == 0.05
    assert len(provider.calls) == 2 and sent.count("click") == 1 and sent.count("say") == 1


def test_a_report_in_the_turn_of_the_action_gets_one_more_look_and_is_said_once():
    brain, provider, sent = _live(
        [REPORT, 'say "Your feed is fresh now."\ndone "refreshed"\n'], decider=_jev_like(0.05)
    )
    result = asyncio.run(brain.run("refresh my X feed"))
    assert result.status == "done" and len(provider.calls) == 2
    assert sent.count("press f5") == 1 and brain.said == ["I refreshed your X home feed."]
    assert "write done and nothing else" in _told(provider, 1)


def test_a_model_that_repeats_its_action_in_the_second_look_ends_unverified():
    brain, provider, sent = _live(REPORT, decider=_jev_like(0.05))
    result = asyncio.run(brain.run("refresh my X feed"))
    assert result.status == "unverified" and sent.count("press f5") == 2 and len(provider.calls) == 2


def test_the_planner_does_not_overrule_the_client_about_the_app_in_front():
    brain, provider, _ = _live(['open "X"\n', 'done "X is open"\n'], decider=_jev_like(0.9), max_turns=2)
    brain.frontmost_app = lambda: "Elsewhere"
    result = asyncio.run(brain.run("open X"))
    assert result.status == "unverified"
