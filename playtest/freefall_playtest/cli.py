"""`python -m freefall_playtest` (or `make playtest GAME=...` in the freefall folder).

GAME is a name in the catalog (playtest/games/ and linked folders, see catalog.py) or a path to a profile;
TASK a name in that game's tasks folder, or a path.

list                                                    the games and their tasks
new GAME [--in FOLDER]                                  start a game: a folder in the catalog to fill in
link FOLDER                                             add the games of another repo to this machine's catalog
run GAME [--minutes N] [--planner SPEC] [--udid UDID]   play unattended (soak), write a run folder
run GAME --task TASK                                    verify one piece of work: pass (exit 0) or fail (exit 1)
doctor GAME                                             check every piece without playing
report [GAME or RUN_FOLDER]                             print a run's summary and findings (default: the latest)
serve [--host H] [--port P]                             browse runs and replays (video seeking works)

Exit 2 means nothing was tested: no such game or task, another run on the simulator, or a broken setup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import signal
import sys
from pathlib import Path

from . import catalog
from . import profile as profile_mod

HERE = Path(__file__).resolve().parent.parent  # freefall/playtest
RUNS = HERE / "runs"


def idb_path() -> str:
    local = HERE / ".venv" / "bin" / "idb"
    return str(local) if local.exists() else (shutil.which("idb") or str(local))


def _logging(run_dir: Path | None, verbose: bool) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if run_dir:
        handlers.append(logging.FileHandler(run_dir / "run.log"))
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )


async def _run(args: argparse.Namespace) -> int:
    from .services import only_run

    path = catalog.find(args.game)
    task = None if args.task is None else profile_mod.load_task(catalog.find_task(args.task, path))
    prof = profile_mod.load(path, repo=args.repo)
    if prof.repo and not prof.repo.is_dir():
        raise profile_mod.ProfileError(
            f"{prof.name}: its code is not at {prof.repo}. Set game.repo in its profile, or give --repo (REPO=)"
        )
    with only_run(args.udid or prof.simulator, f"{prof.name}{f' ({task.name})' if task else ''}"):
        return await _play(args, prof, task)


async def _play(args: argparse.Namespace, prof: profile_mod.Profile, task: profile_mod.Task | None) -> int:
    from .runner import Run

    run = Run(
        prof,
        minutes=args.minutes,
        planner=args.planner,
        out_root=Path(args.out).resolve(),
        udid=args.udid,
        task=task,
        decider=args.decider,
        video=not args.no_video,
        marks=not args.no_marks,
        clear_storage=args.clear_storage,
    )
    _logging(run.dir, args.verbose)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await run.setup()
        play = asyncio.create_task(run.loop())
        waiter = asyncio.create_task(stop.wait())
        await asyncio.wait({play, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if not play.done():
            logging.getLogger("playtest").info("stopping on request")
            play.cancel()
        else:
            play.result()
    except Exception:
        logging.getLogger("playtest").exception("run failed")
        await run.close()
        print(json.dumps(run.summary(), indent=2))
        return 2
    await run.close()
    s = run.summary()
    print(json.dumps(s, indent=2))
    print(f"Replay: {getattr(run, 'replay_url', None) or run.dir / 'replay.html'}")
    if s["verdict"] == "error":
        print(f"\nERROR (not a verdict on the game): {s['verdict_reason']}\nEvidence: {run.dir}")
        return 2
    if task:
        print(f"\nVERDICT: {s['verdict'].upper()} - {s['verdict_reason']}\nEvidence: {run.dir}")
        return 0 if s["verdict"] == "pass" else 1
    return 0


async def _doctor(args: argparse.Namespace) -> int:
    from . import services
    from .device import SimDevice
    from .inspector import socket_for

    _logging(None, args.verbose)
    ok = True

    def line(good: bool, what: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("ok   " if good else "MISS ") + what)

    try:
        path = catalog.find(args.game)
        prof = profile_mod.load(path, repo=args.repo)
        line(True, f"profile {prof.name}: {len(prof.goals)} goals, planner {prof.planner} ({prof.path})")
    except profile_mod.ProfileError as e:
        line(False, f"profile: {e}")
        return 1
    if prof.repo:
        line(prof.repo.is_dir(), f"the game's code: {prof.repo}")
    for t in catalog.task_files(prof.root):
        try:
            line(True, f"task {t.stem}: {len(profile_mod.load_task(t).goals)} goals")
        except profile_mod.ProfileError as e:
            line(False, f"task {t.stem}: {e}")
    line(Path(idb_path()).exists(), f"idb client ({idb_path()})")
    line(bool(shutil.which("ios_webkit_debug_proxy")), "ios_webkit_debug_proxy (brew install ios-webkit-debug-proxy)")
    line(bool(shutil.which("idb_companion")), "idb_companion (brew install facebook/fb/idb-companion)")
    for s in prof.services:
        line(
            True,
            f"service {s.name}: port {s.port} "
            + ("in use (will be reused)" if services.listening(s.port) else "free (will be started)"),
        )
    try:
        udid = args.udid or SimDevice.find_or_create(prof.simulator, prof.device_type, prof.runtime)
        dev = SimDevice(udid, idb=idb_path(), scale=prof.scale, rotation=prof.rotation)
        line(True, f"simulator {prof.simulator}: {udid} ({dev.state()})")
        if dev.state() == "Booted":
            w, h = dev.upright_points()
            line(True, f"screenshot works: {w:.0f}x{h:.0f} points upright")
            try:
                socket_for(udid)
                line(True, "web inspector socket found")
            except Exception as e:
                line(False, str(e))
    except Exception as e:
        line(False, f"simulator: {e}")
    try:
        from freefall.providers import get_provider
        from freefall.redact import error_text

        get_provider(args.planner or prof.planner)
        line(True, f"planner {args.planner or prof.planner} can be created")
    except Exception as e:
        line(False, f"planner: {error_text(e)}")
    return 0 if ok else 1


def _report(args: argparse.Namespace) -> int:
    folder = Path(args.folder).expanduser() if args.folder else None
    if folder is None or (not catalog.is_path(args.folder) and not folder.exists()):
        # Runs are kept as <game>/<time> and <game>-verify-<task>/<time>.
        of = f"{args.folder.lower()}" if folder else ""
        runs = sorted(
            (p for p in RUNS.glob("*/*/summary.json") if not of or p.parts[-3].split("-verify-")[0] == of),
            key=lambda p: p.stat().st_mtime,
        )
        if not runs:
            print(f"no runs of {of} yet" if of else "no runs yet")
            return 1
        folder = runs[-1].parent
    if not folder.is_dir():
        print(f"no run at {folder}")
        return 1
    s = folder / "summary.json"
    if s.exists():
        print(s.read_text())
    g = folder / "goals.jsonl"
    if g.exists():
        for raw in g.read_text().splitlines():
            x = json.loads(raw)
            print(f"[{'PASS' if x['passed'] else 'FAIL':7}] t{x['turn']:<4} {x['how'][:120]}: {x['goal'][:120]}")
    f = folder / "findings.jsonl"
    if f.exists():
        for raw in f.read_text().splitlines():
            x = json.loads(raw)
            print(
                f"[{x['severity']:7}] t{x['turn']:<4} {x['kind']}: {x['detail'][:240]}"
                + (f"  ({folder / x['shot']})" if x.get("shot") else "")
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="freefall_playtest", description="Unattended bot playtester on Freefall")
    sub = ap.add_subparsers(dest="cmd", required=True)
    game = "a game's name in the catalog (see list), or a path to a profile"
    sub.add_parser("list", help="the games in the catalog and their tasks")
    n = sub.add_parser("new", help="start a game: a folder in the catalog to fill in")
    n.add_argument("name", help="small letters, digits and dashes, like my-game")
    n.add_argument(
        "--in", dest="within", metavar="FOLDER", help="in this folder of games, in another repo, and link it"
    )
    ln = sub.add_parser("link", help="add a folder of games kept in another repo to this machine's catalog")
    ln.add_argument("folder", help="the folder that holds a folder per game, each with its game.toml")
    r = sub.add_parser("run", help="play unattended")
    r.add_argument("game", help=game)
    r.add_argument("--minutes", type=float, default=30)
    r.add_argument("--planner", help="override the profile's planner, e.g. anthropic:claude-haiku-5-5")
    r.add_argument("--udid", help="use this simulator instead of the profile's own")
    r.add_argument(
        "--task",
        help="verify this task instead of playing the game's own goals: its name, or a path ('' = the game's only one)",
    )
    r.add_argument("--repo", help="use this copy of the game's code (a worktree) instead of the profile's")
    r.add_argument("--decider", help="override the profile's judge, e.g. jev; '' turns it off")
    r.add_argument("--no-video", action="store_true", help="do not record the simulator (no replay video)")
    r.add_argument("--no-marks", action="store_true", help="do not draw the bot's inputs on the page")
    r.add_argument(
        "--clear-storage",
        action="store_true",
        help="start as a first-time visitor: clear the page's storage (a sign-in, settings) before play",
    )
    r.add_argument("--out", default=str(RUNS))
    r.add_argument("-v", "--verbose", action="store_true")
    d = sub.add_parser("doctor", help="check every piece without playing")
    d.add_argument("game", help=game)
    d.add_argument("--repo", help="use this copy of the game's code (a worktree) instead of the profile's")
    d.add_argument("--planner")
    d.add_argument("--udid")
    d.add_argument("-v", "--verbose", action="store_true")
    up = sub.add_parser("upload", help="upload run folders to the profile's storage (Spaces)")
    up.add_argument("game", help=game)
    up.add_argument("folders", nargs="+")
    sv = sub.add_parser("serve", help="browse the runs: a list, each run's replay page and video")
    sv.add_argument("--host", default="127.0.0.1", help="0.0.0.0 shows it to the local network")
    sv.add_argument("--port", type=int, default=8097)
    sv.add_argument("--root", default=str(RUNS))
    rp = sub.add_parser("report", help="print a run's summary and findings (default: the latest)")
    rp.add_argument("folder", nargs="?", help="a run folder, or a game's name for its latest run")
    args = ap.parse_args(argv)
    try:
        return _command(args)
    except profile_mod.ProfileError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _command(args: argparse.Namespace) -> int:
    if args.cmd == "list":
        found = catalog.games()
        away = catalog.missing()
        print(catalog.listing(found, away))
        return 1 if away or any(g.errors for g in found) else 0
    if args.cmd == "link":
        d, added = catalog.link(args.folder)
        print(f"{'Linked' if added else 'Already in the catalog:'} {d}. See its games with: make playtest-list")
        return 0
    if args.cmd == "new":
        f = catalog.new(args.name, within=args.within)
        print(f"Fill in {f}, then check it with: make playtest-doctor GAME={args.name}")
        return 0
    if args.cmd == "run":
        return asyncio.run(_run(args))
    if args.cmd == "upload":
        from .runner import upload_if_configured

        _logging(None, False)
        prof = profile_mod.load(catalog.find(args.game))
        ok = True
        for f in args.folders:
            url = upload_if_configured(prof, Path(f).resolve())
            print(url or f"not uploaded: {f}")
            ok = ok and bool(url)
        return 0 if ok else 1
    if args.cmd == "serve":
        from .serve import serve

        _logging(None, False)
        serve(Path(args.root), args.host, args.port)
        return 0
    if args.cmd == "doctor":
        return asyncio.run(_doctor(args))
    return _report(args)
