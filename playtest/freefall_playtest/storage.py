"""Keep run folders in S3-compatible storage (DigitalOcean Spaces), viewable by a secret link.

After a run, its folder (replay page, video, screenshots, logs, events) is uploaded under
`<secret prefix>/<run label>/<stamp>/`, and `<secret prefix>/index.html` lists every run (read from
`runs.json` beside it). The bucket's own listing is off, so the runs are found only through that
link; the secret prefix is the capability, and it lives with the keys in a file outside every repo
(`~/.freefall/playtest/spaces.env`, mode 600), never in a profile.

Plain S3 requests signed with AWS Signature V4 over httpx (already a Freefall dependency); no SDK.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import logging
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger("playtest.storage")

UPLOAD = (
    "replay.html",
    "replay.mp4",
    "summary.json",
    "events.jsonl",
    "turns.jsonl",
    "findings.jsonl",
    "goals.jsonl",
    "run.log",
    "service-game-server.log",
    "service-auth-emulator.log",
)


class StorageError(RuntimeError):
    pass


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


@dataclass
class Spaces:
    region: str  # e.g. "nyc3"
    bucket: str
    key: str
    secret: str
    prefix: str  # the secret path: long and random

    @property
    def host(self) -> str:
        return f"{self.bucket}.{self.region}.digitaloceanspaces.com"

    def url(self, path: str) -> str:
        return f"https://{self.host}/{quote(path)}"

    def _headers(self, method: str, path: str, body_hash: str, extra: dict[str, str]) -> dict[str, str]:
        now = dt.datetime.now(dt.timezone.utc)
        amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        headers = {
            "host": self.host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": body_hash,
            **{k.lower(): v for k, v in extra.items()},
        }
        names = sorted(headers)
        canonical = "\n".join(
            [
                method,
                "/" + quote(path),
                "",
                "".join(f"{n}:{headers[n].strip()}\n" for n in names),
                ";".join(names),
                body_hash,
            ]
        )
        scope = f"{day}/{self.region}/s3/aws4_request"
        to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        k = _sign(_sign(_sign(_sign(("AWS4" + self.secret).encode(), day), self.region), "s3"), "aws4_request")
        sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
        headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.key}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"
        )
        del headers["host"]
        return headers

    def put(self, path: str, data: bytes | Path, content_type: str | None = None, public: bool = True) -> None:
        if isinstance(data, Path):
            h = hashlib.sha256()
            with open(data, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            body_hash, size = h.hexdigest(), data.stat().st_size
        else:
            body_hash, size = hashlib.sha256(data).hexdigest(), len(data)
        ctype = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/json",):
            ctype += "; charset=utf-8"
        extra = {"content-type": ctype, "content-length": str(size), "cache-control": "no-cache"}
        if public:
            extra["x-amz-acl"] = "public-read"
        headers = self._headers("PUT", path, body_hash, extra)
        if isinstance(data, Path):
            with open(data, "rb") as f:
                r = httpx.put(self.url(path), content=f, headers=headers, timeout=600)
        else:
            r = httpx.put(self.url(path), content=data, headers=headers, timeout=120)
        if r.status_code >= 300:
            raise StorageError(f"PUT {path}: HTTP {r.status_code} {r.text[:300]}")

    def get(self, path: str) -> bytes | None:
        headers = self._headers("GET", path, hashlib.sha256(b"").hexdigest(), {})
        r = httpx.get(self.url(path), headers=headers, timeout=60)
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise StorageError(f"GET {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.content


def load_spaces(env_file: str, region: str, bucket: str) -> Spaces | None:
    f = Path(env_file).expanduser()
    if not f.exists():
        log.info("storage: no %s, runs stay on this Mac", f)
        return None
    vals = {}
    for line in f.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"')
    missing = [k for k in ("SPACES_KEY", "SPACES_SECRET", "SPACES_PREFIX") if not vals.get(k)]
    if missing:
        log.warning("storage: %s lacks %s; runs stay on this Mac", f, ", ".join(missing))
        return None
    if len(vals["SPACES_PREFIX"]) < 20:
        raise StorageError("SPACES_PREFIX must be long and random (it is the only thing keeping the runs unlisted)")
    return Spaces(region, bucket, vals["SPACES_KEY"], vals["SPACES_SECRET"], vals["SPACES_PREFIX"].strip("/"))


INDEX = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Playtest runs</title>
<style>body{background:#0d1117;color:#e6edf3;font:14px -apple-system,system-ui,sans-serif;margin:24px}
table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:6px 10px;border-bottom:1px solid #30363d}
a{color:#38e1ff}.pass{color:#3fb950}.fail{color:#ff6b6b}</style>
<h1>Playtest runs</h1><table id="t"><tr><th>When</th><th>Run</th><th>Verdict</th><th>Turns</th><th>Findings</th></tr></table>
<script>
fetch('runs.json', {cache: 'no-store'}).then((r) => r.json()).then((runs) => {
  const t = document.getElementById('t');
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  for (const r of runs.slice().reverse()) {
    const tr = document.createElement('tr');
    const v = r.verdict ? `<b class="${esc(r.verdict)}">${esc(r.verdict.toUpperCase())}</b>` : 'soak';
    tr.innerHTML = `<td>${esc(r.when)}</td><td><a href="${esc(r.path)}/replay.html">${esc(r.label)}</a></td><td>${v}</td><td>${esc(r.turns)}</td><td>${esc(r.findings)}</td>`;
    t.appendChild(tr);
  }
});
</script>"""


def upload_run(store: Spaces, run_dir: Path, *, keep_local_video: bool = False) -> str:
    """Upload a run folder; returns the link to its replay page. The local video is removed after."""
    label, stamp = run_dir.parent.name, run_dir.name
    base = f"{store.prefix}/{label}/{stamp}"
    files = [run_dir / n for n in UPLOAD if (run_dir / n).exists()]
    files += sorted((run_dir / "shots").glob("*.jpg"))
    total = sum(f.stat().st_size for f in files)
    for f in files:
        store.put(f"{base}/{f.relative_to(run_dir).as_posix()}", f)
    log.info("uploaded %d files (%.1f MB) to %s", len(files), total / 1e6, store.url(base + "/"))

    summary = json.loads((run_dir / "summary.json").read_text()) if (run_dir / "summary.json").exists() else {}
    raw = store.get(f"{store.prefix}/runs.json")
    runs = json.loads(raw) if raw else []
    runs = [r for r in runs if r.get("path") != f"{label}/{stamp}"]
    runs.append(
        {
            "path": f"{label}/{stamp}",
            "label": label,
            "when": dt.datetime.strptime(stamp, "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M"),
            "verdict": summary.get("verdict"),
            "turns": summary.get("turns"),
            "findings": ", ".join(f"{n} {k}" for k, n in (summary.get("findings") or {}).items()) or "none",
        }
    )
    store.put(f"{store.prefix}/runs.json", json.dumps(runs, indent=1).encode(), "application/json")
    store.put(f"{store.prefix}/index.html", INDEX.encode(), "text/html")

    if not keep_local_video and (run_dir / "replay.mp4").exists():
        (run_dir / "replay.mp4").unlink()
        (run_dir / "UPLOADED.txt").write_text(store.url(f"{base}/replay.html") + "\n")
        log.info("local video removed (kept in Spaces)")
    return store.url(f"{base}/replay.html")
