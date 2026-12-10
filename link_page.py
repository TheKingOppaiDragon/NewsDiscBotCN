#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pagina gratuita con i link diretti di una playlist NetEase.

Gli utenti scaricano i brani direttamente dal CDN NetEase (CORS abilitato):
l'audio non passa da Render, quindi la banda del worker resta invariata.

Uso locale:
    python link_page.py                 # http://127.0.0.1:8080/p/<id>

Render: Web Service gratuito, start command `python link_page.py`.
Env: NETEASE_COOKIE, AUDIO_LEVEL (standard), MAX_TRACKS, PAGE_CACHE_TTL.
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import time
import urllib.parse
import urllib.request

from aiohttp import web

from music_bot import (
    AUDIO_LEVEL,
    MAX_TRACKS,
    UA,
    fetch_playlist,
    fetch_tracks,
    parse_playlist_id,
    resolve_urls,
)

CACHE_TTL = max(30, int(os.environ.get("PAGE_CACHE_TTL", "240") or 240))
HOST_TTL = 600
CANDIDATE_HOSTS = ("m701.music.126.net", "m703.music.126.net",
                   "m801.music.126.net", "m803.music.126.net")

_cache: dict[str, tuple[float, dict]] = {}
_locks: dict[str, asyncio.Lock] = {}
_host: tuple[float, str | None] = (0.0, None)


def _pick_host(sample_url: str) -> str | None:
    """Sceglie un host CDN raggiungibile (m704/m804 sono bloccati in UE)."""
    global _host
    if time.time() - _host[0] < HOST_TTL:
        return _host[1]
    parts = urllib.parse.urlsplit(sample_url)
    candidates = list(CANDIDATE_HOSTS)
    if parts.hostname and parts.hostname not in candidates:
        candidates.append(parts.hostname)
    chosen = None
    for host in candidates:
        url = urllib.parse.urlunsplit(
            ("https", host, parts.path, parts.query, "")
        )
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Range": "bytes=0-0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status in (200, 206):
                    chosen = host
                    break
        except Exception:  # noqa: BLE001
            continue
    _host = (time.time(), chosen)
    return chosen


def _https(url: str, host: str | None) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(
        ("https", host or parts.hostname, parts.path, parts.query, "")
    )


def _duration(ms: int) -> str:
    total = int(ms / 1000)
    return f"{total // 60}:{total % 60:02d}"


def _filename(index: int, track: dict, ext: str) -> str:
    base = f"{index:02d} - {', '.join(track['artists'])} - {track['title']}"
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", base)
    base = re.sub(r"\s+", " ", base).strip(" .")
    return f"{base[:120].rstrip(' .') or 'track'}.{ext}"


def _build(playlist_id: str) -> dict:
    playlist = fetch_playlist(playlist_id)
    ids = playlist["ids"][:MAX_TRACKS]
    omitted = max(0, len(playlist["ids"]) - len(ids))
    tracks = fetch_tracks(ids)
    urls = resolve_urls([track["id"] for track in tracks])
    sample = next(
        (
            info["url"]
            for info in urls.values()
            if info.get("url") and not info.get("fallback")
        ),
        "",
    )
    host = _pick_host(sample) if sample else None

    rows = []
    for index, track in enumerate(tracks, 1):
        info = urls.get(track["id"]) or {}
        available = bool(info.get("url")) and not info.get("fallback")
        ext = (info.get("type") or "mp3").lower()
        if ext not in ("mp3", "flac", "m4a", "aac"):
            ext = "mp3"
        rows.append(
            {
                "n": index,
                "title": track["title"],
                "artists": ", ".join(track["artists"]),
                "duration": _duration(track.get("duration") or 0),
                "url": _https(info["url"], host) if available else "",
                "name": _filename(index, track, ext),
                "available": available,
            }
        )
    return {
        "playlist": playlist,
        "rows": rows,
        "omitted": omitted,
        "host": host,
    }


def _render(data: dict) -> str:
    playlist = data["playlist"]
    rows = data["rows"]
    available = sum(1 for row in rows if row["available"])
    name = html.escape(playlist["name"])
    creator = html.escape(playlist["creator"] or "")
    meta = [part for part in (creator, f"{available}/{len(rows)} available",
                              AUDIO_LEVEL) if part]
    omitted_note = (
        f"<p class='note'>First {len(rows)} tracks only "
        f"(MAX_TRACKS={MAX_TRACKS}); {data['omitted']} omitted.</p>"
        if data["omitted"] else ""
    )
    host_warning = (
        "<p class='warn'>No CDN host responded right now: downloads may "
        "fail. Refresh in a minute.</p>"
        if data["host"] is None and available else ""
    )

    body_rows = []
    for row in rows:
        title = html.escape(row["title"])
        sub = html.escape(f"{row['artists']} · {row['duration']}")
        if row["available"]:
            url = html.escape(row["url"], quote=True)
            fname = html.escape(row["name"], quote=True)
            action = (
                f"<button class='dl' data-url=\"{url}\" data-name=\"{fname}\" "
                "onclick='saveAlert(this)'>Download</button>"
            )
            body_rows.append(
                f"<tr><td class='n'>{row['n']}</td>"
                f"<td><div class='title'>{title}</div>"
                f"<div class='sub'>{sub}</div></td>"
                f"<td class='act'>{action}</td></tr>"
            )
        else:
            body_rows.append(
                f"<tr class='na'><td class='n'>{row['n']}</td>"
                f"<td><div class='title'>{title}</div>"
                f"<div class='sub'>{sub}</div></td>"
                "<td class='act'><span class='tag'>unavailable</span></td></tr>"
            )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{name} · NetEase download</title>
<style>
:root {{ color-scheme: dark; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: #0f1115; color: #e7e9ee;
  font: 15px/1.45 system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }}
header {{ padding: 22px 18px 6px; max-width: 900px; margin: 0 auto; }}
h1 {{ font-size: 24px; margin: 0 0 4px; }}
.meta {{ color: #9aa3b2; margin: 0 0 14px; }}
.actions {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }}
button {{ cursor: pointer; border: 1px solid #2c3442; background: #1a2029;
  color: #e7e9ee; border-radius: 8px; padding: 8px 12px; font: inherit; }}
button:hover {{ background: #232c38; }}
button.dl {{ border-color: #2f6fed; background: #16305e; }}
button.dl:hover {{ background: #1b3c78; }}
button:disabled {{ opacity: .5; cursor: wait; }}
.note, .warn {{ color: #9aa3b2; font-size: 13px; }}
.warn {{ color: #ffb4a2; }}
.status {{ min-height: 20px; color: #8fd4a5; }}
main {{ max-width: 900px; margin: 8px auto 40px; padding: 0 18px; }}
table {{ width: 100%; border-collapse: collapse; }}
td {{ padding: 9px 8px; border-top: 1px solid #1f2530; vertical-align: top; }}
.n {{ color: #6f7a8c; width: 38px; }}
.title {{ font-weight: 600; }}
.sub {{ color: #9aa3b2; font-size: 13px; }}
.act {{ width: 120px; text-align: right; }}
tr.na .title, tr.na .sub {{ color: #5f6673; }}
.tag {{ color: #6f7a8c; font-size: 13px; }}
</style>
</head>
<body>
<header>
  <h1>{name}</h1>
  <p class="meta">{html.escape(' · '.join(meta))}</p>
  {omitted_note}
  {host_warning}
  <div class="actions">
    <button id="all" onclick="downloadAll()">Download all ({available})</button>
    <button id="stop" onclick="stopAll()" hidden>Stop</button>
    <button onclick="copyLinks()">Copy all links</button>
    <button onclick="location.reload()">Refresh links</button>
  </div>
  <p class="note">Files are fetched directly from NetEase at
  {AUDIO_LEVEL} quality. Links are temporary: refresh the page if one stops
  working. For "Download all", allow multiple downloads when the browser
  asks. VIP/copyright tracks may be unavailable.</p>
  <p id="status" class="status"></p>
</header>
<main>
<table>
{''.join(body_rows)}
</table>
</main>
<script>
function setStatus(t) {{ document.getElementById('status').textContent = t; }}
async function save(btn) {{
  const url = btn.dataset.url, name = btn.dataset.name;
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '...';
  try {{
    const resp = await fetch(url);
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
    return true;
  }} catch (err) {{
    console.error(err);
    return false;
  }} finally {{
    btn.disabled = false; btn.textContent = old;
  }}
}}
async function saveAlert(btn) {{
  if (!(await save(btn))) {{
    alert('Download failed. Refresh the page for fresh links.');
  }}
}}
let stopRequested = false;
function stopAll() {{ stopRequested = true; }}
async function downloadAll() {{
  stopRequested = false;
  const btns = [...document.querySelectorAll('button.dl')];
  const stopBtn = document.getElementById('stop');
  stopBtn.hidden = false;
  let done = 0, failed = 0;
  for (let i = 0; i < btns.length; i++) {{
    if (stopRequested) break;
    setStatus('Downloading ' + (i + 1) + '/' + btns.length + '…');
    if (await save(btns[i])) done++; else failed++;
    await new Promise(r => setTimeout(r, 600));
  }}
  stopBtn.hidden = true;
  setStatus('Finished: ' + done + ' downloaded' +
    (failed ? ', ' + failed + ' failed' : '') +
    (stopRequested ? ' (stopped)' : ''));
}}
async function copyLinks() {{
  const links = [...document.querySelectorAll('button.dl')]
    .map(b => b.dataset.url);
  try {{
    await navigator.clipboard.writeText(links.join('\\n'));
    setStatus('Links copied.');
  }} catch (err) {{
    setStatus('Copy failed: ' + err.message);
  }}
}}
</script>
</body>
</html>"""


async def page(request: web.Request) -> web.Response:
    try:
        playlist_id = parse_playlist_id(request.match_info["playlist_id"])
    except ValueError as exc:
        return web.Response(text=str(exc), status=400)

    cached = _cache.get(playlist_id)
    if cached and cached[0] > time.time():
        data = cached[1]
    else:
        lock = _locks.setdefault(playlist_id, asyncio.Lock())
        async with lock:
            cached = _cache.get(playlist_id)
            if cached and cached[0] > time.time():
                data = cached[1]
            else:
                try:
                    data = await asyncio.to_thread(_build, playlist_id)
                except Exception as exc:  # noqa: BLE001
                    return web.Response(
                        text=f"Playlist error: {exc}", status=502
                    )
                _cache[playlist_id] = (time.time() + CACHE_TTL, data)

    return web.Response(
        text=_render(data),
        content_type="text/html",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


async def index(request: web.Request) -> web.Response:
    return web.Response(
        text="NewsDiscBotCN link page. Open /p/<playlist_id>.",
        content_type="text/plain",
    )


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok", content_type="text/plain")


def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/healthz", health)
    app.router.add_get("/p/{playlist_id}", page)
    port = int(os.environ.get("PORT", "8080") or "8080")
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
