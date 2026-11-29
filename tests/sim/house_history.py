"""A room as the recorder saw it: readings from export CSVs (4.9).

The architecture's plant for training is "the room's own learned model and
recorded weather" (4.9). This is the recorded half: the export written by
`tools/export_window.sh` read back as the readings a room takes, the band it
actually had, and the unit's own state.

An export is one CSV with `entity_id,last_updated_ts,local_time,state,
shared_attrs`. A reading at a moment is the last row at or before it, which is
how the recorder is read: a sensor reports when it changes, not on a timer.
Lookups are by binary search, so a fortnight of history is not quadratic.

Nothing here decides anything: it is input, and a reading outside the window
is missing rather than guessed.
"""

from __future__ import annotations

import bisect
import csv
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from tests.pure._load import load

models = load("models")

VT = models.ValueTag


@dataclass(frozen=True, slots=True)
class Series:
    """One entity's readings: (moment, value), in time order."""

    entity: str
    points: tuple[tuple[datetime, float], ...]
    times: tuple[datetime, ...] = ()

    def __post_init__(self) -> None:
        if not self.times and self.points:
            object.__setattr__(self, "times", tuple(p[0] for p in self.points))

    def at(self, when: datetime, limit_s: float | None = None) -> models.Reading:
        """The last reading at or before `when`; missing when there is none,
        or when it is older than `limit_s` [D030]."""
        if not self.times:
            return models.Reading(None, VT.MISSING)
        index = bisect.bisect_right(self.times, when) - 1
        if index < 0:
            return models.Reading(None, VT.MISSING)
        moment, value = self.points[index]
        if limit_s is not None and (when - moment).total_seconds() > limit_s:
            return models.Reading(None, VT.MISSING)
        return models.Reading(value, VT.MEASURED)


def _series(entity: str, points: Iterable[tuple[datetime, float]]) -> Series:
    ordered = tuple(sorted(points, key=lambda p: p[0]))
    return Series(entity, ordered, tuple(p[0] for p in ordered))


def _merge(*series: Series) -> Series:
    """Several windows of one entity as one series, later rows winning ties."""
    entity = next((s.entity for s in series if s.points), "")
    by_time: dict[datetime, float] = {}
    for s in series:
        for moment, value in s.points:
            by_time[moment] = value
    return _series(entity, by_time.items())


def read_series(path: str | Path, entity: str) -> Series:
    """One entity's readings from an export."""
    points: list[tuple[datetime, float]] = []
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("entity_id") != entity:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                value = float(row["state"])
            except (KeyError, TypeError, ValueError):
                continue  # "unknown", "unavailable", a non-number: not a reading
            points.append((moment, value))
    return _series(entity, points)


def read_series_many(path: str | Path, entities: Iterable[str]) -> dict[str, Series]:
    """Several entities in one pass; entities with no rows are absent."""
    wanted = set(entities)
    by: dict[str, list[tuple[datetime, float]]] = {e: [] for e in wanted}
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            entity = row.get("entity_id")
            if entity not in wanted:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                value = float(row["state"])
            except (KeyError, TypeError, ValueError):
                continue
            by[entity].append((moment, value))
    return {e: _series(e, points) for e, points in by.items() if points}


def read_flags(path: str | Path, entities: Iterable[str]) -> dict[str, Series]:
    """On/off entities from an export, as 1.0 and 0.0.

    The binary sensors a room publishes — presence, doors and windows — are
    read here, because `read_series` keeps only numbers and would drop every
    row of them [4.9]."""
    wanted = set(entities)
    by: dict[str, list[tuple[datetime, float]]] = {e: [] for e in wanted}
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            entity = row.get("entity_id")
            if entity not in wanted:
                continue
            state = (row.get("state") or "").strip().lower()
            if state not in ("on", "off"):
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
            except (KeyError, TypeError, ValueError):
                continue
            by[entity].append((moment, 1.0 if state == "on" else 0.0))
    return {e: _series(e, points) for e, points in by.items() if points}


@dataclass(frozen=True, slots=True)
class Band:
    """The band in force at a moment, as the room published it."""

    low: float
    high: float


@dataclass(frozen=True, slots=True)
class Bands:
    """The room's band over time: the cost the policy is judged on."""

    points: tuple[tuple[datetime, Band], ...]
    times: tuple[datetime, ...] = ()

    def __post_init__(self) -> None:
        if not self.times and self.points:
            object.__setattr__(self, "times", tuple(p[0] for p in self.points))

    def at(self, when: datetime, limit_s: float | None = None) -> Band | None:
        """The band in force at a moment. A null band row is not published
        (there is no band while the room is unoccupied or Automatic control is
        off), so a caller that needs a band *now* passes a limit and gets None
        rather than last night's band [D030]."""
        if not self.times:
            return None
        index = bisect.bisect_right(self.times, when) - 1
        if index < 0:
            return None
        if limit_s is not None and (when - self.points[index][0]).total_seconds() > limit_s:
            return None
        return self.points[index][1]


def _bands(points: Iterable[tuple[datetime, Band]]) -> Bands:
    ordered = tuple(sorted(points, key=lambda p: p[0]))
    return Bands(ordered, tuple(p[0] for p in ordered))


def read_bands(path: str | Path, entity: str) -> Bands:
    """The band each `sensor.<room>` row carries, in time order.

    The export publishes the band the room actually had, so training never
    invents one: the room's own band is the cost the policy is judged on."""
    out: list[tuple[datetime, Band]] = []
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("entity_id") != entity:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                attrs = json.loads(row.get("shared_attrs") or "{}")
                if not isinstance(attrs, Mapping):
                    continue
                band = attrs.get("band") or {}
                out.append((moment, Band(float(band["low"]), float(band["high"]))))
            except (KeyError, TypeError, ValueError):
                continue
    return _bands(out)


@dataclass(frozen=True, slots=True)
class Unit:
    """The unit's own state at a moment, as the climate entity reported it."""

    mode: str | None
    setpoint: float | None
    action: str | None
    own_temperature: float | None


@dataclass(frozen=True, slots=True)
class Units:
    points: tuple[tuple[datetime, Unit], ...]
    times: tuple[datetime, ...] = ()

    def __post_init__(self) -> None:
        if not self.times and self.points:
            object.__setattr__(self, "times", tuple(p[0] for p in self.points))

    def at(self, when: datetime) -> Unit | None:
        if not self.times:
            return None
        index = bisect.bisect_right(self.times, when) - 1
        return self.points[index][1] if index >= 0 else None


def _units(points: Iterable[tuple[datetime, Unit]]) -> Units:
    ordered = tuple(sorted(points, key=lambda p: p[0]))
    return Units(ordered, tuple(p[0] for p in ordered))


def read_unit(path: str | Path, entity: str) -> Units:
    """The climate entity's own rows: mode, setpoint, action and its reading."""
    out: list[tuple[datetime, Unit]] = []
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("entity_id") != entity:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                attrs = json.loads(row.get("shared_attrs") or "{}")
                if not isinstance(attrs, Mapping):
                    continue
                setpoint = attrs.get("temperature")
                own = attrs.get("current_temperature")
                out.append((moment, Unit(
                    row.get("state"),
                    float(setpoint) if isinstance(setpoint, (int, float)) else None,
                    attrs.get("hvac_action"),
                    float(own) if isinstance(own, (int, float)) else None,
                )))
            except (KeyError, TypeError, ValueError):
                continue
    return _units(out)


@dataclass(frozen=True, slots=True)
class RoomHistory:
    """One room's recorded windows: the readings the model learns from, and
    the weather the plan looks at."""

    room_id: str
    climate: str
    room_temperature: Series
    room_humidity: Series
    outdoor_temperature: Series
    outdoor_humidity: Series
    house_load: Series | None = None
    solar: Series | None = None
    wind: Series | None = None
    presence: Series | None = None
    openings: tuple[Series, ...] = ()
    interior_openings: tuple[Series, ...] = ()
    units: Units = Units(())

    def window(self) -> tuple[datetime, datetime]:
        """The window the room's own readings cover."""
        if not self.room_temperature.points:
            raise ValueError("the room has no readings in this window")
        return self.room_temperature.points[0][0], self.room_temperature.points[-1][0]

    def snapshot(self, when: datetime, *, occupancy: bool = False) -> models.Snapshot:
        """The room at a moment, as Observe would have seen it: the readings
        that exist, tagged MEASURED; the rest missing."""
        outdoor_t = self.outdoor_temperature.at(when, 3 * 3600.0)
        outdoor_rh = self.outdoor_humidity.at(when, 3 * 3600.0)
        solar = self.solar.at(when, 900.0).value if self.solar is not None else None
        sun = 1.0 if (solar or 0.0) > 50.0 else 0.0
        unit = self.units.at(when)
        mode = unit.mode if unit is not None else "fan_only"
        running = unit is not None and (unit.action == "cooling" or (
            unit.mode in ("cool", "heat", "dry") and unit.action is None))
        head = models.HeadSnapshot(
            self.climate, f"own:{self.climate}", True, mode,
            unit.setpoint if unit is not None else None,
            unit.action if unit is not None else None,
            unit.own_temperature if unit is not None else None,
            None, "auto", None, None,
            models.Reading(None, VT.MISSING),
            models.CompressorState.RUNNING if running else models.CompressorState.STOPPED,
            models.CompressorSource.MODE,
        )
        return models.Snapshot(
            room_id=self.room_id,
            time=when,
            room_temperature=self.room_temperature.at(when),
            room_humidity=self.room_humidity.at(when),
            heads=(head,),
            sun=models.SunSnapshot(sun > 0, "recorded", 1.0, 1.0, sun, VT.MEASURED),
            outdoor_temperature=outdoor_t,
            outdoor_humidity=outdoor_rh,
            outdoor_wind_ms=self.wind.at(when, 3 * 3600.0) if self.wind is not None
            else models.Reading(0.0, VT.MEASURED),
            forecast=(), presence=None, leave_pressed_at=None, precool_ready_by=None,
            openings=(), blind_positions=(), sleep_schedule=None,
            house_load_kw=self.house_load.at(when, 900.0) if self.house_load is not None
            else models.Reading(None, VT.MISSING),
            solar_kw=self.solar.at(when, 900.0) if self.solar is not None else models.Reading(None, VT.MISSING),
            battery_charge_pct=models.Reading(None, VT.MISSING),
            grid_kw=models.Reading(None, VT.MISSING),
            tariff_now=None, tariff_ahead=(), stale=(),
        )


def _scaled(series: Series, factor: float) -> Series:
    """A series in the units Observe uses: W to kW, knots to m/s."""
    return _series(series.entity, ((moment, value * factor) for moment, value in series.points))


def read_room(paths: str | Path | Sequence[str | Path], *, room_id: str, climate: str,
              entities: Mapping[str, str]) -> RoomHistory:
    """A room's windows from one export or several. `entities` maps a role to
    an entity id: room_temperature, room_humidity, outdoor_temperature,
    outdoor_humidity, optionally house_load, solar, wind and unit."""
    files = [paths] if isinstance(paths, (str, Path)) else list(paths)
    parts = [read_series_many(f, entities.values()) for f in files]
    merged: dict[str, Series] = {}
    for entity in entities.values():
        found = [p[entity] for p in parts if entity in p]
        if found:
            merged[entity] = _merge(*found)

    def get(role: str) -> Series:
        entity = entities[role]
        if entity not in merged:
            raise ValueError(f"no readings for {role}: {entity}")
        return merged[entity]

    optional = {role: merged[entities[role]] for role in ("house_load", "solar", "wind")
                if role in entities and entities[role] in merged}
    # on/off channels: presence and each configured opening, kept per channel
    # so the network reads the opening itself, not an aggregate [4.9]
    flag_roles = [r for r in entities if r == "presence" or r.startswith(("opening_", "interior_opening_"))]
    merged_flags: dict[str, Series] = {}
    for role in flag_roles:
        parts_for = [read_flags(f, [entities[role]]) for f in files]
        present = [p[entities[role]] for p in parts_for if entities[role] in p]
        if present:
            merged_flags[role] = _merge(*present)

    def openings(prefix: str) -> tuple[Series, ...]:
        roles = sorted((r for r in merged_flags if r.startswith(prefix)),
                       key=lambda r: int(r.rsplit("_", 1)[1]))
        return tuple(merged_flags[r] for r in roles)
    # the export is in the house's units: watts for the meters, knots for the
    # wind. Observe works in kW and m/s, so convert here, once [D028]
    if "house_load" in optional:
        optional["house_load"] = _scaled(optional["house_load"], 1e-3)
    if "solar" in optional:
        optional["solar"] = _scaled(optional["solar"], 1e-3)
    if "wind" in optional:
        optional["wind"] = _scaled(optional["wind"], 0.514444)
    units = _units([u for f in files for u in read_unit(f, entities["unit"]).points]) \
        if "unit" in entities else Units(())
    return RoomHistory(
        room_id=room_id,
        climate=climate,
        room_temperature=get("room_temperature"),
        room_humidity=get("room_humidity"),
        outdoor_temperature=get("outdoor_temperature"),
        outdoor_humidity=get("outdoor_humidity"),
        units=units,
        presence=merged_flags.get("presence"),
        openings=openings("opening_"),
        interior_openings=openings("interior_opening_"),
        **optional,
    )


def restrict(history: RoomHistory, start: datetime, end: datetime) -> RoomHistory:
    """The room's readings between two moments, by row.

    This is how a holdout is taken: the split is on the row's own timestamp,
    never on a file name, so no scored row can also be a trained row."""
    def within(series: Series | None) -> Series | None:
        if series is None:
            return None
        return _series(series.entity, ((m, v) for m, v in series.points if start <= m <= end))

    return RoomHistory(
        room_id=history.room_id,
        climate=history.climate,
        room_temperature=within(history.room_temperature),
        room_humidity=within(history.room_humidity),
        outdoor_temperature=within(history.outdoor_temperature),
        outdoor_humidity=within(history.outdoor_humidity),
        house_load=within(history.house_load),
        solar=within(history.solar),
        wind=within(history.wind),
        presence=within(history.presence),
        openings=tuple(s for s in (within(o) for o in history.openings) if s is not None),
        interior_openings=tuple(s for s in (within(o) for o in history.interior_openings) if s is not None),
        units=_units([(m, u) for m, u in history.units.points if start <= m <= end]),
    )


def restrict_bands(bands: Bands, start: datetime, end: datetime) -> Bands:
    return _bands([(m, b) for m, b in bands.points if start <= m <= end])


def read_bands_many(paths: str | Path | Sequence[str | Path], entity: str) -> Bands:
    files = [paths] if isinstance(paths, (str, Path)) else list(paths)
    return _bands([p for f in files for p in read_bands(f, entity).points])


def conditions_ahead(history: RoomHistory, when: datetime, steps: int,
                     step_minutes: int = 5) -> list[Any]:
    """The recorded weather ahead of a moment, as the plan's Conditions.

    Training may look ahead: the window is the past, and the weather that
    followed is recorded. Nothing here is a forecast the house did not have —
    it is what the plan would have seen had the forecast been exact."""
    from tests.pure._load import load as _load

    plan = _load("control.plan")
    out: list[Any] = []
    for i in range(1, steps + 1):
        moment = when + timedelta(minutes=step_minutes * i)
        # one limit, the plan's own three hours [D030]: a window whose
        # weather is older than that is not a decision, and the caller drops
        # it rather than pricing a day on yesterday's reading
        outdoor = history.outdoor_temperature.at(moment, 3 * 3600.0).value
        rh = history.outdoor_humidity.at(moment, 3 * 3600.0).value
        if outdoor is None or rh is None:
            raise ValueError(f"no recorded weather at {moment}")
        solar = history.solar.at(moment, 900.0).value if history.solar is not None else 0.0
        out.append(plan.Conditions(moment, moment.hour + moment.minute / 60.0, outdoor, rh,
                                   bool((solar or 0.0) > 50.0), 1.0))
    return out
