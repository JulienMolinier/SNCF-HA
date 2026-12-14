"""Tests for the API client against a mocked HTTP layer."""

from __future__ import annotations

import base64
from typing import Any

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.sncf_ha.api import (
    SncfApiClient,
    SncfApiError,
    SncfAuthError,
    SncfConnectionError,
    SncfRateLimitError,
    SncfStationError,
)
from custom_components.sncf_ha.parser import parse_datetime

BASE = "https://api.sncf.com/v1/coverage/sncf"
ORIGIN = "stop_area:SNC:FR::LMU:6af3bc70-1111:"
DEST = "stop_area:SNC:FR::LMU:0c2f6a52-2222:"
FROM = parse_datetime("20261027T074500")


def _point(identifier: str) -> dict[str, Any]:
    return {"id": identifier, "embedded_type": "stop_point", "stop_point": {"id": identifier}}


def _journey(number: str, dep: str, *, base_dep: str | None = None, links=()) -> dict[str, Any]:
    return {
        "status": "",
        "sections": [
            {
                "type": "public_transport",
                "from": _point("stop_point:A"),
                "to": _point("stop_point:B"),
                "departure_date_time": dep,
                "arrival_date_time": dep,
                "base_departure_date_time": base_dep or dep,
                "base_arrival_date_time": base_dep or dep,
                "display_informations": {
                    "headsign": number,
                    "direction": "Nice",
                    "commercial_mode": "Train",
                    "links": [{"type": "disruption", "id": i} for i in links],
                },
            }
        ],
    }


def _client(hass: HomeAssistant, key: str = "secret") -> SncfApiClient:
    return SncfApiClient(async_get_clientsession(hass), key)


async def test_get_trains_merges_realtime_and_base_schedule(hass, aioclient_mock) -> None:
    realtime = {"journeys": [_journey("2", "20261027T081000", base_dep="20261027T080000")]}
    scheduled = {
        "journeys": [
            _journey("1", "20261027T075300", links=("d1",)),
            _journey("2", "20261027T080000"),
        ],
        "disruptions": [
            {
                "id": "d1",
                "status": "active",
                "severity": {"effect": "NO_SERVICE"},
                "messages": [{"text": "Train supprimé"}],
            }
        ],
    }
    aioclient_mock.get(f"{BASE}/journeys?data_freshness=realtime", json=realtime)
    aioclient_mock.get(f"{BASE}/journeys?data_freshness=base_schedule", json=scheduled)

    trains = await _client(hass).async_get_trains(ORIGIN, DEST, 5, search_from=FROM)

    assert [(t.number, t.status.value, t.delay_minutes) for t in trains] == [
        ("1", "cancelled", 0),
        ("2", "delayed", 10),
    ]
    assert len(aioclient_mock.mock_calls) == 2
    for _method, url, _data, headers in aioclient_mock.mock_calls:
        assert url.query["from"] == ORIGIN
        assert url.query["to"] == DEST
        assert url.query["datetime"] == "20261027T074500"
        assert url.query["max_nb_transfers"] == "0"
        assert headers["Authorization"] == "Basic " + base64.b64encode(b"secret:").decode()


async def test_search_stations_uses_pt_objects(hass, aioclient_mock) -> None:
    aioclient_mock.get(
        f"{BASE}/pt_objects",
        json={
            "pt_objects": [
                {"id": ORIGIN, "name": "Antibes (Antibes)", "embedded_type": "stop_area"},
                {"id": "line:1", "name": "Ligne 1", "embedded_type": "line"},
            ]
        },
    )
    stations = await _client(hass).async_search_stations("Antibes")
    assert [(s.id, s.name) for s in stations] == [(ORIGIN, "Antibes (Antibes)")]
    (_method, url, _data, _headers) = aioclient_mock.mock_calls[0]
    assert url.path.endswith("/pt_objects")
    assert url.query["q"] == "Antibes"
    assert url.query["type[]"] == "stop_area"


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, SncfAuthError), (403, SncfAuthError), (429, SncfRateLimitError), (500, SncfApiError)],
)
async def test_http_errors(hass, aioclient_mock, status, error) -> None:
    aioclient_mock.get(f"{BASE}/pt_objects", status=status, json={})
    with pytest.raises(error):
        await _client(hass).async_search_stations("x")


async def test_no_solution_is_an_empty_result(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/journeys", status=404, json={"error": {"id": "no_solution"}})
    assert await _client(hass).async_get_trains(ORIGIN, DEST, 5, search_from=FROM) == []


@pytest.mark.parametrize("error_id", ["unknown_object", "no_origin", "no_destination"])
async def test_unknown_stations_are_a_station_error(hass, aioclient_mock, error_id) -> None:
    # e.g. a route saved before the 24 Nov 2026 change of identifiers
    aioclient_mock.get(f"{BASE}/journeys", status=404, json={"error": {"id": error_id}})
    with pytest.raises(SncfStationError):
        await _client(hass).async_get_trains("stop_area:SNCF:87757674", DEST, 5, search_from=FROM)


async def test_other_404_is_a_generic_error(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/pt_objects", status=404, json={"error": {"id": "whatever"}})
    with pytest.raises(SncfApiError) as err:
        await _client(hass).async_search_stations("x")
    assert not isinstance(err.value, SncfStationError)


async def test_network_error_is_a_connection_error(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/pt_objects", exc=aiohttp.ClientError("boom"))
    with pytest.raises(SncfConnectionError):
        await _client(hass).async_search_stations("x")


async def test_invalid_json_is_an_error(hass, aioclient_mock) -> None:
    aioclient_mock.get(f"{BASE}/pt_objects", text="<html>not json</html>")
    with pytest.raises(SncfApiError):
        await _client(hass).async_search_stations("x")
