"""`python -m freefall_playtest` (or `make playtest PROFILE=...` in the freefall folder).

run PROFILE [--minutes N] [--planner SPEC] [--udid UDID]   play unattended (soak), write a run folder
run PROFILE --task TASK.toml                               verify one piece of work: pass (exit 0) or fail (exit 1)
doctor PROFILE                                             check every piece without playing
report [RUN_FOLDER]                                        print a run's summary and findings
serve [--host H] [--port P]                                browse runs and replays (video seeking works)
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
    from .runner import Run

    prof = profile_mod.load(args.profile)
    task = profile_mod.load_task(args.task) if args.task else None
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
        prof = profile_mod.load(args.profile)
        line(True, f"profile {prof.name}: {len(prof.goals)} goals, planner {prof.planner}")
    except profile_mod.ProfileError as e:
        line(False, f"profile: {e}")
        return 1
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
    folder = Path(args.folder) if args.folder else None
    if folder is None:
        runs = sorted(RUNS.glob("*/*/summary.json"), key=lambda p: p.stat().st_mtime)
        if not runs:
            print("no runs yet")
            return 1
        folder = runs[-1].parent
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
    r = sub.add_parser("run", help="play unattended")
    r.add_argument("profile")
    r.add_argument("--minutes", type=float, default=30)
    r.add_argument("--planner", help="override the profile's planner, e.g. anthropic:claude-haiku-5-5")
    r.add_argument("--udid", help="use this simulator instead of the profile's own")
    r.add_argument("--task", help="a task TOML to verify instead of the profile's own goals")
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
    d.add_argument("profile")
    d.add_argument("--planner")
    d.add_argument("--udid")
    d.add_argument("-v", "--verbose", action="store_true")
    up = sub.add_parser("upload", help="upload run folders to the profile's storage (Spaces)")
    up.add_argument("profile")
    up.add_argument("folders", nargs="+")
    sv = sub.add_parser("serve", help="browse the runs: a list, each run's replay page and video")
    sv.add_argument("--host", default="127.0.0.1", help="0.0.0.0 shows it to the local network")
    sv.add_argument("--port", type=int, default=8097)
    sv.add_argument("--root", default=str(RUNS))
    rp = sub.add_parser("report", help="print a run's summary and findings (default: the latest)")
    rp.add_argument("folder", nargs="?")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        return asyncio.run(_run(args))
    if args.cmd == "upload":
        from .runner import upload_if_configured

        _logging(None, False)
        prof = profile_mod.load(args.profile)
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
