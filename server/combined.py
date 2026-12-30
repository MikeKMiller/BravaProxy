"""
API and admin in one app, for a home network. The admin is at /admin.

    gunicorn --threads 8 server.combined:app

On a public server run server.api and server.admin separately (see compose.yaml).
"""

from werkzeug.middleware.dispatcher import DispatcherMiddleware

from . import admin, api


def __getattr__(name):
    if name == "app":
        admin_app = admin.create_app()  # first, as it creates edits.db
        globals()["app"] = DispatcherMiddleware(api.create_app(), {"/admin": admin_app})
        return globals()["app"]
    raise AttributeError(name)
