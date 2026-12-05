"""
Bot Telegram "Cerca Vinted": ti avvisa quando compaiono nuovi annunci su Vinted.it
che corrispondono alle tue ricerche (parole chiave + prezzo max + marca + taglia).

Variabili d'ambiente su Render:
  BOT_TOKEN      token del NUOVO bot (da BotFather)
  DATABASE_URL   connection string Postgres (Supabase, quella del pooler)
  ALLOWED_IDS    (facoltativo) id Telegram autorizzati, separati da virgola
  INTERVAL       (facoltativo) secondi tra un controllo e l'altro, default 300
  PROXY_URL      (facoltativo) proxy residenziale, es. http://utente:password@host:porta
  BATCH          (facoltativo) quante ricerche controllare per giro, default 25
"""
import asyncio
import logging
import os
import random
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
from curl_cffi.requests import AsyncSession
from psycopg.rows import dict_row
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx scrive nei log l'indirizzo completo delle richieste a Telegram, che contiene il token del bot
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("cerca-vinted")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ALLOWED_IDS = {int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()}
INTERVAL = int(os.environ.get("INTERVAL", "300"))
BATCH = max(1, int(os.environ.get("BATCH", "25")))
# massimo di avvisi per ogni giro (i più economici passano, gli altri vengono saltati)
MAX_ALERTS = max(1, int(os.environ.get("MAX_ALERTS", "12")))
# parole che scartano l'annuncio se compaiono nel titolo
EXCLUDE = [w.strip().lower() for w in os.environ.get(
    "EXCLUDE",
    "cravatta,cravatte,cravattino,tie,papillon,orologio,uhr,watch,libro,libri,book,quadro,gioco,giochi,puzzle,profumo,parfum,cover,custodia,peluche,lego,cd,dvd,vinile",
).split(",") if w.strip()]
# marche da controllare spesso (annunci che spariscono in pochi secondi), separate da virgola
FAST_BRANDS = [w.strip().lower() for w in os.environ.get("FAST_BRANDS", "cucinelli").split(",") if w.strip()]
FAST_INTERVAL = max(10, int(os.environ.get("FAST_INTERVAL", "25")))
PROXY_URL = os.environ.get("PROXY_URL") or None  # es. http://utente:password@host:porta
BASE = "https://www.vinted.it"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

KW, PRICE, BRAND, SIZE, BULK, COND = range(6)

# codici "stato" di Vinted: 6 nuovo con cartellino, 1 nuovo senza cartellino, 2 ottime, 3 buone, 4 soddisfacenti
COND_LABELS = {
    "6": "nuovo con cartellino",
    "6,1": "nuovo",
    "6,1,2": "ottime in su",
    "6,1,2,3": "buone in su",
}
COND_WORDS = {
    "cartellino": "6",
    "nuovo": "6,1",
    "ottime": "6,1,2",
    "ottimo": "6,1,2",
    "buone": "6,1,2,3",
    "buono": "6,1,2,3",
    "tutte": None,  # nessun filtro
}


# ----------------------------------------------------------------- database
def _db(query, params=(), fetch=False):
    with psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if fetch else None


async def db(query, params=(), fetch=False):
    return await asyncio.to_thread(_db, query, params, fetch)


def init_db():
    _db(
        """create table if not exists cv_searches (
            id serial primary key,
            chat_id bigint not null,
            keywords text not null,
            max_price numeric,
            brand text,
            size text,
            active boolean default true,
            created_at timestamptz default now())"""
    )
    _db("alter table cv_searches add column if not exists conditions text")
    _db(
        """create table if not exists cv_seen (
            search_id int not null,
            item_id bigint not null,
            seen_at timestamptz default now(),
            primary key (search_id, item_id))"""
    )
    _db("create table if not exists cv_exclude (word text primary key)")
    _db("alter table cv_exclude add column if not exists except_brand text")
    _db(
        """create table if not exists cv_track (
            item_id bigint primary key,
            brand text,
            title text,
            price numeric,
            first_seen timestamptz default now(),
            checked_at timestamptz,
            gone_at timestamptz)"""
    )


# ------------------------------------------------------------------- vinted
class Blocked(Exception):
    pass


API_URL = "https://api.vinted.it/svc-catalogue/items"
_home_info = ["?"]
_client = None
_last_block_alert = 0.0
_offset = 0


async def get_client(force_new=False):
    """Sessione che imita Chrome (anche l'impronta TLS) con i cookie anonimi di Vinted,
    che si ottengono visitando prima la home. Da lì si prendono i due cookie usati come chiave."""
    global _client
    if _client is None or force_new:
        if _client is not None:
            try:
                await _client.close()
            except Exception:
                pass
        proxies = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
        _client = AsyncSession(impersonate="chrome", timeout=30, proxies=proxies)
        h = await _client.get(BASE + "/", headers={"Accept-Language": "it-IT,it;q=0.9"})
        try:
            names = ",".join(sorted(str(k) for k in _client.cookies.keys()))
        except Exception:
            names = "?"
        _home_info[0] = f"home={h.status_code} cookie=[{names[:150]}]"
    return _client


def _cookie(client, name):
    try:
        return client.cookies.get(name)
    except Exception:
        return None


def find_items(o):
    """Trova l'elenco degli annunci nella risposta, qualunque sia la struttura."""
    if isinstance(o, dict):
        for k in ("items", "catalog_items", "results"):
            if isinstance(o.get(k), list):
                return o[k]
        for v in o.values():
            r = find_items(v)
            if r is not None:
                return r
    elif isinstance(o, list):
        if o and all(isinstance(x, dict) for x in o) and any("id" in x for x in o):
            return o
        for x in o:
            r = find_items(x)
            if r is not None:
                return r
    return None


def normalize(it):
    def g(*keys):
        for k in keys:
            v = it.get(k)
            if v not in (None, "", {}):
                return v
        return None

    def name_of(v):
        if isinstance(v, dict):
            return v.get("title") or v.get("name") or ""
        return v or ""

    iid = g("id")
    box = it.get("item_box") if isinstance(it.get("item_box"), dict) else {}
    first = (box.get("first_line") or "").strip()
    label0 = (box.get("accessibility_label") or "")
    m = re.search(r"(?:marque|marca|brand)\s*:\s*([^,]+)", label0, re.I)
    # la prima riga è la marca solo se l'annuncio ne ha una; altrimenti Vinted ci mette il titolo
    first = first if (m and first) else ""
    second = (box.get("second_line") or "").strip()
    label = (box.get("accessibility_label") or "")
    size_box, _, cond_box = second.partition("·")
    status_id = g("status_id", "condition_id")
    status_txt = str(name_of(g("status", "condition", "item_condition")) or "").lower()
    if status_id is None:
        sid, txt = parse_status(cond_box + " | " + label)
        status_id, status_txt = sid, (status_txt or txt)
    return {
        "id": iid,
        "title": g("title", "name") or "",
        "price": g("price", "total_item_price"),
        "brand_title": name_of(g("brand_title", "brand")) or first,
        "size_title": name_of(g("size_title", "size")) or size_box.strip(),
        "status": status_txt,
        "status_id": status_id,
        "url": g("url", "path") or (f"/items/{iid}" if iid else ""),
    }


# stato dell'articolo: Vinted lo scrive in francese o italiano a seconda dell'intestazione
STATUS_PATTERNS = [
    (6, "nuovo con cartellino", ("neuf avec", "nuovo con cartellino", "new with tags")),
    (1, "nuovo senza cartellino", ("neuf sans", "nuovo senza cartellino", "new without tags")),
    (2, "ottime condizioni", ("très bon état", "tres bon etat", "ottime", "ottimo", "very good")),
    (3, "buone condizioni", ("bon état", "bon etat", "buone", "buono", "good")),
    (4, "condizioni soddisfacenti", ("satisfaisant", "soddisfacent", "satisfactory")),
]


def parse_status(text):
    low = (text or "").lower()
    for sid, label, pats in STATUS_PATTERNS:
        if any(p in low for p in pats):
            return sid, label
    return None, ""


async def track(items, s):
    """Salva gli annunci visti per poter contare poi quanti spariscono (venduti)."""
    for item in items:
        if not item.get("id"):
            continue
        brand = (item.get("brand_title") or s.get("brand") or "").strip()
        if not brand:
            continue
        await db(
            "insert into cv_track(item_id,brand,title,price) values(%s,%s,%s,%s) on conflict do nothing",
            (int(item["id"]), brand.lower(), (item.get("title") or "")[:200], item_price(item)),
        )


async def fetch_items(s):
    text = s["keywords"]
    if s["brand"] and s["brand"].lower() not in text.lower():
        text += " " + s["brand"]
    params = {"search_text": text, "order": "newest_first", "page": "1", "per_page": "20"}
    if s["max_price"] is not None:
        params["price_to"] = str(int(s["max_price"]))
    if s.get("conditions"):
        params["status_ids"] = s["conditions"]
    last = None
    dbg = ""
    for attempt in (1, 2):
        client = await get_client(force_new=(attempt == 2))
        token = _cookie(client, "access_token_web")
        anon = _cookie(client, "anon_id")
        base_headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "it-IT,it;q=0.9",
            "Origin": BASE,
            "Referer": BASE + "/",
        }
        if token:
            base_headers["Authorization"] = f"Bearer {token}"
        if anon:
            base_headers["x-anon-id"] = anon
        # prima senza l'intestazione Locale, poi con
        for extra in ({}, {"Locale": "it-IT"}):
            r = await client.get(API_URL, params=params, headers={**base_headers, **extra})
            last = r.status_code
            if r.status_code == 200:
                data = r.json()
                found = find_items(data)
                if found is None:
                    keys = list(data.keys())[:12] if isinstance(data, dict) else type(data).__name__
                    raise RuntimeError(f"risposta 200 senza elenco annunci, chiavi: {keys}")
                return [normalize(x) for x in found if isinstance(x, dict)]
            body = " ".join((r.text or "")[:160].split())
            dbg = f"{_home_info[0]} token={'si' if token else 'NO'} anon={'si' if anon else 'NO'} | {r.status_code} | {body}"
            if r.status_code not in (400, 401, 403, 404, 429):
                raise RuntimeError(dbg)
        if attempt == 1:
            await asyncio.sleep(2)
    raise Blocked(f"HTTP {last} | {dbg}")


def item_price(item):
    p = item.get("price")
    if isinstance(p, dict):
        p = p.get("amount") or p.get("value")
    try:
        return float(p)
    except (TypeError, ValueError):
        return None


def matches(item, s):
    price = item_price(item)
    if s["max_price"] is not None and price is not None and price > float(s["max_price"]):
        return False
    # marca: se Vinted la indica deve corrispondere, altrimenti deve comparire nel titolo
    b = (item.get("brand_title") or "").lower()
    title0 = (item.get("title") or "").lower()
    if s["brand"]:
        toks = [w for w in re.findall(r"[a-zà-ú0-9]+", s["brand"].lower()) if len(w) >= 4] or [s["brand"].lower()]
        hay0 = (b + " " + title0) if b else title0
        if not all(w in hay0 for w in toks):
            return False
    # stato: se Vinted lo indica deve rientrare in quello richiesto
    cond = s.get("conditions")
    if cond:
        allowed_ids = {int(x) for x in cond.split(",")}
        sid = item.get("status_id")
        st = item.get("status") or ""
        if sid is not None:
            try:
                if int(sid) not in allowed_ids:
                    return False
            except (TypeError, ValueError):
                pass
        elif st:
            words = {6: "cartellino", 1: "senza cartellino", 2: "ottim", 3: "buon", 4: "soddisf"}
            ok = any(words[i] in st for i in allowed_ids if i in words)
            if "nuovo" in st and ({6, 1} & allowed_ids):
                ok = True
            if not ok:
                return False
    title = (item.get("title") or "").lower()
    hay_s = title + " " + b
    for w in EXCLUDE:
        if re.search(r"\b" + re.escape(w) + r"\b", title):
            # cravatte e simili: passano solo se la marca è in elenco (es. E. Marinella)
            if w in TIE_WORDS and any(x in hay_s for x in TIE_OK):
                continue
            return False
    # parole escluse da /escludi: valgono anche al plurale (cravatta/cravatte); possono avere un'eccezione
    hay_x = title + " " + b
    for w in _db_exclude:
        if re.search(r"\b" + re.escape(_stem(w)), title):
            exc = _exc_map.get(w, "")
            if exc and exc in hay_x:
                continue
            return False
    # ricerca per materiale: le parole chiave (senza "100%", "puro") devono stare nel titolo
    if not s["brand"]:
        words = [w for w in re.findall(r"[a-zà-ú0-9]+", s["keywords"].lower())
                 if len(w) >= 3 and w not in ("puro", "pura", "100")]
        hay = title + " " + b
        if words and not all(w in hay for w in words):
            return False
    # la taglia si controlla solo se Vinted la indica
    sz = item.get("size_title") or ""
    if s["size"] and sz:
        tokens = [t.lower() for t in re.split(r"[/\s,()]+", sz) if t]
        if s["size"].lower() not in tokens:
            return False
    return True


def format_item(item, s=None):
    warn = ""
    if DEFECT_RE.search(item.get("title") or ""):
        warn += "⚠️ POSSIBILI DIFETTI\n"
    if s and s.get("conditions") and not item.get("status") and item.get("status_id") is None:
        warn += "❓ stato non indicato, controlla\n"
    price = item_price(item)
    bits = [f"{price:g} €" if price is not None else "?"]
    if item.get("brand_title"):
        bits.append(item["brand_title"])
    if item.get("size_title"):
        bits.append(item["size_title"])
    if item.get("status"):
        bits.append(item["status"])
    url = item.get("url") or ""
    if url.startswith("/"):
        url = BASE + url
    # il link va per ultimo: Telegram mostra l'anteprima dell'annuncio
    return warn + f"🆕 {item.get('title', '')}\n💶 " + " • ".join(bits) + f"\n{url}"


TIE_WORDS = {"cravatta", "cravatte", "cravattino", "tie", "papillon"}
TIE_OK = [w.strip().lower() for w in os.environ.get("TIE_OK", "marinella").split(",") if w.strip()]
_db_exclude = []
_exc_map = {}  # parola esclusa -> marca/parola che la fa passare comunque


def _stem(w):
    return w[:-1] if len(w) > 4 and w[-1] in "aeio" else w
DEFECT_RE = re.compile(
    r"difett|macchi|\bbuc[oah]|bucat|strapp|rott[oai]|sdrucit|mancan|tarl|usurat|scolorit|rovinat|danneggiat|infeltrit|\bfori\b|\bforo\b",
    re.I,
)


async def load_exclude():
    global _db_exclude
    try:
        rows = await db("select word, except_brand from cv_exclude", fetch=True)
        _db_exclude = [r["word"] for r in rows]
        _exc_map.clear()
        _exc_map.update({r["word"]: (r["except_brand"] or "").lower().strip() for r in rows})
    except Exception:
        log.exception("lettura esclusioni")


def is_fast(s):
    name = ((s.get("brand") or s.get("keywords") or "")).lower()
    return any(b in name for b in FAST_BRANDS)


_fast_busy = False


async def fast_poll(context: ContextTypes.DEFAULT_TYPE):
    """Controllo rapido delle marche prioritarie: avviso subito, senza limiti di rotazione."""
    global _fast_busy
    if _fast_busy:
        return
    _fast_busy = True
    try:
        await load_exclude()
        all_s = await db("select * from cv_searches where active order by id", fetch=True)
        for s in [x for x in all_s if is_fast(x)]:
            try:
                items = await fetch_items(s)
            except Blocked:
                await asyncio.sleep(60)  # Vinted rallenta: pausa e riprova
                return
            except Exception:
                log.exception("errore ricerca veloce %s", s["id"])
                continue
            rows = await db("select item_id from cv_seen where search_id=%s", (s["id"],), fetch=True)
            seen = {r["item_id"] for r in rows}
            new = [i for i in items if i.get("id") and int(i["id"]) not in seen]
            for item in new:
                await db(
                    "insert into cv_seen(search_id,item_id) values(%s,%s) on conflict do nothing",
                    (s["id"], int(item["id"])),
                )
            if not seen:
                continue  # primo giro: niente avvisi per quelli già presenti
            try:
                await track(new, s)
            except Exception:
                log.exception("track fallito")
            for item in new:
                if matches(item, s):
                    try:
                        await context.bot.send_message(s["chat_id"], "⚡ " + format_item(item, s))
                    except Exception:
                        log.exception("invio fallito")
    finally:
        _fast_busy = False


# ------------------------------------------------------------ controllo job
async def poll(context: ContextTypes.DEFAULT_TYPE):
    global _last_block_alert, _offset
    await load_exclude()
    all_s = await db("select * from cv_searches where active order by id", fetch=True)
    all_s = [s for s in all_s if not is_fast(s)]
    if not all_s:
        return
    # con tante ricerche (es. un elenco di marche) se ne controlla un gruppo per giro, a rotazione
    n = len(all_s)
    start = _offset % n
    searches = [all_s[(start + i) % n] for i in range(min(BATCH, n))]
    _offset = (start + BATCH) % n
    candidates = {}
    for s in searches:
        try:
            items = await fetch_items(s)
        except Blocked as e:
            now = asyncio.get_event_loop().time()
            if now - _last_block_alert > 3600:
                _last_block_alert = now
                await context.bot.send_message(
                    s["chat_id"], f"⚠️ Vinted mi sta bloccando ({e}). Riprovo al prossimo giro."
                )
            return
        except Exception:
            log.exception("errore ricerca %s", s["id"])
            continue

        rows = await db("select item_id from cv_seen where search_id=%s", (s["id"],), fetch=True)
        seen = {r["item_id"] for r in rows}
        try:
            await track([i for i in items if i.get("id") and int(i["id"]) not in seen], s)
        except Exception:
            log.exception("track fallito")
        if not seen:
            # ricerca appena creata (es. con /marche): gli annunci già presenti non si segnalano
            for item in items:
                if item.get("id"):
                    await db(
                        "insert into cv_seen(search_id,item_id) values(%s,%s) on conflict do nothing",
                        (s["id"], int(item["id"])),
                    )
            await asyncio.sleep(random.uniform(3, 6))
            continue
        new = [i for i in items if i.get("id") and int(i["id"]) not in seen]
        for item in new:
            if matches(item, s):
                pr = item_price(item)
                candidates.setdefault((s["chat_id"], int(item["id"])), (pr if pr is not None else 9999, item, s))
        for item in new:
            await db(
                "insert into cv_seen(search_id,item_id) values(%s,%s) on conflict do nothing",
                (s["id"], int(item["id"])),
            )
        await asyncio.sleep(random.uniform(3, 6))

    # invio: per ogni chat solo i MAX_ALERTS più economici del giro
    by_chat = {}
    for (chat_id, _iid), (pr, item, srch) in candidates.items():
        by_chat.setdefault(chat_id, []).append((pr, item, srch))
    for chat_id, lst in by_chat.items():
        lst.sort(key=lambda x: x[0])
        for pr, item, srch in lst[:MAX_ALERTS]:
            try:
                await context.bot.send_message(chat_id, format_item(item, srch))
            except Exception:
                log.exception("invio fallito")
        if len(lst) > MAX_ALERTS:
            try:
                await context.bot.send_message(chat_id, f"… altri {len(lst) - MAX_ALERTS} annunci saltati (restano i più economici).")
            except Exception:
                pass


# ------------------------------------------------- annunci spariti (venduti)
async def item_is_gone(item_id):
    """True se l'annuncio non è più acquistabile, False se è online, None se non si capisce."""
    client = await get_client()
    r = await client.get(f"{BASE}/items/{item_id}", headers={"Accept-Language": "it-IT,it;q=0.9"})
    if r.status_code in (404, 410):
        return True
    if r.status_code != 200:
        return None
    txt = r.text or ""
    if '"is_closed":true' in txt or '"is_hidden":true' in txt:
        return True
    if '"is_closed":false' in txt or '"can_buy":true' in txt:
        return False
    return None


async def check_gone(context: ContextTypes.DEFAULT_TYPE):
    rows = await db(
        """select item_id from cv_track
           where gone_at is null and first_seen < now() - interval '6 hours'
             and first_seen > now() - interval '7 days'
           order by coalesce(checked_at, first_seen) limit 40""",
        fetch=True,
    )
    for r in rows:
        try:
            gone = await item_is_gone(r["item_id"])
        except Exception:
            log.exception("controllo %s", r["item_id"])
            break
        if gone is True:
            await db("update cv_track set gone_at=now(), checked_at=now() where item_id=%s", (r["item_id"],))
        else:
            await db("update cv_track set checked_at=now() where item_id=%s", (r["item_id"],))
        await asyncio.sleep(random.uniform(2, 4))


async def escludi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    raw = " ".join(context.args).lower()
    before, _, exc = raw.partition(" tranne ")
    exc = exc.strip()
    words = [w.strip() for w in before.replace(",", " ").split() if w.strip()]
    if not words:
        await update.message.reply_text(
            "Scrivi le parole da escludere, es. /escludi cravatte foulard\n"
            "Con eccezione: /escludi cravatte tranne marinella"
        )
        return
    for w in words:
        await db(
            "insert into cv_exclude(word, except_brand) values(%s,%s) "
            "on conflict (word) do update set except_brand=excluded.except_brand",
            (w, exc or None),
        )
    await update.message.reply_text(
        "🚫 Escluse: " + ", ".join(words) + (f" (tranne {exc})" if exc else "")
        + "\nLe parole si controllano nel titolo."
    )


async def includi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    words = [w.strip().lower() for w in " ".join(context.args).replace(",", " ").split() if w.strip()]
    for w in words:
        await db("delete from cv_exclude where word=%s", (w,))
    await update.message.reply_text("✅ Tolte dall'elenco: " + (", ".join(words) or "nessuna"))


async def esclusioni(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await load_exclude()
    await update.message.reply_text(
        "🚫 Parole escluse:\n" + ", ".join(sorted(set(EXCLUDE + [w + (f" (tranne {_exc_map[w]})" if _exc_map.get(w) else "") for w in _db_exclude]))) +
        "\n\nAggiungi: /escludi parola\nToglie dall'elenco: /includi parola (solo quelle aggiunte da qui)"
    )


async def debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mostra i campi grezzi del primo annuncio che Vinted restituisce per la prima ricerca attiva."""
    if not allowed(update):
        return
    rows = await db("select * from cv_searches where active and chat_id=%s order by id limit 1",
                    (update.effective_chat.id,), fetch=True)
    if not rows:
        await update.message.reply_text("Nessuna ricerca attiva.")
        return
    try:
        client = await get_client()
        s = rows[0]
        r = await client.get(API_URL, params={"search_text": s["keywords"], "order": "newest_first", "per_page": "3"},
                             headers={"Accept": "application/json", "Accept-Language": "it-IT,it;q=0.9"})
        found = find_items(r.json()) or []
        if not found:
            await update.message.reply_text(f"Nessun annuncio (HTTP {r.status_code}).")
            return
        import json
        raw = json.dumps(found[0], ensure_ascii=False)[:3500]
        await update.message.reply_text("Primo annuncio grezzo:\n" + raw)
    except Exception as e:
        await update.message.reply_text(f"Errore: {type(e).__name__}: {str(e)[:300]}")


async def tendenze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    rows = await db(
        """select brand, count(*) as visti, count(gone_at) as spariti,
                  round(avg(price) filter (where gone_at is not null)::numeric, 0) as prezzo
           from cv_track where first_seen > now() - interval '7 days'
           group by brand having count(*) >= 3
           order by count(gone_at) desc, count(*) desc limit 20""",
        fetch=True,
    )
    if not rows:
        await update.message.reply_text("Ancora pochi dati: ripassa tra un paio di giorni.")
        return
    lines = ["📈 Marche, ultimi 7 giorni (visti → spariti):"]
    for r in rows:
        pct = round(100 * r["spariti"] / r["visti"])
        pr = f" • ~{int(r['prezzo'])} €" if r["prezzo"] is not None else ""
        lines.append(f"{r['brand'].title()}: {r['visti']} → {r['spariti']} ({pct}%){pr}")
    lines.append("\nSpariti = venduti o tolti dal venditore.")
    await update.message.reply_text("\n".join(lines))


# ---------------------------------------------------------------- comandi
def allowed(update: Update) -> bool:
    return not ALLOWED_IDS or update.effective_user.id in ALLOWED_IDS


def skip_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("Salta ⏭", callback_data="skip")]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "Ciao! Ti avviso quando compaiono nuovi annunci su Vinted.\n\n"
        "/aiuto – spiegazione passo passo\n"
        "/nuova – crea una ricerca\n/marche – aggiungi tante marche insieme\n/materiali – cerca per materiale (es. 100% cashmere)\n"
        "/lista – vedi le ricerche\n/rimuovi – togli una ricerca\n/svuota – togli tutte le ricerche"
    )


HELP = (
    "📖 Come si usa, passo passo\n\n"
    "1️⃣ Scrivi /nuova per creare una ricerca.\n"
    "2️⃣ Il bot ti chiede 4 cose, una alla volta:\n"
    "   • Parole chiave (es. giacca barbour)\n"
    "   • Prezzo massimo in € (solo il numero, es. 40)\n"
    "   • Marca (es. Barbour)\n"
    "   • Taglia (es. M, 42, 38)\n"
    "   • Condizioni minime (nuovo, ottime in su, buone in su, tutte)\n"
    "   Prezzo, marca, taglia e condizioni sono facoltativi: tocca «Salta ⏭» o «Tutte».\n"
    "3️⃣ Fatto: il bot ti scrive qui appena compare un nuovo annuncio che corrisponde. "
    "Gli annunci già presenti non vengono segnalati.\n\n"
    "Altri comandi:\n"
    "/marche – incolli un elenco di marche (una per riga, prezzo e condizioni dopo «;», es. Canali; 40; ottime) "
    "e crea tante ricerche in una volta\n"
    "/materiali – come /marche, ma per materiali o parole (es. 100% cashmere; 30; ottime)\n"
    "/lista – vedi le tue ricerche attive\n"
    "/rimuovi – togli una ricerca\n"
    "/svuota – togli tutte le tue ricerche\n"
    "/annulla – esci da una domanda a metà\n\n"
    "Le ricerche sono personali: ognuno vede e gestisce solo le sue.\n"
    "Il controllo parte ogni pochi minuti: più ricerche hai, più tempo serve per un giro completo. "
    "Meglio poche ricerche precise (con prezzo massimo) che tantissime generiche."
)


async def aiuto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(HELP)


async def nuova(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return ConversationHandler.END
    context.user_data.clear()
    await update.message.reply_text("Cosa cerchi? Scrivi le parole chiave (es. giacca barbour).")
    return KW


async def got_kw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["keywords"] = update.message.text.strip()
    await update.message.reply_text("Prezzo massimo in €? (solo il numero)", reply_markup=skip_kb())
    return PRICE


async def got_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        context.user_data["max_price"] = None
        target = update.callback_query.message
    else:
        try:
            context.user_data["max_price"] = float(update.message.text.replace(",", ".").strip())
        except ValueError:
            await update.message.reply_text("Scrivi solo un numero, es. 40", reply_markup=skip_kb())
            return PRICE
        target = update.message
    await target.reply_text("Marca? (es. Barbour)", reply_markup=skip_kb())
    return BRAND


async def got_brand(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        context.user_data["brand"] = None
        target = update.callback_query.message
    else:
        context.user_data["brand"] = update.message.text.strip()
        target = update.message
    await target.reply_text("Taglia? (es. M, 42, 38)", reply_markup=skip_kb())
    return SIZE


async def got_size(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
        context.user_data["size"] = None
        target = update.callback_query.message
    else:
        context.user_data["size"] = update.message.text.strip()
        target = update.message

    await target.reply_text("Condizioni minime?", reply_markup=cond_kb())
    return COND


def cond_kb():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Nuovo con cartellino", callback_data="cond:6")],
            [InlineKeyboardButton("Nuovo (anche senza cartellino)", callback_data="cond:6,1")],
            [InlineKeyboardButton("Ottime in su", callback_data="cond:6,1,2")],
            [InlineKeyboardButton("Buone in su", callback_data="cond:6,1,2,3")],
            [InlineKeyboardButton("Tutte ⏭", callback_data="cond:")],
        ]
    )


async def got_cond(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    context.user_data["conditions"] = q.data.split(":", 1)[1] or None
    target = q.message
    d = context.user_data
    row = await db(
        "insert into cv_searches(chat_id,keywords,max_price,brand,size,conditions) "
        "values(%s,%s,%s,%s,%s,%s) returning *",
        (target.chat_id, d["keywords"], d.get("max_price"), d.get("brand"), d.get("size"), d.get("conditions")),
        fetch=True,
    )
    s = row[0]
    # base di partenza: gli annunci già presenti non vengono segnalati
    try:
        items = await fetch_items(s)
        for item in items:
            if item.get("id"):
                await db(
                    "insert into cv_seen(search_id,item_id) values(%s,%s) on conflict do nothing",
                    (s["id"], int(item["id"])),
                )
        ok = [i for i in items if matches(i, s)]
        extra = f"\nLetti da Vinted: {len(items)} annunci, {len(ok)} corrispondono ai tuoi filtri."
        for item in ok[:3]:
            await target.reply_text("Esempio (già presente, non è un nuovo avviso):\n" + format_item(item))
    except Exception as e:
        log.warning("baseline fallita: %s", e)
        extra = (
            "\n(Non sono riuscito a leggere Vinted ora: potresti ricevere anche annunci già esistenti.)"
            f"\nDiagnosi: proxy {'attivo' if PROXY_URL else 'NON impostato'} | {type(e).__name__}: {str(e)[:700]}"
        )
    await target.reply_text(f"✅ Ricerca #{s['id']} attiva:\n{describe(s)}{extra}")
    return ConversationHandler.END


async def annulla(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Annullato.")
    return ConversationHandler.END


def describe(s):
    parts = [f"🔎 {s['keywords']}"]
    if s["max_price"] is not None:
        parts.append(f"💶 max {float(s['max_price']):g} €")
    if s["brand"]:
        parts.append(f"🏷 {s['brand']}")
    if s["size"]:
        parts.append(f"📏 {s['size']}")
    if s.get("conditions"):
        parts.append("✨ " + COND_LABELS.get(s["conditions"], s["conditions"]))
    return " • ".join(parts)


async def lista(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    rows = await db(
        "select * from cv_searches where chat_id=%s and active order by id",
        (update.effective_chat.id,),
        fetch=True,
    )
    if not rows:
        await update.message.reply_text("Nessuna ricerca attiva. Usa /nuova.")
        return
    lines = [f"#{r['id']}  {describe(r)}" for r in rows]
    chunk = ""
    for ln in lines:
        if len(chunk) + len(ln) + 1 > 3500:
            await update.message.reply_text(chunk)
            chunk = ""
        chunk += ln + "\n"
    if chunk:
        await update.message.reply_text(chunk)


async def rimuovi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    rows = await db(
        "select * from cv_searches where chat_id=%s and active order by id",
        (update.effective_chat.id,),
        fetch=True,
    )
    if not rows:
        await update.message.reply_text("Nessuna ricerca da rimuovere.")
        return
    kb = [[InlineKeyboardButton(f"🗑 #{r['id']} {r['keywords'][:30]}", callback_data=f"del:{r['id']}")] for r in rows[:30]]
    extra = f"\n(Mostro le prime 30 su {len(rows)}. Per toglierle tutte: /svuota)" if len(rows) > 30 else ""
    await update.message.reply_text("Quale ricerca vuoi togliere?" + extra, reply_markup=InlineKeyboardMarkup(kb))


async def on_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    sid = int(q.data.split(":")[1])
    await db("update cv_searches set active=false where id=%s and chat_id=%s", (sid, q.message.chat_id))
    await db("delete from cv_seen where search_id=%s", (sid,))
    await q.message.edit_text(f"Ricerca #{sid} rimossa.")


async def materiali(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return ConversationHandler.END
    context.user_data["bulk_mode"] = "mat"
    await update.message.reply_text(
        "Incolla l'elenco dei materiali o delle parole da cercare, una per riga, in un solo messaggio.\n"
        "Prezzo massimo e condizioni sono facoltativi, dopo il punto e virgola.\n"
        "Condizioni: cartellino, nuovo, ottime (= ottime in su), buone (= buone in su), tutte.\n\n"
        "100% cashmere; 30; ottime\nPura seta; 20\nAlpaca\n\n/annulla per uscire."
    )
    return BULK


async def marche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return ConversationHandler.END
    context.user_data.pop("bulk_mode", None)
    await update.message.reply_text(
        "Incolla l'elenco delle marche, una per riga, in un solo messaggio.\n"
        "Prezzo massimo e condizioni sono facoltativi, dopo il punto e virgola.\n"
        "Condizioni: cartellino, nuovo, ottime (= ottime in su), buone (= buone in su), tutte.\n\n"
        "Canali; 40; ottime\nMalo; 30\nTod's\n\n/annulla per uscire."
    )
    return BULK


async def got_bulk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    mat = context.user_data.pop("bulk_mode", None) == "mat"
    rows = await db(
        "select lower(keywords) as b from cv_searches where chat_id=%s and active and brand is null"
        if mat
        else "select lower(brand) as b from cv_searches where chat_id=%s and active and brand is not null",
        (chat_id,),
        fetch=True,
    )
    have = {r["b"] for r in rows}
    added = skipped = 0
    for line in update.message.text.splitlines():
        name, _, rest = line.partition(";")
        price, _, cond = rest.partition(";")
        code = COND_WORDS.get(cond.strip().lower())
        name = name.strip().rstrip(",").strip()
        if not name:
            continue
        if name.lower() in have or added >= 300:
            skipped += 1
            continue
        try:
            mp = float(price.replace(",", ".").strip()) if price.strip() else None
        except ValueError:
            mp = None
        await db(
            "insert into cv_searches(chat_id,keywords,max_price,brand,size,conditions) values(%s,%s,%s,%s,%s,%s)",
            (chat_id, name, mp, None if mat else name, None, code),
        )
        have.add(name.lower())
        added += 1
    await update.message.reply_text(
        f"✅ Aggiunte {added} " + ("ricerche per materiale" if mat else "marche") + (f" ({skipped} già presenti o saltate)" if skipped else "") + ".\n"
        f"Ne controllo {BATCH} ogni {INTERVAL // 60} minuti, a rotazione. "
        "Gli annunci già presenti non vengono segnalati."
    )
    return ConversationHandler.END


async def svuota(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    cid = update.effective_chat.id
    await db("delete from cv_seen where search_id in (select id from cv_searches where chat_id=%s)", (cid,))
    await db("update cv_searches set active=false where chat_id=%s", (cid,))
    await update.message.reply_text("Tutte le ricerche sono state tolte.")


# --------------------------------------------------------- server per Render
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


def run_health():
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), Health).serve_forever()


def main():
    init_db()
    threading.Thread(target=run_health, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).build()

    flow = ConversationHandler(
        entry_points=[CommandHandler("nuova", nuova)],
        states={
            KW: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_kw)],
            PRICE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_price),
                CallbackQueryHandler(got_price, pattern="^skip$"),
            ],
            BRAND: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_brand),
                CallbackQueryHandler(got_brand, pattern="^skip$"),
            ],
            SIZE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, got_size),
                CallbackQueryHandler(got_size, pattern="^skip$"),
            ],
            COND: [CallbackQueryHandler(got_cond, pattern="^cond:")],
        },
        fallbacks=[CommandHandler("annulla", annulla)],
    )
    bulk = ConversationHandler(
        entry_points=[CommandHandler("marche", marche), CommandHandler("materiali", materiali)],
        states={BULK: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_bulk)]},
        fallbacks=[CommandHandler("annulla", annulla)],
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("aiuto", aiuto))
    app.add_handler(CommandHandler("help", aiuto))
    app.add_handler(flow)
    app.add_handler(bulk)
    app.add_handler(CommandHandler("tendenze", tendenze))
    app.add_handler(CommandHandler("debug", debug))
    app.add_handler(CommandHandler("escludi", escludi))
    app.add_handler(CommandHandler("includi", includi))
    app.add_handler(CommandHandler("esclusioni", esclusioni))
    app.add_handler(CommandHandler("svuota", svuota))
    app.add_handler(CommandHandler("lista", lista))
    app.add_handler(CommandHandler("rimuovi", rimuovi))
    app.add_handler(CallbackQueryHandler(on_delete, pattern="^del:"))
    app.job_queue.run_repeating(poll, interval=INTERVAL, first=20)
    app.job_queue.run_repeating(fast_poll, interval=FAST_INTERVAL, first=30)
    app.job_queue.run_repeating(check_gone, interval=6 * 3600, first=3600)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
