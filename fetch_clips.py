#!/usr/bin/env python3
"""
Lädt Aufnahmen einer Kamera für einen Zeitraum in einem bestimmten Stream (main/sub),
älteste zuerst, fortsetzbar. Ergänzt reolink-downloader.py für die Erkennungs-Pipeline:

- Sub-Stream landet in einem eigenen Ordner: <output_dir>/<name>_sub_<host>/<datum>/...
- temporäre .part-Datei + Wiederholungen (die Kamera erlaubt nur einen Download gleichzeitig)
- Clips, die gerade noch aufgenommen werden, werden übersprungen
- Auswahl: nur bestimmte Clips (--only) oder nur Clips mit nahen, fahrenden Fahrzeugen
  aus der Stufe-1-Erkennung (--from-events), z. B. um dafür den Main-Stream nachzuladen
- Fortschritt (je Tag, aktueller Clip, Rate, Restzeit) in <output_dir>/status/<kamera>_<stream>.json,
  angezeigt von viewer.py

Läuft im Repo-venv (reolink-aio, keyring). Passwort wie beim Downloader im Credential Manager.
"""

import argparse
import asyncio
import json
import os
import shutil
import signal
import sys
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

import keyring
from reolink_aio.api import Host

from clip_common import (LIST_RETRIES, clip_files, disk_full, error_text, list_vods, read_jsonl, remove_old_parts,
                         still_recording)
from timelapse import parse_video_start

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
KEYRING_SERVICE = "reolink-downloader"
MATCH_TOLERANCE_S = 10      # Main- und Sub-Dateinamen weichen ca. 2 s ab
RETRIES = 5
STATUS_INTERVAL_S = 2       # Statusdatei höchstens so oft schreiben
RATE_WINDOW_S = 120         # Rate über die letzten 2 Minuten
FREE_RESERVE = 200 << 20    # so viel Platz soll auf dem Datenträger frei bleiben

_shutdown = False


class DiskFull(Exception):
    """Kein Platz mehr auf dem Datenträger."""


def load_config() -> dict:
    with open(CONFIG_FILE, encoding="utf-8") as f:
        return json.load(f)


def output_dir(config: dict) -> Path:
    out = Path(config.get("output_dir", "downloads"))
    return out if out.is_absolute() else SCRIPT_DIR / out


def find_camera(config: dict, name: str) -> dict:
    for cam in config.get("cameras", []):
        if cam["name"] == name:
            return {"use_https": config.get("use_https"), **cam}
    sys.exit(f"Fehler: Kamera '{name}' nicht in config.json")


def times_from_events(path: Path, min_area: float, min_path: float) -> list[datetime]:
    """Clip-Startzeiten mit nahen, fahrenden Fahrzeugen aus events.jsonl (Stufe 1)."""
    out = set()
    for tr in read_jsonl(path):
        if tr.get("cls") in ("car", "bus", "truck") and tr.get("max_area", 0) >= min_area \
                and tr.get("path", 0) >= min_path:
            out.add(parse_video_start(Path(tr.get("video", ""))))
    return sorted(out - {None})      # None: Datei nicht nach dem Namensschema, z. B. eine Kopie


class Status:
    """Fortschritt als JSON-Datei für viewer.py (atomar geschrieben)."""

    def __init__(self, path: Path, info: dict):
        self.path = path
        self.data = {**info, "state": "plan", "message": "", "pid": os.getpid(),
                     "started": datetime.now().isoformat(timespec="seconds"),
                     "days": {}, "current": None, "rate_bps": 0, "session_bytes": 0}
        self._last = 0.0
        self._warned = False
        self._samples: deque = deque()
        path.parent.mkdir(parents=True, exist_ok=True)

    def day(self, date: str) -> dict:
        return self.data["days"].setdefault(date, {"clips": 0, "bytes": 0, "done": 0, "done_bytes": 0,
                                                   "recording": 0, "failed": 0, "list_failed": 0})

    def summary(self) -> tuple[str, int]:
        """Was am Ende fehlt, als Text und als Zahl der Fehler (Clips in Aufnahme sind keiner)."""
        days = self.data["days"]
        failed, recording = (sum(d[k] for d in days.values()) for k in ("failed", "recording"))
        lists = [date for date, d in days.items() if d["list_failed"]]
        parts = []
        if failed:
            parts.append(f"{failed} Clip(s) nicht geladen")
        if lists:
            parts.append(f"Liste unvollständig für {len(lists)} Tag(e): {', '.join(lists[:5])}"
                         + (" …" if len(lists) > 5 else ""))
        if recording:
            parts.append(f"{recording} Clip(s) noch in Aufnahme, später erneut starten")
        return "; ".join(parts), failed + len(lists)

    def add_bytes(self, n: int) -> None:
        self.data["session_bytes"] += n
        now = time.time()
        self._samples.append((now, self.data["session_bytes"]))
        while self._samples and now - self._samples[0][0] > RATE_WINDOW_S:
            self._samples.popleft()
        if len(self._samples) > 1:
            (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
            self.data["rate_bps"] = round((b1 - b0) / max(t1 - t0, 1e-3))

    def save(self, force: bool = False) -> None:
        """Statusdatei schreiben. Sie ist nur Anzeige: Fehler dabei brechen den Download nicht ab."""
        now = time.time()
        if not force and now - self._last < STATUS_INTERVAL_S:
            return
        self._last = now
        self.data["updated"] = datetime.now().isoformat(timespec="seconds")
        text = json.dumps(self.data, ensure_ascii=False)
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            for _ in range(5):   # Leser kann die Datei kurz geöffnet haben (Windows)
                try:
                    os.replace(tmp, self.path)
                    return
                except PermissionError:
                    time.sleep(0.2)
        except OSError as e:
            if not self._warned:
                self._warned = True
                print(f"  Hinweis: Statusdatei nicht schreibbar ({error_text(e)})", flush=True)
            if force:
                self._save_in_place(text)

    def _save_in_place(self, text: str) -> None:
        """Platte voll: vorhandene Statusdatei an Ort und Stelle überschreiben, damit der Viewer
        nicht weiter "läuft" zeigt. Klappt auch das nicht, bleibt der alte Stand."""
        data = text.encode("utf-8")
        try:
            size = self.path.stat().st_size
            if len(data) > size:       # Tagesliste weglassen, sie braucht den meisten Platz
                data = json.dumps({**self.data, "days": {}}, ensure_ascii=False).encode("utf-8")
            if len(data) <= size:
                with open(self.path, "r+b") as f:
                    f.write(data.ljust(size))      # Leerzeichen am Ende stören JSON nicht
        except OSError:
            pass


def check_space(folder: Path, need: int) -> None:
    """DiskFull, wenn für need Bytes (plus Reserve) kein Platz ist."""
    free = shutil.disk_usage(folder).free
    if free < need + FREE_RESERVE:
        raise DiskFull(f"Datenträger voll: {free / 1e9:.1f} GB frei, nächster Clip braucht {need / 1e9:.2f} GB "
                       f"(Reserve {FREE_RESERVE / 1e9:.1f} GB)")


async def load_clip(host, v, fp: Path, status: Status) -> None:
    """Einen Clip laden. Die Verbindung wird auch bei Fehlern geschlossen: die Kamera erlaubt nur eine."""
    tmp = fp.with_suffix(".part")
    dl = await host.download_vod(filename=v.file_name)
    try:
        received = 0
        with open(tmp, "wb") as f:
            while chunk := await dl.stream.read(1 << 20):
                f.write(chunk)
                received += len(chunk)
                status.add_bytes(len(chunk))
                status.data["current"]["received"] = received
                status.save()
        tmp.replace(fp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        dl.close()


async def fetch(cam: dict, username: str, root: Path, stream: str, d0: datetime, d1: datetime,
                only: list[datetime] | None, selection: str) -> int:
    """Lädt die Clips; gibt die Zahl der Fehler (Clips und nicht abgefragte Tage) zurück."""
    password = keyring.get_password(KEYRING_SERVICE, username)
    if not password:
        sys.exit("Fehler: Kein Passwort gespeichert. Zuerst: python reolink-downloader.py --setup-password")
    sub = "_sub" if stream == "sub" else ""
    target = root / f"{cam['name']}{sub}_{cam['host']}"
    status = Status(root / "status" / f"{cam['name']}_{stream}.json",
                    {"camera": cam["name"], "stream": stream, "host": cam["host"], "selection": selection,
                     "from": f"{d0:%Y-%m-%d}", "to": f"{d1:%Y-%m-%d}"})
    status.save(force=True)
    remove_old_parts(target)
    host = Host(cam["host"], username, password, use_https=cam.get("use_https") is True, stream=stream)
    try:
        await host.login()
        await host.get_host_data()

        # 1. Alle Tage auflisten -> Gesamtumfang für die Fortschrittsanzeige
        todo, seen, missing_days = [], set(), []
        day = d0
        while day <= d1 and not _shutdown:
            ds = status.day(f"{day:%Y-%m-%d}")
            files, problem = [], None
            try:
                # Ist die Kamera schon am Vortag ausgefallen, nicht jeden weiteren Tag mehrfach versuchen
                files, problem = await list_vods(host, cam.get("channel", 0), day,
                                                 day.replace(hour=23, minute=59, second=59), stream,
                                                 1 if missing_days[-1:] == [day - timedelta(days=1)] else LIST_RETRIES)
            except Exception as e:
                problem = f"nicht abgefragt: {error_text(e)}"
                missing_days.append(day)
            if problem:
                ds["list_failed"] = 1
                print(f"  FEHLER {day:%Y-%m-%d}: {problem}", flush=True)
            for v, fp in clip_files(sorted(files, key=lambda v: v.start_time), target):
                st = v.start_time.replace(tzinfo=None)
                if only is not None and not any(abs((st - o).total_seconds()) <= MATCH_TOLERANCE_S for o in only):
                    continue
                if (v.file_name, st) in seen:       # Clip über Mitternacht steht in zwei Tageslisten
                    continue
                seen.add((v.file_name, st))

                ds["clips"] += 1
                ds["bytes"] += v.size
                if fp.exists() and fp.stat().st_size == v.size:
                    ds["done"] += 1
                    ds["done_bytes"] += v.size
                else:
                    todo.append((v, fp, ds))
            status.data["message"] = f"Liste {day:%Y-%m-%d}"
            status.save()
            day += timedelta(days=1)

        total = sum(d["clips"] for d in status.data["days"].values())
        print(f"{total} Clips im Zeitraum, {len(todo)} zu laden", flush=True)
        need, free = sum(v.size for v, *_ in todo), shutil.disk_usage(root).free
        if need + FREE_RESERVE > free:
            print(f"ACHTUNG: {need / 1e9:.1f} GB zu laden, aber nur {free / 1e9:.1f} GB frei. "
                  "Es wird geladen, bis der Platz knapp wird.", flush=True)
        status.data.update(state="läuft", message="")
        status.save(force=True)

        # 2. Laden, älteste zuerst
        n = 0
        for v, fp, ds in todo:
            base = fp.stem
            if _shutdown:
                break
            if still_recording(v.end_time):
                ds["recording"] += 1
                continue  # wird noch aufgenommen
            check_space(root, v.size)
            fp.parent.mkdir(parents=True, exist_ok=True)
            status.data["current"] = {"file": fp.name, "size": v.size, "received": 0}
            for attempt in range(RETRIES):
                try:
                    await load_clip(host, v, fp, status)
                    ds["done"] += 1
                    ds["done_bytes"] += v.size
                    n += 1
                    break
                except Exception as e:  # 503 bei parallelem Zugriff, Verbindungsabbrüche
                    if disk_full(e):
                        raise DiskFull(f"Datenträger voll beim Laden von {fp.name}") from e
                    print(f"  Wiederholung {base}: {error_text(e)}", flush=True)
                    status.data["message"] = f"Wiederholung {base}: {type(e).__name__}"
                    status.save(force=True)
                    if _shutdown:
                        break
                    await asyncio.sleep(5 * (attempt + 1))
            else:
                ds["failed"] += 1
                print(f"  FEHLER {base}: aufgegeben", flush=True)
            status.data["current"] = None
            status.data["message"] = ""
            status.save()
            if n and n % 50 == 0:
                print(f"{n} geladen, {status.data['session_bytes'] / 1e9:.1f} GB", flush=True)

        missing, problems = status.summary()
        status.data.update(state="abgebrochen" if _shutdown else "fertig", message=missing, current=None, rate_bps=0)
        print(f"{'Abgebrochen' if _shutdown else 'Fertig'}: {n} Clips geladen, "
              f"{status.data['session_bytes'] / 1e9:.1f} GB" + (f". ACHTUNG: {missing}" if missing else ""), flush=True)
        return problems
    except BaseException as e:
        status.data.update(state="fehler", message=str(e) if isinstance(e, DiskFull) else error_text(e),
                           current=None, rate_bps=0)
        raise
    finally:
        try:
            status.save(force=True)
        finally:
            try:
                await host.logout()
            except Exception:
                pass


def main():
    p = argparse.ArgumentParser(description="Aufnahmen einer Kamera für einen Zeitraum laden (main/sub)")
    p.add_argument("--camera", required=True, help="Kameraname aus config.json")
    p.add_argument("--stream", choices=["main", "sub"], default="sub", help="Stream (Standard: sub)")
    p.add_argument("--from", dest="date_from", required=True, help="Startdatum YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", help="Enddatum YYYY-MM-DD (Standard: = Startdatum)")
    sel = p.add_mutually_exclusive_group()
    sel.add_argument("--only", type=Path, help="Textdatei mit Clip-Namen YYYY-MM-DD_HH-MM-SS (±10 s)")
    sel.add_argument("--from-events", type=Path,
                     help="events.jsonl der Stufe-1-Erkennung: nur Clips mit nahen, fahrenden Fahrzeugen")
    p.add_argument("--min-area", type=float, default=0.02, help="mit --from-events: min. Box-Anteil (0.02)")
    p.add_argument("--min-path", type=float, default=0.05, help="mit --from-events: min. Bewegung (0.05)")
    args = p.parse_args()

    config = load_config()
    cam = find_camera(config, args.camera)
    d0 = datetime.strptime(args.date_from, "%Y-%m-%d")
    d1 = datetime.strptime(args.date_to or args.date_from, "%Y-%m-%d")
    only, selection = None, "alle"
    if args.only:
        only = [parse_video_start(Path(x + ".mp4")) for x in args.only.read_text().split()]
        if None in only:
            sys.exit(f"Fehler: {args.only} enthält etwas anderes als Clip-Namen (YYYY-MM-DD_HH-MM-SS)")
        selection = "Liste"
    elif args.from_events:
        only = times_from_events(args.from_events, args.min_area, args.min_path)
        selection = "Fahrzeug-Ereignisse"
        print(f"{len(only)} Clips mit nahen, fahrenden Fahrzeugen in {args.from_events}")

    def handle_sigint(_sig, _frame):
        global _shutdown
        if _shutdown:
            sys.exit(1)
        _shutdown = True
        print("\nAbbruch: aktueller Clip wird noch fertig geladen (nochmal Ctrl+C = sofort).", flush=True)

    signal.signal(signal.SIGINT, handle_sigint)
    try:
        problems = asyncio.run(fetch(cam, config["username"], output_dir(config), args.stream, d0, d1, only, selection))
    except DiskFull as e:
        sys.exit(f"Fehler: {e}")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
