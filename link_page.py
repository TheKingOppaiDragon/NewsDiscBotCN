#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pagina gratuita con i link diretti di una playlist NetEase.

Gli utenti scaricano i brani direttamente dal CDN NetEase (CORS abilitato):
l'audio non passa da Render, quindi la banda del worker resta invariata.

Uso locale:
    python link_page.py                 # http://127.0.0.1:8080/p/<id>

Render: Web Service gratuito, start command `python link_page.py`.
Env: NETEASE_COOKIE, PAGE_LEVEL (lossless|standard, default lossless),
MAX_TRACKS, PAGE_CACHE_TTL, ZIP_PART_MB (max ZIP part size in the browser,
default 200).
"""

from __future__ import annotations

import asyncio
import html
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from aiohttp import web

from music_bot import (
    MAX_TRACKS,
    UA,
    fetch_playlist,
    fetch_tracks,
    parse_playlist_id,
    resolve_urls,
)

CACHE_TTL = max(30, int(os.environ.get("PAGE_CACHE_TTL", "240") or 240))
HOST_TTL = 600
ZIP_PART_MB = max(50, int(os.environ.get("ZIP_PART_MB", "200") or 200))
LEVELS = ("lossless", "standard")
PAGE_LEVEL = (os.environ.get("PAGE_LEVEL", "lossless") or "lossless").strip().lower()
if PAGE_LEVEL not in LEVELS:
    PAGE_LEVEL = "lossless"
ZIP_FORCE_PARTS_BYTES = 3500 * 1024 * 1024
FFLATE_PATH = Path(__file__).with_name("fflate.min.js")
FFLATE_JS = FFLATE_PATH.read_bytes() if FFLATE_PATH.exists() else b""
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


def _build(playlist_id: str, level: str = PAGE_LEVEL) -> dict:
    playlist = fetch_playlist(playlist_id)
    ids = playlist["ids"][:MAX_TRACKS]
    omitted = max(0, len(playlist["ids"]) - len(ids))
    tracks = fetch_tracks(ids)
    urls = resolve_urls([track["id"] for track in tracks], level=level)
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
    total_size = 0
    for index, track in enumerate(tracks, 1):
        info = urls.get(track["id"]) or {}
        available = bool(info.get("url")) and not info.get("fallback")
        ext = (info.get("type") or "mp3").lower()
        if ext not in ("mp3", "flac", "m4a", "aac"):
            ext = "mp3"
        size = int(info.get("size") or 0)
        if available:
            total_size += size
        rows.append(
            {
                "n": index,
                "title": track["title"],
                "artists": ", ".join(track["artists"]),
                "duration": _duration(track.get("duration") or 0),
                "url": _https(info["url"], host) if available else "",
                "name": _filename(index, track, ext),
                "size": size,
                "quality": ext.upper(),
                "available": available,
            }
        )
    return {
        "playlist": playlist,
        "rows": rows,
        "omitted": omitted,
        "host": host,
        "level": level,
        "total_size": total_size,
        "force_parts": total_size >= ZIP_FORCE_PARTS_BYTES,
    }


PAGE_JS = r"""
'use strict';
const ZIP_PART_MB = __ZIP_PART_MB__;
const PART_BYTES = ZIP_PART_MB * 1024 * 1024;
const FORCE_PARTS = __FORCE_PARTS__;
const CONCURRENCY = 3;

function setStatus(t) { document.getElementById('status').textContent = t; }
function fmtBytes(n) {
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
  return Math.max(1, Math.round(n / 1048576)) + ' MB';
}
function psleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
function safeName(s) {
  return (s || 'playlist').replace(/[\\/:*?"<>|]+/g, '_').trim().slice(0, 80)
    || 'playlist';
}
function anchorSave(blob, name) {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(function () { URL.revokeObjectURL(a.href); }, 120000);
}

async function save(btn) {
  const url = btn.dataset.url, name = btn.dataset.name;
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '...';
  try {
    const resp = await fetch(url);
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const blob = await resp.blob();
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 60000);
    return true;
  } catch (err) {
    console.error(err);
    return false;
  } finally {
    btn.disabled = false; btn.textContent = old;
  }
}
async function saveAlert(btn) {
  if (!(await save(btn))) {
    alert('Download failed. Refresh the page for fresh links.');
  }
}

let stopRequested = false;
const aborters = new Set();
function abortFetches() {
  aborters.forEach(function (c) { try { c.abort(); } catch (e) {} });
}
function stopAll() {
  stopRequested = true;
  abortFetches();
  setStatus('Stopping...');
}

function tracks() {
  return Array.prototype.map.call(
    document.querySelectorAll('button.dl'),
    function (b) { return { url: b.dataset.url, name: b.dataset.name }; }
  );
}

async function fetchTrack(t) {
  const c = new AbortController();
  aborters.add(c);
  try {
    const r = await fetch(t.url, { signal: c.signal });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return new Uint8Array(await r.arrayBuffer());
  } finally {
    aborters.delete(c);
  }
}

async function* streamTracks(list, stats) {
  const pending = [];
  let next = 0;
  function fill() {
    while (!stopRequested && pending.length < CONCURRENCY && next < list.length) {
      const t = list[next++];
      pending.push(
        fetchTrack(t).then(function (data) { return { t: t, data: data }; })
          .catch(function (err) { return { t: t, err: err }; })
      );
    }
  }
  fill();
  try {
    while (pending.length) {
      const item = await pending.shift();
      fill();
      stats.done++;
      if (item.err) {
        if (!(stopRequested && item.err.name === 'AbortError')) {
          stats.failed++;
          console.error(item.t.name, item.err);
        }
      } else {
        stats.bytes += item.data.length;
        setStatus('Fetching ' + stats.done + '/' + list.length + ' · '
          + fmtBytes(stats.bytes));
        yield { name: item.t.name, data: item.data };
      }
      if (stopRequested) break;
    }
  } finally {
    abortFetches();
  }
}

async function zipToDisk(list, base, stats) {
  const handle = await window.showSaveFilePicker({
    suggestedName: base + '.zip',
    types: [{ description: 'ZIP archive',
              accept: { 'application/zip': ['.zip'] } }]
  });
  const writable = await handle.createWritable();
  let chain = Promise.resolve();
  let zipErr = null;
  const zip = new fflate.Zip(function (err, chunk, final) {
    if (err) { zipErr = err; return; }
    if (chunk) chain = chain.then(function () { return writable.write(chunk); });
    if (final) chain = chain.then(function () { return writable.close(); });
  });
  try {
    for await (const item of streamTracks(list, stats)) {
      const entry = new fflate.ZipPassThrough(item.name);
      zip.add(entry);
      entry.push(item.data, true);
      await chain;
    }
    zip.end();
    await chain;
    if (zipErr) throw zipErr;
  } catch (err) {
    try { await writable.abort(); } catch (e) {}
    throw err;
  }
  return handle.name;
}

async function zipInParts(list, base, stats) {
  let files = Object.create(null);
  let partBytes = 0, partNo = 1, parts = 0;
  async function flush() {
    if (!Object.keys(files).length) return;
    setStatus('Building ZIP part ' + partNo + ' (' + fmtBytes(partBytes) + ')...');
    const out = await new Promise(function (resolve, reject) {
      fflate.zip(files, { level: 0 }, function (err, data) {
        if (err) reject(err); else resolve(data);
      });
    });
    const name = base + (partNo === 1 ? '' : ' - part ' + partNo) + '.zip';
    anchorSave(new Blob([out], { type: 'application/zip' }), name);
    parts++; partNo++;
    files = Object.create(null);
    partBytes = 0;
    await psleep(900);
  }
  for await (const item of streamTracks(list, stats)) {
    files[item.name] = item.data;
    partBytes += item.data.length;
    if (partBytes >= PART_BYTES) await flush();
  }
  await flush();
  return parts;
}

async function downloadZip() {
  if (typeof fflate === 'undefined') {
    alert('ZIP library failed to load: downloading tracks one by one.');
    return downloadEach();
  }
  const list = tracks();
  if (!list.length) { setStatus('No downloadable tracks.'); return; }
  stopRequested = false;
  const zipBtn = document.getElementById('zip');
  const stopBtn = document.getElementById('stop');
  const stats = { done: 0, bytes: 0, failed: 0 };
  const h1 = document.querySelector('h1');
  const base = safeName(h1 ? h1.textContent : 'playlist');
  zipBtn.disabled = true;
  stopBtn.hidden = false;
  try {
    if (window.showSaveFilePicker && !FORCE_PARTS) {
      try {
        const saved = await zipToDisk(list, base, stats);
        setStatus((stopRequested ? 'Partial ZIP saved: ' : 'ZIP saved: ') + saved
          + ' · ' + fmtBytes(stats.bytes)
          + (stats.failed ? ' · ' + stats.failed + ' failed' : ''));
        return;
      } catch (err) {
        if (err && err.name === 'AbortError') {
          setStatus('Save cancelled.');
          return;
        }
        console.warn('File picker unavailable, splitting ZIP into parts', err);
      }
    }
    const parts = await zipInParts(list, base, stats);
    setStatus((stopRequested ? 'Partial: ' : 'Saved ') + parts + ' ZIP part'
      + (parts === 1 ? '' : 's') + ' · ' + fmtBytes(stats.bytes)
      + (stats.failed ? ' · ' + stats.failed + ' failed' : ''));
  } catch (err) {
    console.error(err);
    setStatus('ZIP failed: ' + err.message);
    alert('ZIP failed: ' + err.message);
  } finally {
    zipBtn.disabled = false;
    stopBtn.hidden = true;
    abortFetches();
  }
}

async function downloadEach() {
  stopRequested = false;
  const btns = Array.prototype.slice.call(document.querySelectorAll('button.dl'));
  const stopBtn = document.getElementById('stop');
  stopBtn.hidden = false;
  let done = 0, failed = 0;
  for (let i = 0; i < btns.length; i++) {
    if (stopRequested) break;
    setStatus('Downloading ' + (i + 1) + '/' + btns.length + '...');
    if (await save(btns[i])) done++; else failed++;
    await psleep(600);
  }
  stopBtn.hidden = true;
  setStatus('Finished: ' + done + ' downloaded'
    + (failed ? ', ' + failed + ' failed' : '')
    + (stopRequested ? ' (stopped)' : ''));
}

async function copyLinks() {
  const links = Array.prototype.map.call(
    document.querySelectorAll('button.dl'), function (b) { return b.dataset.url; }
  );
  try {
    await navigator.clipboard.writeText(links.join('\n'));
    setStatus('Links copied.');
  } catch (err) {
    setStatus('Copy failed: ' + err.message);
  }
}
"""


def _render(data: dict) -> str:
    playlist = data["playlist"]
    rows = data["rows"]
    available = sum(1 for row in rows if row["available"])
    level = data.get("level", PAGE_LEVEL)
    level_label = "FLAC (best)" if level == "lossless" else "MP3 (standard)"
    page_js = PAGE_JS.replace("__ZIP_PART_MB__", str(ZIP_PART_MB))
    page_js = page_js.replace(
        "__FORCE_PARTS__", "true" if data.get("force_parts") else "false"
    )
    name = html.escape(playlist["name"])
    creator = html.escape(playlist["creator"] or "")
    meta = [part for part in (creator, f"{available}/{len(rows)} available",
                              level_label) if part]
    quality_links = " · ".join(
        f"<a href='?level={key}'"
        + (" class='on'" if level == key else "")
        + f">{label}</a>"
        for key, label in (("lossless", "FLAC (best)"),
                           ("standard", "MP3 (standard)"))
    )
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
    parts_note = (
        "<p class='note'>This selection is over 3.5 GB: the ZIP is split "
        "into parts and the browser may ask to allow multiple downloads.</p>"
        if data.get("force_parts") else ""
    )

    body_rows = []
    for row in rows:
        title = html.escape(row["title"])
        sub_text = f"{row['artists']} · {row['duration']}"
        if row["available"]:
            sub_text += f" · {row['quality']}"
        sub = html.escape(sub_text)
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
.meta {{ color: #9aa3b2; margin: 0 0 6px; }}
.quality {{ color: #9aa3b2; font-size: 14px; margin: 0 0 10px; }}
.quality a {{ color: #8fb4ff; text-decoration: none; }}
.quality a.on {{ color: #e7e9ee; font-weight: 600; }}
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
  <p class="quality">Quality: {quality_links}</p>
  {omitted_note}
  {host_warning}
  {parts_note}
  <div class="actions">
    <button id="zip" onclick="downloadZip()">Download ZIP ({available})</button>
    <button id="stop" onclick="stopAll()" hidden>Stop</button>
    <button onclick="copyLinks()">Copy all links</button>
    <button onclick="location.reload()">Refresh links</button>
  </div>
  <p class="note">FLAC is only available when the owner's account can play it;
  otherwise the track automatically falls back to MP3. Download ZIP fetches
  every track directly from NetEase in your browser and saves a .zip: the
  audio never passes through this server. In Chrome/Edge it saves one file;
  other browsers split it into parts of ~{ZIP_PART_MB} MB (allow multiple
  downloads if asked). The buttons on each row download single tracks. Links
  are temporary: refresh the page if one stops working. VIP/copyright tracks
  may be unavailable.</p>
  <p id="status" class="status"></p>
</header>
<main>
<table>
{''.join(body_rows)}
</table>
</main>
<script src="/fflate.js"></script>
<script>{page_js}</script>
</body>
</html>"""


async def page(request: web.Request) -> web.Response:
    try:
        playlist_id = parse_playlist_id(request.match_info["playlist_id"])
    except ValueError as exc:
        return web.Response(text=str(exc), status=400)

    level = (request.query.get("level") or PAGE_LEVEL).strip().lower()
    if level not in LEVELS:
        level = PAGE_LEVEL
    key = f"{playlist_id}:{level}"

    cached = _cache.get(key)
    if cached and cached[0] > time.time():
        data = cached[1]
    else:
        lock = _locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = _cache.get(key)
            if cached and cached[0] > time.time():
                data = cached[1]
            else:
                try:
                    data = await asyncio.to_thread(_build, playlist_id, level)
                except Exception as exc:  # noqa: BLE001
                    return web.Response(
                        text=f"Playlist error: {exc}", status=502
                    )
                _cache[key] = (time.time() + CACHE_TTL, data)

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


async def fflate_file(request: web.Request) -> web.Response:
    if not FFLATE_JS:
        raise web.HTTPNotFound()
    return web.Response(
        body=FFLATE_JS,
        content_type="application/javascript",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def health(request: web.Request) -> web.Response:
    return web.Response(text="ok", content_type="text/plain")


def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/healthz", health)
    app.router.add_get("/fflate.js", fflate_file)
    app.router.add_get("/p/{playlist_id}", page)
    port = int(os.environ.get("PORT", "8080") or "8080")
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
