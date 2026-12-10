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
default 200). Album art is proxied by /img?u=<cover url> (the cover hosts
do not send CORS headers).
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
COVER_PARAM = "500y500"
COVER_CACHE_MAX = 400
COVER_MAX_BYTES = 2 * 1024 * 1024
COVER_HOST = re.compile(r"^p\d+\.music\.126\.net$")
_cover_cache: dict[str, tuple[bytes, str]] = {}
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


def _https_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(
        ("https", parts.netloc, parts.path, parts.query, "")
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
        cover = _https_url(track["cover"]) if track.get("cover") else ""
        rows.append(
            {
                "n": index,
                "title": track["title"],
                "artists": ", ".join(track["artists"]),
                "album": track.get("album") or "",
                "year": track.get("year") or "",
                "track_no": int(track.get("track_no") or 0) or index,
                "duration": _duration(track.get("duration") or 0),
                "url": _https(info["url"], host) if available else "",
                "name": _filename(index, track, ext),
                "size": size,
                "quality": ext.upper(),
                "available": available,
                "cover_small": f"{cover}{'&' if '?' in cover else '?'}param=80y80"
                if cover
                else "",
                "cover_embed": "/img?u=" + urllib.parse.quote(cover, safe="")
                if cover
                else "",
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

function metaFromButton(btn) {
  return {
    title: btn.dataset.title || '',
    artist: btn.dataset.artist || '',
    album: btn.dataset.album || '',
    track: btn.dataset.track || '',
    year: btn.dataset.year || '',
    name: btn.dataset.name || '',
  };
}

const coverCache = new Map();
function getCover(url) {
  if (!url) return Promise.resolve(null);
  if (!coverCache.has(url)) {
    const p = fetch(url).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.arrayBuffer();
    }).then(function (b) { return new Uint8Array(b); })
      .catch(function (e) { console.warn('cover failed', url, e); return null; });
    coverCache.set(url, p);
  }
  return coverCache.get(url);
}

function asciiBytes(s) {
  const u = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) u[i] = s.charCodeAt(i) & 0xFF;
  return u;
}
function concatBytes(parts) {
  let n = 0;
  for (let i = 0; i < parts.length; i++) n += parts[i].length;
  const out = new Uint8Array(n);
  let o = 0;
  for (let i = 0; i < parts.length; i++) { out.set(parts[i], o); o += parts[i].length; }
  return out;
}
function be32(n) {
  return new Uint8Array([(n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255]);
}
function syncsafe(n) {
  return new Uint8Array([(n >>> 21) & 127, (n >>> 14) & 127, (n >>> 7) & 127, n & 127]);
}
function utf16(s) {
  const b = new Uint8Array(2 + s.length * 2 + 2);
  b[0] = 0xFF; b[1] = 0xFE;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    b[2 + i * 2] = c & 255;
    b[3 + i * 2] = (c >> 8) & 255;
  }
  return b;
}
function id3Frame(id, payload) {
  return concatBytes([asciiBytes(id), be32(payload.length), new Uint8Array(2), payload]);
}
function id3Tag(t, cover) {
  const frames = [];
  function textFrame(id, value) {
    if (!value) return;
    const s = utf16(value);
    const p = new Uint8Array(1 + s.length);
    p[0] = 1;
    p.set(s, 1);
    frames.push(id3Frame(id, p));
  }
  textFrame('TIT2', t.title);
  textFrame('TPE1', t.artist);
  textFrame('TALB', t.album);
  textFrame('TYER', t.year);
  textFrame('TRCK', t.track);
  if (cover && cover.length) {
    const mime = asciiBytes('image/jpeg');
    const p = new Uint8Array(1 + mime.length + 1 + 1 + 1 + cover.length);
    p[0] = 0;
    p.set(mime, 1);
    p[1 + mime.length] = 0;
    p[2 + mime.length] = 3;
    p[3 + mime.length] = 0;
    p.set(cover, 4 + mime.length);
    frames.push(id3Frame('APIC', p));
  }
  const body = concatBytes(frames);
  return concatBytes([
    asciiBytes('ID3'), new Uint8Array([3, 0, 0]), syncsafe(body.length), body
  ]);
}
function jpegDims(u) {
  if (u.length < 4 || u[0] !== 0xFF || u[1] !== 0xD8) return { w: 0, h: 0 };
  let i = 2;
  while (i + 9 < u.length) {
    if (u[i] !== 0xFF) { i++; continue; }
    const marker = u[i + 1];
    i += 2;
    if (marker === 0xD8 || marker === 0xD9 || marker === 0x01
        || (marker >= 0xD0 && marker <= 0xD7)) continue;
    if (i + 2 > u.length) break;
    const len = (u[i] << 8) | u[i + 1];
    if (marker >= 0xC0 && marker <= 0xCF && marker !== 0xC4
        && marker !== 0xC8 && marker !== 0xCC) {
      return { h: (u[i + 3] << 8) | u[i + 4], w: (u[i + 5] << 8) | u[i + 6] };
    }
    i += len;
  }
  return { w: 0, h: 0 };
}
function flacPicture(cover) {
  const mime = asciiBytes('image/jpeg');
  const dims = jpegDims(cover);
  const p = new Uint8Array(4 + 4 + mime.length + 4 + 16 + 4 + cover.length);
  const dv = new DataView(p.buffer);
  let o = 0;
  dv.setUint32(o, 3); o += 4;
  dv.setUint32(o, mime.length); o += 4;
  p.set(mime, o); o += mime.length;
  dv.setUint32(o, 0); o += 4;
  dv.setUint32(o, dims.w); o += 4;
  dv.setUint32(o, dims.h); o += 4;
  dv.setUint32(o, 24); o += 4;
  dv.setUint32(o, 0); o += 4;
  dv.setUint32(o, cover.length); o += 4;
  p.set(cover, o);
  return p;
}
function makeVorbis(fields) {
  const enc = new TextEncoder();
  const vendor = enc.encode('NewsDiscBotCN');
  const entries = [];
  for (let i = 0; i < fields.length; i++) {
    if (fields[i][1]) entries.push(enc.encode(fields[i][0] + '=' + fields[i][1]));
  }
  let total = 4 + vendor.length + 4;
  for (let i = 0; i < entries.length; i++) total += 4 + entries[i].length;
  const out = new Uint8Array(total);
  const dv = new DataView(out.buffer);
  let w = 0;
  dv.setUint32(w, vendor.length, true); w += 4;
  out.set(vendor, w); w += vendor.length;
  dv.setUint32(w, entries.length, true); w += 4;
  for (let i = 0; i < entries.length; i++) {
    dv.setUint32(w, entries[i].length, true); w += 4;
    out.set(entries[i], w); w += entries[i].length;
  }
  return out;
}
function appendVorbis(payload, fields) {
  if (payload.length < 8) return makeVorbis(fields);
  const dv = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
  let o = 0;
  const vlen = dv.getUint32(o, true); o += 4;
  if (o + vlen + 4 > payload.length) return makeVorbis(fields);
  const vendor = payload.slice(o, o + vlen); o += vlen;
  const count = dv.getUint32(o, true); o += 4;
  const entries = [], keys = new Set();
  for (let i = 0; i < count && o + 4 <= payload.length; i++) {
    const l = dv.getUint32(o, true); o += 4;
    if (o + l > payload.length) break;
    const e = payload.slice(o, o + l); o += l;
    entries.push(e);
    try {
      keys.add(new TextDecoder().decode(e).split('=')[0].toUpperCase());
    } catch (x) {}
  }
  const enc = new TextEncoder();
  for (let i = 0; i < fields.length; i++) {
    if (!fields[i][1] || keys.has(fields[i][0])) continue;
    entries.push(enc.encode(fields[i][0] + '=' + fields[i][1]));
    keys.add(fields[i][0]);
  }
  let total = 4 + vendor.length + 4;
  for (let i = 0; i < entries.length; i++) total += 4 + entries[i].length;
  const out = new Uint8Array(total);
  const odv = new DataView(out.buffer);
  let w = 0;
  odv.setUint32(w, vendor.length, true); w += 4;
  out.set(vendor, w); w += vendor.length;
  odv.setUint32(w, entries.length, true); w += 4;
  for (let i = 0; i < entries.length; i++) {
    odv.setUint32(w, entries[i].length, true); w += 4;
    out.set(entries[i], w); w += entries[i].length;
  }
  return out;
}
function flacFields(t) {
  return [
    ['TITLE', t.title], ['ARTIST', t.artist], ['ALBUM', t.album],
    ['TRACKNUMBER', t.track], ['DATE', t.year]
  ];
}
function flacChunks(t, data, cover) {
  if (data.length < 8 || data[0] !== 0x66 || data[1] !== 0x4C
      || data[2] !== 0x61 || data[3] !== 0x43) return [data];
  let pos = 4;
  const blocks = [];
  while (pos + 4 <= data.length) {
    const type = data[pos] & 0x7F;
    const last = data[pos] & 0x80;
    const len = (data[pos + 1] << 16) | (data[pos + 2] << 8) | data[pos + 3];
    if (pos + 4 + len > data.length) return [data];
    blocks.push({ type: type, payload: data.subarray(pos + 4, pos + 4 + len) });
    pos += 4 + len;
    if (last) break;
  }
  if (pos >= data.length) return [data];
  const fields = flacFields(t);
  let vc = -1;
  for (let i = 0; i < blocks.length; i++) {
    if (blocks[i].type === 4) { vc = i; break; }
  }
  if (vc >= 0) {
    blocks[vc] = { type: 4, payload: appendVorbis(blocks[vc].payload, fields) };
  } else {
    blocks.splice(1, 0, { type: 4, payload: makeVorbis(fields) });
  }
  const kept = blocks.filter(function (b) { return b.type !== 6; });
  if (cover && cover.length) kept.push({ type: 6, payload: flacPicture(cover) });
  let total = 4;
  for (let i = 0; i < kept.length; i++) total += 4 + kept[i].payload.length;
  const head = new Uint8Array(total);
  head.set(asciiBytes('fLaC'), 0);
  let o = 4;
  for (let i = 0; i < kept.length; i++) {
    const b = kept[i];
    head[o] = (i === kept.length - 1 ? 0x80 : 0) | b.type;
    head[o + 1] = (b.payload.length >> 16) & 255;
    head[o + 2] = (b.payload.length >> 8) & 255;
    head[o + 3] = b.payload.length & 255;
    head.set(b.payload, o + 4);
    o += 4 + b.payload.length;
  }
  return [head, data.subarray(pos)];
}
function mp3Chunks(t, data, cover) {
  let start = 0;
  if (data.length > 10 && data[0] === 0x49 && data[1] === 0x44 && data[2] === 0x33) {
    const size = ((data[6] & 127) << 21) | ((data[7] & 127) << 14)
      | ((data[8] & 127) << 7) | (data[9] & 127);
    const skip = 10 + size + ((data[5] & 0x10) ? 10 : 0);
    if (skip < data.length) start = skip;
  }
  return [id3Tag(t, cover), data.subarray(start)];
}
function embedChunks(t, data, cover) {
  try {
    if (data.length > 4 && data[0] === 0x66 && data[1] === 0x4C
        && data[2] === 0x61 && data[3] === 0x43) {
      return flacChunks(t, data, cover);
    }
    if (/\.mp3$/i.test(t.name) || (data.length > 2 && data[0] === 0xFF
        && (data[1] & 0xE0) === 0xE0)) {
      return mp3Chunks(t, data, cover);
    }
  } catch (e) {
    console.warn('tagging failed', t.name, e);
  }
  return [data];
}
function addEntry(zip, item) {
  const chunks = embedChunks(item.t, item.data, item.cover);
  const entry = new fflate.ZipPassThrough(item.name);
  zip.add(entry);
  for (let i = 0; i < chunks.length; i++) {
    entry.push(chunks[i], i === chunks.length - 1);
  }
}

async function save(btn) {
  const t = metaFromButton(btn);
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '...';
  try {
    const resp = await fetch(btn.dataset.url);
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const data = new Uint8Array(await resp.arrayBuffer());
    const cover = await getCover(btn.dataset.cover);
    const chunks = embedChunks(t, data, cover);
    const ext = (t.name.split('.').pop() || 'mp3').toLowerCase();
    const mime = ext === 'mp3' ? 'audio/mpeg' : ext === 'flac' ? 'audio/flac'
      : 'application/octet-stream';
    anchorSave(new Blob(chunks, { type: mime }), t.name);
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
    function (b) {
      const t = metaFromButton(b);
      t.url = b.dataset.url;
      t.cover = b.dataset.cover || '';
      return t;
    }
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
        Promise.all([fetchTrack(t), getCover(t.cover)])
          .then(function (r) { return { t: t, data: r[0], cover: r[1] }; })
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
        yield { t: item.t, name: item.t.name, data: item.data, cover: item.cover };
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
      addEntry(zip, item);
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
  let partFiles = [];
  let partBytes = 0, partNo = 1, parts = 0;
  async function flush() {
    if (!partFiles.length) return;
    setStatus('Building ZIP part ' + partNo + ' (' + fmtBytes(partBytes) + ')...');
    const blobs = [];
    let zipErr = null;
    const zip = new fflate.Zip(function (err, chunk, final) {
      if (err) { zipErr = err; return; }
      if (chunk) blobs.push(chunk);
    });
    for (const f of partFiles) {
      const entry = new fflate.ZipPassThrough(f.name);
      zip.add(entry);
      for (let i = 0; i < f.chunks.length; i++) {
        entry.push(f.chunks[i], i === f.chunks.length - 1);
      }
    }
    zip.end();
    if (zipErr) throw zipErr;
    const name = base + (partNo === 1 ? '' : ' - part ' + partNo) + '.zip';
    anchorSave(new Blob(blobs, { type: 'application/zip' }), name);
    parts++; partNo++;
    partFiles = [];
    partBytes = 0;
    await psleep(900);
  }
  for await (const item of streamTracks(list, stats)) {
    const chunks = embedChunks(item.t, item.data, item.cover);
    let n = 0;
    for (let i = 0; i < chunks.length; i++) n += chunks[i].length;
    partFiles.push({ name: item.name, chunks: chunks });
    partBytes += n;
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
        cover = html.escape(row.get("cover_small") or "", quote=True)
        cover_cell = (
            f"<td class='cov'><img loading='lazy' src=\"{cover}\" alt=''></td>"
            if cover
            else "<td class='cov'></td>"
        )
        if row["available"]:
            url = html.escape(row["url"], quote=True)
            attrs = {
                "data-url": url,
                "data-name": html.escape(row["name"], quote=True),
                "data-title": html.escape(row["title"], quote=True),
                "data-artist": html.escape(row["artists"], quote=True),
                "data-album": html.escape(row.get("album") or "", quote=True),
                "data-track": str(row.get("track_no") or row["n"]),
                "data-year": html.escape(row.get("year") or "", quote=True),
                "data-cover": html.escape(row.get("cover_embed") or "", quote=True),
            }
            extra = " ".join(f'{key}="{value}"' for key, value in attrs.items())
            action = (
                f"<button class='dl' {extra} "
                "onclick='saveAlert(this)'>Download</button>"
            )
            body_rows.append(
                f"<tr>{cover_cell}<td class='n'>{row['n']}</td>"
                f"<td><div class='title'>{title}</div>"
                f"<div class='sub'>{sub}</div></td>"
                f"<td class='act'>{action}</td></tr>"
            )
        else:
            body_rows.append(
                f"<tr class='na'>{cover_cell}<td class='n'>{row['n']}</td>"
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
.cov {{ width: 52px; padding-right: 0; }}
.cov img {{ width: 44px; height: 44px; border-radius: 6px;
  object-fit: cover; background: #1a2029; display: block; }}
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


def _fetch_cover(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "https://music.163.com/"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        final = urllib.parse.urlsplit(resp.geturl())
        if not COVER_HOST.match((final.hostname or "").lower()):
            raise ValueError("unexpected redirect")
        ctype = (resp.headers.get("Content-Type") or "image/jpeg")
        ctype = ctype.split(";")[0].strip().lower()
        data = resp.read(COVER_MAX_BYTES + 1)
    if len(data) > COVER_MAX_BYTES:
        raise ValueError("cover too large")
    return data, ctype


async def cover(request: web.Request) -> web.Response:
    raw = (request.query.get("u") or "").strip()
    parts = urllib.parse.urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not COVER_HOST.match(host):
        raise web.HTTPForbidden(text="cover host not allowed")
    cached = _cover_cache.get(raw)
    if cached is None:
        target = urllib.parse.urlunsplit(
            ("https", host, parts.path, f"param={COVER_PARAM}", "")
        )
        try:
            data, ctype = await asyncio.to_thread(_fetch_cover, target)
        except Exception as exc:  # noqa: BLE001
            return web.Response(text=f"cover fetch failed: {exc}", status=502)
        if not ctype.startswith("image/"):
            return web.Response(text="not an image", status=502)
        if len(_cover_cache) >= COVER_CACHE_MAX:
            _cover_cache.pop(next(iter(_cover_cache)))
        cached = (data, ctype)
        _cover_cache[raw] = cached
    body, ctype = cached
    return web.Response(
        body=body,
        content_type=ctype,
        headers={"Cache-Control": "public, max-age=86400"},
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
    app.router.add_get("/img", cover)
    app.router.add_get("/p/{playlist_id}", page)
    port = int(os.environ.get("PORT", "8080") or "8080")
    web.run_app(app, host="0.0.0.0", port=port, print=None)


if __name__ == "__main__":
    main()
