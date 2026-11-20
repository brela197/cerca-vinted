"""
Bot Telegram "Cerca Vinted": ti avvisa quando compaiono nuovi annunci su Vinted.it
che corrispondono alle tue ricerche (parole chiave + prezzo max + marca + taglia).

Variabili d'ambiente su Render:
  BOT_TOKEN      token del NUOVO bot (da BotFather)
  DATABASE_URL   connection string Postgres (Supabase, quella del pooler)
  ALLOWED_IDS    (facoltativo) id Telegram autorizzati, separati da virgola
  INTERVAL       (facoltativo) secondi tra un controllo e l'altro, default 300
  PROXY_URL      (facoltativo) proxy residenziale, es. http://utente:password@host:porta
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
PROXY_URL = os.environ.get("PROXY_URL") or None  # es. http://utente:password@host:porta
BASE = "https://www.vinted.it"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

KW, PRICE, BRAND, SIZE = range(4)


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
    _db(
        """create table if not exists cv_seen (
            search_id int not null,
            item_id bigint not null,
            seen_at timestamptz default now(),
            primary key (search_id, item_id))"""
    )


# ------------------------------------------------------------------- vinted
class Blocked(Exception):
    pass


API_URL = "https://api.vinted.it/svc-catalogue/items"
_home_info = ["?"]
_client = None
_last_block_alert = 0.0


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
    return {
        "id": iid,
        "title": g("title", "name") or "",
        "price": g("price", "total_item_price"),
        "brand_title": name_of(g("brand_title", "brand")),
        "size_title": name_of(g("size_title", "size")),
        "url": g("url", "path") or (f"/items/{iid}" if iid else ""),
    }


async def fetch_items(s):
    text = s["keywords"] + (" " + s["brand"] if s["brand"] else "")
    params = {"search_text": text, "order": "newest_first", "page": "1", "per_page": "20"}
    if s["max_price"] is not None:
        params["price_to"] = str(int(s["max_price"]))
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
    # la marca è già nella ricerca: se Vinted non indica la marca, ci fidiamo
    b = (item.get("brand_title") or "").lower()
    if s["brand"] and b and s["brand"].lower() not in b and s["brand"].lower() not in (item.get("title") or "").lower():
        return False
    # la taglia si controlla solo se Vinted la indica
    sz = item.get("size_title") or ""
    if s["size"] and sz:
        tokens = [t.lower() for t in re.split(r"[/\s,()]+", sz) if t]
        if s["size"].lower() not in tokens:
            return False
    return True


def format_item(item):
    price = item_price(item)
    bits = [f"{price:g} €" if price is not None else "?"]
    if item.get("brand_title"):
        bits.append(item["brand_title"])
    if item.get("size_title"):
        bits.append(item["size_title"])
    url = item.get("url") or ""
    if url.startswith("/"):
        url = BASE + url
    # il link va per ultimo: Telegram mostra l'anteprima dell'annuncio
    return f"🆕 {item.get('title', '')}\n💶 " + " • ".join(bits) + f"\n{url}"


# ------------------------------------------------------------ controllo job
async def poll(context: ContextTypes.DEFAULT_TYPE):
    global _last_block_alert
    searches = await db("select * from cv_searches where active", fetch=True)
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
        new = [i for i in items if i.get("id") and int(i["id"]) not in seen]
        sent = 0
        for item in reversed(new):  # dal più vecchio al più recente
            if matches(item, s) and sent < 10:
                try:
                    await context.bot.send_message(s["chat_id"], format_item(item))
                    sent += 1
                except Exception:
                    log.exception("invio fallito")
        for item in new:
            await db(
                "insert into cv_seen(search_id,item_id) values(%s,%s) on conflict do nothing",
                (s["id"], int(item["id"])),
            )
        await asyncio.sleep(random.uniform(3, 6))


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
        "/nuova – crea una ricerca\n/lista – vedi le ricerche\n/rimuovi – togli una ricerca"
    )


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

    d = context.user_data
    row = await db(
        "insert into cv_searches(chat_id,keywords,max_price,brand,size) "
        "values(%s,%s,%s,%s,%s) returning *",
        (target.chat_id, d["keywords"], d.get("max_price"), d.get("brand"), d.get("size")),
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
    await update.message.reply_text("\n".join(f"#{r['id']}  {describe(r)}" for r in rows))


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
    kb = [[InlineKeyboardButton(f"🗑 #{r['id']} {r['keywords'][:30]}", callback_data=f"del:{r['id']}")] for r in rows]
    await update.message.reply_text("Quale ricerca vuoi togliere?", reply_markup=InlineKeyboardMarkup(kb))


async def on_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    sid = int(q.data.split(":")[1])
    await db("update cv_searches set active=false where id=%s and chat_id=%s", (sid, q.message.chat_id))
    await db("delete from cv_seen where search_id=%s", (sid,))
    await q.message.edit_text(f"Ricerca #{sid} rimossa.")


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
        },
        fallbacks=[CommandHandler("annulla", annulla)],
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(flow)
    app.add_handler(CommandHandler("lista", lista))
    app.add_handler(CommandHandler("rimuovi", rimuovi))
    app.add_handler(CallbackQueryHandler(on_delete, pattern="^del:"))
    app.job_queue.run_repeating(poll, interval=INTERVAL, first=20)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
