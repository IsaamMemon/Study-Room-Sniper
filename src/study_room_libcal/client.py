"""Read approved LibCal availability with a shared request budget and read health."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time as clock_time, timedelta, timezone, tzinfo
from email.message import Message
import http.client
import math
import re
import threading
import time
from typing import Any, Callable, NoReturn
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .diff import diff_snapshots
from .limiter import (
    HARD_MAX_REQUESTS_PER_MINUTE,
    WINDOW_SECONDS,
    RollingRateLimiter,
    parse_retry_after,
)
from .models import (
    AvailabilitySnapshot,
    ConfirmationResult,
    FetchError,
    LiveSourceConfig,
    ParseError,
    RateLimitError,
    ReadHealth,
    RedirectError,
    Room,
    ScraperError,
    SlotOpening,
    SourcePolicyError,
    ValidationError,
)
from .parser import parse_public_sample, parse_rooms_html, parse_slots_json


FAILURE_WINDOW_SECONDS: float = 3600.0
FORBIDDEN_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "accept-encoding",
        "authorization",
        "connection",
        "content-length",
        "cookie",
        "cookie2",
        "host",
        "proxy-authorization",
        "transfer-encoding",
        "x-api-key",
        "x-auth-token",
        "x-http-method",
        "x-http-method-override",
        "x-method-override",
    }
)
_FORBIDDEN_QUERY_PARAM_NAMES: frozenset[str] = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "auth",
        "authorization",
        "bearer",
        "cookie",
        "jwt",
        "pass",
        "passwd",
        "password",
        "phpsessid",
        "pwd",
        "secret",
        "session",
        "sessionid",
        "sid",
        "token",
    }
)
_DEFAULT_USER_AGENT = "StudyRoomSniper-Availability/1.0"
_GRID_PATH = "/spaces/availability/grid"
_GRID_PAGE_SIZE = 18
_MAX_GRID_DAYS = 7
_UTD_ONE_BUTTON_STUDIO_ID = 25199
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$", re.ASCII)
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_DIGITS_RE = re.compile(r"^[0-9]+$", re.ASCII)
_MAX_CONTENT_LENGTH_DIGITS = 18


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _require_aware_datetime(value: object, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValidationError(f"{name} must be an offset-aware datetime")
    return value


def _validate_ascii_hostname(host: object, *, label: str) -> str:
    if not isinstance(host, str) or not host or len(host) > 253:
        raise SourcePolicyError(f"{label} must be a valid ASCII hostname")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in host):
        raise SourcePolicyError(f"{label} must contain printable ASCII characters only")
    lowered = host.lower()
    if lowered.startswith(".") or lowered.endswith(".") or ".." in lowered:
        raise SourcePolicyError(f"{label} is not a valid hostname: {host!r}")
    labels = lowered.split(".")
    if any(not _HOSTNAME_LABEL_RE.fullmatch(part) for part in labels):
        raise SourcePolicyError(f"{label} is not a valid ASCII LDH hostname: {host!r}")
    return lowered


class _HeaderMap(Mapping[str, str]):
    """Immutable case-insensitive multi-value HTTP header mapping."""

    def __init__(self, pairs: Sequence[tuple[str, str]]) -> None:
        self._pairs: tuple[tuple[str, str], ...] = tuple(
            (str(k), str(v)) for k, v in pairs
        )
        first: dict[str, tuple[str, str]] = {}
        grouped: dict[str, list[str]] = {}
        for key, value in self._pairs:
            lower_key = key.lower()
            if lower_key not in first:
                first[lower_key] = (key, value)
            grouped.setdefault(lower_key, []).append(value)
        self._first = first
        self._grouped = {k: tuple(vs) for k, vs in grouped.items()}

    def __getitem__(self, key: str) -> str:
        return self._first[key.lower()][1]

    def __iter__(self) -> Iterator[str]:
        return (orig_key for orig_key, _ in self._first.values())

    def __len__(self) -> int:
        return len(self._first)

    def get_all(self, name: str, failobj: Any = None) -> list[str] | Any:
        values = self._grouped.get(name.lower())
        return list(values) if values is not None else failobj

    def raw_items(self) -> tuple[tuple[str, str], ...]:
        return self._pairs


def _extract_response_headers(raw_headers: Any) -> _HeaderMap:
    if raw_headers is None:
        return _HeaderMap(())
    pairs: list[tuple[str, str]] = []
    if hasattr(raw_headers, "get_all") and callable(raw_headers.get_all):
        seen_lower: set[str] = set()
        for key in raw_headers.keys():
            if not isinstance(key, str):
                continue
            lower_key = key.lower()
            if lower_key in seen_lower:
                continue
            seen_lower.add(lower_key)
            values = raw_headers.get_all(key) or ()
            for value in values:
                pairs.append((key, str(value)))
        return _HeaderMap(pairs)
    if isinstance(raw_headers, Mapping):
        for key, value in raw_headers.items():
            pairs.append((str(key), str(value)))
        return _HeaderMap(pairs)
    return _HeaderMap(())


def _get_all_headers(headers: Mapping[str, str] | Message, target_name: str) -> list[str]:
    if hasattr(headers, "get_all") and callable(headers.get_all):
        values = headers.get_all(target_name)
        if not values:
            return []
        return [str(v) for v in values if v is not None]
    wanted = target_name.lower()
    matched: list[str] = []
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == wanted:
            if not isinstance(value, str):
                raise FetchError(f"Header {target_name!r} value must be a string")
            matched.append(value)
    return matched


def _parse_declared_content_length(headers: Mapping[str, str] | Message) -> int | None:
    raw_values = _get_all_headers(headers, "content-length")
    if not raw_values:
        return None
    parsed_lengths: list[int] = []
    for raw in raw_values:
        for item in raw.split(","):
            token = item.strip()
            if (
                not token
                or len(token) > _MAX_CONTENT_LENGTH_DIGITS
                or not _DIGITS_RE.fullmatch(token)
            ):
                raise FetchError(f"Malformed Content-Length header: {raw!r}")
            parsed_lengths.append(int(token))
    if not parsed_lengths:
        raise FetchError("Empty Content-Length header")
    if len(set(parsed_lengths)) != 1:
        raise FetchError("Conflicting Content-Length headers")
    return parsed_lengths[0]


def _validate_content_encoding(headers: Mapping[str, str] | Message) -> None:
    raw_values = _get_all_headers(headers, "content-encoding")
    for raw in raw_values:
        tokens = [tok.strip().lower() for tok in raw.split(",") if tok.strip()]
        if not tokens or any(tok != "identity" for tok in tokens):
            raise FetchError(
                f"Unsupported Content-Encoding {raw!r}; only 'identity' is allowed"
            )


def _parse_single_content_type(
    raw_ct: str,
    *,
    expected_media_type: str,
) -> tuple[str, str | None]:
    if not isinstance(raw_ct, str) or not raw_ct.strip():
        raise FetchError(f"Missing or empty Content-Type; expected {expected_media_type!r}")
    parts = raw_ct.split(";")
    media_type = parts[0].strip().lower()
    if media_type != expected_media_type:
        raise FetchError(
            f"Unexpected Content-Type {raw_ct!r}; expected {expected_media_type!r}"
        )

    charset_value: str | None = None
    for param in parts[1:]:
        cleaned = param.strip()
        if not cleaned:
            continue
        if "=" not in cleaned:
            raise FetchError(f"Malformed Content-Type parameter in {raw_ct!r}")
        p_name, p_val = cleaned.split("=", 1)
        p_name = p_name.strip().lower()
        p_val = p_val.strip()
        if len(p_val) >= 2 and p_val[0] == '"' and p_val[-1] == '"':
            p_val = p_val[1:-1].strip()
        if p_name == "charset":
            norm_cs = p_val.lower()
            if not norm_cs:
                raise FetchError(f"Empty Content-Type charset in {raw_ct!r}")
            if charset_value is not None and norm_cs != charset_value:
                raise FetchError("Conflicting charset parameters in Content-Type")
            charset_value = norm_cs

    if charset_value is not None and charset_value not in ("utf-8", "utf8"):
        raise FetchError(
            f"Unsupported Content-Type charset {charset_value!r}; UTF-8 required"
        )
    normalized_charset = "utf-8" if charset_value is not None else None
    return media_type, normalized_charset


def _validate_content_type(
    response: HttpResponse,
    expected_media_type: str,
) -> None:
    ct_headers = _get_all_headers(response.headers, "content-type")
    parsed_values: list[tuple[str, str | None]] = []

    for raw_ct in ct_headers:
        parsed_values.append(
            _parse_single_content_type(raw_ct, expected_media_type=expected_media_type)
        )

    if response.content_type is not None:
        parsed_attr = _parse_single_content_type(
            response.content_type,
            expected_media_type=expected_media_type,
        )
        if parsed_values and any(val != parsed_attr for val in parsed_values):
            raise FetchError("Conflicting Content-Type header and response metadata")
        parsed_values.append(parsed_attr)

    if not parsed_values:
        raise FetchError(
            f"Missing Content-Type header; expected {expected_media_type!r}"
        )

    if len(set(parsed_values)) > 1:
        raise FetchError("Conflicting duplicate Content-Type headers")


def _validate_rooms_sequence(rooms: object) -> tuple[tuple[Room, ...], dict[int, Room]]:
    if isinstance(rooms, (str, bytes, bytearray)) or not isinstance(rooms, Sequence):
        raise ValidationError("rooms must be a non-empty sequence of Room instances")
    resolved = tuple(rooms)
    if not resolved:
        raise ValidationError("rooms must not be empty")
    room_map: dict[int, Room] = {}
    for room in resolved:
        if not isinstance(room, Room):
            raise ValidationError(
                f"rooms must contain Room instances, got {type(room).__name__}"
            )
        if room.room_id in room_map:
            raise ValidationError(f"Duplicate room_id in rooms: {room.room_id}")
        room_map[room.room_id] = room
    return resolved, room_map


@dataclass(frozen=True)
class HttpResponse:
    """Minimal immutable HTTP response returned by live or stub transports."""

    status: int
    headers: Mapping[str, str]
    body: bytes
    content_type: str | None = None


Transport = Callable[[str, float, Mapping[str, str]], HttpResponse]
GridTransport = Callable[[str, float, Mapping[str, str], bytes], HttpResponse]
SlotKey = tuple[int, datetime, datetime]


def validate_live_url(url: str, allowed_hosts: Sequence[str]) -> str:
    """Validate that a live URL is strict ASCII HTTPS, allowlisted, and credential-free."""
    if not isinstance(url, str) or not url:
        raise SourcePolicyError("Live URL must be a non-empty string")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E or ch == "\\" for ch in url):
        raise SourcePolicyError(
            "Live URL must contain printable ASCII characters (0x21..0x7E) without spaces or backslashes"
        )
    if "#" in url:
        raise SourcePolicyError("Live URL must not contain a fragment")

    if (
        isinstance(allowed_hosts, (str, bytes))
        or not isinstance(allowed_hosts, Sequence)
        or not allowed_hosts
    ):
        raise SourcePolicyError("allowed_hosts must be a non-empty sequence of hostnames")

    normalized_hosts = {
        _validate_ascii_hostname(host, label="allowed_hosts entry")
        for host in allowed_hosts
    }

    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise SourcePolicyError("Live URL contains an invalid host or port") from exc
    if parsed.scheme.lower() != "https":
        raise SourcePolicyError(f"Live URL must use https://, got {parsed.scheme!r}")
    if parsed.fragment:
        raise SourcePolicyError("Live URL must not contain a fragment")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SourcePolicyError("Live URL must not include userinfo or credentials")
    if not parsed.netloc:
        raise SourcePolicyError("Live URL is missing a host")

    # Reject empty ports ("https://host:/path"), IPv6 brackets, or multiple colons.
    if ":" in parsed.netloc:
        host_part, sep, port_part = parsed.netloc.partition(":")
        if not host_part or not port_part or ":" in port_part:
            raise SourcePolicyError("Live URL contains an empty or malformed port")
        if port_part != "443":
            raise SourcePolicyError(f"Live URL port {port_part!r} is not allowed (HTTPS 443 only)")
    else:
        host_part = parsed.netloc

    hostname = _validate_ascii_hostname(host_part, label="Live URL host")
    if parsed.hostname is None or parsed.hostname.lower() != hostname:
        raise SourcePolicyError("Live URL hostname failed canonical validation")
    if hostname not in normalized_hosts:
        raise SourcePolicyError(f"Live URL host {hostname!r} is not in allowed_hosts")

    if ";" in parsed.path:
        raise SourcePolicyError("Live URL path must not contain ';' path parameters")
    path = urllib.parse.unquote(parsed.path).lower().rstrip("/")
    if path == f"{_GRID_PATH}/pre-create" or path.startswith("/spaces/availability/booking/"):
        raise SourcePolicyError("LibCal booking routes are outside read-only availability")

    if parsed.query:
        for segment in re.split(r"[&;]", parsed.query):
            if not segment:
                continue
            raw_key = segment.split("=", 1)[0]
            decoded_key = urllib.parse.unquote_plus(raw_key).strip().lower()
            if decoded_key in _FORBIDDEN_QUERY_PARAM_NAMES:
                raise SourcePolicyError(
                    f"Live URL must not contain credential query parameter {decoded_key!r}"
                )

    return url


def _validate_headers_internal(
    headers: Mapping[str, str] | None,
    *,
    allow_identity_accept_encoding: bool,
) -> dict[str, str]:
    if headers is None:
        return {}
    if not isinstance(headers, Mapping):
        raise SourcePolicyError("Request headers must be a mapping")

    cleaned: dict[str, str] = {}
    seen_lower: set[str] = set()
    for key, value in headers.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise SourcePolicyError("Request header names and values must be strings")
        if not _HEADER_NAME_RE.fullmatch(key):
            raise SourcePolicyError(f"Invalid RFC 9110 header name: {key!r}")
        if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
            raise SourcePolicyError(
                f"Header {key!r} value must contain printable ASCII characters (0x20..0x7E) only"
            )
        lower_key = key.lower()
        if lower_key in seen_lower:
            raise SourcePolicyError(f"Duplicate case-variant header name: {key!r}")
        seen_lower.add(lower_key)

        if lower_key == "accept-encoding" and allow_identity_accept_encoding:
            if value.strip().lower() != "identity":
                raise SourcePolicyError("Accept-Encoding must remain pinned to 'identity'")
        elif lower_key in FORBIDDEN_HEADER_NAMES:
            raise SourcePolicyError(f"Forbidden header {key!r} is not allowed")

        cleaned[key] = value
    return cleaned


def validate_request_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Strictly validate caller request headers against RFC 9110 and security policy."""
    return _validate_headers_internal(headers, allow_identity_accept_encoding=False)


def _merge_request_headers(
    defaults: Mapping[str, str],
    caller_headers: Mapping[str, str] | None,
) -> dict[str, str]:
    validated_caller = validate_request_headers(caller_headers)
    caller_lower = {k.lower() for k in validated_caller}
    merged: dict[str, str] = {
        k: v for k, v in defaults.items() if k.lower() not in caller_lower
    }
    merged.update(validated_caller)
    return _validate_headers_internal(merged, allow_identity_accept_encoding=True)


class _FailClosedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Custom urllib redirect handler that refuses every HTTP 3xx response."""

    def _reject(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> NoReturn:
        if fp is not None and hasattr(fp, "close"):
            try:
                fp.close()
            except Exception:
                pass
        raise RedirectError(f"HTTP {code} redirect refused (fail-closed)")

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> NoReturn:
        self._reject(req, fp, code, msg, headers)

    http_error_300 = _reject
    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_304 = _reject
    http_error_305 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


def build_read_only_opener() -> urllib.request.OpenerDirector:
    """Construct a read-only HTTPS-only OpenerDirector with fail-closed redirects.

    Explicitly omits any cookie processor, authentication handlers, plaintext
    HTTP handler, proxy handler, and local file/FTP/data handlers.
    """
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(_FailClosedRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


def _build_urllib_transport(
    opener: urllib.request.OpenerDirector,
    *,
    max_response_bytes: int,
) -> Callable[..., HttpResponse]:
    def _transport(
        url: str,
        timeout: float,
        headers: Mapping[str, str],
        form_body: bytes | None = None,
    ) -> HttpResponse:
        clean_headers = _validate_headers_internal(
            headers,
            allow_identity_accept_encoding=True,
        )
        response: Any = None
        try:
            method = "GET"
            if form_body is not None:
                _validate_grid_path(url)
                clean_headers["Content-Type"] = "application/x-www-form-urlencoded"
                method = "POST"
            request = urllib.request.Request(
                url,
                data=form_body,
                headers=clean_headers,
                method=method,
            )
            response = opener.open(request, timeout=timeout)
            status = int(getattr(response, "status", response.getcode()))
            resp_headers = _extract_response_headers(getattr(response, "headers", None))
            if 300 <= status < 400:
                raise RedirectError(f"HTTP {status} redirect refused (fail-closed)")

            declared_cl = _parse_declared_content_length(resp_headers)
            if declared_cl is not None and declared_cl > max_response_bytes:
                raise FetchError(
                    f"Declared Content-Length ({declared_cl}) exceeds max_response_bytes ({max_response_bytes})"
                )

            body = response.read(max_response_bytes + 1)
            if not isinstance(body, (bytes, bytearray)):
                raise FetchError("HTTP response stream returned non-bytes body")
            body_bytes = bytes(body)
            if len(body_bytes) > max_response_bytes:
                raise FetchError(
                    f"HTTP response body exceeded max_response_bytes ({max_response_bytes})"
                )

            remaining_length = getattr(response, "length", None)
            if remaining_length not in (None, 0):
                raise FetchError("HTTP response truncated before declared EOF")
            if declared_cl is not None and len(body_bytes) != declared_cl:
                raise FetchError(
                    f"HTTP response body length ({len(body_bytes)}) does not match Content-Length ({declared_cl})"
                )

            ct_list = _get_all_headers(resp_headers, "content-type")
            single_ct = ct_list[0] if len(ct_list) == 1 else None
            return HttpResponse(
                status=status,
                headers=resp_headers,
                body=body_bytes,
                content_type=single_ct,
            )
        except (RedirectError, SourcePolicyError, FetchError):
            raise
        except urllib.error.HTTPError as exc:
            try:
                if 300 <= exc.code < 400:
                    raise RedirectError(
                        f"HTTP {exc.code} redirect refused (fail-closed)"
                    ) from exc
                # Do NOT call exc.read(): preserve status & Retry-After headers
                # even if the error body is truncated or fails to read.
                resp_headers = _extract_response_headers(exc.headers)
                return HttpResponse(
                    status=int(exc.code),
                    headers=resp_headers,
                    body=b"",
                    content_type=None,
                )
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            ValueError,
            UnicodeEncodeError,
            OverflowError,
        ) as exc:
            raise FetchError(f"HTTP transport error: {type(exc).__name__}") from exc
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass

    return _transport


def _validate_grid_path(url: str) -> None:
    if urllib.parse.urlsplit(url).path != _GRID_PATH or "?" in url:
        raise SourcePolicyError(f"LibCal grid requests require the exact {_GRID_PATH} URL")


def _grid_date_ranges(target_dates: Sequence[date] | None) -> tuple[tuple[date, date], ...]:
    if not isinstance(target_dates, Sequence) or not target_dates or any(
        type(day) is not date for day in target_dates
    ):
        raise ValidationError("LibCal grid reads require at least one campus calendar date")
    first, last = min(target_dates), max(target_dates)
    span = (last - first).days
    if span > _MAX_GRID_DAYS or last == date.max:
        raise ValidationError("LibCal grid dates must be in the same eight-day watch window")
    end = last + timedelta(days=1)
    if span == _MAX_GRID_DAYS:
        split = last
        return (first, split), (split, end)
    return ((first, end),)


def _grid_form(rooms: Sequence[Room], date_range: tuple[date, date]) -> bytes:
    scopes = {(room.lid, room.gid) for room in rooms}
    if len(scopes) != 1 or len(rooms) > _GRID_PAGE_SIZE:
        raise ValidationError("A LibCal grid source requires one location/group and one catalogue page")
    lid, gid = scopes.pop()
    start, end = date_range
    # These fields match the public calendar's unfiltered initial request.
    # Its empty filters and booking arrays are omitted by jQuery form encoding.
    return urllib.parse.urlencode(
        {
            "lid": lid,
            "gid": gid,
            "eid": -1,
            "seat": 0,
            "seatId": 0,
            "zone": 0,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "pageIndex": 0,
            "pageSize": _GRID_PAGE_SIZE,
        }
    ).encode("ascii")


class AvailabilityScraper:
    """Thread-safe, offline-first, fail-closed LibCal availability client and state manager."""

    def __init__(
        self,
        config: LiveSourceConfig | None = None,
        *,
        limiter: RollingRateLimiter | None = None,
        transport: Transport | None = None,
        grid_transport: GridTransport | None = None,
        utc_clock: Callable[[], datetime] = _utc_now,
        monotonic_clock: Callable[[], float] | None = None,
        default_tz: timezone | None = None,
        campus_tz: tzinfo | None = None,
        before_request: Callable[[], None] | None = None,
    ) -> None:
        if config is None:
            resolved_config = LiveSourceConfig(enabled=False, library_approved=False)
        elif isinstance(config, LiveSourceConfig):
            resolved_config = config
        else:
            raise ValidationError(
                f"config must be a LiveSourceConfig or None, got {type(config).__name__}"
            )

        if not callable(utc_clock):
            raise ValidationError("utc_clock must be callable")
        if monotonic_clock is not None and not callable(monotonic_clock):
            raise ValidationError("monotonic_clock must be callable or None")
        if default_tz is not None and not isinstance(default_tz, timezone):
            raise ValidationError("default_tz must be a datetime.timezone or None")
        if campus_tz is not None and not isinstance(campus_tz, tzinfo):
            raise ValidationError("campus_tz must be a datetime.tzinfo or None")
        if before_request is not None and not callable(before_request):
            raise ValidationError("before_request must be callable or None")
        if grid_transport is not None and not callable(grid_transport):
            raise ValidationError("grid_transport must be callable or None")
        if resolved_config.slots_format == "libcal-grid" and transport is not None and grid_transport is None:
            raise ValidationError("An injected libcal-grid transport needs a grid_transport")

        effective_cap = min(
            resolved_config.max_requests_per_minute,
            HARD_MAX_REQUESTS_PER_MINUTE,
        )
        if limiter is None:
            resolved_monotonic = time.monotonic if monotonic_clock is None else monotonic_clock
            # Budget for a scheduled grid read (plus its catalogue if configured),
            # while keeping a complete confirmation possible at smaller caps.
            requests_per_cycle = 1 + bool(resolved_config.page_url)
            if resolved_config.slots_format == "libcal-grid":
                requests_per_cycle += 1
            scheduled_reserve = min(requests_per_cycle, max(0, effective_cap - requests_per_cycle))
            resolved_limiter = RollingRateLimiter(
                max_requests_per_minute=effective_cap,
                clock=resolved_monotonic,
                reserved_for_scheduled=scheduled_reserve,
            )
        elif isinstance(limiter, RollingRateLimiter):
            if limiter.window_seconds < WINDOW_SECONDS:
                raise ValidationError(
                    f"Injected limiter window_seconds must be >= {WINDOW_SECONDS:g}, "
                    f"got {limiter.window_seconds}"
                )
            if limiter.max_requests_per_minute > effective_cap:
                raise ValidationError(
                    "Injected limiter max_requests_per_minute cannot exceed config cap"
                )
            resolved_limiter = limiter
            resolved_monotonic = limiter.clock if monotonic_clock is None else monotonic_clock
        else:
            raise ValidationError(
                f"limiter must be a RollingRateLimiter or None, got {type(limiter).__name__}"
            )

        self._config = resolved_config
        self._limiter = resolved_limiter
        self._opener = build_read_only_opener()
        if transport is not None and not callable(transport):
            raise ValidationError("transport must be callable or None")
        http_transport = _build_urllib_transport(
            self._opener,
            max_response_bytes=resolved_config.max_response_bytes,
        )
        self._transport: Transport = http_transport if transport is None else transport
        self._grid_transport: GridTransport = http_transport if grid_transport is None else grid_transport

        self._utc_clock = utc_clock
        self._monotonic_clock = resolved_monotonic
        self._default_tz = default_tz
        self._campus_tz = campus_tz
        self._before_request = before_request

        self._state_lock = threading.RLock()
        self._last_monotonic_now: float | None = None
        self._last_good_snapshot: AvailabilitySnapshot | None = None
        self._last_successful_read_at: datetime | None = None
        self._last_error_type: str | None = None
        self._total_successful_reads: int = 0
        self._total_failed_reads: int = 0
        self._failure_timestamps: deque[float] = deque()

    @property
    def config(self) -> LiveSourceConfig:
        return self._config

    @property
    def limiter(self) -> RollingRateLimiter:
        return self._limiter

    @property
    def opener(self) -> urllib.request.OpenerDirector:
        return self._opener

    @property
    def last_good_snapshot(self) -> AvailabilitySnapshot | None:
        with self._state_lock:
            return self._last_good_snapshot

    def _current_utc(self) -> datetime:
        return _require_aware_datetime(self._utc_clock(), "utc_clock()")

    def _current_monotonic_locked(self) -> float:
        value = self._monotonic_clock()
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(value)
        ):
            raise ValidationError(
                f"monotonic_clock() must return a finite float, got {value!r}"
            )
        now = float(value)
        if self._last_monotonic_now is not None and now < self._last_monotonic_now:
            now = self._last_monotonic_now
        else:
            self._last_monotonic_now = now
        return now

    def _prune_failures_locked(self, now_monotonic: float) -> None:
        cutoff = now_monotonic - FAILURE_WINDOW_SECONDS
        while self._failure_timestamps and self._failure_timestamps[0] <= cutoff:
            self._failure_timestamps.popleft()

    def _record_failure_locked(self, exc: BaseException) -> None:
        now_monotonic = self._current_monotonic_locked()
        self._prune_failures_locked(now_monotonic)
        self._failure_timestamps.append(now_monotonic)
        self._total_failed_reads += 1
        self._last_error_type = type(exc).__name__

    def _record_failure(self, exc: BaseException) -> None:
        with self._state_lock:
            self._record_failure_locked(exc)

    def _commit_snapshot(
        self,
        snapshot: AvailabilitySnapshot,
    ) -> tuple[AvailabilitySnapshot, tuple[SlotOpening, ...]]:
        with self._state_lock:
            if (
                self._last_good_snapshot is not None
                and snapshot.checked_at < self._last_good_snapshot.checked_at
            ):
                exc = ValidationError(
                    "Snapshot checked_at cannot move backwards relative to last_good_snapshot"
                )
                self._record_failure_locked(exc)
                raise exc
            openings = diff_snapshots(self._last_good_snapshot, snapshot)
            self._last_good_snapshot = snapshot
            self._last_successful_read_at = snapshot.checked_at
            self._total_successful_reads += 1
            return snapshot, openings

    def _require_live_enabled(self) -> None:
        if not (self._config.enabled and self._config.library_approved):
            raise SourcePolicyError(
                "Live polling is disabled by default; requires enabled=True and library_approved=True"
            )

    def _fetch_live(
        self,
        url: str,
        *,
        kind: str,
        expected_media_type: str,
        headers: Mapping[str, str] | None = None,
        min_capacity: int = 1,
        form_body: bytes | None = None,
    ) -> bytes:
        validated_url = validate_live_url(url, self._config.allowed_hosts)
        req_headers = _merge_request_headers(
            {
                "Accept": expected_media_type,
                "Accept-Encoding": "identity",
                "User-Agent": _DEFAULT_USER_AGENT,
            },
            headers,
        )

        # A confirmation must revalidate any cached GET availability response.
        fixed_headers = {"Cache-Control": "no-cache"}
        if form_body is not None:
            _validate_grid_path(validated_url)
            caller_referer = next(
                (value for name, value in req_headers.items() if name.lower() == "referer"),
                None,
            )
            if caller_referer is not None:
                validate_live_url(caller_referer, self._config.allowed_hosts)
            else:
                if self._config.page_url is not None:
                    referer = validate_live_url(self._config.page_url, self._config.allowed_hosts)
                else:
                    host = urllib.parse.urlsplit(validated_url).hostname
                    referer = validate_live_url(
                        f"https://{host}/allspaces", self._config.allowed_hosts
                    )
                fixed_headers["Referer"] = referer
            fixed_headers.update({
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
            })
        fixed_names = {name.lower() for name in fixed_headers}
        req_headers = {
            name: value for name, value in req_headers.items() if name.lower() not in fixed_names
        } | fixed_headers
        if self._before_request is not None:
            self._before_request()
        self._limiter.acquire_or_raise(kind=kind, min_capacity=min_capacity)

        try:
            if form_body is None:
                response = self._transport(validated_url, self._config.timeout_seconds, req_headers)
            else:
                response = self._grid_transport(
                    validated_url, self._config.timeout_seconds, req_headers, form_body
                )
        except ScraperError:
            raise
        except (
            TimeoutError,
            OSError,
            http.client.HTTPException,
            ValueError,
            UnicodeEncodeError,
            OverflowError,
        ) as exc:
            raise FetchError(f"Transport error: {type(exc).__name__}") from exc

        if not isinstance(response, HttpResponse):
            raise FetchError("Transport returned an invalid response object")
        if not isinstance(response.status, int) or isinstance(response.status, bool):
            raise FetchError("HTTP response status must be an integer")
        if not isinstance(response.headers, (Mapping, Message)):
            raise FetchError("HTTP response headers must be a mapping")

        if response.status in (429, 503):
            retry_values = _get_all_headers(response.headers, "retry-after")
            if response.status == 429 or retry_values:
                now_utc = self._current_utc()
                delay = self._limiter.apply_cooldown(
                    max(
                        parse_retry_after(
                            value,
                            now_utc=now_utc,
                            default_seconds=self._config.default_retry_after_seconds,
                        )
                        for value in retry_values or [None]
                    )
                )
                if response.status == 429:
                    raise RateLimitError(
                        f"HTTP 429 Too Many Requests; retry after {delay:.3f}s",
                        retry_after_seconds=delay,
                        is_upstream_429=True,
                    )

        if 300 <= response.status < 400:
            raise RedirectError(f"HTTP {response.status} redirect refused (fail-closed)")

        if response.status != 200:
            raise FetchError(f"Unexpected HTTP status {response.status}")

        _validate_content_encoding(response.headers)

        if not isinstance(response.body, (bytes, bytearray)):
            raise FetchError("HTTP response body must be bytes")
        if len(response.body) > self._config.max_response_bytes:
            raise FetchError(
                f"HTTP response body exceeded max_response_bytes ({self._config.max_response_bytes})"
            )

        declared_cl = _parse_declared_content_length(response.headers)
        if declared_cl is not None:
            if declared_cl > self._config.max_response_bytes:
                raise FetchError(
                    f"Declared Content-Length ({declared_cl}) exceeds max_response_bytes ({self._config.max_response_bytes})"
                )
            if len(response.body) != declared_cl:
                raise FetchError(
                    f"HTTP response body length ({len(response.body)}) does not match Content-Length ({declared_cl})"
                )

        _validate_content_type(response, expected_media_type)

        return bytes(response.body)

    def validate_live_config(self) -> None:
        """Validate both configured live URLs without reading from the source."""
        self._require_live_enabled()
        self._live_urls(needs_catalogue=True)

    def _live_urls(self, needs_catalogue: bool) -> tuple[str, str | None]:
        self._require_live_enabled()
        if not self._config.slots_url:
            raise SourcePolicyError("Live reads require slots_url to be configured")
        slots_url = validate_live_url(self._config.slots_url, self._config.allowed_hosts)
        is_grid = self._config.slots_format == "libcal-grid"
        if is_grid:
            _validate_grid_path(slots_url)
        if not needs_catalogue:
            return slots_url, None
        if not self._config.page_url:
            raise SourcePolicyError("Live reads without cached rooms require page_url")
        page_url = validate_live_url(self._config.page_url, self._config.allowed_hosts)
        if is_grid and urllib.parse.urlsplit(page_url).hostname != urllib.parse.urlsplit(slots_url).hostname:
            raise SourcePolicyError("LibCal grid and catalogue must use the same host")
        return slots_url, page_url

    def _validate_inventory(self, rooms: Sequence[Room]) -> None:
        expected = set(self._config.expected_room_ids)
        if not expected:
            return
        observed = {room.room_id for room in rooms}
        if self._config.allow_known_room_toggles:
            known = expected | set(self._config.ignored_room_ids)
            if not observed or not observed.issubset(known):
                raise ValidationError("Room catalogue differs from the configured inventory")
            return
        if observed != expected:
            raise ValidationError("Room catalogue differs from the configured inventory")

    def _read_catalogue(
        self,
        url: str,
        *,
        kind: str,
        headers: Mapping[str, str],
        min_capacity: int = 2,
    ) -> tuple[Room, ...]:
        body = self._fetch_live(
            url, kind=kind, expected_media_type="text/html", headers=headers,
            min_capacity=min_capacity,
        )
        try:
            html = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ParseError("Room page response is not valid UTF-8") from exc
        host = urllib.parse.urlsplit(url).hostname
        return parse_rooms_html(
            html, base_url=f"https://{host}", allowed_hosts=self._config.allowed_hosts,
        )

    def _calendar_timezone(self) -> tzinfo:
        if self._campus_tz is not None:
            return self._campus_tz
        try:
            return ZoneInfo("America/Chicago")
        except ZoneInfoNotFoundError as exc:
            raise SourcePolicyError("LibCal grid reads require America/Chicago time-zone data") from exc

    def _scoped_inventory(self, url: str, rooms: Sequence[Room]) -> Sequence[Room]:
        # The study-room project excludes this studio even when LibCal republishes it.
        if (
            self._config.slots_format == "libcal-grid"
            and _UTD_ONE_BUTTON_STUDIO_ID in self._config.ignored_room_ids
            and urllib.parse.urlsplit(url).hostname == "libcal.utdallas.edu"
        ):
            rooms = tuple(room for room in rooms if room.room_id != _UTD_ONE_BUTTON_STUDIO_ID)
        self._validate_inventory(rooms)
        return rooms

    def _read_slots(
        self,
        url: str,
        rooms: Sequence[Room],
        *,
        kind: str,
        headers: Mapping[str, str],
        source_id: str,
        date_ranges: tuple[tuple[date, date] | None, ...],
    ) -> AvailabilitySnapshot:
        rooms = self._scoped_inventory(url, rooms)
        snapshots = [
            self._read_slots_slice(
                url, rooms, kind=kind, headers=headers, source_id=source_id,
                date_range=date_range, min_capacity=len(date_ranges) - index,
            )
            for index, date_range in enumerate(date_ranges)
        ]
        if len(snapshots) == 1:
            return snapshots[0]
        return AvailabilitySnapshot(
            checked_at=snapshots[-1].checked_at,
            rooms=snapshots[-1].rooms,
            slots=tuple(slot for snapshot in snapshots for slot in snapshot.slots),
            source_id=source_id,
        )

    def _read_slots_slice(
        self,
        url: str,
        rooms: Sequence[Room],
        *,
        kind: str,
        headers: Mapping[str, str],
        source_id: str,
        date_range: tuple[date, date] | None,
        min_capacity: int,
    ) -> AvailabilitySnapshot:
        form_body = None
        default_tz = self._default_tz
        campus_tz = None
        if date_range is not None:
            campus_tz = self._calendar_timezone()
            form_body = _grid_form(rooms, date_range)
            default_tz = campus_tz if self._config.grid_naive_local else None
        data = self._fetch_live(
            url, kind=kind, expected_media_type="application/json", headers=headers,
            form_body=form_body, min_capacity=min_capacity,
        )
        is_grid = form_body is not None
        if is_grid and self._config.allow_known_room_toggles:
            known_ids = set(self._config.expected_room_ids) | set(self._config.ignored_room_ids)
            active_ids = {room.room_id for room in rooms}
            effective_ignored_ids: tuple[int, ...] = tuple(sorted(known_ids - active_ids))
        elif is_grid:
            effective_ignored_ids = self._config.ignored_room_ids
        else:
            effective_ignored_ids = ()
        snapshot = parse_slots_json(
            data,
            rooms,
            checked_at=self._current_utc(),
            source_id=source_id,
            default_tz=default_tz,
            grid_response=is_grid,
            ignore_unknown_rooms=self._config.ignore_unlisted_grid_rooms if is_grid else False,
            ignored_room_ids=effective_ignored_ids,
        )
        if date_range is not None:
            first, last = date_range
            range_start = datetime.combine(first, clock_time.min, tzinfo=campus_tz)
            range_end = datetime.combine(last, clock_time.min, tzinfo=campus_tz)
            if any(not range_start <= slot.start < range_end for slot in snapshot.slots):
                raise ValidationError("LibCal grid returned slots outside the requested date range")
        return snapshot

    def _confirmation_date_ranges(
        self, keys: Sequence[SlotKey],
    ) -> tuple[tuple[date, date] | None, ...]:
        if self._config.slots_format != "libcal-grid":
            return (None,)
        campus_tz = self._calendar_timezone()
        try:
            dates = tuple(start.astimezone(campus_tz).date() for _, start, _ in keys)
        except (OverflowError, ValueError) as exc:
            raise ValidationError("LibCal confirmation date is outside the campus calendar") from exc
        return _grid_date_ranges(dates)

    def load_fixture(
        self,
        html: str,
        slots_json: str | bytes,
        *,
        source_id: str = "fixture",
        checked_at: datetime | None = None,
    ) -> tuple[AvailabilitySnapshot, tuple[SlotOpening, ...]]:
        """Parse an offline fixture pair, diff against last good snapshot, and update state."""
        try:
            effective_checked_at = (
                _require_aware_datetime(checked_at, "checked_at")
                if checked_at is not None
                else self._current_utc()
            )
            snapshot = parse_public_sample(
                html,
                slots_json,
                checked_at=effective_checked_at,
                source_id=source_id,
                default_tz=self._default_tz,
            )
        except ScraperError as exc:
            self._record_failure(exc)
            raise

        return self._commit_snapshot(snapshot)

    def _poll_date_ranges(
        self, target_dates: Sequence[date] | None,
    ) -> tuple[tuple[date, date] | None, ...]:
        if self._config.slots_format == "libcal-grid":
            return _grid_date_ranges(target_dates)
        return (None,)

    def poll_request_count(
        self, target_dates: Sequence[date], *, needs_catalogue: bool,
    ) -> int:
        """Count the requests needed for a complete read of the requested dates."""
        return len(self._poll_date_ranges(target_dates)) + needs_catalogue

    def poll_live(
        self,
        *,
        rooms: Sequence[Room] | None = None,
        headers: Mapping[str, str] | None = None,
        source_id: str = "live",
        target_dates: Sequence[date] | None = None,
    ) -> tuple[AvailabilitySnapshot, tuple[SlotOpening, ...]]:
        """Read one approved calendar cycle and commit a complete parsed snapshot."""
        resolved_rooms: tuple[Room, ...] | None = None
        if rooms is not None:
            resolved_rooms, _ = _validate_rooms_sequence(rooms)

        try:
            slots_url, page_url = self._live_urls(resolved_rooms is None)
            date_ranges = self._poll_date_ranges(target_dates)
            validated_headers = validate_request_headers(headers)
            if resolved_rooms is None:
                assert page_url is not None
                resolved_rooms = self._read_catalogue(
                    page_url, kind="poll", headers=validated_headers, min_capacity=1 + len(date_ranges),
                )
            snapshot = self._read_slots(
                slots_url, resolved_rooms, kind="poll", headers=validated_headers,
                source_id=source_id, date_ranges=date_ranges,
            )
        except ScraperError as exc:
            self._record_failure(exc)
            raise

        return self._commit_snapshot(snapshot)

    def confirm_slots_live(
        self,
        slots: Sequence[SlotKey],
        *,
        rooms: Sequence[Room] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> frozenset[SlotKey]:
        """Return exact still-bookable keys from fresh, shared calendar reads."""
        confirmed, _ = self.confirm_slots_live_with_catalogue(slots, rooms=rooms, headers=headers)
        return confirmed

    def confirm_slots_live_with_catalogue(
        self,
        slots: Sequence[SlotKey],
        *,
        rooms: Sequence[Room] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[frozenset[SlotKey], Sequence[Room]]:
        """Return bookable keys and the validated catalogue used to confirm them."""
        if not slots:
            return frozenset(), ()
        for room_id, start, end in slots:
            self._validate_slot_key(room_id, start, end)
        resolved_rooms = None if rooms is None else _validate_rooms_sequence(rooms)[0]
        try:
            slots_url, page_url = self._live_urls(resolved_rooms is None)
            validated_headers = validate_request_headers(headers)
            if resolved_rooms is None:
                assert page_url is not None
                date_ranges = self._confirmation_date_ranges(slots)
                resolved_rooms = self._read_catalogue(
                    page_url, kind="confirm", headers=validated_headers, min_capacity=1 + len(date_ranges),
                )
            resolved_rooms = self._scoped_inventory(slots_url, resolved_rooms)
            active_rooms = {room.room_id for room in resolved_rooms if room.active}
            candidates = tuple(key for key in slots if key[0] in active_rooms)
            if not candidates:
                return frozenset(), resolved_rooms
            snapshot = self._read_slots(
                slots_url, resolved_rooms, kind="confirm", headers=validated_headers,
                source_id="confirm", date_ranges=self._confirmation_date_ranges(candidates),
            )
        except RateLimitError as exc:
            if exc.is_upstream_429:
                self._record_failure(exc)
            raise
        except ScraperError as exc:
            self._record_failure(exc)
            raise
        bookable = {slot.key for slot in snapshot.slots if slot.bookable}
        return frozenset(bookable.intersection(candidates)), snapshot.rooms

    @staticmethod
    def _validate_slot_key(room_id: int, start: datetime, end: datetime) -> None:
        if not isinstance(room_id, int) or isinstance(room_id, bool) or room_id < 1:
            raise ValidationError(f"room_id must be a positive int, got {room_id!r}")
        _require_aware_datetime(start, "start")
        _require_aware_datetime(end, "end")
        if end <= start:
            raise ValidationError("Confirmation end must be strictly after start")

    def confirm_slot_live(
        self,
        room_id: int,
        start: datetime,
        end: datetime,
        *,
        rooms: Sequence[Room] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> ConfirmationResult:
        """Confirm a single candidate slot via the shared limiter (FR-05, ADR-02).

        Raises ``ValidationError`` for invalid caller arguments (including empty
        or malformed ``rooms``) without polluting ``ReadHealth``. Raises
        ``SourcePolicyError`` if live mode is disabled/unapproved or URL/header
        policy fails. Short-circuits unknown or inactive rooms without sending
        live HTTP requests, and otherwise fails closed via ``ConfirmationResult``
        while always preserving ``last_good_snapshot`` untouched.
        """
        self._validate_slot_key(room_id, start, end)
        aware_start, aware_end = start, end

        resolved_rooms: tuple[Room, ...] | None = None
        room_map: dict[int, Room] | None = None
        if rooms is not None:
            resolved_rooms, room_map = _validate_rooms_sequence(rooms)

        try:
            slots_url, page_url = self._live_urls(resolved_rooms is None)
            validated_headers = validate_request_headers(headers)
        except SourcePolicyError as exc:
            self._record_failure(exc)
            raise

        # Pre-check known/active room before spending any live request or limiter budget.
        if room_map is not None:
            target_room = room_map.get(room_id)
            if target_room is None:
                return ConfirmationResult(
                    room_id=room_id,
                    start=aware_start,
                    end=aware_end,
                    confirmed_bookable=False,
                    status="missing",
                    checked_at=None,
                    error_type=None,
                )
            if not target_room.active:
                return ConfirmationResult(
                    room_id=room_id,
                    start=aware_start,
                    end=aware_end,
                    confirmed_bookable=False,
                    status="unavailable",
                    checked_at=None,
                    error_type=None,
                )

        try:
            if resolved_rooms is None:
                assert page_url is not None
                resolved_rooms = self._read_catalogue(page_url, kind="confirm", headers=validated_headers)
                fetched_map = {r.room_id: r for r in resolved_rooms}
                fetched_room = fetched_map.get(room_id)
                if fetched_room is None:
                    return ConfirmationResult(
                        room_id=room_id,
                        start=aware_start,
                        end=aware_end,
                        confirmed_bookable=False,
                        status="missing",
                        checked_at=self._current_utc(),
                        error_type=None,
                    )
                if not fetched_room.active:
                    return ConfirmationResult(
                        room_id=room_id,
                        start=aware_start,
                        end=aware_end,
                        confirmed_bookable=False,
                        status="unavailable",
                        checked_at=self._current_utc(),
                        error_type=None,
                    )

            snapshot = self._read_slots(
                slots_url, resolved_rooms, kind="confirm", headers=validated_headers,
                source_id="confirm",
                date_ranges=self._confirmation_date_ranges(((room_id, aware_start, aware_end),)),
            )
            checked_at = snapshot.checked_at
        except RateLimitError as exc:
            # Record upstream HTTP 429 outages in ReadHealth; local ADR-02
            # deferrals do not pollute failed_reads_last_hour.
            if exc.is_upstream_429:
                self._record_failure(exc)
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="deferred",
                checked_at=None,
                error_type=type(exc).__name__,
            )
        except ScraperError as exc:
            self._record_failure(exc)
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="error",
                checked_at=None,
                error_type=type(exc).__name__,
            )

        snap_room = snapshot.room_map().get(room_id)
        if snap_room is None:
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="missing",
                checked_at=checked_at,
                error_type=None,
            )
        if not snap_room.active:
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="unavailable",
                checked_at=checked_at,
                error_type=None,
            )

        slot = snapshot.slot_map().get((room_id, aware_start, aware_end))
        if slot is None:
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="missing",
                checked_at=checked_at,
                error_type=None,
            )
        if not slot.bookable:
            return ConfirmationResult(
                room_id=room_id,
                start=aware_start,
                end=aware_end,
                confirmed_bookable=False,
                status="unavailable",
                checked_at=checked_at,
                error_type=None,
            )
        return ConfirmationResult(
            room_id=room_id,
            start=aware_start,
            end=aware_end,
            confirmed_bookable=True,
            status="confirmed",
            checked_at=checked_at,
            error_type=None,
        )

    def health(self) -> ReadHealth:
        """Return PII-free rolling 1-hour operator read health (FR-14)."""
        with self._state_lock:
            now_monotonic = self._current_monotonic_locked()
            self._prune_failures_locked(now_monotonic)
            return ReadHealth(
                last_successful_read_at=self._last_successful_read_at,
                failed_reads_last_hour=len(self._failure_timestamps),
                last_error_type=self._last_error_type,
                total_successful_reads=self._total_successful_reads,
                total_failed_reads=self._total_failed_reads,
                in_cooldown_until_monotonic=self._limiter.cooldown_until_monotonic,
            )
