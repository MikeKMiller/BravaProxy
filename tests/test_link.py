import json
import re
import sys
import time
from pathlib import Path

import pytest
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

sys.path.insert(0, str(Path(__file__).parent.parent))
from server import monitor  # noqa: E402
from server.link import Relay  # noqa: E402
from server.store import Store  # noqa: E402
from tests.test_server import Admin, make, paths  # noqa: E402, F401

ID = "oven:AAAA-BBBB-CCCC"


class Device:
    """Talks to the link the way Brava's app does."""

    def __init__(self, port, token, profile):
        self.connection = connect(f"ws://127.0.0.1:{port}/devicenet/?EIO=3&transport=websocket", compression=None)
        self.ws = self.connection.__enter__()
        assert self.ws.recv(5).startswith("0{") and self.ws.recv(5) == "40"
        self.n, self.name = 0, token[::-1]
        assert self.ask("HI", profile=profile, agent="test")["code"] == 200
        self.code = self.ask("BRAVA-TOKEN", tokens=[token])["code"]

    def send(self, event, **body):
        self.n += 1
        body["id"] = f"{self.name}-{self.n}"
        self.ws.send("42" + json.dumps([event, body]))
        return body["id"]

    def next(self):
        return json.loads(self.ws.recv(5)[2:])

    def ask(self, event, **body):
        mid = self.send(event, **body)
        while True:
            name, reply = self.next()
            if name == "ACK" and reply["requestId"] == mid:
                return reply


@pytest.fixture
def store(paths):  # noqa: F811
    return Store(*paths, writable=True)


@pytest.fixture
def relay(store):
    r = Relay(store)
    r.port = r.start("127.0.0.1", 0)
    yield r
    r.stop()


def join(relay, token, profile="mobile"):
    assert Device(relay.port, token, profile).code == 401
    for key, *_, approved, _ in relay.devices.all():
        relay.devices.approve(key)
    d = Device(relay.port, token, profile)
    assert d.code == 200
    return d


def test_unapproved_devices_can_do_nothing(relay):
    oven = join(relay, "oven-token", "oven")
    oven.ask("SUB", topics=[f"remotecontrol.{ID}"])
    stranger = Device(relay.port, "stranger", "mobile")
    assert stranger.code == 401
    assert stranger.ask("SUB", topics=[f"telemetry.data.x.{ID}"])["code"] == 401
    assert stranger.ask("PUB", topic=f"remotecontrol.{ID}", action="start")["code"] == 401
    with pytest.raises(TimeoutError):
        oven.ws.recv(0.3)


def test_removing_a_device_cuts_it_off(relay):
    app = join(relay, "app-token")
    assert app.ask("SUB", topics=["a"])["code"] == 200
    relay.devices.forget(relay.devices.all()[0][0])
    assert app.ask("PUB", topic="a")["code"] == 401


def test_requests_are_answered_by_the_oven(relay):
    oven, app = join(relay, "oven-token", "oven"), join(relay, "app-token")
    assert app.ask("PUB", topic=f"status.request.{ID}")["code"] == 404  # not listening yet
    oven.ask("SUB", topics=[f"status.request.{ID}"])
    mid = app.send("PUB", topic=f"status.request.{ID}")
    topic, body = oven.next()
    assert topic == f"status.request.{ID}" and body["id"] == mid
    oven.send("ACK", requestId=mid, code=200, cook={"name": "Salmon"})
    assert app.next()[1]["cook"] == {"name": "Salmon"}


def test_telemetry_reaches_subscribers_only(relay):
    oven, app, other = join(relay, "oven-token", "oven"), join(relay, "app-token"), join(relay, "third-token")
    topic = f"telemetry.data.full.oncepersecond.{ID}"
    app.ask("SUB", topics=[topic])
    assert oven.ask("PUB", topic=topic, sample=1)["code"] == 200
    assert app.next()[0] == topic
    app.ask("UNSUB", topics=[topic])
    oven.ask("PUB", topic=topic, sample=2)
    for d in (app, other):
        with pytest.raises(TimeoutError):
            d.ws.recv(0.2)


def test_photos_keep_their_attachments(relay):
    oven, app = join(relay, "oven-token", "oven"), join(relay, "app-token")
    topic = f"camera.data.{ID}"
    app.ask("SUB", topics=[topic])
    oven.ws.send('451-' + json.dumps(["PUB", {"id": "p1", "topic": topic, "data": {"_placeholder": True, "num": 0}}]))
    oven.ws.send(b"JPEG")
    assert app.ws.recv(5).startswith(f'451-["{topic}"') and app.ws.recv(5) == b"JPEG"


def test_ping_junk_and_wrong_addresses(relay):
    d = join(relay, "app-token")
    for junk in ("42nope", "42[]", '42["PUB"]', '42[1,2]', '42["PUB",{"topic":5}]', "9", ""):
        d.ws.send(junk)
    d.ws.send(b"junk")
    d.ws.send("2")
    assert d.ws.recv(5) == "3"
    with pytest.raises(InvalidStatus):
        with connect(f"ws://127.0.0.1:{relay.port}/other"):
            pass


def test_log_hides_tokens(relay, store):
    join(relay, "very-secret-token")
    with store.edit(content=False) as db:
        text = str(db.execute("SELECT * FROM link_log").fetchall() + db.execute("SELECT * FROM link_devices").fetchall())
    assert "BRAVA-TOKEN" in text and "very-secret-token" not in text


def test_oven_on_the_link_triggers_alerts(store):
    sent = []

    class Alerts(monitor.Alerts):
        def __init__(self):
            super().__init__(store, sender=lambda rule, event, message, details: sent.append(message), background=False)
    m = monitor.Monitor(store, None, Alerts(), port=0)
    m.alerts.rules.save(None, {"event": "done", "channel": "webhook", "target": "http://x.test", "enabled": "on"})
    m.relay.port = m.relay.start("127.0.0.1", 0)
    try:
        oven = join(m.relay, "oven-token", "oven")
        oven.ask("SUB", topics=[f"telemetry.request.{ID}"])
        topic, body = oven.next()
        assert topic == f"telemetry.request.{ID}" and body["rate"] == "oncepersecond"
        base = "production.event.oven.devicenetd"
        oven.ask("PUB", topic=f"{base}.cook_started.{ID}",
                 eventData={"event": "Cook Started", "properties": {"recipe": {"name": "Salmon"}}})
        oven.ask("PUB", topic=f"telemetry.data.full.oncepersecond.{ID}", sample="odd")
        assert m.ovens[ID].describe()["name"] == "Salmon"
        oven.ask("PUB", topic=f"{base}.cook_completed.{ID}", eventData={"event": "Cook Completed"})
        for _ in range(50):
            if sent:
                break
            time.sleep(0.02)
        assert sent == ["Salmon is finished."]
    finally:
        m.relay.stop()


def test_admin_approves_devices(relay, make):  # noqa: F811
    Device(relay.port, "app-token", "<b>mobile")
    a = Admin(make())
    page = a.get("/alerts").text
    assert "&lt;b&gt;mobile" in page and "Waiting" in page
    key = re.search('name="device" value="(\\w+)"', page)[1]
    assert a.post("/alerts", action="approve", device=key).status_code == 302
    assert Device(relay.port, "app-token", "mobile").code == 200
    a.post("/alerts", action="forget", device=key)
    assert Device(relay.port, "app-token", "mobile").code == 401
