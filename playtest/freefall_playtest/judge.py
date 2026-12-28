"""The judge: a fast decision model (Jev by default) that checks the planner's claims.

The planner plays; the judge answers bounded questions about the same frame and
game state, in about half a second, so nothing the run reports rests on the
planner's word alone:

  goal_done     is the current goal reached?   (gates the bot's `done` when the goal has no state check)
  progressing   is the hero getting closer to it than a few turns ago?   (a "change approach" hint)
  danger        is the hero in danger right now?   (a "retreat or heal" hint)
  bug_real      is this reported problem a defect of the game, not the bot's own mistake?

Any Freefall decider works (`jev`, `jev:openrouter:...`, `structured:<provider>`). With none, or
when it fails, the run goes on without it and says so: a judge that cannot answer never blocks play.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from dataclasses import dataclass, field

from freefall.brain.loop import DECIDE_TIMEOUT_S
from freefall.decide import get_decider
from freefall.decide.base import Question
from freefall.redact import safe_error
from freefall.types import Frame

log = logging.getLogger("playtest.judge")

GOAL_DONE = Question(
    "goal_done",
    "predicate",
    "A bot is playtesting a video game. Judging by the screenshot and the game state, has the current "
    "goal (in the text) been fully reached? Only yes when the screen or state shows it plainly.",
)
PROGRESSING = Question(
    "progressing",
    "predicate",
    "A bot is playtesting a video game. Judging by the screenshot, the game state and its recent turns "
    "(in the text), is it making real progress toward the current goal, rather than repeating actions "
    "that change nothing, being lost, or stuck in a menu?",
)
DANGER = Question(
    "danger",
    "predicate",
    "Is the player's own hero in danger right now: health low, or being hit by enemies it is unlikely to beat?",
)
BUG_REAL = Question(
    "bug_real",
    "predicate",
    "A bot playtesting a game reported the problem in the text. Judging by the screenshot and the game state, "
    "is it a genuine defect of the game (something broken, wrong or missing), rather than the bot's own "
    "mistake, a misunderstanding of how the game works, or ordinary game behaviour?",
)


@dataclass
class Verdicts:
    goal_done: float | None = None
    progressing: float | None = None
    danger: float | None = None
    latency_ms: float = 0.0


@dataclass
class Judge:
    spec: str
    calls: int = 0
    failures: int = 0
    refused: str = ""  # why the backend will not answer at all (a refused key, no credit), once it said so
    latencies: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._d = get_decider(self.spec) if self.spec else None
        if self._d:
            log.info("judge: %s", self.spec)
        else:
            log.info("judge: off (no decider in the profile)")

    @property
    def on(self) -> bool:
        return self._d is not None

    async def _ask(self, questions: list[Question], text: str, frame: Frame, state: dict | None) -> dict[str, float]:
        if not self._d:
            return {}
        t = time.monotonic()
        self.calls += 1
        try:
            async with asyncio.timeout(DECIDE_TIMEOUT_S):  # the brain's own limit: a slow judge never stalls play
                answers = await self._d.decide(questions, text=text[:4000], images=[frame], state=state or {})
        except Exception as e:  # never let the judge stop the run
            self.failures += 1
            why = safe_error(e, 200) if str(e) else f"no answer within {DECIDE_TIMEOUT_S:.0f} s"
            if getattr(e, "status", None) in (401, 402, 403) and not self.refused:
                self.refused = why
                log.error("the judge will not answer in this run (its key or credit): %s", why)
            else:
                log.warning("judge failed: %s", why)
            return {}
        ms = (time.monotonic() - t) * 1000
        self.latencies.append(ms)
        out = {a.name: a.probability for a in answers if a.probability is not None}
        log.debug("judge %.0f ms: %s", ms, out)
        return out

    async def turn(self, goal: str, history: list[str], frame: Frame, state: dict | None) -> Verdicts:
        text = f"Current goal: {goal}\nRecent turns (oldest first):\n" + "\n".join(history[-6:])
        t = time.monotonic()
        a = await self._ask([GOAL_DONE, PROGRESSING, DANGER], text, frame, state)
        return Verdicts(a.get("goal_done"), a.get("progressing"), a.get("danger"), (time.monotonic() - t) * 1000)

    async def goal_done(self, goal: str, claim: str, frame: Frame, state: dict | None) -> float | None:
        a = await self._ask([GOAL_DONE], f"Current goal: {goal}\nThe bot says it is done: {claim}", frame, state)
        return a.get("goal_done")

    async def bug_real(self, report: str, goal: str, frame: Frame, state: dict | None) -> float | None:
        a = await self._ask(
            [BUG_REAL], f"Reported problem: {report}\nWhat the bot was trying to do: {goal}", frame, state
        )
        return a.get("bug_real")

    def stats(self) -> dict:
        return {
            "decider": self.spec or None,
            "calls": self.calls,
            "failures": self.failures,
            "refused": self.refused or None,
            "median_ms": round(statistics.median(self.latencies)) if self.latencies else None,
        }
