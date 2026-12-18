"""`playtest serve`: browse the runs folder: a list of runs, each run's replay page and video.

Supports HTTP Range, which browsers need to seek in a video (Python's own http.server does not).
Binds to 127.0.0.1 unless told otherwise; `--host 0.0.0.0` shows it to the local network.
Serves files under the runs folder only.
"""

from __future__ import annotations

import html
import json
import logging
import mimetypes
import os
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

log = logging.getLogger("playtest.serve")


def _index(root: Path) -> bytes:
    rows = []
    for s in sorted(root.glob("*/*/summary.json"), key=lambda p: p.parent.name, reverse=True):
        try:
            d = json.loads(s.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        folder = s.parent.relative_to(root).as_posix()
        when = datetime.strptime(s.parent.name, "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M")
        verdict = d.get("verdict")
        v = f'<b class="{verdict}">{verdict.upper()}</b>' if verdict else "soak"
        goals = sum(1 for g in d.get("goals", []) if g.get("passed", True))
        sev = ", ".join(f"{n} {k}" for k, n in (d.get("findings") or {}).items()) or "none"
        link = f"{folder}/replay.html" if (s.parent / "replay.html").exists() else f"{folder}/"
        rows.append(
            f"<tr><td>{when}</td><td><a href='{html.escape(link)}'>{html.escape(s.parent.parent.name)}</a></td>"
            f"<td>{v}</td><td>{d.get('turns', 0)}</td><td>{goals}</td><td>{html.escape(sev)}</td></tr>"
        )
    body = "".join(rows) or "<tr><td colspan=6>No runs yet.</td></tr>"
    return f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Playtest runs</title><style>body{{background:#0d1117;color:#e6edf3;font:14px -apple-system,system-ui,sans-serif;margin:24px}}
table{{border-collapse:collapse;width:100%}}td,th{{text-align:left;padding:6px 10px;border-bottom:1px solid #30363d}}
a{{color:#38e1ff}}.pass{{color:#3fb950}}.fail{{color:#ff6b6b}}</style>
<h1>Playtest runs</h1><table><tr><th>When</th><th>Run</th><th>Verdict</th><th>Turns</th><th>Goals reached</th><th>Findings</th></tr>{body}</table>""".encode()


def make_handler(root: Path):
    root = root.resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet: one line per request at debug
            log.debug("%s %s", self.address_string(), fmt % args)

        def do_GET(self):  # noqa: N802
            path = unquote(urlparse(self.path).path)
            if path in ("/", "/index.html"):
                data = _index(root)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            target = (root / path.lstrip("/")).resolve()
            if root not in target.parents and target != root:
                self.send_error(403)
                return
            if target.is_dir():
                target = target / "replay.html"
            if not target.is_file():
                self.send_error(404)
                return
            size = target.stat().st_size
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and (m[1] or m[2]):
                if m[1]:
                    start = int(m[1])
                    end = int(m[2]) if m[2] else size - 1
                else:  # suffix: the last N bytes
                    start = max(0, size - int(m[2]))
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                with open(target, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = f.read(min(1 << 16, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the browser moved on (a seek): normal

    return Handler


def serve(root: Path, host: str = "127.0.0.1", port: int = 8097) -> None:
    root.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((host, port), make_handler(root))
    shown = os.uname().nodename if host in ("0.0.0.0", "::") else host
    log.info("serving %s at http://%s:%d/ (Ctrl+C stops it)", root, shown, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
