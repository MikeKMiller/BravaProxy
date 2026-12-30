"""
Password-protected management interface. Run it as its own service so it can stay
private while server.api is public:

    ADMIN_PASSWORD=... gunicorn --threads 8 server.admin:app

Settings (environment):
    ADMIN_PASSWORD     required, at least 14 characters
    ADMIN_TOTP_SECRET  optional base32 secret for 6-digit authenticator codes
    TRUST_PROXY=1      behind exactly one HTTPS reverse proxy
    LINK_PORT          run our own device link on this port (see link.py)
    BRAVA_USER, BRAVA_PASS  watch Brava's cook history for alerts (see monitor.py)
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM  for alerts by email
    ALLOW_HTTP=1       permit login without HTTPS (trusted home network only)
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import struct
import time
from urllib.parse import urlsplit

from flask import (Flask, abort, g, redirect, render_template, request, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

from . import alerts, editing, link, monitor
from .api import image_response
from .store import Store, image_id, now

SESSION_SECONDS = 12 * 3600
MAX_FAILURES, FAILURE_WINDOW = 5, 15 * 60
PAGE = 50
MESSAGES = {"saved": "Saved.", "unchanged": "Nothing changed.", "deleted": "Recipe deleted. You can restore it.",
            "restored": "Recipe restored.", "reverted": "Back to Brava's original.",
            "created": "Draft created. Tick Published when it is ready.",
            "category": "Category saved.", "category-deleted": "Category deleted.",
            "alert": "Alert saved.", "alert-deleted": "Alert deleted.",
            "device-approved": "Device approved. It joins the next time it tries.",
            "device-removed": "Device removed.",
            "alert-sent": "Test sent. Check that it arrived."}


def totp(secret: bytes, counter: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    at = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


class Login:
    def __init__(self, password: str, totp_secret: str | None):
        if len(password) < 14:
            raise RuntimeError("ADMIN_PASSWORD must be set to at least 14 characters")
        self.password = password.encode()
        self.secret = None
        if totp_secret:
            text = totp_secret.replace(" ", "").upper()
            try:
                self.secret = base64.b32decode(text + "=" * (-len(text) % 8))
            except binascii.Error:
                raise RuntimeError("ADMIN_TOTP_SECRET is not valid base32") from None
            if len(self.secret) < 10:
                raise RuntimeError("ADMIN_TOTP_SECRET is too short")

    def attempt(self, db, client: str, password: str, code: str) -> str | None:
        """None if the login is good, else the message to show."""
        db.execute("BEGIN IMMEDIATE")  # one attempt at a time, across all processes
        t = time.time()
        db.execute("DELETE FROM login_failures WHERE at < ?", (t - FAILURE_WINDOW,))
        failures = db.execute("SELECT COUNT(*) FROM login_failures WHERE client = ?", (client,)).fetchone()[0]
        if failures >= MAX_FAILURES:
            return "Too many failed attempts. Try again in 15 minutes."
        good = hmac.compare_digest(password.encode(), self.password)
        counter = None
        if self.secret:
            used = db.execute("SELECT value FROM meta WHERE key = 'totp'").fetchone()
            step = int(t // 30)
            counter = next((c for c in (step - 1, step, step + 1) if c > (used[0] if used else 0)
                            and hmac.compare_digest(totp(self.secret, c).encode(), code.strip().encode())),
                           None)
            good = good and counter is not None
        if not good:
            db.execute("INSERT INTO login_failures VALUES (?, ?)", (client, t))
            return "Wrong password or code." if self.secret else "Wrong password."
        if counter:  # each code works once
            db.execute("INSERT OR REPLACE INTO meta VALUES ('totp', ?)", (counter,))
        db.execute("DELETE FROM login_failures WHERE client = ?", (client,))
        return None


def create_app(store: Store | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=20 * 1024 * 1024, MAX_FORM_MEMORY_SIZE=5 * 1024 * 1024,
                      MAX_FORM_PARTS=20_000)
    login_check = Login(os.environ.get("ADMIN_PASSWORD", ""), os.environ.get("ADMIN_TOTP_SECRET"))
    allow_http = os.environ.get("ALLOW_HTTP") == "1"
    if os.environ.get("TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    store = store or Store(writable=True)

    # ── security ──────────────────────────────────────────────────────────────

    def cookie() -> str:
        return "__Host-brava" if request.is_secure else "brava"

    def token_hash() -> str:
        # Keyed by the password, so changing it signs everyone out
        return hmac.new(login_check.password, request.cookies.get(cookie(), "").encode(), "sha256").hexdigest()

    @app.before_request
    def guard():
        g.csrf = None
        if request.method not in ("GET", "HEAD", "OPTIONS", "POST"):
            abort(405)
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                abort(403)
        if request.endpoint in ("static", "login", "health"):
            return None
        with store.edit(content=False) as db:
            row = db.execute("SELECT csrf FROM sessions WHERE token_hash = ? AND expires > ?",
                             (token_hash(), time.time())).fetchone()
        if not row:
            return redirect(url_for("login"))
        g.csrf = row[0]
        if request.method == "POST" and not hmac.compare_digest(
                request.form.get("csrf", "").encode(), g.csrf.encode()):
            abort(403)
        return None

    @app.after_request
    def headers(r):
        r.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'")
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["Referrer-Policy"] = "same-origin"
        if request.endpoint == "image":
            r.headers["Cache-Control"] = "private, max-age=86400"
        elif request.endpoint != "static":
            r.headers["Cache-Control"] = "no-store"
        if request.is_secure:
            r.headers["Strict-Transport-Security"] = "max-age=31536000"
        return r

    @app.context_processor
    def common():
        return {"csrf": g.get("csrf"), "message": MESSAGES.get(request.args.get("msg", ""))}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        blocked = not (request.is_secure or allow_http)
        error = "Login needs HTTPS. See the server docs." if blocked else None
        if request.method == "POST" and not blocked:
            with store.edit(content=False) as db:
                error = login_check.attempt(db, request.remote_addr or "", request.form.get("password", ""),
                                            request.form.get("code", ""))
            if error is None:
                token = secrets.token_urlsafe(32)
                key = hmac.new(login_check.password, token.encode(), "sha256").hexdigest()
                with store.edit(content=False) as db:
                    db.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
                    db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                               (key, secrets.token_urlsafe(32), time.time() + SESSION_SECONDS))
                r = redirect(url_for("recipes"))
                r.set_cookie(cookie(), token, max_age=SESSION_SECONDS, httponly=True,
                             secure=request.is_secure, samesite="Strict", path="/")
                return r
        page = render_template("login.html", error=error, blocked=blocked, code=bool(login_check.secret))
        return page, 403 if error else 200

    @app.post("/logout")
    def logout():
        with store.edit(content=False) as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(),))
        r = redirect(url_for("login"))
        r.delete_cookie(cookie(), path="/", secure=request.is_secure, httponly=True, samesite="Strict")
        return r

    @app.get("/healthz")
    def health():
        return "ok"

    # ── recipes ───────────────────────────────────────────────────────────────

    def find(rid: int) -> dict:
        return store.snapshot().recipes.get(rid) or abort(404)

    def categories() -> list[dict]:
        found = [c for c in store.snapshot().categories.values() if not c["deleted"]]
        return [{k: c[k] for k in ("name", "filter_operation", "notes")}
                for c in sorted(found, key=lambda c: c["name"].casefold())]

    @app.get("/")
    def recipes():
        snap = store.snapshot()
        q, category = request.args.get("q", "").strip(), request.args.get("category", "")
        kind, status = request.args.get("type", ""), request.args.get("status", "")
        words = q.casefold().split()
        checks = {"edited": lambda r: r["id"] in snap.edited, "deleted": lambda r: True,
                  "draft": lambda r: r["pub_status"] != "P", "published": lambda r: r["pub_status"] == "P"}

        def matches(r):
            if (r["id"] in snap.deleted) != (status == "deleted"):
                return False
            text = " ".join([str(r["id"]), r.get("title") or "", r.get("subtitle") or "",
                             *(i.get("name") or "" for i in r["raw_ingredients"])]).casefold()
            return (all(w in text for w in words) and (not kind or r.get("recipe_type") == kind)
                    and (not category or any(t["name"] == category for t in r["tags"]))
                    and checks.get(status, lambda r: True)(r))

        found = sorted(filter(matches, snap.recipes.values()), key=lambda r: (r["title"] or "").casefold())
        page = max(1, request.args.get("page", 1, type=int))
        filters = {k: v for k, v in (("q", q), ("category", category), ("type", kind), ("status", status)) if v}
        return render_template(
            "recipes.html", recipes=found[(page - 1) * PAGE:page * PAGE], total=len(found), page=page,
            pages=max(1, -(-len(found) // PAGE)), filters=filters, categories=categories(), snap=snap,
            types=sorted({r.get("recipe_type") or "" for r in snap.recipes.values()}))

    def edit_page(recipe, error=None, text=None, form=None):
        snap = store.snapshot()
        names = {i["id"]: i.get("name") for i in recipe["raw_ingredients"]}
        page = render_template(
            "edit.html", r=recipe, error=error, text=text, form=form or {}, e=editing, names=names,
            categories=categories(), chosen=set(form.getlist("category")) if form
            else {t["name"] for t in recipe["tags"]},
            photo=image_id(recipe["photo"]) if store.has_photo(recipe.get("photo")) else None,
            original=store.is_original(recipe["id"]), edited=recipe["id"] in snap.edited,
            deleted=recipe["id"] in snap.deleted)
        return page, 400 if error else 200

    def store_if_changed(old, new):
        if new == old:
            return redirect(url_for("edit", rid=old["id"], msg="unchanged"))
        store.save_recipe(new)
        return redirect(url_for("edit", rid=old["id"], msg="saved"))

    @app.route("/recipes/<int:rid>", methods=["GET", "POST"])
    def edit(rid):
        recipe = find(rid)
        if request.method == "GET":
            return edit_page(recipe)
        try:
            changed = editing.apply_form(recipe, request.form, categories())
            if "remove-photo" in request.form:
                changed["photo"] = None
            upload = request.files.get("photo")
            if upload and upload.filename:
                changed["photo"] = store.add_image(upload.read())
            return store_if_changed(recipe, changed)
        except ValueError as e:
            return edit_page(recipe, str(e), form=request.form)

    @app.route("/recipes/<int:rid>/json", methods=["GET", "POST"])
    def edit_json(rid):
        recipe = find(rid)
        text, error = json.dumps(recipe, indent=2, ensure_ascii=False), None
        if request.method == "POST":
            text = request.form.get("json", "")
            try:
                changed = json.loads(text)
                editing.validate(changed)
                if changed.get("id") != rid:
                    raise ValueError("the id can't be changed; duplicate the recipe instead")
                return store_if_changed(recipe, changed)
            except (ValueError, RecursionError) as e:
                error = str(e)
        return render_template("json.html", r=recipe, text=text, error=error), 400 if error else 200

    @app.post("/recipes/new")
    def new():
        rid, setup_id = store.new_ids()
        title = " ".join(request.form.get("title", "").split()) or "New recipe"
        store.save_recipe(editing.blank_recipe(rid, setup_id, title, now()))
        return redirect(url_for("edit", rid=rid, msg="created"))

    @app.post("/recipes/<int:rid>/<any(duplicate, delete, restore, revert):action>")
    def act(rid, action):
        find(rid)
        if action == "duplicate":
            return redirect(url_for("edit", rid=store.duplicate(rid), msg="created"))
        if action == "revert":
            if not store.is_original(rid):
                abort(400)
            store.revert(rid)
        else:
            store.set_deleted(rid, action == "delete")
        return redirect(url_for("edit", rid=rid, msg={"delete": "deleted", "restore": "restored",
                                                       "revert": "reverted"}[action]))

    @app.get("/images/<iid>")
    def image(iid):
        return image_response(store, iid)

    # ── categories ────────────────────────────────────────────────────────────

    @app.route("/categories", methods=["GET", "POST"])
    def category_list():
        error = None
        if request.method == "POST":
            f = request.form
            try:
                if f.get("action") == "delete":
                    store.delete_category(f.get("key", ""))
                    return redirect(url_for("category_list", msg="category-deleted"))
                store.save_category(f.get("key") or None, f.get("name", ""), f.get("notes", "").strip(),
                                    f.get("filter_operation", "OR"))
                return redirect(url_for("category_list", msg="category"))
            except ValueError as e:
                error = str(e)
        snap = store.snapshot()
        counts = {}
        for rid, r in snap.recipes.items():
            for t in r["tags"] if rid not in snap.deleted else []:
                counts[t["name"]] = counts.get(t["name"], 0) + 1
        rows = sorted(snap.categories.items(), key=lambda kc: kc[1]["name"].casefold())
        page = render_template("categories.html", rows=rows, counts=counts, error=error)
        return page, 400 if error else 200

    # ── alerts ────────────────────────────────────────────────────────────────

    @app.route("/alerts", methods=["GET", "POST"])
    def alert_list():
        rules, error, form = alerts.Rules(store), None, None
        if request.method == "POST":
            rid, action = request.form.get("id", type=int), request.form.get("action")
            try:
                if action in ("approve", "forget"):
                    getattr(link.Devices(store), action)(request.form.get("device", ""))
                    return redirect(url_for("alert_list", msg="device-approved" if action == "approve"
                                            else "device-removed"))
                if action == "delete":
                    rules.delete(rid)
                    return redirect(url_for("alert_list", msg="alert-deleted"))
                if action == "test":
                    rule = next((r for r in rules.all() if r["id"] == rid), None) or abort(404)
                    problem = alerts.Alerts(store, background=False).deliver_now(
                        rule, "test", f"Test of “{rule['name']}”.", {})
                    if problem:
                        raise ValueError(f"The test failed. {problem}")
                    return redirect(url_for("alert_list", msg="alert-sent"))
                rules.save(rid, request.form)
                return redirect(url_for("alert_list", msg="alert"))
            except ValueError as e:
                error, form = str(e), request.form if rid is None else None
        page = render_template(
            "alerts.html", rules=rules.all(), history=rules.history(), status=monitor.status(store),
            events=alerts.EVENTS, channels=alerts.CHANNELS, email_ready=alerts.email_ready(),
            devices=link.Devices(store).all(),
            form=form, error=error)
        return page, 400 if error else 200

    return app


def __getattr__(name):  # so importing this module doesn't need a database
    if name == "app":
        store = Store(writable=True)
        globals()["app"] = create_app(store)
        monitor.start(store)
        return globals()["app"]
    raise AttributeError(name)
