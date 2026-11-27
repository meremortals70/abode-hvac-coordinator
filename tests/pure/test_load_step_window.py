"""The house power (4.8, source 3): a compressor starting 40 seconds after
its head is put in cool is seen, run in the coordinator's order: Observe
builds the snapshot before the cycle's own house-load reading is added."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from tests.pure._load import load

models = load("models")
observe = load("observe")

CLIMATE = "climate.living_room_aircon"
UNIT = "own:" + CLIMATE
T0 = datetime(2026, 11, 7, 3, 0, 0, tzinfo=UTC)


def _room() -> object:
    return models.RoomConfig(
        room_id="living", name="Living", heads=(models.HeadConfig(CLIMATE),),
        temperature_sensor="sensor.t", humidity_sensor="sensor.h",
        occupied_band=(23.0, 26.0), sleep_band=(20.0, 23.0), precool_band=(23.0, 26.0),
    )


def _states(now: datetime, mode: str) -> dict:
    attrs = {"current_temperature": 26.0, "temperature": 24.0}
    return {CLIMATE: models.RawState(CLIMATE, mode, attrs, T0, now)}


class LoadStepWindow(unittest.TestCase):
    def test_a_start_40_seconds_after_the_command_is_seen(self) -> None:
        observer = observe.RoomObserver(_room())
        lh = observe.LoadHistory()
        for k in range(40):  # the house's noise, learned over the half-hour before
            lh.add(T0 - timedelta(seconds=30 * (40 - k)), 1.0 + (0.03, -0.02, 0.01, -0.03)[k % 4])
        commands: dict[str, datetime] = {}
        command_at = T0 + timedelta(minutes=1)  # Act sends cool in this cycle
        start_at = command_at + timedelta(seconds=40)  # the compressor starts 40 s later

        seen = []
        now = T0
        while now <= T0 + timedelta(minutes=6):
            mode = "off" if now <= command_at else "cool"
            snap = observer.build(
                house=models.HouseConfig(house_load="sensor.load"), states=_states(now, mode), now=now,
                choices=models.RoomChoices(), location=None, forecast=(), forecast_temperature_unit=None,
                forecast_wind_unit=None, tariff=(), load_history=lh, commands=commands,
                draw_kw={UNIT: 1.5},
            )
            seen.append((now.strftime("%M:%S"), snap.heads[0].compressor.value))
            lh.add(now, 1.0 + (1.5 if now >= start_at else 0.0))  # coordinator._house
            if now == command_at:
                commands[CLIMATE] = now
            now += timedelta(seconds=30)
        self.assertIn("running", {s for _, s in seen}, f"compressor by cycle: {seen}")

    def test_an_inverter_slowing_down_is_not_a_stop(self) -> None:
        """A dry compressor drawing near its stopped level is still running
        [D101]. The observer must not turn that drop into a stop, because the
        plan then blocks dry for five minutes and the room drifts out."""
        observer = observe.RoomObserver(_room())
        lh = observe.LoadHistory()
        for k in range(60):  # the house's noise before the run
            lh.add(T0 - timedelta(seconds=30 * (60 - k)), 0.65 + (0.01, -0.01, 0.0, 0.02)[k % 4])
        start_at = T0 + timedelta(minutes=2)
        slow_at = T0 + timedelta(minutes=5)

        def load_at(now: datetime) -> float:
            if now < start_at:
                return 0.65
            if now < slow_at:
                return 1.15
            return 0.77  # 0.12 kW above the stopped level, inside the old half-draw stop band

        seen: list[tuple[str, str]] = []
        now = T0
        while now <= T0 + timedelta(minutes=12):
            snap = observer.build(
                house=models.HouseConfig(house_load="sensor.load"), states=_states(now, "dry"), now=now,
                choices=models.RoomChoices(), location=None, forecast=(), forecast_temperature_unit=None,
                forecast_wind_unit=None, tariff=(), load_history=lh, commands={},
                draw_kw={UNIT: 0.5},
            )
            seen.append((now.strftime("%H:%M:%S"), snap.heads[0].compressor.value))
            lh.add(now, load_at(now))
            now += timedelta(seconds=30)
        self.assertEqual(seen[-1][1], "running", f"compressor by cycle: {seen}")

    def test_a_real_stop_is_still_seen_at_the_stopped_level(self) -> None:
        """A compressor that really stops is still seen [D101]."""
        observer = observe.RoomObserver(_room())
        lh = observe.LoadHistory()
        for k in range(60):  # the house's noise before the run
            lh.add(T0 - timedelta(seconds=30 * (60 - k)), 0.65 + (0.01, -0.01, 0.0, 0.02)[k % 4])
        start_at = T0 + timedelta(minutes=2)
        stop_at = T0 + timedelta(minutes=5)

        def load_at(now: datetime) -> float:
            if now < start_at:
                return 0.65
            if now < stop_at:
                return 1.15
            return 0.65

        seen: list[tuple[str, str]] = []
        now = T0
        while now <= T0 + timedelta(minutes=12):
            snap = observer.build(
                house=models.HouseConfig(house_load="sensor.load"), states=_states(now, "dry"), now=now,
                choices=models.RoomChoices(), location=None, forecast=(), forecast_temperature_unit=None,
                forecast_wind_unit=None, tariff=(), load_history=lh, commands={},
                draw_kw={UNIT: 0.5},
            )
            seen.append((now.strftime("%H:%M:%S"), snap.heads[0].compressor.value))
            lh.add(now, load_at(now))
            now += timedelta(seconds=30)
        self.assertIn("running", {s for _, s in seen}, f"compressor by cycle: {seen}")
        self.assertEqual(seen[-1][1], "stopped", f"compressor by cycle: {seen}")


if __name__ == "__main__":
    unittest.main()
