"""Drittes Review, Welle A. Nur künstliche Aufnahmen und lokale Attrappen."""

import asyncio
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import cleanup
import clip_common
from conftest import SRC, Viewer, Vod, load, main_track, track

OLD, NEW = "2026-01-03_10-00-00", "2026-07-01_10-00-00"
FILE = OLD + ".mp4"
REL = OLD[:10] + "/" + FILE
KEY = f"garage2/{OLD}/person/1"
TIMES = [f"2026-01-0{i}T10:00:00.001" for i in (4, 5, 6)]
SUB = "garage2_sub_192.0.2.1"


def video(root, clip=OLD, folder=SUB, data=b"test"):
    path = root / folder / clip[:10] / (clip + ".mp4")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def job(v, delete=True, **options):
    return cleanup.Cleanup(v.root, v.m.CFG["config"]["cameras"], "2026-06-01", delete, **options)


def archive(v):
    v.events([track(OLD, "person", 1, 1, 4)])
    video(v.root, NEW)
    return video(v.root)


@pytest.mark.parametrize("collision", [False, True])
def test_01_camera_names(viewer, collision, capsys):
    p = archive(viewer)
    assert viewer.label(KEY, cls="person").status_code == 200
    cams = viewer.m.CFG["config"]["cameras"]
    if collision:
        cams.append(dict(cams[0], name="garage2_sub", channel=1))
    else:
        cams[0]["name"] = "Garage2"
    for delete in (False, True):
        assert job(viewer, delete).run(["videos", "events"]) == int(collision)
        assert p.exists() and KEY in viewer.tracks()
        assert ("mehrdeutig" if collision else "behalten: 1") in capsys.readouterr().out


@pytest.mark.parametrize("external", [False, True])
def test_02_other_database(tmp_path, capsys, external):
    v = Viewer(load("other_viewer", "viewer.py"), tmp_path / "archiv")
    v.root = v.m.CFG["output_dir"] = tmp_path / "output" if external else tmp_path
    p = archive(v)
    assert v.label(KEY, cls="person").status_code == 200
    for delete in (False, True):
        assert job(v, delete).run(["videos"]) == 1
        assert p.exists() and "--det-dir" in capsys.readouterr().out
        assert job(v, delete, det_dir=v.det).run(["videos", "events"]) == 0
        assert p.exists() and str(v.det / "labels.db") in capsys.readouterr().out


def test_02_old_viewer_without_registration(tmp_path):
    v = Viewer(load("old_location", "viewer.py"), tmp_path / "archiv")
    v.events([track(OLD, "person", 1, 1, 4)])
    assert v.label(KEY, cls="person").status_code == 200
    v.root = tmp_path
    p = video(v.root)
    video(v.root, NEW)
    for delete in (False, True):
        assert job(v, delete).run(["videos"]) == 1 and p.exists()
        assert job(v, delete, det_dir=v.det).run(["videos"]) == 0 and p.exists()


def test_03_read_again(viewer):
    p = archive(viewer)
    run = job(viewer)
    assert viewer.label(KEY, cls="person").status_code == 200
    assert run.run(["videos", "events"]) == 0
    assert p.exists() and KEY in viewer.tracks()


def test_03_exclusion_and_release_on_abort(viewer):
    p = archive(viewer)
    run = job(viewer)

    def interrupted():
        assert viewer.label(KEY, cls="person").status_code == 409
        assert not viewer.db()
        raise KeyboardInterrupt
    run.videos = interrupted
    with pytest.raises(KeyboardInterrupt):
        run.run(["videos"])
    assert viewer.label(KEY, cls="person").status_code == 200
    assert job(viewer).run(["videos"]) == 0 and p.exists()


def test_03_separate_process(viewer):
    archive(viewer)
    script = """
import os, sys
from pathlib import Path
from cleanup import Cleanup
def interrupt():
    print("bereit", flush=True)
    sys.stdin.readline()
    os._exit(7)
task = Cleanup(Path(sys.argv[1]), [], "2026-06-01", True)
task.videos = interrupt
task.run(["videos"])
"""
    with subprocess.Popen([sys.executable, "-c", script, str(viewer.root)], cwd=SRC,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            assert any(line.strip() == b"bereit" for line in proc.stdout)
            assert viewer.label(KEY, cls="person").status_code == 409
        finally:
            proc.communicate(b"stop\n", timeout=10)
        assert proc.returncode == 7
    assert viewer.label(KEY, cls="person").status_code == 200


@pytest.mark.parametrize("field,value", [("video", "2026-01-"), ("video", NEW), ("camera", "hof"),
                                         ("key", "kaputt"), ("cls", "f")])
def test_04_bad_label(viewer, field, value, capsys):
    p = archive(viewer)
    assert viewer.label(KEY, cls="person").status_code == 200
    with viewer.m.db() as con:
        con.execute(f"UPDATE labels SET {field} = ?", (value,))
    for delete in (False, True):
        assert job(viewer, delete).run(["videos", "events"]) == 1
        assert "Zeile 1" in capsys.readouterr().out and p.exists()


@pytest.mark.parametrize("clip,data", [(NEW, b""), ("2026-06-31_00-00-00", b"x"), ("2026-07-01_25-00-00", b"x")])
def test_05_invalid_newest(viewer, clip, data):
    p = video(viewer.root)
    video(viewer.root, clip, data=data)
    for delete in (False, True):
        assert job(viewer, delete).run(["videos"]) == 1 and p.exists()


def legacy_plate(v):
    v.plates([main_track(OLD, 1, 1, 4, "ABC123")])
    p = v.det / "plates" / "veh" / f"{OLD}_tr1.jpg"
    p.parent.mkdir()
    p.write_bytes(b"x")
    return p


@pytest.mark.parametrize("removed", [False, True])
def test_06_legacy_plate(viewer, removed):
    p = legacy_plate(viewer)
    viewer.write("plates/done.txt", [FILE])
    video(viewer.root, NEW, "hof_192.0.2.2")
    if removed:
        viewer.m.CFG["config"]["cameras"].pop(0)
    for delete in (False, True):
        assert job(viewer, delete).run(["plates"]) == 1
        assert p.exists() and viewer.track_list()
        assert FILE in (viewer.det / "plates/done.txt").read_text()


def test_06_explicit_plate_camera(viewer):
    p = legacy_plate(viewer)
    video(viewer.root, NEW)
    (viewer.root / ".viewer.json").unlink(missing_ok=True)
    viewer.m.CFG["plates_camera"] = "hof"
    viewer.m.init_db()
    assert job(viewer).run(["plates"]) == 1 and p.exists()
    assert job(viewer, plates_camera="hof").run(["plates"]) == 1 and p.exists()
    video(viewer.root, NEW, "hof_192.0.2.2")
    assert job(viewer, plates_camera="hof").run(["plates"]) == 0 and not p.exists()


@pytest.mark.parametrize("registered", [False, True])
def test_06_normal_archive(viewer, registered):
    if not registered:
        import gc
        gc.collect()
        (viewer.root / ".viewer.json").unlink(missing_ok=True)
        (viewer.det / "labels.db").unlink()
    p = legacy_plate(viewer)
    old, new = [], []
    for c in viewer.m.CFG["config"]["cameras"]:
        for sub in ("", "_sub"):
            folder = f"{c['name']}{sub}_{c['host']}"
            old.append(video(viewer.root, OLD, folder))
            new.append(video(viewer.root, NEW, folder))
        viewer.events([track(OLD, "person", 1, 1, 4)], camera=c["name"])
    for delete in (False, True):
        assert job(viewer, delete).run(["videos", "events", "plates"]) == 0
        assert all(x.exists() != delete for x in old + [p]) and all(x.exists() for x in new)
        assert bool((viewer.det / "plates/tracks.jsonl").read_text()) != delete
        assert all(bool((viewer.det / c["name"] / "events.jsonl").read_text()) != delete
                   for c in viewer.m.CFG["config"]["cameras"])


DAY = datetime(2026, 10, 25)
START = DAY.replace(hour=2, minute=30)
CAM = {"name": "c1", "host": "h1"}


def run_loader(m, root):
    if hasattr(m, "fetch"):
        return asyncio.run(m.fetch(CAM, "u", root, "sub", DAY, DAY, None, "alle"))
    problems = []
    asyncio.run(m.download_camera(CAM, "u", "p", DAY, DAY.replace(hour=23), root, "sub", False, problems))
    return len(problems)


@pytest.mark.parametrize("first", ["fetcher", "downloader"])
@pytest.mark.parametrize("partial", [False, True])
def test_07_resume(first, partial, request, camera, tmp_path):
    a = Vod(START, b"A"*5, "a", size=10 if partial else 5)
    b = Vod(START, b"B"*5, "b")
    camera.vods["h1"] = [a, Vod(START, [OSError("Aus")], "b", size=5)] if partial else [a]
    assert bool(run_loader(request.getfixturevalue(first), tmp_path)) == partial
    camera.vods["h1"] = [b, Vod(START, b"A"*10, "a")] if partial else [b]
    other = "downloader" if first == "fetcher" else "fetcher"
    assert run_loader(request.getfixturevalue(other), tmp_path) == 0
    assert sorted(p.read_bytes() for p in tmp_path.rglob("*.mp4")) == [b"A"*(10 if partial else 5), b"B"*5]


@pytest.mark.parametrize("ambiguous", [False, True])
def test_07_legacy(fetcher, camera, tmp_path, ambiguous):
    p = video(tmp_path, "2026-10-25_02-30-00", "c1_sub_h1")
    camera.vods["h1"] = [Vod(START, b"aaaa", "a")]
    if ambiguous:
        camera.vods["h1"].append(Vod(START, b"bbbb", "b"))
    for _ in range(2):
        assert run_loader(fetcher, tmp_path) == 0
    assert p.read_bytes() == b"test"
    assert sum(x[0] == "download" for x in camera.log) == (2 if ambiguous else 0)


def test_07_parallel_cameras(downloader, camera, tmp_path):
    cameras = [CAM, {"name": "c2", "host": "h2"}]
    problems = []

    async def both():
        return await asyncio.gather(*(downloader.download_camera(
            c, "u", "p", DAY, DAY.replace(hour=23), tmp_path, "sub", False, problems) for c in cameras))

    for name in ("a", "b"):
        for c in cameras:
            camera.vods[c["host"]] = [Vod(START, (c["name"] + name).encode(), name)]
        assert asyncio.run(both()) == [1, 1]
    assert asyncio.run(both()) == [0, 0] and not problems
    for c in cameras:
        folder = tmp_path / f"{c['name']}_sub_{c['host']}"
        assert sorted(p.read_bytes() for p in folder.rglob("*.mp4")) == [
            (c["name"] + name).encode() for name in ("a", "b")]


def test_07_reserved_before_transfer(tmp_path):
    a, b = Vod(START, b"aaaa", "a"), Vod(START, b"bbbb", "b")
    (_, first), = clip_common.clip_files([a], tmp_path)
    (_, second), = clip_common.clip_files([b], tmp_path)
    assert first != second
    assert clip_common.clip_files([b, a], tmp_path) == [(b, second), (a, first)]


@pytest.mark.parametrize("loader", ["fetcher", "downloader"])
@pytest.mark.parametrize("timeout", [True, False])
def test_08_requery(request, loader, clock, camera, tmp_path, timeout):
    m = request.getfixturevalue(loader)
    clock(m, START + timedelta(seconds=12))
    camera.vods["h1"] = [Vod(START, b"aaaa", "a")]

    def change():
        if len(camera.queries) > 1:
            if timeout:
                camera.fail_days[DAY.date()] = 99
            else:
                camera.vods["h1"] = [Vod(START, b"bbbb", "b")]
    camera.on_query = change
    assert run_loader(m, tmp_path) > 0
    assert not list(tmp_path.rglob("*.mp4"))
    if loader == "fetcher":
        status = json.loads((tmp_path / "status/c1_sub.json").read_text(encoding="utf-8"))
        day = status["days"]["2026-10-25"]
        assert status["state"] == "fehler" and "nicht geladen" in status["message"]
        assert day["failed"] == day["list_failed"] == 1 and not day["done"]


@pytest.mark.parametrize("redo", [True, False])
def test_09_sub(viewer, redo, capsys):
    detect = load("detect_review", "detect.py")
    p, out = archive(viewer), viewer.det / "garage2"
    viewer.events([track(OLD, "person", 1, 1, 4, at=TIMES[0]), track(OLD, "person", 1, 11, 14, at=TIMES[1])])
    viewer.write("garage2/done.txt", [REL + "\t4"])
    done = out / "done_v2.txt"
    done.write_text(f"{REL}\tperson\t{TIMES[0]}\n{REL}\tperson,bike,vehicle\t2026-")
    assert [t["t_first"] for t in viewer.track_list()] == [1]
    assert "Zeile 2" in capsys.readouterr().out
    args = SimpleNamespace(redo_persons=redo, classes=detect.parse_classes("all"), fps=2, models=out,
                           date_from=None, date_to=None)
    detect.process = lambda *a: (40, 1, TIMES[1])
    assert detect.run_pass(args, [p], out, None) == 1
    assert detect.run_pass(args, [p], out, None) == 0
    assert [t["t_first"] for t in viewer.track_list()] == [11]


@pytest.mark.parametrize("tail", [b"\xff\n", b"4\t2026-", b"4\t2026-01-04T10:00:00.0\n", b"4"])
def test_09_main(viewer, tail):
    scan = load("plates_review", "plates_scan.py")
    p, done = video(viewer.root), viewer.det / "plates/done.txt"
    viewer.plates([main_track(OLD, 1, 1, 4, camera="garage2", at=TIMES[0])])
    done.write_bytes(f"{FILE}\tgarage2\t".encode() + tail)
    assert scan.open_clips([p], done, "garage2") == [p]
    assert viewer.track_list()
    clip_common.append_lines(done, [NEW + ".mp4"])
    assert scan.open_clips([p], done, "garage2") == [p]
    clip_common.append_lines(done, [f"{FILE}\tgarage2\t4\t{TIMES[0]}"])
    assert not scan.open_clips([p], done, "garage2")


@pytest.mark.parametrize("name,bad", [("done.txt", b"\xff"), ("done.txt", b"-1"),
                                      ("done_v2.txt", b"person,kaputt")])
def test_09_invalid_fields(viewer, name, bad):
    detect = load("detect_bad_fields", "detect.py")
    p, out = archive(viewer), viewer.det / "garage2"
    viewer.write("garage2/done.txt", [REL + "\t4"])
    with (out / name).open("ab") as fh:
        fh.write(REL.encode() + b"\t" + bad + b"\n")
    args = SimpleNamespace(redo_persons=False, classes=detect.parse_classes("all"), fps=2, models=out,
                           date_from=None, date_to=None)
    detect.process = lambda *a: (40, 1, TIMES[1])
    assert detect.run_pass(args, [p], out, None) == 1
    assert detect.run_pass(args, [p], out, None) == 0


def test_09_cleanup_keeps_bad_line(viewer):
    video(viewer.root, NEW, "garage2_192.0.2.1")
    viewer.write("plates/done.txt", [f"{FILE}\tgarage2\t4\tx"])
    for delete in (False, True):
        assert job(viewer, delete).run(["plates"]) == 1
        assert FILE in (viewer.det / "plates/done.txt").read_text()


@pytest.mark.parametrize("when", [0, 1])
@pytest.mark.parametrize("main", [False, True])
def test_14_number_reused(viewer, monkeypatch, when, main):
    key = f"plates/{OLD}/car/1" if main else KEY

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(TIMES[when][:-3] + "900")
    monkeypatch.setattr(viewer.m, "datetime", Clock)
    for i, at in enumerate(TIMES):
        t = 1 + 10*i
        if main:
            viewer.plates([main_track(OLD, 1, t, t+3, at=at)], "a")
            viewer.write("plates/done.txt", [f"{FILE}\t\t4\t{at}"], "a")
        else:
            viewer.events([track(OLD, "person", 1, t, t+3, at=at)], "a")
            viewer.write("garage2/done_v2.txt", [f"{REL}\tperson\t{at}"], "a")
        if i == when:
            assert viewer.label(key, cls="animal").status_code == 200
        if i >= when:
            assert [x["t_first"] for x in viewer.track_list() if x["cls"] == "animal"] == [1 + 10*when]


def test_14_legacy_and_ambiguous_successor(viewer):
    with viewer.m.db() as con:
        con.execute("INSERT INTO labels VALUES (?,?,?,?,?,?,?,?,?)",
                    (KEY, "garage2", OLD, "person", "animal", None, None, None, TIMES[0]))
    viewer.events([track(OLD, "person", 1, 1, 4, at=TIMES[0]), track(OLD, "person", 2, 1, 5, at=TIMES[1]),
                   track(OLD, "person", 3, 1, 4, at=TIMES[1])])
    viewer.done_v2(f"{REL}\tperson\t{TIMES[1]}")
    assert [x["key"] for x in viewer.track_list() if x["cls"] == "animal"] == [KEY]


def test_14_keep_each_correction_and_reject_stale_save(viewer):
    p = archive(viewer)
    for i, at in enumerate(TIMES):
        viewer.events([track(OLD, "person", 1, 10*i, 10*i+3, at=at)], "a")
        viewer.write("garage2/done_v2.txt", [f"{REL}\tperson\t{at}"], "a")
        if i:
            assert viewer.label(KEY, version=TIMES[i-1], cls="fp").status_code == 409
        assert viewer.label(KEY, note=str(i)).status_code == 200
    assert [t["review"]["note"] for t in viewer.track_list()] == ["0", "1", "2"]
    first = viewer.track_list()[0]
    assert viewer.label(first["key"], version=first["version"], reset=True).status_code == 200
    assert [t["review"]["note"] for t in viewer.track_list()] == ["1", "2"]
    assert job(viewer).run(["videos"]) == 0 and p.exists()


def test_14_old_database(viewer):
    with viewer.m.db() as con:
        con.execute("DROP TRIGGER IF EXISTS label_deleted")
        con.execute("DROP TRIGGER IF EXISTS label_moved")
        con.execute("DROP TABLE IF EXISTS label_versions")
        for suffix, at, note in (("", TIMES[1], "neu"), ("@v1", TIMES[0], "alt")):
            con.execute("INSERT INTO labels VALUES (?,?,?,?,?,?,?,?,?)",
                        (KEY + suffix, "garage2", OLD, "person", "animal", None, None, note, at))
    viewer.m.init_db()
    viewer.events([track(OLD, "person", 1, 10*i, 10*i+3, at=at) for i, at in enumerate(TIMES)])
    viewer.done_v2(f"{REL}\tperson\t{TIMES[-1]}")
    assert [(t["t_first"], t["review"]["note"]) for t in viewer.track_list() if t.get("review")] == [
        (0, "alt"), (10, "neu")]


def test_0a_incomplete_list(tmp_path, capsys):
    old = video(tmp_path, NEW)
    a = Vod(datetime(2026, 7, 1, 10), b"test")
    b = Vod(a.start_time + timedelta(minutes=1))
    pending = clip_common.clip_files([a, b], old.parents[1], uncertain={a.start_time.date()})
    assert [v for v, _ in pending] == [b]
    assert NEW in capsys.readouterr().out
    assert clip_common.clip_files([a, b], old.parents[1]) == [(a, old), *pending]


def test_0b_replace_fragment(fetcher, camera, tmp_path):
    start = DAY.replace(hour=10)
    old = video(tmp_path, "2026-10-25_10-00-00", "c1_sub_h1")
    camera.vods["h1"] = [Vod(start, b"xxxxx", size=8)]
    assert run_loader(fetcher, tmp_path) and old.read_bytes() == b"test"
    camera.vods["h1"] = [Vod(start, b"abcdefgh")]
    assert not run_loader(fetcher, tmp_path)
    assert old.read_bytes() == b"abcdefgh"
    assert list(tmp_path.rglob("*.mp4")) == [old]


@pytest.mark.parametrize("sizes", [(5, 10), (5, 5), (5,), (3,)])
def test_0c_autumn(tmp_path, sizes):
    base = "2026-10-25_02-30-00"
    paths = [video(tmp_path, base + suffix, data=b"x"*size)
             for suffix, size in zip(("", "_2"), sizes)]
    group = [Vod(START, b"a"*10, "a"), Vod(START, b"b"*5, "b")][:1 if sizes == (3,) else 2]
    targets = [p for _, p in clip_common.clip_files(group, tmp_path / SUB)]
    if sizes == (5, 10):
        assert targets == paths[::-1]
    else:
        assert set(targets).isdisjoint(paths)


def test_0d_parallel_saves(viewer, monkeypatch):
    archive(viewer)
    entered, release = threading.Event(), threading.Event()
    save = viewer.m.save_label

    def slow(body):
        if "cls" in body:
            entered.set()
            assert release.wait(5)
        return save(body)

    def send(**fields):
        return viewer.m.app.test_client().post("/api/label", json={"key": KEY, **fields}).status_code

    monkeypatch.setattr(viewer.m, "save_label", slow)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(send, cls="person")
        assert entered.wait(5)
        second = pool.submit(send, note="Zwei")
        try:
            assert viewer.get()["events"]
            with pytest.raises(TimeoutError):
                second.result(timeout=0.2)
        finally:
            release.set()
        assert first.result() == second.result() == 200
    assert viewer.db()[KEY]["note"] == "Zwei"
