import argparse
import json
import subprocess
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
    assert lines(tmp_path / "out/done.txt") == ["2026-12-01/2026-12-01_10-00-00.mp4"]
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
    assert lines(tmp_path / "out/done_v2.txt") == [f"{key}\tperson,bike"]
    assert detect.read_done(tmp_path / "out/done_v2.txt") == {key}


def test_old_done_v2_is_still_read(detect, tmp_path):
    f = tmp_path / "done_v2.txt"
    f.write_text("2026-12-01/a.mp4\n2026-12-01/b.mp4\tperson\n")
    assert detect.read_done(f) == {"2026-12-01/a.mp4", "2026-12-01/b.mp4"}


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
