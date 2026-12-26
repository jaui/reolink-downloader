from conftest import CLIP, main_track, track

REL = f"{CLIP[:10]}/{CLIP}.mp4"
MAIN = "2026-12-01_15-00-02"        # Main-Clip beginnt 2 s nach dem Sub-Clip


def old(cls, nr, t0, t1, **kw):
    """Zeile der alten Erkennung (Format v1)."""
    tr = track(CLIP, cls, nr, t0, t1, **kw)
    del tr["v"]
    return tr


def by(t):
    return (t.get("review") or {}).get("by")


def plate(t):
    return (t["plate"] or {}).get("text")


# --- Befund 1: Teiländerungen ---

def test_label_keeps_fields_that_were_not_sent(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 5)])
    key = f"garage2/{CLIP}/car/1"
    assert viewer.label(key, plate="MXY77").status_code == 200
    assert viewer.label(key, cls="car").status_code == 200
    t = viewer.tracks()[key]
    assert plate(t) == "MXY77" and t["review"]["cls"] == "car"
    viewer.label(key, plate=None)
    assert viewer.db()[key]["plate"] is None and viewer.db()[key]["cls"] == "car"


# --- Befund 3: Korrekturen nach einer Neuauswertung ---

def redo(viewer, before, after, done=REL + "\tperson,bike,vehicle", **label):
    viewer.events(before)
    assert viewer.label(f"garage2/{CLIP}/{before[0]['cls']}/{before[0]['track']}", **label).status_code == 200
    viewer.events(after, "a")
    viewer.done_v2(done)
    return viewer.tracks()


def test_correction_is_not_moved_to_another_object(viewer):
    t = redo(viewer, [old("person", 1, 0, 5)], [track(CLIP, "person", 7, 20, 30)], cls="fp")
    assert by(t[f"garage2/{CLIP}/person/7"]) is None
    assert t[f"garage2/{CLIP}/person/1"]["cls"] == "fp"        # die Korrektur selbst bleibt sichtbar


def test_correction_follows_the_same_object(viewer):
    t = redo(viewer, [old("person", 1, 0, 5, box=[.1, .1, .2, .3])],
             [track(CLIP, "person", 7, 1, 6, traj=[[0.0, .1, .1, .2, .31, .9]])], cls="fp")
    assert list(t) == [f"garage2/{CLIP}/person/7"]
    assert t[f"garage2/{CLIP}/person/7"]["cls"] == "fp"


def test_correction_needs_the_same_place(viewer):
    t = redo(viewer, [old("person", 1, 0, 5, box=[.1, .1, .2, .3])],
             [track(CLIP, "person", 7, 0, 6, traj=[[0.0, .7, .1, .8, .3, .9]])], cls="fp")
    assert by(t[f"garage2/{CLIP}/person/7"]) is None


def test_reused_track_number(viewer):
    """Auch die Neuauswertung zählt ab 1: gleicher Schlüssel, anderes Objekt."""
    key = f"garage2/{CLIP}/person/1"
    new = track(CLIP, "person", 1, 20, 30, at="2999-01-01T00:00:00")
    t = redo(viewer, [old("person", 1, 0, 5)], [new], cls="fp", note="Gartenstuhl")
    assert by(t[key]) is None and t[key]["t_first"] == 20
    assert t[key + "@v1"]["cls"] == "fp"
    # Korrektur an der neuen Spur überschreibt die alte nicht
    viewer.label(key, cls="person")
    t = viewer.tracks()
    assert t[key]["review"]["cls"] == "person" and t[key + "@v1"]["review"]["note"] == "Gartenstuhl"
    # Zurücksetzen der neuen Spur lässt die alte Korrektur stehen
    viewer.label(key, reset=True)
    t = viewer.tracks()
    assert by(t[key]) is None and t[key + "@v1"]["cls"] == "fp"


def test_reused_track_number_corrected_after_the_redo(viewer):
    """Korrektur an der neuen Spur (nach der Neuauswertung) gilt weiter für diese."""
    key = f"garage2/{CLIP}/person/1"
    viewer.events([old("person", 1, 0, 5), track(CLIP, "person", 1, 20, 30, at="2000-01-01T00:00:00")])
    viewer.done_v2(REL)
    viewer.label(key, cls="fp")
    assert viewer.tracks()[key]["cls"] == "fp" and viewer.tracks()[key]["t_first"] == 20


# --- Befund 4 und 5: Kennzeichen-Spuren ---

def test_every_car_of_a_main_clip_is_kept(viewer):
    viewer.plates([main_track(CLIP, 1, 1, 3), main_track(CLIP, 2, 20, 23, "DDD444"),
                   main_track(CLIP, 3, 30, 33, "EEE555")])
    assert [(t["t_first"], plate(t)) for t in viewer.track_list()] == [(1, None), (20, "DDD444"), (30, "EEE555")]


def test_sub_clip_without_vehicle_keeps_every_car(viewer):
    viewer.events([track(CLIP, "person", 1, 0, 5)])
    viewer.plates([main_track(MAIN, 1, 1, 3, "CCC333"), main_track(MAIN, 2, 20, 23, "DDD444")])
    ev, = viewer.get()["events"]
    assert [(t["cls"], t["t_first"], plate(t)) for t in ev["tracks"]] == \
        [("person", 0, None), ("car", 3, "CCC333"), ("car", 22, "DDD444")]


def test_plate_needs_overlap_in_time(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 3)])
    viewer.plates([main_track(MAIN, 9, 40, 45, "CCC333")])
    assert [(t["t_first"], plate(t)) for t in viewer.track_list()] == [(0, None), (42, "CCC333")]


def test_matching_car_gets_the_plate(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 6), track(CLIP, "car", 2, 20, 26)])
    viewer.plates([main_track(MAIN, 5, 18, 24, "CCC333")])
    assert {k[-5:]: plate(t) for k, t in viewer.tracks().items()} == {"car/1": None, "car/2": "CCC333"}


def test_two_cars_at_the_same_time(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 6, max_area=.3), track(CLIP, "car", 2, 0, 6, max_area=.05)])
    viewer.plates([main_track(CLIP, 5, 0, 6, "KLE111", max_area=.05), main_track(CLIP, 6, 0, 6, "GRO222", max_area=.3)])
    assert {k[-5:]: plate(t) for k, t in viewer.tracks().items()} == {"car/1": "GRO222", "car/2": "KLE111"}


def test_other_plate_within_one_long_track_is_kept(viewer):
    """Parkendes Auto im Sub-Stream, zwei vorbeifahrende im Main-Stream."""
    viewer.events([track(CLIP, "car", 1, 0, 60)])
    viewer.plates([main_track(CLIP, 5, 20, 23, "DDD444"), main_track(CLIP, 6, 30, 33, "EEE555")])
    assert sorted(plate(t) for t in viewer.track_list()) == ["DDD444", "EEE555"]


def test_fragments_of_one_car_are_merged(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 10)])
    viewer.plates([main_track(CLIP, 5, 0, 4, "DDD444"), main_track(CLIP, 6, 5, 10, "DDD4A4")])
    assert len(viewer.track_list()) == 1


# --- Befund 10 und 11: Zeilen je Clip ---

def test_repeated_lines_count_once(viewer):
    viewer.events([track(CLIP, "person", 1, 0, 4), track(CLIP, "person", 1, 0, 5), track(CLIP, "person", 2, 0, 5)])
    assert [t["key"][-8:] for t in viewer.track_list()] == ["person/1", "person/2"]
    assert viewer.tracks()[f"garage2/{CLIP}/person/1"]["t_last"] == 5


def test_redo_replaces_only_evaluated_classes(viewer):
    t = redo(viewer, [old("car", 2, 0, 5), old("person", 1, 0, 5), old("person", 3, 6, 9)],
             [track(CLIP, "person", 1, 0, 5)], done=REL + "\tperson,bike", cls="truck")
    assert sorted(k[-8:] for k in t) == ["00/car/2", "person/1"]
    assert t[f"garage2/{CLIP}/car/2"]["cls"] == "truck"


def test_redo_of_unknown_classes_hides_nothing_silently(viewer):
    """Alter Eintrag ohne Klassen: was die Neuauswertung nicht erfasst hat, bleibt sichtbar."""
    viewer.events([old("car", 2, 0, 5), track(CLIP, "person", 1, 0, 5)])
    viewer.done_v2(REL)
    assert sorted(t["cls"] for t in viewer.track_list()) == ["car", "person"]
    # Personen waren der Anlass der Neuauswertung: nicht wiedergefunden = unsicher, aber vorhanden
    viewer.events([old("person", 4, 0, 5)])
    t, = viewer.track_list()
    assert "nicht wiedergefunden" in t["weak"]


def test_redo_with_vehicles_replaces_vehicles(viewer):
    viewer.events([old("car", 2, 0, 5), track(CLIP, "car", 3, 0, 5)])
    viewer.done_v2(REL)
    assert [t["key"][-5:] for t in viewer.track_list()] == ["car/3"]


def test_unfinished_redo_keeps_the_old_tracks(viewer):
    viewer.events([old("person", 1, 0, 5), track(CLIP, "person", 1, 3, 5)])
    assert [t["t_first"] for t in viewer.track_list()] == [0]


# --- Welle B ---

def test_plates_of_two_cameras(viewer):
    viewer.plates([main_track(CLIP, 1, 1, 3, "DDD444", camera="hof"), main_track(CLIP, 1, 1, 3, "EEE555")])
    assert {(e["camera"], plate(t)) for e in viewer.get()["events"] for t in e["tracks"]} == \
        {("hof", "DDD444"), ("garage2", "EEE555")}
    viewer.write("plates/done.txt", [CLIP + ".mp4", f"{CLIP}.mp4\thof", f"{MAIN}.mp4\thof"])
    with viewer.m.app.app_context():
        assert viewer.m.detected_per_day(viewer.det / "plates/done.txt", "hof") == {"2026-12-01": 2}
        assert viewer.m.detected_per_day(viewer.det / "plates/done.txt", "garage2") == {"2026-12-01": 1}


def test_reset_of_a_transferred_correction(viewer):
    t = redo(viewer, [old("person", 1, 0, 5)], [track(CLIP, "person", 7, 0, 6)], cls="fp")
    key = f"garage2/{CLIP}/person/7"
    assert t[key]["cls"] == "fp"
    assert viewer.label(key, reset=True).status_code == 200
    assert by(viewer.tracks()[key]) is None and viewer.db() == {}


def test_reset_of_an_event_that_disappears(viewer):
    redo(viewer, [old("person", 1, 0, 5)], [], cls="fp")
    r = viewer.label(f"garage2/{CLIP}/person/1", reset=True).json
    assert r["events"] == [] and r["removed"] == [f"garage2/{CLIP}"]


def test_plate_correction_survives_the_sub_event(viewer):
    viewer.plates([main_track(MAIN, 1, 1, 3, "ABX123")])
    viewer.label(f"plates/{MAIN}/car/1", plate="ABC123")
    viewer.events([track(CLIP, "car", 1, 2, 5)])
    t, = viewer.track_list()
    assert plate(t) == "ABC123" and by(t) == "manual"
    viewer.label(t["key"], plate=None)                  # leeren holt die alte Korrektur nicht zurück
    assert plate(viewer.track_list()[0]) == "ABX123"


def test_two_corrected_plates_survive_the_sub_event(viewer):
    viewer.plates([main_track(CLIP, 1, 0, 3, "ABX123"), main_track(CLIP, 2, 4, 8, "ABX128")])
    viewer.label(f"plates/{CLIP}/car/1", plate="ABC123")
    viewer.label(f"plates/{CLIP}/car/2", plate="XYZ789")
    viewer.events([track(CLIP, "car", 1, 0, 9)])
    assert sorted(plate(t) for t in viewer.track_list()) == ["ABC123", "XYZ789"]


def test_false_alarm_in_main_stream_does_not_hide_the_sub_car(viewer):
    viewer.plates([main_track(CLIP, 1, 0, 3)])
    viewer.label(f"plates/{CLIP}/car/1", cls="fp")
    viewer.events([track(CLIP, "car", 1, 0, 4)])
    assert viewer.tracks()[f"garage2/{CLIP}/car/1"]["cls"] == "car"
    assert viewer.tracks()[f"plates/{CLIP}/car/1"]["cls"] == "fp"


def start_viewer(viewer, monkeypatch, *argv):
    calls = []
    monkeypatch.setattr(viewer.m, "load_config", lambda: {"cameras": [], "output_dir": str(viewer.root)})
    monkeypatch.setattr(viewer.m, "viewer_token", lambda renew: calls.append(renew) or "ERFUNDEN")
    monkeypatch.setattr(viewer.m.app, "run", lambda **k: None)
    monkeypatch.setattr("sys.argv", ["viewer.py", *argv])
    viewer.m.main()
    return calls


def test_new_token_in_local_mode(viewer, monkeypatch, capsys):
    assert start_viewer(viewer, monkeypatch, "--new-token") == [True]
    out = capsys.readouterr().out
    assert "Neues Zugangs-Token" in out and "ERFUNDEN" not in out
    assert viewer.m.CFG.get("token") is None
    assert start_viewer(viewer, monkeypatch) == []


def test_local_mode_checks_the_host_header(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 5)])

    def code(host):
        return viewer.client.get("/api/events", headers={"Host": host}).status_code
    assert [code(h) for h in ("127.0.0.1:8765", "localhost:8765", "LOCALHOST", "[::1]:8765")] == [200] * 4
    assert [code(h) for h in ("evil.example", "evil.example:8765", "127.0.0.1.evil.example", "")] == [403] * 4


def test_token_link(viewer):
    viewer.m.CFG["token"] = "ERFUNDEN"
    c = viewer.client
    assert c.get("/").status_code == 403 and c.get("/?token=falsch").status_code == 403
    # Bilder, Videos und API mit Token in der Adresse gehen weiter direkt (z. B. im Videoplayer)
    assert viewer.m.app.test_client().get("/api/events?token=ERFUNDEN").status_code == 200
    r = c.get("/?token=ERFUNDEN&x=1", headers={"Host": "keller:8765"})
    assert r.status_code == 302 and r.headers["Location"] == "/?x=1"
    assert "HttpOnly" in r.headers["Set-Cookie"]
    c.set_cookie("viewer_token", "ERFUNDEN")            # wie vom Browser gemerkt, auch ältere Cookies
    assert c.get("/").status_code == 200


def test_token_is_hidden_in_the_log(viewer, monkeypatch, caplog):
    import logging
    start_viewer(viewer, monkeypatch, "--host", "0.0.0.0")
    log = logging.getLogger("werkzeug")
    log.setLevel(logging.INFO)
    with caplog.at_level(logging.INFO, logger="werkzeug"):
        log.info('192.0.2.9 - - "%s" %s', "GET /?token=ERFUNDEN&x=1 HTTP/1.1", 302)
    log.filters.clear()
    assert "ERFUNDEN" not in caplog.text and "GET /?token=***&x=1 HTTP/1.1" in caplog.text


def test_label_saved_while_labels_are_read(viewer, monkeypatch):
    viewer.events([track(CLIP, "person", 1, 0, 5)])
    key = f"garage2/{CLIP}/person/1"
    viewer.m.get_events()
    viewer.m._labels_version += 1
    real, todo = viewer.m.load_labels, [1]

    def slow():
        result = real()
        if todo:
            todo.clear()
            with viewer.m.db() as con:
                con.execute("INSERT INTO labels VALUES (?,?,?,?,?,?,?,?,?)",
                            (key, "garage2", CLIP, "person", "fp", None, None, None, "2026-12-01T16:00:00"))
            viewer.m._labels_version += 1
        return result
    monkeypatch.setattr(viewer.m, "load_labels", slow)
    viewer.m.get_events()
    assert viewer.tracks()[key]["cls"] == "fp"


def test_vehicle_removed_from_the_watchlist(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 5)])
    viewer.m.WATCHLIST_FILE.write_text('{"AB CD 123": "Blau"}')
    key = f"garage2/{CLIP}/car/1"
    assert viewer.label(key, vehicle="AB CD 123").status_code == 200
    viewer.m.WATCHLIST_FILE.write_text("{}")
    assert viewer.label(key, cls="truck", vehicle="AB CD 123").status_code == 200
    assert viewer.db()[key]["vehicle"] == "AB CD 123"
    assert viewer.label(key, vehicle="XX YY 1").status_code == 400


def test_broken_watchlist_keeps_the_last_valid_one(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 5)])
    viewer.m.WATCHLIST_FILE.write_text('{"AB CD 123": "Blau"}')
    assert viewer.get()["warnings"] == []
    for broken in ('{"AB CD 123": "Blau",}', '["AB CD 123"]', '{"AB CD 123": 5}'):
        viewer.m.WATCHLIST_FILE.write_text(broken)
        viewer.m._cache["key"] = None
        data = viewer.get()
        assert "watchlist.json" in data["warnings"][0]
        assert data["watchlist"] == [{"plate": "AB CD 123", "label": "Blau"}]


def test_event_after_midnight(viewer):
    clip = "2026-12-01_23-59-50"
    p = viewer.root / "garage2_sub_192.0.2.1" / "2026-12-01" / f"{clip}.mp4"
    p.parent.mkdir(parents=True)
    p.touch()
    viewer.events([track(clip, "person", 1, 20, 25)])
    ev, = viewer.get()["events"]
    assert (ev["date"], ev["time"]) == ("2026-12-02", "00:00:10")
    assert ev["video"] == f"/video/garage2/sub/2026-12-01/{clip}.mp4"


# --- Welle C ---

def test_plate_with_umlaut(viewer):
    viewer.events([track(CLIP, "car", 1, 0, 5)])
    viewer.plates([main_track(CLIP, 1, 0, 5, "TUAB123")])
    viewer.m.WATCHLIST_FILE.write_text('{"TÜ AB 123": "Testauto"}', encoding="utf-8")
    t, = viewer.track_list()
    assert t["plate"]["match"]["type"] == "exakt" and t["plate"]["match"]["plate"] == "TÜ AB 123"
    for typed in ("tü ab-123", "TU\u0308AB123"):
        viewer.label(t["key"], plate=typed)
        t, = viewer.track_list()
        assert plate(t) == "TÜAB123" and t["plate"]["match"]["type"] == "exakt"


def test_status_shows_missing_clips_and_running_detection(viewer):
    (viewer.root / "status").mkdir()
    day = {"clips": 3, "bytes": 3, "done": 1, "done_bytes": 1, "recording": 1, "failed": 1}     # ohne list_failed
    viewer.write("../status/garage2_sub.json", [{
        "camera": "garage2", "stream": "sub", "state": "fertig", "updated": "2026-12-01T10:00:00",
        "days": {"2026-12-01": day}}])
    viewer.write("garage2/detect.log", ["2026-12-01/x.mp4: 1 Bilder"])
    s = viewer.client.get("/api/status").json
    assert s["jobs"][0]["totals"]["failed"] == 1 and s["jobs"][0]["totals"]["list_failed"] == 0
    assert s["detectors"]["garage2"]["age"] < 60
