# Known devices

One JSON file per device. The dashboard can virtually subtract each device's
usage — and its cost, at the billing period's effective rate — from what the
meter recorded.

Device files are **gitignored** (they describe your home and may embed private
hostnames); this README documents the format.

## Document format

```json
{
  "name": "Garage freezer",
  "readings": {
    "start": "2026-05-04T16:00",
    "end": "2026-11-01T20:45",
    "values_kwh": { "2026-11-01T16:00": 0.0123, "2026-11-01T16:15": 0.0119 }
  },
  "pattern": { "values_kwh": [0.01, 0.02] }
}
```

At least one of `readings` / `pattern` must be present:

- **`readings`** — the device's *actual metered usage*: kWh per 15-minute slot,
  keyed by the slot's local start time (`YYYY-MM-DDTHH:MM`). Slots where the
  device drew nothing may be omitted — inside the `start`/`end` coverage
  window, a missing slot means zero. After `end` the device counts as off:
  its publisher is asleep, away or unreachable, and once awake it republishes
  and extends the window. The meter caps them: in a slot where the measured
  devices together exceed what the meter recorded (a bad sample), they are
  scaled down to it.
- **`pattern`** — a *repeating estimate*, kWh per 15-minute slot aligned to
  local midnight: a 96-entry list describes one full day; a hand-written
  `[0.01, 0.02]` describes a half-hour cycle. With readings, it only covers
  the time before `start`. Without readings it repeats indefinitely, and
  where 15-minute meter reads exist the cycle is tracked burst by burst
  against them (once every device with readings has been taken out of the
  meter, and each tracked device only claims what the previous one left), so
  it is subtracted when the appliance actually ran.

A minimal hand-written device is just:

```json
{ "name": "Fridge", "pattern": { "values_kwh": [0.001, 0, 0, 0.012] } }
```

## Overlapping devices (double-count protection)

When one metered device sometimes powers another (a laptop charging from a
metered charging station), excluding both would subtract that energy twice.
The powering device can carry a per-port breakdown and name the devices that
may draw through it:

```json
{
  "name": "Charging station",
  "overlaps_with": ["My MacBook"],
  "readings": {
    "start": "…", "end": "…",
    "values_kwh": { "…": 0.01 },
    "ports": { "USB-C 1": { "…": 0.0075 }, "USB-A": { "…": 0.0025 } }
  }
}
```

For each 15-minute slot both devices cover, a port whose energy matches the
other device's reading (within 30%, to absorb sampling skew and conversion
loss) is treated as the same energy metered twice; the dashboard subtracts it
once when both devices are subtracted. Slots where the laptop charged from a
different outlet match no port, so both subtract in full.

## Remote sources (self-measuring devices)

A file may instead point at a machine that measures itself and publishes the
document above:

```json
{ "source": "myserver:/var/lib/power/device.json" }
```

`source` is a local path, an ssh `host:path`, or an `http(s)://` URL. The
dashboard re-pulls
every source each time the page is opened and writes the fetched document back
into this file, so it doubles as a cache — an unreachable source (host asleep,
network down) keeps serving the last successful fetch.

## Recording this Mac

`scripts/mac_power_recorder.py` turns the Mac it runs on into such a device
(Apple Silicon): it samples the wall input power from the battery telemetry,
estimates charging that happened while asleep from the battery charge delta,
and publishes a device document. Install it as a launchd agent with:

```sh
scripts/install_mac_power_agent.sh "My MacBook" macbook.json
```

The agent keeps its samples and the published document under
`~/.local/share/energy-dashboard/mac-power/` (launchd agents can't write to
`~/Documents`), and `devices/macbook.json` here becomes a `source` pointer to
it. When the dashboard runs on another machine, also run

```sh
scripts/install_mac_power_push.sh user@server:/path/devices/macbook.json
```

which copies the document there with `scp` every 15 minutes.
