"""Web session authentication: registration, login, logout, guards."""

import re
import sqlite3
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .db import get_db
from .jobs import utcnow
from .security import (
    hash_password,
    rate_limit,
    validate_password,
    verify_password_or_dummy,
)

bp = Blueprint("auth", __name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_EMAIL_LENGTH = 254


# ---------------------------------------------------------------------------
# Helpers / guards
# ---------------------------------------------------------------------------


def current_user():
    if "user" not in g:
        g.user = None
        user_id = session.get("user_id")
        if user_id is not None:
            g.user = get_db().execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
    return g.user


def load_logged_in_user() -> None:
    current_user()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("auth.login", next=request.path))
        if user["role"] != "admin":
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def dev_required(view):
    """API/token access is limited to admins and users with dev access."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("auth.login", next=request.path))
        if user["role"] != "admin" and not user["is_dev_allowed"]:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def registration_allowed() -> bool:
    row = get_db().execute(
        "SELECT value FROM settings WHERE key = 'allow_registration'"
    ).fetchone()
    if row is not None:
        return row["value"] == "1"
    return bool(current_app.config["ALLOW_REGISTRATION"])


def ai_enabled() -> bool:
    """Server-wide AI toggle from the settings table, falling back to env."""
    row = get_db().execute(
        "SELECT value FROM settings WHERE key = 'ai_enabled'"
    ).fetchone()
    if row is not None:
        return row["value"] == "1"
    return bool(current_app.config.get("AI_ENABLED"))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@bp.route("/register", methods=["GET", "POST"])
def register():
    if not registration_allowed():
        abort(403)
    if current_user() is not None:
        return redirect(url_for("web.index"))

    if request.method == "POST":
        rate_limit("register")
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        error = None

        if not email or len(email) > MAX_EMAIL_LENGTH or not EMAIL_RE.match(email):
            error = "Enter a valid email address."
        elif (message := validate_password(password)) is not None:
            error = message

        if error is None:
            db = get_db()
            try:
                db.execute(
                    """
                    INSERT INTO users (email, password_hash, role, is_dev_allowed,
                                       created_at)
                    VALUES (?, ?, 'user', 0, ?)
                    """,
                    (email, hash_password(password), utcnow()),
                )
                db.commit()
            except sqlite3.IntegrityError:
                error = "An account with that email already exists."
            else:
                user = db.execute(
                    "SELECT * FROM users WHERE email = ?", (email,)
                ).fetchone()
                session.clear()
                session["user_id"] = user["id"]
                session.permanent = True
                return redirect(url_for("web.index"))

        flash(error, "error")

    return render_template("register.html")


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user() is not None:
        return redirect(url_for("web.index"))

    if request.method == "POST":
        rate_limit("login")
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""

        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?", (email,)
        ).fetchone()
        if not verify_password_or_dummy(
            user["password_hash"] if user else None, password
        ):
            flash("Invalid credentials", "error")
            return render_template("login.html"), 401

        # Regenerate the session on login (defends against session fixation).
        session.clear()
        session["user_id"] = user["id"]
        session.permanent = True

        next_url = request.args.get("next") or request.form.get("next") or ""
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = url_for("web.index")
        return redirect(next_url)

    return render_template("login.html")


@bp.post("/logout")
@login_required
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


# ---------------------------------------------------------------------------
# Admin bootstrap
# ---------------------------------------------------------------------------


def bootstrap_admin(app) -> None:
    email = app.config.get("ADMIN_EMAIL")
    password = app.config.get("ADMIN_PASSWORD")
    if not email or not password:
        return
    email = email.strip().lower()
    message = validate_password(password)
    if message:
        raise RuntimeError(f"ADMIN_PASSWORD is invalid: {message}")

    with app.app_context():
        db = get_db()
        if db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            return
        db.execute(
            """
            INSERT INTO users (email, password_hash, role, is_dev_allowed,
                               created_at)
            VALUES (?, ?, 'admin', 1, ?)
            """,
            (email, hash_password(password), utcnow()),
        )
        db.commit()
        app.logger.warning("Bootstrapped admin account for %s", email)
