"""memory.py: what is kept, and seeding from history (Module 10). The Store
and the save timers are tested through Home Assistant (tests/ha/test_memory.py)."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.pure._load import load
from tests.pure.sim_room import SimRoom

mem = load("memory")
eco = load("economics")
models = load("models")
model = load("model")
filt = load("model.filter")
arb = load("control.arbiter")
unit = load("model.unit")

T0 = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


def room(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "room_id": "sim", "name": "Sim", "heads": (models.HeadConfig("climate.sim", None, "sensor.hz"),),
        "temperature_sensor": "sensor.t", "humidity_sensor": "sensor.rh", "occupied_band": (23.0, 26.0),
        "sleep_band": (20.0, 23.0), "precool_band": (23.0, 26.0), "sun_sensor": "binary_sensor.sun",
        "blinds": ("cover.b",),
    }
    base.update(kw)
    return models.RoomConfig(**base)


HOUSE = models.HouseConfig(outdoor_temperature="sensor.out", outdoor_humidity="sensor.out_rh",
                           solar_power="sensor.pv", house_load="sensor.load", weather="weather.home")
PROFILE = models.CapabilityProfile(("off", "cool"), ("auto",), ("fixed",), (), 17.0, 30.0, 0.5, False, None)


def learned_state() -> Any:
    rm = model.RoomModel()
    sim = SimRoom()
    for _ in range(30):
        sim.advance()
        rm.minute(sim.snapshot(), sim.hour)
        if sim.minute % 5 == 0:
            rm.five_minutes(sim.now)
    rm.unit.u_min = 1.3
    rm.trust.weekly_errors.append(("2026-W43", 0.05))
    a = arb.Arbiter()
    a.wins.extend([True, False])
    choices = models.RoomChoices(automatic_control=False, automatic_vane_control=True,
                                 comfort_mode=models.ComfortMode.SLEEP, leave_pressed_at=T0,
                                 precool_ready_by=T0 + timedelta(hours=1))
    return mem.RoomState(model=rm, arbiter=a, choices=choices, occupied=True, profile=PROFILE,
                         yesterday=models.DayScore(98.5, 40.0, 0.5, 1.25), commanded_c=21.5)


class Kept(unittest.TestCase):
    def test_round_trip(self) -> None:
        s = learned_state()
        data = json.loads(json.dumps(mem.room_to_dict(s)))  # stored as JSON
        r = mem.room_from_dict(data)
        self.assertEqual(r.model.heat.z, s.model.heat.z)
        self.assertEqual(r.model.heat.p, s.model.heat.p)
        self.assertEqual(r.model.heat.noise, s.model.heat.noise)
        self.assertEqual(r.model.humidity.z, s.model.humidity.z)
        self.assertEqual(r.model.unit.u_min, 1.3)
        self.assertEqual(r.model.trust.weekly_errors, [("2026-W43", 0.05)])
        self.assertEqual(list(r.arbiter.wins), [True, False])
        self.assertEqual(r.choices, s.choices)  # [D049][D058][D088][I8]
        self.assertEqual((r.occupied, r.profile, r.yesterday), (True, PROFILE, s.yesterday))  # [D068][D048]
        # the setpoint last sent survives a restart, so the control is not
        # blank while the head goes on resting [D049]
        self.assertEqual(r.commanded_c, s.commanded_c)

    def test_not_the_pid_integral(self) -> None:
        def keys(d: Any) -> set[str]:
            if isinstance(d, dict):
                return set(d) | {k for v in d.values() for k in keys(v)}
            return set()

        found = keys(mem.room_to_dict(learned_state()))
        self.assertFalse({"pid", "integral"} & found)  # [D031]
        self.assertTrue({"heat", "arbiter", "choices"} <= found)

    def test_a_new_room(self) -> None:
        r = mem.room_from_dict(mem.room_to_dict(mem.RoomState()))
        self.assertIsNone(r.model.heat)
        self.assertEqual((r.choices, r.occupied, r.profile, r.yesterday), (models.RoomChoices(), None, None, None))

if __name__ == "__main__":
    unittest.main()
