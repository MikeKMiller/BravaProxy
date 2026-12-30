"""
Favorites and private recipes, kept separately for each Brava account ID.

Only server.combined (home use) turns this on. There is no login: anyone who can
reach the server can read and change favorites. The public server.api never has it.

Archived favorites come from recipes.db; changes go to edits.db, so re-running
tools/archive.py does not undo them.
"""

import json
import re

from flask import Flask, abort, jsonify, request

from .store import Store

ACCOUNT = re.compile(r"[\w:.-]{1,80}")
ITEM_ID = re.compile(r"[\w.-]{1,100}")
ITEM_TYPE = re.compile(r"\w{1,40}")
MAX_BODY = 4096
MAX_FAVORITES = 2000


def current_account(store: Store) -> str | None:
    """The account the app names, or the only one archived."""
    actor = request.headers.get("Brava-ActorId")
    if actor:
        return actor if ACCOUNT.fullmatch(actor) else abort(400)
    accounts = store.accounts()
    return accounts[0] if len(accounts) == 1 else None


def register(app: Flask, store: Store):
    def as_preferences(actor: str):
        # Brava returns each entry as a JSON string inside the list
        return jsonify([json.dumps({"id": f["id"], "type": f["type"]}, separators=(",", ":"))
                        for f in store.favorites(actor)])

    @app.get("/cooking/favorite_cooks/")
    def favorite_cooks():
        actor = current_account(store)
        return jsonify(store.favorites(actor) if actor else [])

    @app.get("/<actor>/preferences/favorites")
    def get_favorites(actor):
        if not ACCOUNT.fullmatch(actor):
            abort(404)
        return as_preferences(actor)

    @app.post("/<actor>/preferences/favorites/<any(add, delete):action>")
    def change_favorites(actor, action):
        if not ACCOUNT.fullmatch(actor):
            abort(404)
        # Insisting on JSON also stops other websites posting here from a browser
        if not request.is_json or (request.content_length or 0) > MAX_BODY:
            abort(400)
        body = request.get_json()
        try:
            item = json.loads(body[action])
            item_id, item_type = item["id"], item["type"]
            valid = ITEM_ID.fullmatch(item_id) and ITEM_TYPE.fullmatch(item_type)
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            abort(400)
        if action == "add" and len(store.favorites(actor)) >= MAX_FAVORITES:
            abort(400)
        store.set_favorite(actor, item_type, item_id, action == "add")
        return as_preferences(actor)
