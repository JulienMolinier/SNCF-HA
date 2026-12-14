"""Tests running the integration inside a real Home Assistant instance."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sncf_ha.api import SncfAuthError, SncfStationError
from custom_components.sncf_ha.const import (
    CONF_DESTINATION_ID,
    CONF_DESTINATION_NAME,
    CONF_DESTINATION_QUERY,
    CONF_ORIGIN_ID,
    CONF_ORIGIN_NAME,
    CONF_ORIGIN_QUERY,
    CONF_TIME_START,
    CONF_TRAIN_COUNT,
    DOMAIN,
)
from custom_components.sncf_ha.coordinator import issue_id
from custom_components.sncf_ha.models import Station, Train, TrainStatus
from custom_components.sncf_ha.parser import parse_datetime

GET_TRAINS = "custom_components.sncf_ha.api.SncfApiClient.async_get_trains"
SEARCH = "custom_components.sncf_ha.api.SncfApiClient.async_search_stations"
CHECK_AUTH = "custom_components.sncf_ha.api.SncfApiClient.async_check_auth"

OLD_ORIGIN = "stop_area:SNCF:87757674"  # id format used before 24 Nov 2026
NEW_ORIGIN = "stop_area:SNC:FR::LMU:6af3bc70-1111:"
NEW_DEST = "stop_area:SNC:FR::LMU:0c2f6a52-2222:"


def train(number: str, hhmm: str, *, delay: int = 0, cancelled: bool = False) -> Train:
    dep = parse_datetime(f"20261027T{hhmm}00")
    if cancelled:
        status = TrainStatus.CANCELLED
    elif delay:
        status = TrainStatus.DELAYED
    else:
        status = TrainStatus.ON_TIME
    return Train(
        id=f"{number}@{dep.isoformat()}",
        number=number,
        direction="Nice",
        mode="TER",
        scheduled_departure=dep,
        scheduled_arrival=dep + timedelta(minutes=20),
        departure=dep + timedelta(minutes=delay),
        arrival=dep + timedelta(minutes=20 + delay),
        status=status,
        message="Défaillance de matériel" if cancelled else None,
    )


def make_entry(origin: str = NEW_ORIGIN, **options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Antibes → Nice",
        unique_id=f"{origin}>{NEW_DEST}",
        data={
            CONF_API_KEY: "key",
            CONF_ORIGIN_ID: origin,
            CONF_ORIGIN_NAME: "Antibes",
            CONF_DESTINATION_ID: NEW_DEST,
            CONF_DESTINATION_NAME: "Nice Saint-Augustin",
        },
        options=options,
    )


async def test_setup_exposes_the_trains(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    trains = [train("1", "0753"), train("2", "0759", delay=10), train("3", "0803", cancelled=True)]
    with patch(GET_TRAINS, AsyncMock(return_value=trains)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    (state,) = hass.states.async_all("sensor")
    assert state.state == "3"
    assert state.attributes["cancelled_count"] == 1
    assert state.attributes["delayed_count"] == 1
    assert [t["status"] for t in state.attributes["trains"]] == ["on_time", "delayed", "cancelled"]
    assert state.attributes["trains"][1]["delay_minutes"] == 10
    assert state.attributes["trains"][1]["departure"].startswith("2026-10-27T08:09")
    assert state.attributes["trains"][2]["message"] == "Défaillance de matériel"
    assert len(hass.states.async_all("event")) == 1


async def test_cancellation_event_fires_once(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    mock = AsyncMock(return_value=[train("1", "0753"), train("2", "0803")])
    with patch(GET_TRAINS, mock):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        (event_state,) = hass.states.async_all("event")
        assert event_state.attributes.get("event_type") is None

        mock.return_value = [train("1", "0753"), train("2", "0803", cancelled=True)]
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        (event_state,) = hass.states.async_all("event")
        assert event_state.attributes["event_type"] == "cancelled"
        assert event_state.attributes["number"] == "2"
        first_state = event_state.state

        await entry.runtime_data.async_refresh()  # same cancelled train: no new event
        await hass.async_block_till_done()
        (event_state,) = hass.states.async_all("event")
        assert event_state.state == first_state


async def test_delay_changes_do_not_fire_events(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    mock = AsyncMock(return_value=[train("1", "0753")])
    with patch(GET_TRAINS, mock):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        (before,) = hass.states.async_all("event")
        mock.return_value = [train("1", "0753", delay=12)]
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        (after,) = hass.states.async_all("event")
    assert after.state == before.state
    (sensor,) = hass.states.async_all("sensor")
    assert sensor.attributes["delayed_count"] == 1


async def test_auth_error_triggers_reauth(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    with patch(GET_TRAINS, AsyncMock(side_effect=SncfAuthError("nope"))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"]["source"] == "reauth" for flow in flows)


async def test_old_station_ids_raise_a_repair_issue(hass: HomeAssistant) -> None:
    entry = make_entry(origin=OLD_ORIGIN)
    entry.add_to_hass(hass)
    with patch(GET_TRAINS, AsyncMock(side_effect=SncfStationError("unknown"))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry.entry_id))
    assert issue is not None
    assert issue.translation_placeholders == {"route": "Antibes → Nice"}


async def test_repair_issue_disappears_once_the_route_works(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    mock = AsyncMock(side_effect=SncfStationError("unknown"))
    with patch(GET_TRAINS, mock):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry.entry_id))
        mock.side_effect = None
        mock.return_value = []
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry.entry_id)) is None


async def test_removing_the_entry_removes_the_issue(hass: HomeAssistant) -> None:
    entry = make_entry(origin=OLD_ORIGIN)
    entry.add_to_hass(hass)
    with patch(GET_TRAINS, AsyncMock(side_effect=SncfStationError("unknown"))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry.entry_id)) is None


async def test_reconfigure_selects_new_stations(hass: HomeAssistant) -> None:
    entry = make_entry(origin=OLD_ORIGIN)
    entry.add_to_hass(hass)
    origins = [Station(NEW_ORIGIN, "Antibes (Antibes)")]
    dests = [Station(NEW_DEST, "Nice Saint-Augustin (Nice)")]
    with (
        patch(GET_TRAINS, AsyncMock(return_value=[])),
        patch(SEARCH, AsyncMock(side_effect=[origins, dests])),
    ):
        result = await entry.start_reconfigure_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reconfigure"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ORIGIN_QUERY: "Antibes", CONF_DESTINATION_QUERY: "Nice"}
        )
        assert result["step_id"] == "reconfigure_stations"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ORIGIN_ID: NEW_ORIGIN, CONF_DESTINATION_ID: NEW_DEST}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ORIGIN_ID] == NEW_ORIGIN
    assert entry.data[CONF_API_KEY] == "key"  # the key is kept
    assert entry.title == "Antibes (Antibes) → Nice Saint-Augustin (Nice)"
    assert entry.unique_id == f"{NEW_ORIGIN}>{NEW_DEST}"


async def test_config_flow_creates_an_entry(hass: HomeAssistant) -> None:
    origins = [Station(NEW_ORIGIN, "Antibes"), Station("stop_area:SNC:FR::LMU:x:", "Autre")]
    dests = [Station(NEW_DEST, "Nice Saint-Augustin")]
    with patch(SEARCH, AsyncMock(side_effect=[origins, dests])):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert result["type"] is FlowResultType.FORM
        assert result["description_placeholders"]["api_url"].startswith("https://")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_API_KEY: "key", CONF_ORIGIN_QUERY: "Antibes", CONF_DESTINATION_QUERY: "Nice"},
        )
    assert result["step_id"] == "stations"
    with patch(GET_TRAINS, AsyncMock(return_value=[])):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_ORIGIN_ID: NEW_ORIGIN,
                CONF_DESTINATION_ID: NEW_DEST,
                CONF_TIME_START: "07:45:00",
                CONF_TRAIN_COUNT: 6,
            },
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Antibes → Nice Saint-Augustin"
    assert result["data"][CONF_ORIGIN_ID] == NEW_ORIGIN
    assert result["options"] == {CONF_TIME_START: "07:45:00", CONF_TRAIN_COUNT: 6}


async def test_config_flow_rejects_a_bad_key(hass: HomeAssistant) -> None:
    with patch(SEARCH, AsyncMock(side_effect=SncfAuthError("bad"))):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_API_KEY: "bad", CONF_ORIGIN_QUERY: "A", CONF_DESTINATION_QUERY: "B"},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_options_flow_updates_the_options(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    with patch(GET_TRAINS, AsyncMock(return_value=[])):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_SCAN_INTERVAL: 600, CONF_TIME_START: "06:30:00", CONF_TRAIN_COUNT: 8},
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_SCAN_INTERVAL: 600,
        CONF_TIME_START: "06:30:00",
        CONF_TRAIN_COUNT: 8,
    }


async def test_reauth_updates_the_key(hass: HomeAssistant) -> None:
    entry = make_entry()
    entry.add_to_hass(hass)
    with patch(GET_TRAINS, AsyncMock(side_effect=SncfAuthError("nope"))):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    (flow,) = [f for f in flows if f["context"]["source"] == "reauth"]
    with patch(CHECK_AUTH, AsyncMock()), patch(GET_TRAINS, AsyncMock(return_value=[])):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_API_KEY: "new"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "new"
