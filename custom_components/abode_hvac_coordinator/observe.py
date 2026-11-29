"""Module 1, Observe: one snapshot of one room (Section 6, observe.py).

Observe reads nothing itself. The coordinator hands it raw states, so every
decision in a cycle sees the same moment [D002]. Each value in the snapshot
carries a tag saying how far it can be trusted, so the model learns only
from what was measured [I1].

Readings are converted to the units the modules work in: degrees Celsius,
kilowatts, metres per second, percent. A reading in a unit this file does
not know is treated as missing rather than guessed at.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .capabilities import TO_C
from .const import (
    CHI2_1_MEDIAN,
    CLEAR_SKY_CLOUD_LIMIT,
    CLEAR_SKY_FLOOR,
    CLEAR_SKY_UV_DIVISOR,
    DRAW_BASELINE_S,
    LOAD_NOISE_MIN_READINGS,
    LOAD_NOISE_READINGS,
    LOAD_STEP_SHARE_OF_DRAW,
    LOAD_STEP_SIGMAS,
    LOAD_WATCH_RECENT_S,
    METER_KEEP_S,
    METER_LABEL_MAX_AGE_S,
    METER_MODEL_DRAW_SD_FRACTION,
    METER_MODEL_MIN_SAMPLES,
    METER_MODEL_MIN_VAR_KW2,
    METER_MODEL_POSTERIOR_ODDS,
    METER_MODEL_SAMPLES,
    METER_REST_SETTLE_S,
    OUTDOOR_TOO_OLD_S,
    POWER_TOO_OLD_S,
    WINDOW_FACINGS,
)
from .hci import blind_transmission
from .models import (
    CompressorSource,
    CompressorState,
    Flag,
    ForecastHour,
    HeadSnapshot,
    HouseConfig,
    RawState,
    Reading,
    RoomChoices,
    RoomConfig,
    Snapshot,
    SunSnapshot,
    TariffInterval,
    ValueTag,
)
from .sun import SunOnWindow, sun_on_window, sun_position

MISSING_STATES = frozenset({"unavailable", "unknown"})
ON_STATES = frozenset({"on"})
OFF_STATES = frozenset({"off"})

# hvac_action values (climate/const.py, 2026.10.3) [D025]
_ACTION_RUNNING = frozenset({"cooling", "heating", "drying"})
_ACTION_NOT_RUNNING = frozenset({"idle", "fan", "off"})
# modes in which the compressor cannot run (decision of 27 October 2026)
_MODES_NOT_RUNNING = frozenset({"off", "fan_only"})

# Unit conversions to the working unit; units are those of
# homeassistant/const.py (2026.10.3). None means no unit was given, which
# is taken as the working unit.
_TEMPERATURE: dict[str | None, Callable[[float], float]] = TO_C
_POWER_KW: dict[str | None, Callable[[float], float]] = {
    None: lambda v: v,
    "kW": lambda v: v,
    "W": lambda v: v / 1000.0,
    "mW": lambda v: v / 1e6,
    "MW": lambda v: v * 1000.0,
}
_SPEED_MS: dict[str | None, Callable[[float], float]] = {
    None: lambda v: v,
    "m/s": lambda v: v,
    "km/h": lambda v: v / 3.6,
    "kn": lambda v: v * 1852.0 / 3600.0,
    "mph": lambda v: v * 0.44704,
    "ft/s": lambda v: v * 0.3048,
    "in/s": lambda v: v * 0.0254,
    "mm/s": lambda v: v / 1000.0,
    # WMO Beaufort scale: v = 0.836 B^1.5 m/s
    "Beaufort": lambda v: 0.836 * max(v, 0.0) ** 1.5,
}
_IDENTITY: dict[str | None, Callable[[float], float]] = {None: lambda v: v, "%": lambda v: v, "Hz": lambda v: v}


def _age_s(raw: RawState, now: datetime) -> float:
    """Age from the later of the last change and the last report [D066]."""
    return (now - max(raw.last_changed, raw.last_reported)).total_seconds()


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def power_kw(value: Any, unit: Any) -> float | None:
    """A meter reading in kW, in the units Observe already knows [D120]."""
    v = _to_float(value)
    convert = _POWER_KW.get(unit if isinstance(unit, str) else None)
    return None if v is None or convert is None else convert(v)


class _Reader:
    """Reads one cycle's raw states and keeps the stale list."""

    def __init__(self, states: Mapping[str, RawState], now: datetime, system_temperature_unit: str) -> None:
        self.states = states
        self.now = now
        self.system_temperature_unit = system_temperature_unit
        self.stale: list[str] = []

    def raw(self, entity_id: str | None) -> RawState | None:
        return self.states.get(entity_id) if entity_id else None

    def number(
        self,
        entity_id: str | None,
        units: Mapping[str | None, Callable[[float], float]],
        age_limit_s: float | None,
    ) -> Reading:
        """A numeric sensor: MISSING if unavailable, unknown, not a number,
        in a unit not known, or older than its limit (then also stale)."""
        if entity_id is None:
            return Reading(None, ValueTag.MISSING)
        raw = self.raw(entity_id)
        if raw is None or raw.state in MISSING_STATES:
            return Reading(None, ValueTag.MISSING, entity_id)
        age = _age_s(raw, self.now)
        if age_limit_s is not None and age > age_limit_s:
            self.stale.append(entity_id)
            return Reading(None, ValueTag.MISSING, entity_id, age)
        value = _to_float(raw.state)
        unit = raw.attributes.get("unit_of_measurement")
        convert = units.get(unit) if unit is None or isinstance(unit, str) else None
        if value is None or convert is None:
            return Reading(None, ValueTag.MISSING, entity_id, age)
        return Reading(convert(value), ValueTag.MEASURED, entity_id, age)

    def flag(self, entity_id: str | None) -> Flag | None:
        """An on/off entity; None when none is configured. No age limit
        [D087]; only unavailable or unknown is missing [D070]."""
        if entity_id is None:
            return None
        raw = self.raw(entity_id)
        if raw is None or raw.state in MISSING_STATES:
            return Flag(None, ValueTag.MISSING, entity_id)
        if raw.state in ON_STATES:
            return Flag(True, ValueTag.MEASURED, entity_id, raw.last_changed)
        if raw.state in OFF_STATES:
            return Flag(False, ValueTag.MEASURED, entity_id, raw.last_changed)
        return Flag(None, ValueTag.MISSING, entity_id)

    def system_temperature(self, value: Any) -> float | None:
        """A climate attribute temperature, in the system's unit, as C."""
        v = _to_float(value)
        convert = _TEMPERATURE.get(self.system_temperature_unit)
        return None if v is None or convert is None else convert(v)


@dataclass(slots=True)
class LoadHistory:
    """The house load over the last few minutes, for the house-load step
    test of Section 4.8. One per house; the coordinator adds a sample each
    time it reads the house load."""

    keep_s: float = 10 * 60.0
    samples: deque[tuple[datetime, float]] = field(default_factory=deque)
    _readings: deque[float] = field(default_factory=lambda: deque(maxlen=3))
    _d2: deque[float] = field(default_factory=lambda: deque(maxlen=LOAD_NOISE_READINGS))

    def add(self, when: datetime, kw: float | None) -> None:
        """Record a house-load reading in kW (None is not recorded). Each new
        value the sensor reports also teaches the house's noise."""
        if kw is None:
            return
        if not self._readings or kw != self._readings[-1]:
            self._readings.append(kw)
            if len(self._readings) == 3:
                a, b, c = self._readings
                self._d2.append((c - 2.0 * b + a) ** 2 / 6.0)
        self.samples.append((when, kw))
        while self.samples and (when - self.samples[0][0]).total_seconds() > self.keep_s:
            self.samples.popleft()

    def step_kw(self) -> float | None:
        """A step the house's own movement cannot explain: three times its
        learned noise (const.py); None until 20 readings are seen [Der]."""
        if len(self._d2) < LOAD_NOISE_MIN_READINGS:
            return None
        return LOAD_STEP_SIGMAS * math.sqrt(statistics.median(self._d2) / CHI2_1_MEDIAN)

    def between(self, start: datetime, end: datetime) -> list[tuple[datetime, float]]:
        """The readings recorded after start and at or before end."""
        return [(t, kw) for t, kw in self.samples if start < t <= end]

    def at_or_before(self, when: datetime) -> float | None:
        """The latest reading at or before a moment."""
        out: float | None = None
        for t, kw in self.samples:
            if t > when:
                break
            out = kw
        return out


@dataclass(slots=True)
class UnitMeters:
    """Each outdoor unit's own meter, as two learned distributions [D110][D120].

    One meter measures one circuit, and each air conditioner's isolator feeds
    one circuit, so the meter is the outdoor unit's: a unit with one head is
    that head's own unit, and a unit with several heads is the system they
    share. The unit learns what it draws with the compressor stopped from
    readings its heads label as off or fan-only, and what it draws running
    from readings its frequency or `hvac_action` labels as running. Until the
    room's own prediction error has corrected one, the learned draw is the
    running model's start point. A watt is never a gate: a reading is weighed
    against both distributions and the meter is silent unless one explains it
    far better than the other [D120]. No figure is shared between units.
    """

    keep_s: float = METER_KEEP_S
    learn_keep: int = METER_MODEL_SAMPLES
    samples: dict[str, deque[tuple[datetime, float]]] = field(default_factory=dict)
    # Readings the head's own mode says are the fan, or that the room's
    # prediction error has corrected to be the fan.
    rest_samples: dict[str, deque[tuple[datetime, float]]] = field(default_factory=dict)
    # Readings a frequency sensor or hvac_action says are the compressor, or
    # that the room's prediction error has corrected to be the compressor.
    run_samples: dict[str, deque[tuple[datetime, float]]] = field(default_factory=dict)
    corrections: dict[str, int] = field(default_factory=dict)

    def _keep(self, readings: deque[tuple[datetime, float]], when: datetime) -> None:
        """The raw meter has a short window: only its latest reading speaks."""
        while readings and (when - readings[0][0]).total_seconds() > self.keep_s:
            readings.popleft()

    def _keep_learned(self, readings: deque[tuple[datetime, float]]) -> None:
        """A labelled reading is learning and stays until the learned set is
        full; a correction minutes later must still see what it corrects
        [D120]."""
        while len(readings) > self.learn_keep:
            readings.popleft()

    def add(self, when: datetime, unit: str, kw: float | None) -> None:
        """Record one unit's meter reading in kW (None is not recorded)."""
        if kw is None or not math.isfinite(kw):
            return
        readings = self.samples.setdefault(unit, deque())
        readings.append((when, kw))
        self._keep(readings, when)

    def observe_resting(self, when: datetime, unit: str, kw: float | None) -> None:
        """Record a reading the head's own mode says is the fan, not the
        compressor. Each unit learns its own level from its own readings."""
        if kw is None or not math.isfinite(kw):
            return
        readings = self.rest_samples.setdefault(unit, deque())
        readings.append((when, kw))
        self._keep_learned(readings)

    def observe_running(self, when: datetime, unit: str, kw: float | None) -> None:
        """Record a reading the unit's own frequency or hvac_action says is
        the compressor. The head's mode alone is not such a label [D120]."""
        if kw is None or not math.isfinite(kw):
            return
        readings = self.run_samples.setdefault(unit, deque())
        readings.append((when, kw))
        self._keep_learned(readings)

    def correct(self, when: datetime, unit: str, kw: float | None, *, running: bool) -> None:
        """The room's prediction error says a meter reading was misread.
        Move that reading to the distribution named by `running` and keep
        learning from it; a correction is an observation, not an override
        [D120]."""
        if kw is None or not math.isfinite(kw):
            return
        wrong = self.rest_samples if running else self.run_samples
        right = self.run_samples if running else self.rest_samples
        # the same reading must not teach both hypotheses at once
        wrong[unit] = deque((t, v) for t, v in wrong.get(unit, ()) if t != when)
        readings = right.setdefault(unit, deque())
        readings.append((when, kw))
        self._keep_learned(readings)
        self.corrections[unit] = self.corrections.get(unit, 0) + 1

    def absorb(self, other: UnitMeters) -> None:
        """Merge another replay's learning into this one, once per reading."""
        for attr in ("samples", "rest_samples", "run_samples"):
            mine = getattr(self, attr)
            for unit, readings in getattr(other, attr).items():
                target = mine.setdefault(unit, deque())
                # merge in time order before trimming: appending a replay
                # after newer live readings would evict the newest learning
                merged = sorted(set(target) | set(readings))
                target.clear()
                target.extend(merged)
                if target:
                    if attr == "samples":
                        self._keep(target, target[-1][0])
                    else:
                        self._keep_learned(target)
        for unit, count in other.corrections.items():
            self.corrections[unit] = self.corrections.get(unit, 0) + count

    def has(self, unit: str) -> bool:
        """Whether this unit has a meter that has reported."""
        return bool(self.samples.get(unit))

    def now(self, unit: str) -> float | None:
        """The latest reading on this unit's meter, kW."""
        readings = self.samples.get(unit)
        return readings[-1][1] if readings else None

    @staticmethod
    def _distribution(readings: Sequence[tuple[datetime, float]]) -> tuple[float, float] | None:
        values = [kw for _, kw in readings]
        if len(values) < METER_MODEL_MIN_SAMPLES:
            return None
        # A mean and a variance let a correction change the model a little at
        # a time. A median would not move until a corrected reading became the
        # middle sample, so the same mistake could stay in place [D120].
        return statistics.fmean(values), max(statistics.variance(values), METER_MODEL_MIN_VAR_KW2)

    @staticmethod
    def _log_normal(kw: float, mean: float, variance: float) -> float:
        return -0.5 * (math.log(2.0 * math.pi * variance) + (kw - mean) ** 2 / variance)

    def believe(
        self,
        unit: str,
        kw: float | None,
        draw_kw: float | None = None,
        prior_running: float = 0.5,
    ) -> tuple[CompressorState | None, float]:
        """What the meter says about this unit's compressor, with the log
        posterior odds behind it. None means the meter cannot answer and the
        next rung of the ladder speaks [D120]."""
        if kw is None or not math.isfinite(kw):
            return None, 0.0
        stopped = self._distribution(self.rest_samples.get(unit, ()))
        if stopped is None:
            # no settled rest readings yet: a stopped compressor draws near
            # nothing above the meter's own noise floor. A tight floor around
            # zero lets an obvious fan-level reading answer while the 19:1 odds
            # keep an ambiguous one silent [D120].
            stopped = (0.0, METER_MODEL_MIN_VAR_KW2)
        running = self._distribution(self.run_samples.get(unit, ()))
        if running is None:
            if draw_kw is None or not math.isfinite(draw_kw) or draw_kw <= 0.0:
                return None, 0.0
            # the learned draw above the fan is the running model's start
            # point. Its scatter is a fraction of that draw: wide enough that
            # an inverter slowing is still running evidence, narrow enough
            # that the room's error can correct a mistaken running label
            # [D120].
            sd = max(draw_kw * METER_MODEL_DRAW_SD_FRACTION, math.sqrt(METER_MODEL_MIN_VAR_KW2))
            running = (stopped[0] + draw_kw, sd * sd)
        prior = min(max(prior_running, 1e-6), 1.0 - 1e-6)
        odds = (self._log_normal(kw, *running) - self._log_normal(kw, *stopped)
                + math.log(prior / (1.0 - prior)))
        limit = math.log(METER_MODEL_POSTERIOR_ODDS)
        if odds >= limit:
            return CompressorState.RUNNING, odds
        if odds <= -limit:
            return CompressorState.STOPPED, odds
        return None, odds

    def at_rest(self, unit: str, kw: float | None, draw_kw: float | None = None) -> bool | None:
        """Compatibility view of the model's answer. The observer reads
        `believe` directly: no watt comparison decides the compressor."""
        state, _ = self.believe(unit, kw, draw_kw)
        return None if state is None else state is CompressorState.STOPPED

    def resting(self, unit: str) -> float | None:
        """The unit's fan level, kW: the centre of the readings its heads
        labelled as stopped. A draw learner can use two readings; the meter's
        own answer needs the fitted distribution and so waits for three
        [D110][D120]."""
        readings = [kw for _, kw in self.rest_samples.get(unit, ())]
        return statistics.median(readings) if readings else None

    def noise(self, unit: str) -> float | None:
        """The spread of this unit's own settled readings, kW: the meter's own
        noise for that unit, from its stopped samples. A draw inside this is
        the fan level moving, not the compressor [D120]."""
        readings = self.rest_samples.get(unit)
        if readings is None:
            return None
        values: list[float] = [value for _, value in readings]
        if len(values) < 3:
            return None
        mean: float = sum(values) / len(values)
        spread: float = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5
        # the meter reports to the nearest watt; a distribution cannot be
        # more certain than that, so a steady fan is not zero scatter [D028]
        floor: float = math.sqrt(METER_MODEL_MIN_VAR_KW2)
        return float(max(spread, floor))

    def draw(self, unit: str) -> float | None:
        """What this unit draws now, kW: the meter above its resting level.
        None while either the reading or the resting level is unknown."""
        now, resting = self.now(unit), self.resting(unit)
        return None if now is None or resting is None else max(0.0, now - resting)

    def as_dict(self) -> dict[str, Any]:
        """What Memory keeps: the learned samples and the corrections."""
        def pack(readings: dict[str, deque[tuple[datetime, float]]]) -> dict[str, list[list[Any]]]:
            return {u: [[t.isoformat(), kw] for t, kw in v] for u, v in readings.items()}

        return {"samples": pack(self.samples), "rest": pack(self.rest_samples),
                "run": pack(self.run_samples), "corrections": dict(self.corrections)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> UnitMeters:
        """Restore; a bad time or number is dropped and relearned [D031]."""
        out = cls()

        def unpack(key: str) -> dict[str, deque[tuple[datetime, float]]]:
            raw = data.get(key) if isinstance(data, Mapping) else None
            if not isinstance(raw, Mapping):
                return {}
            result: dict[str, deque[tuple[datetime, float]]] = {}
            for unit, rows in raw.items():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, (list, tuple)) or len(row) != 2:
                        continue
                    try:
                        when = datetime.fromisoformat(str(row[0]))
                        kw = float(row[1])
                    except (TypeError, ValueError):
                        continue
                    if when.tzinfo is not None and math.isfinite(kw):
                        result.setdefault(str(unit), deque()).append((when, kw))
            return result

        out.samples = unpack("samples")
        out.rest_samples = unpack("rest")
        out.run_samples = unpack("run")
        for attr in ("rest_samples", "run_samples"):
            for readings in getattr(out, attr).values():
                out._keep_learned(readings)
        raw_corrections = data.get("corrections") if isinstance(data, Mapping) else None
        if isinstance(raw_corrections, Mapping):
            for unit, count in raw_corrections.items():
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    out.corrections[str(unit)] = count
        return out


@dataclass(slots=True)
class _LoadStepMemory:
    """One head's watch on the house power while it is in a working mode."""

    state: CompressorState = CompressorState.UNKNOWN
    base: float | None = None  # the house power with this compressor stopped


def _fresh(power: Any) -> bool:
    """A reading that may label the meter: measured, present, and no older than
    a cycle. A dead sensor's last value is not evidence about this minute
    [D030][D120]."""
    return (power.tag is ValueTag.MEASURED and power.value is not None
            and power.age_s is not None and power.age_s <= METER_LABEL_MAX_AGE_S)


def _outdoor_unit(climate: str, name: str | None) -> str:
    """A head with no outdoor-unit name is its own outdoor unit [D020]."""
    return name if name else f"own:{climate}"


@dataclass(slots=True)
class RoomObserver:
    """Builds a room's snapshot each cycle, and remembers each head's last
    house-load inference between cycles (Section 4.8)."""

    room: RoomConfig
    _load_steps: dict[str, _LoadStepMemory] = field(default_factory=dict)
    # when each outdoor unit's heads were all last put in off/fan-only: the
    # meter's reading at the change is still the compressor's last draw
    # [D119]
    _rest_since: dict[str, datetime] = field(default_factory=dict)

    def build(
        self,
        *,
        house: HouseConfig,
        states: Mapping[str, RawState],
        now: datetime,
        choices: RoomChoices,
        location: tuple[float, float] | None,
        forecast: Sequence[Mapping[str, Any]],
        forecast_temperature_unit: str | None,
        forecast_wind_unit: str | None,
        tariff: Sequence[TariffInterval],
        load_history: LoadHistory,
        commands: Mapping[str, datetime],
        draw_kw: Mapping[str, float | None],
        unit_meters: Mapping[str, str] | None = None,
        meter_history: UnitMeters | None = None,
        system_temperature_unit: str = "°C",
        measured_clear: float | None = None,
        # the outdoor units whose every head, in every room, is off or in
        # fan-only: a fan level may only be learned where that is true [D119]
        settled_units: frozenset[str] | None = None,
    ) -> Snapshot:
        """BUILD SNAPSHOT for this room from the raw states handed over.

        commands: the time of the last command sent to each climate entity
        in the house (Act). draw_kw: each outdoor unit's learned draw at
        its running effort (Model), None while not yet learned.
        unit_meters: each outdoor unit and the meter on its circuit [D110].
        meter_history: the units' own learned meter histories, keyed by outdoor
        unit [D119]. Each one learns its own stopped level from its own readings.
        """
        r = _Reader(states, now, system_temperature_unit)
        room = self.room
        meters = unit_meters or {}

        # ROOM TEMPERATURE and HUMIDITY: no age limit [D070]
        room_t = r.number(room.temperature_sensor, _TEMPERATURE, None)
        room_rh = r.number(room.humidity_sensor, _IDENTITY, None)

        heads = tuple(
            self._head(r, h.climate, _outdoor_unit(h.climate, h.outdoor_unit), h.frequency_sensor,
                       meters.get(_outdoor_unit(h.climate, h.outdoor_unit)) or h.unit_power,
                       load_history, commands, draw_kw, meter_history)
            for h in room.heads
        )
        # A unit's fan level is learned only from a settled reading on its own
        # meter, and only where every head on that unit is off or in fan-only.
        # The reading at the instant of the change can still be the
        # compressor's last draw, and another head may be working [D119].
        if meter_history is not None:
            by_unit: dict[str, list[HeadSnapshot]] = {}
            for h in heads:
                by_unit.setdefault(h.outdoor_unit, []).append(h)
            for unit, group in by_unit.items():
                # every head on the unit, in every room, must be off or in
                # fan-only: another room's head cooling on the same unit is
                # this unit running, not this unit's fan level [D119]
                if settled_units is not None and unit not in settled_units:
                    self._rest_since.pop(unit, None)
                    continue
                if not all(h.mode in _MODES_NOT_RUNNING for h in group):
                    self._rest_since.pop(unit, None)
                    continue
                since = self._rest_since.setdefault(unit, now)
                if (now - since).total_seconds() < METER_REST_SETTLE_S:
                    continue
                settled = next((h.power for h in group
                                if _fresh(h.power)
                                and h.power.age_s is not None
                                and h.power.age_s <= (now - since).total_seconds() - METER_REST_SETTLE_S), None)
                if settled is not None:
                    meter_history.observe_resting(now, unit, settled.value)
        room_t = _stand_in(room_t, [h.own_temperature for h in heads])
        room_rh = _stand_in(room_rh, [h.own_humidity for h in heads])

        # OUTDOOR: too old after 3 hours [D030]
        out_t = r.number(house.outdoor_temperature, _TEMPERATURE, OUTDOOR_TOO_OLD_S)
        out_rh = r.number(house.outdoor_humidity, _IDENTITY, OUTDOOR_TOO_OLD_S)
        out_w = r.number(house.outdoor_wind, _SPEED_MS, OUTDOOR_TOO_OLD_S)
        hours = _forecast_hours(forecast, forecast_temperature_unit, forecast_wind_unit, out_t.value, out_rh.value,
                                out_w.value)
        # no outdoor sensor, or one gone quiet: the forecast's hour stands in, so the room still learns
        out_t = _forecast_stands_in(out_t, hours, now, lambda h: h.temperature)
        out_rh = _forecast_stands_in(out_rh, hours, now, lambda h: h.humidity)

        # HOUSE: power readings too old after 15 minutes [D030]
        load = r.number(house.house_load, _POWER_KW, POWER_TOO_OLD_S)
        solar = r.number(house.solar_power, _POWER_KW, POWER_TOO_OLD_S)
        charge = r.number(house.battery_charge, _IDENTITY, POWER_TOO_OLD_S)
        grid = r.number(house.grid_power, _POWER_KW, POWER_TOO_OLD_S)

        blinds = tuple(_blind_position(r, b) for b in room.blinds)
        sun = _sun(r, room, location, now, hours, blinds, measured_clear)

        tariff_now = next((i for i in tariff if i.start <= now < i.end), None)
        tariff_ahead = tuple(sorted((i for i in tariff if i.start > now), key=lambda i: i.start))

        return Snapshot(
            room_id=room.room_id,
            time=now,
            room_temperature=room_t,
            room_humidity=room_rh,
            heads=heads,
            sun=sun,
            outdoor_temperature=out_t,
            outdoor_humidity=out_rh,
            outdoor_wind_ms=out_w,
            forecast=hours,
            presence=r.flag(room.presence_sensor),
            leave_pressed_at=choices.leave_pressed_at,
            precool_ready_by=choices.precool_ready_by,
            openings=tuple(f for f in (r.flag(o) for o in room.openings) if f is not None),
            # a door to another room is an opening for the stop, but not for the
            # air: it is kept apart so only `openings` reaches the vent term
            # [D111]
            interior_openings=tuple(f for f in (r.flag(o) for o in room.interior_openings) if f is not None),
            blind_positions=blinds,
            sleep_schedule=r.flag(room.sleep_schedule),
            house_load_kw=load,
            solar_kw=solar,
            battery_charge_pct=charge,
            grid_kw=grid,
            tariff_now=tariff_now,
            tariff_ahead=tariff_ahead,
            stale=tuple(r.stale),
        )

    # ------------------------------------------------------------------
    def _head(
        self,
        r: _Reader,
        climate: str,
        outdoor_unit: str,
        frequency_sensor: str | None,
        power_sensor: str | None,
        load_history: LoadHistory,
        commands: Mapping[str, datetime],
        draw_kw: Mapping[str, float | None],
        meter_history: UnitMeters | None = None,
    ) -> HeadSnapshot:
        raw = r.raw(climate)
        frequency = (
            r.number(frequency_sensor, _IDENTITY, None) if frequency_sensor else Reading(None, ValueTag.MISSING)
        )
        power = r.number(power_sensor, _POWER_KW, POWER_TOO_OLD_S) if power_sensor else Reading(None, ValueTag.MISSING)
        if raw is None or raw.state in MISSING_STATES:
            return HeadSnapshot(climate, outdoor_unit, False, None, None, None, None, None, None, None, None,
                                frequency, CompressorState.UNKNOWN, CompressorSource.UNKNOWN, power)
        attrs = raw.attributes
        setpoint = r.system_temperature(attrs.get("temperature"))
        if setpoint is None:
            lo = r.system_temperature(attrs.get("target_temp_low"))
            hi = r.system_temperature(attrs.get("target_temp_high"))
            # a unit that holds a range: the middle [D081]
            setpoint = (lo + hi) / 2.0 if lo is not None and hi is not None else None
        action_raw = attrs.get("hvac_action")
        action = str(action_raw) if action_raw is not None else None
        state, source = self._compressor(climate, outdoor_unit, frequency, power, action, raw.state, load_history,
                                         commands, draw_kw, r.now, meter_history)
        return HeadSnapshot(
            climate=climate,
            outdoor_unit=outdoor_unit,
            available=True,
            mode=raw.state,
            setpoint=setpoint,
            hvac_action=action,
            own_temperature=r.system_temperature(attrs.get("current_temperature")),
            own_humidity=_to_float(attrs.get("current_humidity")),
            fan_mode=_str_or_none(attrs.get("fan_mode")),
            vertical_vane=_str_or_none(attrs.get("swing_mode")),
            horizontal_vane=_str_or_none(attrs.get("swing_horizontal_mode")),
            frequency=frequency,
            compressor=state,
            compressor_source=source,
            power=power,
        )

    def _compressor(
        self,
        climate: str,
        outdoor_unit: str,
        frequency: Reading,
        power: Reading,
        action: str | None,
        mode: str,
        load_history: LoadHistory,
        commands: Mapping[str, datetime],
        draw_kw: Mapping[str, float | None],
        now: datetime,
        meter_history: UnitMeters | None = None,
    ) -> tuple[CompressorState, CompressorSource]:
        """COMPRESSOR STATE; the first answer that exists wins (4.8).

        The ladder is: what the unit measures itself, then what the house
        can infer [D110]. A compressor's frequency is the unit's own word;
        failing that, a meter on the circuit the compressor is wired to;
        failing that, the head's own hvac_action; failing that, the step in
        the house load. A house with none of these still works: it infers,
        which is what every house did before [D028].
        """
        # a head that is off or in fan-only is not running a compressor,
        # whatever a frequency sensor says: one sensor is often chosen for
        # every head on an outdoor unit, and reads another head's compressor
        # (decision of 27 October 2026; never "running" from the mode [D025])
        if mode in _MODES_NOT_RUNNING:
            # known stopped: when the head is put to work, its compressor
            # starts stopped. The settled meter reading teaches this unit
            # where its own fan sits in build(), not this one [D119].
            memory = self._load_steps.setdefault(climate, _LoadStepMemory())
            memory.state, memory.base = CompressorState.STOPPED, None
            return CompressorState.STOPPED, CompressorSource.MODE
        # 1. frequency sensor MEASURED: running if above 0 Hz [Prop]. Its
        # reading labels the meter for the running or stopped distribution.
        if frequency.tag is ValueTag.MEASURED and frequency.value is not None:
            running = frequency.value > 0.0
            if meter_history is not None and _fresh(power):
                if running:
                    meter_history.observe_running(now, outdoor_unit, power.value)
                else:
                    meter_history.observe_resting(now, outdoor_unit, power.value)
            return (CompressorState.RUNNING if running else CompressorState.STOPPED), CompressorSource.FREQUENCY
        # 2. the meter on this unit's circuit MEASURED [D110][D120]. Its
        # reading is weighed against the unit's own learned stopped and
        # running distributions; it is silent where neither explains it.
        # Read with the head's mode: in a working mode, power at this unit's
        # own learned fan level means the compressor is not running.
        if (power.tag is ValueTag.MEASURED and power.value is not None and meter_history is not None):
            kw = power.value
            state, _ = meter_history.believe(outdoor_unit, kw, draw_kw.get(outdoor_unit))
            if state is not None:
                return state, CompressorSource.METER
            resting = meter_history.resting(outdoor_unit)
            noise = meter_history.noise(outdoor_unit)
            floor = resting if resting is not None else 0.0
            sigma = math.sqrt(max((noise * noise) if noise is not None else 0.0,
                                  METER_MODEL_MIN_VAR_KW2))
            # No learned resting level: only the noise floor can say "stopped",
            # so take a wider margin. A learned resting level keeps the tight
            # band around that unit's own fan [D120].
            band = (6.0 if resting is None else 3.0) * sigma
            if kw <= floor + band:
                return CompressorState.STOPPED, CompressorSource.METER
        # 3. hvac_action reported [D025], another label for the meter model
        if action in _ACTION_RUNNING:
            if meter_history is not None and _fresh(power):
                meter_history.observe_running(now, outdoor_unit, power.value)
            return CompressorState.RUNNING, CompressorSource.HVAC_ACTION
        if action in _ACTION_NOT_RUNNING:
            if meter_history is not None and _fresh(power):
                meter_history.observe_resting(now, outdoor_unit, power.value)
            return CompressorState.STOPPED, CompressorSource.HVAC_ACTION
        # 4. the house power, watched while the head is in a working mode.
        #    Only for a unit with no meter of its own. A meter that exists but
        #    cannot decide is not permission to ask the house total: it cannot
        #    see a 110 W inverter against an 800 W house, and asking it called
        #    the office stopped while it was cooling, which held the room on
        #    fan at 31.4 (27 November 2026). Unknown counts as running wherever
        #    the component decides what to do [D101][D110][D120].
        if power.tag is ValueTag.MEASURED and power.value is not None and meter_history is not None:
            return CompressorState.UNKNOWN, CompressorSource.UNKNOWN
        memory = self._load_steps.setdefault(climate, _LoadStepMemory())
        _watch_power(memory, load_history, draw_kw.get(outdoor_unit), now)
        if memory.state is not CompressorState.UNKNOWN:
            return memory.state, CompressorSource.LOAD_STEP
        # 5. otherwise UNKNOWN [Prop]
        return CompressorState.UNKNOWN, CompressorSource.UNKNOWN


def _watch_power(memory: _LoadStepMemory, load_history: LoadHistory, draw: float | None, now: datetime) -> None:
    """HOUSE POWER (4.8) [D101]. Off or fan-only is not
    running. In any other mode a rise in the house power is the compressor
    starting, and a fall back to where it stood before is it stopping.

    The power now is its average over the last minute; where it stood is
    its median over the 3 minutes before that. A rise of the step (half
    the unit's learned draw, never less than three times the house's own
    learned noise; that alone before any draw is learned) is a start, and where it stood is kept as the power with this
    compressor stopped. It is a stop only when the load falls back to that
    level within the house's own noise. An inverter slows as the room nears
    its setpoint and can draw close to its stopped level while still
    running, so half the compressor's draw is not a stop threshold [D101].
"""
    noise_step = load_history.step_kw()
    if noise_step is None:
        return  # the house's noise is not yet known
    step = max(LOAD_STEP_SHARE_OF_DRAW * draw, noise_step) if draw else noise_step
    recent_start = now - timedelta(seconds=LOAD_WATCH_RECENT_S)
    recent = [kw for _, kw in load_history.between(recent_start, now)]
    earlier = [kw for _, kw in load_history.between(recent_start - timedelta(seconds=DRAW_BASELINE_S), recent_start)]
    if not recent or not earlier:
        return
    level = statistics.fmean(recent)
    # the median: the first reading of a rise falls in these 3 minutes as
    # often as not, and must not lift where the power stood stopped
    before = statistics.median(earlier)
    if memory.state is CompressorState.RUNNING:
        # a fall back to the stopped level is the stop; a low inverter draw
        # that stays above it is the compressor slowing, not stopping [D101]
        if memory.base is not None and level <= memory.base + noise_step / 2.0:
            memory.state = CompressorState.STOPPED
            memory.base = level
        return
    # stopped, or not yet known: a rise over the 3 minutes before is a
    # start, and those 3 minutes are where the power stands with it stopped
    if level - before >= step:
        memory.state, memory.base = CompressorState.RUNNING, before
    # No stop is taken from a fall alone. A stop is the load coming back to
    # where it stood with the compressor stopped, which needs a known base;
    # without one the answer is unknown, and unknown counts as running
    # wherever the component decides what to do [D101]. A low inverter
    # slowing while the room is still hot is exactly a fall with no base,
    # and calling it a stop held the office on fan while it was 5 points
    # above its band (27 November 2026).


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def _stand_in(reading: Reading, own_values: Sequence[float | None]) -> Reading:
    """The unit's own reading stands in for a missing room reading, tagged
    so the model never learns from it [D074]; otherwise MISSING [D018]."""
    if reading.tag is ValueTag.MEASURED:
        return reading
    for v in own_values:
        if v is not None:
            return Reading(v, ValueTag.STOOD_IN, reading.entity_id, reading.age_s)
    return Reading(None, ValueTag.MISSING, reading.entity_id, reading.age_s)


def _forecast_stands_in(
    reading: Reading, hours: Sequence[ForecastHour], now: datetime, value: Callable[[ForecastHour], float | None]
) -> Reading:
    """The forecast's value for the hour now stands in for an outdoor
    reading that is missing or too old, tagged ESTIMATED; the model learns
    from it as from the sensor: the outdoor reading is one of what drives
    the room, never what the filter corrects on [D099]. Otherwise the
    reading as it is."""
    if reading.value is not None:
        return reading
    for h in hours:
        if h.start <= now < h.start + timedelta(hours=1):
            v = value(h)
            if v is not None:
                return Reading(v, ValueTag.ESTIMATED, reading.entity_id, reading.age_s)
    return reading


def _blind_position(r: _Reader, entity_id: str) -> Reading:
    """A blind's open fraction, 0 to 1, from its current_position; MISSING
    when its position cannot be read [D022]."""
    raw = r.raw(entity_id)
    if raw is None or raw.state in MISSING_STATES:
        return Reading(None, ValueTag.MISSING, entity_id)
    pos = _to_float(raw.attributes.get("current_position"))
    if pos is None:
        return Reading(None, ValueTag.MISSING, entity_id)
    return Reading(min(max(pos, 0.0), 100.0) / 100.0, ValueTag.MEASURED, entity_id)


def clear_sky_fraction(cloud_coverage: float | None, uv_index: float | None) -> float | None:
    """f_clear from the forecast for this hour [Set]; None when neither is
    known. Cloud c: 0.2 + 0.8 (1 - c/90) below 90 %, 0.2 at or above;
    otherwise UV index / 8, no more than 1."""
    if cloud_coverage is not None:
        if cloud_coverage >= CLEAR_SKY_CLOUD_LIMIT:
            return CLEAR_SKY_FLOOR
        return CLEAR_SKY_FLOOR + (1.0 - CLEAR_SKY_FLOOR) * (1.0 - cloud_coverage / CLEAR_SKY_CLOUD_LIMIT)
    if uv_index is not None:
        return min(max(uv_index, 0.0) / CLEAR_SKY_UV_DIVISOR, 1.0)
    return None


def _hour_for(hours: Sequence[ForecastHour], now: datetime) -> ForecastHour | None:
    for h in hours:
        if h.start <= now < h.start + timedelta(hours=1):
            return h
    return None


def _sun(
    r: _Reader,
    room: RoomConfig,
    location: tuple[float, float] | None,
    now: datetime,
    hours: Sequence[ForecastHour],
    blinds: Sequence[Reading],
    measured_clear: float | None = None,
) -> SunSnapshot:
    """SUN ON THE GLASS, 0 to 1 [D023]. f_clear from the forecast's cloud
    cover or UV; where it has neither, from the house's solar power against
    its learned clear-sky most (sun.py SolarReference) [Prop]."""
    transmission = (
        sum(blind_transmission(b.value) for b in blinds) / len(blinds) if blinds else 1.0
    )
    on_glass: bool | None = None
    source = "geometry"
    sensor = r.flag(room.sun_sensor)
    if sensor is not None and sensor.value is not None:
        on_glass, source = sensor.value, "sensor"  # [Set]
    else:
        facing = WINDOW_FACINGS.get(room.window_facing) if room.window_facing else None
        position = sun_position(location[0], location[1], now) if location is not None else None
        answer = sun_on_window(position, facing, room.overhang_projection_m, room.overhang_height_m)
        on_glass = None if answer is SunOnWindow.CANNOT_SAY else answer is SunOnWindow.ON
        if sensor is not None:
            source = "geometry (sensor missing)"
    if not on_glass:
        # not on the glass, or cannot say: sun counted as 0
        return SunSnapshot(on_glass, source, 1.0, transmission, 0.0, ValueTag.MEASURED)
    hour = _hour_for(hours, now)
    f_clear = clear_sky_fraction(hour.cloud_coverage, hour.uv_index) if hour is not None else None
    tag = ValueTag.MEASURED
    if f_clear is None and measured_clear is not None:
        f_clear, source = measured_clear, source + ", solar power"
    if f_clear is None:
        f_clear, tag = 1.0, ValueTag.ESTIMATED  # the filter does not correct on it [Prop]
    return SunSnapshot(True, source, f_clear, transmission, f_clear * transmission, tag)


def _forecast_hours(
    forecast: Sequence[Mapping[str, Any]],
    temperature_unit: str | None,
    wind_unit: str | None,
    out_t: float | None,
    out_rh: float | None,
    out_w: float | None,
) -> tuple[ForecastHour, ...]:
    """The hourly forecast; any value it leaves out is filled from the
    outdoor sensors' readings now [Prop]."""
    to_c = _TEMPERATURE.get(temperature_unit)
    to_ms = _SPEED_MS.get(wind_unit)
    out: list[ForecastHour] = []
    for item in forecast:
        when_raw = item.get("datetime")
        try:
            start = datetime.fromisoformat(str(when_raw))
        except ValueError:
            continue
        if start.tzinfo is None:
            continue
        t = _to_float(item.get("temperature"))
        w = _to_float(item.get("wind_speed"))
        rh = _to_float(item.get("humidity"))
        out.append(
            ForecastHour(
                start=start,
                temperature=to_c(t) if t is not None and to_c is not None else out_t,
                humidity=rh if rh is not None else out_rh,
                wind_ms=to_ms(w) if w is not None and to_ms is not None else out_w,
                cloud_coverage=_to_float(item.get("cloud_coverage")),
                uv_index=_to_float(item.get("uv_index")),
            )
        )
    out.sort(key=lambda h: h.start)
    return tuple(out)
