"""Prototype-only operator health page."""

from __future__ import annotations

from typing import Any

from flask import Blueprint, abort, render_template, session

from .campus_time import CAMPUS_ZONE, as_utc
from .db import get_db


bp = Blueprint("health", __name__)


def _format_campus_time(value: Any) -> str | None:
    if not value:
        return None
    try:
        local = as_utc(str(value)).astimezone(CAMPUS_ZONE)
    except (TypeError, ValueError):
        return None
    return (
        f"{local.strftime('%Y-%m-%d')} · "
        f"{local.hour % 12 or 12}:{local.minute:02d} {local.strftime('%p %Z')}"
    )


@bp.get("/operator/health")
def operator_health():
    """Show read-cycle health to a local demo operator only.

    The session role is a prototype convenience, not production operator
    authentication. Production must replace it with an approved role check.
    """
    if session.get("demo_role") != "operator":
        abort(403)

    summary: dict[str, Any] = {
        "last_success_at": None,
        "failed_last_hour": 0,
        "total_cycles_last_hour": 0,
        "last_live_success_at": None,
        "live_failures_last_hour": 0,
        "confirmation_failures_last_hour": 0,
        "latest_snapshot_at": None,
        "active_rooms_count": 0,
        "free_slots_count": 0,
        "last_error_code": None,
        "last_live_error_code": None,
    }
    summary.update(get_db().health_summary())
    summary["last_success_display"] = _format_campus_time(summary.get("last_success_at"))
    summary["last_live_success_display"] = _format_campus_time(summary.get("last_live_success_at"))
    summary["latest_snapshot_display"] = _format_campus_time(summary.get("latest_snapshot_at"))

    return render_template("health.html", **summary)
