import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from server import admin, alerts, monitor  # noqa: E402
from server.alerts import Alerts, Oven, Rules  # noqa: E402
from server.store import Store  # noqa: E402
from tests.test_server import Admin, make, paths  # noqa: E402, F401

OVEN = "oven:AAAA-BBBB-CCCC"


@pytest.fixture
def store(paths):  # noqa: F811
    return Store(*paths, writable=True)


@pytest.fixture
def sent(store):
    """An Alerts whose messages end up in a list."""
    out = []
    a = Alerts(store, sender=lambda rule, event, message, details: out.append(message), background=False)
    a.out = out
    return a


def rule(store, event, value="", channel="webhook", target="http://hook.test/x", **extra):
    Rules(store).save(None, {"event": event, "value": value, "channel": channel, "target": target,
                             "enabled": "on", **extra})


def started(name="Salmon"):
    return {"event": "Cook Started", "context": {}, "properties": {"recipe": {"name": name}}}


def tele(value=None, top=600, index=0, state="cooking", prev="x", preheating=False, probe=None, reason=None):
    return {"sample": {"bc": {"state": state, "prevStep": prev}, "mon": {"systemMode": "active"},
                       "probe": {"probeTemp": probe}},
            "timers": {"additionalContext": {"reason": reason} if reason else None,
                       "cook": {"value": value, "max": top, "min": top, "stepIndex": index, "state": "active",
                                "isPreheating": preheating,
                                "timelineData": [{"verb": "Searing"}, {"verb": "Flip", "comment": "Turn it over."}]}}}


def test_lifecycle_events():
    oven = Oven()
    assert oven.lifecycle(started()) == [("started", "Salmon started.")]
    assert oven.almost_done() == [("almost_done", "Salmon is almost done.")]
    assert oven.lifecycle({"event": "Cook Completed"}) == [("done", "Salmon is finished.")]
    assert oven.describe()["status"] == "idle"
    assert oven.lifecycle({"event": "Error Occurred"})[0][0] == "error"
    assert oven.lifecycle({"event": "Something New"}) == [] and oven.lifecycle({}) == []


def test_steps_preheating_and_pauses_are_each_reported_once():
    oven = Oven()
    oven.lifecycle(started())
    seen = []
    for t in (tele(preheating=True), tele(preheating=True), tele(1), tele(2), tele(3, index=1), tele(4, index=1),
              tele(4, index=1, state="paused"), tele(4, index=1, state="paused"), tele(5, index=1),
              tele(5, index=1, state="paused"), tele(6, index=1, state="paused", prev="?")):
        seen += oven.telemetry(t)
    assert [e for e, _ in seen] == ["preheated", "step", "needs_you", "needs_you"]
    assert seen[1][1] == "Salmon: Flip Turn it over."
    assert seen[2][1] == "Salmon is paused: Flip Turn it over."


def test_missing_probe_needs_you():
    oven = Oven()
    assert oven.telemetry(tele(reason="TempSensor required")) == [
        ("needs_you", "Your cook needs the TempSensor plugged in: Searing.")]


@pytest.mark.parametrize("odd", [{}, {"sample": None, "timers": None}, {"timers": {"cook": {}}},
                                 {"timers": {"cook": {"stepIndex": 9, "timelineData": []}}},
                                 {"sample": {"probe": {"probeTemp": "hot"}}}])
def test_odd_telemetry_is_ignored(odd):
    assert Oven().telemetry(odd) == []


@pytest.mark.parametrize("values", [range(400, 200, -1), range(200, 400)])  # counting down, or up to 600
def test_minutes_left_fires_once_whichever_way_the_timer_counts(store, sent, values):
    rule(store, "minutes_left", "5")
    oven = Oven()
    oven.lifecycle(started())
    for v in [*values, 295, 305, 295]:
        oven.telemetry(tele(v))
        sent.levels(oven)
    assert sent.out == ["Salmon: about 5 minutes left."]
    oven.lifecycle(started("Toast"))  # the next cook starts fresh
    for v in values:
        oven.telemetry(tele(v))
        sent.levels(oven)
    assert sent.out[1:] == ["Toast: about 5 minutes left."]


def test_minutes_left_is_skipped_for_shorter_cooks(store, sent):
    rule(store, "minutes_left", "5")
    oven = Oven()
    for v in range(120, 0, -1):
        oven.telemetry(tele(v))
        sent.levels(oven)
    assert sent.out == []


def test_probe_alert_uses_fahrenheit(store, sent):
    rule(store, "probe", "140")
    oven = Oven()
    for c in (-52, 20, 59, None, 61, 62):  # 140 F is 60 C
        oven.telemetry(tele(probe=c))
        sent.levels(oven)
    assert sent.out == ["Your cook: the probe reached 140°F."]


@pytest.mark.parametrize("change", [
    {"event": "nope"}, {"channel": "sms"}, {"event": "minutes_left"}, {"event": "minutes_left", "value": "0"},
    {"event": "probe", "value": "x"}, {"target": "ftp://x/y"}, {"target": "http://"}, {"target": "http://a b"},
    {"channel": "email", "target": "http://x"}, {"channel": "email", "target": "a@b.co, c@d.co"},
    {"channel": "email", "target": "a@b.co\nBcc: x@y.co"}])
def test_bad_rules_are_rejected(change):
    with pytest.raises(ValueError):
        alerts.clean_rule({"event": "done", "channel": "webhook", "target": "http://x.test", **change})


def test_failures_are_logged_and_disabled_rules_stay_quiet(store):
    def fail(*a):
        raise OSError("no route")
    rule(store, "done")
    Rules(store).save(None, {"event": "done", "channel": "webhook", "target": "http://off.test"})
    Alerts(store, sender=fail, background=False).events(Oven(), [("done", "x")])
    (row,) = Rules(store).history()
    assert row[1:] == ("Cook finished", "x", "OSError: no route")


# ── cook history ──────────────────────────────────────────────────────────────

def entry(i, minutes=10, ago=5, **more):
    end = datetime.now(timezone.utc) - timedelta(seconds=ago)
    return {"id": i, "recorded_at": (end - timedelta(minutes=minutes)).isoformat(),
            "created_at": end.isoformat().replace("+00:00", "Z"), "display_name": "Salmon", **more}


@pytest.fixture
def watch(store, sent):
    rule(store, "done")
    m = monitor.Monitor(store, None, sent)
    m.history([entry(1, ago=60)])
    assert sent.out == []  # what was there before is not news
    return m


def test_history_reports_new_cooks_once(watch, sent):
    for _ in range(2):
        watch.history([entry(2), entry(1, ago=60)])
    assert sent.out == ["Salmon is finished."]


def test_history_ignores_late_uploads(watch, sent):
    watch.history([entry(2, ago=3600), entry(3, minutes=600)])
    assert sent.out == []


def test_link_and_history_do_not_both_report(watch, sent):
    done = {"eventData": {"event": "Cook Completed"}}
    watch.message(OVEN, "lifecycle", done)
    watch.history([entry(2)])
    assert len(sent.out) == 1
    watch.link_done = 0
    watch.history([entry(3)])
    watch.message(OVEN, "lifecycle", done)
    assert len(sent.out) == 2


def test_only_one_process_watches(store):
    a, b = monitor.Monitor(store, None), monitor.Monitor(store, None)
    assert a.tick() and not b.tick() and a.tick()
    with store.edit(content=False) as db:
        db.execute("UPDATE monitor SET until = ?", (time.time() - 1,))
    assert monitor.status(store) is None
    assert b.tick() and not a.tick()
    assert monitor.status(store)["link"] == "connecting"


# ── the device link ───────────────────────────────────────────────────────────

class FakeSocket:
    """Answers like Brava's device link, then plays back some messages."""

    def __init__(self, playback, codes=()):
        self.inbox, self.playback, self.sent, self.codes = ['0{"pingInterval":25000}', "40"], playback, [], dict(codes)

    def send(self, frame):
        if not frame.startswith("42"):
            return self.sent.append(frame)
        event, body = json.loads(frame[2:])
        self.sent.append((event, body))
        if event != "PUB":
            self.inbox.append("42" + json.dumps(["ACK", {"requestId": body["id"], "code": self.codes.get(event, 200)}]))
        if event == "SUB":
            self.inbox += ["2", "42garbage"] + ["42" + json.dumps(m) for m in self.playback]

    def recv(self):
        if not self.inbox:
            return ""  # closed
        return self.inbox.pop(0)

    settimeout = close = lambda self, *a: None


class FakeAccount:
    forgotten = False

    def session(self):
        return {"token": "T0KEN", "actorId": "user:1"}

    def ovens(self):
        return [OVEN]

    def forget(self):
        self.forgotten = True


def connect(socket, account=None):
    import threading
    got, ready = [], []
    with pytest.raises(RuntimeError) as e:
        monitor.Link(account or FakeAccount(), lambda *a: got.append(a), connect=lambda *a, **k: socket).run(
            threading.Event(), lambda: ready.append(1))
    return got, ready, str(e.value)


def test_link_signs_in_subscribes_and_reads():
    topic = f"production.event.oven.devicenetd.cook_completed.{OVEN}"
    socket = FakeSocket([[topic, {"eventData": {"event": "Cook Completed"}}], ["other.topic", {}]])
    got, ready, error = connect(socket)
    assert got == [(OVEN, "lifecycle", {"eventData": {"event": "Cook Completed"}})] and ready
    assert "closed" in error
    calls = [s for s in socket.sent if isinstance(s, tuple)]
    assert [c[0] for c in calls] == ["HI", "BRAVA-TOKEN", "SUB", "PUB"]
    assert calls[1][1]["tokens"] == ["T0KEN"] and len(calls[2][1]["topics"]) == 5
    assert calls[3][1]["topic"] == f"telemetry.request.{OVEN}"
    assert "3" in socket.sent


def test_link_drops_a_refused_token():
    account = FakeAccount()
    _, ready, error = connect(FakeSocket([], {"BRAVA-TOKEN": 401}), account)
    assert account.forgotten and not ready and "401" in error


# ── admin page ────────────────────────────────────────────────────────────────

def test_admin_alerts_page(make, monkeypatch):  # noqa: F811
    a = Admin(make())
    form = {"event": "minutes_left", "value": "5", "channel": "push", "target": "https://ntfy.test/<b>", "enabled": "on"}
    assert a.post("/alerts", **form).status_code == 302
    page = a.get("/alerts").text
    assert "https://ntfy.test/&lt;b&gt;" in page and "Not watching" in page
    rid = re.search('name="id" value="(\\d+)"', page)[1]
    assert a.post("/alerts", **{**form, "value": ""}).status_code == 400
    calls = []
    monkeypatch.setattr(alerts.Alerts.__init__, "__defaults__", (lambda *x: calls.append(x), True))
    assert "msg=alert-sent" in a.post("/alerts", id=rid, action="test").location
    assert calls[0][1] == "test"
    assert a.post("/alerts", id=rid, action="delete").status_code == 302
    assert 'name="id"' not in a.get("/alerts").text


def test_alerts_need_login(make):  # noqa: F811
    client = make()
    assert client.get("/alerts").status_code == 302
    assert client.post("/alerts", data={"event": "done"}).status_code == 302
