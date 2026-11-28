"""control/: the plan, the PID, the learned controller and the arbiter (Module 5)."""

from __future__ import annotations

import dataclasses
import itertools
import math
import types
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from tests.pure._load import load

plan = load("control.plan")
pid = load("control.pid")
arb = load("control.arbiter")
control = load("control")
filt = load("model.filter")
unit = load("model.unit")
physics = load("model.physics")
models = load("models")
hci = load("hci")
hum = load("model.humidity")
SK = models.StepKind

NOW = datetime(2026, 1, 10, 10, 0, tzinfo=UTC)
FIVE = timedelta(minutes=5)
E_ROOM = hci.vapour_pressure(24.0, 50.0)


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
        "draw_for_rate": lambda r: 0.3 * abs(r),  # a draw is never negative; the sign picks the curve
        "modes": frozenset({"cool", "heat", "dry", "fan_only"}),
        "blind_control": False,
        "transmission_now": 1.0,
    }
    base.update(kw)
    return plan.PlanInputs(**base)


def index_of(t: float) -> float:
    return t + 0.33 * E_ROOM - 4.0 + 1.0


class Actions(unittest.TestCase):
    def test_candidates(self) -> None:
        acts = plan.candidate_actions(inputs(), 1.0)
        kinds = {a.kind for a in acts}
        self.assertEqual(kinds, {SK.REST, SK.COOL, SK.HEAT})  # dry needs a moisture model [D103]
        cool = sorted(a.rate for a in acts if a.kind is SK.COOL)
        self.assertEqual(cool, [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])  # ln 1 curve: 1..6 from U_min
        self.assertEqual(sorted(-a.rate for a in acts if a.kind is SK.HEAT), [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])

    def test_u_min_between_curve_points(self) -> None:
        cool = sorted(a.rate for a in plan.candidate_actions(inputs(), 2.5) if a.kind is SK.COOL)
        self.assertEqual(cool, [2.5, 3.0, 4.0, 5.0, 6.0])

    def test_only_advertised_modes_no_heat_when_waking_ceiling(self) -> None:
        acts = plan.candidate_actions(inputs(modes=frozenset({"cool", "fan_only"})), 1.0)
        self.assertEqual({a.kind for a in acts}, {SK.REST, SK.COOL})
        acts = plan.candidate_actions(inputs(waking=True), 1.0)
        self.assertNotIn(SK.HEAT, {a.kind for a in acts})
        acts = plan.candidate_actions(inputs(ceiling=2.5), 1.0)
        self.assertEqual(max(abs(a.rate) for a in acts), 2.0)
        acts = plan.candidate_actions(inputs(ceiling=0.5), 1.0)
        self.assertEqual({a.kind for a in acts}, {SK.REST})

    def test_blinds_triple_the_actions(self) -> None:
        acts = plan.candidate_actions(inputs(blind_control=True), 1.0)
        self.assertEqual({a.blinds_closed for a in acts}, {None, True, False})
        self.assertEqual(len(acts), 3 * len(plan.candidate_actions(inputs(), 1.0)))

    def test_blinds_are_left_alone_without_sun_on_the_glass(self) -> None:
        """No sun on the glass, or none that can be said: the plan never moves
        the blinds; with sun on the glass it always decides them [D023]."""
        p = plan.make_plan(inputs(heat=heat(25.0), blind_control=True, conditions=conds(outdoor=27.0, sun=False)))
        self.assertTrue(all(a.blinds_closed is None for a in p.actions))
        p = plan.make_plan(inputs(heat=heat(25.0), blind_control=True, conditions=conds(outdoor=27.0, sun=True)))
        self.assertTrue(all(a.blinds_closed is not None for a in p.actions))
        # sun on the glass for the first three hours only: decided then, left alone after
        mixed = [plan.Conditions(c.time, c.hour, c.outdoor, c.outdoor_rh, i < 36, c.f_clear)
                 for i, c in enumerate(conds(outdoor=27.0))]
        p = plan.make_plan(inputs(heat=heat(25.0), blind_control=True, conditions=mixed))
        self.assertEqual([a.blinds_closed is not None for a in p.actions], [True] * 6 + [False] * 6)

    def test_blind_choices_offered_follow_the_sun_on_the_glass(self) -> None:
        """What is offered, not only what wins: with no sun on the glass no
        first action moves the blinds, and with sun on it every one does;
        sun at any point of a step counts for the step [D023]."""
        def offered(cs: list[Any]) -> set[bool | None]:
            p = plan.make_plan(inputs(heat=heat(25.0), blind_control=True, conditions=cs))
            return {p.first.blinds_closed, *(a.blinds_closed for a, _ in p.alternatives)}
        self.assertEqual(offered(conds(outdoor=27.0, sun=False)), {None})
        self.assertEqual(offered(conds(outdoor=27.0, sun=True)), {True, False})
        first_point_only = [plan.Conditions(c.time, c.hour, c.outdoor, c.outdoor_rh, i == 0, c.f_clear)
                            for i, c in enumerate(conds(outdoor=27.0))]
        self.assertEqual(offered(first_point_only), {True, False})


class NothingLeftToCarryOn(unittest.TestCase):
    """The minimum run binds only where the running kind can carry on
    [D016]; otherwise the plan may rest and Limits holds the stop."""

    def test_a_waking_room_that_was_heating_is_not_cooled(self) -> None:
        inp = inputs(heat=heat(18.5), bands=bands(21.0, 24.0), waking=True, compressor_running=True,
                     running_since=NOW - timedelta(minutes=5), last_kind=SK.HEAT)
        self.assertIs(plan.make_plan(inp).first.kind, SK.REST)  # [D085]

    def test_a_heat_only_unit_waking_has_a_plan(self) -> None:
        inp = inputs(heat=heat(18.5), bands=bands(21.0, 24.0), waking=True, compressor_running=True,
                     running_since=NOW - timedelta(minutes=5), last_kind=SK.HEAT,
                     modes=frozenset({"heat", "fan_only"}))
        self.assertIs(plan.make_plan(inp).first.kind, SK.REST)

    def test_a_ceiling_below_the_lowest_rate_has_a_plan(self) -> None:
        inp = inputs(heat=heat(27.0), compressor_running=True, running_since=NOW - timedelta(minutes=3),
                     last_kind=SK.COOL, ceiling=0.5)
        self.assertIs(plan.make_plan(inp).first.kind, SK.REST)

    def test_carrying_on_is_still_required_where_it_can(self) -> None:
        inp = inputs(heat=heat(23.0), compressor_running=True, running_since=NOW - timedelta(minutes=3),
                     last_kind=SK.COOL)
        self.assertNotEqual(plan.make_plan(inp).first.kind, SK.REST)


class HeatingHasItsOwnFloor(unittest.TestCase):
    def test_heating_is_offered_from_the_heating_curves_lowest_rate(self) -> None:
        """Heating is never offered below what its own curve can do, nor
        cooling held up by heating's floor [D100]."""
        h = heat()
        h.z[physics.I_COOL] = math.log(0.3)
        h.z[physics.I_HEAT] = math.log(1.2)
        fig = physics.figures(h.z)
        inp = inputs(heat=h, unit=unit.UnitModel())
        p_cool, p_heat = inp.unit.lowest_rate(fig, 1), inp.unit.lowest_rate(fig, -1)
        acts = plan.candidate_actions(inp, p_cool, p_heat)
        self.assertAlmostEqual(min(-a.rate for a in acts if a.kind is SK.HEAT), p_heat)
        self.assertAlmostEqual(min(a.rate for a in acts if a.kind is SK.COOL), p_cool)
        self.assertLess(p_cool, p_heat)

    def test_the_plan_heats_at_or_above_the_heating_floor(self) -> None:
        h = heat(18.5)
        h.z[physics.I_COOL] = math.log(0.3)
        h.z[physics.I_HEAT] = math.log(1.2)
        floor = unit.UnitModel().lowest_rate(physics.figures(h.z), -1)
        p = plan.make_plan(inputs(heat=h, bands=bands(21.0, 24.0), unit=unit.UnitModel()))
        rates = [-a.rate for a in (p.first, *(a for a, _ in p.alternatives)) if a.kind is SK.HEAT]
        self.assertTrue(rates)
        self.assertGreaterEqual(min(rates), floor - 1e-9)


class HeatingIsPricedOnItsOwnCurve(unittest.TestCase):
    def test_heating_rates_reach_the_draw_with_their_sign(self) -> None:
        """The draw function picks the heating curve from a negative rate
        (unit.py effort_for_rate) [D028]."""
        seen: list[float] = []

        def draw(r: float) -> float:
            seen.append(r)
            return 0.3 * abs(r)

        plan.make_plan(inputs(draw_for_rate=draw))
        self.assertTrue(any(r < 0 for r in seen))
        self.assertTrue(any(r > 0 for r in seen))

    def test_a_unit_that_only_heats_is_weighed_on_heating(self) -> None:
        seen: list[float] = []

        def draw(r: float) -> float:
            seen.append(r)
            return 0.3 * abs(r)

        plan.make_plan(inputs(draw_for_rate=draw, modes=frozenset({"heat", "fan_only"})))
        self.assertTrue(seen and all(r <= 0 for r in seen))


class CeilingEachWay(unittest.TestCase):
    def test_heating_is_held_to_its_own_ceiling(self) -> None:
        """Cooling and dry are held to the ceiling, heating to the heating
        ceiling for the same allowance [D041]."""
        inp = inputs(ceiling=2.0, ceiling_heat=4.0)
        acts = plan.candidate_actions(inp, 1.0, 1.0)
        self.assertLessEqual(max(a.rate for a in acts if a.kind is SK.COOL), 2.0)
        self.assertLessEqual(max(-a.rate for a in acts if a.kind is SK.HEAT), 4.0)
        self.assertGreater(max(-a.rate for a in acts if a.kind is SK.HEAT), 2.0)
        same = plan.candidate_actions(inputs(ceiling=2.0), 1.0, 1.0)
        self.assertLessEqual(max(-a.rate for a in same if a.kind is SK.HEAT), 2.0)  # none given: the ceiling


def starts_in(actions: Any, already_running: bool = False) -> int:
    """Starts in a plan: each run begun from rest, and each change of running
    kind while running, since the unit stops its compressor to change mode
    (cool and dry are different modes) [D016][D103].

    already_running: the unit is running now, so the run it is in did not
    start within this plan."""
    n, kind, seen = 0, None, False
    for a in actions:
        if a.kind in (SK.COOL, SK.DRY, SK.HEAT):
            if kind != a.kind and not (already_running and not seen):
                n += 1
            kind, seen = a.kind, True
        else:
            kind = None
    return n


class DryIsPricedByTheMoistureModel(unittest.TestCase):
    """Dry is a mode of its own, and its benefit is latent, so it is offered
    only where the moisture model can price that benefit. No humidity
    threshold: where the filter is present the optimiser decides [D103]."""

    def test_no_dry_without_a_humidity_model(self) -> None:
        acts = plan.candidate_actions(inputs(), 1.0)
        self.assertNotIn(SK.DRY, {a.kind for a in acts})

    def test_dry_is_offered_when_the_model_can_price_it(self) -> None:
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        acts = plan.candidate_actions(inputs(humidity=hum), 1.0)
        self.assertIn(SK.DRY, {a.kind for a in acts})
        # dry's own curve: 0.4 C/h a step from the start, so 0.4 to 2.4 [D109]
        self.assertEqual([round(a.rate, 3) for a in acts if a.kind is SK.DRY], [0.4, 0.8, 1.2, 1.6, 2.0, 2.4])

    def test_cooling_does_not_alternate_with_dry_while_running(self) -> None:
        """The living room on 10 November: inside its band, 55-59 % RH, and
        the plan swapped cool and dry 32 times in nine hours. Each swap is a
        mode change and a compressor stop [D103]."""
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        p = plan.make_plan(inputs(
            heat=heat(26.0), humidity=hum, bands=bands(23.0, 25.5), conditions=conds(outdoor=24.0),
            compressor_running=True, last_kind=SK.COOL, running_since=NOW - timedelta(minutes=30),
        ))
        kinds = [a.kind for a in p.actions]
        swaps = sum(1 for a, b in itertools.pairwise(kinds)
                    if a in (SK.COOL, SK.DRY) and b in (SK.COOL, SK.DRY) and a is not b)
        self.assertEqual(swaps, 0, [(a.kind.value, a.rate) for a in p.actions])
        self.assertEqual(p.starts, starts_in(p.actions, already_running=True),
                         [(a.kind.value, a.rate) for a in p.actions])

    def test_a_cool_to_dry_mode_change_returns_the_coils_moisture(self) -> None:
        """A cool-to-dry change stops the compressor [D103], so the coil gives
        moisture back for 15 minutes [D060]. The plan already charges the
        start; without the rebound it priced the mode change as though the
        compressor had never stopped, then chose dry while the room was in
        band and let humidity carry it above the band top."""
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        inp = inputs(heat=heat(25.0), humidity=hum)
        fx = plan._fixed(inp)
        start = plan._Node(t=inp.heat.z[0], m=inp.heat.z[1], e=E_ROOM, outside=0.0, comfort=0.0,
                           energy=0.0, starts=0, running=True, last_kind=SK.COOL, rebound=0,
                           c_start=0.0, u=0.0, way=1)
        action = plan.PlanAction(SK.DRY, 1.2, None)
        dry = plan._extend(start, action, 0, inp, fx, 1.0, 0.9)
        # One field at a time: a wet coil that is not running, and a running
        # coil whose kind is not wet, both give no rebound. A single-point step
        # leaves the rebound counter readable (a full step spends all three).
        not_running = dataclasses.replace(start, running=False)
        not_wet = dataclasses.replace(start, last_kind=SK.REST)
        dry_to_cool = dataclasses.replace(start, last_kind=SK.DRY)
        cool_action = plan.PlanAction(SK.COOL, 1.2, None)
        with patch.object(plan, "PLAN_POINTS_PER_STEP", 1):
            step_dry = plan._extend(start, action, 0, inp, fx, 1.0, 0.9)
            step_idle = plan._extend(not_running, action, 0, inp, fx, 1.0, 0.9)
            step_plain = plan._extend(not_wet, action, 0, inp, fx, 1.0, 0.9)
            step_reverse = plan._extend(dry_to_cool, cool_action, 0, inp, fx, 1.0, 0.9)
            step_same = plan._extend(start, cool_action, 0, inp, fx, 1.0, 0.9)
        self.assertEqual(step_dry.rebound, plan._REBOUND_STEPS - 1)
        self.assertEqual(step_idle.rebound, 0)
        self.assertEqual(step_plain.rebound, 0)
        self.assertEqual(step_reverse.rebound, 0)  # D116 charges only cool to dry
        self.assertEqual(step_same.rebound, 0)  # cool to cool is not a stop
        plain = plan._extend(not_wet, action, 0, inp, fx, 1.0, 0.9)
        # The HCI pair is the end-to-end effect, including the start this
        # change also charges; the counters above isolate the cause.
        self.assertGreater(dry.points[0].hci, plain.points[0].hci)
        self.assertGreater(dry.points[2].hci, plain.points[2].hci)

    def test_the_plan_stays_on_cool_when_a_switch_to_dry_would_pay_the_rebound(self) -> None:
        """A room near the band top used to change from cool to dry: dry was
        cheap, and the coil's moisture return from that stop was missing. The
        stop is real [D103] and its rebound is priced [D060], so the optimiser
        now keeps cooling instead of handing the room to humidity."""
        e = hci.vapour_pressure(24.5, 48.0)
        h = load("model.humidity").HumidityFilter.start(e)
        h.z[hum.H_LN_DRY] = math.log(2.0)
        p = plan.make_plan(inputs(
            heat=heat(24.5), humidity=h, e_now=e, bands=bands(22.5, 25.0), conditions=conds(outdoor=22.0),
            compressor_running=True, last_kind=SK.COOL, running_since=NOW - timedelta(minutes=30),
        ))
        self.assertIs(p.first.kind, SK.COOL)


class DryHasItsOwnCurve(unittest.TestCase):
    """Dry is a mode of its own with a curve of its own, and the plan asks
    for the rate the room needs rather than always the floor [D109]. The
    office on 14 November 2026: dry at the floor took the room nowhere
    (living room +0.65 C/h, office +0.14) and dry at an effort of 6-7 took
    it down 2.56 C/h. One rate could not say both; a curve can, and the
    plan now offers dry from its first step to its top."""

    def dry_plan(self, step: float) -> Any:
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        return plan.make_plan(inputs(
            heat=heat(26.0, dry=step), humidity=hum, bands=bands(23.0, 25.5), conditions=conds(outdoor=26.0),
            modes=frozenset({"dry", "fan_only"}),
            compressor_running=False, last_kind=SK.REST, stopped_since=NOW - timedelta(minutes=30),
        ))

    def test_a_steeper_dry_curve_cools_the_forecast_more(self) -> None:
        gentle = self.dry_plan(0.4)
        steep = self.dry_plan(1.2)
        self.assertIs(gentle.first.kind, SK.DRY)
        self.assertIs(steep.first.kind, SK.DRY)
        self.assertGreater(gentle.points[-1].hci, steep.points[-1].hci)

    def test_the_plan_asks_dry_for_more_than_its_first_step(self) -> None:
        p = self.dry_plan(0.4)
        asked = [a.rate for a in p.actions if a.kind is SK.DRY]
        self.assertGreater(max(asked), 0.4, p.actions)

    def test_a_power_ceiling_is_read_on_dry_effort_not_its_rate(self) -> None:
        """A dry rate asks more effort than the same cooling rate, so the
        ceiling set in cooling rates must be applied to that effort: dry can
        never be given a ceiling it would exceed [D037][D109]."""
        fig = physics.figures(heat(26.0, dry=0.4).z)
        self.assertEqual([round(r, 3) for r in plan.dry_rates(fig, math.inf)], [0.4, 0.8, 1.2, 1.6, 2.0, 2.4])
        # the ceiling is a cooling rate: 3.0 C/h is an effort of 1.5, and dry
        # at that effort is 1.2 C/h, so dry above 1.2 asks more power than the
        # ceiling allows
        self.assertEqual([round(r, 3) for r in plan.dry_rates(fig, 3.0)], [0.4, 0.8, 1.2])
        self.assertEqual(plan.dry_rates(fig, 0.9), [])  # below cooling's first point


class ThePlanSaysWhyItCouldNotAct(unittest.TestCase):
    """The plan records why step 0 could not be each kind it was barred from,
    so a night can tell a rest the plan chose from one the unit forced
    [D006]. On 13-14 November the living room rested at 02:15 and 04:25 with
    45 and 50 minutes forecast outside its band, and the history could not
    say why."""

    def test_a_stopped_unit_says_it_is_inside_its_minimum_rest(self) -> None:
        p = plan.make_plan(inputs(
            heat=heat(26.0), bands=bands(23.0, 25.5), conditions=conds(outdoor=26.0),
            compressor_running=False, last_kind=SK.COOL, stopped_since=NOW - timedelta(minutes=2),
        ))
        why = dict(p.first_blocked)
        self.assertIs(p.first.kind, SK.REST)
        self.assertIn(SK.COOL, why)
        self.assertIn("minimum rest", why[SK.COOL])
        self.assertIn("3 min left", why[SK.COOL])
        self.assertNotIn(SK.REST, why)  # resting itself is allowed

    def test_a_running_unit_says_it_has_not_run_its_minimum_run(self) -> None:
        p = plan.make_plan(inputs(
            heat=heat(23.0), bands=bands(23.0, 25.5), conditions=conds(outdoor=26.0),
            compressor_running=True, last_kind=SK.COOL, running_since=NOW - timedelta(minutes=2),
        ))
        why = dict(p.first_blocked)
        self.assertIn(SK.REST, why)
        self.assertIn("minimum run", why[SK.REST])

    def test_a_plan_that_may_cool_says_nothing_was_barred(self) -> None:
        p = plan.make_plan(inputs(
            heat=heat(26.5), bands=bands(23.0, 25.5), conditions=conds(outdoor=26.0),
            compressor_running=True, last_kind=SK.COOL, running_since=NOW - timedelta(minutes=30),
        ))
        self.assertNotIn(SK.COOL, dict(p.first_blocked))


class PlanStartsFromTheMeasuredRoom(unittest.TestCase):
    """The plan's forecast must start from the room the band rule measures,
    not from the moisture filter's own estimate, which can sit below the
    reading (a short-cycling unit, a filter still settling). On 13 November
    the office's filter estimate read the room at its band centre while the
    room measured above its band, and the plan rested while the room was
    plainly over it [D074][D055]."""

    def test_an_out_of_band_room_is_not_rested(self) -> None:
        # the filter's e (14.39) puts the room at the band centre; the measured
        # e_now (22.7) puts it well above the band. The plan must act on the
        # measured room, so its first action cannot be rest.
        hum = load("model.humidity").HumidityFilter.start(14.39)
        p = plan.make_plan(inputs(
            heat=heat(26.5), humidity=hum, e_now=22.7,
            bands=bands(26.0, 28.5), conditions=conds(outdoor=26.5),
        ))
        self.assertIsNot(p.first.kind, SK.REST,
                         [(a.kind.value, a.rate) for a in p.actions])


class NoTurnInsideTheBand(unittest.TestCase):
    """Never heat after a cooling cycle, never cool after a heating cycle
    [D102]. The cycle is the run: a running unit is not turned the other way.
    Once it has rested, the plan first forecasts the room with the unit
    resting, and turns it the other way only if that rest forecast does not
    bring the room back inside its band. An overshoot the room's own drift
    will undo is never answered with a reversal."""

    def test_a_running_cooling_unit_is_not_turned_to_heating(self) -> None:
        # the living room at 04:20 on 8 November: just under the centre after
        # cooling, a 19.5 C night
        f = heat(22.6)
        running = {"compressor_running": True, "last_kind": SK.COOL,
                   "running_since": NOW - timedelta(minutes=30)}
        p = plan.make_plan(inputs(heat=f, bands=bands(23.0, 25.5), conditions=conds(outdoor=19.5), **running))
        self.assertIsNot(p.first.kind, SK.HEAT)

    def test_a_running_heating_unit_is_not_turned_to_cooling(self) -> None:
        f = heat(25.0)
        running = {"compressor_running": True, "last_kind": SK.HEAT,
                   "running_since": NOW - timedelta(minutes=30)}
        p = plan.make_plan(inputs(heat=f, bands=bands(23.0, 26.0), conditions=conds(outdoor=27.0), **running))
        self.assertNotIn(p.first.kind, (SK.COOL, SK.DRY))

    def test_a_cool_room_inside_its_band_is_not_heated(self) -> None:
        # 0.65 under the centre after cooling, but still inside the band: rest
        # would keep it there, so the plan rests rather than reversing. Before
        # this rule it heated on the first step.
        p = plan.make_plan(inputs(heat=heat(23.2), bands=bands(23.0, 25.5), conditions=conds(outdoor=18.0),
                                  compressor_running=False, last_kind=SK.REST, last_way=1))
        self.assertIsNot(p.first.kind, SK.HEAT)

    def test_a_warm_room_inside_its_band_is_not_cooled(self) -> None:
        # the other way: 0.35 over the centre after heating, still inside the
        # band, and rest would keep it there
        p = plan.make_plan(inputs(heat=heat(24.6), bands=bands(23.0, 25.5), conditions=conds(outdoor=24.5),
                                  compressor_running=False, last_kind=SK.REST, last_way=-1))
        self.assertNotIn(p.first.kind, (SK.COOL, SK.DRY))

    def test_a_cold_room_the_rest_forecast_does_not_recover_may_be_heated(self) -> None:
        # under the band and a cold night: resting would leave it outside, so
        # the plan may turn the unit to heating even though it last cooled
        p = plan.make_plan(inputs(heat=heat(22.0), bands=bands(23.0, 25.5), conditions=conds(outdoor=10.0),
                                  compressor_running=False, last_kind=SK.REST, last_way=1))
        self.assertIs(p.first.kind, SK.HEAT)

    def test_a_hot_room_the_rest_forecast_does_not_recover_may_be_cooled(self) -> None:
        p = plan.make_plan(inputs(heat=heat(26.0), bands=bands(23.0, 25.5), conditions=conds(outdoor=35.0),
                                  compressor_running=False, last_kind=SK.REST, last_way=-1))
        self.assertIs(p.first.kind, SK.COOL)

    def test_unknown_last_way_falls_back_to_last_kind_to_block_reversal(self) -> None:
        """When the unit's actual direction cannot be read, the plan's last
        kind still tells us which way it was commanding. A cool room that rest
        would bring back inside its band must not be heated just because
        last_way happened to be unknown [D102]."""
        p = plan.make_plan(inputs(heat=heat(22.6), bands=bands(23.0, 25.5), conditions=conds(outdoor=24.0),
                                   compressor_running=False, last_kind=SK.COOL, last_way=0))
        self.assertIsNot(p.first.kind, SK.HEAT)

    def test_unknown_last_way_falls_back_to_last_kind_to_allow_genuine_need(self) -> None:
        """The fallback is only there to block unneeded reversals: a cold room
        on a cold night is still heated when rest would not recover it [D102]."""
        p = plan.make_plan(inputs(heat=heat(22.0), bands=bands(23.0, 25.5), conditions=conds(outdoor=10.0),
                                   compressor_running=False, last_kind=SK.COOL, last_way=0))
        self.assertIs(p.first.kind, SK.HEAT)

    def test_a_room_barely_below_band_and_heading_back_is_not_heated(self) -> None:
        """The office on 9 November at 01:10: 25.8 in a 26.0-28.5 band, a warm
        day outside, and the plan heated at -5 C/h. A room whose rest forecast
        narrows the gap is heading back, and must be left to drift [D102]."""
        p = plan.make_plan(inputs(heat=heat(25.8), bands=bands(26.0, 28.5), conditions=conds(outdoor=29.0),
                                   compressor_running=False, last_kind=SK.COOL, last_way=0))
        self.assertIsNot(p.first.kind, SK.HEAT)

    def test_observed_readings_heading_back_are_trusted_over_a_cool_forecast(self) -> None:
        """The office on 9 November: the readings rose from 25.3 to 25.95 over
        half an hour while the model forecast cooling, and the plan heated at
        -5 C/h. The rest decision must use what the room actually did, not
        only what the model expected [D102]."""
        f = heat(24.9)  # about 25.8 HCI at the fixture humidity
        f.recent.clear()
        for i in range(6):  # half an hour of rising readings, 24.4 to 24.9 C
            f.recent.append(types.SimpleNamespace(predicted_t=24.4 + 0.1 * i, innovation=0.0))
        p = plan.make_plan(inputs(heat=f, bands=bands(26.0, 28.5), conditions=conds(outdoor=24.0),
                                   compressor_running=False, last_kind=SK.COOL, last_way=1))
        self.assertIsNot(p.first.kind, SK.HEAT)


class FirstStep(unittest.TestCase):
    def test_no_reversal_while_running(self) -> None:
        """A running unit is not turned the other way in the first step: it
        rests first [D016]."""
        heat_a = models.PlanAction(SK.HEAT, -1.0, None)
        cool = models.PlanAction(SK.COOL, 2.0, None)
        running = {"compressor_running": True, "last_kind": SK.COOL,
                   "running_since": NOW - timedelta(minutes=30)}
        self.assertIsNotNone(plan._first_bar(inputs(**running), heat_a))
        self.assertIsNone(plan._first_bar(inputs(**running), cool))
        self.assertIsNone(plan._first_bar(inputs(**{**running, "last_kind": SK.DRY}), cool))

    def test_minimum_rest_and_run(self) -> None:
        cool = models.PlanAction(SK.COOL, 2.0, None)
        rest = models.PlanAction(SK.REST, 0.0, None)
        self.assertIsNotNone(plan._first_bar(inputs(stopped_since=NOW - timedelta(minutes=4)), cool))
        self.assertIsNone(plan._first_bar(inputs(stopped_since=NOW - timedelta(minutes=5)), cool))
        running = {"compressor_running": True, "last_kind": SK.COOL}
        self.assertIsNotNone(plan._first_bar(inputs(running_since=NOW - timedelta(minutes=9), **running), rest))
        self.assertIsNone(plan._first_bar(inputs(running_since=NOW - timedelta(minutes=10), **running), rest))


class Plans(unittest.TestCase):
    def test_shape_and_costs(self) -> None:
        p = plan.make_plan(inputs(prices=[2.0] * 12, p_max=2.0))
        self.assertEqual((len(p.actions), len(p.points)), (12, 72))
        self.assertAlmostEqual(p.w, 2.0 * 0.3 * 1.0)  # p_max x draw at U_min [I4][Der]
        self.assertAlmostEqual(p.c_start, 0.5 * 2.0 * 0.3 * 1.0)  # 0.5 p_max D1 x 1 h
        self.assertAlmostEqual(p.start_cost, p.starts * p.c_start)
        energy = sum(2.0 * 0.3 * abs(a.rate) * 0.5 for a in p.actions if a.kind in (SK.COOL, SK.HEAT, SK.DRY))
        self.assertAlmostEqual(p.energy_cost, energy)
        self.assertTrue(p.alternatives)
        with self.assertRaises(ValueError):
            plan.make_plan(inputs(conditions=conds()[:10]))

    def test_hot_room_is_cooled(self) -> None:
        # starting above the band: the plan cools at once, and leaves the band
        # no later than the unit allows
        p = plan.make_plan(inputs(heat=heat(26.5), conditions=conds(outdoor=33.0)))
        self.assertIs(p.first.kind, SK.COOL)
        self.assertFalse(any(pt.outside for pt in p.points[12:]))

    def test_weather_does_the_work(self) -> None:
        # warm room, cool evening outside: resting brings it to the centre for nothing
        t_centre = 25.5 - (0.33 * E_ROOM - 4.0)
        p = plan.make_plan(inputs(heat=heat(t_centre + 0.8), conditions=conds(outdoor=t_centre - 3.0)))
        self.assertIs(p.first.kind, SK.REST)
        self.assertLess(p.points[5].t, t_centre + 0.8)

    def plan_for(self, vent: float, **kw: Any) -> Any:
        return plan.make_plan(inputs(heat=heat(28.5, vent=vent), bands=bands(24.0, 27.0),
                                     conditions=conds(outdoor=24.5), **kw))

    def test_free_cooling_follows_the_learned_coupling(self) -> None:
        """FREE COOLING is the model's own counterfactual: the room with an
        opening open and the unit resting, against the plan, over the same
        window and by the same cost [D073][D105]."""
        self.assertTrue(self.plan_for(1.0).free_cooling_advised)

    def test_a_sealed_room_is_not_advised_to_open_up(self) -> None:
        """A room whose opening changes nothing with outdoors is not advised
        to open one: the learned vent figure is near zero, so the opening
        moves the room by less than the forecast's own uncertainty [D105]."""
        self.assertFalse(self.plan_for(0.001).free_cooling_advised)

    def test_nothing_is_advised_while_an_opening_is_open(self) -> None:
        self.assertFalse(self.plan_for(1.0, opening=1.0).free_cooling_advised)

    def test_damp_outdoor_air_is_not_advised(self) -> None:
        """The model has no learned moisture coupling for an opening, so the
        dew point stays a measured constraint on the advice [D105]."""
        self.assertFalse(self.plan_for(1.0, outdoor_air_dry=False).free_cooling_advised)

    def test_no_heating_while_the_weather_warms_the_room(self) -> None:
        t_centre = 25.5 - (0.33 * E_ROOM - 4.0)
        p = plan.make_plan(inputs(heat=heat(t_centre - 1.0), conditions=conds(outdoor=t_centre + 8.0)))
        self.assertNotIn(SK.HEAT, {a.kind for a in p.actions})

    def test_blinds_before_the_compressor(self) -> None:
        p = plan.make_plan(inputs(heat=heat(25.0), blind_control=True, conditions=conds(outdoor=27.0, sun=True)))
        self.assertTrue(p.first.blinds_closed)

    def test_a_cheaper_hour_is_used(self) -> None:
        t_centre = 25.5 - (0.33 * E_ROOM - 4.0)
        warm = inputs(heat=heat(t_centre), conditions=conds(outdoor=27.0))
        flat = plan.make_plan(warm)
        dear_now = plan.make_plan(dataclasses.replace(warm, prices=[5.0] * 4 + [0.0] * 8, p_max=5.0))
        def ran(p: Any, j: int) -> bool:
            return bool(p.actions[j].kind in (SK.COOL, SK.DRY))

        self.assertTrue(any(ran(flat, j) for j in range(4)))
        self.assertFalse(any(ran(dear_now, j) for j in range(4)))
        self.assertTrue(any(ran(dear_now, j) for j in range(4, 12)))

    def test_comfort_before_cost(self) -> None:
        # a dear tariff never buys time outside the band [D008]
        p = plan.make_plan(inputs(heat=heat(27.0), conditions=conds(outdoor=35.0), prices=[50.0] * 12,
                                  p_max=50.0))
        self.assertIs(p.first.kind, SK.COOL)

    def test_points_not_required_are_not_scored(self) -> None:
        hot = {"heat": heat(28.0), "conditions": conds(outdoor=30.0)}
        later = plan.make_plan(inputs(bands=bands(required_from=48), **hot))
        self.assertEqual(sum(1 for pt in later.points if pt.outside and pt.time <= NOW + 48 * FIVE), 0)
        self.assertNotIn(SK.COOL, {a.kind for a in later.actions[:2]})

    def test_margin_of_one_sigma(self) -> None:
        f = heat(26.0)
        p = plan.make_plan(inputs(heat=f, modes=frozenset({"fan_only"}), conditions=conds(outdoor=26.0)))
        for pt in p.points:
            near = pt.hci > 27.0 - pt.sigma_hci or pt.hci < 24.0 + pt.sigma_hci
            self.assertEqual(pt.outside, near)
            self.assertLessEqual(pt.sigma_hci, 0.75)
        self.assertGreater(p.points[-1].sigma_hci, p.points[0].sigma_hci)

    def test_the_margin_is_the_rooms_uncertainty_not_the_sensors(self) -> None:
        """The margin is the room's forecast uncertainty: the sensor's noise
        R does not widen it, and it is held to half the band's half-width,
        so a band always has an inside to aim for [Der][Set]."""
        quiet, noisy = heat(25.0), heat(25.0)
        noisy.noise = 2.17  # the learned R the review found
        a = plan.make_plan(inputs(heat=quiet, modes=frozenset({"fan_only"}), conditions=conds(outdoor=26.0)))
        b = plan.make_plan(inputs(heat=noisy, modes=frozenset({"fan_only"}), conditions=conds(outdoor=26.0)))
        self.assertEqual([pt.sigma_hci for pt in a.points], [pt.sigma_hci for pt in b.points])
        wide = heat(25.0)
        wide.p[0][0] = 25.0
        c = plan.make_plan(inputs(heat=wide, modes=frozenset({"fan_only"}), conditions=conds(outdoor=26.0)))
        self.assertTrue(all(pt.sigma_hci <= 0.5 * 1.5 + 1e-12 for pt in c.points))

    def test_the_unit_reaches_its_rate_through_its_lag(self) -> None:
        """The plan starts from the unit's rate now and reaches each step's
        rate through its delay and lag, taken as one lag of their sum; with
        the humidity filter too, whose own figures must not stand in [Der]."""
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        inp = inputs(heat=heat(26.5), humidity=hum, conditions=conds(outdoor=33.0))
        fx = plan._fixed(inp)
        fig = physics.figures(inp.heat.z)
        tau = (fig.lag_min + fig.delay_min) / 60.0
        self.assertAlmostEqual(fx.u_decay, math.exp(-(5 / 60) / tau), places=12)
        start = plan._Node(t=inp.heat.z[0], m=inp.heat.z[1], e=E_ROOM, outside=0.0, comfort=0.0, energy=0.0,
                           starts=0, running=False, last_kind=SK.REST, rebound=0, c_start=0.0, u=0.0)
        n = plan._extend(start, plan.PlanAction(SK.COOL, 3.0, None), 0, inp, fx, 1.0, 0.9)
        self.assertAlmostEqual(n.u, 3.0 * (1.0 - fx.u_decay ** 6), places=12)
        p0, p1, _, _ = fx.phi
        g0 = fx.gam[0]
        c = inp.conditions[0]
        u_first = 3.0 * (1.0 - fx.u_mean)
        want = p0 * start.t + p1 * start.m + g0[0] * c.outdoor + g0[1] * 0.0 + g0[2] * fx.g[0] + g0[3] * u_first
        self.assertAlmostEqual(n.points[0].t, want, places=12)

    def test_a_plan_starts_from_the_units_rate_now(self) -> None:
        """A unit still cooling at 3 C/h when the plan is made goes on
        cooling through its lag, even in a plan that only rests."""
        resting, running = heat(25.0), heat(25.0)
        running.u = 3.0
        kw = {"modes": frozenset({"fan_only"}), "conditions": conds(outdoor=26.0)}
        a = plan.make_plan(inputs(heat=resting, **kw))
        b = plan.make_plan(inputs(heat=running, **kw))
        self.assertLess(b.points[0].t, a.points[0].t - 0.05)

    def test_a_tariff_at_or_below_zero_still_values_comfort(self) -> None:
        """Prices at or below zero throughout: the comfort weight and the
        start cost take the price of no tariff, 1, so comfort is still
        wanted and starts still cost [Prop]."""
        p = plan.make_plan(inputs(prices=[-0.05] * 12, p_max=-0.05))
        self.assertGreater(p.w, 0.0)
        self.assertGreater(p.c_start, 0.0)

    def test_comfort_cost_in_half_bands(self) -> None:
        p = plan.make_plan(inputs(modes=frozenset({"fan_only"}), heat=heat(25.0), conditions=conds(outdoor=26.0)))
        want = sum(p.w * ((pt.hci - 25.5) / 1.5) ** 2 / 12 for pt in p.points)
        self.assertAlmostEqual(p.comfort_cost, want, places=9)

    def test_inside_but_within_sigma_counts_as_outside(self) -> None:
        f = heat(25.0)
        f.p[0][0] = 0.09  # sigma about 0.3 C
        t = 26.9 - (0.33 * E_ROOM - 4.0)  # index 26.9, inside a band topping at 27
        f.z[0] = f.z[1] = t
        p = plan.make_plan(inputs(heat=f, modes=frozenset({"fan_only"}), conditions=conds(outdoor=t)))
        first = p.points[0]
        self.assertLess(first.hci, 27.0)
        self.assertTrue(first.outside)

    def test_coil_rebound_after_cooling(self) -> None:
        hum = load("model.humidity").HumidityFilter.start(E_ROOM)
        base = {"humidity": hum, "modes": frozenset({"fan_only"}), "heat": heat(25.0)}
        after = plan.make_plan(inputs(compressor_running=True, last_kind=SK.COOL, **base))
        rested = plan.make_plan(inputs(**base))
        self.assertGreater(after.points[2].hci, rested.points[2].hci)
        self.assertAlmostEqual(after.points[5].hci - rested.points[5].hci,
                               after.points[5].hci - rested.points[5].hci)

    def test_closed_blinds_pass_15_percent(self) -> None:
        p = plan.make_plan(inputs(modes=frozenset({"fan_only"}), heat=heat(25.0), blind_control=True,
                                  conditions=conds(outdoor=25.0, sun=True)))
        pt = p.points[0]
        self.assertTrue(p.first.blinds_closed)
        # closed because less sun heats the room less, not because of any
        # term in the index [D010]
        self.assertAlmostEqual(pt.hci, pt.t + 0.33 * E_ROOM - 4.0, places=9)
        shut = plan.make_plan(inputs(modes=frozenset({"fan_only"}), heat=heat(25.0), blind_control=False,
                                     transmission_now=0.15, conditions=conds(outdoor=25.0, sun=True)))
        self.assertAlmostEqual(pt.t, shut.points[0].t, places=9)

    def test_blinds_cut_the_sun_the_model_forecasts(self) -> None:
        # S = sun on the glass x f_clear x tau_blind (4.2): a closed blind
        # lets 15 % of the sun in, so the room warms less
        sun = conds(outdoor=25.0, sun=True)
        kw = {"modes": frozenset({"fan_only"}), "heat": heat(25.0), "conditions": sun}
        shut = plan.make_plan(inputs(transmission_now=0.15, **kw))
        open_ = plan.make_plan(inputs(transmission_now=1.0, **kw))
        self.assertLess(shut.points[-1].t, open_.points[-1].t)

    def test_start_cost_counts_in_the_ranking(self) -> None:
        f = heat(26.0)
        cheap = plan.make_plan(inputs(heat=f, conditions=conds(outdoor=29.0)))
        dear = plan.make_plan(inputs(heat=f, conditions=conds(outdoor=29.0), draw_for_rate=lambda r: 0.3 * abs(r) if
                                     r != 1.0 else 30.0))
        self.assertLessEqual(dear.starts, cheap.starts + 12)
        self.assertAlmostEqual(dear.c_start, 0.5 * 30.0)
        self.assertEqual(dear.starts, starts_in(dear.actions))
        self.assertLessEqual(dear.starts, 2)

    def test_a_reversal_is_a_start(self) -> None:
        """Cooling turned to heating, or back, is a stop and a start
        (decision of 6 November 2026) [D016]. The released plan counted
        none: with starts dear it swapped cool and heat 9 times and called
        it 1 start (8 November 2026)."""
        f = heat(26.0)
        for draw in (None, lambda r: 0.3 * abs(r) if r != 1.0 else 30.0):
            kw = {"draw_for_rate": draw} if draw is not None else {}
            p = plan.make_plan(inputs(heat=f, conditions=conds(outdoor=29.0), **kw))
            self.assertEqual(p.starts, starts_in(p.actions), [(a.kind.value, a.rate) for a in p.actions])

    def test_index_follows_the_forecast(self) -> None:
        # sun on the glass changes the forecast temperature, never the index's
        # formula: the index is T + 0.33 e - 4.00 at every point [D010]
        sunny = plan.make_plan(inputs(modes=frozenset({"fan_only"}), heat=heat(25.0),
                                      conditions=conds(sun=True, f_clear=0.5)))
        shade = plan.make_plan(inputs(modes=frozenset({"fan_only"}), heat=heat(25.0)))
        for pt in (sunny.points[0], sunny.points[-1], shade.points[0]):
            self.assertAlmostEqual(pt.hci, pt.t + 0.33 * E_ROOM - 4.0, places=9)
        self.assertGreater(sunny.points[-1].t, shade.points[-1].t)


class AModeChangeIsAStart(unittest.TestCase):
    """Cool and dry are different modes, and the unit stops its compressor to
    change mode, so a change of running kind costs a start [D103]."""

    def test_a_running_unit_of_unknown_kind_is_carried_on(self) -> None:
        """The unit can be seen running with no kind recorded (a restart, an
        unread head). Continuing that run is not a start: charging one gave the
        simulated loop a fourth start in a day [D103]."""
        p = plan.make_plan(inputs(heat=heat(28.0), conditions=conds(outdoor=33.0),
                                  compressor_running=True, last_kind=SK.REST,
                                  running_since=NOW - timedelta(minutes=30)))
        self.assertIs(p.first.kind, SK.COOL)
        self.assertEqual(p.starts, starts_in(p.actions, already_running=True))


class PathNow(unittest.TestCase):
    def test_interpolates(self) -> None:
        p = plan.make_plan(inputs(heat=heat(26.5), conditions=conds(outdoor=33.0)))
        t, slope = plan.path_now(p, NOW + timedelta(minutes=2.5), 26.5)
        self.assertAlmostEqual(t, (26.5 + p.points[0].t) / 2)
        self.assertAlmostEqual(slope, (p.points[0].t - 26.5) * 12)
        self.assertEqual(plan.path_now(p, NOW + timedelta(hours=7), 26.5), (p.points[-1].t, 0.0))


class ConditionsAhead(unittest.TestCase):
    def snap(self, outdoor: float | None = 22.0, forecast: tuple[Any, ...] = ()) -> Any:
        from tests.pure.sim_room import SimRoom

        return dataclasses.replace(
            SimRoom().snapshot(),
            outdoor_temperature=models.Reading(outdoor, models.ValueTag.MEASURED if outdoor else
                                               models.ValueTag.MISSING),
            outdoor_humidity=models.Reading(55.0, models.ValueTag.MEASURED),
            forecast=forecast,
        )

    def room(self, facing: str | None = None) -> Any:
        return models.RoomConfig("r", "R", (models.HeadConfig("climate.x"),), "s.t", "s.h", (24, 27), (21, 24),
                                 (24, 27), window_facing=facing)

    def test_forecast_and_fill(self) -> None:
        fc = (models.ForecastHour(NOW, 30.0, None, None, 45.0, None),)
        c = plan.conditions_ahead(self.snap(forecast=fc), self.room(), None, lambda t: 10.0, NOW)
        self.assertEqual(len(c), 72)
        self.assertEqual((c[0].outdoor, c[0].outdoor_rh), (30.0, 55.0))
        self.assertAlmostEqual(c[0].f_clear, 0.6)
        self.assertEqual((c[20].outdoor, c[20].f_clear), (22.0, 1.0))  # beyond the forecast
        self.assertFalse(c[0].sun_on_glass)  # no window direction

    def test_no_outdoor_temperature(self) -> None:
        self.assertIsNone(plan.conditions_ahead(self.snap(None), self.room(), None, lambda t: 10.0, NOW))
        c = plan.conditions_ahead(self.snap(None), self.room(), None, lambda t: 10.0, NOW, last_outdoor=19.0)
        self.assertEqual(c[0].outdoor, 19.0)

    def test_sun_on_glass_ahead(self) -> None:
        brisbane = (-27.5, 153.0)
        afternoon = datetime(2026, 10, 27, 5, 0, tzinfo=UTC)  # 15:00 local
        c = plan.conditions_ahead(self.snap(), self.room("W"), brisbane, lambda t: 15.0, afternoon)
        self.assertTrue(c[0].sun_on_glass)
        c = plan.conditions_ahead(self.snap(), self.room("E"), brisbane, lambda t: 15.0, afternoon)
        self.assertFalse(c[0].sun_on_glass)


def figs(**kw: float) -> Any:
    f = heat(**kw)
    return physics.figures(f.z)


class Gains(unittest.TestCase):
    def test_spec_example(self) -> None:
        # 4.5: delay 6 min with half the filter's 5-minute step, theta 8.5 min;
        # tau 15 min; tau1 above 68 min: Kc = 60/17 /h, tau_I = 68 min,
        # Kp = 4.31 /h, Ti = 83 min, Td = 12.3 min
        g = pid.gains(figs(a=0.1, b=0.5, c=0.15, k=0.05), 6.0, 15.0, 0.0)
        self.assertAlmostEqual(g.kp, 60 / 17 * (1 + 15 / 68), places=9)
        self.assertAlmostEqual(g.ti * 60, 83.0, places=9)
        self.assertAlmostEqual(g.td * 60, 68 * 15 / 83, places=9)

    def test_tau1_binds_for_a_fast_room(self) -> None:
        f = figs(a=5.0, b=0.5, c=0.15, k=0.05)
        tau1 = physics.steady_gain_h(f)
        self.assertLess(tau1, 0.8)
        g = pid.gains(f, 6.0, 15.0, 0.0)
        self.assertAlmostEqual(g.ti, tau1 + 0.25, places=9)

    def test_actuation_adds_half_its_interval(self) -> None:
        self.assertEqual(pid.actuation_minutes(0.1), 0.5)
        self.assertEqual(pid.actuation_minutes(None), 0.5)
        self.assertEqual(pid.actuation_minutes(1.0), 10.0)
        f = figs(a=0.1, b=0.5, c=0.15, k=0.05)
        self.assertEqual(pid.gains(f, 0.0, 15.0, 10.0), pid.gains(f, 5.0, 15.0, 0.0))
        self.assertTrue(math.isfinite(pid.gains(f, 0.0, 15.0, 0.5).kp))


G = pid.Gains(kp=6.0, ti=1.0, td=0.2)


def step(p: Any, minute: float, **kw: Any) -> Any:
    args: dict[str, Any] = {"now": NOW + timedelta(minutes=minute), "g": G, "u_plan": 2.0, "t_est": 25.0,
                            "t_path": 25.0, "slope_est": 0.0, "slope_path": 0.0, "u_min": 1.0, "top": 6.0,
                            "delivered": True}
    args.update(kw)
    return p.step(**args)


class EstimateBetweenFilterSteps(unittest.TestCase):
    def test_a_room_on_its_path_shows_no_error_between_filter_steps(self) -> None:
        """The plan's path moves every cycle; the filter's estimate only every
        5 minutes. Carried forward on the model's rate, a room exactly on its
        path shows no error, and the PID asks for the plan's rate; standing
        still, the estimate showed slope x time since the step, and the
        output swung across its range (4.5) [Der]."""
        z = [0.0] * physics.STATE_SIZE
        z[physics.I_LN_VENT] = math.log(3.0)
        for i, v in zip((2, 3, 4, 5, 6, 7), (0.077, 0.414, 6.544, 0.009, 0.4, 0.1), strict=True):
            z[i] = math.log(v)
        g = pid.gains(physics.figures(z), 0.46, 1.87, pid.actuation_minutes(None))
        p = pid.Pid()
        t0 = datetime(2026, 11, 6, 14, 0, tzinfo=UTC)
        slope = -1.0
        for k in range(21):
            now = t0 + timedelta(seconds=30 * k)
            t_path = 26.0 + slope * (30 * k) / 3600.0
            last = (30 * k) // 300 * 300
            t_est = pid.estimate_now(26.0 + slope * last / 3600.0, slope, (30 * k - last) / 3600.0)
            terms = p.step(now=now, g=g, u_plan=3.0, t_est=t_est, t_path=t_path, slope_est=slope,
                           slope_path=slope, u_min=1.0, top=6.0, delivered=True)
            self.assertAlmostEqual(terms.error, 0.0, places=9)
            self.assertAlmostEqual(terms.u, 3.0, places=6)

    def test_carried_at_most_one_filter_step(self) -> None:
        self.assertEqual(pid.estimate_now(25.0, -2.0, 1.0), 25.0 - 2.0 * 5 / 60)
        self.assertEqual(pid.estimate_now(25.0, -2.0, -0.1), 25.0)


class PidTests(unittest.TestCase):
    def test_law(self) -> None:
        p = pid.Pid()
        r = step(p, 0, t_est=25.2, slope_est=0.5, slope_path=-0.5)
        self.assertAlmostEqual(r.u, 2.0 + 6.0 * (0.2 + 0.0 + 0.2 * 1.0))
        self.assertAlmostEqual(r.p, 1.2)
        self.assertAlmostEqual(r.d, 1.2)

    def test_integral_starts_at_zero_and_grows_while_delivered(self) -> None:
        p = pid.Pid()
        step(p, 0, t_est=25.1)
        r = step(p, 30, t_est=25.1)
        self.assertAlmostEqual(p.integral, 0.1 * 0.5)
        self.assertAlmostEqual(r.i, 6.0 * 0.05 / 1.0)
        step(p, 60, t_est=25.1, delivered=False)
        self.assertAlmostEqual(p.integral, 0.05)  # held: not delivered [D054]
        p.rest()
        step(p, 90, t_est=25.1)
        self.assertEqual(p.integral, 0.0)  # a new start

    def test_no_wind_up_at_a_limit(self) -> None:
        p = pid.Pid()
        r = step(p, 0, t_est=26.0)
        self.assertEqual(r.u, 6.0)
        step(p, 30, t_est=26.0)
        self.assertEqual(p.integral, 0.0)

    def test_stays_in_the_plans_direction(self) -> None:
        p = pid.Pid()
        self.assertEqual(step(p, 0, t_est=20.0).u, 1.0)  # never below U_min
        h = pid.Pid()
        r = step(h, 0, u_plan=-2.0, t_est=25.2)
        self.assertEqual(r.u, -1.0)  # -2.0 + 1.2 = -0.8, held at U_min in the heating direction
        r = step(pid.Pid(), 0, u_plan=-2.0, t_est=24.9)
        self.assertAlmostEqual(r.u, -2.0 - 0.6)

    def test_bumpless_on_new_gains(self) -> None:
        p = pid.Pid()
        step(p, 0, t_est=25.1)
        before = step(p, 1, t_est=25.1).u
        after = step(p, 2, t_est=25.1, g=pid.Gains(kp=3.0, ti=0.5, td=0.1)).u
        self.assertAlmostEqual(after, before, places=9)


def day(rl_out: float, rl_cost: float, plan_out: float = 0.0, plan_cost: float = 1.0, fidelity: float = 0.1,
        other: bool = True) -> Any:
    plan_score = arb.DayScore(plan_out, plan_cost)
    return arb.DayResult("d", plan_score, plan_score, fidelity, arb.DayScore(rl_out, rl_cost) if other else None)


class Arbiter(unittest.TestCase):
    def test_hand_up_needs_trust_and_eleven_wins(self) -> None:
        a = arb.Arbiter()
        for i in range(14):
            a.end_of_day(day(0.0, 0.5 if i >= 3 else 2.0), True, 14, NOW)
        self.assertIs(a.in_charge, models.Controller.RL)  # 11 of 14
        b = arb.Arbiter()
        for i in range(14):
            b.end_of_day(day(0.0, 0.5 if i >= 4 else 2.0), True, 14, NOW)
        self.assertIs(b.in_charge, models.Controller.PLAN_PID)  # 10 of 14
        c = arb.Arbiter()
        for _ in range(14):
            c.end_of_day(day(0.0, 0.5), True, 13, NOW)
        self.assertIs(c.in_charge, models.Controller.PLAN_PID)  # 13 days of trust

    def test_a_win_needs_no_more_time_outside_and_a_lower_cost(self) -> None:
        self.assertTrue(arb.rl_wins(arb.DayScore(5, 0.9), arb.DayScore(5, 1.0)))
        self.assertFalse(arb.rl_wins(arb.DayScore(6, 0.1), arb.DayScore(5, 1.0)))
        self.assertFalse(arb.rl_wins(arb.DayScore(5, 1.0), arb.DayScore(5, 1.0)))

    def test_unfaithful_days_and_no_policy_do_not_count(self) -> None:
        a = arb.Arbiter()
        a.end_of_day(day(0.0, 0.1, fidelity=0.31), True, 14, NOW)
        a.end_of_day(day(0.0, 0.1, other=False), True, 14, NOW)
        self.assertEqual(list(a.wins), [None, None])

    def test_hand_down(self) -> None:
        a = arb.Arbiter(in_charge=models.Controller.RL)
        a.end_of_day(day(0.0, 0.5), False, 14, NOW)
        self.assertIs(a.in_charge, models.Controller.PLAN_PID)
        b = arb.Arbiter(in_charge=models.Controller.RL)
        # RL in charge: its real day is in_charge; the plan is simulated as the other
        lose = arb.DayResult("d", arb.DayScore(0, 2.0), arb.DayScore(0, 2.0), 0.1, arb.DayScore(0, 1.0))
        b.end_of_day(lose, True, 14, NOW)
        self.assertIs(b.in_charge, models.Controller.RL)
        b.end_of_day(lose, True, 14, NOW)
        self.assertIs(b.in_charge, models.Controller.PLAN_PID)
        self.assertTrue(b.handed_over)
        c = arb.Arbiter(in_charge=models.Controller.RL)
        c.lost_trust(NOW)
        self.assertIs(c.in_charge, models.Controller.PLAN_PID)

    def test_round_trip(self) -> None:
        a = arb.Arbiter()
        a.end_of_day(day(0.0, 0.5), True, 14, NOW)
        b = arb.Arbiter.from_dict(a.as_dict())
        self.assertEqual((b.in_charge, list(b.wins), b.plan_streak), (a.in_charge, list(a.wins), a.plan_streak))


class WhoIsInCharge(unittest.TestCase):
    def test_without_a_policy_the_plan_and_pid_are_in_charge(self) -> None:
        # a saved handover cannot be reported while there is no learner to be
        # in charge: it is not overridden, there is simply nothing else (4.9)
        rc = control.RoomControl()
        rc.arbiter.in_charge = models.Controller.RL
        self.assertIs(rc.in_charge, models.Controller.PLAN_PID)



class NetworkIsTheModel(unittest.TestCase):
    class Fixed:
        """A network that always says the same room: if the plan steps it, the
        plan's every point is that room [D122]."""

        def predict_state(self, values: Any) -> tuple[float, float]:
            return 25.0, 11.0

    def test_the_plan_is_computed_on_the_networks_forecasts(self) -> None:
        plain = plan.make_plan(inputs())
        stepped = plan.make_plan(dataclasses.replace(inputs(), network=self.Fixed()))
        self.assertNotEqual([p.t for p in plain.points], [p.t for p in stepped.points])
        self.assertTrue(all(p.t == 25.0 for p in stepped.points))  # the network's own answer

    def test_without_a_network_the_plan_is_the_grey_box(self) -> None:
        plain = plan.make_plan(inputs())
        self.assertFalse(all(p.t == 25.0 for p in plain.points))

class RoomControlTests(unittest.TestCase):
    def test_cycle(self) -> None:
        rc = control.RoomControl()
        self.assertIsNone(rc.cycle(now=NOW, t_est=25.0, slope_est=0.0, u_min=1.0, top=6.0, delivered=True))
        f = heat(26.5)
        g = pid.gains(physics.figures(f.z), 6.0, 15.0, 0.5)
        p = rc.replan(inputs(heat=f, conditions=conds(outdoor=33.0)), g)
        self.assertIs(p.first.kind, SK.COOL)
        r = rc.cycle(now=NOW + timedelta(minutes=1), t_est=25.0, slope_est=0.0, u_min=1.0, top=6.0, delivered=True)
        self.assertIs(r.kind, SK.COOL)
        self.assertIsNotNone(r.pid)
        self.assertEqual(r.rate, r.pid.u)  # the PID's rate is the one given
        self.assertNotEqual(r.rate, p.first.rate)
        self.assertIs(r.in_charge, models.Controller.PLAN_PID)
        rc.replan(inputs(heat=heat(23.0), conditions=conds(outdoor=20.0), modes=frozenset({"fan_only"})), g)
        r = rc.cycle(now=NOW + timedelta(minutes=6), t_est=23.0, slope_est=0.0, u_min=1.0, top=6.0, delivered=True)
        self.assertEqual((r.kind, r.pid), (SK.REST, None))
        self.assertFalse(rc.pid.running)

    def test_reversal_restarts_the_integral(self) -> None:
        """Cooling turned to heating is a stop and a start: the integral
        built while cooling is not carried into heating [D016]."""
        rc = control.RoomControl()
        f = heat(26.5)
        g = pid.gains(physics.figures(f.z), 6.0, 15.0, 0.5)
        rc.replan(inputs(heat=f, conditions=conds(outdoor=33.0)), g)
        for m in range(1, 30):
            rc.cycle(now=NOW + timedelta(minutes=m), t_est=26.0, slope_est=0.0, u_min=1.0, top=6.0, delivered=True)
        self.assertNotEqual(rc.pid.integral, 0.0)
        assert rc.plan is not None
        first = rc.plan.first
        rc.plan = dataclasses.replace(rc.plan, actions=(dataclasses.replace(first, kind=SK.HEAT, rate=-1.0),
                                                        *rc.plan.actions[1:]))
        r = rc.cycle(now=NOW + timedelta(minutes=30), t_est=21.0, slope_est=0.0, u_min=1.0, top=6.0, delivered=True)
        self.assertIs(r.kind, SK.HEAT)
        self.assertEqual(rc.pid.integral, 0.0)


class StartTemperature(unittest.TestCase):
    """Where a plan and the PID start [D106]."""

    def test_the_reading_wins_over_the_filter(self) -> None:
        # a filter left five degrees below the room must not decide where
        # the room is: the sensor says 25.0, so the plan starts there
        self.assertEqual(plan.start_temperature(25.0, 20.0), 25.0)

    def test_the_estimate_is_used_where_there_is_no_reading(self) -> None:
        # a sensor that has gone: the filter's estimate carried forward is
        # all there is, and a plan still has to be made
        self.assertEqual(plan.start_temperature(None, 20.0), 20.0)


def identified_humidity() -> Any:
    """A moisture filter that has seen the room both occupied and empty and has
    settled the figure, so people's vapour is priced [D113]."""
    h = hum.HumidityFilter.start(E_ROOM)
    for occupied in (True, False):
        m = [hum.MoistureMinute(outdoor_e=E_ROOM, dry=False, cooling_rate=0.0, rebound=False,
                                occupied=occupied)] * 5
        h.five_minutes(m, E_ROOM, False)  # no correction: only the room's states are noted
    # the figure is priced only once it has been corrected for an hour, and a
    # reading that never moves teaches the filter nothing: vary it a little
    busy = [hum.MoistureMinute(outdoor_e=E_ROOM, dry=False, cooling_rate=0.0, rebound=False,
                               occupied=True)] * 5
    # two different readings prime the filter's own step, or the first
    # correction is refused for want of one
    h.observe_e(E_ROOM)
    h.observe_e(E_ROOM + 0.1)
    for n in range(hum.HUMIDITY_OCC_SETTLE_CORRECTIONS):
        reading = E_ROOM + (0.1 if n % 2 else 0.0)
        h.observe_e(reading)
        h.five_minutes(busy, reading, True)
    return h


class OccupancyMoisture(unittest.TestCase):
    """People add vapour, and the plan carries it forward [D113]."""

    def _resting_plan_index(self, occupied: bool) -> float:
        # a unit that can only rest, so both plans take the same actions and the
        # only difference between them is the source
        h = identified_humidity()
        inp = inputs(humidity=h, occupied=occupied, modes=frozenset({"fan_only"}))
        return plan.make_plan(inp).points[-1].hci

    def test_the_plan_reads_the_source(self) -> None:
        self.assertGreater(plan._fixed(inputs(humidity=identified_humidity())).occ, 0.0)

    def test_an_occupied_plan_ends_damper_than_an_empty_one(self) -> None:
        self.assertGreater(self._resting_plan_index(True), self._resting_plan_index(False))

    def test_a_room_that_has_never_been_seen_empty_prices_no_source(self) -> None:
        h = hum.HumidityFilter.start(E_ROOM)  # neither seen occupied nor empty
        inp = inputs(humidity=h, occupied=True, modes=frozenset({"fan_only"}))
        self.assertEqual(plan._fixed(inp).occ, 0.0)


class TheHorizonPricesTheHoursItExpects(unittest.TestCase):
    """The plan expects the room's own hours, not just the room as it is now
    [D114]."""

    def _index(self, occupancy: tuple[float, ...], occupied: bool) -> float:
        h = identified_humidity()
        inp = inputs(humidity=h, occupied=occupied, modes=frozenset({"fan_only"}), occupancy=occupancy)
        return plan.make_plan(inp).points[-1].hci

    def test_a_horizon_that_expects_people_ends_damper(self) -> None:
        points = len(inputs().conditions)
        busy = tuple([1.0] * points)
        empty = tuple([0.0] * points)
        self.assertGreater(self._index(busy, False), self._index(empty, False))

    def test_without_learned_hours_the_room_as_it_is_now_holds(self) -> None:
        points = len(inputs().conditions)
        h = identified_humidity()
        with_fallback = plan.make_plan(inputs(humidity=h, occupied=True)).points[-1].hci
        explicit = plan.make_plan(inputs(humidity=h, occupied=True,
                                         occupancy=tuple([1.0] * points))).points[-1].hci
        self.assertAlmostEqual(with_fallback, explicit, places=6)


if __name__ == "__main__":
    unittest.main()
