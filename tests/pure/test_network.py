"""The room's network: every published channel, width by validation, and the
bounded correction a real response makes."""

from __future__ import annotations

import unittest

from tests.pure._load import load

net = load("model.network")
models = load("models")


def values(**kw: object) -> list[float]:
    """One moment, through the one channel builder there is."""
    base: dict[str, object] = {
        "room_t": 24.0, "room_rh": 55.0, "room_e": 12.0, "presence": 1.0,
        "outdoor_t": 30.0, "outdoor_rh": 45.0, "outdoor_wind_ms": 2.0,
        "sun_on_glass": 1.0, "sun_strength": 0.8, "hour": 14.0,
        "running": 1.0, "cool": 1.0, "dry": 0.0, "heat": 0.0, "fan": 0.0,
        "rate": 2.0, "mass": 23.0,
    }
    base.update(kw)
    return net.channels(**base)


def row(t: float, e: float) -> tuple[list[float], list[float]]:
    return values(room_t=t, room_e=e), [t + 0.4, e + 0.1]


class Channels(unittest.TestCase):
    def test_one_value_per_name_in_order(self) -> None:
        x = values()
        self.assertEqual(len(x), len(net.CHANNEL_NAMES))
        self.assertEqual((x[0], x[2], x[16], x[17]), (24.0, 12.0, 2.0, 23.0))
        self.assertEqual(tuple(x[11:16]), (1.0, 1.0, 0.0, 0.0, 0.0))  # cool, not dry/heat/fan

    def test_every_channel_the_design_names_is_there(self) -> None:
        # every channel the room and the weather publish: presence, each
        # opening, the weather, solar, the time of day, what the unit is
        # doing and how hard, the mass. Nothing chosen by hand [4.9]
        for name in ("room_temperature_c", "room_humidity_rh", "room_vapour_pressure_hpa",
                     "room_presence", "outdoor_temperature_c", "outdoor_humidity_rh",
                     "outdoor_wind_ms", "sun_on_glass", "sun_strength", "hour_sin", "hour_cos",
                     "unit_running", "unit_cool", "unit_dry", "unit_heat", "unit_fan",
                     "unit_rate_c_per_h", "mass_c"):
            self.assertIn(name, net.CHANNEL_NAMES)

    def test_every_opening_is_its_own_channel(self) -> None:
        names = net.channel_names(2, 1)
        x = net.channels(room_t=24.0, room_rh=55.0, room_e=12.0, presence=0.0,
                         openings=(1.0, 0.0), interior_openings=(1.0,),
                         outdoor_t=30.0, outdoor_rh=45.0, outdoor_wind_ms=2.0,
                         sun_on_glass=1.0, sun_strength=0.8, hour=14.0,
                         running=0.0, cool=0.0, dry=0.0, heat=0.0, fan=0.0, rate=0.0, mass=23.0)
        self.assertEqual(len(x), len(names))
        self.assertEqual(names[4:7], ("room_opening_0", "room_opening_1", "room_interior_opening_0"))
        self.assertEqual(x[4:7], [1.0, 0.0, 1.0])

    def test_the_time_of_day_is_a_sine_and_a_cosine(self) -> None:
        midnight = values(hour=0.0)
        self.assertAlmostEqual(midnight[9], 0.0, places=12)
        self.assertAlmostEqual(midnight[10], 1.0, places=12)
        evening = values(hour=18.0)
        self.assertAlmostEqual(evening[9], -1.0, places=12)
        self.assertAlmostEqual(evening[10], 0.0, places=12)

    def test_rest_is_not_running(self) -> None:
        x = values(running=0.0, cool=0.0, dry=0.0, heat=0.0, fan=0.0, rate=0.0)
        self.assertEqual(tuple(x[11:17]), (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))


class Learns(unittest.TestCase):
    def test_it_learns_the_mapping_it_is_given(self) -> None:
        samples = [row(20.0 + i * 0.1, 10.0 + i * 0.05) for i in range(40)]
        network = net.Network.of(len(net.CHANNEL_NAMES), 12, 2)
        error = network.train(samples, epochs=400)
        self.assertLess(error, 0.05)
        predicted = network.predict_state(values(room_t=24.0, room_e=12.0))
        self.assertAlmostEqual(predicted[0], 24.4, delta=0.15)
        self.assertAlmostEqual(predicted[1], 12.1, delta=0.15)

    def test_a_network_takes_its_own_number_of_inputs(self) -> None:
        with self.assertRaises(ValueError):
            net.Network.of(len(net.CHANNEL_NAMES), 12, 2).predict([1.0, 2.0])
        with self.assertRaises(ValueError):
            net.Network.of(len(net.CHANNEL_NAMES), 12, 2).predict_state([1.0, 2.0])

    def test_a_network_needs_something_to_learn_from(self) -> None:
        with self.assertRaises(ValueError):
            net.Network.of(len(net.CHANNEL_NAMES), 12, 2).train([])


class WidthByValidation(unittest.TestCase):
    def test_the_width_is_chosen_and_the_winner_is_fitted(self) -> None:
        samples = [row(20.0 + i * 0.1, 10.0 + (i % 6) * 0.05) for i in range(120)]
        network = net.fit(samples, widths=(2, 6), epochs=60)
        self.assertIn(network.hidden, (2, 6))
        self.assertEqual((network.inputs, network.outputs),
                         (len(net.CHANNEL_NAMES), len(net.OUTPUT_NAMES)))
        predicted = network.predict_state(values(room_t=24.0, room_e=12.0))
        self.assertEqual(len(predicted), 2)
        self.assertTrue(all(isinstance(v, float) for v in predicted))

    def test_it_beats_unchanged_on_a_room_that_moves(self) -> None:
        samples = [row(20.0 + i * 0.1, 10.0) for i in range(100)]
        network = net.fit(samples, widths=(4, 8), epochs=120)
        held = [row(30.0 + i * 0.1, 10.0) for i in range(10)]
        learned = net._mean_error(network, held)
        unchanged = net._mean_error(_Unchanged(), held)
        self.assertLess(learned, unchanged)

    def test_a_room_with_too_few_transitions_has_no_seed(self) -> None:
        with self.assertRaises(ValueError):
            net.fit([row(20.0, 10.0) for _ in range(5)])
        with self.assertRaises(ValueError):
            net.fit([row(20.0 + i * 0.1, 10.0) for i in range(30)], widths=())


class _Unchanged:
    """The baseline the network has to beat: the room does not move."""

    def predict(self, x: list[float]) -> list[float]:
        return [x[0], x[2]]


class Stored(unittest.TestCase):
    def test_a_network_round_trips(self) -> None:
        network = net.Network.of(len(net.CHANNEL_NAMES), 12, 2)
        restored = net.Network.from_dict(network.as_dict())
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.predict_state(values()), network.predict_state(values()))

    def test_a_network_from_another_shape_is_refused(self) -> None:
        stored = net.Network.of(len(net.CHANNEL_NAMES), 12, 2).as_dict()
        self.assertIsNone(net.Network.from_dict({**stored, "hidden": 3}))
        self.assertIsNone(net.Network.from_dict({**stored, "w1": [0.0]}))
        self.assertIsNone(net.Network.from_dict({**stored, "w1": [float("nan")] + stored["w1"][1:]}))
        self.assertIsNone(net.Network.from_dict({**stored, "w1": [True] + stored["w1"][1:]}))
        self.assertIsNone(net.Network.from_dict(None))


class Feedback(unittest.TestCase):
    def test_a_real_response_corrects_the_model(self) -> None:
        samples = [(row(t, 12.0)[0], [t, 12.0]) for t in (20.0, 22.0, 24.0, 26.0)]
        net_ = net.Network.of(len(net.CHANNEL_NAMES), 8, 2)
        net_.train(samples, epochs=200)
        x = values(room_t=24.0, room_e=12.0)
        before = net_.predict_state(x)[0]
        for _ in range(40):
            net_.feedback(x, [before + 0.5, 12.0])
        self.assertGreater(net_.predict_state(x)[0], before + 0.1)

    def test_one_anomalous_response_cannot_rewrite_the_model(self) -> None:
        samples = [(row(t, 12.0)[0], [t, 12.0]) for t in (20.0, 22.0, 24.0, 26.0)]
        net_ = net.Network.of(len(net.CHANNEL_NAMES), 8, 2)
        net_.train(samples, epochs=200)
        x = values(room_t=24.0, room_e=12.0)
        before = net_.predict_state(x)[0]
        net_.feedback(x, [100.0, 12.0])  # a reading no room could produce
        self.assertLess(abs(net_.predict_state(x)[0] - before), 1.0)

    def test_a_correction_survives_a_restart(self) -> None:
        samples = [(row(t, 12.0)[0], [t, 12.0]) for t in (20.0, 22.0, 24.0, 26.0)]
        net_ = net.Network.of(len(net.CHANNEL_NAMES), 8, 2)
        net_.train(samples, epochs=200)
        x = values(room_t=24.0, room_e=12.0)
        for _ in range(40):
            net_.feedback(x, [99.0, 12.0])
        restored = net.Network.from_dict(net_.as_dict())
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.predict_state(x), net_.predict_state(x))


if __name__ == "__main__":
    unittest.main()
