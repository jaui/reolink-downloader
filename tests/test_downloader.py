import asyncio
import errno
import os
from datetime import datetime, timedelta

import pytest

from conftest import ClientError, Vod

DAY = datetime(2026, 12, 1)


def cam(name, host, **kw):
    return {"name": name, "host": host, "channel": 0, **kw}


def download(d, c, tmp_path, d0=DAY, d1=None, stream="main", force=False):
    end = (d1 or d0).replace(hour=23, minute=59, second=59)
    return d.download_camera(c, "u", "p", d0, end, tmp_path, stream, force)


def run_main(d, monkeypatch, tmp_path, cameras, *argv):
    config = {"cameras": cameras, "username": "u", "output_dir": str(tmp_path)}
    monkeypatch.setattr(d, "load_config", lambda: config)
    monkeypatch.setattr("sys.argv", ["reolink-downloader.py", *argv])
    monkeypatch.setattr(d.signal, "signal", lambda *a: None)
    try:
        d.main()
    except SystemExit as e:
        return e.code or 0
    return 0


def test_connection_loss_of_one_camera_does_not_stop_the_others(downloader, camera, tmp_path, monkeypatch, capsys):
    camera.vods = {"h1": [Vod(DAY.replace(hour=i), name=f"a{i}") for i in range(5)],
                   "h2": [Vod(DAY, [b"x", ClientError("weg")], "b0"), Vod(DAY.replace(hour=1), name="b1")]}
    rc = run_main(downloader, monkeypatch, tmp_path, [cam("c1", "h1"), cam("c2", "h2")], "-d", "2026-12-01")
    assert len(list(tmp_path.glob("c1_h1/*/*.mp4"))) == 5
    assert [p.name for p in tmp_path.glob("c2_h2/*/*")] == ["2026-12-01_01-00-00.mp4"]
    assert rc == 1
    assert "2026-12-01_00-00-00.mp4 nicht geladen" in capsys.readouterr().out
    assert camera.log.count("logout") == 2 and camera.open == 0


def test_full_disk_stops_only_this_camera(downloader, camera, tmp_path, capsys):
    camera.vods = {"h1": [Vod(DAY, [OSError(errno.ENOSPC, "voll")]), Vod(DAY.replace(hour=1))]}
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path)) == 0
    assert sum(1 for x in camera.log if x[0] == "download") == 1
    assert "Datenträger voll" in capsys.readouterr().out


def test_failed_day_is_named_at_the_end(downloader, camera, tmp_path, monkeypatch, capsys):
    camera.vods = {"h1": [Vod(DAY), Vod(DAY + timedelta(days=2))]}
    camera.fail_days = {datetime(2026, 12, 2).date(): 99}
    rc = run_main(downloader, monkeypatch, tmp_path, [cam("c1", "h1")], "--from", "2026-12-01", "--to", "2026-12-03")
    out = capsys.readouterr().out
    assert rc == 1 and "Fertig!" not in out
    assert "c1: 2026-12-02 nicht abgefragt" in out.split("ACHTUNG")[1]
    assert len(list(tmp_path.glob("c1_h1/*/*.mp4"))) == 2


def test_failed_day_is_retried(downloader, camera, tmp_path):
    camera.vods = {"h1": [Vod(DAY)]}
    camera.fail_days = {DAY.date(): 2}
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path)) == 1


def test_list_names_failed_days(downloader, camera, tmp_path, monkeypatch, capsys):
    camera.vods = {"h1": [Vod(DAY)]}
    camera.fail_days = {datetime(2026, 12, 2).date(): 99}
    rc = run_main(downloader, monkeypatch, tmp_path, [cam("c1", "h1")],
                  "-l", "--from", "2026-12-01", "--to", "2026-12-02")
    assert rc == 1 and "2026-12-02 nicht abgefragt" in capsys.readouterr().out


def test_partial_clip_is_loaded_again(downloader, camera, tmp_path):
    c = cam("c1", "h1")
    camera.vods = {"h1": [Vod(DAY, b"abc")]}
    asyncio.run(download(downloader, c, tmp_path))
    camera.vods = {"h1": [Vod(DAY, b"a" * 900)]}
    assert asyncio.run(download(downloader, c, tmp_path)) == 1
    assert next(tmp_path.glob("c1_h1/*/*.mp4")).stat().st_size == 900
    assert asyncio.run(download(downloader, c, tmp_path)) == 0      # jetzt vollständig


def test_running_recording_is_left_out(downloader, camera, tmp_path, capsys):
    now = datetime.now().replace(microsecond=0)
    camera.vods = {"h1": [Vod(now - timedelta(minutes=5), end=now)]}
    day = (now - timedelta(minutes=5)).replace(hour=0, minute=0, second=0)
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path, day)) == 0
    assert not list(tmp_path.glob("**/*.mp4"))
    assert "werden noch aufgenommen" in capsys.readouterr().out


def test_failed_login_step_logs_out(downloader, camera, tmp_path):
    camera.fail_host_data = True
    asyncio.run(download(downloader, cam("c1", "h1"), tmp_path))
    assert camera.log[-1] == "logout"


def test_sub_stream_has_its_own_folder(downloader, camera, tmp_path):
    camera.vods = {"h1": [Vod(DAY)]}
    asyncio.run(download(downloader, cam("c1", "h1"), tmp_path, stream="sub"))
    assert [p.name for p in tmp_path.iterdir()] == ["c1_sub_h1"]


def test_config_with_umlaut(downloader, tmp_path, monkeypatch):
    monkeypatch.setattr("locale.getpreferredencoding", lambda *a: "cp1252")
    for encoding in ("utf-8", "cp1252"):
        f = tmp_path / f"{encoding}.json"
        f.write_text('{"cameras": [{"name": "Einfahrt Süd"}]}', encoding=encoding)
        monkeypatch.setattr(downloader, "CONFIG_PATH", f)
        assert downloader.load_config()["cameras"][0]["name"] == "Einfahrt Süd"


def test_ctrl_c_stops_listing(downloader, camera, tmp_path):
    camera.on_query = lambda: setattr(downloader, "_shutdown", len(camera.queries) >= 3)
    asyncio.run(downloader.list_camera(cam("c1", "h1"), "u", "p", DAY - timedelta(days=90), DAY, "main"))
    assert len(camera.queries) == 3 and camera.log[-1] == "logout"


def test_second_ctrl_c_ends_at_once(downloader):
    downloader.handle_sigint(None, None)
    assert downloader._shutdown
    with pytest.raises(SystemExit):
        downloader.handle_sigint(None, None)


def test_busy_day_is_split(downloader, camera, tmp_path):
    """Kamera liefert höchstens 200 Ergebnisse je Abfrage."""
    camera.limit = 200
    camera.vods = {"h1": [Vod(DAY + timedelta(seconds=90 * i)) for i in range(900)]}
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path)) == 900
    names = [x[1] for x in camera.log if x[0] == "download"]
    assert len(names) == len(set(names))
    assert len(camera.queries) < 40


def test_full_smallest_section_warns_and_ends(downloader, camera, tmp_path):
    camera.limit = 200
    camera.vods = {"h1": [Vod(DAY.replace(hour=8), name=f"x{i}") for i in range(300)]}
    vods, problem = asyncio.run(downloader.list_vods(camera.host("h1", "u", "p"), 0, DAY, DAY.replace(hour=23)))
    assert len(vods) == 200 and "unvollständig" in problem
    assert len(camera.queries) <= 100


def test_camera_that_ignores_the_time_ends(downloader, camera):
    async def request(**kw):
        camera.queries.append(kw)
        return None, vods
    vods = [Vod(DAY + timedelta(minutes=i)) for i in range(200)]
    host = camera.host("h1", "u", "p")
    host.request_vod_files = request
    found, problem = asyncio.run(downloader.list_vods(host, 0, DAY, DAY.replace(hour=23)))
    assert len(found) == 200 and problem and len(camera.queries) <= 100


TWICE = datetime(2026, 10, 25, 2, 15)       # doppelte Stunde beim Zurückstellen der Uhr


def test_same_start_second_keeps_both_clips(downloader, camera, tmp_path):
    camera.vods = {"h1": [Vod(TWICE, b"AAA", "s1"), Vod(TWICE, b"BBBBB", "s2")]}
    day = TWICE.replace(hour=0, minute=0)
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path, day)) == 2
    assert asyncio.run(download(downloader, cam("c1", "h1"), tmp_path, day)) == 0
    assert {p.name: p.read_bytes() for p in tmp_path.glob("c1_h1/*/*")} == \
        {"2026-10-25_02-15-00.mp4": b"AAA", "2026-10-25_02-15-00_2.mp4": b"BBBBB"}


def test_https_is_optional(downloader, camera, tmp_path, monkeypatch):
    run_main(downloader, monkeypatch, tmp_path, [cam("c1", "h1"), cam("c2", "h2", use_https=True)], "-d", "2026-12-01")
    assert {x for x in camera.log if x[0].startswith("http")} == {("http", "h1"), ("https", "h2")}


def make_part(folder, name, age_h):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_bytes(b"x")
    t = datetime.now().timestamp() - age_h * 3600
    os.utime(p, (t, t))


def test_old_parts_are_removed(downloader, camera, tmp_path):
    folder = tmp_path / "c1_h1" / "2026-11-01"
    for name, age in (("2026-11-01_10-00-00.mp4.ab12_xyz.part", 48), ("2026-11-01_10-00-00.part", 48),
                      ("2026-11-01_11-00-00.mp4.ab12_xyz.part", 1), ("eigene.part", 48)):
        make_part(folder, name, age)
    camera.vods = {"h1": [Vod(DAY)]}
    asyncio.run(download(downloader, cam("c1", "h1"), tmp_path))
    assert sorted(p.name for p in folder.iterdir()) == ["2026-11-01_11-00-00.mp4.ab12_xyz.part", "eigene.part"]
