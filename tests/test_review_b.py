"""Drittes Review, Welle B. Nur künstliche Archive und Antworten."""

import json
import shutil
import subprocess
from datetime import datetime
from types import SimpleNamespace

import pytest

import cleanup
import clip_common
from conftest import SRC, load, main_track, track
from test_review_a import FILE, KEY, NEW, OLD, REL, TIMES, job, video


@pytest.mark.parametrize("redo", [False, True])
def test_10_classes_per_size(viewer, redo):
    detect = load("detect_sizes", "detect.py")
    p, out = video(viewer.root), viewer.det / "garage2"
    viewer.events([track(OLD, "person", 1, 0, 3)])
    args = SimpleNamespace(redo_persons=False, classes=detect.parse_classes("all"), fps=2, models=out,
                           date_from=None, date_to=None)
    times = iter(TIMES)
    detect.process = lambda *a: (40, 1, next(times))

    def run():
        return detect.run_pass(args, [p], out, None)

    assert run() == 1
    p.write_bytes(b"testlang")
    args.classes = [0]
    assert run() == 1 and run() == 0
    args.classes, args.redo_persons = detect.parse_classes("all"), redo
    assert run() == 1 and run() == 0


def test_11_interrupted_upgrade(viewer):
    viewer.write("garage2/done.txt", [REL])
    viewer.done_v2(REL + "\tperson")
    viewer.events([track(OLD, "person", 1, 0, 3), track(OLD, "person", 2, 0, 3, at=TIMES[0]),
                   track(OLD, "car", 4, 5, 6, at=TIMES[0])])
    assert list(viewer.tracks()) == [KEY]
    viewer.done_v2(REL + "\tperson", f"{REL}\tperson\t{TIMES[0]}")
    assert list(viewer.tracks()) == [KEY[:-1] + "2"]


def test_12_plates_camera_change(viewer):
    viewer.plates([main_track(OLD, 1, 1, 4, "AB123", at=TIMES[0]),
                   main_track(OLD, 2, 1, 4, "CD456", camera="hof", at=TIMES[0])])
    viewer.write("plates/done.txt", [f"{FILE}\t\t4\t{TIMES[0]}", f"{FILE}\tgarage2\t8\t{TIMES[1]}"])
    assert [e["camera"] for e in viewer.get()["events"]] == ["hof"]


@pytest.mark.parametrize("main", [False, True])
@pytest.mark.parametrize("blocked", [False, True])
def test_13_keep_versions(viewer, monkeypatch, main, blocked):
    folder = "plates" if main else "garage2"
    video(viewer.root, NEW, "garage2_192.0.2.1" if main else "garage2_sub_192.0.2.1")
    if main:
        viewer.plates([main_track(OLD, 1, 1, 4, "AB123", camera="garage2", at=t) for t in TIMES])
        viewer.write("plates/done.txt", [f"{FILE}\tgarage2\t4\t{t}" for t in TIMES])
    else:
        viewer.events([track(OLD, "person", 1, 1, 4, at=t) for t in TIMES])
        viewer.write("garage2/done.txt", [REL + "\t4"])
        viewer.done_v2(*(f"{REL}\tperson\t{t}" for t in TIMES))
    d = viewer.det / folder
    if blocked:
        replace = cleanup.os.replace

        def fail(src, dst):
            if dst.suffix == ".jsonl":
                raise PermissionError("Leser")
            replace(src, dst)
        monkeypatch.setattr(cleanup.os, "replace", fail)
        monkeypatch.setattr(cleanup.time, "sleep", lambda _: None)
    else:
        assert viewer.label(next(iter(viewer.tracks())), cls="car" if main else "person").status_code == 200
    before = {p: p.read_bytes() for p in d.iterdir() if p.is_file()}
    assert job(viewer).run(["plates" if main else "events"]) == int(blocked)
    for p, data in before.items():
        assert p.read_bytes() == data


@pytest.mark.parametrize("names", [("", "_2"), ("",), ("_2",)])
def test_15_no_guess(viewer, names):
    base = "2026-10-25_02-30-00"
    viewer.events([track(base + suffix, "car", 1, 0, 5) for suffix in names])
    viewer.plates([main_track(base + "_2", 1, 0, 5, "AB123")])
    video(viewer.root, base + "_2")
    events = viewer.get()["events"]
    assert len({e["id"] for e in events}) == len(names) + 1
    main, = [e for e in events if e["source"] == "main"]
    assert main["tracks"][0]["plate"]["text"] == "AB123" and main["video"] is None
    assert not any(t["plate"] for e in events if e["source"] == "sub" for t in e["tracks"])


def test_15_nearest_or_tie(viewer):
    viewer.plates([main_track("2026-01-03_10-00-10", 1, 0, 5, "AB123")])
    sub = track(OLD, "car", 1, 10, 15)
    viewer.events([sub])
    event, = viewer.get()["events"]
    assert event["source"] == "sub" and event["tracks"][0]["plate"]["text"] == "AB123"
    viewer.events([sub, track("2026-01-03_10-00-20", "car", 1, 0, 5)])
    assert len(viewer.get()["events"]) == 3


@pytest.mark.parametrize("end,now,late", [
    ("2026-03-29T01:59:55+01:00", "2026-03-29T03:00:05+02:00", True),
    ("2026-10-25T02:05:00+02:00", "2026-10-25T02:01:00+01:00", False),
])
def test_16_elapsed(monkeypatch, end, now, late):
    instant = datetime.fromisoformat(now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    monkeypatch.setattr(clip_common, "datetime", Clock)
    assert clip_common.still_recording(datetime.fromisoformat(end)) is late


def test_17_current_vehicles(viewer, fetcher):
    def times():
        return fetcher.times_from_events(viewer.det / "garage2/events.jsonl", .01, .01)

    viewer.events([track(OLD, "car", 1, 1, 5, v=1), track(OLD, "car", 2, 1, 5, at=TIMES[0])])
    viewer.done_v2(f"{REL}\tperson\t{TIMES[1]}")
    assert len(times()) == 1
    viewer.events([track(OLD, "car", 2, 1, 5, at=TIMES[0])])
    assert not times()
    viewer.done_v2(f"{REL}\tvehicle\t{TIMES[0]}")
    assert len(times()) == 1
    viewer.done_v2(f"{REL}\tvehicle\t{TIMES[0]}", f"{REL}\tvehicle\t{TIMES[1]}")
    assert not times()


def test_17_interrupted_upgrade(viewer, fetcher):
    viewer.events([track(OLD, "person", 1, 1, 5, v=1), track(OLD, "car", 2, 1, 5, at=TIMES[0])])
    path = viewer.det / "garage2/events.jsonl"
    assert not fetcher.times_from_events(path, .01, .01)
    viewer.done_v2(f"{REL}\tvehicle\t{TIMES[0]}")
    assert len(fetcher.times_from_events(path, .01, .01)) == 1


def run_js(body):
    if not shutil.which("node"):
        pytest.skip("Node fehlt")
    script = """
const vm = require("node:vm"), fs = require("node:fs"), elements = new Map();
const ctx = vm.createContext({assert: require("node:assert/strict"), document: {querySelector(s) {
  if (!elements.has(s)) elements.set(s, {classList: {toggle(){}}});
  return elements.get(s);
}}});
vm.runInContext(fs.readFileSync("static/app.js", "utf8").split('$("#theme").addEventListener')[0], ctx);
async function test() {
  const t = {key:"spur", cls:"car", kind:"vehicle", near:true, t_first:1, t_last:3};
  const e = {id:"e", time:"10:00:00", date:"2026-01-03", camera:"garage2", tracks:[t]};
  S.ev=e.id; selKey=t.key; BY_ID.set(e.id,e); DATA={events:[e]};
  renderMain=renderDetail=flushDyn=()=>{};
""" + body + """
}
vm.runInContext("("+test.toString()+")()",ctx).catch(e=>{console.error(e);process.exitCode=1});
"""
    r = subprocess.run(["node", "-e", script], cwd=SRC, capture_output=True, encoding="utf-8", timeout=10)
    assert r.returncode == 0, r.stderr


def test_18_save_by_field():
    run_js("""
  const calls = [];
  postJson = async (url,body) => {
    calls.push(body.plate || body.cls);
    if (calls.length === 1) throw Error("HTTP 500");
    return {events:[e]};
  };
  await Promise.all([saveReview(t,{plate:"AB123"}), saveReview(t,{cls:"car"})]);
  assert.equal(calls.join(","),"AB123,car");
  assert.equal($("#warnings").hidden,false);
  assert.match($("#warnings").innerHTML,/Kennzeichen/);
  assert.notEqual($("#rv-msg").textContent,"gespeichert");
  await saveReview(t,{plate:"CD456"});
  assert.equal($("#warnings").hidden,true);
""")


@pytest.mark.parametrize("bad", [{"max_area": None}, {"t_last": "?"}, {"video": "2026-06-31_01-01-01.mp4"},
                                 {"box": [1]}, {"path": float("nan")}])
def test_19_row(viewer, bad, capsys):
    viewer.events([track(OLD, "person", 1, 1, 4), "", {**track(OLD, "person", 2, 2, 5), **bad}])
    assert list(viewer.tracks()) == [KEY]
    out = capsys.readouterr().out
    assert "events.jsonl" in out and "Zeile 3" in out


def test_19_status(viewer, capsys):
    good = dict(camera="garage2", stream="sub", updated=TIMES[0], days={})
    viewer.write("../status/garage2_sub.json", [good])
    viewer.write("../status/hof_main.json", [{}])
    viewer.write("../status/hof_sub.json", [dict(good, camera="hof", days={OLD[:10]: {"clips": -1}})])
    r = viewer.client.get("/api/status")
    assert r.status_code == 200 and [j["camera"] for j in r.json["jobs"]] == ["garage2"]
    assert "hof_main.json" in capsys.readouterr().out


@pytest.mark.parametrize("exc,reason", [(ValueError("Login " + json.dumps({"password": 'x"REST'})), "Anmeldung"),
                                       (TimeoutError("REST"), "Zeitüberschreitung"), (ValueError("REST"), "ValueError")])
def test_20_safe_reason(exc, reason):
    msg = clip_common.error_text(exc)
    assert "REST" not in msg and reason in msg


@pytest.mark.parametrize("exc, reason", [
    (clip_common.ClipIncomplete("unvollständig, 5401233 von 8000403 Bytes erhalten"), "unvollständig geladen"),
    (OSError(28, "No space left on device: 'D:/auth/x.part'"), "Datenträger voll"),
    (PermissionError(13, "Permission denied: 'C:/login/x.mp4'"), "Zugriff verweigert"),
    (ConnectionError("Login: host kamera port 40312"), "Verbindung fehlgeschlagen"),
    (RuntimeError("HTTP status 401"), "Anmeldung abgelehnt"),
])
def test_20_cause_does_not_depend_on_numbers_or_paths(exc, reason):
    assert reason in clip_common.error_text(exc)
