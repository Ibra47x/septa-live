"""Smoke-test the remote MCP protocol while the app is running."""

import json
import os
import urllib.error
import urllib.request


ENDPOINT = os.environ.get("SEPTA_MCP_URL", "http://127.0.0.1:5000/mcp")
PROTOCOL_VERSION = "2025-03-26"


def post(message):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if message.get("method") not in ("initialize", "notifications/initialized"):
        headers["Mcp-Protocol-Version"] = PROTOCOL_VERSION
    request = urllib.request.Request(
        ENDPOINT, data=json.dumps(message).encode(), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            if not body:
                return response.status, None
            return response.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            payload = json.loads(body) if body else None
        except json.JSONDecodeError:
            payload = body.decode(errors="replace")
        return exc.code, payload


status, initialized = post({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "septa-mcp-smoke-test", "version": "1.0"},
    },
})
assert status == 200, (status, initialized)
assert initialized["result"]["serverInfo"]["name"] == "SEPTA Live Map"

status, notification = post({
    "jsonrpc": "2.0",
    "method": "notifications/initialized",
})
assert status in (200, 202, 204), (status, notification)

status, listed = post({
    "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
})
assert status == 200, (status, listed)
tool_names = {tool["name"] for tool in listed["result"]["tools"]}
expected = {
    "get_live_trains",
    "list_stations",
    "get_station_arrivals",
    "get_train_schedule",
    "get_rail_alerts",
    "get_transit_data_methodology",
}
assert expected <= tool_names, tool_names

status, methodology = post({
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {"name": "get_transit_data_methodology", "arguments": {}},
})
assert status == 200, (status, methodology)
assert not methodology["result"].get("isError", False)
assert "0.5 km" in methodology["result"]["structuredContent"]["rules"][2]

status, trains = post({
    "jsonrpc": "2.0",
    "id": 5,
    "method": "tools/call",
    "params": {"name": "get_live_trains", "arguments": {"mode": "rail", "limit": 2}},
})
assert status == 200, (status, trains)
assert not trains["result"].get("isError", False), trains
train_data = trains["result"]["structuredContent"]
assert train_data["count"] <= 2
assert "freshness_note" in train_data

status, stations = post({
    "jsonrpc": "2.0",
    "id": 4,
    "method": "tools/call",
    "params": {
        "name": "list_stations",
        "arguments": {"query": "Suburban", "limit": 5},
    },
})
assert status == 200, (status, stations)
assert not stations["result"].get("isError", False), stations
station_data = stations["result"]["structuredContent"]
assert any("Suburban" in station["name"] for station in station_data["stations"])

status, arrivals = post({
    "jsonrpc": "2.0",
    "id": 6,
    "method": "tools/call",
    "params": {
        "name": "get_station_arrivals",
        "arguments": {"station": "Suburban Station", "limit": 5},
    },
})
assert status == 200, (status, arrivals)
assert not arrivals["result"].get("isError", False), arrivals
assert arrivals["result"]["structuredContent"]["station"] == "Suburban Station"

status, alerts = post({
    "jsonrpc": "2.0",
    "id": 7,
    "method": "tools/call",
    "params": {"name": "get_rail_alerts", "arguments": {}},
})
assert status == 200, (status, alerts)
assert not alerts["result"].get("isError", False), alerts
assert isinstance(alerts["result"]["structuredContent"]["stale"], bool)

if train_data["vehicles"]:
    train_number = train_data["vehicles"][0]["trainno"]
    status, schedule = post({
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {
            "name": "get_train_schedule",
            "arguments": {"train_number": str(train_number)},
        },
    })
    assert status == 200, (status, schedule)
    assert not schedule["result"].get("isError", False), schedule
    assert schedule["result"]["structuredContent"]["currently_tracked"] is True

status, invalid = post({
    "jsonrpc": "2.0",
    "id": 9,
    "method": "tools/call",
    "params": {
        "name": "get_train_schedule",
        "arguments": {"train_number": "../../invalid"},
    },
})
assert status == 200, (status, invalid)
assert invalid["result"].get("isError", False), invalid

try:
    urllib.request.urlopen(ENDPOINT, timeout=10)
    raise AssertionError("GET must not create a server event stream")
except urllib.error.HTTPError as exc:
    assert exc.code == 405

preflight = urllib.request.Request(ENDPOINT, method="OPTIONS")
with urllib.request.urlopen(preflight, timeout=10) as response:
    assert response.status == 204
    assert response.headers["Access-Control-Allow-Origin"] == "*"
    assert "POST" in response.headers["Access-Control-Allow-Methods"]

print("MCP Streamable HTTP smoke test passed.")
print("Discovered tools:", ", ".join(sorted(tool_names)))
