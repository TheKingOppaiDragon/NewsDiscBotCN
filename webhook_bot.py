#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NewsDiscBotCN - versione WEBHOOK (niente bot Discord).

Setup:
    1. Nel canale Discord: Impostazioni canale -> Integrazioni ->
       Webhooks -> Nuovo webhook -> Copia URL.
    2. In .env aggiungi:  WEBHOOK_URL=https://discord.com/api/webhooks/...
    3. python webhook_bot.py

Test singolo:  python webhook_bot.py --test
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# bot.py gia' configura stdout/stderr in UTF-8 all'import
from bot import (
    BILI_UID,
    ENV,
    MENTION,
    POLL_INTERVAL,
    SEND_BACKFILL,
    STATE_FILE,
    BiliClient,
    compose_description,
    extract,
    has_major_type,
    load_state,
    save_state,
)

WEBHOOK_URL = ENV.get("WEBHOOK_URL", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("newsdiscbot-wh")


# ---------------------------------------------------------------- discord webhook


def mention_payload() -> tuple:
    """Da MENTION ricava (content, allowed_mentions) per il webhook."""
    s = MENTION.strip()
    if not s:
        return "", {"parse": []}
    m = re.fullmatch(r"<@&(\d+)>", s)
    if m:
        return s, {"parse": [], "roles": [m.group(1)]}
    m = re.fullmatch(r"<@!?(\d+)>", s)
    if m:
        return s, {"parse": [], "users": [m.group(1)]}
    if s in ("@everyone", "@here"):
        return s, {"parse": ["everyone"]}
    # testo qualsiasi (es. @AP): mostrato ma senza ping
    return s, {"parse": []}


def build_embed(d: dict) -> dict:
    e = {}
    if d["title"]:
        e["title"] = d["title"]
    desc = compose_description(d)
    if desc:
        e["description"] = desc
    if d["url"]:
        e["url"] = d["url"]
    e["color"] = 0xFB7299
    e["timestamp"] = datetime.now(timezone.utc).isoformat()
    author = {"name": d["author"] + (f"  ·  {d['tag']}" if d["tag"] else "")}
    if d["face"]:
        author["icon_url"] = d["face"]
    if d["author_url"]:
        author["url"] = d["author_url"]
    e["author"] = author
    if d["images"]:
        e["image"] = {"url": d["images"][0]}
    e["footer"] = {"text": "Open on Bilibili"}
    return e


def send(d: dict) -> bool:
    content, allowed = mention_payload()
    payload = {
        # il messaggio appare come l'autore Bilibili
        "username": d["author"],
        "embeds": [build_embed(d)],
        "allowed_mentions": allowed,
    }
    if d["face"]:
        payload["avatar_url"] = d["face"]
    if content:
        payload["content"] = content
    sep = "&" if "?" in WEBHOOK_URL else "?"
    url = f"{WEBHOOK_URL}{sep}wait=false"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "NewsDiscBotCN/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status in (200, 204)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        log.error("Webhook HTTP %s: %s", exc.code, body)
        return False
    except Exception as exc:  # noqa: BLE001
        log.error("Webhook fallito: %s", exc)
        return False


# ---------------------------------------------------------------- logica


def publishable(item: dict) -> bool:
    return has_major_type(item) and "置顶" not in (
        (item.get("modules", {}).get("module_tag") or {}).get("text", "")
    )


def pick_test_item(items: list):
    """Più recente dinamica pubblicabile (salta evidenza e post di sistema)."""
    for it in items[:10]:
        if publishable(it):
            return it
    return None


def poll_once(bili: BiliClient, seen: set, first_run: bool):
    items = bili.fetch_dynamics(seen)
    if not items:
        log.info("Poll senza risultati: %s", bili.last_error)
        return

    if first_run and not SEND_BACKFILL:
        for it in items:
            did = str(it.get("id_str") or "")
            if did:
                seen.add(did)
        save_state(seen)
        log.info("Primo avvio: %d dinamiche esistenti ignorate", len(items))
        return

    new_items = []
    for it in items:
        did = str(it.get("id_str") or "")
        if did and did not in seen and has_major_type(it):
            new_items.append(it)

    for it in reversed(new_items):
        d = extract(it)
        if not d["id"]:
            continue
        if send(d):
            log.info("Inviata dinamica %s (%s)", d["id"], d["type"])
        seen.add(d["id"])
        save_state(seen)
        time.sleep(1.5)


def test_once(bili: BiliClient, seen: set):
    items = bili.fetch_dynamics(seen)
    if not items:
        log.error("Nessuna dinamica (%s)", bili.last_error)
        sys.exit(1)
    it = pick_test_item(items)
    if it is None:
        log.error("Nessun post pubblicabile trovato")
        sys.exit(1)
    d = extract(it)
    if send(d):
        log.info("Test inviato: %s", d["url"] or d["id"])
    if d["id"]:
        seen.add(d["id"])
        save_state(seen)


def main():
    if not WEBHOOK_URL:
        sys.exit("Manca WEBHOOK_URL in .env")

    bili = BiliClient(BILI_UID)
    seen = load_state()
    first_run = not STATE_FILE.exists()

    if "--test" in sys.argv:
        test_once(bili, seen)
        return

    log.info("Webhook bot avviato (poll ogni %ds)", POLL_INTERVAL)
    while True:
        try:
            poll_once(bili, seen, first_run)
            first_run = False
        except Exception:  # noqa: BLE001
            log.exception("Errore nel poll")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
