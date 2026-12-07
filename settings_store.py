"""Settings on disk. The Bambu session token is encrypted with Windows DPAPI,
so only your Windows user account on this PC can read it. Your password is never saved."""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
from pathlib import Path

APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "BambuDeskWidget"
SETTINGS_FILE = APP_DIR / "settings.json"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _protect(data: bytes) -> bytes:
    out = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(_blob(data)), "BambuDeskWidget", None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows could not encrypt the session")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _unprotect(data: bytes) -> bytes:
    out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(_blob(data)), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows could not decrypt the session")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def load() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save(settings: dict) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)


def save_session(settings: dict, session: dict | None) -> None:
    if session is None:
        settings.pop("session", None)
    else:
        settings["session"] = base64.b64encode(_protect(json.dumps(session).encode())).decode()
    save(settings)


def load_session(settings: dict) -> dict | None:
    blob = settings.get("session")
    if not blob:
        return None
    try:
        return json.loads(_unprotect(base64.b64decode(blob)))
    except Exception:
        return None
