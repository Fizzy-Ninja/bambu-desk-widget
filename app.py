"""Bambu Desk Widget: a small always-on-top window with live stats for a Bambu Lab printer.

Run:  pythonw app.py          (normal)
      python app.py --demo    (fake X2D data, no account needed)
"""
from __future__ import annotations

import base64
import io
import json
import logging
import sys
import threading
import time
import webbrowser
import winreg
from pathlib import Path

import pystray
import webview
from PIL import Image, ImageDraw

import settings_store as store
from bambu_cloud import AuthError, BambuCloud, LoginState, Session, StatusStream
from printer_state import AlertTracker, PowerHistory, PrinterState, estimate_power, fmt_minutes

HERE = Path(__file__).resolve().parent
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "BambuDeskWidget"
HISTORY_FILE = store.APP_DIR / "power_history.json"
RANGES = {"30m": 1800, "2h": 7200, "8h": 28800}
DEMO = "--demo" in sys.argv

store.APP_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(filename=store.APP_DIR / "widget.log", level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bambu.app")


class Controller:
    def __init__(self):
        self.settings = store.load()
        self.window: webview.Window | None = None
        self.tray: pystray.Icon | None = None
        self.cloud = BambuCloud(self.settings.get("region", "global"))
        self.session: Session | None = None
        self.login_state: LoginState | None = None
        self.stream: StatusStream | None = None
        self.printers: list[dict] = []
        self.printer: dict | None = None
        self.state = PrinterState()
        self.alerts = AlertTracker()
        self.screen = "loading"
        self.conn = ("connecting", "")
        self.message = ""
        self.cover_id = ""          # id of the thumbnail the page has
        self._cover_job = None      # job name the thumbnail belongs to
        self._cover_tries = 0
        self._cover_next = 0.0
        self.history = PowerHistory(self._load_history())
        self._history_saved = time.time()
        self._dirty = threading.Event()
        self._lock = threading.Lock()

    # ---------- startup ----------
    def boot(self) -> None:
        threading.Thread(target=self._ui_loop, daemon=True).start()
        if DEMO:
            self.printer = {"serial": "DEMO", "name": "X2D (demo)", "model": "X2D", "online": True}
            self.screen = "status"
            self.conn = ("connected", "")
            now = time.time()  # two hours of sample history so the graph has something to show
            for i in range(480):
                t = now - 7200 + i * 15
                age = t - (now - 5400)
                w = 14 if age < 0 else 860 if age < 300 else int(200 + 15 * __import__("math").sin(t / 300))
                self.history.add(w, t)
            threading.Thread(target=self._demo_loop, daemon=True).start()
            self.push()
            return
        saved = store.load_session(self.settings)
        if not saved:
            self.show("login")
            return
        try:
            self.session = Session.from_dict(saved)
            self.cloud = BambuCloud(self.session.region)
            if self.session.expires_at and self.session.expires_at - time.time() < 7 * 86400:
                self._set_session(self.cloud.refresh(self.session))
            self._load_printers()
        except AuthError as e:
            self.show("login", str(e))
        except Exception as e:
            log.exception("Startup failed")
            self.show("login", f"Couldn't reach Bambu Cloud: {e}")

    def _set_session(self, s: Session) -> None:
        self.session = s
        store.save_session(self.settings, s.to_dict())

    def _load_printers(self) -> None:
        self.printers = self.cloud.list_printers(self.session)
        if not self.printers:
            self.show("login", "No printers are linked to this Bambu account.")
            return
        wanted = self.settings.get("printer")
        match = next((p for p in self.printers if p["serial"] == wanted), None)
        if match:
            self.select_printer(match["serial"])
        elif len(self.printers) == 1:
            self.select_printer(self.printers[0]["serial"])
        else:
            self.show("pick")

    def select_printer(self, serial: str) -> None:
        self.printer = next((p for p in self.printers if p["serial"] == serial), None)
        if not self.printer:
            return
        if self.settings.get("printer") != serial:
            self.history = PowerHistory()  # a different printer: start its graph fresh
        self.settings["printer"] = serial
        store.save(self.settings)
        self.state = PrinterState()
        self.alerts = AlertTracker()
        self._start_stream()
        self.show("status")

    def _start_stream(self) -> None:
        if self.stream:
            self.stream.stop()
        self.stream = StatusStream(self.session, self.printer["serial"], self._on_report, self._on_conn)
        self.stream.start()

    # ---------- print thumbnail ----------
    def _check_cover(self) -> None:
        with self._lock:
            job = self.state.raw.get("subtask_name") or self.state.raw.get("gcode_file") or ""
            state = str(self.state.raw.get("gcode_state") or "").upper()
        if not job or state in ("IDLE", ""):
            return
        if job != self._cover_job:
            self._cover_job, self._cover_tries, self._cover_next = job, 0, 0.0
            self._set_cover("", "")
        # The cloud can take a minute to list a new job, so retry a few times.
        if self.cover_id or self._cover_tries >= 6 or time.time() < self._cover_next:
            return
        self._cover_tries += 1
        self._cover_next = time.time() + 60
        threading.Thread(target=self._fetch_cover, args=(job,), daemon=True).start()

    def _fetch_cover(self, job: str) -> None:
        try:
            if DEMO:
                result = ("demo", demo_thumbnail())
            else:
                result = self.cloud.latest_task_cover(self.session, self.printer["serial"])
        except Exception:
            log.exception("Couldn't fetch print thumbnail")
            return
        if result and job == self._cover_job:
            task_id, data = result
            mime = "image/png" if data[1:4] == b"PNG" else "image/jpeg"
            self._set_cover(task_id, f"data:{mime};base64,{base64.b64encode(data).decode()}")

    def _set_cover(self, cover_id: str, data_uri: str) -> None:
        self.cover_id = cover_id
        if self.window:
            try:
                self.window.evaluate_js(f"window.setCover && window.setCover({json.dumps(cover_id)}, {json.dumps(data_uri)})")
            except Exception:
                log.exception("Couldn't send thumbnail")

    # ---------- power history ----------
    def _load_history(self) -> list:
        if DEMO:
            return []
        try:
            d = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            if d.get("printer") == self.settings.get("printer"):
                return d.get("points", [])
        except (OSError, ValueError):
            pass
        return []

    def _record_history(self) -> None:
        with self._lock:
            if not self.state.last_update or time.time() - self.state.last_update > 600:
                return  # no fresh data: leave a gap rather than repeat an old value
            watts = estimate_power(self.state._temps(), str(self.state.raw.get("gcode_state") or "IDLE").upper())["watts"]
        self.history.add(watts)
        if not DEMO and time.time() - self._history_saved > 300:
            self.save_history()

    def save_history(self) -> None:
        if DEMO or not self.printer:
            return
        try:
            HISTORY_FILE.write_text(json.dumps({"printer": self.printer["serial"], "points": self.history.points}), encoding="utf-8")
            self._history_saved = time.time()
        except OSError:
            log.exception("Couldn't save power history")

    # ---------- MQTT callbacks ----------
    def _on_report(self, report: dict) -> None:
        with self._lock:
            self.state.apply(report)
        self._dirty.set()

    def _on_conn(self, status: str, detail: str) -> None:
        log.info("MQTT %s %s", status, detail)
        self.conn = (status, detail)
        if status == "auth_failed":
            threading.Thread(target=self._reauth, daemon=True).start()
        self._dirty.set()

    def _reauth(self) -> None:
        try:
            self._set_session(self.cloud.refresh(self.session))
            self._start_stream()
        except AuthError as e:
            self.show("login", str(e))

    # ---------- UI ----------
    def show(self, screen: str, message: str = "") -> None:
        self.screen, self.message = screen, message
        self.push()

    def payload(self) -> dict:
        with self._lock:
            view = self.state.view() if self.screen == "status" else None
        return {
            "screen": self.screen, "message": self.message,
            "loginKind": self.login_state.kind if self.login_state else "",
            "printers": self.printers, "printer": self.printer, "view": view,
            "conn": self.conn[0], "onTop": self.settings.get("on_top", True),
            "region": self.settings.get("region", "global"), "demo": DEMO,
            "range": self.settings.get("graph_range", "2h"),
            "coverId": self.cover_id,
            "history": self.history.series(RANGES.get(self.settings.get("graph_range", "2h"), 7200)) if view else None,
        }

    def push(self) -> None:
        if self.window:
            try:
                self.window.evaluate_js(f"window.render && window.render({json.dumps(self.payload())})")
            except Exception:
                log.exception("UI update failed")

    def _ui_loop(self) -> None:
        last_full = 0.0
        while True:
            fired = self._dirty.wait(1.0)
            now = time.time()
            if self.screen == "status":
                self._record_history()
                self._check_cover()
            if fired or now - last_full > 15:  # also refresh the clock-based "done at" twice a minute
                self._dirty.clear()
                last_full = now
                self.push()
                if self.screen == "status" and self.printer:
                    self._check_alerts()

    def _check_alerts(self) -> None:
        with self._lock:
            v = self.state.view()
        if not v["updated"]:
            return
        for title, body in self.alerts.check(v, self.printer["name"]):
            if self.settings.get("alerts", True) and self.tray:
                self.tray.notify(body, title)
        if self.tray:
            tip = f"{self.printer['name']}: {v['stateLabel']}"
            if v["state"] in ("RUNNING", "PAUSE"):
                tip += f" {v['percent']}%, {fmt_minutes(v['remainingMin'])} left"
            self.tray.title = tip[:127]

    # ---------- window / tray actions ----------
    def toggle_window(self, *_):
        if not self.window:
            return
        if self.settings.get("hidden"):
            self.window.show()
            self.settings["hidden"] = False
        else:
            self.window.hide()
            self.settings["hidden"] = True
        store.save(self.settings)

    def set_on_top(self, value: bool) -> None:
        self.settings["on_top"] = bool(value)
        store.save(self.settings)
        if self.window:
            self.window.on_top = bool(value)
        self.push()
        if self.tray:
            self.tray.update_menu()

    def quit(self, *_):
        self.save_history()
        if self.stream:
            self.stream.stop()
        if self.tray:
            self.tray.stop()
        if self.window:
            self.window.destroy()

    def sign_out(self, *_):
        if self.stream:
            self.stream.stop()
            self.stream = None
        self.session, self.printer, self.printers = None, None, []
        self.settings.pop("printer", None)
        store.save_session(self.settings, None)
        self.show("login", "Signed out.")


# ---------- start with Windows ----------
def startup_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def set_startup(enabled: bool) -> None:
    pyw = Path(sys.executable).with_name("pythonw.exe")
    cmd = f'"{pyw if pyw.exists() else sys.executable}" "{HERE / "app.py"}"'
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if enabled:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except OSError:
                pass


# ---------- API the web page calls ----------
class Api:
    def __init__(self, ctl: Controller):
        self._ctl = ctl

    def ready(self):
        threading.Thread(target=self._ctl.boot, daemon=True).start()
        return True

    def login(self, email: str, password: str, region: str):
        c = self._ctl
        c.settings["region"] = region if region in ("global", "china") else "global"
        store.save(c.settings)
        c.cloud = BambuCloud(c.settings["region"])
        try:
            result = c.cloud.login(email.strip(), password)
        except AuthError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log.exception("Login error")
            return {"ok": False, "error": f"Couldn't reach Bambu Cloud: {e}"}
        if isinstance(result, LoginState):
            c.login_state = result
            c.show("code")
            return {"ok": True}
        return self._finish(result)

    def submit_code(self, code: str):
        c = self._ctl
        try:
            return self._finish(c.cloud.submit_code(c.login_state, code))
        except AuthError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log.exception("Code error")
            return {"ok": False, "error": f"Couldn't reach Bambu Cloud: {e}"}

    def _finish(self, session: Session):
        c = self._ctl
        c.login_state = None
        c._set_session(session)
        try:
            c._load_printers()
        except Exception as e:
            log.exception("Printer list failed")
            return {"ok": False, "error": f"Signed in, but couldn't load your printers: {e}"}
        return {"ok": True}

    def cancel_code(self):
        self._ctl.login_state = None
        self._ctl.show("login")

    def select_printer(self, serial: str):
        self._ctl.select_printer(serial)

    def change_printer(self):
        if len(self._ctl.printers) > 1:
            self._ctl.show("pick")

    def set_range(self, key: str):
        if key in RANGES:
            self._ctl.settings["graph_range"] = key
            store.save(self._ctl.settings)
            self._ctl.push()

    def refresh(self):
        if self._ctl.stream:
            self._ctl.stream.request_full_status()

    def hide(self):
        self._ctl.settings["hidden"] = False
        self._ctl.toggle_window()

    def set_on_top(self, value: bool):
        self._ctl.set_on_top(value)

    def open_url(self, url: str):
        if url.startswith("https://"):
            webbrowser.open(url)

    def save_size(self, height: int):
        w = self._ctl.window
        if w and 200 < height < 1200:
            w.resize(w.width, int(height))


def tray_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(24, 26, 30, 255), outline=(0, 174, 66, 255), width=4)
    d.rectangle((18, 20, 46, 25), fill=(0, 174, 66, 255))        # gantry
    d.polygon([(28, 25), (36, 25), (32, 33)], fill=(240, 240, 240, 255))  # nozzle
    d.rectangle((16, 42, 48, 46), fill=(240, 240, 240, 255))     # bed
    d.rectangle((26, 36, 38, 42), fill=(0, 174, 66, 255))        # part
    return img


def build_tray(ctl: Controller) -> pystray.Icon:
    def startup_toggle(icon, item):
        set_startup(not startup_enabled())
        icon.update_menu()

    def alerts_toggle(icon, item):
        ctl.settings["alerts"] = not ctl.settings.get("alerts", True)
        store.save(ctl.settings)

    menu = pystray.Menu(
        pystray.MenuItem("Show / hide widget", ctl.toggle_window, default=True),
        pystray.MenuItem("Always on top", lambda i, it: ctl.set_on_top(not ctl.settings.get("on_top", True)),
                         checked=lambda it: ctl.settings.get("on_top", True)),
        pystray.MenuItem("Print alerts", alerts_toggle, checked=lambda it: ctl.settings.get("alerts", True)),
        pystray.MenuItem("Start with Windows", startup_toggle, checked=lambda it: startup_enabled()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Sign out", ctl.sign_out),
        pystray.MenuItem("Quit", ctl.quit),
    )
    return pystray.Icon(RUN_NAME, tray_image(), "Bambu Desk Widget", menu)


# ---------- demo data ----------
def demo_thumbnail() -> bytes:
    """A stand-in plate preview for demo mode."""
    img = Image.new("RGB", (256, 256), (36, 39, 44))
    d = ImageDraw.Draw(img)
    d.ellipse((40, 150, 216, 210), fill=(60, 64, 70))
    d.polygon([(70, 180), (128, 50), (186, 180)], fill=(200, 16, 46))
    d.polygon([(128, 50), (186, 180), (150, 190)], fill=(150, 10, 34))
    d.ellipse((112, 90, 124, 102), fill=(242, 242, 242))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()



def _demo_report(t: float) -> dict:
    pct = int(t / 2) % 101
    pack = lambda cur, tgt: (int(tgt) << 16) | int(cur)
    return {"print": {
        "gcode_state": "RUNNING" if pct < 100 else "FINISH",
        "mc_percent": pct, "mc_remaining_time": max(0, int((100 - pct) * 2.4)),
        "layer_num": pct * 3, "total_layer_num": 300, "subtask_name": "Articulated Dragon.3mf", "spd_lvl": 2,
        "bed_temper": 64.8, "bed_target_temper": 65,
        "device": {"extruder": {"state": 0x00, "info": [
            {"id": 0, "temp": pack(219, 220)}, {"id": 1, "temp": pack(150 + (t % 5), 0)}]},
            "ctc": {"info": {"temp": pack(41, 45)}}},
        "hms": [],
        "wifi_signal": "-48dBm",
        "ams": {"tray_now": "1", "ams": [
            {"id": 0, "humidity_raw": 18, "temp": 26.4, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "F2F2F2FF", "remain": 82},
                {"id": 1, "tray_type": "PLA", "tray_sub_brands": "PLA Matte", "tray_color": "C8102EFF", "remain": 46},
                {"id": 2, "tray_type": "PETG", "tray_sub_brands": "PETG HF", "tray_color": "1F4E9CFF", "remain": 15},
                {"id": 3, "tray_type": "", "tray_color": "00000000", "remain": -1}]},
        ]},
        "vt_tray": {"tray_type": "TPU", "tray_color": "222222FF"},
    }}


def _demo_loop_impl(ctl: Controller):
    start = time.time()
    while True:
        ctl._on_report(_demo_report(time.time() - start))
        time.sleep(2)


Controller._demo_loop = _demo_loop_impl


def main():
    ctl = Controller()
    api = Api(ctl)
    s = ctl.settings
    ctl.window = webview.create_window(
        "Bambu Desk Widget", str(HERE / "ui" / "index.html"), js_api=api,
        width=340, height=560, x=s.get("x"), y=s.get("y"),
        frameless=True, easy_drag=False, on_top=s.get("on_top", True), resizable=False,
        background_color="#111316", hidden=s.get("hidden", False),
    )

    def on_moved(x, y):
        s["x"], s["y"] = x, y
        store.save(s)

    ctl.window.events.moved += on_moved
    ctl.window.events.closed += lambda: ctl.tray and ctl.tray.stop()

    ctl.tray = build_tray(ctl)
    threading.Thread(target=ctl.tray.run, daemon=True).start()
    webview.start(debug="--debug" in sys.argv)


if __name__ == "__main__":
    main()
