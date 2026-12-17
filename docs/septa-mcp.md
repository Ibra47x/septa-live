# SEPTA Live Map MCP

SEPTA Live Map exposes a public, read-only Model Context Protocol endpoint at:

`https://septalive.replit.app/mcp`

The endpoint serves MCP over Streamable HTTP. A compatible AI client can connect to that URL; the client’s model interprets the user's natural-language question and calls the available SEPTA tools. The MCP is a data interface, not a separate chatbot or trip-planning model.

## Available tools

- `get_live_trains` — current rail trains, or all filtered rail, bus, and trolley vehicles; supports line, delay, and result-limit filters.
- `list_stations` — search the app’s station directory by station name or rail line.
- `get_station_arrivals` — normalized, departure-time-sorted rail arrivals for a known station.
- `get_train_schedule` — stop-by-stop train schedule with actual, estimated, and scheduled times identified separately.
- `get_rail_alerts` — active advisories with route names and explicit stale-feed information.
- `get_transit_data_methodology` — describes the site's data sources, filtering rules, and limitations.

Example questions to ask a connected AI client:

- “Which Fox Chase trains are delayed right now?”
- “What are the next departures from Suburban Station?”
- “Is the Fox Chase alert feed current?”
- “Show train 2399’s remaining schedule.”

## Filtering and limits

The tools read the same normalized `/api/*` endpoints as the website. They do not accept arbitrary URLs, expose API credentials, or offer write operations. Current filtering includes:

- Regional Rail positions normalized by the site’s TrainView exporter.
- Authoritative direction enrichment from SEPTA Arrivals boards; direction is not inferred from GPS bearing.
- All Transit bus and trolley data enriched from GTFS-RT, with vehicles within 0.5 km of known rail trains omitted to avoid duplicate-looking markers.
- Station aliases, sorted arrivals, active-only plain-text alerts, and explicit stale-feed reporting.
- Schedule times labeled as actual, estimated, or scheduled.

The MCP transport limits requests to 120 POSTs per minute per running app process, 64 KiB request bodies, and 100 results per tool call. Some upstream data does not provide a reliable source timestamp; tools state this rather than implying false precision. Times from SEPTA are local time.

## Connecting a client

In an AI client that supports remote Streamable HTTP MCP servers, add the server URL above. Client configuration fields differ; select “remote MCP” or “Streamable HTTP” and use the URL exactly as shown.

The currently deployed website remains unchanged until the owner publishes the updated project. After publishing, the MCP will be available at the same `/mcp` URL.
