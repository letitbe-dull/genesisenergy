from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from custom_components.genesisenergy import coordinator as coordinator_module
from custom_components.genesisenergy import sensor as sensor_module
from custom_components.genesisenergy.coordinator import (
    GenesisEnergyDataUpdateCoordinator,
)
from custom_components.genesisenergy.sensor import GenesisEnergyStatisticsSensor

CONSUMPTION_ID = "genesisenergy:electricity_consumption_daily"
COST_ID = "genesisenergy:electricity_cost_daily"


class _Recorder:
    """Hold hourly sums and answer the recorder calls the sensor makes."""

    def __init__(self) -> None:
        """Start with no statistics."""
        self.rows: dict[str, dict[float, float]] = {CONSUMPTION_ID: {}, COST_ID: {}}

    async def async_add_executor_job(self, target, *args):
        """Run a recorder query straight away."""
        return target(*args)

    def statistics_during_period(
        self, hass, start, end, statistic_ids, period, units, types
    ):
        """Return the hours from start up to, but not including, end."""
        found = {}
        for statistic_id in statistic_ids:
            rows = [
                {"start": ts, "sum": total}
                for ts, total in sorted(self.rows[statistic_id].items())
                if start.timestamp() <= ts < end.timestamp()
            ]
            if rows:
                found[statistic_id] = rows
        return found

    def add(self, hass, metadata, statistics) -> None:
        """Save statistics, replacing any hour that already exists."""
        for row in statistics:
            self.rows[metadata["statistic_id"]][row["start"].timestamp()] = row["sum"]


def _usage(first: datetime, hours: int) -> list[dict]:
    """Build Genesis usage entries of 1 kWh and 50 cents an hour."""
    return [
        {
            "startDate": (first + timedelta(hours=hour)).isoformat(),
            "kw": 1,
            "costNZD": 0.5,
        }
        for hour in range(hours)
    ]


class OverwriteTests(IsolatedAsyncioTestCase):
    """Verify running totals when recent statistics are overwritten."""

    def setUp(self) -> None:
        """Replace the recorder with an in-memory one."""
        self.recorder = _Recorder()
        for name, replacement in (
            ("get_instance", lambda hass: self.recorder),
            ("statistics_during_period", self.recorder.statistics_during_period),
            ("async_add_external_statistics", self.recorder.add),
        ):
            patcher = patch.object(sensor_module, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.sensor = GenesisEnergyStatisticsSensor.__new__(
            GenesisEnergyStatisticsSensor
        )
        self.sensor.hass = None
        self.sensor._fuel_type = "Electricity"
        self.sensor._utc_tz = timezone.utc
        self.sensor._unit, self.sensor._currency = "kWh", "NZD"
        self.sensor._consumption_statistic_id = CONSUMPTION_ID
        self.sensor._consumption_statistic_name = "Consumption"
        self.sensor._cost_statistic_id = COST_ID
        self.sensor._cost_statistic_name = "Cost"

    def _save(self, first: datetime, hours: int, total: float) -> None:
        """Record hours of 1 kWh that carry on from a total."""
        for hour in range(hours):
            ts = (first + timedelta(hours=hour)).timestamp()
            self.recorder.rows[CONSUMPTION_ID][ts] = total + hour + 1
            self.recorder.rows[COST_ID][ts] = total + (hour + 1) * 0.5

    async def _overwrite(self, first: datetime, hours: int) -> list[float]:
        """Overwrite from a date and return every consumption total in order."""
        await self.sensor.async_process_statistics_data(
            _usage(first, hours), force_overwrite=True, start_date=first.date()
        )
        return [total for _, total in sorted(self.recorder.rows[CONSUMPTION_ID].items())]

    async def test_total_carries_on_across_a_gap(self) -> None:
        """Continue from the last recorded total however old it is."""
        self._save(datetime(2026, 7, 1, tzinfo=timezone.utc), 24, total=100)

        totals = await self._overwrite(datetime(2026, 7, 20, tzinfo=timezone.utc), 48)

        self.assertEqual(totals, [float(total) for total in range(101, 173)])
        costs = [cost for _, cost in sorted(self.recorder.rows[COST_ID].items())]
        self.assertEqual(costs[23:25], [112.0, 112.5])

    async def test_total_carries_on_from_the_previous_day(self) -> None:
        """Keep using the day before the window when it is recorded."""
        self._save(datetime(2026, 7, 19, tzinfo=timezone.utc), 24, total=100)

        totals = await self._overwrite(datetime(2026, 7, 20, tzinfo=timezone.utc), 24)

        self.assertEqual(totals, [float(total) for total in range(101, 149)])

    async def test_statistics_inside_the_window_are_not_the_starting_point(
        self,
    ) -> None:
        """Ignore hours that are about to be overwritten."""
        self._save(datetime(2026, 7, 1, tzinfo=timezone.utc), 24, total=100)
        self._save(datetime(2026, 7, 20, tzinfo=timezone.utc), 24, total=0)

        totals = await self._overwrite(datetime(2026, 7, 20, tzinfo=timezone.utc), 24)

        self.assertEqual(totals, [float(total) for total in range(101, 149)])

    async def test_first_import_starts_from_zero(self) -> None:
        """Start a new total when nothing has been recorded."""
        totals = await self._overwrite(datetime(2026, 7, 20, tzinfo=timezone.utc), 3)

        self.assertEqual(totals, [1.0, 2.0, 3.0])


class BackfillFuelTypeTests(IsolatedAsyncioTestCase):
    """Verify which fuels a backfill fetches."""

    async def _backfill(self, fuel_type: str) -> list[str]:
        """Run a one-chunk backfill and return the fuels that were imported."""
        sensors = [
            SimpleNamespace(
                _fuel_type=fuel, async_process_statistics_data=AsyncMock()
            )
            for fuel in ("Electricity", "Gas")
        ]
        usage = {"usage": _usage(datetime(2026, 7, 20, tzinfo=timezone.utc), 1)}
        coordinator = SimpleNamespace(
            hass=None,
            statistics_sensors=sensors,
            api=SimpleNamespace(
                get_energy_data_for_period=AsyncMock(return_value=usage),
                get_gas_data_for_period=AsyncMock(return_value=usage),
            ),
        )
        with patch.object(coordinator_module.asyncio, "sleep", AsyncMock()):
            await GenesisEnergyDataUpdateCoordinator.async_backfill_statistics_data(
                coordinator, 3, fuel_type, force_overwrite=True
            )
        return [
            sensor._fuel_type
            for sensor in sensors
            if sensor.async_process_statistics_data.await_count
        ]

    async def test_each_fuel_type(self) -> None:
        """Fetch one fuel when asked for one, and two for both."""
        for fuel_type, expected in (
            ("electricity", ["Electricity"]),
            ("gas", ["Gas"]),
            ("both", ["Electricity", "Gas"]),
        ):
            with self.subTest(fuel_type=fuel_type):
                self.assertEqual(await self._backfill(fuel_type), expected)
