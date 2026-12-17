# SEPTA Live Map

A live SEPTA transit map and read-only Model Context Protocol (MCP) server. The website and MCP share the same normalized data and filtering logic.

> Independent community project; not affiliated with or endorsed by SEPTA. SEPTA names and marks belong to their respective owners.

## What it includes

- Live Regional Rail trains, plus buses and trolleys in the all-transit view.
- A Leaflet map with SEPTA routes, stations, vehicle details, and rail alerts.
- A public read-only MCP endpoint with tools for live vehicles, stations, arrivals, schedules, and alerts.
- A Python data exporter, cached route and station data, and optional Prometheus/Grafana dashboards.

The MCP calls the website's normalized `/api/*` routes. It does not expose an unrestricted proxy to SEPTA APIs or accept arbitrary URLs. See [`docs/septa-mcp.md`](docs/septa-mcp.md) for tool behavior and connection instructions, and [`LIVE_MAP_STACK.md`](LIVE_MAP_STACK.md) for the data flow and system layout.

## Run locally

Requirements: Python 3.11 or newer. Prometheus and Grafana are optional; they start only when someone opens the `/grafana/` routes.

```sh
python -m pip install -r requirements.txt
python main.py
```

Open `http://localhost:5000`. The app fetches live data from SEPTA, so it needs outbound network access.

To enable CARTO basemap tiles, set `CARTO_BASEMAPS_API_KEY` in the environment. Without it, the basemap provider may display an API-key notice. Restrict the key to the intended site origins and use the provider's current terms.

Optional `GRAFANA_ADMIN_PASSWORD` sets the Grafana admin password; otherwise the app generates one. Do not commit secrets or local runtime data.

## MCP endpoint

When the updated app is published, compatible remote MCP clients can connect to:

```text
https://septalive.replit.app/mcp
```

The endpoint uses Streamable HTTP and is read-only. The connected AI model interprets natural-language questions and calls the appropriate tool; this project does not provide a separate chatbot. See [`docs/septa-mcp.md`](docs/septa-mcp.md) for available tools, data limitations, and request limits.

## Tests

With the Python dependencies installed:

```sh
python -m unittest test_septa_mcp test_rail_alerts -v
```

For the HTTP protocol smoke test, start the app in another terminal, then run:

```sh
python test_septa_mcp_http.py
```

## Data, attribution, and licensing

The software in this repository is licensed under the MIT License. SEPTA APIs and data, SEPTA marks, map tiles, and other third-party materials remain subject to their respective licenses, terms, and trademark rights. Review those terms before redistributing data or assets. The MIT license does not grant rights to third-party materials.

## Hosting

The project includes Replit configuration in `.replit` and `replit.nix`. Publishing from Replit remains a separate step from pushing source code to GitHub.

