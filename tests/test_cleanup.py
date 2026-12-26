import json
import os
import subprocess
from datetime import date, timedelta

import pytest

from conftest import load, main_track, track

OLD, NEW = (f"{date.today() - timedelta(days=d):%Y-%m-%d}" for d in (100, 3))


@pytest.fixture
def data(tmp_path, viewer):
    """Künstlicher Ausgabeordner mit je einem alten und einem neuen Clip."""
    root = tmp_path
    det = root / "detections"
    for day in (OLD, NEW):
        clip = f"{day}_10-00-00"
        for folder in ("garage2_192.0.2.1", "garage2_sub_192.0.2.1"):
            d = root / folder / day
            d.mkdir(parents=True)
            (d / f"{clip}.mp4").write_bytes(b"x")
            (d / "Urlaub.mp4").write_bytes(b"x")
        for f in (f"garage2/crops/{day}_{clip}_person1.jpg", f"garage2/crops/{day}_{clip}_car2_v2.jpg",
                  f"garage2/crops/eigenes_{day}.jpg", f"plates/veh/{clip}_tr1.jpg", f"plates/plates/{clip}_tr1_t001.5.png",
                  f"plates/veh/garage2_{clip}_tr1.jpg"):
            (det / f).parent.mkdir(exist_ok=True)
            (det / f).write_bytes(b"x")
        viewer.events([track(clip, "person", 1, 0, 5)], "a")
        viewer.plates([main_track(clip, 1, 0, 5, "DDD444")], "a")
        viewer.write("garage2/done.txt", [f"{day}/{clip}.mp4"], "a")
        viewer.write("garage2/done_v2.txt", [f"{day}/{clip}.mp4\tperson"], "a")
        viewer.write("plates/done.txt", [f"{clip}.mp4"], "a")
        assert viewer.label(f"garage2/{clip}/person/1", cls="fp").status_code == 200
    viewer.write("garage2/events.jsonl", ['{"abgeschnitten'], "a")
    return root


@pytest.fixture
def cleanup(data, monkeypatch, viewer):
    m = load("cleanup_under_test", "cleanup.py")
    m.CONFIG_FILE = data / "config.json"
    m.CONFIG_FILE.write_text(json.dumps({"cameras": viewer.m.CFG["config"]["cameras"], "output_dir": str(data)}))

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["cleanup.py", *argv])
        with pytest.raises(SystemExit) as e:
            m.main()
        return e.value.code
    return run


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and not p.name.startswith("labels.db")}


ALL = "videos,events,plates,labels"


def test_dry_run_changes_nothing(cleanup, data, viewer, capsys):
    before, labels = snapshot(data), viewer.db()
    assert cleanup("--older-than", "30", "--what", ALL) == 0
    assert snapshot(data) == before and viewer.db() == labels
    out = capsys.readouterr().out
    assert "Probelauf" in out and "zu löschen" in out and "gelöscht (" not in out


def test_there_is_no_default(cleanup):
    assert cleanup() == 2 and cleanup("--what", ALL) == 2 and cleanup("--older-than", "30") == 2
    assert cleanup("--older-than", "0", "--what", ALL) == 2


def test_delete_everything_old(cleanup, data, viewer):
    assert cleanup("--older-than", "30", "--what", ALL, "--delete") == 0
    left = {k.replace("\\", "/") for k in snapshot(data) if OLD in k}
    assert left == {f"garage2_192.0.2.1/{OLD}/Urlaub.mp4", f"garage2_sub_192.0.2.1/{OLD}/Urlaub.mp4",
                    f"detections/garage2/crops/eigenes_{OLD}.jpg"}
    det = data / "detections"
    for f in ("garage2/events.jsonl", "garage2/done.txt", "garage2/done_v2.txt", "plates/tracks.jsonl", "plates/done.txt"):
        text = (det / f).read_text(encoding="utf-8")
        assert OLD not in text and NEW in text
    assert '{"abgeschnitten' in (det / "garage2/events.jsonl").read_text()
    assert list(viewer.db()) == [f"garage2/{NEW}_10-00-00/person/1"]
    assert (data / "garage2_192.0.2.1" / NEW / f"{NEW}_10-00-00.mp4").exists()


def test_done_entries_stay_while_the_clip_exists(cleanup, data, viewer):
    cleanup("--older-than", "30", "--what", "events,plates", "--delete")
    assert OLD in (data / "detections/garage2/done.txt").read_text()
    assert OLD in (data / "detections/plates/done.txt").read_text()
    assert len(viewer.db()) == 2                 # Korrekturen nur mit "labels"


def test_links_are_not_followed(cleanup, data, tmp_path_factory):
    outside = tmp_path_factory.mktemp("fremd")
    clip = outside / f"{OLD}_11-00-00.mp4"
    clip.write_bytes(b"x")
    link = data / "garage2_192.0.2.1" / f"{date.today() - timedelta(days=101):%Y-%m-%d}"
    camera = data / "hof_192.0.2.2"
    (outside / OLD).mkdir()
    (outside / OLD / clip.name).write_bytes(b"x")
    for a, b in ((link, outside), (camera, outside)):
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(a), str(b)], check=True, capture_output=True)
        else:
            a.symlink_to(b, target_is_directory=True)
    (outside / f"{link.name}_11-00-00.mp4").write_bytes(b"x")
    try:
        cleanup("--older-than", "30", "--what", "videos", "--delete")
        assert len(list(outside.rglob("*.mp4"))) == 3
    finally:
        for a in (link, camera):
            os.rmdir(a) if os.name == "nt" else a.unlink()


def test_running_detection_is_respected(cleanup, data):
    from clip_common import lock_folder
    lock = lock_folder(data / "detections/garage2", "detect")
    before = snapshot(data / "detections/garage2/crops")
    assert cleanup("--older-than", "30", "--what", "events", "--delete") == 1
    assert snapshot(data / "detections/garage2/crops") == before
    lock.close()
