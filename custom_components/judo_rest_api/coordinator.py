"""The Update Coordinator for the RestItems."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.components.sensor import SensorStateClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .configentry import MyConfigEntry
from .const import CONF, CONST, TYPES
from .items import RestItem
from .restobject import RestAPI, RestObject

logging.basicConfig()
log = logging.getLogger(__name__)

# A lower reading of a total_increasing counter is accepted as a genuine
# counter reset only after it has been reported this many times in a row.
COUNTER_ROLLBACK_ACCEPT_AFTER = 3


class MyCoordinator(DataUpdateCoordinator):
    """My custom coordinator."""

    def __init__(
        self,
        hass: HomeAssistant,
        my_api: RestAPI,
        api_items: RestItem,
        p_config_entry: MyConfigEntry,
    ) -> None:
        """Initialize my coordinator."""
        super().__init__(
            hass,
            log,
            name="judo_rest_api-coordinator",
            update_interval=timedelta(
                seconds=int(p_config_entry.data[CONF.SCAN_INTERVAL])
            ),
            # Set always_update to `False` if the data returned from the
            # api can be compared via `__eq__` to avoid duplicate updates
            # being dispatched to listeners
            always_update=True,
        )
        self._rest_api = my_api
        self._device = None
        self._restitems = api_items
        self._number_of_items = len(api_items)
        self._config_entry = p_config_entry
        self._cached_device_info = {}
        self._rollback_counts: dict[str, int] = {}

    async def get_value(self, rest_item: RestItem):
        """Read a value from the rest API"""

        if rest_item.type in (TYPES.SELECT_NOIF, TYPES.BUTTON):
            return None
        ro = RestObject(self._rest_api, rest_item)
        if ro is None:
            log.warning("RestObject is None for Item %s", rest_item.translation_key)
            # rest_item.state = None
        else:
            val = await ro.value
            if val is not None:
                val = self._filter_counter_rollback(rest_item, val)
                log.debug(
                    "Set Value %s for Item %s", str(val), rest_item.translation_key
                )
                rest_item.state = val
            else:
                log.warning("None value for Item %s ignored", rest_item.translation_key)
        return rest_item.state

    def _filter_counter_rollback(self, rest_item: RestItem, val):
        """Suppress transient rollbacks of total_increasing counters.

        After a reconnect the device sometimes reports stale or zeroed
        counter values (e.g. total water 31623 l -> 0 l) for a short
        time. Passing them through makes the recorder book a huge
        negative consumption in the long-term statistics. Keep the last
        known value instead, and accept a lower reading only once it has
        been reported COUNTER_ROLLBACK_ACCEPT_AFTER times in a row,
        which indicates a genuine counter reset.
        """
        params = rest_item.params or {}
        if params.get("stateclass") is not SensorStateClass.TOTAL_INCREASING:
            return val
        old = rest_item.state
        if not isinstance(val, (int, float)) or not isinstance(old, (int, float)):
            return val
        key = rest_item.translation_key
        if val >= old:
            self._rollback_counts.pop(key, None)
            return val
        count = self._rollback_counts.get(key, 0) + 1
        if count >= COUNTER_ROLLBACK_ACCEPT_AFTER:
            self._rollback_counts.pop(key, None)
            log.warning(
                "Accepting lower value %s for counter %s after %s consecutive readings (genuine counter reset)",
                val,
                key,
                count,
            )
            return val
        self._rollback_counts[key] = count
        log.warning(
            "Ignoring transient counter rollback for %s: got %s, keeping %s (%s/%s)",
            key,
            val,
            old,
            count,
            COUNTER_ROLLBACK_ACCEPT_AFTER,
        )
        return old

    def get_value_from_item(self, translation_key: str):
        """Read a value from another rest item"""
        for item in self._restitems:
            if item.translation_key == translation_key:
                return item.state
        return None

    async def _cache_device_info(self):
        """Cache device info with translations."""
        model = None
        for item in self._restitems:
            if item.translation_key == "device_type" and item.state:
                translations = await async_get_translations(
                    self.hass, self.hass.config.language, "entity", {CONST.DOMAIN}
                )
                translation_key = f"component.{CONST.DOMAIN}.entity.sensor.device_type.state.{item.state}"
                model = translations.get(translation_key, item.state)
                break

        self._cached_device_info = {
            "sw_version": self.get_value_from_item("software_version"),
            "model": model,
            "serial_number": self.get_value_from_item("device_number"),
        }

    def get_device_info_values(self) -> dict:
        """Get cached device info values."""
        return self._cached_device_info

    async def _async_setup(self):
        """Set up the coordinator.

        This is the place to set up your coordinator,
        or to load data, that only needs to be loaded once.

        This method will be called automatically during
        coordinator.async_config_entry_first_refresh.
        """
        # await self._rest_api.login()
        await self._rest_api.connect()
        await self._cache_device_info()

    async def fetch_data(self, idx=None):
        """Fetch all values from the REST."""
        # if idx is not None:
        if idx is None:
            # first run: Update all entitiies
            to_update = tuple(range(len(self._restitems)))
        elif len(idx) == 0:
            # idx exists but is not yet filled up: Update all entitiys.
            to_update = tuple(range(len(self._restitems)))
        else:
            # idx exists and is filled up: Update only entitys requested by the coordinator.
            to_update = idx

        # log.info("Start Scan")
        for index in to_update:
            item = self._restitems[index]
            try:
                await self.get_value(item)
            except Exception:
                log.warning(
                    "connection to Judo Water treatment failed for %s",
                    item.translation_key,
                )

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """
        try:
            # Note: asyncio.TimeoutError and aiohttp.ClientError are already
            # handled by the data update coordinator.
            async with asyncio.timeout(60):
                # Grab active context variables to limit data required to be fetched from API
                # Note: using context is not required if there is no need or ability to limit
                # data retrieved from API.
                # listening_idx = set(self.async_contexts())
                await self.fetch_data()  # !!!!!using listening_idx will result in some entities nevwer updated !!!!!
                await self._cache_device_info()
        except Exception:
            log.warning("Error fetching Judo Water treatment data")

    @property
    def rest_api(self):
        """Return rest_api."""
        return self._rest_api