#!/usr/bin/env python3
"""
Alte Aufnahmen und Erkennungsdaten löschen. Nur von Hand aufzurufen; kein anderes Skript löscht so etwas.

Ohne --delete ist es ein Probelauf, der nur anzeigt, was gelöscht würde. Eine voreingestellte Frist
gibt es nicht: --older-than und --what müssen angegeben werden. --what ist eine Komma-Liste aus
    videos   Clips (Main- und Sub-Stream) der Kameras aus config.json
    events   Stufe 1: Bildausschnitte, Zeilen in detections/<kamera>/events.jsonl und done-Einträge
    plates   Stufe 2: Fahrzeug- und Kennzeichenbilder, Zeilen in detections/plates/tracks.jsonl, done-Einträge
    labels   von Hand gemachte Korrekturen in detections/labels.db (nicht wiederherstellbar)

Berührt werden nur Dateien nach dem eigenen Namensschema im konfigurierten output_dir, und nur von Kameras
aus config.json. Verknüpfungen (Links, Junctions) unterhalb davon werden nicht verfolgt. done-Einträge
bleiben, solange der Clip noch da ist oder sein Ordner nicht durchsucht werden konnte, sonst würde er neu
ausgewertet. Im Zweifel bleibt etwas liegen; das steht am Ende der Ausgabe, der Rückgabecode ist dann 1.

Von Hand bestätigte oder korrigierte Clips bleiben samt ihren Erkennungsdaten, außer wenn alles davon als
Fehlalarm markiert ist oder --what auch labels nennt.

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
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from clip_common import jsonl_rows, lock_folder, read_config, read_done
from timelapse import FILENAME_RE

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
PARTS = ("videos", "events", "plates", "labels")
MATCH_TOLERANCE_S = 10      # Main- und Sub-Dateinamen weichen ca. 2 s ab

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
CLIP = r"(\d{4}-\d{2}-\d{2})_\d{2}-\d{2}-\d{2}(?:_\d+)?"
CROP_RE = re.compile(rf"\d{{4}}-\d{{2}}-\d{{2}}_{CLIP}_[a-z]+\d+(?:_v\d+)?\.jpg")
# Bilder der Stufe 2, davor der Kameraname (fehlt bei älteren)
PLATE_RES = {"veh": re.compile(rf"(?:(.+)_)?{CLIP}_tr\d+\.jpg"),
             "plates": re.compile(rf"(?:(.+)_)?{CLIP}_tr\d+_t[\d.]+(?:_\d+)?\.png")}


def parse_parts(spec: str) -> list[str]:
    parts = [x.strip() for x in spec.split(",") if x.strip()]
    if not parts or set(parts) - set(PARTS):
        raise argparse.ArgumentTypeError(f"erlaubt: {', '.join(PARTS)}")
    return parts


def parse_days(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError("ganze Zahl ab 1 erwartet")
    return int(text)


def path_kind(p: Path) -> str:
    """"link" (symbolischer Link oder Junction, auch mit fehlendem Ziel), "dir", "file" oder "" (fehlt)."""
    try:
        st = os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in (0xA0000003, 0xA000000C):
        return "link"
    return "dir" if stat.S_ISDIR(st.st_mode) else "file"


def real_files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if path_kind(p) == "file") if path_kind(folder) == "dir" else []


def date_dirs(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if DATE_RE.fullmatch(p.name) and p.is_dir())


def clips_of(day: Path) -> list[Path]:
    """Clips nach dem Namensschema in einem Datumsordner."""
    return [p for p in real_files(day) if (m := FILENAME_RE.fullmatch(p.name)) and m.group(1) == day.name]


def row_clip(row: dict | None) -> Path | None:
    """Clip-Datei einer JSONL-Zeile; None, wenn die Zeile unlesbar ist oder nicht dem Schema folgt."""
    video = (row or {}).get("video")
    clip = Path(video.replace("\\", "/").split("/")[-1]) if isinstance(video, str) else None
    return clip if clip and FILENAME_RE.fullmatch(clip.name) else None


def start_of(name: str) -> datetime | None:
    """Beginn des Clips, zu dem ein Datei- oder Bildname gehört."""
    m = re.search(r"\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d", name)
    try:
        return datetime.strptime(m[0], "%Y-%m-%d_%H-%M-%S") if m else None
    except ValueError:
        return None


class Cleanup:
    def __init__(self, root: Path, cameras: list[dict], cutoff: str, delete: bool, allow_empty: bool = False):
        self.root, self.det, self.cutoff = root, root / "detections", cutoff
        self.delete, self.allow_empty = delete, allow_empty
        self.names = list(dict.fromkeys(c["name"] for c in cameras))
        self.dirs: list[tuple[str, str, Path]] = []         # (Kamera, "" oder "_sub", Ordner): durchsucht
        self.unsure: dict[tuple[str, str], str] = {}        # (Kamera, "" oder "_sub") -> warum nicht durchsucht
        self.absent: dict[tuple[str, str], str] = {}        # dasselbe für Ordner, die fehlen oder leer sind
        self.gone: set[Path] = set()
        self.confirmed: dict[tuple, tuple[str, str]] = {}   # (Kamera oder None, Beginn) -> von Hand bestätigter Clip
        self.spared: set[tuple[str, str]] = set()           # davon die, von denen sonst etwas gelöscht würde
        self.unknown: Counter = Counter()                   # alte Daten je Kamera, die nicht in config.json steht
        self.kept: list[str] = []
        self.errors = 0
        self.folders = sorted(root.iterdir())
        self.configured = {os.path.normcase(f"{c['name']}{sub}_{c['host']}") for c in cameras for sub in ("", "_sub")}
        for c in cameras:
            for sub in ("", "_sub"):
                self.add_folder(c["name"], sub, root / f"{c['name']}{sub}_{c['host']}")
        # Unter einer zweiten Adresse derselben Kamera gefunden: dann gab es unter der ersten nur noch nichts
        for name, sub, _d in self.dirs:
            self.absent.pop((name, sub), None)
        self.labels_known = True
        self.label_rows = self.read_label_rows()
        # Vor dem ersten Löschen bestimmen: neuester Tag je Kamera, bei Clips und insgesamt
        self.newest_clip: dict[str | None, str] = {}
        for name, _sub, d in self.dirs:
            day = next((day.name for day in reversed(date_dirs(d)) if clips_of(day)), "")
            self.newest_clip[name] = max(day, self.newest_clip.get(name, ""))
        self.newest = dict(self.newest_clip)
        for name, day in self.data_days():
            self.newest[name] = max(day, self.newest.get(name, ""))
        self.newest[None] = max(self.newest.values(), default="")       # Daten ohne Kameraangabe

    def add_folder(self, name: str, sub: str, d: Path) -> None:
        why, absent = "", False
        # Namen aus config.json dürfen nicht aus dem Ausgabeordner herausführen
        if d.parent != self.root or ".." in d.parts:
            why = "ungültiger Name"
        elif (kind := path_kind(d)) != "dir":
            absent = kind != "link"
            why = "fehlt" if absent else "Verknüpfung, wird nicht verfolgt"
        else:
            try:
                if not date_dirs(d):
                    why, absent = "ist leer", True
            except OSError as e:
                why = f"nicht lesbar ({e})"
        if not why:
            self.dirs.append((name, sub, d))
        elif absent:
            self.absent.setdefault((name, sub), f"Ordner {d.name}: {why}")
        else:
            self.unsure[name, sub] = f"Ordner {d.name}: {why}"

    def data_days(self):
        """(Kamera, Tag) aller Erkennungsdaten, die gelöscht werden könnten."""
        if path_kind(self.det) != "dir":
            return
        for name in self.names:
            d = self.det / name
            if name != "plates" and d.parent == self.det and path_kind(d) == "dir":
                yield from ((name, day) for day in self.event_days(d))
        for row in self.rows(self.det / "plates" / "tracks.jsonl"):
            if clip := row_clip(row):
                yield row.get("camera") or None, clip.name[:10]
        for sub, pattern in PLATE_RES.items():
            for p in real_files(self.det / "plates" / sub):
                if m := pattern.fullmatch(p.name):
                    yield m.group(1), m.group(2)
        for _key, camera, video, _cls in self.label_rows:
            yield camera, video[:10]

    def rows(self, path: Path) -> list[dict]:
        return [r for r in jsonl_rows(path) if r] if path_kind(path) == "file" else []

    def event_days(self, d: Path) -> list[str]:
        """Tage der Erkennungsdaten in detections/<kamera>."""
        days = [clip.name[:10] for r in self.rows(d / "events.jsonl") if (clip := row_clip(r))]
        return days + [m.group(1) for p in real_files(d / "crops") if (m := CROP_RE.fullmatch(p.name))]

    # --- Entscheidungen (für Probelauf und --delete gleich) ---

    def old(self, day: str) -> bool:
        return day < self.cutoff

    def keep(self, text: str) -> None:
        """Etwas bleibt im Zweifel liegen: am Ende nennen, Rückgabecode 1."""
        if text not in self.kept:
            self.errors += 1
            self.kept.append(text)

    def usable(self, p: Path, kind: str = "dir") -> bool:
        found = path_kind(p)
        if found == "link":
            self.keep(f"{p.relative_to(self.root)}: Verknüpfung, wird nicht verfolgt")
        return found == kind

    def blocked(self, camera: str | None, newest: dict, what: str) -> bool:
        """Bliebe von dieser Kamera nichts übrig? Dann ist der Stichtag verdächtig."""
        day = newest.get(camera, "")
        if self.allow_empty or not day or not self.old(day):
            return False
        self.keep(f"{what} {f'der Kamera {camera}' if camera else 'ohne Kameraangabe'}: alles ist älter als die Frist "
                  f"(neuester Tag {day}, Stichtag {self.cutoff}, heute laut PC {date.today()}), es bliebe nichts übrig. "
                  "Entweder geht die Uhr dieses PCs vor, oder die Kamera hat lange nichts aufgenommen bzw. es wurde "
                  "lange nichts geladen. Stimmt die Uhr, mit --allow-empty wiederholen.")
        return True

    def confirm(self) -> None:
        """Die bestätigten Clips merken. Main- und Sub-Dateinamen eines Ereignisses weichen etwas voneinander ab."""
        for _key, camera, video, cls in self.label_rows:
            if cls != "fp" and (start := start_of(video)):
                for s in range(-MATCH_TOLERANCE_S, MATCH_TOLERANCE_S + 1):
                    for c in (camera, None):
                        self.confirmed[c, start + timedelta(seconds=s)] = (video, camera)

    def spare(self, camera: str | None, name: str) -> bool:
        """Gehört die alte Datei oder Zeile zu einem von Hand bestätigten Clip? camera=None: Kamera unbekannt."""
        clip = self.confirmed.get((camera, start_of(name)))
        if clip:
            self.spared.add(clip)
        return bool(clip)

    def may_go(self, camera: str | None, day: str, what: str) -> bool:
        if not self.old(day):
            return False
        if camera and camera not in self.names:
            self.unknown[what, camera] += 1
            return False
        return not self.blocked(camera, self.newest, what)

    def expected(self, name: str, sub: str) -> bool:
        """Gibt es Spuren, dass diese Kamera in diesem Stream schon Clips hatte?"""
        if (self.root / "status" / f"{name}{sub or '_main'}.json").exists():
            return True
        if path_kind(self.det) != "dir":
            return False
        if sub:
            return (self.det / name / "done.txt").exists()
        return any(f[1:2] == [name] for f in read_done(self.det / "plates" / "done.txt"))

    def not_searched(self, name: str, sub: str, asked: bool = False) -> str | None:
        """Warum ein Ordner nicht durchsucht wurde, in dem Clips liegen könnten, sonst None. Ein fehlender Ordner
        zählt nur, wenn etwas auf Clips hindeutet (asked: ein done-Eintrag nennt ihn); viele Kameras haben nur einen."""
        why = self.unsure.get((name, sub))
        return why or (self.absent.get((name, sub)) if asked or self.expected(name, sub) else None)

    def clip_gone(self, sub: str, clip: str, camera: str | None, doubts: Counter) -> bool:
        """Liegt der Clip (bei camera=None: bei keiner Kamera) sicher nicht mehr auf der Platte?"""
        if camera and camera not in self.names:
            return False
        for name in [camera] if camera else self.names:
            if why := self.not_searched(name, sub, bool(camera)):
                doubts[why] += 1
                return False
            # auch Ordner mit einer früheren Adresse der Kamera
            prefix = os.path.normcase(f"{name}{sub}_")
            for d in self.folders:
                p = d / clip[:10] / clip
                if os.path.normcase(d.name).startswith(prefix) and p not in self.gone:
                    try:
                        os.stat(p)
                        return False
                    except (FileNotFoundError, NotADirectoryError):
                        pass
                    except OSError as e:
                        doubts[f"Ordner {d.name}: nicht lesbar ({e})"] += 1
                        return False
        if not any(s == sub for _name, s, _d in self.dirs):
            doubts["kein Kameraordner gefunden"] += 1
            return False
        return True

    # --- Ausführen ---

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
        if not self.usable(path, "file"):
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

    def rewrite_rows(self, path: Path, camera: str | None, what: str) -> None:
        """Alte Zeilen einer JSONL-Datei entfernen. camera: gilt für alle Zeilen, sonst steht sie in der Zeile."""
        def drop(line: str) -> bool:
            try:
                row = json.loads(line)
            except ValueError:
                return False            # unlesbar: nicht anfassen
            row = row if isinstance(row, dict) else None
            clip = row_clip(row)
            if clip is None:
                return False
            cam = camera or row.get("camera") or None
            return self.may_go(cam, clip.name[:10], what) and not self.spare(cam, clip.name)
        self.rewrite(path, drop)

    def rewrite_done(self, path: Path, sub: str, camera: str | None) -> None:
        """done-Einträge alter Clips entfernen, die es sicher nicht mehr gibt."""
        doubts: Counter = Counter()

        def drop(line: str) -> bool:
            clip, *extra = (x.strip() for x in line.split("\t"))
            name = clip.split("/")[-1]
            cam = camera or (extra[0] if extra else "") or None
            return bool(FILENAME_RE.fullmatch(name)) and self.old(name[:10]) and self.clip_gone(sub, name, cam, doubts)
        self.rewrite(path, drop)
        for why, n in doubts.items():
            self.keep(f"{n} Einträge in {path.relative_to(self.root)} (Clip gilt weiter als bearbeitet): {why}")

    def locked(self, folder: Path, *names: str) -> list | None:
        """Sperren der Erkennung holen, damit nichts gleichzeitig angehängt wird. Der Probelauf legt dafür
        keine Dateien an und gibt vorhandene Sperren gleich wieder frei."""
        if not self.delete:
            names = tuple(n for n in names if (folder / f".{n}.lock").exists())
        locks = [lock_folder(folder, n) for n in names]
        if None in locks or not self.delete:
            for fh in filter(None, locks):
                fh.close()
        if None in locks:
            self.keep(f"{folder.relative_to(self.root)}: Es läuft gerade eine Auswertung, bitte zuerst beenden")
            return None
        return locks if self.delete else []

    # --- Teile von --what ---

    def videos(self) -> None:
        for name, sub in {**self.unsure, **self.absent}:
            if why := self.not_searched(name, sub):
                self.keep(why)
        for name in self.names:
            if self.blocked(name, self.newest_clip, "Clips"):
                continue
            for d in (d for n, _sub, d in self.dirs if n == name):
                files, other = [], []
                for day in date_dirs(d):
                    if self.old(day.name) and self.usable(day):
                        clips = clips_of(day)
                        files += [p for p in clips if not self.spare(name, p.name)]
                        other += [p.name for p in day.iterdir() if p not in clips]
                self.remove(f"Clips {d.name}", files)
                if other:
                    print(f"    dort bleiben {len(other)} andere Datei(en) in alten Datumsordnern liegen, z. B. {other[0]}")
        known = {os.path.normcase(f"{name}{sub}_") for name in self.names for sub in ("", "_sub")}
        for d in self.folders:
            if d.name in ("detections", "status") or os.path.normcase(d.name) in self.configured:
                continue
            if path_kind(d) == "link":
                print(f"  Hinweis: {d.name} ist eine Verknüpfung und wurde nicht durchsucht")
            elif path_kind(d) == "dir":
                n = sum(len(clips_of(day)) for day in date_dirs(d) if self.old(day.name))
                if n:
                    moved = any(os.path.normcase(d.name).startswith(k) for k in known)
                    self.keep(f"Ordner {d.name}: {n} alte Clip(s), "
                              + ("andere Adresse als in config.json" if moved else "keine Kamera in config.json"))

    def events(self) -> None:
        if not self.usable(self.det):
            return
        for name in self.names:
            d = self.det / name
            if name == "plates" or d.parent != self.det or not self.usable(d):
                continue
            if self.blocked(name, self.newest, "Erkennungsdaten"):
                continue
            locks = self.locked(d, "detect", "redo")
            if locks is None:
                continue
            self.rewrite_rows(d / "events.jsonl", name, "Erkennungsdaten")
            if self.usable(d / "crops"):
                self.remove(f"Bildausschnitte {name}", [
                    p for p in real_files(d / "crops") if (m := CROP_RE.fullmatch(p.name))
                    and self.old(m.group(1)) and not self.spare(name, p.name)])
            for f in ("done_v2.txt", "done.txt"):
                self.rewrite_done(d / f, "_sub", name)
            for fh in locks:
                fh.close()
        known = {"plates", *map(os.path.normcase, self.names)}
        for d in sorted(self.det.iterdir()):
            if os.path.normcase(d.name) not in known and path_kind(d) == "dir":
                self.unknown["Erkennungsdaten", d.name] += sum(map(self.old, self.event_days(d)))

    def plates(self) -> None:
        d = self.det / "plates"
        if not self.usable(self.det) or not self.usable(d):
            return
        locks = self.locked(d, "plates")
        if locks is None:
            return
        self.rewrite_rows(d / "tracks.jsonl", None, "Kennzeichendaten")
        for sub, pattern in PLATE_RES.items():
            if self.usable(d / sub):
                self.remove(f"Bilder plates/{sub}", [
                    p for p in real_files(d / sub) if (m := pattern.fullmatch(p.name))
                    and self.may_go(m.group(1), m.group(2), "Kennzeichendaten") and not self.spare(m.group(1), p.name)])
        self.rewrite_done(d / "done.txt", "", None)
        for fh in locks:
            fh.close()

    def open_labels(self, mode: str) -> sqlite3.Connection:
        # as_uri() macht aus \\server\freigabe eine Adresse mit Rechnername, die SQLite ablehnt
        path = (self.det / "labels.db").as_posix()
        return sqlite3.connect(f"file://{'' if path.startswith('/') else '/'}{quote(path, safe='/:')}?mode={mode}",
                               uri=True, timeout=10)

    def read_label_rows(self) -> list[tuple[str, str, str, str | None]]:
        """(Schlüssel, Kamera, Clip, Klasse) der Korrekturen von Hand; gelesen wird auch über Verknüpfungen."""
        db = self.det / "labels.db"
        if not path_kind(db) and path_kind(self.det) != "link":
            return []
        con = None
        try:
            con = self.open_labels("ro")
            return [r for r in con.execute("SELECT key, camera, video, cls FROM labels") if re.fullmatch(CLIP, r[2] or "")]
        except sqlite3.Error as e:
            self.labels_known = False
            self.keep(f"alles: detections/labels.db nicht lesbar ({e}), die von Hand bestätigten Clips sind unbekannt")
            return []
        finally:
            if con:
                con.close()

    def labels(self) -> None:
        if not self.usable(self.det) or not self.usable(self.det / "labels.db", "file"):
            return
        keys = [(key,) for key, camera, video, _cls in self.label_rows if self.may_go(camera, video[:10], "Korrekturen")]
        con = None
        try:
            if self.delete and keys:
                con = self.open_labels("rw")
                con.execute("PRAGMA secure_delete=ON")      # Inhalt überschreiben, nicht nur freigeben
                with con:
                    con.executemany("DELETE FROM labels WHERE key = ?", keys)
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.report("Korrekturen in detections/labels.db", len(keys))
        except sqlite3.Error as e:
            self.errors += 1
            print(f"  FEHLER {self.det / 'labels.db'}: {e}")
        finally:
            if con:
                con.close()

    def run(self, parts: list[str]) -> int:
        if "labels" not in parts:
            self.confirm()
        for part in PARTS:          # feste Reihenfolge: done-Einträge hängen davon ab, welche Clips noch da sind
            if part in parts and self.labels_known:
                getattr(self, part)()
        if self.spared:
            print(f"  Von Hand bestätigt und deshalb behalten: {len(self.spared)} Clip(s), der älteste vom "
                  f"{min(self.spared)[0][:10]}")
        for (what, camera), n in self.unknown.items():
            if n:
                self.keep(f"{what} der Kamera {camera}: {n} alte Einträge/Bilder, Kamera steht nicht in config.json")
        if self.kept:
            print("NICHT gelöscht, bitte prüfen:")
            for text in self.kept:
                print(f"  - {text}")
            if "config.json" in " ".join(self.kept):
                print("  Daten früherer Kameras oder Adressen: die Kamera mit altem Namen und alter Adresse zusätzlich in\n"
                      "  config.json eintragen und den Aufruf wiederholen, oder die Dateien von Hand löschen.")
        return 1 if self.errors else 0


def main() -> None:
    p = argparse.ArgumentParser(description="Alte Aufnahmen und Erkennungsdaten löschen (ohne --delete nur Probelauf)")
    p.add_argument("--older-than", type=parse_days, required=True, metavar="TAGE",
                   help="nur Aufnahmen, die älter als TAGE Tage sind (nach dem Datum im Dateinamen)")
    p.add_argument("--what", type=parse_parts, required=True, metavar="LISTE",
                   help=f"Komma-Liste aus {', '.join(PARTS)}")
    p.add_argument("--delete", action="store_true", help="wirklich löschen (sonst nur anzeigen)")
    p.add_argument("--allow-empty", action="store_true",
                   help="auch löschen, wenn dadurch von einer Kamera nichts übrig bleibt (vorher die Uhr des PCs prüfen)")
    args = p.parse_args()

    config = read_config(CONFIG_FILE)
    root = Path(config.get("output_dir", "downloads"))
    root = (root if root.is_absolute() else SCRIPT_DIR / root).resolve()
    if not root.is_dir():
        sys.exit(f"Fehler: Ausgabeordner {root} nicht gefunden")
    try:
        cutoff = (date.today() - timedelta(days=args.older_than)).isoformat()
    except OverflowError:
        sys.exit("Fehler: --older-than ist zu groß")

    print(f"{'LÖSCHEN' if args.delete else 'Probelauf (es wird nichts gelöscht)'}: {root}, Aufnahmen vor dem {cutoff}")
    try:
        rc = Cleanup(root, config.get("cameras", []), cutoff, args.delete, args.allow_empty).run(args.what)
    except OSError as e:
        sys.exit(f"Fehler: abgebrochen, {e}")
    if not args.delete:
        print("Zum Löschen denselben Aufruf mit --delete wiederholen.")
    sys.exit(rc)


if __name__ == "__main__":
    main()
