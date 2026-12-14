"""Tests for the journey parser and cancellation detection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from custom_components.sncf_ha.models import TrainStatus
from custom_components.sncf_ha.parser import merge_trains, parse_journeys

ORIGIN_SP = "stop_point:TEST:origin"
DEST_SP = "stop_point:TEST:dest"
OTHER_SP = "stop_point:TEST:other"


def _point(stop_point_id: str) -> dict[str, Any]:
    return {
        "id": stop_point_id,
        "embedded_type": "stop_point",
        "stop_point": {"id": stop_point_id},
    }


def journey(
    number: str,
    dep: str,
    arr: str,
    *,
    base_dep: str | None = None,
    base_arr: str | None = None,
    links: tuple[str, ...] = (),
    status: str = "",
    origin: str = ORIGIN_SP,
    dest: str = DEST_SP,
    info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "sections": [
            {"type": "waiting"},
            {
                "type": "public_transport",
                "from": _point(origin),
                "to": _point(dest),
                "departure_date_time": dep,
                "arrival_date_time": arr,
                "base_departure_date_time": base_dep or dep,
                "base_arrival_date_time": base_arr or arr,
                "display_informations": {
                    "headsign": number,
                    "direction": "Lyon",
                    "commercial_mode": "TER",
                    "links": [{"type": "disruption", "id": i} for i in links],
                    **(info or {}),
                },
            },
        ],
    }


def disruption(
    id_: str,
    effect: str,
    *,
    status: str = "active",
    stops: tuple[tuple[str, str], ...] = (),
    begin: str = "20261016T000000",
    end: str = "20261016T235959",
) -> dict[str, Any]:
    return {
        "id": id_,
        "status": status,
        "severity": {"effect": effect},
        "messages": [{"text": "Train supprimé"}],
        "application_periods": [{"begin": begin, "end": end}],
        "impacted_objects": [
            {
                "impacted_stops": [
                    {
                        "stop_point": {"id": sp},
                        "departure_status": eff,
                        "arrival_status": eff,
                        "stop_time_effect": eff,
                    }
                    for sp, eff in stops
                ]
            }
        ],
    }


def parse(payload: dict[str, Any]):
    return parse_journeys(payload)


def test_on_time() -> None:
    (train,) = parse({"journeys": [journey("8501", "20261016T080000", "20261016T093000")]})
    assert train.status is TrainStatus.ON_TIME
    assert train.delay_minutes == 0
    assert train.number == "8501"


def test_delayed() -> None:
    (train,) = parse(
        {
            "journeys": [
                journey(
                    "8501",
                    "20261016T080700",
                    "20261016T094000",
                    base_dep="20261016T080000",
                    base_arr="20261016T093000",
                )
            ]
        }
    )
    assert train.status is TrainStatus.DELAYED
    assert train.delay_minutes == 7
    assert train.arrival_delay_minutes == 10


def test_cancelled_by_no_service_disruption() -> None:
    payload = {
        "journeys": [journey("8501", "20261016T080000", "20261016T093000", links=("d1",))],
        "disruptions": [disruption("d1", "NO_SERVICE")],
    }
    (train,) = parse(payload)
    assert train.status is TrainStatus.CANCELLED
    assert train.message == "Train supprimé"
    assert train.delay_minutes == 0


def test_cancelled_by_journey_status() -> None:
    payload = {
        "journeys": [
            journey(
                "8501", "20261016T080000", "20261016T093000", links=("d1",), status="NO_SERVICE"
            )
        ],
        "disruptions": [disruption("d1", "SIGNIFICANT_DELAYS", status="past")],
    }
    (train,) = parse(payload)
    assert train.is_cancelled


def test_cancelled_when_destination_stop_deleted() -> None:
    payload = {
        "journeys": [journey("8501", "20261016T080000", "20261016T093000", links=("d1",))],
        "disruptions": [disruption("d1", "REDUCED_SERVICE", stops=((DEST_SP, "deleted"),))],
    }
    (train,) = parse(payload)
    assert train.is_cancelled


def test_deleted_intermediate_stop_is_not_a_cancellation() -> None:
    payload = {
        "journeys": [journey("8501", "20261016T080000", "20261016T093000", links=("d1",))],
        "disruptions": [disruption("d1", "REDUCED_SERVICE", stops=((OTHER_SP, "deleted"),))],
    }
    (train,) = parse(payload)
    assert train.status is TrainStatus.ON_TIME


def test_past_disruption_ignored() -> None:
    payload = {
        "journeys": [journey("8501", "20261016T080000", "20261016T093000", links=("d1",))],
        "disruptions": [disruption("d1", "NO_SERVICE", status="past")],
    }
    (train,) = parse(payload)
    assert not train.is_cancelled


def test_disruption_outside_period_ignored() -> None:
    payload = {
        "journeys": [journey("8501", "20261016T080000", "20261016T093000", links=("d1",))],
        "disruptions": [
            disruption("d1", "NO_SERVICE", begin="20261017T000000", end="20261017T235959")
        ],
    }
    (train,) = parse(payload)
    assert not train.is_cancelled


def test_malformed_journey_is_skipped() -> None:
    bad = journey("8501", "garbage", "20261016T093000")
    good = journey("8502", "20261016T090000", "20261016T103000")
    trains = parse({"journeys": [bad, good]})
    assert [t.number for t in trains] == ["8502"]


def test_empty_payload() -> None:
    assert parse({}) == []


def test_merge_adds_cancelled_train_missing_from_realtime() -> None:
    realtime = parse({"journeys": [journey("8502", "20261016T090000", "20261016T103000")]})
    scheduled = parse(
        {
            "journeys": [
                journey("8501", "20261016T080000", "20261016T093000", links=("d1",)),
                journey("8502", "20261016T090000", "20261016T103000"),
            ],
            "disruptions": [disruption("d1", "NO_SERVICE")],
        }
    )
    merged = merge_trains(realtime, scheduled, limit=5)
    assert [(t.number, t.status) for t in merged] == [
        ("8501", TrainStatus.CANCELLED),
        ("8502", TrainStatus.ON_TIME),
    ]
    assert sum(t.is_cancelled for t in merged) == 1


def test_merge_keeps_realtime_times_for_running_trains() -> None:
    realtime = parse(
        {
            "journeys": [
                journey(
                    "8502",
                    "20261016T090500",
                    "20261016T103000",
                    base_dep="20261016T090000",
                )
            ]
        }
    )
    scheduled = parse({"journeys": [journey("8502", "20261016T090000", "20261016T103000")]})
    (train,) = merge_trains(realtime, scheduled, limit=5)
    assert train.delay_minutes == 5


def test_merge_respects_limit() -> None:
    scheduled = parse(
        {
            "journeys": [
                journey(str(n), f"20261016T0{n}0000", f"20261016T0{n}3000") for n in range(1, 5)
            ]
        }
    )
    assert len(merge_trains([], scheduled, limit=2)) == 0  # only cancelled ones are added
    assert len(merge_trains(scheduled, [], limit=2)) == 2


# --- Real data -------------------------------------------------------------
# tests/fixtures/disruption_reduced_service.json is a real disruption captured on
# 2026-10-27 (train 881203, Menton direction, 08:03 from Antibes): effect
# REDUCED_SERVICE, deleted stops listed as stop_point ids (no stop_area), and the
# train ends its trip at Cannes. Its status was "active" while it ran.

ANTIBES = "stop_point:SNCF:87757674:Train"
NICE_ST_AUGUSTIN = "stop_point:SNCF:87756254:Train"


def _real_disruption() -> dict[str, Any]:
    path = Path(__file__).parent / "fixtures" / "disruption_reduced_service.json"
    return json.loads(path.read_text())


def _stop_point(name: str) -> str:
    for stop in _real_disruption()["impacted_objects"][0]["impacted_stops"]:
        if stop["stop_point"]["name"] == name:
            return stop["stop_point"]["id"]
    raise AssertionError(name)


def _parse_real(origin: str, destination: str, disruption: dict[str, Any] | None = None):
    disruption = disruption or _real_disruption()
    trip = journey(
        "881203",
        "20261027T080300",
        "20261027T082300",
        links=(disruption["id"],),
        origin=origin,
        dest=destination,
    )
    return parse({"journeys": [trip], "disruptions": [disruption]})


def test_real_partial_cancellation_antibes_to_nice() -> None:
    (train,) = _parse_real(ANTIBES, NICE_ST_AUGUSTIN)
    assert train.status is TrainStatus.CANCELLED
    assert train.message == "Défaillance de matériel"


def test_real_train_ending_at_cannes_is_fine_for_a_trip_ending_at_cannes() -> None:
    # Cannes La Bocca -> Cannes: the train still runs there (its departure from
    # Cannes is deleted, but nobody boards there).
    (train,) = _parse_real(_stop_point("Cannes La Bocca"), _stop_point("Cannes"))
    assert not train.is_cancelled


def test_real_train_cannot_be_boarded_at_cannes() -> None:
    (train,) = _parse_real(_stop_point("Cannes"), NICE_ST_AUGUSTIN)
    assert train.is_cancelled


def test_real_disruption_once_past_is_ignored() -> None:
    (train,) = _parse_real(ANTIBES, NICE_ST_AUGUSTIN, {**_real_disruption(), "status": "past"})
    assert not train.is_cancelled


def test_identifiers_of_any_format_work() -> None:
    # After 24 Nov 2026 the ids no longer contain a UIC code: matching must not rely on it.
    origin = "stop_point:SNC:VSP:FR::LMU:6af3bc70-1111-4c1d-9d3c-000000000001:"
    dest = "stop_point:SNC:VSP:FR::LMU:0c2f6a52-2222-4b7e-8a1f-000000000002:"
    cancelled_at_origin = disruption("d1", "REDUCED_SERVICE", stops=((origin, "deleted"),))
    trip = journey(
        "8501", "20261016T080000", "20261016T093000", links=("d1",), origin=origin, dest=dest
    )
    (train,) = parse({"journeys": [trip], "disruptions": [cancelled_at_origin]})
    assert train.is_cancelled
    elsewhere = disruption("d1", "REDUCED_SERVICE", stops=((OTHER_SP, "deleted"),))
    (train,) = parse({"journeys": [trip], "disruptions": [elsewhere]})
    assert not train.is_cancelled


# --- Train number -----------------------------------------------------------
# Since the 24 Nov 2026 switch to NeTEx/SIRI, `headsign` is the destination.


def test_number_comes_from_trip_short_name_when_headsign_is_a_destination() -> None:
    trip = journey(
        "Menton",
        "20261215T055100",
        "20261215T062000",
        info={"headsign": "Menton", "trip_short_name": "881203"},
    )
    (train,) = parse({"journeys": [trip]})
    assert train.number == "881203"


def test_destination_is_never_used_as_a_number() -> None:
    trip = journey("VENTIMIGLIA", "20261215T062500", "20261215T070000")
    (train,) = parse({"journeys": [trip]})
    assert train.number == ""


def test_trains_without_number_keep_distinct_stable_ids() -> None:
    first = journey("Menton", "20261215T055100", "20261215T062000")
    second = journey("Menton", "20261215T063500", "20261215T070000")
    trains = parse({"journeys": [first, second]})
    assert len({t.id for t in trains}) == 2
    assert parse({"journeys": [first]})[0].id == trains[0].id


def test_old_format_headsign_number_still_works() -> None:
    (train,) = parse({"journeys": [journey("881203", "20261027T080300", "20261027T082300")]})
    assert train.number == "881203"
