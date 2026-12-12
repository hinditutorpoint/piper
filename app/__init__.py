"""Application factory for the secure Piper Studio web app."""

from pathlib import Path

from flask import Flask, current_app, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from .config import load_config


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_mapping(load_config())
    if test_config:
        app.config.update(test_config)

    Path(app.config["DATA_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["STORAGE_DIR"]).mkdir(parents=True, exist_ok=True)

    from . import db as db_module

    app.teardown_appcontext(db_module.close_db)
    with app.app_context():
        db_module.init_db()

    # Blueprints
    from .api import bp as api_bp
    from .auth import bootstrap_admin, load_logged_in_user, registration_allowed, ai_enabled

    app.register_blueprint(api_bp)

    if app.config.get("WEB_UI", True):
        from .auth import bp as auth_bp
        from .realtime import sock
        from .tokens import bp as tokens_bp
        from .web import bp as web_bp
        from .webhooks import bp as webhooks_bp

        app.register_blueprint(auth_bp)
        app.register_blueprint(tokens_bp)
        app.register_blueprint(web_bp)
        app.register_blueprint(webhooks_bp)
        sock.init_app(app)

    app.before_request(load_logged_in_user)

    @app.get("/health")
    def health():
        """Liveness probe for deployment platforms."""
        return jsonify(status="ok")

    # CSRF + security headers
    from .security import register_security

    register_security(app)

    app.jinja_env.globals["registration_allowed"] = registration_allowed
    app.jinja_env.globals["current_app"] = current_app
    app.jinja_env.globals["ai_enabled"] = ai_enabled

    _register_error_handlers(app)
    _register_cli(app)
    bootstrap_admin(app)
    return app


def _register_error_handlers(app: Flask) -> None:
    @app.errorhandler(HTTPException)
    def handle_http_error(error: HTTPException):
        if request.path.startswith("/api/v1/") or not app.config.get("WEB_UI", True):
            response = jsonify(error=error.description or error.name)
            response.status_code = error.code
            if error.code == 429:
                response.headers["Retry-After"] = "60"
            return response
        return (
            render_template(
                "error.html", code=error.code, message=error.description or error.name
            ),
            error.code,
        )

    @app.errorhandler(Exception)
    def handle_unexpected_error(error: Exception):
        if isinstance(error, HTTPException):
            return handle_http_error(error)
        if app.config.get("TESTING"):
            raise error
        app.logger.exception("Unhandled exception")
        if request.path.startswith("/api/v1/") or not app.config.get("WEB_UI", True):
            return jsonify(error="Internal server error"), 500
        return render_template("error.html", code=500, message="Internal server error"), 500


def _register_cli(app: Flask) -> None:
    import click

    from .cleanup import cleanup_expired_files
    from .db import get_db
    from .jobs import utcnow
    from .security import hash_password, validate_password

    @app.cli.command("init-db")
    def init_db_command():
        """Create any missing tables and indexes."""
        from .db import init_db

        init_db()
        click.echo("Database initialized.")

    @app.cli.command("create-admin")
    @click.option("--email", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin_command(email: str, password: str):
        """Create an administrator account."""
        email = email.strip().lower()
        problem = validate_password(password)
        if problem:
            raise click.ClickException(problem)
        db = get_db()
        if db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            raise click.ClickException("A user with that email already exists.")
        db.execute(
            """
            INSERT INTO users (email, password_hash, role, is_dev_allowed, created_at)
            VALUES (?, ?, 'admin', 1, ?)
            """,
            (email, hash_password(password), utcnow()),
        )
        db.commit()
        click.echo(f"Admin {email} created.")

    @app.cli.command("cleanup")
    def cleanup_command():
        """Delete stored inputs/outputs older than FILE_TTL_HOURS."""
        removed = cleanup_expired_files()
        click.echo(f"Removed {removed} expired file(s).")
