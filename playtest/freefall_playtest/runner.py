"""The unattended playtest loop.

Every turn: take a frame, read the game's state, ask the planner (any Freefall
provider) for the next command lines, run them on the device, and let the
oracles look for bugs. Everything is written to a run folder:

  runs/<profile>/<yyyymmdd-hhmmss>/
    run.log           what happened, with reasons
    turns.jsonl       one line a turn: goal, state, commands, timings
    findings.jsonl    one line a finding: kind, severity, detail, screenshot
    shots/            the frames behind findings (and every Nth turn)
    summary.json      totals at the end (also printed)
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import statistics
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from freefall.commands import THINK_CLOSE, THINK_OPEN, Command, LineParser, Parsed, Rejected
from freefall.providers import get_provider
from freefall.providers.base import ProviderError, blip_delay
from freefall.redact import error_text
from freefall.types import Frame, Message

from . import fields
from . import services as svc_mod
from .device import DeviceError, SimDevice
from .inspector import Inspector, InspectorError
from .judge import Judge, Verdicts
from .marks import Marks
from .profile import Goal, Profile, ProfileError, Task, load_env_keys
from .recorder import Recorder

# A planner error that waiting a few seconds will not fix: the key or the sign-in refused, no credit,
# no such model, out of quota. The run ends at once with verdict "error" (the game was never tested),
# instead of reloading a game that is not at fault until the time runs out. The status says so when
# the reply had one; the words are for what comes without one (a plan's usage limit) or as a 429 or
# 400 that waiting does not cure (OpenAI's insufficient_quota, Anthropic's credit balance).
PLANNER_REFUSED = frozenset({401, 402, 403, 404})
PLANNER_FATAL = re.compile(
    r"usage limit|quota|insufficient[_ ]?(credit|funds|balance)|credit balance|billing|"
    r"unauthori[sz]ed|invalid[_ ]api[_ ]key|authentication|not (logged|signed) in|log ?in again|"
    r"\bHTTP 40[1-4]\b|^no [\w ]*key\b",
    re.I,
)
PLANNER_MAX_WAIT_S = 60.0


def planner_fatal(e: BaseException) -> bool:
    return isinstance(e, ProviderError) and (e.status in PLANNER_REFUSED or bool(PLANNER_FATAL.search(str(e))))


def planner_failed(e: BaseException) -> bool:
    """The planner or the connection to it failed, not the game or the harness."""
    return isinstance(e, ProviderError) or blip_delay(e) is not None


def planner_wait(e: BaseException, in_a_row: int) -> float:
    """Seconds before the next turn after a planner error: a first blip is tried again soon, as the
    brain does; then longer each time, and never sooner than the server asked (Retry-After)."""
    blip = blip_delay(e) if in_a_row == 1 else None
    wait = blip if blip is not None else 5.0 * in_a_row
    return min(PLANNER_MAX_WAIT_S, max(wait, getattr(e, "retry_after", None) or 0.0))


log = logging.getLogger("playtest.run")


def upload_if_configured(profile: Profile, run_dir: Path) -> str | None:
    """Upload the run to the profile's storage; never fails the run. Returns the replay link."""
    st = profile.storage
    if not st.get("bucket"):
        return None
    from .storage import load_spaces, upload_run

    try:
        store = load_spaces(
            st.get("env_file", "~/.freefall/playtest/spaces.env"), st.get("region", "nyc3"), st["bucket"]
        )
        if not store:
            return None
        url = upload_run(store, run_dir, keep_local_video=bool(st.get("keep_local_video", False)))
        log.info("replay online: %s", url)
        return url
    except Exception as e:
        log.warning("upload failed, the run stays on this Mac: %s", error_text(e))
        return None


FRAME_LONG_EDGE = 1280
HISTORY_TURNS = 8
SHOT_EVERY = 10  # keep every 10th frame even without a finding

SYSTEM = """You are an automated playtester for a video game running on an iPhone (iOS Simulator).
You see one screenshot per turn and the game's state as JSON. Play the game like a real player
working toward the current goal, and report anything that looks broken.

Reply with command lines only, one per line. Begin with one line `# why: <a few words on what
you are doing and why>`; it is shown to the people watching. Coordinates are screenshot pixels
(the screenshot is {w}x{h}). Commands:
  click X Y                 tap
  double X Y                double tap
  longpress X Y MS          press and hold for MS milliseconds
  drag X1 Y1 X2 Y2 [MS]     drag a finger (joystick, aiming, camera); MS is how long the drag takes
  type "text"               type into the focused field (tap the field first)
  clear                     empty the focused text field, wherever its cursor is (tap it first)
  press return              a key of the phone's keyboard: return, backspace, space (it has no escape, tab or arrows)
  wait MS                   let the game run (at most 10000)
  note "BUG: ..."           report a bug: what you did, what you expected, what happened
  note "UX: ..."            report something confusing or hard to use (not broken)
  done "..."                the current goal is reached; say how you know

Typing: tap a text field once (never long-press it), then type. A field that already has text:
tap it, `clear`, then type (typing adds to what is there). After each type or clear you are told
what the field holds: trust that over the screenshot, because a long entry scrolls inside a narrow
field and only part of it shows. In landscape the keyboard can hide a
form's button: after the last field, `press return` submits the form. If an iOS menu (Cut, Copy, Paste)
or a keyboard bar covers the page, tap the check mark or an empty part of the page to close it;
do not tap the menu's items. Up to 6 lines a turn. Each turn takes a few seconds to plan, so in a fight send several actions
at once (attack, wait 600, attack again) rather than one. Before reporting a bug, try once more
to be sure it is not your own mistake. Never report the same bug twice. Do not stop: when a
goal is done the next one is given to you.
{notes}"""


@dataclass
class Finding:
    kind: str
    severity: str  # "bug", "ux", "warning", "info"
    detail: str
    turn: int
    shot: str = ""
    at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


@dataclass
class TurnRecord:
    turn: int
    goal: int
    state: dict | None
    commands: list[str]
    rejected: list[str]
    plan_first_s: float
    plan_total_s: float
    act_s: float
    error: str = ""
    judge: dict | None = None
    reason: str = ""


def _jpeg(img, long_edge: int = FRAME_LONG_EDGE) -> tuple[bytes, int, int]:
    im = img.copy()
    im.thumbnail((long_edge, long_edge))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=78)
    return buf.getvalue(), im.width, im.height


_NUM = r"-?\d+(?:\.\d+)?"
_LONGPRESS = re.compile(rf"^[\s`*-]*longpress\s+({_NUM})\s+({_NUM})\s+(\d+)[\s`]*$", re.I)
_DRAG_MS = re.compile(rf"^drag(?:\s+{_NUM}){{4}}\s+(\d+)$", re.I)
MAX_HOLD_MS = 10_000
PHONE_VERBS = frozenset(
    {"click", "double", "longpress", "drag", "type", "clear", "press", "wait", "note", "done", "say"}
)


# Keys no phone has. The simulator would send them, and a game made for computers too would act on them: Escape
# shut a window and the next one opened the settings, over and over, which no player on a phone can do.
NOT_ON_A_PHONE = frozenset({"escape", "esc", "tab", "up", "down", "left", "right"})


class PhoneLines(LineParser):
    """Freefall's own line parser, so thinking blocks, code fences and list marks are read just as the
    brain reads them, with the two lines a finger has and a mouse does not: `longpress X Y MS`, and a
    `drag` that says how long it takes (Freefall reads the four points and leaves the time out)."""

    def _line(self, line: str) -> list[Parsed]:
        before = len(self.prose)
        got = super()._line(line)
        if got:
            c = got[0]
            if isinstance(c, Command) and c.verb == "drag" and (m := _DRAG_MS.match(c.raw.strip())):
                c.args["ms"] = min(int(m[1]), MAX_HOLD_MS)
            return got
        if len(self.prose) == before or not (m := _LONGPRESS.match(self.prose[-1])):
            return got
        raw = self.prose.pop().strip("`*- ")
        x, y, index = float(m[1]), float(m[2]), self.count
        self.count += 1
        if not (0 <= x < (self.width or 0) and 0 <= y < (self.height or 0)):
            return [Rejected(raw=raw, reason=f"point {m[1]},{m[2]} outside screenshot", index=index)]
        return [Command("longpress", {"x": x, "y": y, "ms": min(int(m[3]), MAX_HOLD_MS)}, raw, index)]


_THINKING = re.compile(rf"{re.escape(THINK_OPEN)}.*?(?:{re.escape(THINK_CLOSE)}|\Z)", re.S)


def extract_reason(text: str) -> str:
    """The bot's `# why:` line, shown to the people watching; its thinking is not part of the reply."""
    for line in _THINKING.sub("", text).splitlines():
        m = re.match(r"^\s*#?\s*why\s*:\s*(.+)$", line, re.I)
        if m:
            return m.group(1).strip()[:200]
    return ""


_NEXT_COMMAND = re.compile(rf"\s*(?:{'|'.join(sorted(PHONE_VERBS))})\b", re.I)


def _one_per_line(text: str) -> str:
    """`click 1 2; wait 300` as two lines: the turns so far are told to the bot that way, so it sometimes answers
    that way, and the whole turn was refused. A `;` inside quotes is part of what is typed or noted."""
    out = []
    for line in text.split("\n"):
        if ";" in line and _NEXT_COMMAND.match(line):
            quoted, start = False, 0
            for i, ch in enumerate(line):
                if ch == '"' and line[i - 1 : i] != "\\":
                    quoted = not quoted
                elif ch == ";" and not quoted and _NEXT_COMMAND.match(line, i + 1):
                    out.append(line[start:i].rstrip())
                    start = i + 1
            line = line[start:].lstrip() if start else line
        out.append(line)
    return "\n".join(out)


def parse_reply(text: str, w: int, h: int, cut: bool = False) -> tuple[list[Command], list[str]]:
    """The commands of one reply (at most 6) and the lines refused, with why. `cut`: the reply stopped
    at the token limit, so an unfinished last line is not run: `click 640 300` cut to `click 640 3` is
    a valid tap the model never meant."""
    cmds: list[Command] = []
    rejected: list[str] = []
    parser = PhoneLines(width=w, height=h)
    parsed = parser.feed(_one_per_line(text))
    if cut and parser.buffer.strip():
        rejected.append(f"{parser.buffer.strip()[:80]} (the reply was cut off here: keep replies shorter)")
        parser.buffer = ""
    for p in parsed + parser.flush():
        if isinstance(p, Rejected):
            rejected.append(f"{p.raw} ({p.reason})")
        elif p.verb == "press" and p.raw.split()[-1].lower() in NOT_ON_A_PHONE:
            rejected.append(f"{p.raw} (a phone has no such key: use what is on the screen)")
        elif p.verb in PHONE_VERBS:
            cmds.append(p)
        else:
            rejected.append(f"{p.raw} (not available on a phone)")
    return cmds[:6], rejected


class Run:
    def __init__(
        self,
        profile: Profile,
        *,
        minutes: float,
        planner: str | None,
        out_root: Path,
        udid: str | None = None,
        task: Task | None = None,
        decider: str | None = None,
        video: bool = True,
        marks: bool = True,
        clear_storage: bool = False,
    ):
        self.p = profile
        self.task = task
        self.clear_storage = clear_storage
        self.mode = "verify" if task else "soak"
        self.minutes = minutes
        self.planner_spec = planner or profile.planner
        self.decider_spec = profile.decider if decider is None else decider
        # The prelude (getting into the game) runs once; then the task's goals once, or the profile's in a loop.
        self.goals: list[Goal] = list(profile.prelude) + list(task.goals if task else profile.goals)
        self.prelude_n = len(profile.prelude)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        label = f"{profile.name}-verify-{task.name}" if task else profile.name
        self.dir = out_root / label / stamp
        (self.dir / "shots").mkdir(parents=True, exist_ok=True)
        self.udid = udid
        self.findings: list[Finding] = []
        self.turns: list[TurnRecord] = []
        self.history: list[str] = []
        self.goal_i = 0
        self.time_up = False  # the loop played its whole time
        self.goal_started = time.monotonic()
        self.goals_done: list[dict] = []
        self.seen_details: set[str] = set()
        self.last_hash = ""
        self.same_frames = 0
        self.recoveries = 0
        self.finished = False
        self.verdict: str | None = None  # verify mode: "pass" or "fail"
        self.verdict_reason = ""
        self.baseline: object = None  # a progress goal's value when it started
        self.baseline_set = False
        self.seen_false = False  # an `until` check seen false since the goal started
        self.warned_already = False
        self.claim: str | None = None  # the bot said `done`; checked on the next frame
        self.reports: list[tuple[str, int]] = []  # the bot's BUG/UX notes; judged on the next frame
        self.verdicts = Verdicts()
        self.not_progressing = 0
        self.want_video = video
        self.want_marks = marks
        self.rec: Recorder | None = None
        self.t0 = time.time()  # the event clock: the video's first frame when there is a video
        self.started = datetime.now().isoformat(timespec="seconds")

    # -- output --------------------------------------------------------------------

    def _write(self, name: str, obj: dict) -> None:
        with open(self.dir / name, "a") as f:
            f.write(json.dumps(obj, default=str) + "\n")

    def _shot(self, img, label: str) -> str:
        name = f"shots/{label}.jpg"
        im = img.copy()
        im.thumbnail((1600, 1600))
        im.save(self.dir / name, "JPEG", quality=82)
        return name

    def mask(self, text: str) -> str:
        """Never show the test account's password, not even a throwaway one, in what people watch."""
        pw = self.p.account.get("password") if self.p.account else None
        return text.replace(pw, "••••") if pw else text

    def event(self, kind: str, **data) -> None:
        now = time.time()
        # `w` is wall-clock time; the replay places it on the video's own clock (segments have gaps).
        self._write("events.jsonl", {"t": round(now - self.t0, 2), "w": round(now, 3), "kind": kind, **data})

    def finding(self, kind: str, severity: str, detail: str, turn: int, img=None) -> None:
        key = f"{kind}:{detail[:160]}"
        if key in self.seen_details:
            return
        self.seen_details.add(key)
        shot = self._shot(img, f"t{turn:04d}-{kind}") if img is not None else ""
        f = Finding(kind, severity, detail[:2000], turn, shot)
        self.findings.append(f)
        self._write("findings.jsonl", f.__dict__)
        self.event("finding", turn=turn, severity=severity, what=kind, detail=self.mask(f.detail[:400]), shot=shot)
        log.warning("FINDING [%s/%s] turn %d: %s", severity, kind, turn, detail[:300])

    # -- setup ---------------------------------------------------------------------

    async def setup(self) -> None:
        p = self.p
        udid = self.udid or SimDevice.find_or_create(p.simulator, p.device_type, p.runtime)
        from .cli import idb_path

        self.device = SimDevice(udid, idb=idb_path(), scale=p.scale, rotation=p.rotation)
        self.device.boot()
        # The game in one tab: an old tab is a second connection for the account. Closed before the servers
        # start, or it signs in at once and the server has the account's old saved game in hand.
        self.device.fresh_safari()
        self.running = svc_mod.start(p.services, self.dir)
        uid = self._ensure_account()
        if self.task and self.task.save:
            await asyncio.to_thread(self._place_save, self.task.save, uid)
        self.device.open_url(p.url)
        await asyncio.sleep(4)
        self.inspector = Inspector(udid, page_match=p.page_match)
        self.inspector.start_proxy()
        await self.inspector.connect(timeout=60)
        await self._ensure_orientation()
        # A saved game is for one account: the page can still be signed in as another game's (they share an address).
        save = self.task.save if self.task else ""
        if (self.clear_storage or save) and not await self._clear_site_storage() and save:
            raise DeviceError(f"the page could not be signed out, so it may not play save {save!r}")
        self.marks = Marks(self.inspector, enabled=self.want_marks)
        if self.want_video:
            self.rec = Recorder(udid, self.dir, p.rotation)
            if await asyncio.to_thread(self.rec.start) and self.rec.started_at:
                self.t0 = self.rec.started_at
            else:
                self.rec = None
        self.event("start", mode=self.mode, task=self.task.name if self.task else None, planner=self.planner_spec)
        # Keys first: a planner reads its key when it is made (the Claude planner does).
        loaded = load_env_keys(p.env_file, p.env_keys)
        if loaded:
            log.info("keys loaded from %s: %s", ", ".join(p.env_file), ", ".join(loaded))
        self.provider = get_provider(self.planner_spec)
        if p.effort and hasattr(self.provider, "effort"):
            self.provider.effort = p.effort
            log.info("planner effort: %s", p.effort)
        try:
            self.judge = Judge(self.decider_spec)
        except Exception as e:
            log.warning("judge %s unavailable, playing without it: %s", self.decider_spec, error_text(e))
            self.judge = Judge("")
        what = f"task {self.task.name}" if self.task else "soak"
        log.info(
            "%s; planner %s; %d goals (%d prelude); %.0f minutes; run folder %s",
            what,
            self.planner_spec,
            len(self.goals),
            self.prelude_n,
            self.minutes,
            self.dir,
        )

    def _place_save(self, save: str, uid: str) -> None:
        """Give the test account the saved game its task starts from. Any failure ends the run before play:
        a task played from the wrong place says nothing about the game."""
        if not self.p.save_cmd:
            raise ProfileError(f"task {self.task.name} starts from save {save!r}, but the profile has no account.save_cmd")
        if not uid:
            raise ProfileError(f"save {save!r} cannot be placed: the test account is not on the auth emulator")
        reused = [r.svc.name for r in self.running if r.proc is None]
        if reused:
            log.warning("%s was already running: it may still hold the account's old saved game", ", ".join(reused))
        cmd = [c.replace("{save}", save).replace("{uid}", uid) for c in self.p.save_cmd]
        try:
            r = subprocess.run(cmd, cwd=self.p.repo or self.p.root, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ProfileError(f"save {save!r} not placed: {e}") from e
        said = (r.stdout + r.stderr).strip()
        if r.returncode:
            raise ProfileError(f"save {save!r} not placed: {said[-600:] or f'exit {r.returncode}'}")
        log.info("save %s placed: %s", save, said[-300:])

    def _ensure_account(self) -> str:
        """Make the throwaway account on the Firebase Auth emulator before play, so the bot only signs in.
        Returns its id there ("" when there is none).

        Only for an emulator on this machine (`account.emulator_url`, a loopback address). An account that
        already exists is fine. Signing up through the game's own form stays testable by a goal that asks
        for it with fresh values.
        """
        acct, url = self.p.account, self.p.account_emulator_url
        if not acct or not url:
            return ""
        import urllib.error
        import urllib.request

        def call(path: str, payload: dict, owner: bool = False) -> dict:
            headers = {"Content-Type": "application/json"}
            if owner:
                headers["Authorization"] = "Bearer owner"  # the emulator's admin token: emulator only
            req = urllib.request.Request(
                f"{url}/identitytoolkit.googleapis.com/v1/{path}", data=json.dumps(payload).encode(), headers=headers
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read() or b"{}")

        local_id = ""
        creds = {"email": acct["email"], "password": acct["password"], "returnSecureToken": True}
        try:
            try:
                local_id = call("accounts:signUp?key=playtest", {**creds, "displayName": acct["name"]})["localId"]
                log.info("test account %s created on the auth emulator", acct["email"])
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if "EMAIL_EXISTS" not in text:
                    log.warning("could not create the test account (%s): %s", e.code, text[:300])
                    return ""
                local_id = call("accounts:signInWithPassword?key=playtest", creds)["localId"]
                log.info("test account %s already on the auth emulator", acct["email"])
            self.p.account["exists"] = "yes"
            if self.p.account_project:
                # A game that wants a verified address (this one does) would stop the bot at a mail it cannot read.
                call(
                    f"projects/{self.p.account_project}/accounts:update",
                    {"localId": local_id, "emailVerified": True},
                    owner=True,
                )
                log.info("test account marked email-verified on the emulator")
        except Exception as e:
            log.warning("auth emulator not usable for the test account: %s", e)
        return local_id

    async def _ensure_orientation(self) -> None:
        if self.p.orientation == "portrait":
            return
        for attempt in range(3):
            try:
                wide = await self.inspector.evaluate("window.innerWidth > window.innerHeight")
            except InspectorError as e:
                log.warning("orientation check failed: %s", e)
                wide = None
            if wide:
                log.info("page is in landscape")
                return
            log.info("page is portrait; rotating (attempt %d)", attempt + 1)
            self.device.rotate("left" if self.p.orientation == "landscape-left" else "right")
        raise DeviceError("could not turn the simulator to landscape; rotate it once by hand (Device > Rotate Left)")

    # -- one turn --------------------------------------------------------------------

    async def _state(self) -> dict | None:
        if not self.p.state_probe:
            return None
        try:
            v = await self.inspector.evaluate(self.p.state_probe)
            return json.loads(v) if isinstance(v, str) else v
        except (InspectorError, json.JSONDecodeError) as e:
            log.info("state probe failed: %s", e)
            return {"probe_error": str(e)[:200]}

    @property
    def goal(self) -> Goal:
        return self.goals[self.goal_i]

    async def _goal_reached(self) -> str | None:
        """How the game state says the goal is reached, or None. Progress goals take their baseline lazily."""
        g = self.goal
        try:
            if g.until:
                ok = bool(await self.inspector.evaluate(f"!!({g.until})"))
                if not ok:
                    self.seen_false = True
                    return None
                if self.mode == "verify" and not g.already_ok and not self.seen_false:
                    # Verification means seeing it happen: a check already true when the goal starts proves nothing.
                    if not self.warned_already:
                        self.warned_already = True
                        log.warning(
                            "goal %d check is already true at its start; it must be seen becoming true", self.goal_i + 1
                        )
                        self.history.append(
                            "(the game already shows this goal's check as true before you did it: "
                            "it only counts once you are seen doing it)"
                        )
                    return None
                return "reached (game state)"
            if g.progress:
                v = await self.inspector.evaluate(f"JSON.stringify({g.progress})")
                if not self.baseline_set:
                    self.baseline, self.baseline_set = v, True
                    log.info("goal %d baseline: %s", self.goal_i + 1, str(v)[:200])
                    return None
                if v is not None and v != "null" and v != self.baseline:
                    return f"reached (progress: {str(self.baseline)[:80]} -> {str(v)[:80]})"
        except InspectorError as e:
            log.info("goal check failed: %s", e)
        return None

    async def _settle_goal(self, turn: int, frame: Frame | None, state: dict | None, img) -> None:
        """Move on from the goal in hand if it is reached or its time is up."""
        since = self.goal_started
        how = await self._goal_reached()
        if how:
            self._advance_goal(how, turn, img)
        elif time.monotonic() - self.goal_started > self.goal.minutes * 60:
            self._advance_goal(f"gave up after {self.goal.minutes:.0f} min", turn, img, passed=False)
        else:
            await self._judge_claims(turn, frame, state, img)
        if self.goal_started != since and not self.finished:
            # The new goal's check is looked at before the bot acts on it. Left to the next turn, a goal done
            # at once was "already true at its start", and could never pass.
            await self._goal_reached()

    def _advance_goal(self, how: str, turn: int, img=None, passed: bool = True) -> None:
        g = self.goal
        took = time.monotonic() - self.goal_started
        shot = (
            self._shot(img, f"t{turn:04d}-goal{self.goal_i + 1}-{'pass' if passed else 'fail'}")
            if img is not None
            else ""
        )
        rec = {"goal": g.text, "passed": passed, "how": how, "turn": turn, "seconds": round(took), "shot": shot}
        self.goals_done.append(rec)
        self._write("goals.jsonl", rec)
        self.event("goal", turn=turn, passed=passed, how=how, goal=g.text, shot=shot)
        log.info("goal %d %s after %.0fs: %s", self.goal_i + 1, how, took, g.text)
        self.claim = None
        self.baseline, self.baseline_set = None, False
        self.seen_false, self.warned_already = False, False
        self.not_progressing = 0
        self.goal_started = time.monotonic()
        if not passed:
            if self.mode == "verify":
                self._finish("fail", f"goal {self.goal_i + 1} not reached: {how}: {g.text}")
                return
            self.finding(
                "goal_timeout", "warning", f"Could not reach goal within {g.minutes:.0f} min: {g.text}", turn, img
            )
        if self.mode == "soak" and g.repeat and passed and self.goal_i >= self.prelude_n:
            self.history.append(f"(goal reached; same goal again: '{g.text}')")
            return
        self.goal_i += 1
        if self.goal_i >= len(self.goals):
            if self.mode == "verify":
                self._finish("pass", "every goal reached")
                return
            self.goal_i = self.prelude_n  # soak: start the profile's goals again, never the prelude
        self.history.append(f"(goal changed: now '{self.goal.text}')")

    def _finish(self, verdict: str, reason: str) -> None:
        self.verdict, self.verdict_reason, self.finished = verdict, reason, True
        self.event("verdict", verdict=verdict, reason=reason)
        log.info("VERDICT %s: %s", verdict.upper(), reason)

    async def _judge_claims(self, turn: int, frame: Frame, state: dict | None, img) -> None:
        """Check, on a fresh frame, what the bot claimed last turn: a goal done, a bug found."""
        for text, t in self.reports:
            sev = "bug" if text.upper().startswith("BUG") else "ux" if text.upper().startswith("UX") else "info"
            if self.judge.on and sev == "bug":
                p = await self.judge.bug_real(text, self.goal.text, frame, state)
                if p is not None and p < 0.5:
                    sev = "unconfirmed"
                    text = f"{text} [judge: probably not a game bug, p={p:.2f}]"
                elif p is not None:
                    text = f"{text} [judge: p={p:.2f}]"
            self.finding("bot_report", sev, text, t, img)
        self.reports.clear()
        if self.claim is None:
            return
        claim, self.claim = self.claim, None
        g = self.goal
        if g.until or g.progress:
            self.history.append(f"(you said done, but the game state does not show it yet: keep going on '{g.text}')")
            log.info("turn %d: bot claimed done; the game state disagrees", turn)
            return
        if not self.judge.on:
            if g.judge:
                log.info("turn %d: bot claimed done with no judge to check it; accepted", turn)
            self._advance_goal(f"reached (bot says: {claim[:160]})", turn, img)
            return
        p = await self.judge.goal_done(g.text, claim, frame, state)
        if p is not None and p >= 0.6:
            self._advance_goal(f"reached (bot says: {claim[:120]}; judge p={p:.2f})", turn, img)
        else:
            why = "the judge could not answer" if p is None else f"the judge does not see it (p={p:.2f})"
            self.history.append(f"(you said done, but {why}: show it plainly on screen or keep going)")
            log.info("turn %d: done claim refused: %s", turn, why)

    def _prompt(self, turn: int, state: dict | None, w: int, h: int, elapsed: float) -> list[Message]:
        p = self.p
        notes = p.notes
        if p.account:
            exists = (
                "It already exists: use the sign-in form, not account creation."
                if p.account.get("exists")
                else "If it does not exist yet, create it with exactly these values."
            )
            notes += (
                f"\n\nTest account (local test server, throwaway): email {p.account['email']}, "
                f"password {p.account['password']}, name {p.account['name']}. {exists}"
            )
        sys = SYSTEM.format(w=w, h=h, notes=("\nAbout this game:\n" + notes) if notes else "")
        goal = self.goal
        g_elapsed = time.monotonic() - self.goal_started
        lines = [
            f"Turn {turn}. Playing for {elapsed / 60:.1f} min.",
            f"Current goal ({self.goal_i + 1}/{len(self.goals)}, {g_elapsed / 60:.1f} of {goal.minutes:.0f} min): {goal.text}",
        ]
        if self.task and self.goal_i >= self.prelude_n:
            lines.insert(
                1,
                f"You are verifying one piece of work: {self.task.text}"
                + (f"\n{self.task.notes}" if self.task.notes else ""),
            )
        v = self.verdicts
        if v.danger is not None and v.danger >= 0.6:
            lines.append("Warning: your hero looks in danger. Retreat, heal or eat before you fight on.")
        if self.not_progressing >= 3:
            lines.append(
                f"Your last {self.not_progressing} turns made no progress toward the goal: try a different approach."
            )
        if state is not None:
            lines.append("Game state: " + json.dumps(state, separators=(",", ":"))[:2500])
        if self.history:
            lines.append("Recent turns (oldest first):\n" + "\n".join(self.history[-HISTORY_TURNS:]))
        if self.same_frames >= 2:
            lines.append(f"The screen has not changed for {self.same_frames} turns: try something different.")
        lines.append("Next command lines:")
        return [Message("system", sys), Message("user", "\n".join(lines))]

    async def _plan(self, msgs: list[Message], frame: Frame) -> tuple[str, float, float]:
        t0 = time.monotonic()
        first = 0.0
        out = ""
        async for d in self.provider.stream(msgs, images=[frame], max_tokens=self.p.max_tokens):
            if not first:
                first = time.monotonic() - t0
            out += d
        return out, first, time.monotonic() - t0

    async def _act(self, cmds: list[Command], sx: float, sy: float, turn: int) -> list[str]:
        """Run the commands; `sx, sy` turn frame pixels into device points. Each input is marked on
        the page as it happens and logged on the video's clock. Returns outcome notes."""
        d, m = self.device, self.marks
        notes: list[str] = []
        for n, c in enumerate(cmds, 1):
            a = c.args
            label = str(n)
            try:
                if c.verb in ("click", "double"):
                    x, y = a["x"] * sx, a["y"] * sy
                    await m.tap(x, y, label)
                    for _ in range(2 if c.verb == "double" else a.get("count", 1)):
                        await asyncio.to_thread(d.tap, x, y)
                elif c.verb == "longpress":
                    x, y = a["x"] * sx, a["y"] * sy
                    await m.hold(x, y, a["ms"], label)
                    await asyncio.to_thread(d.tap, x, y, a["ms"] / 1000)
                elif c.verb == "drag":
                    x1, y1, x2, y2 = a["x1"] * sx, a["y1"] * sy, a["x2"] * sx, a["y2"] * sy
                    ms = a.get("ms", 400)
                    await m.drag(x1, y1, x2, y2, ms, label)
                    await asyncio.to_thread(d.swipe, x1, y1, x2, y2, ms / 1000)
                elif c.verb == "type":
                    await m.caption("type: " + self.mask(a["text"]))
                    # Waits until the field has every key, so the next tap cannot take the rest of them.
                    notes.append(await fields.type_text(self.inspector.evaluate, d, a["text"]))
                elif c.verb == "clear":
                    await m.caption("clear the field")
                    notes.append(await fields.clear(self.inspector.evaluate, d))
                elif c.verb == "press":
                    await m.caption("key: " + "+".join(a["keys"]))
                    for k in a["keys"]:
                        await asyncio.to_thread(d.key, k)
                elif c.verb == "wait":
                    await asyncio.sleep(min(a["ms"], 10_000) / 1000)
                elif c.verb == "note":
                    self.reports.append((a["text"], turn))  # judged on the next frame
                    await m.caption("note: " + a["text"][:100])
                elif c.verb == "done":
                    self.claim = a["text"]  # checked on the next frame, never taken on its word
                    await m.caption("claims done: " + a["text"][:100])
                elif c.verb == "say":
                    log.info("bot says: %s", a["text"][:300])
                if c.verb != "wait":
                    self.event("input", turn=turn, n=n, cmd=self.mask(c.raw))
                await asyncio.sleep(0.12)  # let the page take each touch before the next
            except Exception as e:
                notes.append(f"{c.raw} failed: {e}")
                log.warning("command %r failed: %s", c.raw, e)
        return notes

    def _oracles(self, turn: int, img) -> None:
        for r in self.running:
            for line in r.take_lines():
                for rule in self.p.log_rules:
                    if rule.pattern.search(line):
                        self.finding(f"log:{rule.label}", rule.severity, f"{r.svc.name}: {line.strip()}", turn, img)
            if not r.alive():
                self.finding("service_died", "bug", f"service {r.svc.name} exited with {r.proc.returncode}", turn)
        for m in self.inspector.drain_console():
            text = m.text.strip()
            where = f" ({m.url.rsplit('/', 1)[-1]}:{m.line})" if m.url else ""
            if any(rx.search(text + where) for rx in self.p.console_ignore):
                continue
            if any(rx.search(text) for rx in self.p.simulator_faults):
                self.finding("simulator", "info", f"The simulator's doing, not the game's: {text}{where}", turn, img)
                continue
            sev = "bug" if m.level == "error" else "warning"
            self.finding(f"console_{m.level}", sev, text + where, turn, img)

    async def _clear_site_storage(self) -> bool:
        """Start as a first-time visitor: delete the page's IndexedDB databases, local and session
        storage and cookies (a sign-in, settings), then reload. Never raises; answers whether it worked."""
        ev = self.inspector.evaluate
        try:
            await ev(
                "window.__ffptDbs = null; (indexedDB.databases ? indexedDB.databases() : Promise.resolve([]))"
                ".then(d => { window.__ffptDbs = d.map(x => x.name); }, () => { window.__ffptDbs = []; }); true"
            )
            names = None
            for _ in range(40):
                names = await ev("window.__ffptDbs")
                if names is not None:
                    break
                await asyncio.sleep(0.1)
            cleared = await ev(
                "(() => { const names = window.__ffptDbs || []; names.forEach(n => indexedDB.deleteDatabase(n));"
                " const ls = localStorage.length; localStorage.clear(); sessionStorage.clear();"
                " document.cookie.split(';').forEach(c => { const k = c.split('=')[0].trim();"
                " if (k) document.cookie = k + '=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/'; });"
                " return { dbs: names, localStorage: ls }; })()"
            )
            log.info("site storage cleared (a first-time visitor): %s", cleared)
            try:  # a database the page holds open is deleted as the page unloads, before the new one opens it
                await ev("setTimeout(() => location.reload(), 50); true")
            except Exception:  # noqa: BLE001 - the page going away mid-answer
                pass
            await asyncio.sleep(5)
            # The page left behind had its downloads cut off, which Safari logs as "access control" errors. Connecting
            # again brings the new page's own messages back.
            self.inspector.console.clear()
            await self.inspector.connect(timeout=60)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning(
                "could not clear the site's storage, playing as a returning visitor (%s): %s", type(e).__name__, e
            )
            return False

    async def _recover(self, why: str, turn: int, img) -> None:
        self.recoveries += 1
        log.warning("recovering (%s): reloading %s", why, self.p.url)
        self.finding("recovered", "warning", f"Reloaded the game because: {why}", turn, img)
        await asyncio.to_thread(self.device.fresh_safari)  # reload in place of the old tab, never beside it
        self.device.open_url(self.p.url)
        await asyncio.sleep(5)
        try:
            await self.inspector.connect(timeout=60)
        except InspectorError as e:
            log.error("inspector did not come back: %s", e)
        self.same_frames = 0
        self.history.append(f"(the game was reloaded: {why})")

    async def loop(self) -> None:
        start = time.monotonic()
        end = start + self.minutes * 60
        turn = 0
        reloads_seen = self.inspector.reloads
        consecutive_errors = 0
        while time.monotonic() < end and not self.finished:
            turn += 1
            rec = TurnRecord(turn, self.goal_i, None, [], [], 0, 0, 0)
            try:
                await self.marks.hide()  # the planner never reads its own marks
                shot = await asyncio.to_thread(self.device.screenshot)
                await self.marks.show()
                img = shot.image
                h = hashlib.sha1(img.resize((64, 30)).tobytes()).hexdigest()
                self.same_frames = self.same_frames + 1 if h == self.last_hash else 0
                self.last_hash = h

                if self.inspector.reloads != reloads_seen:
                    reloads_seen = self.inspector.reloads
                    self.finding(
                        "page_reloaded", "bug", "The game page reloaded or crashed without being asked to", turn, img
                    )
                if not self.inspector.connected:
                    try:
                        await self.inspector.connect(timeout=20)
                    except InspectorError as e:
                        log.warning("inspector reconnect failed: %s", e)

                state = await self._state()
                rec.state = state
                jpeg, w, hgt = _jpeg(img)
                pw, ph = self.device.upright_points()
                sx, sy = pw / w, ph / hgt
                await self.marks.ensure(pw, ph)
                frame = Frame(jpeg=jpeg, width=w, height=hgt, t=time.monotonic() - start, seq=turn)

                await self._settle_goal(turn, frame, state, img)
                if self.finished:
                    break
                rec.goal = self.goal_i
                if self.judge.on:
                    self.verdicts = await self.judge.turn(self.goal.text, self.history, frame, state)
                    rec.judge = {
                        "goal_done": self.verdicts.goal_done,
                        "progressing": self.verdicts.progressing,
                        "danger": self.verdicts.danger,
                        "ms": round(self.verdicts.latency_ms),
                    }
                    p = self.verdicts.progressing
                    self.not_progressing = self.not_progressing + 1 if (p is not None and p < 0.35) else 0

                if self.same_frames >= self.p.stuck_turns * 2:
                    await self._recover(f"screen unchanged for {self.same_frames} turns", turn, img)
                    continue
                if self.same_frames == self.p.stuck_turns:
                    self.finding(
                        "stuck",
                        "warning",
                        f"Screen unchanged for {self.same_frames} turns on goal: {self.goal.text}",
                        turn,
                        img,
                    )

                reply, first, total = await self._plan(
                    self._prompt(turn, state, w, hgt, time.monotonic() - start), frame
                )
                rec.plan_first_s, rec.plan_total_s = round(first, 2), round(total, 2)
                cut = bool(getattr(getattr(self.provider, "timing", None), "truncated", False))
                if cut:
                    log.warning("turn %d: the reply was cut off at %d tokens", turn, self.p.max_tokens)
                cmds, rejected = parse_reply(reply, w, hgt, cut=cut)
                reason = extract_reason(reply)
                rec.reason = reason
                rec.commands = [self.mask(c.raw) for c in cmds]
                self.event(
                    "turn",
                    turn=turn,
                    goal=self.goal_i + 1,
                    reason=reason,
                    commands=rec.commands,
                    rejected=rejected,
                    plan_s=round(total, 2),
                    judge=rec.judge,
                )
                await self.marks.feed(
                    f"t{turn}  {reason or '(no reason given)'}\n" + "  \u2192 " + "; ".join(rec.commands)[:300]
                )
                rec.rejected = rejected
                if not cmds:
                    log.info("turn %d: no usable lines in reply %r", turn, reply[:200])

                t0 = time.monotonic()
                outcome = await self._act(cmds, sx, sy, turn)
                rec.act_s = round(time.monotonic() - t0, 2)

                summary = "; ".join(rec.commands) or "(nothing)"
                if rejected:
                    summary += " | refused: " + "; ".join(rejected)
                if outcome:
                    summary += " | " + "; ".join(outcome)
                self.history.append(f"t{turn}: {summary}")
                log.info("turn %d (%.1fs plan, %.1fs act): %s", turn, total, rec.act_s, summary[:300])

                if turn % SHOT_EVERY == 0:
                    self._shot(img, f"t{turn:04d}")
                self._oracles(turn, img)
                consecutive_errors = 0
            except Exception as e:  # keep playing: one bad turn must not end an unattended run
                consecutive_errors += 1
                said = error_text(e)  # a failed call's text can hold a key or a signed address
                rec.error = f"{type(e).__name__}: {said}"
                if planner_fatal(e):
                    log.error("turn %d: the planner cannot play: %s", turn, said)
                    self.finding(
                        "planner_unavailable", "warning", f"The planner ({self.planner_spec}) cannot play: {said}", turn
                    )
                    self._finish("error", f"the planner cannot play, so the game was not tested: {said[:240]}")
                    break
                if planner_failed(e):
                    # The planner is struggling, not the game: wait longer each time, never reload the page.
                    wait = planner_wait(e, consecutive_errors)
                    log.warning(
                        "turn %d: planner error %d in a row (%s); waiting %.0fs before the next turn",
                        turn,
                        consecutive_errors,
                        said,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    continue
                log.exception("turn %d failed", turn)
                if consecutive_errors >= 5:
                    self.finding("harness_error", "warning", f"5 turns failed in a row, last: {rec.error}", turn)
                    try:
                        await self._recover("the harness kept failing", turn, None)
                    except Exception:
                        log.exception("recovery failed")
                    consecutive_errors = 0
                await asyncio.sleep(2)
            finally:
                self.turns.append(rec)
                self._write("turns.jsonl", rec.__dict__)
        self.time_up = not self.finished

    def summary(self) -> dict:
        plan = [t.plan_total_s for t in self.turns if t.plan_total_s]
        first = [t.plan_first_s for t in self.turns if t.plan_first_s]

        def pct(xs: list[float], q: float) -> float | None:
            if not xs:
                return None
            xs = sorted(xs)
            return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2)

        by_sev: dict[str, int] = {}
        for f in self.findings:
            by_sev[f.severity] = by_sev.get(f.severity, 0) + 1
        out = {
            "profile": self.p.name,
            "mode": self.mode,
            "task": self.task.name if self.task else None,
            "verdict": self.verdict,
            "verdict_reason": self.verdict_reason,
            "planner": self.planner_spec,
            "run_folder": str(self.dir),
            "turns": len(self.turns),
            "failed_turns": sum(1 for t in self.turns if t.error),
            "goals": self.goals_done,
            "findings": by_sev,
            "recoveries": self.recoveries,
            "plan_seconds": {"median": round(statistics.median(plan), 2) if plan else None, "p90": pct(plan, 0.9)},
            "first_line_seconds": {
                "median": round(statistics.median(first), 2) if first else None,
                "p90": pct(first, 0.9),
            },
            "judge": self.judge.stats() if hasattr(self, "judge") else None,
        }
        return out

    async def close(self) -> None:
        try:
            self.inspector.stop()
        except Exception:
            pass
        svc_mod.stop(getattr(self, "running", []))
        if self.rec:
            await asyncio.to_thread(self.rec.stop)
        if self.mode == "verify" and self.verdict is None:
            g = self.goal.text if self.goals else "?"
            if self.time_up:
                self._finish("fail", f"time ran out ({self.minutes:.0f} min) on goal {self.goal_i + 1}: {g}")
            else:  # Ctrl+C, a kill, or setup breaking: that says nothing about the game
                self._finish("error", f"the run was stopped before its time was up, on goal {self.goal_i + 1}: {g}")
        self.event("end")
        s = self.summary()
        (self.dir / "summary.json").write_text(json.dumps(s, indent=2))
        video = await asyncio.to_thread(self.rec.make_replay) if self.rec else None
        from .replay import write_replay

        clock = self.rec.video_time if self.rec else None
        page = write_replay(self.dir, s, video, rotation=self.p.rotation, started=self.started, clock=clock)
        log.info("replay page: %s", page)
        self.replay_url = await asyncio.to_thread(upload_if_configured, self.p, self.dir)
        log.info("summary: %s", json.dumps(s))
