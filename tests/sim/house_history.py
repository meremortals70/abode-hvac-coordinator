"""A room as the recorder saw it: readings from an export CSV.

The architecture's plant for training is "the room's own learned model and
recorded weather" (4.9). This module is the recorded half: it reads an export
written by `tools/export_window.sh` (the recorder's rows for one window) and
serves the readings a room needs, at any moment in that window.

An export is one CSV with the columns `entity_id,last_updated_ts,local_time,
state,shared_attrs`. A series is the rows for one entity, in time order. A
reading at a moment is the last row at or before it, which is how the recorder
is read: a sensor reports when it changes, not on a timer.

Nothing here decides anything: it is input, and a reading that is not in the
window is missing rather than guessed.
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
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

    def at(self, when: datetime, limit_s: float | None = None) -> models.Reading:
        """The last reading at or before `when`; missing when there is none,
        or when it is older than `limit_s` [D030]."""
        found: tuple[datetime, float] | None = None
        for moment, value in self.points:
            if moment > when:
                break
            found = (moment, value)
        if found is None:
            return models.Reading(None, VT.MISSING)
        if limit_s is not None and (when - found[0]).total_seconds() > limit_s:
            return models.Reading(None, VT.MISSING)
        return models.Reading(found[1], VT.MEASURED)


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
    points.sort(key=lambda p: p[0])
    return Series(entity, tuple(points))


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
    return {e: Series(e, tuple(sorted(points, key=lambda p: p[0]))) for e, points in by.items() if points}


@dataclass(frozen=True, slots=True)
class RoomHistory:
    """One room's recorded window: the readings the model learns from, and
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
    units: tuple[tuple[datetime, Unit], ...] = ()

    def window(self) -> tuple[datetime, datetime]:
        """The window the room's own readings cover."""
        first = self.room_temperature.points[0][0] if self.room_temperature.points else None
        last = self.room_temperature.points[-1][0] if self.room_temperature.points else None
        if first is None or last is None:
            raise ValueError("the room has no readings in this window")
        return first, last

    def snapshot(self, when: datetime, *, occupancy: bool = False) -> models.Snapshot:
        """The room at a moment, as Observe would have seen it: the readings
        that exist, tagged MEASURED; the rest missing. The unit's mode is not
        taken from the export, because the export has the house's, and the
        plant is the model's own room driven by the recorded weather."""
        outdoor_t = self.outdoor_temperature.at(when, 3 * 3600.0)
        outdoor_rh = self.outdoor_humidity.at(when, 3 * 3600.0)
        sun = 1.0 if (self.solar is not None and self.solar.at(when, 900.0).value or 0.0) > 50.0 else 0.0
        unit = unit_at(self.units, when) if self.units else None
        mode = unit.mode if unit is not None else "fan_only"
        running = unit is not None and (unit.action == "cooling" or (
            unit.mode in ("cool", "heat", "dry_") and unit.action is None))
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
    return Series(series.entity, tuple((moment, value * factor) for moment, value in series.points))


def read_room(path: str | Path, *, room_id: str, climate: str, entities: Mapping[str, str]) -> RoomHistory:
    """A room's window from an export. `entities` maps a Role to an entity id:
    room_temperature, room_humidity, outdoor_temperature, outdoor_humidity,
    and optionally house_load, solar, wind."""
    series = read_series_many(path, entities.values())
    def get(role: str) -> Series:
        entity = entities[role]
        if entity not in series:
            raise ValueError(f"no readings for {role}: {entity}")
        return series[entity]
    optional = {role: series[entities[role]] for role in ("house_load", "solar", "wind")
                if role in entities and entities[role] in series}
    units = read_unit(path, entities["unit"]) if "unit" in entities else ()
    # the export is in the house's units: watts for the meters, knots for the
    # wind. Observe works in kW and m/s, so convert here, once [D028]
    if "house_load" in optional:
        optional["house_load"] = _scaled(optional["house_load"], 1e-3)
    if "solar" in optional:
        optional["solar"] = _scaled(optional["solar"], 1e-3)
    if "wind" in optional:
        optional["wind"] = _scaled(optional["wind"], 0.514444)
    return RoomHistory(
        room_id=room_id,
        climate=climate,
        room_temperature=get("room_temperature"),
        room_humidity=get("room_humidity"),
        outdoor_temperature=get("outdoor_temperature"),
        outdoor_humidity=get("outdoor_humidity"),
        units=units,
        **optional,
    )


@dataclass(frozen=True, slots=True)
class Band:
    """The band in force at a moment, as the room published it."""

    low: float
    high: float


def read_bands(path: str | Path, entity: str) -> tuple[tuple[datetime, Band], ...]:
    """The band each `sensor.<room>` row carries, in time order.

    The export publishes the band the room actually had, so training never
    invents one: the room's own band is the cost the policy is judged on."""
    import json as _json

    out: list[tuple[datetime, Band]] = []
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("entity_id") != entity:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                attrs = _json.loads(row.get("shared_attrs") or "{}")
                band = attrs.get("band") or {}
                out.append((moment, Band(float(band["low"]), float(band["high"]))))
            except (KeyError, TypeError, ValueError):
                continue
    out.sort(key=lambda p: p[0])
    return tuple(out)


def band_at(bands: tuple[tuple[datetime, Band], ...], when: datetime) -> Band | None:
    """The last band at or before a moment."""
    found: Band | None = None
    for moment, band in bands:
        if moment > when:
            break
        found = band
    return found


@dataclass(frozen=True, slots=True)
class Unit:
    """The unit's own state at a moment, as the climate entity reported it."""

    mode: str | None
    setpoint: float | None
    action: str | None
    own_temperature: float | None


def read_unit(path: str | Path, entity: str) -> tuple[tuple[datetime, Unit], ...]:
    """The climate entity's own rows: mode, setpoint, action and its reading."""
    import json as _json

    out: list[tuple[datetime, Unit]] = []
    with open(path, encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if row.get("entity_id") != entity:
                continue
            try:
                moment = datetime.strptime(row["local_time"], "%Y-%m-%d %H:%M:%S")
                attrs = _json.loads(row.get("shared_attrs") or "{}")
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
    out.sort(key=lambda p: p[0])
    return tuple(out)


def unit_at(units: tuple[tuple[datetime, Unit], ...], when: datetime) -> Unit | None:
    found: Unit | None = None
    for moment, unit in units:
        if moment > when:
            break
        found = unit
    return found


def conditions_ahead(history: RoomHistory, when: datetime, steps: int, step_minutes: int = 5) -> list[Any]:
    """The recorded weather ahead of a moment, as the plan's Conditions.

    Training may look ahead: the window is the past, and the weather that
    followed is recorded. Nothing here is a forecast the house did not have —
    it is what the plan would have seen had the forecast been exact."""
    from datetime import timedelta

    from tests.pure._load import load as _load

    plan = _load("control.plan")
    out: list[Any] = []
    for i in range(1, steps + 1):
        moment = when + timedelta(minutes=step_minutes * i)
        outdoor = history.outdoor_temperature.at(moment, 3 * 3600.0).value
        rh = history.outdoor_humidity.at(moment, 3 * 3600.0).value
        if outdoor is None or rh is None:
            raise ValueError(f"no recorded weather at {moment}")
        solar = history.solar.at(moment, 900.0).value if history.solar is not None else 0.0
        out.append(plan.Conditions(moment, moment.hour + moment.minute / 60.0, outdoor, rh,
                                   bool((solar or 0.0) > 50.0), 1.0))
    return out
