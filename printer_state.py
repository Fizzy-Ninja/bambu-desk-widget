"""Turns raw printer MQTT reports into the small view model the widget shows."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

STATE_LABELS = {
    "IDLE": "Idle", "PREPARE": "Preparing", "SLICING": "Preparing", "RUNNING": "Printing",
    "PAUSE": "Paused", "FINISH": "Finished", "FAILED": "Failed", "INIT": "Starting",
}


def deep_merge(dst: dict, src: dict) -> dict:
    """Printers often send only what changed, so updates are merged into the last known state.
    Lists of objects with an "id" (AMS units, trays, extruders) are merged item by item."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        elif (isinstance(v, list) and isinstance(dst.get(k), list) and v
              and all(isinstance(i, dict) and "id" in i for i in v)
              and all(isinstance(i, dict) and "id" in i for i in dst[k])):
            by_id = {str(i["id"]): i for i in dst[k]}
            for item in v:
                old = by_id.get(str(item["id"]))
                if old is not None:
                    deep_merge(old, item)
                else:
                    dst[k].append(item)
        else:
            dst[k] = v
    return dst


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _packed(v):
    """Newer dual-nozzle printers pack (target << 16) | current into one integer."""
    v = _num(v)
    if v is None:
        return None, None
    v = int(v)
    return float(v & 0xFFFF), float(v >> 16)


# Rough heater and baseline wattages for the X2D (110 V version, rated 1100 W max).
# Bambu publishes no per-heater figures, so these are estimates. Tune them against a smart plug.
POWER_MODEL = {
    "nozzle_max": 65.0,      # W per nozzle heater at full power
    "nozzle_hold": 0.11,     # W per °C above the chamber air while holding temperature
    "bed_max": 450.0,        # W while the bed heats up
    "bed_hold": 1.9,         # W per °C above the chamber air while holding
    "chamber_max": 300.0,    # W while the chamber heater warms up
    "chamber_hold": 4.0,     # W per °C above room temperature while holding
    "room_temp": 22.0,       # °C
    "base_idle": 14.0,       # screen, electronics, standby fans
    "base_printing": 48.0,   # adds motors, part/aux/exhaust fans, AMS while printing
    "heating_gap": 5.0,      # °C below target that counts as "still heating"
}


def estimate_power(temps: list[dict], state: str, m: dict = POWER_MODEL) -> dict:
    """Estimates watts from what each heater is doing. Returns total and a breakdown."""
    chamber = next((t for t in temps if t["icon"] == "chamber"), None)
    chamber_air = chamber["cur"] if chamber and chamber.get("cur") is not None else m["room_temp"] + 8

    def heater(t, max_w, hold_w, ambient):
        cur, tgt = t.get("cur"), t.get("target")
        if not tgt or cur is None:
            return 0.0
        if tgt - cur > m["heating_gap"]:
            return max_w
        return max(0.0, min(max_w, hold_w * (tgt - ambient)))

    nozzles = sum(heater(t, m["nozzle_max"], m["nozzle_hold"], chamber_air) for t in temps if t["icon"] == "nozzle")
    bed = sum(heater(t, m["bed_max"], m["bed_hold"], chamber_air) for t in temps if t["icon"] == "bed")
    ch = heater(chamber, m["chamber_max"], m["chamber_hold"], m["room_temp"]) if chamber else 0.0
    base = m["base_printing"] if state in ("RUNNING", "PREPARE") else m["base_idle"]
    parts = {"Nozzles": nozzles, "Bed": bed, "Chamber": ch, "Motors & fans": base}
    return {"watts": round(sum(parts.values())), "parts": {k: round(v) for k, v in parts.items()},
            "heating": nozzles + bed + ch > 0 and any(
                t.get("target") and t.get("cur") is not None and t["target"] - t["cur"] > m["heating_gap"] for t in temps)}


def hms_code(attr: int, code: int) -> str:
    return f"{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}"


HISTORY_SECONDS = 8 * 3600
HISTORY_STEP = 15  # seconds between samples


class PowerHistory:
    """Estimated watts over time, for the graph. Keeps the last 8 hours."""

    def __init__(self, points: list | None = None):
        cutoff = time.time() - HISTORY_SECONDS
        self.points: list[tuple[float, int]] = [(float(t), int(w)) for t, w in (points or []) if t >= cutoff]

    def add(self, watts: int, now: float | None = None) -> None:
        now = now or time.time()
        if self.points and now - self.points[-1][0] < HISTORY_STEP:
            return
        self.points.append((now, int(watts)))
        cutoff = now - HISTORY_SECONDS
        while self.points and self.points[0][0] < cutoff:
            self.points.pop(0)

    def series(self, window_s: int, buckets: int = 150, now: float | None = None) -> dict:
        """Averages the window into at most `buckets` points so the page stays light.
        A gap (widget not running) shows as a break in the line, not a straight join."""
        now = now or time.time()
        start = now - window_s
        size = window_s / buckets
        sums: dict[int, list] = {}
        for t, w in self.points:
            if t >= start:
                b = min(buckets - 1, int((t - start) / size))
                sums.setdefault(b, [0, 0])
                sums[b][0] += w
                sums[b][1] += 1
        pts = [[round(start + (b + 0.5) * size), round(v[0] / v[1])] for b, v in sorted(sums.items())]
        return {"start": round(start), "end": round(now), "points": pts, "gap": round(max(size, HISTORY_STEP) * 2.5)}


class PrinterState:
    def __init__(self):
        self.raw: dict = {}
        self.last_update = 0.0
        self.job_wh = 0.0          # estimated energy for the current or last print
        self.job_seen_from = 0.0   # when the widget started counting this print
        self._last_sample = (0.0, 0.0)  # (time, watts)
        self._last_state = ""
        self.job_partial = False

    def apply(self, report: dict) -> None:
        if "print" in report and isinstance(report["print"], dict):
            deep_merge(self.raw, report["print"])
            self.last_update = time.time()
            self._sample_energy()

    def _sample_energy(self) -> None:
        now = time.time()
        state = str(self.raw.get("gcode_state") or "IDLE").upper()
        active = ("PREPARE", "RUNNING", "PAUSE")
        if state in active and self._last_state not in active:
            # A new print, or the widget just opened mid-print (then the total misses the start).
            self.job_wh, self.job_seen_from = 0.0, now
            self.job_partial = self._last_state == "" and (_num(self.raw.get("mc_percent"), 0) or 0) > 1
        watts = estimate_power(self._temps(), state)["watts"]
        t0, w0 = self._last_sample
        if t0 and state in ("PREPARE", "RUNNING", "PAUSE"):
            dt = min(now - t0, 120.0)  # don't extrapolate across long gaps
            self.job_wh += (w0 + watts) / 2 * dt / 3600
        self._last_sample = (now, watts)
        self._last_state = state

    # ---------- view model ----------
    def view(self) -> dict:
        p = self.raw
        state = str(p.get("gcode_state") or "IDLE").upper()
        remaining = _num(p.get("mc_remaining_time"), 0) or 0
        percent = _num(p.get("mc_percent"), 0) or 0
        active = state in ("RUNNING", "PAUSE", "PREPARE")
        finish_at = ""
        if active and remaining > 0:
            finish_at = (datetime.now() + timedelta(minutes=remaining)).strftime("%I:%M %p").lstrip("0")

        name = p.get("subtask_name") or p.get("gcode_file") or ""
        if isinstance(name, str):
            for ext in (".gcode.3mf", ".3mf", ".gcode"):
                if name.lower().endswith(ext):
                    name = name[: -len(ext)]

        temps = self._temps()
        power = estimate_power(temps, state)
        power["jobKwh"] = round(self.job_wh / 1000, 3)
        power["partial"] = self.job_partial  # widget opened partway through this print
        return {
            "state": state,
            "stateLabel": STATE_LABELS.get(state, state.title()),
            "percent": round(percent),
            "remainingMin": int(remaining),
            "finishAt": finish_at,
            "layer": int(_num(p.get("layer_num"), 0) or 0),
            "totalLayers": int(_num(p.get("total_layer_num"), 0) or 0),
            "jobName": name,
            "speed": {1: "Silent", 2: "Standard", 3: "Sport", 4: "Ludicrous"}.get(int(_num(p.get("spd_lvl"), 2) or 2), ""),
            "temps": temps,
            "power": power,
            "ams": self._ams(),
            "errors": self._errors(),
            "wifi": p.get("wifi_signal", ""),
            "updated": self.last_update,
        }

    def _temps(self) -> list[dict]:
        p = self.raw
        out = []
        device = p.get("device") if isinstance(p.get("device"), dict) else {}
        extruders = (device.get("extruder") or {}).get("info") if isinstance(device.get("extruder"), dict) else None

        if isinstance(extruders, list) and len(extruders) >= 2:
            # Dual nozzle (X2D / H2D): extruder 0 is the right nozzle, 1 is the left.
            active_id = None
            ext_state = _num((device.get("extruder") or {}).get("state"))
            heated = [int(_num(e.get("id"), 0) or 0) for e in extruders if (_packed(e.get("temp"))[1] or 0) > 0]
            if len(heated) == 1:
                active_id = heated[0]  # only one nozzle has a target temperature: that's the one in use
            elif ext_state is not None:
                active_id = (int(ext_state) >> 4) & 0xF
            for e in sorted(extruders, key=lambda e: int(_num(e.get("id"), 0) or 0)):
                eid = int(_num(e.get("id"), 0) or 0)
                cur, tgt = _packed(e.get("temp"))
                out.append({"label": "Right nozzle" if eid == 0 else "Left nozzle", "icon": "nozzle",
                            "cur": cur, "target": tgt, "active": active_id == eid})
        else:
            out.append({"label": "Nozzle", "icon": "nozzle",
                        "cur": _num(p.get("nozzle_temper")), "target": _num(p.get("nozzle_target_temper"))})

        bed = device.get("bed", {}).get("info", {}).get("temp") if isinstance(device.get("bed"), dict) else None
        if bed is not None:
            cur, tgt = _packed(bed)
        else:
            cur, tgt = _num(p.get("bed_temper")), _num(p.get("bed_target_temper"))
        out.append({"label": "Bed", "icon": "bed", "cur": cur, "target": tgt})

        ctc = device.get("ctc", {}).get("info", {}).get("temp") if isinstance(device.get("ctc"), dict) else None
        if ctc is not None:
            cur, tgt = _packed(ctc)
            out.append({"label": "Chamber", "icon": "chamber", "cur": cur, "target": tgt})
        elif p.get("chamber_temper") is not None:
            out.append({"label": "Chamber", "icon": "chamber", "cur": _num(p.get("chamber_temper")), "target": None})
        return out

    def _ams(self) -> list[dict]:
        ams = self.raw.get("ams")
        if not isinstance(ams, dict):
            return []
        tray_now = str(ams.get("tray_now", ""))
        units = []
        for unit in ams.get("ams", []) or []:
            uid = int(_num(unit.get("id"), 0) or 0)
            slots = []
            for t in unit.get("tray", []) or []:
                tid = int(_num(t.get("id"), 0) or 0)
                color = str(t.get("tray_color") or "")
                empty = not t.get("tray_type")
                slots.append({
                    "slot": tid + 1,
                    "type": t.get("tray_sub_brands") or t.get("tray_type") or "",
                    "color": "#" + color[:6] if len(color) >= 6 and not empty else "",
                    "remain": int(_num(t.get("remain"), -1)),
                    "empty": empty,
                    "active": tray_now == str(uid * 4 + tid),
                })
            hum = unit.get("humidity_raw") or unit.get("humidity")
            units.append({
                "name": f"AMS {chr(65 + uid)}" if uid < 26 else f"AMS {uid}",
                "humidity": _num(hum),
                "humidityIsLevel": "humidity_raw" not in unit,  # older units report a 1-5 level
                "temp": _num(unit.get("temp")),
                "slots": slots,
            })
        ext = self.raw.get("vt_tray")
        if isinstance(ext, dict) and ext.get("tray_type"):
            color = str(ext.get("tray_color") or "")
            units.append({"name": "External", "humidity": None, "temp": None, "slots": [{
                "slot": 1, "type": ext.get("tray_type", ""), "color": "#" + color[:6] if len(color) >= 6 else "",
                "remain": -1, "empty": False, "active": tray_now == "254"}]})
        return units

    def _errors(self) -> list[dict]:
        out = []
        for h in self.raw.get("hms", []) or []:
            try:
                code = hms_code(int(h.get("attr", 0)), int(h.get("code", 0)))
            except (TypeError, ValueError):
                continue
            out.append({"code": code, "url": f"https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/{code}"})
        err = int(_num(self.raw.get("print_error"), 0) or 0)
        if err:
            out.append({"code": f"Print error {err:08X}", "url": "https://wiki.bambulab.com/en/home"})
        return out


class AlertTracker:
    """Decides when to pop a Windows notification."""

    def __init__(self):
        self.last_state = None
        self.seen_errors: set[str] = set()

    def check(self, v: dict, printer_name: str) -> list[tuple[str, str]]:
        alerts = []
        state, prev = v["state"], self.last_state
        if prev is not None and state != prev:
            job = v["jobName"] or "Your print"
            if state == "FINISH":
                alerts.append((f"{printer_name}: print finished", f"{job} is done."))
            elif state == "FAILED":
                alerts.append((f"{printer_name}: print failed", f"{job} stopped with an error."))
            elif state == "PAUSE":
                alerts.append((f"{printer_name}: print paused", f"{job} is paused at {v['percent']}%."))
            elif state == "RUNNING" and prev in ("IDLE", "FINISH", "FAILED", "PREPARE"):
                alerts.append((f"{printer_name}: print started", f"{job}, about {fmt_minutes(v['remainingMin'])}."))
        self.last_state = state

        codes = {e["code"] for e in v["errors"]}
        for code in codes - self.seen_errors:
            alerts.append((f"{printer_name}: printer alert", f"HMS {code}. Check the printer screen or the Bambu app."))
        self.seen_errors = codes
        return alerts


def fmt_minutes(m: int) -> str:
    h, mm = divmod(int(m), 60)
    return f"{h}h {mm:02d}m" if h else f"{mm}m"
