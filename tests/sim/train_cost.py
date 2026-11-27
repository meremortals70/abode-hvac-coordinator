#!/usr/bin/env python3
"""Fit a learned policy to the model's own cost of each action, and measure it.

The two earlier targets failed for the same reason: they imitated the plan's
*choice*, and rest is 69% of the plan's choices, so any error-minimising fit
learned "always rest" (39.7% in band against the plan's 100%). The fix is not
a better optimiser; it is a target with the right shape.

This target is the model's verdict on each allowed action over the next half
hour: minutes outside the band first, then money and starts. It is a
landscape, not a majority vote, so the fit cannot collapse — when the room is
over its band, every action that leaves it there costs more, and the policy
learns to act.

The policy is still learned: its weights come from the data. It is fitted to
a one-half-hour view, which is shorter than the plan's six hours, so it is
expected to be close to the plan rather than better than it; the arbiter will
say which won on the days they both ran.

Usage:  python3 tests/sim/train_cost.py [days] [seed]
"""

from __future__ import annotations

import json
import math
import pickle
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load
from tests.sim.test_loop import run as run_loop

rl = load("control.rl")
plan = load("control.plan")

POLICY = ROOT / "tests" / "sim" / "policy_sim.json"


def collect(days: int, seed: int) -> list[tuple[list[tuple[float, ...]], int]]:
    """Every replan's state and the action the model rates best over the next
    half hour, judged on minutes outside the band first and cost second."""
    cache = Path("/tmp") / f"cost_samples_{days}_{seed}.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    samples: list[tuple[list[tuple[float, ...]], int]] = []

    def record(inp: Any, _p: Any) -> None:
        allowed = plan.allowed_actions(inp)
        if not allowed:
            return
        evaluated = plan.evaluate_actions(inp, allowed)
        s = rl.situation(inp)
        costs = [(evaluated[a].minutes_outside,
                  evaluated[a].comfort_cost + evaluated[a].energy_cost + evaluated[a].start_cost)
                 for a in allowed]
        best = min(range(len(allowed)), key=lambda i: costs[i])
        samples.append(([rl.features(s, a) for a in allowed], best))

    run_loop(days, seed=seed, record=record)
    cache.write_bytes(pickle.dumps(samples))
    return samples


def fit(samples: list[tuple[list[tuple[float, ...]], int]], epochs: int = 200,
        rate: float = 0.5, l2: float = 1e-3) -> tuple[float, ...]:
    """Softmax cross-entropy by gradient descent, each state weighted equally."""
    n = len(rl.FEATURE_NAMES)
    w = [0.0] * n
    for _ in range(epochs):
        grad = [0.0] * n
        for feats, chosen in samples:
            scores = [sum(wi * fi for wi, fi in zip(w, f, strict=True)) for f in feats]
            top = max(scores)
            ex = [math.exp(sc - top) for sc in scores]
            z = sum(ex)
            for i, f in enumerate(feats):
                d = ex[i] / z - (1.0 if i == chosen else 0.0)
                for k in range(n):
                    grad[k] += d * f[k]
        for k in range(n):
            w[k] -= rate * (grad[k] / max(len(samples), 1) + l2 * w[k])
    return tuple(w)


def with_policy(weights: tuple[float, ...]) -> Any:
    policy = rl.LinearPolicy(weights)
    counts: dict[str, int] = {}

    def choose(inp: Any, allowed: Any) -> Any:
        action = policy.choose(rl.situation(inp), allowed)
        counts[action.kind.value] = counts.get(action.kind.value, 0) + 1
        return action

    choose.counts = counts  # type: ignore[attr-defined]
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
    policy = rl.LinearPolicy(weights)
    POLICY.write_text(json.dumps(rl.policy_to_dict(policy), indent=2) + "\n")
    print(f"wrote {POLICY.relative_to(ROOT)}")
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
