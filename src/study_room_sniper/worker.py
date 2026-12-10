"""Schedule one availability worker for a shared Study Room Sniper database."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re
import sqlite3
import time


@dataclass(frozen=True)
class OpenWindow:
    start: datetime
    end: datetime


def _parse_boundary(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
        r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-5][0-9])?",
        value,
    ):
        raise ValueError("Opening window dates must be ISO timestamps with an offset")
    # Older Python versions require an explicit offset for UTC timestamps.
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Opening window dates must include an offset")
    return parsed.astimezone(timezone.utc)


def parse_open_windows(values: object) -> tuple[OpenWindow, ...]:
    if not isinstance(values, list) or not values:
        raise ValueError("open_windows must list the library's dated opening intervals")
    windows: list[OpenWindow] = []
    for value in values:
        if not isinstance(value, dict) or set(value) != {"opens", "closes"}:
            raise ValueError("Each opening interval requires opens and closes timestamps")
        window = OpenWindow(_parse_boundary(value["opens"]), _parse_boundary(value["closes"]))
        if window.start >= window.end:
            raise ValueError("An opening interval must close after it opens")
        windows.append(window)
    windows.sort(key=lambda window: window.start)
    if any(next_window.start < window.end for window, next_window in zip(windows, windows[1:])):
        raise ValueError("Opening intervals must not overlap")
    return tuple(windows)


def is_open(windows: Sequence[OpenWindow], now: datetime) -> bool:
    return any(window.start <= now < window.end for window in windows)


@dataclass(frozen=True)
class RequestCheckpoint:
    """Carry the last rolling minute and upstream cooldown into a new worker."""

    path: Path

    def remaining(self, now: datetime) -> float:
        try:
            deadline = _parse_boundary(self.path.read_text(encoding="ascii"))
        except FileNotFoundError:
            return 0.0
        return max(0.0, (deadline - now).total_seconds())

    def defer_restart(self, now: datetime, seconds: float) -> None:
        if seconds <= self.remaining(now):
            return
        deadline = (now + timedelta(seconds=seconds)).isoformat()
        temporary = self.path.with_name(f"{self.path.name}.tmp")
        temporary.write_text(deadline, encoding="ascii")
        temporary.replace(self.path)


@contextmanager
def worker_lock(database: str) -> Iterator[RequestCheckpoint]:
    """Hold a separate SQLite lock so the web app can continue writing watches."""
    if database == ":memory:":
        raise ValueError("The live worker requires a shared on-disk database")
    database_path = Path(database).expanduser().resolve()
    lock_path = database_path.with_name(f"{database_path.name}.worker-lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(lock_path, timeout=0, isolation_level=None)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise RuntimeError("An availability worker is already using this database") from exc
            raise
        try:
            yield RequestCheckpoint(database_path.with_name(f"{database_path.name}.worker-backoff"))
        finally:
            lock.rollback()


def run_worker(
    cycle: Callable[[], float | int | None],
    windows: Sequence[OpenWindow],
    interval_seconds: int,
    *,
    once: bool,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Run one cycle or poll through the supplied opening intervals."""
    if once:
        if not is_open(windows, clock()):
            raise ValueError("The library is outside the configured opening intervals")
        cycle()
        return

    for window in windows:
        while (now := clock()) < window.end:
            if now < window.start:
                # Recheck the wall clock to account for system time adjustments.
                sleep(min(60.0, (window.start - now).total_seconds()))
                continue
            started = monotonic()
            deferred = cycle()
            until_close = (window.end - clock()).total_seconds()
            if (
                isinstance(deferred, (int, float))
                and not isinstance(deferred, bool)
                and math.isfinite(deferred)
                and deferred > 0
            ):
                if until_close > 0:
                    sleep(min(float(deferred), until_close))
                continue
            delay = interval_seconds - (monotonic() - started)
            if delay > 0 and until_close > 0:
                sleep(min(delay, until_close))
