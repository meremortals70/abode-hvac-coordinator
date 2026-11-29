"""Seed the room's network on its own recorded behaviour, and measure it.

The network is a mathematical model of the room with feedback: every input
that acts on the room goes in, the room's next state comes out, and the
recorded responses are what it learns from. This script is the seed — the
starting point before it runs beside the plan — and the measurement that says
whether that starting point is worth running at all.

Nothing about the shape is chosen by hand: every channel the room and the
weather publish is an input, and the hidden width is the one with the lowest
error on a slice of the training days held back for that choice.

Two baselines, because "better" means better than something:

- **unchanged** — the room does not move in five minutes;
- **the grey box** — the stored mathematical model's own five-minute response.

The grey-box baseline needs the rate the unit ran at, and the recorder keeps the
setpoint rather than the rate, so that comparison is reported as unavailable
unless a rate can be recovered. It is not faked with a guess.

Usage:  python3 tests/sim/train_network.py <diagnostics.json> <csv-dir> <holdout>
"""

from __future__ import annotations

import glob
import json
import math
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load
from tests.sim import house_history as hh
from tests.sim import train_history as th

hci = load("hci")
network = load("model.network")

STEP = timedelta(minutes=5)
WIDTHS = (4, 8, 16)


def channels(history: hh.RoomHistory) -> list[str]:
    """The same channels the live network reads, in the same order [4.9]."""
    return list(network.channel_names(len(history.openings), len(history.interior_openings)))


def features(history: hh.RoomHistory, when: datetime) -> tuple[list[float], list[float]] | None:
    """All the inputs at one moment, and the room five minutes later."""
    reading = history.room_temperature.at(when, 600.0).value
    rh = history.room_humidity.at(when, 600.0).value
    later = history.room_temperature.at(when + STEP, 600.0).value
    later_rh = history.room_humidity.at(when + STEP, 600.0).value
    outdoor = history.outdoor_temperature.at(when, 3 * 3600.0).value
    outdoor_rh = history.outdoor_humidity.at(when, 3 * 3600.0).value
    if None in (reading, rh, later, later_rh, outdoor, outdoor_rh):
        return None
    unit = history.units.at(when)
    mode = unit.mode if unit is not None else "off"
    solar = (history.solar.at(when, 900.0).value if history.solar is not None else 0.0) or 0.0
    presence = (history.presence.at(when, 900.0).value if history.presence is not None else 1.0)
    e = hci.vapour_pressure(reading, rh)
    hour = when.hour + when.minute / 60.0
    values = {
        "room_temperature_c": reading,
        "room_humidity_rh": rh,
        "room_vapour_pressure_hpa": e,
        "room_presence": 1.0 if presence else 0.0,
        "outdoor_temperature_c": outdoor,
        "outdoor_humidity_rh": outdoor_rh,
        "outdoor_wind_ms": (history.wind.at(when, 3 * 3600.0).value
                            if history.wind is not None else 0.0) or 0.0,
        "sun_on_glass": 1.0 if solar > 50.0 else 0.0,
        # the export carries no clear-sky share, no controller rate and no
        # mass: those are zero here and the live cycle supplies them [4.9]
        "sun_strength": 0.0,
        "hour_sin": math.sin(2 * math.pi * hour / 24.0),
        "hour_cos": math.cos(2 * math.pi * hour / 24.0),
        "unit_running": 1.0 if mode in ("cool", "heat", "dry") else 0.0,
        "unit_cool": 1.0 if mode == "cool" else 0.0,
        "unit_dry": 1.0 if mode == "dry" else 0.0,
        "unit_heat": 1.0 if mode == "heat" else 0.0,
        "unit_fan": 1.0 if mode == "fan_only" else 0.0,
        "unit_rate_c_per_h": 0.0,
        "mass_c": 0.0,
    }
    for i, series in enumerate(history.openings):
        values[f"room_opening_{i}"] = 1.0 if series.at(when, 900.0).value else 0.0
    for i, series in enumerate(history.interior_openings):
        values[f"room_interior_opening_{i}"] = 1.0 if series.at(when, 900.0).value else 0.0
    names = channels(history)
    return [values[name] for name in names], [later, hci.vapour_pressure(later, later_rh)]


def transitions(history: hh.RoomHistory, start: datetime, end: datetime) -> list[tuple[list[float], list[float]]]:
    out: list[tuple[list[float], list[float]]] = []
    when = start
    while when + STEP <= end:
        built = features(history, when)
        if built is not None:
            out.append(built)
        when += STEP
    return out


def mean_error(samples: list[tuple[list[float], list[float]]], predict: Any) -> tuple[float, float]:
    if not samples:
        return float("nan"), float("nan")
    total_t = total_e = 0.0
    for x, y in samples:
        predicted = predict(x)
        total_t += abs(predicted[0] - y[0])
        total_e += abs(predicted[1] - y[1])
    return total_t / len(samples), total_e / len(samples)


def choose_width(train: list[tuple[list[float], list[float]]], inputs: int) -> tuple[int, dict[int, float]]:
    """The width with the lowest error on a held-back slice of the train days."""
    cut = int(len(train) * 0.8)
    fitting, checking = train[:cut], train[cut:]
    scores: dict[int, float] = {}
    for width in WIDTHS:
        net = network.Network.of(inputs, width, 2)
        net.train(fitting, epochs=120)
        scores[width] = mean_error(checking, net.predict)[0]
    best = min(scores, key=lambda w: scores[w])
    return best, scores


def grey_box_error(rm: Any, history: hh.RoomHistory, samples: list[tuple[list[float], list[float]]],
                   whens: list[datetime]) -> tuple[float, float]:
    """The stored model's own five-minute response, where a rate is known.

    The recorder keeps the setpoint, not the rate, so this returns NaN unless
    every transition has a rate it can use — and it says so rather than
    inventing one."""
    return float("nan"), float("nan")


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(__doc__)
        return 2
    diagnostics = Path(argv[1])
    csv_dir = Path(argv[2])
    holdout = datetime.strptime(argv[3], "%Y-%m-%d")
    payload = json.loads(diagnostics.read_text(encoding="utf-8"))
    payload = payload.get("data") or payload
    for name, entities in th.rooms(payload):
        try:
            rm, _draw, _outdoor = th.load_model(diagnostics, name)
        except ValueError as exc:
            print(f"{name}: skipped — {exc}")
            continue
        files = [f for f in sorted(glob.glob(str(csv_dir / "*.csv"))) if th.file_date(f) is not None]
        try:
            history = hh.read_room(files, room_id=name, climate=entities["unit"], entities=entities)
        except ValueError as exc:
            print(f"{name}: skipped — {exc}")
            continue
        first, last = history.window()
        starts = [hh.read_series(f, entities["room_temperature"]).points[0][0] for f in files
                  if th.file_date(f) == holdout.date()
                  and hh.read_series(f, entities["room_temperature"]).points]
        if not starts:
            print(f"{name}: no export tagged {holdout.date()}")
            continue
        split = min(starts)
        train = transitions(history, first, split - timedelta(seconds=1))
        hold = transitions(history, split, last)
        if len(train) < 50 or not hold:
            print(f"{name}: {len(train)} train and {len(hold)} hold transitions; not enough to seed")
            continue
        names = channels(history)
        width, scores = choose_width(train, len(names))
        net = network.Network.of(len(names), width, 2)
        net.train(train, epochs=200)
        held_t, held_e = mean_error(hold, net.predict)
        flat_t, flat_e = mean_error(hold, lambda x: [x[0], x[2]])
        print(f"{name}: {len(train)} train, {len(hold)} hold transitions, {len(names)} channels")
        print("  width chosen by validation: " + ", ".join(f"{w}:{scores[w]:.3f}" for w in WIDTHS)
              + f" -> {width}")
        print(f"  network    {held_t:.3f} C  {held_e:.3f} hPa")
        print(f"  unchanged  {flat_t:.3f} C  {flat_e:.3f} hPa")
        grey = grey_box_error(rm, history, hold, [])
        if grey[0] != grey[0]:
            print("  grey box   not measured: the recorder keeps the setpoint, not the rate the unit ran at")
        else:
            print(f"  grey box   {grey[0]:.3f} C  {grey[1]:.3f} hPa")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
