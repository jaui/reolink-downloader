#!/usr/bin/env python3
"""
Ereignis-Viewer: kleine Flask-Web-App zum Filtern und Durchsehen der erkannten
Personen und Fahrzeuge (Ergebnis der Stufe-1-Erkennung) mit Kennzeichen-Lesungen.

Erwartete Daten unter --det-dir (Standard: <output_dir>/detections):
    <kamera>/events.jsonl      eine Zeile je Track (Personen/Fahrzeuge, Sub-Stream)
    <kamera>/crops/*.jpg       bester Bildausschnitt je Track
    plates/tracks.jsonl        Kennzeichen-Lesungen aus dem Main-Stream (optional)
    plates/veh/*.jpg, plates/plates/*.png
Videos kommen aus der Download-Ablage: <output_dir>/<name>_sub_<host>/<datum>/<datei>.mp4

Nachklassifikation: Korrekturen aus der Oberfläche (Klasse, Fehlalarm, Fahrzeug, Kennzeichen)
und Fehlalarm-Regeln für stehende Objekte landen in <det-dir>/labels.db (SQLite). Die
Erkennungsdateien bleiben unverändert; die Korrekturen werden beim Ausliefern darübergelegt.
"""

import argparse
import gzip
import json
import logging
import mimetypes
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from flask import Flask, abort, jsonify, redirect, render_template, request, send_from_directory

from clip_common import check_viewer, done_size, jsonl_rows, lock_file, read_config, read_done, sub_versions, superseded
from timelapse import FILENAME_RE, parse_video_start

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
WATCHLIST_FILE = SCRIPT_DIR / "watchlist.json"
KEYRING_SERVICE = "reolink-downloader"
KEYRING_TOKEN_USER = "viewer-token"

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Bilder der Erkennung: ein Dateiname ohne Pfad, Laufwerk, Datenstrom ("x.jpg:y") und Windows-Gerätenamen
IMAGE_RE = re.compile(r"""(?!(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])\s*\.)[^\\/:*?"<>|\x00-\x1f]+\.(?:jpe?g|png)""",
                      re.IGNORECASE)
MOVING_MIN_PATH = 0.05      # normierte Verschiebung des Box-Mittelpunkts
NEAR_MIN_AREA = 0.02        # Box-Anteil am Bild für "nahe" Fahrzeuge
MATCH_TOLERANCE_S = 10      # Main- und Sub-Dateinamen weichen ca. 2 s ab
RULE_IOU = 0.5              # Fehlalarm-Regel: Mindestüberlappung der Box mit der Regel-Box
SAME_IOU = 0.3              # Korrektur übertragen: alte und neue Box müssen sich so weit decken
MAIN_OVERLAP_S = 1.0        # Main- und Sub-Spur: so lange gemeinsam im Bild (kurze Spuren: 30 %)
MAIN_TIME_S, MAIN_IOU = 2.0, 0.3     # ... und an derselben Stelle: Boxen decken sich so weit, Zeit auf so viel genau
MAIN_MIN_SIZE = 0.2         # ohne Ortsangaben: Größenverhältnis mindestens
WEAK_CONF = 0.4             # Spur-Konfidenz darunter = unsicher (wenn nicht nachgeprüft)
WEAK_SHORT = (3, 0.6)       # weniger Bilder und Spur-Konfidenz darunter = unsicher

# Erkannte bzw. korrigierte Klasse -> Art (person/bike/vehicle/other/fp)
REVIEW_CLASSES = {
    "person": "person", "bicycle": "bike", "motorcycle": "bike",
    "car": "vehicle", "truck": "vehicle", "bus": "vehicle",
    "animal": "other", "fp": "fp",
}


def kind_of(cls: str) -> str:
    return REVIEW_CLASSES.get(cls, "other")


def is_near(kind: str, area: float) -> bool:
    """Nur Autos/LKW brauchen eine Mindestgröße; Personen und Zweiräder zählen immer als nah."""
    return kind != "vehicle" or area >= NEAR_MIN_AREA


# Windows kann in der Registry andere Typen führen (.js als text/plain); mit nosniff liefe das Skript dann nicht
for ext, mime in ((".js", "text/javascript"), (".css", "text/css"), (".jpg", "image/jpeg"), (".png", "image/png")):
    mimetypes.add_type(mime, ext)

app = Flask(__name__, root_path=str(SCRIPT_DIR))
CFG: dict = {}              # wird in main() gesetzt


# ---------------------------------------------------------------------------
# Konfiguration / Watchlist
# ---------------------------------------------------------------------------

def load_config() -> dict:
    return read_config(CONFIG_FILE)


def plate_text(text: str) -> str:
    """Kennzeichen zum Speichern und Anzeigen: Großbuchstaben (mit Umlauten) und Ziffern."""
    return re.sub(r"[^A-Z0-9ÄÖÜ]", "", unicodedata.normalize("NFC", text).upper())


def norm_plate(text: str) -> str:
    """Kennzeichen zum Vergleichen: Umlaute wie in den Lesungen als A, O, U."""
    return plate_text(text).translate(str.maketrans("ÄÖÜ", "AOU"))


_watchlist: dict = {"list": [], "error": None}      # letzte gültige Liste, aktueller Lesefehler


def load_watchlist() -> list[dict]:
    """watchlist.json: {"AB CD 123": "Fahrzeugname", ...}. Ist sie fehlerhaft, gilt die letzte gültige weiter."""
    try:
        _watchlist["list"] = read_watchlist()
        _watchlist["error"] = None
    except (OSError, ValueError) as e:
        error = f"watchlist.json ist fehlerhaft und wird nicht übernommen: {e}"
        if error != _watchlist["error"]:
            print(f"WARNUNG: {error}", file=sys.stderr, flush=True)
        _watchlist["error"] = error
    return _watchlist["list"]


def read_watchlist() -> list[dict]:
    if not WATCHLIST_FILE.exists():
        return []
    with open(WATCHLIST_FILE, encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValueError('erwartet wird {"Kennzeichen": "Name", ...}')
    out = []
    for plate, label in data.items():
        parts = plate.upper().split()
        tail = norm_plate("".join(parts[1:])) if len(parts) > 1 else ""
        out.append({"plate": plate, "norm": norm_plate(plate), "tail": tail, "label": label})
    return out


def levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def match_watchlist(text: str, watchlist: list[dict]) -> dict | None:
    """exakt > teil (Teil hinter dem Ortskürzel) > fuzzy (Levenshtein 1)."""
    for kind in ("exakt", "teil", "fuzzy"):
        for w in watchlist:
            if kind == "exakt" and text == w["norm"]:
                hit = True
            elif kind == "teil":
                hit = len(w["tail"]) >= 4 and w["tail"] in text
            elif kind == "fuzzy":
                hit = len(text) >= 6 and levenshtein(text, w["norm"]) <= 1
            else:
                hit = False
            if hit:
                return {"plate": w["plate"], "label": w["label"], "type": kind}
    return None


# ---------------------------------------------------------------------------
# Daten laden
# ---------------------------------------------------------------------------

def video_dir(camera: str, stream: str) -> Path | None:
    for cam in CFG["config"].get("cameras", []):
        if cam["name"] == camera:
            sub = "_sub" if stream == "sub" else ""
            return CFG["output_dir"] / f"{cam['name']}{sub}_{cam['host']}"
    return None


def video_url(camera: str, date: str, name: str, *, main_only=False) -> str | None:
    """Sub-Clip bevorzugt (H.264, läuft im Browser); sonst Main-Clip."""
    for stream in (("main",) if main_only else ("sub", "main")):
        d = video_dir(camera, stream)
        if d and (d / date / name).exists():
            return quote(f"/video/{camera}/{stream}/{date}/{name}")
    return None


def number(value, limit=1e15):
    return type(value) in (float, int) and 0 <= value <= limit


def valid_track(tr: dict) -> bool:
    """Nur die fehlerhafte Spur verwerfen, bevor sie in Zuordnung und Summen eingeht."""
    if not isinstance(tr.get("video"), str) or not isinstance(tr.get("cls"), str) or type(tr.get("track")) != int:
        return False
    video = Path(tr["video"])
    start = parse_video_start(video)
    if not start or type(tr.get("v", 1)) != int or tr["video"] not in (
            video.name, f"{start:%Y-%m-%d}/{video.name}"):
        return False
    if any(tr.get(k) is not None and not isinstance(tr[k], str) for k in ("at", "camera", "crop", "veh_jpg")):
        return False
    if tr.get("at"):
        datetime.fromisoformat(tr["at"])
    if tr.get("crop") and not IMAGE_RE.fullmatch(tr["crop"]):
        return False
    if any(not number(tr.get(k, 0), 1) for k in ("max_area", "conf_track", "max_conf")):
        return False
    if any(not number(tr.get(k, 0)) for k in ("n", "t_first", "t_last", "best_t")):
        return False
    first = tr.get("t_first", 0)
    if tr.get("t_last", first) < first or tr.get("path") is not None and not number(tr["path"]):
        return False
    start + timedelta(seconds=first)     # Datum muss auch nach dem Versatz darstellbar sein
    if tr.get("verify") is not None and not isinstance(tr["verify"], dict):
        return False
    box = tr.get("box")
    if box is not None and (not isinstance(box, list) or len(box) != 4 or not all(number(x, 1) for x in box)):
        return False
    for p in tr.get("traj") or []:
        if not isinstance(p, list) or len(p) < 5 or not all(number(x) for x in p):
            return False
    reads = tr.get("reads", [])
    return isinstance(reads, list) and all(isinstance(r, dict) and isinstance(r.get("text"), str)
                                          and number(r.get("conf", 0), 1) for r in reads)


def iter_jsonl(path: Path):
    if path.exists():
        for i, tr in jsonl_rows(path, numbered=True):
            try:
                if tr and valid_track(tr):
                    yield tr
                    continue
            except (TypeError, ValueError, OverflowError):
                pass
            print(f"Hinweis: ungültige Spur in {path}, Zeile {i} übersprungen", flush=True)


def plate_summary(reads: list[dict], watchlist: list[dict]) -> dict | None:
    """Mehrheitslesung gewichtet nach Konfidenz."""
    if not reads:
        return None
    score: dict[str, float] = defaultdict(float)
    count: dict[str, int] = defaultdict(int)
    best: dict[str, dict] = {}
    for r in reads:
        t = norm_plate(r.get("text", ""))
        if len(t) < 4:
            continue
        score[t] += r.get("conf", 0)
        count[t] += 1
        if t not in best or r.get("conf", 0) > best[t].get("conf", 0):
            best[t] = r
    if not score:
        return None
    ranked = sorted(score, key=score.get, reverse=True)
    text = ranked[0]
    match = match_watchlist(text, watchlist)
    if match is None:  # Nebenlesung mit Watchlist-Treffer?
        for alt in ranked[1:]:
            m = match_watchlist(alt, watchlist)
            if m and m["type"] != "fuzzy":
                match = dict(m, type="neben")
                break
    return {
        "text": text,
        "conf": round(best[text].get("conf", 0), 3),
        "n_reads": count[text],
        "n_total": sum(count.values()),
        "alternatives": [{"text": t, "n": count[t]} for t in ranked[1:4]],
        "match": match,
        "img": quote(f"/plates/plates/{best[text]['png']}") if best[text].get("png") else None,
    }


def plates_prefix(tr: dict) -> str:
    """Schlüsselanfang einer Kennzeichen-Spur; Zeilen ohne Kamera (vor dieser Angabe) behalten "plates"."""
    return f"plates@{tr['camera']}" if tr.get("camera") else "plates"


def track_key(prefix: str, tr: dict) -> str:
    """Stabiler Schlüssel je Track (für Korrekturen): <kamera|plates[@kamera]>/<clip>/<klasse>/<track-id>."""
    return f"{prefix}/{Path(tr.get('video', '')).stem}/{tr.get('cls', '?')}/{tr.get('track', 0)}"


def weak_reason(tr: dict) -> str | None:
    """Warum eine Spur unsicher ist (wird im Viewer ausgeblendet), sonst None."""
    v = tr.get("verify")
    if v:
        return None if v.get("ok") else f"Prüfung ({v.get('model')}) nicht bestätigt, Konf. {v.get('conf')}"
    cls = tr.get("cls")
    if cls in ("bicycle", "motorcycle"):
        return "Zweirad nicht nachgeprüft (alte Erkennung)"
    if "reads" in tr:          # Kennzeichen-Spur aus dem Main-Stream
        return None
    conf = tr.get("conf_track", tr.get("max_conf") or 0)
    if conf < WEAK_CONF:
        return f"schwache Erkennung, Konf. {conf}"
    if tr.get("n", 99) < WEAK_SHORT[0] and conf < WEAK_SHORT[1]:
        return f"nur {tr.get('n')} Bilder, Konf. {conf}"
    return None


def track_entry(camera: str, tr: dict, key: str) -> dict:
    cls = tr.get("cls", "?")
    kind = kind_of(cls)
    area = tr.get("max_area", 0)
    path = tr.get("path")       # None: unbekannt (ältere Zeilen aus dem Main-Stream)
    # Eine neue Auswertung kann denselben Bildnamen benutzen; der Zeitpunkt umgeht das alte Bild im Browser
    version = f"?{quote(str(tr['at']))}" if tr.get("at") else ""
    return {
        "key": key,
        "version": tr.get("at") or f"v{tr.get('v', 1)}",
        "kind": kind,
        "cls": cls,
        "orig_cls": cls,
        "t_first": tr.get("t_first", 0),
        "t_last": tr.get("t_last", tr.get("t_first", 0)),
        "best_t": tr.get("best_t", tr.get("t_first", 0)),
        "area": round(area, 4),
        "path": None if path is None else round(path, 3),
        "moving": None if path is None else path >= MOVING_MIN_PATH,
        "near": is_near(kind, area),
        "conf": tr.get("max_conf"),
        "night": bool(tr.get("ir")),
        "box": tr.get("box"),
        "crop": quote(f"/crops/{camera}/{tr['crop']}") + version if tr.get("crop")
        else quote(f"/plates/veh/{tr['veh_jpg']}") + version if tr.get("veh_jpg") else None,
        "plate": None,
        "weak": weak_reason(tr),
        "verify": tr.get("verify"),
        "merged": tr.get("merged"),
    }


def original_key(key: str) -> str:
    return re.sub(r"@v[0-9]+$", "", key)


def outdated(tr: dict, at: str | None) -> bool:
    """Stammt die Zeile aus einer anderen als der letzten Auswertung (Zeitpunkt at) ihres Clips?"""
    return bool(at) and tr.get("at") != at


def split_old(old: dict, new: dict, groups: set | None) -> tuple[dict, dict]:
    """Alte Zeilen eines neu ausgewerteten Clips: (weiter gültig, ersetzt).

    Ersetzt sind nur Arten, die die Neuauswertung erfasst hat. Steht das nicht in done_v2.txt
    (Einträge vor dieser Angabe), gilt eine Art als erfasst, wenn es dazu neue Zeilen gibt."""
    done = {kind_of(tr.get("cls", "?")) for tr in new.values()} if groups is None else groups
    keep = {k: tr for k, tr in old.items() if kind_of(tr.get("cls", "?")) not in done}
    return keep, {k: tr for k, tr in old.items() if k not in keep}


def time_overlap(a: dict, b: dict, offset: float = 0) -> float:
    """Gemeinsame Zeit zweier Spuren in s (negativ = Lücke dazwischen); a um offset verschoben."""
    a0, a1 = a.get("t_first", 0) + offset, a.get("t_last", a.get("t_first", 0)) + offset
    return min(a1, b.get("t_last", b.get("t_first", 0))) - max(a0, b.get("t_first", 0))


def same_place(old: dict, new: dict) -> bool:
    """Lag die alte Spur dort, wo die neue zur selben Zeit war? Ohne Boxen: ja."""
    box, best_t = old.get("box"), old.get("best_t")
    if not box or best_t is None:
        return True
    p = min(new.get("traj") or [], key=lambda p: abs(p[0] - best_t), default=None)
    if p and abs(p[0] - best_t) <= 1:
        return iou(box, p[1:5]) >= SAME_IOU
    if new.get("box") and max(old.get("path") or 0, new.get("path") or 0) < MOVING_MIN_PATH:
        return iou(box, new["box"]) >= SAME_IOU
    return True


def successor(old: dict, new: dict) -> str | None:
    """Schlüssel der neuen Spur, die dasselbe Objekt zeigt wie die alte."""
    cands = [key for key, tr in new.items() if tr.get("cls") == old.get("cls")
             and time_overlap(old, tr) > 0 and same_place(old, tr)]
    return cands[0] if len(cands) == 1 else None


def redone_at(cam_dir: Path, tr: dict) -> str | None:
    """Wann eine neu ausgewertete Spur entstand (ältere Zeilen: Änderungszeit des Bildausschnitts)."""
    if tr.get("at"):
        return tr["at"]
    if not tr.get("crop"):
        return None
    try:
        mtime = (cam_dir / "crops" / tr["crop"]).stat().st_mtime
    except OSError:
        return None
    return datetime.fromtimestamp(mtime).isoformat(timespec="seconds")


def same_way(main: dict, offset: float, sub: dict) -> bool | None:
    """Waren beide Spuren zu den gemeinsamen Zeiten meist an derselben Stelle? None: keine Ortsangaben (ältere Zeilen)."""
    hits = []
    for t, *box in main.get("traj") or []:
        near = [q for q in sub.get("traj") or [] if abs(q[0] - t - offset) <= MAIN_TIME_S]
        if near:
            hits.append(any(iou(box, q[1:5]) >= MAIN_IOU for q in near))
    return sum(hits) * 2 >= len(hits) if hits else None


def assign_main_tracks(ev: dict, mains: list[tuple[dict, float, dict]], sub_rows: dict[str, dict]) -> None:
    """Main-Stream-Spuren (Zeile, Zeitversatz, Eintrag) auf die Fahrzeuge eines Sub-Clips verteilen.
    sub_rows: Zeilen der Sub-Spuren je Schlüssel.

    Zugeordnet wird nur bei ausreichender zeitlicher Überlappung und passendem Ort (ohne Ortsangaben:
    ähnlicher Größe), am besten passende zuerst. Alle übrigen Main-Spuren bleiben eigene Einträge, damit
    weder Auto noch Kennzeichen verloren gehen."""
    vehicles = [t for t in ev["tracks"] if t["kind"] == "vehicle"]
    for _tr, offset, entry in mains:        # Zeiten auf den Sub-Clip beziehen
        for k in ("t_first", "t_last", "best_t"):
            entry[k] = round(entry[k] + offset, 1)
    pairs = []
    for i, (tr, offset, m) in enumerate(mains):
        for j, t in enumerate(vehicles):
            ov = time_overlap(m, t)
            shorter = min(m["t_last"] - m["t_first"], t["t_last"] - t["t_first"])
            if ov < 0 or ov < min(MAIN_OVERLAP_S, 0.3 * shorter):
                continue
            total = max(m["t_last"], t["t_last"]) - min(m["t_first"], t["t_first"])
            size = min(m["area"], t["area"]) / (max(m["area"], t["area"]) or 1)
            same = same_way(tr, offset, sub_rows.get(t["key"], {}))
            if same is False or (same is None and size < MAIN_MIN_SIZE):
                continue                    # z. B. ein vorbeifahrendes Auto vor einem geparkten
            pairs.append(((ov + 0.5) / (total + 0.5) * size, -i, -j))
    taken: dict[int, int] = {}
    for _score, i, j in sorted(pairs, reverse=True):
        i, j = -i, -j
        if i in taken:
            continue
        m, target = mains[i][2], vehicles[j]
        others = [mains[k][2] for k, v in taken.items() if v == j]
        if any(time_overlap(m, o) > 0.5 for o in others):
            continue                        # gleichzeitig im Bild = zwei Autos
        if any(m["plate"] and o["plate"] and levenshtein(m["plate"]["text"], o["plate"]["text"]) > 2 for o in others):
            continue                        # deutlich andere Lesung = anderes Auto
        taken[i] = j
        if m["plate"] and (target["plate"] is None or (m["plate"]["match"] and not target["plate"]["match"])):
            target["plate"] = m["plate"]
            target["plate_crop"] = m["crop"]
    for i, (_tr, _offset, m) in enumerate(mains):
        if i in taken:
            ev["hidden"].append((m, vehicles[taken[i]]["key"], True))
        else:
            ev["tracks"].append(m)


def finish_event(ev: dict, tracks: list[dict]) -> dict:
    """Ereignis mit den Angaben, die von seinen Spuren abhängen (Beginn, Dauer, Nacht)."""
    tracks = sorted(tracks, key=lambda t: t["t_first"])
    t0 = min(t["t_first"] for t in tracks)
    t1 = max(t["t_last"] for t in tracks)
    start = ev["clip_start"] + timedelta(seconds=t0)
    return {
        **{k: v for k, v in ev.items() if k != "hidden"},
        "date": start.strftime("%Y-%m-%d"),     # Clip kann vor Mitternacht begonnen haben
        "tracks": tracks,
        "clip_start": ev["clip_start"].isoformat(),
        "start": start.isoformat(),
        "time": start.strftime("%H:%M:%S"),
        "duration": round(t1 - t0, 1),
        "night": sum(t["night"] for t in tracks) * 2 >= len(tracks),
    }


def build_events() -> dict:
    """Ereignisse aus den Erkennungsdateien.

    ev["hidden"] sammelt Spuren, die nicht als eigener Eintrag erscheinen, als (Eintrag, Schlüssel der
    Spur, in der sie aufgehen, oder None, aus Main-Stream?). Sie werden gebraucht, damit Korrekturen an
    ihnen erhalten bleiben (resolve_labels)."""
    det_dir: Path = CFG["det_dir"]
    watchlist = load_watchlist()
    events: dict[str, dict] = {}
    versions = defaultdict(list)

    def remember(entry, tr, *, current=False, folder=None):
        """Historie je Spurnummer. Nur die Anzeige braucht laufende Nummern."""
        key = entry["key"]
        history = versions[key]
        if history:
            entry["key"] += f"@v{len(history)}"
        at = redone_at(folder, tr) if folder else tr.get("at")
        history.append((entry["key"], entry["version"], at, current))

    ambiguous = set()                     # Mehrfachaufnahme je Kamera und Sekunde
    sub_rows: dict[str, dict] = {}          # Zeilen der sichtbaren Sub-Spuren

    def mark_multiple(camera, rel):
        name = rel.rsplit("/", 1)[-1]
        if name[19:20] == "_":
            ambiguous.add((camera, name[:19]))

    def event(camera: str, start: datetime, name: str, source: str) -> dict:
        eid = f"{camera}/{Path(name).stem}"
        if source == "main" and eid in events and events[eid]["source"] == "sub":
            eid += "@main"
        if eid not in events:
            events[eid] = {
                "id": eid, "camera": camera, "clip_start": start, "source": source,
                "file": name,
                "video": video_url(camera, start.strftime("%Y-%m-%d"), name, main_only=source == "main"),
                "tracks": [], "hidden": [],
            }
        return events[eid]

    # Stufe 1: Sub-Stream-Erkennung je Kamera. Je Spur zählt die letzte Zeile (nach einem Abbruch
    # kann ein Clip zweimal in der Datei stehen). Clips in done_v2.txt wurden neu ausgewertet.
    for cam_dir in sorted(p for p in det_dir.iterdir() if p.is_dir() and p.name != "plates"):
        camera = cam_dir.name
        done_v2, latest, completed = sub_versions(cam_dir)
        for rel in completed:
            mark_multiple(camera, rel)
        # Clip -> (alte Spuren, Spuren im Format v2, davon durch eine weitere Auswertung ersetzte)
        clips: dict[str, tuple[dict, dict, dict]] = {}
        for tr in iter_jsonl(cam_dir / "events.jsonl"):
            rel, v2 = tr.get("video", ""), tr.get("v", 1) >= 2
            mark_multiple(camera, rel)
            i = 2 if v2 and superseded(tr, kind_of(tr["cls"]), latest, completed) else int(v2)
            key = track_key(camera, tr)
            clips.setdefault(rel, ({}, {}, {}))[i][(key, tr.get("at")) if i == 2 else key] = tr
        for rel, (old, new, replaced) in clips.items():
            start = parse_video_start(Path(rel))
            if start is None:
                continue
            gone: dict[str, dict] = {}
            if old and rel in done_v2:
                old, gone = split_old(old, new, done_v2[rel])
            elif old:
                new = {}        # Neuauswertung noch nicht abgeschlossen
            history = list(gone.items()) + [(key, tr) for (key, _at), tr in replaced.items()]
            ev = event(camera, start, Path(rel).name, "sub")
            sub_rows.update({**old, **new})
            reused = {k for k, _ in history}
            for key, tr in {**old, **new}.items():
                entry = track_entry(camera, tr, key)
                remember(entry, tr, current=True, folder=cam_dir if key in reused else None)
                if key in old and rel in done_v2 and done_v2[rel] is None and entry["kind"] == "person":
                    entry["weak"] = entry["weak"] or "alte Erkennung, bei der Neuauswertung nicht wiedergefunden"
                ev["tracks"].append(entry)
            for key, tr in history:
                entry = track_entry(camera, tr, key)
                remember(entry, tr)
                if key in new and new[key].get("crop") == tr.get("crop"):
                    entry["crop"] = None        # Datei zeigt inzwischen die neue Spur
                ev["hidden"].append((entry, successor(tr, new), False))

    # Kennzeichen (Main-Stream) zuordnen; ohne passenden Sub-Clip eigenes Ereignis
    by_cam_time = defaultdict(list)
    for ev in events.values():
        by_cam_time[ev["camera"]].append(ev)
    mains: dict[str, tuple[dict, list]] = {}

    def main_id(tr):
        return tr.get("camera") or CFG["plates_camera"], tr["video"]

    latest = {}
    for name, *more in read_done(det_dir / "plates" / "done.txt", plates=True):
        cam = (more and more[0]) or CFG["plates_camera"]
        mark_multiple(cam, name)
        if len(more) == 3:
            latest[cam, name] = more[2]
    current: dict[str, dict] = {}
    replaced: dict[tuple, dict] = {}
    for tr in iter_jsonl(det_dir / "plates" / "tracks.jsonl"):
        cam, name = main_id(tr)
        mark_multiple(cam, name)
        key = track_key(plates_prefix(tr), tr)
        if outdated(tr, latest.get((cam, name))):
            replaced[key, tr.get("at")] = tr
        else:
            current[key] = tr
    main_events: dict[tuple, dict] = {}         # (Kamera, Clip) -> Ereignis, in dem dessen Spuren stehen

    def main_entry(key: str, tr: dict) -> dict:
        entry = track_entry(tr.get("camera") or CFG["plates_camera"], tr, key)
        entry["color"] = tr.get("color")
        entry["plate"] = plate_summary(tr.get("reads", []), watchlist)
        return entry

    # Lokale Nummern (_2 usw.) haben in beiden Streams keine gemeinsame Bedeutung.
    def sub_event(camera: str, start: datetime) -> dict | None:
        """Nur einen eindeutig nächsten Sub-Clip innerhalb der Toleranz übernehmen."""
        if (camera, start.strftime("%Y-%m-%d_%H-%M-%S")) in ambiguous:
            return None
        best, distance = None, MATCH_TOLERANCE_S + 1
        for ev in by_cam_time[camera]:
            delta = abs((ev["clip_start"] - start).total_seconds())
            if delta < distance:
                best, distance = ev, delta
            elif delta == distance:
                best = None
        return best if best and (camera, best["file"][:19]) not in ambiguous else None

    for key, tr in current.items():
        start = parse_video_start(Path(tr.get("video", "")))
        if start is None:
            continue
        plates_cam = tr.get("camera") or CFG["plates_camera"]
        entry = main_entry(key, tr)
        remember(entry, tr, current=True)
        ev = sub_event(plates_cam, start)
        if ev:
            offset = (start - ev["clip_start"]).total_seconds()
            mains.setdefault(ev["id"], (ev, []))[1].append((tr, offset, entry))
        else:
            ev = event(plates_cam, start, Path(tr["video"]).name, "main")
            ev["tracks"].append(entry)
        main_events[main_id(tr)] = ev
    for ev, tracks in mains.values():
        assign_main_tracks(ev, tracks, sub_rows)
    # Von einer neuen Auswertung desselben Main-Clips ersetzt: nur noch wichtig, falls dort korrigiert wurde
    for (key, _at), tr in replaced.items():
        start, plates_cam = parse_video_start(Path(tr["video"])), tr.get("camera") or CFG["plates_camera"]
        if start is None:
            continue
        ev = main_events.get(main_id(tr)) or sub_event(plates_cam, start) \
            or event(plates_cam, start, Path(tr["video"]).name, "main")
        entry = main_entry(key, tr)
        remember(entry, tr)
        target = successor(tr, {k: t for k, t in current.items()
                                if main_id(t) == main_id(tr)})
        in_sub = {m["key"]: into for m, into, main in ev["hidden"] if main}
        ev["hidden"].append((entry, in_sub.get(target, target), target in in_sub))

    out = [finish_event(ev, ev["tracks"]) for ev in events.values() if ev["tracks"]]
    out.sort(key=lambda e: e["start"])
    return {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "cameras": sorted({e["camera"] for e in out}),
        "watchlist": [{"plate": w["plate"], "label": w["label"]} for w in watchlist],
        "rule_iou": RULE_IOU,
        "events": out,
        # nur intern (siehe PRIVATE):
        "hidden": {eid: ev for eid, ev in events.items() if ev["hidden"]},
        "versions": versions,
    }


# ---------------------------------------------------------------------------
# Nachklassifikation (SQLite)
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS labels (
    key      TEXT PRIMARY KEY,      -- track_key()
    camera   TEXT NOT NULL,
    video    TEXT NOT NULL,         -- Clip-Datei, zur Orientierung
    orig_cls TEXT,                  -- Klasse laut Erkennung
    cls      TEXT,                  -- korrigierte Klasse (REVIEW_CLASSES) oder NULL = bestätigt/unverändert
    vehicle  TEXT,                  -- zugeordnetes Watchlist-Kennzeichen
    plate    TEXT,                  -- korrigiertes Kennzeichen (plate_text)
    note     TEXT,
    updated  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS label_versions (
    key TEXT PRIMARY KEY, version TEXT NOT NULL, updated TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS label_deleted AFTER DELETE ON labels BEGIN
    DELETE FROM label_versions WHERE key = OLD.key;
END;
CREATE TRIGGER IF NOT EXISTS label_moved AFTER UPDATE OF key ON labels BEGIN
    UPDATE label_versions SET key = NEW.key WHERE key = OLD.key;
END;
CREATE TABLE IF NOT EXISTS rules (  -- Fehlalarm-Regel für stehende Objekte an einer Stelle
    id       INTEGER PRIMARY KEY,
    camera   TEXT NOT NULL,
    cls      TEXT NOT NULL,         -- erkannte Klasse, für die die Regel gilt
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,
    source   TEXT,                  -- Track, aus dem die Regel entstand
    created  TEXT NOT NULL
);
"""

_labels_version = 0                 # wird bei jedem Schreiben erhöht -> Cache neu


def db() -> sqlite3.Connection:
    con = sqlite3.connect(CFG["db_path"], timeout=10)
    con.row_factory = sqlite3.Row
    return con


def register_viewer() -> None:
    check_viewer(CFG["output_dir"], CFG["det_dir"], CFG["plates_camera"], register=True)


def init_db() -> None:
    root = CFG["output_dir"]
    root.mkdir(parents=True, exist_ok=True)
    guard = lock_file(root / ".labels.guard")
    if guard is None:
        raise OSError("Ablage gesperrt, bitte nach dem Aufräumen erneut starten.")
    with guard:
        register_viewer()
        with db() as con:
            # Auch über Netzlaufwerke nutzbar, ohne gemeinsam genutzten WAL-Speicher.
            con.execute("PRAGMA journal_mode=DELETE")
            con.executescript(SCHEMA)


def read_labels(con: sqlite3.Connection) -> dict:
    return {r["key"]: dict(r) for r in con.execute("""
        SELECT l.*, v.version FROM labels l LEFT JOIN label_versions v
        ON l.key = v.key AND l.updated = v.updated""")}


def read_rules(con: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM rules ORDER BY id")]


def load_labels() -> tuple[dict, list]:
    with db() as con:
        labels = read_labels(con)
        rules = read_rules(con)
    return labels, rules


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def rule_hit(camera: str, t: dict, rules: list) -> dict | None:
    if t["moving"] is not False or not t.get("box"):
        return None
    for r in rules:
        if r["camera"] == camera and r["cls"] == t["orig_cls"] \
                and iou(t["box"], (r["x0"], r["y0"], r["x1"], r["y1"])) >= RULE_IOU:
            return r
    return None


def labeled_track(camera: str, t: dict, labels: dict, rules: list, watchlist: list) -> dict | None:
    """Korrektur bzw. Regel auf einen Track anwenden; None = unverändert."""
    lab = labels.get(t["key"])
    rule = None if lab and lab["cls"] else rule_hit(camera, t, rules)
    if not lab and not rule:
        return None
    t = dict(t)
    if lab and lab["cls"]:
        t["weak"] = None        # von Hand eingeordnet -> nicht mehr unsicher
    if rule:
        t.update(cls="fp", kind="fp")
        t["review"] = {"by": "rule", "rule": rule["id"]}
    if lab:
        if lab["cls"]:
            t["cls"] = lab["cls"]
            t["kind"] = kind_of(lab["cls"])
            t["near"] = is_near(t["kind"], t["area"])
        t["review"] = {"by": "manual", "cls": lab["cls"], "vehicle": lab["vehicle"],
                       "plate": lab["plate"], "note": lab["note"], "updated": lab["updated"],
                       **({"rule": rule["id"]} if rule else {})}
        base = t["plate"] or {"text": "", "conf": None, "n_reads": 0, "n_total": 0,
                              "alternatives": [], "match": None, "img": None}
        plate = None
        if lab["plate"]:
            plate = dict(base, text=lab["plate"], match=match_watchlist(norm_plate(lab["plate"]), watchlist), manual=True)
        if lab["vehicle"]:
            w = next((w for w in watchlist if w["plate"] == lab["vehicle"]), None)
            if w:
                plate = dict(plate or base, match={"plate": w["plate"], "label": w["label"], "type": "manuell"},
                             manual=True)
                plate["text"] = plate["text"] or w["norm"]
        if plate:
            t["plate"] = plate
    return t


PRIVATE = ("hidden", "versions")      # Teile von build_events(), die nicht ausgeliefert werden
LABEL_FIELDS = ("cls", "vehicle", "plate", "note")


def resolve_labels(base: dict, labels: dict) -> tuple[dict, dict, set]:
    """Korrekturen an ersetzten bzw. zusammengeführten Spuren auf die sichtbare Spur übertragen.

    Rückgabe: wirksame Korrektur je Schlüssel, Datenbankschlüssel, aus denen sie stammt, und die
    ersetzten Spuren, die mit ihrer Korrektur selbst sichtbar bleiben müssen (nichts geht verloren)."""
    stored, labels, sources = labels, {}, {}
    for key, lab in stored.items():
        root = original_key(key)
        history = base["versions"].get(root, [])
        display = key
        if lab.get("version"):
            display = next((k for k, version, _, _ in history if version == lab["version"]), None)
            if display is None:
                continue       # diese Auswertung liegt nicht mehr vor
        elif len(history) > 1:
            # Alte Datenbanken: @v1 war die ersetzte Spur. Nur bei fehlender Versionsangabe
            # den Zeitpunkt schätzen, mit der Auflösung der damaligen Uhr.
            ordered = sorted(history, key=lambda row: row[3])
            if key == root:
                if root + "@v1" in stored:
                    ordered = ordered[1:]
                display = ordered[0][0]
                for k, _version, at, _current in ordered:
                    if not at or at[:len(lab["updated"])] <= lab["updated"]:
                        display = k
            elif key == root + "@v1":
                display = ordered[0][0]
        labels[display], sources[display] = lab, [key]
    active, shown = dict(labels), set()
    for ev in base["hidden"].values():
        for entry, target, main in ev["hidden"]:
            lab = labels.get(entry["key"])
            if lab is None or (target in labels and not main):
                continue        # an der neuen Spur wurde später selbst von Hand entschieden
            # Main-Spuren sind nur über die Zeit zugeordnet: "Fehlalarm" o. Ä. nicht auf das Sub-Auto übertragen
            if target is None or (main and lab["cls"] and kind_of(lab["cls"]) != "vehicle"):
                shown.add(entry["key"])
                continue
            have = active.get(target)
            if have is None:
                active[target], sources[target] = dict(lab), list(sources[entry["key"]])
            elif any(have[f] and lab[f] and have[f] != lab[f] for f in ("cls", "vehicle", "plate")):
                shown.add(entry["key"])
            else:
                active[target] = {**have, **{f: have[f] or lab[f] for f in LABEL_FIELDS}}
                sources[target] = sources[target] + sources[entry["key"]]
    return active, sources, shown


def apply_labels(base: dict, labels: dict, rules: list) -> dict:
    watchlist = load_watchlist()
    labels, _sources, shown = resolve_labels(base, labels)
    events, extra = [], {}
    for eid, ev in base["hidden"].items():
        if any(h[0]["key"] in shown for h in ev["hidden"]):
            extra[eid] = finish_event(ev, ev["tracks"] + [h[0] for h in ev["hidden"] if h[0]["key"] in shown])
    known = {ev["id"] for ev in base["events"]}
    for ev in base["events"] + [ev for eid, ev in extra.items() if eid not in known]:
        ev = extra.get(ev["id"], ev)
        new = [labeled_track(ev["camera"], t, labels, rules, watchlist) for t in ev["tracks"]]
        if any(new):
            ev = dict(ev, tracks=[n or t for n, t in zip(new, ev["tracks"])])
        events.append(ev)
    if extra:
        events.sort(key=lambda e: e["start"])
    out = {k: v for k, v in base.items() if k not in PRIVATE}
    warnings = [_watchlist["error"]] if _watchlist["error"] else []
    return dict(out, events=events, warnings=warnings, rules=[{**r, "box": [r["x0"], r["y0"], r["x1"], r["y1"]]} for r in rules])


_cache = {"key": None, "base": None, "lv": None, "data": None, "index": {}}
_cache_lock = threading.Lock()
_save_lock = threading.Lock()


def cache_key() -> tuple:
    det_dir: Path = CFG["det_dir"]
    files = [WATCHLIST_FILE, det_dir / "plates" / "tracks.jsonl"]
    files += [p / name for p in det_dir.iterdir() if p.is_dir() for name in ("events.jsonl", "done_v2.txt", "done.txt")]
    def stamp(path):
        try:
            st = path.stat()
            return str(path), st.st_mtime_ns, st.st_size
        except FileNotFoundError:
            return str(path), 0, 0

    # Anhängen kann unter Windows denselben Zeitstempel behalten.
    return tuple(map(stamp, files)) + (int(datetime.now().timestamp() // 60),)


def get_events() -> dict:
    """Erkennungsdaten (Cache nach mtime) + darübergelegte Korrekturen (Cache nach Version)."""
    with _cache_lock:
        key = cache_key()
        if key != _cache["key"]:
            _cache["base"] = build_events()
            _cache["key"] = key
            _cache["lv"] = None
            _cache["index"] = {t["key"]: (ev["camera"], ev["id"], t)
                               for ev in _cache["base"]["events"] for t in ev["tracks"]}
            _cache["index"].update((h[0]["key"], (ev["camera"], ev["id"], h[0]))
                                   for ev in _cache["base"]["hidden"].values() for h in ev["hidden"])
        version = _labels_version       # vor dem Lesen merken: wer danach speichert, löst neues Lesen aus
        if _cache["lv"] != version:
            _cache["data"] = apply_labels(_cache["base"], *load_labels())
            _cache["lv"] = version
        return _cache["data"]


def find_track(key: str) -> tuple[str, str, dict]:
    get_events()
    hit = _cache["index"].get(key)
    if hit is None:
        abort(404)
    return hit


# ---------------------------------------------------------------------------
# Zugriffsschutz
# ---------------------------------------------------------------------------

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class HideToken(logging.Filter):
    """Token in den Protokollzeilen des Servers unkenntlich machen."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = re.sub(r"(?i)\btoken=[^&\s\"']*", "token=***", record.getMessage()), ()
        return True


def request_host() -> str:
    """Rechnername aus dem Host-Header, ohne Port und Klammern."""
    try:
        return urlsplit("//" + request.headers.get("Host", "")).hostname or ""
    except ValueError:
        return ""


@app.before_request
def check_token():
    token = CFG.get("token")
    if not token:
        # Lokaler Betrieb ohne Token: eine fremde Seite, deren Name auf 127.0.0.1 umgebogen wurde
        # (DNS-Rebinding), schickt ihren eigenen Namen im Host-Header
        if request_host() not in LOCAL_HOSTS:
            abort(403)
        return None
    given = request.args.get("token") or request.cookies.get("viewer_token") or ""
    if not secrets.compare_digest(given.encode(), token.encode()):
        abort(403)
    if request.args.get("token") and request.endpoint == "index":
        # Startseite ohne Token in Adresszeile, Verlauf und Lesezeichen (Cookie setzt finish_response)
        rest = [(k, v) for k, v in request.args.items(multi=True) if k != "token"]
        return redirect("/" + (f"?{urlencode(rest)}" if rest else ""))
    return None


@app.after_request
def finish_response(resp):
    # Fremde Seiten sollen den Viewer nicht unsichtbar einbetten, Dateien gelten nur als das, was sie sind
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    token = CFG.get("token")
    if token and request.args.get("token") == token:
        # Lax statt Strict: sonst fehlt das Cookie nach der Umleitung, wenn der Link aus einer anderen
        # Webseite (Webmail, Messenger) geöffnet wird. Schreiben geht ohnehin nur per JSON-POST.
        resp.set_cookie("viewer_token", token, httponly=True, samesite="Lax", max_age=30 * 86400)
    # JSON komprimieren (Ereignisliste ~2 MB -> ~0,2 MB, wichtig fürs Handy im LAN)
    if resp.mimetype == "application/json" and not resp.direct_passthrough \
            and "gzip" in request.headers.get("Accept-Encoding", "") \
            and (resp.content_length or 0) > 2048 and "Content-Encoding" not in resp.headers:
        resp.set_data(gzip.compress(resp.get_data(), 5))
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
    return resp


# ---------------------------------------------------------------------------
# Routen
# ---------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/events")
def api_events():
    resp = jsonify(get_events())
    resp.headers["Cache-Control"] = "no-store"
    return resp


def json_body() -> dict:
    # nur application/json: verhindert, dass fremde Seiten per einfachem Formular-POST schreiben
    if not request.is_json:
        abort(415)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    return body


def changed_events(ids: set[str]) -> dict:
    global _labels_version
    _labels_version += 1
    data = get_events()
    events = [e for e in data["events"] if e["id"] in ids]
    return {"events": events, "removed": sorted(ids - {e["id"] for e in events}), "rules": data["rules"]}


def events_with_rule(rule_id: int) -> set[str]:
    return {ev["id"] for ev in get_events()["events"]
            for t in ev["tracks"] if (t.get("review") or {}).get("rule") == rule_id}


@app.post("/api/label")
def api_label():
    """Korrektur eines Tracks: {key, cls?, vehicle?, plate?, note?} oder {key, reset: true}.

    Nicht mitgeschickte Felder bleiben, wie sie sind; null oder "" leert ein Feld."""
    body = json_body()
    # Nur Schreibzugriffe einreihen. Beim Warten auf Cleanup bleibt der Cache frei.
    end = time.monotonic() + 3
    with _save_lock:
        while (guard := lock_file(CFG["output_dir"] / ".labels.guard")) is None:
            if time.monotonic() >= end:
                abort(409, "Ablage gesperrt. Korrektur nicht gespeichert, bitte erneut versuchen.")
            time.sleep(0.05)
        with guard:
            register_viewer()
            return save_label(body)


def save_label(body: dict):
    camera, event_id, t = find_track(str(body.get("key", "")))
    if "version" in body and body["version"] != t["version"]:
        abort(409, "Die Erkennung hat sich geändert. Bitte neu laden.")
    key, base = t["key"], _cache["base"]
    with db() as con:
        con.execute("BEGIN IMMEDIATE")      # lesen, ändern, schreiben ohne Zugriff dazwischen
        labels = read_labels(con)
        active, sources, _shown = resolve_labels(base, labels)
        if body.get("reset"):       # auch die Korrekturen löschen, aus denen die angezeigte stammt
            con.executemany("DELETE FROM labels WHERE key = ?", [(k,) for k in sources.get(key, [])])
        else:
            lab = {f: active.get(key, {}).get(f) for f in LABEL_FIELDS}
            if "cls" in body:
                lab["cls"] = str(body["cls"] or "") or None
                if lab["cls"] is not None and lab["cls"] not in REVIEW_CLASSES:
                    abort(400)
            if "vehicle" in body:
                vehicle = str(body["vehicle"] or "") or None
                # Der schon gespeicherte Wert gilt auch, wenn er nicht mehr in der Watchlist steht
                if vehicle not in {None, lab["vehicle"], *(w["plate"] for w in load_watchlist())}:
                    abort(400)
                lab["vehicle"] = vehicle
            if "plate" in body:
                lab["plate"] = plate_text(str(body["plate"] or ""))[:12] or None
            if "note" in body:
                lab["note"] = str(body["note"] or "")[:500] or None
            used = sources.get(key, [])
            if key in labels and key not in used:
                # Unter diesem Schlüssel liegt die Korrektur einer ersetzten Spur gleicher Nummer: behalten
                root = original_key(key)
                n = 1
                while f"{root}@v{n}" in labels:
                    n += 1
                con.execute("UPDATE labels SET key = ? WHERE key = ?", (f"{root}@v{n}", key))
            # Die übertragenen Korrekturen stecken jetzt vollständig in der neuen Zeile
            con.executemany("DELETE FROM labels WHERE key = ?", [(k,) for k in used if k != key])
            updated = datetime.now().isoformat(timespec="milliseconds")
            con.execute(
                """INSERT INTO labels (key, camera, video, orig_cls, cls, vehicle, plate, note, updated)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET cls=excluded.cls, vehicle=excluded.vehicle,
                       plate=excluded.plate, note=excluded.note, updated=excluded.updated""",
                (key, camera, key.split("/")[1], t["orig_cls"], *(lab[f] for f in LABEL_FIELDS), updated))
            con.execute("INSERT OR REPLACE INTO label_versions VALUES (?, ?, ?)", (key, t["version"], updated))
    return jsonify(changed_events({event_id}))


@app.post("/api/rule")
def api_rule_add():
    """Fehlalarm-Regel aus einem stehenden Track: gilt für alle stehenden Tracks gleicher
    Klasse an derselben Stelle (Box-Überlappung >= RULE_IOU) dieser Kamera."""
    body = json_body()
    camera, event_id, t = find_track(str(body.get("key", "")))
    if t["moving"] is not False or not t.get("box"):
        abort(400)
    x0, y0, x1, y1 = t["box"]
    with db() as con:
        con.execute("BEGIN IMMEDIATE")
        rule = rule_hit(camera, t, read_rules(con))     # Doppelklick: es gibt schon eine passende Regel
        rule_id = rule["id"] if rule else con.execute(
            "INSERT INTO rules (camera, cls, x0, y0, x1, y1, source, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (camera, t["orig_cls"], x0, y0, x1, y1, t["key"], datetime.now().isoformat(timespec="seconds"))).lastrowid
    global _labels_version
    _labels_version += 1
    return jsonify(changed_events(events_with_rule(rule_id) | {event_id}))


@app.delete("/api/rule/<int:rule_id>")
def api_rule_delete(rule_id):
    ids = events_with_rule(rule_id)
    with db() as con:
        # samt gleichen Regeln, die früher ein Doppelklick angelegt hat: sonst gälte die andere weiter
        con.execute("DELETE FROM rules WHERE (camera, cls, x0, y0, x1, y1) = "
                    "(SELECT camera, cls, x0, y0, x1, y1 FROM rules WHERE id = ?)", (rule_id,))
    return jsonify(changed_events(ids))


STALE_S = 90   # ohne Lebenszeichen länger als das gilt ein laufender Download als "steht"


def detected_per_day(path: Path, camera: str | None = None, *, folder=None, days=None) -> dict[str, int]:
    """Je Clip nur den letzten Abschluss zählen. Alte Jobs kennen nur Tage, keine Dateiauswahl."""
    broken = set()
    rows = read_done(path, plates=camera is not None, broken=broken, camera=camera)
    done = {}
    for fields in rows:
        if camera is not None and (len(fields) > 1 and fields[1] or CFG["plates_camera"]) != camera:
            continue
        done[fields[0]] = done_size(fields, 2 if camera is not None else 1)

    selected = {name: day for day, d in (days or {}).items() for name in d.get("files", [])}
    out: dict[str, int] = defaultdict(int)
    for name, size in done.items():
        m = FILENAME_RE.search(name)
        if not m or name in broken:
            continue
        date, filename = m.group(1), m.group(0)
        day = selected.get(filename, date)
        if days is not None:
            if day not in days or ("files" in days[day] and filename not in selected) or folder is None:
                continue
            try:
                actual = (folder / date / filename).stat().st_size
            except OSError:
                continue
            if size is not None and size != actual:
                continue
        out[day] += 1
    return dict(out)


COUNTERS = ("clips", "bytes", "done", "done_bytes", "failed", "recording", "list_failed")


def valid_job(job) -> bool:
    if not isinstance(job, dict) or job.get("stream") not in ("sub", "main"):
        return False
    cam = job.get("camera")
    if not isinstance(cam, str) or not cam or Path(cam).name != cam or cam == "..":
        return False
    days, cur = job.get("days", {}), job.get("current")
    if not isinstance(days, dict) or type(job.get("rate_bps", 0)) != int or not number(job.get("rate_bps", 0)):
        return False
    if cur is not None and (not isinstance(cur, dict) or not number(cur.get("received", 0))
                            or not number(cur.get("size", 0))):
        return False
    for day, counts in days.items():
        datetime.strptime(day, "%Y-%m-%d")
        if not isinstance(counts, dict) or not all(number(counts.get(k, 0)) for k in COUNTERS):
            return False
        files = counts.get("files", [])
        if not isinstance(files, list) or not all(isinstance(n, str) and FILENAME_RE.fullmatch(n) for n in files):
            return False
    return True


def build_status() -> dict:
    status_dir: Path = CFG["output_dir"] / "status"
    det_dir: Path = CFG["det_dir"]
    now = datetime.now()
    jobs = []
    for f in sorted(status_dir.glob("*.json")) if status_dir.is_dir() else []:
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
            if not valid_job(job):
                raise ValueError
            updated = datetime.fromisoformat(job.get("updated", job.get("started")))
            age = (now - updated).total_seconds()
        except (OSError, ValueError, TypeError, OverflowError) as e:
            print(f"Hinweis: ungültiger Status in {f}, Zeile {getattr(e, 'lineno', 1)} übersprungen", flush=True)
            continue
        state = job.get("state", "?")
        if state in ("plan", "läuft") and age > STALE_S:
            state = "steht"
        days = job.get("days", {})
        tot = {k: sum(d.get(k, 0) for d in days.values()) for k in COUNTERS}
        cam, stream = job["camera"], job["stream"]
        path = det_dir / (cam if stream == "sub" else "plates") / "done.txt"
        det = detected_per_day(path, cam if stream == "main" else None, folder=video_dir(cam, stream), days=days)
        for d, v in days.items():
            v.pop("files", None)
            v["detected"] = min(det.get(d, 0), v.get("done", 0))
        rate = job.get("rate_bps", 0) if state == "läuft" else 0
        cur = job.get("current")
        remaining = tot["bytes"] - tot["done_bytes"] - (cur or {}).get("received", 0)
        jobs.append({
            **job, "days": days, "state": state, "age": round(age), "totals": tot,
            "detected": sum(v["detected"] for v in days.values()),
            "eta_s": round(remaining / rate) if rate > 0 and remaining > 0 else None,
        })
    detectors = {}
    for cam_dir in sorted(p for p in det_dir.iterdir() if p.is_dir()):
        log = cam_dir / "detect.log"
        if log.exists():
            age = now.timestamp() - log.stat().st_mtime
            with open(log, "rb") as fh:
                fh.seek(max(log.stat().st_size - 400, 0))
                last = fh.read().decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            detectors[cam_dir.name] = {"age": round(age), "last": last[0]}
    return {"generated": now.isoformat(timespec="seconds"), "jobs": jobs, "detectors": detectors}


@app.get("/api/status")
def api_status():
    resp = jsonify(build_status())
    resp.headers["Cache-Control"] = "no-store"
    return resp


def send_image(folder: Path, filename: str):
    if not IMAGE_RE.fullmatch(filename):
        abort(404)
    return send_from_directory(folder, filename, max_age=86400)


@app.get("/crops/<camera>/<path:filename>")
def crops(camera, filename):
    # Nur vorhandene Unterordner, verglichen über die Namen: ein absoluter Pfad oder \\server\freigabe in camera
    # würde den Erkennungsordner sonst ersetzen, und schon das Nachsehen dort wäre ein fremder Zugriff
    if camera == "plates" or camera not in {p.name for p in CFG["det_dir"].iterdir() if p.is_dir()}:
        abort(404)
    return send_image(CFG["det_dir"] / camera / "crops", filename)


@app.get("/plates/<kind>/<path:filename>")
def plates(kind, filename):
    if kind not in ("veh", "plates"):
        abort(404)
    return send_image(CFG["det_dir"] / "plates" / kind, filename)


@app.get("/video/<camera>/<stream>/<date>/<filename>")
def video(camera, stream, date, filename):
    if stream not in ("sub", "main") or not DATE_RE.fullmatch(date) or not FILENAME_RE.fullmatch(filename):
        abort(404)
    d = video_dir(camera, stream)
    if d is None:
        abort(404)
    # send_from_directory: Schutz gegen Pfad-Traversal, Range-Anfragen (206) für das Springen
    return send_from_directory(d / date, filename, mimetype="video/mp4", conditional=True, max_age=3600)


# ---------------------------------------------------------------------------

def viewer_token(renew: bool) -> str:
    """Zugangs-Token für den LAN-Betrieb; bleibt über Neustarts gleich (Windows-Anmeldeinformationsverwaltung)."""
    import keyring
    token = None if renew else keyring.get_password(KEYRING_SERVICE, KEYRING_TOKEN_USER)
    if not token:
        token = secrets.token_urlsafe(16)
        keyring.set_password(KEYRING_SERVICE, KEYRING_TOKEN_USER, token)
    return token


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.1.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "localhost"


def main():
    parser = argparse.ArgumentParser(description="Ereignis-Viewer für erkannte Personen und Fahrzeuge")
    parser.add_argument("--port", type=int, default=8765, help="Port (Standard: 8765)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="Adresse (Standard: 127.0.0.1; 0.0.0.0 für Zugriff im LAN, dann mit Token)")
    parser.add_argument("--new-token", action="store_true",
                        help="neues Zugangs-Token erzeugen (alte Links und Cookies werden ungültig; ein laufender "
                             "Viewer nimmt sie noch an, bis er neu gestartet wird)")
    parser.add_argument("--det-dir", type=Path, default=None,
                        help="Ordner mit den Erkennungsdaten (Standard: <output_dir>/detections)")
    parser.add_argument("--plates-camera", default="garage2",
                        help="Kamera, zu der Zeilen ohne Kameraangabe in plates/tracks.jsonl gehören "
                             "(Standard: garage2)")
    args = parser.parse_args()

    config = load_config()
    output_dir = Path(config.get("output_dir", "downloads"))
    if not output_dir.is_absolute():
        output_dir = SCRIPT_DIR / output_dir
    det_dir = (args.det_dir or output_dir / "detections").resolve()
    if not det_dir.is_dir():
        print(f"Fehler: Erkennungsordner {det_dir} nicht gefunden.", file=sys.stderr)
        sys.exit(1)

    CFG.update(config=config, output_dir=output_dir, det_dir=det_dir, plates_camera=args.plates_camera,
               db_path=det_dir / "labels.db")
    local = args.host in LOCAL_HOSTS
    if args.new_token or not local:
        token = viewer_token(args.new_token)
        if not local:
            CFG["token"] = token
    logging.getLogger("werkzeug").addFilter(HideToken())

    try:
        init_db()
    except (OSError, sqlite3.Error) as e:
        sys.exit(f"Fehler beim Öffnen der Korrekturen: {e}")
    data = get_events()
    print(f"Erkennungsdaten: {det_dir} (Korrekturen: {CFG['db_path'].name})")
    print(f"{len(data['events'])} Ereignisse von {', '.join(data['cameras']) or '-'}"
          f"{'' if WATCHLIST_FILE.exists() else ' (keine watchlist.json)'}")
    if local:
        if args.new_token:
            print("Neues Zugangs-Token gespeichert. Alte Links und Cookies gelten noch, solange ein schon "
                  "laufender Viewer nicht neu gestartet wird. Den neuen Link zeigt der nächste Start mit --host 0.0.0.0.")
        print(f"Viewer: http://{args.host}:{args.port}/")
    else:
        print("ACHTUNG: Viewer ist im Netzwerk erreichbar, Zugriff nur mit Token.")
        for host in (socket.gethostname().lower(), lan_ip()):
            print(f"Viewer: http://{host}:{args.port}/?token={CFG['token']}")
    print("Beenden mit Ctrl+C.")
    app.run(host=args.host, port=args.port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
