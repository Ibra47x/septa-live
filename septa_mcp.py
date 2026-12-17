"""Read-only MCP tools backed by the same normalized API as the live map."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

API_BASE = "http://127.0.0.1:5000"
MAX_LIMIT = 100
_ARRIVALS_CACHE_SECONDS = 20
_SCHEDULE_CACHE_SECONDS = 30
_response_cache: dict[tuple[str, str], tuple[float, Any]] = {}


def _fetch_json(path: str, *, cache_seconds: int = 0) -> Any:
    """Call only a fixed same-app API path; never accept an upstream URL."""
    now = time.monotonic()
    key = (path, "")
    cached = _response_cache.get(key)
    if cache_seconds and cached and now - cached[0] < cache_seconds:
        return cached[1]

    request = Request(
        f"{API_BASE}{path}",
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )
    try:
        with urlopen(request, timeout=12) as response:
            payload = json.loads(response.read())
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        print(f"[MCP] normalized data request failed for {path.split('?')[0]}: {type(exc).__name__}")
        raise ToolError("SEPTA data is temporarily unavailable. Try again shortly.") from None

    if cache_seconds:
        _response_cache[key] = (now, payload)
    return payload


def _valid_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ToolError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    return limit


def _routes() -> tuple[dict[str, str], dict[str, str]]:
    geojson = _fetch_json("/api/routes")
    by_name: dict[str, str] = {}
    by_id: dict[str, str] = {}
    for feature in geojson.get("features", []) if isinstance(geojson, dict) else []:
        props = feature.get("properties", {})
        name, route_id = props.get("name"), props.get("route_id")
        if isinstance(name, str) and isinstance(route_id, str):
            by_name[name.casefold()] = name
            by_id[route_id] = name
    return by_name, by_id


def _station_records() -> list[dict[str, Any]]:
    stations = _fetch_json("/api/stations")
    if not isinstance(stations, list):
        raise ToolError("The station directory is temporarily unavailable.")
    return stations


def _canonical_station(station: str) -> dict[str, Any]:
    if not isinstance(station, str) or not station.strip() or len(station) > 80:
        raise ToolError("station must be a name from list_stations")
    requested = " ".join(station.split()).casefold()
    records = _station_records()
    for record in records:
        if " ".join(str(record.get("name", "")).split()).casefold() == requested:
            return record
    raise ToolError("Unknown station. Use list_stations to find an accepted station name.")


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


mcp = MCPServer(
    "SEPTA Live Map",
    title="SEPTA Live Map — Filtered Transit Data",
    description="Read-only SEPTA vehicle, arrivals, schedules, station, route, and rail alert tools.",
    version="1.0.0",
    instructions=(
        "Answer SEPTA ride questions using these tools. The tools return the same curated, "
        "filtered data used by SEPTA Live Map, not arbitrary raw API access. Use list_stations "
        "to resolve a station name before requesting arrivals. Vehicle direction is only "
        "reported when SEPTA's arrivals boards provide it; do not infer direction from bearing. "
        "Arrival and schedule times are SEPTA-provided local times. Treat stale alert data and "
        "missing fields as uncertain, and never invent an ETA or service status."
    ),
)


@mcp.tool()
def get_live_trains(
    mode: str = "rail",
    line: str = "",
    only_delayed: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Get live, map-filtered SEPTA vehicles with destination, next stop, direction, and delay.

    mode is "rail" or "all" (rail plus filtered GTFS-RT buses and trolleys).
    line is an exact rail-line name or, in all mode, a SEPTA bus/trolley route ID.
    only_delayed removes vehicles without a positive reported delay. Results are capped at 100.
    """
    limit = _valid_limit(limit)
    if mode not in ("rail", "all"):
        raise ToolError("mode must be 'rail' or 'all'")
    if not isinstance(line, str) or len(line) > 60:
        raise ToolError("line must be a short rail-line name or route ID")
    if not isinstance(only_delayed, bool):
        raise ToolError("only_delayed must be true or false")

    data = _fetch_json("/api/trains" + ("?filter=all" if mode == "all" else ""))
    if not isinstance(data, list):
        raise ToolError("Live vehicle data is temporarily unavailable.")
    requested_line = line.strip().casefold()
    vehicles = [
        vehicle for vehicle in data
        if (not requested_line or str(vehicle.get("line", "")).casefold() == requested_line)
        and (not only_delayed or float(vehicle.get("delay_minutes") or 0) > 0)
    ]
    return {
        "mode": mode,
        "filters": {"line": line.strip() or None, "only_delayed": only_delayed},
        "count": len(vehicles[:limit]),
        "total_matching": len(vehicles),
        "observed_at": _now_utc(),
        "freshness_note": (
            "This is the live-map snapshot. Rail positions refresh on the map's roughly "
            "30-second TrainView cycle; the upstream feed does not provide a reliable "
            "per-vehicle observation timestamp."
        ),
        "vehicles": vehicles[:limit],
    }


@mcp.tool()
def list_stations(query: str = "", rail_line: str = "", limit: int = 20) -> dict[str, Any]:
    """Find stations by name or rail line in the live map's SEPTA station directory."""
    limit = _valid_limit(limit)
    if not isinstance(query, str) or len(query) > 80:
        raise ToolError("query must be at most 80 characters")
    if not isinstance(rail_line, str) or len(rail_line) > 60:
        raise ToolError("rail_line must be a short rail-line name")
    route_names, _ = _routes()
    requested_line = rail_line.strip().casefold()
    if requested_line and requested_line not in route_names:
        raise ToolError("Unknown rail line. Use a line name from get_live_trains or omit rail_line.")

    normalized_query = " ".join(query.split()).casefold()
    matches = []
    for station in _station_records():
        name = str(station.get("name", ""))
        lines = station.get("lines", [])
        if requested_line and not any(str(value).casefold() == requested_line for value in lines):
            continue
        if normalized_query and normalized_query not in name.casefold():
            continue
        matches.append(station)
    matches.sort(key=lambda station: (
        0 if normalized_query and station.get("name", "").casefold() == normalized_query else
        1 if normalized_query and station.get("name", "").casefold().startswith(normalized_query) else 2,
        str(station.get("name", "")).casefold(),
    ))
    return {
        "query": query,
        "rail_line": rail_line or None,
        "count": len(matches[:limit]),
        "total_matching": len(matches),
        "stations": matches[:limit],
    }


@mcp.tool()
def get_station_arrivals(
    station: str,
    rail_line: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Get the site's normalized, departure-time-sorted Regional Rail board for one station."""
    limit = _valid_limit(limit)
    canonical = _canonical_station(station)
    route_names, _ = _routes()
    requested_line = rail_line.strip().casefold() if isinstance(rail_line, str) else ""
    if rail_line and requested_line not in route_names:
        raise ToolError("Unknown rail line. Find valid line names with get_live_trains.")
    path = "/api/arrivals?" + urlencode({"station": canonical["name"]})
    arrivals = _fetch_json(path, cache_seconds=_ARRIVALS_CACHE_SECONDS)
    if not isinstance(arrivals, list):
        raise ToolError("The station arrivals board is temporarily unavailable.")
    if requested_line:
        arrivals = [item for item in arrivals if str(item.get("line", "")).casefold() == requested_line]
    return {
        "station": canonical["name"],
        "rail_line": rail_line or None,
        "count": len(arrivals[:limit]),
        "observed_at": _now_utc(),
        "time_note": "Departure times are SEPTA-provided local times; this board is ordered by departure time.",
        "arrivals": arrivals[:limit],
    }


@mcp.tool()
def get_train_schedule(train_number: str) -> dict[str, Any]:
    """Get SEPTA's stop-by-stop schedule for a train, with actual/estimated/scheduled times labeled."""
    if not isinstance(train_number, str) or not re.fullmatch(r"[0-9A-Za-z]{1,10}", train_number.strip()):
        raise ToolError("train_number must contain 1–10 letters or digits")
    train_number = train_number.strip()
    payload = _fetch_json(
        "/api/schedule?" + urlencode({"train": train_number}),
        cache_seconds=_SCHEDULE_CACHE_SECONDS,
    )
    if not isinstance(payload, list):
        raise ToolError("The train schedule is temporarily unavailable.")

    stops = []
    for stop in payload[:250]:
        actual = str(stop.get("act_tm") or "").strip()
        estimated = str(stop.get("est_tm") or "").strip()
        scheduled = str(stop.get("sched_tm") or "").strip()
        actual = None if actual.casefold() in ("", "na", "n/a", "-") else actual
        estimated = None if estimated.casefold() in ("", "na", "n/a", "-") else estimated
        scheduled = None if scheduled.casefold() in ("", "na", "n/a", "-") else scheduled
        if actual:
            display_time, time_basis = actual, "actual"
        elif estimated:
            display_time, time_basis = estimated, "estimated"
        else:
            display_time, time_basis = scheduled, "scheduled"
        stops.append({
            "station": str(stop.get("station") or ""),
            "time": display_time,
            "time_basis": time_basis if display_time else None,
            "actual_time": actual,
            "estimated_time": estimated,
            "scheduled_time": scheduled,
        })

    active = _fetch_json("/api/trains")
    current = next(
        (vehicle for vehicle in active
         if str(vehicle.get("trainno", "")).casefold() == train_number.casefold()),
        None,
    ) if isinstance(active, list) else None
    return {
        "train_number": train_number,
        "currently_tracked": current is not None,
        "current_vehicle": current,
        "count": len(stops),
        "observed_at": _now_utc(),
        "time_note": "Times are SEPTA-provided local times. A schedule may be returned even if the train is not currently tracked.",
        "stops": stops,
    }


@mcp.tool()
def get_rail_alerts(rail_line: str = "") -> dict[str, Any]:
    """Get active Regional Rail advisories, including explicit stale-feed information."""
    if not isinstance(rail_line, str) or len(rail_line) > 60:
        raise ToolError("rail_line must be a short line name")
    route_names, route_ids = _routes()
    requested_line = rail_line.strip().casefold()
    if requested_line and requested_line not in route_names:
        raise ToolError("Unknown rail line. Find valid line names with list_stations or get_live_trains.")
    selected_id = next(
        (route_id for route_id, name in route_ids.items() if name.casefold() == requested_line),
        None,
    ) if requested_line else None
    data = _fetch_json("/api/rail-alerts")
    alerts = data.get("alerts", [])
    if selected_id:
        alerts = [
            alert for alert in alerts
            if not alert.get("route_ids") or selected_id in alert.get("route_ids", [])
        ]
    normalized = []
    for alert in alerts:
        item = dict(alert)
        item["route_names"] = [
            route_ids.get(str(route_id), str(route_id))
            for route_id in alert.get("route_ids", [])
        ]
        normalized.append(item)
    return {
        "rail_line": rail_line or None,
        "count": len(normalized),
        "stale": bool(data.get("stale")),
        "feed_error": data.get("error"),
        "feed_timestamp": data.get("feed_timestamp"),
        "fetched_at": data.get("fetched_at"),
        "alerts": normalized,
    }


@mcp.tool()
def get_transit_data_methodology() -> dict[str, Any]:
    """Explain how this site's SEPTA data is filtered, enriched, and freshness-labeled."""
    return {
        "summary": "These tools expose the live map's processed SEPTA data, not arbitrary raw endpoints.",
        "rules": [
            "Regional Rail positions come from the site's SEPTA TrainView exporter and are normalized to consistent train, line, destination, next-stop, status, delay, and coordinate fields.",
            "Train direction is enriched from SEPTA Arrivals boards at Center City hubs; the site does not guess direction from GPS bearing.",
            "All Transit mode combines rail with GTFS-RT buses and trolleys, adds trip-update delays, and drops bus/trolley positions within 0.5 km of a known rail train to avoid duplicate-looking vehicles.",
            "Station arrivals use the site's accepted station-name aliases, return normalized departure-time ordering, and retain SEPTA track/platform fields.",
            "Rail alerts include only currently active advisories, prefer English text, strip markup, and report stale or unavailable source data instead of claiming it is current.",
            "Train schedules are read from the site's schedule endpoint and relabeled so actual, estimated, and scheduled stop times are distinct.",
        ],
        "limitations": [
            "Live train snapshots do not include a reliable per-vehicle source timestamp.",
            "Never infer an arrival prediction, train direction, or service status when the returned fields do not support it.",
        ],
    }


def run_server() -> None:
    """Serve Streamable HTTP on loopback; main.py publishes only the /mcp proxy path."""
    security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1:8765", "localhost:8765"],
        allowed_origins=[],
    )
    mcp.run(
        transport="streamable-http",
        host="127.0.0.1",
        port=8765,
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=security,
        max_request_body_size=64 * 1024,
        max_sessions=100,
    )


if __name__ == "__main__":
    run_server()
