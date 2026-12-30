"""
Watches the oven and feeds server.alerts, from two sources:
  - our own device link (link.py, set LINK_PORT): live state, once a second
  - Brava's cook history (set BRAVA_USER and BRAVA_PASS): checked every minute, only good
    for "Cook finished", and only while Brava's cloud is up

Runs as a thread of the admin. With several server processes only one of them watches.
"""

import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

from .alerts import Alerts, Oven
from .link import Relay
from .store import Store

API = "https://api-94063.brava.com"
HISTORY_SECONDS, REQUEST_SECONDS, LEASE_SECONDS = 60, 60, 30
SIGN_IN_RETRY = 300
OVEN = r"(oven:[\w-]+)$"
TOPICS = [(re.compile(p + OVEN), kind) for p, kind in (
    (r"telemetry\.data\..*\.", "telemetry"), (r".*\.cook_almost_complete\.", "almost_done"),
    (r".*\.(?:cook_started|cook_completed|error_occurred)\.", "lifecycle"))]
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


class Monitor:
    def __init__(self, store: Store, account: Account | None, alerts: Alerts | None = None, port: int | None = None):
        self.store, self.account, self.port = store, account, port
        self.relay = Relay(store, self.topic, self.subscribed) if port is not None else None
        self.alerts = alerts or Alerts(store)
        self.ovens: dict[str, Oven] = {}
        self.owner, self.stop = secrets.token_hex(8), None
        self.state = {"link": "off" if port is None else "waiting for the oven",
                      "history": "starting" if account else "off"}
        self.link_done = self.history_done = 0.0
        self._seen = None
        self._lock = threading.Lock()

    # ── what the sources report ───────────────────────────────────────────────

    def topic(self, topic: str, body: dict):
        for pattern, kind in TOPICS:
            if match := pattern.match(topic):
                return self.message(match[1], kind, body)

    def subscribed(self, topic: str):
        if re.match(r"telemetry\.request\." + OVEN, topic):  # an oven just arrived
            self.ask(topic)

    def ask(self, topic: str) -> int:
        return self.relay.publish(topic, {"mode": "full", "rate": "oncepersecond"})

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
        while True:
            try:
                self.relay.start("0.0.0.0", self.port)
                break
            except OSError as e:
                self.state["link"] = f"could not start on port {self.port}: {e.strerror}"
                if stop.wait(10):
                    return
        asked = 0.0
        try:
            while not stop.is_set():
                # The oven only streams while someone keeps asking
                with self.relay._lock:
                    topics = {t for c in self.relay.clients for t in c.topics
                              if t.startswith("telemetry.request.oven:")}
                self.state["link"] = "oven connected" if topics else "waiting for the oven"
                if time.monotonic() - asked > REQUEST_SECONDS:
                    asked = time.monotonic()
                    for t in topics:
                        self.ask(t)
                stop.wait(5)
        finally:
            self.relay.stop()

    def _history_loop(self, stop):
        while not stop.is_set():
            try:
                self.history(self.account.get("/cooking/cooklogs/?limit=10&format=json")["results"])
                self.state["history"] = "working"
            except Exception as e:
                self.state["history"] = (str(e) or type(e).__name__)[:200]
                log.warning("cook history: %s", self.state["history"])
                if isinstance(e, SignInError):
                    stop.wait(SIGN_IN_RETRY)  # don't hammer Brava with a bad password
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
                for loop in [f for f, on in ((self._link_loop, self.relay), (self._history_loop, self.account)) if on]:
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
    account = Account(user, password) if user and password else None
    port = int(os.environ.get("LINK_PORT") or 0) or None
    if not (account or port):
        return False
    threading.Thread(target=Monitor(store, account, port=port).run, daemon=True, name="brava-monitor").start()
    return True
