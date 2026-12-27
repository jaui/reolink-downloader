"""Drittes Review, Welle C. Fortschritt und Zeitstreifen."""

from datetime import timedelta

import pytest

from conftest import Vod
from test_fetch import fetch, status
from test_review_a import DAY, FILE, OLD, REL, START, TIMES, video
from test_review_b import run_js


def test_21_bytes(fetcher, camera, tmp_path):
    camera.vods["h1"] = [Vod(START, b"a" * 10, "a"), Vod(START, b"b" * 5, "b")]
    assert fetch(fetcher, tmp_path, DAY) == 0
    day = status(tmp_path)["days"]["2026-10-25"]
    assert day["done_bytes"] == day["bytes"] == 15


def detected(viewer):
    return viewer.client.get("/api/status").json["jobs"][0]["detected"]


@pytest.mark.parametrize("stream", ["sub", "main"])
def test_21_growth(viewer, stream):
    viewer.write(f"../status/garage2_{stream}.json", [
        dict(camera="garage2", stream=stream, updated=TIMES[0], days={OLD[:10]: dict(clips=1, done=1)})])
    if stream == "sub":
        fp = video(viewer.root)
        viewer.write("garage2/done.txt", [REL + "\t4"])
    else:
        fp = video(viewer.root, OLD, "garage2_192.0.2.1")
        viewer.write("plates/done.txt", [f"{FILE}\tgarage2\t4\t{TIMES[0]}"])
    assert detected(viewer) == 1
    fp.write_bytes(b"testlang")
    assert detected(viewer) == 0


def test_21_selection(fetcher, camera, viewer):
    cam = viewer.m.CFG["config"]["cameras"][0]
    camera.vods[cam["host"]] = [Vod(START), Vod(START + timedelta(minutes=1))]
    assert fetch(fetcher, viewer.root, DAY, cam=cam) == 0
    assert fetch(fetcher, viewer.root, DAY, only=[START], cam=cam) == 0
    viewer.write("garage2/done.txt", ["2026-10-25/2026-10-25_02-31-00.mp4\t3"])
    assert detected(viewer) == 0
    viewer.write("garage2/done.txt", ["2026-10-25/2026-10-25_02-30-00.mp4"])
    assert detected(viewer) == 1


def test_22_last_save(fetcher, tmp_path, monkeypatch, capsys):
    s = fetcher.Status(tmp_path / "s.json", {})
    s.data["state"] = "läuft"
    s.save(force=True)
    s.data["state"] = "fertig"
    monkeypatch.setattr(fetcher.time, "sleep", lambda _: None)
    def locked(*args):
        raise PermissionError
    monkeypatch.setattr(fetcher.os, "replace", locked)
    for _ in range(2):
        s.save(force=True)
        assert "Statusdatei" in capsys.readouterr().out


def test_23_false_positive_strip():
    run_js("""
  S.rv="fp";
  for (const kind of ["fp","person","bike","vehicle"]) {
    const vs=[view({...e,tracks:[{...t,cls:kind,kind,weak:kind!=="fp"}]})];
    assert.match(strip(vs,24,hourOf,1,hourStrip(e.date)), /data-at=/);
    assert.equal(bins(vs,24,hourOf).x[10],1);
  }
""")
