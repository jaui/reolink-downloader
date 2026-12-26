import asyncio
import builtins
import errno
import json
import types
from datetime import datetime, timedelta, timezone

import pytest

from conftest import ClientError, Vod

DAY = datetime(2026, 12, 1)
CAM = {"name": "c1", "host": "h1", "channel": 0}


def fetch(f, root, d0=DAY, d1=None, only=None, stream="sub", cam=CAM):
    return asyncio.run(f.fetch(cam, "u", root, stream, d0, d1 or d0, only, "alle"))


def status(root, name="c1_sub"):
    return json.loads((root / "status" / f"{name}.json").read_text(encoding="utf-8"))


class FullDisk:
    """open(), dessen .part-Dateien beim Schreiben 'Platte voll' melden."""

    def __init__(self, f):
        self.f = f

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.f.close()

    def write(self, data):
        raise OSError(errno.ENOSPC, "No space left on device")


def test_full_disk_stops_at_once(fetcher, camera, tmp_path, monkeypatch):
    camera.vods = {"h1": [Vod(DAY), Vod(DAY.replace(hour=1))]}
    import clip_common
    for module in (fetcher, clip_common):
        monkeypatch.setattr(module, "open", lambda p, mode="r", **k: FullDisk(builtins.open(p, mode, **k))
                            if str(p).endswith(".part") else builtins.open(p, mode, **k), raising=False)
    with pytest.raises(Exception, match="Datenträger voll"):
        fetch(fetcher, tmp_path)
    assert sum(1 for x in camera.log if x[0] == "download") == 1
    assert camera.log[-1] == "logout"
    assert status(tmp_path)["state"] == "fehler" and "Datenträger voll" in status(tmp_path)["message"]
    assert not list(tmp_path.glob("**/*.part"))


def test_status_file_not_writable(fetcher, camera, tmp_path, monkeypatch):
    """Scheitert auch die Statusdatei, wird trotzdem abgemeldet und der alte Stand ersetzt."""
    camera.vods = {"h1": [Vod(DAY, [OSError(errno.ENOSPC, "voll")])]}
    real, full = fetcher.Path.write_text, []

    def write_text(self, *a, **k):
        if full:
            raise OSError(errno.ENOSPC, "No space left on device")
        if '"läuft"' in a[0]:
            full.append(1)
        return real(self, *a, **k)
    monkeypatch.setattr(fetcher.Path, "write_text", write_text)
    with pytest.raises(Exception):
        fetch(fetcher, tmp_path)
    assert camera.log[-1] == "logout"
    assert status(tmp_path)["state"] == "fehler"


def test_stops_before_the_disk_is_full(fetcher, camera, tmp_path, monkeypatch, capsys):
    camera.vods = {"h1": [Vod(DAY)]}
    monkeypatch.setattr("shutil.disk_usage", lambda p: types.SimpleNamespace(total=1, used=1, free=1000))
    with pytest.raises(Exception, match="Datenträger voll"):
        fetch(fetcher, tmp_path)
    assert "ACHTUNG" in capsys.readouterr().out
    assert not any(x[0] == "download" for x in camera.log)


def test_connection_is_closed_after_errors(fetcher, camera, tmp_path):
    camera.vods = {"h1": [Vod(DAY, [b"x", ClientError("weg")])]}
    fetch(fetcher, tmp_path)
    assert sum(1 for x in camera.log if x[0] == "download") == 5
    assert camera.open == 0


def test_short_download_is_no_success(fetcher, camera, tmp_path):
    """Runde 2, Befund 3: die Übertragung endet ohne Fehler, aber zu früh."""
    camera.vods = {"h1": [Vod(DAY, b"x" * 100, size=900)]}
    for loads in (2, 4):            # zweimal gleich viel = nicht weiter versuchen, aber beim nächsten Lauf wieder
        assert fetch(fetcher, tmp_path) == 1
        assert sum(1 for x in camera.log if x[0] == "download") == loads
        assert "1 Clip(s) nicht geladen" in status(tmp_path)["message"]
    # Das Stück bleibt: vielleicht stimmt nur die Größenangabe der Kamera nicht
    assert [p.stat().st_size for p in tmp_path.glob("c1_sub_h1/*/*")] == [100]
    camera.vods = {"h1": [Vod(DAY, b"x" * 50, size=900)]}
    assert fetch(fetcher, tmp_path) == 1
    assert [p.stat().st_size for p in tmp_path.glob("c1_sub_h1/*/*")] == [100]      # ein kürzeres ersetzt es nicht
    camera.vods = {"h1": [Vod(DAY, b"x" * 900)]}
    assert fetch(fetcher, tmp_path) == 0
    assert [p.stat().st_size for p in tmp_path.glob("c1_sub_h1/*/*")] == [900]


def test_growing_download_is_repeated(fetcher, camera, tmp_path):
    v = Vod(DAY, b"x" * 900)
    camera.vods = {"h1": [v]}
    parts = [100, 500, 900]
    real = fetcher.Host

    def host(*a, **k):
        h = real(*a, **k)
        load = h.download_vod

        async def cut(filename):
            v.data = [b"x" * parts.pop(0)]
            return await load(filename)
        h.download_vod = cut
        return h
    fetcher.Host = host
    assert fetch(fetcher, tmp_path) == 0 and parts == []


def test_more_than_announced_is_fine(fetcher, camera, tmp_path):
    camera.vods = {"h1": [Vod(DAY, b"x" * 100, size=90)]}
    assert fetch(fetcher, tmp_path) == 0 and fetch(fetcher, tmp_path) == 0
    assert sum(1 for x in camera.log if x[0] == "download") == 1


def test_empty_download_leaves_no_file(fetcher, camera, tmp_path):
    camera.vods = {"h1": [Vod(DAY, b"")]}
    assert fetch(fetcher, tmp_path) == 1
    assert not list(tmp_path.glob("c1_sub_h1/*/*"))


def test_clip_that_just_ended_is_loaded_after_a_wait(fetcher, camera, tmp_path, clock):
    """Runde 2, Befund 4"""
    clock(fetcher, datetime(2026, 12, 2, 0, 0, 30))
    camera.vods = {"h1": [Vod(DAY.replace(hour=10)), Vod(DAY.replace(hour=23, minute=58, second=50), seconds=40)]}
    assert fetch(fetcher, tmp_path) == 0
    assert len(list(tmp_path.glob("**/*.mp4"))) == 2
    assert status(tmp_path)["days"]["2026-12-01"]["recording"] == 0


def test_clip_still_recording_is_missing(fetcher, camera, tmp_path, clock):
    now = clock(fetcher, datetime(2026, 12, 1, 12))
    v = Vod(DAY.replace(hour=11, minute=59), seconds=60)
    camera.vods = {"h1": [v]}
    camera.on_query = lambda: setattr(v, "end_time", now())         # läuft weiter
    assert fetch(fetcher, tmp_path) == 1
    assert "1 Clip(s) noch in Aufnahme" in status(tmp_path)["message"]
    assert (now() - datetime(2026, 12, 1, 12)).total_seconds() < 180 and not list(tmp_path.glob("**/*.mp4"))


def test_failed_clips_are_reported(fetcher, camera, tmp_path, monkeypatch, capsys):
    camera.vods = {"h1": [Vod(DAY, [ClientError("weg")]), Vod(DAY.replace(hour=1))]}
    config = {"cameras": [CAM], "username": "u", "output_dir": str(tmp_path)}
    monkeypatch.setattr(fetcher, "load_config", lambda: config)
    monkeypatch.setattr(fetcher.signal, "signal", lambda *a: None)
    monkeypatch.setattr("sys.argv", ["fetch_clips.py", "--camera", "c1", "--from", "2026-12-01"])
    with pytest.raises(SystemExit) as e:
        fetcher.main()
    assert e.value.code == 1
    assert "1 Clip(s) nicht geladen" in capsys.readouterr().out.splitlines()[-1]
    assert "1 Clip(s) nicht geladen" in status(tmp_path)["message"]
    assert len(list(tmp_path.glob("**/*.mp4"))) == 1


def test_failed_day_does_not_stop_the_run(fetcher, camera, tmp_path, capsys):
    camera.vods = {"h1": [Vod(DAY + timedelta(days=i)) for i in range(5)]}
    camera.fail_days = {datetime(2026, 12, 3).date(): 99}
    assert fetch(fetcher, tmp_path, DAY, DAY + timedelta(days=4))
    assert len(list(tmp_path.glob("**/*.mp4"))) == 4
    assert status(tmp_path)["days"]["2026-12-03"]["list_failed"] == 1
    assert "2026-12-03" in capsys.readouterr().out.splitlines()[-1]


def test_clip_over_midnight_is_loaded_once(fetcher, camera, tmp_path):
    camera.vods = {"h1": [Vod(datetime(2026, 12, 1, 23, 59, 55))]}
    fetch(fetcher, tmp_path, DAY, DAY + timedelta(days=1))
    assert status(tmp_path)["days"]["2026-12-01"]["clips"] == 1
    assert status(tmp_path)["days"]["2026-12-02"]["clips"] == 0


def test_error_text_hides_credentials(fetcher):
    text = fetcher.error_text(ClientError("http://192.0.2.1/api?cmd=Download&token=abc123&user=u&password=geheim"))
    assert "abc123" not in text and "geheim" not in text and "cmd=Download" in text


def test_from_events_skips_unusable_lines(fetcher, tmp_path, capsys):
    row = {"cls": "car", "max_area": 0.1, "path": 0.2, "video": "2026-12-01/2026-12-01_10-00-00.mp4"}
    copy = {**row, "video": "2026-12-01/2026-12-01_11-00-00 - Kopie.mp4"}
    f = tmp_path / "events.jsonl"
    f.write_text("\n".join([json.dumps(row), json.dumps(copy), json.dumps(row)[:40]]), encoding="utf-8")
    assert fetcher.times_from_events(f, 0.02, 0.05) == [datetime(2026, 12, 1, 10)]
    assert "1 unlesbare Zeile" in capsys.readouterr().out


def test_same_start_second_keeps_both_clips(fetcher, camera, tmp_path):
    day = datetime(2026, 10, 25)
    first, second = Vod(day.replace(hour=2), b"AAA", "s2"), Vod(day.replace(hour=2), b"BBBBB", "s1")
    camera.vods = {"h1": [first]}
    fetch(fetcher, tmp_path, day)
    camera.vods = {"h1": [first, second]}           # die zweite Aufnahme kommt später dazu
    fetch(fetcher, tmp_path, day)
    fetch(fetcher, tmp_path, day)
    assert {p.name: p.read_bytes() for p in tmp_path.glob("c1_sub_h1/*/*")} == \
        {"2026-10-25_02-00-00.mp4": b"AAA", "2026-10-25_02-00-00_2.mp4": b"BBBBB"}
    assert sum(1 for x in camera.log if x[0] == "download") == 2


def test_clip_from_before_the_clock_change_is_finished(fetcher, camera, tmp_path, monkeypatch):
    """Clip-Ende 02:58:53 Sommerzeit, die Uhr zeigt nach dem Zurückstellen 02:05."""
    import clip_common
    summer, winter = timezone(timedelta(hours=2)), timezone(timedelta(hours=1))
    now = datetime(2026, 10, 25, 2, 5, tzinfo=winter)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(clip_common, "datetime", Clock)
    monkeypatch.setattr(fetcher, "datetime", Clock)
    start = datetime(2026, 10, 25, 2, 58, 50, tzinfo=summer)
    running = datetime(2026, 10, 25, 2, 4, 50, tzinfo=winter)
    camera.vods = {"h1": [Vod(start, name="fertig"), Vod(running, name="läuft")]}
    fetch(fetcher, tmp_path, datetime(2026, 10, 25))
    assert [x[1] for x in camera.log if x[0] == "download"] == ["fertig"]
    assert "1 Clip(s) noch in Aufnahme" in status(tmp_path)["message"]


def test_https_is_optional(fetcher, camera, tmp_path):
    config = {"cameras": [CAM, {**CAM, "name": "c2", "use_https": False}], "use_https": True}
    fetch(fetcher, tmp_path)
    fetch(fetcher, tmp_path, cam=fetcher.find_camera(config, "c1"))
    fetch(fetcher, tmp_path, cam=fetcher.find_camera(config, "c2"))
    assert [x[0] for x in camera.log if x[1] == "h1"] == ["http", "https", "http"]


def test_only_list_accepts_second_clips(fetcher, camera, tmp_path, monkeypatch):
    (tmp_path / "liste.txt").write_text("2026-12-01_10-00-00\n2026-12-01_11-00-00_2\n")
    seen = []

    async def fake(cam, user, root, stream, d0, d1, only, selection):
        seen.extend(only)
        return 0
    monkeypatch.setattr(fetcher, "fetch", fake)
    monkeypatch.setattr(fetcher, "load_config", lambda: {"cameras": [CAM], "username": "u"})
    monkeypatch.setattr(fetcher.signal, "signal", lambda *a: None)
    monkeypatch.setattr("sys.argv", ["x", "--camera", "c1", "--from", "2026-12-01", "--only", str(tmp_path / "liste.txt")])
    with pytest.raises(SystemExit):
        fetcher.main()
    assert seen == [datetime(2026, 12, 1, 10), datetime(2026, 12, 1, 11)]


SECRET = "http://192.0.2.1/api.cgi?cmd=Search&token=GEHEIM [{'cmd': 'Login', 'User': {'userName': 'chef', \"password\": \"GEHEIM\"}}]"


def test_camera_failure_without_traceback(fetcher, camera, tmp_path, monkeypatch, capsys):
    """Runde 2, Befund 19"""
    (tmp_path / "config.json").write_text(json.dumps({"username": "u", "output_dir": str(tmp_path), "cameras": [CAM]}))
    fetcher.CONFIG_FILE = tmp_path / "config.json"
    monkeypatch.setattr("sys.argv", ["x", "--camera", "c1", "--from", "2026-12-01"])
    real = fetcher.Host

    def host(*a, **k):
        h = real(*a, **k)

        async def login():
            raise ClientError(SECRET)
        h.login = login
        return h
    fetcher.Host = host
    with pytest.raises(SystemExit) as e:
        fetcher.main()
    text = str(e.value) + capsys.readouterr().out + status(tmp_path)["message"]
    assert "ClientError" in str(e.value) and "GEHEIM" not in text and "chef" not in text


@pytest.mark.parametrize("step", ["login", "send", "logout"])
def test_camsettings_hides_credentials(tmp_path, monkeypatch, capsys, step):
    """Runde 2, Befund 18"""
    from conftest import load
    m = load("camsettings_under_test", "camsettings.py")
    (tmp_path / "config.json").write_text(json.dumps({"username": "u", "cameras": [CAM]}))
    m.CONFIG_FILE = tmp_path / "config.json"
    monkeypatch.setattr("sys.argv", ["x", "--camera", "c1"])

    class Host:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            async def call(*a, **k):
                if name == step:
                    raise ClientError(SECRET)
            return call
    m.Host = Host
    code = ""
    try:
        m.main()
    except SystemExit as e:
        code = str(e.code)
    assert "GEHEIM" not in code + capsys.readouterr().out and bool(code) == (step == "login")


def test_second_run_is_refused(fetcher, camera, tmp_path):
    """Runde 2, Befund 32"""
    camera.vods = {"h1": [Vod(DAY)]}
    refused = []

    def second():
        camera.on_query = None
        before = (tmp_path / "status/c1_sub.json").read_bytes()
        with pytest.raises(SystemExit, match="läuft schon"):
            asyncio.new_event_loop().run_until_complete(fetcher.fetch(CAM, "u", tmp_path, "sub", DAY, DAY, None, "alle"))
        assert (tmp_path / "status/c1_sub.json").read_bytes() == before
        refused.append(1)

    def in_thread():
        import threading
        t = threading.Thread(target=second)
        t.start()
        t.join()
    camera.on_query = in_thread
    assert fetch(fetcher, tmp_path) == 0 and refused == [1]
    assert fetch(fetcher, tmp_path) == 0                    # Sperre ist wieder frei


def test_abort_is_no_success(fetcher, camera, tmp_path, monkeypatch):
    """Runde 2, Befund 34"""
    camera.vods = {"h1": [Vod(DAY), Vod(DAY.replace(hour=1))]}
    camera.on_query = lambda: setattr(fetcher, "_shutdown", True)
    monkeypatch.setattr(fetcher, "load_config", lambda: {"cameras": [CAM], "username": "u", "output_dir": str(tmp_path)})
    monkeypatch.setattr(fetcher.signal, "signal", lambda *a: None)
    monkeypatch.setattr("sys.argv", ["x", "--camera", "c1", "--from", "2026-12-01"])
    with pytest.raises(SystemExit) as e:
        fetcher.main()
    assert e.value.code == 1 and status(tmp_path)["state"] == "abgebrochen"
