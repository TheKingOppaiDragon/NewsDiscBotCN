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

## Comando `/download playlist`

Un webhook non può ricevere slash command: serve un bot connesso al gateway.
`music_bot.py` è un processo separato avviato dallo stesso worker delle news
tramite `run_all.py`, usa `DISCORD_TOKEN` e funziona **solo** nel canale
`MUSIC_CHANNEL_ID` (default `1220851890179539086`). Il webhook delle news
resta com'è: `run_all.py` avvia `webhook_bot.py` e `music_bot.py` insieme,
riavviandoli se uno dei due esce.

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
   python run_all.py   # news + musica insieme
   python music_bot.py # solo il bot musica
   ```
4. Nel canale configurato: `/download playlist link:<link o ID>`.

### Deploy su Render

Tutto gira in **un unico background worker** (`python run_all.py`), così paghi
un solo servizio e gestisci un solo progetto. Gli utenti del server ricevono un
link gofile e scaricano con la propria connessione: il traffico di download non
passa dal bot.

1. Se esiste ancora un worker separato per la musica, **sospendilo o
   eliminalo**: due bot musica con lo stesso token si danno fastidio (e paghi
   due servizi). Il solo worker da tenere è quello delle news.
2. Nel worker esistente, *Settings* → *Build & Deploy* → **Start Command**:
   cambia `python webhook_bot.py` in **`python run_all.py`** e salva.
3. Nella tab *Environment* dello stesso worker aggiungi:
   - `DISCORD_TOKEN`: token del bot (lo stesso del test locale).
   - `NETEASE_COOKIE`: `MUSIC_U=...; __csrf=...` del tuo account.
   - `MUSIC_CHANNEL_ID`: `1220851890179539086` (per testare usa
     `1575418675354280037`).
   - `MAX_TRACKS=300`, `AUDIO_LEVEL=exhigh`, `HOST_PART_MB=300`,
     `CHUNK_MB=200`, `CHUNK_MAX_TRACKS=30`, `COOLDOWN_MIN=10`.
4. Avvia il deploy e controlla i **Logs**: righe `[supervisor] ...`, poi
   `[news] ...` e `[music] ...`; nel bot musica deve comparire
   `Logged in as ...`, `Channel: #...`, `Registered /download command`.
5. Non tenere in esecuzione il bot in locale e su Render contemporaneamente
   con lo stesso token: per testare in locale, sospendi il worker Render.

Resource: i due processi condividono 512 MB di RAM e ~0,6 GB di disco di picco
(solo quando scarica una playlist). Se il worker va in OOM durante playlist
grosse, passa a un'istanza più grande. Se muore un solo processo, il supervisor
lo riavvia con backoff senza fermare l'altro.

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
