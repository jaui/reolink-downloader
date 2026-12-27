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
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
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
    """Bibliotheksfehler können URLs, JSON oder Fragmente mit Zugangsdaten enthalten."""
    name = type(e).__name__
    text = f"{name} {e}".lower()
    if isinstance(e, ClipIncomplete):       # eindeutige Fehlerarten zuerst, ihr Text enthält Pfade und Bytezahlen
        cause = "unvollständig geladen"
    elif disk_full(e):
        cause = "Datenträger voll"
    elif isinstance(e, PermissionError):
        cause = "Zugriff verweigert"
    elif isinstance(e, TimeoutError) or "timeout" in text or "timed out" in text:
        cause = "Zeitüberschreitung"
    elif isinstance(e, ConnectionError) or "connection" in name.lower():
        cause = "Verbindung fehlgeschlagen"
    elif re.search(r"login|auth|credential|password|passwort|\b40[13]\b", text):
        cause = "Anmeldung abgelehnt"
    elif "connect" in text:
        cause = "Verbindung fehlgeschlagen"
    else:
        cause = "Anfrage fehlgeschlagen"
    cmd = re.search(r"[?&]cmd=(Download|Search|Playback)(?:&|$)", str(e))
    return f"{name}: {cause}" + (f" (cmd={cmd[1]})" if cmd else "")


def disk_full(e: BaseException) -> bool:
    return isinstance(e, OSError) and e.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))


def recording_age(end: datetime) -> float:
    """Bei bekanntem Versatz zählt die verstrichene Zeit, auch über die Zeitumstellung hinweg."""
    if end.utcoffset() is None:
        age = (datetime.now() - end).total_seconds()
        if age >= -300:
            return age
        # Deutlich in der Zukunft: eventuell die erste der zwei Herbststunden.
    return datetime.now(timezone.utc).timestamp() - end.timestamp()


def still_recording(end: datetime) -> bool:
    return recording_age(end) < RECORDING_S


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
    age = min(recording_age(v.end_time) for v, _fp in late)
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
                files, problem = await list_again(day)
                if problem:
                    raise OSError(problem)
                days[day] = files
            except Exception as e:
                print(f"  FEHLER: {day} nicht erneut abgefragt: {error_text(e)}", flush=True)
                days[day] = []
        same = [x for x in days[day] if x.start_time == v.start_time and x.file_name == v.file_name]
        if len(same) == 1:
            yield same[0], fp
        else:
            print(f"  FEHLER: {fp.name} bei Nachabfrage nicht eindeutig gefunden", flush=True)
            yield v, None


async def download_clip(host, v, fp: Path, tmp: Path, retries: int, stop, on_chunk=None, on_retry=None) -> None:
    """Clip v über die Zwischendatei tmp nach fp laden, bei Fehlern wiederholen. Der letzte Fehler kommt als Ausnahme.

    Endet die Übertragung ohne Fehler, aber zu früh, gibt es ClipIncomplete. Das längere Stück bleibt dann
    getrennt von fertigen MP4-Dateien erhalten. Auch bei geänderter Sollgröße bleibt es ein Teilstück."""
    part = fp.with_suffix(".incomplete")
    last = None
    for attempt in range(1, retries + 1):
        try:
            got = await _receive(host, v, tmp, on_chunk)
            if got and got >= (v.size or 0):
                os.replace(tmp, fp)
                part.unlink(missing_ok=True)
                return
            if attempt == retries or got == last or stop():     # zweimal gleich viel: Wiederholen hilft nicht
                if got > max((p.stat().st_size for p in (fp, part) if p.exists()), default=0):
                    os.replace(tmp, part)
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


def clip_files(vods: list, target: Path, source: str = "", *, uncertain=()) -> list[tuple]:
    """Je Aufnahme (Aufnahme, Zieldatei). Die Nummer je Sekunde vor dem ersten Download dauerhaft
    reservieren, auch wenn der Lauf abbricht oder eine spätere Tagesliste nur einen Teil enthält."""
    if not vods:
        return []
    target.mkdir(parents=True, exist_ok=True)
    db = target / ".recordings.db"
    try:
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("""CREATE TABLE IF NOT EXISTS recordings (
                base TEXT, source TEXT, remote TEXT, start TEXT, slot INTEGER,
                PRIMARY KEY (base, source, remote), UNIQUE (base, slot))""")
            return reserve_files(con, vods, target, source, uncertain)
    except sqlite3.Error as e:
        raise OSError(f"Aufnahmezuordnung {db}: {e}") from e


def existing_clips(folder: Path) -> dict:
    by_second = {}
    try:
        for p in folder.iterdir():
            if FILENAME_RE.fullmatch(p.name):
                by_second.setdefault(p.name[:19], []).append(p)
    except FileNotFoundError:
        pass
    return by_second


def reserve_files(con, vods: list, target: Path, source: str, uncertain) -> list[tuple]:
    groups: dict[str, list] = {}
    for v in vods:
        groups.setdefault(v.start_time.strftime("%Y-%m-%d_%H-%M-%S"), []).append(v)
    paths, days = {}, {}
    for base, group in groups.items():
        folder = target / base[:10]
        slots = {(src, remote): n for src, remote, n in con.execute(
            "SELECT source, remote, slot FROM recordings WHERE base = ?", (base,))}
        if folder not in days:
            days[folder] = existing_clips(folder)
        existing = days[folder].get(base, [])
        known = {clip_path(folder, base, n) for n in slots.values()}
        if group[0].start_time.date() in uncertain and set(existing) - known:
            print(f"  {base}: unvollständige Tagesliste, Zuordnung bleibt offen", flush=True)
            continue
        legacy = archive_slots(group, existing) if existing and not slots else {}
        for v in sorted(group, key=lambda v: v.file_name):
            key = source, v.file_name
            if key not in slots:
                n = legacy.get(v.file_name)
                if n is None:
                    n = 1
                    while n in slots.values() or clip_path(folder, base, n) in existing:
                        n += 1
                slots[key] = n
                con.execute("INSERT INTO recordings VALUES (?, ?, ?, ?, ?)",
                            (base, source, v.file_name, v.start_time.isoformat(), n))
            paths[id(v)] = clip_path(folder, base, slots[key])
    return [(v, paths[id(v)]) for v in vods if id(v) in paths]


def archive_slots(group: list, existing: list[Path]) -> dict:
    """Nur vollständige, eindeutige Gruppen übernehmen. Ein Teilstück könnte in der
    doppelten Stunde (letzter Sonntag im Oktober, MEZ/MESZ) zur anderen Aufnahme gehören."""
    if len(group) != len(existing):
        return {}
    by_size = {}
    for p in existing:
        slot = int(p.stem[20:] or 1)
        if clip_path(p.parent, p.stem[:19], slot) != p:
            return {}
        by_size[p.stat().st_size] = slot
    if len(group) == 1:
        size, slot = next(iter(by_size.items()))
        v = group[0]
        t = v.start_time
        repeated = t.month == 10 and t.day >= 25 and t.weekday() == 6 and t.hour == 2
        if not repeated or size >= max(1, v.size or 0):
            return {v.file_name: slot}
    elif len(by_size) == len(group) and 0 not in by_size and by_size.keys() == {v.size for v in group}:
        return {v.file_name: by_size[v.size] for v in group}
    return {}


def clip_path(folder: Path, base: str, n: int) -> Path:
    return folder / (f"{base}.mp4" if n == 1 else f"{base}_{n}.mp4")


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
                    # Ein abgebrochener neuer Eintrag darf nie wie ein gültiger alter aussehen.
                    data = (b"\t<abgebrochen>\n" if path.name in ("done.txt", "done_v2.txt") else b"\n") + data
            fh.write(data)
    finally:
        lock.close()


def jsonl_rows(path: Path, *, numbered=False):
    """Zeilen einer JSONL-Datei; None für unlesbare (z. B. nach Stromausfall abgeschnittene)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f, 1):
            if line.strip():
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                row = row if isinstance(row, dict) else None
                yield (i, row) if numbered else row


def read_jsonl(path: Path) -> list[dict]:
    """Wie jsonl_rows; unlesbare Zeilen mit Hinweis überspringen."""
    rows = list(jsonl_rows(path))
    if bad := rows.count(None):
        print(f"Hinweis: {bad} unlesbare Zeile(n) in {path} übersprungen", flush=True)
    return [r for r in rows if r is not None]


def done_fields(line: str, kind: str) -> list[str] | None:
    """Nur abgeschlossene Zeilen und vollständige Felder. Ältere Formate enden früher."""
    fields = line.rstrip("\r\n").split("\t")
    clip = fields[0].split("/")[-1]
    plates = kind == "plates"
    if (not line.endswith("\n") or "\ufffd" in line or "\0" in line or not FILENAME_RE.fullmatch(clip)
            or fields[0] != (clip if plates else f"{clip[:10]}/{clip}")):
        return None
    size, at = None, None
    if plates:
        if len(fields) > 4 or len(fields) > 1 and ("/" in fields[1] or "\\" in fields[1] or fields[1] == "<abgebrochen>"):
            return None
        size = fields[2] if len(fields) >= 3 else None
        at = fields[3] if len(fields) == 4 else None
    elif kind == "v2":
        if len(fields) > 4 or len(fields) > 1 and set(fields[1].split(",")) - {"person", "bike", "vehicle"}:
            return None
        at = fields[2] if len(fields) >= 3 else None
        size = fields[3] if len(fields) == 4 else None
    else:
        if len(fields) > 2:
            return None
        size = fields[1] if len(fields) == 2 else None
    if size is not None and (not re.fullmatch(r"[0-9]{1,20}", size) or not int(size)):
        return None
    try:
        datetime.strptime(clip[:19], "%Y-%m-%d_%H-%M-%S")
        if at is not None and (len(at) != 23 or datetime.fromisoformat(at).isoformat(timespec="milliseconds") != at):
            return None
    except ValueError:
        return None
    return fields


def read_done(path: Path, *, plates=False, broken=None, camera=None) -> list[list[str]]:
    """done-Dateien: je Zeile die mit Tabulator getrennten Felder, zuerst der Clip. Weitere Felder können fehlen
    (ältere Einträge):
        <kamera>/done.txt      <datum>/<datei>, Dateigröße
        <kamera>/done_v2.txt   <datum>/<datei>, ausgewertete Klassen, Zeitpunkt ("at" der Zeilen in events.jsonl), Dateigröße
        plates/done.txt        <datei>, Kamera, Dateigröße, Zeitpunkt ("at" der Zeilen in tracks.jsonl)"""
    if not path.exists():
        return []
    kind = "plates" if plates else "v2" if path.name == "done_v2.txt" else "sub"
    rows = []
    with path.open(encoding="utf-8", errors="replace", newline="") as fh:
        for i, line in enumerate(fh, 1):
            if not line.strip():
                continue
            fields = done_fields(line, kind)
            if fields:
                rows.append(fields)
            else:
                print(f"Hinweis: beschädigter Eintrag in {path}, Zeile {i} übersprungen", flush=True)
            if broken is not None:
                name, *more = line.rstrip("\r\n").split("\t")
                # Ohne lesbare Kamera auch den Lauf mit --camera wieder zulassen. Ein späterer
                # gültiger Eintrag für diese Kamera schließt genau diesen Versuch ab.
                if (plates and more and more[0] and more[0] != camera and "\ufffd" not in more[0]
                        and more[0] != "<abgebrochen>"):
                    continue
                if fields:
                    broken.discard(name)
                else:
                    broken.add(name)
    return rows


def sub_versions(folder: Path):
    """done_v2.txt: (Clip -> neu ausgewertete Arten; None = alter Eintrag ohne diese Angabe,
    (Clip, Art) -> Zeitpunkt der letzten Auswertung, soweit er dabeisteht, Clips mit Abschluss)."""
    out: dict[str, set | None] = {}
    latest: dict[tuple[str, str], str] = {}
    for rel, *more in read_done(folder / "done_v2.txt"):
        known = {g for g in (more or [""])[0].split(",") if g}
        out[rel] = (out.get(rel) or set()) | known or None
        for kind in known if len(more) > 1 else ():
            latest[rel, kind] = more[1]
    completed = out.keys() | {f[0] for f in read_done(folder / "done.txt")}
    return out, latest, completed


def superseded(tr: dict, kind: str, latest: dict, completed: set) -> bool:
    """Neue Zeilen (at mit Millisekunden) erst mit passendem Abschluss über ältere stellen."""
    rel, at = tr["video"], tr.get("at")
    stamp = latest.get((rel, kind))
    if stamp:
        return at != stamp
    return rel in completed and bool(at) and len(at) == 23


def done_size(fields: list[str], i: int) -> int | None:
    """Dateigröße aus Feld i eines done-Eintrags; None, wenn sie fehlt."""
    return int(fields[i]) if len(fields) > i and fields[i].isdigit() else None


def lock_folder(folder: Path, name: str):
    """Sperrdatei im Ausgabeordner. Sie gilt, solange der Rückgabewert lebt; das System gibt sie auch
    nach einem Absturz frei. None, wenn schon ein anderer Lauf sie hält."""
    return lock_file(folder / f".{name}.lock")


def lock_file(path: Path):
    fh = open(path, "a+b")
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


def viewer_settings(root: Path, det: Path, camera: str) -> dict:
    """Relative Ablagen bleiben auch nach einem Umzug oder über ein Netzlaufwerk vergleichbar."""
    root, det = root.resolve(), det.resolve()
    if det == (root / "detections").resolve():
        det = root / "detections"
    return {"det_dir": str(det.relative_to(root) if det.is_relative_to(root) else det), "plates_camera": camera}


def check_viewer(root: Path, det: Path, camera: str, register=False) -> bool:
    """Nur unter .labels.guard aufrufen. Nie still auf eine andere Korrekturdatei wechseln."""
    path = root / ".viewer.json"
    if not camera.strip():
        raise OSError("Für --plates-camera fehlt der Kameraname")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (Path(data["det_dir"]) != Path(viewer_settings(root, det, camera)["det_dir"])
                or data["plates_camera"].casefold() != camera.casefold()):
            raise OSError(f"{path} nennt --det-dir {data['det_dir']} und --plates-camera {data['plates_camera']}. "
                          "Abweichende Zuordnung, bitte prüfen.")
        return True
    except FileNotFoundError:
        if register:
            with path.open("x", encoding="utf-8") as fh:
                json.dump(viewer_settings(root, det, camera), fh)
                fh.flush()
                os.fsync(fh.fileno())
        return False
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise OSError(f"{path} beschädigt: {e}") from e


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
