"""The outdoor unit's meter is model information, not a watt rule [D120]."""

from __future__ import annotations

import math
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.pure._load import load

mem = load("memory")
models = load("models")
model = load("model")
filt = load("model.filter")
observe = load("observe")

NOW = datetime(2026, 11, 27, 12, 30, tzinfo=UTC)
CS = models.CompressorState


def room() -> Any:
    return models.RoomConfig(
        room_id="office",
        name="Office",
        heads=(models.HeadConfig("climate.office", "u1", None, "sensor.power"),),
        temperature_sensor="sensor.t",
        humidity_sensor="sensor.rh",
        occupied_band=(25.5, 28.0),
        sleep_band=(22.5, 25.0),
        precool_band=(25.5, 28.0),
    )


def raw(entity: str, state: str, **attrs: Any) -> Any:
    return models.RawState(entity, state, dict(attrs), NOW, NOW)


class Seeding(unittest.TestCase):
    def test_seed_entities_asks_the_recorder_for_the_unit_meter(self) -> None:
        self.assertIn("sensor.power", mem.seed_entities(room(), models.HouseConfig()))

    def test_replay_feeds_the_unit_meter_into_the_model(self) -> None:
        histories = {
            "sensor.t": [raw("sensor.t", "24.0", unit_of_measurement="°C")],
            "climate.office": [raw("climate.office", "off", current_temperature=24.0)],
            # a real recorder emits a reading every few seconds: the meter's
            # fan level is learned only from a reading taken after the head
            # has settled, so a single static reading cannot teach it [D120]
            "sensor.power": [
                models.RawState("sensor.power", str(w), {"unit_of_measurement": "W"},
                                NOW + timedelta(seconds=30 * k), NOW + timedelta(seconds=30 * k))
                for k in range(13) for w in (10,)
            ],
        }
        meters = observe.UnitMeters()
        mem.replay(
            model.RoomModel(),
            room=room(),
            house=models.HouseConfig(),
            histories=histories,
            start=NOW,
            end=NOW + timedelta(minutes=6),
            tz=UTC,
            location=None,
            system_temperature_unit="°C",
            meters=meters,
            unit_meters={"u1": "sensor.power"},
            draw_kw={"u1": 1.2},
        )
        self.assertGreaterEqual(len(meters.rest_samples.get("u1", ())), 3)
        self.assertIs(meters.believe("u1", 0.020, draw_kw=1.2)[0], CS.STOPPED)


class Belief(unittest.TestCase):
    def meter(self) -> Any:
        meters = observe.UnitMeters()
        for i, watts in enumerate((10, 20, 30)):
            when = NOW + timedelta(seconds=30 * i)
            meters.add(when, "u1", watts / 1000.0)
            meters.observe_resting(when, "u1", watts / 1000.0)
        return meters

    def test_a_slow_inverter_is_running_evidence_not_a_stop(self) -> None:
        """132, 109 and 138 W are the office's inverter slowing in cool,
        not its fan. The learned draw is the running model's start point
        until the room's own response has taught it better [D120]."""
        meters = self.meter()
        for watts in (0.132, 0.109, 0.138):
            self.assertIs(meters.believe("u1", watts, draw_kw=1.2)[0], CS.RUNNING)

    def test_the_fan_level_is_stopped_evidence(self) -> None:
        meters = self.meter()
        self.assertIs(meters.believe("u1", 0.020, draw_kw=1.2)[0], CS.STOPPED)

    def test_a_meter_that_cannot_say_yields_to_the_next_rung(self) -> None:
        meters = observe.UnitMeters()
        meters.add(NOW, "u1", 0.132)
        self.assertIsNone(meters.believe("u1", 0.132)[0])


class Correction(unittest.TestCase):
    def test_the_rooms_prediction_error_teaches_the_meter_it_was_wrong(self) -> None:
        """The model assumed a running compressor but the room came out
        warmer than the forecast by more than the model's own uncertainty.
        That reading becomes stopped evidence for this unit, and the next
        cycle reads the same wattage from the corrected model [D120]."""
        meters = observe.UnitMeters()
        for i, watts in enumerate((10, 20, 30)):
            when = NOW + timedelta(seconds=30 * i)
            meters.add(when, "u1", watts / 1000.0)
            meters.observe_resting(when, "u1", watts / 1000.0)

        class Heat:
            noise = 0.01

            def five_minutes(self, now: datetime) -> Any:
                return filt.FilterStep(
                    now, 25.0, True, None, 1.0, None, (), True, True, normalized_innovation=20.0
                )

        rm = model.RoomModel(heat=Heat())  # type: ignore[arg-type]
        rm._meter_minutes.append(model._MeterMinute(NOW, "u1", 0.132, True, True, 1))
        rm.five_minutes(NOW + timedelta(minutes=5), meters=meters)
        self.assertGreater(meters.corrections.get("u1", 0), 0)
        self.assertIs(meters.believe("u1", 0.132, draw_kw=1.2)[0], CS.STOPPED)

    def test_a_quiet_step_does_not_correct_the_meter(self) -> None:
        meters = observe.UnitMeters()
        for i, watts in enumerate((10, 20, 30)):
            when = NOW + timedelta(seconds=30 * i)
            meters.add(when, "u1", watts / 1000.0)
            meters.observe_resting(when, "u1", watts / 1000.0)

        class Heat:
            noise = 0.01

            def five_minutes(self, now: datetime) -> Any:
                return filt.FilterStep(
                    now, 25.0, True, None, 0.01, None, (), True, True, normalized_innovation=1.0
                )

        rm = model.RoomModel(heat=Heat())  # type: ignore[arg-type]
        rm._meter_minutes.append(model._MeterMinute(NOW, "u1", 0.132, True, True, 1))
        rm.five_minutes(NOW + timedelta(minutes=5), meters=meters)
        self.assertEqual(meters.corrections.get("u1", 0), 0)


class Persistence(unittest.TestCase):
    def test_the_meter_learning_survives_a_restart(self) -> None:
        meters = observe.UnitMeters()
        for i, watts in enumerate((10, 20, 30)):
            when = NOW + timedelta(seconds=30 * i)
            meters.add(when, "u1", watts / 1000.0)
            meters.observe_resting(when, "u1", watts / 1000.0)
        meters.correct(NOW + timedelta(minutes=5), "u1", 0.132, running=False)
        house = mem.HouseState(meters=meters)
        data = mem.to_data({}, house)
        restored = mem.from_data(data, has_load_sensor=True)[1]
        self.assertEqual(restored.meters.corrections, {"u1": 1})
        self.assertIs(restored.meters.believe("u1", 0.132, draw_kw=1.2)[0], CS.STOPPED)
        self.assertTrue(all(math.isfinite(v) for _, v in restored.meters.rest_samples["u1"]))


if __name__ == "__main__":
    unittest.main()
