"""Study Room Sniper watch application and availability worker."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from flask import Flask


def create_app(test_config: dict | None = None) -> Flask:
    import click
    from flask import Flask

    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SRS_SECRET_KEY", "local-prototype-only-change-me"),
        DATABASE=(
            os.environ.get("SRS_DATABASE")
            or os.environ.get("STUDY_ROOM_SNIPER_DB")
            or str(Path(app.instance_path) / "study-room-sniper.sqlite")
        ),
        DEBUG=os.environ.get("SRS_DEBUG", "0") == "1",
    )
    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    from .db import init_app as init_db_app

    init_db_app(app)

    from .web import bp as web_bp

    app.register_blueprint(web_bp)

    from .health import bp as health_bp

    app.register_blueprint(health_bp)

    from .cycles import run_fixture_cycle
    from .availability_command import availability_worker

    app.cli.add_command(availability_worker)

    @app.cli.command("fixture-cycle")
    @click.option(
        "--snapshot",
        type=click.File("r", encoding="utf-8-sig"),
        help="Read a saved S-01 prototype JSON export. Use - for standard input.",
    )
    def fixture_cycle_command(snapshot: TextIO | None) -> None:
        """Run one local availability cycle with simulated email."""
        try:
            result = run_fixture_cycle(app.extensions["db"], snapshot=snapshot)
        except (ValueError, OverflowError) as exc:
            raise click.ClickException(f"Invalid availability snapshot: {exc}") from exc
        print(json.dumps(result, indent=2))

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "local-prototype"}

    return app
