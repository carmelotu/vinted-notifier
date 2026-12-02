"""
Controllo antifalsi per gli articoli che hanno già passato i filtri "affari".

1. Gratis, sempre attivo: rischio falso basso/medio/alto da segnali semplici
   (parole sospette nella descrizione, prezzo, numero di foto, recensioni del venditore).
2. Facoltativo, a pagamento: parere dell'intelligenza artificiale su foto e descrizione.
   Si accende solo se c'è la chiave ANTHROPIC_API_KEY (su GitHub: Secret del repository).
Nessuno dei due è una garanzia.
"""
import base64
import html
import json
import os
import re

import requests

MODEL = "claude-opus-5-5"
MAX_PHOTOS = 5
# Tetto di controlli per ogni giro, per tenere bassi i costi
MAX_CHECKS_PER_RUN = 10

LD_JSON_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
META_DESC_RE = re.compile(r'<meta name="description" content="([^"]*)"')
PHOTO_RE = re.compile(r'https://images1\.vinted\.net/t/[^"\'\s\\]+/f800/[^"\'\s\\]+')

SCHEMA = {
    "type": "object",
    "properties": {
        "verdetto": {"type": "string", "enum": ["originale probabile", "dubbio", "probabile falso"]},
        "motivo": {"type": "string"},
    },
    "required": ["verdetto", "motivo"],
    "additionalProperties": False,
}

PROMPT = """Sei un esperto di autenticazione di abbigliamento e sneakers di marca usati.
Ti mostro le foto e il testo di un annuncio Vinted. Dai un parere su quanto è probabile che
l'articolo sia originale, guardando: loghi, font, etichette interne e cartellini, cuciture,
materiali, forme e proporzioni del modello, colorazioni esistenti davvero, codici prodotto,
e segnali nel testo o nel prezzo.

Annuncio:
- Titolo: {title}
- Brand: {brand}
- Taglia: {size}
- Condizioni: {status}
- Prezzo: {price} (vale circa {value} di solito)
- Descrizione: {desc}

Regole:
- "probabile falso" solo se vedi segnali concreti di falso.
- "dubbio" se le foto non bastano (niente etichetta, foto piccole o sfocate) o ci sono segnali contrastanti.
- "originale probabile" se i dettagli visibili sono coerenti con l'originale.
- "motivo": una frase breve in italiano, concreta (cosa hai visto o cosa manca, es. "chiedi la foto dell'etichetta interna")."""


SELLER_RE = re.compile(r'\\?"feedback_count\\?":(\d+),\\?"feedback_reputation\\?":([\d.]+)')

# Parole che nella descrizione fanno pensare a un falso
DESC_FAKE_WORDS = [
    "replica", "replika", "réplique", "fake", "falso", "falsa", "falsi", "imitazione",
    "1:1", "best quality", "top quality", "high quality copy", "mirror", "grade a", "aaa",
    "batch", "reps", "non originale", "non originali", "non è originale", "not original",
    "senza etichetta", "no etichetta", "etichetta tagliata", "non garantisco",
    "ispirata", "ispirato", "inspired", "fälschung", "falsificación", "imitación",
]


def _has_word(text, word):
    return re.search(r"(?<![\w])" + re.escape(word) + r"(?![\w])", text) is not None


def free_risk(item, desc, photos, page, value=None, allowed=()):
    """Rischio falso senza AI: ("basso"|"medio"|"alto", [motivi])."""
    text = desc.lower()
    allowed = {w.lower() for w in allowed}
    for w in DESC_FAKE_WORDS:
        if w not in allowed and _has_word(text, w):
            return "alto", [f"nella descrizione c'è '{w}'"]
    score, reasons = 0, []
    price = item.get("price")
    if value and price:
        ratio = price / value
        if ratio < 0.1:
            score += 3
            reasons.append(f"prezzo troppo basso per essere vero ({ratio:.0%} del valore)")
        elif ratio < 0.2:
            score += 2
            reasons.append(f"prezzo molto basso ({ratio:.0%} del valore)")
        elif ratio < 0.3:
            score += 1
            reasons.append(f"prezzo basso ({ratio:.0%} del valore)")
    if len(photos) < 3:
        score += 1
        reasons.append(f"solo {len(photos)} foto")
    m = SELLER_RE.search(page)
    if m:
        count, reputation = int(m.group(1)), float(m.group(2))
        if count == 0:
            score += 1
            reasons.append("venditore senza recensioni")
        elif count >= 3 and reputation < 0.8:
            score += 1
            reasons.append(f"recensioni venditore basse ({reputation * 5:.1f}/5)")
    level = "basso" if score == 0 else "medio" if score <= 2 else "alto"
    return level, reasons or ["nessun segnale sospetto"]


def enabled():
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def fetch_details(session, item_url):
    """Descrizione, foto grandi e HTML della pagina dell'articolo."""
    r = session.get(item_url, timeout=30)
    r.raise_for_status()
    page = r.text
    desc = ""
    for block in LD_JSON_RE.findall(page):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("description"):
            desc = data["description"]
            break
    if not desc:
        m = META_DESC_RE.search(page)
        desc = html.unescape(m.group(1)) if m else ""
    photos = []
    for url in PHOTO_RE.findall(page):
        url = html.unescape(url)
        if url not in photos:
            photos.append(url)
        if len(photos) >= MAX_PHOTOS:
            break
    return desc[:2000], photos, page


def _image_block(session, url):
    r = session.get(url, timeout=20)
    r.raise_for_status()
    media = r.headers.get("Content-Type", "image/webp").split(";")[0]
    if media not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media = "image/webp"
    return {"type": "image",
            "source": {"type": "base64", "media_type": media,
                       "data": base64.standard_b64encode(r.content).decode("ascii")}}


class Checker:
    def __init__(self):
        import anthropic  # importato solo se serve
        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.done = 0

    def check(self, session, item, desc, photos, value=None):
        """Restituisce {"verdetto", "motivo"} oppure None se il controllo non è possibile."""
        if self.done >= MAX_CHECKS_PER_RUN:
            return None
        self.done += 1
        if not photos and item.get("photo"):
            photos = [item["photo"]]
        content = []
        for url in photos:
            try:
                content.append(_image_block(session, url))
            except requests.RequestException:
                continue
        content.append({"type": "text", "text": PROMPT.format(
            title=item["title"], brand=item["brand"] or "?", size=item["size"] or "?",
            status=item["status"] or "?", price=item["price"],
            value=value if value else "?", desc=desc or "(nessuna)")})
        try:
            response = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=2000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": "medium",
                               "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=[{"role": "user", "content": content}],
            )
        except self.anthropic.AuthenticationError:
            raise RuntimeError("chiave ANTHROPIC_API_KEY non valida")
        except self.anthropic.PermissionDeniedError:
            raise RuntimeError("la chiave Anthropic non ha i permessi (credito finito?)")
        except self.anthropic.APIStatusError as e:
            raise RuntimeError(f"errore Anthropic {e.status_code}: {e.message}")
        except self.anthropic.APIConnectionError:
            raise RuntimeError("Anthropic non raggiungibile")
        if response.stop_reason in ("refusal", "max_tokens"):
            return None
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            result = json.loads(text)
        except ValueError:
            return None
        if result.get("verdetto") not in SCHEMA["properties"]["verdetto"]["enum"]:
            return None
        return result
