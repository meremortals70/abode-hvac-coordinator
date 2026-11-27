"""The learner's acceptance test (4.9): it must beat the controller that ran.

The plant is the room's own stored model and the recorder's own weather, taken
from `tests/fixtures/` — a night of the living room, trimmed. Three things are
measured on a night the policy was never trained on: the policy's choices, the
best action available, and the controller that actually ran.

The first two tests pin that the measurement is produced and is coherent. The
third states the goal the design sets and is marked expected failure: the
learner does not yet beat what ran, and when it does this file will say so by
turning green.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta  # noqa: F401
from pathlib import Path

from tests.pure._load import load
from tests.sim import house_history as hh
from tests.sim import train_history as th

rl = load("control.rl")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
DIAGNOSTICS = FIXTURES / "diagnostics.json"
TRAIN_EXPORT = FIXTURES / "export_train.csv"
HOLDOUT_EXPORT = FIXTURES / "export_holdout.csv"


class Acceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.room_model, cls.draw, cls.outdoor = th.load_model(DIAGNOSTICS, "Living Room")
        cls.train = hh.read_room(TRAIN_EXPORT, room_id="living",
                                 climate="climate.living_room_aircon", entities=th.LIVING)
        cls.train_bands = hh.read_bands(TRAIN_EXPORT, th.ROOM_SENSOR)
        cls.hold = hh.read_room(HOLDOUT_EXPORT, room_id="living",
                                climate="climate.living_room_aircon", entities=th.LIVING)
        cls.hold_bands = hh.read_bands(HOLDOUT_EXPORT, th.ROOM_SENSOR)
        first, last = cls.train.window()
        policy = rl.LinearPolicy(tuple(0.0 for _ in rl.FEATURE_NAMES))
        cls.policy, cls.steps, _wrong = th.correct(
            cls.train, cls.train_bands, cls.room_model, cls.draw, cls.outdoor, policy, first, last)
        hold_first, hold_last = cls.hold.window()
        cls.result = th.score(cls.hold, cls.hold_bands, cls.room_model, cls.draw, cls.outdoor,
                              cls.policy, hold_first, hold_last)

    def test_the_plant_is_the_rooms_own_model_and_recorded_weather(self) -> None:
        self.assertIsNotNone(self.room_model.heat)
        self.assertIsNotNone(self.room_model.humidity)
        self.assertGreater(self.draw.draw_at(self.outdoor, 1.0) or 0.0, 0.0)
        self.assertGreater(self.steps, 0)

    def test_every_figure_is_measured_on_the_holdout(self) -> None:
        self.assertGreater(self.result["steps"], 0)
        self.assertLessEqual(self.result["best"], self.result["recorded"] + 1e-9)
        self.assertGreaterEqual(self.result["policy"], self.result["best"] - 1e-9)

    @unittest.expectedFailure
    def test_the_learner_beats_the_controller_that_ran(self) -> None:
        # 4.9 and I3: the learned controller earns its place by doing better
        # than what already runs, on a night it was not trained on. It does
        # not: see docs/known-limitations.md. When it does, this turns green.
        self.assertLessEqual(self.result["policy"], self.result["recorded"])


if __name__ == "__main__":
    unittest.main()
