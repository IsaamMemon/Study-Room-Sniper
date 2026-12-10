"""Build batched email alerts without contacting an email provider."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Mapping

from ..campus_time import CAMPUS_ZONE, as_utc


DEFAULT_BOOKING_URL = "https://libcal.utdallas.edu/allspaces"
_ROOM_BOOKING_URL = re.compile(r"https://libcal\.utdallas\.edu/space/[0-9]+")
_TRAILING_CAPACITY_RE = re.compile(r"\s*\(Capacity\s+[0-9]+\)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class EmailMessage:
    """Plain-text message payload for a single student and one read cycle."""

    recipient: str
    subject: str
    body: str


def _display_time(value: object) -> str:
    raw = str(value)
    try:
        parsed = as_utc(raw).astimezone(CAMPUS_ZONE)
    except (TypeError, ValueError):
        return raw
    return (
        f"{parsed.strftime('%a %b')} {parsed.day}, "
        f"{parsed.hour % 12 or 12}:{parsed.minute:02d} {parsed.strftime('%p %Z')}"
    )


def build_email(
    student_email: str,
    matches: Iterable[Mapping[str, object]],
    booking_url: str = DEFAULT_BOOKING_URL,
) -> EmailMessage:
    """Create one plain-text message containing all matches in a batch.

    Live callers supply freshly confirmed matches.
    """
    match_list = list(matches)
    if not match_list:
        raise ValueError("cannot build an alert email without any matches")

    lines = [
        "The library shows a study room matching your watch as free.",
        "",
    ]
    for index, match in enumerate(match_list, start=1):
        raw_name = str(match.get("room_name") or "Study room").strip() or "Study room"
        room_name = _TRAILING_CAPACITY_RE.sub("", raw_name).strip() or raw_name
        start = _display_time(match.get("slot_start", "time unavailable"))
        end = _display_time(match.get("slot_end", "time unavailable"))
        lines.extend([
            f"{index}. {room_name}",
            f"   {start} to {end}",
        ])
        capacity = match.get("room_capacity")
        if capacity is not None:
            lines.append(f"   Capacity: {capacity}")
        room_url = match.get("room_booking_url")
        if isinstance(room_url, str) and _ROOM_BOOKING_URL.fullmatch(room_url):
            lines.append(f"   Booking page: {room_url}")
        lines.append("")

    lines.extend([
        "Check current availability and make any reservation on the library site:",
        booking_url,
        "",
        "The library checks eligibility and current availability when you book.",
    ])
    return EmailMessage(
        recipient=student_email,
        subject=f"Study room opening: {len(match_list)} matching room(s)",
        body="\n".join(lines),
    )
