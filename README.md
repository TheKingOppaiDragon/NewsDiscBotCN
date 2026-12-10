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
tramite `run_all.py`, usa `DISCORD_TOKEN` e funziona **solo** nei canali
indicati in `MUSIC_CHANNEL_ID` (default `1220851890179539086`; per più canali
separa gli ID con una virgola, es. `1220851890179539086,1575418675354280037`).
Il webhook delle news
resta com'è: `run_all.py` avvia `webhook_bot.py` e `music_bot.py` insieme,
riavviandoli se uno dei due esce.

Il comando ha due modalità (`mode`):

- **Direct links page** (default se `DOWNLOAD_PAGE_URL` è impostata): il bot
  posta il link di una pagina web (`link_page.py`) con la lista dei brani e i
  bottoni di download, in FLAC se l'account può o in MP3 come fallback.
  L'audio va dal CDN NetEase al browser dell'utente,
  quindi **non consuma banda Render** e non crea file sul worker.
- **Gofile ZIP**: scarica i brani, crea gli ZIP e li carica su gofile; nel
  canale arriva un solo link. Consuma banda in uscita Render (una volta per
  playlist, non per utente) e richiede più tempo.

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
     DOWNLOAD_PAGE_URL=http://127.0.0.1:8080
     MAX_TRACKS=300
     AUDIO_LEVEL=standard
     ```
3. **Avvio in locale** (solo per test):
   ```bash
   python run_all.py     # news + musica insieme
   python link_page.py   # pagina su http://127.0.0.1:8080
   python music_bot.py   # solo il bot musica
   ```
4. Nel canale configurato:
   `/download playlist link:<link o ID> mode:<Direct links page|Gofile ZIP>`.

### Deploy su Render

Il bot gira in **un unico background worker** (`python run_all.py`). La pagina
dei link diretti è un secondo servizio **Web Service gratuito**
(`python link_page.py`): un background worker non ha un URL pubblico, mentre il
web service costa 0 $ e, se va in sleep, si risveglia alla prima visita.

1. Se esiste ancora un worker separato per la musica, **sospendilo o
   eliminalo**: due bot musica con lo stesso token si danno fastidio (e paghi
   due servizi). Il solo worker da tenere è quello delle news.
2. Nel worker esistente, *Settings* → *Build & Deploy* → **Start Command**:
   cambia `python webhook_bot.py` in **`python run_all.py`** e salva.
3. Nella tab *Environment* del worker aggiungi:
   - `DISCORD_TOKEN`: token del bot (lo stesso del test locale).
   - `NETEASE_COOKIE`: `MUSIC_U=...; __csrf=...` del tuo account.
   - `MUSIC_CHANNEL_ID`: `1220851890179539086` (per testare aggiungi l'ID
     del canale di test separato da virgola, es.
     `1220851890179539086,1575418675354280037`).
   - `DOWNLOAD_PAGE_URL`: lo ottieni al punto 5.
   - `MAX_TRACKS=300`, `AUDIO_LEVEL=standard`, `HOST_PART_MB=300`,
     `CHUNK_MB=200`, `CHUNK_MAX_TRACKS=30`, `COOLDOWN_MIN=10`.
4. Crea il web service gratuito: **New +** → *Web Service* → stesso repo,
   nome `newsdiscbot-links`, build `pip install -r requirements.txt`, start
   `python link_page.py`, piano **Free**, health check `/healthz`. Nella sua
   tab *Environment* metti:
   - `NETEASE_COOKIE`: lo stesso cookie del worker.
   - `PAGE_LEVEL=lossless` (default; `standard` per MP3), `MAX_TRACKS=300`,
     `ZIP_PART_MB=200` (facoltativo).
5. Copia l'URL del web service (`https://newsdiscbot-links.onrender.com` o
   simile), mettilo in `DOWNLOAD_PAGE_URL` del worker e ridistribuisci.
6. Controlla i **Logs** del worker: `[supervisor] ...`, poi `[news] ...` e
   `[music] ...`; nel bot musica deve comparire `Logged in as ...`,
   `Channel: #...`, `Registered /download command`.
7. Non tenere in esecuzione il bot in locale e su Render contemporaneamente
   con lo stesso token: per testare in locale, sospendi il worker Render.

Resource: i due processi del worker condividono 512 MB di RAM e ~0,6 GB di
disco di picco (solo con la modalità ZIP). Se va in OOM durante playlist
grosse, passa a un'istanza più grande. Se muore un solo processo, il
supervisor lo riavvia con backoff senza fermare l'altro.

### Modalità pagina (link diretti)

- All'apertura della pagina il servizio risolve la playlist e gli URL dei
  brani (cache 4 minuti), li riscrive su un nodo CDN raggiungibile
  (`m701/m703/m801/m803`) e mostra i bottoni. Il browser scarica il file
  direttamente da NetEase (CORS abilitato) con nome
  `NN - Artista - Titolo.flac` o `.mp3`.
- **Qualità**: selettore *FLAC (best)* / *MP3 (standard)*, default
  `PAGE_LEVEL` (lossless). Il FLAC richiede che l'account del cookie possa
  riprodurlo: i brani senza FLAC ripiegano automaticamente su MP3, gli altri
  risultano `unavailable`. Un brano FLAC pesa 40-60 MB (un MP3 ~4-5 MB) e lo
  scarica chi usa la pagina, non Render.
- **Download ZIP** scarica i brani nel browser e crea lo ZIP **lì**, senza
  passare dal server: su Chrome/Edge (File System Access API) salva un unico
  `.zip` scelto dall'utente; sugli altri browser, o se la selezione supera
  3,5 GB (limite ZIP senza ZIP64), lo divide in parti da `ZIP_PART_MB`
  (default 200 MB) e il browser può chiedere di consentire i download
  multipli. C'è anche *Stop* (lo ZIP parziale resta valido).
- I bottoni su ogni riga scaricano il singolo brano. I link sono temporanei:
  vengono rigenerati a ogni apertura della pagina; se un brano non parte,
  ricarica (`Refresh links`).
- Ogni riga mostra la copertina dell'album. Il download (singolo o ZIP)
  incorpora nel file i tag — titolo, artista, album, anno, numero traccia — e
  la copertina ufficiale a 500 px (ID3 per gli MP3, Vorbis comment + picture
  per i FLAC). Le copertine passano dal proxy `/img` del servizio (i server
  NetEase non mandano header CORS): pochi kB per brano, l'audio resta diretto
  dal CDN al browser.
- La pagina è pubblica: chiunque abbia il link può scaricare la playlist.
- Il primo accesso dopo ~15 minuti di inattività può richiedere fino a un
  minuto (risveglio del servizio free).
- I brani VIP/copyright non disponibili per il tuo account risultano
  `unavailable`.

### Modalità ZIP (gofile)

- Il worker scarica i brani una parte alla volta, crea lo ZIP e lo carica su
  **gofile.io** come ospite, poi cancella subito i file locali. Tutte le parti
  finiscono nella **stessa pagina gofile**: nel canale arriva **un solo link**.
  Non servono account o API key gofile.
- `CHUNK_MB=200` limita i brani tenuti sul disco del worker e `HOST_PART_MB=300`
  la dimensione di ogni ZIP: il picco su disco resta sotto ~0,6 GB, adatto ai
  filesystem temporanei di Render. Una playlist da 300 brani a `standard`
  produce ~4-6 parti, tutte scaricabili dallo stesso link.
- Il link gofile resta attivo finché il file viene scaricato almeno una volta
  ogni ~10 giorni. Non è un archivio permanente.
- Se l'upload gofile fallisce, il job si interrompe con un errore: non viene
  riempito il canale di allegati Discord.
- `COOLDOWN_MIN=10`: ogni utente può lanciare un download ZIP ogni 10 minuti;
  il bot esegue comunque un solo download alla volta.

Note:
- `AUDIO_LEVEL` sceglie la qualità: `standard` (128k, default, più veloce e
  leggero), `higher` (192k) o `exhigh` (320k). Con playlist grandi conviene
  `standard` per ridurre tempo e banda.
- Il bot scarica con la **tua** sessione NetEase: restano disponibili solo i
  brani che il tuo account può riprodurre (i brani VIP richiedono un account
  VIP). Scarica solo contenuti che hai diritto di scaricare.
- Cookie e token stanno nelle variabili d'ambiente segrete di Render: Render le
  cifra, ma chi ha accesso al dashboard può leggerle. Non condividerle.
- `MAX_TRACKS` (default 300) limita i brani per comando, per non abusare del
  canale e delle API.
- Se NetEase restituisce URL su nodi CDN bloccati (HTTP 403), sia il worker sia
  la pagina riprovano sui nodi alternativi `m701/m703/m801/m803`.
- Pubblicando un link gofile o della pagina il contenuto diventa accessibile a
  chiunque abbia il link: valuta tu se può essere condiviso pubblicamente.
- Banda Render: il piano Hobby include 5 GB al mese, poi ~0,15 $/GB. La
  modalità pagina consuma solo l'HTML (pochi KB); un job ZIP da 300 brani a
  `standard` carica ~1 GB verso gofile (a 320k ~2,3 GB).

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
