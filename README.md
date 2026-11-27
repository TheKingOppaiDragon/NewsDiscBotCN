# NewsDiscBotCN

Bot Discord che controlla le **dinamiche** della space Bilibili
(`https://space.bilibili.com/3546569016085336/dynamic`) e le inoltra in un
canale del tuo server, con mention automatica (ruolo o utente).

Nessun login Bilibili richiesto: usa l'endpoint pubblico `feed/space` con
firma WBI e cookie `buvid3` anonimi.

## Setup

1. **Bot Discord**
   - Crea un'app su <https://discord.com/developers/applications> → sezione
     *Bot* → copia il **Token**.
   - Invita il bot nel server con scope `bot` (non servono permessi
     particolari, basta *Send Messages* + *Embed Links* nel canale).

2. **ID canale e mention**
   - Attiva la *Modalità sviluppatore* in Impostazioni Discord → Avanzate.
   - Tasto destro sul canale → *Copia ID canale* → `CHANNEL_ID`.
   - Per taggare un ruolo: tasto destro sul ruolo → *Copia ID ruolo* →
     `MENTION=<@&ID_RUOLO>`. Per un utente: `MENTION=<@ID_UTENTE>`.

3. **Config**
   ```bash
   cp .env.example .env
   # compila .env
   python -m pip install -r requirements.txt
   python bot.py
   ```

## Note

- Al primo avvio il bot **non** invia le dinamiche gia' esistenti: le marca
  come lette e parte solo con le novita'. Metti `SEND_BACKFILL=true` in `.env`
  se vuoi ricevere anche quelle esistenti.
- `POLL_INTERVAL=60` secondi: Bilibili applica rate limit aggressivi
  (~1 richiesta/20-60s); intervalli minori rischiano risposte vuote.
- `state.json` tiene traccia delle dinamiche gia' inviate (non eliminarlo,
  altrimenti riparte il backfill).
- Le immagini delle dinamiche vengono mostrate come anteprima nell'embed;
  il link nell'embed apre la pagina della dinamica su Bilibili.

## Deploy (quando vorrai)

Il bot e' un singolo script Python senza stato esterno: gira ovunque ci sia
Python 3.8+. Opzioni economiche:

- **Render / Railway / Fly.io**: hobby tier gratuito o ~$0-5/mese.
- **Stesso server del bot Telegram**: se e' un VPS va benissimo, basta
  `python bot.py` con un process manager (`pm2`, `systemd`, `screen`).
- **Oracle Cloud Free Tier**: VM ARM sempre gratuita.
