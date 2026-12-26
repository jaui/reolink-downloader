"""static/app.js in echtem Chromium gegen den Viewer auf 127.0.0.1 mit erfundenen Daten.

Braucht playwright und Chromium (c:\\localapps\\chromium oder CHROMIUM_EXE), sonst werden die Tests übersprungen."""

import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest

from conftest import CLIP, Viewer, load, main_track, track

sync_api = pytest.importorskip("playwright.sync_api")
CLIP2 = "2026-12-01_15-10-00"
EV1, EV2 = f"garage2/{CLIP}", f"garage2/{CLIP2}"


def chromium_exe():
    if os.environ.get("CHROMIUM_EXE"):
        return os.environ["CHROMIUM_EXE"]
    return next((str(p) for p in Path(r"c:\\localapps\\chromium").rglob("chrome.exe")), None)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(executable_path=chromium_exe())
        except sync_api.Error as e:
            pytest.skip(f"Chromium fehlt: {str(e).splitlines()[0]}")
        yield b
        b.close()


class Ui:
    """Viewer mit Server, der auf Wunsch langsam oder mit Fehlern antwortet."""

    def __init__(self, viewer, browser):
        from flask import abort, request
        from werkzeug.serving import make_server
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        self.v, self.browser, self.pages = viewer, browser, []
        self.posts, self.delay, self.fail = [], 0, set()       # fail: Pfade, die 500 liefern
        self.errors = []

        @viewer.m.app.before_request
        def intercept():
            if request.method == "POST":
                self.posts.append(request.get_json())
                time.sleep(self.delay)
            if request.path in self.fail:
                abort(500)
        self.server = make_server("127.0.0.1", 0, viewer.m.app, threaded=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/"

    def open(self, ev="", wide=True, wait=".card", **params):
        page = self.browser.new_page(viewport={"width": 1200 if wide else 390, "height": 800})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.pages.append(page)
        params = {"at": CLIP[:10], **({"ev": ev} if ev else {}), **params}
        page.goto(self.base + "#" + "&".join(f"{k}={v}" for k, v in params.items()))
        page.wait_for_selector(".track" if ev else wait)
        page.wait_for_timeout(200)          # Statusabfrage nach dem Laden
        return page

    def close(self):
        for p in self.pages:
            p.close()
        self.server.shutdown()


@pytest.fixture
def ui(tmp_path, browser):
    v = Viewer(load("viewer_ui", "viewer.py"), tmp_path)
    v.events([track(CLIP, "person", 1, 0, 5), track(CLIP, "car", 2, 1, 6), track(CLIP2, "car", 3, 0, 5)])
    ui = Ui(v, browser)
    yield ui
    ui.close()
    assert ui.errors == []


def saved(ui, n=1):
    """Warten, bis n Speicherungen angekommen sind."""
    end = time.time() + 5
    while len(ui.posts) < n and time.time() < end:
        ui.pages[-1].wait_for_timeout(50)
    ui.pages[-1].wait_for_timeout(200)
    return ui.posts


@pytest.mark.parametrize("wide", [True, False])
def test_failed_save_stays_visible(ui, wide):
    """Runde 2, Befund 13: bestätigen, sofort weiterblättern, der Server antwortet mit 500."""
    page = ui.open(EV1, wide)
    ui.fail, ui.delay = {"/api/label"}, 0.3
    page.keyboard.press("b")
    page.keyboard.press("ArrowRight")
    page.wait_for_function("renderedEv.endsWith('15-10-00')")
    bar = page.locator("#warnings")
    sync_api.expect(bar).to_contain_text("Nicht gespeichert: Di., 01.12.2026 15:00:0")
    sync_api.expect(bar).to_contain_text("HTTP 500")
    assert bar.is_visible() and page.evaluate(
        "(() => { const r = document.querySelector('#warnings').getBoundingClientRect();"
        " return !!document.elementFromPoint(r.left + 20, r.top + r.height / 2).closest('#warnings'); })()")
    page.evaluate("load()")                 # die minütliche Aktualisierung lässt den Hinweis stehen
    page.wait_for_timeout(300)
    page.locator("[data-open]").click()
    page.wait_for_function("renderedEv.endsWith('15-00-00')")
    assert page.evaluate("selKey") == ui.posts[0]["key"]
    ui.fail = set()
    page.keyboard.press("b")                # jetzt klappt es: Hinweis weg
    sync_api.expect(bar).to_be_hidden()
    assert ui.v.db()


@pytest.fixture
def vehicles(ui):
    ui.v.m.WATCHLIST_FILE.write_text(json.dumps({"AB CD 1": "Eins", "BF F 22": "Zwei", "BX Y 3": "Drei"}))
    page = ui.open(EV2)
    page.locator("#rv-veh").focus()
    return page


def test_vehicle_by_keyboard(ui, vehicles):
    """Runde 2, Befund 14: "BF" tippen darf nicht nach dem ersten Buchstaben speichern und F als Kürzel nehmen."""
    for k in "BF":
        vehicles.keyboard.press(k)
        vehicles.wait_for_timeout(200)
    assert ui.posts == [] and vehicles.evaluate("document.activeElement.id") == "rv-veh"
    vehicles.keyboard.press("Enter")
    assert [p["vehicle"] for p in saved(ui)] == ["BF F 22"]
    assert vehicles.evaluate("document.activeElement.id") == "rv-veh"
    sync_api.expect(vehicles.locator(".track .badge.plate")).to_contain_text("BF F 22")
    vehicles.keyboard.press("F")            # weiter in der Liste, kein Kürzel
    vehicles.wait_for_timeout(200)
    assert len(ui.posts) == 1


def test_vehicle_by_arrow_keys(ui, vehicles):
    for _ in range(3):
        vehicles.keyboard.press("ArrowDown")
        vehicles.wait_for_timeout(100)
    vehicles.keyboard.press("Tab")          # Verlassen der Liste speichert
    assert [p["vehicle"] for p in saved(ui)] == ["BX Y 3"]


def test_vehicle_escape_and_error(ui, vehicles):
    vehicles.keyboard.press("B")
    vehicles.keyboard.press("Escape")
    vehicles.keyboard.press("Tab")
    vehicles.wait_for_timeout(200)
    assert ui.posts == [] and ui.v.db() == {}
    vehicles.locator("#rv-veh").focus()
    ui.fail = {"/api/label"}
    vehicles.keyboard.press("B")
    vehicles.keyboard.press("Enter")
    saved(ui)
    ui.fail = set()
    vehicles.keyboard.press("Enter")        # nach einem Fehler noch einmal versuchen
    assert len(saved(ui, 2)) == 2 and [x["vehicle"] for x in ui.v.db().values()] == ["BF F 22"]


def test_vehicle_by_mouse(ui, vehicles):
    vehicles.locator("#rv-veh").dispatch_event("pointerdown")
    vehicles.locator("#rv-veh").select_option("BF F 22")
    assert [p["vehicle"] for p in saved(ui)] == ["BF F 22"]


def test_confirm_belongs_to_the_selected_track(ui):
    """Runde 2, Befund 12: Auto als LKW speichern, währenddessen die Person wählen und bestätigen."""
    page = ui.open(EV1)
    page.locator(".track", has_text="Auto").click()
    ui.delay = 0.7
    page.keyboard.press("l")
    page.locator(".track", has_text="Person").click()
    page.keyboard.press("b")
    assert "gespeichert" not in page.locator("#rv-msg").inner_text()
    saved(ui, 2)
    page.wait_for_function("saving === 0")
    assert {k.split("/")[2]: x["cls"] for k, x in ui.v.db().items()} == {"car": "truck", "person": "person"}


@pytest.mark.parametrize("wide", [True, False])
def test_page_works_with_the_security_headers(ui, wide):
    """Runde 2, Befund 17: Skript, Aussehen, Bilder und Video laufen mit nosniff und X-Frame-Options."""
    clip = ui.v.root / "garage2_sub_192.0.2.1" / CLIP[:10] / f"{CLIP}.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"kein echtes Video")
    crop = ui.v.det / "garage2/crops/a.jpg"
    crop.parent.mkdir(parents=True, exist_ok=True)
    import cv2
    import numpy
    crop.write_bytes(cv2.imencode(".jpg", numpy.zeros((40, 60, 3), "uint8"))[1].tobytes())
    ui.v.events([track(CLIP, "person", 1, 0, 5, crop="a.jpg")])
    page = ui.open(EV1, wide)
    page.wait_for_function("document.querySelector('#bigcrop').naturalWidth === 60")
    assert page.evaluate("document.querySelector('video') !== null && getComputedStyle(document.body).margin === '0px'")
    page.evaluate("document.body.append(Object.assign(document.createElement('iframe'), { src: '/?eingebettet' }))")
    page.wait_for_timeout(500)
    assert not any(f.query_selector("#main") for f in page.frames[1:])          # nicht einmal vom Viewer selbst


def test_clicks_and_focus_survive_the_status_update(ui):
    """Runde 2, Befund 25"""
    page = ui.open()
    page.evaluate("document.querySelector('.card').dataset.mark = 'x'")
    page.evaluate("loadStatus()")
    page.wait_for_timeout(200)
    assert page.locator("[data-mark]").count() == 1         # nichts geändert, nichts neu gezeichnet

    def job(done):
        (ui.v.root / "status").mkdir(exist_ok=True)
        (ui.v.root / "status/garage2_sub.json").write_text(json.dumps({
            "camera": "garage2", "stream": "sub", "state": "fertig", "updated": "2026-12-01T10:00:00",
            "days": {CLIP[:10]: {"clips": 9, "done": done}}}), encoding="utf-8")
    job(1)
    page.locator(f".card[data-ev='{EV2}']").focus()
    page.evaluate("loadStatus()")
    sync_api.expect(page.locator("#main")).to_contain_text("geladen 11 %")
    assert page.evaluate("document.activeElement.dataset.ev") == EV2
    job(2)
    box = page.locator(f".card[data-ev='{EV2}']").bounding_box()
    page.mouse.move(box["x"] + 20, box["y"] + 20)
    page.mouse.down()
    page.evaluate("loadStatus()")
    page.wait_for_timeout(200)
    page.mouse.up()
    page.wait_for_selector(".track")
    assert page.evaluate("S.ev") == EV2
    sync_api.expect(page.locator("#main")).to_contain_text("geladen 22 %")


@pytest.mark.parametrize("wide", [True, False])
def test_load_error_is_shown(ui, wide):
    """Runde 2, Befund 26"""
    ui.fail = {"/api/events"}
    page = ui.open(wide=wide, wait="[data-retry]")
    text = page.locator("#main")
    sync_api.expect(text).to_contain_text("Ereignisse nicht geladen: HTTP 500")
    ui.fail = set()
    page.locator("[data-retry]").click()
    page.wait_for_selector(".card")
    ui.fail = {"/api/events"}
    page.evaluate("load()")
    sync_api.expect(page.locator("#warnings")).to_contain_text("Anzeige nicht aktuell")
    assert page.locator(".card").count() == 2               # die alten Daten bleiben stehen
    ui.fail = set()
    page.locator("#warnings [data-retry]").click()
    sync_api.expect(page.locator("#warnings")).to_be_hidden()


def test_hanging_save_does_not_block_the_next(ui):
    page = ui.open(EV1)
    page.evaluate("LIMIT_S.save = 0.5")
    ui.delay = 2
    page.keyboard.press("b")
    page.wait_for_timeout(100)
    ui.delay = 0
    page.keyboard.press("ArrowRight")
    page.keyboard.press("b")
    sync_api.expect(page.locator("#warnings")).to_contain_text("keine Antwort nach 0.5 s")
    page.wait_for_function("saving === 0")
    assert any(CLIP2 in k for k in ui.v.db())


def test_leaving_while_saving_asks(ui):
    page = ui.open(EV1)
    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.accept()))
    ui.delay = 1
    page.keyboard.press("b")
    page.wait_for_timeout(100)
    page.reload()
    assert asked == ["beforeunload"]


def test_car_from_the_main_stream_is_visible(ui):
    """Runde 2, Befund 29: ohne Kennzeichen und ohne Angabe zur Bewegung (ältere Zeile)."""
    ui.v.events([])
    ui.v.plates([main_track(CLIP, 1, 0, 5), main_track(CLIP2, 2, 0, 5, path=.01)])
    page = ui.open(f"garage2/{CLIP}")
    assert page.locator(".card").count() == 1               # das nachweislich stehende bleibt ausgeblendet
    sync_api.expect(page.locator(".track")).to_contain_text("Bewegung unbekannt")
