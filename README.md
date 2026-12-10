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
   - Invita il bot nel server con gli scope `bot applications.commands`
     (servono per i comandi slash; basta *Send Messages* + *Embed Links* nel
     canale).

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

## Comando `/download playlist` (bot separato)

Un webhook non può ricevere slash command: serve un bot connesso al gateway.
`music_bot.py` è un processo separato che usa lo stesso `DISCORD_TOKEN` e
funziona **solo** nel canale `MUSIC_CHANNEL_ID` (default
`1220851890179539086`). Il webhook delle news su Render resta intatto.

1. **Invito**: se il bot era stato invitato solo con scope `bot`, re-invitalo
   con `bot applications.commands` (Applications → OAuth2 → URL Generator, o
   `<https://discord.com/oauth2/authorize?client_id=APP_ID&scope=bot%20applications.commands&permissions=52224>`).
2. **Cookie NetEase** (obbligatorio per quasi tutti i brani):
   - Fai login su <https://music.163.com> (il sito è **music.163.com**, non
     `hr.163.com`).
   - F12 → *Application* → *Cookies* → `https://music.163.com` → copia il
     valore di `MUSIC_U`.
   - Aggiungi in `.env` (file già in `.gitignore`, il cookie non va su Git):
     ```bash
     MUSIC_CHANNEL_ID=1220851890179539086
     NETEASE_COOKIE=MUSIC_U=...; __csrf=...
     MAX_TRACKS=300
     ```
3. **Avvio in locale** (solo per test):
   ```bash
   python music_bot.py
   ```
4. Nel canale configurato: `/download playlist link:<link o ID>`.

### Deploy su Render

Il bot è pensato per girare come **background worker** su Render, così il tuo
PC può restare spento. Gli utenti del server ricevono un link gofile e
scaricano con la propria connessione: il traffico di download non passa dal
bot.

1. Carica il repo su GitHub e crea/aggiorna il Blueprint: `render.yaml` ora
   contiene anche il worker `newsdiscbot-music` (`python music_bot.py`) accanto
   al worker delle news. Restano due servizi separati nello **stesso progetto**
   Render: uno non tocca l'altro.
   Serve un piano a pagamento per i worker: il piano *Starter* da 512 MB basta
   (~7 $/mese).
   - Se il progetto su Render è già un Blueprint, dal dashboard fai
     **Sync** (o *Manual Sync*): comparirà il nuovo worker.
   - Se il servizio news era stato creato a mano, crea un **Background
     Worker** nello stesso progetto collegato allo stesso repo, build
     `pip install -r requirements.txt`, start `python music_bot.py`.
2. Prima di avviarlo, **invita il bot Discord** nel server del canale musica:
   un webhook e un bot sono cose diverse, il comando slash richiede che il bot
   sia membro del server (scope `bot applications.commands`). Il canale può
   essere vuoto: non serve un webhook lì.
3. Nel dashboard Render compila le variabili segrete del worker:
   - `DISCORD_TOKEN`: token del bot (lo stesso del test locale).
   - `NETEASE_COOKIE`: `MUSIC_U=...; __csrf=...` del tuo account.
   - `MUSIC_CHANNEL_ID`: è già `1220851890179539086` in `render.yaml`; per
     testare usa `1575418675354280037`. Cambiarlo richiede un sync/restart del
     worker.
4. Le variabili non segrete (`MAX_TRACKS=300`, `AUDIO_LEVEL=exhigh`,
   `HOST_PART_MB=300`, `CHUNK_MB=200`, `COOLDOWN_MIN=10`) sono già in
   `render.yaml`.
5. Non tenere in esecuzione il bot in locale e su Render contemporaneamente
   con lo stesso token: per testare in locale, sospendi il worker Render.

Come funziona:
- Il worker scarica i brani una parte alla volta, crea lo ZIP e lo carica su
  **gofile.io** come ospite, poi cancella subito i file locali. Tutte le parti
  finiscono nella **stessa pagina gofile**: nel canale arriva **un solo link**.
  Non servono account o API key gofile.
- `CHUNK_MB=200` limita i brani tenuti sul disco del worker e `HOST_PART_MB=300`
  la dimensione di ogni ZIP: il picco su disco resta sotto ~0,6 GB, adatto ai
  filesystem temporanei di Render. Una playlist da 300 brani a 320k produce
  ~8-12 parti, tutte scaricabili dallo stesso link.
- Il link gofile resta attivo finché il file viene scaricato almeno una volta
  ogni ~10 giorni. Non è un archivio permanente.
- Se l'upload gofile fallisce, il job si interrompe con un errore: non viene
  riempito il canale di allegati Discord.
- `AUDIO_LEVEL` sceglie la qualità: `standard` (128k, più veloce e leggero),
  `higher` (192k) o `exhigh` (320k, default). Con playlist grandi conviene
  `standard` per ridurre tempo e banda.
- `COOLDOWN_MIN=10`: ogni utente può lanciare un download ogni 10 minuti; il
  bot esegue comunque un solo download alla volta.

Note:
- Il bot scarica con la **tua** sessione NetEase: restano disponibili solo i
  brani che il tuo account può riprodurre (i brani VIP richiedono un account
  VIP). Scarica solo contenuti che hai diritto di scaricare.
- Cookie e token stanno nelle variabili d'ambiente segrete di Render: Render le
  cifra, ma chi ha accesso al dashboard può leggerle. Non condividerle.
- `MAX_TRACKS` (default 300) limita i brani per comando, per non abusare del
  canale e delle API.
- Se NetEase restituisce URL su nodi CDN bloccati (HTTP 403), il bot riprova
  automaticamente lo stesso URL sui nodi alternativi
  `m701/m702/m703/m801/m803`.
- Pubblicando un link gofile il file diventa accessibile a chiunque abbia il
  link: valuta tu se il contenuto può essere condiviso pubblicamente.
- Banda Render: il piano Hobby include 5 GB al mese, poi ~0,15 $/GB. Un job da
  300 brani a 320k carica ~2,3 GB verso gofile; con `AUDIO_LEVEL=standard`
  circa la metà.
- Lo ZIP viene caricato dal datacenter Render, non dalla tua linea: i tempi
  dipendono dalla banda del worker e dalla velocità di gofile.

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
