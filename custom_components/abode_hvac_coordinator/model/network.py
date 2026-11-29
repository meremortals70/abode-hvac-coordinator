"""The room's network: the model that learns what the room does next (4.9).

It takes the room as it is, everything acting on it and what the unit is doing,
and gives the room as it will be five minutes later. There is no separate
decision-maker: this is the model, and the plan's own optimiser chooses within
it. Every real response corrects it by a bounded step, its weights and its
normalisation are kept with the room, and it drives nothing until the user
approves it.

This is the standard library on purpose: `manifest.json` declares no runtime
requirement, so the network is written here rather than imported. It is small —
one hidden layer is enough for a room — and its cost is a few thousand
multiply-adds per forecast, which the plan's own matrix work already dwarfs.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from ..models import StepKind


# every channel the room and the weather publish, named once. Nothing is
# chosen by hand and nothing is optional: a room that has no wind sensor gives
# 0.0 and the network learns what that means for that room [4.9]
def channel_names(openings: int = 0, interior_openings: int = 0) -> tuple[str, ...]:
    """Every channel, in order, for a room with these many openings.

    One channel per configured door or window, so the input is the opening
    itself rather than a hand-picked aggregate, and the shape is the room's
    own."""
    names: list[str] = [
        "room_temperature_c",
        "room_humidity_rh",
        "room_vapour_pressure_hpa",
        "room_presence",      # 1 while someone is in the room [D068]
    ]
    names += [f"room_opening_{i}" for i in range(openings)]
    names += [f"room_interior_opening_{i}" for i in range(interior_openings)]
    names += [
        "outdoor_temperature_c",
        "outdoor_humidity_rh",
        "outdoor_wind_ms",
        "sun_on_glass",       # 0 or 1: the sun is on this room's glass
        "sun_strength",       # 0..1: the clear-sky share reaching it
        "hour_sin",
        "hour_cos",
        # what the unit is doing, as the head reports it, and how hard: the
        # compressor's state, not the plan's proposal [D110][4.9]
        "unit_running",
        "unit_cool",
        "unit_dry",
        "unit_heat",
        "unit_fan",
        "unit_rate_c_per_h",  # the rate the controller asks, signed
        "mass_c",             # the building mass as the model carries it
    ]
    return tuple(names)


CHANNEL_NAMES: tuple[str, ...] = channel_names()
OUTPUT_NAMES: tuple[str, ...] = ("room_temperature_c", "room_vapour_pressure_hpa")


def channels(
    *,
    room_t: float,
    room_rh: float,
    room_e: float,
    presence: float,
    outdoor_t: float,
    outdoor_rh: float,
    outdoor_wind_ms: float,
    sun_on_glass: float,
    sun_strength: float,
    hour: float,
    rate: float,
    mass: float,
    running: float = 0.0,
    cool: float = 0.0,
    dry: float = 0.0,
    heat: float = 0.0,
    fan: float = 0.0,
    kind: StepKind | str | None = None,
    openings: Sequence[float] = (),
    interior_openings: Sequence[float] = (),
) -> list[float]:
    """One moment as the network reads it, in `channel_names` order.

    hour is decimal hours (0..24) and becomes its sine and cosine. The live
    cycle passes the unit flags the head reports, not what the plan asked for.
    The plan's own forward run passes `kind`, the action it is pricing, because
    there the question is what the room would do if that action were taken."""
    if kind is not None:
        asked = StepKind(str(kind))
        running = 1.0 if asked in (StepKind.COOL, StepKind.DRY, StepKind.HEAT) else 0.0
        cool = 1.0 if asked is StepKind.COOL else 0.0
        dry = 1.0 if asked is StepKind.DRY else 0.0
        heat = 1.0 if asked is StepKind.HEAT else 0.0
        fan = 0.0
    angle = 2.0 * math.pi * hour / 24.0
    return [
        room_t,
        room_rh,
        room_e,
        presence,
        *(1.0 if o else 0.0 for o in openings),
        *(1.0 if o else 0.0 for o in interior_openings),
        outdoor_t,
        outdoor_rh,
        outdoor_wind_ms,
        sun_on_glass,
        sun_strength,
        math.sin(angle),
        math.cos(angle),
        running,
        cool,
        dry,
        heat,
        fan,
        rate,
        mass,
    ]


def _random(seed: int, size: int, scale: float) -> list[float]:
    """A deterministic start: a seed makes a fit reproducible [D031]."""
    state = seed & 0x7FFFFFFF
    out: list[float] = []
    for _ in range(size):
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        out.append((state / 0x7FFFFFFF * 2.0 - 1.0) * scale)
    return out


@dataclass(slots=True)
class Network:
    """One hidden layer, tanh, linear output. Weights are flat lists."""

    inputs: int
    hidden: int
    outputs: int
    w1: list[float]
    b1: list[float]
    w2: list[float]
    b2: list[float]
    x_mean: list[float]
    x_scale: list[float]
    y_mean: list[float]
    y_scale: list[float]

    @classmethod
    def of(cls, inputs: int, hidden: int, outputs: int, seed: int = 1) -> Network:
        """A network of a given shape, before it has seen a room.

        The shape is not chosen here: the room's own validation error chooses
        it, and this only builds whatever that choice is."""
        return cls(
            inputs=inputs, hidden=hidden, outputs=outputs,
            w1=_random(seed, hidden * inputs, 1.0 / math.sqrt(inputs)),
            b1=[0.0] * hidden,
            w2=_random(seed + 1, outputs * hidden, 1.0 / math.sqrt(hidden)),
            b2=[0.0] * outputs,
            x_mean=[0.0] * inputs,
            x_scale=[1.0] * inputs,
            y_mean=[0.0] * outputs,
            y_scale=[1.0] * outputs,
        )

    def _scaled_x(self, x: Sequence[float]) -> list[float]:
        return [(v - m) / s for v, m, s in zip(x, self.x_mean, self.x_scale, strict=True)]

    def _hidden(self, xs: Sequence[float]) -> list[float]:
        out: list[float] = []
        for h in range(self.hidden):
            total = self.b1[h]
            row = h * self.inputs
            for i in range(self.inputs):
                total += self.w1[row + i] * xs[i]
            out.append(math.tanh(total))
        return out

    def predict(self, x: Sequence[float]) -> list[float]:
        """The next state, in the units the network was fitted in."""
        if len(x) != self.inputs:
            raise ValueError(f"a network takes {self.inputs} inputs, not {len(x)}")
        hidden = self._hidden(self._scaled_x(x))
        out: list[float] = []
        for o in range(self.outputs):
            total = self.b2[o]
            row = o * self.hidden
            for h in range(self.hidden):
                total += self.w2[row + h] * hidden[h]
            out.append(total * self.y_scale[o] + self.y_mean[o])
        return out

    def predict_state(self, values: Sequence[float]) -> tuple[float, float]:
        """The room's next temperature (C) and vapour pressure (hPa)."""
        out = self.predict(values)
        return out[0], out[1]

    def train(self, samples: Iterable[tuple[Sequence[float], Sequence[float]]],
              epochs: int = 200, rate: float = 0.05) -> float:
        """Learn from recorded transitions; returns the last mean squared error.

        The inputs and outputs are standardised to the data, so one learning
        rate suits a room whatever its size, and a fit cannot be swamped by a
        figure measured in hundreds."""
        data = list(samples)
        if not data:
            raise ValueError("a network needs transitions to learn from")
        self._standardise(data)
        error = 0.0
        for _ in range(epochs):
            error = 0.0
            for x, y in data:
                xs = self._scaled_x(x)
                hidden = self._hidden(xs)
                out = [self.b2[o] + sum(self.w2[o * self.hidden + h] * hidden[h] for h in range(self.hidden))
                       for o in range(self.outputs)]
                target = [(v - m) / s for v, m, s in zip(y, self.y_mean, self.y_scale, strict=True)]
                delta = [out[o] - target[o] for o in range(self.outputs)]
                error += sum(d * d for d in delta)
                # output layer
                for o in range(self.outputs):
                    self.b2[o] -= rate * delta[o]
                    for h in range(self.hidden):
                        self.w2[o * self.hidden + h] -= rate * delta[o] * hidden[h]
                # hidden layer: tanh'(z) = 1 - tanh(z)^2
                back = [0.0] * self.hidden
                for h in range(self.hidden):
                    back[h] = sum(delta[o] * self.w2[o * self.hidden + h] for o in range(self.outputs)) \
                        * (1.0 - hidden[h] * hidden[h])
                for h in range(self.hidden):
                    self.b1[h] -= rate * back[h]
                    row = h * self.inputs
                    for i in range(self.inputs):
                        self.w1[row + i] -= rate * back[h] * xs[i]
        return error / (2.0 * len(data))

    def _standardise(self, data: Sequence[tuple[Sequence[float], Sequence[float]]]) -> None:
        def stats(index: int, rows: Sequence[Sequence[float]], size: int) -> tuple[float, float]:
            values = [row[index] for row in rows if len(row) > index]
            if not values:
                return 0.0, 1.0
            mean = sum(values) / len(values)
            spread = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5
            return mean, spread if spread > 1e-9 else 1.0

        self.x_mean, self.x_scale = [], []
        for i in range(self.inputs):
            mean, scale = stats(i, [x for x, _ in data], self.inputs)
            self.x_mean.append(mean)
            self.x_scale.append(scale)
        self.y_mean, self.y_scale = [], []
        for o in range(self.outputs):
            mean, scale = stats(o, [y for _, y in data], self.outputs)
            self.y_mean.append(mean)
            self.y_scale.append(scale)

    def as_dict(self) -> dict[str, Any]:
        return {"inputs": self.inputs, "hidden": self.hidden, "outputs": self.outputs,
                "w1": list(self.w1), "b1": list(self.b1), "w2": list(self.w2), "b2": list(self.b2),
                "x_mean": list(self.x_mean), "x_scale": list(self.x_scale),
                "y_mean": list(self.y_mean), "y_scale": list(self.y_scale)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> Network | None:
        """A stored network, or None: one written for another shape, or holding
        anything that is not a finite number, is refused [D031]."""
        if not isinstance(data, Mapping):
            return None
        shape = (data.get("inputs"), data.get("hidden"), data.get("outputs"))
        if not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in shape):
            return None
        n_in = cast(int, shape[0])
        n_hid = cast(int, shape[1])
        n_out = cast(int, shape[2])
        sizes = {"w1": n_hid * n_in, "b1": n_hid, "w2": n_out * n_hid, "b2": n_out,
                 "x_mean": n_in, "x_scale": n_in, "y_mean": n_out, "y_scale": n_out}
        out: dict[str, Any] = {"inputs": n_in, "hidden": n_hid, "outputs": n_out}
        for key, size in sizes.items():
            values = data.get(key)
            if not isinstance(values, list) or len(values) != size:
                return None
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                       for v in values):
                return None
            out[key] = [float(v) for v in values]
        return cls(**out)

    def feedback(self, x: Sequence[float], observed: Sequence[float], rate: float = 0.02) -> float:
        """One real response corrects the model.

        This is the feedback that lets it keep improving while it runs: the
        room says what it actually did, the same backpropagation the seed used
        moves the weights a little toward it, and the move is bounded — a
        surprise the room cannot have produced (a bad reading, a door left
        open) moves the model as a small step, not a rewrite. Returns the
        error it was shown, before the correction [D028][D120]."""
        if len(x) != self.inputs or len(observed) != self.outputs:
            raise ValueError("a response must match the network's shape")
        target = [(v - m) / s for v, m, s in zip(observed, self.y_mean, self.y_scale, strict=True)]
        xs = self._scaled_x(x)
        hidden = self._hidden(xs)
        out = [self.b2[o] + sum(self.w2[o * self.hidden + h] * hidden[h] for h in range(self.hidden))
               for o in range(self.outputs)]
        delta = [out[o] - target[o] for o in range(self.outputs)]
        error: float = float(sum(d * d for d in delta) ** 0.5)
        # a surprise is weighted down, not taken as exact: the larger the miss,
        # the smaller the step, so one anomalous response cannot rewrite the
        # model the room has already taught it
        step = rate / (1.0 + error)
        for o in range(self.outputs):
            self.b2[o] -= step * delta[o]
            for h in range(self.hidden):
                self.w2[o * self.hidden + h] -= step * delta[o] * hidden[h]
        back = [0.0] * self.hidden
        for h in range(self.hidden):
            back[h] = sum(delta[o] * self.w2[o * self.hidden + h] for o in range(self.outputs)) \
                * (1.0 - hidden[h] * hidden[h])
        for h in range(self.hidden):
            self.b1[h] -= step * back[h]
            row = h * self.inputs
            for i in range(self.inputs):
                self.w1[row + i] -= step * back[h] * xs[i]
        return error


def fit(
    samples: Iterable[tuple[Sequence[float], Sequence[float]]],
    *,
    widths: Sequence[int] = (4, 8, 16, 32),
    epochs: int = 120,
    rate: float = 0.05,
    seed: int = 1,
) -> Network:
    """A network for this room, its width chosen by validation.

    Nothing here chooses the channels: they are CHANNEL_NAMES. The width is the
    one with the lowest error on the last fifth of the room's own transitions,
    held back for that choice alone; the winner is then trained on all of them.
    A room with too few transitions has no seed: it starts from the shape and
    learns from its responses instead [4.9][D031].
    """
    data = list(samples)
    if len(data) < 20:
        raise ValueError(f"a network needs 20 transitions to choose a width, not {len(data)}")
    if not widths or any(w <= 0 for w in widths):
        raise ValueError("a width must be a positive number of hidden units")
    inputs = len(data[0][0])
    outputs = len(data[0][1])
    if any(len(x) != inputs or len(y) != outputs for x, y in data):
        raise ValueError("every transition must have the same shape")
    cut = max(1, int(len(data) * 0.8))
    fitting, checking = data[:cut], data[cut:]
    scores: dict[int, float] = {}
    for width in widths:
        candidate = Network.of(inputs, width, outputs, seed)
        candidate.train(fitting, epochs=epochs, rate=rate)
        scores[width] = _mean_error(candidate, checking)
    best = min(scores, key=lambda w: (scores[w], w))
    winner = Network.of(inputs, best, outputs, seed)
    winner.train(data, epochs=epochs, rate=rate)
    return winner


def _mean_error(network: Network, samples: Sequence[tuple[Sequence[float], Sequence[float]]]) -> float:
    """Mean absolute error in the room's own units, summed over the outputs."""
    if not samples:
        return math.inf
    total = 0.0
    for x, y in samples:
        predicted = network.predict(x)
        total += sum(abs(a - b) for a, b in zip(predicted, y, strict=True))
    return total / len(samples)


def network_to_dict(network: Network | None) -> dict[str, Any] | None:
    """What the room keeps: every weight and the normalisation it was fitted
    with, so a restart restores the same model and not a fresh one [D029]."""
    return None if network is None else network.as_dict()


def network_from_dict(data: Mapping[str, Any] | None) -> Network | None:
    """A stored network, or None. A shape this build does not know, or a
    figure that is not finite, is refused rather than guessed at [D031]."""
    return Network.from_dict(data)
