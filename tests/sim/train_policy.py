#!/usr/bin/env python3
"""Fit one room's first learned policy off-line, and measure it against the plan.

The policy predicts a rate (4.9: "its output is a rate"), positive cooling,
from the room's state and the next six hours' outlook. The mode is not
predicted; the sign of the rate chooses the way, and the action taken is the
allowed one whose rate is nearest.

What it does:

1. Runs the closed loop (``tests/sim/test_loop.py``) on the simulated room and
   records, at every 5-minute replan, the state the plan saw and the rate the
   plan chose.
2. Fits the weights by least squares. Nothing is written by hand.
3. Writes the policy in the form the component loads (``rl.policy_to_dict``).
4. Runs the same room twice on a day it was not trained on: once with the plan,
   once with the policy in the seam, and prints time in band and starts.

It trains on the simulated room, not on the house: a policy for a real room is
fitted the same way from that room's own model and recorded weather. A
sim-trained policy must never be loaded into a real room.

Usage:  python3 tests/sim/train_policy.py [days] [seed]
"""

from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load
from tests.sim.test_loop import run as run_loop

rl = load("control.rl")

POLICY = ROOT / "tests" / "sim" / "policy_sim.json"


def collect(days: int, seed: int) -> list[tuple[tuple[float, ...], float]]:
    """Every replan's state features and the rate the plan chose.

    Cached under /tmp so a second fitting experiment does not pay for the
    simulation again; the key is the days and the seed."""
    cache = Path("/tmp") / f"rate_samples_{days}_{seed}.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    samples: list[tuple[tuple[float, ...], float]] = []

    def record(inp: Any, p: Any) -> None:
        samples.append((rl.state_features(rl.situation(inp)), float(p.first.rate)))

    run_loop(days, seed=seed, record=record)
    cache.write_bytes(pickle.dumps(samples))
    return samples


def fit(samples: list[tuple[tuple[float, ...], float]], epochs: int = 400,
        rate: float = 0.05, l2: float = 1e-2) -> tuple[float, ...]:
    """Least squares on the rate, by gradient descent; stdlib only."""
    n = len(rl.STATE_FEATURE_NAMES)
    w = [0.0] * n
    for _ in range(epochs):
        grad = [0.0] * n
        for feats, wanted in samples:
            error = sum(wi * fi for wi, fi in zip(w, feats, strict=True)) - wanted
            for k in range(n):
                grad[k] += error * feats[k]
        for k in range(n):
            w[k] -= rate * (grad[k] / max(len(samples), 1) + l2 * w[k])
    return tuple(w)


def with_policy(weights: tuple[float, ...]) -> Any:
    policy = rl.RatePolicy(weights)
    counts: dict[str, int] = {}

    def choose(inp: Any, allowed: Any) -> Any:
        action = policy.choose(rl.situation(inp), allowed)
        counts[action.kind.value] = counts.get(action.kind.value, 0) + 1
        return action

    choose.counts = counts  # type: ignore[attr-defined]
    choose.rates = []  # type: ignore[attr-defined]

    def record_rate(inp: Any, p: Any) -> None:
        choose.rates.append(float(p.first.rate))  # type: ignore[attr-defined]

    choose.record_rate = record_rate  # type: ignore[attr-defined]
    return choose


def summarise(name: str, days: list[dict[str, float]]) -> None:
    inside = sum(d["inside"] for d in days) / max(sum(d["n"] for d in days), 1.0)
    starts = sum(d["starts"] for d in days)
    print(f"{name:>8}: in band {inside * 100:5.1f}%  starts {starts:3.0f}  days {len(days)}")


def main(argv: list[str]) -> int:
    days = int(argv[1]) if len(argv) > 1 else 3
    seed = int(argv[2]) if len(argv) > 2 else 3
    print(f"collecting {days} day(s), seed {seed} ...")
    samples = collect(days, seed)
    print(f"samples: {len(samples)} replans")
    weights = fit(samples)
    policy = rl.RatePolicy(weights)
    POLICY.write_text(json.dumps(rl.policy_to_dict(policy), indent=2) + "\n")
    print(f"wrote {POLICY.relative_to(ROOT)}")
    for name, w in zip(rl.STATE_FEATURE_NAMES, weights, strict=True):
        print(f"  {name:>12} {w:+.4f}")
    eval_seed = seed + 4
    print(f"measuring on seed {eval_seed}, which it was not trained on ...")
    plan_counts: dict[str, int] = {}

    def count_plan(inp: Any, p: Any) -> None:
        plan_counts[p.first.kind.value] = plan_counts.get(p.first.kind.value, 0) + 1

    summarise("plan", run_loop(days, seed=eval_seed, record=count_plan))
    chooser = with_policy(weights)
    summarise("policy", run_loop(days, seed=eval_seed, policy=chooser))
    print(f"  plan chose   {dict(sorted(plan_counts.items()))}")
    print(f"  policy chose {dict(sorted(chooser.counts.items()))}")  # type: ignore[attr-defined]
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
