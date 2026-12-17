"""Runs of the household's known big appliances, read off the meter's shape.

The meter only sees the whole house, but three loads here are recognisable:

- Dishwasher (heavy / heat-dry cycle): 3 to 4¼ hours near 0.5-0.7 kW with a
  heating bump to ~1 kW.
- Space heater and window AC: a steady 0.5-0.9 kW. They draw too alike to
  tell apart by wattage, so the month decides (see steady_load_name).
- Space heater on a high setting: outside summer, a run that wanders or sits
  higher (up to ~1.4 kW).

Two passes find them.

1. Runs: 15-minute reads at or above RUN_KW for an hour or more, named by
   length, level and season. A run still going at the newest read has no
   length yet, and length is what tells a dishwasher from the heater (a
   dishwasher's first hours look like the heater), so it stays unnamed until
   it outlasts the longest dishwasher cycle or later reads show its end.

2. Thermostat sessions: once the room is warm, the heater (or AC) only tops
   it up — on for 10 minutes to an hour, off for half an hour to an hour,
   often all day. Each burst is too short to be a run, but they keep coming
   back. On the house net of measured devices (so the fridge's own cycling is
   out), bursts above the idle floor that are at most CYCLE_GAP apart chain
   into one session, gaps included. A chain counts if it has CYCLE_MIN_BURSTS
   bursts with one reaching CYCLE_PEAK_KW, or holds a heater/AC run. Once the
   room is warm the heater can rest for a couple of hours (overnight, after a
   day of heating), so sessions at most BRIDGE_GAP apart join into one.
   Anything bigger than the heater, a dishwasher run, or a not-yet-named run
   breaks a chain and keeps sessions apart.

These are guesses from shape, not measurements; anything that does not match
is left unnamed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median, quantiles
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Json

STEP = timedelta(minutes=15)

# Runs, on the whole-house meter (kW).
RUN_KW = 0.42  # the house is "running something big" at or above this
MIN_SLOTS = 4  # an hour
STEADY_KW = (0.5, 0.9)
HEATER_MAX_KW = 1.45  # median of a run with the heater on a high setting
HEATER_PEAK_KW = 1.8  # a read above this is something bigger than the heater
SUMMER = (6, 7, 8)
DISHWASHER_HOURS = (3.0, 4.25)
DISHWASHER_KW = (0.48, 0.68)
DISHWASHER_BUMP_KW = 0.85

# Thermostat sessions, on the house net of measured devices (kW above idle).
BURST_KW = 0.15  # something drew for part of the slot
IDLE_SPAN = 48  # slots either side (12 h) whose lowest read is the idle floor
CYCLE_GAP = 6  # off slots (1½ h) at most between bursts of one session
CYCLE_MIN_BURSTS = 3
CYCLE_PEAK_KW = 0.3  # one burst must reach this: the heater for half a slot
BRIDGE_GAP = 12  # off slots (3 h) at most between two sessions that join

STEADY_BY_MONTH = {
    **dict.fromkeys((6, 7, 8), "window AC"),
    **dict.fromkeys((10, 11, 12, 1, 2, 3, 4), "space heater"),
    **dict.fromkeys((5, 9), "space heater or window AC"),
}
THERMOSTAT = set(STEADY_BY_MONTH.values())  # names a session can take

Span = tuple[int, int]  # slot indexes, end exclusive


def steady_load_name(month: int) -> str:
    """What a steady 0.5-0.9 kW load most likely is in this month."""
    return STEADY_BY_MONTH[month]


def _name(kws: list[float], month: int, *, ended: bool = True) -> str | None:
    hours, mid = len(kws) / 4, median(kws)
    if not ended and hours <= DISHWASHER_HOURS[1]:
        return None  # could still turn out to be a dishwasher cycle
    if (
        DISHWASHER_HOURS[0] <= hours <= DISHWASHER_HOURS[1]
        and DISHWASHER_KW[0] <= mid <= DISHWASHER_KW[1]
        and max(kws) >= DISHWASHER_BUMP_KW
    ):
        return "dishwasher"
    low, _, high = quantiles(kws, n=4)
    if STEADY_KW[0] <= mid <= STEADY_KW[1] and low >= 0.8 * mid and high <= 1.25 * mid:
        return steady_load_name(month)
    if (
        month not in SUMMER
        and STEADY_KW[0] <= mid <= HEATER_MAX_KW
        and max(kws) <= HEATER_PEAK_KW
    ):
        return "space heater"
    return None


def _contiguous(times: list[datetime], flags: list[bool]) -> list[Span]:
    """Spans of consecutive flagged slots with no missing read between them."""
    spans: list[Span] = []
    for k, flag in enumerate(flags):
        if not flag:
            continue
        if spans and spans[-1][1] == k and times[k] - times[k - 1] == STEP:
            spans[-1] = (spans[-1][0], k + 1)
        else:
            spans.append((k, k + 1))
    return spans


def _runs(times: list[datetime], kws: list[float]) -> list[tuple[Span, str | None]]:
    """Runs of an hour or more at or above RUN_KW, with their names."""
    return [
        ((i, j), _name(kws[i:j], times[i].month, ended=j < len(kws)))
        for i, j in _contiguous(times, [kw >= RUN_KW for kw in kws])
        if j - i >= MIN_SLOTS
    ]


def _link(
    times: list[datetime], groups: list[list[Span]], blocked: list[bool], max_off: int
) -> list[list[Span]]:
    """Join consecutive groups of bursts at most `max_off` idle slots apart."""
    linked: list[list[Span]] = []
    for group in groups:
        if linked:
            end, start = linked[-1][-1][1], group[0][0]
            off = (times[start] - times[end - 1]) // STEP - 1
            if off <= max_off and not any(blocked[end:start]):
                linked[-1] += group
                continue
        linked.append(list(group))
    return linked


def _sessions(
    times: list[datetime],
    kws: list[float],
    above: list[float],
    runs: list[tuple[Span, str | None]],
) -> list[tuple[list[Span], str]]:
    """Thermostat sessions as (their bursts, name)."""
    blocked = [kw > HEATER_PEAK_KW for kw in kws]
    for (i, j), name in runs:
        if name not in THERMOSTAT:
            blocked[i:j] = [True] * (j - i)
    bursts = _contiguous(
        times, [a >= BURST_KW and not b for a, b in zip(above, blocked, strict=True)]
    )

    def held(chain: list[Span]) -> set[str]:
        first, last = chain[0][0], chain[-1][1]
        return {n for (i, j), n in runs if n in THERMOSTAT and i < last and j > first}

    chains = [
        chain
        for chain in _link(times, [[b] for b in bursts], blocked, CYCLE_GAP)
        if held(chain)
        or (
            len(chain) >= CYCLE_MIN_BURSTS
            and max(above[chain[0][0] : chain[-1][1]]) >= CYCLE_PEAK_KW
        )
    ]
    sessions = []
    for chain in _link(times, chains, blocked, BRIDGE_GAP):
        month = times[chain[0][0]].month
        name = (
            "space heater" if "space heater" in held(chain) else steady_load_name(month)
        )
        sessions.append((chain, name))
    return sessions


def _load(times: list[datetime], span: Span, name: str, kwh: float) -> Json:
    i, j = span
    return {
        "name": name,
        "start": f"{times[i]:%Y-%m-%dT%H:%M}",
        "end": f"{times[j - 1] + STEP:%Y-%m-%dT%H:%M}",
        "kwh": round(kwh, 2),
    }


def detect_loads(
    meter: dict[str, float], devices: dict[str, float] | None = None
) -> list[Json]:
    """Named appliance runs from {"YYYY-MM-DDTHH:MM": kWh per 15-min slot}.

    `devices` is what the measured and tracked devices drew per slot (same
    keys, kWh); thermostat sessions are read off the meter net of it.

    Each run is {"name", "start", "end" (local wall time, end exclusive),
    "kwh"}; kwh is what the run drew above the idle level around it.
    """
    devices = devices or {}
    keys = sorted(meter, key=datetime.fromisoformat)
    times = [datetime.fromisoformat(key) for key in keys]
    kws = [meter[key] * 4 for key in keys]
    rest = [max(0.0, meter[key] - devices.get(key, 0.0)) * 4 for key in keys]
    floor = [
        min(rest[max(0, k - IDLE_SPAN) : k + IDLE_SPAN + 1]) for k in range(len(rest))
    ]
    above = [r - f for r, f in zip(rest, floor, strict=True)]

    runs = _runs(times, kws)
    loads = []
    covered: list[Span] = []
    for bursts, name in _sessions(times, kws, above, runs):
        span = (bursts[0][0], bursts[-1][1])
        kwh = sum(above[k] for i, j in bursts for k in range(i, j)) / 4
        loads.append(_load(times, span, name, kwh))
        covered.append(span)
    for (i, j), name in runs:
        if name and not any(a < j and b > i for a, b in covered):
            idle = min(kws[max(0, i - 2) : i] + kws[j : j + 2], default=0.0)
            loads.append(
                _load(times, (i, j), name, sum(kw - idle for kw in kws[i:j]) / 4)
            )
    return sorted(loads, key=lambda load: load["start"])
