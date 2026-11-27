#!/usr/bin/env python3
"""Train a policy against outcomes, with the policy itself in the loop.

The three supervised fits failed because their data was gathered under the
plan: it contains only the states the plan keeps the room in, where resting is
cheapest, so the policy learned to rest and then rested while the room climbed
above its band. This trainer never sees the plan. It puts candidate weights in
the loop, runs the room, and scores the day that results — so the states the
policy creates are the states it is trained on.

The search is a seeded hill climb: start from a policy that cools when the
room is above its band and heats when it is below, then perturb and keep what
scores better. Standard library only, one process, no dependencies.

Score: the share of the day inside the band. Starts are reported beside it,
not folded in, because the plan's own cost already prices them and a search
that trades comfort for starts is being run for the wrong thing.

Usage:  python3 tests/sim/train_search.py [days] [seed] [generations] [candidates]
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load
from tests.sim.test_loop import run as run_loop

rl = load("control.rl")

POLICY = ROOT / "tests" / "sim" / "policy_sim.json"


def choose_with(weights: tuple[float, ...]) -> Any:
    policy = rl.RatePolicy(weights)

    def choose(inp: Any, allowed: Any) -> Any:
        return policy.choose(rl.situation(inp), allowed)

    return choose


# What one compressor start a day is worth against a day in band. The plan
# spends about four a day; a search that buys comfort with forty is not a
# cheaper controller, it is a different one. 0.8% a start puts the plan's own
# four at 3.2% of the day, and a 41-start policy at 32.8% — more than its
# comfort can pay for.
START_COST = 0.008


def score(weights: tuple[float, ...], days: int, seed: int) -> tuple[float, float]:
    """Comfort first, then starts: inside-band share less START_COST a start."""
    result = run_loop(days, seed=seed, policy=choose_with(weights))
    inside = sum(d["inside"] for d in result) / max(sum(d["n"] for d in result), 1.0)
    starts = float(sum(d["starts"] for d in result))
    return inside - START_COST * starts / days, starts


def seeded() -> list[float]:
    """Cool when above the band, heat when below, scaled by how far.

    The signs are the only thing given; the sizes are learned. This is a
    starting point for the search, not a policy: the room's own band and the
    unit's own curve still decide what a rate means.
    """
    weights = [0.0] * len(rl.STATE_FEATURE_NAMES)
    weights[rl.STATE_FEATURE_NAMES.index("above")] = 2.0
    weights[rl.STATE_FEATURE_NAMES.index("below")] = -2.0
    return weights


def main(argv: list[str]) -> int:
    days = int(argv[1]) if len(argv) > 1 else 1
    seed = int(argv[2]) if len(argv) > 2 else 3
    generations = int(argv[3]) if len(argv) > 3 else 6
    candidates = int(argv[4]) if len(argv) > 4 else 8
    rng = random.Random(seed)
    best = seeded()
    best_score, best_starts = score(tuple(best), days, seed)
    print(f"seed policy: inside {best_score * 100:.1f}%  starts {best_starts:.0f}", flush=True)
    sigma = 1.0
    for generation in range(generations):
        improved = False
        for _ in range(candidates):
            trial = [w + rng.gauss(0.0, sigma) for w in best]
            trial_score, trial_starts = score(tuple(trial), days, seed)
            if trial_score > best_score:
                best, best_score, best_starts = trial, trial_score, trial_starts
                improved = True
                print(f"  gen {generation + 1}: inside {best_score * 100:.1f}%  starts {best_starts:.0f}",
                      flush=True)
        if not improved:
            sigma *= 0.5  # nothing near the current point is better: look closer
        print(f"gen {generation + 1} done, sigma {sigma:.3f}, best {best_score * 100:.1f}%", flush=True)
    policy = rl.RatePolicy(tuple(best))
    POLICY.write_text(json.dumps(rl.policy_to_dict(policy), indent=2) + "\n")
    print(f"wrote {POLICY.relative_to(ROOT)}")
    eval_seed = seed + 4
    print(f"measuring on {days * 2} day(s) from seed {eval_seed}, which it was not trained on ...")
    for name, weights in (("plan", None), ("policy", tuple(best))):
        result = (run_loop(days * 2, seed=eval_seed) if weights is None
                  else run_loop(days * 2, seed=eval_seed, policy=choose_with(weights)))
        inside = sum(d["inside"] for d in result) / max(sum(d["n"] for d in result), 1.0)
        starts = sum(d["starts"] for d in result)
        print(f"{name:>8}: in band {inside * 100:5.1f}%  starts {starts:3.0f}  days {len(result)}")
    for name, w in zip(rl.STATE_FEATURE_NAMES, best, strict=True):
        print(f"  {name:>12} {w:+.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
