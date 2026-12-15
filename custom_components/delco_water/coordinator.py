"""DataUpdateCoordinator for Del-Co Water."""
from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from functools import partial
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    StatisticData,
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import DelCoWaterAPI
from .const import (
    CONSUMPTION_METADATA,
    COST_METADATA,
    DOMAIN,
    FREQUENCY_MONTHLY,
    STATISTIC_CONSUMPTION,
    STATISTIC_COST,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)


def storage_key(entry_id: str) -> str:
    """Return the storage key for a config entry's record of recorded bills."""
    return f"{DOMAIN}.{entry_id}.recorded_bills"


def _parse_bill_date(value: Any) -> date | None:
    """Parse a billing-history date (YYYY-MM-DD, ISO timestamp or MM/DD/YY[YY])."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


class DelCoWaterCoordinator(DataUpdateCoordinator):
    """Del-Co Water data update coordinator."""

    def __init__(
        self, hass: HomeAssistant, api: DelCoWaterAPI, entry: ConfigEntry
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Del-Co Water",
            update_interval=timedelta(hours=24),
        )
        self.api = api
        self._store: Store[dict[str, list[str]]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        self._recorded_bill_ids: set[str] | None = None

    async def _async_update_data(self) -> dict:
        """Fetch data from API and insert statistics."""
        try:
            # Authenticate and fetch data
            await self.hass.async_add_executor_job(self.api.authenticate)
            account_data = await self.hass.async_add_executor_job(self.api.get_account)

            billing_data = await self.hass.async_add_executor_job(
                self.api.get_billing_history
            )
            payment_data = await self.hass.async_add_executor_job(
                self.api.get_payment_history
            )

            # Keep usage API call for sensor display (shows latest month)
            usage_data = await self.hass.async_add_executor_job(
                self.api.get_usage, FREQUENCY_MONTHLY
            )

            # Download and parse only the PDFs of bills not yet in the
            # statistics: usage per billing period is only printed on the bill
            last_time, consumption_sum, cost_sum = await self._get_last_stats()
            skip_bill = await self._async_recorded_bill_filter(last_time)
            new_bills = await self.hass.async_add_executor_job(
                partial(
                    self.api.get_billing_with_usage,
                    billing_data=billing_data,
                    skip_bill=skip_bill,
                )
            )
        except Exception as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err

        # Insert statistics for the Energy Dashboard from the parsed bills
        recorded = self._insert_statistics(
            new_bills, last_time, consumption_sum, cost_sum
        )
        await self._async_mark_recorded(recorded)

        return {
            "account": account_data,
            "usage": usage_data,
            "billing": billing_data,
            "payment": payment_data,
        }

    async def _async_recorded_bill_filter(
        self, last_time: datetime | None
    ) -> Callable[[dict[str, Any]], bool]:
        """Return a filter that is True for bills already in the statistics.

        A bill is issued after its meter read, so one dated on or before the
        last recorded read is already recorded. The latest recorded bill is
        dated after its own read, so its ID is remembered in storage instead.
        """
        if self._recorded_bill_ids is None:
            stored = await self._store.async_load() or {}
            self._recorded_bill_ids = set(stored.get("bill_ids", []))

        if last_time is None:
            # No statistics yet (or they were deleted): import every bill
            return lambda bill: False

        recorded_ids = frozenset(self._recorded_bill_ids)
        last_read_date = dt_util.as_local(last_time).date()

        def skip_bill(bill: dict[str, Any]) -> bool:
            if str(bill.get("billId")) in recorded_ids:
                return True
            bill_date = _parse_bill_date(bill.get("billDate"))
            return bill_date is not None and bill_date <= last_read_date

        return skip_bill

    async def _async_mark_recorded(self, bill_ids: set[str]) -> None:
        """Remember bills whose usage is now in the statistics."""
        assert self._recorded_bill_ids is not None
        if bill_ids <= self._recorded_bill_ids:
            return
        self._recorded_bill_ids |= bill_ids
        await self._store.async_save(
            {"bill_ids": sorted(self._recorded_bill_ids)}
        )

    def _parse_service_date(self, date_str: str) -> datetime:
        """Parse service date to timezone-aware datetime.

        Handles both MM/DD/YY (2-digit year) and MM/DD/YYYY (4-digit year) formats.
        Uses Home Assistant's local timezone to ensure dates appear correctly
        in the Energy Dashboard regardless of UTC offset.

        Args:
            date_str: Date in MM/DD/YY or MM/DD/YYYY format (e.g., "08/29/25" or "03/03/2026")

        Returns:
            Timezone-aware datetime at noon local time (to avoid date shifts)
        """
        # Parse the date, trying 4-digit year first
        dt = None
        for fmt in ("%m/%d/%Y", "%m/%d/%y"):
            try:
                dt = datetime.strptime(date_str, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(f"Cannot parse service date: {date_str}")

        # Get HA's configured timezone
        local_tz = dt_util.get_time_zone(self.hass.config.time_zone)

        # Set to noon local time to avoid any date boundary issues
        # when converting to/from UTC
        dt = dt.replace(hour=12, minute=0, second=0, microsecond=0)

        # Make timezone-aware in local timezone, then convert to UTC
        # (HA statistics are stored in UTC)
        if local_tz:
            dt = dt.replace(tzinfo=local_tz)
            dt = dt.astimezone(timezone.utc)
        else:
            dt = dt.replace(tzinfo=timezone.utc)

        return dt

    async def _get_last_stat(
        self, statistic_id: str
    ) -> tuple[datetime | None, float]:
        """Get the timestamp and cumulative sum of the last inserted statistic."""
        try:
            last_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics,
                self.hass,
                1,
                statistic_id,
                True,
                {"sum"},
            )

            if last_stats and statistic_id in last_stats:
                stats_list = last_stats[statistic_id]
                if stats_list and len(stats_list) > 0:
                    last_stat = stats_list[0]
                    last_time = None
                    if "start" in last_stat:
                        last_time = datetime.fromtimestamp(
                            last_stat["start"], tz=timezone.utc
                        )
                    last_sum = last_stat.get("sum", 0.0) or 0.0
                    return last_time, last_sum
        except Exception as err:
            _LOGGER.warning("Failed to get last statistics for %s: %s", statistic_id, err)

        return None, 0.0

    async def _get_last_stats(self) -> tuple[datetime | None, float, float]:
        """Return the last recorded meter-read time and both cumulative sums."""
        last_consumption_time, consumption_sum = await self._get_last_stat(
            STATISTIC_CONSUMPTION
        )
        last_cost_time, cost_sum = await self._get_last_stat(STATISTIC_COST)

        _LOGGER.debug(
            "Last consumption: time=%s, sum=%s", last_consumption_time, consumption_sum
        )
        _LOGGER.debug("Last cost: time=%s, sum=%s", last_cost_time, cost_sum)

        # Use the earlier of the two last-stat times to determine cutoff
        if last_consumption_time and last_cost_time:
            last_time = min(last_consumption_time, last_cost_time)
        else:
            last_time = last_consumption_time or last_cost_time

        return last_time, consumption_sum, cost_sum

    def _insert_statistics(
        self,
        bills: list[dict[str, Any]],
        last_time: datetime | None,
        consumption_sum: float,
        cost_sum: float,
    ) -> set[str]:
        """Insert long-term statistics for consumption and cost.

        Uses PDF-parsed billing data to insert aligned usage and cost
        statistics. Both are recorded at the service_to (meter read) date
        to ensure proper alignment in the Energy Dashboard.

        Returns:
            IDs of the bills that are now in the statistics (inserted now or
            found already recorded); a bill that failed is left out, so it is
            tried again on the next refresh.
        """
        recorded: set[str] = set()
        if not bills:
            _LOGGER.debug("No new bills to record")
            return recorded

        consumption_statistics = []
        cost_statistics = []

        # Process billing data (already sorted by service_to in API)
        for bill in bills:
            try:
                # Parse service_to date as the statistics timestamp
                # This is when the meter was read
                period_start = self._parse_service_date(bill["service_to"])

                # Skip bills we've already recorded
                if last_time and period_start <= last_time:
                    recorded.add(str(bill["bill_id"]))
                    continue

                # Get values
                gallons = float(bill["usage_gallons"])
                cost = float(bill["charges"])

                # Continue cumulative sums from last known values
                consumption_sum += gallons
                cost_sum += cost

                consumption_statistics.append(
                    StatisticData(
                        start=period_start,
                        state=gallons,  # This period's usage
                        sum=consumption_sum,  # Cumulative total
                    )
                )

                cost_statistics.append(
                    StatisticData(
                        start=period_start,
                        state=cost,  # This period's cost
                        sum=cost_sum,  # Cumulative total
                    )
                )
                recorded.add(str(bill["bill_id"]))

            except (ValueError, TypeError, KeyError) as err:
                _LOGGER.warning("Failed to process billing record %s: %s", bill, err)
                continue

        # Insert consumption statistics
        if consumption_statistics:
            _LOGGER.info(
                "Inserting %d consumption statistics (starting from %s)",
                len(consumption_statistics),
                consumption_statistics[0]["start"],
            )
            async_add_external_statistics(
                self.hass, CONSUMPTION_METADATA, consumption_statistics
            )
        else:
            _LOGGER.debug("No new consumption statistics to insert")

        # Insert cost statistics
        if cost_statistics:
            _LOGGER.info(
                "Inserting %d cost statistics (starting from %s)",
                len(cost_statistics),
                cost_statistics[0]["start"],
            )
            async_add_external_statistics(
                self.hass, COST_METADATA, cost_statistics
            )
        else:
            _LOGGER.debug("No new cost statistics to insert")

        return recorded
