# Reolink Downloader

Kommandozeilen-Tool zum Herunterladen und Auflisten von Aufnahmen auf Reolink-Kameras über die lokale API.

## Setup

```bash
# Virtuelle Umgebung erstellen und aktivieren
python -m venv venv
venv\Scripts\activate

# Abhängigkeiten installieren
pip install -r requirements.txt

# Passwort einmalig speichern (Windows Credential Manager)
python reolink-downloader.py --setup-password
```

## Konfiguration

Kameras werden in `config.json` definiert:

```json
{
    "cameras": [
        {"name": "cam1", "host": "192.168.1.40", "channel": 0},
        {"name": "cam2", "host": "192.168.1.41", "channel": 0}
    ],
    "username": "reolink",
    "output_dir": "downloads",
    "stream": "main"
}
```

| Feld         | Beschreibung                                      |
|--------------|---------------------------------------------------|
| `cameras`    | Liste der Kameras mit Name, IP und Kanal           |
| `username`   | Benutzername (gemeinsam für alle Kameras)           |
| `output_dir` | Standard-Ausgabeverzeichnis                        |
| `stream`     | Stream-Typ: `main` (hohe Auflösung) oder `sub`    |
| `use_https`  | optional, `true` = Kamera über HTTPS ansprechen (Standard: `false`); auch je Kamera möglich |

**Verschlüsselung:** Ohne `use_https` laufen Anmeldung und Aufnahmen unverschlüsselt durch das Heimnetz. HTTPS muss an der Kamera eingeschaltet sein. In jedem Fall empfiehlt sich ein eigenes Kamera-Konto mit wenig Rechten.

## Ablauf (Flow)

```
1. Konfiguration laden (config.json)
2. Passwort aus Windows Credential Manager lesen
3. Pro Kamera:
   a. Verbindung aufbauen (Login + Host-Daten laden)
   b. Zeitraum in einzelne Tage aufteilen
      (API-Limit: max ~200 Ergebnisse pro Abfrage; volle Tage werden weiter geteilt)
   c. Tagesweise VOD-Dateien abfragen, bei Fehlern bis zu 3 Versuche
   d. Je nach Modus:
      --list:  Ergebnisse anzeigen (Statistik oder Einzelauflistung)
      default: Dateien herunterladen (1 MB Chunks, Fortschritt + ETA)
   e. Verbindung trennen (Logout)
```

Kameras werden gleichzeitig geladen, mehrere Einträge mit derselben Adresse (Kanäle eines Rekorders) nacheinander.

**Download-Ablauf im Detail:**

```
Für jede gefundene Aufnahme:
  ├── Ende vor weniger als 2 Minuten? → Zuletzt laden, nach höchstens gut 2 Minuten Wartezeit;
  │   wird dann immer noch aufgenommen: auslassen und als fehlend melden
  ├── Datei existiert bereits? → Überspringen (oder überschreiben mit --force);
  │   ist sie kleiner als auf der Kamera, wird sie neu geladen
  ├── Zielverzeichnis anlegen: <output>/<name>_<host>/<datum>/ (Sub-Stream: <name>_sub_<host>)
  ├── Datei herunterladen als: <datum>_<uhrzeit>.mp4
  │   Bei Fehlern oder zu wenig Daten bis zu 3 Versuche. Bleibt die Datei kleiner, als die Kamera
  │   angibt, wird sie als „unvollständig“ gemeldet und beim nächsten Lauf für diesen Tag neu geladen
  │   (weitere Aufnahme mit derselben Startsekunde bei der Zeitumstellung: <datum>_<uhrzeit>_2.mp4)
  └── Fortschritt anzeigen: [Nr/Gesamt %] [Speed, ETA] Dateiname
```

Beide Downloader reservieren den lokalen Dateinamen vor dem Laden in `.recordings.db` im jeweiligen Kameraordner. Die Zuordnung zur Kameradatei bleibt bei einem Abbruch und bei wechselnden Tageslisten erhalten. **Diese Datei beim Umziehen oder Sichern mitnehmen.** Bei lückenhafter Tagesliste bleiben Sekunden mit unbekannten Altdateien bis zum nächsten vollständigen Lauf offen. Bei genau einer Aufnahme und einer Datei pro Sekunde wird der Name übernommen. Ein zu kurzes Teilstück wird erst nach erfolgreichem Laden ersetzt. In der doppelten Herbststunde (MEZ/MESZ) bleibt es separat. Mehrere Dateien derselben Sekunde werden nur übernommen, wenn alle Größen verschieden sind und genau zu allen Aufnahmen passen. Bei unklarer Zuordnung bleiben vorhandene Dateien liegen und die Aufnahmen bekommen eigene Namen. Das kann zusätzlichen Platz kosten.

Bei Endzeiten mit UTC-Versatz zählt für die Wartefrist die tatsächlich verstrichene Zeit, auch bei der Zeitumstellung. Ohne Versatz bleibt die doppelte Herbststunde mehrdeutig.

Zu kurze Übertragungen bleiben als `.incomplete` getrennt liegen. Nach einem erfolgreichen Download wird das Teilstück entfernt. Kann die Kamera einen gerade endenden Clip bei der Nachabfrage nicht eindeutig bestätigen, bleibt er offen. Den Tag später erneut laden.

Bei Kamerafehlern nennen Konsole und Status den Fehlertyp und eine kurze Ursache, etwa eine abgelehnte Anmeldung oder eine Zeitüberschreitung. Der vollständige Fehlertext der Kamerabibliothek kann Zugangsdaten enthalten und wird weggelassen.

Fällt eine Datei, ein Tag oder eine Kamera aus, läuft der Rest weiter. Was fehlt, steht am Ende der Ausgabe, der Rückgabecode ist dann 1 (auch nach einem Abbruch mit `Ctrl+C`). Reste abgebrochener Downloads (`.part`) werden beim nächsten Lauf gelöscht, wenn sie älter als ein Tag sind.

**Listing-Verhalten:**
- Mehr als 100 Aufnahmen → Tagesstatistik (Anzahl, Dauer, Größe pro Tag)
- 100 oder weniger → Einzelauflistung mit Start-/Endzeit und Dateiname
- Falls im gewählten Stream keine Aufnahmen: automatischer Fallback auf anderen Stream

## Kommandozeilen-Optionen

```
Optionen:
  -l, --list              Aufnahmen auflisten (nicht herunterladen)
  -d, --date YYYY-MM-DD   Bestimmtes Datum
  --from YYYY-MM-DD       Startdatum (zusammen mit --to)
  --to YYYY-MM-DD         Enddatum (zusammen mit --from)
  --camera NAME           Nur bestimmte Kamera (Name oder IP)
  -o, --output PFAD       Ausgabeverzeichnis
  --force                 Existierende Dateien überschreiben
  --setup-password        Passwort im Credential Manager speichern
```

## Beispiele

### Passwort einrichten

```bash
python reolink-downloader.py --setup-password
```

### Aufnahmen auflisten

```bash
# Alle Kameras, letzte 90 Tage
python reolink-downloader.py -l

# Bestimmter Tag, eine Kamera
python reolink-downloader.py -l -d 2026-03-07 --camera cam1

# Zeitraum
python reolink-downloader.py -l --from 2026-02-01 --to 2026-02-28
```

### Aufnahmen herunterladen

```bash
# Gestern (Standard), alle Kameras
python reolink-downloader.py

# Bestimmter Tag
python reolink-downloader.py -d 2026-03-07

# Zeitraum, eine Kamera, eigenes Verzeichnis
python reolink-downloader.py --camera cam2 --from 2026-01-29 --to 2026-02-28 -o D:\backup

# Erneut herunterladen (existierende überschreiben)
python reolink-downloader.py -d 2026-03-07 --force
```

### Abbrechen

`Ctrl+C` beendet Auflisten und Download nach der aktuellen Abfrage bzw. Datei sauber, ein zweites `Ctrl+C` sofort. Der Rückgabecode ist dann 1.

## Dateistruktur der Downloads

```
downloads/
├── cam1_192.168.1.40/
│   ├── 2026-03-07/
│   │   ├── 2026-03-07_08-15-30.mp4
│   │   ├── 2026-03-07_08-20-45.mp4
│   │   └── ...
│   └── 2026-03-08/
│       └── ...
└── cam2_192.168.1.41/
    └── ...
```

Mit `"stream": "sub"` heißen die Kameraordner `cam1_sub_192.168.1.40` usw.; `cam1_192.168.1.40` ist dem Main-Stream vorbehalten.

## Speicherdauer und Aufräumen (`cleanup.py`)

Aufnahmen, Bildausschnitte, alle Kennzeichen-Lesungen (auch fremder Fahrzeuge) und Korrekturen bleiben **unbegrenzt** liegen; nichts wird automatisch gelöscht. Wer Videos von Hand löscht, behält Ausschnitte und Lesungen. Zum Aufräumen gibt es einen eigenen Befehl:

```bash
# Probelauf: zeigt nur, was gelöscht würde
python cleanup.py --older-than 30 --what plates

# wirklich löschen
python cleanup.py --older-than 90 --what videos,events --delete
```

| Option | Bedeutung |
|---|---|
| `--older-than TAGE` | Pflicht: nur Aufnahmen, die älter sind (nach dem Datum im Dateinamen) |
| `--what LISTE` | Pflicht: `videos` (Clips), `events` (Bildausschnitte und Erkennungen), `plates` (Kennzeichenbilder und Lesungen), `labels` (Korrekturen von Hand, nicht wiederherstellbar) |
| `--delete` | wirklich löschen; ohne diesen Schalter ist es ein Probelauf |
| `--allow-empty` | auch löschen, wenn von einer Kamera dann nichts übrig bleibt |
| `--det-dir PFAD` | Erkennungsordner wie beim Viewer, sonst `<output_dir>/detections` |
| `--plates-camera NAME` | Kamera für alte Kennzeichen ohne Kameraangabe wie beim Viewer, sonst `garage2` |

Beide Läufe nennen den Pfad zu `labels.db`. Bei einem abweichenden Ordner oder Kameranamen dieselben Optionen wie für den Viewer angeben. Der Viewer vermerkt beides in `<output_dir>/.viewer.json`. Bei einem Widerspruch verweigern die Programme den Zugriff. Vor einem gewollten Wechsel alle Viewer beenden, Korrekturen und Zuordnung prüfen und die bisherige Datei `.viewer.json` als Sicherung umbenennen. Dann den Viewer mit den neuen Optionen starten.

**Beim Umstieg** Viewer und Cleanup zusammen aktualisieren. Falls bisher ein anderer Erkennungsordner oder eine andere Kennzeichenkamera benutzt wurde, zuerst den neuen Viewer mit den bisherigen Optionen starten. Einen früheren externen Ordner kann Cleanup ohne Vermerk nicht finden.

Gelöscht werden nur Dateien nach dem eigenen Namensschema in der Aufnahme- und Erkennungsablage und nur von Kameras aus `config.json`, Verknüpfungen werden nicht verfolgt. Im Zweifel bleibt etwas liegen; es steht dann unter „NICHT gelöscht, bitte prüfen“, und der Rückgabecode ist 1:

- Solange geschützte Ergebnisse bleiben, bleiben auch ihre Abschlusszeilen erhalten. Scheitert das Umschreiben einer Ergebnisdatei, überspringt Cleanup die davon abhängigen Dateien. Nach Schließen des Lesers den Lauf wiederholen.
- Bei **mehrdeutiger Zuordnung** durch zwei Kameras oder Streams mit demselben Zielordner, mehrere Korrekturdateien oder widersprüchliche Korrekturen stoppt der Lauf vor dem Löschen. Groß- und Kleinschreibung allein spielt keine Rolle.
- **Alles wäre alt:** Ist auch die neueste Aufnahme einer Kamera älter als die Frist, geht vielleicht die Uhr des PCs vor, oder die Kamera war lange aus. Leere Dateien und unmögliche Aufnahmezeitpunkte zählen beim Prüfen der neuesten Aufnahme nicht mit. Uhr prüfen, dann mit `--allow-empty` wiederholen.
- **Ordner fehlt, ist leer oder eine Verknüpfung:** Die Clips gelten weiter als bearbeitet, sonst würden sie nach dem Wiederverbinden der Platte neu ausgewertet.
- **Frühere Kameras oder Adressen:** Die Kamera mit altem Namen und alter Adresse zusätzlich in `config.json` eintragen und den Aufruf wiederholen, oder die Dateien von Hand löschen.

**Von Hand bestätigte oder korrigierte Clips bleiben**, auch wenn sie älter als die Frist sind, samt Bildausschnitten, Erkennungen und Kennzeichendaten dieses Clips (Main- und Sub-Stream). Probelauf und Löschen nennen ihre Zahl. Ausgenommen sind Clips, in denen nur Fehlalarme markiert wurden. Wer auch bestätigte Clips löschen will, nennt zusätzlich `labels`; dann verschwinden die alten Korrekturen ebenfalls. Ist `labels.db` nicht lesbar, wird nichts gelöscht.

`detect.py` und `plates_scan.py` vorher beenden. Gleichzeitige Korrekturen speichert der Viewer nacheinander. Ist die Ablage durch Cleanup gesperrt, wartet er drei Sekunden und meldet dann einen Fehler. Bei einer Fehlermeldung nach dem Aufräumen erneut speichern. Die Datei `.labels.guard` bleibt liegen, die Sperre endet auch bei einem Prozessabbruch. Auf einer Freigabe müssen Dateisperren über alle beteiligten Rechner hinweg funktionieren.

`events` und `plates` ohne `videos` löscht nur die Ergebnisse; noch vorhandene Clips gelten weiter als bearbeitet.

## Tests

```bash
pip install pytest flask numpy opencv-python-headless playwright
python -m pytest tests
```

Die Tests laufen ohne Kamera, Netz, Passwortspeicher und Modelle. Einige brauchen ffmpeg, die der Oberfläche (`test_ui.py`) playwright und Chromium (unter `c:\localapps\chromium`, Pfad in `CHROMIUM_EXE` oder per `playwright install chromium`); fehlt das, werden sie übersprungen.

## Abhängigkeiten

- `reolink-aio` — Async Reolink API Client
- `keyring` — Sichere Passwortspeicherung (Windows Credential Manager)
- `aiohttp` — HTTP-Client für Downloads

---

# Timelapse Generator (`timelapse.py`)

Erstellt ein Timelapse-Video aus Reolink motion-triggered Aufnahmen.
Extrahiert die ersten N Frames aus jedem Video und wählt daraus eine
gleichmäßig über den Tag verteilte Auswahl aus.

## Voraussetzungen

FFmpeg muss unter `c:\localapps\ffmpeg\bin\` installiert sein (keine pip-Abhängigkeiten).

Download: [ffmpeg-master-latest-win64-gpl-shared.zip](https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip)
→ Inhalt nach `c:\localapps\ffmpeg\` entpacken (sodass `c:\localapps\ffmpeg\bin\ffmpeg.exe` existiert).

## Ablauf

```
1. Alle Videos eines Zeitraums einlesen (sortiert nach Zeitstempel im Dateinamen)
2. Aus jedem Video die ersten N Frames extrahieren (mit absolutem Zeitstempel)
3. Gleichmäßig über die Tagesfenster verteilte Ziel-Zeitpunkte berechnen (Stunden dazwischen zählen nicht)
4. Pro Ziel-Zeitpunkt den nächstgelegenen verfügbaren Frame wählen
5. Frames per ffmpeg zu einem einzelnen Timelapse-Video zusammensetzen
```

## Kommandozeilen-Optionen

```
  --input-dir PATH       Eingabeverzeichnis (kann cam1/, cam1/cam1_IP/ oder c:\video.in\ sein)
  --output-dir PATH      Ausgabeverzeichnis (Standard: c:\video.out\timelapse)
  --date YYYY-MM-DD      Einzelnes Datum, Komma-Liste oder "all" (Standard: gestern)
  --from YYYY-MM-DD      Startdatum (ohne --to: bis zum letzten vorhandenen Tag)
  --to   YYYY-MM-DD      Enddatum   (ohne --from: ab dem ersten vorhandenen Tag)
  --frames-per-video N   Frames vom Anfang jedes Videos (Standard: 1)
  --duration SEC         Gewünschte Ausgabelänge in Sekunden (Standard: 10s pro Tag)
  --total-frames N       Feste Frameanzahl (überschreibt --duration)
  --day-start HH:MM      Beginn des Tagesfensters (Standard: 16:00)
  --day-end   HH:MM      Ende des Tagesfensters   (Standard: 21:00)
                         Beginn nach dem Ende = über Mitternacht: 22:00 bis 06:00 ist die Nacht
                         nach dem jeweiligen Datum
  --fps N                Framerate des Ausgabevideos (Standard: 10)
  --width / --height     Auflösung skalieren (Standard: original)
```

## Ausgabe-Dateiname

```
timelapse_{cam}_{datum}.mp4              # einzelner Tag
timelapse_{cam}_{startdatum}_{enddatum}.mp4   # Zeitraum
```

`{cam}` ist der Name des Kameraordners ohne die angehängte IP, z. B. `cam1`, `garage2` oder `garage2_sub`.

## Beispiele

```bash
# Alle Tage, automatische Dauer (10s/Tag), Standardfenster 16-21 Uhr
python timelapse.py --input-dir c:\video.in --from 2026-02-12 --to 2026-02-28

# Mehr Kandidaten durch breiteres Zeitfenster und mehr Frames pro Video
python timelapse.py --input-dir c:\video.in --from 2026-02-12 --to 2026-02-28 \
    --day-start "" --day-end "" --frames-per-video 3

# Feste Ausgabelänge 60 Sekunden
python timelapse.py --input-dir c:\video.in --date all --duration 60

# Nur ein Tag, halbe Auflösung
python timelapse.py --input-dir c:\video.in --date 2026-02-15 --width 960 --height 540
```

---

# Erkennungs-Pipeline (Personen, Fahrräder, Fahrzeuge, Kennzeichen)

Zweistufig, damit nicht alle 12-MP-Clips geladen werden müssen:

1. **Sub-Stream laden** (klein, ~1/5 der Größe) und **Personen/Fahrräder/Fahrzeuge erkennen** (`detect.py`).
2. Nur Clips mit **nahen, fahrenden Fahrzeugen** im **Main-Stream** nachladen und **Kennzeichen lesen** (`plates_scan.py`).
3. Ergebnisse im **Ereignis-Viewer** ansehen (`viewer.py`, siehe unten).

## Werkzeuge

Erkennung und Kennzeichen laufen in einem eigenen venv unter `c:\localapps\alpr` (nur CPU):

```bash
python -m venv c:\localapps\alpr\venv
c:\localapps\alpr\venv\Scripts\pip install torch --index-url https://download.pytorch.org/whl/cpu
c:\localapps\alpr\venv\Scripts\pip install ultralytics "fast-alpr[onnx]" opencv-python-headless truststore lap
```

Modelle liegen in `c:\localapps\alpr\models`. `detect.py` braucht dort `yolo11n.pt` (Erkennung) und `yolo11m.pt` (Prüfstufe), `plates_scan.py` nur `yolo11n.pt`. Ultralytics lädt beide Dateien beim ersten Zugriff in den aktuellen Ordner:

```bash
mkdir c:\localapps\alpr\models
cd /d c:\localapps\alpr\models
c:\localapps\alpr\venv\Scripts\python -c "from ultralytics import YOLO; YOLO('yolo11n.pt'); YOLO('yolo11m.pt')"
```

Die fast-alpr-Modelle werden beim ersten Lauf dorthin geladen. ffmpeg wie beim Timelapse unter `c:\localapps\ffmpeg\bin`.

## Ablauf

```bash
# 1. Sub-Stream laden (je Kamera nur ein Download gleichzeitig; Kameras parallel möglich)
python fetch_clips.py --camera garage2 --stream sub --from 2026-10-22 --to 2026-11-18

# 2. Stufe 1: Personen, Zweiräder (+ Fahrzeuge bei garage2), dauerhaft alle 10 min neue Clips
c:\localapps\alpr\venv\Scripts\python detect.py --camera garage2 --classes all --watch 600
c:\localapps\alpr\venv\Scripts\python detect.py --camera schuppen2 --classes person,bike --watch 600

# Clips mit Personen im aktuellen Format neu auswerten (z. B. nach Änderungen an der Erkennung)
c:\localapps\alpr\venv\Scripts\python detect.py --camera garage2 --classes all --redo-persons

# 3. Main-Stream nur für Clips mit nahen, fahrenden Fahrzeugen nachladen
python fetch_clips.py --camera garage2 --stream main --from 2026-10-22 --to 2026-11-18 ^
    --from-events downloads\detections\garage2\events.jsonl

# 4. Stufe 2: Kennzeichen lesen
c:\localapps\alpr\venv\Scripts\python plates_scan.py --camera garage2

# Kameraeinstellungen (Bild/Nacht/IR) auslesen
python camsettings.py --camera garage2
```

| Skript | wichtige Optionen |
|---|---|
| `fetch_clips.py` | `--camera`, `--stream main\|sub`, `--from`, `--to`, `--only <liste.txt>`, `--from-events <events.jsonl>`, `--min-area` (0.02), `--min-path` (0.05) |
| `detect.py` | `--camera` oder Ordner/Dateien + `--out`, `--classes` (Komma-Liste aus `person`, `bike` = Fahrrad/Motorrad, `vehicle` = Auto/Bus/LKW, oder `all`), `--redo-persons` (bearbeitete Clips mit Personen neu auswerten, Fortschritt in `done_v2.txt`), `--fps` (2), `--from`, `--to`, `--watch SEK` |
| `plates_scan.py` | `--camera` oder Ordner/Dateien + `--out`, `--from`, `--to`, `--fps` (2), `--min-plate-area` (0.008), `--keep-area` (0.02) |

Alle Schritte sind fortsetzbar (`done.txt` bzw. vorhandene Dateien werden übersprungen). Wird ein Clip später mit anderer Größe neu geladen, werten ihn `detect.py` und `plates_scan.py` noch einmal aus; der Viewer zeigt dann nur das neue Ergebnis. Bei Einträgen aus älteren Versionen ist die Größe nicht bekannt, sie gelten weiter als erledigt.

- `fetch_clips.py` lädt weiter, wenn ein Tag oder Clip scheitert, nennt am Ende, was fehlt, und endet dann (ebenso nach `Ctrl+C`) mit Rückgabecode 1. Auf Clips, die gerade erst enden, wartet es wie der Downloader. Je Kamera und Stream läuft es nur einmal. Es hört auf, bevor der Datenträger voll ist (200 MB Reserve).
- Defekte oder unvollständige Clips meldet `detect.py` bzw. `plates_scan.py` als `FEHLER`; sie bleiben offen und werden nach erneutem Laden oder beim nächsten Start wieder versucht. Fehlt der Eingabeordner, melden sie das (Rückgabecode 1). Bei voller Platte bricht der Durchlauf ab; mit `--watch` geht es danach weiter.
- Je Ausgabeordner läuft nur eine Erkennung (Sperrdatei `.detect.lock`, `.plates.lock`). `--redo-persons` darf neben `--watch` laufen.
- `--redo-persons` ersetzt nur die Klassen aus `--classes`; frühere Erkennungen anderer Klassen bleiben im Viewer. Neue Abschlüsse erfassen die Klassen je Dateigröße. Fehlen angeforderte Klassen für die aktuelle Größe, holt auch der normale Lauf sie nach. Ältere Abschlüsse ohne Größenfeld in `done_v2.txt` gelten wie bisher.
- Viewer und `--from-events` verwenden je Klasse die letzte abgeschlossene Auswertung, auch wenn sie keine Treffer hatte. Beim Umstieg bleiben ältere Ergebnisse bis zum neuen Abschluss sichtbar. Für Kennzeichen ordnet der Viewer Einträge ohne Kameranamen der eingestellten Standardkamera zu.
- `detect.py` schreibt seine Meldungen zusätzlich nach `<ausgabeordner>/detect.log`; daran erkennt der Viewer, ob die Erkennung läuft.
- `plates_scan.py --camera` funktioniert mit mehreren Kameras: die Kamera steht in jeder Zeile und in `done.txt`. Alte `done.txt`-Einträge ohne Kamera gelten für alle Kameras.

**Nachts** überstrahlt die IR-Beleuchtung die reflektierenden Kennzeichen; Lesungen gelingen praktisch nur bei Tageslicht oder im Farbmodus.

---

# Ereignis-Viewer (`viewer.py`)

Kleine Web-App (Flask) zum Durchsehen der erkannten **Personen**, **Räder** und **Fahrzeuge** inkl. Kennzeichen-Lesungen. Läuft lokal; Bilder und Videos verlassen den Rechner nicht.

- Filter: Kamera, Personen/Räder/Fahrzeuge, Tag/Nacht, Zeitraum, „nur nah & bewegt" (blendet geparkte Autos, entfernten Verkehr und abgestellte Räder aus), Suche nach Kennzeichen oder Fahrzeugname
- Drilldown: Jahre → Monate → Tage → Stunden → Detail mit Video, Bildausschnitten, Kennzeichen; Start ist der aktuelle Tag. Jede Zeile hat einen Zeitstreifen (Monate/Tage/Stunden), ein Klick auf ein Fach springt direkt dorthin
- Personenzahl auf den Karten: `2` = zwei Spuren, gleichzeitig im Bild; `1–3` = höchstens eine gleichzeitig, aber drei Spuren (eine Person bekommt nach Verdeckung oft eine neue Spur)
- Nachklassifikation im Detail: Klasse korrigieren (Person, Fahrrad, Auto, LKW/Transporter, Bus, Motorrad, Tier, Fehlalarm), bestätigen, Fahrzeug aus der Watchlist zuordnen oder Kennzeichen von Hand eintragen (danach per Suche auffindbar). Tasten: `B` bestätigen, `F` Fehlalarm, `P` Person, `R` Fahrrad, `A` Auto, `L` LKW, `T` Tier. Für stehende Fehlalarme (z. B. Gartenstuhl als „Person“) gibt es eine Regel „alle stehenden Erkennungen dieser Klasse an dieser Stelle“. Filter „Prüfung“: Alle / Offen / Geprüft / Fehlalarme
- Unsichere Erkennungen (Prüfstufe mit YOLO11m nicht bestätigt, sehr schwache oder sehr kurze Spuren) sind ausgeblendet und unter „Fehlalarme“ mit Badge „unsicher“ zu sehen. Auch diese Treffer lassen sich im Zeitstreifen anklicken. Nachgeprüfte Spuren tragen „geprüft“
- Bei ungültigen Spur- oder Statusdaten meldet der Viewer Datei und Zeile in der Konsole. Die übrigen Spuren und Aufträge bleiben sichtbar.
- Bei mehreren Aufnahmen derselben Sekunde oder gleich weit entfernten Sub-Clips zeigt der Viewer die Main-Lesung getrennt. Sonst gilt weiterhin der nächste Sub-Clip innerhalb von zehn Sekunden.
- Lässt sich eine Korrektur nicht speichern, bleibt der Hinweis je Spur und Feld mit Link zum Ereignis stehen, bis dieses Feld gespeichert oder die Warnung ausgeblendet wird. In der Fahrzeugliste speichert die Tastatur erst mit `Enter` oder beim Verlassen
- Korrekturen liegen in `<det-dir>/labels.db` (SQLite). Sie gelten für die angezeigte Auswertung und gehen nur bei eindeutiger Zuordnung auf eine neue Spur über. Sonst bleibt die alte korrigierte Spur sichtbar. Hat sich die Auswertung vor dem Speichern geändert, die Ansicht neu laden und die Spur prüfen. Die Erkennungsdateien bleiben unverändert.
- Responsiv (Handy: Detail als Vollbild), Zustand im URL-Hash (Zurück-Taste, Lesezeichen), Aktualisierung alle 60 s
- Download-Fortschritt: Karte je laufendem `fetch_clips.py` (geladen/erkannt, MB/s, Restzeit, aktueller Clip, Erkennung aktiv?, fehlgeschlagene Clips und Tage) und je Tag in der Tagesübersicht; Tage ohne Ereignisse erscheinen ebenfalls (Zeitverlauf lückenlos)
  - Neue Statusdateien enthalten pro Tag die geladenen Dateinamen (`files`). Die Anzeige zählt nur ausgewählte, noch vorhandene Clips mit passender Größe als erkannt. Bei alten Statusdateien gilt die Tageszählung, bei alten Abschlüssen ohne Größe der Dateiname. Auch bei gleicher Startzeit werden die Bytes je Aufnahme gezählt.
  - Bleibt die Statusdatei unter Windows gesperrt, meldet der Downloader das beim Abschluss. Die Anzeige kann dann veraltet sein.
- Darstellung: System / Hell (Sonne) / Dunkel (Mond), wird im Browser gemerkt

## Installation & Start

```bash
venv\Scripts\activate
pip install -r requirements-viewer.txt
python viewer.py                      # http://127.0.0.1:8765/
python viewer.py --host 0.0.0.0       # im LAN erreichbar (z. B. Handy), Zugriff nur mit ausgegebenem Token-Link
```

| Option | Bedeutung |
|---|---|
| `--port` | Port (Standard 8765) |
| `--host` | Adresse (Standard 127.0.0.1; bei anderer Adresse ist ein Token nötig. Es wird einmal erzeugt, in der Windows-Anmeldeinformationsverwaltung gespeichert und bleibt über Neustarts gleich; der Link steht in der Startausgabe, z. B. `http://keller:8765/?token=…`, danach merkt sich der Browser es 30 Tage per Cookie) |
| `--new-token` | neues Token erzeugen (alte Links/Cookies werden ungültig, bei einem schon laufenden Viewer erst nach dessen Neustart); wirkt auch ohne `--host` |
| `--det-dir` | Ordner mit den Erkennungsdaten (Standard `<output_dir>/detections`) |
| `--plates-camera` | Kamera, zu der Zeilen ohne Kameraangabe in `plates/tracks.jsonl` gehören (Standard `garage2`) |

Ohne `--host` beantwortet der Viewer nur Aufrufe über `127.0.0.1`, `localhost` oder `[::1]`. Im LAN-Betrieb leitet der Link mit Token auf die Adresse ohne Token um; Links und Lesezeichen mit gültigem Token funktionieren weiter. Der Viewer nutzt HTTP: im selben Netz ist das Token mitlesbar.

## Watchlist

`watchlist.json` neben dem Skript (nicht im Git, Vorlage `watchlist.json.example`):

```json
{ "AB CD 123": "Beispielauto blau" }
```

Umlaute werden beim Vergleich wie A, O, U behandelt. Ist die Datei fehlerhaft, gilt die letzte gültige Fassung weiter und der Viewer zeigt einen Hinweis.

Treffer werden grün markiert: `exakt`, `teil` (Teil hinter dem Ortskürzel), `fuzzy` (1 Zeichen Abweichung) oder `neben` (Nebenlesung).

## Erwartete Daten

```
downloads/detections/
├── <kamera>/events.jsonl     # eine Zeile je Track: cls, video ("<datum>/<datei>.mp4"), t_first, t_last,
│                             # best_t, max_area, path, max_conf, ir, box, crop
├── <kamera>/crops/*.jpg
└── plates/tracks.jsonl       # Kennzeichen-Lesungen (Main-Stream): video, reads[{t,text,conf,png}], veh_jpg, color,
    │                         # box, traj, path (fehlen in älteren Zeilen: Bewegung „unbekannt“)
    plates/veh/*.jpg, plates/plates/*.png
```

In den `done`-Dateien stehen je Zeile, durch Tabulator getrennt (ältere Einträge haben weniger Felder):

| Datei | Felder |
|---|---|
| `<kamera>/done.txt` | Clip, Dateigröße |
| `<kamera>/done_v2.txt` | Clip, ausgewertete Klassen, Zeitpunkt, Dateigröße |
| `plates/done.txt` | Clip, Kamera, Dateigröße, Zeitpunkt |

Jede fertige Zeile endet mit einem Zeilenumbruch. Bei beschädigten Feldern oder einer abgebrochenen Zeile nennen die Programme Datei und Zeile. Der Viewer verwendet den letzten gültigen Stand. Die Auswertung kann den betroffenen Clip erneut bearbeiten. Cleanup lässt beschädigte Zeilen stehen und meldet sie.

Der Zeitpunkt steht als `at` auch in den Zeilen dieser Auswertung; Zeilen mit einem anderen sind durch eine neuere ersetzt. Fehlen in `done_v2.txt` die Klassen (ältere Einträge), gelten nur Klassen als ersetzt, zu denen es neue Zeilen gibt; alte Personen ohne neue Entsprechung erscheinen als „unsicher“.

Videos werden aus der Download-Ablage abgespielt, bevorzugt der Sub-Stream (`<name>_sub_<host>`, H.264). Main-Stream-Clips (H.265, 12 MP) kann der Browser meist nicht abspielen; dann wird ein Download-Link angezeigt.
