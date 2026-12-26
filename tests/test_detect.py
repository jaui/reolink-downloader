import argparse
import errno
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import timelapse
from conftest import load

needs_ffmpeg = pytest.mark.skipif(not Path(timelapse.FFMPEG).exists(), reason="ffmpeg fehlt")


@pytest.fixture
def detect(monkeypatch):
    return load("detect_under_test", "detect.py")


@pytest.fixture
def plates_scan():
    return load("plates_scan_under_test", "plates_scan.py")


class Tensor(list):
    def tolist(self):
        return list(self)

    def int(self):
        return self


def finder(*objects):
    """YOLO-Attrappe: jedes Objekt (Klasse, Nr., Box) steht in jedem Bild."""
    class YOLO:
        names = {0: "person", 1: "bicycle", 2: "car"}

        def __init__(self, path):
            pass

        def track(self, *a, **k):
            return [types.SimpleNamespace(boxes=types.SimpleNamespace(
                id=Tensor(o[1] for o in objects), cls=Tensor(o[0] for o in objects),
                xyxy=Tensor(o[2] for o in objects), conf=Tensor(0.9 for _ in objects)))]
    return YOLO


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    p = tmp_path_factory.mktemp("clip") / "x.mp4"
    subprocess.run([timelapse.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=10",
                    "-c:v", "libx264", "-movflags", "+faststart", "-y", str(p)], check=True, stdin=subprocess.DEVNULL)
    return p.read_bytes()


def write_clip(root, name, data):
    p = root / "in" / name[:10] / f"{name}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def args(tmp_path, **kw):
    return argparse.Namespace(**{"redo_persons": False, "date_from": None, "date_to": None, "classes": [0, 1, 3],
                                 "fps": 2, "models": tmp_path, **kw})


def run(detect, tmp_path, **kw):
    out = tmp_path / "out"
    (out / "crops").mkdir(parents=True, exist_ok=True)
    return detect.run_pass(args(tmp_path, **kw), [tmp_path / "in"], out, lambda tr: {"ok": True, "conf": 1, "model": "x"})


def lines(p):
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def broken(data):
    i = data.find(b"mdat") + 4
    return data[:i] + b"\0" * (len(data) - i)


@needs_ffmpeg
def test_defective_clips_stay_open(detect, tmp_path, clip_bytes, capsys):
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    cut = write_clip(tmp_path, "2026-12-01_11-00-00", clip_bytes[:len(clip_bytes) // 5])
    write_clip(tmp_path, "2026-12-01_12-00-00", broken(clip_bytes))
    run(detect, tmp_path)
    assert [x.split("\t")[0] for x in lines(tmp_path / "out/done.txt")] == ["2026-12-01/2026-12-01_10-00-00.mp4"]
    assert capsys.readouterr().out.count("FEHLER") == 2
    run(detect, tmp_path)                       # unverändert defekt: nicht bei jedem Durchlauf neu rechnen
    assert "FEHLER" not in capsys.readouterr().out
    cut.write_bytes(clip_bytes)                 # neu geladen
    assert run(detect, tmp_path) == 1


@needs_ffmpeg
def test_plates_scan_defective_clip_raises(plates_scan, tmp_path, clip_bytes):
    p = write_clip(tmp_path, "2026-12-01_11-00-00", clip_bytes[:len(clip_bytes) // 5])
    a = argparse.Namespace(fps=2, models=tmp_path, min_plate_area=0.008, keep_area=0.02, camera=None)
    with pytest.raises(Exception, match="unvollständig"):
        plates_scan.process(p, tmp_path, None, a)


@needs_ffmpeg
def test_abort_leaves_no_half_clip(detect, tmp_path, clip_bytes):
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    detect.YOLO = finder((0, 1, [10, 10, 100, 200]), (1, 2, [200, 10, 300, 100]))
    out = tmp_path / "out"
    (out / "crops").mkdir(parents=True)

    def interrupted(tr):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        detect.run_pass(args(tmp_path), [tmp_path / "in"], out, interrupted)
    assert lines(out / "events.jsonl") == []
    run(detect, tmp_path)
    assert [json.loads(x)["cls"] for x in lines(out / "events.jsonl")] == ["person", "bicycle"]


@needs_ffmpeg
def test_done_v2_names_the_evaluated_classes(detect, tmp_path, clip_bytes):
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    run(detect, tmp_path)
    key = "2026-12-01/2026-12-01_10-00-00.mp4"
    assert [x.split("\t")[:2] for x in lines(tmp_path / "out/done_v2.txt")] == [[key, "person,bike"]]


@needs_ffmpeg
def test_old_done_files_are_still_read(detect, tmp_path, clip_bytes):
    """Einträge ohne Größe, Klassen und Zeitpunkt gelten weiter, die Clips werden nicht neu ausgewertet."""
    for h in (10, 11):
        write_clip(tmp_path, f"2026-12-01_{h}-00-00", clip_bytes)
    out = tmp_path / "out"
    out.mkdir()
    keys = [f"2026-12-01/2026-12-01_{h}-00-00.mp4" for h in (10, 11)]
    (out / "done.txt").write_text("\n".join(keys) + "\n")
    (out / "done_v2.txt").write_text(f"{keys[0]}\n{keys[1]}\tperson,bike\n")
    (out / "events.jsonl").write_text("".join(json.dumps({"cls": "person", "video": k}) + "\n" for k in keys))
    assert run(detect, tmp_path) == 0 and run(detect, tmp_path, redo_persons=True) == 0


@needs_ffmpeg
def test_reloaded_clip_is_evaluated_again(detect, tmp_path, clip_bytes):
    """Runde 2, Befund 5: ein Clip mit 85 % der Daten wird angenommen und später vollständig nachgeladen."""
    p = write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes[:len(clip_bytes) * 85 // 100])
    assert run(detect, tmp_path) == 1 and run(detect, tmp_path) == 0
    p.write_bytes(clip_bytes)
    assert run(detect, tmp_path) == 1 and run(detect, tmp_path) == 0


@needs_ffmpeg
def test_all_rows_of_one_evaluation_share_their_time(detect, tmp_path, clip_bytes):
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    detect.YOLO = finder((0, 1, [10, 10, 100, 200]), (1, 2, [200, 10, 300, 100]))
    run(detect, tmp_path)
    at, = {json.loads(x)["at"] for x in lines(tmp_path / "out/events.jsonl")}
    assert lines(tmp_path / "out/done_v2.txt")[0].split("\t")[2] == at


def fragment(nr, t0, t1, x, step=0.0):
    n = int((t1 - t0) * 2) + 1
    traj = [[t0 + i / 2, x + i * step, .4, x + i * step + .12, .55, .9] for i in range(n)]
    return {"cls": "car", "track": nr, "t_first": t0, "t_last": t1, "traj": traj, "n": n, "confs": [.9] * n,
            "max_conf": .9, "max_area": .018, "best_t": t0, "best": None, "box": None, "ctx": None, "ctx_box": None}


def merged_path(detect, *fragments):
    r = detect.merge_tracks({f["track"]: f for f in fragments}, 896, 512)
    return len(r), detect.center_path(r[0]["traj"], *([r[0].get("seams", ())] if "seams" in r[0] else []))


def test_parked_neighbours_stay_separate(detect):
    for gap in (0.13, 0.14):
        n, path = merged_path(detect, fragment(1, 0, 1.5, .30), fragment(2, 3, 4, .30 + gap))
        assert n == 2 and path < 0.05


def test_jump_at_a_seam_is_no_movement(detect):
    assert merged_path(detect, fragment(1, 0, 1.5, .30), fragment(2, 3, 4, .355)) == (1, pytest.approx(0))


def test_moving_fragments_are_still_joined(detect):
    n, path = merged_path(detect, fragment(1, 0, 1.5, .10, .03), fragment(2, 3, 4, .30, .03))
    assert n == 1 and path > 0.2


def test_fragments_with_the_same_rounded_time(detect):
    """--fps über 10: Ende und Anfang fallen auf dieselbe gerundete Zehntelsekunde."""
    a, b = fragment(1, 4.5, 5.0, .30), fragment(2, 5.0, 5.5, .31)      # je zwei Bilder
    b["t_first"] = 5.04
    assert merged_path(detect, a, b)[0] == 1


def test_images_in_folder_with_umlaut(tmp_path):
    import numpy as np
    from clip_common import save_image
    d = tmp_path / "Süd"
    d.mkdir()
    save_image(d / "x.jpg", np.zeros((9, 9, 3), np.uint8))
    assert (d / "x.jpg").read_bytes()[:2] == b"\xff\xd8"


@needs_ffmpeg
def test_crops_in_folder_with_umlaut(detect, tmp_path, clip_bytes):
    root = tmp_path / "Süd"
    write_clip(root, "2026-12-01_10-00-00", clip_bytes)
    detect.YOLO = finder((0, 1, [10, 10, 100, 200]))
    run(detect, root)
    row, = map(json.loads, lines(root / "out/events.jsonl"))
    assert (root / "out/crops" / row["crop"]).stat().st_size > 0


@needs_ffmpeg
def test_copies_are_ignored(detect, tmp_path, clip_bytes):
    write_clip(tmp_path, "2026-12-01_13-00-00 - Kopie", clip_bytes)
    assert run(detect, tmp_path) == 0 and run(detect, tmp_path) == 0
    assert not (tmp_path / "out/done.txt").exists()


def test_append_after_a_truncated_line(tmp_path):
    from clip_common import append_lines, read_jsonl
    f = tmp_path / "events.jsonl"
    f.write_text('{"a": 1}\n{"b": ', encoding="utf-8")
    append_lines(f, ['{"c": 3}'])
    assert read_jsonl(f) == [{"a": 1}, {"c": 3}]


@needs_ffmpeg
def test_redo_survives_a_truncated_line(detect, tmp_path, clip_bytes):
    out = tmp_path / "out"
    out.mkdir()
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    key = "2026-12-01/2026-12-01_10-00-00.mp4"
    (out / "done.txt").write_text(key + "\n")
    (out / "events.jsonl").write_text(json.dumps({"cls": "person", "video": key}) + '\n{"cls": "person", "vid')
    assert run(detect, tmp_path, redo_persons=True) == 1
    assert run(detect, tmp_path, redo_persons=True) == 0


def main_of(module, monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["x", *map(str, argv)])
    module.main()


def test_second_run_on_the_same_folder_is_refused(detect, tmp_path, monkeypatch):
    (tmp_path / "yolo11m.pt").touch()
    out, inp = tmp_path / "out", tmp_path / "in"
    inp.mkdir()
    argv = [inp, "--out", out, "--models", tmp_path]

    def second_run(*a):
        monkeypatch.setattr(detect, "run_pass", lambda *a: 0)
        with pytest.raises(SystemExit, match="läuft schon"):
            main_of(detect, monkeypatch, *argv)
        main_of(detect, monkeypatch, *argv, "--redo-persons")       # andere Clips, darf daneben laufen
        return 0
    monkeypatch.setattr(detect, "run_pass", second_run)
    main_of(detect, monkeypatch, *argv)
    main_of(detect, monkeypatch, *argv)                             # Sperre ist wieder frei


def test_plates_scan_done_per_camera(plates_scan, tmp_path):
    a, b, c = (Path(f"2026-12-01/2026-12-01_1{i}-00-00.mp4") for i in range(3))
    done = tmp_path / "done.txt"
    done.write_text(f"{a.name}\n{b.name}\tgarage2\n")
    assert plates_scan.open_clips([a, b, c], done, "garage2") == [c]
    assert plates_scan.open_clips([a, b, c], done, "hof") == [b, c]
    assert plates_scan.open_clips([a, b, c], done, None) == [b, c]


@needs_ffmpeg
def test_plates_scan_evaluates_a_reloaded_clip_again(plates_scan, tmp_path, clip_bytes, monkeypatch):
    import sys
    monkeypatch.setattr(sys.modules["ultralytics"], "YOLO", finder((2, 1, [10, 10, 200, 200])))
    monkeypatch.setattr(plates_scan, "load_models", lambda models: None)
    clip = write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes[:len(clip_bytes) * 85 // 100])
    out = tmp_path / "out"

    def rows():
        main_of(plates_scan, monkeypatch, tmp_path / "in", "--out", out, "--models", tmp_path, "--min-plate-area", 2)
        return len(lines(out / "tracks.jsonl"))
    assert [rows(), rows()] == [1, 1]
    clip.write_bytes(clip_bytes)
    assert [rows(), rows()] == [2, 2]


@needs_ffmpeg
def test_plates_scan_names_the_camera(plates_scan, tmp_path, clip_bytes, monkeypatch):
    import sys
    monkeypatch.setattr(sys.modules["ultralytics"], "YOLO", finder((2, 1, [10, 10, 200, 200])))
    p = write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    for d in ("veh", "plates"):
        (tmp_path / d).mkdir()
    a = argparse.Namespace(fps=2, models=tmp_path, min_plate_area=2, keep_area=0.02, camera="hof")
    plates_scan.process(p, tmp_path, None, a)
    row, = map(json.loads, lines(tmp_path / "tracks.jsonl"))
    assert row["camera"] == "hof" and (tmp_path / "veh" / row["veh_jpg"]).name.startswith("hof_")


@needs_ffmpeg
def test_new_crops_do_not_reuse_old_names(detect, tmp_path, clip_bytes):
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    detect.YOLO = finder((0, 1, [10, 10, 100, 200]))
    run(detect, tmp_path)
    crop, = (tmp_path / "out/crops").iterdir()
    assert crop.name != "2026-12-01_2026-12-01_10-00-00_person1.jpg"


def test_detect_writes_its_log(detect, tmp_path, monkeypatch, capsys):
    (tmp_path / "yolo11m.pt").touch()
    (tmp_path / "in").mkdir()
    out = tmp_path / "out"
    write_clip(tmp_path, "2026-12-01_10-00-00", b"kein Video")
    main_of(detect, monkeypatch, tmp_path / "in", "--out", out, "--models", tmp_path)
    assert "2026-12-01_10-00-00.mp4: FEHLER" in (out / "detect.log").read_text(encoding="utf-8")
    assert "FEHLER" in capsys.readouterr().out


# --- Runde 2 ---

WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from clip_common import append_lines
for i in range(400):
    append_lines(Path(sys.argv[2]), [sys.argv[3] + str(i) + "x" * 50] * 3)
"""


def test_two_processes_lose_no_lines(tmp_path):
    """Befund 6: detect.py --watch und --redo-persons hängen an dieselben Dateien an."""
    from conftest import SRC
    f = tmp_path / "events.jsonl"
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(SRC), str(f), n]) for n in "ab"]
    assert [p.wait(120) for p in procs] == [0, 0]
    rows = lines(f)
    assert len(rows) == 2400 and len(set(rows)) == 800


def test_lock_of_a_killed_process_is_free(tmp_path):
    from clip_common import append_lines
    from conftest import SRC
    p = subprocess.Popen([sys.executable, "-c", "import sys, time; sys.path.insert(0, sys.argv[1])\n"
                          "from pathlib import Path; from clip_common import lock_folder\n"
                          "x = lock_folder(Path(sys.argv[2]), 'append'); print('ok', flush=True); time.sleep(60)",
                          str(SRC), str(tmp_path)], stdout=subprocess.PIPE)
    p.stdout.readline()
    p.kill()
    p.wait()
    p.stdout.close()
    append_lines(tmp_path / "x", ["a"])
    assert lines(tmp_path / "x") == ["a"]


def test_append_gives_up_on_a_stuck_lock(tmp_path, monkeypatch):
    import clip_common
    monkeypatch.setattr(clip_common.wait_for_lock, "__defaults__", (0.1,))
    lock = clip_common.lock_folder(tmp_path, "append")
    with pytest.raises(OSError, match="gesperrt"):
        clip_common.append_lines(tmp_path / "x", ["a"])
    lock.close()


class FullDisk:
    """append_lines, das für bestimmte Dateien "Platte voll" meldet, bis free gesetzt ist."""

    def __init__(self, module, *names):
        self.real, self.names, self.free = module.append_lines, names, False
        module.append_lines = self

    def __call__(self, path, rows):
        if path.name in self.names and not self.free:
            raise OSError(errno.ENOSPC, "No space left on device")
        self.real(path, rows)


@needs_ffmpeg
@pytest.mark.parametrize("name", ["done.txt", "done_v2.txt"])
def test_full_disk_does_not_end_the_watch(detect, tmp_path, clip_bytes, monkeypatch, name):
    """Befund 15"""
    (tmp_path / "yolo11m.pt").touch()
    for h in (10, 11):
        write_clip(tmp_path, f"2026-12-01_{h}-00-00", clip_bytes)
    disk, naps = FullDisk(detect, name), []

    def sleep(s):
        naps.append(s)
        disk.free = True
        if len(naps) == 2:
            raise KeyboardInterrupt
    monkeypatch.setattr(detect.time, "sleep", sleep)
    out = tmp_path / "out"
    argv = [tmp_path / "in", "--out", out, "--models", tmp_path]
    with pytest.raises(KeyboardInterrupt):
        main_of(detect, monkeypatch, *argv, "--watch", 600)
    log = (out / "detect.log").read_text(encoding="utf-8")
    assert log.count("FEHLER") == 1 and "Durchlauf abgebrochen" in log
    assert len(lines(out / "done.txt")) == 2


@needs_ffmpeg
def test_full_disk_without_watch(detect, plates_scan, tmp_path, clip_bytes, monkeypatch):
    (tmp_path / "yolo11m.pt").touch()
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    monkeypatch.setattr(plates_scan, "load_models", lambda models: None)
    for module in (detect, plates_scan):
        FullDisk(module, "done.txt")
        with pytest.raises(SystemExit, match="space|voll"):
            main_of(module, monkeypatch, tmp_path / "in", "--out", tmp_path / module.__name__, "--models", tmp_path)


def test_short_fragments_of_parked_neighbours(detect):
    """Befund 11: Bruchstücke unter 1 s."""
    n, path = merged_path(detect, fragment(1, 0, .5, .30), fragment(2, 2, 2.5, .43))
    assert n == 2 and path < 0.05
    n, path = merged_path(detect, fragment(1, 0, 0, .30), fragment(2, 2, 2, .43))        # nur Einzelbilder
    assert n == 2 and path < 0.05


def test_short_fragments_of_one_parked_car(detect):
    n, path = merged_path(detect, fragment(1, 0, .5, .30), fragment(2, 2, 2.5, .305))
    assert n == 1 and path < 0.05


def test_short_fragments_of_a_moving_car(detect):
    n, path = merged_path(detect, fragment(1, 0, .5, .20, .05), fragment(2, 1.5, 2, .35, .05))
    assert n == 1 and path > 0.1
    n, path = merged_path(detect, fragment(1, 0, .5, .20, .05), fragment(2, 1.5, 2, .32))     # hält an
    assert n == 1 and path > 0.05
    n, path = merged_path(detect, fragment(1, 0, 0, .20), fragment(2, .5, .5, .30))        # je Bild eine neue Nummer
    assert n == 1 and path > 0.05


@needs_ffmpeg
def test_plates_scan_stores_place_and_movement(plates_scan, tmp_path, clip_bytes, monkeypatch):
    monkeypatch.setattr(sys.modules["ultralytics"], "YOLO", finder((2, 1, [32, 24, 192, 192])))
    p = write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    (tmp_path / "veh").mkdir()
    plates_scan.process(p, tmp_path, None, argparse.Namespace(fps=2, models=tmp_path, min_plate_area=2, keep_area=0.02, camera="hof"))
    row, = map(json.loads, lines(tmp_path / "tracks.jsonl"))
    assert row["box"] == [.1, .1, .6, .8] and row["path"] == 0 and len(row["traj"]) == 20
    assert row["traj"][1] == [.5, .1, .1, .6, .8]


# --- Welle C ---

def plate_reader(*texts):
    """fast-alpr-Attrappe: findet in jedem Ausschnitt nebeneinander diese Kennzeichen."""
    boxes = [types.SimpleNamespace(confidence=.9, bounding_box=types.SimpleNamespace(x1=5 + 60 * i, y1=5, x2=45 + 60 * i, y2=20))
             for i in range(len(texts))]
    order = []

    def read(img):
        order.append(1)
        return types.SimpleNamespace(text=texts[(len(order) - 1) % len(texts)], confidence=[.9])
    return types.SimpleNamespace(detector=types.SimpleNamespace(predict=lambda crop: boxes),
                                 ocr=types.SimpleNamespace(predict=read))


def scan(plates_scan, tmp_path, clip_bytes, monkeypatch, box, *texts):
    monkeypatch.setattr(sys.modules["ultralytics"], "YOLO", finder((2, 1, box)))
    p = write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    for d in ("veh", "plates"):
        (tmp_path / d).mkdir(exist_ok=True)
    plates_scan.process(p, tmp_path, plate_reader(*texts), argparse.Namespace(
        fps=2, models=tmp_path, min_plate_area=0.008, keep_area=0.02, camera="hof"))
    return [json.loads(x) for x in lines(tmp_path / "tracks.jsonl")], sorted(p.name for p in (tmp_path / "plates").iterdir())


@needs_ffmpeg
def test_two_plates_in_one_frame(plates_scan, tmp_path, clip_bytes, monkeypatch):
    """Runde 2, Befund 21"""
    (row,), files = scan(plates_scan, tmp_path, clip_bytes, monkeypatch, [10, 10, 200, 200], "AAA111", "BBB222")
    assert len(row["reads"]) == len(files) == 40 == len({r["png"] for r in row["reads"]})
    assert [(r["text"], r["png"][-10:]) for r in row["reads"][:2]] == [("AAA111", "t000.0.png"), ("BBB222", "00.0_2.png")]
    a, b = ((tmp_path / "plates" / r["png"]).read_bytes() for r in row["reads"][:2])
    assert a != b


@needs_ffmpeg
def test_no_plate_images_without_a_row(plates_scan, tmp_path, clip_bytes, monkeypatch):
    """Runde 2, Befund 33: 1 % des Bildes, also Kennzeichen lesen, aber Spur nicht behalten."""
    assert scan(plates_scan, tmp_path, clip_bytes, monkeypatch, [10, 10, 42, 34], "AAA111") == ([], [])


@needs_ffmpeg
def test_missing_input_folder_is_reported(detect, plates_scan, tmp_path, monkeypatch, capsys):
    """Runde 2, Befund 27"""
    (tmp_path / "yolo11m.pt").touch()
    argv = [tmp_path / "in", "--out", tmp_path / "out", "--models", tmp_path]
    monkeypatch.setattr(plates_scan, "load_models", lambda models: None)
    for module in (detect, plates_scan):
        with pytest.raises(SystemExit) as e:
            main_of(module, monkeypatch, *argv)
        assert e.value.code == 1 and "nicht gefunden" in capsys.readouterr().out
    naps = []

    def sleep(s):
        naps.append(s)
        if len(naps) == 4:
            raise KeyboardInterrupt
    monkeypatch.setattr(detect.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        main_of(detect, monkeypatch, *argv, "--watch", 600)
    assert capsys.readouterr().out.count("nicht gefunden") == 1         # nicht bei jedem Durchlauf


@needs_ffmpeg
def test_redo_with_more_classes(detect, tmp_path, clip_bytes, capsys):
    """Runde 2, Befund 28"""
    write_clip(tmp_path, "2026-12-01_10-00-00", clip_bytes)
    detect.YOLO = finder((0, 1, [10, 10, 100, 200]))
    assert run(detect, tmp_path, classes=[0]) == 1
    redo = [run(detect, tmp_path, redo_persons=True, classes=c) for c in ([0], [0, 1, 3], [0, 1, 3], [0], [0, 1, 2, 3, 5, 7])]
    assert redo == [0, 1, 0, 0, 1]
    (tmp_path / "out/done_v2.txt").write_text("2026-12-01/2026-12-01_10-00-00.mp4\n")
    capsys.readouterr()
    assert run(detect, tmp_path, redo_persons=True) == 0 and "1 Clip(s) bleiben ausgelassen" in capsys.readouterr().out


@pytest.mark.parametrize("file", ["reolink-downloader.py", "fetch_clips.py", "detect.py", "viewer.py"])
def test_config_encodings(tmp_path, monkeypatch, file):
    """Runde 2, Befund 30"""
    monkeypatch.setattr("locale.getpreferredencoding", lambda *a: "cp1252")
    m = load("config_reader", file)
    f = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH" if hasattr(m, "CONFIG_PATH") else "CONFIG_FILE", f)
    for encoding in ("utf-8", "utf-8-sig", "cp1252"):
        f.write_text('{"cameras": [{"name": "Süd"}]}', encoding=encoding)
        assert m.load_config()["cameras"][0]["name"] == "Süd"
    f.write_text("{,}")
    with pytest.raises(SystemExit, match="config.json"):
        m.load_config()


@pytest.mark.parametrize("file", ["plates_scan.py", "camsettings.py", "cleanup.py"])
def test_config_with_bom(tmp_path, monkeypatch, file):
    m = load("config_reader", file)
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"username": "u", "output_dir": str(tmp_path / "fehlt"), "cameras": []}), encoding="utf-8-sig")
    monkeypatch.setattr(m, "CONFIG_FILE", f)
    argv = ["--older-than", 9, "--what", "videos"] if file == "cleanup.py" else ["--camera", "nichtda"]
    with pytest.raises(SystemExit, match="nichtda|nicht gefunden"):         # gelesen, erst danach Schluss
        main_of(m, monkeypatch, *argv)
