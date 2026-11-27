"""Branches the release's per-module coverage gate needs exercised.

Every test here names the behaviour it pins; none is written to touch a line
for its own sake. They cover the refusals and corrections that only fire in
bad weather: a junk reading, a meter with too little history, a malformed
stored sample, a blind without a position, a forecast row with no time.
"""

from __future__ import annotations

import dataclasses
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from tests.pure._load import load

observe = load("observe")
models = load("models")
filt = load("model.filter")
model = load("model")
rl = load("control.rl")

NOW = datetime(2026, 11, 27, 12, 30, tzinfo=UTC)
UNIT = "u1"


class ObserveRefusals(unittest.TestCase):
    def test_a_bool_or_a_junk_state_is_not_a_number(self) -> None:
        self.assertIsNone(observe._to_float(True))
        self.assertIsNone(observe._to_float("not-a-number"))
        self.assertEqual(observe._to_float("1.5"), 1.5)

    def test_none_and_non_finite_readings_are_not_learned(self) -> None:
        meters = observe.UnitMeters()
        meters.add(NOW, UNIT, None)
        meters.add(NOW, UNIT, float("nan"))
        meters.observe_resting(NOW, UNIT, None)
        meters.observe_running(NOW, UNIT, float("inf"))
        meters.correct(NOW, UNIT, None, running=True)
        self.assertEqual(meters.samples, {})
        self.assertEqual(meters.rest_samples, {})
        self.assertEqual(meters.run_samples, {})
        self.assertEqual(meters.corrections, {})

    def test_a_learned_set_keeps_only_the_newest(self) -> None:
        meters = observe.UnitMeters(learn_keep=2)
        for i in range(4):
            meters.observe_resting(NOW + timedelta(seconds=i), UNIT, 0.010 + i * 0.001)
        self.assertEqual(len(meters.rest_samples[UNIT]), 2)
        self.assertEqual([round(v, 3) for _, v in meters.rest_samples[UNIT]], [0.012, 0.013])

    def test_noise_needs_three_readings_and_is_floored_at_the_meter_resolution(self) -> None:
        meters = observe.UnitMeters()
        self.assertIsNone(meters.noise(UNIT))  # none at all
        meters.observe_resting(NOW, UNIT, 0.012)
        meters.observe_resting(NOW + timedelta(seconds=30), UNIT, 0.012)
        self.assertIsNone(meters.noise(UNIT))  # two is not a distribution
        meters.observe_resting(NOW + timedelta(seconds=60), UNIT, 0.012)
        self.assertAlmostEqual(meters.noise(UNIT) or 0.0, 0.005, places=6)  # steady: the floor

    def test_believe_is_silent_without_evidence(self) -> None:
        meters = observe.UnitMeters()
        self.assertEqual(meters.believe(UNIT, None), (None, 0.0))
        self.assertEqual(meters.believe(UNIT, float("nan")), (None, 0.0))
        self.assertEqual(meters.believe(UNIT, 1.0)[0], None)  # nothing stopped yet
        for i in range(3):
            meters.observe_resting(NOW + timedelta(seconds=i), UNIT, 0.012)
        # stopped is known, running is not, and no draw is offered: silent
        self.assertEqual(meters.believe(UNIT, 1.0, None)[0], None)

    def test_a_correction_moves_the_reading_and_keeps_it(self) -> None:
        meters = observe.UnitMeters()
        meters.observe_running(NOW, UNIT, 0.9)
        meters.correct(NOW, UNIT, 0.9, running=False)
        self.assertEqual([v for _, v in meters.rest_samples[UNIT]], [0.9])
        self.assertEqual(meters.run_samples.get(UNIT), deque_empty())
        self.assertEqual(meters.corrections[UNIT], 1)

    def test_a_stored_meter_drops_bad_rows(self) -> None:
        restored = observe.UnitMeters.from_dict({
            "samples": "not a mapping",
            "rest": {"u1": [["no time", 1.0], ["2026-11-27T12:00:00"], ["bad", "x"],
                            ["2026-11-27T12:00:00+00:00", 0.012]]},
            "run": {"u1": "not a list"},
            "corrections": {"u1": 2},
        })
        self.assertEqual([v for _, v in restored.rest_samples[UNIT]], [0.012])  # the naive time is dropped
        self.assertEqual(restored.corrections[UNIT], 2)

    def test_the_house_noise_must_be_known_before_a_step_is_watched(self) -> None:
        memory = observe._LoadStepMemory()
        observe._watch_power(memory, observe.LoadHistory(), None, NOW)
        self.assertIs(memory.state, models.CompressorState.UNKNOWN)


def deque_empty() -> Any:
    from collections import deque

    return deque()


class BlindAndForecast(unittest.TestCase):
    def test_a_blind_with_no_position_is_missing_not_zero(self) -> None:
        room = models.RoomConfig(
            room_id="r", name="R", heads=(models.HeadConfig("climate.x"),),
            temperature_sensor="sensor.t", humidity_sensor="sensor.rh",
            occupied_band=(23.0, 26.0), sleep_band=(20.0, 23.0), precool_band=(23.0, 26.0),
            blinds=("cover.b",),
        )
        reading = observe._blind_position(_reader(), "cover.c")  # absent entity
        self.assertIs(reading.tag, models.ValueTag.MISSING)
        states = {
            "sensor.t": models.RawState("sensor.t", "24.0", {"unit_of_measurement": "°C"}, NOW, NOW),
            "sensor.rh": models.RawState("sensor.rh", "50", {"unit_of_measurement": "%"}, NOW, NOW),
            "cover.b": models.RawState("cover.b", "open", {}, NOW, NOW),
            "climate.x": models.RawState("climate.x", "cool", {"temperature": 23.0, "current_temperature": 24.0},
                                         NOW, NOW),
        }
        snapshot = observe.RoomObserver(room).build(
            house=models.HouseConfig(outdoor_temperature="sensor.t", outdoor_humidity="sensor.rh",
                                     solar_power=None, house_load=None, weather=None),
            states=states, now=NOW, choices=models.RoomChoices(), location=None, forecast=[],
            forecast_temperature_unit="°C", forecast_wind_unit="km/h", tariff=[],
            load_history=observe.LoadHistory(), commands={}, draw_kw={}, unit_meters={},
        )
        self.assertIs(snapshot.blind_positions[0].tag, models.ValueTag.MISSING)

    def test_a_forecast_row_without_a_time_is_skipped(self) -> None:
        hours = observe._forecast_hours(
            [
                {"datetime": "not-a-date", "temperature": 20.0},
                {"datetime": "2026-11-27T12:00:00", "temperature": 20.0},
                {"datetime": "2026-11-27T13:00:00+00:00", "temperature": 21.0, "wind_speed": 5.0,
                 "humidity": 50.0},
            ],
            "°C", "km/h", None, None, None,
        )
        self.assertEqual([h.temperature for h in hours], [21.0])


def _reader() -> Any:
    return observe._Reader({}, NOW, "°C")


class MeterInTheModel(unittest.TestCase):
    def head(self, mode: str, action: str | None, unit: str, source: Any,
             compressor: Any) -> Any:
        return models.HeadSnapshot(
            "climate.x", unit, True, mode, 22.0, action, 24.0, None, "auto", None, None,
            models.Reading(None, models.ValueTag.MISSING), compressor, source,
            models.Reading(0.9, models.ValueTag.MEASURED) if source is models.CompressorSource.METER
            else models.Reading(None, models.ValueTag.MISSING),
        )

    def test_a_dry_run_breaks_the_cooling_run(self) -> None:
        # a dry run says nothing about the cooling floor [D108]
        snapshot = dataclasses.replace(
            _snapshot(),
            heads=(self.head("dry", "cooling", "u1", models.CompressorSource.HVAC_ACTION,
                             models.CompressorState.RUNNING),))
        room = model.RoomModel()
        sample = room.minute(snapshot, 12.5)
        self.assertTrue(sample.dry)

    def test_only_the_units_own_answer_is_corrected(self) -> None:
        snapshot = dataclasses.replace(
            _snapshot(),
            heads=(self.head("cool", "cooling", "u1", models.CompressorSource.METER,
                             models.CompressorState.STOPPED),
                   self.head("cool", "cooling", "u2", models.CompressorSource.HVAC_ACTION,
                             models.CompressorState.RUNNING)))
        room = model.RoomModel()
        room.minute(snapshot, 12.5)
        meters = observe.UnitMeters()
        step = SimpleNamespace(corrected=True, compressor_known=True, innovation=-0.4,
                               normalized_innovation=20.0)
        room._correct_meter(step, meters)
        self.assertEqual(meters.corrections, {"u1": 1})  # u2's meter did not speak
        self.assertEqual(len(meters.run_samples["u1"]), 1)


def _snapshot() -> Any:
    from tests.pure.sim_room import SimRoom

    return SimRoom().snapshot()


class PolicyRefusals(unittest.TestCase):
    def test_a_rate_policy_refuses_bad_weights_and_an_empty_choice(self) -> None:
        with self.assertRaises(ValueError):
            rl.RatePolicy((0.0,))
        with self.assertRaises(ValueError):
            rl.RatePolicy(tuple(float("nan") for _ in rl.STATE_FEATURE_NAMES))
        policy = rl.RatePolicy(tuple(0.0 for _ in rl.STATE_FEATURE_NAMES))
        with self.assertRaises(ValueError):
            policy.choose(rl.situation(_inputs()), [])

    def test_a_rate_policy_round_trips_through_its_file(self) -> None:
        policy = rl.RatePolicy(tuple(0.01 for _ in rl.STATE_FEATURE_NAMES))
        stored = rl.policy_to_dict(policy)
        self.assertEqual(stored["kind"], "rate")
        restored = rl.policy_from_dict(stored)
        self.assertIsInstance(restored, rl.RatePolicy)
        self.assertEqual(restored.weights, policy.weights)

    def test_a_file_from_another_reader_is_refused(self) -> None:
        stored = rl.policy_to_dict(rl.RatePolicy(tuple(0.0 for _ in rl.STATE_FEATURE_NAMES)))
        self.assertIsNone(rl.policy_from_dict({**stored, "version": 7}))


def _inputs() -> Any:
    from tests.pure.test_control import inputs

    return inputs()


if __name__ == "__main__":
    unittest.main()

class MeterMergeAndLabels(unittest.TestCase):
    def fan_states(self, *, frequency: str | None = None, action: str | None = None,
                   watts: str = "900") -> tuple[dict[str, Any], Any]:
        states = {
            "sensor.t": models.RawState("sensor.t", "24.0", {"unit_of_measurement": "°C"}, NOW, NOW),
            "sensor.rh": models.RawState("sensor.rh", "50", {"unit_of_measurement": "%"}, NOW, NOW),
            "climate.x": models.RawState("climate.x", "cool", {
                "temperature": 23.0, "current_temperature": 24.0, "fan_mode": "auto",
                **({"hvac_action": action} if action else {}), **({"frequency": 1} if frequency else {}),
            }, NOW, NOW),
            "sensor.meter": models.RawState("sensor.meter", watts, {"unit_of_measurement": "W"}, NOW, NOW),
        }
        if frequency is not None:
            states["sensor.hz"] = models.RawState("sensor.hz", frequency, {}, NOW, NOW)
        heads = (models.HeadConfig("climate.x", "u1", "sensor.hz" if frequency is not None else None,
                                   "sensor.meter"),)
        room = models.RoomConfig(
            room_id="r", name="R", heads=heads, temperature_sensor="sensor.t",
            humidity_sensor="sensor.rh", occupied_band=(23.0, 26.0), sleep_band=(20.0, 23.0),
            precool_band=(23.0, 26.0),
        )
        return states, room

    def build(self, *, frequency: str | None = None, action: str | None = None,
              watts: str = "900", meters: Any = None, draw: Any = None) -> Any:
        states, room = self.fan_states(frequency=frequency, action=action, watts=watts)
        return observe.RoomObserver(room).build(
            house=models.HouseConfig(outdoor_temperature="sensor.t", outdoor_humidity="sensor.rh",
                                     solar_power=None, house_load=None, weather=None),
            states=states, now=NOW, choices=models.RoomChoices(), location=None, forecast=[],
            forecast_temperature_unit="°C", forecast_wind_unit="km/h", tariff=[],
            load_history=observe.LoadHistory(), commands={}, draw_kw={} if draw is None else {"u1": draw},
            unit_meters={"u1": "sensor.meter"}, meter_history=meters,
        )

    def test_a_frequency_reading_labels_the_meter(self) -> None:
        meters = observe.UnitMeters()
        self.build(frequency="0", meters=meters)  # stopped: the fan
        self.assertEqual([round(v, 3) for _, v in meters.rest_samples["u1"]], [0.9])
        self.build(frequency="1", meters=meters)  # running
        self.assertEqual([round(v, 3) for _, v in meters.run_samples["u1"]], [0.9])

    def test_an_hvac_action_that_is_not_running_labels_the_meter_as_stopped(self) -> None:
        meters = observe.UnitMeters()
        self.build(action="idle", meters=meters)
        self.assertEqual([round(v, 3) for _, v in meters.rest_samples["u1"]], [0.9])

    def test_a_merged_replay_keeps_time_order_and_the_newest(self) -> None:
        live, replay = observe.UnitMeters(), observe.UnitMeters()
        live.observe_resting(NOW, "u1", 0.012)
        replay.observe_resting(NOW - timedelta(days=10), "u1", 0.500)
        replay.observe_resting(NOW - timedelta(days=9), "u1", 0.510)
        replay.corrections["u1"] = 2
        live.absorb(replay)
        self.assertEqual([v for _, v in live.rest_samples["u1"]], [0.500, 0.510, 0.012])
        self.assertEqual(live.corrections["u1"], 2)

    def test_the_learned_draw_is_the_running_models_start(self) -> None:
        meters = observe.UnitMeters()
        for i in range(3):
            meters.observe_resting(NOW + timedelta(seconds=i), "u1", 0.012)
        running, _ = meters.believe("u1", 1.3, 1.2)
        stopped, _ = meters.believe("u1", 0.010, 1.2)
        self.assertIs(running, models.CompressorState.RUNNING)
        self.assertIs(stopped, models.CompressorState.STOPPED)

