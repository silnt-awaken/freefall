"""The catalog of games: found by name, checked, listed, started and run. Offline: nothing is played."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from freefall_playtest import catalog, cli, services
from freefall_playtest import profile as P

REPO = Path(__file__).resolve().parents[2]
OURS = P.GAMES  # the real one, before a test points it elsewhere
GAME = '[game]\nurl = "http://localhost/"\n[[goals]]\ntext = "play"\n'
TASK = 'text = "it works"\n[[goals]]\ntext = "do it"\nuntil = "true"\n'


def add(root: Path, name: str, text: str = GAME, **tasks: str) -> Path:
    folder = root / name
    (folder / "tasks").mkdir(parents=True)
    (folder / "game.toml").write_text(text)
    for t, body in tasks.items():
        (folder / "tasks" / f"{t}.toml").write_text(body)
    return folder / "game.toml"


@pytest.fixture
def games(tmp_path, monkeypatch):
    """An empty catalog with the shared settings of the real one."""
    root = tmp_path / "games"
    shutil.copytree(OURS / "shared", root / "shared")
    monkeypatch.setattr(P, "GAMES", root)
    return root


@pytest.fixture
def played(monkeypatch):
    """What `run` would have played."""
    got = []

    async def play(args, prof, task):
        got.append((prof, task))
        return 0

    monkeypatch.setattr(cli, "_play", play)
    return got


# ------------------------------------------------------------------ this repo's own games


def test_every_game_in_this_repo_can_be_played_and_so_can_a_new_one(home):
    found = catalog.games()
    for g in found:
        assert catalog.NAME.fullmatch(g.name) and g.name != "shared"
        # The game's code is on the machine that plays it, not on every machine that runs this test.
        assert [e for e in g.errors if "on this machine" not in e] == [], g.name
        assert catalog.find(g.name) == g.path
        for t in g.tasks:
            assert t.name == t.path.stem and t.text, f"{g.name}: {t.path.name}"
    assert "shared" not in [g.name for g in found]
    assert not (home / ".freefall").exists()  # listing makes no test account
    assert P.load(OURS / "shared" / "new-game.toml", look=True).simulator == "Playtest iPhone"


# ------------------------------------------------------------------ finding a game and a task


def test_a_game_is_found_by_name_or_by_path(games, tmp_path):
    f = add(games, "chess")
    assert catalog.find("chess") == catalog.find(" Chess ") == catalog.find(str(f.parent)) == catalog.find(str(f)) == f
    # A profile kept anywhere else, as before the catalog.
    assert catalog.find("some/where/chess.toml") == Path("some/where/chess.toml")
    assert catalog.find("chess.toml") == Path("chess.toml")
    with pytest.raises(P.ProfileError, match="did you mean chess"):
        catalog.find("ches")
    with pytest.raises(P.ProfileError, match="which game.*chess"):
        catalog.find("")
    with pytest.raises(P.ProfileError, match="no game called 'shared'"):
        catalog.find("shared")


def test_the_games_of_another_repo_are_found_once_linked(games, home, tmp_path, capsys):
    code = tmp_path / "their code"
    theirs = code / "playtest"
    f = add(theirs, "secret", 'include = ["studio.toml"]\n' + GAME, first=TASK)
    (theirs / "shared").mkdir()
    # Their shared file, on top of this repo's, says where the code is from where it is itself.
    (theirs / "shared" / "studio.toml").write_text('include = ["common.toml"]\n[game]\nrepo = "../.."\n')
    with pytest.raises(P.ProfileError, match="no game called 'secret'"):
        catalog.find("secret")
    assert cli.main(["link", str(theirs)]) == 0 and "Linked" in capsys.readouterr().out
    assert catalog.find("secret") == f and catalog.find_task("", f).stem == "first"
    p = P.load(f)
    assert (p.repo, p.simulator) == (code, "Playtest iPhone")
    assert cli.main(["list"]) == 0
    assert f"secret: secret\n  in {f.parent}\n  task first: it works" in capsys.readouterr().out
    # Linked once, however it is written; a name in both places is never guessed.
    assert cli.main(["link", f"{theirs}/../playtest/"]) == 0 and "Already" in capsys.readouterr().out
    assert catalog.links_file().read_text().count(str(theirs)) == 1
    add(games, "secret")
    with pytest.raises(P.ProfileError, match="twice"):
        catalog.find("secret")
    assert "another game has this name" in catalog.listing(catalog.games())


def test_a_link_to_nothing_is_refused_and_one_that_went_away_is_told(games, home, tmp_path, capsys):
    theirs = tmp_path / "code" / "playtest"
    f = add(theirs, "secret")
    for folder, says in (
        (tmp_path / "gone", "no folder at"),
        (tmp_path / "code", f"did you mean {theirs}"),
        (f.parent, f"did you mean {theirs}"),
        (home, "no games in"),
    ):
        assert cli.main(["link", str(folder)]) == 2
        assert says in capsys.readouterr().err
    assert not catalog.links_file().exists()
    # Written by hand: a comment, an empty line, a path from the home folder, no line end.
    catalog.links_file().parent.mkdir(parents=True)
    catalog.links_file().write_text("# mine\n\n~/away/playtest")
    add(games, "chess")
    assert cli.main(["link", str(theirs)]) == 0 and cli.main(["list"]) == 1
    out = capsys.readouterr().out
    assert "chess: chess" in out and "secret: secret" in out
    assert f"PROBLEM no folder at {home / 'away/playtest'}" in out
    with pytest.raises(P.ProfileError, match="not on this machine now: .*away/playtest"):
        catalog.find("other")
    assert catalog.find("secret") == f


def test_a_task_is_found_by_name_by_path_or_as_the_only_one(games):
    f = add(games, "chess", first=TASK)
    first = f.parent / "tasks" / "first.toml"
    assert catalog.find_task("first", f) == catalog.find_task("", f) == first
    assert catalog.find_task("/x/other.toml", f) == Path("/x/other.toml")
    (f.parent / "tasks" / "second.toml").write_text(TASK)
    with pytest.raises(P.ProfileError, match="which task.*first, second"):
        catalog.find_task("", f)
    with pytest.raises(P.ProfileError, match="did you mean first"):
        catalog.find_task("frist", f)
    with pytest.raises(P.ProfileError, match="there are no tasks yet"):
        catalog.find_task("", add(games, "empty"))


# ------------------------------------------------------------------ the list


def test_a_broken_game_is_listed_with_its_problem_and_hides_no_other(games):
    add(games, "good", GAME.replace("[game]", '[game]\ntitle = "Good"\nkind = "puzzle"'), first=TASK)
    add(games, "no-goals", '[game]\nurl = "http://localhost/"\n')
    add(games, "not-toml", "[game\n")
    add(games, "wrong-shape", 'game = "x"\n')
    add(games, "bad-task", GAME, first='text = "no goals"\n')
    add(games, "elsewhere", GAME.replace("[game]", '[game]\nrepo = "/nowhere/at/all"'))
    text = catalog.listing(catalog.games())
    assert "good: Good (puzzle)\n  task first: it works" in text
    assert [bool(g.errors) for g in catalog.games()] == [True, True, False, True, True, True]
    assert "/nowhere/at/all on this machine" in text
    assert cli.main(["list"]) == 1


def test_an_empty_catalog_says_how_to_start_a_game(games, capsys):
    assert cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "make playtest-new GAME=" in out and "make playtest-link DIR=" in out


# ------------------------------------------------------------------ shared settings and the game's code


def test_shared_settings_paths_and_the_games_own_code(games, tmp_path):
    code = tmp_path / "my code"
    (games / "shared" / "studio.toml").write_text(
        f'include = ["common.toml"]\n[game]\nrepo = "{code}"\n'
        '[[services]]\nname = "auth"\ncmd = ["emu", "--data={repo}/state"]\ncwd = "studio"\nport = 1\n'
        '[[services]]\nname = "web"\ncmd = ["serve"]\ncwd = "{repo}/web"\nport = 2\nenv = { DATA = "{repo}/d", N = 3 }\n'
    )
    f = add(games, "chess", 'include = ["studio.toml"]\n' + GAME)
    p = P.load(f)
    auth, web = p.services
    assert (p.name, p.repo, p.simulator) == ("chess", code, "Playtest iPhone")
    assert auth.cmd == ["emu", f"--data={code}/state"]
    assert auth.cwd == (games / "shared" / "studio").resolve()  # beside the file that says so
    assert (web.cwd, web.env) == (code / "web", {"DATA": f"{code}/d", "N": "3"})
    # Another copy of the game's code for one run: a worktree.
    other = P.load(f, repo=tmp_path / "tree")
    assert other.services[1].cwd == tmp_path / "tree" / "web"


def test_repo_in_a_service_needs_the_game_to_say_where_it_is(games):
    f = add(games, "chess", GAME + '[[services]]\ncmd = ["x"]\ncwd = "{repo}"\nport = 1\n')
    with pytest.raises(P.ProfileError, match="no game.repo"):
        P.load(f)


def test_a_catalog_games_name_is_its_folders(games):
    assert P.load(add(games, "chess")).name == "chess"
    with pytest.raises(P.ProfileError, match="named by its folder"):
        P.load(add(games, "other", 'name = "chess"\n' + GAME))


# ------------------------------------------------------------------ starting a game


def test_new_writes_a_game_that_loads(games, home, capsys):
    assert cli.main(["new", "my-game"]) == 0
    assert "GAME=my-game" in capsys.readouterr().out
    p = P.load(catalog.find("my-game"))
    assert (p.name, p.title) == ("my-game", "My Game") and not catalog.games()[0].errors
    for bad in ("my-game", "My Game", "../out", "shared", "-x", ""):
        with pytest.raises(P.ProfileError):
            catalog.new(bad)
    # In another repo: its folder of games is made and linked.
    code = home / "code"
    assert cli.main(["new", "hidden", "--in", str(code / "playtest")]) == 2 and not code.exists()
    code.mkdir()
    assert cli.main(["new", "hidden", "--in", str(code / "playtest")]) == 0
    assert catalog.find("hidden") == code / "playtest" / "hidden" / "game.toml"
    assert catalog.links() == [code / "playtest"]


# ------------------------------------------------------------------ running


def test_run_takes_names_and_paths(games, tmp_path, played):
    f = add(games, "chess", first=TASK)
    # The way it was called before: a profile and a task by path, anywhere.
    old, task = tmp_path / "old.toml", tmp_path / "t.toml"
    old.write_text('name = "mine"\n' + GAME)
    task.write_text(TASK)
    for argv in (
        ["chess"],
        ["chess", "--task", "first"],
        ["chess", "--task", ""],
        [str(f), "--task", "first"],
        [str(old), "--task", str(task)],
    ):
        assert cli.main(["run", *argv]) == 0
    assert [(p.name, t.name if t else None) for p, t in played] == [
        ("chess", None),
        ("chess", "first"),
        ("chess", "first"),
        ("chess", "first"),
        ("mine", "t"),
    ]


def test_run_says_what_is_wrong_and_plays_nothing(games, tmp_path, played, capsys):
    add(games, "chess", GAME.replace("[game]", '[game]\nrepo = "/nowhere/at/all"'))
    for argv, says in (
        (["nope"], "no game called 'nope'"),
        (["chess", "--task", "nope"], "no task called 'nope'"),
        (["chess"], "not at /nowhere/at/all"),
        ([str(tmp_path / "gone.toml")], "no profile at"),
    ):
        assert cli.main(["run", *argv]) == 2
        assert says in capsys.readouterr().err
    assert cli.main(["run", "chess", "--repo", str(tmp_path)]) == 0 and len(played) == 1


def test_one_run_at_a_time_on_a_simulator(games, played, capsys):
    add(games, "chess", 'include = ["common.toml"]\n' + GAME)
    with services.only_run("Playtest iPhone", "another-game (first)"):
        assert cli.main(["run", "chess"]) == 2 and not played
        assert "Playtest iPhone is in use by a run of another-game (first)" in capsys.readouterr().err
        assert cli.main(["run", "chess", "--udid", "ANOTHER-PHONE"]) == 0
    assert cli.main(["run", "chess"]) == 0  # free again


def test_report_by_a_games_name_is_its_latest_run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    for i, run in enumerate(("chess/1", "chess-verify-first/2", "chess-two/3")):
        (tmp_path / run).mkdir(parents=True)
        s = tmp_path / run / "summary.json"
        s.write_text(f'"{run}"')
        import os

        os.utime(s, (i, i))
    assert cli.main(["report", "chess"]) == 0 and "chess-verify-first/2" in capsys.readouterr().out
    assert cli.main(["report"]) == 0 and "chess-two/3" in capsys.readouterr().out
    assert cli.main(["report", str(tmp_path / "chess" / "1")]) == 0 and "chess/1" in capsys.readouterr().out
    assert cli.main(["report", "another-game"]) == 1 and "no runs of another-game" in capsys.readouterr().out
    assert cli.main(["report", str(tmp_path / "gone")]) == 1


# ------------------------------------------------------------------ make


def make(*argv: str) -> subprocess.CompletedProcess:
    # -n prints what would run and runs none of it.
    return subprocess.run(["make", "-n", f"PY={sys.executable}", *argv], cwd=REPO, capture_output=True, text=True)


@pytest.mark.skipif(not shutil.which("make"), reason="no make")
def test_make_passes_names_and_paths_on():
    out = make("playtest-verify", "GAME=chess", "TASK=first-move", "MINUTES=20", "REPO=/a b").stdout
    assert 'run "chess" --minutes 20' in out and '--task "first-move"' in out and '--repo "/a b"' in out
    out = make("playtest-verify", "PROFILE=/g/chess.toml", "TASK=/g/tasks/t.toml").stdout
    assert 'run "/g/chess.toml" --minutes 30' in out and '--task "/g/tasks/t.toml"' in out
    assert 'run "/g/chess.toml"' in make("playtest", "PROFILE=/g/chess.toml").stdout
    assert "--task" not in make("playtest", "GAME=chess").stdout
    assert 'doctor "/g/chess.toml"' in make("playtest-doctor", "PROFILE=/g/chess.toml").stdout
    assert 'link "/g/my games"' in make("playtest-link", "DIR=/g/my games").stdout
    assert 'new "chess" --in "/g/my games"' in make("playtest-new", "GAME=chess", "IN=/g/my games").stdout
    assert "--in" not in make("playtest-new", "GAME=chess").stdout
