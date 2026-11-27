"""The recorder's export read back as the room's own readings (4.9).

The architecture's training plant is "the room's own learned model and
recorded weather". These tests cover the recorded half: what an export
contains, how a reading at a moment is found, and what counts as missing.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from tests.pure._load import load

models = load("models")
from tests.sim import house_history as hh

CSV = """entity_id,last_updated_ts,local_time,state,shared_attrs
sensor.room_t,1,"2026-11-24 21:00:00",24.5,{}
sensor.room_t,2,"2026-11-24 21:05:00",24.2,{}
sensor.room_t,3,"2026-11-24 21:10:00",unknown,{}
sensor.room_rh,1,"2026-11-24 21:00:00",55,{}
sensor.out_t,1,"2026-11-24 21:00:00",29.0,{}
sensor.out_rh,1,"2026-11-24 21:00:00",61,{}
sensor.load,1,"2026-11-24 21:00:00",850,{}
sensor.solar,1,"2026-11-24 21:00:00",0,{}
"""


class Reading(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "export.csv"
        self.path.write_text(CSV, encoding="utf-8")

    def tearDown(self) -> None:
        self.dir.cleanup()

    def test_a_reading_is_the_last_one_at_or_before_the_moment(self) -> None:
        series = hh.read_series(self.path, "sensor.room_t")
        at = datetime(2026, 11, 24, 21, 7)
        self.assertEqual(series.at(at).value, 24.2)  # 21:05, not the later row
        self.assertEqual(series.at(datetime(2026, 11, 24, 20, 59)).tag, models.ValueTag.MISSING)

    def test_an_old_reading_is_missing_when_it_has_an_age_limit(self) -> None:
        # [D030]: outdoor readings are too old after three hours; the room's
        # own have no limit, which is why the limit is passed in, not assumed
        series = hh.read_series(self.path, "sensor.out_t")
        far = datetime(2026, 11, 25, 1, 30)
        self.assertEqual(series.at(far, 3 * 3600.0).tag, models.ValueTag.MISSING)
        self.assertEqual(series.at(far).tag, models.ValueTag.MEASURED)

    def test_a_state_that_is_not_a_number_is_not_a_reading(self) -> None:
        series = hh.read_series(self.path, "sensor.room_t")
        self.assertEqual(len(series.points), 2)  # "unknown" is dropped, not zeroed

    def test_a_room_window_and_snapshot(self) -> None:
        history = hh.read_room(
            self.path, room_id="living", climate="climate.living",
            entities={
                "room_temperature": "sensor.room_t",
                "room_humidity": "sensor.room_rh",
                "outdoor_temperature": "sensor.out_t",
                "outdoor_humidity": "sensor.out_rh",
                "house_load": "sensor.load",
                "solar": "sensor.solar",
            },
        )
        first, last = history.window()
        self.assertEqual((first, last), (datetime(2026, 11, 24, 21, 0), datetime(2026, 11, 24, 21, 5)))
        snap = history.snapshot(datetime(2026, 11, 24, 21, 6))
        self.assertEqual(snap.room_temperature.value, 24.2)
        self.assertEqual(snap.room_humidity.value, 55.0)
        self.assertEqual(snap.outdoor_temperature.value, 29.0)
        self.assertEqual(snap.house_load_kw.value, 0.85)  # W to kW
        self.assertEqual(snap.time, datetime(2026, 11, 24, 21, 6))

    def test_a_missing_role_is_refused_rather_than_guessed(self) -> None:
        with self.assertRaises(ValueError):
            hh.read_room(
                self.path, room_id="living", climate="climate.living",
                entities={
                    "room_temperature": "sensor.room_t",
                    "room_humidity": "sensor.room_rh",
                    "outdoor_temperature": "sensor.nowhere",
                    "outdoor_humidity": "sensor.out_rh",
                },
            )


if __name__ == "__main__":
    unittest.main()
