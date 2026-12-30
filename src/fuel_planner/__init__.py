import os
import secrets
from datetime import datetime
from pathlib import Path

from flask import Flask, abort, render_template, request, session
from werkzeug.exceptions import HTTPException, SecurityError

from . import db, units
from .workouts import fmt_minutes


def create_app(data_dir=None):
    data = Path(data_dir or os.environ.get("FUEL_PLANNER_DATA") or Path(__file__).resolve().parents[2] / "data")
    data.mkdir(parents=True, exist_ok=True)
    key = data / "secret_key"
    if not key.exists():
        key.write_text(secrets.token_hex(32))
        key.chmod(0o600)
    app = Flask(__name__)
    app.config.update(SECRET_KEY=key.read_text(), DATABASE=str(data / "fuel.db"),
                      MAX_CONTENT_LENGTH=25 * 1024 * 1024, SESSION_COOKIE_SAMESITE="Lax",
                      # Only answer to local names, so other websites can't reach the app through DNS tricks.
                      TRUSTED_HOSTS=["localhost", "127.0.0.1"])
    db.init(app.config["DATABASE"])
    app.teardown_appcontext(db.close)

    @app.before_request
    def check_csrf():
        if request.method == "POST":
            sent = request.form.get("csrf", "")
            if not secrets.compare_digest(sent.encode(), session.get("csrf", "\0").encode()):
                abort(400, "This form expired. Go back, reload the page and try again.")

    @app.context_processor
    def helpers():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        profile = db.profile()
        u = profile["units"]

        def show(value, kind, digits=0):
            if value is None:
                return ""
            text = f"{units.show(value, kind, u):.{digits}f}"
            return text.rstrip("0").rstrip(".") if "." in text else text

        return {"csrf": session["csrf"], "profile": profile, "u": units.LABELS[u], "show": show,
                "pace": lambda mps: units.pace_text(mps, u)}

    app.add_template_filter(fmt_minutes, "minutes")
    app.add_template_filter(lambda s: f"{int(s) // 3600}:{int(s) % 3600 // 60:02d}", "clock")
    app.add_template_filter(lambda n: f"{n:g}", "num")

    @app.template_filter("when")
    def when(iso):
        d = datetime.fromisoformat(iso)
        return f"{d:%a %b} {d.day}, {d.hour % 12 or 12}:{d:%M %p}"

    @app.template_filter("month")
    def month(iso):
        return f"{datetime.fromisoformat(iso):%b}"

    @app.errorhandler(HTTPException)
    def error_page(exc):
        if isinstance(exc, SecurityError) or exc.code is None or exc.code < 400:
            return exc  # an untrusted address gets no page at all
        title = {404: "Page not found", 413: "That file is too big"}.get(exc.code, "That didn't work")
        text = {404: "It may have been deleted, or the address has a typo.",
                413: "Files can be up to 25 MB."}.get(exc.code, exc.description)
        return render_template("error.html", title=title, text=text), exc.code

    from .views import bp
    app.register_blueprint(bp)
    return app


def main():
    port = int(os.environ.get("PORT", 5050))
    print(f"Fuel Planner: http://localhost:{port}")
    create_app().run(host="127.0.0.1", port=port)
