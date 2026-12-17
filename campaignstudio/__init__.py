"""Campaign Studio — WhatsApp marketing for one or many companies."""
import logging
import os
import secrets
from datetime import timedelta
from pathlib import Path

from flask import Flask, abort, request, session

from . import db as dbm
from .util import to_local


def create_app(test_config=None):
    app = Flask(__name__)
    secret = os.environ.get("SECRET_KEY", "")
    if not secret:
        # Persist a generated key next to the database so sessions and stored
        # credentials survive restarts even if SECRET_KEY was never set.
        key_file = dbm.db_path().parent / ".secret_key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        if key_file.exists():
            secret = key_file.read_text().strip()
        else:
            secret = secrets.token_urlsafe(48)
            key_file.write_text(secret)
            os.chmod(key_file, 0o600)
    app.config.update(
        SECRET_KEY=secret,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=12 * 1024 * 1024,
        START_WORKER=os.environ.get("START_WORKER", "1") == "1",
    )
    if test_config:
        app.config.update(test_config)

    logging.basicConfig(level=logging.INFO, stream=__import__("sys").stderr, force=True)
    dbm.init_db()
    app.teardown_appcontext(dbm.close_db)

    @app.before_request
    def csrf_protect():
        if request.method == "POST" and request.endpoint not in ("main.webhook_receive",):
            token = request.form.get("csrf_token", "")
            if not token or not secrets.compare_digest(token, session.get("csrf", "")):
                abort(400, "This form expired. Go back, refresh the page and try again.")

    @app.context_processor
    def inject_csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return {"csrf_token": session["csrf"]}

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    app.jinja_env.filters["local"] = to_local

    from . import watchdog
    watchdog.install(app)

    from .views import bp
    app.register_blueprint(bp)

    if app.config["START_WORKER"]:
        from . import worker
        worker.start(app)
    return app
