#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MusicDiscBot - /download playlist <link> -> ZIP su gofile + link su Discord.

Bot separato dal webhook delle news: usa lo stesso DISCORD_TOKEN ma gira
come processo a parte, quindi il webhook su Render resta intatto.

Config (.env):
    MUSIC_CHANNEL_ID=1220851890179539086   # uno o più canali, separati da virgola
    NETEASE_COOKIE=MUSIC_U=...; __csrf=... # cookie da music.163.com loggato
    DOWNLOAD_PAGE_URL=https://...          # pagina link diretti (link_page.py)
    MAX_TRACKS=300                         # limite brani per comando
    DOWNLOAD_WORKERS=4
    AUDIO_LEVEL=standard                   # standard | higher | exhigh
    HOST_PART_MB=300                       # ZIP max caricato su gofile
    CHUNK_MB=200                           # brani elaborati per volta (disco)
    CHUNK_MAX_TRACKS=30
    COOLDOWN_MIN=10                        # attesa tra due download per utente

Pensato per girare come background worker su Render: ogni parte viene
scaricata, zippata e caricata su gofile, poi cancellata dal disco locale.

Uso:
    python music_bot.py
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import discord
from discord import app_commands

# bot.py imposta stdout/stderr in UTF-8 e carica il .env
from bot import ENV

def _channel_ids(raw: str) -> list[int]:
    ids = []
    for part in raw.replace(",", " ").split():
        try:
            ids.append(int(part))
        except ValueError:
            raise SystemExit(
                f"Invalid MUSIC_CHANNEL_ID: {part!r} "
                "(use numeric IDs, comma-separated)"
            )
    return ids


MUSIC_CHANNEL_IDS = _channel_ids(
    ENV.get("MUSIC_CHANNEL_ID", "1220851890179539086") or ""
)
DISCORD_TOKEN = ENV.get("DISCORD_TOKEN", "")
NETEASE_COOKIE = " ".join(ENV.get("NETEASE_COOKIE", "").split())
MAX_TRACKS = max(1, int(ENV.get("MAX_TRACKS", "300") or 300))
WORKERS = max(1, min(8, int(ENV.get("DOWNLOAD_WORKERS", "4") or 4)))
AUDIO_LEVEL = (ENV.get("AUDIO_LEVEL", "standard") or "standard").strip().lower()
DOWNLOAD_PAGE_URL = (ENV.get("DOWNLOAD_PAGE_URL", "") or "").strip().rstrip("/")
DEFAULT_MODE = "page" if DOWNLOAD_PAGE_URL else "zip"
HOST_PART_MB = max(50, int(ENV.get("HOST_PART_MB", "300") or 300))
CHUNK_MB = max(50, int(ENV.get("CHUNK_MB", "200") or 200))
CHUNK_MAX_TRACKS = max(1, int(ENV.get("CHUNK_MAX_TRACKS", "30") or 30))
COOLDOWN_MIN = max(0, int(ENV.get("COOLDOWN_MIN", "10") or 10))

API = "https://music.163.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("musicdiscbot")

_name_lock = threading.Lock()


# ---------------------------------------------------------------- netease


def _headers(accept_json: bool = True) -> dict:
    headers = {
        "User-Agent": UA,
        "Referer": f"{API}/",
        "Accept": "application/json, text/plain, */*" if accept_json else "*/*",
    }
    if NETEASE_COOKIE:
        headers["Cookie"] = NETEASE_COOKIE
    return headers


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_playlist_id(link: str) -> str:
    """Estrae l'ID da un link music.163.com o da un ID nudo."""
    s = (link or "").strip()
    if not s:
        raise ValueError("Empty link.")
    if s.isdigit():
        return s

    # testo di condivisione mobile: "分享歌单: ... https://music.163.com/..."
    m = re.search(r"https?://[^\s]*music\.163\.com[^\s]*", s)
    if m:
        s = m.group(0)

    parsed = urllib.parse.urlparse(s)
    host = (parsed.hostname or "").lower()
    if host and "music.163.com" not in host:
        raise ValueError(
            "Unrecognized link: a music.163.com link is required."
        )

    if "playlist" not in parsed.path.lower() and "playlist" not in (
        parsed.fragment or ""
    ).lower():
        raise ValueError(
            "This link is not a playlist (e.g. /playlist?id=123). "
            "Albums and songs are not supported."
        )

    candidates = [parsed.query]
    if parsed.fragment:
        frag = parsed.fragment.lstrip("/")
        candidates.append(urllib.parse.urlparse(frag).query)
        candidates.append(frag)

    for qs in candidates:
        params = urllib.parse.parse_qs(qs)
        for value in params.get("id", []):
            if value.isdigit():
                return value

    m = re.search(r"playlist/(\d+)", parsed.path) or re.search(
        r"playlist\?id=(\d+)", s
    )
    if m:
        return m.group(1)
    raise ValueError("Could not find a playlist ID in the link (e.g. /playlist?id=123).")


def fetch_playlist(playlist_id: str) -> dict:
    url = f"{API}/api/v6/playlist/detail?id={playlist_id}&n=1000"
    data = _get_json(url)
    if data.get("code") != 200 or not data.get("playlist"):
        raise ValueError(
            f"Playlist not accessible (code={data.get('code')}). "
            "If it is private, the cookie must belong to its owner."
        )
    p = data["playlist"]
    ids = []
    seen = set()
    for item in p.get("trackIds") or []:
        tid = str(item.get("id") or item.get("trackId") or "")
        if tid and tid not in seen:
            seen.add(tid)
            ids.append(tid)
    if not ids:
        for item in p.get("tracks") or []:
            tid = str(item.get("id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                ids.append(tid)
    return {
        "id": str(p.get("id") or playlist_id),
        "name": p.get("name") or f"playlist {playlist_id}",
        "creator": (p.get("creator") or {}).get("nickname") or "",
        "track_count": p.get("trackCount") or len(ids),
        "ids": ids,
    }


def fetch_tracks(track_ids: list[str]) -> list[dict]:
    """Metadati in batch da 100 (l'endpoint playlist dettaglio ne mostra solo 6)."""
    found = {}
    for start in range(0, len(track_ids), 100):
        batch = track_ids[start:start + 100]
        ids_param = urllib.parse.quote(
            json.dumps(batch, separators=(",", ":")), safe=""
        )
        data = _get_json(f"{API}/api/song/detail?ids={ids_param}")
        for song in data.get("songs") or []:
            artists = [
                a.get("name") for a in song.get("artists") or [] if a.get("name")
            ]
            album = song.get("album") or {}
            published = int(album.get("publishTime") or 0)
            found[str(song.get("id"))] = {
                "id": str(song.get("id")),
                "title": song.get("name") or "Untitled",
                "artists": artists or ["Unknown"],
                "album": album.get("name") or "",
                "cover": album.get("picUrl") or "",
                "year": time.strftime("%Y", time.gmtime(published / 1000))
                if published else "",
                "track_no": song.get("no") or 0,
                "duration": song.get("duration") or song.get("dt") or 0,
                "fee": song.get("fee") or 0,
            }
    return [found[tid] for tid in track_ids if tid in found]


def chunk_tracks(
    tracks: list[dict], urls: dict, max_bytes: int, max_tracks: int
):
    """Raggruppa i brani per stare nei limiti di disco del worker Render."""
    default = 8 * 1024 * 1024 if AUDIO_LEVEL == "exhigh" else 4 * 1024 * 1024
    chunk: list[dict] = []
    size = 0
    for track in tracks:
        estimate = (urls.get(track["id"]) or {}).get("size") or default
        if chunk and (
            size + estimate > max_bytes or len(chunk) >= max_tracks
        ):
            yield chunk
            chunk = []
            size = 0
        chunk.append(track)
        size += estimate
    if chunk:
        yield chunk


def resolve_urls(track_ids: list[str], level: str | None = None) -> dict:
    """URL al livello richiesto (default AUDIO_LEVEL), poi standard; outer."""
    level = (level or AUDIO_LEVEL).strip().lower()
    urls: dict[str, dict] = {}
    pending = list(track_ids)
    levels = [level]
    if level != "standard":
        levels.append("standard")
    for level in levels:
        missing = [tid for tid in pending if tid not in urls]
        for start in range(0, len(missing), 100):
            batch = missing[start:start + 100]
            ids_param = urllib.parse.quote(
                json.dumps(batch, separators=(",", ":")), safe=""
            )
            url = (
                f"{API}/api/song/enhance/player/url/v1"
                f"?ids={ids_param}&level={level}&encodeType=mp3"
            )
            try:
                data = _get_json(url)
            except Exception as exc:  # noqa: BLE001
                log.warning("URL API failed (%s): %s", level, exc)
                continue
            for item in data.get("data") or []:
                tid = str(item.get("id") or "")
                if tid and item.get("url"):
                    urls[tid] = {
                        "url": item["url"],
                        "type": item.get("type") or "mp3",
                        "size": item.get("size") or 0,
                    }
        pending = [tid for tid in pending if tid not in urls]
        if not pending:
            break

    for tid in pending:
        urls[tid] = {
            "url": f"{API}/song/media/outer/url?id={tid}.mp3",
            "type": "mp3",
            "size": 0,
            "fallback": True,
        }
    return urls


def _safe_name(name: str, limit: int = 120) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit].rstrip(" .") or "untitled"


def _unique_path(dest: Path, name: str) -> Path:
    path = dest / name
    stem, suffix = path.stem, path.suffix
    n = 1
    while path.exists():
        n += 1
        path = dest / f"{stem} ({n}){suffix}"
    path.touch()
    return path


# Gli host restituiti dall'API (m704/m804) sono bloccati da alcuni paesi;
# lo stesso path firmato funziona su questi nodi alternativi.
CDN_FALLBACK_HOSTS = (
    "m701.music.126.net",
    "m702.music.126.net",
    "m703.music.126.net",
    "m801.music.126.net",
    "m803.music.126.net",
)


def _candidate_urls(url: str):
    yield url
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if "music.126.net" not in host:
        return
    for alt in CDN_FALLBACK_HOSTS:
        if alt == host:
            continue
        yield urllib.parse.urlunsplit(
            ("https", alt, parts.path, parts.query, parts.fragment)
        )


def download_one(
    track: dict, info: dict, dest: Path, max_bytes: int
) -> tuple[Path | None, str | None]:
    url = info.get("url")
    if not url:
        return None, "no URL available"
    if info.get("size") and info["size"] > max_bytes:
        return None, "file too large"

    last_reason = "download failed"
    for candidate in _candidate_urls(url):
        tmp_path = None
        try:
            req = urllib.request.Request(
                candidate, headers=_headers(accept_json=False)
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                final_url = resp.geturl()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                length = int(resp.headers.get("Content-Length") or 0)
                if final_url.rstrip("/").endswith("/404") or "text/html" in ctype:
                    last_reason = "unavailable (copyright/VIP)"
                    continue
                if length and length > max_bytes:
                    return None, "file too large"

                ext = (info.get("type") or "").lower()
                if ext not in ("mp3", "flac", "m4a", "aac"):
                    ext = (
                        "flac" if "flac" in ctype else
                        "m4a" if ("mp4" in ctype or "m4a" in ctype) else
                        "mp3"
                    )
                with tempfile.NamedTemporaryFile(
                    prefix=".dl_", suffix=".part", dir=dest, delete=False
                ) as fh:
                    tmp_path = Path(fh.name)
                    total = 0
                    too_big = False
                    while True:
                        chunk = resp.read(64 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            too_big = True
                            break
                        fh.write(chunk)
            if too_big:
                tmp_path.unlink(missing_ok=True)
                return None, "file too large"
            # 512KB esatti è il placeholder d'errore di NetEase
            if total < 20_000 or total == 524_288:
                tmp_path.unlink(missing_ok=True)
                last_reason = "invalid file (NetEase placeholder)"
                continue

            base = _safe_name(
                f"{', '.join(track['artists'])} - {track['title']}"
            )
            with _name_lock:
                final = _unique_path(dest, f"{base}.{ext}")
                os.replace(tmp_path, final)
            return final, None
        except urllib.error.HTTPError as exc:
            if tmp_path:
                tmp_path.unlink(missing_ok=True)
            last_reason = f"HTTP {exc.code}"
            if exc.code == 403:
                continue
            if exc.code in (404, 410):
                return None, "unavailable (copyright/VIP)"
            continue
        except Exception as exc:  # noqa: BLE001
            if tmp_path:
                tmp_path.unlink(missing_ok=True)
            last_reason = str(exc)[:120]
            continue
    return None, last_reason


def download_all(
    tracks: list[dict],
    urls: dict,
    dest: Path,
    max_bytes: int,
    state: dict,
    start_index: int = 1,
    total_count: int | None = None,
) -> tuple[list[Path], list[tuple[str, str]]]:
    files: list[Path] = []
    failed: list[tuple[str, str]] = []
    total = total_count or len(tracks)
    width = max(2, len(str(total)))

    def job(index: int, track: dict):
        info = urls.get(track["id"]) or {}
        state["current"] = f"{', '.join(track['artists'])} - {track['title']}"
        path, reason = download_one(track, info, dest, max_bytes)
        if path:
            numbered = f"{index:0{width}d} - {path.name}"
            with _name_lock:
                final = dest / numbered
                if final.exists():
                    final = _unique_path(dest, numbered)
                    final.unlink(missing_ok=True)
                path.rename(final)
            return final, None
        return None, reason

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(job, start_index + i, track): track
            for i, track in enumerate(tracks)
        }
        for future in as_completed(futures):
            track = futures[future]
            try:
                path, reason = future.result()
            except Exception as exc:  # noqa: BLE001
                path, reason = None, str(exc)[:120]
            if path:
                files.append(path)
                state["ok"] += 1
            else:
                label = f"{', '.join(track['artists'])} - {track['title']}"
                failed.append((label, reason or "unknown error"))
                state["failed"] += 1
                log.info("Skipped %s: %s", label, reason)
            state["done"] += 1
    files.sort(key=lambda p: p.name)
    failed.sort()
    return files, failed


def build_zips(
    files: list[Path],
    info_text: str,
    base_name: str,
    dest: Path,
    max_part_bytes: int,
) -> list[Path]:
    info_size = len(info_text.encode("utf-8")) + 1024
    groups: list[list[Path]] = []
    current: list[Path] = []
    current_size = info_size
    for path in files:
        size = path.stat().st_size + 1024
        if current and current_size + size > max_part_bytes:
            groups.append(current)
            current = []
            current_size = info_size
        current.append(path)
        current_size += size
    if current:
        groups.append(current)

    out = []
    for index, group in enumerate(groups, 1):
        suffix = f" - part{index}" if len(groups) > 1 else ""
        zip_path = dest / f"{base_name}{suffix}.zip"
        with zipfile.ZipFile(
            zip_path, "w", zipfile.ZIP_STORED, allowZip64=True
        ) as zf:
            zf.writestr("_info.txt", info_text)
            for path in group:
                zf.write(path, arcname=path.name)
        out.append(zip_path)
    return out


# ---------------------------------------------------------------- hosting


GOFILE_API = "https://api.gofile.io"


class _MultipartBody:
    """Multipart streamato: il file resta su disco, non in RAM."""

    def __init__(self, boundary: str, fields: dict, filename: str,
                 path: Path, on_bytes=None):
        self._header = b"".join(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; '
                f'name="{name}"\r\n\r\n{value}\r\n'
            ).encode("utf-8")
            for name, value in fields.items()
        ) + (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        self._footer = f"\r\n--{boundary}--\r\n".encode("ascii")
        self._path = path
        self._on_bytes = on_bytes
        self._size = len(self._header) + path.stat().st_size + len(self._footer)
        self._phase = 0
        self._fh = None

    def __len__(self) -> int:
        return self._size

    def read(self, size: int = -1) -> bytes:
        if not size or size < 0:
            size = 1024 * 1024
        out = bytearray()
        while len(out) < size:
            if self._phase == 0:
                out += self._header
                self._phase = 1
            elif self._phase == 1:
                if self._fh is None:
                    self._fh = open(self._path, "rb")
                chunk = self._fh.read(size - len(out))
                if chunk:
                    out += chunk
                    if self._on_bytes:
                        self._on_bytes(len(chunk))
                else:
                    self._phase = 2
            elif self._phase == 2:
                out += self._footer
                self._phase = 3
            else:
                break
        return bytes(out)

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None


def _ascii_name(name: str, fallback: str = "NetEase playlist") -> str:
    """gofile mostra '??' per i nomi non ASCII: uso un nome file ASCII."""
    ascii_name = (name or "").encode("ascii", "ignore").decode("ascii")
    ascii_name = re.sub(r"[^A-Za-z0-9 ._-]+", " ", ascii_name)
    ascii_name = re.sub(r"\s+", " ", ascii_name).strip(" ._-")
    return ascii_name[:80].rstrip(" ._-") or fallback


def _gofile_servers() -> list[str]:
    req = urllib.request.Request(
        f"{GOFILE_API}/servers", headers={"User-Agent": UA}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    servers = [
        s.get("name")
        for s in (data.get("data") or {}).get("servers") or []
        if s.get("name")
    ]
    if data.get("status") != "ok" or not servers:
        raise RuntimeError("server list unavailable")
    return servers


def _gofile_upload(path: Path, server: str, fields: dict, on_bytes) -> dict:
    boundary = f"----NewsDiscBot{os.urandom(12).hex()}"
    body = _MultipartBody(
        boundary, fields, _ascii_name(path.stem) + path.suffix, path, on_bytes
    )
    req = urllib.request.Request(
        f"https://{server}.gofile.io/uploadFile",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "User-Agent": UA,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    finally:
        body.close()
    if data.get("status") != "ok" or not (data.get("data") or {}).get("id"):
        raise RuntimeError(str(data)[:200])
    return data["data"]


class GofileSession:
    """Upload ospite su gofile: tutte le parti nella stessa cartella."""

    def __init__(self):
        self._servers = _gofile_servers()
        self._folder_id = ""
        self._token = ""
        self.page = ""

    def upload(self, paths: list[Path], state: dict):
        for index, path in enumerate(paths, 1):
            state["phase"] = f"Uploading ZIP {index}/{len(paths)}"
            state["upload_bytes"] = 0
            fields = (
                {"folderId": self._folder_id, "token": self._token}
                if self._folder_id and self._token else {}
            )
            last_error = ""
            for attempt in range(3):
                server = self._servers[attempt % len(self._servers)]

                def on_bytes(nbytes: int, _state=state):
                    _state["upload_bytes"] = (
                        _state.get("upload_bytes", 0) + nbytes
                    )

                try:
                    data = _gofile_upload(path, server, fields, on_bytes)
                    self._folder_id = (
                        data.get("parentFolder") or self._folder_id
                    )
                    self._token = data.get("guestToken") or self._token
                    self.page = data.get("downloadPage") or self.page
                    log.info("ZIP uploaded: %s", self.page)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = str(exc)[:160]
                    log.warning(
                        "Upload %s to %s failed (%s/3): %s",
                        path.name, server, attempt + 1, last_error,
                    )
                    time.sleep(2 + attempt * 3)
            else:
                raise RuntimeError(f"upload of {path.name} failed: {last_error}")


# ---------------------------------------------------------------- discord


download_group = app_commands.Group(
    name="download",
    description="Download music (NetEase Cloud Music)",
    guild_only=True,
)


@download_group.command(
    name="playlist",
    description="Download a NetEase playlist (direct links page or gofile ZIP)",
)
@app_commands.describe(
    link="NetEase playlist link or ID",
    mode="Direct links page (no Render bandwidth) or ZIP on gofile",
)
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Direct links page", value="page"),
        app_commands.Choice(name="Gofile ZIP", value="zip"),
    ]
)
async def playlist_cmd(
    interaction: discord.Interaction, link: str, mode: str = DEFAULT_MODE
):
    if interaction.channel_id not in MUSIC_CHANNEL_IDS:
        channels = ", ".join(f"<#{cid}>" for cid in MUSIC_CHANNEL_IDS)
        await interaction.response.send_message(
            f"This command only works in {channels}.",
            ephemeral=True,
        )
        return

    try:
        playlist_id = parse_playlist_id(link)
    except ValueError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return

    if mode == "page":
        if not DOWNLOAD_PAGE_URL:
            await interaction.response.send_message(
                "Page mode is not configured: set `DOWNLOAD_PAGE_URL` to the "
                "link page service URL (see README).",
                ephemeral=True,
            )
            return
        await interaction.response.defer(thinking=True)
        try:
            loop = asyncio.get_running_loop()
            playlist = await loop.run_in_executor(
                None, fetch_playlist, playlist_id
            )
        except Exception as exc:  # noqa: BLE001
            await interaction.edit_original_response(
                content=f"{interaction.user.mention} Playlist error: {exc}"
            )
            return
        page_url = f"{DOWNLOAD_PAGE_URL}/p/{playlist['id']}"
        content = (
            f"{interaction.user.mention} **Playlist:** "
            f"{_safe_name(playlist['name'], 100)}"
            + (f" · {playlist['creator']}" if playlist["creator"] else "")
            + f"\n**Tracks:** {playlist['track_count']}"
            + f"\n**Direct download page:** {page_url}\n"
            "The page lists the available tracks with download buttons. "
            "Links are generated when you open it: reload the page if a "
            "track stops working. The first visit can take up to a minute "
            "while the page service wakes up. VIP/copyright tracks may be "
            "unavailable.\n"
            "Want one ZIP instead? Run the command again with mode "
            "**Gofile ZIP**."
        )
        try:
            await interaction.followup.send(content=content)
        except discord.HTTPException:
            await interaction.channel.send(content=content)
        return

    if not NETEASE_COOKIE:
        await interaction.response.send_message(
            "Missing `NETEASE_COOKIE` in the bot environment: without a "
            "NetEase cookie almost every track returns 404. See README.",
            ephemeral=True,
        )
        return
    if _download_lock.locked():
        await interaction.response.send_message(
            "A download is already running, please try again shortly.",
            ephemeral=True,
        )
        return
    if COOLDOWN_MIN:
        elapsed = time.monotonic() - _last_use.get(interaction.user.id, -1e9)
        wait = COOLDOWN_MIN * 60 - elapsed
        if wait > 0:
            await interaction.response.send_message(
                f"You can download one playlist every {COOLDOWN_MIN} minutes. "
                f"Try again in about {int(wait // 60) + 1} minutes.",
                ephemeral=True,
            )
            return

    await interaction.response.defer(thinking=True)
    _last_use[interaction.user.id] = time.monotonic()

    async with _download_lock:
        temp_dir = Path(tempfile.mkdtemp(prefix="netease_"))
        try:
            loop = asyncio.get_running_loop()
            playlist = await loop.run_in_executor(
                None, fetch_playlist, playlist_id
            )
            ids = playlist["ids"][:MAX_TRACKS]
            omitted = max(0, len(playlist["ids"]) - len(ids))
            tracks = await loop.run_in_executor(None, fetch_tracks, ids)
            if not tracks:
                await interaction.followup.send(
                    "The playlist contains no downloadable tracks.",
                    ephemeral=True,
                )
                return

            await interaction.edit_original_response(
                content=(
                    f"Playlist **{_safe_name(playlist['name'], 80)}**: "
                    f"resolving URLs for {len(tracks)} tracks…"
                )
            )
            urls = await loop.run_in_executor(
                None, resolve_urls, [t["id"] for t in tracks]
            )

            host_limit = HOST_PART_MB * 1024 * 1024
            chunk_limit = CHUNK_MB * 1024 * 1024
            chunks = list(
                chunk_tracks(tracks, urls, chunk_limit, CHUNK_MAX_TRACKS)
            )
            total = len(tracks)
            info_text = (
                f"Playlist: {playlist['name']}\n"
                f"ID: {playlist['id']}\n"
                f"Creator: {playlist['creator']}\n"
                f"Tracks in playlist: {playlist['track_count']}\n"
                f"Tracks requested: {total}"
                + (
                    f" (MAX_TRACKS={MAX_TRACKS} limit, "
                    f"{omitted} omitted)"
                    if omitted else ""
                )
                + "\n\nTracks that could not be downloaded are listed in the "
                "Discord message.\n"
            )
            host_base = _ascii_name(
                f"NetEase {playlist['id']} {playlist['name']}"
            )
            state = {
                "done": 0, "ok": 0, "failed": 0, "current": "",
                "phase": "Preparing", "upload_bytes": 0,
            }
            failed: list[tuple[str, str]] = []
            stop = asyncio.Event()

            async def progress_loop():
                while not stop.is_set():
                    try:
                        if state["phase"].startswith("Downloading"):
                            text = (
                                f"**{_safe_name(playlist['name'], 80)}** · "
                                f"{state['phase']}\n"
                                f"Tracks {state['done']}/{total} "
                                f"(ok {state['ok']}, skipped {state['failed']})"
                                + (
                                    f"\n`{state['current'][:100]}`"
                                    if state["current"] else ""
                                )
                            )
                        else:
                            text = (
                                f"**{_safe_name(playlist['name'], 80)}** · "
                                f"{state['phase']} · "
                                f"{state['upload_bytes'] / (1024 * 1024):.1f} MB"
                            )
                        await interaction.edit_original_response(content=text)
                    except discord.NotFound:
                        break  # token interaction scaduto (lavori lunghi)
                    except discord.HTTPException:
                        pass
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=8)
                    except asyncio.TimeoutError:
                        pass

            progress_task = asyncio.create_task(progress_loop())
            try:
                session = await loop.run_in_executor(None, GofileSession)
                downloaded = 0
                zip_parts = 0
                uploaded_bytes = 0
                for index, chunk in enumerate(chunks, 1):
                    state["phase"] = f"Downloading part {index}/{len(chunks)}"
                    chunk_dir = temp_dir / f"part{index}"
                    chunk_dir.mkdir()
                    files, chunk_failed = await loop.run_in_executor(
                        None,
                        download_all,
                        chunk, urls, chunk_dir, host_limit, state,
                        downloaded + 1, total,
                    )
                    failed.extend(chunk_failed)
                    downloaded += len(chunk)
                    if not files:
                        shutil.rmtree(chunk_dir, ignore_errors=True)
                        continue

                    state["phase"] = f"Building ZIP {index}/{len(chunks)}"
                    zip_paths = await loop.run_in_executor(
                        None,
                        build_zips,
                        files, info_text, host_base, chunk_dir, host_limit,
                    )
                    for path in files:
                        path.unlink(missing_ok=True)

                    state["phase"] = f"Uploading part {index}/{len(chunks)}"
                    await loop.run_in_executor(
                        None, session.upload, zip_paths, state
                    )
                    zip_parts += len(zip_paths)
                    uploaded_bytes += sum(
                        path.stat().st_size for path in zip_paths
                    )
                    for path in zip_paths:
                        path.unlink(missing_ok=True)
                    shutil.rmtree(chunk_dir, ignore_errors=True)

                if not session.page or not state["ok"]:
                    sample = "\n".join(
                        f"- {name}: {reason}" for name, reason in failed[:5]
                    )
                    try:
                        await interaction.followup.send(
                            "No downloadable tracks.\n" + sample,
                            ephemeral=True,
                        )
                    except discord.HTTPException:
                        await interaction.channel.send(
                            f"{interaction.user.mention} "
                            "No downloadable tracks.\n" + sample
                        )
                    return

                summary = (
                    f"**Playlist:** {_safe_name(playlist['name'], 100)}"
                    + (
                        f" · {playlist['creator']}"
                        if playlist["creator"] else ""
                    )
                    + f"\n**Tracks:** {state['ok']}/{total} downloaded"
                    + (f" · {state['failed']} skipped" if failed else "")
                    + (
                        f"\n**Note:** playlist has {playlist['track_count']} "
                        f"tracks; first {total} included (MAX_TRACKS)."
                        if omitted else ""
                    )
                )
                content = (
                    f"{interaction.user.mention} {summary}\n"
                    f"**Download ({zip_parts} ZIP, "
                    f"{uploaded_bytes / (1024 * 1024):.0f} MB):** "
                    f"{session.page}\n"
                    "The link stays active as long as it is downloaded at "
                    "least once every ~10 days."
                )
                try:
                    await interaction.followup.send(content=content)
                except discord.HTTPException:
                    await interaction.channel.send(content=content)
                log.info(
                    "Playlist %s: %s/%s tracks, link %s (%s ZIP)",
                    playlist["id"], state["ok"], total,
                    session.page, zip_parts,
                )
            finally:
                stop.set()
                progress_task.cancel()
                try:
                    await progress_task
                except (asyncio.CancelledError, discord.HTTPException):
                    pass
        except Exception as exc:  # noqa: BLE001
            log.exception("Playlist download failed")
            message = f"{interaction.user.mention} Download error: {exc}"
            try:
                await interaction.followup.send(message, ephemeral=True)
            except discord.HTTPException:
                try:
                    await interaction.channel.send(message)
                except discord.HTTPException:
                    pass
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


_download_lock = asyncio.Lock()
_last_use: dict[int, float] = {}


class MusicBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
        self.tree.add_command(download_group)

    async def on_ready(self):
        log.info("Logged in as %s", self.user)
        guilds: dict[int, discord.Guild] = {}
        for cid in MUSIC_CHANNEL_IDS:
            channel = self.get_channel(cid)
            if channel is None:
                try:
                    channel = await self.fetch_channel(cid)
                except Exception as exc:  # noqa: BLE001
                    log.error("Channel %s not found: %s", cid, exc)
                    continue
            guild = getattr(channel, "guild", None)
            if guild is None:
                log.error("Channel %s is not in a guild.", cid)
                continue
            log.info("Channel: #%s", getattr(channel, "name", cid))
            guilds[guild.id] = guild
        for guild in guilds.values():
            await self._register_command(guild)

    async def _register_command(self, guild: discord.Guild):
        """Create/update only /download, without wiping other commands."""
        payload = download_group.to_dict(self.tree)
        try:
            commands = await self.http.get_guild_commands(
                self.application_id, guild.id
            )
            existing = next(
                (c for c in commands if c.get("name") == "download"), None
            )
            if existing:
                await self.http.edit_guild_command(
                    self.application_id, guild.id, existing["id"], payload
                )
                log.info("Updated /download command")
            else:
                await self.http.upsert_guild_command(
                    self.application_id, guild.id, payload
                )
                log.info("Registered /download command")
        except discord.Forbidden:
            log.error(
                "Missing applications.commands scope: re-invite the bot with "
                "scopes 'bot applications.commands'."
            )
        except Exception:  # noqa: BLE001
            log.exception("Failed to register /download, trying full sync")
            try:
                await self.tree.sync(guild=guild)
            except Exception:  # noqa: BLE001
                log.exception("Command sync failed")


def main():
    if not DISCORD_TOKEN:
        raise SystemExit("Missing DISCORD_TOKEN in the environment")
    if not MUSIC_CHANNEL_IDS:
        raise SystemExit("Missing MUSIC_CHANNEL_ID in the environment")
    if not NETEASE_COOKIE:
        log.warning(
            "NETEASE_COOKIE missing: /download will report the missing cookie."
        )
    MusicBot().run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
