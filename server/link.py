"""
Our own version of Brava's device link (devicenet.brava.com), which has shut down.

A message relay between the oven, the app and server.alerts: socket.io 2 over a
WebSocket at /devicenet. Built from the app's code; the oven's side is assumed to match.
Messages can start a cook, so a device can only take part once approved in the admin.

Turn it on with LINK_PORT. It speaks plain HTTP: put something that handles
https://devicenet.brava.com in front (proxy/addon.py does, with LINK_SERVER).
"""

import hashlib
import json
import logging
import re
import secrets
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from http import HTTPStatus

from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from .store import Store, now

PING_SECONDS, PING_TIMEOUT = 25, 60
MAX_MESSAGE = 4 * 1024 * 1024
MAX_CONNECTIONS, MAX_TOPICS, MAX_WAITING = 30, 200, 20
LOG_KEPT = 1000
# For these the receiver answers, so its ACK goes back to the sender. We ACK the rest.
ANSWERED = re.compile(r"(status|telemetry|camera)\.request\.|remotecontrol\.|camera\.data\.")
log = logging.getLogger("brava.link")


class Devices:
    """Who may use the link. Tokens are only kept as hashes."""

    def __init__(self, store: Store):
        self.store = store

    def allowed(self, token: str, label: str, address: str) -> bool:
        key = hashlib.sha256(token.encode()).hexdigest()
        with self.store.edit(content=False) as db:
            row = db.execute("SELECT approved FROM link_devices WHERE token_hash = ?", (key,)).fetchone()
            if row:
                db.execute("UPDATE link_devices SET label = ?, address = ?, seen_at = ? WHERE token_hash = ?",
                           (label, address, now(), key))
                return bool(row[0])
            db.execute("INSERT INTO link_devices VALUES (?, ?, ?, 0, ?)", (key, label, address, now()))
            db.execute("DELETE FROM link_devices WHERE NOT approved AND token_hash NOT IN (SELECT token_hash "
                       "FROM link_devices WHERE NOT approved ORDER BY seen_at DESC LIMIT ?)", (MAX_WAITING,))
        return False

    def all(self) -> list[tuple]:
        with self.store.edit(content=False) as db:
            return db.execute("SELECT token_hash, label, address, approved, seen_at FROM link_devices "
                              "ORDER BY approved, seen_at DESC").fetchall()

    def approve(self, key: str):
        with self.store.edit(content=False) as db:
            db.execute("UPDATE link_devices SET approved = 1 WHERE token_hash = ?", (key,))

    def forget(self, key: str):
        with self.store.edit(content=False) as db:
            db.execute("DELETE FROM link_devices WHERE token_hash = ?", (key,))

    def is_approved(self, key: str) -> bool:
        with self.store.edit(content=False) as db:
            return bool(db.execute("SELECT 1 FROM link_devices WHERE token_hash = ? AND approved",
                                   (key,)).fetchone())


class Client:
    def __init__(self, ws):
        self.ws = ws
        self.address = ws.remote_address[0] if ws.remote_address else ""
        self.label, self.key = "unknown", None  # key is set once approved
        self.topics: set[str] = set()
        self._lock = threading.Lock()

    def send(self, text: str, attachments=()):
        with self._lock:  # a message and its attachments must stay together
            self.ws.send(text)
            for data in attachments:
                self.ws.send(data)


class Relay:
    def __init__(self, store: Store, on_message=lambda topic, body: None, on_subscribe=lambda topic: None):
        self.store, self.devices = store, Devices(store)
        self.on_message, self.on_subscribe = on_message, on_subscribe
        self.clients: set[Client] = set()
        self._senders: OrderedDict[str, Client] = OrderedDict()  # message id -> who is owed the ACK
        self._lock = threading.Lock()
        self._logged: set[str] = set()
        self.server = None

    # ── running ───────────────────────────────────────────────────────────────

    def start(self, host: str, port: int) -> int:
        self.server = serve(self._serve, host, port, process_request=self._check, max_size=MAX_MESSAGE,
                            ping_interval=None, compression=None, server_header=None)
        threading.Thread(target=self.server.serve_forever, daemon=True, name="brava-link").start()
        return self.server.socket.getsockname()[1]

    def stop(self):
        self.server.shutdown()
        with self._lock:
            clients = list(self.clients)
        for c in clients:
            c.ws.close()

    def _check(self, ws, request):
        if request.path.split("?")[0].rstrip("/") != "/devicenet":
            return ws.respond(HTTPStatus.NOT_FOUND, "not found\n")
        if "websocket" not in request.headers.get("Upgrade", "").lower():
            self.record("?", "in", f"asked for something other than a WebSocket: {request.path[:200]}")
            return ws.respond(HTTPStatus.BAD_REQUEST, "WebSocket only\n")
        if len(self.clients) >= MAX_CONNECTIONS:
            return ws.respond(HTTPStatus.SERVICE_UNAVAILABLE, "too many connections\n")
        return None

    def _serve(self, ws):
        client = Client(ws)
        with self._lock:
            self.clients.add(client)
        self.record(client.label, "in", f"connected from {client.address}: {ws.request.path[:200]}")
        try:
            client.send("0" + json.dumps({"sid": secrets.token_urlsafe(15), "upgrades": [],
                                          "pingInterval": PING_SECONDS * 1000, "pingTimeout": PING_TIMEOUT * 1000}))
            client.send("40")
            while True:
                frame = ws.recv(timeout=PING_SECONDS + PING_TIMEOUT)
                if not isinstance(frame, str):
                    continue
                if frame == "2":
                    client.send("3")
                elif frame[:1] == "1" or frame[:2] == "41":
                    return
                elif match := re.match(r"4(?:2|5(\d)-)", frame):
                    count = int(match[1] or 0)
                    attachments = [ws.recv(timeout=PING_TIMEOUT) for _ in range(count)]
                    self._event(client, frame, frame[match.end():], attachments)
        except (ConnectionClosed, TimeoutError):
            pass
        finally:
            with self._lock:
                self.clients.discard(client)
            ws.close()
            self.record(client.label, "in", "disconnected")

    # ── messages ──────────────────────────────────────────────────────────────

    def _event(self, client: Client, frame: str, text: str, attachments: list):
        try:
            event, body = json.loads(text)[:2]
        except (ValueError, TypeError):
            return self.record(client.label, "in", f"not understood: {frame[:300]}")
        if not isinstance(event, str) or not isinstance(body, dict):
            return self.record(client.label, "in", f"not understood: {frame[:300]}")
        self._record_event(client, event, body)
        mid = body.get("id") if isinstance(body.get("id"), str) else None
        if event == "HI":
            client.label = " · ".join(str(body[k])[:60] for k in ("profile", "agent") if body.get(k)) or "unknown"
            return self._ack(client, mid)
        if event == "BRAVA-TOKEN":
            tokens = body.get("tokens")
            token = tokens[0] if isinstance(tokens, list) and tokens and isinstance(tokens[0], str) else ""
            if not token or not self.devices.allowed(token, client.label, client.address):
                return self._ack(client, mid, 401)
            client.key = hashlib.sha256(token.encode()).hexdigest()
            return self._ack(client, mid)
        if not client.key or not self._still_approved(client, event):
            return self._ack(client, mid, 401)
        if event in ("SUB", "UNSUB"):
            topics = {t for t in body.get("topics") or [] if isinstance(t, str) and len(t) < 200}
            client.topics = (client.topics | topics if event == "SUB" else client.topics - topics)
            if len(client.topics) > MAX_TOPICS:
                client.topics -= topics
                return self._ack(client, mid, 400)
            self._ack(client, mid, topics=sorted(topics))
            if event == "SUB":
                for t in topics:
                    self.on_subscribe(t)
        elif event == "PUB" and isinstance(body.get("topic"), str):
            topic = body["topic"]
            reached = self._deliver(topic, text, attachments, client, mid)
            if not ANSWERED.match(topic):
                self._ack(client, mid)
            elif not reached:
                self._ack(client, mid, 404)
        elif event == "ACK":
            with self._lock:
                sender = self._senders.pop(body.get("requestId"), None)
            if sender:
                self._send(sender, frame, attachments)

    def _still_approved(self, client: Client, event: str) -> bool:
        if event in ("SUB", "PUB") and not self.devices.is_approved(client.key):
            client.key, client.topics = None, set()
            return False
        return True

    def _deliver(self, topic, text, attachments, sender, mid) -> int:
        """Pass a published message on. Subscribers get it as an event named after the topic."""
        parts = json.loads(text)
        parts[0] = topic
        frame = (f"45{len(attachments)}-" if attachments else "42") + json.dumps(parts)
        with self._lock:
            targets = [c for c in self.clients if c is not sender and c.key and topic in c.topics]
            if sender and mid and targets and ANSWERED.match(topic):
                self._senders[mid] = sender
                while len(self._senders) > 1000:
                    self._senders.popitem(last=False)
        for c in targets:
            self._send(c, frame, attachments)
        if sender:
            try:
                self.on_message(topic, parts[1])
            except Exception:  # one odd message must not end the connection
                log.exception("could not read a %s message", topic)
        return len(targets)

    def publish(self, topic: str, body: dict) -> int:
        """Send a message from this server."""
        t = datetime.now(timezone.utc)
        message = {"topic": topic, **body, "id": str(uuid.uuid4()), "sequence": 0,
                   "sentAt": t.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                   "sentAtDeviceEpoch": int(time.monotonic() * 1000)}
        return self._deliver(topic, json.dumps(["PUB", message]), [], None, None)

    def _ack(self, client: Client, mid, code=200, **more):
        self._send(client, "42" + json.dumps(["ACK", {
            "id": str(uuid.uuid4()), "requestId": mid, "code": code, "sentAt": now(), **more}]))

    def _send(self, client: Client, frame: str, attachments=()):
        try:
            client.send(frame, attachments)
        except ConnectionClosed:
            pass

    # ── what we learn about the oven ──────────────────────────────────────────

    def _record_event(self, client: Client, event: str, body: dict):
        """Keep messages for study: never tokens, and only the first of each stream."""
        topic = body.get("topic") if isinstance(body.get("topic"), str) else ""
        stream = (f"{client.label} {topic}" if topic.startswith(("telemetry.data", "camera.data"))
                  else f"{client.label} ACK" if event == "ACK" else None)
        if stream:
            if stream in self._logged or len(self._logged) > 200:
                return
            self._logged.add(stream)
        if event == "BRAVA-TOKEN":
            body = {**body, "tokens": "(hidden)"}
        self.record(client.label, "in", f"{event} {json.dumps(body)[:4000]}")

    def record(self, device: str, direction: str, text: str):
        with self.store.edit(content=False) as db:
            db.execute("INSERT INTO link_log (at, device, direction, text) VALUES (?, ?, ?, ?)",
                       (now(), device, direction, text))
            db.execute("DELETE FROM link_log WHERE id <= (SELECT MAX(id) FROM link_log) - ?", (LOG_KEPT,))
