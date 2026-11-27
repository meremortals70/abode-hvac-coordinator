"""The trainer's inputs: a rate's price is the unit's own learned draw.

The bug this pins: the trainer passed `draw_for_rate=lambda _r: None`, and
`plan.draw_of` silently substitutes one constant for every rate. A hard run
then costs the same as a soft one, and the "best" action the policy corrects
toward is biased to the highest rate. The fallback is silent, so only a test
like this one can catch it.
"""

from __future__ import annotations

import unittest

from tests.pure._load import load
from tests.sim import train_history as th

model = load("model")
unit = load("model.unit")
filter_mod = load("model.filter")


class Draw(unittest.TestCase):
    def test_draw_prices_a_hard_run_above_a_soft_one(self) -> None:
        room = model.RoomModel(heat=filter_mod.HeatFilter.start(24.0))
        draw = unit.DrawLearner(has_load_sensor=True)
        draw.table = {"u": {0: (0.40, 10), 4: (1.20, 10)}}
        at = th.draw_for(room, draw, "u")
        soft = at(1.0)
        hard = at(4.0)
        self.assertIsNotNone(soft)
        self.assertIsNotNone(hard)
        assert soft is not None and hard is not None
        self.assertLess(soft, hard)  # with a constant price they would be equal


if __name__ == "__main__":
    unittest.main()
