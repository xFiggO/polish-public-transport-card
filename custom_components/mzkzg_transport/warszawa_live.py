"""Live delays for ZTM Warszawa from zbiorkom.live (fork addition).

mkuran.pl's Warsaw feed has no TripUpdates, so the GTFS-RT provider shows only the
timetable. zbiorkom.live's open API publishes per-stop departures with delays, which this
module maps onto the mkuran timetable. Stops keep their mkuran ids (e.g. "504802"), so
configured entities and dashboards stay untouched.

Matching:
- stop: mkuran id "ZZZZSS" (zespół + słupek) -> zbiorkom stop with the same name and code
  (fallback: nearest stop with the same name within MAX_STOP_DISTANCE_M),
- departure: same line and the same scheduled departure minute.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import unicodedata
from datetime import timedelta
from urllib.parse import quote

from .const import DOMAIN
from .http_utils import fetch_with_retry

_LOGGER = logging.getLogger(__name__)

ZBIORKOM_WARSAW_API = "https://api.zbiorkom.live/api6-open/warsaw"
STOPS_TTL = 24 * 3600
STOPS_RETRY_AFTER = 300
DEPARTURES_TTL = 25
DEPARTURES_RETRY_AFTER = 60
DEPARTURES_LIMIT = 60
MAX_STOP_DISTANCE_M = 60


def _norm(text) -> str:
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(c for c in text if not unicodedata.combining(c)).replace("ł", "l")


def _distance_m(lat1, lon1, lat2, lon2) -> float:
    k = 111_320.0
    dx = (lon2 - lon1) * k * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat2 - lat1) * k
    return math.hypot(dx, dy)


def parse_stops(data) -> dict | None:
    """Index a zbiorkom /stops payload by (normalized name, code) and by name for coordinates."""
    rows = data.get("stops") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    by_name_code: dict[tuple[str, str], str] = {}
    by_name: dict[str, list[tuple[str, float, float]]] = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 4 or not isinstance(row[0], str):
            continue
        stop_id, name, code = row[0], _norm(row[2]), str(row[3] or "")
        if code:
            by_name_code.setdefault((name, code), stop_id)
        point = row[4] if len(row) > 4 else None
        if isinstance(point, list) and len(point) >= 2 and all(isinstance(c, (int, float)) for c in point[:2]):
            by_name.setdefault(name, []).append((stop_id, point[1], point[0]))
    if not by_name_code and not by_name:
        return None
    return {"by_name_code": by_name_code, "by_name": by_name}


def resolve_stop(index: dict | None, mk_stop_id: str, stop: dict | None) -> str | None:
    """Map a mkuran stop id + its stops.txt entry to a zbiorkom stop id."""
    if not index or not stop:
        return None
    name = _norm(stop.get("name"))
    code = str(mk_stop_id)[-2:] if str(mk_stop_id).isdigit() else ""
    zb_id = index["by_name_code"].get((name, code)) if code else None
    if zb_id:
        return zb_id
    lat, lon = stop.get("lat"), stop.get("lon")
    if lat is None or lon is None:
        return None
    best, best_d = None, MAX_STOP_DISTANCE_M
    for cand_id, clat, clon in index["by_name"].get(name, []):
        d = _distance_m(lat, lon, clat, clon)
        if d <= best_d:
            best, best_d = cand_id, d
    return best


async def _get_stop_index(hass, session) -> dict:
    cache = hass.data[DOMAIN].setdefault("_warszawa_live_stops", {})
    lock = cache.setdefault("lock", asyncio.Lock())
    async with lock:
        now = time.monotonic()
        if ("index" in cache and now - cache["ts"] < STOPS_TTL) or now < cache.get("retry_at", 0):
            return cache.get("index") or {}
        try:
            data = await fetch_with_retry(session, f"{ZBIORKOM_WARSAW_API}/stops", timeout=60)
            index = parse_stops(data)
        except Exception as err:  # noqa: BLE001
            index, reason = None, err
        else:
            reason = "unexpected payload"
        if index is None:
            _LOGGER.log(
                logging.DEBUG if "index" in cache else logging.WARNING,
                "Warszawa live: zbiorkom stop list unavailable (%s), retrying in %d s",
                reason, STOPS_RETRY_AFTER,
            )
            cache["retry_at"] = time.monotonic() + STOPS_RETRY_AFTER
            return cache.get("index") or {}
        cache.update(index=index, ts=time.monotonic())
        return index


async def _get_departures(hass, session, zb_stop_id: str) -> list:
    cache = hass.data[DOMAIN].setdefault("_warszawa_live_deps", {})
    entry = cache.setdefault(zb_stop_id, {"lock": asyncio.Lock()})
    async with entry["lock"]:
        if time.monotonic() < entry.get("next_fetch", 0):
            return entry.get("deps", [])
        url = f"{ZBIORKOM_WARSAW_API}/stops/{quote(zb_stop_id, safe='')}?limit={DEPARTURES_LIMIT}"
        try:
            data = await fetch_with_retry(session, url, timeout=15)
            deps = data.get("departures") if isinstance(data, dict) else None
            if not isinstance(deps, list):
                raise ValueError("unexpected payload")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Warszawa live: departures for %s failed: %s", zb_stop_id, err)
            entry.update(deps=[], next_fetch=time.monotonic() + DEPARTURES_RETRY_AFTER)
            return []
        entry.update(deps=deps, next_fetch=time.monotonic() + DEPARTURES_TTL)
        return deps


def match_delays(zb_departures: list, stop_times: list, routes: dict, day_start) -> tuple[dict, set]:
    """Return ({trip_id: (delay_seconds, vehicle_code)}, {cancelled trip_ids}).

    A zbiorkom departure matches a timetable entry with the same line and the same
    scheduled departure minute. Keys claimed by several entries on either side are skipped.
    """
    live: dict[tuple[str, int], dict] = {}
    dup: set = set()
    for d in zb_departures:
        if not isinstance(d, dict) or not d.get("isRealtime") and not d.get("isCancelled"):
            continue
        sched = d.get("scheduledDeparture")
        route = ((d.get("trip") or {}).get("route") or {}).get("name")
        if not isinstance(sched, (int, float)) or not route:
            continue
        key = (str(route).upper(), int(sched // 60_000))
        if key in live:
            dup.add(key)
        live[key] = d
    for key in dup:
        live.pop(key, None)

    ours: dict[tuple[str, int], str] = {}
    ours_dup: set = set()
    for st in stop_times:
        h, m, s = st["departure_time"]
        route = routes.get(st["route_id"], {}).get("short_name", st["route_id"])
        # Epoch from local midnight + offset handles GTFS times past 24:00
        sched_ms = (day_start + timedelta(hours=h, minutes=m, seconds=s)).timestamp() * 1000
        key = (str(route).upper(), int(sched_ms // 60_000))
        if key in ours:
            ours_dup.add(key)
        ours[key] = st["trip_id"]

    delays: dict[str, tuple[int, str]] = {}
    cancelled: set = set()
    for key, trip_id in ours.items():
        if key in ours_dup or key not in live:
            continue
        d = live[key]
        if d.get("isCancelled"):
            cancelled.add(trip_id)
        delay = d.get("delay")
        if d.get("isRealtime") and isinstance(delay, (int, float)):
            delays[trip_id] = (int(round(delay / 1000)), "")
    return delays, cancelled


async def async_get_live(coord, session, gtfs: dict, stop_id: str, stop_times: list, day_start) -> tuple[dict, set]:
    """Fetch zbiorkom.live delays for one mkuran stop. Never raises."""
    try:
        index = await _get_stop_index(coord.hass, session)
        zb_stop = resolve_stop(index, stop_id, gtfs.get("stops", {}).get(stop_id))
        if not zb_stop:
            _LOGGER.debug("Warszawa live: no zbiorkom stop for %s", stop_id)
            return {}, set()
        deps = await _get_departures(coord.hass, session, zb_stop)
        return match_delays(deps, stop_times, gtfs.get("routes", {}), day_start)
    except Exception as err:  # noqa: BLE001 - live data must never break the timetable
        _LOGGER.debug("Warszawa live failed for %s: %s", stop_id, err)
        return {}, set()
