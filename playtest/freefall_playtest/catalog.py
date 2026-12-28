"""The catalog of games the playtester knows: one folder per game, called by its name.

  playtest/games/
    <game>/              the folder's name is the game's name
      game.toml          its profile (profile.py): how to start it, what the bot is told, goals, bug checks
      tasks/<task>.toml  one piece of work to verify each, called by its file's name
    shared/              settings games have in common; no game.toml, so it is not a game
      common.toml        every game: the phone, the planner, the judge and their keys
      new-game.toml      what `new` starts a game from

Adding a game is adding a folder: `make playtest-new GAME=my-game` writes one to fill in.

A game that must not be in this repo stays in its own: any folder laid out the same way is part of the
catalog once it is linked, with `make playtest-link DIR=/path/to/that/repo/playtest`. Links are kept
on each machine, in `~/.freefall/playtest/games.txt` (one folder a line), never in this repo. A linked
folder's files can include the shared ones here.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import profile as profile_mod
from .profile import GAME_FILE, ProfileError, Task, load, load_task

log = logging.getLogger("playtest.catalog")

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SHARED = "shared"


@dataclass
class Game:
    name: str
    path: Path  # its game.toml
    title: str = ""
    kind: str = ""
    tasks: list[Task] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # why it cannot be played as it is


def links_file() -> Path:
    return Path.home() / ".freefall" / "playtest" / "games.txt"


def links() -> list[Path]:
    """The folders of games linked on this machine, whether or not they are there now."""
    f = links_file()
    try:
        lines = [x.strip() for x in f.read_text(encoding="utf-8-sig").splitlines()]
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as e:
        raise ProfileError(f"cannot read the linked game folders in {f}: {e}") from None
    # A path that is not a full one is read from the home folder, never from where the command runs.
    return [(Path.home() / Path(x).expanduser()).resolve() for x in lines if x and not x.startswith("#")]


def missing() -> list[Path]:
    """Linked folders that are not on this machine now: moved, or on a disk that is not connected."""
    return [d for d in links() if not d.is_dir()]


def link(folder: str | Path) -> tuple[Path, bool]:
    """Make a folder of games part of the catalog on this machine: the folder, and whether it is new to it."""
    d = Path(folder).expanduser().resolve()
    if not d.is_dir():
        raise ProfileError(f"no folder at {d}")
    if not _games_in(d):
        near = next((n for n in (d / "playtest", d.parent) if _games_in(n)), None)
        raise ProfileError(
            f"no games in {d}: a game is a folder in it with a {GAME_FILE}"
            + (f"; did you mean {near}?" if near else "")
        )
    if d in roots():
        return d, False
    f = links_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    had = f.read_text(encoding="utf-8-sig") if f.exists() else "# Folders of games the playtester also knows.\n"
    f.write_text(had + ("" if had.endswith("\n") or not had else "\n") + f"{d}\n", encoding="utf-8")
    log.info("linked %s in %s", d, f)
    return d, True


def roots() -> list[Path]:
    """Every folder games are looked for in, this repo's first."""
    return list(dict.fromkeys([profile_mod.GAMES.resolve(), *links()]))


def _games_in(root: Path) -> list[Path]:
    return sorted(d for d in root.iterdir() if (d / GAME_FILE).is_file()) if root.is_dir() else []


def _folders() -> list[Path]:
    return [d for root in roots() for d in _games_in(root)]


def games() -> list[Game]:
    """Every game, read and checked. One that is broken is listed with what is wrong, and hides no other."""
    out: list[Game] = []
    for d in _folders():
        g = Game(d.name, d / GAME_FILE, title=d.name)
        try:
            p = load(g.path, look=True)
            g.title, g.kind = p.title, p.kind
            if p.repo and not p.repo.is_dir():
                g.errors.append(f"its code is not at {p.repo} on this machine")
        except (ProfileError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            g.errors.append(str(e) or type(e).__name__)
        for t in task_files(d):
            try:
                g.tasks.append(load_task(t))
            except (ProfileError, OSError, ValueError, TypeError) as e:
                g.errors.append(str(e))
        if any(o.name == g.name for o in out):
            g.errors.append("another game has this name")
        out.append(g)
    return out


def is_path(ref: str) -> bool:
    """A path to a profile or a task, rather than a name in the catalog."""
    return "/" in ref or ref.startswith("~") or ref.endswith(".toml")


def find(ref: str) -> Path:
    """The profile `ref` stands for: a game's name in the catalog, or a path to a profile or a game's folder."""
    ref = ref.strip()
    if not ref:
        raise ProfileError("which game? " + _known([d.name for d in _folders()]))
    if is_path(ref):
        p = Path(ref).expanduser()
        return p / GAME_FILE if p.is_dir() else p
    found = [d for d in _folders() if d.name == ref.lower()]
    if len(found) == 1:
        return found[0] / GAME_FILE
    if found:
        raise ProfileError(f"{ref} is in the catalog twice: {', '.join(map(str, found))}. Give the path of one")
    raise ProfileError(_unknown("game", ref, [d.name for d in _folders()]))


def task_files(folder: Path) -> list[Path]:
    return sorted((folder / "tasks").glob("*.toml"))


def find_task(ref: str, profile_path: Path) -> Path:
    """The task `ref` stands for: a name in the game's `tasks` folder, or a path. Empty: its only task."""
    ref = ref.strip()
    if is_path(ref):
        return Path(ref).expanduser()
    files = {f.stem: f for f in task_files(profile_path.expanduser().resolve().parent)}
    if not ref and len(files) == 1:
        return next(iter(files.values()))
    if not ref:
        raise ProfileError("which task? " + _known(list(files), "tasks"))
    if ref in files:
        return files[ref]
    raise ProfileError(_unknown("task", ref, list(files)))


def _known(names: list[str], what: str = "games") -> str:
    known = f"{what}: {', '.join(names)}" if names else f"there are no {what} yet"
    away = missing() if what == "games" else []
    return known + (f"; not on this machine now: {', '.join(map(str, away))}" if away else "")


def _unknown(what: str, ref: str, names: list[str]) -> str:
    near = difflib.get_close_matches(ref.lower(), names, 1)
    return (
        f"no {what} called {ref!r}" + (f"; did you mean {near[0]}?" if near else "") + f" ({_known(names, what + 's')})"
    )


def new(name: str, *, within: str | Path | None = None) -> Path:
    """Start a game: its folder with a game.toml to fill in. `within`: in this folder of games, kept in
    another repo and linked, instead of in this repo."""
    if not NAME.fullmatch(name) or name == SHARED:
        raise ProfileError(f"{name!r} cannot be a game's name: use small letters, digits and dashes, like my-game")
    home = Path(within).expanduser().resolve() if within else profile_mod.GAMES
    if not home.parent.is_dir():
        raise ProfileError(f"no folder at {home.parent}")
    for root in (home, *roots()):
        if (root / name).exists():
            raise ProfileError(f"{root / name} is already there")
    folder = home / name
    text = (profile_mod.GAMES / SHARED / "new-game.toml").read_text()
    (folder / "tasks").mkdir(parents=True)
    f = folder / GAME_FILE
    f.write_text(text.replace("My Game", name.replace("-", " ").title()))
    log.info("new game %s", f)
    if within:
        link(home)
    return f


def listing(found: list[Game], away: list[Path] | None = None) -> str:
    """The catalog as text: each game, its tasks with what they verify, and what is wrong with it. `away`:
    linked folders that are not there (missing)."""
    lines = []
    if not found:
        lines += [
            "The catalog has no games on this machine.",
            "Start one:                       make playtest-new GAME=my-game",
            "Use the games of another repo:   make playtest-link DIR=/path/to/that/repo/playtest",
        ]
    for g in found:
        lines.append(f"{g.name}: {g.title}" + (f" ({g.kind})" if g.kind else ""))
        if g.path.parent.parent != profile_mod.GAMES.resolve():
            lines.append(f"  in {g.path.parent}")
        lines += [f"  task {t.path.stem}: {t.text or t.goals[0].text}" for t in g.tasks]
        lines += [f"  PROBLEM {e}" for e in g.errors]
    lines += [f"PROBLEM no folder at {d}, linked in {links_file()}" for d in away or []]
    return "\n".join(lines)
