"""
Watches the oven through Brava's cloud and feeds server.alerts.

Two sources, both signed in with BRAVA_USER and BRAVA_PASS:
  - the device link: live state, once a second
  - cook history: checked every minute, only good for "Cook finished", but works
    when the device link is down

Runs as a thread of the admin. With several server processes only one of them watches.
"""

import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

import websocket

from .alerts import Alerts, Oven
from .store import Store

API = "https://api-94063.brava.com"
LINK = "wss://devicenet.brava.com/devicenet/?EIO=3&transport=websocket"
HISTORY_SECONDS, REQUEST_SECONDS, LEASE_SECONDS = 60, 60, 30
RETRY_FIRST, RETRY_MAX = 5, 300
ACK_SECONDS = 20
log = logging.getLogger("brava.monitor")


class SignInError(Exception):
    pass


def http(url: str, token=None, actor=None, body=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers |= {"Authorization": f"BRAVA-TOKEN {token}", "Brava-ActorId": actor}
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


class Account:
    """Brava sign-in shared by both sources."""

    def __init__(self, user: str, password: str, http=http):
        self.user, self.password, self.http = user, password, http
        self._lock, self._session = threading.Lock(), None

    def session(self) -> dict:
        with self._lock:
            if not self._session:
                try:
                    self._session = self.http(f"{API}/auth/mobile/token",
                                              body={"email": self.user, "password": self.password})
                except urllib.error.HTTPError as e:
                    if e.code in (400, 401, 403):
                        raise SignInError("Brava refused the sign-in; check BRAVA_USER and BRAVA_PASS") from None
                    raise
            return self._session

    def forget(self):
        with self._lock:
            self._session = None

    def get(self, path: str):
        s = self.session()
        try:
            return self.http(API + path, s["token"], s["actorId"])
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                self.forget()  # token expired; sign in again next time
            raise

    def ovens(self) -> list[str]:
        return [link for link in self.session().get("links") or [] if link.startswith("oven:")]


class Link:
    """One connection to Brava's device link (socket.io 2 over a WebSocket)."""

    def __init__(self, account: Account, on_message, connect=websocket.create_connection):
        self.account, self.on_message, self.connect = account, on_message, connect
        self.sequence, self.epoch, self.ws = 0, time.time(), None

    def run(self, stop: threading.Event, on_ready):
        session, ovens = self.account.session(), self.account.ovens()
        if not ovens:
            raise RuntimeError("no oven is linked to this Brava account")
        self.ws = self.connect(LINK, timeout=ACK_SECONDS)
        try:
            opened = self._frame()
            if not opened.startswith("0"):
                raise RuntimeError("unexpected greeting from the device link")
            ping = min(25, max(5, json.loads(opened[1:]).get("pingInterval", 25000) / 1000))
            self._ask("HI", {"agent": "com.brava.companion-android; 1.0.0", "features": ["ACK"],
                             "profile": "mobile", "version": "1.0.0", "protocolVersion": "1.0.0"})
            try:
                self._ask("BRAVA-TOKEN", {"tokens": [session["token"]]})
            except RuntimeError:
                self.account.forget()
                raise
            self.topics = {}
            for oven in ovens:
                prefix = "production.event.oven"
                self.topics |= {
                    f"{prefix}.devicenetd.cook_started.{oven}": (oven, "lifecycle"),
                    f"{prefix}.devicenetd.cook_completed.{oven}": (oven, "lifecycle"),
                    f"{prefix}.devicenetd.error_occurred.{oven}": (oven, "lifecycle"),
                    f"{prefix}.coreui.cook_almost_complete.{oven}": (oven, "almost_done"),
                    f"telemetry.data.full.oncepersecond.{oven}": (oven, "telemetry")}
            self._ask("SUB", {"topics": list(self.topics)})
            on_ready()
            self.ws.settimeout(1)
            pinged = asked = 0.0
            heard = time.monotonic()
            while not stop.is_set():
                t = time.monotonic()
                if t - asked > REQUEST_SECONDS:  # the oven only streams while someone asks
                    for oven in ovens:
                        self._emit("PUB", {"topic": f"telemetry.request.{oven}", "mode": "full",
                                           "rate": "oncepersecond"})
                    asked = t
                if t - pinged > ping:
                    self.ws.send("2")
                    pinged = t
                try:
                    frame = self._frame()
                except websocket.WebSocketTimeoutException:
                    if time.monotonic() - heard > ping * 3:
                        raise RuntimeError("the device link went silent") from None
                    continue
                heard = time.monotonic()
                self._handle(frame)
        finally:
            self.ws.close()

    def _frame(self) -> str:
        frame = self.ws.recv()
        if frame in ("", None):
            raise RuntimeError("the device link closed the connection")
        return frame if isinstance(frame, str) else ""

    def _emit(self, event: str, body: dict) -> str:
        self.sequence += 1
        message = {**body, "id": str(uuid.uuid4()), "sequence": self.sequence,
                   "sentAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                   "sentAtDeviceEpoch": int((time.time() - self.epoch) * 1000)}
        self.ws.send("42" + json.dumps([event, message]))
        return message["id"]

    def _ask(self, event: str, body: dict):
        """Send and wait for Brava's ACK."""
        wanted, end = self._emit(event, body), time.monotonic() + ACK_SECONDS
        while time.monotonic() < end:
            reply = self._handle(self._frame())
            if reply and reply[0] == "ACK" and reply[1].get("requestId") == wanted:
                if reply[1].get("code") not in (None, 200):
                    raise RuntimeError(f"the device link refused {event} (code {reply[1]['code']})")
                return
        raise RuntimeError(f"the device link did not answer {event}")

    def _handle(self, frame: str):
        if frame == "2":
            self.ws.send("3")
        elif frame[:1] == "1" or frame[:2] == "41":
            raise RuntimeError("the device link closed the connection")
        if not frame.startswith("42"):
            return None
        try:
            event, body = json.loads(frame[2:])[:2]
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        topic = getattr(self, "topics", {}).get(event)
        if topic:
            try:
                self.on_message(*topic, body)
            except Exception:  # one odd message must not end the connection
                log.exception("could not read a %s message", topic[1])
        return event, body


class Monitor:
    def __init__(self, store: Store, account: Account, alerts: Alerts | None = None, link=Link):
        self.store, self.account, self.link = store, account, link
        self.alerts = alerts or Alerts(store)
        self.ovens: dict[str, Oven] = {}
        self.owner, self.stop = secrets.token_hex(8), None
        self.state = {"link": "connecting", "history": "starting"}
        self.link_done = self.history_done = 0.0
        self._seen = None
        self._lock = threading.Lock()

    # ── what the sources report ───────────────────────────────────────────────

    def message(self, actor: str, kind: str, body: dict):
        with self._lock:
            oven = self.ovens.setdefault(actor, Oven())
            if kind == "telemetry":
                found = oven.telemetry(body)
            elif kind == "almost_done":
                found = oven.almost_done()
            else:
                found = oven.lifecycle(body.get("eventData") or {})
            if any(event == "done" for event, _ in found):
                self.link_done = time.time()
                if self.link_done - self.history_done < 120:  # history already said so
                    found = [f for f in found if f[0] != "done"]
            self.alerts.events(oven, found)
            self.alerts.levels(oven)

    def history(self, entries: list[dict]):
        """Alert for cooks that appeared since the last check, unless the link already did."""
        ids = {e["id"] for e in entries}
        seen, self._seen = self._seen, ids | (self._seen or set())
        if seen is None:
            return
        for e in sorted((e for e in entries if e["id"] not in seen), key=lambda e: e["id"]):
            began, logged = (datetime.fromisoformat(e[k]).timestamp() for k in ("recorded_at", "created_at"))
            if time.time() - logged > 900 or logged - began > 6 * 3600:
                continue  # an old cook the oven uploaded late
            with self._lock:
                if self.link_done >= began:
                    continue
                self.history_done = time.time()
                oven = Oven()
                oven.name = self.cook_name(e)
                self.alerts.events(oven, [("done", f"{oven.title()} is finished.")])

    def cook_name(self, entry: dict) -> str | None:
        name = entry.get("display_name")
        if name and name != "preset":
            return name.replace("_", " ").capitalize() if name.islower() else name
        return self.store.preset_name(entry.get("preset_id") or "")

    # ── loops ─────────────────────────────────────────────────────────────────

    def _link_loop(self, stop):
        wait = RETRY_FIRST
        while not stop.is_set():
            def ready():
                nonlocal wait
                wait = RETRY_FIRST
                self.state["link"] = "connected"
            try:
                self.link(self.account, self.message).run(stop, ready)
            except Exception as e:
                text = (f"unavailable (HTTP {e.status_code})"
                        if isinstance(e, websocket.WebSocketBadStatusException) else str(e) or type(e).__name__)
                self.state["link"] = text[:200]
                log.warning("device link: %s", text)
            stop.wait(wait)
            wait = min(wait * 2, RETRY_MAX)

    def _history_loop(self, stop):
        while not stop.is_set():
            try:
                self.history(self.account.get("/cooking/cooklogs/?limit=10&format=json")["results"])
                self.state["history"] = "working"
            except Exception as e:
                self.state["history"] = (str(e) or type(e).__name__)[:200]
                log.warning("cook history: %s", self.state["history"])
                if isinstance(e, SignInError):
                    stop.wait(RETRY_MAX)  # don't hammer Brava with a bad password
            stop.wait(HISTORY_SECONDS)

    def tick(self) -> bool:
        """Take or renew the right to watch, and publish the state. False if another process has it."""
        t = time.time()
        with self._lock:
            state = json.dumps({**self.state, "ovens": {a: o.describe() for a, o in self.ovens.items()}})
        with self.store.edit(content=False) as db:
            db.execute("INSERT OR IGNORE INTO monitor VALUES (1, '', 0, '{}')")
            return db.execute("UPDATE monitor SET owner = ?, until = ?, state = ? WHERE owner = ? OR until < ?",
                              (self.owner, t + LEASE_SECONDS, state, self.owner, t)).rowcount == 1

    def run(self):
        while True:
            try:
                mine = self.tick()
            except Exception:
                log.exception("monitor")
                mine = False
            if mine and not self.stop:
                self.stop = threading.Event()
                for loop in (self._link_loop, self._history_loop):
                    threading.Thread(target=loop, args=(self.stop,), daemon=True).start()
            elif not mine and self.stop:
                self.stop.set()
                self.stop = None
            time.sleep(5)


def status(store: Store) -> dict | None:
    """What the watching process last reported, or None if nothing is watching."""
    with store.edit(content=False) as db:
        row = db.execute("SELECT until, state FROM monitor").fetchone()
    return json.loads(row[1]) if row and row[0] > time.time() else None


def start(store: Store) -> bool:
    user, password = os.environ.get("BRAVA_USER"), os.environ.get("BRAVA_PASS")
    if not (user and password):
        return False
    threading.Thread(target=Monitor(store, Account(user, password)).run, daemon=True, name="brava-monitor").start()
    return True
