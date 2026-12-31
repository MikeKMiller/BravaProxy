"""
Sign-in for the Brava app, in place of Brava's own. Only server.combined uses it.

Turned on by APP_EMAIL and APP_PASSWORD. The app then gets the account that
tools/archive.py --login saved, and favorites, private recipes and the home screen
need its token. Without them there is no sign-in and those stay open.

Built from the app's code and the login response the archiver saw; not yet tried with
the app. The oven signs in some other way that has not been captured, so it can't use this.

Settings (environment):
    APP_EMAIL     what to type in the app; need not be the Brava one
    APP_PASSWORD  at least 8 characters. Changing it signs every device out
    APP_ACCOUNT   the Brava account ID, only needed if several are archived
"""

import hmac
import os
import re
import secrets
import time

from flask import Flask, jsonify, request

from .store import Store, now

MAX_FAILURES, FAILURE_WINDOW = 5, 15 * 60
MAX_TOKENS = 20
MAX_BODY = 4096
TOKEN = re.compile(r"BRAVA-TOKEN ([\w-]{20,100})(?:\s*,|\s*$)")


class AppLogin:
    def __init__(self, store: Store, email: str, password: str, account: str | None = None):
        if not email or len(password) < 8:
            raise RuntimeError("APP_EMAIL and an APP_PASSWORD of at least 8 characters go together")
        self.store, self.account = store, account
        self.email, self.password = email.strip().casefold().encode(), password.encode()

    @classmethod
    def from_env(cls, store: Store) -> "AppLogin | None":
        email, password = os.environ.get("APP_EMAIL", ""), os.environ.get("APP_PASSWORD", "")
        if not email and not password:
            return None
        return cls(store, email, password, os.environ.get("APP_ACCOUNT"))

    def _hash(self, token: str) -> str:
        # Keyed by the password, so changing it signs everyone out
        return hmac.new(self.password, token.encode(), "sha256").hexdigest()

    def _archived_account(self) -> str | None:
        accounts = self.store.accounts()
        if self.account:
            return self.account if self.account in accounts else None
        return accounts[0] if len(accounts) == 1 else None

    def sign_in(self, client: str, email: str, password: str) -> tuple[dict, int]:
        """The reply and its HTTP status."""
        client = f"app:{client}"  # apart from the admin's, so neither can lock the other out
        with self.store.edit(content=False) as db:
            db.execute("BEGIN IMMEDIATE")  # one attempt at a time, across all processes
            t = time.time()
            db.execute("DELETE FROM login_failures WHERE at < ?", (t - FAILURE_WINDOW,))
            failures = db.execute("SELECT COUNT(*) FROM login_failures WHERE client = ?", (client,)).fetchone()[0]
            if failures >= MAX_FAILURES:
                return problem("Too many failed attempts. Try again in 15 minutes.", 429)
            good = hmac.compare_digest(email.strip().casefold().encode("utf-8", "replace"), self.email)
            good &= hmac.compare_digest(password.encode("utf-8", "replace"), self.password)
            if not good:
                db.execute("INSERT INTO login_failures VALUES (?, ?)", (client, t))
                return problem("Wrong email or password.", 401)
            db.execute("DELETE FROM login_failures WHERE client = ?", (client,))
            actor = self._archived_account()
            if not actor:
                return problem("No single archived account to sign in to. Run tools/archive.py --login, "
                               "or set APP_ACCOUNT.", 503)
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO app_tokens (token_hash, actor_id, created_at) VALUES (?, ?, ?)",
                       (self._hash(token), actor, now()))
            db.execute("DELETE FROM app_tokens WHERE id NOT IN "
                       "(SELECT id FROM app_tokens ORDER BY id DESC LIMIT ?)", (MAX_TOKENS,))
        return self.reply(actor, token), 200

    def reply(self, actor: str, token: str) -> dict:
        """Brava's own login response, as archived, with our token."""
        return {**(self.store.identity(actor) or {}), "actorId": actor, "token": token}

    def token(self) -> str | None:
        match = TOKEN.match(request.headers.get("Authorization", ""))
        return match[1] if match else None

    def signed_in(self) -> str | None:
        """The account this request's token belongs to."""
        token = self.token()
        if not token:
            return None
        with self.store.edit(content=False) as db:
            row = db.execute("SELECT actor_id FROM app_tokens WHERE token_hash = ?",
                             (self._hash(token),)).fetchone()
        return row[0] if row else None


def problem(message: str, status: int) -> tuple[dict, int]:
    return {"error": message, "message": message}, status


def register(app: Flask, login: AppLogin):
    @app.post("/auth/mobile/token")
    def sign_in():
        body = None
        if request.is_json and (request.content_length or 0) <= MAX_BODY:
            body = request.get_json(silent=True)
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ("email", "password")):
            return problem("Send an email and a password.", 400)
        reply, status = login.sign_in(request.remote_addr or "", body["email"], body["password"])
        return private(reply), status

    @app.get("/auth/mobile/token")
    def check_token():
        actor = login.signed_in()
        if not actor:
            return problem("Not signed in.", 401)
        return private(login.reply(actor, login.token()))

    def private(reply: dict):
        r = jsonify(reply)
        r.headers["Cache-Control"] = "no-store"
        return r
