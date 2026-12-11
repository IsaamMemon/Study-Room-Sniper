"""Student-facing prototype routes.

The demo sign-in is for local development only. It is not UTD NetID SSO and
must not be enabled as an authentication method in a deployed service.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import wraps
import re
import secrets
from typing import Any, Callable, Iterable, Mapping, Protocol
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from .campus_time import CAMPUS_ZONE, as_utc
from .db import ActiveWatchLimitReached

SQLITE_MAX_INT = (1 << 63) - 1
DEFAULT_MAX_CAPACITY = 10
_ROOM_BOOKING_URL = re.compile(r"https://libcal\.utdallas\.edu/space/[0-9]+")
_TRAILING_CAPACITY_RE = re.compile(r"\s*\(Capacity\s+[0-9]+\)\s*$", re.IGNORECASE)
_SMART_ROOM_IDS = frozenset({"25196", "25198", "25206", "25209", "26722", "26723", "25211"})
_MINDFULNESS_ROOM_IDS = frozenset({"140582"})
_VALID_CATEGORIES: dict[str, str] = {
    "all": "All room types",
    "group": "Group Study",
    "smart": "Smart Room",
    "mindfulness": "Mindfulness",
}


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
    if (
        not supplied
        or not supplied.isascii()
        or not isinstance(expected, str)
        or not expected.isascii()
        or not secrets.compare_digest(supplied, expected)
    ):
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


def _clean_room_display_name(raw_name: Any) -> str:
    """Strip redundant trailing '(Capacity N)' suffixes already shown as seat badges."""
    name = str(raw_name or "").strip() or "Study room"
    cleaned = _TRAILING_CAPACITY_RE.sub("", name).strip()
    return cleaned or name


def _classify_room_category(name: str, source_room_id: Any = None) -> tuple[str, str]:
    """Return (category_key, category_label) for a McDermott study space."""
    srid = str(source_room_id or "").strip()
    lowered = name.lower()
    if srid in _MINDFULNESS_ROOM_IDS or "mindfulness" in lowered:
        return "mindfulness", "Mindfulness"
    if srid in _SMART_ROOM_IDS or lowered.startswith("smart ") or " smart " in lowered:
        return "smart", "Smart Room"
    return "group", "Group Study"


def _format_duration_label(start_local: datetime | None, end_local: datetime | None) -> str:
    if start_local is None or end_local is None or end_local <= start_local:
        return ""
    minutes = int(round((end_local - start_local).total_seconds() / 60))
    if minutes <= 0:
        return ""
    if minutes == 60:
        return "1 hr"
    if minutes > 60 and minutes % 60 == 0:
        return f"{minutes // 60} hrs"
    if minutes > 60:
        return f"{minutes // 60} hr {minutes % 60} min"
    return f"{minutes} min"


def _format_watch_view(watch: Any) -> dict[str, Any]:
    """Format a watch record with consistent Central Time 12-hour and 24-hour labels."""
    target_raw = str(_value(watch, "target_date", "") or "")
    start_raw = str(_value(watch, "start_time", "") or "")
    end_raw = str(_value(watch, "end_time", "") or "")
    status_raw = str(_value(watch, "status", "Active") or "Active").strip()
    status_key = status_raw.lower() or "active"
    status_label = status_key.capitalize()
    if status_key == "active":
        status_class = "status-active"
    elif status_key == "cancelled":
        status_class = "status-cancelled"
    elif status_key == "expired":
        status_class = "status-expired"
    else:
        status_class = "badge-fixture"

    parsed_date = _parse_iso_date(target_raw)
    parsed_start = _parse_hhmm_time(start_raw)
    parsed_end = _parse_hhmm_time(end_raw)
    if parsed_date is not None and parsed_start is not None and parsed_end is not None:
        start_dt = datetime.combine(parsed_date, parsed_start, CAMPUS_ZONE)
        end_dt = datetime.combine(parsed_date, parsed_end, CAMPUS_ZONE)
        tz_label = start_dt.tzname() or "CT"
        weekday = parsed_date.strftime("%a")
        start_24 = parsed_start.strftime("%H:%M")
        end_24 = parsed_end.strftime("%H:%M")
        window_12h = f"{_format_local_time(start_dt)}–{_format_local_time(end_dt)} {tz_label}"
        heading = f"{parsed_date.isoformat()} ({weekday}) · {window_12h} ({start_24}–{end_24})"
        summary = (
            f"{parsed_date.isoformat()} ({weekday}), {window_12h} "
            f"({start_24} to {end_24})"
        )
        duration_label = _format_duration_label(start_dt, end_dt)
    else:
        heading = f"{target_raw} · {start_raw}–{end_raw}"
        summary = f"{target_raw}, {start_raw} to {end_raw}"
        duration_label = ""

    return {
        "heading": heading,
        "summary": summary,
        "duration_label": duration_label,
        "min_group_size": _value(watch, "min_group_size"),
        "status_key": status_key,
        "status_label": status_label,
        "status_class": status_class,
    }


def _format_campus_timestamp(value: Any) -> str | None:
    if not value:
        return None
    try:
        local = as_utc(str(value)).astimezone(CAMPUS_ZONE)
    except (TypeError, ValueError):
        return str(value)
    return f"{local.strftime('%Y-%m-%d')} · {_format_local_time(local)} {local.tzname() or 'CT'}"


def _availability_is_stale(snapshot: Mapping[str, Any], now: datetime) -> bool:
    if not snapshot.get("is_live"):
        return False
    try:
        return now - as_utc(snapshot["checked_at"]) >= timedelta(minutes=2)
    except (KeyError, TypeError, ValueError):
        return True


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

    weekday_label = ""
    parsed_local_date = _parse_iso_date(local_date) if isinstance(local_date, str) else None
    if parsed_local_date is not None:
        weekday_label = parsed_local_date.strftime("%a")
    watch_start = _parse_hhmm_time(start_time_24)
    watch_end = _parse_hhmm_time(end_time_24)
    watchable_window = (
        parsed_local_date is not None
        and watch_start is not None
        and watch_end is not None
        and watch_start < watch_end
    )
    if start_local is not None and end_local is not None:
        watchable_window = (
            watchable_window
            and start_local.date() == end_local.date()
            and start_local.time() == watch_start
            and end_local.time() == watch_end
        )

    source_room_id = _value(item, "source_room_id") or _value(item, "room_source_id")
    raw_room_name = _value(item, "room_name") or _value(item, "name") or "Study room"
    clean_name = _clean_room_display_name(raw_room_name)
    category_key, category_label = _classify_room_category(clean_name, source_room_id)
    booking_url = _safe_booking_url(
        _value(item, "booking_url") or _value(item, "room_booking_url"),
        source_room_id,
    )
    emitted_at = _value(item, "emitted_at") or _value(item, "created_at")

    return {
        "room_name": clean_name,
        "raw_room_name": str(raw_room_name),
        "is_live": bool(_value(item, "is_live", False)),
        "category_key": category_key,
        "category_label": category_label,
        "capacity": _value(item, "capacity") or _value(item, "room_capacity"),
        "source_room_id": source_room_id,
        "booking_url": booking_url,
        "slot_start": slot_start,
        "slot_end": slot_end,
        "local_date": local_date or "",
        "local_end_date": end_local.date().isoformat() if end_local is not None else "",
        "weekday_label": weekday_label,
        "local_start": local_start or str(slot_start or ""),
        "local_end": local_end or str(slot_end or ""),
        "duration_label": _format_duration_label(start_local, end_local),
        "start_time_24": start_time_24 or "",
        "end_time_24": end_time_24 or "",
        "watchable_window": watchable_window,
        "building_zone": building_zone,
        "tz_label": tz_label,
        "emitted_at": emitted_at,
        "emitted_at_display": _format_campus_timestamp(emitted_at),
        "_start_local": start_local,
        "_end_local": end_local,
    }


def _normalize_rooms(raw_rooms: Iterable[Any]) -> list[dict[str, Any]]:
    rooms: list[dict[str, Any]] = []
    for room in raw_rooms:
        source_room_id = _value(room, "source_room_id")
        raw_name = _value(room, "name") or "Study room"
        clean_name = _clean_room_display_name(raw_name)
        category_key, category_label = _classify_room_category(clean_name, source_room_id)
        rooms.append({
            "id": _value(room, "id"),
            "source_room_id": source_room_id,
            "name": clean_name,
            "raw_name": str(raw_name),
            "category_key": category_key,
            "category_label": category_label,
            "capacity": _value(room, "capacity"),
            "active": _value(room, "active", 1),
            "booking_url": _safe_booking_url(_value(room, "booking_url"), source_room_id),
        })
    return rooms


def _repo_list_rooms(repo: Any) -> list[dict[str, Any]]:
    fn = getattr(repo, "list_rooms", None)
    return _normalize_rooms(fn() or ()) if callable(fn) else []


def _normalize_availability_snapshot(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"checked_at": None, "checked_at_display": None, "is_live": False, "slots": []}
    checked_at = result.get("checked_at")
    rooms = result.get("rooms")
    return {
        "revision": result.get("revision"),
        "content_version": result.get("content_version"),
        "checked_at": checked_at,
        "checked_at_display": _format_campus_timestamp(checked_at),
        "is_live": bool(result.get("is_live", False)),
        "slots": [_normalize_slot(slot) for slot in (result.get("slots") or ())],
        "rooms": _normalize_rooms(rooms) if rooms is not None else None,
    }


def _repo_list_latest_available_slots(
    repo: Any, *, target_date: str | None = None, min_capacity: int = 1
) -> dict[str, Any]:
    read_slots = getattr(repo, "list_latest_available_slots", None)
    result = read_slots(target_date=target_date, min_capacity=min_capacity) if callable(read_slots) else None
    return _normalize_availability_snapshot(result)


def _snapshot_revision(snapshot: Mapping[str, Any]) -> str:
    revision = snapshot.get("revision")
    return str(revision) if revision is not None else str(snapshot.get("checked_at") or "")


def _snapshot_content_version(snapshot: Mapping[str, Any]) -> str:
    return str(snapshot.get("content_version") or _snapshot_revision(snapshot))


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
        max_capacity = max(capacities, default=DEFAULT_MAX_CAPACITY)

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
        session_id = session.get("student_id")
        find_student_id = getattr(_get_repository(), "find_student_id", None)
        if (
            session_id
            and find_student_id is not None
            and find_student_id(session.get("student_netid", "")) != int(session_id)
        ):
            # The cookie outlived its database (for example after switching
            # demo databases), so its id may now belong to someone else.
            session.clear()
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
            "format_watch": _format_watch_view,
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

    @bp.get("/availability/revision")
    def availability_revision() -> Any:
        if not session.get("student_id"):
            abort(401)
        repo = _get_repository()
        read_revision = getattr(repo, "latest_availability_revision", None)
        snapshot = read_revision() if callable(read_revision) else _repo_list_latest_available_slots(repo)
        checked_at = snapshot.get("checked_at")
        now = datetime.now(CAMPUS_ZONE)
        response = jsonify(
            revision=_snapshot_revision(snapshot),
            content_version=_snapshot_content_version(snapshot),
            checked_at=str(checked_at) if checked_at else None,
            checked_at_display=_format_campus_timestamp(checked_at),
            is_live=bool(snapshot.get("is_live")),
            campus_date=now.date().isoformat(),
            now=now.timestamp(),
            **({"stale": True} if _availability_is_stale(snapshot, now) else {}),
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @bp.get("/availability")
    @_student_required
    def availability() -> Any:
        repo = _get_repository()
        now = datetime.now(CAMPUS_ZONE)
        today = now.date()
        read_page = getattr(repo, "list_availability_page", None)
        snapshot = (
            _normalize_availability_snapshot(read_page())
            if callable(read_page) else _repo_list_latest_available_slots(repo)
        )
        rooms = snapshot.get("rooms")
        if rooms is None:
            rooms = _repo_list_rooms(repo)
        max_capacity = max(
            (int(room["capacity"]) for room in rooms if room.get("capacity") is not None),
            default=DEFAULT_MAX_CAPACITY,
        )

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
                if parsed_size > max_capacity:
                    flash(f"The largest listed room seats {max_capacity}. Choose a smaller group size.", "error")
            else:
                flash("Minimum group size must be a positive whole number.", "error")

        raw_category = request.args.get("category")
        filter_category = "all"
        if raw_category is not None and raw_category.strip():
            candidate_cat = raw_category.strip().lower()
            if candidate_cat in _VALID_CATEGORIES:
                filter_category = candidate_cat
            else:
                flash("Ignored invalid room category filter.", "error")

        open_dates = sorted({
            slot["local_date"]
            for slot in snapshot["slots"]
            if slot.get("local_date")
        })
        # A slot can start without a new read, including a slot contributing only to date coverage.
        next_slot_start = min(
            (slot["_start_local"].timestamp() for slot in snapshot["slots"] if slot["_start_local"] is not None),
            default=None,
        )
        filtered_slots = [
            slot
            for slot in snapshot["slots"]
            if (not filter_date or slot["local_date"] == filter_date)
            and int(slot["capacity"] or 0) >= filter_group_size
            and (filter_category == "all" or slot["category_key"] == filter_category)
        ]
        open_rooms_count = len({
            str(slot.get("source_room_id") or slot.get("room_name"))
            for slot in filtered_slots
        })
        watch_group_size = filter_group_size if filter_group_size <= max_capacity else None
        chip_group_size = (
            watch_group_size if (watch_group_size is not None and watch_group_size > 1) else None
        )
        chip_category = filter_category if filter_category != "all" else None

        quick_dates: list[dict[str, Any]] = [
            {
                "value": "",
                "label": "All dates",
                "active": filter_date == "",
            }
        ]
        for offset in range(8):
            day = today + timedelta(days=offset)
            iso = day.isoformat()
            if offset == 0:
                label = f"Today ({day.strftime('%b')} {day.day})"
            elif offset == 1:
                label = f"Tomorrow ({day.strftime('%b')} {day.day})"
            else:
                label = f"{day.strftime('%a, %b')} {day.day}"
            quick_dates.append({
                "value": iso,
                "label": label,
                "active": filter_date == iso,
            })

        return render_template(
            "availability.html",
            rooms=rooms,
            slots=filtered_slots,
            open_rooms_count=open_rooms_count,
            open_dates=open_dates,
            checked_at=snapshot["checked_at"],
            checked_at_display=snapshot["checked_at_display"],
            is_live=snapshot["is_live"],
            stale=_availability_is_stale(snapshot, now),
            snapshot_revision=_snapshot_revision(snapshot),
            snapshot_content_version=_snapshot_content_version(snapshot),
            next_slot_start=next_slot_start,
            filter_date=filter_date,
            filter_group_size=filter_group_size,
            filter_category=filter_category,
            category_options=_VALID_CATEGORIES,
            quick_dates=quick_dates,
            chip_group_size=chip_group_size,
            chip_category=chip_category,
            watch_group_size=watch_group_size,
            max_capacity=max_capacity,
            min_date=today.isoformat(),
            max_date=(today + timedelta(days=7)).isoformat(),
        )

    @bp.route("/watches/new", methods=["GET", "POST"])
    @_student_required
    def new_watch() -> Any:
        repo = _get_repository()
        now = datetime.now(CAMPUS_ZONE)
        today = now.date()
        rooms = _repo_list_rooms(repo)
        max_capacity = max(
            (int(room["capacity"]) for room in rooms if room.get("capacity") is not None),
            default=DEFAULT_MAX_CAPACITY,
        )
        if request.method == "POST":
            _verify_csrf()
            action = request.form.get("action", "save")
            if action not in {"save", "preview"}:
                abort(400)
            values = {
                "target_date": request.form.get("target_date", "").strip(),
                "start_time": request.form.get("start_time", "").strip(),
                "end_time": request.form.get("end_time", "").strip(),
                "min_group_size": request.form.get("min_group_size", "1").strip(),
            }
            errors: dict[str, str] = {}
            target = _parse_iso_date(values["target_date"])
            if target is None:
                errors["target_date"] = "Enter a valid date."
            elif target < today or target > today + timedelta(days=7):
                errors["target_date"] = "Choose a date from today through the next seven days."

            start = _parse_hhmm_time(values["start_time"])
            end = _parse_hhmm_time(values["end_time"])
            if start is None:
                errors["start_time"] = "Enter a valid start time (HH:MM)."
            if end is None:
                errors["end_time"] = "Enter a valid end time (HH:MM)."
            elif start is not None and start >= end:
                errors["end_time"] = "End time must be later than start time on the same date."
            elif target == today and datetime.combine(target, end, CAMPUS_ZONE) <= now:
                errors["end_time"] = "End time must be in the future for today."

            group_size = _parse_group_size(values["min_group_size"])
            if group_size is None or group_size > max_capacity:
                errors["min_group_size"] = f"Group size must be a positive whole number up to {max_capacity}."

            if errors or action == "preview":
                return (
                    render_template(
                        "watch_form.html",
                        field_errors=errors,
                        **_watch_form_context(
                            repo,
                            values,
                            today,
                            rooms=rooms,
                            max_capacity=max_capacity,
                        ),
                    ),
                    400 if errors else 200,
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
            if parsed_size is not None and parsed_size <= max_capacity:
                values["min_group_size"] = str(parsed_size)
            elif parsed_size is not None:
                flash(f"The largest listed room seats {max_capacity}. Choose a smaller group size.", "error")
            else:
                flash("Ignored invalid group size prefill.", "info")

        return render_template(
            "watch_form.html",
            **_watch_form_context(repo, values, today, rooms=rooms, max_capacity=max_capacity),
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
