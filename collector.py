#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Weitblick – Feed-Sammler, KI-Aufbereitung und Telegram-Freigabe
=====================================================================

Ablauf (ein Cron-Lauf):
  1. Offene Telegram-Klicks abholen ([✅ Freigeben] / [❌ Verwerfen])
  2. RSS/Atom-Feeds aus config.json lesen
  3. Neue Artikel (Dedup über URL in SQLite) an die LLM-API schicken
  4. KI entscheidet: SKIP oder strukturierter Entwurf (JSON)
  5. Entwurf + 9:16-Vorschaubild an die private Admin-Chat-ID
  6. Erst nach "Freigeben": Eintrag in facts.json + Post im öffentlichen Kanal

Nur Python-Standardbibliothek nötig. Pillow ist optional (für PNG-Grafiken).

Befehle:
  python collector.py              -> wie "run"
  python collector.py run          -> Klicks verarbeiten + Feeds sammeln
  python collector.py collect      -> nur Feeds sammeln
  python collector.py approvals    -> nur Telegram-Klicks verarbeiten
  python collector.py bot          -> Dauerbetrieb: Klicks sofort verarbeiten (Long-Polling)
  python collector.py testfeeds    -> prüft alle Feeds (erreichbar? wie viele Einträge?)
  python collector.py render ID    -> PNG für Entwurf ID neu erzeugen
  python collector.py rebuild      -> facts.json aus der Datenbank neu schreiben
  python collector.py weekly       -> Wochenbilanz (Bild + Text) in den Kanal posten
"""

import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# Alle Dateien liegen im selben Ordner wie dieses Skript (keine Unterordner)
BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
ENV_PATH = os.path.join(BASE, ".env")

CATEGORIES = ["Energie", "Soziales", "Demokratie", "Verkehr", "Natur"]   # Thema
LEVELS = ["Bund", "Land", "Kommune"]                                     # politische Ebene
USER_AGENT = "WeitblickBot/1.0 (+RSS-Aggregator)"


# ----------------------------------------------------------------------------
# Konfiguration & Secrets
# ----------------------------------------------------------------------------

def load_env(path=ENV_PATH):
    """Liest eine einfache .env-Datei (KEY=VALUE) in os.environ ein.
    Bereits gesetzte Umgebungsvariablen haben Vorrang."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    # Secrets kommen aus der Umgebung / .env, nie aus config.json
    cfg["telegram_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    cfg["admin_chat_id"] = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "")
    cfg["channel_id"] = os.environ.get("TELEGRAM_CHANNEL_ID", "")
    cfg["llm_api_key"] = os.environ.get("LLM_API_KEY", "")
    return cfg


def log(*args):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}]", *args, flush=True)


# ----------------------------------------------------------------------------
# Datenbank (SQLite)
# ----------------------------------------------------------------------------

def db_connect(cfg):
    con = sqlite3.connect(os.path.join(BASE, cfg.get("database", "fakten.db")))
    con.row_factory = sqlite3.Row
    con.executescript("""
        -- Jede jemals gesehene Artikel-URL (Deduplizierung)
        CREATE TABLE IF NOT EXISTS seen (
            url        TEXT PRIMARY KEY,
            title      TEXT,
            feed       TEXT,
            status     TEXT,          -- skip | draft | error
            reason     TEXT,
            created_at TEXT
        );
        -- KI-Entwürfe mit Freigabestatus
        CREATE TABLE IF NOT EXISTS drafts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            url           TEXT UNIQUE,
            data          TEXT,       -- JSON des Entwurfs
            status        TEXT,       -- pending | approved | rejected
            admin_msg_id  INTEGER,
            channel_msg_id INTEGER,
            created_at    TEXT,
            decided_at    TEXT
        );
        -- Kleiner Schlüssel/Wert-Speicher (z. B. Telegram-Update-Offset)
        CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
    """)
    bootstrap_from_facts(con)
    return con


def bootstrap_from_facts(con):
    """Ist die Datenbank leer, werden freigegebene Fakten aus facts.json übernommen.
    So geht nichts verloren, falls die Datenbank (z. B. im GitHub-Cache) wegfällt."""
    if con.execute("SELECT COUNT(*) FROM drafts").fetchone()[0]:
        return
    path = os.path.join(BASE, "facts.json")
    if not os.path.exists(path):
        return
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception:
        return
    n = 0
    for f in data.get("facts", []):
        if not f.get("id") or str(f.get("headline", "")).startswith("Beispiel"):
            continue
        d = {"headline": f["headline"], "fact_short": f["factShort"], "community_post": f["communityPost"],
             "category": f["category"], "level": f.get("level", ""), "place": f.get("place", ""),
             "source_name": f["sourceName"], "source_url": f["sourceUrl"], "date": f.get("date", ""),
             "angles": f.get("angles", {}), "einwand": f.get("einwand", ""), "antwort": f.get("antwort", ""),
             "archive_url": f.get("archiveUrl", "")}
        cur = con.execute("INSERT OR IGNORE INTO drafts(id, url, data, status, created_at, decided_at) VALUES (?,?,?,?,?,?)",
                          (f["id"], f["sourceUrl"], json.dumps(d, ensure_ascii=False), "approved", now_iso(), f.get("date") or now_iso()))
        if not cur.rowcount:
            continue
        con.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)", (f["sourceUrl"], f["headline"], "facts.json", "draft", "wiederhergestellt", now_iso()))
        n += 1
    con.commit()
    if n:
        log(f"Datenbank war leer – {n} Fakten aus facts.json wiederhergestellt.")


def kv_get(con, key, default=None):
    row = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(con, key, value):
    con.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?, ?)", (key, str(value)))
    con.commit()


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------
# HTTP-Helfer (urllib, keine Zusatzpakete)
# ----------------------------------------------------------------------------

def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        charset = r.headers.get_content_charset() or "utf-8"
    return raw, charset


def http_post_json(url, payload, headers=None, timeout=90):
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {e.code} bei {url.split('?')[0]}: {body[:500]}")


def http_post_multipart(url, fields, files, timeout=60):
    """Multipart-Upload (für Telegram sendPhoto). files = {name: (filename, bytes, mime)}"""
    boundary = "----Weitblick" + str(int(time.time() * 1000))
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    for k, (fname, content, mime) in files.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\"\r\n"
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8") + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")


# ----------------------------------------------------------------------------
# Feeds lesen (RSS 2.0, RSS 1.0/RDF und Atom)
# ----------------------------------------------------------------------------

def strip_ns(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def clean_html(text):
    """HTML-Tags entfernen, Entities auflösen, Leerraum zusammenfassen."""
    if not text:
        return ""
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        d = parsedate_to_datetime(value)          # RSS: "Tue, 03 Dec 2026 10:00:00 +0100"
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(value.replace("Z", "+00:00"))  # Atom: ISO 8601
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def parse_feed(raw):
    """Gibt eine Liste von Dicts {title, url, summary, published} zurück."""
    root = ET.fromstring(raw)
    items = []
    for el in root.iter():
        name = strip_ns(el.tag)
        if name not in ("item", "entry"):
            continue
        entry = {"title": "", "url": "", "summary": "", "published": None}
        content = ""
        for child in el:
            cname = strip_ns(child.tag)
            text = (child.text or "").strip()
            if cname == "title":
                entry["title"] = clean_html(text)
            elif cname == "link":
                # Atom: <link href="..." rel="alternate"/>; RSS: <link>url</link>
                href = child.attrib.get("href")
                rel = child.attrib.get("rel", "alternate")
                if href and rel == "alternate":
                    entry["url"] = href
                elif text and not entry["url"]:
                    entry["url"] = text
            elif cname == "guid" and not entry["url"] and text.startswith("http"):
                entry["url"] = text
            elif cname in ("description", "summary"):
                entry["summary"] = clean_html(text)
            elif cname in ("encoded", "content"):
                content = clean_html(text)
            elif cname in ("pubDate", "published", "updated", "date") and not entry["published"]:
                entry["published"] = parse_date(text)
        if len(content) > len(entry["summary"]):
            entry["summary"] = content
        if entry["url"]:
            items.append(entry)
    return items


def fetch_feed(feed):
    raw, _ = http_get(feed["url"])
    return parse_feed(raw)


def fetch_article_text(url, max_chars=6000):
    """Holt den Artikeltext grob aus der Webseite (falls der Feed nur Teaser liefert)."""
    try:
        raw, charset = http_get(url, timeout=20)
        page = raw.decode(charset, "replace")
        # Bevorzugt den <article>- oder <main>-Bereich
        m = re.search(r"(?is)<article[^>]*>(.*?)</article>", page) or \
            re.search(r"(?is)<main[^>]*>(.*?)</main>", page)
        body = m.group(1) if m else page
        body = re.sub(r"(?is)<(nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", body)
        return clean_html(body)[:max_chars]
    except Exception as e:
        log("  Artikel nicht abrufbar:", url, "-", e)
        return ""


# ----------------------------------------------------------------------------
# KI-Aufbereitung (Anthropic oder OpenAI-kompatible API, strukturierter Output)
# ----------------------------------------------------------------------------

# JSON-Schema für die Antwort der KI
RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["SKIP", "DRAFT"],
                     "description": "SKIP, wenn kein konkreter Beschluss/keine messbare Zahl/kein belegter Fakt."},
        "reason": {"type": "string", "description": "Ein kurzer Satz zur Begründung der Entscheidung."},
        "headline": {"type": "string", "description": "Max. 60 Zeichen, sachlich-stark."},
        "fact_short": {"type": "string", "description": "Max. 180 Zeichen, mit konkreter Zahl oder konkretem Fakt."},
        "community_post": {"type": "string", "description": "3–4 Sätze, klares Argument, neutraler Ton."},
        "category": {"type": "string", "enum": CATEGORIES},
        "level": {"type": "string", "enum": LEVELS, "description": "Wer hat es beschlossen bzw. wo gilt es?"},
        "place": {"type": "string", "description": "Bundesland, Stadt oder Landkreis (z. B. 'Sachsen', 'Leipzig'); leer bei Bund."},
        "source_name": {"type": "string", "description": "Name der Quelle/des Mediums."},
        # Blickwinkel für die gesellschaftliche Mitte: gleicher Fakt, andere Betonung.
        # Je max. 180 Zeichen, leer lassen, wenn der Artikel dazu nichts hergibt.
        "angle_kosten": {"type": "string", "description": "Geldbeutel: Kosten, Entlastung, wer zahlt."},
        "angle_region": {"type": "string", "description": "Heimat & Region: Nutzen vor Ort, Arbeitsplätze, Wertschöpfung."},
        "angle_sicherheit": {"type": "string", "description": "Sicherheit & Unabhängigkeit: Versorgung, Planbarkeit."},
        "angle_alltag": {"type": "string", "description": "Alltag & Gesundheit: Wege, Luft, Lärm, Zeit, Familie."},
        "einwand": {"type": "string", "description": "Der häufigste skeptische Einwand dazu, fair formuliert (1 Satz)."},
        "antwort": {"type": "string", "description": "Sachliche Antwort mit Fakt aus dem Artikel (max. 2 Sätze), erkennt den Einwand an."},
    },
    "required": ["decision", "reason", "headline", "fact_short", "community_post", "category", "level", "place", "source_name",
                 "angle_kosten", "angle_region", "angle_sicherheit", "angle_alltag", "einwand", "antwort"],
    "additionalProperties": False,
}


def build_system_prompt(cfg):
    focus = cfg.get("focus", "")
    if cfg.get("neutral_sender", True):
        sender = ("Absender zurücknehmen: Parteinamen nur nennen, wenn der Fakt selbst eine Partei-Entscheidung ist. "
                  "Die Quelle und die beschließende Stelle (Bundestag, Stadtrat, Amt) stehen im Vordergrund.")
    else:
        sender = "Parteinamen dürfen genannt werden, aber sachlich und ohne Eigenlob."
    return f"""Du bist eine sorgfältige Redaktion für eine Fakten-Sammlung zu politischen Ergebnissen.
Themenfokus: {focus}

Prüfe den gelieferten Beitrag streng:
- DRAFT nur, wenn er einen KONKRETEN Beschluss (Gesetz, Verordnung, Ratsbeschluss, Haushalt),
  eine MESSBARE Zahl (Statistik, Messwert, Studie mit Daten) oder einen BELEGTEN Fakt enthält.
- SKIP bei bloßen Ankündigungen, Forderungen, Meinungen, Parteitagsreden, Terminhinweisen,
  Personalien, Wahlkampf-Rhetorik oder wenn das Thema nicht zum Fokus passt.
- Erfinde NIEMALS Zahlen, Daten oder Zusammenhänge. Verwende ausschließlich Angaben,
  die im Beitrag stehen. Wenn die Zahl unklar ist: SKIP.
- Keine Übertreibung, keine Herabsetzung politischer Gegner, keine Superlative ohne Beleg.
- Kausalaussagen ("X senkt Y") nur, wenn die Quelle sie selbst so belegt.
- Schreibe auf Deutsch. headline max. 60 Zeichen, fact_short max. 180 Zeichen,
  community_post 3–4 Sätze.
- category (Thema) ist genau eine von: {", ".join(CATEGORIES)}. Natur = Umwelt, Artenschutz, Wasser, Landwirtschaft.
- level ist die beschließende Ebene: Bund (Bundestag/Bundesregierung, auch EU-Umsetzung), Land (Landtag/Landesregierung)
  oder Kommune (Stadtrat, Gemeinderat, Kreistag). place nennt Land bzw. Stadt/Kreis so konkret wie im Artikel.

Zielgruppe ist die gesellschaftliche Mitte, nicht die eigene Szene:
- Konkreter Alltagsnutzen statt Weltrettung: Geld, Wege, Ort, Arbeitsplätze, Versorgung.
- Kosten und Verteilung ehrlich nennen, wenn der Artikel sie nennt (wer zahlt, wer wird entlastet).
- Verbindende Werte (Sicherheit, Unabhängigkeit, Heimat, Fairness, Gesundheit) statt Moral oder Verzicht.
- Keine Szenesprache wie "Transformation", "Klimagerechtigkeit", "fossile Lobby", "Klimakrise bekämpfen",
  keine Gendersternchen, keine Ausrufezeichen-Rhetorik.
- {sender}
- Die vier angle_*-Felder betonen DENSELBEN belegten Fakt aus anderer Sicht. Keine neuen Zahlen,
  nichts dazudichten. Gibt der Artikel für einen Blickwinkel nichts her: leerer String.
- einwand: der häufigste skeptische Einwand, fair und ohne Spott. antwort: erkennt den Punkt an,
  dann Fakt aus dem Artikel. Kein Belehren.
Bei SKIP fülle alle Textfelder mit leeren Strings, category mit "Natur" und level mit "Bund"."""


def build_user_prompt(item, feed):
    return (f"Quelle (Feed): {feed.get('name', '')}\n"
            f"Titel: {item['title']}\n"
            f"URL: {item['url']}\n"
            f"Datum: {item['published'].date().isoformat() if item['published'] else 'unbekannt'}\n\n"
            f"Text:\n{item['summary'][:7000]}")


def llm_anthropic(cfg, system, user):
    """Anthropic Messages API – strukturierter Output über ein erzwungenes Tool."""
    resp = http_post_json(
        cfg.get("llm_base_url") or "https://api.anthropic.com/v1/messages",
        {
            "model": cfg["llm_model"],
            "max_tokens": 1200,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "tools": [{"name": "submit_result", "description": "Ergebnis der Prüfung abgeben.",
                       "input_schema": RESULT_SCHEMA}],
            "tool_choice": {"type": "tool", "name": "submit_result"},
        },
        headers={"x-api-key": cfg["llm_api_key"], "anthropic-version": "2023-06-01"},
    )
    for block in resp.get("content", []):
        if block.get("type") == "tool_use":
            return block["input"]
    raise RuntimeError("Keine strukturierte Antwort von der KI erhalten.")


def llm_openai(cfg, system, user):
    """OpenAI-kompatible Chat-Completions-API mit JSON-Schema
    (funktioniert auch mit vielen anderen Anbietern, die das Format nachbauen)."""
    resp = http_post_json(
        cfg.get("llm_base_url") or "https://api.openai.com/v1/chat/completions",
        {
            "model": cfg["llm_model"],
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "result", "strict": True, "schema": RESULT_SCHEMA}},
        },
        headers={"Authorization": f"Bearer {cfg['llm_api_key']}"},
    )
    return json.loads(resp["choices"][0]["message"]["content"])


def shorten(text, limit):
    """Kürzt sauber an einer Wortgrenze, falls die KI das Limit reißt."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(",.;:–- ")
    return cut + "…"


def analyze(cfg, item, feed):
    system = build_system_prompt(cfg)
    user = build_user_prompt(item, feed)
    provider = cfg.get("llm_provider", "anthropic")
    result = llm_openai(cfg, system, user) if provider == "openai" else llm_anthropic(cfg, system, user)

    if result.get("decision") != "DRAFT":
        return None, result.get("reason", "SKIP")

    category = result.get("category")
    if category not in CATEGORIES:
        category = feed.get("default_category", "Demokratie")
    level = result.get("level") if result.get("level") in LEVELS else feed.get("default_level", "Bund")
    draft = {
        "headline": shorten(result.get("headline"), 60),
        "fact_short": shorten(result.get("fact_short"), 180),
        "community_post": result.get("community_post", "").strip(),
        "category": category,
        "level": level,
        "place": (result.get("place") or feed.get("default_place", "")).strip()[:40],
        "source_name": result.get("source_name") or feed.get("name", ""),
        "source_url": item["url"],                       # URL immer aus dem Feed, nie von der KI
        "date": (item["published"] or datetime.now(timezone.utc)).date().isoformat(),
        "angles": {k: shorten(result.get(f"angle_{k}", ""), 180)
                   for k in ("kosten", "region", "sicherheit", "alltag") if result.get(f"angle_{k}", "").strip()},
        "einwand": result.get("einwand", "").strip(),
        "antwort": result.get("antwort", "").strip(),
    }
    if not draft["headline"] or not draft["fact_short"]:
        return None, "KI lieferte leere Felder"
    return draft, result.get("reason", "")


# ----------------------------------------------------------------------------
# 9:16-Grafik mit Pillow (optional)
# ----------------------------------------------------------------------------

def find_font(cfg, bold):
    key = "font_bold" if bold else "font_regular"
    candidates = [cfg.get(key, "")]
    names = ["poppins-700.woff", "Poppins-Bold.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf"] if bold \
        else ["poppins-400.woff", "Poppins-Regular.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Arial.ttf", "arial.ttf"]
    dirs = [BASE, "/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation",
            "/usr/share/fonts/TTF", "/Library/Fonts", "/System/Library/Fonts/Supplemental", "C:/Windows/Fonts"]
    candidates += [os.path.join(d, n) for d in dirs for n in names]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


KEYSTAT_RE = re.compile(r"\d[\d.,]*\s?(?:%|Prozent|Mrd\.?|Mio\.?|Millionen|Milliarden|€|Euro|GW|MW|km|Hektar|ha\b|Tonnen|t\b)?(?:\s?(?:€|Euro))?")
CAT_COLORS = {"Energie": (245, 158, 11), "Soziales": (236, 72, 153), "Demokratie": (139, 92, 246),
              "Verkehr": (14, 165, 233), "Natur": (22, 163, 74)}


def key_stat(text):
    """Erste Kennzahl MIT Einheit (%, €, Mio. …) – gleiche Logik wie keyStat() in index.html.
    Reine Zahlen und Jahreszahlen werden übersprungen."""
    for m in KEYSTAT_RE.finditer(text or ""):
        s = m.group(0).replace("Prozent", "%").replace("Milliarden", "Mrd.").replace("Millionen", "Mio.").strip()
        if re.search(r"[^\d.,\s]", s):
            return s
    return ""


# Morgenlandschaft – identische Formeln wie in index.html (HILLS, TREES, BIRDS, SUN)
HILLS = [
    (560, (26, 12), (.0042, .011), (.6, 2.1), (168, 213, 194)),   # ferne Hügel, dunstig
    (625, (30, 14), (.0036, .009), (2.4, .3), (124, 190, 160)),
    (695, (34, 10), (.0031, .013), (4.1, 1.2), (74, 150, 120)),   # mit Bäumen
    (765, (28, 12), (.0027, .010), (1.3, 3.3), (34, 112, 98)),
    (830, (22, 8), (.0024, .012), (5.0, .8), (12, 52, 58)),       # geht in den Texthintergrund über
]
TREES = [110, 150, 182, 610, 648, 676, 705, 930, 968, 1000]
BIRDS = [(300, 300, 1), (352, 326, .8), (392, 286, .7)]
SUN = (770, 470, 66)
STAT_LIGHT = {"Energie": (252, 211, 77), "Soziales": (249, 168, 212), "Demokratie": (196, 181, 253),
              "Verkehr": (125, 211, 252), "Natur": (134, 239, 172)}


def hill_y(h, x):
    import math
    base, a, f, ph, _ = h
    return base + a[0] * math.sin(f[0] * x + ph[0]) + a[1] * math.sin(f[1] * x + ph[1])


def draw_landscape(img):
    """Himmel mit Morgenlicht, Sonne, Vögel, Hügel mit Bäumen."""
    from PIL import Image, ImageDraw
    W, H = img.size
    d = ImageDraw.Draw(img)
    stops = [(0, (159, 212, 230)), (.55, (212, 236, 233)), (1, (255, 224, 180))]
    for y in range(860):
        t = y / 859
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                k = (t - t0) / (t1 - t0)
                d.line([(0, y), (W, y)], fill=tuple(int(c0[i] + (c1[i] - c0[i]) * k) for i in range(3)))
                break
    # weicher Sonnenschein
    sx, sy, sr = SUN
    glow = Image.new("L", (W, H), 0)
    gd = ImageDraw.Draw(glow)
    for r in range(320, 0, -6):
        gd.ellipse([sx - r, sy - r, sx + r, sy + r], fill=int(240 * (1 - r / 320) ** 1.4))
    img.paste(Image.composite(Image.new("RGB", (W, H), (255, 236, 196)), img, glow), (0, 0))
    d = ImageDraw.Draw(img)
    # Sonne mit Verlauf wie im Logo (Gelb -> Orange)
    sun = Image.new("RGB", (W, H)); sd = ImageDraw.Draw(sun)
    for yy in range(sy - sr, sy + sr + 1):
        k = (yy - (sy - sr)) / (2 * sr)
        sd.line([(sx - sr, yy), (sx + sr, yy)], fill=(255, int(214 - 60 * k), int(120 - 28 * k)))
    sm = Image.new("L", (W, H), 0); ImageDraw.Draw(sm).ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=255)
    img.paste(sun, (0, 0), sm)
    d = ImageDraw.Draw(img)
    for x, y, s in BIRDS:
        w = max(2, int(3 * s))
        d.arc([x - 16 * s, y - 9 * s, x, y + 9 * s], 200, 340, fill=(68, 96, 107), width=w)
        d.arc([x, y - 9 * s, x + 16 * s, y + 9 * s], 200, 340, fill=(68, 96, 107), width=w)
    for i, h in enumerate(HILLS):
        pts = [(0, H)] + [(x, hill_y(h, x)) for x in range(0, W + 1, 12)] + [(W, hill_y(h, W)), (W, H)]
        d.polygon(pts, fill=h[4])
        if i == 2:
            for x in TREES:
                y = hill_y(h, x) + 8
                d.polygon([(x - 14, y), (x, y - 48), (x + 14, y)], fill=(59, 133, 105))


def render_story_png(cfg, draft, out_path, text=None):
    """Erzeugt dasselbe Design wie die PWA (Canvas) als PNG. Gibt Pfad oder None zurück."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        log("  Pillow nicht installiert – kein PNG (pip install pillow).")
        return None

    W, H, X, MW = 1080, 1920, 96, 888
    text = text or draft["fact_short"]
    c = CAT_COLORS.get(draft["category"], (100, 116, 139))

    img = Image.new("RGB", (W, H), (12, 52, 58))
    photo_name = cfg.get("category_photos", {}).get(draft.get("category"), "") or cfg.get("story_photo", "weitblick-foto.jpg")
    photo = os.path.join(BASE, photo_name)
    if not os.path.exists(photo):
        photo = os.path.join(BASE, cfg.get("story_photo", "weitblick-foto.jpg"))
    if os.path.exists(photo):
        # eigenes Titelfoto oben, weich ins Petrol-Grün ausgeblendet
        ph = Image.open(photo).convert("RGB").resize((1080, 860), Image.LANCZOS)
        img.paste(ph, (0, 0))
        fade = Image.new("L", (W, 300), 0)
        fd = ImageDraw.Draw(fade)
        for yy in range(300):
            fd.line([(0, yy), (W, yy)], fill=min(255, int(255 * yy / 290)))
        img.paste(Image.new("RGB", (W, 300), (12, 52, 58)), (0, 560), fade)
        img.paste(Image.new("RGB", (W, H - 860), (12, 52, 58)), (0, 860))
    else:
        draw_landscape(img)                  # Rückfall: gemalte Natur
    d = ImageDraw.Draw(img, "RGBA")
    # warmer, grünlicher Ausklang unten statt Flachfarbe
    for yy in range(860, H):
        k = (yy - 860) / (H - 860)
        d.line([(0, yy), (W, yy)], fill=(18, 69, 63, int(255 * k)))

    def font(size, bold=False):
        path = find_font(cfg, bold)
        return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)

    def wrap(t, fnt, max_w):
        lines, line = [], ""
        for word in (t or "").split():
            test = (line + " " + word).strip()
            if d.textlength(test, font=fnt) <= max_w or not line:
                line = test
            else:
                lines.append(line)
                line = word
        if line:
            lines.append(line)
        return lines

    # Kategorie-Pille auf dem Himmel
    f_cat = font(36, True)
    pill = "  ·  ".join(p for p in (draft["category"], draft.get("place") or draft.get("level", "")) if p)
    cw = d.textlength(pill, font=f_cat)
    d.rounded_rectangle([X, 150, X + cw + 80, 216], radius=33, fill=(255, 255, 255, 217))
    d.ellipse([X + 25, 174, X + 43, 192], fill=c)
    d.text((X + 54, 162), pill, font=f_cat, fill=(12, 52, 58))

    # Große Kennzahl
    y = 880
    stat = key_stat(text)
    if stat:
        size = 200
        while size > 90 and d.textlength(stat, font=font(size, True)) > MW:
            size -= 10                                   # lange Zahlen verkleinern, bis sie passen
        d.text((X - 6, y), stat, font=font(size, True), fill=STAT_LIGHT.get(draft["category"], (255, 255, 255)))
        y += int(size * 1.15)

    # Headline + Fakt: verkleinern, bis alles über der Quelle Platz hat
    hs, fs = 68, 46
    while True:
        hl, fl = wrap(draft["headline"], font(hs, True), MW), wrap(text, font(fs), MW)
        if y + len(hl) * hs * 1.2 + 40 + len(fl) * fs * 1.4 <= 1570 or fs <= 32:
            break
        hs, fs = hs - 4, fs - 3
    for ln in hl:
        d.text((X, y), ln, font=font(hs, True), fill=(255, 255, 255))
        y += int(hs * 1.2)
    y += 40
    for ln in fl:
        d.text((X, y), ln, font=font(fs), fill=(214, 228, 226))
        y += int(fs * 1.4)

    # Quelle – prominent, sie ist das Argument
    d.line([(X, 1600), (X + MW, 1600)], fill=(40, 70, 82), width=2)
    # Haken selbst zeichnen (Poppins hat kein ✓-Zeichen)
    d.line([(X + 2, 1654), (X + 11, 1663), (X + 28, 1644)], fill=(143, 214, 180), width=5, joint="curve")
    d.text((X + 44, 1636), "BELEGT DURCH", font=font(30, True), fill=(143, 214, 180))
    yy = 1680
    f_src = font(40, True)
    for ln in wrap(draft["source_name"], f_src, MW)[:2]:
        d.text((X, yy), ln, font=f_src, fill=(255, 255, 255))
        yy += 50
    host = urllib.parse.urlparse(draft["source_url"]).netloc.replace("www.", "")
    date_de = ".".join(reversed(draft.get("date", "").split("-")))   # 2026-12-08 -> 08.12.2026
    d.text((X, yy + 4), " · ".join(p for p in (host, date_de) if p), font=font(32), fill=(143, 176, 188))
    brand, slogan = cfg.get("branding", ""), cfg.get("slogan", "")
    if brand:
        # "Weitblick statt Stillstand." – Marke fett, Slogan dezent dahinter
        f_b, f_s = font(32, True), font(30)
        tail = (" " + slogan) if slogan else ""
        sw = d.textlength(tail, font=f_s) if tail else 0
        if tail:
            d.text((X + MW - sw, 1846), tail, font=f_s, fill=(200, 214, 212))
        d.text((X + MW - sw - d.textlength(brand, font=f_b), 1842), brand, font=f_b, fill=(240, 246, 244))
        # Logo-Icon davor, wie im Banner
        icon_path = os.path.join(BASE, "icon-192.png")
        if os.path.exists(icon_path):
            ic = Image.open(icon_path).convert("RGBA").resize((50, 50), Image.LANCZOS)
            img.paste(ic, (int(X + MW - sw - d.textlength(brand, font=f_b) - 62), 1832), ic)

    img.save(out_path, "PNG", optimize=True)
    return out_path


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------

def tg(cfg, method, payload=None, files=None):
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/{method}"
    if files:
        fields = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in (payload or {}).items()}
        res = http_post_multipart(url, fields, files)
    else:
        res = http_post_json(url, payload or {}, timeout=70)
    if not res.get("ok"):
        raise RuntimeError(f"Telegram {method}: {res}")
    return res["result"]


def esc(text):
    """Escape für Telegram parse_mode=HTML."""
    return html.escape(text or "", quote=False)


ANGLE_LABELS = {"kosten": "💶 Geldbeutel", "region": "🏘 Region", "sicherheit": "🛡 Sicherheit", "alltag": "🚲 Alltag"}

# Wörter, die außerhalb der eigenen Szene eher abschrecken (in config.json erweiterbar)
DEFAULT_JARGON = ["Transformation", "Klimagerechtigkeit", "fossile Lobby", "Klimakrise", "Verzicht",
                  "Klimaleugner", "*innen", ":innen", "Verbot"]


def jargon_hits(cfg, draft):
    words = cfg.get("jargon", DEFAULT_JARGON)
    text = " ".join([draft["headline"], draft["fact_short"], draft["community_post"],
                     *draft.get("angles", {}).values()]).lower()
    return [w for w in words if w.lower() in text]


def admin_text(draft, draft_id, reason, cfg=None):
    angles = "".join(f"{ANGLE_LABELS[k]}: {esc(v)}\n" for k, v in draft.get("angles", {}).items())
    qa = (f"\n❓ <i>{esc(draft['einwand'])}</i>\n↳ {esc(draft['antwort'])}\n") if draft.get("einwand") else ""
    hits = jargon_hits(cfg or {}, draft)
    warn = f"\n⚠️ Szenewörter: {esc(', '.join(hits))}\n" if hits else ""
    where = " · ".join(p for p in (draft.get("level"), draft.get("place")) if p)
    return (f"🆕 <b>Entwurf #{draft_id}</b> · {esc(draft['category'])} · {esc(where)}\n\n"
            f"<b>{esc(draft['headline'])}</b>\n"
            f"{esc(draft['fact_short'])}\n\n"
            + (f"<b>Blickwinkel</b>\n{angles}" if angles else "")
            + qa +
            f"\n💬 {esc(draft['community_post'])}\n\n"
            f"🔗 <a href=\"{esc(draft['source_url'])}\">{esc(draft['source_name'])}</a>\n"
            + (f"🤖 <i>{esc(reason)}</i>\n" if reason else "")
            + warn +
            f"\nBitte Zahl & Quelle kurz gegenprüfen.")[:4000]


def fakt_url(cfg, draft_id):
    base = cfg.get("app_url", "").rstrip("/")
    return f"{base}/#fakt-{draft_id}" if base else ""


def channel_caption(draft, limit=1024, link=""):
    """Text für den öffentlichen Kanal (Bildunterschrift max. 1024 Zeichen)."""
    tail = f"\n\n📎 Quelle: <a href=\"{esc(draft['source_url'])}\">{esc(draft['source_name'])}</a>"
    if link:
        tail += f"\n🔭 <a href=\"{esc(link)}\">Mehr in Weitblick</a>"
    head = f"<b>{esc(draft['headline'])}</b>\n\n"
    body = esc(draft["community_post"])
    room = limit - len(head) - len(tail)
    if len(body) > room:
        body = esc(shorten(draft["community_post"], room - 20))
    return head + body + tail


def send_for_approval(cfg, con, draft_id, draft, reason):
    png = None
    if cfg.get("render_png", True):
        png = render_story_png(cfg, draft, os.path.join(BASE, f"story_{draft_id}.png"))
    if png:
        with open(png, "rb") as f:
            tg(cfg, "sendPhoto", {"chat_id": cfg["admin_chat_id"], "caption": f"Vorschau #{draft_id}"},
               files={"photo": (os.path.basename(png), f.read(), "image/png")})
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Freigeben", "callback_data": f"ok:{draft_id}"},
        {"text": "❌ Verwerfen", "callback_data": f"no:{draft_id}"},
    ]]}
    msg = tg(cfg, "sendMessage", {
        "chat_id": cfg["admin_chat_id"], "text": admin_text(draft, draft_id, reason, cfg),
        "parse_mode": "HTML", "disable_web_page_preview": True, "reply_markup": keyboard})
    con.execute("UPDATE drafts SET admin_msg_id=? WHERE id=?", (msg["message_id"], draft_id))
    con.commit()


def publish_to_channel(cfg, draft_id, draft):
    if not cfg["channel_id"]:
        log("  Kein TELEGRAM_CHANNEL_ID gesetzt – Kanal-Post übersprungen.")
        return None
    caption = channel_caption(draft, link=fakt_url(cfg, draft_id))
    png = os.path.join(BASE, f"story_{draft_id}.png")
    if cfg.get("render_png", True) and not os.path.exists(png):
        png = render_story_png(cfg, draft, png)
    if png and os.path.exists(png):
        with open(png, "rb") as f:
            msg = tg(cfg, "sendPhoto", {"chat_id": cfg["channel_id"], "caption": caption, "parse_mode": "HTML"},
                     files={"photo": (os.path.basename(png), f.read(), "image/png")})
    else:
        msg = tg(cfg, "sendMessage", {"chat_id": cfg["channel_id"], "text": caption,
                                      "parse_mode": "HTML", "disable_web_page_preview": False})
    return msg["message_id"]


def archive_source(cfg, url):
    """Legt eine Archivkopie bei der Wayback Machine an (Quellen verschwinden oft nach Monaten).
    Gibt den Archiv-Link zurück; bei Fehlern leer – die Freigabe läuft trotzdem weiter."""
    if not cfg.get("archive_sources", True):
        return ""
    try:
        req = urllib.request.Request("https://web.archive.org/save/" + url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=45) as r:
            final = r.geturl()
        if "/web/" in final:
            return final
        return "https://web.archive.org/web/" + url
    except Exception as e:
        log("  Archivkopie nicht möglich:", e)
        return ""


# ----------------------------------------------------------------------------
# facts.json für die PWA
# ----------------------------------------------------------------------------

def write_facts_json(cfg, con):
    """Schreibt alle freigegebenen Einträge (neueste zuerst) im Format der PWA."""
    rows = con.execute(
        "SELECT id, data, decided_at FROM drafts WHERE status='approved' ORDER BY decided_at DESC"
    ).fetchall()
    facts = []
    for r in rows[: cfg.get("facts_max", 300)]:
        d = json.loads(r["data"])
        facts.append({
            "id": r["id"],
            "date": d.get("date"),
            "category": d["category"],
            "level": d.get("level", ""),
            "place": d.get("place", ""),
            "headline": d["headline"],
            "factShort": d["fact_short"],
            "communityPost": d["community_post"],
            "sourceName": d["source_name"],
            "sourceUrl": d["source_url"],
            "archiveUrl": d.get("archive_url", ""),
            "angles": d.get("angles", {}),
            "einwand": d.get("einwand", ""),
            "antwort": d.get("antwort", ""),
        })
    out = {"updated": now_iso(), "facts": facts}
    path = os.path.join(BASE, "facts.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)       # atomar ersetzen, damit die PWA nie eine halbe Datei lädt
    log(f"facts.json geschrieben ({len(facts)} Einträge).")
    if cfg.get("git_autopush"):
        git_push()


def git_push():
    """Optional: facts.json committen und pushen (z. B. für GitHub Pages)."""
    try:
        subprocess.run(["git", "-C", BASE, "add", "facts.json"], check=True)
        diff = subprocess.run(["git", "-C", BASE, "diff", "--cached", "--quiet"])
        if diff.returncode == 0:
            return
        subprocess.run(["git", "-C", BASE, "commit", "-m", "facts.json aktualisiert"], check=True)
        subprocess.run(["git", "-C", BASE, "push"], check=True)
        log("facts.json gepusht.")
    except Exception as e:
        log("Git-Push fehlgeschlagen:", e)


# ----------------------------------------------------------------------------
# Freigabe-Klicks verarbeiten
# ----------------------------------------------------------------------------

def handle_callback(cfg, con, cq):
    from_id = str(cq.get("from", {}).get("id", ""))
    chat_id = str(cq.get("message", {}).get("chat", {}).get("id", ""))
    # Sicherheit: Nur der Admin darf freigeben
    if cfg["admin_chat_id"] not in (from_id, chat_id):
        tg(cfg, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Keine Berechtigung."})
        return

    action, _, raw_id = (cq.get("data") or "").partition(":")
    if not raw_id.isdigit():
        return
    draft_id = int(raw_id)
    row = con.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if not row or row["status"] != "pending":
        tg(cfg, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Schon erledigt."})
        return

    draft = json.loads(row["data"])
    if action == "ok":
        channel_msg = None
        draft["archive_url"] = archive_source(cfg, draft["source_url"])
        con.execute("UPDATE drafts SET data=? WHERE id=?", (json.dumps(draft, ensure_ascii=False), draft_id))
        try:
            channel_msg = publish_to_channel(cfg, draft_id, draft)
        except Exception as e:
            log("  Kanal-Post fehlgeschlagen:", e)
        con.execute("UPDATE drafts SET status='approved', decided_at=?, channel_msg_id=? WHERE id=?",
                    (now_iso(), channel_msg, draft_id))
        con.commit()
        write_facts_json(cfg, con)
        status = "✅ Freigegeben & veröffentlicht" if channel_msg else "✅ Freigegeben (nur App)"
    else:
        con.execute("UPDATE drafts SET status='rejected', decided_at=? WHERE id=?", (now_iso(), draft_id))
        con.commit()
        status = "❌ Verworfen"

    tg(cfg, "answerCallbackQuery", {"callback_query_id": cq["id"], "text": status})
    # Admin-Nachricht aktualisieren und Buttons entfernen
    try:
        tg(cfg, "editMessageText", {
            "chat_id": cq["message"]["chat"]["id"], "message_id": cq["message"]["message_id"],
            "text": admin_text(draft, draft_id, "", cfg)[:3900] + f"\n\n<b>{status}</b>",
            "parse_mode": "HTML", "disable_web_page_preview": True})
    except Exception as e:
        log("  Admin-Nachricht nicht aktualisierbar:", e)
    log(f"Entwurf #{draft_id}: {status}")


def process_updates(cfg, con, wait_seconds=0):
    """Holt neue Telegram-Updates. wait_seconds>0 = Long-Polling (für 'bot')."""
    offset = int(kv_get(con, "tg_offset", "0"))
    updates = tg(cfg, "getUpdates", {"offset": offset, "timeout": wait_seconds,
                                     "allowed_updates": ["callback_query", "message"]})
    for up in updates:
        kv_set(con, "tg_offset", up["update_id"] + 1)
        if "callback_query" in up:
            try:
                handle_callback(cfg, con, up["callback_query"])
            except Exception as e:
                log("Fehler bei Klick:", e)
        elif "message" in up:
            # Hilfe: /id zeigt dem Nutzer seine Chat-ID (für die Einrichtung)
            msg = up["message"]
            if (msg.get("text") or "").strip() == "/id":
                tg(cfg, "sendMessage", {"chat_id": msg["chat"]["id"],
                                        "text": f"Deine Chat-ID: {msg['chat']['id']}"})
    return len(updates)


# ----------------------------------------------------------------------------
# Feeds sammeln
# ----------------------------------------------------------------------------

def collect(cfg, con):
    max_age = timedelta(days=cfg.get("max_age_days", 14))
    per_feed = cfg.get("max_items_per_feed", 10)
    budget = cfg.get("max_new_per_run", 15)      # Kostenbremse für die KI-API
    cutoff = datetime.now(timezone.utc) - max_age

    for feed in cfg["feeds"]:
        if not feed.get("enabled", True):
            continue
        if budget <= 0:
            log("Limit max_new_per_run erreicht – Rest beim nächsten Lauf.")
            break
        try:
            items = fetch_feed(feed)
        except Exception as e:
            log(f"Feed-Fehler {feed['name']}: {e}")
            continue
        log(f"{feed['name']}: {len(items)} Einträge")

        for item in items[:per_feed]:
            if budget <= 0:
                break
            if con.execute("SELECT 1 FROM seen WHERE url=?", (item["url"],)).fetchone():
                continue                                    # schon verarbeitet
            if item["published"] and item["published"] < cutoff:
                con.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)",
                            (item["url"], item["title"], feed["name"], "skip", "zu alt", now_iso()))
                con.commit()
                continue
            # Optionale Schlagwort-Vorfilterung spart KI-Kosten bei breiten Feeds
            kw = [k.lower() for k in feed.get("keywords", [])]
            haystack = (item["title"] + " " + item["summary"]).lower()
            if kw and not any(k in haystack for k in kw):
                con.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)",
                            (item["url"], item["title"], feed["name"], "skip", "kein Schlagwort", now_iso()))
                con.commit()
                continue

            if feed.get("fetch_article") or len(item["summary"]) < 400:
                full = fetch_article_text(item["url"])
                if len(full) > len(item["summary"]):
                    item["summary"] = full

            budget -= 1
            log(f"  KI prüft: {item['title'][:80]}")
            try:
                draft, reason = analyze(cfg, item, feed)
            except Exception as e:
                log("  KI-Fehler:", e)
                # Nicht als gesehen markieren -> nächster Lauf versucht es erneut
                continue

            if not draft:
                con.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)",
                            (item["url"], item["title"], feed["name"], "skip", reason[:300], now_iso()))
                con.commit()
                log(f"  -> SKIP ({reason[:80]})")
                continue

            cur = con.execute("INSERT INTO drafts(url, data, status, created_at) VALUES (?,?,?,?)",
                              (item["url"], json.dumps(draft, ensure_ascii=False), "pending", now_iso()))
            draft_id = cur.lastrowid
            con.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?,?)",
                        (item["url"], item["title"], feed["name"], "draft", reason[:300], now_iso()))
            con.commit()
            log(f"  -> Entwurf #{draft_id}: {draft['headline']}")
            try:
                send_for_approval(cfg, con, draft_id, draft, reason)
            except Exception as e:
                log("  Telegram-Versand fehlgeschlagen:", e)
            time.sleep(1)       # Telegram-Rate-Limit schonen


# ----------------------------------------------------------------------------
# Hilfsbefehle
# ----------------------------------------------------------------------------

def test_feeds(cfg):
    for feed in cfg["feeds"]:
        try:
            items = fetch_feed(feed)
            newest = items[0]["title"][:60] if items else "-"
            print(f"OK    {len(items):3d}  {feed['name']:<35} {newest}")
        except Exception as e:
            print(f"FEHLER     {feed['name']:<35} {feed['url']}  ({e})")


def check_setup(cfg, need_llm=True, need_tg=True):
    missing = []
    if need_tg and not cfg["telegram_token"]:
        missing.append("TELEGRAM_BOT_TOKEN")
    if need_tg and not cfg["admin_chat_id"]:
        missing.append("TELEGRAM_ADMIN_CHAT_ID")
    if need_llm and not cfg["llm_api_key"]:
        missing.append("LLM_API_KEY")
    if missing:
        sys.exit("Fehlende Einstellungen in .env: " + ", ".join(missing))


def weekly(cfg, con):
    """Postet montags eine Wochenbilanz: Anzahl + Top-Schlagzeilen der letzten 7 Tage."""
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    rows = con.execute("SELECT id, data FROM drafts WHERE status='approved' AND decided_at>=? ORDER BY decided_at DESC",
                       (since,)).fetchall()
    if not rows:
        log("Wochenbilanz: keine neuen Fakten – nichts gepostet.")
        return
    items = [(r["id"], json.loads(r["data"])) for r in rows]
    png = render_weekly_png(cfg, items, os.path.join(BASE, "wochenbilanz.png"))
    lines_ = [f"• <a href=\"{esc(fakt_url(cfg, i) or d['source_url'])}\">{esc(d['headline'])}</a>" for i, d in items[:6]]
    caption = (f"<b>Wochenbilanz: {len(items)} belegte {'Fortschritt' if len(items) == 1 else 'Fortschritte'}</b>\n\n"
               + "\n".join(lines_)
               + (f"\n\n🔭 <a href=\"{esc(cfg.get('app_url', ''))}\">Alle Fakten in Weitblick</a>" if cfg.get("app_url") else ""))[:1024]
    if not cfg["channel_id"]:
        log("Kein Kanal gesetzt – Wochenbilanz nur als Datei:", png)
        return
    if png:
        with open(png, "rb") as f:
            tg(cfg, "sendPhoto", {"chat_id": cfg["channel_id"], "caption": caption, "parse_mode": "HTML"},
               files={"photo": ("wochenbilanz.png", f.read(), "image/png")})
    else:
        tg(cfg, "sendMessage", {"chat_id": cfg["channel_id"], "text": caption, "parse_mode": "HTML"})
    log(f"Wochenbilanz gepostet ({len(items)} Fakten).")


def render_weekly_png(cfg, items, out_path):
    """9:16-Bild: Foto oben, große Zahl, bis zu 4 Schlagzeilen mit Themenfarbe."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    W, H, X, MW = 1080, 1920, 96, 888
    img = Image.new("RGB", (W, H), (12, 52, 58))
    photo = os.path.join(BASE, cfg.get("weekly_photo", "foto-energie.jpg"))
    if os.path.exists(photo):
        ph = Image.open(photo).convert("RGB").resize((1080, 860), Image.LANCZOS)
        img.paste(ph, (0, 0))
        fade = Image.new("L", (W, 300), 0)
        fd = ImageDraw.Draw(fade)
        for yy in range(300):
            fd.line([(0, yy), (W, yy)], fill=min(255, int(255 * yy / 290)))
        img.paste(Image.new("RGB", (W, 300), (12, 52, 58)), (0, 560), fade)
    d = ImageDraw.Draw(img, "RGBA")

    def font(size, bold=False):
        path = find_font(cfg, bold)
        return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)

    f_p = font(36, True)
    label = "Wochenbilanz"
    d.rounded_rectangle([X, 150, X + d.textlength(label, font=f_p) + 64, 216], radius=33, fill=(255, 255, 255, 217))
    d.text((X + 32, 162), label, font=f_p, fill=(12, 52, 58))
    d.text((X - 6, 860), str(len(items)), font=font(240, True), fill=(252, 211, 77))
    d.text((X, 1150), "belegte Fortschritte" if len(items) != 1 else "belegter Fortschritt", font=font(56, True), fill=(255, 255, 255))
    d.text((X, 1222), "in den letzten 7 Tagen", font=font(40), fill=(214, 228, 226))
    y = 1330
    f_h = font(38, True)
    for _, it in items[:4]:
        c = CAT_COLORS.get(it.get("category"), (148, 163, 184))
        d.ellipse([X, y + 14, X + 18, y + 32], fill=c)
        txt = it["headline"]
        while d.textlength(txt, font=f_h) > MW - 40 and len(txt) > 10:
            txt = txt.rstrip("…").rstrip()[:-1].rstrip() + "…"     # zu lang: kürzen mit Auslassungszeichen
        d.text((X + 36, y), txt, font=f_h, fill=(240, 246, 244))
        y += 62
    brand, slogan = cfg.get("branding", ""), cfg.get("slogan", "")
    if brand:
        f_b, f_s = font(32, True), font(30)
        tail = (" " + slogan) if slogan else ""
        sw = d.textlength(tail, font=f_s) if tail else 0
        d.text((X + MW - sw, 1846), tail, font=f_s, fill=(200, 214, 212))
        d.text((X + MW - sw - d.textlength(brand, font=f_b), 1842), brand, font=f_b, fill=(240, 246, 244))
        icon_path = os.path.join(BASE, "icon-192.png")
        if os.path.exists(icon_path):
            ic = Image.open(icon_path).convert("RGBA").resize((50, 50), Image.LANCZOS)
            img.paste(ic, (int(X + MW - sw - d.textlength(brand, font=f_b) - 62), 1832), ic)
    img.save(out_path, "PNG", optimize=True)
    return out_path


def main():
    load_env()
    cfg = load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"

    if cmd == "testfeeds":
        test_feeds(cfg)
        return

    con = db_connect(cfg)

    if cmd == "rebuild":
        write_facts_json(cfg, con)
    elif cmd == "weekly":
        check_setup(cfg, need_llm=False)
        weekly(cfg, con)
    elif cmd == "render":
        row = con.execute("SELECT data FROM drafts WHERE id=?", (int(sys.argv[2]),)).fetchone()
        if not row:
            sys.exit("Entwurf nicht gefunden.")
        print(render_story_png(cfg, json.loads(row["data"]), os.path.join(BASE, f"story_{sys.argv[2]}.png")))
    elif cmd == "approvals":
        check_setup(cfg, need_llm=False)
        log(f"{process_updates(cfg, con)} Telegram-Updates verarbeitet.")
    elif cmd == "collect":
        check_setup(cfg)
        collect(cfg, con)
    elif cmd == "bot":
        check_setup(cfg, need_llm=False)
        log("Bot läuft (Strg+C zum Beenden) …")
        while True:
            try:
                process_updates(cfg, con, wait_seconds=50)
            except KeyboardInterrupt:
                break
            except Exception as e:
                log("Bot-Fehler:", e)
                time.sleep(10)
    elif cmd == "run":
        check_setup(cfg)
        process_updates(cfg, con)
        collect(cfg, con)
        process_updates(cfg, con)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
