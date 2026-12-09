"""Student-facing prototype routes.

The demo sign-in is for local development only. It is not UTD NetID SSO and
must not be enabled as an authentication method in a deployed service.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import wraps
import re
import secrets
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlsplit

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

from .campus_time import CAMPUS_ZONE, as_utc
from .db import ActiveWatchLimitReached

SQLITE_MAX_INT = (1 << 63) - 1
_ROOM_BOOKING_URL = re.compile(r"https://libcal\.utdallas\.edu/space/[0-9]+")


class WatchLimitReached(Exception):
    """Raised by the repository when a student already has five Active watches."""


class WatchRepository(Protocol):
    """Persistence contract used by the student routes."""

    def get_or_create_student(self, netid: str, email: str) -> Any: ...

    def list_watches(self, student_id: int) -> list[Any]: ...

    def create_watch(
        self,
        student_id: int,
        target_date: str,
        start_time: str,
        end_time: str,
        min_group_size: int,
    ) -> Any: ...

    def cancel_watch(self, student_id: int, watch_id: int) -> bool: ...


def _get_repository() -> WatchRepository:
    """Resolve the adapter installed by the app factory."""
    repository = current_app.extensions.get("watch_repository") or current_app.extensions.get("db")
    if repository is None:
        try:
            from .db import get_db

            repository = get_db()
        except (ImportError, RuntimeError):
            repository = None
    if repository is None:
        raise RuntimeError("The app factory must register a database or watch_repository extension")
    return repository


def _value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return getattr(row, key, default)


def _csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _verify_csrf() -> None:
    supplied = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not supplied or not expected or not secrets.compare_digest(supplied, expected):
        abort(400, description="Invalid form token. Reload the page and try again.")


def _safe_next_url(raw_next: str | None) -> str | None:
    if not isinstance(raw_next, str) or not raw_next:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_next):
        return None
    if not raw_next.startswith("/") or raw_next.startswith("//") or "\\" in raw_next:
        return None
    parsed = urlsplit(raw_next)
    if parsed.scheme or parsed.netloc:
        return None
    return raw_next


def _parse_iso_date(raw: str | None) -> date | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _parse_hhmm_time(raw: str | None) -> time | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not re.fullmatch(r"\d{2}:\d{2}(?::00)?", cleaned):
        return None
    try:
        parsed = time.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is not None or parsed.second != 0 or parsed.microsecond != 0:
        return None
    return time(parsed.hour, parsed.minute)


def _parse_group_size(raw: str | None) -> int | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not re.fullmatch(r"\+?[0-9]+", cleaned):
        return None
    digits = cleaned.lstrip("+").lstrip("0")
    if not digits or len(digits) > 19:
        return None
    value = int(digits)
    if 1 <= value <= SQLITE_MAX_INT:
        return value
    return None


def _safe_booking_url(raw_url: Any, source_room_id: Any = None) -> str | None:
    if isinstance(raw_url, str) and _ROOM_BOOKING_URL.fullmatch(raw_url.strip()):
        return raw_url.strip()
    if source_room_id is not None:
        srid = str(source_room_id).strip()
        if srid.isascii() and srid.isdigit():
            return f"https://libcal.utdallas.edu/space/{srid}"
    return None


def _format_local_time(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {dt.strftime('%p')}"


def _format_campus_timestamp(value: Any) -> str | None:
    if not value:
        return None
    try:
        local = as_utc(str(value)).astimezone(CAMPUS_ZONE)
    except (TypeError, ValueError):
        return str(value)
    return f"{local.strftime('%Y-%m-%d')} · {_format_local_time(local)} {local.tzname() or 'CT'}"


def _normalize_slot(item: Mapping[str, Any] | Any) -> dict[str, Any]:
    slot_start = _value(item, "slot_start")
    slot_end = _value(item, "slot_end")
    local_date = _value(item, "local_date")
    local_start = _value(item, "local_start")
    local_end = _value(item, "local_end")
    start_time_24 = _value(item, "start_time_24")
    end_time_24 = _value(item, "end_time_24")
    building_zone = _value(item, "building_zone")
    tz_label = _value(item, "tz_label")

    start_local: datetime | None = None
    end_local: datetime | None = None
    if slot_start is not None:
        try:
            start_local = as_utc(slot_start).astimezone(CAMPUS_ZONE)
        except (TypeError, ValueError):
            start_local = None
    if slot_end is not None:
        try:
            end_local = as_utc(slot_end).astimezone(CAMPUS_ZONE)
        except (TypeError, ValueError):
            end_local = None

    if not local_date and start_local is not None:
        local_date = start_local.date().isoformat()
    if not start_time_24 and start_local is not None:
        start_time_24 = start_local.strftime("%H:%M")
    if not end_time_24 and end_local is not None:
        end_time_24 = end_local.strftime("%H:%M")
    if not local_start and start_local is not None:
        local_start = _format_local_time(start_local)
    if not local_end and end_local is not None:
        local_end = _format_local_time(end_local)
    if not tz_label:
        tz_label = (start_local.tzname() if start_local is not None else None) or "CT"

    source_room_id = _value(item, "source_room_id") or _value(item, "room_source_id")
    booking_url = _safe_booking_url(
        _value(item, "booking_url") or _value(item, "room_booking_url"),
        source_room_id,
    )
    emitted_at = _value(item, "emitted_at") or _value(item, "created_at")

    return {
        "room_name": _value(item, "room_name") or _value(item, "name") or "Study room",
        "capacity": _value(item, "capacity") or _value(item, "room_capacity"),
        "source_room_id": source_room_id,
        "booking_url": booking_url,
        "slot_start": slot_start,
        "slot_end": slot_end,
        "local_date": local_date or "",
        "local_start": local_start or str(slot_start or ""),
        "local_end": local_end or str(slot_end or ""),
        "start_time_24": start_time_24 or "",
        "end_time_24": end_time_24 or "",
        "building_zone": building_zone,
        "tz_label": tz_label,
        "emitted_at": emitted_at,
        "emitted_at_display": _format_campus_timestamp(emitted_at),
        "_start_local": start_local,
        "_end_local": end_local,
    }


def _repo_list_rooms(repo: Any) -> list[dict[str, Any]]:
    fn = getattr(repo, "list_rooms", None)
    if not callable(fn):
        return []
    rooms: list[dict[str, Any]] = []
    for room in fn() or ():
        source_room_id = _value(room, "source_room_id")
        rooms.append({
            "id": _value(room, "id"),
            "source_room_id": source_room_id,
            "name": _value(room, "name") or "Study room",
            "capacity": _value(room, "capacity"),
            "active": _value(room, "active", 1),
            "booking_url": _safe_booking_url(_value(room, "booking_url"), source_room_id),
        })
    return rooms


def _repo_list_latest_available_slots(
    repo: Any, *, target_date: str | None = None, min_capacity: int = 1
) -> dict[str, Any]:
    fn = getattr(repo, "list_latest_available_slots", None)
    if not callable(fn):
        return {"checked_at": None, "checked_at_display": None, "is_live": False, "slots": []}
    result = fn(target_date=target_date, min_capacity=min_capacity)
    if not isinstance(result, dict):
        return {"checked_at": None, "checked_at_display": None, "is_live": False, "slots": []}
    checked_at = result.get("checked_at")
    return {
        "checked_at": checked_at,
        "checked_at_display": _format_campus_timestamp(checked_at),
        "is_live": bool(result.get("is_live", False)),
        "slots": [_normalize_slot(slot) for slot in (result.get("slots") or ())],
    }


def _repo_list_watch_alerts(repo: Any, student_id: int) -> dict[int, list[dict[str, Any]]]:
    fn = getattr(repo, "list_watch_alerts", None)
    if not callable(fn):
        return {}
    raw = fn(student_id)
    if not isinstance(raw, dict):
        return {}
    grouped: dict[int, list[dict[str, Any]]] = {}
    for key, items in raw.items():
        try:
            watch_id = int(key)
        except (TypeError, ValueError):
            continue
        normalized = [_normalize_slot(item) for item in (items or ())]
        if normalized:
            grouped[watch_id] = normalized
    return grouped


def _slot_fits_window(slot: dict[str, Any], target: date, start: time, end: time) -> bool:
    start_local = slot.get("_start_local")
    end_local = slot.get("_end_local")
    if start_local is not None and end_local is not None:
        return (
            start_local.date() == target
            and end_local.date() == target
            and start <= start_local.time() <= end
            and start <= end_local.time() <= end
        )
    if slot.get("local_date") != target.isoformat():
        return False
    slot_s = _parse_hhmm_time(slot.get("start_time_24"))
    slot_e = _parse_hhmm_time(slot.get("end_time_24"))
    if slot_s is None or slot_e is None:
        return False
    return start <= slot_s <= end and start <= slot_e <= end


def _watch_form_context(
    repo: Any,
    values: dict[str, str],
    today: date,
    *,
    rooms: list[dict[str, Any]] | None = None,
    max_capacity: int | None = None,
) -> dict[str, Any]:
    if rooms is None:
        rooms = _repo_list_rooms(repo)
    capacities = sorted({int(r["capacity"]) for r in rooms if r.get("capacity") is not None})
    if max_capacity is None:
        max_capacity = max(capacities, default=10)

    active_watches_count = 0
    student_id = getattr(g, "student_id", None)
    list_watches_fn = getattr(repo, "list_watches", None)
    if student_id is not None and callable(list_watches_fn):
        active_watches_count = sum(
            1
            for watch in (list_watches_fn(student_id) or ())
            if str(_value(watch, "status", "")).lower() == "active"
        )

    preview_date_obj = _parse_iso_date(values.get("target_date"))
    preview_date = preview_date_obj.isoformat() if preview_date_obj is not None else None
    preview_size = _parse_group_size(values.get("min_group_size")) or 1
    snapshot = _repo_list_latest_available_slots(
        repo,
        target_date=preview_date,
        min_capacity=preview_size,
    )
    preview_slots = snapshot["slots"]

    preview_start = _parse_hhmm_time(values.get("start_time"))
    preview_end = _parse_hhmm_time(values.get("end_time"))
    has_window_filter = (
        preview_date_obj is not None
        and preview_start is not None
        and preview_end is not None
        and preview_start < preview_end
    )
    if has_window_filter:
        preview_slots = [
            slot
            for slot in preview_slots
            if _slot_fits_window(slot, preview_date_obj, preview_start, preview_end)
        ]

    return {
        "values": values,
        "min_date": today.isoformat(),
        "max_date": (today + timedelta(days=7)).isoformat(),
        "active_rooms_count": len(rooms),
        "capacity_tiers": capacities,
        "max_capacity": max_capacity,
        "active_watches_count": active_watches_count,
        "preview_checked_at": snapshot["checked_at"],
        "preview_checked_at_display": snapshot["checked_at_display"],
        "preview_is_live": snapshot["is_live"],
        "preview_has_window": has_window_filter,
        "preview_slots": preview_slots[:8],
        "preview_total_count": len(preview_slots),
    }


def _student_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if not session.get("student_id"):
            flash("Sign in with the local demo identity to continue.", "info")
            next_target = request.path
            if request.query_string:
                qs = request.query_string.decode("ascii", errors="ignore")
                if qs:
                    next_target = f"{request.path}?{qs}"
            return redirect(url_for("web.demo_sign_in", next=next_target))
        g.student_id = int(session["student_id"])
        g.student_netid = session.get("student_netid", "")
        g.student_email = session.get("student_email", "")
        return view(*args, **kwargs)

    return wrapped


def create_web_blueprint(repository: WatchRepository | None = None) -> Blueprint:
    """Create the student web blueprint; an optional repository aids integration."""
    bp = Blueprint(
        "web",
        __name__,
        template_folder="templates",
        static_folder="static",
    )

    if repository is not None:
        @bp.record_once
        def _register_repository(state: Any) -> None:
            state.app.extensions["watch_repository"] = repository

    @bp.app_context_processor
    def _template_context() -> dict[str, Any]:
        return {
            "csrf_token": _csrf_token,
            "current_netid": session.get("student_netid"),
            "demo_role": session.get("demo_role"),
            "_value": _value,
        }

    @bp.get("/")
    def index() -> Any:
        if session.get("student_id"):
            return redirect(url_for("web.my_watches"))
        return redirect(url_for("web.demo_sign_in"))

    @bp.route("/demo/sign-in", methods=["GET", "POST"])
    def demo_sign_in() -> Any:
        next_url = _safe_next_url(request.form.get("next") or request.args.get("next")) or ""
        if request.method == "POST":
            _verify_csrf()
            netid = request.form.get("netid", "").strip().lower()
            email = request.form.get("email", "").strip().lower()
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", netid):
                flash("Enter a simple demo NetID using letters, numbers, dots, underscores, or hyphens.", "error")
                return render_template("sign_in.html", netid=netid, email=email, next_url=next_url), 400
            if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                flash("Enter a valid email address for the local demo profile.", "error")
                return render_template("sign_in.html", netid=netid, email=email, next_url=next_url), 400

            student = _get_repository().get_or_create_student(netid, email)
            session.clear()
            session["student_id"] = int(_value(student, "id"))
            session["student_netid"] = netid
            session["student_email"] = email
            _csrf_token()
            flash("Local demo sign-in succeeded. This is not UTD NetID authentication.", "success")
            return redirect(next_url or url_for("web.my_watches"))

        return render_template("sign_in.html", netid="", email="", next_url=next_url)

    @bp.post("/demo/operator")
    def demo_operator_sign_in() -> Any:
        _verify_csrf()
        session.clear()
        session["demo_role"] = "operator"
        _csrf_token()
        flash("Local operator demo enabled. This does not authenticate a real operator.", "info")
        return redirect("/operator/health")

    @bp.post("/demo/sign-out")
    def demo_sign_out() -> Any:
        _verify_csrf()
        session.clear()
        flash("You signed out of the local demo.", "info")
        return redirect(url_for("web.demo_sign_in"))

    @bp.get("/watches")
    @_student_required
    def my_watches() -> Any:
        repo = _get_repository()
        watches = repo.list_watches(g.student_id)
        alerts_by_watch = _repo_list_watch_alerts(repo, g.student_id)
        return render_template("watches.html", watches=watches, alerts_by_watch=alerts_by_watch)

    @bp.get("/availability")
    @_student_required
    def availability() -> Any:
        repo = _get_repository()
        today = datetime.now(CAMPUS_ZONE).date()

        raw_date = request.args.get("target_date")
        filter_date = ""
        if raw_date is not None and raw_date.strip():
            parsed_date = _parse_iso_date(raw_date)
            if parsed_date is not None:
                filter_date = parsed_date.isoformat()
            else:
                flash("Ignored invalid date filter; use YYYY-MM-DD.", "error")

        raw_size = request.args.get("min_group_size")
        filter_group_size = 1
        if raw_size is not None and raw_size.strip():
            parsed_size = _parse_group_size(raw_size)
            if parsed_size is not None:
                filter_group_size = parsed_size
            else:
                flash("Minimum group size must be a positive whole number.", "error")

        rooms = _repo_list_rooms(repo)
        snapshot = _repo_list_latest_available_slots(
            repo,
            target_date=filter_date or None,
            min_capacity=filter_group_size,
        )
        return render_template(
            "availability.html",
            rooms=rooms,
            slots=snapshot["slots"],
            checked_at=snapshot["checked_at"],
            checked_at_display=snapshot["checked_at_display"],
            is_live=snapshot["is_live"],
            filter_date=filter_date,
            filter_group_size=filter_group_size,
            min_date=today.isoformat(),
            max_date=(today + timedelta(days=7)).isoformat(),
        )

    @bp.route("/watches/new", methods=["GET", "POST"])
    @_student_required
    def new_watch() -> Any:
        repo = _get_repository()
        now = datetime.now(CAMPUS_ZONE)
        today = now.date()
        if request.method == "POST":
            _verify_csrf()
            values = {
                "target_date": request.form.get("target_date", "").strip(),
                "start_time": request.form.get("start_time", "").strip(),
                "end_time": request.form.get("end_time", "").strip(),
                "min_group_size": request.form.get("min_group_size", "1").strip(),
            }
            errors: list[str] = []
            target = _parse_iso_date(values["target_date"])
            if target is None:
                errors.append("Enter a valid date.")
            elif target < today or target > today + timedelta(days=7):
                errors.append("Choose a date from today through the next seven days.")

            start = _parse_hhmm_time(values["start_time"])
            end = _parse_hhmm_time(values["end_time"])
            if start is None or end is None:
                errors.append("Enter valid start and end times (HH:MM).")
            elif (start.hour, start.minute) >= (end.hour, end.minute):
                errors.append("End time must be later than start time on the same date.")
            elif target == today and datetime.combine(target, end, CAMPUS_ZONE) <= now:
                errors.append("End time must be in the future for today.")

            rooms = _repo_list_rooms(repo)
            max_capacity = max(
                (int(r["capacity"]) for r in rooms if r.get("capacity") is not None),
                default=10,
            )
            group_size = _parse_group_size(values["min_group_size"])
            if group_size is None or group_size > max_capacity:
                errors.append(
                    f"Group size must be a positive whole number up to {max_capacity}."
                )

            if errors:
                for message in errors:
                    flash(message, "error")
                return (
                    render_template(
                        "watch_form.html",
                        **_watch_form_context(
                            repo,
                            values,
                            today,
                            rooms=rooms,
                            max_capacity=max_capacity,
                        ),
                    ),
                    400,
                )

            try:
                repo.create_watch(
                    g.student_id,
                    target.isoformat(),
                    start.strftime("%H:%M"),
                    end.strftime("%H:%M"),
                    group_size,
                )
            except (WatchLimitReached, ActiveWatchLimitReached):
                flash("You already have five Active watches. Cancel one before adding another.", "error")
                return (
                    render_template(
                        "watch_form.html",
                        **_watch_form_context(
                            repo,
                            values,
                            today,
                            rooms=rooms,
                            max_capacity=max_capacity,
                        ),
                    ),
                    409,
                )
            flash("Watch saved. Availability cycles will check it for matches.", "success")
            return redirect(url_for("web.my_watches"))

        values = {
            "target_date": "",
            "start_time": "",
            "end_time": "",
            "min_group_size": "1",
        }
        raw_date = request.args.get("target_date")
        if raw_date is not None and raw_date.strip():
            parsed_date = _parse_iso_date(raw_date)
            if parsed_date is not None and today <= parsed_date <= today + timedelta(days=7):
                values["target_date"] = parsed_date.isoformat()
            else:
                flash("Ignored invalid or out-of-range date prefill.", "info")
        else:
            values["target_date"] = today.isoformat()

        raw_start = request.args.get("start_time")
        if raw_start is not None and raw_start.strip():
            parsed_start = _parse_hhmm_time(raw_start)
            if parsed_start is not None:
                values["start_time"] = parsed_start.strftime("%H:%M")
            else:
                flash("Ignored invalid start time prefill.", "info")

        raw_end = request.args.get("end_time")
        if raw_end is not None and raw_end.strip():
            parsed_end = _parse_hhmm_time(raw_end)
            if parsed_end is not None:
                values["end_time"] = parsed_end.strftime("%H:%M")
            else:
                flash("Ignored invalid end time prefill.", "info")

        raw_size = request.args.get("min_group_size")
        if raw_size is not None and raw_size.strip():
            parsed_size = _parse_group_size(raw_size)
            if parsed_size is not None:
                values["min_group_size"] = str(parsed_size)
            else:
                flash("Ignored invalid group size prefill.", "info")

        return render_template(
            "watch_form.html",
            **_watch_form_context(repo, values, today),
        )

    @bp.route("/watches/<int:watch_id>/cancel", methods=["GET", "POST"])
    @_student_required
    def cancel_watch(watch_id: int) -> Any:
        if request.method == "POST":
            _verify_csrf()
            if not 1 <= watch_id <= SQLITE_MAX_INT:
                flash("That Active watch was not found in your list.", "info")
                return redirect(url_for("web.my_watches"))
            changed = _get_repository().cancel_watch(g.student_id, watch_id)
            if changed:
                flash("Watch cancelled. Future matching alerts for it are stopped.", "success")
            else:
                flash("That Active watch was not found in your list.", "info")
            return redirect(url_for("web.my_watches"))

        if not 1 <= watch_id <= SQLITE_MAX_INT:
            abort(404)
        watches = _get_repository().list_watches(g.student_id)
        watch = next((item for item in watches if int(_value(item, "id", -1)) == watch_id), None)
        if watch is None or str(_value(watch, "status", "")).lower() != "active":
            abort(404)
        return render_template("cancel_watch.html", watch=watch)

    return bp


# Default blueprint used by the package app factory. The repository is resolved
# from current_app.extensions when each request is handled.
bp = create_web_blueprint()
