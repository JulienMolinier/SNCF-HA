"""Async client for the SNCF (Navitia) API."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import aiohttp

from .const import (
    API_BASE_URL,
    API_COVERAGE,
    API_DATETIME_FORMAT,
    API_TIMEZONE,
    REQUEST_TIMEOUT,
)
from .models import Station, Train
from .parser import merge_trains, parse_journeys

# Navitia answers 404 when it finds nothing: for these ids that is an empty result.
_NO_RESULT_ERRORS = frozenset({"no_solution", "date_out_of_bounds"})
# ...and for these the stations themselves are unknown (e.g. ids from before the
# 24 Nov 2026 switch to NeTEx/SIRI data): the route must be configured again.
_STATION_ERRORS = frozenset(
    {"unknown_object", "no_origin", "no_destination", "no_origin_nor_destination"}
)


class SncfApiError(Exception):
    """Generic API error."""


class SncfAuthError(SncfApiError):
    """Invalid or unauthorised API key."""


class SncfRateLimitError(SncfApiError):
    """Daily/minute quota exceeded."""


class SncfConnectionError(SncfApiError):
    """Network error or timeout."""


class SncfStationError(SncfApiError):
    """The configured origin or destination is not known by the API."""


class SncfApiClient:
    """Thin wrapper around the SNCF API."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str) -> None:
        self._session = session
        # HTTP Basic: the API key is the user name, the password is empty.
        token = base64.b64encode(f"{api_key}:".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}

    async def async_check_auth(self) -> None:
        """Raise SncfAuthError if the key is rejected."""
        await self._get("")

    async def async_search_stations(self, query: str) -> list[Station]:
        """Search stations by name.

        Uses /pt_objects: since the 24 Nov 2026 switch to NeTEx/SIRI data, /places
        answers 401.
        """
        payload = await self._get("pt_objects", {"q": query, "type[]": "stop_area", "count": 10})
        return [
            Station(id=obj["id"], name=obj["name"])
            for obj in payload.get("pt_objects") or []
            if obj.get("embedded_type") == "stop_area" and "id" in obj and "name" in obj
        ]

    async def async_get_trains(
        self,
        origin_id: str,
        destination_id: str,
        count: int,
        *,
        search_from: datetime,
    ) -> list[Train]:
        """Return upcoming direct trains, cancelled ones included.

        Two requests are needed: the realtime view has the accurate times but
        drops cancelled trains, the base-schedule view still lists them with
        their disruption.
        """
        base_params = {
            "from": origin_id,
            "to": destination_id,
            "datetime": search_from.astimezone(API_TIMEZONE).strftime(API_DATETIME_FORMAT),
            "datetime_represents": "departure",
            "count": count,
            "max_nb_transfers": 0,
        }
        realtime, scheduled = await asyncio.gather(
            self._get("journeys", {**base_params, "data_freshness": "realtime"}),
            self._get("journeys", {**base_params, "data_freshness": "base_schedule"}),
        )
        return merge_trains(parse_journeys(realtime), parse_journeys(scheduled), count)

    async def _get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        url = f"{API_BASE_URL}/coverage/{API_COVERAGE}/{path}".rstrip("/")
        try:
            async with (
                asyncio.timeout(REQUEST_TIMEOUT),
                self._session.get(url, params=params, headers=self._headers) as response,
            ):
                if response.status in (401, 403):
                    raise SncfAuthError("API key rejected")
                if response.status == 429:
                    raise SncfRateLimitError("API quota exceeded")
                payload = await response.json(content_type=None)
                if response.status == 404:
                    error_id = _error_id(payload)
                    if error_id in _NO_RESULT_ERRORS:
                        return {}
                    if error_id in _STATION_ERRORS:
                        raise SncfStationError(f"Unknown station ({error_id})")
                if response.status >= 400:
                    raise SncfApiError(f"Unexpected HTTP status {response.status}")
        except TimeoutError as err:
            raise SncfConnectionError("Timeout while contacting the SNCF API") from err
        except aiohttp.ClientError as err:
            raise SncfConnectionError(f"Error contacting the SNCF API: {err}") from err
        except ValueError as err:
            raise SncfApiError("Invalid JSON received from the SNCF API") from err
        if not isinstance(payload, dict):
            raise SncfApiError("Unexpected payload from the SNCF API")
        return payload


def _error_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    return error.get("id") if isinstance(error, dict) else None
