#!/usr/bin/env python3
"""Record this Mac's wall power draw and publish it as a dashboard device.

Stdlib only (runs on /usr/bin/python3); Apple Silicon (reads
AppleSmartBattery's PowerTelemetryData). Meant to run forever under launchd —
see install_mac_power_agent.sh.

Every SAMPLE_SECONDS it samples the instantaneous wall input power
(SystemPowerIn + AdapterEfficiencyLoss, mW — 0 whenever on battery, which is
correct: the wall sees nothing) and appends to monthly CSVs under --state-dir:

    samples/YYYY-MM.csv: timestamp,elapsed_s,wall_w,battery_mah,battery_mv

The process is frozen while the Mac sleeps, so a gap in the samples is the
sleep record, and asleep the Mac draws nothing from the wall — except to
charge. So each gap's battery charge gain (mAh × voltage, over
CHARGE_EFFICIENCY) is logged to

    sleep-charge.csv: gap_start,gap_end,wall_wh,charge_start

with charge_start the moment AC was attached (from `pmset -g log`), and is
placed from there at SLEEP_CHARGE_W until used up (or across the rest of the
gap if it doesn't fit).

Every PUBLISH_SECONDS it rewrites --device-out with the dashboard's device
document (see devices/README.md in this repo): actual kWh per 15-minute slot
from the first sample until now — sleep included, so the dashboard reads
missing slots as zero — plus the trailing PATTERN_DAYS-day average as the
fallback pattern before the readings start.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import json
import pathlib
import plistlib
import re
import subprocess
import time

SAMPLE_SECONDS = 30
PUBLISH_SECONDS = 15 * 60
PATTERN_DAYS = 14  # averaging window for the fallback pattern
CHARGE_EFFICIENCY = 0.85  # wall Wh per battery Wh gained while asleep
SLEEP_CHARGE_W = 30.0  # assumed wall draw while charging asleep
SLOT = dt.timedelta(minutes=15)
CHARGE_HEADER = "gap_start,gap_end,wall_wh,charge_start"

# A `pmset -g log` line naming the power source: "2026-11-30 10:18:24 -0500
# Sleep ... Using Batt (Charge:1%)", "... Using AC(Charge: 4)", "Using BATT".
POWER_SOURCE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}) [^\n]*Using (AC|Batt|BATT)\b",
    re.MULTILINE,
)


def battery_state() -> tuple[float, float | None, float | None]:
    """Return (wall_w, battery_mah, battery_mv) from IORegistry."""
    out = subprocess.run(
        ["ioreg", "-arn", "AppleSmartBattery"],
        capture_output=True,
        timeout=10,
        check=True,
    ).stdout
    info = plistlib.loads(out)[0]
    telemetry = info.get("PowerTelemetryData", {})
    wall_mw = telemetry.get("SystemPowerIn", 0) + telemetry.get(
        "AdapterEfficiencyLoss", 0
    )
    mah = info.get("BatteryData", {}).get("AppleRawCurrentCapacity")
    return wall_mw / 1000.0, mah, info.get("Voltage")


def charge_start(gap_start: dt.datetime, gap_end: dt.datetime) -> dt.datetime:
    """When AC was attached during a sleep gap, per `pmset -g log`.

    The first AC mention after the gap's last battery one; gap_start if the
    gap has no battery mentions or the log can't be read.
    """
    log = ""  # unreadable: the gap start is a fine fallback
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        log = subprocess.run(
            ["pmset", "-g", "log"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            check=False,
        ).stdout
    attach, on_batt = gap_start, False
    for match in POWER_SOURCE.finditer(log):
        ts = dt.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S %z")
        if ts > gap_end:
            break
        if ts < gap_start:
            continue
        if match.group(2) != "AC":
            attach, on_batt = ts, True
        elif on_batt:
            attach, on_batt = ts, False
    return attach


def slot_start(ts: dt.datetime) -> dt.datetime:
    """Return the start of the slot containing `ts`."""
    return ts.replace(minute=ts.minute - ts.minute % 15, second=0, microsecond=0)


def slot_key(ts: dt.datetime) -> str:
    """Return the key of the slot containing `ts`."""
    return f"{slot_start(ts):%Y-%m-%dT%H:%M}"


def append_row(path: pathlib.Path, header: str, row: str) -> None:
    """Append a CSV row, writing the header first on a new file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a") as fh:
        if new:
            fh.write(header + "\n")
        fh.write(row + "\n")


# ------------------------------------------------------------- aggregation --


def spread(
    joules: dict[str, float], a: dt.datetime, b: dt.datetime, total_j: float
) -> None:
    """Add `total_j` to `joules`, spread uniformly over [a, b)."""
    span = (b - a).total_seconds()
    if span <= 0:
        joules[slot_key(a)] = joules.get(slot_key(a), 0.0) + total_j
        return
    cur = slot_start(a)
    while cur < b:
        part = (min(cur + SLOT, b) - max(cur, a)).total_seconds() / span
        joules[slot_key(cur)] = joules.get(slot_key(cur), 0.0) + total_j * part
        cur += SLOT


def load_slot_kwh(state_dir: pathlib.Path) -> tuple[dict[str, float], str]:
    """Return ({slot key: kWh}, first sample's slot key) from the CSVs."""
    joules: dict[str, float] = {}
    first = ""
    for path in sorted((state_dir / "samples").glob("*.csv")):
        with path.open() as fh:
            for row in csv.DictReader(fh):
                key = slot_key(dt.datetime.fromisoformat(row["timestamp"]))
                first = first or key
                energy = float(row["wall_w"]) * float(row["elapsed_s"])
                joules[key] = joules.get(key, 0.0) + energy

    charge_log = state_dir / "sleep-charge.csv"
    if charge_log.exists():
        with charge_log.open() as fh:
            for row in csv.DictReader(fh):
                wh = float(row["wall_wh"])
                start = dt.datetime.fromisoformat(
                    row.get("charge_start") or row["gap_start"]
                )
                end = min(
                    start + dt.timedelta(hours=wh / SLEEP_CHARGE_W),
                    dt.datetime.fromisoformat(row["gap_end"]),
                )
                spread(joules, start, end, wh * 3600.0)

    kwh = {k: round(j / 3.6e6, 6) for k, j in sorted(joules.items())}
    return {k: v for k, v in kwh.items() if v > 0}, first


def average_pattern(kwh: dict[str, float], end_day: dt.date) -> list[float]:
    """Mean kWh per midnight-aligned slot over the PATTERN_DAYS trailing days."""
    days = {f"{end_day - dt.timedelta(days=n + 1)}" for n in range(PATTERN_DAYS)}
    totals = [0.0] * 96
    for key, value in kwh.items():
        if key[:10] in days:
            totals[int(key[11:13]) * 4 + int(key[14:16]) // 15] += value
    return [round(t / PATTERN_DAYS, 6) for t in totals]


def publish(state_dir: pathlib.Path, device_out: pathlib.Path, name: str) -> None:
    """Write the device document the dashboard reads, covering until now."""
    kwh, start = load_slot_kwh(state_dir)
    if not start:
        return
    now = dt.datetime.now().astimezone()
    doc = {
        "name": name,
        "readings": {
            "start": start,
            "end": f"{now:%Y-%m-%dT%H:%M}",
            "values_kwh": kwh,
        },
        "pattern": {"values_kwh": average_pattern(kwh, now.date())},
    }
    device_out.parent.mkdir(parents=True, exist_ok=True)
    device_out.write_text(json.dumps(doc, indent=2) + "\n")


# ------------------------------------------------------------------- loop ---


def main() -> None:
    """Sample wall power forever, publishing every so often."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="Mac", help="device name in the dashboard")
    parser.add_argument(
        "--device-out",
        required=True,
        type=pathlib.Path,
        help="device JSON to publish (a devices/*.json points at it)",
    )
    parser.add_argument(
        "--state-dir",
        type=pathlib.Path,
        default=pathlib.Path.home() / ".local/share/energy-dashboard/mac-power",
        help="where the sample CSVs accumulate",
    )
    args = parser.parse_args()

    prev_t = time.time()
    _, prev_mah, prev_mv = battery_state()
    last_publish = 0.0

    while True:
        time.sleep(SAMPLE_SECONDS)
        now = time.time()
        elapsed = now - prev_t
        try:
            wall_w, mah, mv = battery_state()
        except Exception:  # noqa: BLE001 -- a failed sample is skipped, not fatal
            prev_t = now
            continue

        ts = dt.datetime.fromtimestamp(now).astimezone()
        if elapsed <= SAMPLE_SECONDS * 4:
            append_row(
                args.state_dir / "samples" / f"{ts:%Y-%m}.csv",
                "timestamp,elapsed_s,wall_w,battery_mah,battery_mv",
                f"{ts.isoformat(timespec='seconds')},{elapsed:.1f},{wall_w:.2f},"
                f"{'' if mah is None else mah},{'' if mv is None else mv}",
            )
        elif None not in (prev_mah, prev_mv, mah, mv) and mah > prev_mah:
            # Slept, and charged meanwhile: that came from the wall.
            wh = (mah - prev_mah) * (prev_mv + mv) / 2e6 / CHARGE_EFFICIENCY
            gap_start = dt.datetime.fromtimestamp(prev_t).astimezone()
            append_row(
                args.state_dir / "sleep-charge.csv",
                CHARGE_HEADER,
                ",".join(
                    [
                        gap_start.isoformat(timespec="seconds"),
                        ts.isoformat(timespec="seconds"),
                        f"{wh:.2f}",
                        charge_start(gap_start, ts).isoformat(timespec="seconds"),
                    ]
                ),
            )
        prev_t, prev_mah, prev_mv = now, mah, mv

        if now - last_publish >= PUBLISH_SECONDS:
            # Recording continues whatever goes wrong; the next publish retries.
            with contextlib.suppress(Exception):
                publish(args.state_dir, args.device_out, args.name)
            last_publish = now


if __name__ == "__main__":
    main()
