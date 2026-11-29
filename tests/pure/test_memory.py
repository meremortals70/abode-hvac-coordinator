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
    choices = models.RoomChoices(automatic_control=False, automatic_vane_control=True,
                                 comfort_mode=models.ComfortMode.SLEEP, leave_pressed_at=T0,
                                 precool_ready_by=T0 + timedelta(hours=1))
    return mem.RoomState(model=rm, choices=choices, occupied=True, profile=PROFILE,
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
        self.assertTrue({"heat", "trust", "choices"} <= found)

    def test_a_new_room(self) -> None:
        r = mem.room_from_dict(mem.room_to_dict(mem.RoomState()))
        self.assertIsNone(r.model.heat)
        self.assertEqual((r.choices, r.occupied, r.profile, r.yesterday), (models.RoomChoices(), None, None, None))


if __name__ == "__main__":
    unittest.main()


class Unreadable(unittest.TestCase):
    """A stored value that cannot be read is dropped, never guessed [D031]."""

    def test_the_network_report_keeps_only_what_it_can_read(self) -> None:
        self.assertIsNone(mem._report(None))
        self.assertIsNone(mem._report("not a report"))
        out = mem._report({
            "approved": "yes",
            "days": [
                "not a day",
                {"day": "", "network": 0.5},
                {"day": "2026-11-28", "network": True, "plan": "x", "error_c": 0.2, "samples": -1},
                {"day": "2026-11-29", "network": 0.75, "plan": 80.0, "error_c": None, "samples": 4},
            ],
        })
        assert out is not None
        self.assertFalse(out["approved"])
        self.assertEqual([d["day"] for d in out["days"]], ["2026-11-28", "2026-11-29"])
        self.assertEqual(out["days"][0]["network"], None)  # a bool is not a share
        self.assertEqual(out["days"][0]["samples"], 0)
        self.assertAlmostEqual(out["days"][1]["network"], 0.75)
        self.assertEqual(out["days"][1]["samples"], 4)

    def test_a_time_that_is_not_an_aware_instant_is_no_time(self) -> None:
        self.assertIsNone(mem._when("yesterday"))
        self.assertIsNone(mem._when("2026-11-28T12:00:00"))  # naive
        self.assertEqual(mem._when("2026-11-28T12:00:00+00:00"), datetime(2026, 11, 28, 12, tzinfo=UTC))

    def test_choices_and_profile_take_their_defaults(self) -> None:
        c = mem.choices_from_dict({"comfort_mode": "nonsense", "leave_pressed_at": "nope"})
        self.assertEqual(c, models.RoomChoices())
        good = {"hvac_modes": ["cool"], "fan_modes": ["auto"], "vertical_vanes": [], "horizontal_vanes": [],
                "min_setpoint": 16.0, "max_setpoint": 30.0, "setpoint_step": 1.0,
                "range_only": False, "takes_range": True}
        self.assertEqual(mem.profile_from_dict({**good, "setpoint_step": 0.0}), None)
        self.assertEqual(mem.profile_from_dict({**good, "range_only": "no"}), None)
        self.assertEqual(mem.profile_from_dict({**good, "min_setpoint": 31.0}), None)
        made = mem.profile_from_dict(good)
        assert made is not None
        self.assertEqual(made.step_reason, None)

    def test_an_old_store_migrates_as_it_stands(self) -> None:
        self.assertEqual(mem.migrate(1, 0, {"rooms": {}}), {"rooms": {}})

    def test_no_weather_entity_means_no_weather_hour(self) -> None:
        self.assertEqual(mem._weather_hour(None, T0), [])
        self.assertEqual(mem._weather_units(None), (None, None))
