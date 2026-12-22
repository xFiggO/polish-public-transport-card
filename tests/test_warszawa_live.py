"""Tests for the zbiorkom.live live-delay overlay for ZTM Warszawa (fork)."""

from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.mzkzg_transport.gtfsrt_cities import GTFSRT_CITIES
from custom_components.mzkzg_transport.warszawa_live import match_delays, parse_stops, resolve_stop

TZ = ZoneInfo("Europe/Warsaw")
DAY = datetime(2026, 12, 22, tzinfo=TZ)

STOPS_PAYLOAD = {
    "stops": [
        ["batalionow-chlopskich02-w1feb", "warsaw", "Batalionów Chłopskich", "02", [20.896941, 52.23226]],
        ["batalionow-chlopskich01-w164n", "warsaw", "Batalionów Chłopskich", "01", [20.896684, 52.231065]],
        ["blonie-batalionow-chlopskich02-lu4zj", "warsaw", "Błonie Batalionów Chłopskich", "02", [20.611, 52.207]],
        ["os-gorczewska-w3ver", "warsaw", "Os. Górczewska", "", [20.898835, 52.238742]],
    ]
}


def _ms(h, m):
    return int(DAY.replace(hour=h, minute=m).timestamp() * 1000)


def _dep(route, h, m, delay_s, realtime=True, cancelled=False):
    return {
        "trip": {"route": {"name": route}},
        "scheduledDeparture": _ms(h, m),
        "delay": delay_s * 1000,
        "isRealtime": realtime,
        "isCancelled": cancelled,
    }


def _st(trip_id, route_id, h, m):
    return {"trip_id": trip_id, "route_id": route_id, "departure_time": (h, m, 0)}


ROUTES = {"R220": {"short_name": "220"}, "RN45": {"short_name": "N45"}, "R190": {"short_name": "190"}}


def test_warszawa_uses_zbiorkom_live():
    assert GTFSRT_CITIES["gtfsrt_warszawa"]["live_source"] == "zbiorkom_warsaw"


def test_resolve_stop_by_name_and_code():
    index = parse_stops(STOPS_PAYLOAD)
    stop = {"name": "Batalionów Chłopskich", "lat": 52.23226, "lon": 20.896941}
    assert resolve_stop(index, "504802", stop) == "batalionow-chlopskich02-w1feb"
    assert resolve_stop(index, "504801", stop) == "batalionow-chlopskich01-w164n"


def test_resolve_stop_falls_back_to_nearest_same_name():
    index = parse_stops(STOPS_PAYLOAD)
    stop = {"name": "Os. Górczewska", "lat": 52.2388, "lon": 20.8988}
    assert resolve_stop(index, "5050", stop) == "os-gorczewska-w3ver"
    assert resolve_stop(index, "5050", {"name": "Os. Górczewska", "lat": 52.0, "lon": 21.0}) is None


def test_match_delays_by_route_and_minute():
    deps = [_dep("220", 7, 12, 300), _dep("N45", 0, 30, -60), _dep("190", 8, 0, 120, realtime=False)]
    stop_times = [_st("a", "R220", 7, 12), _st("b", "R220", 7, 22), _st("c", "RN45", 0, 30), _st("d", "R190", 8, 0)]
    delays, cancelled = match_delays(deps, stop_times, ROUTES, DAY)
    assert delays == {"a": (300, ""), "c": (-60, "")}
    assert cancelled == set()


def test_match_delays_cancelled_and_ambiguous():
    deps = [_dep("220", 7, 12, 0, realtime=False, cancelled=True), _dep("220", 7, 45, 60), _dep("220", 7, 45, 90)]
    stop_times = [_st("a", "R220", 7, 12), _st("b", "R220", 7, 45)]
    delays, cancelled = match_delays(deps, stop_times, ROUTES, DAY)
    assert cancelled == {"a"}
    assert "b" not in delays


def test_match_delays_after_midnight_gtfs_time():
    deps = [{**_dep("N45", 0, 0, 180), "scheduledDeparture": int(DAY.replace(day=23).timestamp() * 1000) + 15 * 60_000}]
    stop_times = [{"trip_id": "n", "route_id": "RN45", "departure_time": (24, 15, 0)}]
    delays, _ = match_delays(deps, stop_times, ROUTES, DAY)
    assert delays == {"n": (180, "")}
