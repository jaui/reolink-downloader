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
    monkeypatch.setattr(fetcher, "open", lambda p, mode="r", **k: FullDisk(builtins.open(p, mode, **k))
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
