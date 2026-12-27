import gc
import json
import os
import shutil
import sqlite3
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
    run.module = m
    return run


def link(a, b):
    """Junction bzw. symbolischer Link a -> b."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(a), str(b)], check=True, capture_output=True)
    else:
        a.symlink_to(b, target_is_directory=True)


def unlink(a):
    os.rmdir(a) if os.name == "nt" else a.unlink()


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
    day = data / "garage2_192.0.2.1" / f"{date.today() - timedelta(days=101):%Y-%m-%d}"
    camera = data / "hof_192.0.2.2"
    (outside / OLD).mkdir()
    (outside / OLD / clip.name).write_bytes(b"x")
    for a, b in ((day, outside), (camera, outside)):
        link(a, b)
    (outside / f"{day.name}_11-00-00.mp4").write_bytes(b"x")
    try:
        assert cleanup("--older-than", "30", "--what", "videos", "--delete") == 1
        assert len(list(outside.rglob("*.mp4"))) == 3
    finally:
        unlink(day), unlink(camera)


def test_running_detection_is_respected(cleanup, data):
    from clip_common import lock_folder
    lock = lock_folder(data / "detections/garage2", "detect")
    before = snapshot(data / "detections/garage2/crops")
    assert cleanup("--older-than", "30", "--what", "events", "--delete") == 1
    assert snapshot(data / "detections/garage2/crops") == before
    lock.close()


# --- Runde 2 ---

def both(cleanup, capsys, *argv):
    """Probelauf und --delete müssen dasselbe ankündigen bzw. tun: (Rückgabecode, Ausgabe von --delete)."""
    capsys.readouterr()
    results = []
    for extra in ((), ("--delete",)):
        rc = cleanup("--older-than", "30", *argv, *extra)
        out = capsys.readouterr().out
        lines = [x.replace("zu löschen", "gelöscht").replace("sind", "waren") for x in out.splitlines()[1:]]
        results.append((rc, [x for x in lines if not x.startswith("Zum Löschen")]))
    assert results[0] == results[1]
    return results[1][0], "\n".join(results[1][1])


def text(data, name):
    return (data / "detections" / name).read_text(encoding="utf-8")


def test_done_entries_stay_if_the_camera_folder_is_a_link(cleanup, data, tmp_path_factory, capsys):
    """Befund 2: Kameraordner per Junction auf einer anderen Platte."""
    other, folders = tmp_path_factory.mktemp("platte2"), [data / "garage2_sub_192.0.2.1", data / "garage2_192.0.2.1"]
    for d in folders:
        shutil.move(str(d), str(other / d.name))
        link(d, other / d.name)
    try:
        rc, out = both(cleanup, capsys, "--what", "events,plates")
    finally:
        for d in folders:
            unlink(d)
    assert rc == 1 and "Verknüpfung" in out
    assert OLD not in text(data, "garage2/events.jsonl")
    for name in ("garage2/done.txt", "garage2/done_v2.txt", "plates/done.txt"):
        assert OLD in text(data, name)


@pytest.mark.parametrize("case", ["fehlt", "leer", "neue Adresse", "neue Adresse, neuer Ordner"])
def test_done_entries_stay_if_the_camera_folder_is_missing(cleanup, data, capsys, case):
    """Befund 2: Platte nicht eingehängt oder Kamera mit neuer IP."""
    folder = data / "garage2_sub_192.0.2.1"
    if case.startswith("neue"):
        config = json.loads(cleanup.module.CONFIG_FILE.read_text())
        config["cameras"][0]["host"] = "192.0.2.50"
        cleanup.module.CONFIG_FILE.write_text(json.dumps(config))
        if case.endswith("Ordner"):
            (data / "garage2_sub_192.0.2.50" / NEW).mkdir(parents=True)
    else:
        folder.rename(data / "ausgehängt")
        if case == "leer":
            folder.mkdir()
    rc, out = both(cleanup, capsys, "--what", "events")
    assert OLD in text(data, "garage2/done.txt") and OLD in text(data, "garage2/done_v2.txt")
    if not case.endswith("Ordner"):             # sonst gibt es keinen Zweifel: der Clip liegt noch im alten Ordner
        assert rc == 1 and "Einträge in" in out


def test_done_entries_of_deleted_clips_go(cleanup, data):
    (data / "garage2_sub_192.0.2.1" / OLD / f"{OLD}_10-00-00.mp4").unlink()
    assert cleanup("--older-than", "30", "--what", "events", "--delete") == 0
    assert OLD not in text(data, "garage2/done.txt")


def test_done_entries_with_size_and_time(cleanup, data, viewer):
    at = "2026-12-01T10:00:00.000"
    clip = f"{OLD}_12-00-00.mp4"
    viewer.write("garage2/done.txt", [f"{OLD}/{clip}\t1234"], "a")
    viewer.write("plates/done.txt", [f"{clip}\tgarage2\t1234\t{at}", f"{clip}\t\t1234\t{at}",
                                     f"{clip}\tfrüher\t1234\t{at}"], "a")
    assert cleanup("--older-than", "30", "--what", "events,plates", "--delete") == 0
    assert clip not in text(data, "garage2/done.txt")
    assert [x for x in text(data, "plates/done.txt").splitlines() if clip in x] == [f"{clip}\tfrüher\t1234\t{at}"]


@pytest.fixture
def removed_camera(data, viewer):
    """Daten der Kamera "alt", die nicht (mehr) in config.json steht."""
    clip, det = f"{OLD}_12-00-00", data / "detections"
    viewer.plates([main_track(clip, 1, 0, 5, "FREMD1", camera="alt")], "a")
    (det / "alt/crops").mkdir(parents=True)
    viewer.events([track(clip, "person", 1, 0, 5)], camera="alt")
    (data / "alt_192.0.2.9" / OLD).mkdir(parents=True)
    files = [det / f"plates/veh/alt_{clip}_tr1.jpg", det / f"plates/plates/alt_{clip}_tr1_t001.5.png",
             det / f"alt/crops/{OLD}_{clip}_person1_v2.jpg", data / "alt_192.0.2.9" / OLD / f"{clip}.mp4"]
    for f in files:
        f.write_bytes(b"x")
    return files


def test_data_of_a_removed_camera_is_named(cleanup, data, removed_camera, capsys):
    """Befund 7: alles bleibt zusammen liegen und wird genannt."""
    rc, out = both(cleanup, capsys, "--what", ALL)
    assert rc == 1
    assert all(f.exists() for f in removed_camera) and "FREMD1" in text(data, "plates/tracks.jsonl")
    assert "Kennzeichendaten der Kamera alt: 3" in out and "Erkennungsdaten der Kamera alt: 2" in out
    assert "Ordner alt_192.0.2.9: 1 alte Clip(s)" in out
    # der genannte Weg: Kamera zusätzlich eintragen; von ihr bliebe nichts übrig, das ist eigens zu bestätigen
    config = json.loads(cleanup.module.CONFIG_FILE.read_text())
    config["cameras"].append({"name": "alt", "host": "192.0.2.9"})
    cleanup.module.CONFIG_FILE.write_text(json.dumps(config))
    assert cleanup("--older-than", "30", "--what", ALL, "--delete") == 1 and all(f.exists() for f in removed_camera)
    assert cleanup("--older-than", "30", "--what", ALL, "--delete", "--allow-empty") == 0
    assert not any(f.exists() for f in removed_camera) and "FREMD1" not in text(data, "plates/tracks.jsonl")


def test_clips_under_an_old_address_are_named(cleanup, data, capsys):
    """Befund 7: nach einem IP-Wechsel; auch über einen zweiten Eintrag mit der alten Adresse löschbar."""
    config = json.loads(cleanup.module.CONFIG_FILE.read_text())
    config["cameras"].append({**config["cameras"][0], "host": "192.0.2.50"})
    del config["cameras"][0]
    cleanup.module.CONFIG_FILE.write_text(json.dumps(config))
    (data / "garage2_192.0.2.50" / NEW).mkdir(parents=True)
    rc, out = both(cleanup, capsys, "--what", "videos")
    assert rc == 1 and "Ordner garage2_192.0.2.1: 1 alte Clip(s), andere Adresse" in out
    config["cameras"].append({"name": "garage2", "host": "192.0.2.1"})
    cleanup.module.CONFIG_FILE.write_text(json.dumps(config))
    assert both(cleanup, capsys, "--what", "videos")[0] == 0
    assert not list(data.glob(f"garage2_*/{OLD}/{OLD}*.mp4"))


def test_copies_and_parts_are_mentioned(cleanup, data, capsys):
    d = data / "garage2_sub_192.0.2.1" / OLD
    (d / f"{OLD}_10-00-00 - Kopie.mp4").write_bytes(b"x")
    (d / f"{OLD}_11-00-00.part").write_bytes(b"x")
    rc, out = both(cleanup, capsys, "--what", "videos")
    assert rc == 0 and "3 andere Datei(en)" in out and len(list(d.iterdir())) == 3


@pytest.fixture
def future(cleanup, monkeypatch):
    class Wrong(date):
        @classmethod
        def today(cls):
            return date(2099, 1, 1)
    monkeypatch.setattr(cleanup.module, "date", Wrong)


def test_wrong_clock_deletes_nothing(cleanup, data, viewer, future, capsys):
    """Befund 8: die Uhr geht vor, oder die Kamera ist lange aus."""
    before, labels = snapshot(data), viewer.db()
    rc, out = both(cleanup, capsys, "--what", ALL)
    left = snapshot(data)
    assert rc == 1 and {k: v for k, v in left.items() if not k.endswith(".lock")} == before and viewer.db() == labels
    assert "2099-01-01" in out and "Uhr dieses PCs vor" in out and "lange nichts aufgenommen" in out


def test_everything_may_go_if_confirmed(cleanup, data, viewer, future):
    assert cleanup("--older-than", "30", "--what", ALL, "--delete", "--allow-empty") == 0
    assert not list(data.glob("garage2_*/*/2*.mp4")) and viewer.db() == {}


def test_only_one_stream_may_become_empty(cleanup, data):
    """Main-Clips wurden nur früher einmal geladen, der Sub-Stream läuft weiter: kein Grund zur Vorsicht."""
    (data / "garage2_192.0.2.1" / NEW / f"{NEW}_10-00-00.mp4").unlink()
    assert cleanup("--older-than", "30", "--what", "videos", "--delete") == 0
    assert not list(data.glob("garage2_192*/*/2*.mp4"))


def test_detections_on_another_disk(cleanup, data, tmp_path_factory, capsys):
    """Befund 9: detections ist eine Verknüpfung."""
    other = tmp_path_factory.mktemp("platte3") / "d"
    gc.collect()            # offene Verbindung zu labels.db
    shutil.move(str(data / "detections"), str(other))
    link(data / "detections", other)
    try:
        rc, out = both(cleanup, capsys, "--what", "events,plates,labels")
    finally:
        unlink(data / "detections")
    assert rc == 1 and "detections: Verknüpfung" in out
    assert OLD in (other / "plates/tracks.jsonl").read_text()


@pytest.mark.parametrize("name", ["garage2", "garage2/crops", "plates", "plates/veh"])
def test_linked_folders_inside_detections(cleanup, data, tmp_path_factory, capsys, name):
    other = tmp_path_factory.mktemp("platte4") / "d"
    d = data / "detections" / name
    shutil.move(str(d), str(other))
    link(d, other)
    before = snapshot(other)
    try:
        rc, out = both(cleanup, capsys, "--what", "events,plates")
    finally:
        unlink(d)
    assert rc == 1 and "Verknüpfung" in out and snapshot(other) == before


def test_dry_run_notices_a_running_detection(cleanup, data, capsys):
    from clip_common import lock_folder
    lock = lock_folder(data / "detections/garage2", "redo")
    rc, out = both(cleanup, capsys, "--what", "events")
    lock.close()
    assert rc == 1 and "läuft gerade eine Auswertung" in out and OLD in text(data, "garage2/events.jsonl")


def shift_sub(data, seconds=2):
    """Der Main-Clip beginnt etwas später als der Sub-Clip."""
    f = data / f"garage2_192.0.2.1/{OLD}/{OLD}_10-00-00.mp4"
    f.rename(f.with_name(f"{OLD}_10-00-{seconds:02}.mp4"))


@pytest.mark.parametrize("change", [{"cls": ""}, {"cls": "car"}, {"cls": "", "plate": "AAA111"}])
def test_confirmed_clips_stay_with_their_data(cleanup, data, viewer, capsys, change):
    """Befund 22, vom Nutzer entschieden"""
    assert viewer.label(f"garage2/{OLD}_10-00-00/person/1", **change).status_code == 200
    shift_sub(data)
    other = data / f"garage2_sub_192.0.2.1/{OLD}/{OLD}_10-00-30.mp4"
    other.write_bytes(b"x")
    before = snapshot(data)
    rc, out = both(cleanup, capsys, "--what", "videos,events,plates")
    assert rc == 0 and "deshalb behalten: 1 Clip(s), der älteste vom " + OLD in out
    after = {k: v for k, v in snapshot(data).items() if not k.endswith(".lock")}
    assert after == {k: v for k, v in before.items() if other.name not in k}


def test_false_alarms_are_not_kept(cleanup, data, capsys):
    rc, out = both(cleanup, capsys, "--what", "videos")
    assert rc == 0 and "behalten" not in out and not list(data.glob(f"garage2_*/{OLD}/2*.mp4"))


def test_confirmed_clips_go_together_with_labels(cleanup, data, viewer):
    viewer.label(f"garage2/{OLD}_10-00-00/person/1", cls="")
    assert cleanup("--older-than", "30", "--what", ALL, "--delete") == 0
    assert not list(data.glob(f"garage2_*/{OLD}/2*.mp4")) and list(viewer.db()) == [f"garage2/{NEW}_10-00-00/person/1"]


@pytest.mark.parametrize("what", ["videos,events,plates", ALL])
def test_nothing_is_deleted_without_the_labels(cleanup, data, viewer, capsys, what):
    viewer.db()
    gc.collect()
    (data / "detections/labels.db").write_bytes(b"kaputt" * 500)
    before = snapshot(data)
    rc, out = both(cleanup, capsys, "--what", what)
    assert rc == 1 and "alles: detections/labels.db nicht lesbar" in out and snapshot(data) == before


def test_labels_are_read_through_a_link(cleanup, data, viewer, tmp_path_factory, capsys):
    """detections auf einer anderen Platte: bestätigte Clips bleiben, ohne die Platte wird nichts gelöscht."""
    viewer.label(f"garage2/{OLD}_10-00-00/person/1", cls="")
    other = tmp_path_factory.mktemp("platte5") / "d"
    gc.collect()
    shutil.move(str(data / "detections"), str(other))
    link(data / "detections", other)
    clips = sorted(data.glob("garage2_*/*/2*.mp4"))
    try:
        rc, out = both(cleanup, capsys, "--what", "videos")
        assert rc == 0 and "behalten: 1 Clip(s)" in out and sorted(data.glob("garage2_*/*/2*.mp4")) == clips
        other.rename(other.with_name("weg"))
        rc, out = both(cleanup, capsys, "--what", "videos")
        assert rc == 1 and "labels.db nicht lesbar" in out and sorted(data.glob("garage2_*/*/2*.mp4")) == clips
    finally:
        unlink(data / "detections")


def test_label_database_on_a_network_share(cleanup, monkeypatch):
    """Befund 23: nur die Adresse prüfen, kein Netzzugriff."""
    from pathlib import PureWindowsPath
    seen = []
    monkeypatch.setattr(cleanup.module.sqlite3, "connect", lambda address, **k: seen.append(address))
    c = object.__new__(cleanup.module.Cleanup)
    for det in ("\\\\server\\freigabe\\Süd #1", "C:\\x"):
        c.det = PureWindowsPath(det)
        c.open_labels("ro")
    # Zwischen "file://" und dem nächsten "/" darf kein Rechnername stehen, sonst "invalid uri authority"
    assert seen == ["file:////server/freigabe/S%C3%BCd%20%231/labels.db?mode=ro", "file:///C:/x/labels.db?mode=ro"]


def test_unreadable_label_database(cleanup, data, monkeypatch, capsys):
    def connect(*a, **k):
        raise sqlite3.OperationalError("invalid uri authority")
    monkeypatch.setattr(cleanup.module.sqlite3, "connect", connect)
    rc, out = both(cleanup, capsys, "--what", "labels")
    assert rc == 1 and "labels.db nicht lesbar" in out


def test_second_plate_of_one_frame_is_deleted(cleanup, data):
    """Befund 21"""
    files = [data / f"detections/plates/plates/{x}{OLD}_10-00-00_tr1_t001.5_2.png" for x in ("", "garage2_")]
    for f in files:
        f.write_bytes(b"x")
    assert cleanup("--older-than", "30", "--what", "plates", "--delete") == 0
    assert not any(f.exists() for f in files)
