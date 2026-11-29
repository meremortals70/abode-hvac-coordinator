"""The room's own recorded past: its readings, its unit and its stored model.

This is the reader the network's seed is built on. Nothing here decides
anything and nothing here fits anything: it turns a diagnostics download and
a set of recorder exports into the room's history, the room's stored plant and
the unit's own learned draw, and the seed in `train_network.py` does the rest.

There is no policy in this design, so there is no policy trainer here: a
network learns the room's response, and the plan's own optimiser chooses
what the unit does (4.9).
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.pure._load import load

memory = load("memory")
physics = load("model.physics")
unit = load("model.unit")


def file_date(path: str | Path) -> date | None:
    """The day an export is tagged with, from its name: abode_<room>_<date>.
    A file with no date is not a night's export and is not used [D031]."""
    found = re.search(r"(\d{4}-\d{2}-\d{2})", Path(path).stem)
    if found is None:
        return None
    return datetime.strptime(found.group(1), "%Y-%m-%d").date()


def room_entities(payload: Mapping[str, Any], room: Mapping[str, Any]) -> dict[str, str]:
    """Every entity a room's plant needs, from the diagnostics itself.

    Each room trains on its own readings, its own unit and the house's
    recorded weather: nothing here is shared between rooms except the weather,
    which is the same outdoors for all of them [D104]."""
    settings = room.get("settings") or {}
    house = payload.get("house") or {}
    air = (settings.get("air_conditioners") or [{}])[0]
    entities = {
        "room_temperature": settings.get("temperature_sensor"),
        "room_humidity": settings.get("humidity_sensor"),
        "outdoor_temperature": house.get("outdoor_temperature"),
        "outdoor_humidity": house.get("outdoor_humidity"),
        "unit": air.get("climate"),
    }
    for role, key in (("house_load", "house_load"), ("solar", "solar_power"), ("wind", "outdoor_wind")):
        if house.get(key):
            entities[role] = house[key]
    if settings.get("presence_sensor"):
        entities["presence"] = settings["presence_sensor"]
    for role, key in (("opening", "openings"), ("interior_opening", "interior_openings")):
        for i, entity in enumerate(settings.get(key) or []):
            entities[f"{role}_{i}"] = entity
    missing = [role for role, entity in entities.items() if not entity]
    if missing:
        raise ValueError(f"{settings.get('name')}: no entity for {', '.join(missing)}")
    return {k: v for k, v in entities.items() if v}


def room_sensor(name: str) -> str:
    """The mode sensor a room publishes its band on: sensor.<name in snake>."""
    return "sensor." + name.strip().lower().replace(" ", "_")


MODES = frozenset({"cool", "heat", "dry", "fan_only"})


def load_model(diagnostics: Path, name: str) -> tuple[Any, Any, str]:
    """The room's stored model, the house's learned draw, and the room's
    outdoor unit, from a diagnostics download. All three come from the house
    itself: a rate's price is the unit's own learned draw, never a constant."""
    data = json.loads(diagnostics.read_text(encoding="utf-8"))
    payload = data.get("data") or data
    draw = unit.DrawLearner(has_load_sensor=True)
    draw.table = {unit_name: {int(k): tuple(v) for k, v in bins.items()}
                  for unit_name, bins in ((payload.get("draw") or {}).get("table") or {}).items()}
    for room in payload["rooms"].values():
        settings = room.get("settings") or {}
        if (settings.get("name") or "").lower() != name.lower():
            continue
        model = memory.room_from_dict(room["learned"]).model
        if model.heat is None:
            raise ValueError(f"{name}: the stored model has no heat filter")
        air = (settings.get("air_conditioners") or [{}])[0]
        outdoor = air.get("outdoor_unit")
        if not outdoor:
            raise ValueError(f"{name}: the room names no outdoor unit")
        return model, draw, outdoor
    raise ValueError(f"no room named {name} in the diagnostics")


def draw_for(rm: Any, draw: Any, outdoor: str) -> Any:
    """The room's draw at a rate, from the unit's own learned table.

    Without this the plan falls back to one constant for every rate
    (`plan.draw_of`), so a hard run costs the same as a soft one and the
    'best' action is biased to the highest rate. The fallback is silent,
    which is why a test pins this: see test_draw_prices_a_hard_run_above_a_soft_one."""
    fig = physics.figures(rm.heat.z)

    def at(rate: float) -> float | None:
        return draw.draw_at(outdoor, unit.effort_for_rate(fig, rate))

    return at


def rooms(payload: Mapping[str, Any]) -> list[tuple[str, dict[str, str]]]:
    out = []
    for room in payload["rooms"].values():
        settings = room.get("settings") or {}
        name = settings.get("name")
        if name:
            out.append((name, room_entities(payload, room)))
    return out
