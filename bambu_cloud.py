"""Bambu Cloud access: account login, printer list, and read-only MQTT status.

Only reads status. It never starts, stops or changes prints, which keeps it
inside what Bambu allows for third-party tools.
"""
from __future__ import annotations

import base64
import json
import logging
import ssl
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

import paho.mqtt.client as mqtt
import requests

log = logging.getLogger("bambu.cloud")

USER_AGENT = "BambuDeskWidget/1.0 (read-only status widget)"

REGIONS = {
    "global": {"api": "https://api.bambulab.com", "web": "https://bambulab.com", "mqtt": "us.mqtt.bambulab.com"},
    "china": {"api": "https://api.bambulab.cn", "web": "https://bambulab.cn", "mqtt": "cn.mqtt.bambulab.com"},
}


class AuthError(Exception):
    """Login failed or the saved session is no longer valid."""


@dataclass
class Session:
    region: str
    access_token: str
    refresh_token: str = ""
    expires_at: float = 0.0
    username: str = ""  # MQTT user name, "u_<uid>"

    def to_dict(self) -> dict:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, d: dict) -> "Session":
        return cls(**{k: d.get(k, v) for k, v in cls("", "").__dict__.items()})


@dataclass
class LoginState:
    """Holds the steps of a login that needs an email code or 2FA code."""
    region: str
    email: str
    kind: str = ""  # "email" or "tfa"
    tfa_key: str = ""


class BambuCloud:
    def __init__(self, region: str = "global"):
        self.region = region if region in REGIONS else "global"
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": USER_AGENT, "Content-Type": "application/json"})

    # ---------- URLs ----------
    @property
    def api(self) -> str:
        return REGIONS[self.region]["api"]

    @property
    def web(self) -> str:
        return REGIONS[self.region]["web"]

    # ---------- login ----------
    def login(self, email: str, password: str) -> Session | LoginState:
        """Returns a Session, or a LoginState when a code is needed next."""
        r = self.http.post(f"{self.api}/v1/user-service/user/login",
                           json={"account": email, "password": password, "apiError": ""}, timeout=20)
        data = _json(r)
        if r.status_code >= 400:
            raise AuthError(data.get("message") or data.get("error") or f"Login failed (HTTP {r.status_code})")

        if data.get("accessToken"):
            return self._make_session(data)

        login_type = data.get("loginType")
        if login_type == "verifyCode":
            self._send_email_code(email)
            return LoginState(self.region, email, kind="email")
        if login_type == "tfa":
            return LoginState(self.region, email, kind="tfa", tfa_key=data.get("tfaKey", ""))
        raise AuthError(data.get("message") or "Unexpected login response from Bambu Cloud.")

    def _send_email_code(self, email: str) -> None:
        r = self.http.post(f"{self.api}/v1/user-service/user/sendemail/code",
                           json={"email": email, "type": "codeLogin"}, timeout=20)
        if r.status_code >= 400:
            raise AuthError("Could not send the verification email: " + str(_json(r).get("message", r.status_code)))

    def submit_code(self, state: LoginState, code: str) -> Session:
        code = code.strip()
        if state.kind == "email":
            r = self.http.post(f"{self.api}/v1/user-service/user/login",
                               json={"account": state.email, "code": code}, timeout=20)
            data = _json(r)
            if r.status_code >= 400 or not data.get("accessToken"):
                raise AuthError(data.get("message") or "That code didn't work. Check the latest email from Bambu Lab.")
            return self._make_session(data)

        if state.kind == "tfa":
            r = self.http.post(f"{self.web}/api/sign-in/tfa",
                               json={"tfaKey": state.tfa_key, "tfaCode": code}, timeout=20)
            token = r.cookies.get("token") or _json(r).get("accessToken")
            if r.status_code >= 400 or not token:
                raise AuthError("That authenticator code didn't work. Try the next code.")
            return self._make_session({"accessToken": token, "refreshToken": r.cookies.get("refreshToken", "")})

        raise AuthError("Unknown login step.")

    def refresh(self, session: Session) -> Session:
        if not session.refresh_token:
            raise AuthError("Session expired. Please sign in again.")
        r = self.http.post(f"{self.api}/v1/user-service/user/refreshtoken",
                           json={"refreshToken": session.refresh_token}, timeout=20)
        data = _json(r)
        if r.status_code >= 400 or not data.get("accessToken"):
            raise AuthError("Session expired. Please sign in again.")
        return self._make_session(data, username=session.username)

    def _make_session(self, data: dict, username: str = "") -> Session:
        token = data["accessToken"]
        expires_in = data.get("expiresIn") or 0
        s = Session(region=self.region, access_token=token, refresh_token=data.get("refreshToken", ""),
                    expires_at=time.time() + expires_in if expires_in else 0.0, username=username)
        if not s.username:
            s.username = self._lookup_username(token)
        return s

    def _lookup_username(self, token: str) -> str:
        # The token is usually a JWT that carries the MQTT user name.
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            if claims.get("username"):
                return claims["username"]
        except Exception:
            pass
        r = self.http.get(f"{self.api}/v1/design-user-service/my/preference",
                          headers={"Authorization": f"Bearer {token}"}, timeout=20)
        uid = _json(r).get("uid")
        if not uid:
            raise AuthError("Signed in, but couldn't read your Bambu user ID.")
        return f"u_{uid}"

    # ---------- printers ----------
    def list_printers(self, session: Session) -> list[dict]:
        r = self.http.get(f"{self.api}/v1/iot-service/api/user/bind",
                          headers={"Authorization": f"Bearer {session.access_token}"}, timeout=20)
        if r.status_code in (401, 403):
            raise AuthError("Session expired. Please sign in again.")
        r.raise_for_status()
        out = []
        for d in _json(r).get("devices", []):
            out.append({
                "serial": d.get("dev_id"),
                "name": d.get("name") or d.get("dev_id"),
                "model": d.get("dev_product_name") or d.get("dev_model_name") or "",
                "online": bool(d.get("online")),
            })
        return out

    def latest_task_cover(self, session: Session, serial: str) -> tuple[str, bytes] | None:
        """Returns (task id, image bytes) for the printer's most recent print job's cover image:
        the plate preview the slicer uploaded with the job. None if there isn't one."""
        r = self.http.get(f"{self.api}/v1/user-service/my/tasks",
                          params={"deviceId": serial, "limit": 1},
                          headers={"Authorization": f"Bearer {session.access_token}"}, timeout=20)
        if r.status_code in (401, 403):
            raise AuthError("Session expired. Please sign in again.")
        if r.status_code >= 400:
            return None
        hits = _json(r).get("hits") or []
        task = next((t for t in hits if t.get("deviceId") in (None, serial)), None)
        if not task or not task.get("cover"):
            return None
        img = requests.get(task["cover"], headers={"User-Agent": USER_AGENT}, timeout=20)
        if img.status_code >= 400 or not img.content or len(img.content) > 2_000_000:
            return None
        return str(task.get("id") or task["cover"]), img.content


@dataclass
class StatusStream:
    """Keeps a cloud MQTT connection open and calls on_report with every message."""
    session: Session
    serial: str
    on_report: Callable[[dict], None]
    on_status: Callable[[str, str], None]  # (state, detail): connecting|connected|disconnected|auth_failed
    _client: mqtt.Client | None = field(default=None, init=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False)

    def start(self) -> None:
        host = REGIONS[self.session.region]["mqtt"]
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"deskwidget-{uuid.uuid4().hex[:12]}", protocol=mqtt.MQTTv311)
        c.username_pw_set(self.session.username, self.session.access_token)
        c.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        c.reconnect_delay_set(min_delay=2, max_delay=60)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_message = self._on_message
        self._client = c
        self.on_status("connecting", host)
        c.connect_async(host, 8883, keepalive=60)
        c.loop_start()
        threading.Thread(target=self._pushall_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        if self._client:
            self._client.loop_stop()
            try:
                self._client.disconnect()
            except Exception:
                pass

    def request_full_status(self) -> None:
        if self._client and self._client.is_connected():
            msg = {"pushing": {"sequence_id": str(int(time.time())), "command": "pushall"}}
            self._client.publish(f"device/{self.serial}/request", json.dumps(msg))

    def _pushall_loop(self) -> None:
        # A full refresh every 5 minutes; the printer sends changes in between.
        while not self._stop.wait(300):
            self.request_full_status()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            if reason_code.value in (4, 5, 134, 135):
                self.on_status("auth_failed", str(reason_code))
                client.loop_stop()
            else:
                self.on_status("disconnected", str(reason_code))
            return
        client.subscribe(f"device/{self.serial}/report")
        self.on_status("connected", "")
        self.request_full_status()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if not self._stop.is_set():
            self.on_status("disconnected", str(reason_code))

    def _on_message(self, client, userdata, msg):
        try:
            self.on_report(json.loads(msg.payload))
        except Exception:
            log.exception("Bad message from printer")


def _json(r: requests.Response) -> dict:
    try:
        d = r.json()
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}
