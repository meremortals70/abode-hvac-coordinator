"""A learned policy, in shadow until promoted (Section 4.9, control/rl.py) [I7].

It does nothing until a trained policy exists for the room. Training
happens away from Home Assistant, on a simulator built from the room's own
learned model and recorded weather, and never explores in the live room
[R14]. The learning algorithm is not yet established [NYE]; until it is,
no policy exists and this controller proposes nothing. Where a fitted
policy is stored with the room it proposes on each replan and the proposal
is recorded beside the plan; nothing acts on it, so the plan and PID are in
charge every cycle (4.9, [I7]). Its input set is narrower than 4.9's and
its proposal may be recorded before the algorithm is established: [D121].

The first policy is linear over a small, named set of features, so its
answer can be read: `LinearPolicy` scores each action the minimum run and
rest allow, and chooses the highest. Its weights are fitted off-line from
what the plan chooses and how much each action costs; they are not written
by hand, and `FEATURE_NAMES` is stored with them, so a policy fitted to
other features can never be used by mistake.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..hci import dry_bulb_for_e, index_from_e
from ..model.physics import I_M, figures
from ..model.unit import top_rate
from ..models import BandPoint, PlanAction, StepKind


@dataclass(frozen=True, slots=True)
class Situation:
    """The room, the band, the prices and the outlook at one replan: the
    inputs 4.9 gives the learned controller, scaled by the room's own band so
    one set of weights means the same thing in every room."""

    index: float
    centre: float
    half: float
    above: float
    below: float
    price: float
    running: bool
    top_cool: float
    top_heat: float
    outdoor: float
    sun: float
    hour: float
    mass: float
    price_next: float
    outdoor_mean: float
    sun_share: float
    price_max: float

    @property
    def distance(self) -> float:
        return abs(self.index - self.centre)


FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    "rest",
    "dry",
    "cool",
    "heat",
    "rate",
    "rate_abs",
    "above",
    "below",
    "distance",
    "price",
    "running",
    "cool_above",
    "dry_above",
    "heat_below",
    "rest_above",
    "rate_above",
    "rate_below",
    "rest_outdoor",
    "dry_outdoor",
    "cool_outdoor",
    "heat_outdoor",
    "rest_sun",
    "dry_sun",
    "cool_sun",
    "heat_sun",
    "rest_hour",
    "dry_hour",
    "cool_hour",
    "heat_hour",
    "rest_mass",
    "dry_mass",
    "cool_mass",
    "heat_mass",
    "rest_price_next",
    "dry_price_next",
    "cool_price_next",
    "heat_price_next",
    "rest_outdoor_mean",
    "dry_outdoor_mean",
    "cool_outdoor_mean",
    "heat_outdoor_mean",
    "rest_sun_share",
    "dry_sun_share",
    "cool_sun_share",
    "heat_sun_share",
    "rest_price_max",
    "dry_price_max",
    "cool_price_max",
    "heat_price_max",
)


def situation(inp: Any) -> Situation:
    """The state a policy sees, from the plan's own inputs: the measured
    room, the band in force now, the price now and next hour, what the unit
    can do, and the outlook the plan itself sees (4.9) [I7]."""
    # the plan starts from the measured room where there is a reading [D106];
    # the policy must see the same present, not the filter's estimate
    t = inp.t_now if inp.t_now is not None else inp.heat.z[0]
    e = inp.e_now if inp.e_now is not None else 0.0
    index = index_from_e(t, e)
    band: BandPoint = inp.bands[0]
    half = max((band.high - band.low) / 2.0, 1e-6)
    fig = figures(inp.heat.z)
    now_conditions = inp.conditions[0]
    prices = list(inp.prices)
    # the band's centre is in comfort index; the outdoor temperature and the
    # mass are dry-bulb, so they are measured from the dry bulb that has the
    # same index at the room's own vapour pressure. Subtracting an index
    # centre from a temperature put a humidity-sized offset into both.
    dry_centre = dry_bulb_for_e(band.centre, e)
    return Situation(
        index=index,
        centre=band.centre,
        half=half,
        above=max(0.0, index - band.high) / half,
        below=max(0.0, band.low - index) / half,
        price=prices[0] if prices else 0.0,
        running=bool(inp.compressor_running),
        top_cool=max(top_rate(fig, 1), 1e-6),
        top_heat=max(top_rate(fig, -1), 1e-6),
        outdoor=(now_conditions.outdoor - dry_centre) / 10.0,
        sun=1.0 if now_conditions.sun_on_glass else 0.0,
        hour=now_conditions.hour / 24.0,
        mass=(inp.heat.z[I_M] - dry_centre) / 10.0,
        # the next hour, which is two half-hour steps of the plan (4.9)
        price_next=prices[2] if len(prices) > 2 else (prices[-1] if prices else 0.0),
        # the next six hours, as 4.9's outlook: a policy that sees only the
        # room now cannot price a forecast the way the plan does
        outdoor_mean=(sum(c.outdoor for c in inp.conditions) / len(inp.conditions) - dry_centre) / 10.0,
        sun_share=sum(1.0 for c in inp.conditions if c.sun_on_glass) / len(inp.conditions),
        price_max=max(prices) if prices else 0.0,
    )


def features(s: Situation, action: PlanAction) -> tuple[float, ...]:
    """One candidate action's features, in FEATURE_NAMES order. Every value
    is scaled by the room's own band or the unit's own top rate, so the same
    weights mean the same thing in every room."""
    kind = action.kind
    cool = kind is StepKind.COOL
    heat = kind is StepKind.HEAT
    dry = kind is StepKind.DRY
    rest = kind is StepKind.REST
    top = s.top_heat if action.rate < 0 else s.top_cool
    rate_n = action.rate / max(top, 1e-6)
    distance = s.distance / s.half
    base = (
        1.0,
        1.0 if rest else 0.0,
        1.0 if dry else 0.0,
        1.0 if cool else 0.0,
        1.0 if heat else 0.0,
        rate_n,
        abs(rate_n),
        s.above,
        s.below,
        distance,
        s.price,
        1.0 if s.running else 0.0,
        (1.0 if cool else 0.0) * s.above,
        (1.0 if dry else 0.0) * s.above,
        (1.0 if heat else 0.0) * s.below,
        (1.0 if rest else 0.0) * s.above,
        # how hard to run depends on how far out of band the room is; without
        # these the policy can only prefer a fixed rate [I4]
        rate_n * s.above,
        rate_n * s.below,
    )
    # the outlook enters as an interaction with the kind, because the same
    # outdoor temperature is a reason to cool and a reason not to heat
    kinds = (1.0 if rest else 0.0, 1.0 if dry else 0.0, 1.0 if cool else 0.0, 1.0 if heat else 0.0)
    outlook = (s.outdoor, s.sun, s.hour, s.mass, s.price_next,
               s.outdoor_mean, s.sun_share, s.price_max)
    return base + tuple(k * x for x in outlook for k in kinds)


# The design gives the learned controller a rate as its output (4.9), not a
# choice of mode: the mode follows from the sign of the rate, so a policy that
# predicts the rate cannot invent a direction the room does not need.
STATE_FEATURE_NAMES: tuple[str, ...] = (
    "bias",
    "above",
    "below",
    "distance",
    "price",
    "running",
    "outdoor",
    "sun",
    "hour",
    "mass",
    "price_next",
    "outdoor_mean",
    "sun_share",
    "price_max",
)


def state_features(s: Situation) -> tuple[float, ...]:
    """The action-independent features, in STATE_FEATURE_NAMES order: what a
    policy that predicts a rate reads (4.9)."""
    return (
        1.0,
        s.above,
        s.below,
        s.distance / s.half,
        s.price,
        1.0 if s.running else 0.0,
        s.outdoor,
        s.sun,
        s.hour,
        s.mass,
        s.price_next,
        s.outdoor_mean,
        s.sun_share,
        s.price_max,
    )


@dataclass(frozen=True, slots=True)
class RatePolicy:
    """A learned rate: a linear function of the room's state, in C/h,
    positive cooling. The action taken is the allowed one whose rate is
    nearest, so the policy chooses how hard, and the sign chooses the way."""

    weights: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.weights) != len(STATE_FEATURE_NAMES):
            raise ValueError(f"a rate policy needs {len(STATE_FEATURE_NAMES)} weights, not {len(self.weights)}")
        if not all(isinstance(w, (int, float)) and math.isfinite(w) for w in self.weights):
            raise ValueError("every policy weight must be a finite number")

    def rate(self, s: Situation) -> float:
        return sum(w * f for w, f in zip(self.weights, state_features(s), strict=True))

    def choose(self, s: Situation, allowed: Sequence[PlanAction]) -> PlanAction:
        if not allowed:
            raise ValueError("a policy cannot choose from no actions")
        wanted = self.rate(s)
        best = allowed[0]
        best_gap = abs(best.rate - wanted)
        for action in allowed[1:]:
            gap = abs(action.rate - wanted)
            if gap < best_gap:
                best, best_gap = action, gap
        return best


@dataclass(frozen=True, slots=True)
class LinearPolicy:
    """A policy whose weights were fitted off-line. It scores each allowed
    action and takes the highest; a tie goes to the earlier action in the
    plan's own order, so the choice is deterministic."""

    weights: tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.weights) != len(FEATURE_NAMES):
            raise ValueError(f"a policy needs {len(FEATURE_NAMES)} weights, not {len(self.weights)}")
        if not all(isinstance(w, (int, float)) and math.isfinite(w) for w in self.weights):
            raise ValueError("every policy weight must be a finite number")

    def score(self, feats: Sequence[float]) -> float:
        return sum(w * f for w, f in zip(self.weights, feats, strict=True))

    def choose(self, s: Situation, allowed: Sequence[PlanAction]) -> PlanAction:
        """The highest-scoring allowed action."""
        if not allowed:
            raise ValueError("a policy cannot choose from no actions")
        best = allowed[0]
        best_score = self.score(features(s, best))
        for action in allowed[1:]:
            score = self.score(features(s, action))
            if score > best_score:
                best, best_score = action, score
        return best


def policy_to_dict(policy: LinearPolicy | RatePolicy) -> dict[str, Any]:
    """What a policy file holds: which kind of policy, its weights, and the
    features they belong to, so a file is never read by the wrong reader."""
    if isinstance(policy, RatePolicy):
        return {"version": 1, "kind": "rate", "features": list(STATE_FEATURE_NAMES),
                "weights": list(policy.weights)}
    return {"version": 1, "kind": "action", "features": list(FEATURE_NAMES), "weights": list(policy.weights)}


def policy_from_dict(data: Mapping[str, Any] | None) -> LinearPolicy | RatePolicy | None:
    """A policy file read back, or None: a file fitted to other features, or
    holding anything that is not a finite number, is refused rather than
    guessed at [D031]. A file without a kind is an action policy, which is
    what the first version wrote."""
    if not isinstance(data, Mapping):
        return None
    if data.get("version") != 1:
        return None  # written by a reader this build does not know
    rate_kind = data.get("kind") == "rate"
    names = STATE_FEATURE_NAMES if rate_kind else FEATURE_NAMES
    if list(data.get("features") or ()) != list(names):
        return None
    weights = data.get("weights")
    if not isinstance(weights, list) or len(weights) != len(names):
        return None
    # a bool is an int in Python and a numeric string converts: neither is a
    # weight, and guessing at them is what [D031] forbids
    if not all(isinstance(w, (int, float)) and not isinstance(w, bool) for w in weights):
        return None
    try:
        return RatePolicy(tuple(float(w) for w in weights)) if rate_kind \
            else LinearPolicy(tuple(float(w) for w in weights))
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class RlController:
    """One room's learned controller: the weights, and the action they choose."""

    learned: LinearPolicy | RatePolicy | None = None

    def propose_action(self, s: Situation, allowed: Sequence[PlanAction]) -> PlanAction | None:
        """The action this policy would take now, or None while it has no
        trained weights. Nothing acts on it yet: it is recorded beside the
        plan so the two can be scored on the same days (4.9)."""
        if self.learned is None:
            return None
        return self.learned.choose(s, allowed)
