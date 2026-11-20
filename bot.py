import os
import threading
import random
import asyncio
import logging
import re
import html as html_lib
import pytz
import hashlib
import psycopg2
from psycopg2.extras import DictCursor
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from telegram import Update, ChatPermissions, LinkPreviewOptions, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.error import BadRequest, RetryAfter, NetworkError, TimedOut, Conflict
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# 1. CONFIGURAZIONI GENERALI E LOGGING PROFESSIONALE
logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # non scrivere il token nei log
ROMA_TZ = pytz.timezone('Europe/Rome')

# Secondo bot, privato, per il controllo dei like: gira in questo stesso servizio
# con un token suo (LIKE_BOT_TOKEN). Se il file manca o ha un errore, il bot del
# gruppo parte comunque.
try:
    import controllo_like
except Exception as _e_like:
    controllo_like = None
    logging.error(f"controllo_like non caricato: {_e_like}")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# CONFIGURAZIONI DEL GRUPPO
ID_GRUPPO = -1001993054666
USERNAME_ADMIN = "Brela197"
ID_GRUPPO_ADMIN = -1001990968904

mappa_gioco_flash = {}
orari_boost_flash = []  # orari di inizio dei boost flash lanciati (per il titolo della lista)
finestre_boost_doppio = []  # [(inizio, fine)] dei boost articolo DOPPI flash: lì BG + 2 link = BG su entrambi
ultimo_nome_solo = {}  # {user_id: (nomeVinted, orario)} nome scritto in un messaggio a parte, senza link
registro_vincitori_flash = {}
scheduler_globale = None
stato_chat_aperta = True
indice_promo = 0
# Finestre dinamiche dei flash: (inizio senza promo, fine senza promo).
finestre_no_promo_flash = []

# Orari dei Boost fissi dal lunedì al venerdì.
ORARI_BOOST_FISSI = [8, 12, 13, 14, 15, 18, 19, 21, 22, 23]

# Nessuna promo dall'apertura della chat (HH-01:59) fino alla conclusione
# del flusso Boost: circa 7 minuti di gioco + totali + /win (HH:12).
# Esempio: turno 18:00 => nessuna promo dalle 17:59 alle 18:12.
FINESTRE_NO_PROMO = [
    (ora - 1, 59, ora, 12) for ora in ORARI_BOOST_FISSI
]


# ================= 🎄 VACANZE DI NATALE: SOLO BOOST FLASH =================
# Durante le vacanze scolastiche di Natale (Lazio 2026/27) i boost a orario fisso (08:00, 12:00, 13:00 ... 23:00)
# non partono: chat aperta e niente sondaggi/chiusure/liste a orario. Restano solo i boost FLASH, lanciati a mano come sempre.
# Per cambiare le date basta modificare queste due righe.
VACANZE_DAL = "2026-12-23"
VACANZE_AL = "2027-01-06"

def vacanze_solo_flash(giorno=None):
    giorno = giorno or giorno_italiano()
    return VACANZE_DAL <= giorno <= VACANZE_AL

def dentro_finestra_no_promo(istante=None):
    global finestre_no_promo_flash
    istante = istante or datetime.now(ROMA_TZ)
    # Elimina le finestre flash ormai concluse.
    finestre_no_promo_flash = [
        (inizio, fine) for inizio, fine in finestre_no_promo_flash
        if fine > istante
    ]
    if istante.weekday() <= 4 and not vacanze_solo_flash(istante.strftime('%Y-%m-%d')):
        minuti = istante.hour * 60 + istante.minute
        for h1, m1, h2, m2 in FINESTRE_NO_PROMO:
            if h1 * 60 + m1 <= minuti < h2 * 60 + m2:
                return True
    # Per i flash si usano datetime completi, quindi funzionano anche a
    # cavallo della mezzanotte e per orari personalizzati.
    return any(inizio <= istante < fine for inizio, fine in finestre_no_promo_flash)


MESSAGGI_PROMO = [
    {
        "immagine": "promo_boost.jpg",
        "testo": (
            "🛍 <b>Partecipa e Vinci</b> 👑\ncon i nostri Boost!\n\n"
            "Potresti essere tra i fortunati estratti! 🐇\n\n"
            "🎁 <b>Il premio?</b>\n"
            " Potrai inserire il tuo link articolo VINTED in un Boost Articolo (valido solo entro il giorno di vincita) con un grande vantaggio:\n"
            "non ricambiare i like! ❤️\n\n"
            "➡️Ricorda: i vincitori sono ad estrazione tra i partecipanti, 1 ogni 10 utenti,  e ci sono ogni giorno fino al boost delle 🎁 17:00.\n\n"
            "<b>SVinted BOOSTGRATIS</b>"
        )
    },
    {
        "immagine": "promo_venduto.jpg",
        "testo": (
            "Se anche tu <b><u>hai VENDUTO</u></b> i tuoi articoli Vinted grazie ai nostri giochi <b>BOOST,</b> faccelo sapere scrivendo il comando\n\n"
            "/venduto\n\n"
            "qui sulla chat del gruppo...\n\n"
            "<b>Domani potresti essere sorteggiato</b> 🍀 <b>e vincere</b> 🏆\n"
            "<b><u>1 BOOST GRATIS</u></b>\n"
            "<u>ogni vendita dichiarata,</u>\n\n"
            "e quindi pubblicare il tuo link articolo Vinted, durante un BOOST ARTICOLO della giornata 🎇🛍,\n"
            "e non dover ricambiare i like.\n\n"
            "**Puoi anche pubblicare 2 link (1 GRATIS e uno con cui ricambi i like ai partecipanti).\n\n"
            "Buona fortuna 🎁🎀🍀😃\n\n"
            "❗️❗️❗️ <b><u>CHI NON PARTECIPA AI GIOCHI BOOST DEL GRUPPO INUTILE CHE DICHIARA A NOI LE SUE VENDITE, IL BOT CHE FA L'ESTRAZIONE SCARTA CHI NON È UN REALE PARTECIPANTE AL GRUPPO!</u></b> 👌🏻"
        )
    },
    {
        "immagine": "promo_rito.jpg",
        "testo": (
            "🍀 <b>IL RITO PORTAFORTUNA DI SVinted BOOSTGRATIS</b> 🍀\n\n"
            "Nel gruppo si vende di più… ma solo se si rispetta il rito 😼✨\n\n"
            "1️⃣ <b>Pubblica il tuo link</b> durante il boost\n"
            "2️⃣ <b>Metti ❤️ a tutti i link</b> degli altri partecipanti\n"
            "3️⃣ <b>Non togliere mai un like</b>: i micetti si arrabbiano… e arriva il ban 🚫😾\n"
            "4️⃣ Incrocia le zampette 🐾 che oggi arriveranno un sacco di cuoricini ❤️… e tu prepara il pacchetto! 📦\n"
            "5️⃣ <b>Quando vendi</b>, torna qui e scrivi /venduto 🎉\n\n"
            "🛍 Chi rispetta il rito vende. Chi non lo rispetta… ricarica 🫠\n\n"
            "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
        )
    }
]

# Avviso "vietato togliere i like": NON gira insieme alle promo, esce 6 volte al giorno
# pochi minuti dopo la fine di un boost (quando la chat è sicuramente aperta).
AVVISO_LIKE = {
    "immagine": "promo_ban.jpg",   # foto da caricare su GitHub con questo nome
    "testo": (
        "🚫 <b>VIETATO TOGLIERE I LIKE</b> 🚫\n\n"
        "I ❤️ messi nei preferiti durante i <b>NOSTRI BOOST</b> devono restare.\n\n"
        "❌ Chi li toglie dopo il boost viene <b><u>bannato ed espulso subito dal gruppo</u></b>, senza preavviso.\n\n"
        "👀 Dopo ogni boost controlliamo i preferiti.\n\n"
        "🤝 Il like è uno scambio: rispetta chi lo ha dato a te!\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )
}
# Orari dell'avviso: 3 minuti dopo la fine (HH:12) di questi boost.
# ================= 🎃 HALLOWEEN (temporaneo) =================
# Si accende e si spegne da solo in base alle date: dal 2 novembre il bot torna normale
# senza bisogno di altri deploy.
HALLOWEEN_DAL = "2026-10-19"
HALLOWEEN_AL = "2026-11-01"

PROMO_HALLOWEEN = {
    "immagine": "halloween_promo.jpg",
    "testo": (
        "🎃👻 <b>DOLCETTO O SCHERZETTO?</b> 👻🎃\n\n"
        "Fino al <b>1° novembre</b> su SVinted BOOSTGRATIS si festeggia Halloween! 🦇\n\n"
        "🍬 <b>DOLCETTO</b>: ogni mattina l'utente <b>più attivo del giorno prima</b> "
        "(chi ha partecipato a più boost) vince un <b>BOOST GRATIS</b>!\n\n"
        "👻 <b>SCHERZETTO</b>: se al boost partecipano <b>meno di 10 persone</b>… "
        "niente BG estratto! 😈\n\n"
        "👉 Più boost fai, più possibilità hai di vincere il dolcetto.\n"
        "Portate amici e amiche: più siamo, meno scherzetti! 🎃\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )
}

# Versione animata della promo (video corto che parte da solo): esce nella rotazione al posto del
# secondo messaggio con la foto. Se il file non c'è, ripiega sulla foto e poi sul solo testo.
PROMO_HALLOWEEN_VIDEO = {
    "video": "halloween_promo.mp4",
    "immagine": "halloween_promo.jpg",
    "testo": (
        "🎃 <b>HAPPY HALLOWEEN, TRICK OR TREAT?</b> 🎃\n\n"
        "🍬 Ogni mattina un <b>BOOST GRATIS</b> al più attivo del giorno prima\n"
        "👻 Meno di 10 partecipanti al boost? Niente BG: <b>scherzetto</b>!\n\n"
        "👉 <b>Partecipa ai nostri boost</b> e porta amici e amiche: più siamo, più dolcetti si vincono! 🦇\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )
}

PROMO_NATALE = {
    "immagine": "natale_promo.jpg",
    "testo": (
        "🎄✨ <b>CALENDARIO DELL'AVVENTO</b> ✨🎄\n\n"
        "Dal <b>1° al 24 dicembre</b> su SVinted BOOSTGRATIS si apre una casella al giorno! 🎅\n\n"
        "🎁 <b>Come funziona</b>\n"
        "• Ogni mattina alle <b>7:35</b> estraiamo un <b>BOOST GRATIS</b>\n"
        "• Si estrae a sorte tra <b>chi ha partecipato ai boost del giorno prima</b>\n\n"
        "✍️ Il BG si usa <b>entro la giornata</b> in un qualsiasi <b>BOOST ARTICOLO</b>: scrivi <b>BG</b> accanto al link e non devi ricambiare ❤️\n\n"
        "👉 Partecipa ai boost e vinci con noi... i tanti <b>BOOST GRATIS</b> in palio ogni giorno! ⭐\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )
}

def halloween_attivo(giorno=None):
    giorno = giorno or giorno_italiano()
    return HALLOWEEN_DAL <= giorno <= HALLOWEEN_AL

ORARI_AVVISO_LIKE = [(8, 15), (12, 15), (14, 15), (18, 15), (21, 15), (23, 15)]

def _stato_like():
    """Stato del bot dei like per la pagina /like (503 se è fermo, così UptimeRobot avvisa)."""
    if controllo_like is None:
        return False, "bot dei like non caricato"
    try:
        return controllo_like.stato()
    except Exception as e:
        return False, f"stato non leggibile: {e}"

class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0].rstrip("/") == "/like":
            ok, testo = _stato_like()
            self.send_response(200 if ok else 503)
            self.send_header("Content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(testo.encode("utf-8"))
            return
        self.send_response(200)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<html><body><h1>Bot Cloud Supabase Corazzato v3 Online!</h1></body></html>")
    def do_HEAD(self):
        code = 200
        if self.path.split("?")[0].rstrip("/") == "/like":
            code = 200 if _stato_like()[0] else 503
        self.send_response(code)
        self.send_header("Content-type", "text/html; charset=utf-8")
        self.end_headers()

def run_server():
    port = int(os.environ.get('PORT', 10000))
    try:
        server = HTTPServer(('0.0.0.0', port), SimpleHandler)
        server.serve_forever()
    except Exception as e:
        logging.error(f"Errore nel server web: {e}")

def giorno_italiano(offset_giorni=0):
    return (datetime.now(ROMA_TZ) + timedelta(days=offset_giorni)).strftime("%Y-%m-%d")

# 🎯 FIX: connessione tramite DATABASE_URL (env var impostata su Render), niente credenziali nel codice
def get_db_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL non impostata nelle Environment Variables di Render")
    return psycopg2.connect(database_url, sslmode="require")

def inizializza_db():
    conn = get_db_connection()
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS utenti 
                 (user_id BIGINT PRIMARY KEY, username TEXT, tickets INT DEFAULT 0, attivo INT DEFAULT 0, giorno_vendita TEXT)''')
    # 🎯 Aggiunge la colonna se manca (utile se la tabella esisteva già senza questo campo)
    c.execute('''ALTER TABLE utenti ADD COLUMN IF NOT EXISTS ultimo_link TIMESTAMPTZ''')
    
    # 🎯 Traccia l'orario esatto del PRIMO /venduto della giornata, per verificare l'ordine cronologico
    c.execute('''ALTER TABLE utenti ADD COLUMN IF NOT EXISTS primo_venduto TIMESTAMPTZ''')
    
    # 🎯 Nome di battesimo (first_name) separato dallo username, per liste promozionali come /urna
    c.execute('''ALTER TABLE utenti ADD COLUMN IF NOT EXISTS first_name TEXT''')
    
    # 🎯 Log delle partecipazioni (ogni link pubblicato), per contare quante volte un utente ha davvero partecipato
    c.execute('''CREATE TABLE IF NOT EXISTS link_log 
                 (id SERIAL PRIMARY KEY, user_id BIGINT, timestamp TIMESTAMPTZ DEFAULT NOW())''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_link_log_user_time ON link_log (user_id, timestamp)''')

    # Registro persistente: una sola vincita per persona e giorno.
    c.execute('''CREATE TABLE IF NOT EXISTS vincite_giornaliere
                 (giorno TEXT NOT NULL, user_id BIGINT NOT NULL, username TEXT,
                  tipo TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW(),
                  PRIMARY KEY (giorno, user_id))''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_vincite_giornaliere_user
                 ON vincite_giornaliere (user_id, giorno)''')

    # 🎯 NUOVO: stato di blocco chat persistente, per sopravvivere a riavvii/redeploy.
    # Ogni volta che chiudiamo la chat (turno fisso o flash) salviamo QUI l'orario
    # previsto di riapertura. Il watchdog e lo startup check leggono da qui.
    c.execute('''CREATE TABLE IF NOT EXISTS stato_chat
                 (id INT PRIMARY KEY DEFAULT 1,
                  bloccata BOOLEAN NOT NULL DEFAULT FALSE,
                  riapertura_prevista TIMESTAMPTZ,
                  aggiornato_il TIMESTAMPTZ DEFAULT NOW())''')
    c.execute('''INSERT INTO stato_chat (id, bloccata) VALUES (1, FALSE)
                 ON CONFLICT (id) DO NOTHING''')
    # 🎯 Distingue un blocco manuale (/blocca) da uno programmato: il watchdog e il
    # controllo di avvio NON sbloccano mai un blocco manuale da soli, solo /sblocca può farlo.
    c.execute('''ALTER TABLE stato_chat ADD COLUMN IF NOT EXISTS bloccata_manualmente BOOLEAN NOT NULL DEFAULT FALSE''')
    # Registro link per /ricambio: indipendente da /win e dai riavvii.
    c.execute('''CREATE TABLE IF NOT EXISTS link_ricambio
                 (id SERIAL PRIMARY KEY,
                  user_id BIGINT NOT NULL,
                  username TEXT,
                  is_free BOOLEAN NOT NULL DEFAULT FALSE,
                  is_admin BOOLEAN NOT NULL DEFAULT FALSE,
                  vinted_username TEXT,
                  creato_il TIMESTAMPTZ DEFAULT NOW())''')
    c.execute('''ALTER TABLE link_ricambio ADD COLUMN IF NOT EXISTS link TEXT''')
    c.execute('''ALTER TABLE link_ricambio ADD COLUMN IF NOT EXISTS testo TEXT''')
    c.execute('''ALTER TABLE link_ricambio ADD COLUMN IF NOT EXISTS message_id BIGINT''')
    c.execute('''ALTER TABLE link_ricambio ADD COLUMN IF NOT EXISTS cancellato_il TIMESTAMPTZ''')
    # Rubrica (unica): utente Telegram -> nomi Vinted. Si riempie da sola e con /vinted.
    # Più account Vinted per la stessa persona Telegram: una riga per ogni coppia (utente, nome Vinted).
    c.execute('''CREATE TABLE IF NOT EXISTS rubrica_account
                 (user_id BIGINT NOT NULL,
                  vinted_username TEXT NOT NULL,
                  username TEXT,
                  manuale BOOLEAN NOT NULL DEFAULT FALSE,
                  aggiornato_il TIMESTAMPTZ DEFAULT NOW(),
                  PRIMARY KEY (user_id, vinted_username))''')
    # Stesso nome scritto con maiuscole diverse (es. "Pippo" e "pippo") = un solo account:
    # prima tolgo gli eventuali doppioni già presenti (tengo quello manuale o il più recente),
    # poi rendo unica la coppia (utente, nome in minuscolo).
    c.execute('''DELETE FROM rubrica_account WHERE ctid IN (
                     SELECT ctid FROM (
                         SELECT ctid, ROW_NUMBER() OVER (
                             PARTITION BY user_id, LOWER(vinted_username)
                             ORDER BY manuale DESC, aggiornato_il DESC NULLS LAST) AS rn
                         FROM rubrica_account) t
                     WHERE rn > 1)''')
    c.execute('''CREATE UNIQUE INDEX IF NOT EXISTS ux_rubrica_account_nome_ci
                 ON rubrica_account (user_id, LOWER(vinted_username))''')
    c.execute('''CREATE INDEX IF NOT EXISTS idx_link_ricambio_creato ON link_ricambio (creato_il)''')
    
    conn.commit()
    c.close()
    conn.close()
    logging.info("Connessione a Supabase stabilita e database pronto!")


def vincitori_del_giorno(conn, giorno):
    c = conn.cursor()
    c.execute("SELECT user_id FROM vincite_giornaliere WHERE giorno = %s", (giorno,))
    ids = {row[0] for row in c.fetchall()}
    c.close()
    return ids


def vincitori_flash_recenti(conn, giorni=7):
    """user_id di chi ha vinto un /win (flash) negli ultimi N giorni. In caso di errore: insieme vuoto."""
    try:
        c = conn.cursor()
        c.execute("SELECT DISTINCT user_id FROM vincite_giornaliere "
                  "WHERE tipo = 'flash' AND created_at >= NOW() - (%s * INTERVAL '1 day')", (giorni,))
        ids = {row[0] for row in c.fetchall()}
        c.close()
        return ids
    except Exception as e:
        logging.warning(f"Vincite flash recenti non lette (estrazione senza priorità): {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        return set()


def ordina_candidati_win(validi, recenti):
    """Ordine di estrazione: prima, in ordine casuale, chi NON ha vinto un /win di recente;
    poi, sempre in ordine casuale, gli altri (servono solo se i primi non bastano)."""
    nuovi = [v for v in validi if v[0] not in recenti]
    altri = [v for v in validi if v[0] in recenti]
    random.shuffle(nuovi)
    random.shuffle(altri)
    return nuovi + altri


def registra_vincita_giornaliera(conn, user_id, username, tipo, giorno=None):
    giorno = giorno or giorno_italiano()
    c = conn.cursor()
    c.execute("""
        INSERT INTO vincite_giornaliere (giorno, user_id, username, tipo)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (giorno, user_id) DO NOTHING
        RETURNING user_id
    """, (giorno, user_id, username, tipo))
    ok = c.fetchone() is not None
    conn.commit()
    c.close()
    return ok


# 🎯 NUOVO: salva su DB lo stato di blocco/sblocco della chat, con l'orario
# previsto di riapertura (se lo conosciamo). Serve da fonte di verità
# persistente, indipendente dal processo in memoria.
def salva_stato_chat_db(bloccata, riapertura_prevista=None, manuale=False):
    try:
        conn = get_db_connection()
        try:
            c = conn.cursor()
            c.execute("""
                UPDATE stato_chat
                SET bloccata = %s, riapertura_prevista = %s, bloccata_manualmente = %s, aggiornato_il = NOW()
                WHERE id = 1
            """, (bloccata, riapertura_prevista, manuale))
            conn.commit()
            c.close()
        finally:
            conn.close()
    except Exception as e:
        logging.exception(f"Errore salvataggio stato_chat su DB: {e}")


def leggi_stato_chat_db():
    try:
        conn = get_db_connection()
        try:
            c = conn.cursor(cursor_factory=DictCursor)
            c.execute("SELECT bloccata, riapertura_prevista, bloccata_manualmente FROM stato_chat WHERE id = 1")
            row = c.fetchone()
            c.close()
            return (row['bloccata'], row['riapertura_prevista'], row['bloccata_manualmente']) if row else (False, None, False)
        finally:
            conn.close()
    except Exception as e:
        logging.exception(f"Errore lettura stato_chat da DB: {e}")
        return (False, None, False)


# 🎯 NUOVO: wrapper con retry per set_chat_permissions, così un errore
# temporaneo di Telegram (rate limit/timeout) non lascia la chat bloccata
# in silenzio.
async def imposta_permessi_con_retry(bot, chat_id, permissions, tentativi=3, attesa=2):
    ultimo_errore = None
    for tentativo in range(1, tentativi + 1):
        try:
            await bot.set_chat_permissions(chat_id=chat_id, permissions=permissions)
            return True
        except Exception as e:
            ultimo_errore = e
            logging.warning(f"Tentativo {tentativo}/{tentativi} set_chat_permissions fallito: {e}")
            if tentativo < tentativi:
                await asyncio.sleep(attesa)
    logging.error(f"set_chat_permissions fallito dopo {tentativi} tentativi: {ultimo_errore}")
    try:
        await bot.send_message(
            chat_id=ID_GRUPPO_ADMIN,
            text=f"🚨 ERRORE: impossibile aggiornare i permessi della chat dopo {tentativi} tentativi.\nDettaglio: {ultimo_errore}"
        )
    except Exception:
        pass
    return False


PERMESSI_APERTI = ChatPermissions(
    can_send_messages=True, can_send_videos=True, can_send_voice_notes=True, can_send_other_messages=True,
    can_send_photos=False, can_send_audios=False, can_send_documents=False, can_send_video_notes=False,
    can_send_polls=False, can_add_web_page_previews=False
)
PERMESSI_CHIUSI = ChatPermissions(can_send_messages=False)


# 🎯 NUOVO: fissa un messaggio nel gruppo rimuovendo prima tutti i pin precedenti,
# così resta sempre visibile solo l'ultimo (sondaggio o promo più recente).
async def fissa_messaggio_esclusivo(bot, chat_id, message_id, disable_notification=True):
    # Nel gruppo admin i pin (es. "@utente BG") non vanno MAI rimossi: servono per controllare i vincitori.
    if chat_id != ID_GRUPPO_ADMIN:
        try:
            await bot.unpin_all_chat_messages(chat_id=chat_id)
        except Exception as e:
            logging.info(f"Impossibile rimuovere i pin precedenti in {chat_id}: {e}")
    await bot.pin_chat_message(chat_id=chat_id, message_id=message_id, disable_notification=disable_notification)


async def verifica_se_admin(bot, user_id, username=""):
    if username and username.lower().replace("@","") == USERNAME_ADMIN.lower(): return True
    try:
        membro = await bot.get_chat_member(chat_id=ID_GRUPPO, user_id=user_id)
        return membro.status in ['administrator', 'creator']  # 🎯 FIX: era "membrio" (typo -> NameError)
    except Exception as e:
        logging.error(f"Errore verifica admin per utente {user_id}: {e}")
        return False

# Esclusioni manuali dall'estrazione BG vendite (comando /escludi, solo gruppo admin).
# Valgono per la PROSSIMA estrazione e poi si azzerano da sole. Salvate nel DB (sopravvivono ai riavvii).
ESCLUSIONE_SCADE_ORE = 30   # un'esclusione vale solo per la prossima estrazione: se non viene usata, scade da sola

def _escluse_grezze(conn):
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
    c.execute("SELECT valore FROM impostazioni_bot WHERE chiave = 'escluse_vendite'")
    r = c.fetchone()
    conn.commit()
    c.close()
    out = {}
    adesso = datetime.now(pytz.utc).timestamp()
    for x in (r[0].split(",") if r and r[0] else []):
        nome, _, ts = x.partition("|")
        try:
            ts = float(ts)
        except ValueError:
            ts = 0.0          # vecchio formato senza data: scaduto
        if nome and adesso - ts < ESCLUSIONE_SCADE_ORE * 3600:
            out[nome] = ts
    return out

def leggi_escluse_vendite(conn=None):
    chiuso = conn is None
    try:
        if chiuso:
            conn = get_db_connection()
        return list(_escluse_grezze(conn).keys())
    except Exception as e:
        logging.warning(f"Esclusioni estrazione non lette: {e}")
        return []
    finally:
        if chiuso and conn is not None:
            conn.close()

def salva_escluse_vendite(lista, conn=None):
    chiuso = conn is None
    try:
        if chiuso:
            conn = get_db_connection()
        vecchie = _escluse_grezze(conn)
        ora = datetime.now(pytz.utc).timestamp()
        valore = ",".join(f"{n}|{vecchie.get(n, ora)}" for n in lista)
        c = conn.cursor()
        c.execute("""INSERT INTO impostazioni_bot (chiave, valore) VALUES ('escluse_vendite', %s)
                     ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore""", (valore,))
        conn.commit()
        c.close()
        return True
    except Exception as e:
        logging.warning(f"Esclusioni estrazione non salvate: {e}")
        return False
    finally:
        if chiuso and conn is not None:
            conn.close()

# LOTTERIA AUTOMATICA DELLE 07:30
async def task_lotteria_mattutina(app):
    conn = None
    try:
        ieri = giorno_italiano(-1)
        conn = get_db_connection()
        c = conn.cursor(cursor_factory=DictCursor)
        
        c.execute("SELECT user_id, username, tickets, primo_venduto FROM utenti WHERE tickets > 0 AND giorno_vendita = %s", (ieri,))
        partecipanti = c.fetchall()
        logging.info(f"Estrazione: data={ieri}, righe trovate={len(partecipanti)}")
        
        urna = []
        mappa_biglietti = {}
        candidati_ammessi = []
        vincitori_oggi_set = vincitori_del_giorno(conn, giorno_italiano())
        escluse_manuali = set(leggi_escluse_vendite(conn))
        if escluse_manuali:
            salva_escluse_vendite([], conn)   # usate una volta sola: già azzerate, valgono per questa estrazione
        
        # 🎯 Esclusione settimanale: chi ha già vinto un BG "vendite" negli ultimi 7 giorni non può rivincerlo
        c.execute("SELECT DISTINCT user_id FROM vincite_giornaliere WHERE tipo = 'vendite' AND created_at >= NOW() - INTERVAL '7 days'")
        vincitori_vendite_settimana = {row['user_id'] for row in c.fetchall()}
        
        for row in partecipanti:
            uid = row['user_id']
            username = row['username']
            tickets = row['tickets']
            primo_venduto = row['primo_venduto']

            # Esclusione persistente: vale per qualsiasi vincita dello stesso giorno.
            if uid in vincitori_oggi_set:
                logging.info(f"Estrazione: escluso {username} - ha già vinto oggi")
                continue
            
            # 🎯 Esclusione settimanale: già vincitore di un BG vendite negli ultimi 7 giorni
            if uid in vincitori_vendite_settimana:
                logging.info(f"Estrazione: escluso {username} - ha già vinto un BG vendite negli ultimi 7 giorni")
                continue

            # 🎯 Esclusione manuale decisa dagli admin con /escludi
            if (username or "").lower().lstrip("@") in escluse_manuali:
                logging.info(f"Estrazione: escluso {username} - escluso a mano dagli admin")
                continue
            
            # 🎯 Serve almeno 1 link pubblicato PRIMA del primo /venduto della giornata (entro le 48h precedenti);
            #    i /venduto (tickets) devono essere <= al numero di link pubblicati, altrimenti esclusione totale
            conteggio_link = 0
            if primo_venduto:
                limite_finestra = primo_venduto - timedelta(hours=48)
                c.execute(
                    "SELECT COUNT(*) AS tot FROM link_log WHERE user_id = %s AND timestamp < %s AND timestamp >= %s",
                    (uid, primo_venduto, limite_finestra)
                )
                conteggio_link = c.fetchone()['tot']
            
            if conteggio_link < 1 or tickets > conteggio_link:
                logging.info(f"Estrazione: escluso {username} (user_id={uid}) - {tickets} venduto ma solo {conteggio_link} link pubblicati prima")
                continue
            
            is_admin = await verifica_se_admin(app.bot, uid, username)
            if not is_admin:
                urna.extend([username] * tickets)
                mappa_biglietti[username] = tickets
                candidati_ammessi.append((uid, username, tickets))
                
        logging.info(f"Estrazione: biglietti nell'urna={len(urna)}")
                
        if candidati_ammessi:
            # Prima si estrae ponderando i ticket, poi si registra con una
            # chiave unica DB: nessun doppione anche con due processi attivi.
            random.shuffle(candidati_ammessi)
            urna_uid = []
            for uid, username, tickets in candidati_ammessi:
                urna_uid.extend([(uid, username, tickets)] * tickets)
            vincitore_id, vincitore, num_bg = random.choice(urna_uid)
            if not registra_vincita_giornaliera(conn, vincitore_id, vincitore, 'vendite'):
                logging.warning(f"Vincitore già registrato oggi: {vincitore}")
                return
            t = (
                f"😍 <b>DAJEEEEE</b>\n<b>Giornata fortunata!!!</b>🎉🎉🎉\n\n"
                f"⬆️ <b>HAI VINTO TU!</b> 🥳\n👉 <b>@{vincitore}</b> 👈\n\n"
                f"<b>1 boost gratis</b> 🎁 <i>ogni vendita effettuata e dichiarata sul nostro gruppo,</i>\n\n"
                f"<i>a sorteggio\ndella lista vendite</i> 🛍 <i>di ieri.</i>\n\n"
                f"<b>PER POTERLO USARE</b>\n<u>Inviaci lo screen della tua vendita</u> 📦\n\n"
                f"🔄 Puoi usarlo esclusivamente entro oggi ↩️\n<b><u>SOLO NEI BOOST ARTICOLO</u></b>❤️\n\n"
                f"Complimenti 🤗\n\n"
                f"<b>SVinted BOOSTGRATIS</b>🎁💰💵"
            )
            # in periodo natalizio (calendario dell'Avvento) usa l'immagine di Natale, se c'è su GitHub
            img_bg_vendite = "natale_bg_vendite.jpg" if (tema_natale() and os.path.exists("natale_bg_vendite.jpg")) else "IMG_20260903_141526_707.jpg"
            if os.path.exists(img_bg_vendite):
                with open(img_bg_vendite, "rb") as f:
                    await app.bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=t, parse_mode="HTML")
            else:
                await app.bot.send_message(chat_id=ID_GRUPPO, text=t, parse_mode="HTML")
            
            msg_adm = await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"⚠️ @{vincitore} BG vendite screen da inviare ({num_bg})")
            await app.bot.pin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=msg_adm.message_id, disable_notification=True)
            registra_pin_bg(msg_adm.message_id, 'vendite')
            
            await asyncio.sleep(0.1)
            try:
                id_messaggio_servizio = msg_adm.message_id + 1
                await app.bot.delete_message(chat_id=ID_GRUPPO_ADMIN, message_id=id_messaggio_servizio)
            except Exception as e_del:
                logging.info(f"Impossibile eliminare notifica di servizio (tentativo ignorato): {e_del}")
        else:
            await app.bot.send_message(chat_id=ID_GRUPPO, text="⚠️ <b>ESTRAZIONE ANNULLATA</b>\nNessun partecipante nell'urna di ieri.", parse_mode="HTML")
            
        c.execute("DELETE FROM utenti WHERE giorno_vendita = %s", (ieri,))
        conn.commit()
        c.close()
    except Exception as e:
        logging.exception(f"Errore critical su Supabase: {e}")
    finally:
        if conn is not None:
            conn.close()

# ================= 📣 MESSAGGI DEL BOOST: SVEGLIA / START / STOP =================
# Se acceso (/gh on) li manda il bot al posto di GroupHelp: sveglia 6 minuti prima dell'orario del boost
# (es. boost ore 8 → 7:54), START 1 minuto prima (7:59), STOP 6 minuti dopo (8:06).
# Le foto sono file nella stessa cartella del bot: boost_start.jpg, boost_sveglia.jpg, boost_stop.jpg.
# Nel periodo natalizio (date sotto) usa le versioni boost_start_natale.jpg ecc. se esistono, altrimenti quelle normali.
# SPENTO di default: finché non scrivi /gh on nel gruppo admin continua a mandarli GroupHelp.
BOOST_NATALE_DAL = "2026-11-23"   # inizio del TEMA natalizio (foto, promo); le estrazioni del calendario restano 1-24 dicembre (AVVENTO_DAL/AL)
BOOST_NATALE_AL = "2027-01-06"
BOOST_PIN_SVEGLIA = True      # la sveglia viene fissata
BOOST_PIN_START = True        # anche lo START viene fissato; lo STOP no
_msg_boost_attivi = False

TESTI_SVEGLIA = {
    "articolo": "⏰ - 5 minuti al BOOST ARTICOLO ❤️ ⏰\n\n✨ Pubblicare 1 solo link.\n✨ Aggiungere nome Vinted.\n✨ Mettere like su Vinted a tutti i partecipanti entro 5 minuti.",
    "doppio": "⏰⏰- 5 minuti al BOOST ARTICOLO DOPPIO 💖💖\n\n✨ Pubblicare 2 link, POSSIBILMENTE NELLO STESSO MESSAGGIO\n✨ Aggiungere nome Vinted.\n✨ Mettere like su Vinted a tutti e 2 i link dei partecipanti entro 5 minuti.",
    "a4": "⏰ - 5 minuti al BOOST ARMADIO🚪 X4 ❤️\n\n✨ Pubblicare il proprio link Armadio Vinted\n✨ Mettere like ❤️ a 4 articoli a scelta nell'armadio di tutti i partecipanti entro 5 minuti.",
    "a6": "⏰ - 5 minuti al BOOST ARMADIO🚪 X6 ❤️\n\n✨ Pubblicare il proprio link Armadio Vinted\n✨ Mettere like ❤️ a 6 articoli a scelta nell'armadio di tutti i partecipanti entro 5 minuti.",
    "a10": "⏰ - 5 minuti al BOOST ARMADIO🚪 X10 ❤️\n\n✨ Pubblicare il proprio link Armadio Vinted\n✨ Mettere like ❤️ a 10 articoli a scelta nell'armadio di tutti i partecipanti entro 5 minuti.",
    "info": "⏰ - 5 minuti al boost ARTICOLO ❤️ + MESSAGGIO 💌\n\n✨ Pubblicare 1 link articolo (aggiungere nome Vinted)\n\n✨ Mettere ❤️ e mandare un messaggio su \"CHIEDI INFORMAZIONI\" a tutti i partecipanti al boost, facendo una richiesta reale o un'offerta.\n\n⚠️ (NO emoticon, no parole singole senza senso ai fini del boost, solo RICHIESTE REALI)\n\n✨ Terminare il gioco entro 5 minuti.\n\nN.B. Se ricevi messaggi non conformi contatta un admin in privato, fornendo prova.\nIl mittente sarà ammonito.",
}

TESTO_STOP = (
    "✨ <b><i>Terminare il gioco entro 5 minuti</i></b>\n\n"
    "✨ <i>Eventuali <b>segnalazioni</b> per <b>NO LIKE o LIKE IN RITARDO</b> "
    "(<u>Solo su articolo appena caricato e mai boostato</u>), "
    "andranno fatte all'admin che ha gestito il boost, <b>tra 15 minuti.</b></i>\n\n"
    "<code>I LIKE VANNO LASCIATI FINO A CHE L'ARTICOLO NON RISULTA VENDUTO, PENA IL BAN DAL GRUPPO! 👮</code>"
)


# STOP del boost INFO: come quello normale ma con "NO LIKE / NO INFO o IN RITARDO". Parte da /blocca durante un boost info.
TESTO_STOP_INFO = TESTO_STOP.replace("<b>NO LIKE o LIKE IN RITARDO</b>", "<b>NO LIKE / NO INFO o IN RITARDO</b>")
assert TESTO_STOP_INFO != TESTO_STOP


# ================= 📅 MESSAGGI GIORNALIERI DI GROUPHELP: INVITO (6:30) E REGOLE (7:10) =================
# L'INVITO esce anche a rotazione tra le promo (2-3 volte al giorno, vedi invia_messaggio_promo).
# /regole: lo possono usare tutti nel gruppo (admin: in chat; utenti: in privato), vedi comando_regole.
# Spenti di default. Si accendono con /gh giornalieri on (e GroupHelp va spento per questi due messaggi).
# Foto: boost_invito.jpg, boost_regole.jpg (+ _natale.jpg nel periodo natalizio). Se il testo supera i 1024 caratteri
# (limite di Telegram per la didascalia di una foto) esce prima la foto e subito dopo il testo.
_msg_giorn_attivi = False

TESTO_INVITO = (
    "🔈<i>Fai crescere con noi la community di</i>\n"
    "<b><i>SVinted BOOSTGRATIS !</i></b>🚀\n\n"
    "<i>Aiutaci a far conoscere il nostro gruppo e noi ti premiamo.</i> 💐😘👍\n\n"
    "➖Per ogni 5 amici che inviti e che entrano a far parte della nostra community, sblocchi un regalo speciale:\n"
    "🎁 <b>7 giorni di Boost Gratis</b>\n"
    " (1 al giorno per un'intera settimana!)\n\n"
    "Condividi la tua passione con i tuoi amici e inizia a vincere.\n\n\n"
    "⬇️ <b>USA QUESTO LINK PER INVITARLI</b> ⬇️\n\n\n"
    "https://t.me/SVinted_boostgratis"
)

# Il testo deve restare sotto i 1024 caratteri (limite di Telegram per la didascalia di una foto): così foto e regole
# escono in UN solo messaggio. Se lo allunghi, il bot manda prima la foto e poi il testo in un secondo messaggio.
TESTO_REGOLE = (
    "⚠️ <u>REGOLE</u> ⚠️\n\n"
    "🚀 <b>ARTICOLO ❤️</b>\nPubblichi 1 link articolo e ricambi il like.\n\n"
    "🚀 <b>DOPPIO ARTICOLO ❤️❤️</b>\nPubblichi 2 link articolo e ricambi i like a entrambi.\n\n"
    "🚀 <b>SET 👠👗👖👚</b>\nPubblichi il link armadio e ricambi con un set di 4 articoli, "
    "confermato con un messaggio o un'offerta (senza acquisto).\n\n"
    "🚀 <b>ARMADIO 🚪</b>\nPubblichi il link armadio e ricambi con 10, 6 o 4 like, come da sondaggio.\n\n"
    "🚀 <b>ARTICOLO ❤️ + MESSAGGIO 📩</b>\nPubblichi 1 link articolo e ricambi con like e 1 messaggio 📩 su CHIEDI INFORMAZIONI.\n\n"
    "🚀 <b>START &amp; STOP ⛔</b>\n5-6 START e STOP di 1-2 minuti. A ogni START pubblichi 1 link articolo. "
    "Partecipi a uno, due o tutti i giri, ma in quelli a cui partecipi devi ricambiare i like.\n\n"
    "♦️ <b>AMMONIZIONI</b> ♦️\nMancato like o in ritardo · Link fuori boost · Più link del consentito · "
    "Like tolti (vanno lasciati fino alla vendita)\n\n"
    "📣 <b>SEGNALAZIONI</b> all'admin: solo su articolo appena caricato e mai boostato (Vinted notifica solo il 1° like).\n"
    "Con 3 🟥 = mute di 15 giorni\n"
    "🚫 <b>BAN</b> per spam di messaggi/link e mute ripetuti"
)


def _carica_msg_giorn():
    global _msg_giorn_attivi
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("SELECT valore FROM impostazioni_bot WHERE chiave = 'msg_giornalieri'")
        r = c.fetchone()
        conn.commit()
        c.close()
        _msg_giorn_attivi = bool(r and r[0] == "on")
    except Exception as e:
        logging.warning(f"Impostazione messaggi giornalieri non letta (restano spenti): {e}")
    finally:
        if conn is not None:
            conn.close()


def _salva_msg_giorn(attivi):
    global _msg_giorn_attivi
    _msg_giorn_attivi = attivi
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("""INSERT INTO impostazioni_bot (chiave, valore) VALUES ('msg_giornalieri', %s)
                     ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore""", ("on" if attivi else "off",))
        conn.commit()
        c.close()
    except Exception as e:
        logging.warning(f"Impostazione messaggi giornalieri non salvata su DB: {e}")
    finally:
        if conn is not None:
            conn.close()


async def invia_msg_giornaliero(bot, chat_id, nome):
    """nome: 'invito' (6:30, fissato in cima come faceva GroupHelp) o 'regole' (7:10, non fissato). Foto + testo; mai bloccante."""
    try:
        testo = TESTO_INVITO if nome == "invito" else TESTO_REGOLE
        img = immagine_boost(nome)
        vuota = LinkPreviewOptions(is_disabled=True)
        msg = None
        if os.path.exists(img):
            testo_nudo = html_lib.unescape(re.sub(r"<[^>]+>", "", testo))
            with open(img, "rb") as f:
                # limite della didascalia: 1024 caratteri (contati come unità UTF-16, le emoji ne valgono 2)
                if len(testo_nudo.encode("utf-16-le")) // 2 <= 1024:
                    msg = await bot.send_photo(chat_id=chat_id, photo=f, caption=testo, parse_mode="HTML")
                else:
                    msg = await bot.send_photo(chat_id=chat_id, photo=f)
                    msg = await bot.send_message(chat_id=chat_id, text=testo, parse_mode="HTML", link_preview_options=vuota)
        else:
            logging.warning(f"Messaggio giornaliero '{nome}': manca il file {img}, mando solo il testo")
            msg = await bot.send_message(chat_id=chat_id, text=testo, parse_mode="HTML", link_preview_options=vuota)
        # L'INVITO resta fissato in cima al gruppo (solo nel gruppo vero, mai nelle anteprime del gruppo admin)
        if nome == "invito" and msg is not None and chat_id != ID_GRUPPO_ADMIN:
            try:
                await fissa_messaggio_esclusivo(bot, chat_id, msg.message_id, disable_notification=True)
                await asyncio.sleep(0.1)
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=msg.message_id + 1)   # toglie l'avviso "messaggio fissato"
                except Exception:
                    pass
            except Exception as e_pin:
                logging.warning(f"INVITO inviato ma non fissato: {e_pin}")
        return True
    except Exception as e:
        if type(e).__name__ == "Forbidden":   # es. utente che non ha mai avviato il bot in privato
            logging.warning(f"Messaggio giornaliero '{nome}' non consegnato a {chat_id}: {e}")
        else:
            logging.exception(f"Errore invio messaggio giornaliero '{nome}': {e}")
        return False


async def task_msg_giornaliero(app, nome):
    if not _msg_giorn_attivi:
        return
    await invia_msg_giornaliero(app.bot, os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO, nome)


# /regole, lo possono scrivere tutti nel gruppo:
#  • In ogni caso il comando scritto nel gruppo viene cancellato subito (come faceva GroupHelp).
#  • ADMIN → le regole escono nel gruppo, visibili a tutti.
#  • UTENTI → le regole arrivano in MESSAGGIO PRIVATO a chi scrive il comando.
#    Il bot può scrivere in privato solo a chi ha avviato il bot almeno una volta: agli altri manda nel gruppo un avviso
#    con il link per avviarlo (si cancella da solo dopo 30 secondi); toccando il link e premendo Start ricevono le regole.
#  • Anche scrivendo /regole (o /start) direttamente al bot in privato ricevono le regole.
# Nel gruppo funziona solo con i messaggi giornalieri accesi (/gh giornalieri on), così non risponde due volte insieme
# a GroupHelp. Nel gruppo admin funziona sempre, per provarlo.
REGOLE_ATTESA_UTENTE_SEC = 60      # stesso utente: al massimo una volta al minuto
_ultimo_regole_utente = {}
_task_in_background = set()


async def _cancella_dopo(bot, chat_id, message_id, secondi):
    await asyncio.sleep(secondi)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def comando_regole(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    if not chat or not msg:
        return
    if chat.type == "private" or chat.id == ID_GRUPPO_ADMIN:
        await invia_msg_giornaliero(context.bot, chat.id, "regole")
        return
    gruppo = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    if str(chat.id) != str(gruppo) or not _msg_giorn_attivi:
        return
    utente = update.effective_user
    # Il comando sparisce SEMPRE dal gruppo (admin e utenti), come faceva GroupHelp: nessun comando resta visibile.
    try:
        await msg.delete()
    except Exception as e_del:
        logging.info(f"Comando /regole non cancellato (forse già tolto da GroupHelp): {e_del}")
    anonimo = bool(msg.sender_chat and msg.sender_chat.id == chat.id)   # admin che scrive come "gruppo"
    admin = anonimo or (utente is not None and await verifica_se_admin(context.bot, utente.id, utente.username or ""))
    if admin:
        await invia_msg_giornaliero(context.bot, chat.id, "regole")
        return
    if utente is None:
        return
    # Utente normale: le regole arrivano in privato
    adesso = datetime.now(ROMA_TZ)
    ultimo = _ultimo_regole_utente.get(utente.id)
    if ultimo is not None and (adesso - ultimo).total_seconds() < REGOLE_ATTESA_UTENTE_SEC:
        return
    _ultimo_regole_utente[utente.id] = adesso
    if len(_ultimo_regole_utente) > 2000:   # non cresce all'infinito
        _ultimo_regole_utente.clear()
    if await invia_msg_giornaliero(context.bot, utente.id, "regole"):
        return
    # Non ha mai avviato il bot: avviso temporaneo nel gruppo (sempre, anche durante i boost:
    # sparisce da solo dopo 30 secondi, e senza avviso l'utente non capirebbe perché non arriva nulla)
    try:
        nome_bot = context.bot.username or "SVinted_BoT"
        testo_nota = (f"📜 {utente.mention_html()}, le regole te le mando in <b>privato</b>!\n\n"
                      f"Premi il bottone qui sotto e poi <b>Start</b> 👇\n"
                      f"<i>(basta farlo una volta sola)</i>")
        bottone = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Avvia il bot e ricevi le regole",
                                                              url=f"https://t.me/{nome_bot}?start=regole")]])
        img_nota = "boost_avvia_bot.jpg"   # foto dedicata "AVVIA BOT" (da caricare su GitHub)
        nota = None
        if os.path.exists(img_nota):
            try:
                with open(img_nota, "rb") as f:
                    nota = await context.bot.send_photo(
                        chat_id=chat.id, photo=f, caption=testo_nota, parse_mode="HTML",
                        disable_notification=True, reply_markup=bottone)
            except Exception as e_foto:
                logging.warning(f"Avviso /regole con foto non inviato, riprovo senza: {e_foto}")
        if nota is None:
            nota = await context.bot.send_message(
                chat_id=chat.id, parse_mode="HTML", disable_notification=True,
                text=testo_nota, reply_markup=bottone,
                link_preview_options=LinkPreviewOptions(is_disabled=True))
        t = asyncio.create_task(_cancella_dopo(context.bot, chat.id, nota.message_id, 30))
        _task_in_background.add(t)
        t.add_done_callback(_task_in_background.discard)
    except Exception as e_nota:
        logging.warning(f"Avviso /regole non inviato: {e_nota}")


# /start in privato: dal link "avvia il bot" del comando /regole (t.me/<bot>?start=regole) manda le regole; altrimenti un saluto.
async def comando_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    msg = update.effective_message
    if not chat or not msg or chat.type != "private":
        return
    if context.args and context.args[0].lower() == "regole":
        await invia_msg_giornaliero(context.bot, chat.id, "regole")
        return
    await msg.reply_text("Ciao! 👋 Sono il bot di SVinted BOOSTGRATIS.\nScrivi /regole per ricevere le regole del gruppo.")


# ================= 🌒 MODALITÀ NOTTE: gruppo chiuso dall'1:00 alle 7:00 (come faceva GroupHelp) =================
# Spenta di default: si accende con /notte on (e la modalità notte di GroupHelp va spenta).
# Chiude con gli stessi permessi del resto del bot (PERMESSI_CHIUSI) e riapre con PERMESSI_APERTI.
# Lo stato "chiusa per la notte" è salvato su DB: se il bot si riavvia di notte non riapre da solo prima delle 7
# (il watchdog riapre solo se l'orario previsto è passato). Gli admin e il bot scrivono comunque.
NOTTE_DALLE = 1
NOTTE_ALLE = 7
_notte_attiva = False

TESTO_NOTTE_INIZIO = (
    "🌒 <b>INIZIO MODALITÀ NOTTE</b>\n\n"
    "❌ Da questo momento fino alle ore 7 per tutti gli utenti <b>NON</b> sarà possibile inviare messaggi nel gruppo."
)
TESTO_NOTTE_FINE = (
    "☀️ <b>FINE MODALITÀ NOTTE</b>\n\n"
    "✅ Da questo momento è di nuovo possibile inviare messaggi nel gruppo. Buongiorno! ☕"
)


def _imp_leggi(chiave, default=None):
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("SELECT valore FROM impostazioni_bot WHERE chiave = %s", (chiave,))
        r = c.fetchone()
        conn.commit()
        c.close()
        return r[0] if r else default
    except Exception as e:
        logging.warning(f"Impostazione '{chiave}' non letta: {e}")
        return default
    finally:
        if conn is not None:
            conn.close()


def _imp_salva(chiave, valore):
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("""INSERT INTO impostazioni_bot (chiave, valore) VALUES (%s, %s)
                     ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore""", (chiave, valore))
        conn.commit()
        c.close()
        return True
    except Exception as e:
        logging.warning(f"Impostazione '{chiave}' non salvata su DB: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def _carica_notte():
    global _notte_attiva
    _notte_attiva = (_imp_leggi("modalita_notte") == "on")


def _salva_notte(attiva):
    global _notte_attiva
    _notte_attiva = attiva
    _imp_salva("modalita_notte", "on" if attiva else "off")


async def task_notte_inizio(app):
    """1:00: chiude il gruppo e avvisa. Non fa nulla se spenta o se la chat è già bloccata (flash o /blocca)."""
    if not _notte_attiva:
        return
    global stato_chat_aperta
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    bloccata, _, _ = leggi_stato_chat_db()
    if bloccata:
        logging.info("Modalità notte non attivata: la chat risulta già bloccata")
        try:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN,
                                       text="🌒 Modalità notte NON attivata: la chat risultava già bloccata (flash o /blocca).")
        except Exception:
            pass
        return
    adesso = datetime.now(ROMA_TZ)
    riapertura = adesso.replace(hour=NOTTE_ALLE, minute=0, second=0, microsecond=0)
    if riapertura <= adesso:
        riapertura += timedelta(days=1)
    ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_CHIUSI)
    if not ok:
        return   # imposta_permessi_con_retry ha già avvisato il gruppo admin
    stato_chat_aperta = False
    salva_stato_chat_db(True, riapertura)
    _imp_salva("notte_in_corso", "on")
    try:
        await app.bot.send_message(chat_id=chat_id, text=TESTO_NOTTE_INIZIO, parse_mode="HTML", disable_notification=True)
    except Exception as e:
        logging.warning(f"Messaggio di inizio notte non inviato: {e}")


async def task_notte_fine(app):
    """7:00: riapre il gruppo, ma solo se l'aveva chiuso la modalità notte e nessun admin l'ha bloccato a mano nel frattempo."""
    if _imp_leggi("notte_in_corso") != "on":
        return
    global stato_chat_aperta
    _imp_salva("notte_in_corso", "off")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    bloccata, _, manuale = leggi_stato_chat_db()
    if bloccata and manuale:
        logging.info("Fine notte: blocco manuale (/blocca) in corso, non riapro")
        return
    ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_APERTI)
    if not ok:
        return
    stato_chat_aperta = True
    salva_stato_chat_db(False, None)
    try:
        await app.bot.send_message(chat_id=chat_id, text=TESTO_NOTTE_FINE, parse_mode="HTML", disable_notification=True)
    except Exception as e:
        logging.warning(f"Messaggio di fine notte non inviato: {e}")


async def comando_notte(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/notte · /notte on · /notte off · /notte prova  (solo gruppo admin)"""
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    msg = update.effective_message
    arg = (context.args[0].lower() if context.args else "")
    if arg == "prova":
        await context.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=TESTO_NOTTE_INIZIO, parse_mode="HTML")
        await context.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=TESTO_NOTTE_FINE, parse_mode="HTML")
        return
    if arg in ("on", "si", "sì"):
        _salva_notte(True)
    elif arg in ("off", "no"):
        _salva_notte(False)
    stato = "ACCESA ✅ (spegni quella di GroupHelp)" if _notte_attiva else "SPENTA ⛔ (resta quella di GroupHelp)"
    in_corso = " Al momento il gruppo è chiuso per la notte." if _imp_leggi("notte_in_corso") == "on" else ""
    await msg.reply_text(f"🌒 Modalità notte (gruppo chiuso dall'{NOTTE_DALLE}:00 alle {NOTTE_ALLE}:00): {stato}.{in_corso}\n"
                         "/notte on · /notte off · /notte prova (anteprima dei due messaggi, solo qui)")


def _carica_msg_boost():
    global _msg_boost_attivi
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("SELECT valore FROM impostazioni_bot WHERE chiave = 'msg_boost'")
        r = c.fetchone()
        conn.commit()
        c.close()
        _msg_boost_attivi = bool(r and r[0] == "on")
    except Exception as e:
        logging.warning(f"Impostazione messaggi boost non letta (restano spenti): {e}")
    finally:
        if conn is not None:
            conn.close()


def _salva_msg_boost(attivi):
    global _msg_boost_attivi
    _msg_boost_attivi = attivi
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("""INSERT INTO impostazioni_bot (chiave, valore) VALUES ('msg_boost', %s)
                     ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore""", ("on" if attivi else "off",))
        conn.commit()
        c.close()
    except Exception as e:
        logging.warning(f"Impostazione messaggi boost non salvata su DB: {e}")
    finally:
        if conn is not None:
            conn.close()


def tema_natale(giorno=None):
    """True nel periodo del tema natalizio (foto e promo): da BOOST_NATALE_DAL a BOOST_NATALE_AL."""
    giorno = giorno or giorno_italiano()
    return BOOST_NATALE_DAL <= giorno <= BOOST_NATALE_AL


# Foto delle REGOLE: 3 versioni. Natale (dal tema natalizio), estate (aprile-settembre: boost_regole.jpg)
# e inverno (ottobre-marzo: boost_regole_inverno.jpg). Per cambiare i mesi basta modificare queste due righe.
REGOLE_ESTATE_DAL_MESE = 4
REGOLE_ESTATE_AL_MESE = 9


def immagine_boost(nome):
    """Foto del messaggio (start / sveglia / stop / invito / regole): versione natalizia nel periodo, se il file esiste.
    Le REGOLE hanno anche la versione invernale (ottobre-marzo); in estate e come ripiego si usa boost_regole.jpg."""
    giorno = giorno_italiano()
    if BOOST_NATALE_DAL <= giorno <= BOOST_NATALE_AL:
        f = f"boost_{nome}_natale.jpg"
        if os.path.exists(f):
            return f
    if nome == "regole" and not (REGOLE_ESTATE_DAL_MESE <= int(giorno[5:7]) <= REGOLE_ESTATE_AL_MESE):
        if os.path.exists("boost_regole_inverno.jpg"):
            return "boost_regole_inverno.jpg"
    return f"boost_{nome}.jpg"


def immagine_venduto():
    """Foto della notifica /venduto: nel periodo natalizio usa venduto_natale.jpg se esiste."""
    if BOOST_NATALE_DAL <= giorno_italiano() <= BOOST_NATALE_AL and os.path.exists("venduto_natale.jpg"):
        return "venduto_natale.jpg"
    return "IMG_20260903_141349_365.jpg"


def testo_sveglia(tipo):
    return "<i>" + html_lib.escape(TESTI_SVEGLIA.get(tipo, TESTI_SVEGLIA["articolo"])) + "</i>"


async def invia_msg_boost(bot, chat_id, nome, tipo="articolo", pin=None):
    """Manda uno dei tre messaggi (foto + testo). Mai bloccante: un errore va solo nel log."""
    try:
        testo = testo_sveglia(tipo) if nome == "sveglia" else ((TESTO_STOP_INFO if tipo == "info" else TESTO_STOP) if nome == "stop" else None)
        img = immagine_boost(nome)
        if os.path.exists(img):
            with open(img, "rb") as f:
                m = await bot.send_photo(chat_id=chat_id, photo=f, caption=testo, parse_mode="HTML")
        elif testo:
            logging.warning(f"Messaggio boost '{nome}': manca il file {img}, mando solo il testo")
            m = await bot.send_message(chat_id=chat_id, text=testo, parse_mode="HTML")
        else:
            logging.warning(f"Messaggio boost '{nome}': manca il file {img}, non invio nulla")
            return None
        if ((BOOST_PIN_SVEGLIA and nome == "sveglia") or (BOOST_PIN_START and nome == "start")) if pin is None else pin:
            try:
                await bot.pin_chat_message(chat_id=chat_id, message_id=m.message_id, disable_notification=True)
                await asyncio.sleep(0.1)
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=m.message_id + 1)   # notifica di servizio del pin
                except Exception:
                    pass
            except Exception as e:
                logging.info(f"Messaggio boost '{nome}': pin non riuscito: {e}")
        return m
    except Exception as e:
        logging.exception(f"Errore invio messaggio boost '{nome}': {e}")
        return None


async def task_msg_boost(app, nome, tipo="articolo"):
    if not _msg_boost_attivi:
        logging.info(f"Messaggio boost '{nome}' ({tipo}) NON inviato: interruttore /gh spento")
        return
    logging.info(f"Invio messaggio boost '{nome}' ({tipo})")
    await invia_msg_boost(app.bot, os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO, nome, tipo)


async def task_msg_boost_fisso(app, nome):
    """Turni fissi (lun-ven): non partono durante le vacanze di Natale, come tutto il resto dei fissi."""
    if vacanze_solo_flash():
        return
    await task_msg_boost(app, nome, "articolo")


def programma_msg_boost(scheduler, app, target, tipo, con_stop=True):
    """Per i boost flash: programma sveglia (-6 min), START (-1) e STOP (+6) rispetto all'orario del boost.
    Quelli già passati (flash lanciato a ridosso) vengono saltati."""
    if not _msg_boost_attivi or scheduler is None:
        logging.info(f"Messaggi boost flash {target.strftime('%H:%M')} NON programmati: acceso={_msg_boost_attivi}, scheduler={'ok' if scheduler else 'None'}")
        return
    adesso = datetime.now(ROMA_TZ)
    tid = target.strftime('%Y%m%d%H%M')
    fatti, saltati = [], []
    for nome, delta in (("sveglia", -6), ("start", -1), ("stop", 6)):
        if nome == "stop" and not con_stop:
            continue
        quando = target + timedelta(minutes=delta)
        if quando <= adesso:
            saltati.append(nome)
            continue
        scheduler.add_job(task_msg_boost, 'date', run_date=quando, args=[app, nome, tipo],
                          id=f"msgboost_{nome}_{tid}", replace_existing=True, misfire_grace_time=300)
        fatti.append(f"{nome}@{quando.strftime('%H:%M')}")
    logging.info(f"Messaggi boost flash {target.strftime('%H:%M')} ({tipo}): programmati {fatti}, saltati (già passati) {saltati}")


async def comando_gh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gh on · /gh off · /gh · /gh prova [articolo|doppio|a4|a6|a10|info]  (solo gruppo admin)"""
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    msg = update.effective_message
    arg = (context.args[0].lower() if context.args else "")
    if arg == "prova":
        tipo = (context.args[1].lower() if len(context.args) > 1 else "articolo")
        if tipo in ("regole", "invito"):
            await invia_msg_giornaliero(context.bot, ID_GRUPPO_ADMIN, tipo)
            return
        if tipo not in TESTI_SVEGLIA:
            await msg.reply_text("Tipi: " + ", ".join(TESTI_SVEGLIA) + ", regole, invito")
            return
        for nome in ("sveglia", "start", "stop"):
            await invia_msg_boost(context.bot, ID_GRUPPO_ADMIN, nome, tipo, pin=False)
        return
    if arg == "test":
        # Prova a tempo, SOLO nel gruppo admin: sveglia tra 1 min, START tra 2, STOP tra 3 (il gruppo principale non viene toccato)
        tipo = (context.args[1].lower() if len(context.args) > 1 else "articolo")
        if tipo not in TESTI_SVEGLIA or scheduler_globale is None:
            await msg.reply_text("Tipi: " + ", ".join(TESTI_SVEGLIA))
            return
        adesso = datetime.now(ROMA_TZ)
        for minuti, nome in ((1, "sveglia"), (2, "start"), (3, "stop")):
            scheduler_globale.add_job(invia_msg_boost, 'date', run_date=adesso + timedelta(minutes=minuti),
                                      args=[context.bot, ID_GRUPPO_ADMIN, nome, tipo, False],
                                      id=f"gh_test_{nome}_{int(adesso.timestamp())}", misfire_grace_time=60)
        await msg.reply_text(f"🧪 Test ({tipo}): sveglia tra 1 minuto, START tra 2, STOP tra 3, qui nel gruppo admin.")
        return
    if arg in ("giornalieri", "giornaliero"):
        sub = (context.args[1].lower() if len(context.args) > 1 else "")
        if sub in ("on", "si", "sì"):
            _salva_msg_giorn(True)
        elif sub in ("off", "no"):
            _salva_msg_giorn(False)
        await msg.reply_text("Messaggi giornalieri (INVITO 6:30 · REGOLE 7:10 · comando /regole per tutti nel gruppo): " +
                             ("ACCESI ✅ (spegni quelli di GroupHelp, compreso il suo /regole)" if _msg_giorn_attivi else "SPENTI ⛔ (restano quelli di GroupHelp)") +
                             "\n/gh giornalieri on · /gh giornalieri off · /gh prova regole · /gh prova invito")
        return
    if arg in ("on", "si", "sì"):
        _salva_msg_boost(True)
    elif arg in ("off", "no"):
        _salva_msg_boost(False)
    stato = "ACCESI ✅ (li manda il bot: spegni quelli di GroupHelp)" if _msg_boost_attivi else "SPENTI ⛔ (restano quelli di GroupHelp)"
    mancano = [n for n in ("start", "sveglia", "stop") if not os.path.exists(immagine_boost(n))]
    natale = BOOST_NATALE_DAL <= giorno_italiano() <= BOOST_NATALE_AL
    righe = [f"Messaggi sveglia/START/STOP del boost: {stato}",
             "Orari: sveglia 6 min prima, START 1 min prima, STOP 6 min dopo l'orario del boost.",
             f"Foto in uso: {'natalizie (se presenti)' if natale else 'normali'}."]
    if mancano:
        righe.append("⚠️ Foto mancanti: " + ", ".join(mancano))
    if scheduler_globale is not None:
        coda = sorted((j.next_run_time, j.id) for j in scheduler_globale.get_jobs()
                      if j.id.startswith("msgboost_") and j.next_run_time and j.id.count("_") >= 2 and len(j.id.split("_")[-1]) == 12)
        if coda:
            righe.append("In coda (flash): " + ", ".join(f"{i.split('_')[1]} {t.astimezone(ROMA_TZ).strftime('%H:%M')}" for t, i in coda[:8]))
    righe.append("/gh on · /gh off · /gh prova [tipo] (anteprima subito) · /gh test [tipo] (prova a tempo, nel gruppo admin)")
    await msg.reply_text("\n".join(righe))


# TURNI AUTOMATICI :39 (AVVISO + CHIUSURA CHAT)
async def task_sondaggio_e_chiusura(app, orario_boost):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    try:
        solo_ora = re.findall(r'\d+', orario_boost)
        ora_int = int(solo_ora[0])
        ora_apertura = ora_int - 1 if ora_int > 0 else 23
        orario_start_preciso = f"{str(ora_apertura).zfill(2)}:59"
    except Exception as e: 
        logging.error(f"Errore calcolo orario apertura turno {orario_boost}: {e}")
        orario_start_preciso = "XX:59"

    # 🎯 Il testo di chiusura è ora direttamente nella domanda del sondaggio (niente messaggio
    # separato, che si perdeva tra altri messaggi scritti dagli admin): il sondaggio resta
    # sempre fissato in cima, quindi l'avviso resta visibile finché non viene sostituito.
    # Il campo "domanda" di un sondaggio Telegram è testo semplice (niente tag HTML).
    question = (
        f"⏰ {orario_boost} 👉 BOOST ARTICOLO ❤️\n\n"
        f"🔒 Chat chiusa. Riapertura allo START delle {orario_start_preciso}"
    )
    options = ["🟩 Sì, ci sono e partecipo! 💯", "🟥 No, salto questo turno"]
    try:
        poll_message = await app.bot.send_poll(chat_id=chat_id, question=question, options=options, is_anonymous=False)
        await fissa_messaggio_esclusivo(app.bot, chat_id, poll_message.message_id, disable_notification=True)

        # 🎯 Calcola l'orario previsto di riapertura (turno fisso: alle :59 dello stesso ciclo)
        # e lo salva su DB PRIMA di chiudere, così un eventuale crash/redeploy
        # durante la chiusura lascia comunque una traccia recuperabile.
        try:
            ora_adesso = datetime.now(ROMA_TZ)
            riapertura_prevista = ora_adesso.replace(second=0, microsecond=0)
            # Il minuto di apertura per i turni fissi è sempre :59 dell'ora precedente al boost.
            solo_ora2 = re.findall(r'\d+', orario_boost)
            ora_int2 = int(solo_ora2[0])
            ora_ap = ora_int2 - 1 if ora_int2 > 0 else 23
            riapertura_prevista = riapertura_prevista.replace(hour=ora_ap, minute=59)
            if riapertura_prevista <= ora_adesso:
                riapertura_prevista += timedelta(days=1)
        except Exception:
            riapertura_prevista = datetime.now(ROMA_TZ) + timedelta(minutes=30)

        ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_CHIUSI)
        global stato_chat_aperta
        if ok:
            stato_chat_aperta = False
            salva_stato_chat_db(True, riapertura_prevista)
        else:
            # Non siamo riusciti a chiudere: non mentire allo stato persistito.
            logging.error("Chiusura chat fallita: stato_chat NON aggiornato a bloccata")
    except Exception as e: 
        logging.exception(f"Errore invio/blocco nel turno delle {orario_boost}: {e}")

# TURNI AUTOMATICI :59 (APERTURA CHAT LIMITATA)
async def task_apertura_chat(app, orario_boost):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_APERTI)
    global stato_chat_aperta
    if ok:
        stato_chat_aperta = True
        salva_stato_chat_db(False, None)
    else:
        logging.error(f"Sblocco chat fallito nel turno delle {orario_boost}")

# 🎯 NUOVO: WATCHDOG — controlla periodicamente che la chat non sia rimasta
# bloccata oltre il tempo previsto (es. per un riavvio che ha perso un job
# 'date' non persistito). Se lo stato salvato su DB dice "bloccata" e
# l'orario previsto di riapertura è passato, sblocca automaticamente.
# ---------------------------------------------------------------------------
# LINK CANCELLATI DURANTE IL BOOST
# Telegram non avvisa i bot quando un messaggio viene cancellato: ogni 2 minuti il bot chiede
# a Telegram se i messaggi con i link recenti esistono ancora (vedi messaggio_esiste).
# ---------------------------------------------------------------------------
LINK_CANCELLATI_FINESTRA_MIN = 40      # si controllano i link pubblicati negli ultimi 40 minuti
_errori_controllo_link = 0             # per non riempire i log se Telegram risponde in modo strano


async def messaggio_esiste(bot, message_id):
    """True se il messaggio c'è ancora, False se è stato cancellato, None se non si può sapere.
    Si prova a togliere i pulsanti dal messaggio: se c'è (ma è di un altro utente) Telegram risponde
    "non si può modificare", se è stato cancellato risponde "non trovato". Non cambia nulla in chat."""
    global _errori_controllo_link
    try:
        await bot.edit_message_reply_markup(chat_id=ID_GRUPPO, message_id=message_id, reply_markup=None)
        return True
    except RetryAfter as e:
        await asyncio.sleep(min(float(getattr(e, "retry_after", 1) or 1), 5))
        return None
    except BadRequest as e:
        testo = str(e).lower()
        if "not found" in testo or "message_id_invalid" in testo:
            return False
        if "can't be edited" in testo or "cannot be edited" in testo or "not modified" in testo:
            return True
        if _errori_controllo_link < 5:
            _errori_controllo_link += 1
            logging.warning(f"Controllo link cancellati: risposta imprevista di Telegram, nessun avviso: {e}")
        return None
    except Exception as e:
        if _errori_controllo_link < 5:
            _errori_controllo_link += 1
            logging.warning(f"Controllo link cancellati: errore, nessun avviso: {e}")
        return None


async def task_controllo_link_cancellati(app):
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""SELECT id, user_id, username, is_free, vinted_username, creato_il, message_id
                     FROM link_ricambio
                     WHERE message_id IS NOT NULL AND cancellato_il IS NULL
                       AND creato_il >= NOW() - (%s * INTERVAL '1 minute')
                     ORDER BY creato_il""", (LINK_CANCELLATI_FINESTRA_MIN,))
        righe = c.fetchall()
        if not righe:
            c.close()
            return
        spariti = []
        for riga in righe:
            if await messaggio_esiste(app.bot, riga[6]) is False:
                spariti.append(riga)
            await asyncio.sleep(0.05)
        avvisi = []
        id_spariti = {r[0] for r in spariti}
        for rid, uid, username, is_free, vinted, creato, _mid in spariti:
            c.execute("UPDATE link_ricambio SET cancellato_il = NOW() WHERE id = %s", (rid,))
            # "Ha pubblicato un altro link" solo se un link più recente della stessa persona
            # è stato appena verificato e c'è ancora (non vale un altro link cancellato).
            ripubblicato = any(r[1] == uid and r[5] > creato and r[0] not in id_spariti for r in righe)
            avvisi.append((username, vinted, is_free, creato, ripubblicato))
        conn.commit()
        c.close()
        if not avvisi:
            return
        righe_txt = []
        for username, vinted, is_free, creato, ripubblicato in avvisi:
            ora = creato.astimezone(ROMA_TZ).strftime("%H:%M") if creato else "?"
            extra = []
            if vinted:
                extra.append(f"Vinted: {html_lib.escape(str(vinted))}")
            if is_free:
                extra.append("BG")
            extra.append(f"link delle {ora}")
            if ripubblicato:
                extra.append("poi ha pubblicato un altro link")
            righe_txt.append(f"• <b>{html_lib.escape(str(username or '?'))}</b> — " + ", ".join(extra))
        testo = "🗑️ <b>Link cancellato dal gruppo</b>\n" + "\n".join(righe_txt)
        await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=testo, parse_mode="HTML")
    except Exception as e:
        logging.exception(f"Errore nel controllo dei link cancellati: {e}")
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        if conn is not None:
            conn.close()


async def task_watchdog_chat(app):
    try:
        bloccata, riapertura_prevista, manuale = leggi_stato_chat_db()
        if not bloccata or manuale:
            return
        ora_adesso = datetime.now(ROMA_TZ)
        # Margine di tolleranza di 2 minuti oltre l'orario previsto, per non
        # correre in anticipo su un job regolare che sta per partire.
        if riapertura_prevista is None or ora_adesso >= riapertura_prevista + timedelta(minutes=2):
            chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
            logging.warning("Watchdog: chat risulta bloccata oltre l'orario previsto, sblocco di emergenza in corso")
            ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_APERTI)
            global stato_chat_aperta
            if ok:
                stato_chat_aperta = True
                salva_stato_chat_db(False, None)
                try:
                    await app.bot.send_message(
                        chat_id=ID_GRUPPO_ADMIN,
                        text="🛟 Watchdog: la chat era rimasta bloccata oltre l'orario previsto (probabile job perso per un riavvio). Sbloccata automaticamente."
                    )
                except Exception:
                    pass
    except Exception as e:
        logging.exception(f"Errore nel watchdog chat: {e}")


# 🎯 NUOVO: controllo all'avvio del processo (utile dopo redeploy/crash):
# se secondo il DB la chat doveva già essere riaperta, la sblocca subito
# invece di aspettare il primo giro del watchdog periodico.
async def controllo_avvio_chat(app):
    try:
        bloccata, riapertura_prevista, manuale = leggi_stato_chat_db()
        if bloccata and not manuale and (riapertura_prevista is None or datetime.now(ROMA_TZ) >= riapertura_prevista):
            chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
            logging.warning("Avvio: la chat risultava bloccata e l'orario di riapertura è già passato, sblocco immediato")
            ok = await imposta_permessi_con_retry(app.bot, chat_id, PERMESSI_APERTI)
            global stato_chat_aperta
            if ok:
                stato_chat_aperta = True
                salva_stato_chat_db(False, None)
    except Exception as e:
        logging.exception(f"Errore nel controllo di avvio della chat: {e}")

# MESSAGGI PROMOZIONALI AUTOMATICI (alternati, solo a chat aperta, fissati)
def promo_natale_conto_alla_rovescia():
    """Promo del calendario con i giorni che mancano al 1° dicembre; dal 1° dicembre torna quella normale."""
    try:
        giorni = (datetime.strptime(AVVENTO_DAL, "%Y-%m-%d").date() - datetime.strptime(giorno_italiano(), "%Y-%m-%d").date()).days
    except Exception:
        return PROMO_NATALE
    if giorni <= 0:
        return PROMO_NATALE
    titolo = "🎄 <b>Domani si parte!</b> 🎄" if giorni == 1 else f"🎅 <b>Mancano {giorni} giorni al CALENDARIO DELL'AVVENTO!</b> 🎅"
    return {
        "immagine": PROMO_NATALE["immagine"],
        "testo": (
            f"{titolo}\n\n"
            "Dal <b>1° al 24 dicembre</b>, ogni mattina alle <b>7:35</b>, estraiamo un <b>BOOST GRATIS</b> 🎁\n\n"
            "Si estrae a sorte tra <b>chi ha partecipato ai boost del giorno prima</b>.\n\n"
            "👉 Partecipa ai boost e vinci con noi... i tanti <b>BOOST GRATIS</b> in palio ogni giorno! ⭐\n\n"
            "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
        ),
    }


async def invia_messaggio_promo(app):
    global indice_promo
    elenco = MESSAGGI_PROMO
    if halloween_attivo():
        # durante Halloween la promo a tema esce più spesso, alternata alle altre
        elenco = [PROMO_HALLOWEEN, MESSAGGI_PROMO[0], MESSAGGI_PROMO[1], PROMO_HALLOWEEN_VIDEO] + MESSAGGI_PROMO[2:]
    if tema_natale():
        # nel periodo natalizio la promo del calendario esce più spesso, alternata alle altre;
        # prima del 1° dicembre una delle due è il conto alla rovescia ("Mancano N giorni")
        elenco = [PROMO_NATALE, MESSAGGI_PROMO[0], MESSAGGI_PROMO[1], promo_natale_conto_alla_rovescia()] + MESSAGGI_PROMO[2:]
    # l'INVITO (foto normale o natalizia secondo la data) gira anche tra le promo: 2-3 volte al giorno
    elenco = list(elenco) + [{"immagine": immagine_boost("invito"), "testo": TESTO_INVITO}]
    promo = elenco[indice_promo % len(elenco)]
    if await invia_promo(app, promo):
        indice_promo += 1


async def invia_avviso_like(app):
    await invia_promo(app, AVVISO_LIKE)


async def invia_promo(app, promo):
    """Invia e fissa un messaggio promo, ma solo fuori dai boost e con la chat aperta. True se inviato."""
    if dentro_finestra_no_promo():
        logging.info("Promo saltata: nella finestra Boost/totali/estrazione")
        return False

    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO

    # 🎯 FIX: verifica in tempo reale lo stato EFFETTIVO della chat su Telegram, invece di fidarsi
    # solo della variabile stato_chat_aperta (che essendo solo in memoria torna a "True" dopo ogni
    # riavvio/redeploy del bot, anche se la chat era ancora chiusa per un turno in corso: era
    # proprio questo a causare l'invio di promo durante i boost dopo un errore/riavvio)
    try:
        chat = await app.bot.get_chat(chat_id)
        permessi = chat.permissions
        if permessi is not None and not permessi.can_send_messages:
            logging.info("Promo saltata: verifica reale su Telegram, la chat risulta attualmente chiusa")
            return False
    except Exception as e_check:
        logging.warning(f"Impossibile verificare lo stato reale della chat su Telegram, uso il flag in memoria come fallback: {e_check}")
        if not stato_chat_aperta:
            logging.info("Promo saltata: chat chiusa (fallback su flag in memoria)")
            return False
    
    try:
        if promo.get("video") and os.path.exists(promo["video"]):
            with open(promo["video"], "rb") as f:
                msg = await app.bot.send_animation(chat_id=chat_id, animation=f, caption=promo["testo"], parse_mode="HTML")
        elif os.path.exists(promo["immagine"]):
            with open(promo["immagine"], "rb") as f:
                msg = await app.bot.send_photo(chat_id=chat_id, photo=f, caption=promo["testo"], parse_mode="HTML")
        else:
            msg = await app.bot.send_message(chat_id=chat_id, text=promo["testo"], parse_mode="HTML")
            logging.warning(f"Immagine {promo['immagine']} non trovata: inviato solo testo")
        
        await fissa_messaggio_esclusivo(app.bot, chat_id, msg.message_id, disable_notification=True)
        await asyncio.sleep(0.1)
        try:
            await app.bot.delete_message(chat_id=chat_id, message_id=msg.message_id + 1)
        except Exception as e_del:
            logging.info(f"Impossibile eliminare notifica di servizio promo: {e_del}")
        
        logging.info(f"Messaggio promo inviato e fissato: {promo['immagine']}")
        return True
    except Exception as e:
        logging.exception(f"Errore invio messaggio promo: {e}")
        return False

def pianifica_promo_giornaliera(app):
    if scheduler_globale is None:
        return
    try:
        ora_adesso = datetime.now(ROMA_TZ)
        inizio = ora_adesso.replace(hour=7, minute=0, second=0, microsecond=0)
        fine = ora_adesso.replace(hour=23, minute=45, second=0, microsecond=0)
        if ora_adesso > inizio:
            inizio = ora_adesso + timedelta(minutes=10)
        
        if inizio >= fine:
            logging.info("Pianificazione promo: troppo tardi per oggi, nessun messaggio pianificato")
            return
        
        numero_promo = 14
        range_minuti = int((fine - inizio).total_seconds() // 60)
        if range_minuti <= 0:
            return
        
        # Escludi in anticipo tutti gli intervalli dei Boost automatici.
        slot_disponibili = [
            offset for offset in range(range_minuti)
            if not dentro_finestra_no_promo(inizio + timedelta(minutes=offset))
        ]
        quanti = min(numero_promo, len(slot_disponibili))
        if quanti <= 0:
            logging.info("Pianificazione promo: nessuno slot fuori dai Boost")
            return
        punti = sorted(random.sample(slot_disponibili, quanti))
        
        for minuti_offset in punti:
            run_date = inizio + timedelta(minutes=minuti_offset)
            job_id = f"promo_{run_date.strftime('%Y%m%d%H%M')}_{random.randint(1000, 9999)}"
            scheduler_globale.add_job(invia_messaggio_promo, 'date', run_date=run_date, args=[app], id=job_id, misfire_grace_time=600)
        
        logging.info(f"Pianificati {len(punti)} messaggi promo per oggi: {[ (inizio + timedelta(minutes=m)).strftime('%H:%M') for m in punti ]}")
    except Exception as e:
        logging.exception(f"Errore pianificazione promo giornaliera: {e}")

# INTERCETTAZIONE LINK E TRACCIAMENTO IN BACKGROUND
# 🎯 Euristica per individuare lo username Vinted scritto nel messaggio (non sempre
# coincide con lo username Telegram). Cerca in ordine: 1) la forma esplicita
# "ricambio con NOME" (la più affidabile, intenzionale), 2) un nome tra parentesi
# (es. "Dominique (domi2189)"), 3) la prima riga "a parola singola" alfanumerica
# che non sia un link e non coincida col nome Telegram. Nessuna garanzia al 100%:
# per questo la lista va sempre controllata a mano prima di essere ricondivisa.
def nome_vinted_da_profilo(nome_profilo):
    """Nome Vinted scritto tra parentesi nel NOME Telegram, es. 'Manuel (emmeci retro)' -> 'emmeci retro'."""
    if not nome_profilo:
        return None
    m = re.search(r'[(\[]\s*([A-Za-z0-9_.\- ]{3,30})\s*[)\]]', nome_profilo)
    if not m:
        return None
    nome = re.sub(r'\s+', ' ', m.group(1)).strip()
    # Massimo 3 parole: evita frasi tipo "(assente fino a lunedì)"
    if len(nome) < 3 or len(nome.split(' ')) > 3:
        return None
    return nome


# Parole singole che NON sono un nome Vinted quando vengono scritte da sole in chat
PAROLE_NON_NOME = {
    "grazie", "grazieee", "fatto", "fatta", "fatti", "ok", "okay", "okk", "ciao", "salve", "buongiorno",
    "buonasera", "buonanotte", "presente", "eccomi", "arrivo", "scusate", "scusa", "perfetto", "bene",
    "top", "ricambiato", "ricambiati", "ricambio", "finito", "aiuto", "help", "boost", "gratis", "vinted",
    "link", "tutto", "tutti", "ecco", "bravo", "brava", "bravi", "wow", "boh", "non", "sono", "che",
    "per", "con", "chi", "come", "dove", "quando", "partecipo", "partecipa", "pronta", "pronto", "pronti",
    "start", "stop", "info", "admin", "prego", "certo", "esatto", "giusto", "anche", "ora", "dopo",
}

def nome_vinted_da_messaggio_solo(testo, nome_profilo=None):
    """Messaggio SENZA link che contiene solo il nome Vinted (es. link in un messaggio, 'Piuccia05' in quello dopo).
    Accetta anche 'ricambio con Piuccia05'. Ritorna il nome oppure None."""
    t = (testo or "").strip()
    m = re.fullmatch(r'(?i)(?:ricambio\s*(?:con)?\s*[:\-]?\s*)?([A-Za-z0-9_.]{3,30})', t)
    if not m:
        return None
    nome = m.group(1).strip('.')
    if len(nome) < 3 or not re.search(r'[A-Za-z]', nome):
        return None
    if nome.lower() in PAROLE_NON_NOME:
        return None
    parole_profilo = {p.lower() for p in re.findall(r'[A-Za-z0-9_.]+', nome_profilo or "")}
    if nome.lower() in parole_profilo:
        return None
    return nome


def estrai_username_vinted(testo, nome_telegram, nome_profilo=None):
    if not testo:
        return None
    
    # 1) Dichiarazione esplicita nel messaggio: vince su tutto (utile a chi usa più account Vinted)
    match_ricambio = re.search(r'(?i)ricambio\s*(?:con)?\s*[:\-]?\s*([A-Za-z0-9_.]{3,30})', testo)
    if match_ricambio:
        return match_ricambio.group(1)
    
    match_parentesi = re.search(r'\(([A-Za-z0-9_.]{3,30})\)', testo)
    if match_parentesi:
        return match_parentesi.group(1)
    
    # 2) Nome Vinted tra parentesi nel nome Telegram della persona
    dal_profilo = nome_vinted_da_profilo(nome_profilo)
    if dal_profilo:
        return dal_profilo
    
    # Le parole del nome Telegram non sono mai un nome Vinted (es. messaggio "Manuel + link")
    parole_profilo = {p.lower() for p in re.findall(r'[A-Za-z0-9_.]+', nome_profilo or "")}
    
    for riga in testo.split("\n"):
        riga = riga.strip()
        if not riga or riga.lower().startswith("http"):
            continue
        if " " in riga:
            continue
        if not re.fullmatch(r'[A-Za-z0-9_.]{3,30}', riga):
            continue
        if riga.lower() == (nome_telegram or "").lower() or riga.lower() in parole_profilo:
            continue
        return riga
    
    # Fallback: tolgo link, @menzioni e parole comuni; se resta UN solo token "da nome" lo prendo.
    pulito = re.sub(r'https?://\S+', ' ', testo)
    pulito = re.sub(r'@\w+', ' ', pulito)
    parole_rumore = {"ricambio", "ricambia", "ricambiato", "con", "boost", "gratis", "bg", "articolo",
                     "grazie", "ciao", "il", "mio", "nome", "vinted", "su", "per", "di", "da", "e", "a",
                     "link", "mio", "profilo", "utente", "user", "username", "nick", "il", "la"}
    candidati = []
    for tok in re.findall(r'[A-Za-z0-9_.]{3,30}', pulito):
        t = tok.strip('._')
        if len(t) < 3 or t.lower() in parole_rumore:
            continue
        if t.lower() == (nome_telegram or "").lower() or t.lower() in parole_profilo:
            continue
        candidati.append(t)
    if len(candidati) == 1:
        return candidati[0]
    
    return None


# Un messaggio conta come "link pubblicato" solo se contiene un VERO link (non basta la parola "vinted":
# prima un avviso tipo "pubblicate il link Vinted" scritto da un admin veniva contato come link normale).
RE_LINK_VERO = re.compile(r'(?i)(https?://\S+|\bwww\.\S+|\bvinted\.[a-z]{2,3}(?:\.[a-z]{2})?/\S+)')

def contiene_link_vero(msg, txt):
    if txt and RE_LINK_VERO.search(txt):
        return True
    try:
        entita = list(getattr(msg, "entities", None) or []) + list(getattr(msg, "caption_entities", None) or [])
        return any(str(getattr(e.type, "value", e.type)) in ("url", "text_link") for e in entita)
    except Exception:
        return False


# Quanti articoli Vinted DIVERSI ci sono nel messaggio (link scritti o link nascosti nel testo)
def conta_link_articolo(msg, txt):
    ids = set(re.findall(r"vinted\.[a-z.]+/items/(\d+)", (txt or "").lower()))
    try:
        entita = list(getattr(msg, "entities", None) or []) + list(getattr(msg, "caption_entities", None) or [])
        for e in entita:
            url = getattr(e, "url", None)
            if url:
                ids.update(re.findall(r"vinted\.[a-z.]+/items/(\d+)", url.lower()))
    except Exception:
        pass
    return len(ids)

def id_articoli_nel_messaggio(msg, txt):
    ids = set(re.findall(r"vinted\.[a-z.]+/items/(\d+)", (txt or "").lower()))
    try:
        entita = list(getattr(msg, "entities", None) or []) + list(getattr(msg, "caption_entities", None) or [])
        for e in entita:
            url = getattr(e, "url", None)
            if url:
                ids.update(re.findall(r"vinted\.[a-z.]+/items/(\d+)", url.lower()))
    except Exception:
        pass
    return ids


def boost_doppio_in_corso(adesso=None):
    adesso = adesso or datetime.now(ROMA_TZ)
    return any(inizio <= adesso <= fine for inizio, fine in finestre_boost_doppio)


# Parole che indicano un boost gratis: BG, boost gratis/gratuito/gratuiti, free boost, gratis/gratuito da solo,
# boost vinto / vinto nel boost, omaggio, regalo (anche con trattini, punti o spazi strani).
RE_BG = re.compile(
    r"boost[\s\-_.]*(?:gratis|gratuit\w*|free|omaggio|regalo|vint\w*)"
    r"|(?:gratis|gratuit\w*|free|omaggio|regalo)[\s\-_.]*boost"
    r"|\bvint\w*\W+(?:\w+\W+){0,3}?boost"
    r"|\bb\.?g\.?\b|bgratis|\bgratuit\w*|\bgratis\b|\bfree\b"
)

async def traccia_attivita(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global mappa_gioco_flash
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO: return
    if not update.effective_user: return
    
    uid = update.effective_user.id
    un = update.effective_user.username or update.effective_user.first_name or "Utente"
    
    # effective_message include anche i messaggi MODIFICATI (update.message in quel caso è None):
    # senza questo, chi aggiunge "BG" modificando il messaggio non veniva riconosciuto.
    msg = update.effective_message
    is_edit = update.edited_message is not None
    txt = ""
    if msg:
        if msg.text:
            txt = msg.text
        elif msg.caption:
            txt = msg.caption
    msg_id = msg.message_id if msg else None
            
    is_admin = await verifica_se_admin(context.bot, uid, un)
    nome_profilo = " ".join(p for p in (update.effective_user.first_name, update.effective_user.last_name) if p)
    ha_link = contiene_link_vero(msg, txt)
    
    # Nome Vinted scritto in un messaggio A PARTE (senza link), subito dopo o subito prima del link:
    # lo aggancio all'ultimo link della stessa persona rimasto senza nome (ultimi 3 minuti).
    if txt and not ha_link and not txt.startswith("/"):
        nome_solo = nome_vinted_da_messaggio_solo(txt, nome_profilo)
        if nome_solo:
            ultimo_nome_solo[uid] = (nome_solo, datetime.now(ROMA_TZ))
            conn_n = None
            try:
                conn_n = get_db_connection()
                cn = conn_n.cursor()
                cn.execute("""
                    UPDATE link_ricambio SET vinted_username = %s
                    WHERE id = (SELECT id FROM link_ricambio
                                WHERE user_id = %s AND vinted_username IS NULL
                                  AND creato_il >= NOW() - INTERVAL '3 minutes'
                                ORDER BY creato_il DESC LIMIT 1)
                    RETURNING is_free, username
                """, (nome_solo, uid))
                riga_n = cn.fetchone()
                if riga_n and not riga_n[0]:
                    cn.execute("""
                        INSERT INTO rubrica_account (user_id, vinted_username, username, manuale)
                        VALUES (%s, %s, %s, FALSE)
                        ON CONFLICT (user_id, LOWER(vinted_username)) DO UPDATE
                        SET username = EXCLUDED.username, aggiornato_il = NOW()
                    """, (uid, nome_solo, riga_n[1]))
                conn_n.commit()
                cn.close()
                if riga_n:
                    for v in reversed(mappa_gioco_flash.get(uid, [])):
                        if not v.get("vinted_username"):
                            v["vinted_username"] = nome_solo
                            break
                    ultimo_nome_solo.pop(uid, None)  # già usato: non va riattaccato a un link successivo
            except Exception as e:
                logging.exception(f"Errore aggancio nome Vinted a parte: {e}")
            finally:
                if conn_n is not None:
                    conn_n.close()
        return
    
    if ha_link:
        t_l = txt.lower()
        # Riconosce BG / B.G. / Boost Gratis / BoostGratis / boost-gratis / bgratis, anche con spazi o punti strani
        # (tolgo prima i link, perché negli URL Vinted possono comparire "bg" o "boost" nel titolo dell'articolo)
        t_senza_link = re.sub(r"https?://\S+", " ", t_l)
        bg = bool(RE_BG.search(t_senza_link))
        # BG + 2 articoli nello stesso messaggio: nel boost SINGOLO un link è BG e l'altro è il ricambio,
        # quindi la persona va contata. Solo nel boost DOPPIO (dove gli admin usano il BG su entrambi) resta BG.
        bg_e_ricambio = False
        if bg and conta_link_articolo(msg, txt) >= 2 and not boost_doppio_in_corso():
            bg = False
            bg_e_ricambio = True   # sarà registrata sia come ricambio sia come BG (così compare anche tra i 🎁 in /girala)
        voce = {
            "username": f"@{un}" if update.effective_user.username else un,
            "is_free": bool(bg),
            "is_admin": is_admin,
            "vinted_username": estrai_username_vinted(txt, un, nome_profilo),
            "orario": datetime.now(ROMA_TZ),
            "message_id": msg_id
        }
        # Nome scritto in un messaggio a parte PRIMA del link (ultimi 3 minuti)
        if not voce["vinted_username"] and not is_edit and uid in ultimo_nome_solo:
            nome_prima, quando = ultimo_nome_solo.pop(uid)
            if datetime.now(ROMA_TZ) - quando <= timedelta(minutes=3):
                voce["vinted_username"] = nome_prima
        link_trovato = re.search(r"https?://\S+", txt)
        testo_pulito = re.sub(r"\s+", " ", re.sub(r"https?://\S+", "", txt)).strip()[:120]
        
        # Messaggio MODIFICATO: aggiorno la registrazione esistente (es. aggiunto "BG" dopo l'invio)
        if is_edit:
            conn_e = None
            aggiornato = False
            link_cambiato = None   # (ora originale, link precedente) se l'articolo è stato sostituito
            try:
                conn_e = get_db_connection()
                ce = conn_e.cursor()
                try:
                    ce.execute("""SELECT link, creato_il FROM link_ricambio
                                  WHERE user_id = %s AND message_id = %s AND link IS NOT NULL
                                  ORDER BY id LIMIT 1""", (uid, msg_id))
                    prec = ce.fetchone()
                    if prec:
                        id_prec = re.search(r"/items/(\d+)", prec[0] or "")
                        id_ora = id_articoli_nel_messaggio(msg, txt)
                        # avviso solo se il messaggio ha ancora link Vinted e l'articolo di prima non c'è più
                        if id_prec and id_ora and id_prec.group(1) not in id_ora:
                            link_cambiato = (prec[1], prec[0])
                except Exception as e:
                    logging.exception(f"Errore controllo link modificato: {e}")
                ce.execute(
                    """UPDATE link_ricambio SET is_free = %s, vinted_username = %s, link = %s, testo = %s
                       WHERE user_id = %s AND message_id = %s AND (NOT is_free OR %s)""",
                    (voce["is_free"], voce["vinted_username"], link_trovato.group(0) if link_trovato else None,
                     testo_pulito, uid, msg_id, not bg_e_ricambio))
                aggiornato = ce.rowcount > 0
                if aggiornato and voce["vinted_username"] and not voce["is_free"]:
                    ce.execute("""
                        INSERT INTO rubrica_account (user_id, vinted_username, username, manuale)
                        VALUES (%s, %s, %s, FALSE)
                        ON CONFLICT (user_id, LOWER(vinted_username)) DO UPDATE
                        SET username = EXCLUDED.username, aggiornato_il = NOW()
                    """, (uid, voce["vinted_username"], voce["username"]))
                conn_e.commit()
                ce.close()
            except Exception as e:
                logging.exception(f"Errore aggiornamento messaggio modificato: {e}")
            finally:
                if conn_e is not None:
                    conn_e.close()
            if aggiornato and link_cambiato:
                try:
                    ora_orig = link_cambiato[0].astimezone(ROMA_TZ).strftime("%H:%M") if link_cambiato[0] else "?"
                    extra = [f"Vinted: {html_lib.escape(str(voce['vinted_username']))}"] if voce.get("vinted_username") else []
                    extra.append(f"link originale delle {ora_orig}")
                    nuovo = link_trovato.group(0) if link_trovato else "—"
                    await context.bot.send_message(
                        chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML", disable_web_page_preview=True,
                        text=(f"✏️ <b>Link modificato nel gruppo</b>\n"
                              f"• <b>{html_lib.escape(str(voce['username']))}</b> — " + ", ".join(extra) + "\n"
                              f"Prima: {html_lib.escape(link_cambiato[1])}\n"
                              f"Ora: {html_lib.escape(nuovo)}"))
                except Exception as e:
                    logging.exception(f"Errore avviso link modificato: {e}")
            if aggiornato:
                for v in mappa_gioco_flash.get(uid, []):
                    if v.get("message_id") == msg_id:
                        v["is_free"] = voce["is_free"]
                        v["vinted_username"] = voce["vinted_username"]
                return
        
        mappa_gioco_flash.setdefault(uid, []).append(voce)
        
        # Registro persistente per /ricambio (non viene svuotato da /win)
        conn_r = None
        try:
            conn_r = get_db_connection()
            cr = conn_r.cursor()
            cr.execute(
                "INSERT INTO link_ricambio (user_id, username, is_free, is_admin, vinted_username, link, testo, message_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (uid, voce["username"], voce["is_free"], is_admin, voce["vinted_username"],
                 link_trovato.group(0) if link_trovato else None, testo_pulito, msg_id))
            if voce["vinted_username"] and not voce["is_free"]:
                cr.execute("""
                    INSERT INTO rubrica_account (user_id, vinted_username, username, manuale)
                    VALUES (%s, %s, %s, FALSE)
                    ON CONFLICT (user_id, LOWER(vinted_username)) DO UPDATE
                    SET username = EXCLUDED.username, aggiornato_il = NOW()
                """, (uid, voce["vinted_username"], voce["username"]))
            if bg_e_ricambio:
                # stesso messaggio con 2 link, uno BG: aggiungo la riga BG oltre a quella del ricambio
                cr.execute(
                    "INSERT INTO link_ricambio (user_id, username, is_free, is_admin, vinted_username, link, testo, message_id) VALUES (%s,%s,TRUE,%s,%s,%s,%s,%s)",
                    (uid, voce["username"], is_admin, voce["vinted_username"],
                     link_trovato.group(0) if link_trovato else None, testo_pulito, msg_id))
            cr.execute("DELETE FROM link_ricambio WHERE creato_il < NOW() - INTERVAL '2 days'")
            conn_r.commit()
            cr.close()
        except Exception as e:
            logging.exception(f"Errore scrittura link_ricambio: {e}")
        finally:
            if conn_r is not None:
                conn_r.close()
        
        # Gli admin non vengono scritti su DB (non partecipano a /venduto o all'estrazione):
        # restano tracciati solo in memoria, per la lista "da ricambiare".
        if is_admin:
            return
        
        is_media = bool(msg and (msg.photo or msg.document))
        if (txt and not txt.startswith("/")) or is_media:
            conn = None
            try:
                conn = get_db_connection()
                c = conn.cursor()
                c.execute("""
                    INSERT INTO utenti (user_id, username, attivo, ultimo_link) 
                    VALUES (%s, %s, 1, NOW()) 
                    ON CONFLICT (user_id) DO UPDATE 
                    SET username = EXCLUDED.username, attivo = 1, ultimo_link = NOW()
                """, (uid, un))
                c.execute("INSERT INTO link_log (user_id, timestamp) VALUES (%s, NOW())", (uid,))
                conn.commit()
                c.close()
            except Exception as e:
                logging.exception(f"Errore scrittura Supabase in traccia_attivita: {e}")
            finally:
                if conn is not None:
                    conn.close()

# RESOCONTO AUTOMATICO DELLE VENDITE: ogni volta che i /venduto di oggi arrivano a 5, 10, 15... il bot pubblica
# nel gruppo la lista di chi ha venduto (come /urna, ma da solo). Esce fuori dai boost, mai in mezzo a un turno.
RESOCONTO_VENDITE_OGNI = 5
IMMAGINE_RESOCONTO_VENDITE = "lista_venduto.jpg"   # la stessa foto di /urna; se manca esce solo il testo
resoconto_vendite_fatto = {}   # giorno -> ultimo multiplo già pubblicato (evita doppioni)
GIORNI_IT = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
MESI_IT = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto",
           "settembre", "ottobre", "novembre", "dicembre"]

def vendite_di_oggi():
    """(righe, totale): righe = [(nome, vendite)] in ordine di arrivo; totale = somma dei /venduto di oggi."""
    conn = get_db_connection()
    try:
        c = conn.cursor(cursor_factory=DictCursor)
        c.execute("SELECT username, first_name, tickets FROM utenti WHERE giorno_vendita = %s AND tickets > 0 ORDER BY primo_venduto ASC",
                  (giorno_italiano(),))
        righe = [((r['first_name'] or r['username'] or "Utente"), int(r['tickets'])) for r in c.fetchall()]
        c.close()
    finally:
        conn.close()
    return righe, sum(n for _, n in righe)

def testi_resoconto_vendite(righe, totale):
    """Costruisce il messaggio (spezzato in più parti se supera il limite di Telegram)."""
    adesso = datetime.now(ROMA_TZ)
    data = f"{GIORNI_IT[adesso.weekday()]} {adesso.day} {MESI_IT[adesso.month - 1]}"
    hw = halloween_attivo()
    icona = "🎃" if hw else "🛍"
    titolo = "📜 <b>LISTA VENDITE DI OGGI</b> 📜"
    testa = (f"{titolo}\n\n({data})\n"
             f"{'🦇' if hw else '🎉'} <b>{totale} VENDITE</b> {'🦇' if hw else '🎉'}\n\n")
    coda = ("\n\n🍀 Hai venduto anche tu grazie ai nostri boost? Scrivi <code>/venduto</code>\n\n"
            "<b>SVinted BOOSTGRATIS</b> 💰")
    righe_txt = []
    for nome, n in righe:
        nome = html_lib.escape(str(nome))
        righe_txt.append(f"{nome} <b>{n}</b> {icona * min(n, 8)}")
    parti, corrente = [], testa
    for r in righe_txt:
        if len(corrente) + len(r) + len(coda) > 3800:
            parti.append(corrente.rstrip())
            corrente = ""
        corrente += r + "\n"
    parti.append(corrente.rstrip() + coda)
    return parti

async def invia_resoconto_vendite(bot, giorno, soglia):
    """Aspetta la fine di un eventuale boost, poi pubblica la lista aggiornata."""
    try:
        for _ in range(14):                       # al massimo ~14 minuti: basta per far passare un boost
            if not dentro_finestra_no_promo():
                break
            await asyncio.sleep(60)
        if dentro_finestra_no_promo():
            logging.info("Resoconto vendite saltato: ancora dentro un boost dopo l'attesa")
            return                                # ci sarà il prossimo (al multiplo di 5 successivo)
        if giorno_italiano() != giorno:
            return                                # nel frattempo è cambiato giorno: niente
        righe, totale = vendite_di_oggi()
        if not righe:
            return
        parti = testi_resoconto_vendite(righe, totale)
        # Con la foto: se la lista sta nella didascalia (max 1024 caratteri) va tutto insieme,
        # altrimenti prima la foto e subito dopo la lista come messaggio.
        if os.path.exists(IMMAGINE_RESOCONTO_VENDITE):
            with open(IMMAGINE_RESOCONTO_VENDITE, "rb") as f:
                if len(parti) == 1 and len(parti[0]) <= 1024:
                    await bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=parti[0], parse_mode="HTML")
                    parti = []
                else:
                    await bot.send_photo(chat_id=ID_GRUPPO, photo=f)
        for parte in parti:
            await bot.send_message(chat_id=ID_GRUPPO, text=parte, parse_mode="HTML")
        logging.info(f"Resoconto vendite pubblicato: {totale} vendite, {len(righe)} persone (soglia {soglia})")
    except Exception as e:
        logging.exception(f"Errore resoconto vendite: {e}")

# REGISTRAZIONE BIGLIETTI CON STRUTTURA TEMPORALE CLOUD (CON VERIFICA LOG NOTA 4)
async def comando_venduto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO: return
    if not update.effective_user: return
    uid = update.effective_user.id
    un = update.effective_user.username or update.effective_user.first_name or "Utente"
    nome_battesimo = update.effective_user.first_name or un
    
    is_admin = await verifica_se_admin(context.bot, uid, un)
    if is_admin: return
    
    oggi = giorno_italiano()
    visualizza_nome = f"@{un}" if update.effective_user.username else f"<b>{un}</b>"
    
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            INSERT INTO utenti (user_id, username, first_name, tickets, attivo, giorno_vendita, primo_venduto)
            VALUES (%s, %s, %s, 1, 1, %s, NOW())
            ON CONFLICT (user_id) DO UPDATE 
            SET username = EXCLUDED.username,
                first_name = EXCLUDED.first_name,
                tickets = CASE 
                    WHEN utenti.giorno_vendita = EXCLUDED.giorno_vendita THEN utenti.tickets + 1
                    ELSE 1
                END,
                attivo = 1,
                giorno_vendita = EXCLUDED.giorno_vendita,
                primo_venduto = CASE
                    WHEN utenti.giorno_vendita = EXCLUDED.giorno_vendita THEN utenti.primo_venduto
                    ELSE NOW()
                END
        """, (uid, un, nome_battesimo, oggi))
        conn.commit()
        c.close()
        
        # 🎯 FIX LOG NOTA 4: Traccia chiaramente la riuscita del salvataggio su PostgreSQL
        logging.info(f"Vendita salvata su PostgreSQL: user_id={uid}, username={un}, data={oggi}")
    except Exception as e:
        logging.exception(f"Errore database cloud nel comando /venduto per {un}: {e}")
    finally:
        if conn is not None:
            conn.close()
    
    t = (
        f"💸 <b>SVINTED BOOST - NOTIFICA VENDITA</b> 💸\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Utente:</b> {visualizza_nome}\n"
        f"🟩 <b>Stato:</b> Vendita registrata!\n\n"
        f"🎫 <i>Sei inserito nell'urna per l'estrazione di domani. Rimani attivo!</i>"
    )
    try:
        if os.path.exists(immagine_venduto()):
            with open(immagine_venduto(), "rb") as f:
                await context.bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=t, parse_mode="HTML")
        else:
            await update.effective_message.reply_text(t, parse_mode="HTML")
    except Exception as e:
        logging.exception(f"Errore invio notifica/foto in /venduto: {e}")

    # Ogni 5 vendite del giorno (5, 10, 15...) parte il resoconto automatico nel gruppo
    try:
        _, totale_v = vendite_di_oggi()
        if (totale_v >= RESOCONTO_VENDITE_OGNI and totale_v % RESOCONTO_VENDITE_OGNI == 0
                and resoconto_vendite_fatto.get(oggi, 0) < totale_v):
            resoconto_vendite_fatto[oggi] = totale_v
            asyncio.create_task(invia_resoconto_vendite(context.bot, oggi, totale_v))
    except Exception as e:
        logging.exception(f"Errore controllo soglia resoconto vendite: {e}")

async def comando_forza_venduto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    utente_attuale = update.effective_user.username or ""
    if utente_attuale.lower().replace("@", "") != USERNAME_ADMIN.lower().replace("@", ""): return
    if not context.args:
        await update.effective_message.reply_text("⚠️ Specifica lo username dell'utente!", parse_mode="HTML")
        return
        
    argomenti = list(context.args)
    giorno_vendita = giorno_italiano(-1)
    
    if argomenti and argomenti[-1].lower() == "ieri":
        giorno_vendita = giorno_italiano(-1)
        argomenti.pop()
        
    un = " ".join(argomenti).replace("@", "").strip()
    id_normalizzato = int(hashlib.sha256(un.lower().encode()).hexdigest()[:12], 16)
    
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            INSERT INTO utenti (user_id, username, tickets, attivo, giorno_vendita)
            VALUES (%s, %s, 1, 1, %s)
            ON CONFLICT (user_id) DO UPDATE 
            SET username = EXCLUDED.username,
                tickets = utenti.tickets + 1,
                attivo = 1,
                giorno_vendita = EXCLUDED.giorno_vendita
        """, (id_normalizzato, un, giorno_vendita))
        conn.commit()
        c.close()
        
        # 🎯 FIX LOG NOTA 4: Traccia il log anche per il comando forzato
        logging.info(f"Vendita forzata salvata su PostgreSQL: user_id={id_normalizzato}, username={un}, data={giorno_vendita}")
    except Exception as e:
        logging.exception(f"Errore database cloud nel comando /forzavenduto per {un}: {e}")
    finally:
        if conn is not None:
            conn.close()
    
    t = (
        f"🔥 <b>SVINTED BOOST - NOTIFICA VENDITA (FORZATA)</b> 🔥\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Utente:</b> @{un}\n"
        f"👑 <b>Stato:</b> Vendita manuale assegnata al giorno <code>{giorno_vendita}</code>\n\n"
        f"🎫 <i>Sei inserito nell'urna per l'estrazione di domani. Rimani attivo!</i>"
    )
    try:
        if os.path.exists(immagine_venduto()):
            with open(immagine_venduto(), "rb") as f:
                await context.bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=t, parse_mode="HTML")
        else:
            await update.effective_message.reply_text(t, parse_mode="HTML")
    except Exception as e:
        logging.exception(f"Errore invio notifica/foto in /forzavenduto: {e}")
# GESTIONE ESTRAZIONE GIOCO FLASH DEL TURNI WIN (GRAFICA COMPATTA CORRETTA)
async def comando_win_estrai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global mappa_gioco_flash, registro_vincitori_flash
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO: return
    if not update.effective_user: return
    
    uid_esecutore = update.effective_user.id
    un_esecutore = update.effective_user.username or ""
    
    is_esecutore_admin = await verifica_se_admin(context.bot, uid_esecutore, un_esecutore)
    if not is_esecutore_admin:
        logging.warning(f"Tentativo non autorizzato di /win da parte dell'utente {uid_esecutore} (@{un_esecutore})")
        return

    ora_ora = datetime.now(ROMA_TZ)
    limite_10_min = ora_ora - timedelta(minutes=10)

    # Recupero: /win 13:00 (o /win 13.00, /win 13) se ti sei scordata di farlo subito.
    # Legge i link del boost di quell'orario (da 3 minuti prima a 8 dopo), non più "gli ultimi 10 minuti".
    finestra_da, finestra_a = limite_10_min, ora_ora + timedelta(minutes=1)
    recupero = False
    if context.args:
        m_ora = re.fullmatch(r"(\d{1,2})(?:[:.]?(\d{2}))?", context.args[0].strip())
        if not m_ora or int(m_ora.group(1)) > 23 or int(m_ora.group(2) or 0) > 59:
            await update.effective_message.reply_text("Scrivi l'orario del boost così: <code>/win 13:00</code>", parse_mode="HTML")
            return
        boost = ora_ora.replace(hour=int(m_ora.group(1)), minute=int(m_ora.group(2) or 0), second=0, microsecond=0)
        if boost > ora_ora:
            boost -= timedelta(days=1)
        if ora_ora - boost > timedelta(hours=6):
            await update.effective_message.reply_text("⚠️ Quel boost è di più di 6 ore fa: il recupero vale solo per le ultime 6 ore.")
            return
        finestra_da, finestra_a = boost - timedelta(minutes=3), boost + timedelta(minutes=8)
        limite_10_min = finestra_da
        recupero = True
        await update.effective_message.reply_text(f"🔁 Recupero del boost delle {boost.strftime('%H:%M')}: leggo i link tra le {finestra_da.strftime('%H:%M')} e le {finestra_a.strftime('%H:%M')}.")

    # Partecipanti reali = non admin con almeno un link non-BG negli ultimi 10 minuti
    reali = {}
    for uid, voci in ({} if recupero else mappa_gioco_flash).items():
        recenti = [v for v in voci if v.get("orario", ora_ora) >= limite_10_min]
        if not recenti:
            continue
        non_free = [v for v in recenti if not v["is_free"]]
        if non_free and not any(v.get("is_admin") for v in recenti):
            reali[uid] = non_free[-1]["username"]
    # I link sono salvati anche su Supabase: li leggo da lì, così se il bot si è riavviato
    # durante il gioco (es. un deploy) non si perde nessun partecipante.
    esclusi_admin, esclusi_bg, admin_ricambiano = set(), set(), set()
    try:
        conn_p = get_db_connection()
        try:
            cp = conn_p.cursor()
            cp.execute("""
                SELECT user_id,
                       (ARRAY_AGG(username ORDER BY creato_il DESC))[1],
                       BOOL_OR(is_admin), BOOL_OR(NOT is_free)
                FROM link_ricambio
                WHERE creato_il >= %s AND creato_il <= %s
                GROUP BY user_id
            """, (finestra_da, finestra_a))
            for uid_db, un_db, adm_db, non_free_db in cp.fetchall():
                if adm_db:
                    # gli admin non vincono mai; se hanno messo un link normale (ricambiano) contano nel totale
                    reali.pop(uid_db, None)
                    (admin_ricambiano if non_free_db else esclusi_admin).add(uid_db)
                elif not non_free_db:
                    esclusi_bg.add(uid_db)
                elif uid_db not in reali:
                    reali[uid_db] = un_db
            cp.close()
        finally:
            conn_p.close()
    except Exception as e:
        logging.exception(f"/win: lettura partecipanti da Supabase fallita, uso solo la memoria: {e}")
    tot = len(reali) + len(admin_ricambiano)  # chi può vincere + admin che ricambiano
    n_previsti = 0 if tot == 0 or (halloween_attivo() and tot < 10) else max(1, tot // 10)
    # niente più messaggio nel gruppo admin: il conteggio resta solo nei log
    logging.info(f"/win: {tot} partecipanti validi, {n_previsti} vincitori previsti "
                 f"(admin che ricambiano: {len(admin_ricambiano)}, admin solo BG: {len(esclusi_admin)}, utenti solo BG: {len(esclusi_bg)})")
    
    if tot == 0:
        await update.effective_message.reply_text("❌ <b>Nessun link in quel boost.</b>" if recupero else "❌ <b>Nessun link nei 10 min.</b>", parse_mode="HTML")
        return
    
    # 🎃 Halloween: sotto i 10 partecipanti niente BG → scherzetto!
    if halloween_attivo() and tot < 10:
        await invia_scherzetto(context.bot, ID_GRUPPO, tot)
        if not recupero: mappa_gioco_flash.clear()
        return
        
    # Supabase è la fonte persistente: il blocco vale per tutta la giornata
    # e comprende sia le vincite flash sia quelle dell'estrazione vendite.
    # I vincitori precedenti contano nel numero di partecipanti ma non possono rivincere.
    conn_vincite = get_db_connection()
    try:
        vincitori_oggi = vincitori_del_giorno(conn_vincite, giorno_italiano())
        validi = [(uid, un) for uid, un in reali.items() if uid not in vincitori_oggi]

        num = max(1, tot // 10)
        if not validi:
            await context.bot.send_message(chat_id=ID_GRUPPO, text=f"🔒 <b>GIOCO CHIUSO</b>\nIscritti reali: <b>{tot}</b>\n\n⚠️ <i>Tutti i validi hanno già vinto oggi o hanno BG.</i>", parse_mode="HTML")
            if not recupero: mappa_gioco_flash.clear()
            return

        # Prenotazione atomica tramite PRIMARY KEY (giorno, user_id).
        num = min(num, len(validi))
        estratti_coppie = []
        recenti_flash = vincitori_flash_recenti(conn_vincite, 7)
        for uid, un in ordina_candidati_win(validi, recenti_flash):
            if len(estratti_coppie) >= num:
                break
            if registra_vincita_giornaliera(conn_vincite, uid, un.lstrip('@'), 'flash'):
                estratti_coppie.append((uid, un))
    finally:
        conn_vincite.close()

    if not estratti_coppie:
        await context.bot.send_message(chat_id=ID_GRUPPO, text="🔒 <b>GIOCO CHIUSO</b>\nTutti i partecipanti validi hanno già vinto oggi.", parse_mode="HTML")
        if not recupero: mappa_gioco_flash.clear()
        return

    txt_v = ", ".join([f"<b>{un}</b>" for uid, un in estratti_coppie])
    
    # 🎯 CORREZIONE: Sistemata la parola "mettere" senza refusi di digitazione
    t = (
        f"🚀 {txt_v}\n\n"
        f"<b>Pubblica il TUO LINK ARTICOLO</b>\n\n"
        f"👗👠👖👚👟👔👞🧥👢👙👡\n\n"
        f"-scrivendo <u>BOOST GRATIS</u> e nome Vinted-\n\n"
        f"<i><u>solo in un</u></i>\n"
        f"<b>BOOST ARTICOLO</b> ❤️\n"
        f"<u>(normale da 1 articolo non per altri tipi di Boost)</u>\n\n"
        f"<i>dovrai usarlo entro oggi, senza ricambiare ❤️ su Vinted</i>\n\n"
        f"❌ <i>Link diversi da articolo saranno cancellati.</i>\n"
        f"➔N.B. Puoi mettere anche 2 link, uno gratis e uno con cui ricambi"
    )
    
    # 🎃 Durante Halloween il vincitore riceve il "dolcetto del boost" con foto a tema
    foto_win = "gioco.jpg"
    if BOOST_NATALE_DAL <= giorno_italiano() <= BOOST_NATALE_AL and os.path.exists("natale_win.jpg"):
        foto_win = "natale_win.jpg"   # 🎄 foto natalizia "Hai vinto 1 boost gratis"
    if halloween_attivo():
        t = "🎃🍬 <b>DOLCETTO DEL BOOST!</b> 🍬🎃\n\n" + t
        if os.path.exists("halloween_win.jpg"):
            foto_win = "halloween_win.jpg"
    
    invio_successo = False
    try:
        if os.path.exists(foto_win):
            with open(foto_win, "rb") as f:
                await context.bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=t, parse_mode="HTML")
        else:
            await context.bot.send_message(chat_id=ID_GRUPPO, text=t, parse_mode="HTML")
        invio_successo = True
    except Exception as e:
        logging.exception(f"Errore invio foto/testo nel gruppo principale: {e}")
            
    if invio_successo:
        for uid, un in estratti_coppie:
            try:
                msg_adm = await context.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"{un} BG")
                await context.bot.pin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=msg_adm.message_id, disable_notification=True)
                registra_pin_bg(msg_adm.message_id, 'flash')
                
                await asyncio.sleep(0.1)
                try:
                    id_messaggio_servizio = msg_adm.message_id + 1
                    await context.bot.delete_message(chat_id=ID_GRUPPO_ADMIN, message_id=id_messaggio_servizio)
                except Exception as e_del:
                    logging.info(f"Impossibile eliminare notifica di servizio (tentativo ignorato): {e_del}")
            except Exception as e_adm:
                logging.exception(f"Errore notifica nel gruppo admin per {un}: {e_adm}")
        if not recupero: mappa_gioco_flash.clear()
    else:
        logging.warning("Invio principale fallito: partecipanti mantenuti per un nuovo tentativo.")

async def comando_estrai_manuale(update: Update, context: ContextTypes.DEFAULT_TYPE):
    utente_attuale = update.effective_user.username or ""
    if utente_attuale.lower().replace("@", "") != USERNAME_ADMIN.lower().replace("@", ""): return
    class DummyApp:
        def __init__(self, bot): self.bot = bot
    await task_lotteria_mattutina(DummyApp(context.bot))

# Legge chi ha pubblicato link (non BG) negli ultimi N minuti, nell'ordine in cui li ha pubblicati.
# Restituisce righe: (username, is_admin, nomi_rilevati, ultimo_testo, nomi_rubrica, primo_link, link_articolo)
# Con solo_bg=True restituisce invece chi ha pubblicato SOLO link BG (ricevono i like ma non ricambiano).
def leggi_partecipanti(minuti, solo_bg=False, tutti_bg=False):
    """Normale: chi ha almeno un link da ricambiare. solo_bg: chi ha scritto solo BG.
    tutti_bg: chiunque abbia almeno un link BG, anche chi ha anche un altro link con cui ricambia."""
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            SELECT (ARRAY_AGG(l.username ORDER BY l.creato_il DESC))[1] AS username,
                   BOOL_OR(l.is_admin) AS is_admin,
                   ARRAY_REMOVE(ARRAY_AGG(DISTINCT l.vinted_username), NULL) AS rilevati,
                   (ARRAY_AGG(l.testo ORDER BY l.creato_il DESC))[1] AS testo,
                   (SELECT ARRAY_AGG(r.vinted_username ORDER BY r.aggiornato_il DESC)
                      FROM rubrica_account r WHERE r.user_id = l.user_id) AS rubrica,
                   MIN(l.creato_il) AS primo_link,
                   (ARRAY_AGG(l.link ORDER BY l.creato_il) FILTER (WHERE l.link IS NOT NULL AND {filtro_link}))[1] AS link
            FROM link_ricambio l
            WHERE l.creato_il >= NOW() - (%s * INTERVAL '1 minute')
            GROUP BY l.user_id
            HAVING {condizione}
            ORDER BY MIN(l.creato_il)
        """.format(condizione="BOOL_OR(l.is_free) = TRUE" if tutti_bg else "BOOL_OR(NOT l.is_free) = " + ("FALSE" if solo_bg else "TRUE"),
                   filtro_link="l.is_free" if (tutti_bg or solo_bg) else "NOT l.is_free"),
            (minuti,))
        righe = c.fetchall()
        c.close()
        return righe
    finally:
        if conn is not None:
            conn.close()

# ================= 🎃 HALLOWEEN: dolcetto, scherzetto, classifica =================
def testo_scherzetto(tot):
    return (
        "👻🎃 <b>SCHERZETTO!</b> 🎃👻\n\n"
        f"Questo boost si è fermato a <b>{tot} partecipant{'e' if tot == 1 else 'i'}</b>… "
        "ne servivano almeno <b>10</b> per estrarre il dolcetto 🍬\n"
        "😈 Niente BG questa volta!\n\n"
        "🎃 Al prossimo boost portate amici e amiche: più siamo, più dolcetti si vincono!\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )

def testo_dolcetto(nome, n_boost):
    return (
        "🎃🍬 <b>DOLCETTO DI HALLOWEEN!</b> 🍬🎃\n\n"
        f"👑 <b>{nome}</b>, sei stato l'utente <b>più attivo di ieri</b> nei boost del gruppo "
        f"({n_boost} boost)!\n\n"
        "🎁 Il tuo dolcetto è un <b>BOOST GRATIS</b>, da usare <b>entro oggi</b> "
        "in un qualsiasi <b>BOOST ARTICOLO</b> della giornata.\n"
        "✍️ Scrivi <b>BG</b> accanto al tuo link e non dovrai ricambiare ❤️\n\n"
        "👻 E per gli altri… oggi si gioca di nuovo: domani il dolcetto potrebbe essere vostro!\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )

async def invia_foto_o_testo(bot, chat_id, immagine, testo):
    if os.path.exists(immagine):
        with open(immagine, "rb") as f:
            return await bot.send_photo(chat_id=chat_id, photo=f, caption=testo, parse_mode="HTML")
    return await bot.send_message(chat_id=chat_id, text=testo, parse_mode="HTML")

async def invia_scherzetto(bot, chat_id, tot):
    try:
        await invia_foto_o_testo(bot, chat_id, "halloween_scherzetto.jpg", testo_scherzetto(tot))
    except Exception as e:
        logging.exception(f"Errore invio scherzetto: {e}")

def classifica_attivi(giorno):
    """Utenti (non admin) ordinati per numero di boost a cui hanno partecipato in quel giorno.
    Più link nello stesso boost (a meno di 20 minuti l'uno dall'altro) contano una volta sola;
    i link solo BG non contano. Restituisce [(user_id, username, n_boost)]."""
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""
            SELECT user_id, username, creato_il, is_admin
            FROM link_ricambio
            WHERE is_free = FALSE
              AND (creato_il AT TIME ZONE 'Europe/Rome')::date = %s::date
            ORDER BY user_id, creato_il
        """, (giorno,))
        righe = c.fetchall()
        c.close()
    finally:
        if conn is not None:
            conn.close()
    per_utente = {}
    for uid, un, quando, adm in righe:
        u = per_utente.setdefault(uid, {"nome": un, "boost": 0, "ultimo": None, "admin": False})
        u["nome"] = un or u["nome"]
        u["admin"] = u["admin"] or bool(adm)
        if u["ultimo"] is None or quando - u["ultimo"] > timedelta(minutes=20):
            u["boost"] += 1
        u["ultimo"] = quando
    elenco = [(uid, u["nome"], u["boost"]) for uid, u in per_utente.items() if not u["admin"] and u["boost"] > 0]
    random.shuffle(elenco)  # a parità di boost decide la sorte
    elenco.sort(key=lambda x: x[2], reverse=True)
    return elenco

def nome_visibile(username):
    un = (username or "").strip()
    return html_lib.escape(un if un.startswith("@") or not un else un)

async def task_dolcetto_halloween(app):
    oggi, ieri = giorno_italiano(), giorno_italiano(-1)
    if not (halloween_attivo(oggi) and halloween_attivo(ieri)):
        return
    conn = None
    try:
        classifica = classifica_attivi(ieri)
        if not classifica:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text="🎃 Dolcetto: nessun partecipante ai boost ieri, nessun BG assegnato.")
            return
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT 1 FROM vincite_giornaliere WHERE giorno = %s AND tipo = 'dolcetto'", (oggi,))
        if c.fetchone():
            c.close()
            logging.info("Dolcetto già assegnato oggi: salto")
            return
        c.close()
        vincitore = None
        for uid, un, n in classifica:
            if registra_vincita_giornaliera(conn, uid, (un or "").lstrip("@"), 'dolcetto'):
                vincitore = (uid, un, n)
                break
        if not vincitore:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text="🎃 Dolcetto: tutti i più attivi hanno già vinto oggi, nessun BG assegnato.")
            return
        _, un, n = vincitore
        await invia_foto_o_testo(app.bot, ID_GRUPPO, "halloween_dolcetto.jpg", testo_dolcetto(nome_visibile(un), n))
        msg_adm = await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"{un} BG (dolcetto 🎃)")
        await app.bot.pin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=msg_adm.message_id, disable_notification=True)
        registra_pin_bg(msg_adm.message_id, 'dolcetto')
        top = "\n".join(f"{i}. {nome_visibile(u)} — {k} boost" for i, (_, u, k) in enumerate(classifica[:5], 1))
        await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"🎃 <b>Classifica attivi di ieri</b>\n{top}", parse_mode="HTML")
    except Exception as e:
        logging.exception(f"Errore dolcetto Halloween: {e}")
    finally:
        if conn is not None:
            conn.close()

# ================= 🎄 CALENDARIO DELL'AVVENTO (temporaneo) =================
# Ogni mattina alle 7:35, dal 1° al 24 dicembre: un BOOST GRATIS estratto a sorte tra chi ha partecipato
# ai boost il giorno prima. Non può vincere chi ieri ha vinto un BG di qualsiasi tipo (flash, vendite, calendario),
# né chi ha già vinto il calendario negli ultimi 7 giorni. Gli admin non partecipano.
# Si accende e si spegne da solo in base alle date.
AVVENTO_DAL = "2026-12-01"
AVVENTO_AL = "2026-12-24"
AVVENTO_GIORNI_PAUSA = 7

def avvento_attivo(giorno=None):
    giorno = giorno or giorno_italiano()
    return AVVENTO_DAL <= giorno <= AVVENTO_AL

def numero_casella_avvento(giorno=None):
    giorno = giorno or giorno_italiano()
    return int(giorno[8:10])

def testo_avvento(nome, casella):
    return (
        f"🎄✨ <b>CALENDARIO DELL'AVVENTO — CASELLA {casella}</b> ✨🎄\n\n"
        f"🎁 Oggi la casella si apre per <b>{nome}</b>, estratto tra chi ha partecipato ai boost di ieri!\n\n"
        "🎅 Il premio è un <b>BOOST GRATIS</b>, da usare <b>entro oggi</b> "
        "in un qualsiasi <b>BOOST ARTICOLO</b> della giornata.\n"
        "✍️ Scrivi <b>BG</b> accanto al tuo link e non dovrai ricambiare ❤️\n\n"
        "⭐ Ogni giorno una nuova casella: partecipa ai boost e domani potresti essere tu!\n\n"
        "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
    )

def scegli_vincitore_avvento(conn, oggi, ieri, classifica):
    """Ritorna (vincitore o None, ammessi, esclusi). vincitore = (uid, username, n_boost).
    Non scrive niente: la registrazione della vincita la fa chi chiama."""
    vinto_ieri = vincitori_del_giorno(conn, ieri)
    vinto_oggi = vincitori_del_giorno(conn, oggi)
    c = conn.cursor()
    c.execute("SELECT DISTINCT user_id FROM vincite_giornaliere WHERE tipo = 'avvento' AND giorno >= %s AND giorno < %s",
              (giorno_italiano(-AVVENTO_GIORNI_PAUSA), oggi))
    vinto_avvento = {r[0] for r in c.fetchall()}
    c.close()
    ammessi, esclusi = [], []
    for uid, un, n in classifica:
        nome = nome_visibile(un)
        if uid in vinto_oggi:
            esclusi.append(f"{nome}: ha già vinto oggi")
        elif uid in vinto_ieri:
            esclusi.append(f"{nome}: ha vinto un BG ieri")
        elif uid in vinto_avvento:
            esclusi.append(f"{nome}: ha vinto il calendario negli ultimi {AVVENTO_GIORNI_PAUSA} giorni")
        else:
            ammessi.append((uid, un, n))
    random.shuffle(ammessi)
    return (ammessi[0] if ammessi else None), ammessi, esclusi

TESTO_CHIUSURA_AVVENTO = (
    "🎄✨ <b>GRAZIE DI AVER APERTO CON NOI TUTTE LE CASELLE!</b> ✨🎄\n\n"
    "Con la casella di oggi si chiude il <b>Calendario dell'Avvento</b> di SVinted BOOSTGRATIS 🎅\n\n"
    "Grazie a tutte e a tutti per aver partecipato ai boost, scambiato i like e reso il gruppo così bello in questo mese 💙\n\n"
    "❄️ Durante le vacanze di Natale, <b>dal 23 dicembre al 6 gennaio</b>, ci saranno solo i <b>BOOST FLASH</b>: "
    "tenete d'occhio il gruppo per gli orari!\n"
    "🎁 I <b>BG vendite</b> del mattino continuano come sempre.\n\n"
    "Tantissimi auguri di <b>Buon Natale</b> e felici feste da tutto il Team! 🎄⭐\n\n"
    "<b>Team SVinted BOOSTGRATIS</b> 🛍📦💰"
)

# Messaggio di chiusura: esce solo il giorno dell'ultima casella (AVVENTO_AL), 10 minuti dopo l'estrazione.
async def task_chiusura_avvento(app):
    if giorno_italiano() != AVVENTO_AL:
        return
    try:
        await invia_foto_o_testo(app.bot, ID_GRUPPO, "natale_promo.jpg", TESTO_CHIUSURA_AVVENTO)
    except Exception as e:
        logging.exception(f"Errore messaggio di chiusura del calendario: {e}")


async def task_calendario_avvento(app):
    oggi, ieri = giorno_italiano(), giorno_italiano(-1)
    if not avvento_attivo(oggi):
        return
    conn = None
    try:
        classifica = classifica_attivi(ieri)
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT 1 FROM vincite_giornaliere WHERE giorno = %s AND tipo = 'avvento'", (oggi,))
        gia = c.fetchone()
        c.close()
        if gia:
            logging.info("Calendario dell'Avvento già assegnato oggi: salto")
            return
        if not classifica:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text="🎄 Calendario: nessun partecipante ai boost ieri, casella non assegnata.")
            return
        vincitore, ammessi, esclusi = scegli_vincitore_avvento(conn, oggi, ieri, classifica)
        # registrazione atomica: se per un caso la vincita non si registra, provo con un altro ammesso
        scelto = None
        candidati = ([vincitore] if vincitore else []) + [a for a in ammessi if a != vincitore]
        for uid, un, n in candidati:
            if registra_vincita_giornaliera(conn, uid, (un or "").lstrip("@"), 'avvento'):
                scelto = (uid, un, n)
                break
        if not scelto:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN,
                text="🎄 Calendario: nessuno estraibile oggi (tutti hanno già vinto di recente), casella non assegnata.")
            return
        _, un, n = scelto
        casella = numero_casella_avvento(oggi)
        await invia_foto_o_testo(app.bot, ID_GRUPPO, "natale_avvento.jpg", testo_avvento(nome_visibile(un), casella))
        msg_adm = await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"{un} BG (calendario 🎄 casella {casella})")
        await app.bot.pin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=msg_adm.message_id, disable_notification=True)
        registra_pin_bg(msg_adm.message_id, 'avvento')
        riga = f"🎄 <b>Casella {casella}</b>: estratti tra {len(ammessi)} ammessi su {len(classifica)} partecipanti di ieri."
        await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=riga, parse_mode="HTML", disable_notification=True)
    except Exception as e:
        logging.exception(f"Errore calendario dell'Avvento: {e}")
    finally:
        if conn is not None:
            conn.close()

# /avvento (solo gruppo admin): stato e anteprima, senza estrarre né scrivere nel gruppo.
async def comando_avvento(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    oggi, ieri = giorno_italiano(), giorno_italiano(-1)
    stato = "🟢 ATTIVO" if avvento_attivo(oggi) else "⚪️ non attivo"
    testo = f"🎄 <b>Calendario dell'Avvento</b>: {stato} (dal {AVVENTO_DAL} al {AVVENTO_AL}, estrazione alle 7:35)\n"
    conn = None
    try:
        classifica = classifica_attivi(ieri)
        conn = get_db_connection()
        _, ammessi, esclusi = scegli_vincitore_avvento(conn, oggi, ieri, classifica)
        testo += f"\nPartecipanti di ieri: {len(classifica)}\n"
        testo += f"✅ <b>Ammessi ({len(ammessi)}):</b> " + (", ".join(nome_visibile(u) for _, u, _ in ammessi) or "nessuno")
        if esclusi:
            testo += "\n\n🚫 <b>Esclusi:</b>\n" + "\n".join("• " + x for x in esclusi)
        testo += "\n\nÈ un'anteprima: non è stato estratto nessuno."
    except Exception as e:
        testo += f"\n⚠️ Errore: {html_lib.escape(str(e))}"
    finally:
        if conn is not None:
            conn.close()
    await update.effective_message.reply_text(testo[:4000], parse_mode="HTML")
    if context.args and context.args[0].lower() == "prova":
        chat = update.effective_chat.id
        await invia_foto_o_testo(context.bot, chat, PROMO_NATALE["immagine"], PROMO_NATALE["testo"])
        await invia_foto_o_testo(context.bot, chat, "natale_avvento.jpg", testo_avvento("@nome", numero_casella_avvento()))
        await invia_foto_o_testo(context.bot, chat, "natale_bg_vendite.jpg", "🎁 (Anteprima immagine del BG vendite)")
        await invia_foto_o_testo(context.bot, chat, "natale_promo.jpg", "(Anteprima del messaggio di chiusura del 24 dicembre)\n\n" + TESTO_CHIUSURA_AVVENTO)


# /halloween (gruppo admin, solo admin): stato, classifica di oggi e di ieri, anteprima dei messaggi.
# Non assegna niente e non scrive nel gruppo principale.
# 🕷️ APPARIZIONI A SORPRESA (solo nel giorno di APPARIZIONI_GIORNO): un ragno, un pipistrello o un fantasma
# "attraversa" la chat (il messaggio viene modificato ogni secondo, spostando l'emoji da sinistra a destra)
# e poi sparisce da solo. Orari casuali ma fissi per quel giorno (stesso seme: un riavvio non li cambia),
# mai dentro o a ridosso di un boost.
APPARIZIONI_GIORNO = "2026-10-31"
APPARIZIONI_QUANTE = 30
MOSTRI = [
    ("🕷️", "Aaaah, un ragno! 🕸️"),
    ("🦇", "Un pipistrello! 💨"),
    ("👻", "Buuuu! 👻"),
    ("🕸️", "Occhio alla ragnatela!"),
    ("🧟", "Lo zombie dei boost! 🧠"),
]

VIDEO_APPARIZIONE = "halloween_spot.mp4"      # breve video muto, parte da solo; se manca si usa l'emoji che cammina
DIDASCALIA_VIDEO = "🎃 <b>Buon Halloween da SVinted BOOSTGRATIS!</b> 👻"

async def apparizione_video(bot, chat_id):
    msg = None
    try:
        with open(VIDEO_APPARIZIONE, "rb") as f:
            msg = await bot.send_animation(chat_id=chat_id, animation=f, caption=DIDASCALIA_VIDEO,
                                           parse_mode="HTML", disable_notification=True)
        await asyncio.sleep(12)      # il video dura 10 secondi
    except Exception as e:
        logging.warning(f"Apparizione video interrotta: {e}")
    finally:
        if msg is not None:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=msg.message_id)
            except Exception as e:
                logging.info(f"Apparizione video: impossibile cancellare il messaggio: {e}")

async def apparizione(bot, chat_id=None, controlla_finestra=True, con_video=False):
    """Fa passare un mostro nella chat e poi lo cancella. In caso di boost in corso non fa niente."""
    chat_id = chat_id or ID_GRUPPO
    if controlla_finestra and dentro_finestra_no_promo():
        logging.info("Apparizione saltata: boost in corso")
        return
    if con_video and os.path.exists(VIDEO_APPARIZIONE):
        return await apparizione_video(bot, chat_id)
    emoji, grido = random.choice(MOSTRI)
    passi = random.randint(6, 9)
    msg = None
    try:
        msg = await bot.send_message(chat_id=chat_id, text=emoji, disable_notification=True)
        for k in range(1, passi + 1):
            await asyncio.sleep(1.1)
            await bot.edit_message_text(chat_id=chat_id, message_id=msg.message_id, text="\u3000" * k + emoji)
        await asyncio.sleep(1.0)
        await bot.edit_message_text(chat_id=chat_id, message_id=msg.message_id, text=f"{emoji} {grido}")
        await asyncio.sleep(4)
    except Exception as e:
        logging.warning(f"Apparizione interrotta: {e}")
    finally:
        if msg is not None:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=msg.message_id)
            except Exception as e:
                logging.info(f"Apparizione: impossibile cancellare il messaggio: {e}")

def orari_apparizioni(giorno):
    """Orari casuali ma sempre uguali per lo stesso giorno, fuori dai boost."""
    rng = random.Random("apparizioni-" + giorno)
    d = datetime.strptime(giorno, "%Y-%m-%d")
    candidati = []
    for minuto in range(8 * 60 + 30, 22 * 60 + 30):
        quando = d.replace(hour=minuto // 60, minute=minuto % 60)
        t = ROMA_TZ.localize(quando) if hasattr(ROMA_TZ, "localize") else quando.replace(tzinfo=ROMA_TZ)
        if not dentro_finestra_no_promo(t) and not dentro_finestra_no_promo(t + timedelta(minutes=3)):
            candidati.append(t)
    scelti = []
    rng.shuffle(candidati)
    for t in candidati:
        if all(abs((t - x).total_seconds()) >= 15 * 60 for x in scelti):
            scelti.append(t)
        if len(scelti) >= APPARIZIONI_QUANTE:
            break
    return sorted(scelti)

def pianifica_apparizioni(app):
    if scheduler_globale is None or giorno_italiano() != APPARIZIONI_GIORNO:
        return
    adesso = datetime.now(ROMA_TZ)
    for i, t in enumerate(orari_apparizioni(APPARIZIONI_GIORNO)):
        if t <= adesso:
            continue
        scheduler_globale.add_job(apparizione, 'date', run_date=t, args=[app.bot, None, True, i % 8 == 4],
                                  id=f"apparizione_{APPARIZIONI_GIORNO}_{i}", replace_existing=True, misfire_grace_time=120)
    logging.info(f"Apparizioni pianificate: {[t.strftime('%H:%M') for t in orari_apparizioni(APPARIZIONI_GIORNO) if t > adesso]}")

async def comando_halloween(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    if context.args and context.args[0].lower() == "ragno":
        await apparizione(context.bot, chat_id=update.effective_chat.id, controlla_finestra=False)
        return
    if context.args and context.args[0].lower() == "video":
        if not os.path.exists(VIDEO_APPARIZIONE):
            await update.effective_message.reply_text(f"⚠️ {VIDEO_APPARIZIONE} non trovato su GitHub: le apparizioni useranno solo l'emoji.")
            return
        await apparizione(context.bot, chat_id=update.effective_chat.id, controlla_finestra=False, con_video=True)
        return
    stato = "🟢 ATTIVO" if halloween_attivo() else "⚪️ non attivo"
    righe = [f"🎃 <b>Modalità Halloween</b>: {stato} (dal {HALLOWEEN_DAL} al {HALLOWEEN_AL})"]
    for etichetta, giorno in (("Oggi finora", giorno_italiano()), ("Ieri", giorno_italiano(-1))):
        try:
            cl = classifica_attivi(giorno)
            top = "\n".join(f"{i}. {nome_visibile(u)} — {k} boost" for i, (_, u, k) in enumerate(cl[:5], 1)) or "nessuno"
        except Exception as e:
            top = f"errore: {html_lib.escape(str(e))}"
        righe.append(f"\n<b>{etichetta}</b>\n{top}")
    await update.effective_message.reply_text("\n".join(righe), parse_mode="HTML")
    if context.args and context.args[0].lower() == "prova":
        chat = update.effective_chat.id
        await invia_foto_o_testo(context.bot, chat, PROMO_HALLOWEEN["immagine"], PROMO_HALLOWEEN["testo"])
        if os.path.exists(PROMO_HALLOWEEN_VIDEO["video"]):
            with open(PROMO_HALLOWEEN_VIDEO["video"], "rb") as f:
                await context.bot.send_animation(chat_id=chat, animation=f, caption=PROMO_HALLOWEEN_VIDEO["testo"], parse_mode="HTML")
        else:
            await context.bot.send_message(chat_id=chat, text="⚠️ halloween_promo.mp4 non trovato: la promo animata uscirà con la foto.")
        await invia_foto_o_testo(context.bot, chat, "halloween_dolcetto.jpg", testo_dolcetto("@nome", 7))
        await invia_scherzetto(context.bot, chat, 6)

# /ricambio: elenco "da ricambiare" dal gruppo principale (solo admin, solo nel gruppo admin).
# Lo username Vinted è una stima euristica: va sempre verificata a occhio.
def messaggi_ricambio(partecipanti, minuti):
    """Testi (max 4096 caratteri l'uno) della lista /ricambio; lista vuota se non c'è nessuno."""
    rilevati, da_aprire = [], []
    for username, is_adm, nomi_rilevati, testo, nomi_rubrica, _primo, *_resto in partecipanti:
        tag = html_lib.escape(username or "?")
        crown = " 👑" if is_adm else ""
        if nomi_rilevati:
            elenco = " + ".join(html_lib.escape(n) for n in nomi_rilevati)
            rilevati.append(f"<b>{elenco}</b>{crown}")
        elif nomi_rubrica:
            elenco = " / ".join(html_lib.escape(n) for n in nomi_rubrica)
            rilevati.append(f"<b>{elenco}</b> 📒{crown}")
        else:
            extra = f" — «{html_lib.escape(testo)}»" if testo else ""
            da_aprire.append(f"{tag}{crown}{extra}")
    
    if not rilevati and not da_aprire:
        return []
    
    blocchi = [f"🔁 <b>Da ricambiare</b> — ultimi {minuti} min ({len(rilevati) + len(da_aprire)} persone)"]
    n = 0
    if rilevati:
        blocchi.append(f"\n<b>✅ Nome Vinted noto ({len(rilevati)})</b>  <i>📒 = dalla rubrica</i>")
        for r in rilevati:
            n += 1
            blocchi.append(f"{n}. {r}")
    if da_aprire:
        blocchi.append(f"\n<b>❓ Nome non riconosciuto ({len(da_aprire)})</b> <i>(tra «» il testo scritto)</i>\n<i>Con /vinted @tag nome lo salvi in rubrica per le prossime volte</i>")
        for r in da_aprire:
            n += 1
            blocchi.append(f"{n}. {r}")
    
    # Telegram: max 4096 caratteri per messaggio → spezzo la lista se serve
    messaggi, corrente = [], ""
    for riga in blocchi:
        if len(corrente) + len(riga) + 1 > 3800:
            messaggi.append(corrente)
            corrente = ""
        corrente += riga + "\n"
    if corrente:
        messaggi.append(corrente)
    return messaggi

async def comando_ricambio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    
    uid_esecutore = update.effective_user.id
    un_esecutore = update.effective_user.username or ""
    is_admin = await verifica_se_admin(context.bot, uid_esecutore, un_esecutore)
    if not is_admin: return
    
    minuti = 15
    if context.args:
        try:
            minuti = max(1, min(180, int(context.args[0])))
        except ValueError:
            pass
    
    try:
        partecipanti = leggi_partecipanti(minuti)
    except Exception as e:
        logging.exception(f"Errore /ricambio: {e}")
        await update.effective_message.reply_text("⚠️ Errore nel leggere i link dal database.")
        return
    
    messaggi = messaggi_ricambio(partecipanti, minuti)
    if not messaggi:
        await update.effective_message.reply_text(f"Nessun partecipante da ricambiare negli ultimi {minuti} minuti.", parse_mode="HTML")
        return
    for m in messaggi:
        await update.effective_message.reply_text(m, parse_mode="HTML",
                                        link_preview_options=LinkPreviewOptions(is_disabled=True))


# ---------------------------------------------------------------------------
# LISTA AUTOMATICA A FINE BOOST
# A MINUTI_DOPO_BOOST minuti dall'inizio di ogni boost (fisso o flash articolo) il bot guarda i partecipanti:
# se hanno tutti un nome Vinted pubblica da solo la lista nel gruppo (come /girala);
# se manca qualche nome scrive nel gruppo admin la lista /ricambio, così lo si aggiunge con /vinted e poi si usa /girala.
# /auto off  /auto on  /auto  (solo gruppo admin) per spegnere, riaccendere o vedere lo stato.
# ---------------------------------------------------------------------------
MINUTI_DOPO_BOOST = 8
_lista_auto_attiva = True


def _carica_lista_auto():
    global _lista_auto_attiva
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("SELECT valore FROM impostazioni_bot WHERE chiave = 'lista_auto'")
        r = c.fetchone()
        conn.commit()
        c.close()
        _lista_auto_attiva = (r[0] != "off") if r else True
    except Exception as e:
        logging.warning(f"Impostazione lista automatica non letta (resta attiva): {e}")
    finally:
        if conn is not None:
            conn.close()


def _salva_lista_auto(attiva):
    global _lista_auto_attiva
    _lista_auto_attiva = attiva
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("CREATE TABLE IF NOT EXISTS impostazioni_bot (chiave TEXT PRIMARY KEY, valore TEXT)")
        c.execute("""INSERT INTO impostazioni_bot (chiave, valore) VALUES ('lista_auto', %s)
                     ON CONFLICT (chiave) DO UPDATE SET valore = EXCLUDED.valore""", ("on" if attiva else "off",))
        conn.commit()
        c.close()
    except Exception as e:
        logging.warning(f"Impostazione lista automatica non salvata su DB: {e}")
    finally:
        if conn is not None:
            conn.close()


async def task_lista_automatica(app, orario_boost):
    try:
        if not _lista_auto_attiva:
            return
        adesso = datetime.now(ROMA_TZ)
        # se la lista è già uscita da poco (/girala a mano) non la ripeto
        if _ultima_lista_pubblicata and (adesso - _ultima_lista_pubblicata) < timedelta(minutes=8):
            return
        minuti = MINUTI_DOPO_BOOST + 3
        esito = await pubblica_lista(app.bot, minuti, auto=True)
        if esito.get("ok"):
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN,
                                       text="🤖 Boost delle " + orario_boost + " — lista pubblicata in automatico.\n" + esito["testo_admin"],
                                       parse_mode="HTML")
        elif esito.get("mancano"):
            elenco = ", ".join(esito["senza_nome"])
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML",
                text=f"✋ Boost delle {orario_boost}: <b>non ho pubblicato la lista</b>, manca il nome Vinted di {elenco}.\n"
                     "Aggiungili con /vinted @tag nome e poi scrivi /girala.")
            for m in esito.get("ricambio") or []:
                await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=m, parse_mode="HTML",
                                           link_preview_options=LinkPreviewOptions(is_disabled=True))
        elif esito.get("vuota"):
            logging.info(f"Lista automatica {orario_boost}: nessun partecipante, niente da pubblicare")
        else:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML",
                                       text=f"⚠️ Boost delle {orario_boost}: lista automatica non riuscita. " + (esito.get("testo_admin") or "") + "\nUsa /girala.")
    except Exception as e:
        logging.exception(f"Errore lista automatica {orario_boost}: {e}")


# Boost INFO (/830i): niente orario di stop, vale il numero di partecipanti (circa 10).
# Il bot controlla i link ogni 15 secondi dallo START:
#  - arrivato il 10° partecipante aspetta INFO_ATTESA_DOPO_10 secondi (se ne arriva un 11°, lo prende) e pubblica;
#  - se ne bastano meno di 10, pubblica quando nessuno scrive un nuovo link da INFO_SILENZIO secondi;
#  - in ogni caso si ferma dopo INFO_MAX_MINUTI minuti.
INFO_ATTESA_DOPO_10 = 120
INFO_SILENZIO = 240
INFO_MAX_MINUTI = 20
INFO_DOPO_BLOCCA = 100        # secondi dopo /blocca: è il tuo STOP del boost INFO
_info_attivo_dal = None       # START del boost INFO in corso (None se nessuno)
_info_blocca_alle = None      # quando è stato scritto /blocca durante il boost INFO

def _conta_link_info(secondi):
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""SELECT COUNT(DISTINCT user_id), EXTRACT(EPOCH FROM (NOW() - MAX(creato_il)))
                     FROM link_ricambio WHERE creato_il >= NOW() - (%s * INTERVAL '1 second')""", (int(secondi),))
        r = c.fetchone()
        c.close()
        return int(r[0] or 0), (float(r[1]) if r[1] is not None else None)
    finally:
        if conn is not None:
            conn.close()

async def task_lista_info(app, orario_boost, inizio):
    global _info_attivo_dal, _info_blocca_alle
    try:
        _info_attivo_dal = inizio
        _info_blocca_alle = None
        raggiunto_10 = None
        while True:
            await asyncio.sleep(15)
            adesso = datetime.now(ROMA_TZ)
            trascorsi = (adesso - inizio).total_seconds()
            if not _lista_auto_attiva:
                return
            if _ultima_lista_pubblicata and _ultima_lista_pubblicata > inizio:
                return    # lista già uscita (a mano con /girala)
            if trascorsi > INFO_MAX_MINUTI * 60 + 60:
                return
            try:
                n, da_ultimo = _conta_link_info(trascorsi + 90)    # + margine: i link scritti prima dello START
            except Exception as e:
                logging.warning(f"Boost info: conteggio link non riuscito: {e}")
                continue
            if n == 0:
                continue
            if n >= 10 and raggiunto_10 is None:
                raggiunto_10 = adesso
            pronta = (_info_blocca_alle is not None and (adesso - _info_blocca_alle).total_seconds() >= INFO_DOPO_BLOCCA) \
                     or (raggiunto_10 is not None and (adesso - raggiunto_10).total_seconds() >= INFO_ATTESA_DOPO_10) \
                     or (da_ultimo is not None and da_ultimo >= INFO_SILENZIO) \
                     or trascorsi >= INFO_MAX_MINUTI * 60
            if not pronta:
                continue
            minuti = int(trascorsi // 60) + 3
            esito = await pubblica_lista(app.bot, minuti, auto=True)
            if esito.get("ok"):
                await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML",
                    text="🤖 Boost INFO delle " + orario_boost + f" — lista pubblicata in automatico ({n} partecipanti).\n" + esito["testo_admin"])
            elif esito.get("mancano"):
                elenco = ", ".join(esito["senza_nome"])
                await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML",
                    text=f"✋ Boost INFO delle {orario_boost}: <b>non ho pubblicato la lista</b>, manca il nome Vinted di {elenco}.\n"
                         "Aggiungili con /vinted @tag nome e poi scrivi /girala.")
                for m in esito.get("ricambio") or []:
                    await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=m, parse_mode="HTML",
                                               link_preview_options=LinkPreviewOptions(is_disabled=True))
            else:
                await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, parse_mode="HTML",
                    text=f"⚠️ Boost INFO delle {orario_boost}: lista automatica non riuscita. " + (esito.get("testo_admin") or "") + "\nUsa /girala.")
            return
    except Exception as e:
        logging.exception(f"Errore lista boost info {orario_boost}: {e}")
    finally:
        _info_attivo_dal = None
        _info_blocca_alle = None


async def comando_auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "si", "sì"):
        _salva_lista_auto(True)
    elif arg in ("off", "no"):
        _salva_lista_auto(False)
    stato = "ACCESA ✅" if _lista_auto_attiva else "SPENTA ⛔"
    await update.effective_message.reply_text(f"Lista automatica a fine boost: {stato}\n"
                                    f"Parte {MINUTI_DOPO_BOOST} minuti dopo l'inizio del boost. /auto on · /auto off")

# Orario del boost a cui appartiene la lista: il boost (fisso o flash) iniziato più vicino
# al primo link pubblicato. Se non lo trovo (es. bot riavviato dopo un flash), uso l'orario
# del primo link arrotondato ai 5 minuti.
def orario_del_boost(primo_link):
    if primo_link is None:
        primo_link = datetime.now(ROMA_TZ)
    if primo_link.tzinfo is None:
        primo_link = primo_link.replace(tzinfo=pytz.utc)
    primo_link = primo_link.astimezone(ROMA_TZ)
    candidati = [t.astimezone(ROMA_TZ) for t in orari_boost_flash]
    if primo_link.weekday() < 5:
        for h in ORARI_BOOST_FISSI:
            candidati.append(primo_link.replace(hour=h, minute=0, second=0, microsecond=0))
    vicini = [t for t in candidati if timedelta(minutes=-5) <= primo_link - t <= timedelta(minutes=15)]
    if vicini:
        return min(vicini, key=lambda t: abs(primo_link - t)).strftime("%H:%M")
    arrot = (primo_link + timedelta(minutes=2, seconds=30)).replace(second=0, microsecond=0)
    return arrot.replace(minute=arrot.minute - arrot.minute % 5).strftime("%H:%M")

_ultima_lista_pubblicata = None   # quando è uscita l'ultima lista nel gruppo (a mano o in automatico)

async def pubblica_lista(bot, minuti, auto=False):
    """Costruisce e manda nel gruppo la lista dei partecipanti (come /girala).
    Con auto=True, se a qualcuno manca il nome Vinted NON pubblica e lo segnala (mancano=True)."""
    try:
        partecipanti = leggi_partecipanti(minuti)
        partecipanti_solo_bg = leggi_partecipanti(minuti, solo_bg=True)
        partecipanti_bg = leggi_partecipanti(minuti, tutti_bg=True)   # tutti quelli con un BG, anche chi ricambia con un altro link
    except Exception as e:
        logging.exception(f"Errore lista partecipanti: {e}")
        return {"ok": False, "testo_admin": "⚠️ Errore nel leggere i link dal database."}
    if not partecipanti and not partecipanti_bg:
        return {"ok": False, "vuota": True, "testo_admin": f"Nessun partecipante negli ultimi {minuti} minuti: non ho mandato niente."}
    
    senza_nome = []
    def nomi_vinted(elenco):
        nomi = []
        for username, _is_adm, nomi_rilevati, _testo, nomi_rubrica, _primo, *_resto in elenco:
            link_art = _resto[0] if _resto else None
            nome = None
            if nomi_rilevati:
                nome = " + ".join(html_lib.escape(n) for n in nomi_rilevati)
            elif nomi_rubrica:
                nome = " / ".join(html_lib.escape(n) for n in nomi_rubrica)
            if nome:
                # il nome diventa cliccabile e apre l'articolo: chi non vede il link in chat lo trova qui
                if link_art and str(link_art).startswith("http"):
                    nome = f'<a href="{html_lib.escape(str(link_art), quote=True)}">{nome}</a>'
                nomi.append(nome)
            else:
                un = (username or "").lstrip("@")
                senza_nome.append(html_lib.escape("@" + un) if un else "?")
        return nomi
    nomi_normali = nomi_vinted(partecipanti)
    nomi_solo_bg = nomi_vinted(partecipanti_solo_bg)
    nomi_bg = nomi_vinted(partecipanti_bg)
    senza_nome[:] = list(dict.fromkeys(senza_nome))   # senza doppioni (la stessa persona può comparire in più liste)
    
    if auto and senza_nome:
        # in automatico non pubblico una lista incompleta: avviso gli admin, che sistemano e usano /girala
        mancanti = messaggi_ricambio(partecipanti, minuti)
        return {"ok": False, "mancano": True, "senza_nome": list(senza_nome), "ricambio": mancanti, "testo_admin": ""}
    if not nomi_normali and not nomi_bg:
        return {"ok": False, "testo_admin": "Nessuno dei partecipanti ha un nome Vinted salvato: non ho mandato niente.\n"
                                            "Aggiungili con /vinted @tag nome e poi riprova."}
    
    righe = [f"{i}. <b>{n}</b>" for i, n in enumerate(nomi_normali, 1)]
    if nomi_bg:
        # i BG vanno in fondo anche se chi li ha scritti ricambia con un altro link: il loro articolo BG riceve comunque i ❤️
        righe.append(f"\n🎁 <b>BOOST GRATIS ({len(nomi_bg)})</b> — <i>❤️ anche a questi articoli</i>")
        righe += [f"🎁 <b>{n}</b>" for n in nomi_bg]
    totale = len(nomi_normali) + len(nomi_solo_bg)   # persone diverse: chi è sia nella lista sia tra i BG conta una volta
    
    primo = min((r[5] for r in list(partecipanti) + list(partecipanti_bg) if r[5] is not None), default=None)
    ora_boost = orario_del_boost(primo)
    spiega_bg = " (BG 🎁 compresi)" if nomi_bg else ""
    testa = (f"🔁 <b>LISTA PARTECIPANTI — BOOST DELLE {ora_boost}</b> ({totale})\n"
             f"👉 Metti ❤️ a <b>tutti</b>{spiega_bg}.\n"
             f"⚠️ Su Telegram a volte mancano dei link: <b>fa fede questa lista</b>.\n")
    messaggi, corrente = [], testa
    for r in righe:
        if len(corrente) + len(r) + 1 > 3800:
            messaggi.append(corrente)
            corrente = ""
        corrente += "\n" + r
    messaggi.append(corrente)
    
    primo_msg = None
    try:
        for m in messaggi:
            inviato = await bot.send_message(chat_id=ID_GRUPPO, text=m, parse_mode="HTML",
                                                     link_preview_options=LinkPreviewOptions(is_disabled=True))
            if primo_msg is None:
                primo_msg = inviato
    except Exception as e:
        logging.exception(f"Errore invio lista: {e}")
        return {"ok": False, "testo_admin": "⚠️ Non sono riuscito a mandare la lista nel gruppo."}
    
    # La lista resta fissata in cima al gruppo (come le promo, sostituisce il pin precedente)
    fissata = False
    try:
        await fissa_messaggio_esclusivo(bot, ID_GRUPPO, primo_msg.message_id, disable_notification=True)
        fissata = True
    except Exception as e:
        logging.exception(f"Errore nel fissare la lista /girala: {e}")
    
    global _ultima_lista_pubblicata
    _ultima_lista_pubblicata = datetime.now(ROMA_TZ)
    conferma = f"✅ Lista mandata nel gruppo ({totale} {'persona' if totale == 1 else 'persone'}, di cui {len(nomi_bg)} BG)" + (" e fissata." if fissata else ", ma non sono riuscito a fissarla.")
    if senza_nome:
        conferma += f"\n❓ Lasciati fuori perché senza nome Vinted: {', '.join(senza_nome)}"
    return {"ok": True, "testo_admin": conferma, "totale": totale, "senza_nome": list(senza_nome)}


# /girala [minuti] → manda nel gruppo principale la lista dei partecipanti al boost
# (solo admin, solo dal gruppo admin). Prima si controlla con /ricambio e si sistema la rubrica con /vinted.
# Nel gruppo vanno solo i nomi Vinted: chi non ce l'ha viene lasciato fuori e segnalato nel gruppo admin.
async def comando_girala(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    
    minuti = 15
    if context.args:
        try:
            minuti = max(1, min(180, int(context.args[0])))
        except ValueError:
            pass
    
    esito = await pubblica_lista(context.bot, minuti, auto=False)
    if esito["testo_admin"]:
        await update.effective_message.reply_text(esito["testo_admin"], parse_mode="HTML")

# /vinted @tag nome          → aggiunge un account Vinted alla persona (se ne può aggiungere più di uno)
# /vinted @tag               → mostra gli account salvati per quella persona
# /vinted @tag togli nome    → toglie un account sbagliato
async def comando_vinted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    is_admin = await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or "")
    if not is_admin: return
    
    if not context.args:
        await update.effective_message.reply_text(
            "Uso:\n/vinted @tag nomeVinted → aggiunge un account\n"
            "/vinted @tag → mostra gli account salvati\n"
            "/vinted @tag togli nomeVinted → toglie un account")
        return
    tag = context.args[0].lstrip("@")
    resto = context.args[1:]
    togli = bool(resto) and resto[0].lower() == "togli"
    if togli:
        resto = resto[1:]
    nome = " ".join(resto).strip() if resto else None
    if togli and not nome:
        await update.effective_message.reply_text("Scrivi anche il nome da togliere: /vinted @tag togli nomeVinted")
        return
    
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""SELECT user_id, username FROM link_ricambio
                     WHERE LOWER(REPLACE(username,'@','')) = LOWER(%s)
                     ORDER BY creato_il DESC LIMIT 1""", (tag,))
        riga = c.fetchone()
        if not riga:
            c.execute("SELECT user_id, username FROM utenti WHERE LOWER(username) = LOWER(%s) LIMIT 1", (tag,))
            riga = c.fetchone()
        if not riga:
            await update.effective_message.reply_text(f"Non trovo @{tag} tra chi ha pubblicato link di recente.")
            return
        uid_t, un_t = riga
        
        if togli:
            c.execute("DELETE FROM rubrica_account WHERE user_id = %s AND LOWER(vinted_username) = LOWER(%s)", (uid_t, nome))
            tolti = c.rowcount
            conn.commit()
            await update.effective_message.reply_text(f"🗑 Tolto {nome} da @{tag}" if tolti else f"{nome} non era salvato per @{tag}.")
        elif nome is None:
            c.execute("SELECT vinted_username FROM rubrica_account WHERE user_id = %s ORDER BY aggiornato_il DESC", (uid_t,))
            nomi = [r[0] for r in c.fetchall()]
            await update.effective_message.reply_text(f"@{tag}: " + (" / ".join(nomi) if nomi else "nessun account Vinted in rubrica."))
        else:
            c.execute("""INSERT INTO rubrica_account (user_id, vinted_username, username, manuale)
                         VALUES (%s, %s, %s, TRUE)
                         ON CONFLICT (user_id, LOWER(vinted_username)) DO UPDATE
                         SET username = EXCLUDED.username, manuale = TRUE, aggiornato_il = NOW()""", (uid_t, nome, un_t))
            conn.commit()
            c.execute("SELECT vinted_username FROM rubrica_account WHERE user_id = %s ORDER BY aggiornato_il DESC", (uid_t,))
            nomi = [r[0] for r in c.fetchall()]
            await update.effective_message.reply_text(f"✅ @{tag} → " + " / ".join(nomi))
        c.close()
    except Exception as e:
        logging.exception(f"Errore /vinted: {e}")
        await update.effective_message.reply_text("⚠️ Errore nel salvare in rubrica.")
    finally:
        if conn is not None:
            conn.close()

# ── Pin BG nel gruppo admin: il bot si ricorda quali messaggi fissati sono BG (vincite) per poterli togliere
# quando scadono (il BG vale solo il giorno della vincita). Gli altri messaggi fissati NON vengono toccati.
def registra_pin_bg(message_id, tipo):
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS pin_bg_admin
                     (message_id BIGINT PRIMARY KEY, giorno TEXT, tipo TEXT, creato_il TIMESTAMPTZ DEFAULT NOW())""")
        c.execute("INSERT INTO pin_bg_admin (message_id, giorno, tipo) VALUES (%s, %s, %s) ON CONFLICT (message_id) DO NOTHING",
                  (int(message_id), giorno_italiano(), tipo))
        conn.commit()
        c.close()
    except Exception as e:
        logging.warning(f"Pin BG non registrato (message_id={message_id}): {e}")
    finally:
        if conn is not None:
            conn.close()

async def pulisci_pin_bg_scaduti(bot, includi_oggi=False):
    """Toglie dai fissati del gruppo admin i BG dei giorni precedenti. Ritorna quanti ne ha tolti."""
    conn = None
    tolti = 0
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS pin_bg_admin
                     (message_id BIGINT PRIMARY KEY, giorno TEXT, tipo TEXT, creato_il TIMESTAMPTZ DEFAULT NOW())""")
        if includi_oggi:
            c.execute("SELECT message_id FROM pin_bg_admin")
        else:
            c.execute("SELECT message_id FROM pin_bg_admin WHERE giorno < %s", (giorno_italiano(),))
        ids = [r[0] for r in c.fetchall()]
        for mid in ids:
            try:
                await bot.unpin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=mid)
                tolti += 1
            except Exception as e:
                # già tolto a mano o messaggio cancellato: va bene lo stesso
                logging.info(f"Pin BG {mid}: non più fissato ({e})")
            c.execute("DELETE FROM pin_bg_admin WHERE message_id = %s", (mid,))
            conn.commit()
            await asyncio.sleep(0.3)
        c.close()
    except Exception as e:
        logging.exception(f"Pulizia pin BG fallita: {e}")
    finally:
        if conn is not None:
            conn.close()
    return tolti

async def task_pulisci_pin_bg(app):
    tolti = await pulisci_pin_bg_scaduti(app.bot)
    if tolti:
        try:
            await app.bot.send_message(chat_id=ID_GRUPPO_ADMIN, text=f"🧹 Tolti {tolti} BG scaduti dai fissati (di ieri o prima).", disable_notification=True)
        except Exception:
            pass

# /pulisci → toglie ora i BG dei giorni precedenti · /pulisci tutti → toglie anche quelli di oggi (solo gruppo admin)
async def comando_pulisci(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    tutti = bool(context.args) and context.args[0].lower() in ("tutti", "tutto", "oggi")
    tolti = await pulisci_pin_bg_scaduti(context.bot, includi_oggi=tutti)
    await update.effective_message.reply_text(
        f"🧹 Tolti {tolti} BG dai fissati." if tolti else "Nessun BG da togliere (restano solo quelli di oggi).")

# /sfissa → rispondendo a un messaggio fissato lo toglie dai fissati (per i BG vecchi che il bot non ha registrato)
async def comando_sfissa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    msg = update.effective_message
    rep = msg.reply_to_message
    if not rep:
        await msg.reply_text("Rispondi al messaggio fissato da togliere scrivendo /sfissa")
        return
    try:
        await context.bot.unpin_chat_message(chat_id=ID_GRUPPO_ADMIN, message_id=rep.message_id)
        try:
            await msg.delete()
        except Exception:
            pass
    except Exception as e:
        await msg.reply_text(f"⚠️ Non riesco a toglierlo: {e}")


# /fis (o /fissa) → rispondendo a un messaggio con /fissa, il bot lo fissa (solo admin, solo gruppo admin).
# Il bot non toglie nessun altro pin: serve a rifissare a mano i messaggi, ad esempio i "BG".
async def comando_fissa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    msg = update.effective_message
    target_id = None
    rep = msg.reply_to_message
    if rep:
        target_id = rep.message_id
    elif getattr(msg, "external_reply", None) and getattr(msg.external_reply, "message_id", None):
        target_id = msg.external_reply.message_id
    elif context.args:
        # In alternativa: /fis <link del messaggio> oppure /fis <numero messaggio>
        m = re.search(r"(\d+)(?:\?[^/]*)?$", context.args[0])
        if m:
            target_id = int(m.group(1))
    
    if not target_id:
        logging.info(f"/fis senza messaggio di riferimento. Update: {update.to_dict()}")
        await update.effective_message.reply_text(
            "Non vedo il messaggio da fissare. Rispondi a quel messaggio scrivendo /fis "
            "(se non funziona, usa /fis seguito dal link del messaggio).")
        return
    try:
        await context.bot.pin_chat_message(
            chat_id=ID_GRUPPO_ADMIN,
            message_id=target_id,
            disable_notification=True)
        try:
            await update.effective_message.delete()  # tolgo il comando per non fare confusione in chat
        except Exception:
            pass
    except Exception as e:
        logging.exception(f"Errore /fissa: {e}")
        await update.effective_message.reply_text(f"⚠️ Non riesco a fissarlo: {e}")

# SBLOCCO MANUALE DI EMERGENZA (riapre subito la chat + cancella riaperture flash programmate in sospeso)
async def comando_sblocca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user: return
    uid = update.effective_user.id
    un = update.effective_user.username or ""
    is_admin = await verifica_se_admin(context.bot, uid, un)
    if not is_admin: return
    
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    
    rimossi = 0
    if scheduler_globale is not None:
        for job in scheduler_globale.get_jobs():
            if job.id.startswith("flash_apertura_"):
                scheduler_globale.remove_job(job.id)
                rimossi += 1
    
    ok = await imposta_permessi_con_retry(context.bot, chat_id, PERMESSI_APERTI)
    if ok:
        global stato_chat_aperta
        stato_chat_aperta = True
        salva_stato_chat_db(False, None)
        await update.effective_message.reply_text(
            f"🔓 <b>Chat sbloccata manualmente.</b>\n🗑️ Riaperture flash in sospeso cancellate: <b>{rimossi}</b>",
            parse_mode="HTML"
        )
        logging.info(f"Sblocco manuale eseguito da admin, job flash rimossi: {rimossi}")
    else:
        await update.effective_message.reply_text("⚠️ Errore nello sblocco della chat (anche dopo i tentativi automatici).", parse_mode="HTML")

# BLOCCO MANUALE (chiude la chat come durante un sondaggio, ma resta chiusa finché non arriva /sblocca)
async def comando_blocca(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user: return
    uid = update.effective_user.id
    un = update.effective_user.username or ""
    is_admin = await verifica_se_admin(context.bot, uid, un)
    if not is_admin: return
    
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or ID_GRUPPO
    
    # Rimuove eventuali riaperture flash già programmate, che altrimenti
    # riaprirebbero la chat da sole annullando questo blocco manuale.
    rimossi = 0
    if scheduler_globale is not None:
        for job in scheduler_globale.get_jobs():
            if job.id.startswith("flash_apertura_"):
                scheduler_globale.remove_job(job.id)
                rimossi += 1
    
    ok = await imposta_permessi_con_retry(context.bot, chat_id, PERMESSI_CHIUSI)
    if ok:
        global stato_chat_aperta
        stato_chat_aperta = False
        # manuale=True: né il watchdog né il controllo all'avvio la riapriranno da soli.
        salva_stato_chat_db(True, None, manuale=True)
        global _info_blocca_alle
        info_in_corso = _info_attivo_dal is not None
        if info_in_corso:
            _info_blocca_alle = datetime.now(ROMA_TZ)
        avviso = f"🔒 <b>Chat bloccata manualmente.</b>\nResterà chiusa finché non scrivi <code>/sblocca</code>."
        if rimossi:
            avviso += f"\n🗑️ Riaperture flash in sospeso cancellate: <b>{rimossi}</b>"
        if info_in_corso:
            avviso += "\n📋 Boost INFO: la lista parte da sola tra circa 2 minuti."
        await update.effective_message.reply_text(avviso, parse_mode="HTML")
        logging.info(f"Blocco manuale eseguito da admin, job flash rimossi: {rimossi}")
        if info_in_corso and _msg_boost_attivi:
            await invia_msg_boost(context.bot, chat_id, "stop", "info")   # STOP del boost info (foto + testo NO INFO)
    else:
        await update.effective_message.reply_text("⚠️ Errore nel bloccare la chat (anche dopo i tentativi automatici).", parse_mode="HTML")

    # ⚠️ Nota: un turno fisso già programmato (cron giornaliero) riaprirà comunque
    # la chat al suo orario regolare, perché non è possibile disattivarlo per un
    # solo giorno senza toccare gli altri. /blocca è pensato per pause libere,
    # non a ridosso dell'apertura di un turno fisso.

# LISTA PROMOZIONALE DEI VENDUTO DI OGGI (solo admin, pubblicata nel gruppo principale)
# /anteprima (solo gruppo admin): chi può essere estratto per il BG vendite del mattino, SENZA estrarre né scrivere nel gruppo.
# Usa le stesse regole dell'estrazione delle 7:30. Prima delle 7:30 guarda le vendite di ieri (l'estrazione di oggi),
# dopo guarda quelle di oggi (l'estrazione di domani). Si può forzare: /anteprima oggi · /anteprima ieri
async def comando_anteprima(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    adesso = datetime.now(ROMA_TZ)
    arg = (context.args[0].lower() if context.args else "")
    if arg == "ieri":
        per_oggi = True
    elif arg == "oggi":
        per_oggi = False
    else:
        per_oggi = (adesso.hour, adesso.minute) < (7, 30)     # estrazione di oggi non ancora fatta
    giorno_vendite = giorno_italiano(-1) if per_oggi else giorno_italiano()
    quando = "di OGGI alle 7:30" if per_oggi else "di DOMANI alle 7:30"
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor(cursor_factory=DictCursor)
        c.execute("SELECT user_id, username, first_name, tickets, primo_venduto FROM utenti WHERE tickets > 0 AND giorno_vendita = %s ORDER BY primo_venduto", (giorno_vendite,))
        righe = c.fetchall()
        vincitori_oggi = vincitori_del_giorno(conn, giorno_italiano()) if per_oggi else set()
        escluse_man = set(leggi_escluse_vendite(conn))
        c.execute("SELECT DISTINCT user_id FROM vincite_giornaliere WHERE tipo = 'vendite' AND created_at >= NOW() - INTERVAL '7 days'")
        vinto_settimana = {r['user_id'] for r in c.fetchall()}
        ammessi, esclusi = [], []
        for r in righe:
            uid, un, tickets, primo = r['user_id'], r['username'], r['tickets'], r['primo_venduto']
            nome = (r['first_name'] or un or str(uid))
            if uid in vincitori_oggi:
                esclusi.append(f"{nome}: ha già vinto oggi"); continue
            if uid in vinto_settimana:
                esclusi.append(f"{nome}: ha già vinto un BG vendite negli ultimi 7 giorni"); continue
            if (un or "").lower().lstrip("@") in escluse_man:
                esclusi.append(f"{nome}: escluso a mano dagli admin (/escludi)"); continue
            n_link = 0
            if primo:
                c.execute("SELECT COUNT(*) AS tot FROM link_log WHERE user_id = %s AND timestamp < %s AND timestamp >= %s",
                          (uid, primo, primo - timedelta(hours=48)))
                n_link = c.fetchone()['tot']
            if n_link < 1:
                esclusi.append(f"{nome}: nessun link pubblicato prima del /venduto"); continue
            if tickets > n_link:
                esclusi.append(f"{nome}: {tickets} vendite dichiarate ma solo {n_link} link pubblicati"); continue
            if await verifica_se_admin(context.bot, uid, un or ""):
                esclusi.append(f"{nome}: è admin, non partecipa"); continue
            ammessi.append((nome, tickets))
        c.close()
    except Exception as e:
        logging.exception(f"Errore /anteprima: {e}")
        await update.effective_message.reply_text("⚠️ Non sono riuscito a leggere i dati dell'estrazione.")
        return
    finally:
        if conn is not None:
            conn.close()
    tot_biglietti = sum(t for _, t in ammessi)
    testo = f"🔎 <b>Anteprima estrazione BG vendite {quando}</b>\n(vendite dichiarate il {giorno_vendite}) — nessuna estrazione fatta, niente scritto nel gruppo.\n\n"
    if ammessi:
        testo += f"✅ <b>In gara ({len(ammessi)} persone, {tot_biglietti} biglietti):</b>\n"
        testo += "\n".join(f"• {html_lib.escape(n)}" + (f" (x{t})" if t > 1 else "") for n, t in ammessi)
        if len(ammessi) > 1:
            testo += "\n\n🎲 Chi vince si sceglie a sorte, più biglietti = più probabilità."
    else:
        testo += "✅ Nessuno in gara per ora."
    if esclusi:
        testo += "\n\n🚫 <b>Esclusi:</b>\n" + "\n".join("• " + html_lib.escape(x) for x in esclusi)
    if not righe:
        testo += "\n\nNessuna vendita dichiarata per quel giorno."
    await update.effective_message.reply_text(testo[:4000], parse_mode="HTML")


# /escludi @utente → toglie quella persona dalla PROSSIMA estrazione BG vendite (solo gruppo admin).
# /escludi → mostra chi è escluso · /escludi togli @utente · /escludi svuota
async def comando_escludi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    if not update.effective_user: return
    if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
        return
    args = [a for a in (context.args or []) if a]
    lista = leggi_escluse_vendite()
    def pulito(x): return x.lower().lstrip("@").strip()
    if args and args[0].lower() == "svuota":
        salva_escluse_vendite([])
        await update.effective_message.reply_text("🧹 Nessuno è più escluso dall'estrazione.")
        return
    if args and args[0].lower() in ("togli", "rimuovi") and len(args) > 1:
        nome = pulito(args[1])
        lista = [x for x in lista if x != nome]
        salva_escluse_vendite(lista)
        await update.effective_message.reply_text(f"✅ @{html_lib.escape(nome)} è di nuovo in gara.", parse_mode="HTML")
        return
    if args:
        nome = pulito(args[0])
        if not nome:
            return
        if nome not in lista:
            lista.append(nome)
        if not salva_escluse_vendite(lista):
            await update.effective_message.reply_text("⚠️ Non sono riuscito a salvare l'esclusione.")
            return
        await update.effective_message.reply_text(
            f"🚫 @{html_lib.escape(nome)} è escluso dalla prossima estrazione BG vendite (7:30).\n"
            "Controlla con /anteprima · per rimetterlo: /escludi togli @nome", parse_mode="HTML")
        return
    if lista:
        await update.effective_message.reply_text("🚫 Esclusi dalla prossima estrazione: " + ", ".join("@" + html_lib.escape(x) for x in lista) +
                                        "\n/escludi togli @nome · /escludi svuota", parse_mode="HTML")
    else:
        await update.effective_message.reply_text("Nessuno escluso. Uso: /escludi @nome")


async def comando_urna(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO: return
    if not update.effective_user: return
    uid = update.effective_user.id
    un = update.effective_user.username or ""
    is_admin = await verifica_se_admin(context.bot, uid, un)
    if not is_admin: return
    
    oggi = giorno_italiano()
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor(cursor_factory=DictCursor)
        c.execute("SELECT username, first_name, tickets FROM utenti WHERE giorno_vendita = %s ORDER BY primo_venduto ASC", (oggi,))
        righe = c.fetchall()
        c.close()
    except Exception as e:
        logging.exception(f"Errore recupero lista venduto per /urna: {e}")
        await update.effective_message.reply_text("⚠️ Errore nel recupero della lista.", parse_mode="HTML")
        return
    finally:
        if conn is not None:
            conn.close()
    
    if not righe:
        await update.effective_message.reply_text("Nessuna vendita registrata finora oggi.", parse_mode="HTML")
        return
    
    righe_lista = []
    for r in righe:
        nome = r['first_name'] or r['username']
        tickets = r['tickets']
        if tickets and tickets > 1:
            righe_lista.append(f"🏆{nome} (x{tickets}) ({tickets} vendite dichiarate)")
        else:
            righe_lista.append(f"🏆{nome}")
    lista_testo = "\n".join(righe_lista)
    
    t = (
        f"🛍🎉<b>CHI HA VENDUTO OGGI!</b> 🎉🛍\n\n"
        f"Gli utenti che hanno venduto oggi, grazie ai nostri giochi <b>BOOST</b> sono:\n"
        f"{lista_testo}\n\n"
        f"🍀 Potrebbero essere sorteggiati domani per i\n"
        f"🎁 <b>BOOST GRATIS VENDITE</b> 🎁\n"
        f"se partecipano regolarmente ai nostri giochi Boost.\n"
        f"👉 Hai venduto anche tu? Scrivi <code>/venduto</code>\n\n"
        f"<b>SVinted BOOSTGRATIS</b> 💰"
    )
    
    # 🎯 Le didascalie delle foto su Telegram sono limitate a 1024 caratteri (i messaggi di testo a 4096).
    #    Con liste lunghe il testo può superare il limite: in quel caso la foto va senza didascalia
    #    e il testo completo segue come messaggio separato, per non perdere né tagliare nulla.
    LIMITE_CAPTION = 1024
    try:
        if os.path.exists("lista_venduto.jpg"):
            with open("lista_venduto.jpg", "rb") as f:
                if len(t) <= LIMITE_CAPTION:
                    await context.bot.send_photo(chat_id=ID_GRUPPO, photo=f, caption=t, parse_mode="HTML")
                else:
                    await context.bot.send_photo(chat_id=ID_GRUPPO, photo=f)
                    await context.bot.send_message(chat_id=ID_GRUPPO, text=t, parse_mode="HTML")
                    logging.info(f"/urna: testo di {len(t)} caratteri oltre il limite didascalia, inviato come messaggio separato")
        else:
            await context.bot.send_message(chat_id=ID_GRUPPO, text=t, parse_mode="HTML")
            logging.warning("Immagine lista_venduto.jpg non trovata: inviato solo testo")
    except Exception as e:
        logging.exception(f"Errore invio /urna: {e}")

# STATISTICHE RAPIDE - VISIBILE SOLO NEL GRUPPO ADMIN
async def comando_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO_ADMIN: return
    oggi = giorno_italiano()
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor(cursor_factory=DictCursor)
        
        c.execute("SELECT COUNT(*) AS tot FROM utenti")
        tot_utenti = c.fetchone()['tot']
        
        c.execute("SELECT COUNT(*) AS tot FROM utenti WHERE attivo = 1")
        tot_attivi = c.fetchone()['tot']
        
        c.execute("SELECT COUNT(*) AS tot FROM utenti WHERE giorno_vendita = %s", (oggi,))
        tot_vendite_oggi = c.fetchone()['tot']
        
        c.execute("SELECT username, tickets FROM utenti WHERE giorno_vendita = %s ORDER BY tickets DESC LIMIT 5", (oggi,))
        top = c.fetchall()
        
        c.close()
        
        if top:
            righe_top = "\n".join([f"  {i+1}. @{r['username']} — {r['tickets']} ticket" for i, r in enumerate(top)])
        else:
            righe_top = "  Nessuna vendita registrata oggi"
        
        t = (
            f"📊 <b>STATISTICHE BOT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 Utenti totali nel DB: <b>{tot_utenti}</b>\n"
            f"🟢 Utenti attivi (attivo=1): <b>{tot_attivi}</b>\n"
            f"💸 Vendite registrate oggi ({oggi}): <b>{tot_vendite_oggi}</b>\n\n"
            f"🏆 <b>Top ticket di oggi:</b>\n{righe_top}"
        )
        await update.effective_message.reply_text(t, parse_mode="HTML")
    except Exception as e:
        logging.exception(f"Errore comando /stats: {e}")
        await update.effective_message.reply_text("⚠️ Errore nel recupero delle statistiche.", parse_mode="HTML")
    finally:
        if conn is not None:
            conn.close()
# 5. GESTIONE MANUALI SONDAGGI FLASH (CON FIX CHIRURGICO DELL'INDICE ORARIO)
async def handle_time_poll(update, context):
    # I sondaggi flash valgono SOLO nel gruppo principale e solo se li lancia un admin.
    # (Prima nessun controllo: un comando tipo /20 scritto nel gruppo admin avrebbe chiuso
    # quella chat e rimosso i suoi messaggi fissati.)
    if not update.effective_chat or update.effective_chat.id != ID_GRUPPO: return
    if not update.message or not update.message.text: return
    if not (update.message.sender_chat and update.message.sender_chat.id == ID_GRUPPO):  # admin anonimo
        if not update.effective_user: return
        if not await verifica_se_admin(context.bot, update.effective_user.id, update.effective_user.username or ""):
            return
    try:
        raw_text = update.message.text.strip().upper()
        is_info = raw_text.endswith('I')
        is_a4 = raw_text.endswith('A4')
        is_a6 = raw_text.endswith('A6')
        is_a10 = raw_text.endswith('A10')
        is_double = raw_text.endswith('D') and not (is_a4 or is_a6 or is_a10 or is_info)
        
        time_str = raw_text.replace("/H", "").replace("/", "")
        for suffix in ["A10", "A4", "A6", "D", "I"]:
            time_str = time_str.replace(suffix, "")
        
        if len(time_str) == 1: formatted_time = f"0{time_str}:00"
        elif len(time_str) == 2: formatted_time = f"{time_str}:00"
        elif len(time_str) == 3:
            # 🎯 CORREZIONE CHIRURGICA DEFINITIVA: Isola l'indice [0] della prima cifra per evitare il raddoppio
            formatted_time = f"0{time_str[0]}:{time_str[1:]}"
        elif len(time_str) == 4: formatted_time = f"{time_str[:2]}:{time_str[2:]}"
        else: formatted_time = time_str

        anonimo = False
        options = ["🟩 Ci sono! 💯", "🟥 No, salto questo turno"]

        if is_info:
            anonimo = True
            question = f"⏰ {formatted_time} 👉 BOOST ARTICOLO ❤️ CON MESSAGGIO INFO 📩\n\n⚠️ Accessibile solo a 10 link max ⚠️\nInviare messaggi reali all'articolo/no emoticon 🚨"
            options = ["Yesss ❤️💌", "✖️"]
        elif is_a4:
            question = f"⏰ {formatted_time} 👉 🚀BOOST ARMADIO 🚪X4 ❤️\n\nSi pubblica il link armadio Vinted, si ricambia con 4 LIKE ❤️ ogni armadio pubblicato."
        elif is_a6:
            question = f"⏰ {formatted_time} 👉 🚀BOOST ARMADIO 🚪X6 ❤️\n\nSi pubblica il link armadio Vinted, si ricambia con 6 LIKE ❤️ ogni armadio pubblicato."
        elif is_a10:
            question = f"⏰ {formatted_time} 👉 🚀BOOST ARMADIO 🚪X10 ❤️\n\nSi pubblica il link armadio Vinted, si ricambia con 10 LIKE ❤️ ogni armadio pubblicato."
        elif is_double:
            varianti_doppie_flash = [
                f"⏱️ {formatted_time} 🎯 BOOST ARTICOLO DOPPIO FLASH ⚡\n\nDoppia giocata rapida! Vuoi partecipare adesso? 👇",
                f"⏱️ {formatted_time} 🎯 BOOST ARTICOLO DOPPIO FLASH ⚡\n\nCarichi per la doppietta extra? Ci sei? 👇"
            ]
            question = random.choice(varianti_doppie_flash)
            options = ["🟩 CI SONO PER ENTRAMBI! 🔥", "🟥 NON CI SONO ❌"]
        else:
            varianti_singole_flash = [
                f"⏱️ {formatted_time} 🎯 BOOST ARTICOLO FLASH ⚡\n\nGiocata extra veloce! Vuoi partecipare? 👇",
                f"⏱️ {formatted_time} 🎯 BOOST ARTICOLO FLASH ⚡\n\nUnisciti al volo al boost rapido! Ci sei? 👇"
            ]
            question = random.choice(varianti_singole_flash)

        # 🎯 CHIUSURA CHAT + RIAPERTURA PROGRAMMATA (STARTallo un minuto prima dell'orario indicato) - PRIMA del sondaggio
        try:
            ora_h_flash, ora_m_flash = map(int, formatted_time.split(":"))
            ora_adesso = datetime.now(ROMA_TZ)
            target_flash = ora_adesso.replace(hour=ora_h_flash, minute=ora_m_flash, second=0, microsecond=0)
            if target_flash <= ora_adesso:
                target_flash += timedelta(days=1)
            run_date = target_flash - timedelta(minutes=1)
            orario_start_flash = run_date.strftime("%H:%M")

            # Nessuna promo dal momento dello sblocco fino alla fine del
            # flusso flash: gioco, conteggio totali e /win (target + 12 min).
            # La finestra resta attiva anche se la promo era già stata
            # pianificata in precedenza.
            global finestre_no_promo_flash
            finestre_no_promo_flash.append(
                (run_date, target_flash + timedelta(minutes=12))
            )
            orari_boost_flash.append(target_flash)
            del orari_boost_flash[:-30]
            if is_double:
                finestre_boost_doppio.append((run_date - timedelta(minutes=1), target_flash + timedelta(minutes=30)))
            
            # 🎯 Il testo di chiusura va nella domanda del sondaggio, non più in un messaggio a parte
            # (si perdeva tra i messaggi degli admin; il sondaggio invece resta sempre fissato in cima).
            question = f"{question}\n\n🔒 Chat chiusa. Riapertura allo START delle {orario_start_flash}"
            
            ok = await imposta_permessi_con_retry(context.bot, update.effective_chat.id, PERMESSI_CHIUSI)
            global stato_chat_aperta
            if ok:
                stato_chat_aperta = False
                # 🎯 Salva su DB l'orario previsto di riapertura flash: se il
                # processo si riavvia prima di 'run_date', il watchdog o il
                # controllo all'avvio sbloccheranno comunque la chat in tempo.
                salva_stato_chat_db(True, run_date)
            else:
                logging.error("Chiusura flash fallita: stato_chat NON aggiornato a bloccata")
            
            if scheduler_globale is not None and not (is_a4 or is_a6 or is_a10 or is_info):   # info: nessun orario di fine, niente lista a tempo
                try:   # lista automatica anche per i flash articolo (non per i boost armadio)
                    scheduler_globale.add_job(
                        task_lista_automatica, 'date', run_date=target_flash + timedelta(minutes=MINUTI_DOPO_BOOST),
                        args=[context.application, target_flash.strftime("%H:%M")],
                        id=f"lista_auto_flash_{target_flash.strftime('%Y%m%d%H%M')}", replace_existing=True, misfire_grace_time=120)
                except Exception as e_la:
                    logging.exception(f"Lista automatica flash non programmata: {e_la}")
            if scheduler_globale is not None and is_info:
                try:   # boost INFO: la lista esce a numero di partecipanti / silenzio, non a orario
                    scheduler_globale.add_job(
                        task_lista_info, 'date', run_date=run_date,
                        args=[context.application, target_flash.strftime("%H:%M"), run_date],
                        id=f"lista_info_{target_flash.strftime('%Y%m%d%H%M')}", replace_existing=True, misfire_grace_time=120)
                except Exception as e_li:
                    logging.exception(f"Lista boost info non programmata: {e_li}")
            if scheduler_globale is not None:
                job_id = f"flash_apertura_{run_date.strftime('%Y%m%d%H%M')}_{random.randint(1000, 9999)}"
                scheduler_globale.add_job(
                    task_apertura_chat, 'date', run_date=run_date,
                    args=[context.application, formatted_time],
                    id=job_id, misfire_grace_time=300
                )
                logging.info(f"Riapertura flash programmata per {run_date} (job {job_id})")
            else:
                logging.warning("Scheduler non disponibile: riapertura flash non programmata")
            try:   # sveglia / START / STOP del bot (solo se acceso con /gh on)
                tipo_msg = "info" if is_info else "a4" if is_a4 else "a6" if is_a6 else "a10" if is_a10 else "doppio" if is_double else "articolo"
                programma_msg_boost(scheduler_globale, context.application, target_flash, tipo_msg, con_stop=not is_info)
            except Exception as e_mb:
                logging.exception(f"Messaggi boost flash non programmati: {e_mb}")
        except Exception as e_flash:
            logging.exception(f"Errore chiusura/programmazione riapertura flash: {e_flash}")
        
        poll_message = await context.bot.send_poll(chat_id=update.effective_chat.id, question=question, options=options, is_anonymous=anonimo)
        try:
            await fissa_messaggio_esclusivo(context.bot, update.effective_chat.id, poll_message.message_id, disable_notification=True)
            await asyncio.sleep(0.1)
            try:
                await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=poll_message.message_id + 1)
            except Exception as e_del:
                logging.info(f"Impossibile eliminare notifica di servizio del sondaggio flash: {e_del}")
        except Exception as e_pin:
            logging.exception(f"Errore nel fissare il sondaggio flash: {e_pin}")
    except Exception as e:
        logging.error(f"Errore comando manuale: {e}")


# 🎯 NUOVO: gestore globale degli errori — notifica il gruppo admin invece
# di lasciare un'eccezione solo nei log, che nessuno leggerebbe in tempo utile.
def _errore_passeggero(err):
    """Problemi di rete con Telegram (connessione caduta, timeout) o doppia copia durante un deploy:
    il bot si riprende da solo, non serve avvisare il gruppo admin."""
    if isinstance(err, (NetworkError, TimedOut, RetryAfter, Conflict)):
        return True
    return type(err).__module__.split(".")[0] in ("httpx", "httpcore")


async def error_handler(update, context):
    if _errore_passeggero(context.error):
        logging.warning(f"Problema di rete passeggero (nessun avviso): {type(context.error).__name__}: {context.error}")
        return
    logging.exception("Eccezione non gestita", exc_info=context.error)
    try:
        await context.bot.send_message(
            chat_id=ID_GRUPPO_ADMIN,
            text=f"🚨 Eccezione non gestita nel bot:\n<code>{context.error}</code>",
            parse_mode="HTML"
        )
    except Exception:
        pass

# 6. AVVIO GENERALE SU SERVER RENDER
def main():
    try:
        logging.info(f"File nella directory di lavoro: {os.listdir(BASE_DIR)}")
    except Exception as e:
        logging.error(f"Impossibile elencare i file: {e}")
    
    try:
        inizializza_db()
    except Exception as e:
        logging.exception(f"Impossibile inizializzare il database: bot non avviato. Errore: {e}")
        return

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token: 
        logging.error("TELEGRAM_BOT_TOKEN non impostato")
        return

    threading.Thread(target=run_server, daemon=True).start()

    # Bot dei like: parte insieme a questo e si ferma insieme a questo.
    async def _avvia_bot_like(_application):
        if controllo_like is not None:
            try:
                await controllo_like.avvia(token_principale=token, proprietario=USERNAME_ADMIN)
            except Exception as e:
                logging.exception(f"Avvio bot dei like fallito: {e}")

    async def _ferma_bot_like(_application):
        if controllo_like is not None:
            try:
                await controllo_like.ferma()
            except Exception as e:
                logging.exception(f"Arresto bot dei like fallito: {e}")

    app = ApplicationBuilder().token(token).post_init(_avvia_bot_like).post_stop(_ferma_bot_like).build()
    app.add_error_handler(error_handler)
    
    app.add_handler(CommandHandler("venduto", comando_venduto))
    app.add_handler(CommandHandler("forzavenduto", comando_forza_venduto))
    app.add_handler(CommandHandler("estrai", comando_estrai_manuale))
    app.add_handler(CommandHandler("ricambio", comando_ricambio))
    app.add_handler(CommandHandler("halloween", comando_halloween))
    app.add_handler(CommandHandler(["girala", "lista"], comando_girala))
    app.add_handler(CommandHandler("auto", comando_auto))
    app.add_handler(CommandHandler("gh", comando_gh))
    app.add_handler(CommandHandler("notte", comando_notte))
    app.add_handler(CommandHandler("regole", comando_regole))
    app.add_handler(CommandHandler("start", comando_start))
    app.add_handler(CommandHandler(["vinted", "nomevinted"], comando_vinted))
    app.add_handler(CommandHandler(["fis", "fissa"], comando_fissa))
    app.add_handler(CommandHandler("win", comando_win_estrai))
    app.add_handler(CommandHandler("stats", comando_stats))
    app.add_handler(CommandHandler("urna", comando_urna))
    app.add_handler(CommandHandler("anteprima", comando_anteprima))
    app.add_handler(CommandHandler("escludi", comando_escludi))
    app.add_handler(CommandHandler("pulisci", comando_pulisci))
    app.add_handler(CommandHandler("sfissa", comando_sfissa))
    app.add_handler(CommandHandler("avvento", comando_avvento))
    app.add_handler(CommandHandler("sblocca", comando_sblocca))
    app.add_handler(CommandHandler("blocca", comando_blocca))
    
    time_filter = filters.Regex(r"(?i)^/(h)?\d{1,4}([dDiI]|(A4)|(A6)|(A10))?$")
    app.add_handler(MessageHandler(time_filter, handle_time_poll))
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO | filters.ATTACHMENT, traccia_attivita))

    global scheduler_globale
    scheduler = AsyncIOScheduler(timezone=ROMA_TZ, job_defaults={'misfire_grace_time': 300})
    scheduler_globale = scheduler
    scheduler.add_job(task_lotteria_mattutina, 'cron', day_of_week='mon-sun', hour=7, minute=30, args=[app])
    scheduler.add_job(task_pulisci_pin_bg, 'cron', day_of_week='mon-sun', hour=0, minute=5, args=[app], id='pulisci_pin_bg', replace_existing=True)
    # 🎃 Dolcetto di Halloween: si attiva da solo solo nelle date di HALLOWEEN_DAL/AL
    scheduler.add_job(task_dolcetto_halloween, 'cron', day_of_week='mon-sun', hour=7, minute=35, args=[app],
                      id="dolcetto_halloween", misfire_grace_time=1800)
    # 🎄 Calendario dell'Avvento: si attiva da solo solo nelle date di AVVENTO_DAL/AL
    scheduler.add_job(task_calendario_avvento, 'cron', day_of_week='mon-sun', hour=7, minute=35, args=[app],
                      id="calendario_avvento", misfire_grace_time=1800)
    scheduler.add_job(task_chiusura_avvento, 'cron', day_of_week='mon-sun', hour=7, minute=45, args=[app],
                      id="chiusura_avvento", misfire_grace_time=1800)
    
    turni = [
        {"ora_boost": "08:00", "h_chiusura": 7, "m_chiusura": 39, "h_apertura": 7, "m_apertura": 59},
        {"ora_boost": "12:00", "h_chiusura": 11, "m_chiusura": 39, "h_apertura": 11, "m_apertura": 59},
        {"ora_boost": "13:00", "h_chiusura": 12, "m_chiusura": 39, "h_apertura": 12, "m_apertura": 59},
        {"ora_boost": "14:00", "h_chiusura": 13, "m_chiusura": 39, "h_apertura": 13, "m_apertura": 59},
        {"ora_boost": "15:00", "h_chiusura": 14, "m_chiusura": 39, "h_apertura": 14, "m_apertura": 59},
        {"ora_boost": "18:00", "h_chiusura": 17, "m_chiusura": 39, "h_apertura": 17, "m_apertura": 59},
        {"ora_boost": "19:00", "h_chiusura": 18, "m_chiusura": 39, "h_apertura": 18, "m_apertura": 59},
        {"ora_boost": "21:00", "h_chiusura": 20, "m_chiusura": 39, "h_apertura": 20, "m_apertura": 59},
        {"ora_boost": "22:00", "h_chiusura": 21, "m_chiusura": 39, "h_apertura": 21, "m_apertura": 59},
        {"ora_boost": "23:00", "h_chiusura": 22, "m_chiusura": 39, "h_apertura": 22, "m_apertura": 59}
    ]
    def solo_fuori_vacanze(task):
        """I boost a orario fisso non girano durante le vacanze di Natale: restano solo i flash."""
        async def _avvolto(app_, orario):
            if vacanze_solo_flash():
                logging.info(f"Vacanze di Natale: turno fisso delle {orario} saltato (solo boost flash)")
                return
            await task(app_, orario)
        return _avvolto

    for t in turni:
        scheduler.add_job(solo_fuori_vacanze(task_sondaggio_e_chiusura), 'cron', day_of_week='mon-fri', hour=t["h_chiusura"], minute=t["m_chiusura"], args=[app, t["ora_boost"]])
        scheduler.add_job(solo_fuori_vacanze(task_apertura_chat), 'cron', day_of_week='mon-fri', hour=t["h_apertura"], minute=t["m_apertura"], args=[app, t["ora_boost"]])
        scheduler.add_job(solo_fuori_vacanze(task_lista_automatica), 'cron', day_of_week='mon-fri', hour=int(t["ora_boost"][:2]), minute=MINUTI_DOPO_BOOST,
                          args=[app, t["ora_boost"]], id=f"lista_auto_{t['ora_boost'][:2]}", misfire_grace_time=120)
    
    # 📣 Messaggi sveglia / START / STOP dei turni fissi (inviati solo se acceso /gh on)
    for t in turni:
        h_b = int(t["ora_boost"][:2])
        scheduler.add_job(task_msg_boost_fisso, 'cron', day_of_week='mon-fri', hour=h_b - 1, minute=54, args=[app, "sveglia"],
                          id=f"msgboost_sveglia_{h_b:02d}", misfire_grace_time=120)
        scheduler.add_job(task_msg_boost_fisso, 'cron', day_of_week='mon-fri', hour=h_b - 1, minute=59, args=[app, "start"],
                          id=f"msgboost_start_{h_b:02d}", misfire_grace_time=120)
        scheduler.add_job(task_msg_boost_fisso, 'cron', day_of_week='mon-fri', hour=h_b, minute=6, args=[app, "stop"],
                          id=f"msgboost_stop_{h_b:02d}", misfire_grace_time=120)
    _carica_msg_boost()
    scheduler.add_job(task_msg_giornaliero, 'cron', day_of_week='mon-sun', hour=6, minute=30, args=[app, "invito"],
                      id="msg_giorn_invito", misfire_grace_time=600)
    scheduler.add_job(task_msg_giornaliero, 'cron', day_of_week='mon-sun', hour=7, minute=10, args=[app, "regole"],
                      id="msg_giorn_regole", misfire_grace_time=600)
    _carica_msg_giorn()
    # 🌒 Modalità notte (gruppo chiuso 1:00-7:00): attiva solo con /notte on
    scheduler.add_job(task_notte_inizio, 'cron', day_of_week='mon-sun', hour=NOTTE_DALLE, minute=0, args=[app],
                      id="notte_inizio", misfire_grace_time=300)
    scheduler.add_job(task_notte_fine, 'cron', day_of_week='mon-sun', hour=NOTTE_ALLE, minute=0, args=[app],
                      id="notte_fine", misfire_grace_time=600)
    _carica_notte()

    # 🎯 Pianifica ogni giorno alle 6:55 i messaggi promo casuali della giornata (7:00-23:45)
    scheduler.add_job(pianifica_promo_giornaliera, 'cron', day_of_week='mon-sun', hour=6, minute=55, args=[app])
    scheduler.add_job(pianifica_apparizioni, 'cron', day_of_week='mon-sun', hour=6, minute=56, args=[app])
    # Avviso "vietato togliere i like": 6 volte al giorno, subito dopo la fine di un boost
    for h_avviso, m_avviso in ORARI_AVVISO_LIKE:
        scheduler.add_job(invia_avviso_like, 'cron', day_of_week='mon-sun', hour=h_avviso, minute=m_avviso,
                          args=[app], id=f"avviso_like_{h_avviso:02d}{m_avviso:02d}", misfire_grace_time=300)

    # 🎯 NUOVO: watchdog periodico ogni 2 minuti, rete di sicurezza per chat
    # rimaste bloccate a causa di job 'date' persi in un riavvio/redeploy.
    scheduler.add_job(task_watchdog_chat, 'interval', minutes=2, args=[app], id="watchdog_chat")
    # Link cancellati durante il boost: controllo ogni 2 minuti, avviso nel gruppo admin.
    scheduler.add_job(task_controllo_link_cancellati, 'interval', minutes=2, args=[app],
                      id="controllo_link_cancellati", max_instances=1, coalesce=True)
    
    _carica_lista_auto()
    scheduler.start()
    
    # Pianifica anche subito all'avvio, per coprire il resto della giornata odierna (utile dopo un redeploy)
    pianifica_promo_giornaliera(app)
    pianifica_apparizioni(app)

    # 🎯 NUOVO: controllo immediato all'avvio, non aspettare i 2 minuti del watchdog
    # per sbloccare una chat che secondo il DB doveva già essere riaperta.
    async def _controllo_avvio_wrapper():
        await controllo_avvio_chat(app)
    try:
        asyncio.get_event_loop().create_task(_controllo_avvio_wrapper())
    except RuntimeError:
        pass
    
    logging.info("Bot Unificato Cloud definitivo ad altissime prestazioni sanato al 100%!")
    app.run_polling(close_loop=False)

if __name__ == '__main__':
    main()
