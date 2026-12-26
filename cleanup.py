#!/usr/bin/env python3
"""
Alte Aufnahmen und Erkennungsdaten löschen. Nur von Hand aufzurufen; kein anderes Skript löscht so etwas.

Ohne --delete ist es ein Probelauf, der nur anzeigt, was gelöscht würde. Eine voreingestellte Frist
gibt es nicht: --older-than und --what müssen angegeben werden. --what ist eine Komma-Liste aus
    videos   Clips (Main- und Sub-Stream) der Kameras aus config.json
    events   Stufe 1: Bildausschnitte, Zeilen in detections/<kamera>/events.jsonl und done-Einträge
    plates   Stufe 2: Fahrzeug- und Kennzeichenbilder, Zeilen in detections/plates/tracks.jsonl, done-Einträge
    labels   von Hand gemachte Korrekturen in detections/labels.db (nicht wiederherstellbar)

Berührt werden nur Dateien nach dem eigenen Namensschema im konfigurierten output_dir. Verknüpfungen
(Links, Junctions) unterhalb davon werden nicht verfolgt. done-Einträge bleiben, solange der Clip noch
da ist, sonst würde er neu ausgewertet.

    python cleanup.py --older-than 30 --what plates             # Probelauf
    python cleanup.py --older-than 90 --what videos,events --delete
"""

import argparse
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from clip_common import lock_folder
from timelapse import FILENAME_RE

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
PARTS = ("videos", "events", "plates", "labels")

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
CLIP = r"(\d{4}-\d{2}-\d{2})_\d{2}-\d{2}-\d{2}(?:_\d+)?"
CROP_RE = re.compile(rf"\d{{4}}-\d{{2}}-\d{{2}}_{CLIP}_[a-z]+\d+(?:_v\d+)?\.jpg")


def parse_parts(spec: str) -> list[str]:
    parts = [x.strip() for x in spec.split(",") if x.strip()]
    if not parts or set(parts) - set(PARTS):
        raise argparse.ArgumentTypeError(f"erlaubt: {', '.join(PARTS)}")
    return parts


def parse_days(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError("ganze Zahl ab 1 erwartet")
    return int(text)


def is_link(p: Path) -> bool:
    """Symbolischer Link oder Junction (die Path.is_symlink nicht erkennt)."""
    st = os.lstat(p)
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in (0xA0000003, 0xA000000C)


def real_dir(p: Path) -> bool:
    return p.is_dir() and not is_link(p)


def real_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if not is_link(p) and p.is_file()) if real_dir(folder) else []


class Cleanup:
    def __init__(self, root: Path, cameras: list[dict], cutoff: str, delete: bool):
        self.root, self.det, self.cutoff, self.delete = root, root / "detections", cutoff, delete
        self.names = [c["name"] for c in cameras]
        # Namen aus config.json dürfen nicht aus dem Ausgabeordner herausführen
        self.dirs = {}
        for c in cameras:
            for sub in ("", "_sub"):
                d = root / f"{c['name']}{sub}_{c['host']}"
                if d.parent == root and ".." not in d.parts and real_dir(d):
                    self.dirs[c["name"], sub] = d
                elif d.is_dir():
                    print(f"  übersprungen (Verknüpfung oder ungültiger Name): {d}")
        self.gone: set[Path] = set()
        self.errors = 0

    def old(self, day: str | None) -> bool:
        return bool(day) and day < self.cutoff

    def report(self, what: str, n: int, size: int | None = None) -> None:
        verb = "gelöscht" if self.delete else "zu löschen"
        print(f"  {what}: {n} {verb}" + (f" ({size / 1e6:.1f} MB)" if size is not None else ""))

    def remove(self, what: str, files: list[Path]) -> None:
        n = size = 0
        for p in files:
            try:
                s = p.stat().st_size
                if self.delete:
                    p.unlink()
            except OSError as e:
                self.errors += 1
                print(f"  FEHLER {p}: {e}")
                continue
            self.gone.add(p)
            n, size = n + 1, size + s
        self.report(what, n, size)

    def rewrite(self, path: Path, drop) -> None:
        """Zeilen, für die drop(Zeile) gilt, entfernen; alle anderen bleiben Byte für Byte erhalten."""
        if not path.is_file() or is_link(path):
            return
        lines = path.read_bytes().splitlines(keepends=True)
        keep = [x for x in lines if not drop(x.decode("utf-8", "replace"))]
        n = len(lines) - len(keep)
        if n and self.delete:
            tmp = path.with_name(path.name + ".tmp")
            try:
                tmp.write_bytes(b"".join(keep))
                for attempt in range(10):       # der Viewer kann die Datei gerade lesen (Windows)
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        if attempt == 9:
                            raise
                        time.sleep(0.3)
            except OSError as e:
                self.errors += 1
                tmp.unlink(missing_ok=True)
                print(f"  FEHLER {path}: {e}")
                return
        self.report(f"Zeilen in {path.relative_to(self.root)}", n)

    def old_row(self, line: str) -> bool:
        try:
            m = FILENAME_RE.fullmatch(json.loads(line)["video"].replace("\\", "/").split("/")[-1])
        except (ValueError, KeyError, TypeError, AttributeError):
            return False            # unlesbar: nicht anfassen
        return bool(m) and self.old(m.group(1))

    def clip_gone(self, sub: str, name: str, camera: str | None) -> bool:
        """Liegt der Clip (bei camera=None: bei keiner Kamera) nicht mehr auf der Platte?"""
        dirs = [d for (cam, s), d in self.dirs.items() if s == sub and camera in (None, cam)]
        paths = [d / name[:10] / name for d in dirs]
        return not any(p.exists() and (p not in self.gone) for p in paths)

    def done_line(self, sub: str, camera: str | None):
        def drop(line: str) -> bool:
            clip, _, extra = line.strip().partition("\t")
            name = clip.split("/")[-1]
            m = FILENAME_RE.fullmatch(name)
            cam = camera or extra.strip() or None
            return bool(m) and self.old(m.group(1)) and self.clip_gone(sub, name, cam)
        return drop

    def locked(self, folder: Path, *names: str) -> list | None:
        """Sperren der Erkennung holen, damit nichts gleichzeitig angehängt wird (nicht im Probelauf)."""
        if not self.delete:
            return []
        locks = [lock_folder(folder, n) for n in names]
        if None in locks:
            self.errors += 1
            print(f"  FEHLER: Für {folder} läuft gerade eine Auswertung, bitte zuerst beenden. Übersprungen.")
            return None
        return locks

    def videos(self) -> None:
        for (name, sub), d in self.dirs.items():
            files = []
            for day in sorted(d.iterdir()):
                if DATE_RE.fullmatch(day.name) and self.old(day.name) and real_dir(day):
                    files += [p for p in real_files(day)
                              if (m := FILENAME_RE.fullmatch(p.name)) and m.group(1) == day.name]
            self.remove(f"Clips {d.name}", files)

    def events(self) -> None:
        for name in self.names:
            d = self.det / name
            if name == "plates" or d.parent != self.det or not real_dir(self.det) or not real_dir(d):
                continue
            locks = self.locked(d, "detect", "redo")
            if locks is None:
                continue
            self.rewrite(d / "events.jsonl", self.old_row)
            self.remove(f"Bildausschnitte {name}", [p for p in real_files(d / "crops")
                                                    if (m := CROP_RE.fullmatch(p.name)) and self.old(m.group(1))])
            for f in ("done_v2.txt", "done.txt"):
                self.rewrite(d / f, self.done_line("_sub", name))
            for fh in locks:
                fh.close()

    def plates(self) -> None:
        d = self.det / "plates"
        if not real_dir(self.det) or not real_dir(d):
            return
        locks = self.locked(d, "plates")
        if locks is None:
            return
        prefix = "(?:(?:" + "|".join(map(re.escape, self.names)) + ")_)?"
        self.rewrite(d / "tracks.jsonl", self.old_row)
        for sub, tail in (("veh", r"_tr\d+\.jpg"), ("plates", r"_tr\d+_t[\d.]+\.png")):
            pattern = re.compile(prefix + CLIP + tail)
            self.remove(f"Bilder plates/{sub}", [p for p in real_files(d / sub)
                                                 if (m := pattern.fullmatch(p.name)) and self.old(m.group(1))])
        self.rewrite(d / "done.txt", self.done_line("", None))
        for fh in locks:
            fh.close()

    def labels(self) -> None:
        path = self.det / "labels.db"
        if not real_dir(self.det) or not path.is_file() or is_link(path):
            return
        con = sqlite3.connect(path.as_uri() + ("" if self.delete else "?mode=ro"), uri=True, timeout=10)
        try:
            con.execute("PRAGMA secure_delete=ON")      # Inhalt überschreiben, nicht nur freigeben
            keys = [k for k, video in con.execute("SELECT key, video FROM labels")
                    if (m := re.fullmatch(CLIP, video or "")) and self.old(m.group(1))]
            if self.delete:
                with con:
                    con.executemany("DELETE FROM labels WHERE key = ?", [(k,) for k in keys])
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.report("Korrekturen in detections/labels.db", len(keys))
        except sqlite3.Error as e:
            self.errors += 1
            print(f"  FEHLER {path}: {e}")
        finally:
            con.close()


def main() -> None:
    p = argparse.ArgumentParser(description="Alte Aufnahmen und Erkennungsdaten löschen (ohne --delete nur Probelauf)")
    p.add_argument("--older-than", type=parse_days, required=True, metavar="TAGE",
                   help="nur Aufnahmen, die älter als TAGE Tage sind (nach dem Datum im Dateinamen)")
    p.add_argument("--what", type=parse_parts, required=True, metavar="LISTE",
                   help=f"Komma-Liste aus {', '.join(PARTS)}")
    p.add_argument("--delete", action="store_true", help="wirklich löschen (sonst nur anzeigen)")
    args = p.parse_args()

    with open(CONFIG_FILE, encoding="utf-8") as f:
        config = json.load(f)
    root = Path(config.get("output_dir", "downloads"))
    root = (root if root.is_absolute() else SCRIPT_DIR / root).resolve()
    if not root.is_dir():
        sys.exit(f"Fehler: Ausgabeordner {root} nicht gefunden")
    try:
        cutoff = (date.today() - timedelta(days=args.older_than)).isoformat()
    except OverflowError:
        sys.exit("Fehler: --older-than ist zu groß")

    print(f"{'LÖSCHEN' if args.delete else 'Probelauf (es wird nichts gelöscht)'}: {root}, Aufnahmen vor dem {cutoff}")
    job = Cleanup(root, config.get("cameras", []), cutoff, args.delete)
    for part in PARTS:              # feste Reihenfolge: done-Einträge hängen davon ab, welche Clips noch da sind
        if part in args.what:
            getattr(job, part)()
    if not args.delete:
        print("Zum Löschen denselben Aufruf mit --delete wiederholen.")
    sys.exit(1 if job.errors else 0)


if __name__ == "__main__":
    main()
