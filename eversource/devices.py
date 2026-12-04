"""Known devices, subtracted from the meter in 15-minute slots.

A devices/*.json document has a name and "readings" and/or "pattern" (see
devices/README.md). Readings count inside their window (missing = 0) and are
0 after it; the pattern covers the time before. Readings never claim more
than the meter recorded. A pattern-only device is tracked burst by burst
through the meter where there is one, else aligned to midnight.
{"source": ...} files are re-pulled and cached in place.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import shlex
import subprocess
import urllib.request

from .config import DEVICE_ROOT, Json
from .progress import emit

SLOTS_PER_BUCKET = {"quarter_hour": 1, "hourly": 4, "daily": 96}

_KEY_LEN = len("2026-01-01T00:00")


def parse_spec(spec: Json) -> Json:
    """Parse a device document; raises KeyError/TypeError/ValueError."""
    name = str(spec["name"])
    cycle = (
        [float(v) for v in spec["pattern"]["values_kwh"]] if "pattern" in spec else []
    )
    readings: dict[str, float] = {}
    ports: dict[str, dict[str, float]] = {}
    window: tuple[str, str] | None = None
    if "readings" in spec:
        raw = spec["readings"]
        window = (str(raw["start"])[:_KEY_LEN], str(raw["end"])[:_KEY_LEN])
        readings = {str(k)[:_KEY_LEN]: float(v) for k, v in raw["values_kwh"].items()}
        ports = {
            str(port): {str(k)[:_KEY_LEN]: float(v) for k, v in vals.items()}
            for port, vals in raw.get("ports", {}).items()
        }
    if not cycle and window is None:
        raise ValueError("device has neither a pattern nor readings")
    overlaps = spec.get("overlaps_with", [])
    return {
        "name": name,
        "cycle": cycle,
        "readings": readings,
        "window": window,
        "ports": ports,
        "fitted": {},
        "capped": {},
        "overlaps_with": [overlaps] if isinstance(overlaps, str) else list(overlaps),
    }


def load_devices() -> list[Json]:
    """Return the parsed device specs from devices/*.json."""
    devices: list[Json] = []
    for path in sorted(DEVICE_ROOT.glob("*.json")):
        try:
            spec = json.loads(path.read_text())
            if "source" in spec and not ({"pattern", "readings"} & set(spec)):
                continue
            devices.append(parse_spec(spec))
        except (KeyError, TypeError, ValueError) as error:
            emit(f"skipping device file {path.name}: {error}")
    return devices


def _fetch_device_source(source: str) -> Json:
    """Fetch a device document from a local path, ssh "host:path", or http(s) URL."""
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=5) as response:  # noqa: S310 -- http(s) only, checked above
            return json.loads(response.read())
    if source.startswith(("/", "~")):
        return json.loads(pathlib.Path(source).expanduser().read_text())
    host, _, path = source.partition(":")
    proc = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=3",
            host,
            "cat",
            shlex.quote(path),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise OSError(proc.stderr.strip() or f"ssh {host} exited {proc.returncode}")
    return json.loads(proc.stdout)


def refresh_device_sources() -> bool:
    """Re-pull remote sources, keeping the cache on failure; True if any changed."""
    changed = False
    for path in sorted(DEVICE_ROOT.glob("*.json")):
        try:
            spec = json.loads(path.read_text())
        except ValueError:
            continue
        source = spec.get("source")
        if not source:
            continue
        try:
            fetched = _fetch_device_source(source)
            parse_spec(fetched)
            text = json.dumps({"source": source, **fetched}, indent=2) + "\n"
        except Exception as error:  # noqa: BLE001 -- one bad source must not stop the rest
            emit(f"device source {path.name}: {error}")
            continue
        if text != path.read_text():
            path.write_text(text)
            changed = True
    return changed


# ------------------------------------------------------------ pattern fit --

# Slots a burst may drift from its predicted start.
FIT_SEARCH = 2


def _abs_slot(key: str) -> int:
    """A key's quarter-hour slot index on a continuous local-time axis."""
    day = dt.date.fromisoformat(key[:10]).toordinal()
    return day * 96 + (int(key[11:13]) * 60 + int(key[14:16])) // 15


def slot_kwh(device: Json, key: str) -> float:
    """One device's kWh in the quarter-hour slot starting at local time `key`."""
    cycle: list[float] = device["cycle"]
    window: tuple[str, str] | None = device["window"]
    if window is not None and key >= window[0]:
        if key >= window[1]:
            return 0.0
        if (cap := device.get("capped", {}).get(key)) is not None:
            return cap
        return device["readings"].get(key, 0.0)
    if window is None and (fit := device.get("fitted", {}).get(key)) is not None:
        return fit
    if not cycle:
        return 0.0
    return cycle[(int(key[11:13]) * 4 + int(key[14:16]) // 15) % len(cycle)]


def cap_to_meter(devices: list[Json], meter: dict[str, float]) -> None:
    """Scale measured devices down where together they exceed the meter.

    The meter is the whole house, so a reading above it is a bad sample (a
    counter reset read as a wrap); it can claim at most what was recorded.
    """
    measured = [device for device in devices if device["window"] is not None]
    for key, value in meter.items():
        claims = [
            (device, slot_kwh(device, key))
            for device in measured
            if device["window"][0] <= key < device["window"][1]
        ]
        total = sum(claim for _, claim in claims)
        if total <= max(value, 0.0):
            continue
        scale = max(value, 0.0) / total
        for device, claim in claims:
            if claim > 0:
                device["capped"][key] = round(claim * scale, 6)


def fit_patterns(devices: list[Json], meter: dict[str, float]) -> None:
    """Track pattern-only devices through the meter net of readings devices.

    Devices go one at a time, each claiming only what the previous left.
    """
    if not meter:
        return
    measured = [device for device in devices if device["window"] is not None]
    slots = {
        _abs_slot(key): (key, value - sum(slot_kwh(d, key) for d in measured))
        for key, value in meter.items()
    }
    order = sorted(slots)
    resid = _residuals(order, slots)
    for device in sorted(devices, key=lambda d: d["name"]):
        if device["window"] is not None or not device["cycle"]:
            continue
        device["fitted"] = fitted = _track_cycle(device["cycle"], order, slots, resid)
        for s, (key, value) in slots.items():
            slots[s] = (key, value - fitted[key])


def _residuals(
    order: list[int], slots: dict[int, tuple[str, float]]
) -> dict[int, float]:
    """Each slot's draw above the lower quartile of the surrounding ±1 hour."""
    values = [slots[s][1] for s in order]
    resid = {}
    for i, s in enumerate(order):
        lo, hi = max(0, i - 4), min(len(values), i + 5)
        base = sorted(values[lo:hi])[(hi - lo) // 4]
        resid[s] = max(0.0, values[i] - base)
    return resid


def _track_cycle(
    cycle: list[float],
    order: list[int],
    slots: dict[int, tuple[str, float]],
    resid: dict[int, float],
) -> dict[str, float]:
    """Per-slot kWh for one device's bursts; consumes its claims from resid."""
    period = len(cycle)
    lead = next((i for i in range(period) if cycle[i] > 0 and cycle[i - 1] == 0), 0)
    burst = [cycle[(lead + j) % period] for j in range(period)]
    while burst and burst[-1] == 0:
        burst.pop()
    fitted = {key: 0.0 for key, _ in slots.values()}
    if not sum(burst):
        return fitted
    slot_cap = 1.5 * max(burst)
    cycle_cap = 2.0 * sum(burst)
    expected = order[0]
    while expected <= order[-1]:
        best = min(
            range(expected - FIT_SEARCH, expected + FIT_SEARCH + 1),
            key=lambda c: sum(
                (resid.get(c + j, 0.0) - b) ** 2 for j, b in enumerate(burst)
            ),
        )
        # A spare slot each side: runs start mid-slot.
        span = range(best - 1, best + len(burst) + 1)
        take = [min(resid.get(s, 0.0), slot_cap) for s in span]
        trim = min(1.0, cycle_cap / sum(take)) if sum(take) > 0 else 0.0
        for s, amount in zip(span, take, strict=True):
            if (slot := slots.get(s)) is not None:
                key, value = slot
                claim = min(amount * trim, max(value - fitted[key], 0.0))
                fitted[key] = round(fitted[key] + claim, 6)
                resid[s] -= claim
        expected = best + period
    return fitted


def device_entry(
    device: Json,
    starts: list[str],
    res: str,
    rate_by_day: dict[str, float] | None,
    cutoff: str | None,
) -> Json:
    """Sum a device's slots into each bucket, stopping at the last meter read."""
    width = SLOTS_PER_BUCKET[res]
    cutoff_slot = (
        (int(cutoff[11:13]) * 60 + int(cutoff[14:16])) // 15 if cutoff else None
    )
    values = []
    for start in starts:
        day = start[:10]
        slot = (int(start[11:13]) * 60 + int(start[14:16])) // 15
        slots = width
        if cutoff_slot is not None and day == cutoff[:10]:
            slots = max(0, min(width, cutoff_slot - slot))
        total = sum(
            slot_kwh(device, f"{day}T{s // 4:02d}:{s % 4 * 15:02d}")
            for s in range(slot, slot + slots)
        )
        values.append(round(total, 6))
    entry: Json = {"name": device["name"], "starts": starts, "values": values}
    if rate_by_day:
        entry["costs"] = [
            round(value * rate, 5)
            if (rate := rate_by_day.get(start[:10])) is not None
            else None
            for start, value in zip(starts, values, strict=True)
        ]
    return entry


# ------------------------------------------------------------------ overlaps --

OVERLAP_TOLERANCE = 0.3


def _overlap_readings(device: Json, other: Json) -> Json | None:
    """A pseudo-device of the energy a port of `device` and `other` both metered."""
    if not device["ports"] or not device["window"] or not other["window"]:
        return None
    lo = max(device["window"][0], other["window"][0])
    hi = min(device["window"][1], other["window"][1])
    slots: dict[str, float] = {}
    for key, other_kwh in other["readings"].items():
        if other_kwh <= 0 or not lo <= key < hi:
            continue
        best = 0.0
        for port_values in device["ports"].values():
            port_kwh = port_values.get(key, 0.0)
            if port_kwh <= 0:
                continue
            if abs(port_kwh - other_kwh) <= OVERLAP_TOLERANCE * max(
                port_kwh, other_kwh
            ):
                best = max(best, min(port_kwh, other_kwh))
        if best:
            slots[key] = round(best, 6)
    if not slots:
        return None
    return {
        "name": f"{device['name']} ∩ {other['name']}",
        "cycle": [],
        "readings": slots,
        "window": (lo, hi),
    }


def overlap_entries(
    devices: list[Json],
    starts: list[str],
    res: str,
    rate_by_day: dict[str, float] | None,
    cutoff: str | None,
) -> list[Json]:
    """Bucketed overlap streams for every overlaps_with pair, named by the pair."""
    by_name = {device["name"]: device for device in devices}
    entries = []
    for device in devices:
        for other_name in device["overlaps_with"]:
            other = by_name.get(other_name)
            if other is None or other is device:
                continue
            pseudo = _overlap_readings(device, other)
            if pseudo is None:
                continue
            entry = device_entry(pseudo, starts, res, rate_by_day, cutoff)
            entry["names"] = [device["name"], other["name"]]
            entries.append(entry)
    return entries
