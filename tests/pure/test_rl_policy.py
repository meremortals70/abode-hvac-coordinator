"""The learned policy's features, its choice and its policy file (4.9, [I7]).

The learned controller is the second controller beside the plan and the PID;
until it wins on evidence the plan and PID are in charge (4.9, [I7]). What it
will choose is set by the weights of a file fitted off-line, so these tests
pin the three things that decide that choice: the features it sees, the action
it scores highest, and the file it is willing to accept. A policy file fitted
to other features, or holding anything that is not a finite number, is refused
rather than guessed at [D031] — a policy read back under the wrong feature
order would run with the wrong weights and no one would see it.
"""

from __future__ import annotations

import math
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any

from tests.pure._load import load

rl = load("control.rl")
plan = load("control.plan")
filt = load("model.filter")
unit = load("model.unit")
physics = load("model.physics")
models = load("models")
hci = load("hci")
SK = models.StepKind

NOW = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
FIVE = timedelta(minutes=5)
E_ROOM = hci.vapour_pressure(24.0, 50.0)
N = len(rl.FEATURE_NAMES)

# The fixtures are the plan's own, as test_control.py builds them: a policy is
# handed the same PlanInputs the planner is, so a different fixture here would
# test a room the plan never sees.
REST = models.PlanAction(SK.REST, 0.0, None)
COOL = models.PlanAction(SK.COOL, 2.0, None)
DRY = models.PlanAction(SK.DRY, 2.0, None)


def heat(t0: float = 25.0, dry: float | None = None, **figs: float) -> Any:
    f = filt.HeatFilter.start(t0)
    f.noise = 0.003
    for name, value in figs.items():
        f.z[{"a": 2, "b": 3, "c": 4, "k": 5, "s": 6, "m": 7, "vent": physics.I_LN_VENT}[name]] = math.log(value)
    if dry is not None:  # dry's curve, C/h a step [D109]
        for j in range(physics.CURVE_POINTS):
            f.z[physics.I_DRY + j] = math.log(dry)
    for i in range(2, physics.STATE_SIZE):  # a settled model
        f.p[i][i] = 1e-4
    f.p[0][0], f.p[1][1] = 0.001, 0.01
    return f


def bands(lo: float = 24.0, hi: float = 27.0, required_from: int = 0) -> list[Any]:
    return [models.BandPoint(NOW + (i + 1) * FIVE, lo, hi, i >= required_from) for i in range(72)]


def conds(outdoor: float = 24.0, sun: bool = False, f_clear: float = 1.0, rh: float | None = 50.0) -> list[Any]:
    return [plan.Conditions(NOW + (i + 1) * FIVE, 10.0 + (i + 1) / 12, outdoor, rh, sun, f_clear) for i in range(72)]


def inputs(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "now": NOW,
        "heat": heat(),
        "humidity": None,
        "e_now": E_ROOM,
        "unit": unit.UnitModel(u_min=1.0),
        "bands": bands(),
        "conditions": conds(),
        "prices": [1.0] * 12,
        "p_max": 1.0,
        "draw_for_rate": lambda r: 0.3 * abs(r),
        "modes": frozenset({"cool", "heat", "dry", "fan_only"}),
        "blind_control": False,
        "transmission_now": 1.0,
    }
    base.update(kw)
    return plan.PlanInputs(**base)


def named(feats: tuple[float, ...], name: str) -> float:
    """One feature by name: the weights only mean anything against the order
    the file records, so the tests read them the same way [D031]."""
    return feats[rl.FEATURE_NAMES.index(name)]


def weights(**kw: float) -> tuple[float, ...]:
    """Weights by feature name, zero elsewhere, in FEATURE_NAMES order."""
    return tuple(kw.get(name, 0.0) for name in rl.FEATURE_NAMES)


class Features(unittest.TestCase):
    def test_every_feature_is_present_and_finite(self) -> None:
        """A policy's score is a sum over these, so a missing or infinite
        feature makes every weight meaningless."""
        s = rl.situation(inputs())
        for action in (REST, COOL):
            with self.subTest(action=action.kind):
                feats = rl.features(s, action)
                self.assertEqual(len(feats), N)
                self.assertEqual(len(feats), len(rl.FEATURE_NAMES))
                self.assertTrue(all(math.isfinite(f) for f in feats), feats)

    def test_the_situation_prefers_the_reading_over_the_filter(self) -> None:
        # [D106]: the plan starts from the measured room, so the policy must
        # see the same present. With no t_now this test cannot tell the two
        # apart, which is why the filter is set well below the reading.
        s = rl.situation(inputs(heat=heat(20.0), t_now=25.0, e_now=E_ROOM))
        self.assertAlmostEqual(s.index, hci.index_from_e(25.0, E_ROOM), places=9)

    def test_the_situation_is_the_measured_room(self) -> None:
        """The policy sees the reading, not a remembered estimate, and its
        index is the comfort index of that reading [D106][D009]."""
        s = rl.situation(inputs(heat=heat(25.0), e_now=E_ROOM))
        self.assertEqual(s.index, hci.index_from_e(25.0, E_ROOM))
        # the same room with no moisture reading: dry air, so e = 0
        dry = rl.situation(inputs(heat=heat(25.0), e_now=None))
        self.assertEqual(dry.index, hci.index_from_e(25.0, 0.0))
        self.assertGreater(s.index, dry.index)

    def test_the_rate_feature_is_read_on_the_action_own_curve(self) -> None:
        """A heating rate is scaled by the heating curve's top rate and a
        cooling rate by the cooling one [D056]: a room whose unit heats weakly
        must not have its weak heat read as a gentle cool."""
        f = heat()
        for j in range(physics.CURVE_POINTS):
            f.z[physics.I_COOL + j] = math.log(1.0)
            f.z[physics.I_HEAT + j] = math.log(0.2)
        s = rl.situation(inputs(heat=f))
        self.assertGreater(s.top_cool, s.top_heat)
        self.assertAlmostEqual(s.top_heat, s.top_cool / 5.0)  # the steps, 1.0 and 0.2
        cold = models.PlanAction(SK.HEAT, -1.0, None)
        warm = models.PlanAction(SK.COOL, 1.0, None)
        self.assertAlmostEqual(named(rl.features(s, cold), "rate"), -1.0 / s.top_heat)
        self.assertAlmostEqual(named(rl.features(s, warm), "rate"), 1.0 / s.top_cool)
        self.assertGreater(abs(named(rl.features(s, cold), "rate")), abs(named(rl.features(s, warm), "rate")))

    def test_the_features_are_the_action_the_policy_is_choosing_between(self) -> None:
        """The kind indicators say which action this is: a rest is not a cool
        and a cool is not a rest, or `choose` could not tell them apart."""
        s = rl.situation(inputs())
        rest, cool = rl.features(s, REST), rl.features(s, COOL)
        self.assertEqual(named(rest, "rest"), 1.0)
        self.assertEqual(named(rest, "cool"), 0.0)
        self.assertEqual(named(cool, "cool"), 1.0)
        self.assertEqual(named(cool, "rest"), 0.0)
        self.assertEqual(named(rest, "rate_abs"), 0.0)  # a rest asks for no rate
        self.assertGreater(named(cool, "rate_abs"), 0.0)

    def test_a_band_position_changes_what_the_policy_sees(self) -> None:
        """Above and below are measured against the band in force, and the
        distance in half-band widths [I4]: two rooms at the same temperature
        with different bands are not the same situation, and a policy that
        could not see the band would cool a room that is already cold."""
        room = hci.index_from_e(25.0, E_ROOM)
        above = rl.situation(inputs(bands=bands(22.0, 23.0)))  # the room is above it
        below = rl.situation(inputs(bands=bands(28.0, 29.0)))  # the room is below it
        inside = rl.situation(inputs(bands=bands(24.0, 27.0)))

        self.assertLess(above.centre, room)
        self.assertGreater(below.centre, room)

        self.assertGreater(above.above, 0.0)
        self.assertEqual(above.below, 0.0)
        self.assertEqual(below.above, 0.0)
        self.assertGreater(below.below, 0.0)
        self.assertEqual(inside.above, 0.0)  # inside its band: neither
        self.assertEqual(inside.below, 0.0)

        # and it reaches the action's features, not only the Situation
        feats = rl.features(above, COOL)
        self.assertAlmostEqual(named(feats, "above"), (room - 23.0) / 0.5)  # in half widths
        self.assertEqual(named(feats, "below"), 0.0)
        self.assertEqual(named(rl.features(below, COOL), "above"), 0.0)
        self.assertAlmostEqual(named(rl.features(below, COOL), "below"), (28.0 - room) / 0.5)
        self.assertNotEqual(named(feats, "distance"), named(rl.features(below, COOL), "distance"))
        self.assertLess(named(rl.features(inside, COOL), "distance"), named(feats, "distance"))
        # a room below its band is a distance away too, not a negative one
        self.assertGreater(named(rl.features(below, COOL), "distance"), 0.0)

    def test_the_cross_features_belong_to_one_action_and_one_side(self) -> None:
        """A room above its band is cooled harder, dried harder or woken from
        rest, and a room below is heated harder — each interaction is one
        action's, on one side, so the weights can say which action pays [I4].
        On the wrong side they are zero: a cold room does not make a cool
        stronger."""
        above = rl.situation(inputs(bands=bands(22.0, 23.0)))
        cool = rl.features(above, COOL)
        self.assertGreater(named(cool, "above"), 0.0)
        self.assertAlmostEqual(named(cool, "cool_above"), named(cool, "above"))
        self.assertEqual(named(cool, "dry_above"), 0.0)
        self.assertEqual(named(cool, "rest_above"), 0.0)
        self.assertEqual(named(cool, "heat_below"), 0.0)

        dry = rl.features(above, DRY)
        self.assertAlmostEqual(named(dry, "dry_above"), named(dry, "above"))
        self.assertEqual(named(dry, "cool_above"), 0.0)

        rest = rl.features(above, REST)
        self.assertAlmostEqual(named(rest, "rest_above"), named(rest, "above"))
        self.assertEqual(named(rest, "cool_above"), 0.0)

        below = rl.situation(inputs(bands=bands(28.0, 29.0)))
        cold = models.PlanAction(SK.HEAT, -2.0, None)
        heat = rl.features(below, cold)
        self.assertAlmostEqual(named(heat, "heat_below"), named(heat, "below"))
        self.assertGreater(named(heat, "heat_below"), 0.0)
        self.assertEqual(named(rl.features(below, COOL), "heat_below"), 0.0)
        self.assertEqual(named(rl.features(below, COOL), "cool_above"), 0.0)
        self.assertEqual(named(rl.features(below, REST), "rest_above"), 0.0)

    def test_the_tariff_and_the_compressor_are_visible(self) -> None:
        """The policy prices the tariff now and knows whether the compressor
        is already running. Both are facts about the situation, so the same
        value appears in every action's features."""
        cheap = rl.situation(inputs(prices=[0.15] * 12))
        dear = rl.situation(inputs(prices=[0.60] * 12))
        self.assertAlmostEqual(named(rl.features(cheap, REST), "price"), 0.15)
        self.assertAlmostEqual(named(rl.features(dear, COOL), "price"), 0.60)
        self.assertEqual(named(rl.features(rl.situation(inputs(prices=[])), REST), "price"), 0.0)
        off = rl.situation(inputs(compressor_running=False))
        on = rl.situation(inputs(compressor_running=True))
        self.assertEqual(named(rl.features(off, REST), "running"), 0.0)
        self.assertEqual(named(rl.features(on, REST), "running"), 1.0)

    def test_distances_are_in_half_band_widths(self) -> None:
        """The scaling is the point: the same weights must mean the same thing
        in every room, so distance is divided by the band's own half width.
        The room is the same distance from both centres; the narrow band is
        five times as far away in the units the weights are written in."""
        wide = rl.situation(inputs(bands=bands(20.0, 30.0)))  # centre 25, half 5
        narrow = rl.situation(inputs(bands=bands(24.0, 26.0)))  # centre 25, half 1
        self.assertAlmostEqual(wide.half, 5.0)
        self.assertAlmostEqual(narrow.half, 1.0)
        self.assertAlmostEqual(wide.distance, narrow.distance)
        wide_feat = named(rl.features(wide, REST), "distance")
        narrow_feat = named(rl.features(narrow, REST), "distance")
        self.assertAlmostEqual(wide_feat, wide.distance / 5.0)
        self.assertAlmostEqual(narrow_feat, wide.distance / 1.0)
        self.assertAlmostEqual(narrow_feat, 5.0 * wide_feat)


class Choosing(unittest.TestCase):
    def test_the_highest_scoring_action_wins(self) -> None:
        """The choice is the score, not the order: a weight on the rest
        feature makes a rest win even when it is offered last."""
        s = rl.situation(inputs())
        rest_only = rl.LinearPolicy(weights(rest=1.0))
        allowed = [COOL, DRY, REST]
        chosen = rest_only.choose(s, allowed)
        self.assertIs(chosen.kind, SK.REST)
        scores = {a.kind: rest_only.score(rl.features(s, a)) for a in allowed}
        self.assertEqual(chosen.kind, max(scores, key=lambda k: scores[k]))
        self.assertGreater(scores[SK.REST], scores[SK.COOL])
        self.assertGreater(scores[SK.REST], scores[SK.DRY])

        cool_only = rl.LinearPolicy(weights(cool=1.0))
        allowed = [REST, DRY, COOL]
        chosen = cool_only.choose(s, allowed)
        self.assertIs(chosen.kind, SK.COOL)
        self.assertGreater(cool_only.score(rl.features(s, COOL)), cool_only.score(rl.features(s, REST)))

    def test_a_negative_weight_pushes_an_action_down(self) -> None:
        """A weight can say 'not that': the sign is what carries the cost of
        an action the training found expensive."""
        s = rl.situation(inputs())
        self.assertIs(rl.LinearPolicy(weights(rest=-1.0)).choose(s, [REST, COOL]).kind, SK.COOL)

    def test_the_score_is_the_weighted_sum_of_the_features(self) -> None:
        """A weight multiplies the feature of the same name, in the recorded
        order: that pairing is all a policy file means [D031]. The features
        that are the same for every action — the tariff, the compressor —
        still have to be counted, or their weights do nothing."""
        s = rl.situation(inputs(prices=[0.42] * 12, compressor_running=True))
        p = rl.LinearPolicy(weights(bias=2.0, price=3.0, running=5.0, rest=7.0))
        rest_expected = 2.0 + 3.0 * 0.42 + 5.0 + 7.0
        cool_expected = 2.0 + 3.0 * 0.42 + 5.0  # a cool asks for no rest
        self.assertAlmostEqual(p.score(rl.features(s, REST)), rest_expected)
        self.assertAlmostEqual(p.score(rl.features(s, COOL)), cool_expected)
        still = rl.situation(inputs(prices=[0.42] * 12))  # not running
        self.assertAlmostEqual(p.score(rl.features(still, REST)), 2.0 + 3.0 * 0.42 + 7.0)
        dearer = rl.situation(inputs(prices=[0.84] * 12, compressor_running=True))
        self.assertAlmostEqual(p.score(rl.features(dearer, REST)), rest_expected + 3.0 * 0.42)

    def test_a_tie_goes_to_the_earlier_action(self) -> None:
        """With nothing to separate them the plan's own order decides, so a
        policy is deterministic and a replay of the same minute repeats [I7]."""
        s = rl.situation(inputs())
        flat = rl.LinearPolicy(weights())
        for allowed in ([COOL, REST, DRY], [DRY, REST, COOL], [REST, DRY, COOL]):
            with self.subTest(first=allowed[0].kind):
                self.assertIs(flat.choose(s, allowed).kind, allowed[0].kind)
        # a real tie between two cool actions, not only an all-zero board
        one_cool = rl.LinearPolicy(weights(cool=1.0))
        first = models.PlanAction(SK.COOL, 2.0, None)
        second = models.PlanAction(SK.COOL, 3.0, None)
        self.assertEqual(one_cool.score(rl.features(s, first)), one_cool.score(rl.features(s, second)))
        self.assertIs(one_cool.choose(s, [first, second]), first)

    def test_no_action_to_choose_from_is_refused(self) -> None:
        """Silently returning nothing would let a broken action list look like
        a policy that chose to do nothing."""
        with self.assertRaises(ValueError):
            rl.LinearPolicy(weights(rest=1.0)).choose(rl.situation(inputs()), [])


class ThePolicyFile(unittest.TestCase):
    def test_a_wrong_number_of_weights_is_refused(self) -> None:
        """The weights are read positionally against FEATURE_NAMES; one too
        few would shift every weight onto the wrong feature [D031]."""
        for bad in ((), (0.0,) * (N - 1), (0.0,) * (N + 1)):
            with self.subTest(count=len(bad)), self.assertRaises(ValueError):
                rl.LinearPolicy(bad)

    def test_a_weight_that_is_not_a_finite_number_is_refused(self) -> None:
        """A NaN score compares false with everything, so a NaN weight makes
        `choose` silently return whatever came first."""
        for bad in (math.nan, math.inf, -math.inf):
            with self.subTest(weight=bad):
                w = list(weights(rest=1.0))
                w[rl.FEATURE_NAMES.index("cool")] = bad
                with self.assertRaises(ValueError):
                    rl.LinearPolicy(tuple(w))

    def test_a_file_fitted_to_other_features_is_refused(self) -> None:
        """The file names its features so a policy cannot be used by mistake.
        Renamed, reordered or missing, it is not this policy [D031]."""
        good = weights(rest=1.0)
        renamed = list(rl.FEATURE_NAMES)
        renamed[0] = "bias_v2"
        reordered = list(rl.FEATURE_NAMES)
        reordered[0], reordered[1] = reordered[1], reordered[0]
        for features in (renamed, reordered, list(rl.FEATURE_NAMES)[:-1]):
            with self.subTest(features=features[:2]):
                data = {"version": 1, "features": features, "weights": list(good)}
                self.assertIsNone(rl.policy_from_dict(data))

    def test_a_file_with_the_wrong_weights_is_refused(self) -> None:
        """Asking for a number that is not there must not invent a weight."""
        base = {"version": 1, "features": list(rl.FEATURE_NAMES)}
        for data in (
            {**base},  # no weights at all
            {**base, "weights": list(weights())[:-1]},
            {**base, "weights": list(weights()) + [0.0]},
            {**base, "weights": "0.0"},
            {**base, "weights": list(weights())[:-1] + ["not a number"]},
            {**base, "weights": list(weights())[:-1] + [None]},
            {**base, "weights": list(weights())[:-1] + [math.nan]},
            {**base, "weights": list(weights())[:-1] + [math.inf]},
        ):
            with self.subTest(weights=str(data.get("weights"))[:40]):
                self.assertIsNone(rl.policy_from_dict(data))

    def test_nothing_that_is_not_a_policy_file_is_read_as_one(self) -> None:
        """A missing file (None) and a corrupt one (not a mapping) are the
        same answer: no policy, so the plan and PID stay in charge [I7]."""
        for data in (None, [], (0.0,) * N, "weights", 3, True):
            with self.subTest(data=type(data).__name__):
                self.assertIsNone(rl.policy_from_dict(data))

    def test_a_written_policy_reads_back_the_same(self) -> None:
        """The round trip is the whole point of recording the feature names:
        what training saved is what the room runs."""
        policy = rl.LinearPolicy(weights(rest=0.5, cool=-2.0, above=1.25))
        data = rl.policy_to_dict(policy)
        self.assertEqual(data["version"], 1)
        self.assertEqual(list(data["features"]), list(rl.FEATURE_NAMES))
        self.assertEqual(list(data["weights"]), list(policy.weights))
        self.assertEqual(rl.policy_from_dict(data), policy)
        s = rl.situation(inputs())
        for allowed in ([REST, COOL, DRY], [DRY, COOL, REST]):
            self.assertEqual(
                rl.policy_from_dict(data).choose(s, allowed),  # type: ignore[union-attr]
                policy.choose(s, allowed),
            )


class ProposingBesideThePlan(unittest.TestCase):
    """The learned controller has no policy yet [NYE]; it proposes nothing,
    and the plan and PID are in charge from the first minute (4.9, [I7])."""

    def test_without_a_policy_it_proposes_nothing(self) -> None:
        self.assertIsNone(rl.RlController().propose_action(rl.situation(inputs()), [REST, COOL]))

    def test_with_a_policy_it_proposes_an_action_the_plan_allows(self) -> None:
        """Whatever it would like, it may only name an action the plan is
        already choosing between: the alternatives bound its proposal."""
        s = rl.situation(inputs())
        learned = rl.LinearPolicy(weights(dry=1.0))
        allowed = [REST, COOL, DRY]
        proposed = rl.RlController(learned=learned).propose_action(s, allowed)
        self.assertIn(proposed, allowed)
        self.assertIs(proposed.kind, SK.DRY)  # the only weighted feature
        # and a policy that prefers what is not offered still answers from the list
        narrowed = [REST, COOL]
        self.assertIn(rl.RlController(learned=learned).propose_action(s, narrowed), narrowed)



class RateChoice(unittest.TestCase):
    def test_a_rate_policy_takes_the_action_nearest_its_rate(self) -> None:
        # the policy's output is a rate (4.9): the action taken is the allowed
        # one whose rate is nearest, so the sign still chooses the way
        weights = [0.0] * len(rl.STATE_FEATURE_NAMES)
        weights[rl.STATE_FEATURE_NAMES.index("bias")] = 3.0
        policy = rl.RatePolicy(tuple(weights))
        soft = models.PlanAction(models.StepKind.COOL, 1.0, None)
        hard = models.PlanAction(models.StepKind.COOL, 6.0, None)
        self.assertAlmostEqual(policy.rate(rl.situation(inputs())), 3.0)
        self.assertIs(policy.choose(rl.situation(inputs()), [hard, soft]), soft)


if __name__ == "__main__":
    unittest.main()
