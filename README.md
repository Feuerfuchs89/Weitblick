# Weitblick statt Stillstand.

![Weitblick](logo-hell.png)

Sammelt belegte Beschlüsse und Zahlen aus RSS-Feeds, lässt sie von einer KI prüfen und aufbereiten,
schickt jeden Entwurf zur Freigabe an dich in Telegram und veröffentlicht erst nach deinem Klick
in Kanal + App. Alle Dateien liegen in einem Ordner.

| Datei | Zweck |
|---|---|
| `collector.py` | Feed-Sammler, KI-Prüfung, Telegram-Bot, PNG-Grafik, schreibt `facts.json` |
| `config.json` | Feeds, KI-Modell, Limits, Branding |
| `.env.example` | Vorlage für Tokens/Schlüssel → als `.env` kopieren |
| `index.html`, `manifest.json`, `sw.js`, Icons (`icon-*.png`, `apple-touch-icon.png`, `favicon.png`) | Installierbare PWA |
| `weitblick-foto.jpg` | Titelfoto oben im Statusbild (eigenes Foto einfach gleichnamig ersetzen, 1080x860) |
| `hero-1.jpg` … `hero-5.jpg` | Slideshow im App-Kopf – weitere Fotos in `HERO_SLIDES` in `index.html` eintragen |
| `logo-hell.png`, `logo-dunkel.png` | Logo quer, z. B. als Kanalbild oder Briefkopf |
| `facts.json` | Daten für die PWA (enthält anfangs nur einen Platzhalter) |

## 1. Telegram einrichten
1. In Telegram **@BotFather** → `/newbot` → Token kopieren.
2. Öffentlichen Kanal anlegen, den Bot dort als **Administrator** (Recht „Beiträge veröffentlichen“) hinzufügen.
3. `.env.example` zu `.env` kopieren, Token + KI-Schlüssel eintragen.
4. `python collector.py bot` starten, dem Bot privat `/id` schreiben → Chat-ID in `.env` als
   `TELEGRAM_ADMIN_CHAT_ID` eintragen. Bot mit Strg+C beenden.

## 2. Feeds prüfen
```
python collector.py testfeeds
```
Die Feed-Adressen in `config.json` sind Vorschläge und **nicht alle geprüft**. Was „FEHLER“ zeigt:
auf der jeweiligen Webseite nach dem RSS-Link suchen und ersetzen oder `"enabled": false` setzen.
`keywords` filtert breite Feeds (z. B. Faktenchecks) vor, das spart KI-Kosten.

## 3. Betrieb
**Variante A – Cronjob** (z. B. Raspberry Pi, alle 30 Minuten; Klicks werden beim nächsten Lauf verarbeitet):
```
*/30 * * * * cd /pfad/zum/ordner && /usr/bin/python3 collector.py run >> collector.log 2>&1
```
**Variante B – sofortige Reaktion auf Klicks:** zusätzlich dauerhaft `python collector.py bot`
laufen lassen und im Cronjob `collect` statt `run` verwenden.
Nicht beide gleichzeitig `run` und `bot` – Telegram erlaubt nur einen Abholer der Updates.

Optional `pip install pillow` für die 9:16-PNG im Telegram-Post (ohne Pillow wird nur Text gepostet).

## 4. PWA veröffentlichen
Den Ordner auf einen HTTPS-Webspace legen (z. B. GitHub Pages). Läuft der Collector im selben
Git-Repo, setze `"git_autopush": true` – dann wird `facts.json` nach jeder Freigabe gepusht.
`.gitignore` hält `.env`, Datenbank und Bilder aus dem Repo heraus.
Nach Änderungen an `index.html` in `sw.js` die Version (`fakten-v1` → `fakten-v2`) erhöhen.

## KI-Anbieter
Standard ist Anthropic (`llm_provider: "anthropic"`). Für OpenAI oder kompatible Anbieter:
`"llm_provider": "openai"`, passendes `llm_model` und ggf. `llm_base_url` setzen.

## Themen und Ebenen
Jeder Fakt hat ein **Thema** (Energie, Soziales, Demokratie, Verkehr, Natur – Leiste unten in der App)
und eine **Ebene** (Bund, Land, Kommune – Schalter oben) plus Ort, z. B. „Kommune · Leipzig“.
Die KI bestimmt beides; pro Feed gibt es Vorgaben (`default_level`, `default_place`).
Für Landes- und Kommunal-Erfolge eigene Feeds eintragen (Ratsinformationssystem der Stadt,
Landtagsfraktion) – zwei Platzhalter stehen deaktiviert in `config.json`.

## Die Mitte erreichen
Die KI liefert zu jedem Fakt zusätzlich:
- **vier Blickwinkel** auf denselben Fakt: Geldbeutel, Heimat & Region, Sicherheit, Alltag & Gesundheit.
  In der App wählst du einen davon, und Statusbild und Text passen sich an.
- einen **Einwand-Check**: den häufigsten skeptischen Einwand plus eine sachliche Antwort.
- im Telegram-Entwurf eine **⚠️ Warnung vor Szenewörtern** (Liste `jargon` in `config.json`).

`"neutral_sender": true` sorgt dafür, dass in den Texten die Quelle und die beschließende Stelle im
Vordergrund stehen und nicht die Partei. Die Blickwinkel dürfen nur Angaben aus dem Artikel betonen,
keine neuen Zahlen. Der Leitfaden in der App (Fragezeichen-Symbol oben) fasst die Regeln zusammen.

Für das PNG im App-Look `Poppins-Bold.ttf` (Logo/Fettschrift) und `Figtree-Regular.ttf` (Google Fonts) in den Ordner legen.
Ohne diese Dateien wird DejaVu oder Arial verwendet.

## Wichtig
Die KI darf laut Prompt nur Zahlen aus dem Artikel verwenden – Fehler sind trotzdem möglich.
Prüfe Zahl und Quelle vor jedem Klick auf „Freigeben“; dafür ist der Freigabe-Schritt da.
