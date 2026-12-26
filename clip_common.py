"""
Gemeinsame Helfer der Skripte (nur Standardbibliothek): Kamera-Abfragen mit Wiederholung,
JSONL- und done-Dateien, Clips über ffmpeg dekodieren.
"""

import asyncio
import errno
import json
import locale
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from timelapse import FFMPEG, FFPROBE, FILENAME_RE

LIST_RETRIES = 3            # Versuche je Tagesabfrage
VOD_LIMIT = 150             # ab so vielen Ergebnissen kann die Antwort abgeschnitten sein (Grenze: ca. 200)
SPLIT_MIN = timedelta(minutes=5)        # kleinere Abschnitte werden nicht weiter geteilt
SPLIT_OVERLAP = timedelta(minutes=1)    # Hälften überlappen, damit kein Clip an der Grenze fehlt
SPLIT_MAX_QUERIES = 100     # Notbremse je Tag, falls die Kamera die Uhrzeit ignoriert
RECORDING_S = 120           # Clip-Ende jünger als das = wird evtl. noch aufgenommen
PART_AGE_S = 24 * 3600      # .part-Dateien ohne Änderung seit so langer Zeit sind Reste
# <clip>.part (fetch_clips.py) und <clip>.mp4.<zufall>.part (reolink-downloader.py)
PART_RE = re.compile(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(_\d+)?(\.mp4\.[a-z0-9_]{8})?\.part")
MIN_FRAMES = 0.9            # weniger als dieser Anteil der erwarteten Bilder = Clip unvollständig
LOCK_WAIT_S = 30            # so lange auf eine kurz gehaltene Sperre warten
RETRY_WAIT_S = 5            # Pause vor der 2. Wiederholung eines Downloads: doppelt so lang usw.


class ClipError(RuntimeError):
    """Clip lässt sich nicht (vollständig) dekodieren."""


class ClipIncomplete(OSError):
    """Die Kamera hat weniger Bytes geliefert, als sie für den Clip nennt."""


def read_config(path: Path) -> dict:
    """config.json lesen: UTF-8 mit oder ohne BOM, ältere Dateien auch in der Windows-Zeichensatztabelle."""
    try:
        data = path.read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode(locale.getpreferredencoding(False))
        return json.loads(text)
    except FileNotFoundError:
        sys.exit(f"Fehler: {path} nicht gefunden.")
    except ValueError as e:
        sys.exit(f"Fehler: {path} ist fehlerhaft: {e}")


# ---------------------------------------------------------------------------
# Kamera
# ---------------------------------------------------------------------------

def error_text(e: BaseException) -> str:
    """Fehler für Ausgabe und Statusdatei; Zugangsdaten in Adressen werden ausgeblendet."""
    text = re.sub(r"(?i)\b(token|password|user)=[^&\s'\"]*", r"\1=***", str(e))
    text = re.sub(r"""(?i)(["'](?:token|password|user(?:name)?)["']\s*:\s*)(["']).*?\2""", r"\1\2***\2", text)     # JSON
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


def disk_full(e: BaseException) -> bool:
    return isinstance(e, OSError) and e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))


def still_recording(end: datetime) -> bool:
    """Endet der Clip laut Kamera gerade erst (oder in der Zukunft)?"""
    ahead = (end.replace(tzinfo=None) - datetime.now()).total_seconds()     # nach Wanduhr
    if ahead <= 300:
        return ahead > -RECORDING_S
    # Deutlich in der Zukunft: in der doppelten Stunde beim Zurückstellen der Uhr ist der Clip längst fertig
    return end.timestamp() > datetime.now(timezone.utc).timestamp() - RECORDING_S


async def late_clips_last(todo: list[tuple], list_again, stop, tick=None):
    """(Aufnahme, Zieldatei) der Reihe nach. Clips, die gerade erst enden, kommen nach einer Wartezeit (höchstens gut
    RECORDING_S) zuletzt: der nächste Lauf fragt diesen Tag vielleicht nicht mehr ab. Ende und Größe können sich
    bis dahin geändert haben, deshalb liefert list_again(datum) die Liste des Tages neu."""
    late = []
    for v, fp in todo:
        if still_recording(v.end_time):
            late.append((v, fp))
        else:
            yield v, fp
    if not late or stop():
        return
    print(f"  {len(late)} Aufnahme(n) enden gerade erst, warte höchstens {RECORDING_S // 60} Minuten", flush=True)
    age = min((datetime.now() - v.end_time.replace(tzinfo=None)).total_seconds() for v, _fp in late)
    for _ in range(int(min(RECORDING_S - age, RECORDING_S)) + 5):
        if stop():
            return
        if tick:
            tick()          # Lebenszeichen
        await asyncio.sleep(1)
    days = {}
    for v, fp in late:
        day = v.start_time.date()
        if day not in days:
            try:
                days[day] = await list_again(day)
            except Exception as e:
                print(f"  FEHLER: {day} nicht erneut abgefragt: {error_text(e)}", flush=True)
                days[day] = []
        same = [x for x in days[day] if x[0].start_time == v.start_time]
        yield next((x for x in same if x[0].file_name == v.file_name), same[0] if same else (v, fp))


async def download_clip(host, v, fp: Path, tmp: Path, retries: int, stop, on_chunk=None, on_retry=None) -> None:
    """Clip v über die Zwischendatei tmp nach fp laden, bei Fehlern wiederholen. Der letzte Fehler kommt als Ausnahme.

    Endet die Übertragung ohne Fehler, aber zu früh, gibt es ClipIncomplete. Das längere Stück bleibt dann
    trotzdem unter fp liegen, falls die Größenangabe der Kamera nicht stimmt; weil es kleiner ist als
    angegeben, versucht es der nächste Lauf erneut."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            got = await _receive(host, v, tmp, on_chunk)
            if got and got >= (v.size or 0):
                os.replace(tmp, fp)
                return
            if attempt == retries or got == last or stop():     # zweimal gleich viel: Wiederholen hilft nicht
                if got > (fp.stat().st_size if fp.exists() else 0):
                    os.replace(tmp, fp)
                attempt = retries
            last = got
            raise ClipIncomplete(f"unvollständig, {got} von {v.size or '?'} Bytes erhalten")
        except Exception as e:      # 503 bei parallelem Zugriff, Verbindungsabbrüche
            if attempt >= retries or disk_full(e) or stop():
                raise
            if on_retry:
                on_retry(e)
        finally:
            tmp.unlink(missing_ok=True)
        await asyncio.sleep(RETRY_WAIT_S * attempt)


async def _receive(host, v, tmp: Path, on_chunk) -> int:
    """Einmal laden; gibt die Zahl der Bytes zurück. Die Verbindung wird auch bei Fehlern geschlossen:
    die Kamera erlaubt nur eine."""
    dl = await host.download_vod(filename=v.file_name)
    received = 0
    try:
        with open(tmp, "wb") as f:
            while chunk := await dl.stream.read(1 << 20):
                f.write(chunk)
                received += len(chunk)
                if on_chunk:
                    on_chunk(len(chunk), received)
    finally:
        dl.close()
    return received


def clip_files(vods: list, target: Path) -> list[tuple]:
    """Je Aufnahme (Aufnahme, Zieldatei): <target>/<datum>/<datum>_<uhrzeit>.mp4.

    Beginnen verschiedene Aufnahmen laut Name zur selben Sekunde (doppelte Stunde bei der
    Zeitumstellung), heißen die weiteren ..._2.mp4 usw. Schon geladene behalten ihren Namen."""
    groups: dict[str, list] = {}
    for v in vods:
        groups.setdefault(v.start_time.strftime("%Y-%m-%d_%H-%M-%S"), []).append(v)
    paths = {}
    for base, group in groups.items():
        folder, n, names = target / base[:10], 1, []
        while n <= len(group) or (folder / f"{base}_{n}.mp4").exists():
            names.append(folder / (f"{base}.mp4" if n == 1 else f"{base}_{n}.mp4"))
            n += 1
        sizes = {p: p.stat().st_size for p in names if p.exists()} if len(names) > 1 else {}
        rest = []
        for v in sorted(group, key=lambda v: v.file_name):
            same = next((p for p in names if sizes.get(p) == v.size), None)
            if same:
                paths[id(v)] = same
                names.remove(same)
            else:
                rest.append(v)
        for v, p in zip(rest, names):
            paths[id(v)] = p
    return [(v, paths[id(v)]) for v in vods]


def remove_old_parts(target: Path) -> int:
    """Reste abgebrochener Downloads löschen: nur eigene Namen in den Datumsordnern der Kamera und nur,
    wenn seit einem Tag nichts mehr geschrieben wurde. Laufende Downloads schreiben ständig."""
    n = 0
    for p in target.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]/*.part"):
        try:
            if PART_RE.fullmatch(p.name) and not p.is_symlink() and time.time() - p.stat().st_mtime > PART_AGE_S:
                p.unlink()
                n += 1
        except OSError:
            pass            # noch geöffnet oder schon weg
    if n:
        print(f"  {n} Rest(e) abgebrochener Downloads gelöscht (.part, älter als ein Tag)", flush=True)
    return n


def unique_vods(vods: list) -> list:
    """Dieselbe Aufnahme kann in mehreren Abfragen vorkommen (überlappende Abschnitte, Mitternacht)."""
    return list({(v.file_name, v.start_time): v for v in vods}.values())


async def list_vods(host, channel: int, start: datetime, end: datetime, stream: str | None = None,
                    retries: int = LIST_RETRIES) -> tuple[list, str | None]:
    """Aufnahmen eines Tages abfragen: (Aufnahmen, Hinweis, warum die Liste unvollständig sein kann).

    Volle Antworten werden halbiert und neu abgefragt. Scheitert schon die erste Abfrage, gibt es
    eine Ausnahme; scheitert ein Teilabschnitt, bleiben die übrigen Ergebnisse erhalten."""
    vods = await _query(host, channel, start, end, stream, retries)
    if len(vods) < VOD_LIMIT:
        return unique_vods(vods), None
    queries, problem = 1, None
    parts = [(start, end)]
    while parts:
        a, b = parts.pop()
        if b - a <= SPLIT_MIN or queries + 2 > SPLIT_MAX_QUERIES:
            problem = f"mehr als {VOD_LIMIT} Aufnahmen zwischen {a:%H:%M} und {b:%H:%M}, Liste evtl. unvollständig"
            if queries + 2 > SPLIT_MAX_QUERIES:
                break
            continue
        mid = a + (b - a) / 2
        mid = mid.replace(microsecond=0)
        for part in ((mid - SPLIT_OVERLAP, b), (a, mid + SPLIT_OVERLAP)):
            queries += 1
            try:
                found = await _query(host, channel, *part, stream, retries)
            except Exception as e:
                problem = f"Abschnitt {part[0]:%H:%M}-{part[1]:%H:%M} nicht abgefragt ({error_text(e)})"
                continue
            vods += found
            if len(found) >= VOD_LIMIT:
                parts.append(part)
    return sorted(unique_vods(vods), key=lambda v: v.start_time), problem


async def _query(host, channel: int, start: datetime, end: datetime, stream: str | None, retries: int) -> list:
    """Eine Abfrage, bei Fehlern wiederholt."""
    for attempt in range(1, retries + 1):
        try:
            _statuses, files = await host.request_vod_files(channel=channel, start=start, end=end, stream=stream)
            return list(files or [])
        except Exception:
            if attempt >= retries:
                raise
            await asyncio.sleep(2 * attempt)
    return []


# ---------------------------------------------------------------------------
# JSONL- und done-Dateien
# ---------------------------------------------------------------------------

def append_lines(path: Path, lines: list[str]) -> None:
    """Zeilen in einem Schritt anhängen; eine abgeschnittene letzte Zeile wird vorher abgeschlossen."""
    if not lines:
        return
    data = "".join(line + "\n" for line in lines).encode("utf-8")
    # Zwei Läufe dürfen gleichzeitig arbeiten (detect.py mit und ohne --redo-persons). Unter Windows ist Anhängen
    # nicht unteilbar, ohne Sperre überschreibt einer die Zeilen des anderen.
    lock = wait_for_lock(path.parent, "append")
    try:
        with open(path, "a+b") as fh:
            if fh.seek(0, 2):
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    data = b"\n" + data
            fh.write(data)
    finally:
        lock.close()


def jsonl_rows(path: Path):
    """Zeilen einer JSONL-Datei; None für unlesbare (z. B. nach Stromausfall abgeschnittene)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.strip():
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                yield row if isinstance(row, dict) else None


def read_jsonl(path: Path) -> list[dict]:
    """Wie jsonl_rows; unlesbare Zeilen mit Hinweis überspringen."""
    rows = list(jsonl_rows(path))
    if bad := rows.count(None):
        print(f"Hinweis: {bad} unlesbare Zeile(n) in {path} übersprungen", flush=True)
    return [r for r in rows if r is not None]


def read_done(path: Path) -> list[list[str]]:
    """done-Dateien: je Zeile die mit Tabulator getrennten Felder, zuerst der Clip. Weitere Felder können fehlen
    (ältere Einträge):
        <kamera>/done.txt      <datum>/<datei>, Dateigröße
        <kamera>/done_v2.txt   <datum>/<datei>, ausgewertete Klassen, Zeitpunkt ("at" der Zeilen in events.jsonl)
        plates/done.txt        <datei>, Kamera, Dateigröße, Zeitpunkt ("at" der Zeilen in tracks.jsonl)"""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return [[x.strip() for x in line.split("\t")] for line in lines if line.strip()]


def done_size(fields: list[str], i: int) -> int | None:
    """Dateigröße aus Feld i eines done-Eintrags; None, wenn sie fehlt."""
    return int(fields[i]) if len(fields) > i and fields[i].isdigit() else None


def lock_folder(folder: Path, name: str):
    """Sperrdatei im Ausgabeordner. Sie gilt, solange der Rückgabewert lebt; das System gibt sie auch
    nach einem Absturz frei. None, wenn schon ein anderer Lauf sie hält."""
    fh = open(folder / f".{name}.lock", "a+b")
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def wait_for_lock(folder: Path, name: str, seconds: float = LOCK_WAIT_S):
    """Wie lock_folder, wartet aber, bis die Sperre frei ist; danach TimeoutError."""
    end = time.monotonic() + seconds
    while (lock := lock_folder(folder, name)) is None:
        if time.monotonic() > end:
            raise TimeoutError(f"{folder / f'.{name}.lock'} ist seit {seconds:.0f} s gesperrt")
        time.sleep(0.02)
    return lock


# ---------------------------------------------------------------------------
# Clips und Bilder
# ---------------------------------------------------------------------------

def find_clips(inputs: list[Path], date_from: str | None, date_to: str | None) -> list[Path]:
    """Ordner (mit Datumsordnern darunter) oder einzelne Dateien. Aus Ordnern zählen nur Dateien nach
    dem Namensschema, also keine .part-Dateien und keine Explorer-Kopien ("... - Kopie.mp4")."""
    videos = []
    for p in inputs:
        videos += sorted(v for v in p.glob("*/*.mp4") if FILENAME_RE.fullmatch(v.name)) if p.is_dir() else [p]
    return [v for v in videos if v.suffix == ".mp4"
            and (not date_from or v.parent.name >= date_from) and (not date_to or v.parent.name <= date_to)]


def missing_inputs(inputs: list[Path]) -> str:
    """Meldung zu fehlenden Eingaben, sonst "". Ohne sie sähe eine nicht eingehängte Platte wie "nichts zu tun" aus."""
    missing = [str(p) for p in inputs if not p.exists()]
    return f"FEHLER nicht gefunden: {', '.join(missing)} (Datenträger nicht verbunden?)" if missing else ""


def save_image(path: Path, img) -> None:
    """Bild schreiben. cv2.imwrite scheitert unter Windows an Umlauten im Pfad und meldet das nur als False."""
    import cv2
    ok, data = cv2.imencode(path.suffix, img)
    if not ok:
        raise ValueError(f"Bild lässt sich nicht kodieren: {path.name}")
    path.write_bytes(data.tobytes())


def center_path(traj: list, seams: tuple | list = ()) -> float:
    """Bewegung = größte Entfernung der Boxmitte vom Startpunkt (normiert, |dx| + |dy|).

    seams: Stellen in traj, an denen Bruchstücke verbunden wurden; der Sprung dort zählt nicht."""
    pts = [((p[1] + p[3]) / 2, (p[2] + p[4]) / 2) for p in traj]
    ox, oy = pts[0]             # wandert an jeder Nahtstelle um den Sprung mit
    best = 0.0
    for i, (x, y) in enumerate(pts):
        if i in seams:
            ox, oy = ox + x - pts[i - 1][0], oy + y - pts[i - 1][1]
        best = max(best, abs(x - ox) + abs(y - oy))
    return best


# ---------------------------------------------------------------------------
# Clips dekodieren
# ---------------------------------------------------------------------------

def probe_video(video: Path) -> tuple[int, int, float | None]:
    """(Breite, Höhe, Dauer in s oder None) der Videospur."""
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,duration", "-of", "json", str(video)],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    try:
        s = json.loads(r.stdout)["streams"][0]
        W, H = s["width"], s["height"]
    except (ValueError, KeyError, IndexError):
        raise ClipError(f"nicht lesbar (ffprobe: {r.stderr.strip()[-200:] or r.returncode})") from None
    try:
        duration = float(s.get("duration"))
    except (TypeError, ValueError):
        duration = None
    return W, H, duration


def raw_frames(video: Path, fps: float, W: int, H: int, duration: float | None):
    """Bilder (bgr24) mit fps Bildern/s. ClipError, wenn ffmpeg scheitert oder Bilder fehlen."""
    proc = subprocess.Popen([FFMPEG, "-v", "error", "-i", str(video), "-vf", f"fps={fps}", "-f", "rawvideo",
                             "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
    n = 0
    try:
        while len(b := proc.stdout.read(W * H * 3)) == W * H * 3:
            n += 1
            yield b
        rc = proc.wait()
    finally:
        if proc.poll() is None:      # Auswertung abgebrochen
            proc.kill()
            proc.wait()
        proc.stdout.close()
    expected = (duration or 0) * fps
    if rc != 0 or n == 0 or n < expected * MIN_FRAMES - 2:
        raise ClipError(f"Clip defekt oder unvollständig: {n} von ca. {expected:.0f} Bildern, ffmpeg-Code {rc}")
