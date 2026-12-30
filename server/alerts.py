"""
Turns what the oven reports into alerts, and sends them.

Oven works out what happened from Brava's device link messages (field names come from
the app's code). Rules are edited in the admin and kept in edits.db.
"""

import json
import os
import re
import smtplib
import ssl
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from urllib.parse import urlsplit

from .store import Store, now

EVENTS = {
    "started": "Cook started",
    "preheated": "Preheating finished",
    "step": "Next step started",
    "needs_you": "Oven is paused or needs you",
    "minutes_left": "Minutes left",
    "probe": "Probe reaches temperature (°F)",
    "almost_done": "Oven says almost done",
    "done": "Cook finished",
    "error": "Oven error",
}
LIMITS = {"minutes_left": (1, 600), "probe": (50, 500)}  # events that need a number
CHANNELS = {"webhook": "Webhook (JSON)", "push": "ntfy push (plain text)", "email": "Email"}
EMAIL = re.compile(r"[^\s@,<>]+@[^\s@,<>]+\.[^\s@,<>]+")
LOG_KEPT = 200


class Oven:
    """Current state of one oven. Each update returns the events it caused."""

    def __init__(self):
        self.status = "idle"
        self.name = None
        self.systemMode = None
        self.preheating = False
        self.waiting = None  # why the oven needs someone
        self._new_cook()

    def _new_cook(self):
        self.step = self.verb = self.comment = self.remaining = self.probe = None
        self._value, self._trend = None, 0
        self.preheating, self.waiting = False, None
        self.levels, self.fired = {}, set()  # for Alerts.levels: last readings, rules already sent

    def title(self) -> str:
        return self.name or "Your cook"

    def lifecycle(self, data: dict) -> list[tuple[str, str]]:
        event = data.get("event")
        context = data.get("context") or {}
        if event == "Cook Started":
            self._new_cook()
            recipe = (data.get("properties") or {}).get("recipe") or {}
            self.status = "cooking"
            self.name = (recipe.get("display_name") or recipe.get("name") or context.get("recipeName")
                         or context.get("procedureName"))
            return [("started", f"{self.title()} started.")]
        if event == "Cook Completed":
            title = self.title()
            self.status, self.name = "idle", None
            self._new_cook()
            return [("done", f"{title} is finished.")]
        if event == "Error Occurred":
            self.status = "error"
            return [("error", "The oven reported an error. Check its screen.")]
        return []

    def almost_done(self) -> list[tuple[str, str]]:
        return [("almost_done", f"{self.title()} is almost done.")]

    def telemetry(self, data: dict) -> list[tuple[str, str]]:
        sample, timers = data.get("sample") or {}, data.get("timers") or {}
        found = []
        self.systemMode = (sample.get("mon") or {}).get("systemMode")
        if self.status != "cooking" and self.systemMode == "active":
            self.status = "cooking"  # connected part way through a cook

        timer = timers.get("cook") or {}
        steps, index = timer.get("timelineData") or [], timer.get("stepIndex")
        current = steps[index] if isinstance(index, int) and 0 <= index < len(steps) else {}
        self.verb, self.comment = current.get("verb"), current.get("comment")
        if self.status == "cooking" and timer.get("state") != "inactive":
            preheating = bool(timer.get("isPreheating"))
            if self.preheating and not preheating:
                found.append(("preheated", f"{self.title()}: preheating is finished."))
            self.preheating = preheating
            if current and index != self.step:
                if self.step is not None:
                    found.append(("step", f"{self.title()}: {self._step_text() or f'step {index + 1}'}."))
                self.step = index
            self._time(timer)

        bc = sample.get("bc") or {}
        reason = (timers.get("additionalContext") or {}).get("reason")
        waiting = None
        if bc.get("state") == "paused" and bc.get("prevStep") != "?":  # "?" is the app's own exception
            waiting = "is paused"
        elif reason == "TempSensor required":
            waiting = "needs the TempSensor plugged in"
        if waiting and waiting != self.waiting:
            text = self._step_text()
            found.append(("needs_you", f"{self.title()} {waiting}{': ' + text if text else ''}."))
        self.waiting = waiting

        celsius = (sample.get("probe") or {}).get("probeTemp")
        # An unplugged probe reads far below freezing
        self.probe = celsius * 9 / 5 + 32 if isinstance(celsius, (int, float)) and celsius > -20 else None
        return found

    def _step_text(self) -> str:
        return " ".join(str(t).strip().rstrip(".") for t in (self.verb, self.comment) if t)

    def _time(self, timer: dict):
        """The app doesn't show whether the timer counts up or down, so watch which way it goes."""
        value, top = timer.get("value"), timer.get("max")
        if self.preheating or not isinstance(value, (int, float)):
            self.remaining = self._value = None
            return
        if self._value is not None and value != self._value:
            self._trend = max(-3, min(3, self._trend + (1 if value > self._value else -1)))
        self._value = value
        if self._trend <= -2:
            self.remaining = max(0, value)
        elif self._trend >= 2 and isinstance(top, (int, float)) and top > 0:
            self.remaining = max(0, top - value)

    def describe(self) -> dict:
        return {"status": self.status, "name": self.name, "step": self._step_text() or None,
                "remaining": self.remaining, "probe_f": self.probe and round(self.probe),
                "waiting": self.waiting}


# ── rules ─────────────────────────────────────────────────────────────────────

def clean_rule(form) -> tuple:
    """Validated (name, event, value, channel, target) from the admin form."""
    event, channel = form.get("event"), form.get("channel")
    target = (form.get("target") or "").strip()
    if event not in EVENTS or channel not in CHANNELS:
        raise ValueError("choose an event and how to send it")
    value = None
    if event in LIMITS:
        low, high = LIMITS[event]
        try:
            value = int(form.get("value") or "")
        except ValueError:
            value = None
        if value is None or not low <= value <= high:
            raise ValueError(f"“{EVENTS[event]}” needs a number from {low} to {high}")
    if channel == "email":
        if not EMAIL.fullmatch(target):
            raise ValueError("enter one email address")
    else:
        url = urlsplit(target)
        if url.scheme not in ("http", "https") or not url.hostname or re.search(r"\s", target):
            raise ValueError("enter a full address starting with http:// or https://")
    name = " ".join((form.get("name") or "").split())[:80]
    return name or EVENTS[event], event, value, channel, target


class Rules:
    def __init__(self, store: Store):
        self.store = store

    def _query(self, sql, args=()):
        with self.store.edit(content=False) as db:
            return db.execute(sql, args).fetchall()

    def all(self) -> list[dict]:
        keys = ("id", "name", "event", "value", "channel", "target", "enabled")
        return [dict(zip(keys, r)) for r in self._query(f"SELECT {', '.join(keys)} FROM alert_rules ORDER BY id")]

    def save(self, rule_id: int | None, form):
        rule, enabled = clean_rule(form), int("enabled" in form)
        if rule_id is None:
            self._query("INSERT INTO alert_rules (name, event, value, channel, target, enabled) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (*rule, enabled))
        else:
            self._query("UPDATE alert_rules SET name = ?, event = ?, value = ?, channel = ?, target = ?, "
                        "enabled = ? WHERE id = ?", (*rule, enabled, rule_id))

    def delete(self, rule_id: int):
        self._query("DELETE FROM alert_rules WHERE id = ?", (rule_id,))

    def log(self, rule: str, message: str, error: str | None):
        self._query("INSERT INTO alert_log (at, rule, message, error) VALUES (?, ?, ?, ?)",
                    (now(), rule, message, error))
        self._query("DELETE FROM alert_log WHERE id <= (SELECT MAX(id) FROM alert_log) - ?", (LOG_KEPT,))

    def history(self, limit=30) -> list[tuple]:
        return self._query("SELECT at, rule, message, error FROM alert_log ORDER BY id DESC LIMIT ?", (limit,))


# ── sending ───────────────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def send(rule: dict, event: str, message: str, details: dict):
    """Deliver one alert, or raise."""
    if rule["channel"] == "email":
        return _email(rule["target"], message)
    if rule["channel"] == "push":
        body, headers = message.encode(), {"Title": "Brava", "Content-Type": "text/plain; charset=utf-8"}
    else:
        body = json.dumps({"event": event, "message": message, "rule": rule["name"], "at": now(),
                           "oven": details}).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request(rule["target"], body, {**headers, "User-Agent": "BravaProxy"})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=10):
        return None


def email_ready() -> bool:
    return bool(os.environ.get("SMTP_HOST") and (os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")))


def _email(to: str, message: str):
    if not email_ready():
        raise RuntimeError("email is not set up: set SMTP_HOST and SMTP_FROM on the server")
    env = os.environ
    mail = EmailMessage()
    mail["Subject"], mail["To"] = f"Brava: {message}", to
    mail["From"] = env.get("SMTP_FROM") or env["SMTP_USER"]
    mail.set_content(message)
    port, tls = int(env.get("SMTP_PORT") or 587), ssl.create_default_context()
    server = (smtplib.SMTP_SSL(env["SMTP_HOST"], port, timeout=15, context=tls) if port == 465
              else smtplib.SMTP(env["SMTP_HOST"], port, timeout=15))
    with server:
        if port != 465:
            server.ehlo()
            if server.has_extn("starttls"):
                server.starttls(context=tls)
                server.ehlo()
            elif env.get("SMTP_PASS"):
                raise RuntimeError("the mail server offers no encryption, so the password was not sent")
        if env.get("SMTP_PASS"):
            server.login(env.get("SMTP_USER", ""), env["SMTP_PASS"])
        server.send_message(mail)


class Alerts:
    """Matches events against the rules and sends whatever fits."""

    def __init__(self, store: Store, sender=send, background=True):
        self.rules, self.sender = Rules(store), sender
        self.pool = ThreadPoolExecutor(4) if background else None

    def events(self, oven: Oven, found: list[tuple[str, str]]):
        for event, message in found:
            for rule in self.rules.all():
                if rule["enabled"] and rule["event"] == event:
                    self.deliver(rule, event, message, oven.describe())

    def levels(self, oven: Oven):
        """Alerts for passing a number. Fires once per cook, and only when it is crossed."""
        for event, new, falling in (("minutes_left", oven.remaining, True), ("probe", oven.probe, False)):
            if new is None:
                continue  # keep the last reading across a gap
            old = oven.levels.get(event)
            oven.levels[event] = new
            if old is None or old == new:
                continue
            for rule in self.rules.all():
                if not rule["enabled"] or rule["event"] != event:
                    continue
                limit = rule["value"] * (60 if falling else 1)
                crossed = old > limit >= new if falling else old < limit <= new
                if crossed and rule["id"] not in oven.fired:
                    oven.fired.add(rule["id"])
                    text = (f"{oven.title()}: about {rule['value']} minute{'s' * (rule['value'] != 1)} left."
                            if falling else f"{oven.title()}: the probe reached {rule['value']}°F.")
                    self.deliver(rule, event, text, oven.describe())

    def deliver(self, rule, event, message, details):
        if self.pool:
            self.pool.submit(self.deliver_now, rule, event, message, details)
        else:
            self.deliver_now(rule, event, message, details)

    def deliver_now(self, rule, event, message, details) -> str | None:
        error = None
        for _ in range(2):
            try:
                self.sender(rule, event, message, details)
                error = None
                break
            except Exception as e:  # any failure belongs in the log, not in the monitor
                error = f"{type(e).__name__}: {e}"[:300]
        self.rules.log(rule["name"], message, error)
        return error
