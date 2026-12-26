"""
Gemeinsame Helfer der Skripte (nur Standardbibliothek): Kamera-Abfragen mit Wiederholung,
JSONL- und done-Dateien, Clips über ffmpeg dekodieren.
"""

import asyncio
import errno
import json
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


class ClipError(RuntimeError):
    """Clip lässt sich nicht (vollständig) dekodieren."""


# ---------------------------------------------------------------------------
# Kamera
# ---------------------------------------------------------------------------

def error_text(e: BaseException) -> str:
    """Fehler für Ausgabe und Statusdatei; Zugangsdaten in Adressen werden ausgeblendet."""
    text = re.sub(r"(?i)\b(token|password|user)=[^&\s'\"]*", r"\1=***", str(e))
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
    with open(path, "a+b") as fh:
        if fh.seek(0, 2):
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                data = b"\n" + data
        fh.write(data)


def read_jsonl(path: Path) -> list[dict]:
    """Zeilen einer JSONL-Datei; unlesbare (z. B. nach Stromausfall abgeschnittene) mit Hinweis überspringen."""
    rows, bad = [], 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if isinstance(row, dict):
                rows.append(row)
            else:
                bad += 1
    if bad:
        print(f"Hinweis: {bad} unlesbare Zeile(n) in {path} übersprungen", flush=True)
    return rows


def read_done(path: Path) -> set[str]:
    """done.txt: ein Clip je Zeile; Angaben hinter einem Tabulator gehören nicht zum Schlüssel."""
    if not path.exists():
        return set()
    return {line.split("\t")[0].strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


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


def save_image(path: Path, img) -> None:
    """Bild schreiben. cv2.imwrite scheitert unter Windows an Umlauten im Pfad und meldet das nur als False."""
    import cv2
    ok, data = cv2.imencode(path.suffix, img)
    if not ok:
        raise ValueError(f"Bild lässt sich nicht kodieren: {path.name}")
    path.write_bytes(data.tobytes())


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
