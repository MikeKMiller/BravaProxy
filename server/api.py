"""
Public, read-only replacement for Brava's recipe API. Has no login and no writes.
With personal=True (server.combined only) it also serves favorites, private recipes and
the home screen, and the app's sign-in if one is set up (see login.py).

    gunicorn --threads 8 server.api:app
"""

import os
from urllib.parse import urlencode

from flask import Flask, Response, abort, jsonify, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

from . import login as app_login
from . import personal as accounts
from .store import Store, sniff_image

MAX_LIMIT = 100
# What the real API leaves out at lower detail levels
LEVEL_0 = {"created", "display_name", "id", "instruction_sets", "legacy_content_recipes",
           "legacy_recipes", "name", "photo", "pub_status", "recipe_type", "search_synonyms",
           "short_name", "time_slider_percentage_allowance", "title"}
FULL_ONLY = {"setups", "raw_ingredients", "cookware", "cookables", "cookable_sets"}


def image_response(store: Store, iid: str) -> Response:
    if path := store.image_file(iid):
        r = send_file(path.resolve())
    elif data := store.image(iid):
        r = Response(data, content_type=sniff_image(data) or "application/octet-stream")
    else:
        abort(404)
    r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


def number(name: str, default: int) -> int:
    try:
        return max(0, int(request.args.get(name, default)))
    except ValueError:
        abort(400)


def create_app(store: Store | None = None, personal: bool = False) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.json.sort_keys = False
    store = store or Store(writable=personal)
    login = app_login.AppLogin.from_env(store) if personal else None
    if personal:
        accounts.register(app, store, login)
        if os.environ.get("TRUST_PROXY") == "1":  # failed sign-ins are counted per address
            app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    if login:
        app_login.register(app, login)

    def own_recipes() -> list[dict]:
        actor = accounts.current_account(store, login) if personal else None
        return store.own_recipes(actor) if actor else []

    def base_url() -> str:
        return (os.environ.get("PUBLIC_URL") or request.host_url).rstrip("/")

    def render(recipe: dict) -> dict:
        level = number("detail_level", 0)
        if level == 0:
            recipe = {k: v for k, v in recipe.items() if k in LEVEL_0}
        elif level == 1:
            recipe = {k: v for k, v in recipe.items() if k not in FULL_ONLY}
        return store.local_photos(recipe, base_url())

    @app.get("/publisher/recipev3/")
    def recipes():
        found = store.snapshot().published()
        if request.args.get("owner", "").lower() == "true":
            if personal:
                accounts.need_account(store, login)
            found = own_recipes()
        elif "recipe_ids" in request.args:
            found = found + own_recipes()
        if "recipe_ids" in request.args:
            ids = set(request.args["recipe_ids"].split(",")[:MAX_LIMIT])
            return jsonify([render(r) for r in found if str(r["id"]) in ids])
        if kind := request.args.get("recipe_type"):
            found = [r for r in found if r.get("recipe_type") == kind]
        limit = min(number("limit", 25) or 25, MAX_LIMIT)
        offset = number("offset", 0)

        def link(o):
            args = {**request.args.to_dict(), "limit": limit, "offset": o}
            if o <= 0:
                args.pop("offset")
            return f"{base_url()}{request.path}?{urlencode(sorted(args.items()))}"

        return jsonify({
            "count": len(found),
            "next": link(offset + limit) if offset + limit < len(found) else None,
            "previous": link(offset - limit) if offset > 0 else None,
            "results": [render(r) for r in found[offset:offset + limit]],
        })

    @app.get("/publisher/recipev3/<int:rid>/")
    def recipe(rid):
        snap = store.snapshot()
        r = snap.recipes.get(rid)
        if not r and (own := [o for o in own_recipes() if o["id"] == rid]):
            return jsonify(render(own[0]))
        if not r or rid in snap.deleted or r.get("pub_status") != "P":
            abort(404)
        return jsonify(render(r))

    if personal:
        @app.get("/publisher/v3/home/")
        def home_screen():
            actor = accounts.need_account(store, login)
            page = store.home_screen(actor) if actor else None
            if page is None:
                abort(404)
            return jsonify(store.local_photos(page, base_url()))

    @app.get("/cooking/preset/")
    def presets():
        ids = request.args.get("preset_ids")
        found = store.presets(ids.split(",")[:MAX_LIMIT] if ids else None)
        return jsonify(store.local_photos(found, base_url()))

    @app.get("/images/<iid>")
    def image(iid):
        return image_response(store, iid)

    @app.get("/healthz")
    def health():
        return jsonify({"recipes": len(store.snapshot().published())})

    @app.errorhandler(401)
    def not_signed_in(_):
        return jsonify({"detail": "Sign in first."}), 401

    @app.errorhandler(404)
    def not_found(_):
        return jsonify({"detail": "Not found."}), 404

    return app


def __getattr__(name):  # so importing this module doesn't need a database
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
