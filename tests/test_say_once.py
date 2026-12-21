"""Within one request the person hears a thing once, and a check that cannot
see an action's effect does not make the brain do the action again.

The owner's first try (20 Dec): "refresh my X feed". The model pressed F5,
said "I refreshed your X home feed" and wrote done; a refreshed feed looks
like the old one, so step_done said "not done", the loop said "continue",
and the model pressed F5 and said its report again, eight turns in a row.
"""

import asyncio

from freefall.decide.fake import FakeDecider

from test_brain import _screen_moves_after_each_action, make

REPORT = 'press f5\nsay "I refreshed your X home feed."\ndone "refreshed the feed"\n'


def _live(script, p=0.1, **cfg):
    brain, provider, backend, decider = make(
        script,
        decider=FakeDecider({"risk": 0, "step_done": p}),
        dry_run=False,
        app_response_timeout_s=0.01,
        **{"max_turns": 10, **cfg},
    )
    _screen_moves_after_each_action(brain)  # a refresh redraws the page
    sent: list[str] = []
    run = brain.executor.execute

    async def execute(cmd, frame):
        sent.append(cmd.verb)
        return await run(cmd, frame)

    brain.executor.execute = execute
    return brain, provider, sent


def test_a_report_after_acting_is_said_once_and_ends_the_run_when_the_check_disagrees():
    brain, provider, sent = _live(REPORT)
    result = asyncio.run(brain.run("refresh my X feed"))
    assert len(provider.calls) == 1 and result.turns == 1
    assert sent.count("press") == 1 and sent.count("say") == 1
    assert brain.said == ["I refreshed your X home feed."]
    assert result.status == "unverified" and result.verified_p == 0.1
    assert result.summary == "refreshed the feed"
    assert "returned no verdict" not in result.error  # the host tells this apart


def test_a_report_after_acting_ends_the_run_when_the_screen_did_not_move():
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


def test_a_done_without_a_report_is_not_followed_by_the_same_action_again():
    # No say after the action: the run goes on once, but the lines that
    # already ran are not run again. Written again on a refreshed (changed)
    # screen, the run ends unverified, not stuck.
    brain, provider, sent = _live('press f5\ndone "refreshed the feed"\n')
    result = asyncio.run(brain.run("refresh my X feed"))
    assert sent.count("press") == 1
    assert len(provider.calls) == 2 and result.status == "unverified"
    assert "wrote the same actions again" in result.error
    told = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "press f5" in told and "write done alone" in told


def test_a_different_action_after_a_refused_done_still_runs():
    brain, provider, sent = _live(['click 10 10\ndone "opened"\n', 'click 30 30\nwait 100\n', 'done "opened"\n'])
    result = asyncio.run(brain.run("open it"))
    assert sent.count("click") == 2
    assert result.status == "unverified" and len(provider.calls) == 3


def test_the_same_words_are_said_once_per_request():
    # Case, spacing and punctuation aside, a sentence already said in this
    # request is not sent again; the model is told it was not.
    brain, provider, sent = _live(
        ['say "Refreshing your feed."\npress f5\n', 'say "refreshing your  feed"\nwait 100\n', 'done "ok"\n'],
        p=0.9,
        early_done_threshold=None,
    )
    result = asyncio.run(brain.run("refresh my X feed"))
    assert result.status == "done"
    assert sent.count("say") == 1 and brain.said == ["Refreshing your feed."]
    told = "\n".join(str(m.content) for m in provider.calls[2]["messages"])
    assert "already said" in told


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
