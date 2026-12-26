import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import SRC, load
from timelapse import FFMPEG


@pytest.fixture
def tl():
    return load("timelapse_under_test", "timelapse.py")


def run(tl, monkeypatch, root, *argv):
    """main() bis zur Bildauswahl; gibt (Auswahl, Ausgabedatei) zurück."""
    result = []
    monkeypatch.setattr(tl, "build_output", lambda selected, path: result.extend([selected, path]))
    monkeypatch.setattr(tl, "get_video_fps", lambda p: 10.0)
    monkeypatch.setattr(tl.signal, "signal", lambda *a: None)
    monkeypatch.setattr("sys.argv", ["timelapse.py", "--input-dir", str(root), "--output-dir", "out", *argv])
    tl.main()
    return result


def clips(root, *starts):
    for t in starts:
        p = root / f"{t:%Y-%m-%d}" / f"{t:%Y-%m-%d_%H-%M-%S}.mp4"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()


def evening(day, n=20):
    return [datetime(2026, 2, day, 16) + timedelta(minutes=10 * i) for i in range(n)]


def test_cameras_get_their_own_file(tl, monkeypatch, tmp_path):
    names = []
    for folder in ("garage2_192.0.2.1", "schuppen2_192.0.2.2", "cam1_192.0.2.3", "cam1_sub_192.0.2.3"):
        clips(tmp_path / folder, *evening(12))
        names.append(run(tl, monkeypatch, tmp_path / folder, "--date", "2026-02-12")[1].name)
    assert names == ["timelapse_garage2_2026-02-12.mp4", "timelapse_schuppen2_2026-02-12.mp4",
                     "timelapse_cam1_2026-02-12.mp4", "timelapse_cam1_sub_2026-02-12.mp4"]


def test_several_days_reach_the_wanted_length(tl, monkeypatch, tmp_path):
    clips(tmp_path, *(t for d in range(1, 11) for t in evening(d)))
    selected, _ = run(tl, monkeypatch, tmp_path, "--date", "all", "--total-frames", "100")
    assert len(selected) == 100
    assert {f[0].day for f in selected} == set(range(1, 11))


def test_dates_are_sorted_and_unique(tl, monkeypatch, tmp_path):
    clips(tmp_path, *evening(12), *evening(13))
    selected, path = run(tl, monkeypatch, tmp_path, "--date", "2026-02-13,2026-02-12,2026-02-13",
                         "--total-frames", "20")
    assert {f[0].day for f in selected} == {12, 13} and path.name.endswith("2026-02-12_2026-02-13.mp4")


def test_single_day_is_unchanged(tl):
    frames = [(t, Path("x"), 0) for t in evening(12)]
    selected = tl.select_evenly(frames, 7, frames[0][0], frames[-1][0])
    assert [f[0].strftime("%H:%M") for f in selected][::6] == ["16:00", "19:10"] and len(selected) == 7


def test_window_over_midnight(tl, monkeypatch, tmp_path):
    day = datetime(2026, 2, 12)
    clips(tmp_path, *(day + timedelta(hours=h) for h in (3, 12, 21, 23, 26, 29, 31, 47)))
    selected, _ = run(tl, monkeypatch, tmp_path, "--date", "2026-02-12", "--day-start", "22:00", "--day-end", "06:00")
    assert [f[0].strftime("%d %H") for f in selected] == ["12 23", "13 02", "13 05"]


def test_default_is_yesterday(tl, monkeypatch, tmp_path):
    yesterday = datetime.now().replace(hour=17, minute=0, second=0, microsecond=0) - timedelta(days=1)
    clips(tmp_path, yesterday, *evening(12))
    selected, _ = run(tl, monkeypatch, tmp_path)
    assert [f[0] for f in selected] == [yesterday]


def test_filename_of_a_second_clip(tl):
    assert tl.parse_video_start(Path("2026-10-25_02-15-00_2.mp4")) == datetime(2026, 10, 25, 2, 15)
    assert tl.parse_video_start(Path("2026-10-25_02-15-00 - Kopie.mp4")) is None


@pytest.mark.skipif(not Path(FFMPEG).exists(), reason="ffmpeg fehlt")
def test_failed_build_keeps_the_old_file(tl, tmp_path):
    """Runde 2, Befund 31: ungerade Bildgröße, ffmpeg bricht ab."""
    out = tmp_path / "timelapse_x.mp4"

    def build(size):
        for f in tmp_path.glob("*.jpg"):
            f.unlink()
        subprocess.run([tl.FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=5:duration=1",
                        str(tmp_path / "frame_%06d.jpg")], check=True)
        tl.build_timelapse(tmp_path, out, 5, None, None)
    build("320x240")
    good = out.read_bytes()
    with pytest.raises(subprocess.CalledProcessError):
        build("321x241")
    assert out.read_bytes() == good and [p.name for p in tmp_path.glob("*.mp4")] == [out.name]
    build("160x120")
    assert out.read_bytes() not in (b"", good) and [p.name for p in tmp_path.glob("*.mp4")] == [out.name]
