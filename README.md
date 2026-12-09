# Weitblick statt Stillstand.

![Weitblick](logo-hell.png)

Ein unabhängiges Indie-Projekt: Weitblick sammelt belegte Beschlüsse und Zahlen aus RSS-Feeds, lässt
sie von einer KI prüfen und aufbereiten, schickt jeden Entwurf zur Freigabe an dich in Telegram und
veröffentlicht erst nach deinem Klick in Kanal + App.

App: **https://feuerfuchs89.github.io/Weitblick/**

| Datei | Zweck |
|---|---|
| `collector.py` | Feed-Sammler, KI-Prüfung, Telegram-Bot, Bilder, Wochenbilanz, schreibt `facts.json` |
| `config.json` | Feeds, KI-Modell, Limits, Branding, Themenfotos, App-Adresse |
| `.env.example` | Vorlage für Tokens/Schlüssel → als `.env` kopieren (nur für Betrieb auf eigenem Rechner) |
| `weitblick-workflow.yml` | Automatischer Betrieb über GitHub Actions → gehört nach `.github/workflows/weitblick.yml` |
| `index.html`, `manifest.json`, `sw.js`, Icons | Installierbare App (PWA) |
| `poppins-400/500/700.woff` | Schrift, lokal eingebunden (keine Verbindung zu Google) |
| `foto-energie.jpg` … `foto-demokratie.jpg` | Foto oben im Statusbild je Thema (1080x860) |
| `weitblick-foto.jpg` | Ersatzfoto, falls ein Themenfoto fehlt |
| `hero-1.jpg` … `hero-5.jpg` | Slideshow im App-Kopf – weitere Fotos in `HERO_SLIDES` in `index.html` eintragen |
| `logo-hell.png`, `logo-dunkel.png` | Logo quer, z. B. als Kanalbild |
| `facts.json` | Daten für die App (anfangs nur ein Platzhalter) |
| `LICENSE` | Alle Rechte vorbehalten (siehe unten) |

## 1. Telegram einrichten
1. In Telegram **@BotFather** → `/newbot` → Token kopieren.
2. Öffentlichen Kanal anlegen, den Bot dort als **Administrator** (Recht „Beiträge veröffentlichen“) hinzufügen.
3. Deine Chat-ID: einmal lokal `python collector.py bot` starten, dem Bot privat `/id` schreiben.

## 2. Betrieb über GitHub Actions (empfohlen – kein eigener Rechner)
1. Im Repo unter **Settings → Secrets and variables → Actions** vier Secrets anlegen:
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_CHAT_ID`, `TELEGRAM_CHANNEL_ID`, `LLM_API_KEY`.
   Secrets sind für niemanden sichtbar, auch nicht in den Logs.
2. `weitblick-workflow.yml` im Repo als **`.github/workflows/weitblick.yml`** anlegen
   (auf github.com: *Add file → Create new file*, als Namen `.github/workflows/weitblick.yml` eintippen,
   Inhalt einfügen). GitHub verlangt genau diesen Ordner – die einzige Ausnahme von „keine Unterordner“.
3. Unter **Actions** einmal „Run workflow“ drücken zum Testen.

Danach läuft alles von selbst: alle 30 Minuten werden Feeds gelesen und deine Telegram-Klicks
abgeholt (Freigaben erscheinen also mit bis zu ~30 Minuten Verzögerung), montags kommt die Wochenbilanz.
Die Datenbank liegt im privaten Actions-Cache, nicht im Repo. Geht sie verloren, stellt der
Collector die freigegebenen Fakten automatisch aus `facts.json` wieder her.

**Alternative eigener Rechner** (z. B. Raspberry Pi): `.env` ausfüllen, dann Cronjob
`*/30 * * * * cd /pfad && python3 collector.py run` und montags `python3 collector.py weekly`.
Nie gleichzeitig Actions und eigenen Rechner laufen lassen.

## 3. Feeds prüfen
`python collector.py testfeeds` – Feeds mit „FEHLER“ ersetzen oder `"enabled": false` setzen.
Neu dabei: Grüne Landtagsfraktion Sachsen (Ebene Land) und Leipziger Internet Zeitung mit
Stichwortfilter auf Stadtratsbeschlüsse (Ebene Kommune).

## 4. „Über Weitblick“ ausfüllen
Oben in `index.html` stehen:
- `CONTACT` – Telegram-Link und/oder Mail für „Fehler melden“ (leer = ausgeblendet)
- `IMPRESSUM` – Name und ladungsfähige Anschrift (leer = ausgeblendet)

**Impressum:** Für Seiten mit politisch-meinungsbildenden Inhalten verlangt der Medienstaatsvertrag
(§ 18 MStV) häufig einen namentlich Verantwortlichen mit Anschrift – auch bei privaten Projekten.
Das ist keine Rechtsberatung; im Zweifel kurz fachlich prüfen lassen. Wer keine Privatadresse
veröffentlichen will, nutzt oft einen Impressum-Service oder eine c/o-Anschrift.

## Funktionen
- **Themen und Ebenen:** Thema (Leiste unten) + Bund/Land/Kommune (Schalter oben) + Ort.
- **Die Mitte erreichen:** vier Blickwinkel je Fakt, Einwand-Check, Warnung vor Szenewörtern, Leitfaden (?).
- **Bild teilen:** Vorschau mit Wahl *Story 9:16* (Status/Story) oder *Quadrat 1:1* (Feed/Chats),
  oben jeweils das Foto zum Thema.
- **Fakt-Links:** jeder Fakt hat eine eigene Adresse (`…/Weitblick/#fakt-12`); Gruppentexte und
  Kanalposts verlinken darauf.
- **Archivkopie:** bei jeder Freigabe wird die Quelle bei der Wayback Machine gesichert
  (`archive_sources` in `config.json`).
- **Wochenbilanz:** montags Bild + Liste der Woche im Kanal (`python collector.py weekly`).

## Wer darf etwas ändern?
- **Die App ändern kannst nur du.** Auf GitHub darf standardmäßig nur der Repo-Inhaber Änderungen
  hochladen. Andere können höchstens eine Kopie (Fork) anlegen – deine App bleibt davon unberührt.
- **Inhalte kommen nur über dich.** Fakten landen ausschließlich nach deinem Klick im Telegram-Chat
  in `facts.json`; der Bot reagiert nur auf deine Chat-ID.
- **Schlüssel bleiben geheim:** Tokens liegen als GitHub-Secrets bzw. in `.env` (nie im Repo).
- **Kopieren verhindern geht technisch nicht:** Alles, was ein Browser anzeigt, kann man ansehen.
  Rechtlich schützt dich `LICENSE` („Alle Rechte vorbehalten“): Ohne deine Zustimmung darf niemand
  Code, Logo, Design oder Fotos übernehmen.
- **Noch mehr Schutz (optional):** Repo auf *privat* stellen – GitHub Pages aus privaten Repos
  braucht allerdings ein kostenpflichtiges GitHub-Konto (Pro). Zusätzlich in den Repo-Einstellungen
  unter *Branches* eine Schutzregel für `main` anlegen.

## KI-Anbieter
Standard ist Anthropic (`llm_provider: "anthropic"`). Für OpenAI oder kompatible Anbieter:
`"llm_provider": "openai"`, passendes `llm_model` und ggf. `llm_base_url` setzen.

## Wichtig
Die KI darf laut Prompt nur Zahlen aus dem Artikel verwenden – Fehler sind trotzdem möglich.
Prüfe Zahl und Quelle vor jedem Klick auf „Freigeben“; dafür ist der Freigabe-Schritt da.
Nach Änderungen an `index.html` in `sw.js` die Cache-Version erhöhen (`weitblick-v8` → `v9`).
