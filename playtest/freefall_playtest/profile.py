"""A game's playtest profile: one TOML file, in the catalog (catalog.py) or anywhere else.

Everything game-specific is here (how to start it, where it runs, what the bot
is told, what it should try, what counts as a bug), so the harness itself
works for any game. Games can share a file (`include = ["common.toml"]`): it is looked for beside the
profile, then in the `shared` folder of its catalog, then in the playtester's own `games/shared`.

A game whose code is somewhere else on this machine says where (`[game] repo = "~/dev/my-game"`);
`{repo}` in a service's cmd, cwd or env stands for that folder. Any other path is read from the folder
of the file it is written in.

A *task* (`load_task`) is a smaller TOML for verifying one piece of work: its goals replace the
profile's, they run once in order, and the run ends with a pass or fail verdict. A task can name the
saved game it starts from (`save = "level-3"`): the profile's `account.save_cmd` puts it in place.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("playtest.profile")

GAMES = Path(__file__).resolve().parent.parent / "games"  # the catalog in this repo
GAME_FILE = "game.toml"  # a catalog game's profile; its folder's name is the game's name
REPO = "{repo}"


class ProfileError(ValueError):
    pass


@dataclass
class Service:
    name: str
    cmd: list[str]
    cwd: Path
    env: dict[str, str]
    port: int  # already listening = reused as it is, never started twice
    ready: str  # regex in its output that says it is up


@dataclass
class Goal:
    text: str
    until: str = ""  # JS expression; truthy = goal reached (checked every turn)
    progress: str = ""  # JS expression; reached when its value differs from the one at the goal's start
    minutes: float = 15.0  # give up on this goal after this long (soak: move on; verify: fail)
    repeat: bool = False  # soak only: start the same goal again when reached (e.g. "the next quest step")
    judge: bool = True  # with no until/progress, the decision model must confirm the bot's "done"
    already_ok: bool = False  # verify: an `until` already true when the goal starts counts (a precondition)


@dataclass
class Task:
    """One piece of work to verify: the goals that prove it, run once, in order."""

    name: str
    path: Path
    text: str
    goals: list[Goal]
    notes: str = ""
    save: str = ""  # the saved game it starts from: a name the profile's account.save_cmd knows


@dataclass
class LogRule:
    pattern: re.Pattern
    severity: str  # "bug", "warning", "info"
    label: str


@dataclass
class Profile:
    name: str
    path: Path
    root: Path  # the folder the profile sits in; relative paths are read from here
    # device
    simulator: str
    device_type: str
    runtime: str
    scale: float
    orientation: str  # "portrait", "landscape-left", "landscape-right"
    url: str
    page_match: str
    # bot
    planner: str
    max_tokens: int
    effort: str  # the planner's reasoning effort per turn ("low" keeps a turn quick); "" = the model's default
    notes: str
    goals: list[Goal]
    prelude: list[Goal]  # run first in every mode (e.g. sign in and enter the world), never repeated
    decider: str  # Freefall decision model for the judge ("jev", "structured:<provider>", "" = off)
    env_file: list[str]  # NAME=value files the keys below are read from, in order (outside any repo)
    env_keys: list[str]
    account: dict[str, str]
    state_probe: str
    account_emulator_url: str
    account_project: str
    save_cmd: list[str]  # puts a task's `save` in place for the test account; {save}, {uid}, {repo}
    # oracles
    log_rules: list[LogRule]
    stuck_turns: int
    console_ignore: list[re.Pattern]
    simulator_faults: list[re.Pattern]  # console lines the simulator causes, not the game: findings of "info"
    services: list[Service] = field(default_factory=list)
    storage: dict = field(default_factory=dict)  # [storage]: region, bucket, env_file, keep_local_video
    title: str = ""
    kind: str = ""  # "puzzle", "racing": shown in the catalog's list
    repo: Path | None = None  # the game's own code on this machine; `{repo}` in a service

    @property
    def rotation(self) -> int:
        return {"portrait": 0, "landscape-left": 270, "landscape-right": 90}[self.orientation]


def _account(name: str, spec: dict, make: bool = True) -> dict[str, str]:
    """Throwaway test credentials for a local sign-in emulator, made once and kept per machine.

    They are never real: the profile must say the sign-in is an emulator (`account.emulator = true`).
    Kept in ~/.freefall/playtest/<profile>/account.json (mode 600), outside every repo.
    """
    if not spec:
        return {}
    if not spec.get("emulator"):
        raise ProfileError("account: only emulator (throwaway) accounts are supported; set account.emulator = true")
    if not make:  # the profile is only being looked at: nothing is written
        return {}
    folder = Path.home() / ".freefall" / "playtest" / name
    folder.mkdir(parents=True, exist_ok=True)
    f = folder / "account.json"
    if f.exists():
        return json.loads(f.read_text())
    tag = secrets.token_hex(3)
    acct = {
        "email": spec.get("email", f"playtest-{tag}@example.test"),
        "password": "pt-" + secrets.token_urlsafe(12),
        "name": spec.get("name", f"Tester{tag[:4]}"),
    }
    f.write_text(json.dumps(acct, indent=2))
    os.chmod(f, 0o600)
    return acct


def _emulator_url(spec: dict) -> str:
    url = str(spec.get("emulator_url", "")).rstrip("/")
    if url and not re.match(r"^http://(127\.0\.0\.1|localhost|\[::1\]):\d+$", url):
        raise ProfileError(f"account.emulator_url must be a loopback http address, not {url!r}")
    return url


def _save_cmd(spec: dict, code: Path | None) -> list[str]:
    cmd = spec.get("save_cmd", [])
    if not isinstance(cmd, list) or not all(isinstance(c, str) for c in cmd):
        raise ProfileError("account.save_cmd must be a list of strings")
    if cmd and not spec.get("emulator_url"):
        raise ProfileError("account.save_cmd needs account.emulator_url: the account's id comes from there")
    return [_in_repo(c, code, "account.save_cmd") for c in cmd]


def _goals(items: list, where: str) -> list[Goal]:
    out = []
    for i, g in enumerate(items):
        if not isinstance(g, dict) or not g.get("text"):
            raise ProfileError(f"{where}[{i}]: needs text")
        if g.get("until") and g.get("progress"):
            raise ProfileError(f"{where}[{i}]: give until or progress, not both")
        out.append(
            Goal(
                text=g["text"],
                until=g.get("until", ""),
                progress=g.get("progress", ""),
                minutes=float(g.get("minutes", 15)),
                repeat=bool(g.get("repeat", False)),
                judge=bool(g.get("judge", True)),
                already_ok=bool(g.get("already_ok", where == "prelude")),
            )
        )
    return out


def load_task(path: str | Path) -> Task:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise ProfileError(f"no task at {p}")
    try:
        d = tomllib.loads(p.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ProfileError(f"{p}: {e}") from e
    goals = _goals(d.get("goals", []), "goals")
    if not goals:
        raise ProfileError(f"{p}: a task needs at least one [[goals]] entry")
    return Task(
        name=d.get("name") or p.stem,
        path=p,
        text=d.get("text", ""),
        goals=goals,
        notes=d.get("notes", "").strip(),
        save=str(d.get("save", "")).strip(),
    )


def load_env_keys(files: str | list[str], names: list[str]) -> list[str]:
    """Put the named keys from NAME=value files into the environment (what is already set wins).

    Returns the names loaded; values are never logged or returned. A missing file is logged and skipped.
    """
    if isinstance(files, str):
        files = [files] if files else []
    loaded: list[str] = []
    for file in files:
        f = Path(file).expanduser()
        if not f.exists():
            log.warning("key file %s does not exist", f)
            continue
        loaded += _load_env_file(f, names)
    return loaded


def _load_env_file(f: Path, names: list[str]) -> list[str]:
    if not names:
        return []
    loaded = []
    for line in f.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        if k in names and not os.environ.get(k):
            os.environ[k] = v.strip().strip('"').strip("'")
            loaded.append(k)
    return loaded


def _merge(base: dict, over: dict) -> dict:
    """Tables merge key by key; anything else (strings, arrays of goals or services) the profile replaces."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _included(p: Path, name: str) -> Path:
    """Where `include = ["name"]` in the file `p` points: beside it, its catalog's shared folder, then ours."""
    places = [p.parent / name, p.parent.parent / "shared" / name, GAMES / "shared" / name]
    return next((x for x in places if x.is_file()), places[0]).resolve()


def _anchor_paths(d: dict, folder: Path) -> None:
    """Relative paths are read from the folder of the file they are written in, wherever that is included."""
    for s in d.get("services", []):
        if isinstance(s, dict) and REPO not in str(s.get("cwd", "")):
            s["cwd"] = str((folder / Path(str(s.get("cwd", "."))).expanduser()).resolve())
    game = d.get("game")
    if isinstance(game, dict) and game.get("repo"):
        game["repo"] = str((folder / Path(str(game["repo"])).expanduser()).resolve())


def _in_repo(value: str, repo: Path | None, service: str) -> str:
    if REPO not in value:
        return value
    if repo is None:
        raise ProfileError(f"service {service}: uses {REPO}, but the profile has no game.repo")
    return value.replace(REPO, str(repo))


def _read_with_includes(p: Path, seen: tuple[Path, ...] = ()) -> dict:
    """Read a profile; `include = ["common.toml"]` (see _included) is read first and the profile laid over it.

    Lets games share their servers, account, oracles and storage, so they cannot drift apart.
    """
    if p in seen:
        raise ProfileError(f"include loop: {' -> '.join(str(x.name) for x in (*seen, p))}")
    if not p.exists():
        raise ProfileError(
            f"no profile at {p}" if not seen else f"{seen[-1].name} includes {p.name}, which does not exist"
        )
    try:
        d = tomllib.loads(p.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ProfileError(f"{p}: {e}") from e
    inc = d.pop("include", [])
    if isinstance(inc, str):
        inc = [inc]
    _anchor_paths(d, p.parent)
    merged: dict = {}
    for i in inc:
        merged = _merge(merged, _read_with_includes(_included(p, i), (*seen, p)))
    if inc:
        log.debug("profile %s includes %s", p.name, ", ".join(inc))
    return _merge(merged, d)


def load(path: str | Path, *, repo: str | Path | None = None, look: bool = False) -> Profile:
    """Read a profile. `repo`: use this copy of the game's code (a worktree, say) instead of the
    profile's own. `look`: only read it; the test account is not made."""
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise ProfileError(f"no profile at {p}")
    d = _read_with_includes(p)
    root = p.parent
    if p.name == GAME_FILE:
        name = root.name
        if d.get("name", name) != name:
            raise ProfileError(f"{p}: a catalog game is named by its folder ({name}); remove name = {d['name']!r}")
    else:
        name = d.get("name") or p.stem

    dev = d.get("device", {})
    orient = dev.get("orientation", "portrait")
    if orient not in ("portrait", "landscape-left", "landscape-right"):
        raise ProfileError(f"device.orientation must be portrait, landscape-left or landscape-right, not {orient!r}")
    game = d.get("game", {})
    if "url" not in game:
        raise ProfileError("game.url is required")
    code = repo or game.get("repo")
    code = Path(code).expanduser().resolve() if code else None

    services = []
    for s in d.get("services", []):
        cmd = s.get("cmd")
        if not cmd or not isinstance(cmd, list) or "port" not in s:
            raise ProfileError(f"service {s.get('name', '?')}: needs cmd (a list) and port")
        svc = s.get("name", cmd[0])
        services.append(
            Service(
                name=svc,
                cmd=[_in_repo(str(c), code, svc) for c in cmd],
                cwd=Path(_in_repo(s["cwd"], code, svc)).resolve(),
                env={k: _in_repo(str(v), code, svc) for k, v in s.get("env", {}).items()},
                port=int(s["port"]),
                ready=s.get("ready", ""),
            )
        )

    goals = _goals(d.get("goals", []), "goals")
    if not goals:
        raise ProfileError("at least one [[goals]] entry is required")
    prelude = _goals(d.get("prelude", []), "prelude")

    oracle = d.get("oracles", {})
    rules = []
    for r in oracle.get("log", []):
        try:
            rules.append(LogRule(re.compile(r["pattern"]), r.get("severity", "bug"), r.get("label", r["pattern"])))
        except re.error as e:
            raise ProfileError(f"oracles.log pattern {r.get('pattern')!r}: {e}") from e

    bot = d.get("bot", {})
    return Profile(
        name=name,
        path=p,
        root=root,
        simulator=dev.get("name", f"Playtest {name}"),
        device_type=dev.get("type", "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"),
        runtime=dev.get("runtime", "com.apple.CoreSimulator.SimRuntime.iOS-26-3"),
        scale=float(dev.get("scale", 3)),
        orientation=orient,
        url=game["url"],
        page_match=game.get("page_match", game["url"].split("?")[0]),
        planner=bot.get("planner", "chatgpt:"),
        max_tokens=int(bot.get("max_tokens", 600)),
        notes=bot.get("notes", "").strip(),
        goals=goals,
        prelude=prelude,
        decider=bot.get("decider", ""),
        env_file=[bot["env_file"]] if isinstance(bot.get("env_file"), str) else list(bot.get("env_file", [])),
        effort=str(bot.get("effort", "")),
        env_keys=list(bot.get("env_keys", [])),
        account=_account(name, d.get("account", {}), make=not look),
        state_probe=game.get("state_probe", "").strip(),
        account_emulator_url=_emulator_url(d.get("account", {})),
        account_project=str(d.get("account", {}).get("project", "")),
        save_cmd=_save_cmd(d.get("account", {}), code),
        log_rules=rules,
        stuck_turns=int(oracle.get("stuck_turns", 6)),
        console_ignore=[re.compile(x) for x in oracle.get("console_ignore", [])],
        simulator_faults=[re.compile(x) for x in oracle.get("simulator_faults", [])],
        services=services,
        storage=dict(d.get("storage", {})),
        title=str(game.get("title", "")) or name,
        kind=str(game.get("kind", "")),
        repo=code,
    )
