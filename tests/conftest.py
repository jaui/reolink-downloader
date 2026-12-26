"""Gemeinsame Attrappen: die Tests brauchen weder Kamera, Netz, Passwortspeicher noch Modelle.

Mit der Umgebungsvariablen REOLINK_SRC lässt sich ein anderer Quellstand prüfen."""

import asyncio
import importlib.util
import json
import os
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SRC = Path(os.environ.get("REOLINK_SRC") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(SRC))


def _module(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m


class ReolinkError(Exception):
    pass


class ClientError(Exception):
    """Wie in aiohttp: weder ReolinkError noch OSError."""


class YOLO:
    """Findet nichts; Tests setzen bei Bedarf eine eigene Attrappe ein."""
    names = {}

    def __init__(self, path):
        pass

    def track(self, *a, **k):
        return [types.SimpleNamespace(boxes=types.SimpleNamespace(id=None))]


_module("keyring", get_password=lambda service, user: "erfunden", set_password=lambda *a: None)
_module("aiohttp", ClientError=ClientError)
_module("reolink_aio")
_module("reolink_aio.api", Host=None)
_module("reolink_aio.exceptions", ReolinkError=ReolinkError)
_module("ultralytics", YOLO=YOLO)
_module("truststore", inject_into_ssl=lambda: None)


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, SRC / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Vod:
    """Aufnahme auf der Kamera-Attrappe."""

    def __init__(self, start, data=b"abc", name=None, seconds=10, end=None, size=None):
        self.start_time, self.end_time = start, end or start + timedelta(seconds=seconds)
        self.duration = timedelta(seconds=seconds)
        self.data = data if isinstance(data, list) else [data]     # Blöcke oder Fehler
        # Angabe der Kamera; darf von dem abweichen, was sie liefert
        self.size = sum(len(x) for x in self.data if isinstance(x, bytes)) if size is None else size
        self.file_name = name or f"Rec_{start:%Y%m%d_%H%M%S}"


class Camera:
    """Attrappe für reolink_aio.api.Host mit gemeinsamem Zustand je Test."""

    def __init__(self):
        self.vods = {}              # Adresse -> [Vod]
        self.fail_days = {}         # Datum -> verbleibende Fehlschläge
        self.fail_host_data = False
        self.limit = None           # höchstens so viele Ergebnisse je Abfrage
        self.log = []
        self.queries = []
        self.open = 0
        self.on_query = None

    def host(self, address, username, password, use_https=False, stream="main"):
        cam = self
        cam.log.append(("https" if use_https else "http", address))

        class Host:
            async def login(self):
                cam.log.append("login")

            async def get_host_data(self):
                if cam.fail_host_data:
                    raise ReolinkError("Timeout")

            async def logout(self):
                cam.log.append("logout")

            async def request_vod_files(self, channel, start, end, stream=None):
                cam.queries.append((start, end, stream))
                if cam.on_query:
                    cam.on_query()
                if cam.fail_days.get(start.date(), 0) > 0:
                    cam.fail_days[start.date()] -= 1
                    raise ReolinkError("Timeout")
                hits = [v for v in cam.vods.get(address, [])
                        if v.end_time.replace(tzinfo=None) >= start and v.start_time.replace(tzinfo=None) <= end]
                return None, hits[:cam.limit]

            async def download_vod(self, filename):
                vod = next(v for v in cam.vods[address] if v.file_name == filename)
                parts = list(vod.data)
                cam.open += 1
                cam.log.append(("download", filename))

                async def read(n):
                    await REAL_SLEEP(0)
                    part = parts.pop(0) if parts else b""
                    if isinstance(part, Exception):
                        raise part
                    return part

                def close():
                    cam.open -= 1
                return types.SimpleNamespace(stream=types.SimpleNamespace(read=read), close=close)
        return Host()


REAL_SLEEP = asyncio.sleep


@pytest.fixture
def camera(monkeypatch):
    async def no_sleep(seconds, *a):
        await REAL_SLEEP(0)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)      # Wartezeiten vor Wiederholungen
    return Camera()


@pytest.fixture
def clock(camera, monkeypatch):
    """clock(modul, zeit): Uhr stellen; asyncio.sleep lässt sie weiterlaufen. Gibt eine Abfrage der Uhr zurück."""
    def start(module, at):
        import clip_common
        time = [at]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return time[0].astimezone(tz) if tz else time[0]

        async def sleep(seconds, *a):
            time[0] += timedelta(seconds=seconds)
            await REAL_SLEEP(0)
        monkeypatch.setattr(asyncio, "sleep", sleep)
        for m in (clip_common, module):
            monkeypatch.setattr(m, "datetime", Clock)
        return lambda: time[0]
    return start


@pytest.fixture
def downloader(camera):
    m = load("reolink_downloader_under_test", "reolink-downloader.py")
    m.Host = camera.host
    return m


@pytest.fixture
def fetcher(camera):
    m = load("fetch_clips_under_test", "fetch_clips.py")
    m.Host = camera.host
    return m


CLIP = "2026-12-01_15-00-00"


def track(clip, cls, nr, t0, t1, **kw):
    """Zeile in events.jsonl (Format v2)."""
    return {"v": 2, "video": f"{clip[:10]}/{clip}.mp4", "cls": cls, "track": nr, "t_first": t0, "t_last": t1,
            "best_t": t0, "max_area": 0.1, "path": 0.2, "max_conf": 0.9, "conf_track": 0.9, "n": 20, **kw}


def main_track(clip, nr, t0, t1, plate=None, **kw):
    """Zeile in plates/tracks.jsonl."""
    reads = [{"t": t0, "text": plate, "conf": 0.9, "png": "x.png"}] if plate else []
    return {"video": clip + ".mp4", "cls": "car", "track": nr, "t_first": t0, "t_last": t1, "best_t": t0,
            "max_area": 0.1, "ir": False, "reads": reads, **kw}


class Viewer:
    """viewer.py mit künstlichen Daten in einem temporären Ordner."""

    def __init__(self, module, root):
        self.m, self.root, self.det = module, root, root / "detections"
        (self.det / "garage2" / "crops").mkdir(parents=True)
        (self.det / "plates").mkdir()
        module.WATCHLIST_FILE = root / "watchlist.json"
        module.CFG.clear()
        module.CFG.update(config={"cameras": [{"name": "garage2", "host": "192.0.2.1"},
                                              {"name": "hof", "host": "192.0.2.2"}]},
                          output_dir=root, det_dir=self.det, plates_camera="garage2", db_path=self.det / "labels.db")
        module.init_db()
        self.client = module.app.test_client()

    def write(self, rel, rows, mode="w"):
        (self.det / rel).parent.mkdir(parents=True, exist_ok=True)
        with open(self.det / rel, mode, encoding="utf-8") as f:
            f.write("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))
        self.m._cache["key"] = None

    def events(self, rows, mode="w", camera="garage2"):
        self.write(f"{camera}/events.jsonl", rows, mode)

    def plates(self, rows, mode="w"):
        self.write("plates/tracks.jsonl", rows, mode)

    def done_v2(self, *lines):
        self.write("garage2/done_v2.txt", lines)

    def get(self):
        r = self.client.get("/api/events")
        assert r.status_code == 200
        return r.json

    def tracks(self):
        return {t["key"]: t for e in self.get()["events"] for t in e["tracks"]}

    def track_list(self):
        return [t for e in self.get()["events"] for t in e["tracks"]]

    def label(self, key, **body):
        return self.client.post("/api/label", json={"key": key, **body})

    def db(self):
        with self.m.db() as con:
            return {r["key"]: dict(r) for r in con.execute("SELECT * FROM labels")}


@pytest.fixture
def viewer(tmp_path):
    return Viewer(load("viewer_under_test", "viewer.py"), tmp_path)
