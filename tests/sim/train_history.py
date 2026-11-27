#!/usr/bin/env python3
"""Train the policy on the room's own model and recorded weather (4.9, I3).

The plant is the room's **stored** learned model — the diagnostics download's
`learned` block, which is exactly what Memory keeps — driven by the recorder's
recorded weather. Nothing is seeded by replaying history, and no recorded
choice is ever shown to the policy.

At every 5-minute step of the recorded window:

- the room's **measured** reading is the state (D106);
- the room's own band, as it published it, is the cost (never an invented one);
- the model prices every action the minimum run and rest allow;
- the policy chooses;
- if another action was priced better, that gap is the wrong-choice signal,
  and the weights move toward it. The correction is kept in the policy file.

Days the policy is scored on are never used to correct it.

Usage:
    python3 tests/sim/train_history.py <diagnostics.json> <csv-dir> <holdout-date>

`<holdout-date>` is a day (YYYY-MM-DD) scored only, never trained on.
"""

from __future__ import annotations

import glob
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load
from tests.sim import house_history as hh

plan = load("control.plan")
rl = load("control.rl")
models = load("models")
hci = load("hci")
memory = load("memory")
physics = load("model.physics")
unit = load("model.unit")

POLICY = ROOT / "tests" / "sim" / "policy_history.json"

LIVING = {
    "room_temperature": "sensor.living_room_temperature",
    "room_humidity": "sensor.living_room_humidity",
    "outdoor_temperature": "sensor.archerfield_temp",
    "outdoor_humidity": "sensor.archerfield_humidity",
    "house_load": "sensor.868_oxley_rd_oxley_load_power",
    "solar": "sensor.868_oxley_rd_oxley_solar_power",
    "wind": "sensor.archerfield_wind_speed_knot",
    "unit": "climate.living_room_aircon",
}
ROOM_SENSOR = "sensor.living_room"
MODES = frozenset({"cool", "heat", "dry", "fan_only"})


def load_model(diagnostics: Path, name: str) -> tuple[Any, Any, str]:
    """The room's stored model, the house's learned draw, and the room's
    outdoor unit, from a diagnostics download. All three come from the house
    itself: a rate's price is the unit's own learned draw, never a constant."""
    data = json.loads(diagnostics.read_text(encoding="utf-8"))
    payload = data.get("data") or data
    draw = unit.DrawLearner(has_load_sensor=True)
    draw.table = {unit_name: {int(k): tuple(v) for k, v in bins.items()}
                  for unit_name, bins in ((payload.get("draw") or {}).get("table") or {}).items()}
    for room in payload["rooms"].values():
        settings = room.get("settings") or {}
        if (settings.get("name") or "").lower() != name.lower():
            continue
        model = memory.room_from_dict(room["learned"]).model
        if model.heat is None:
            raise ValueError(f"{name}: the stored model has no heat filter")
        air = (settings.get("air_conditioners") or [{}])[0]
        outdoor = air.get("outdoor_unit")
        if not outdoor:
            raise ValueError(f"{name}: the room names no outdoor unit")
        return model, draw, outdoor
    raise ValueError(f"no room named {name} in the diagnostics")


def draw_for(rm: Any, draw: Any, outdoor: str) -> Any:
    """The room's draw at a rate, from the unit's own learned table.

    Without this the plan falls back to one constant for every rate
    (`plan.draw_of`), so a hard run costs the same as a soft one and the
    'best' action is biased to the highest rate. The fallback is silent,
    which is why a test pins this: see test_draw_prices_a_hard_run_above_a_soft_one."""
    fig = physics.figures(rm.heat.z)

    def at(rate: float) -> float | None:
        return draw.draw_at(outdoor, unit.effort_for_rate(fig, rate))

    return at


def inputs_at(history: hh.RoomHistory, bands: hh.Bands, rm: Any, draw: Any, outdoor: str,
              when: datetime) -> Any:
    """The plan's inputs at a recorded moment: the measured room, the band the
    room actually had, and the weather that actually followed."""
    snap = history.snapshot(when)
    # a row is a decision only while there is a fresh room reading and a band
    # actually in force: a reading hours old, or last night's band carried
    # over an unoccupied afternoon, would price a room that is not there
    band = bands.at(when, 1800.0)
    temperature = snapshot_temperature(history, when)
    if band is None or rm.heat is None or temperature is None:
        return None
    points = []
    for i in range(1, 73):
        moment = when + timedelta(minutes=5 * i)
        b = bands.at(moment) or band
        points.append(models.BandPoint(moment, b.low, b.high, True))
    try:
        conditions = hh.conditions_ahead(history, when, 72)
    except ValueError:
        return None  # the recorded weather does not cover the horizon
    unit = history.units.at(when)
    return plan.PlanInputs(
        now=when,
        heat=rm.heat,
        humidity=rm.humidity,
        e_now=hci.vapour_pressure(temperature, snap.room_humidity.value or 50.0),
        unit=rm.unit,
        bands=points,
        conditions=conditions,
        prices=[1.0] * 12,
        p_max=1.0,
        draw_for_rate=draw_for(rm, draw, outdoor),
        modes=MODES,
        blind_control=False,
        transmission_now=1.0,
        occupied=True,
        # the snapshot already answered this: this house's heads expose no
        # hvac_action, so dry and heat count from their mode [D110]
        compressor_running=snap.heads[0].compressor is models.CompressorState.RUNNING,
        last_kind={"cool": models.StepKind.COOL, "heat": models.StepKind.HEAT,
                   "dry": models.StepKind.DRY}.get(unit.mode if unit else "", models.StepKind.REST),
        t_now=temperature,
    )


def snapshot_temperature(history: hh.RoomHistory, when: datetime) -> float | None:
    """The room's measured temperature if the reading is fresh; None if the
    sensor has not reported for ten minutes [D030], so an hour-old reading is
    never counted as an hour of decisions."""
    reading = history.room_temperature.at(when, 600.0)
    return reading.value if reading.value is not None else None


def cost(p: Any) -> tuple[float, float]:
    return (p.minutes_outside, p.comfort_cost + p.energy_cost + p.start_cost)


def correct(history: hh.RoomHistory, bands: hh.Bands, rm: Any, draw: Any, outdoor: str, policy: Any,
            start: datetime, end: datetime, rate: float = 0.5) -> tuple[Any, int, int]:
    """Correct the policy on regret over a window: what the choice cost
    against the best. Returns the policy, the decisions and how many were
    worse than the best."""
    wrong = steps = 0
    when = start
    while when <= end:
        inp = inputs_at(history, bands, rm, draw, outdoor, when)
        if inp is not None:
            allowed = plan.allowed_actions(inp)
            if allowed:
                priced = plan.evaluate_actions(inp, allowed)
                best = min(allowed, key=lambda a: cost(priced[a]))
                situation = rl.situation(inp)
                chosen = policy.choose(situation, allowed)
                steps += 1
                if cost(priced[chosen]) > cost(priced[best]):
                    wrong += 1
                    weights = list(policy.weights)
                    gain = rl.features(situation, best)
                    loss = rl.features(situation, chosen)
                    for k in range(len(weights)):
                        weights[k] += rate * (gain[k] - loss[k])
                    policy = rl.LinearPolicy(tuple(weights))
        when += timedelta(minutes=5)
    return policy, steps, wrong


def score(history: hh.RoomHistory, bands: hh.Bands, rm: Any, draw: Any, outdoor: str, policy: Any,
          start: datetime, end: datetime) -> dict[str, float]:
    """The policy's choices priced on held-back states, against the best and
    against what the recorded controller chose."""
    totals = {"policy": 0.0, "best": 0.0, "recorded": 0.0}
    steps = 0
    when = start
    while when <= end:
        inp = inputs_at(history, bands, rm, draw, outdoor, when)
        if inp is not None:
            allowed = plan.allowed_actions(inp)
            if allowed:
                priced = plan.evaluate_actions(inp, allowed)
                situation = rl.situation(inp)
                chosen = policy.choose(situation, allowed)
                best = min(allowed, key=lambda a: cost(priced[a]))
                unit = history.units.at(when)
                kind = {"cool": models.StepKind.COOL, "heat": models.StepKind.HEAT,
                        "dry": models.StepKind.DRY}.get(unit.mode if unit else "", models.StepKind.REST)
                same = [a for a in allowed if a.kind is kind]
                recorded = min(same, key=lambda a: cost(priced[a])) if same else best
                totals["policy"] += cost(priced[chosen])[0]
                totals["best"] += cost(priced[best])[0]
                totals["recorded"] += cost(priced[recorded])[0]
                steps += 1
        when += timedelta(minutes=5)
    return {k: v / max(steps, 1) for k, v in totals.items()} | {"steps": float(steps)}


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(__doc__)
        return 2
    diagnostics = Path(argv[1])
    csv_dir = Path(argv[2])
    holdout = datetime.strptime(argv[3], "%Y-%m-%d")
    rm, draw, outdoor = load_model(diagnostics, "Living Room")
    files = sorted(glob.glob(str(csv_dir / "*.csv")))
    if not files:
        print(f"no exports in {csv_dir}")
        return 1
    # one history over every file; the split is on the row's own timestamp,
    # never on a file name, so a scored row cannot also be a trained row
    everything = hh.read_room(files, room_id="living", climate="climate.living_room_aircon", entities=LIVING)
    every_band = hh.read_bands_many(files, ROOM_SENSOR)
    first, last = everything.window()
    starts = [hh.read_series(f, LIVING["room_temperature"]).points[0][0] for f in files
              if datetime.strptime(Path(f).stem.split("_")[-1], "%Y-%m-%d").date() == holdout.date()
              and hh.read_series(f, LIVING["room_temperature"]).points]
    if not starts:
        print(f"no export tagged {holdout.date()}")
        return 1
    split = min(starts)
    train = hh.restrict(everything, first, split - timedelta(seconds=1))
    train_bands = hh.restrict_bands(every_band, first, split - timedelta(seconds=1))
    hold = hh.restrict(everything, split, last)
    hold_bands = hh.restrict_bands(every_band, split, last)
    print(f"train {first} .. {split}  (row split, {len(files)} exports)")
    policy = rl.LinearPolicy(tuple(0.0 for _ in rl.FEATURE_NAMES))
    epochs = int(argv[4]) if len(argv) > 4 else 6
    total_steps = total_wrong = 0
    train_end = split - timedelta(seconds=1)
    for epoch in range(epochs):
        policy, steps, wrong = correct(train, train_bands, rm, draw, outdoor, policy, first, train_end,
                                       rate=0.5 / (1.0 + epoch))
        total_steps += steps
        total_wrong += wrong
        print(f"  pass {epoch + 1}: {steps} decisions, worse than the best {wrong} "
              f"({100.0 * wrong / max(steps, 1):.1f}%)", flush=True)
    print(f"corrected on {total_steps} decisions; worse than the best {total_wrong} times "
          f"({100.0 * total_wrong / max(total_steps, 1):.1f}%)")
    POLICY.write_text(json.dumps(rl.policy_to_dict(policy), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {POLICY.relative_to(ROOT)}")
    first, last = hold.window()
    print(f"held back {first.date()}: {first} .. {last} (minutes outside the band per decision)")
    result = score(hold, hold_bands, rm, draw, outdoor, policy, first, last)
    print(f"  policy   {result['policy']:.2f}")
    print(f"  best     {result['best']:.2f}")
    print(f"  recorded kind, best rate allowed now {result['recorded']:.2f}")
    print(f"  decisions {result['steps']:.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
