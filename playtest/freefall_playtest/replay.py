"""`replay.html` in a run folder: the run's video beside its timeline, in step.

Everything the page needs is in the folder (the video, the screenshots, the events inlined), so the
folder can be opened from disk, served, or copied anywhere as it is. Click a line to jump the video
there; while it plays, the line for the moment on screen is highlighted. The input marks (rings,
drag lines, captions, the reason feed) are in the video itself.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
  :root { color-scheme: dark; --bg:#0d1117; --panel:#161b22; --line:#30363d; --ink:#e6edf3; --dim:#8b949e;
          --accent:#38e1ff; --bug:#ff6b6b; --warn:#ffb02e; --ok:#3fb950; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--ink); font:14px/1.45 -apple-system,system-ui,sans-serif; }
  header { padding:12px 16px; border-bottom:1px solid var(--line); display:flex; gap:16px; align-items:baseline; flex-wrap:wrap; }
  header h1 { font-size:16px; margin:0; }
  .chip { padding:2px 8px; border-radius:999px; border:1px solid var(--line); color:var(--dim); font-size:12px; }
  .pass { color:var(--ok); border-color:var(--ok); } .fail { color:var(--bug); border-color:var(--bug); }
  main { display:grid; grid-template-columns:minmax(0,1.6fr) minmax(320px,1fr); height:calc(100vh - 50px); }
  .stage { padding:12px; display:flex; flex-direction:column; gap:8px; min-height:0; }
  video { width:100%; max-height:calc(100vh - 140px); background:#000; border-radius:8px; }
  .now { min-height:44px; padding:8px 10px; background:var(--panel); border:1px solid var(--line); border-radius:8px; }
  .side { border-left:1px solid var(--line); display:flex; flex-direction:column; min-height:0; }
  .filters { padding:8px 12px; border-bottom:1px solid var(--line); display:flex; gap:10px; color:var(--dim); font-size:12px; }
  ol { list-style:none; margin:0; padding:0; overflow:auto; flex:1; }
  li { padding:6px 12px; border-bottom:1px solid #21262d; cursor:pointer; display:grid; grid-template-columns:52px 1fr; gap:8px; }
  li:hover { background:#1c2330; } li.cur { background:#123040; box-shadow:inset 3px 0 var(--accent); }
  .t { color:var(--dim); font-variant-numeric:tabular-nums; }
  .why { color:var(--ink); } .cmd { color:var(--accent); font-family:ui-monospace,Menlo,monospace; font-size:12px; }
  .judge { color:var(--dim); font-size:12px; }
  li.finding .why { color:var(--warn); } li.finding.bug .why { color:var(--bug); }
  li.goal .why { color:var(--ok); } li.goal.failed .why { color:var(--bug); }
  li.input { padding-top:2px; padding-bottom:2px; } li.input .cmd { opacity:.85; }
  a { color:var(--accent); }
  .hide-inputs li.input { display:none; }
</style></head><body>
<header><h1>__TITLE__</h1>__CHIPS__</header>
<main>
  <section class="stage">
    __VIDEO__
    <div class="now" id="now">Press play, or click a line on the right.</div>
  </section>
  <section class="side">
    <div class="filters"><label><input type="checkbox" id="inputs" checked> every input</label>
      <span id="count"></span></div>
    <ol id="list"></ol>
  </section>
</main>
<script>
const EVENTS = __EVENTS__;
const list = document.getElementById('list'), now = document.getElementById('now'), video = document.getElementById('video');
const fmt = (t) => { t = Math.max(0, t); const m = Math.floor(t / 60), s = Math.floor(t % 60); return `${m}:${String(s).padStart(2, '0')}`; };
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const pct = (p) => p == null ? '?' : Math.round(p * 100) + '%';
const rows = [];
for (const e of EVENTS) {
  let cls = e.kind, body = '';
  if (e.kind === 'turn') {
    const j = e.judge ? `<div class="judge">judge: done ${pct(e.judge.goal_done)} · progressing ${pct(e.judge.progressing)} · danger ${pct(e.judge.danger)}</div>` : '';
    body = `<div class="why">turn ${e.turn}: ${esc(e.reason || '(no reason given)')}</div><div class="cmd">${esc((e.commands || []).join('; ') || '(nothing)')}</div>` +
           (e.rejected && e.rejected.length ? `<div class="judge">refused: ${esc(e.rejected.join('; '))}</div>` : '') + j;
  } else if (e.kind === 'input') {
    body = `<div class="cmd">${e.n}. ${esc(e.cmd)}</div>`;
  } else if (e.kind === 'finding') {
    cls += ' ' + e.severity;
    body = `<div class="why">${esc(e.severity.toUpperCase())} · ${esc(e.what)}: ${esc(e.detail)}</div>` + (e.shot ? `<a href="${esc(e.shot)}" target="_blank">screenshot</a>` : '');
  } else if (e.kind === 'goal') {
    if (!e.passed) cls += ' failed';
    body = `<div class="why">${e.passed ? 'GOAL REACHED' : 'GOAL FAILED'}: ${esc(e.goal)}</div><div class="judge">${esc(e.how)}</div>` + (e.shot ? `<a href="${esc(e.shot)}" target="_blank">screenshot</a>` : '');
  } else if (e.kind === 'verdict') {
    cls += e.verdict === 'pass' ? ' goal' : ' goal failed';
    body = `<div class="why">VERDICT ${esc(e.verdict.toUpperCase())}: ${esc(e.reason)}</div>`;
  } else if (e.kind === 'start' || e.kind === 'end') {
    body = `<div class="judge">${e.kind === 'start' ? 'run started' : 'run ended'}</div>`;
  } else continue;
  const li = document.createElement('li');
  li.className = cls;
  li.innerHTML = `<span class="t">${fmt(e.t)}</span><div>${body}</div>`;
  li.onclick = () => { if (video) { video.currentTime = Math.max(0, e.t - 0.5); video.play(); } show(e, li); };
  list.appendChild(li);
  rows.push([e, li]);
}
document.getElementById('count').textContent = `${EVENTS.filter((e) => e.kind === 'turn').length} turns`;
document.getElementById('inputs').onchange = (ev) => list.classList.toggle('hide-inputs', !ev.target.checked);
let cur = null;
function show(e, li) {
  if (cur) cur.classList.remove('cur');
  cur = li; li.classList.add('cur');
  now.innerHTML = li.querySelector('div').innerHTML;
}
if (video) video.addEventListener('timeupdate', () => {
  const t = video.currentTime;
  let best = null;
  for (const [e, li] of rows) { if (e.kind === 'input') continue; if (e.t <= t + 0.05) best = [e, li]; else break; }
  if (best && best[1] !== cur) { show(...best); best[1].scrollIntoView({ block: 'nearest' }); }
});
</script></body></html>
"""


def write_replay(folder: Path, summary: dict, video: Path | None, *, rotation: int, started: str, clock=None) -> Path:
    """`clock(wall)` turns an event's wall time into seconds on the video; without it `t` is used."""
    events = []
    f = folder / "events.jsonl"
    if f.exists():
        for line in f.read_text().splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if clock:
        for e in events:
            if "w" in e:
                e["t"] = round(clock(e["w"]), 2)
    events.sort(key=lambda e: e.get("t", 0))
    title = (
        f"{summary.get('profile', 'run')} · "
        + (f"verify {summary['task']}" if summary.get("task") else "soak")
        + f" · {started}"
    )
    chips = []
    if summary.get("verdict"):
        chips.append(
            f'<span class="chip {summary["verdict"]}">{summary["verdict"].upper()}: {html.escape(summary.get("verdict_reason", ""))}</span>'
        )
    chips.append(f'<span class="chip">planner {html.escape(str(summary.get("planner")))}</span>')
    j = summary.get("judge") or {}
    if j.get("decider"):
        chips.append(f'<span class="chip">judge {html.escape(j["decider"])} · {j.get("median_ms")} ms</span>')
    chips.append(
        f'<span class="chip">{summary.get("turns", 0)} turns · plan {summary.get("plan_seconds", {}).get("median")} s</span>'
    )
    sev = summary.get("findings") or {}
    if sev:
        chips.append('<span class="chip">' + " · ".join(f"{v} {k}" for k, v in sev.items()) + "</span>")
    if video and video.exists():
        style = ""
        if video.name != "replay.mp4" and rotation:  # no ffmpeg: turn the raw video upright in the page
            style = f' style="transform:rotate({rotation}deg)"'
        vtag = f'<video id="video" src="{html.escape(video.name)}" controls preload="metadata"{style}></video>'
    else:
        vtag = '<div class="now">No video for this run (recording off or failed). The timeline still works.</div><span id="video"></span>'
    page = (
        PAGE.replace("__TITLE__", html.escape(title))
        .replace("__CHIPS__", "".join(chips))
        .replace("__VIDEO__", vtag)
        .replace("__EVENTS__", json.dumps(events).replace("</", "<\\/"))
    )
    out = folder / "replay.html"
    out.write_text(page)
    return out
