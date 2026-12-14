"""Data update coordinator."""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import SncfApiClient, SncfApiError, SncfAuthError, SncfStationError
from .changes import detect_new_cancellations
from .const import (
    API_TIMEZONE,
    CONF_DESTINATION_ID,
    CONF_ORIGIN_ID,
    CONF_TIME_START,
    CONF_TRAIN_COUNT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIME_START,
    DEFAULT_TRAIN_COUNT,
    DOMAIN,
    IDLE_SCAN_INTERVAL,
)
from .models import Train
from .window import last_departure, plan_search, trim_to_board

_LOGGER = logging.getLogger(__name__)

type SncfConfigEntry = ConfigEntry[SncfCoordinator]

ISSUE_STATIONS_OUTDATED = "stations_outdated"


def issue_id(entry_id: str) -> str:
    """Id of the repair issue raised when the configured stations are unknown."""
    return f"{ISSUE_STATIONS_OUTDATED}_{entry_id}"


class SncfCoordinator(DataUpdateCoordinator[list[Train]]):
    """Fetch the next trains of one route."""

    config_entry: SncfConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SncfConfigEntry, client: SncfApiClient) -> None:
        self._active_interval = timedelta(
            seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=self._active_interval,
        )
        self._client = client
        self._start = time.fromisoformat(entry.options.get(CONF_TIME_START, DEFAULT_TIME_START))
        # End of today's board (scheduled departure of its last train) and whether
        # all its trains have left. In memory only: rebuilt after a restart.
        self._cutoff: datetime | None = None
        self._finished = False
        # Trains newly cancelled by the last successful refresh (empty otherwise).
        self.cancellations: list[Train] = []

    async def _async_update_data(self) -> list[Train]:
        self.cancellations = []
        now = dt_util.now(API_TIMEZONE)
        search = plan_search(now, self._start, self._finished)
        self._schedule_next_interval(now, search.active, search.search_from)
        try:
            trains = await self._client.async_get_trains(
                self.config_entry.data[CONF_ORIGIN_ID],
                self.config_entry.data[CONF_DESTINATION_ID],
                int(self.config_entry.options.get(CONF_TRAIN_COUNT, DEFAULT_TRAIN_COUNT)),
                search_from=search.search_from,
            )
        except SncfAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SncfStationError as err:
            # Typically the station ids saved before the 24 Nov 2026 switch to NeTEx/SIRI data.
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id(self.config_entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_STATIONS_OUTDATED,
                translation_placeholders={"route": self.config_entry.title},
            )
            raise UpdateFailed(str(err)) from err
        except SncfApiError as err:
            raise UpdateFailed(str(err)) from err
        ir.async_delete_issue(self.hass, DOMAIN, issue_id(self.config_entry.entry_id))
        if search.active:
            trains, self._cutoff, self._finished = trim_to_board(trains, self._cutoff, now)
        else:
            self._cutoff = last_departure(trains)
            if search.search_from.date() == now.date():  # before today's start time
                self._finished = False
        # No alerts on the very first refresh (e.g. after a restart).
        if self.data is not None:
            self.cancellations = detect_new_cancellations(self.data, trains)
        return trains

    def _schedule_next_interval(self, now: datetime, active: bool, search_from: datetime) -> None:
        """Poll at the chosen interval while live; hourly otherwise (waking up at the start)."""
        if active:
            self.update_interval = self._active_interval
            return
        self.update_interval = max(
            self._active_interval,
            min(timedelta(seconds=IDLE_SCAN_INTERVAL), search_from - now),
        )
