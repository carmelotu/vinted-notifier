#!/usr/bin/env python3
"""
Vinted Notifier / Cacciatore di affari: controlla ricerche su Vinted e invia
una notifica Telegram per ogni nuovo articolo.

Se una ricerca ha "margine_min" (o "valore"), diventa una ricerca "affari":
lo script stima quanto vale l'articolo (prezzo mediano degli annunci simili su Vinted, o il
valore che scrivi tu), calcola il margine e ti avvisa solo se conviene, scartando
falsi dichiarati e taglie che non ti interessano.

Uso:
    python vinted_notifier.py            # gira in continuo
    python vinted_notifier.py --once     # un solo controllo (per cron / GitHub Actions)
    python vinted_notifier.py --test     # invia un messaggio di prova su Telegram
    python vinted_notifier.py --once --dry-run   # stampa le notifiche invece di mandarle
"""
import argparse
import html
import json
import os
import re
import random
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qsl, urlencode

import requests

import controllo_falsi

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"
SEEN_FILE = BASE_DIR / "seen_items.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)

# Ogni quanto ricalcolare il valore di mercato di una ricerca
MARKET_CACHE_SECONDS = 6 * 3600
# Servono almeno questi annunci per fidarsi della stima
MARKET_MIN_SAMPLES = 5

# Parole che fanno scartare l'annuncio se compaiono nel titolo
FAKE_WORDS = ["replica", "fake", "falso", "falsa", "falsi", "false", "imitazione", "non originale",
              "non originali", "inspired", "ispirata", "ispirato", "ispirate", "ispirati", "1:1",
              "aaa", "lookalike", "copia", "réplique", "replique", "replik", "fälschung",
              "imitación", "falsificación", "not original", "unoriginal"]
# Altre parole sospette nel titolo ("tipo Jordan", "stile Nike")
FAKE_TITLE_WORDS = ["tipo", "stile", "simil", "similar", "estilo", "style", "type", "façon", "look"]
# Non sono articoli ma confezioni e accessori del brand: sempre scartati
JUNK_WORDS = ["dust bag", "dustbag", "sacchetto", "busta", "paper bag", "sac en papier", "packaging",
              "scatola vuota", "solo scatola", "only box", "empty box", "boîte vide", "custodia", "etui",
              "étui", "nastro", "ribbon", "cartellino", "gift box", "scatola regalo"]


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg, flush=True)


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def parse_eur(text):
    """'1.234,50 €' / '15.00 €' / '240' -> float (None se non è un prezzo)."""
    if text is None:
        return None
    s = re.sub(r"[^\d.,]", "", str(text))
    if not s:
        return None
    if "," in s and "." in s:
        # il separatore che compare per ultimo è quello dei decimali
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    elif s.count(".") > 1 or re.fullmatch(r"\d{1,3}\.\d{3}", s):
        s = s.replace(".", "")  # punto delle migliaia: 2.000 €
    try:
        return float(s)
    except ValueError:
        return None


def fmt_eur(value):
    if value is None:
        return "?"
    if abs(value - round(value)) < 0.005:
        return f"{int(round(value))} €"
    return f"{value:.2f} €".replace(".", ",")


def strip_price_filters(url):
    """Toglie i filtri di prezzo da un URL di ricerca (serve per stimare il valore di mercato)."""
    u = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(u.query) if k not in ("price_to", "price_from")]
    return u._replace(query=urlencode(query, safe="[]")).geturl()


# ---------------------------------------------------------------- Vinted

def normalize_vinted_url(search_url, page=1):
    """Controlla l'URL della ricerca e forza l'ordinamento per data (più recenti prima)."""
    u = urlparse(search_url.strip())
    if not u.netloc or "vinted" not in u.netloc:
        raise ValueError(f"Non sembra un URL di Vinted: {search_url}")
    query = [(k, v) for k, v in parse_qsl(u.query) if k not in ("order", "page", "time", "search_id")]
    query.append(("order", "newest_first"))
    if page > 1:
        query.append(("page", str(page)))
    domain = f"{u.scheme or 'https'}://{u.netloc}"
    return domain, f"{domain}{u.path or '/catalog'}?{urlencode(query, safe='[]')}"


class VintedClient:
    """Legge la pagina dei risultati di ricerca del sito, come farebbe un browser.

    Da settembre 2026 le API di Vinted restituiscono gli articoli del mercato del
    paese da cui arriva la richiesta (per GitHub: Stati Uniti), mentre la pagina
    del sito rispetta dominio e filtri.
    """

    def __init__(self):
        self.sessions = {}

    def _session(self, domain, refresh=False):
        if refresh or domain not in self.sessions:
            s = requests.Session()
            s.headers.update({
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
            })
            s.get(domain + "/", timeout=20)
            self.sessions[domain] = s
        return self.sessions[domain]

    def search(self, search_url, page=1):
        domain, url = normalize_vinted_url(search_url, page)
        for attempt in range(2):
            r = self._session(domain, refresh=attempt > 0).get(url, timeout=30)
            if r.status_code in (401, 403) and attempt == 0:
                continue  # cookie scaduti: rinnova la sessione e riprova
            if r.status_code == 429:
                raise RuntimeError("Vinted sta limitando le richieste (429): aumenta l'intervallo")
            r.raise_for_status()
            items = parse_vinted_html(r.text, domain)
            if not items and "feed-grid" not in r.text:
                raise RuntimeError("Pagina di Vinted senza articoli leggibili: forse è cambiato il sito")
            return items
        raise RuntimeError(f"Accesso negato da Vinted (HTTP {r.status_code})")


# Da fine 2026 il titolo non è più un attributo del link: si legge dall'"alt" della foto
ITEM_LINK_RE = re.compile(
    r'<a href="(/items/(\d+)[^"?]*)[^"]*"[^>]*data-testid="product-item-id-\d+--overlay-link"[^>]*>')
ITEM_TITLE_ATTR_RE = re.compile(r'title="([^"]*)"')
ITEM_IMG_RE = re.compile(r'<img [^>]*data-testid="product-item-id-(\d+)--image--img"[^>]*>')
SRC_RE = re.compile(r'src="([^"]+)"')
ALT_RE = re.compile(r'alt="([^"]*)"')
PRICE_RE = re.compile(r"^\d[\d.,]*\s?€$")
FIELD_KEYS = {"brand": "brand", "marca": "brand", "condizioni": "status", "taglia": "size"}


def parse_vinted_title(text):
    """'Titolo, Brand: X, Condizioni: Y, Taglia: L, 15.00 €, 16.45 €' -> campi."""
    parts = [p.strip() for p in html.unescape(text).split(", ")]
    prices = []
    while parts and PRICE_RE.match(parts[-1]):
        prices.insert(0, parts.pop())
    fields, title_parts = {}, []
    for p in parts:
        key, sep, value = p.partition(": ")
        if sep and key.lower() in FIELD_KEYS and value:
            fields[FIELD_KEYS[key.lower()]] = value
        elif not fields:
            title_parts.append(p)
    price = parse_eur(prices[0]) if prices else None
    total = parse_eur(prices[1]) if len(prices) > 1 else None
    return {
        "title": ", ".join(title_parts) or "(senza titolo)",
        "price": price,
        "total": total,
        "brand": fields.get("brand", ""),
        "size": fields.get("size", ""),
        "status": fields.get("status", ""),
    }


def parse_vinted_html(page, domain):
    photos, alts = {}, {}
    for m in ITEM_IMG_RE.finditer(page):
        tag, item_id = m.group(0), m.group(1)
        src, alt = SRC_RE.search(tag), ALT_RE.search(tag)
        if src:
            photos.setdefault(item_id, html.unescape(src.group(1)))
        if alt:
            alts.setdefault(item_id, alt.group(1))
    items, seen_ids = [], set()
    for m in ITEM_LINK_RE.finditer(page):
        href, item_id = m.group(1), m.group(2)
        if item_id in seen_ids:
            continue
        seen_ids.add(item_id)
        title_attr = ITEM_TITLE_ATTR_RE.search(m.group(0))
        text = alts.get(item_id) or (title_attr.group(1) if title_attr else "")
        items.append({"id": item_id, "url": domain + html.unescape(href),
                      "photo": photos.get(item_id), **parse_vinted_title(text)})
    return items


# ---------------------------------------------------------------- affari

def has_word(text, word):
    return re.search(r"(?<![\w])" + re.escape(word) + r"(?![\w])", text) is not None


def fake_reason(item, extra_words=(), brands=None, allowed=()):
    title = item["title"].lower()
    allowed = {w.lower() for w in allowed}
    for w in list(FAKE_WORDS) + JUNK_WORDS + [w.lower() for w in extra_words]:
        if w not in allowed and has_word(title, w):
            return w
    for w in FAKE_TITLE_WORDS:
        if brands:
            # "tipo Jordan", "estilo Barbour", "style C.P. Company": sospetto solo se seguito dal brand
            for b in brands:
                rx = re.escape(w) + r"\s+(?:di\s+|de\s+)?" + r"[\s.']*".join(map(re.escape, norm(b)))
                if re.search(r"(?<![\w])" + rx, title):
                    return f"{w} {b}"
        elif has_word(title, w):
            return w
    return None


def size_ok(item, sizes):
    if not sizes:
        return True
    if not item["size"] or item["size"].lower().strip() in ("taglia unica", "unica", "one size", "tu", "altro"):
        # niente taglia: di solito accessori, scatole, borse (accettati solo con "senza taglia")
        return "senza taglia" in [str(s).lower() for s in sizes]
    size = item["size"].lower().strip()
    tokens = set(re.split(r"[\s/|]+", size)) | {size}
    return any(str(s).lower().strip() in tokens for s in sizes)


def cost_of(item):
    return item["total"] or item["price"]


# Tipi di articolo: ogni annuncio si confronta solo con annunci dello stesso tipo.
# Ordine importante: i più specifici prima. Titoli in italiano, francese, tedesco, spagnolo, inglese.
TYPE_RULES = [
    ("borsa", r"\bbors[ae]\b|\bbag\b|handbag|\bsac\b|bolso|pochette|clutch|\btote\b|shopper|zaino|backpack|"
              r"rucksack|marsupio|handtasche|umhängetasche|crossbody|tracolla|baguette"),
    ("cintura", r"cintur|\bbelt\b|ceinture|gürtel|cinturón"),
    ("occhiali", r"occhial|sunglasses|lunettes|sonnenbrille|gafas"),
    ("portafoglio", r"portafogli|wallet|portefeuille|geldbörse|cartera|portacarte|card holder|cardholder"),
    ("piumino", r"piumin|doudoune|daunen|down jacket|puffer|plumas|nuptse"),
    ("gilet", r"gilet|smanicat|vest\b|weste|chaleco|bodywarmer"),
    ("pile", r"\bpile\b|fleece|polaire|forro polar"),
    ("felpa", r"felpa\b|felpe\b|capuche|kapuze|hoodie|sweat|pullover con cappuccio|sudadera|kapuzen|crewneck"),
    ("maglione", r"maglion|maglia di lana|cardigan|pull\b|knit|strick|jersey de punto|jumper|sweater"),
    ("polo", r"\bpolo\b"),
    ("t-shirt", r"t[\s-]?shirt|tee\b|teeshirt|maglietta|camiseta"),
    ("camicia", r"camici|chemise|hemd|camisa|shirt\b|overshirt"),
    ("giacca", r"giacc|giubb|jacket|jacke|veste|chaqueta|parka|cappott|manteau|coat|blouson|bomber|anorak|windbreaker|softshell|gore-?tex|beta|atom"),
    ("jeans", r"jeans|denim"),
    ("pantaloni", r"pantal|trouser|pants|hose|cargo|chino|jogger"),
    ("shorts", r"short|bermuda"),
    ("jordan 1", r"jordan\s*1\b|aj1\b"),
    ("jordan 3", r"jordan\s*3\b"),
    ("jordan 4", r"jordan\s*4\b|aj4\b"),
    ("jordan 11", r"jordan\s*11\b"),
    ("jordan altre", r"jordan"),
    ("dunk", r"dunk"),
    ("air max 90", r"air\s*max\s*90\b|am90\b"),
    ("air max 95", r"air\s*max\s*95\b|am95\b"),
    ("air max 97", r"air\s*max\s*97\b"),
    ("air max 1", r"air\s*max\s*1\b"),
    ("air max plus", r"air\s*max\s*plus|\btn\b|requin"),
    ("air max altre", r"air\s*max"),
    ("air force 1", r"air\s*force|\baf1\b"),
    ("vomero", r"vomero"),
    ("p-6000", r"p-?6000"),
    ("blazer", r"blazer"),
    ("cortez", r"cortez"),
    ("shox", r"shox"),
    ("total 90", r"total\s*90"),
    ("nb 550", r"\b550\b"),
    ("nb 2002r", r"2002\s*r"),
    ("nb 9060", r"9060"),
    ("nb 990", r"\b99[0-3]"),
    ("nb 530", r"\b530\b"),
    ("tabi", r"\btabi\b"),
    ("margiela replica", r"\breplica\b|gat\b|german army"),
    ("gucci ace", r"\bace\b"),
    ("rhyton", r"rhyton|screener"),
    ("mocassini", r"mocassin|loafer|horsebit|princetown|slipper|mules|ballerin"),
    ("stivali", r"stival|\bboots?\b|bottes|stiefel|botas|anfibi"),
    ("sneakers", r"sneaker|scarpe|baskets|zapatillas|turnschuhe|shoes|trainers|chaussures"),
]
TYPE_RULES = [(k, re.compile(r, re.I)) for k, r in TYPE_RULES]


def type_of(item, default=None):
    for key, rx in TYPE_RULES:
        if rx.search(item["title"]):
            return key
    return default


def norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def brand_ok(item, brands):
    """L'annuncio è davvero del brand cercato? (Vinted mostra anche altri brand)"""
    if not brands:
        return True
    hay = norm(item["brand"]) + "|" + norm(item["title"])
    return any(norm(b) in hay for b in brands)


MARKET_PAGES = 3


def market_pool(market, search, seen, now=None):
    """Prezzi degli annunci simili (stessa ricerca senza limite di prezzo), divisi per tipo.

    Si leggono le prime pagine dei risultati; il risultato resta in memoria qualche ora.
    """
    now = now or time.time()
    cache = seen.setdefault("_valori", {})
    key = search["url"]
    c = cache.get(key)
    if c and "pool" in c and now - c["t"] < MARKET_CACHE_SECONDS:
        return c["pool"]
    pool = {}
    url = strip_price_filters(search["url"])
    for page in range(1, MARKET_PAGES + 1):
        items = market.search(url, page)
        for i in items:
            if (i["price"] and not fake_reason(i, search.get("escludi", ()), search.get("brand"), search.get("consenti", ()))
                    and size_ok(i, search.get("taglie")) and brand_ok(i, search.get("brand"))):
                t = type_of(i, search.get("tipo_default"))
                if t:
                    pool.setdefault(t, []).append(i["price"])
        if len(items) < 90:
            break
        time.sleep(random.uniform(1, 3))
    cache[key] = {"pool": pool, "t": now}
    return pool


def evaluate(item, search, pool=None, manual_value=None):
    """Decide se un articolo di una ricerca "affari" va notificato.

    Restituisce (notifica?, motivo, info per il messaggio).
    """
    reason = fake_reason(item, search.get("escludi", ()), search.get("brand"), search.get("consenti", ()))
    if reason:
        return False, f"scartato: contiene '{reason}'", None
    if not size_ok(item, search.get("taglie")):
        return False, f"scartato: taglia '{item['size']}'", None
    if not brand_ok(item, search.get("brand")):
        return False, f"scartato: brand '{item['brand']}'", None
    cost = cost_of(item)
    if cost is None:
        return False, "scartato: prezzo non leggibile", None
    kind = type_of(item, search.get("tipo_default"))
    if manual_value:
        value, samples = float(manual_value), 0
    else:
        if not kind:
            return False, "scartato: tipo di articolo non riconosciuto", None
        prices = (pool or {}).get(kind, [])
        samples = len(prices)
        if samples < MARKET_MIN_SAMPLES:
            return False, f"valore non stimabile ({samples} '{kind}' simili)", None
        value = statistics.median(prices)
    margin = value - cost
    min_margin = float(search.get("margine_min", 0))
    if margin < min_margin:
        return False, f"margine {fmt_eur(margin)} sotto il minimo {fmt_eur(min_margin)}", None
    return True, f"margine {fmt_eur(margin)}", {
        "value": value, "samples": samples, "margin": margin, "kind": kind,
        "pct": margin / cost * 100 if cost else None,
        "suspicious": item["price"] is not None and item["price"] < value * 0.2,
    }


# ---------------------------------------------------------------- Telegram

def html_escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def download_photo(url):
    """Scarica la foto (spesso .webp) e la converte in JPEG per Telegram."""
    r = requests.get(url, timeout=20, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    from io import BytesIO
    from PIL import Image
    out = BytesIO()
    Image.open(BytesIO(r.content)).convert("RGB").save(out, "JPEG", quality=90)
    return out.getvalue()


def build_caption(search_name, f, deal=None, manual_value=False):
    if deal is not None:
        lines = [f"🔥 <b>AFFARE · {html_escape(search_name)}</b>"]
    else:
        lines = [f"🆕 <b>{html_escape(search_name)}</b>"]
    lines.append(f"<b>{html_escape(f['title'])}</b>")
    price_line = f"💶 {fmt_eur(f['price'])}"
    if f["total"]:
        price_line += f" (con protezione: {fmt_eur(f['total'])})"
    lines.append(price_line)
    if deal is not None:
        if deal.get("value") is None:
            lines.append(f"📈 Valore non stimabile (solo {deal['samples']} annunci simili)")
        else:
            origin = "indicato da te" if manual_value else \
                f"prezzo mediano di {deal['samples']} {deal.get('kind') or 'articoli'} dello stesso brand"
            lines.append(f"📈 Vale circa {fmt_eur(deal['value'])} ({origin})")
            pct = f" (+{deal['pct']:.0f}%)" if deal.get("pct") is not None else ""
            lines.append(f"💰 Margine: <b>+{fmt_eur(deal['margin'])}</b>{pct}")
            if deal.get("suspicious") and not deal.get("risk"):
                lines.append("⚠️ Prezzo molto basso: controlla bene che sia originale")
        if deal.get("risk"):
            icon = {"basso": "🟢", "medio": "🟡", "alto": "🔴"}[deal["risk"]]
            lines.append(f"{icon} Rischio falso: {deal['risk']} ({html_escape('; '.join(deal['risk_reasons']))})")
        if deal.get("ai"):
            lines.append(f"🤖 AI: {html_escape(deal['ai']['verdetto'])}, {html_escape(deal['ai']['motivo'])}")
    details = " · ".join(x for x in (f["brand"], f["size"], f["status"]) if x)
    if details:
        lines.append(html_escape(details))
    lines.append(f'<a href="{f["url"]}">Apri su Vinted</a>')
    return "\n".join(lines)


class Telegram:
    def __init__(self, token, chat_id, dry_run=False):
        self.api = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.dry_run = dry_run

    def send_text(self, text):
        if self.dry_run:
            print("----- [prova, non inviato]\n" + text, flush=True)
            return
        r = requests.post(self.api + "/sendMessage", timeout=20, data={
            "chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        })
        r.raise_for_status()

    def send_photo(self, data, caption):
        r = requests.post(self.api + "/sendPhoto", timeout=30,
                          data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML"},
                          files={"photo": ("foto.jpg", data, "image/jpeg")})
        if not r.ok:
            raise RuntimeError(f"Telegram HTTP {r.status_code}: {r.text[:200]}")

    def send_item(self, caption, photo_url):
        if photo_url and not self.dry_run:
            try:
                self.send_photo(download_photo(photo_url), caption)
                return
            except Exception as e:
                log(f"Foto non inviata ({e}), mando solo il testo")
        self.send_text(caption)


# ---------------------------------------------------------------- giro di controllo

def is_deal_search(search):
    return "margine_min" in search or "valore" in search


def authenticity(market, item, deal, state, allowed=()):
    """Controllo falsi sull'articolo: aggiunge rischio (e parere AI) a deal.

    Restituisce un motivo per scartarlo, oppure None.
    """
    domain = "{0.scheme}://{0.netloc}".format(urlparse(item["url"]))
    session = market._session(domain)
    desc, photos, page = controllo_falsi.fetch_details(session, item["url"])
    level, reasons = controllo_falsi.free_risk(item, desc, photos, page, deal.get("value"), allowed)
    deal["risk"], deal["risk_reasons"] = level, reasons
    if level == "alto":
        return f"scartato: rischio falso alto ({'; '.join(reasons)})"
    if controllo_falsi.enabled():
        try:
            if "ai" not in state:
                state["ai"] = controllo_falsi.Checker()
            deal["ai"] = state["ai"].check(session, item, desc, photos, deal.get("value"))
        except Exception as e:
            log(f"Controllo AI non riuscito ({e})")
        if deal.get("ai") and deal["ai"]["verdetto"] == "probabile falso":
            return f"scartato dall'AI: {deal['ai']['motivo']}"
    return None


def check_search(search, market, telegram, seen, state=None):
    state = {} if state is None else state
    name = search.get("name") or search["url"]
    items = market.search(search["url"])
    known = set(seen.get(search["url"], []))
    first_run = search["url"] not in seen
    new_items = [i for i in items if str(i["id"]) not in known]
    failed = set()
    deal_mode = is_deal_search(search)

    if first_run:
        # Al primo giro registra gli articoli già presenti senza notificarli
        log(f"'{name}': primo controllo, {len(items)} articoli memorizzati (nessuna notifica)")
        extra = ""
        if deal_mode:
            extra = f" Ti avviso solo se il margine è almeno {fmt_eur(float(search.get('margine_min', 0)))}."
        try:
            telegram.send_text(f"✅ Ricerca <b>{html_escape(name)}</b> attiva: {len(items)} articoli "
                               f"già presenti. Da ora ti avviso solo dei nuovi.{extra}")
        except requests.RequestException as e:
            log(f"Errore Telegram: {e}")
    elif new_items:
        pool, manual = None, search.get("valore")
        if deal_mode and not manual:
            try:
                pool = market_pool(market, search, seen)
                log(f"'{name}': prezzi di mercato per tipo: " +
                    ", ".join(f"{k} {len(v)}" for k, v in pool.items()))
            except Exception as e:
                log(f"'{name}': valore di mercato non calcolato ({e})")
        # Dal più vecchio al più recente, così su Telegram restano in ordine
        for item in reversed(new_items):
            deal = None
            if deal_mode:
                ok, why, deal = evaluate(item, search, pool, manual)
                if not ok:
                    log(f"'{name}': {item['title']} ({fmt_eur(cost_of(item))}) {why}")
                    continue
                try:
                    why = authenticity(market, item, deal, state, search.get("consenti", ()))
                except Exception as e:
                    log(f"'{name}': controllo falsi non riuscito ({e})")
                    why = None
                if why:
                    log(f"'{name}': {item['title']} ({fmt_eur(cost_of(item))}) {why}")
                    continue
            caption = build_caption(name, item, deal, manual)
            try:
                telegram.send_item(caption, item["photo"])
                log(f"'{name}': notificato {item['title']} ({fmt_eur(item['price'])})")
            except requests.RequestException as e:
                log(f"Errore Telegram: {e}")
                failed.add(item["id"])  # riprova al prossimo giro
                continue
            time.sleep(1)
    else:
        log(f"'{name}': nessun articolo nuovo")

    known.update(str(i["id"]) for i in items if str(i["id"]) not in failed)
    # Tiene solo gli ultimi 1000 id per ricerca
    seen[search["url"]] = list(known)[-1000:]


def check_all(config, market, telegram, seen):
    errors, state = 0, {}
    for search in config["searches"]:
        if search.get("paused"):
            continue
        try:
            check_search(search, market, telegram, seen, state)
        except Exception as e:
            log(f"Errore su '{search.get('name') or search['url']}': {e}")
            errors += 1
            continue
        save_json(SEEN_FILE, seen)
        time.sleep(random.uniform(2, 5))
    return errors


def main():
    parser = argparse.ArgumentParser(description="Notifiche Telegram per i nuovi articoli su Vinted")
    parser.add_argument("--once", action="store_true", help="esegue un solo controllo ed esce")
    parser.add_argument("--test", action="store_true", help="invia un messaggio di prova su Telegram")
    parser.add_argument("--minutes", type=int, default=0,
                        help="controlla ogni 'interval_seconds' per questi minuti, poi esce (per GitHub Actions)")
    parser.add_argument("--dry-run", action="store_true", help="stampa le notifiche invece di mandarle")
    parser.add_argument("--config", default=str(CONFIG_FILE), help="file di configurazione")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        sys.exit(f"Manca {config_path.name}: copia config.example.json in config.json e compilalo.")
    config = load_json(config_path, {})
    tg = dict(config.get("telegram", {}))
    # Su GitHub Actions token e chat id arrivano dai Secrets
    tg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("bot_token", "")
    tg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID") or tg.get("chat_id", "")
    if not args.dry_run and (not tg["bot_token"] or "INSERISCI" in tg["bot_token"] or not tg["chat_id"]):
        sys.exit("Inserisci bot_token e chat_id di Telegram in config.json.")
    telegram = Telegram(tg["bot_token"], tg["chat_id"], dry_run=args.dry_run)

    if args.test:
        telegram.send_text("✅ Vinted Notifier collegato correttamente.")
        log("Messaggio di prova inviato.")
        return

    if not any(not x.get("paused") for x in config.get("searches", [])):
        log("Nessuna ricerca in config.json: niente da controllare.")
        return

    market = VintedClient()
    seen = load_json(SEEN_FILE, {})
    interval = max(30, int(config.get("interval_seconds", 60)))
    deadline = time.time() + args.minutes * 60

    while True:
        errors = check_all(config, market, telegram, seen)
        if args.minutes:
            if time.time() + interval > deadline:
                break
            log(f"Prossimo controllo tra {interval // 60} minuti")
            time.sleep(interval)
            continue
        if args.once:
            # Se nessuna ricerca è andata a buon fine, esce con errore (GitHub ti avvisa)
            active = [x for x in config["searches"] if not x.get("paused")]
            if active and errors == len(active):
                sys.exit(1)
            break
        time.sleep(interval + random.uniform(0, 10))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Interrotto.")
