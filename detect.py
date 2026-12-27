#!/usr/bin/env python3
"""
Stufe 1: Personen, Fahrräder und Fahrzeuge in (Sub-Stream-)Clips erkennen und verfolgen.

Je Clip: ffmpeg dekodiert mit --fps Bildern/s, YOLO11n + ByteTrack verfolgt Objekte.
Danach (Format v2):
  - Spuren werden je (Tracker-ID, Klasse) geführt, weil ByteTrack klassenunabhängig zuordnet,
  - Bahn je Spur (Box je ausgewertetem Bild) wird gespeichert,
  - zerfallene Spuren derselben Klasse (Lücke ≤ MERGE_GAP_S, Anschluss an derselben Stelle)
    werden zusammengeführt,
  - Prüfstufe: zweifelhafte Spuren (alle Zweiräder, Personen mit Konfidenz < VERIFY_BELOW)
    werden mit einem größeren Modell (YOLO11m) auf einem vergrößerten Bildausschnitt
    nachgeprüft; Ergebnis in "verify" (ok/conf). Nichts wird verworfen, der Viewer blendet
    nicht bestätigte Spuren als "unsicher" aus.
Je Spur eine Zeile in <out>/events.jsonl (Klasse, Zeiten, max. Box-Anteil, Bewegung, Nacht/IR,
bester Bildausschnitt in <out>/crops/). Fortsetzbar über <out>/done.txt; im Format v2
bearbeitete Clips stehen zusätzlich in <out>/done_v2.txt (ältere Zeilen dieser Clips ignoriert
der Viewer).

--classes ist eine Komma-Liste aus person, bike (Fahrrad, Motorrad), vehicle (Auto, Bus, LKW) oder all.
--redo-persons wertet bereits bearbeitete Clips mit Personen im Format v2 neu aus.

Läuft im ALPR-venv (c:\\localapps\\alpr\\venv: torch CPU, ultralytics, opencv), z. B.:
    c:\\localapps\\alpr\\venv\\Scripts\\python detect.py --camera garage2 --classes all --watch 600
    c:\\localapps\\alpr\\venv\\Scripts\\python detect.py --camera schuppen2 --classes person,bike --watch 600
    c:\\localapps\\alpr\\venv\\Scripts\\python detect.py --camera schuppen2 --classes person,bike --redo-persons
"""

import argparse
import json
import math
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from ultralytics import YOLO

from clip_common import (ClipError, append_lines, center_path, disk_full, done_size, find_clips, lock_folder,
                         missing_inputs, probe_video, raw_frames, read_config, read_done, read_jsonl, save_image)

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
DEFAULT_MODELS = Path(r"c:\localapps\alpr\models")
LOG_MAX = 5 << 20           # detect.log beim Start ab dieser Größe nach detect.log.1 verschieben
FORMAT = 2

NAMES = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
GROUPS = {"person": [0], "bike": [1, 3], "vehicle": [2, 5, 7]}   # bike = Zweiräder
KEEP = {"person": 0.004, "bicycle": 0.003, "motorcycle": 0.005,
        "car": 0.01, "bus": 0.01, "truck": 0.01}   # min. max. Box-Anteil eines Tracks
IR_MAX_SATURATION = 12      # mittlere Sättigung darunter = IR-/Graubild

# Zusammenführen zerfallener Spuren (ByteTrack vergibt nach Verdeckung neue IDs)
MERGE_GAP_S = 4.0           # max. Lücke zwischen Ende der einen und Anfang der nächsten Spur
MERGE_DIST = 1.0            # max. Abstand der Boxmitten, relativ zur Boxdiagonale
MERGE_DIST_STILL = 0.4      # dito, wenn eine der Spuren steht (sonst würden Nachbarautos verbunden)
STILL_S, STILL_MOVE = 1.0, 0.15      # steht = so lange zu sehen und höchstens so weit bewegt (rel. zur Diagonale)
STILL_SPEED = 0.3           # kürzere Bruchstücke: steht, wenn langsamer als dieser Anteil des Tempos, das der Sprung verlangt
MERGE_SIZE_RATIO = 3.0      # max. Flächenverhältnis der Anschluss-Boxen

# Prüfstufe (kalibriert 2026-11-20 an 142 Rad- und 92 Personen-Kandidaten, Sichtprüfung):
#   Räder: YOLO11m-Konfidenz >= 0.75 -> 18/20 echte bestätigt, 0 von 122 Fehlalarmen
#          (Rasenmäher, Reifen, Kabel, Staubsauger, Einblendung "Garage2")
#   Personen < 0.6: YOLO11m >= 0.3 trennt Gartenstuhl/Leeres von echten Personen
VERIFY_MODEL = "yolo11m.pt"
VERIFY_BELOW = {"person": 0.6}                       # nur schwache Personen prüfen
VERIFY_ALWAYS = {"bicycle", "motorcycle"}            # Zweiräder immer prüfen
VERIFY_MIN = {"person": 0.3, "bicycle": 0.75, "motorcycle": 0.75}
VERIFY_SAME = {"person": {"person"}, "bicycle": {"bicycle", "motorcycle"}, "motorcycle": {"bicycle", "motorcycle"}}
VERIFY_IOU = 0.3
CTX_SCALE, CTX_MIN_PX = 2.0, 192                     # Ausschnitt: doppelte Boxgröße, mind. 192 px


def parse_classes(spec: str) -> list[int]:
    """'person,bike' -> COCO-IDs; 'all' = alle Gruppen."""
    names = list(GROUPS) if spec == "all" else [x.strip() for x in spec.split(",") if x.strip()]
    bad = [n for n in names if n not in GROUPS]
    if bad or not names:
        raise argparse.ArgumentTypeError(f"unbekannte Klasse(n): {', '.join(bad) or spec} "
                                         f"(erlaubt: {', '.join(GROUPS)}, all)")
    return sorted({c for n in names for c in GROUPS[n]})


def load_config() -> dict:
    return read_config(CONFIG_FILE)


def camera_paths(name: str) -> tuple[Path, Path]:
    """(Sub-Stream-Ordner, Standard-Ausgabeordner) einer Kamera aus config.json."""
    config = load_config()
    root = Path(config.get("output_dir", "downloads"))
    root = root if root.is_absolute() else SCRIPT_DIR / root
    for cam in config.get("cameras", []):
        if cam["name"] == name:
            return root / f"{cam['name']}_sub_{cam['host']}", root / "detections" / cam["name"]
    sys.exit(f"Fehler: Kamera '{name}' nicht in config.json")





def context_crop(f: np.ndarray, x1: int, y1: int, x2: int, y2: int) -> tuple[np.ndarray, list[float]]:
    """Vergrößerter Ausschnitt um die Box (für die Prüfstufe) + Box in Ausschnitt-Koordinaten."""
    H, W = f.shape[:2]
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    s = max((x2 - x1) * CTX_SCALE, (y2 - y1) * CTX_SCALE, CTX_MIN_PX)
    X0, Y0 = int(max(0, cx - s / 2)), int(max(0, cy - s / 2))
    X1, Y1 = int(min(W, cx + s / 2)), int(min(H, cy + s / 2))
    return f[Y0:Y1, X0:X1].copy(), [x1 - X0, y1 - Y0, x2 - X0, y2 - Y0]


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    i = ix * iy
    return i / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - i + 1e-9)


def is_still(traj: list, W: int, H: int) -> bool:
    """Steht das Objekt nachweislich? Zu kurze Bruchstücke gelten als unbekannt (False)."""
    if traj[-1][0] - traj[0][0] < STILL_S:
        return False
    x0, y0 = (traj[0][1] + traj[0][3]) / 2, (traj[0][2] + traj[0][4]) / 2
    diag = math.hypot((traj[0][3] - traj[0][1]) * W, (traj[0][4] - traj[0][2]) * H)
    return all(math.hypot(((p[1] + p[3]) / 2 - x0) * W, ((p[2] + p[4]) / 2 - y0) * H) <= STILL_MOVE * diag
               for p in traj)


def either_still(a: dict, b: dict, W: int, H: int) -> bool:
    """Steht eine der Spuren? Sind beide kürzer als STILL_S, entscheidet ihr eigenes Tempo: ein fahrendes Auto
    bewegt sich schon im Bruchstück etwa so schnell, wie es für den Sprung zum nächsten nötig wäre."""
    parts = a["traj"][a.get("seg", 0):], b["traj"]
    if any(p[-1][0] - p[0][0] >= STILL_S for p in parts):
        return any(is_still(p, W, H) for p in parts)

    def speed(p, q) -> float:       # Zeiten sind auf 0,1 s gerundet, bei hohem --fps können sie gleich sein
        way = math.hypot((q[1] + q[3] - p[1] - p[3]) / 2 * W, (q[2] + q[4] - p[2] - p[4]) / 2 * H)
        return way / max(q[0] - p[0], 0.1)
    own = [speed(p[0], p[-1]) for p in parts if p[-1][0] > p[0][0]]
    last, first = parts[0][-1], parts[1][0]
    if not own:                     # nur Einzelbilder
        return first[0] - last[0] > STILL_S
    return max(own) < STILL_SPEED * speed(last, first)


def can_join(a: dict, b: dict, W: int, H: int) -> float | None:
    """Abstandsmaß, wenn Spur b die Fortsetzung von a sein kann, sonst None."""
    if a["cls"] != b["cls"] or b["t_first"] <= a["t_last"] or b["t_first"] - a["t_last"] > MERGE_GAP_S:
        return None
    p, q = a["traj"][-1], b["traj"][0]
    pa = (p[1] * W, p[2] * H, p[3] * W, p[4] * H)
    qa = (q[1] * W, q[2] * H, q[3] * W, q[4] * H)
    area_p, area_q = (pa[2] - pa[0]) * (pa[3] - pa[1]), (qa[2] - qa[0]) * (qa[3] - qa[1])
    if min(area_p, area_q) <= 0 or max(area_p, area_q) / min(area_p, area_q) > MERGE_SIZE_RATIO:
        return None
    d = math.dist(((pa[0] + pa[2]) / 2, (pa[1] + pa[3]) / 2), ((qa[0] + qa[2]) / 2, (qa[1] + qa[3]) / 2))
    diag = max(math.hypot(pa[2] - pa[0], pa[3] - pa[1]), math.hypot(qa[2] - qa[0], qa[3] - qa[1]))
    return d / diag if d <= (MERGE_DIST_STILL if either_still(a, b, W, H) else MERGE_DIST) * diag else None


def merge_tracks(tracks: dict, W: int, H: int) -> list[dict]:
    """Zerfallene Spuren gierig in zeitlicher Reihenfolge verketten (jeweils nächster Anschluss)."""
    order = sorted(tracks.values(), key=lambda t: t["t_first"])
    used, out = set(), []
    for a in order:
        if id(a) in used:
            continue
        used.add(id(a))
        while True:
            cands = [(s, b) for b in order if id(b) not in used and (s := can_join(a, b, W, H)) is not None]
            if not cands:
                break
            _, b = min(cands, key=lambda x: x[0])
            used.add(id(b))
            a["merged"] = a.get("merged", [a["track"]]) + b.get("merged", [b["track"]])
            if either_still(a, b, W, H):
                a.setdefault("seams", []).append(len(a["traj"]))
            a["seg"] = len(a["traj"])       # Beginn des letzten Bruchstücks
            a["traj"] += b["traj"]
            a["t_last"], a["n"] = b["t_last"], a["n"] + b["n"]
            a["confs"] += b["confs"]
            a["max_conf"] = max(a["max_conf"], b["max_conf"])
            if b["max_area"] > a["max_area"]:
                for k in ("max_area", "best_t", "best", "box", "ctx", "ctx_box"):
                    a[k] = b[k]
        out.append(a)
    return out


class Verifier:
    """Größeres Modell für die Prüfstufe, erst bei Bedarf geladen."""

    def __init__(self, models: Path):
        self.path, self.model = models / VERIFY_MODEL, None

    def __call__(self, tr: dict) -> dict:
        if self.model is None:
            self.model = YOLO(str(self.path))
        r = self.model.predict(tr["ctx"], imgsz=640, conf=0.2, verbose=False)[0]
        same = VERIFY_SAME[tr["cls"]]
        conf = max([cf for bx, cl, cf in zip(r.boxes.xyxy.tolist(), r.boxes.cls.int().tolist(), r.boxes.conf.tolist())
                    if self.model.names[cl] in same and iou(bx, tr["ctx_box"]) >= VERIFY_IOU] or [0.0])
        return {"model": VERIFY_MODEL.removesuffix(".pt"), "conf": round(conf, 2), "ok": conf >= VERIFY_MIN[tr["cls"]]}


def needs_verify(tr: dict) -> bool:
    return tr["cls"] in VERIFY_ALWAYS or tr["max_conf"] < VERIFY_BELOW.get(tr["cls"], 0)


def process(video: Path, out: Path, classes: list[int], fps: float, model: Path,
            verifier: Verifier) -> tuple[int, int, str]:
    """Clip auswerten; gibt (Bilder, Spuren, Zeitpunkt der Auswertung) zurück."""
    W, H, duration = probe_video(video)
    yolo = YOLO(str(model))   # neue Instanz je Clip = Tracker zurückgesetzt
    tracks, i = {}, 0
    for b in raw_frames(video, fps, W, H, duration):
        f = np.frombuffer(b, np.uint8).reshape(H, W, 3)
        t = i / fps
        i += 1
        r = yolo.track(f, imgsz=max(W, 640), classes=classes, conf=0.3, persist=True, verbose=False,
                       tracker="bytetrack.yaml")[0]
        if r.boxes.id is None:
            continue
        small = cv2.resize(f, (W // 4, H // 4))
        ir = float(cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[:, :, 1].mean()) < IR_MAX_SATURATION
        for bx, tid, c, cf in zip(r.boxes.xyxy.tolist(), r.boxes.id.int().tolist(), r.boxes.cls.int().tolist(),
                                  r.boxes.conf.tolist()):
            x1, y1, x2, y2 = map(int, bx)
            area = (x2 - x1) * (y2 - y1) / (W * H)
            # ByteTrack ordnet klassenunabhängig zu: eine ID kann erst "Fahrrad", dann "Person" sein.
            # Deshalb je (ID, Klasse) eine eigene Spur; Bruchstücke verbindet merge_tracks wieder.
            tr = tracks.setdefault((tid, c), {"cls": NAMES[c], "track": tid, "max_area": 0, "t_first": t, "n": 0,
                                              "ir": ir, "max_conf": 0, "traj": [], "confs": []})
            tr["t_last"] = t
            tr["n"] += 1
            tr["max_conf"] = max(tr["max_conf"], cf)
            tr["confs"].append(cf)
            tr["traj"].append([round(t, 1), round(x1 / W, 3), round(y1 / H, 3), round(x2 / W, 3), round(y2 / H, 3),
                               round(cf, 2)])
            if area > tr["max_area"]:
                ctx, ctx_box = context_crop(f, x1, y1, x2, y2)
                tr.update(max_area=area, best_t=t, best=f[max(y1, 0):y2, max(x1, 0):x2].copy(),
                          box=[x1 / W, y1 / H, x2 / W, y2 / H], ctx=ctx, ctx_box=ctx_box)

    key = f"{video.parent.name}/{video.name}"
    kept = []
    for tr in merge_tracks(tracks, W, H):
        if tr["max_area"] < KEEP[tr["cls"]] or tr["n"] < 2:
            continue
        if needs_verify(tr):
            tr["verify"] = verifier(tr)
        best = tr.pop("best")
        tr.pop("ctx"), tr.pop("ctx_box"), tr.pop("seg", None)
        seams = tr.pop("seams", ())
        confs = sorted(tr.pop("confs"), reverse=True)[:3]
        # Formatversion im Namen: sonst zeigt der Browser nach einer Neuauswertung noch das alte Bild
        crop = f"{video.parent.name}_{video.stem}_{tr['cls']}{tr['track']}_v{FORMAT}.jpg"
        save_image(out / "crops" / crop, best)
        tr.update(v=FORMAT, video=key, crop=crop, max_area=round(tr["max_area"], 4),
                  path=round(center_path(tr["traj"], seams), 3), max_conf=round(tr["max_conf"], 2),
                  conf_track=round(sum(confs) / len(confs), 2), W=W, H=H)
        kept.append(tr)
    # Alle Zeilen einer Auswertung tragen denselben Zeitpunkt, er steht auch in done_v2.txt. Der Viewer
    # erkennt daran, welche Zeilen eine spätere Auswertung desselben Clips ersetzt hat.
    at = datetime.now().isoformat(timespec="milliseconds")
    # Erst wenn alles berechnet ist, in einem Schritt anhängen: ein Abbruch hinterlässt keine halben Clips
    append_lines(out / "events.jsonl", [json.dumps({**tr, "at": at}) for tr in kept])
    return i, len(kept), at


def group_names(classes: list[int]) -> str:
    """Vollständig ausgewertete Klassengruppen, z. B. 'person,bike' (steht in done_v2.txt)."""
    return ",".join(g for g, ids in GROUPS.items() if set(ids) <= set(classes))


_log_file: Path | None = None


def open_log(path: Path) -> None:
    """Meldungen zusätzlich nach detect.log schreiben (viewer.py zeigt damit, ob die Erkennung läuft)."""
    global _log_file
    try:
        if path.exists():
            if os.path.samestat(os.fstat(sys.stdout.fileno()), path.stat()):
                return      # Ausgabe ist schon dorthin umgeleitet
            if path.stat().st_size > LOG_MAX:
                path.replace(path.with_name(path.name + ".1"))
    except (OSError, ValueError):
        pass
    _log_file = path


def log(text: str) -> None:
    try:
        print(text, flush=True)
    except OSError:
        pass                # in eine Datei umgeleitet, Platte voll
    if _log_file:
        try:
            with open(_log_file, "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
        except OSError:
            pass


_bad_clips: dict = {}       # defekte Clips dieses Laufs -> (Größe, Änderungszeit)


def run_pass(args, inputs: list[Path], out: Path, verifier: Verifier) -> int:
    bad_done, bad_v2 = set(), set()
    done = {f[0]: done_size(f, 1) for f in read_done(out / "done.txt", broken=bad_done)}
    versions = read_done(out / "done_v2.txt", broken=bad_v2)
    wanted = set(group_names(args.classes).split(","))
    covered, sizes = {}, {}
    for f in versions:
        key, size = f[0], done_size(f, 3)
        if size != sizes.get(key):
            covered[key] = set()       # andere Videofassung, frühere Klassen zählen nicht mehr
        sizes[key] = size
        covered.setdefault(key, set()).update(f[1].split(",") if len(f) > 1 else ())
    if args.redo_persons:
        with_person = set()
        if (out / "events.jsonl").exists():
            with_person = {r.get("video") for r in read_jsonl(out / "events.jsonl") if r.get("cls") == "person"}
        # Ältere Einträge ohne Klassen gelten als erledigt, sonst liefe ein langer Lauf noch einmal
        unknown = sum(key in with_person and not covered[key] for key in covered)
        if unknown:
            log(f"Hinweis: {unknown} Clip(s) bleiben ausgelassen, weil done_v2.txt ihre Klassen nicht nennt")

    def todo(key, size):
        if args.redo_persons and (key not in done or key not in with_person):
            return False
        if sizes.get(key) is not None:
            if not args.redo_persons and (key not in done or done[key] not in (None, size)):
                return True
            return sizes[key] != size or not wanted <= covered[key]
        # Alte Einträge ohne Größenangabe zu den Klassen bleiben gültig.
        if key in done and done[key] not in (None, size):
            return True
        if args.redo_persons:
            return key not in covered or bool(covered[key]) and not wanted <= covered[key]
        return key not in done

    n = 0
    for video in find_clips(inputs, args.date_from, args.date_to):
        key = f"{video.parent.name}/{video.name}"
        try:
            stat = video.stat()
        except OSError:
            continue        # inzwischen gelöscht
        if key not in bad_v2 and (args.redo_persons or key not in bad_done) and not todo(key, stat.st_size):
            continue
        state = (stat.st_size, stat.st_mtime_ns)
        if _bad_clips.get(key) == state:
            continue        # defekt und seitdem unverändert: erst nach neuem Laden oder Neustart wieder
        t0 = time.time()
        try:
            frames, kept, at = process(video, out, args.classes, args.fps, args.models / "yolo11n.pt", verifier)
            # Hinter dem Clip die ausgewerteten Klassen: der Viewer ersetzt nur deren ältere Zeilen
            append_lines(out / "done_v2.txt", [f"{key}\t{group_names(args.classes)}\t{at}\t{stat.st_size}"])
            if not args.redo_persons:
                append_lines(out / "done.txt", [f"{key}\t{stat.st_size}"])
        except Exception as e:
            if isinstance(e, ClipError):
                _bad_clips[key] = state
            log(f"{key}: FEHLER {type(e).__name__}: {e} - Clip bleibt offen")
            if disk_full(e):
                raise           # die übrigen Clips scheitern genauso
            continue
        n += 1
        log(f"{key}: {frames} Bilder, {kept} Track(s), {time.time() - t0:.1f}s")
    return n


def main():
    p = argparse.ArgumentParser(description="Stufe 1: Personen/Fahrräder/Fahrzeuge in Clips erkennen")
    p.add_argument("--camera", help="Kameraname aus config.json (Eingabe: Sub-Stream-Ordner, "
                                    "Ausgabe: <output_dir>/detections/<kamera>)")
    p.add_argument("inputs", nargs="*", type=Path, help="Ordner oder Dateien (statt --camera)")
    p.add_argument("--out", type=Path, help="Ausgabeordner (Standard bei --camera: detections/<kamera>)")
    p.add_argument("--classes", type=parse_classes, default="all",
                   help="Komma-Liste aus person, bike, vehicle oder all (Standard: all)")
    p.add_argument("--redo-persons", action="store_true",
                   help="bereits bearbeitete Clips mit Personen im aktuellen Format neu auswerten")
    p.add_argument("--fps", type=float, default=2, help="ausgewertete Bilder je Sekunde (Standard: 2)")
    p.add_argument("--from", dest="date_from", help="nur Datumsordner ab YYYY-MM-DD")
    p.add_argument("--to", dest="date_to", help="nur Datumsordner bis YYYY-MM-DD")
    p.add_argument("--models", type=Path, default=DEFAULT_MODELS, help=f"Modellordner (Standard: {DEFAULT_MODELS})")
    p.add_argument("--watch", type=int, metavar="SEK", help="dauerhaft laufen, alle SEK Sekunden neue Clips abarbeiten")
    args = p.parse_args()

    inputs, out = list(args.inputs), args.out
    if args.camera:
        sub_dir, default_out = camera_paths(args.camera)
        inputs = inputs or [sub_dir]
        out = out or default_out
    if not inputs or not out:
        p.error("--camera oder Eingaben + --out angeben")
    if not (args.models / VERIFY_MODEL).exists():
        p.error(f"Prüfmodell fehlt: {args.models / VERIFY_MODEL} (Bezug: siehe README, Abschnitt Werkzeuge)")
    (out / "crops").mkdir(parents=True, exist_ok=True)
    # --redo-persons bearbeitet andere Clips als der normale Lauf und darf daneben laufen
    lock = lock_folder(out, "redo" if args.redo_persons else "detect")
    if lock is None:
        sys.exit(f"Fehler: Für {out} läuft schon eine Erkennung.")
    open_log(out / "detect.log")
    verifier = Verifier(args.models)

    reported = ""
    while True:
        if (missing := missing_inputs(inputs)) and missing != reported:
            log(missing)
        reported = missing
        try:
            n = run_pass(args, inputs, out, verifier)
            text = f"Durchlauf fertig {time.strftime('%H:%M:%S')}: {n} neue Clips"
        except OSError as e:        # Platte voll oder nicht erreichbar
            text = f"Durchlauf abgebrochen {time.strftime('%H:%M:%S')}: {e}"
            if not args.watch:
                sys.exit(f"Fehler: {text}")
        if missing and not args.watch:
            sys.exit(1)
        if not args.watch:
            break
        log(text)
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
