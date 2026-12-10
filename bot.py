#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NewsDiscBotCN - Inoltra le novita' della space Bilibili sul canale Discord.

Usage:
    1. Copia .env.example in .env e compila i valori.
    2. python -m pip install -r requirements.txt
    3. python bot.py
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import sys
import time
import urllib.parse
import urllib.request
import http.cookiejar
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import discord
from discord import app_commands

# ---------------------------------------------------------------- config

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
STATE_FILE = BASE_DIR / "state.json"


ENV_KEYS = (
    "DISCORD_TOKEN", "CHANNEL_ID", "MENTION", "BILI_UID",
    "POLL_INTERVAL", "SEND_BACKFILL", "MAX_PAGES", "WEBHOOK_URL",
    "BILI_COOKIE", "MUSIC_CHANNEL_ID", "NETEASE_COOKIE", "MAX_TRACKS",
    "DOWNLOAD_WORKERS", "AUDIO_LEVEL", "HOST_PART_MB", "CHUNK_MB",
    "CHUNK_MAX_TRACKS", "COOLDOWN_MIN", "DOWNLOAD_PAGE_URL",
)


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    # le variabili d'ambiente reali (Render, ecc.) hanno la precedenza
    for k in ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    return env


ENV = load_env(ENV_FILE)

DISCORD_TOKEN = ENV.get("DISCORD_TOKEN", "")
CHANNEL_ID = int(ENV.get("CHANNEL_ID", "0") or 0)
# Mention da inserire in testa ad ogni notifica: <@&ROLE_ID> per un ruolo,
# <@USER_ID> per un utente, oppure qualsiasi stringa (es. @everyone).
MENTION = ENV.get("MENTION", "")
BILI_UID = ENV.get("BILI_UID", "3546569016085336")
# Cookie di sessione Bilibili (es. "SESSDATA=...; bili_jct=...; ..."):
# con login il risk-control e' molto piu' permissivo (utile su IP datacenter)
BILI_COOKIE = ENV.get("BILI_COOKIE", "")
POLL_INTERVAL = int(ENV.get("POLL_INTERVAL", "90"))
# Se true, al primo avvio invia anche le dinamiche gia' esistenti.
SEND_BACKFILL = ENV.get("SEND_BACKFILL", "false").lower() == "true"
MAX_PAGES = int(ENV.get("MAX_PAGES", "3"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("newsdiscbot")

# ---------------------------------------------------------------- bilibili client

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


class BiliClient:
    """Client minimo per x/polymer/web-dynamic/v1/feed/space (no login)."""

    def __init__(self, uid: str):
        self.uid = uid
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj)
        )
        self.wbi_img_key = ""
        self.wbi_sub_key = ""
        self.wbi_fetched_at = 0.0
        self.last_error: str | None = None
        self._load_session_cookie()
        self._init_cookies()

    def _load_session_cookie(self):
        """Inietta BILI_COOKIE nel cookiejar per *.bilibili.com."""
        if not BILI_COOKIE:
            return
        from http.cookiejar import Cookie

        for part in BILI_COOKIE.split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if not k:
                continue
            self.cj.set_cookie(
                Cookie(
                    version=0, name=k, value=v, port=None,
                    port_specified=False, domain=".bilibili.com",
                    domain_specified=True, domain_initial_dot=True,
                    path="/", path_specified=True, secure=False,
                    expires=None, discard=True, comment=None,
                    comment_url=None, rest={}, rfc2109=False,
                )
            )
        log.info("Cookie di sessione Bilibili caricati")

    # -- http helpers -----------------------------------------------------

    def _request(self, url: str) -> dict:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Referer": f"https://space.bilibili.com/{self.uid}/dynamic",
                "Origin": "https://space.bilibili.com",
            },
        )
        with self.opener.open(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _init_cookies(self):
        """Visita la pagina space per ottenere i cookie buvid3."""
        try:
            req = urllib.request.Request(
                f"https://space.bilibili.com/{self.uid}/dynamic",
                headers={"User-Agent": UA},
            )
            with self.opener.open(req, timeout=20) as resp:
                resp.read(2048)
        except Exception as exc:  # noqa: BLE001
            log.warning("Inizializzazione cookie fallita: %s", exc)

    # -- wbi signing ------------------------------------------------------

    def _refresh_wbi(self, force: bool = False):
        if (
            not force
            and self.wbi_img_key
            and time.time() - self.wbi_fetched_at < 6 * 3600
        ):
            return
        try:
            nav = self._request("https://api.bilibili.com/x/web-interface/nav")
            wbi = nav["data"]["wbi_img"]
            self.wbi_img_key = wbi["img_url"].rsplit("/", 1)[1].split(".")[0]
            self.wbi_sub_key = wbi["sub_url"].rsplit("/", 1)[1].split(".")[0]
            self.wbi_fetched_at = time.time()
            log.info("WBI keys aggiornate")
        except Exception as exc:  # noqa: BLE001
            log.warning("Refresh WBI fallito: %s", exc)

    def _wbi_sign(self, params: dict) -> dict:
        if not self.wbi_img_key:
            self._refresh_wbi()
        mixin = "".join(
            (self.wbi_img_key + self.wbi_sub_key)[i]
            for i in MIXIN_KEY_ENC_TAB
        )[:32]
        params = dict(params)
        params["wts"] = int(time.time())
        query = urllib.parse.urlencode(sorted(params.items()))
        params["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
        return params

    # -- feed -------------------------------------------------------------

    def fetch_dynamics(self, seen: set | None = None, _retried: bool = False) -> list:
        """Ritorna le dinamiche recenti (piu' recenti prime). [] su errore.

        Se `seen` e' passato, ferma la paginazione appena una pagina
        contiene solo ID gia' visti (le pagine successive sono piu' vecchie).
        A feed vuoto ritenta una volta dopo aver rinnovato i cookie.
        """
        self._refresh_wbi()
        items = []
        offset = ""
        for _ in range(MAX_PAGES):
            params = {
                "host_mid": self.uid,
                "offset": offset,
                "timezone_offset": "-480",
                "platform": "web",
                "features": (
                    "itemOpusStyle,listOnlyfans,opusBigCover,"
                    "onlyfansAssetsV2"
                ),
                "web_location": "333.1365",
            }
            params = self._wbi_sign(params)
            url = (
                "https://api.bilibili.com/x/polymer/web-dynamic/v1/"
                "feed/space?" + urllib.parse.urlencode(params)
            )
            try:
                res = self._request(url)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"richiesta fallita: {exc}"
                log.warning("Richiesta feed fallita: %s", exc)
                return items
            if res.get("code") != 0:
                self.last_error = (
                    f"code={res.get('code')} msg={res.get('message')}"
                )
                log.warning(
                    "Feed code=%s msg=%s", res.get("code"), res.get("message")
                )
                # possibile rischio: prova a rinnovare i cookie una volta
                if res.get("code") in (-101, -352, 412):
                    self._init_cookies()
                    self._refresh_wbi(force=True)
                return items
            data = res.get("data") or {}
            page = data.get("items") or []
            if page:
                self.last_error = None
            items.extend(page)
            if seen is not None and page and all(
                str(it.get("id_str") or "") in seen for it in page
            ):
                break
            if not data.get("has_more") or not page:
                break
            offset = data.get("offset") or ""
            if not offset:
                break
            if not page and self.last_error is None:
                self.last_error = "feed vuoto (probabile rate limit)"
        if not items and self.last_error is None:
            self.last_error = "nessun item nel feed"
        if not items and not _retried:
            # feed vuoto: puo' essere cookie buvid3 stale o rate limit
            log.info("Feed vuoto, rinnovo cookie e ritento")
            self._init_cookies()
            time.sleep(15)
            return self.fetch_dynamics(seen, _retried=True)
        return items


# ---------------------------------------------------------------- state


def load_state() -> set:
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            return set()
    return set()


def save_state(seen: set):
    # mantieni solo gli ultimi ~1000 id
    ids = list(seen)[-1000:]
    STATE_FILE.write_text(json.dumps(ids), encoding="utf-8")


# ---------------------------------------------------------------- formatting


# Mirror fanmade usato per i link (bilibili.com diretto non embedda
# correttamente in Discord)
FANMADE_HOST = "www.vxbilibili.com"


def https(url: str) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http"):
        return url
    return "https://" + url.lstrip("/")


def bili_link(url: str) -> str:
    """Riscrive un link bilibili verso il mirror fanmade."""
    url = https(url)
    for host in ("www.bilibili.com", "m.bilibili.com"):
        url = url.replace("://" + host, "://" + FANMADE_HOST)
        url = url.replace("//" + host + "/", "//" + FANMADE_HOST + "/")
    return url


def fanmade_text(text: str) -> str:
    """Riscrive i link bilibili dentro il testo di una dinamica."""
    if not text:
        return text
    text = text.replace("www.bilibili.com", FANMADE_HOST)
    text = text.replace("m.bilibili.com", FANMADE_HOST)
    return text


def clean_text(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def dynamic_url(item: dict) -> str:
    """URL del contenuto: video per i post archive, opus per i post testuali.

    I link /video/BV... e /opus/... sono quelli che Discord sa embedare
    correttamente (titolo + anteprima).
    """
    major = (item.get("modules", {}).get("module_dynamic", {}) or {}).get(
        "major"
    ) or {}
    for key in ("opus", "archive", "draw", "article", "music", "pgc"):
        sub = major.get(key) or {}
        if isinstance(sub, dict) and sub.get("jump_url"):
            return bili_link(sub["jump_url"])
    did = item.get("id_str")
    if did:
        return f"https://{FANMADE_HOST}/opus/{did}"
    more = item.get("modules", {}).get("module_more") or {}
    if more.get("jump_url"):
        return bili_link(more["jump_url"])
    return ""


def has_major_type(item: dict) -> bool:
    """False per i post di sistema (lotterie, vincite) senza major.type."""
    major = (
        (item.get("modules", {}).get("module_dynamic", {}) or {}).get(
            "major"
        )
    ) or {}
    return bool(major.get("type"))


def extract(item: dict) -> dict:
    """Estrae campi uniformi da una dinamica qualunque."""
    modules = item.get("modules", {})
    md = modules.get("module_dynamic", {}) or {}
    major = md.get("major") or {}
    author = modules.get("module_author") or {}
    tag = (modules.get("module_tag") or {}).get("text", "")

    mtype = major.get("type", "")
    title, text, images = "", "", []

    opus = major.get("opus") or {}
    if opus:
        title = opus.get("title") or ""
        text = ((opus.get("summary") or {}).get("text")) or ""
        for pic in opus.get("pics") or []:
            u = pic.get("url")
            if u:
                images.append(https(u))

    archive = major.get("archive") or {}
    if archive:
        title = title or archive.get("title") or ""
        desc = archive.get("desc") or ""
        text = text or desc
        cover = archive.get("cover")
        if cover:
            images.insert(0, https(cover))

    # altri tipi (draw, article, music, pgc, live...) => fallback generico
    if not (title or text):
        desc = md.get("desc") or {}
        text = desc.get("text") or ""
        text = text.replace("\n", " ")
    for key in ("draw", "article", "music", "pgc", "live"):
        sub = major.get(key) or {}
        if isinstance(sub, dict):
            title = title or sub.get("title") or sub.get("desc") or ""
            text = text or sub.get("desc") or ""
            cover = sub.get("cover")
            if cover and not images:
                images.append(https(cover))

    # i post OPUS non hanno titolo: usa la prima riga del testo cosi'
    # l'embed ha sempre un titolo cliccabile verso la dinamica
    if not title and text:
        first = next(
            (ln.strip() for ln in text.splitlines() if ln.strip()), ""
        )
        if len(first) > 100:
            first = first[:100].rstrip() + "…"
        title = first

    return {
        "id": str(item.get("id_str") or ""),
        "type": mtype,
        "tag": tag,
        "author": author.get("name") or "Bilibili",
        "author_url": (
            f"https://space.bilibili.com/{author.get('mid')}"
            if author.get("mid")
            else ""
        ),
        # space.bilibili.com e' dominio separato: il mirror non lo replica
        "face": https(author.get("face") or ""),
        "title": clean_text(fanmade_text(title), 256),
        "text": clean_text(fanmade_text(text)),
        "images": images[:4],
        "url": dynamic_url(item),
    }


def compose_description(d: dict) -> str:
    description = d["text"] or ""
    if d["url"]:
        link = f"[Open on Bilibili]({d['url']})"
        description = f"{description}\n\n{link}" if description else link
    return description


def build_embed(d: dict) -> discord.Embed:
    color = 0xFB7299  # rosa bilibili
    author_line = d["author"]
    if d["tag"]:
        author_line += f"  ·  {d['tag']}"

    embed = discord.Embed(
        title=d["title"] or None,
        description=compose_description(d) or None,
        url=d["url"] or None,
        color=color,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(
        name=author_line,
        icon_url=d["face"] or discord.Embed.Empty,
        url=d["author_url"] or discord.Embed.Empty,
    )
    if d["images"]:
        embed.set_image(url=d["images"][0])
    if d["url"]:
        embed.set_footer(text="Open on Bilibili")
    return embed


# ---------------------------------------------------------------- discord bot


class NewsBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.bili = BiliClient(BILI_UID)
        self.channel: discord.TextChannel | None = None
        self.seen: set = load_state()
        self._first_run = not STATE_FILE.exists()
        self.tree = app_commands.CommandTree(self)

        @self.tree.command(
            name="test", description="Invia l'ultimo post Bilibili nel canale"
        )
        async def test_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            items = await self.loop.run_in_executor(
                None, lambda: self.bili.fetch_dynamics(self.seen)
            )
            if not items:
                # un retry dopo 20s: di solito il rate limit dura poco
                await asyncio.sleep(20)
                items = await self.loop.run_in_executor(
                    None, lambda: self.bili.fetch_dynamics(self.seen)
                )
            if not items:
                motivo = self.bili.last_error or "sconosciuto"
                await interaction.followup.send(
                    f"Nessuna dinamica recuperata ({motivo}). "
                    "Riprova tra un minuto.",
                    ephemeral=True,
                )
                return
            # invia solo post non ancora mandati: niente duplicati col poll.
            # salta i post in evidenza (置顶) e quelli di sistema
            # (lotterie/vincite: nessun major.type)
            item = None
            for cand in items[:10]:
                if not has_major_type(cand):
                    continue
                did = str(cand.get("id_str") or "")
                if did and did in self.seen:
                    continue
                tag = (
                    (cand.get("modules", {}).get("module_tag") or {}).get(
                        "text", ""
                    )
                )
                if "置顶" not in tag:
                    item = cand
                    break
            if item is None:
                await interaction.followup.send(
                    "Nessun post nuovo: tutto già inviato.", ephemeral=True
                )
                return
            if not self.channel:
                await interaction.followup.send(
                    "Canale non configurato.", ephemeral=True
                )
                return
            d = extract(item)
            content = f"{MENTION}\n" if MENTION else ""
            try:
                await self.channel.send(
                    content=content, embed=build_embed(d)
                )
            except discord.HTTPException as exc:
                await interaction.followup.send(
                    f"Invio fallito: {exc}", ephemeral=True
                )
                return
            # marca come visto: il poll non deve reinviarlo
            if d["id"]:
                self.seen.add(d["id"])
                save_state(self.seen)
            await interaction.followup.send(
                f"Inviato: {d['url'] or d['id']}", ephemeral=True
            )

        @self.tree.command(
            name="dump", description="Mostra il JSON grezzo dell'ultimo post"
        )
        async def dump_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            items = await self.loop.run_in_executor(
                None, lambda: self.bili.fetch_dynamics(self.seen)
            )
            if not items:
                await asyncio.sleep(20)
                items = await self.loop.run_in_executor(
                    None, lambda: self.bili.fetch_dynamics(self.seen)
                )
            if not items:
                await interaction.followup.send(
                    f"Nessuna dinamica ({self.bili.last_error or '?'}).",
                    ephemeral=True,
                )
                return
            righe = []
            for it in items[:5]:
                d = extract(it)
                anteprima = (d["title"] or d["text"]).replace("\n", " ")[:70]
                mark = "" if d["id"] in self.seen else " **NUOVO**"
                righe.append(
                    f"`{d['id']}` {d['type'].replace('MAJOR_TYPE_', '') or '?'}"
                    f"{mark} | {anteprima}"
                )
            raw = json.dumps(items[0], ensure_ascii=False)
            if len(raw) > 1200:
                raw = raw[:1200] + "…[troncato]"
            await interaction.followup.send(
                "**Ultimi post:**\n" + "\n".join(righe)
                + f"\n\nJSON primo item:\n```json\n{raw}\n```",
                ephemeral=True,
            )

    async def on_ready(self):
        log.info("Login come %s", self.user)
        channel = self.get_channel(CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(CHANNEL_ID)
            except Exception as exc:  # noqa: BLE001
                log.error("Canale %s non trovato: %s", CHANNEL_ID, exc)
        self.channel = channel
        if channel:
            log.info("Canale: #%s", getattr(channel, "name", CHANNEL_ID))
            # registra /test solo in questo server (sincronizzazione istantanea)
            try:
                self.tree.copy_global_to(guild=channel.guild)
                synced = await self.tree.sync(guild=channel.guild)
                log.info("Comandi slash sincronizzati: %d", len(synced))
            except Exception as exc:  # noqa: BLE001
                log.warning("Sync comandi fallita: %s", exc)
                await self.tree.sync()
        self.loop.create_task(self.poll_loop())

    async def poll_loop(self):
        # piccolo jitter iniziale
        await asyncio.sleep(3)
        while not self.is_closed():
            try:
                await self.poll_once()
            except Exception:  # noqa: BLE001
                log.exception("Errore nel poll")
            await asyncio.sleep(POLL_INTERVAL)

    async def poll_once(self):
        items = await self.loop.run_in_executor(
            None, lambda: self.bili.fetch_dynamics(self.seen)
        )
        if not items:
            log.info("Poll senza risultati: %s", self.bili.last_error)
            return

        new_items = []
        for it in items:
            did = str(it.get("id_str") or "")
            if did and did not in self.seen and has_major_type(it):
                new_items.append(it)

        # primi avvio: marca tutto come visto senza spam
        if self._first_run and not SEND_BACKFILL:
            for it in items:
                did = str(it.get("id_str") or "")
                if did:
                    self.seen.add(did)
            self._first_run = False
            save_state(self.seen)
            log.info(
                "Primo avvio: %d dinamiche esistenti ignorate", len(items)
            )
            return

        if not new_items:
            return

        # ordine cronologico: la prima e' la piu' recente
        for it in reversed(new_items):
            d = extract(it)
            if not d["id"]:
                continue
            await self.send_dynamic(d)
            self.seen.add(d["id"])
            save_state(self.seen)
            await asyncio.sleep(1.5)  # evita flood limite

    async def send_dynamic(self, d: dict):
        if not self.channel:
            log.warning("Canale non disponibile, salto %s", d["id"])
            return
        embed = build_embed(d)
        content = f"{MENTION}\n" if MENTION else ""
        try:
            await self.channel.send(content=content, embed=embed)
            log.info("Inviata dinamica %s (%s)", d["id"], d["type"])
        except discord.HTTPException as exc:
            log.error("Invio fallito per %s: %s", d["id"], exc)


def main():
    if not DISCORD_TOKEN:
        sys.exit("Manca DISCORD_TOKEN in .env")
    if not CHANNEL_ID:
        sys.exit("Manca CHANNEL_ID in .env")
    bot = NewsBot()
    bot.run(DISCORD_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
