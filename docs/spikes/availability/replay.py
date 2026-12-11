"""Replay a fictional library day and print the P2 measurements. Python 3.10+."""

import json
from dataclasses import dataclass
from itertools import pairwise
from math import ceil
from typing import Any


ROOMS = 17
DAY_SECONDS = 24 * 60 * 60
POLL_SPACING = 6
CONFIRM_AFTER = 3
PERSISTENT_SLOTS = 100
ROOM_CAPACITY = 6
SLOT_MINUTES = 30

# Limits the replay must stay within (see the experiment README).
MAX_ROOM_GAP_S = 120  # every room is read again within two minutes
MAX_REQUESTS_PER_MINUTE = 20  # library requests in any rolling 60 s
ALERT_TARGET_S = 180  # QR-01: release to acceptance within three minutes
MIN_ALERTS_ON_TIME = 95  # out of PERSISTENT_SLOTS, at the baseline sink delay
BASELINE_SINK_DELAY_S = 5
SLOW_SINK_DELAY_S = 90


@dataclass(frozen=True)
class Slot:
    room: int
    day: int
    start: int  # minutes from midnight
    released: int  # simulated seconds from start of replay
    removed: int | None = None

    def visible(self, now: int) -> bool:
        return self.released <= now and (self.removed is None or now < self.removed)


@dataclass(frozen=True)
class Watch:
    day: int
    start: int
    end: int
    group: int

    def matches(self, slot: Slot) -> bool:
        return (
            self.day == slot.day
            and self.start <= slot.start
            and slot.start + SLOT_MINUTES <= self.end
            and self.group <= ROOM_CAPACITY
        )


def fixtures() -> tuple[list[Slot], list[Watch]]:
    slots = []
    watches = []
    for index in range(PERSISTENT_SLOTS):
        # Each group of 20 opens at a different point in the polling cycle.
        wave, period = divmod(index, 20)
        day = 2 + wave
        start = 8 * 60 + SLOT_MINUTES * period
        released = 601 + wave * 18_007
        slots.append(Slot(index % ROOMS, day, start, released))
        # Both students want this time, but only the group of four fits.
        watches.append(Watch(day, start, start + SLOT_MINUTES, 4))
        watches.append(Watch(day, start, start + SLOT_MINUTES, 8))

    # Room 1 is read at t=6. A second slot for watch 0 vanishes before t=9.
    slots.append(Slot(1, slots[0].day, slots[0].start, released=5, removed=8))
    return slots, watches


def peak_minute(requests: list[int]) -> int:
    """Largest request count in any interval (t-60, t]. Expects sorted timestamps."""
    first = peak = 0
    for last, timestamp in enumerate(requests):
        while requests[first] <= timestamp - 60:
            first += 1
        peak = max(peak, last - first + 1)
    return peak


def delivery_metrics(confirmation_delays: list[int], sink_delay: int) -> dict[str, int]:
    delays = sorted(delay + sink_delay for delay in confirmation_delays)
    return {
        "assumed_sink_delay_s": sink_delay,
        "within_180s": sum(delay <= ALERT_TARGET_S for delay in delays),
        "p95_s": delays[ceil(0.95 * len(delays)) - 1],
        "max_s": delays[-1],
    }


def check_alerts(sent: set[tuple[int, int]], confirmed_delays: list[int], suppressed: int) -> None:
    """Fail if the replay alerted the wrong watches, twice, or missed the stale slot."""
    expected_pairs = {(2 * slot_id, slot_id) for slot_id in range(PERSISTENT_SLOTS)}
    if sent != expected_pairs:
        raise AssertionError(
            f"Missing alerts: {expected_pairs - sent}. "
            f"Unexpected alerts: {sent - expected_pairs}."
        )
    if len(confirmed_delays) != len(sent):
        raise AssertionError("A watch received more than one alert for the same slot")
    if suppressed != 1:
        raise AssertionError(f"Expected one stale match at confirmation, found {suppressed}")


def check_limits(max_gap: int, peak: int, baseline: dict[str, int], total: int) -> None:
    """Fail if the reader broke the polling, rate or delivery limits."""
    if max_gap > MAX_ROOM_GAP_S:
        raise AssertionError(
            f"A room went {max_gap} seconds between reads (limit {MAX_ROOM_GAP_S})"
        )
    if peak > MAX_REQUESTS_PER_MINUTE:
        raise AssertionError(
            f"Sent {peak} requests in one rolling minute (limit {MAX_REQUESTS_PER_MINUTE})"
        )
    on_time = baseline["within_180s"]
    if on_time < MIN_ALERTS_ON_TIME:
        raise AssertionError(
            f"Only {on_time} of {total} alerts arrived within {ALERT_TARGET_S} seconds"
        )


def simulate() -> dict[str, Any]:
    slots, watches = fixtures()
    by_room: list[list[tuple[int, Slot]]] = [[] for _ in range(ROOMS)]
    for slot_id, slot in enumerate(slots):
        by_room[slot.room].append((slot_id, slot))

    requests: list[int] = []
    polls: list[list[int]] = [[] for _ in range(ROOMS)]
    sent: set[tuple[int, int]] = set()  # In-memory (watch, slot) keys for this experiment.
    confirmed_delays: list[int] = []
    rechecks = suppressed = 0
    for poll_time in range(0, DAY_SECONDS, POLL_SPACING):
        room = poll_time // POLL_SPACING % ROOMS
        requests.append(poll_time)
        polls[room].append(poll_time)
        candidates = []
        for slot_id, slot in by_room[room]:
            if not slot.visible(poll_time):
                continue
            for watch_id, watch in enumerate(watches):
                pair = (watch_id, slot_id)
                if pair not in sent and watch.matches(slot):
                    candidates.append(pair)
        if candidates:
            # A single confirmation reads this room for every candidate pair.
            confirm_time = poll_time + CONFIRM_AFTER
            requests.append(confirm_time)
            rechecks += 1
            for watch_id, slot_id in candidates:
                slot = slots[slot_id]
                if slot.visible(confirm_time):
                    confirmed_delays.append(confirm_time - slot.released)
                    sent.add((watch_id, slot_id))
                else:
                    suppressed += 1

    check_alerts(sent, confirmed_delays, suppressed)
    max_gap = max(
        later - earlier for room_polls in polls for earlier, later in pairwise(room_polls)
    )
    peak = peak_minute(requests)
    baseline = delivery_metrics(confirmed_delays, BASELINE_SINK_DELAY_S)
    check_limits(max_gap, peak, baseline, len(confirmed_delays))
    return {
        "simulated_hours": DAY_SECONDS // 3600,
        "rooms": ROOMS,
        "active_watches": len(watches),
        "persistent_releases": PERSISTENT_SLOTS,
        "stale_candidates_suppressed": suppressed,
        "unique_watch_slot_alerts": len(sent),
        "room_polls": sum(map(len, polls)),
        "shared_confirmation_reads": rechecks,
        "max_per_room_poll_gap_s": max_gap,
        "peak_library_requests_in_rolling_60s": peak,
        "baseline": baseline,
        "slow_sink": delivery_metrics(confirmed_delays, SLOW_SINK_DELAY_S),
    }


if __name__ == "__main__":
    print(json.dumps(simulate(), indent=2))
