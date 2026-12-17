# SEPTA Live Map & MCP Server

A real-time SEPTA Regional Rail, bus, and trolley live map paired with a **read-only Model Context Protocol (MCP) server** — both powered by the same normalized, filtered SEPTA data layer.

> Independent community project; not affiliated with or endorsed by SEPTA. SEPTA names, logos, and transit data belong to the Southeastern Pennsylvania Transportation Authority.

![SEPTA Regional Rail Live Map — Desktop](docs/screenshots/live-rail-desktop.jpg)

---

## Why This Exists: Beyond Raw SEPTA APIs

Raw SEPTA feeds are fragmented across REST JSON endpoints and GTFS-Realtime Protobuf feeds, with inconsistent station names, missing or misleading directions, placeholder track values, and overlapping markers. Both the website and the MCP server sit behind a single normalization layer so humans and AI agents get cleaner, more reliable answers:

| Raw SEPTA API challenge | How SEPTA Live Map + MCP improves it |
| --- | --- |
| **Unreliable direction inference** | Enriches Regional Rail direction (`Northbound` / `Southbound`) from SEPTA Arrivals boards rather than guessing from GPS bearings. |
| **Duplicate markers in All Transit** | Merges Regional Rail TrainView with GTFS-RT bus/trolley feeds and filters out bus/trolley vehicles within 0.5 km of active rail trains. |
| **Inconsistent station names & `-` tracks** | Applies explicit station aliases (e.g., `Gray 30th Street` ↔ `Gray 30th St Station`), normalizes literal `-` track placeholders, and preserves API-accepted station names while correcting validated station coordinates. |
| **Ambiguous schedule timestamps** | Separates **actual**, **estimated**, and **scheduled** times per stop instead of flattening them into one untyped field. |
| **Noisy or silent service alerts** | Parses SEPTA's dedicated rail GTFS-RT Service Alerts Protobuf, filters to active periods, resolves route IDs to exact line names, renders plain text safely, and explicitly flags stale or unavailable feeds instead of showing "no alerts." |
| **Stacked markers & clunky map UX** | Smoothly glides rail markers along route polylines, disambiguates overlapping trains/stations with a click picker, highlights a selected train's stops while dimming unrelated stations, and updates station track boards live every 15 seconds. |
| **Raw API dumps confuse AI agents** | Exposes 6 focused, read-only MCP tools backed by the site's normalized `/api/*` endpoints — with input validation, result caps, rate limiting, and a methodology tool explaining freshness and data boundaries. |

---

## Feature Tour

### 1. Live Regional Rail & All Transit Modes
Switch between **Rail Only** (all 13 Regional Rail lines, color-coded routes, delay glow rings, and directional markers) and **All Transit** (live rail trains plus GTFS-RT buses and trolleys with route badges).

![All Transit Mode — Rail, Buses, and Trolleys](docs/screenshots/all-transit-desktop.png)

### 2. Interactive Train Popups & Route Stop Highlighting
Click any train to view its line badge, origin → destination, delay status, track assignment, and remaining schedule strip. Selecting a train highlights its stops along the map and dims unrelated stations.

![Train Schedule Popup & Highlighted Route Stops](docs/screenshots/train-schedule-popup.png)

### 3. Live Station Arrivals & Full Track Schedule Board
Click any station to inspect live arrivals grouped by track with Northbound/Southbound direction pills, or open the **Full Schedule** board for a multi-column live track view that refreshes every 15 seconds.

<table>
  <tr>
    <td><img src="docs/screenshots/station-arrivals-popup.png" alt="Station Arrivals Popup" /></td>
    <td><img src="docs/screenshots/station-full-schedule.png" alt="Full Track Schedule Modal" /></td>
  </tr>
  <tr>
    <td align="center"><em>Station popup grouped by track</em></td>
    <td align="center"><em>Full Live Track Schedule modal</em></td>
  </tr>
</table>

### 4. Accessible Rail Alerts (Desktop & Mobile)
Rail advisories live in a dedicated header dialog so the default map stays unobscured. Alerts display exact affected line names, effect badges, feed timestamps, and explicit stale/unavailable warnings.

<table>
  <tr>
    <td width="68%"><img src="docs/screenshots/rail-alerts-desktop.png" alt="Rail Alerts Dialog — Desktop" /></td>
    <td width="32%"><img src="docs/screenshots/rail-alerts-mobile.png" alt="Rail Alerts Dialog — Mobile" /></td>
  </tr>
  <tr>
    <td align="center"><em>Desktop rail alerts dialog</em></td>
    <td align="center"><em>Mobile rail alerts dialog (390×844)</em></td>
  </tr>
</table>

### 5. Mobile-Friendly Map Experience
On smaller screens, the line legend collapses into a slide-out pull-tab so the live map remains unobstructed.

<p align="center">
  <img src="docs/screenshots/live-rail-mobile.jpg" alt="SEPTA Live Map — Mobile View" width="320" />
</p>

---

## SEPTA MCP Server (For AI Agents)

Compatible AI clients can connect over **Streamable HTTP** to query SEPTA data through the website's exact filtering logic:

```text
https://septalive.replit.app/mcp
```

*(Note: the public `/mcp` URL becomes active once the latest app version is published on Replit.)*

### Available MCP Tools

| Tool | Purpose |
| --- | --- |
| `get_live_trains` | Live Regional Rail trains or filtered All Transit vehicles (supports `mode`, `line`, `only_delayed`, `limit`). |
| `list_stations` | Search the 156-station directory by station name or rail line. |
| `get_station_arrivals` | Departure-time-sorted, normalized rail arrivals for a validated station name. |
| `get_train_schedule` | Stop-by-stop train schedule with `actual`, `estimated`, and `scheduled` times clearly distinguished. |
| `get_rail_alerts` | Active rail advisories with resolved line names and explicit feed freshness/stale status. |
| `get_transit_data_methodology` | Explains data sources, filtering rules, and known limitations so AI clients avoid overclaiming. |

**Example questions you can ask a connected AI client:**
- *"Which Paoli/Thorndale trains are delayed right now?"*
- *"What are the next departures from Suburban Station?"*
- *"Show the remaining schedule for train 437."*
- *"Are there any active rail alerts on the Fox Chase line, and is the feed fresh?"*

**Safety & limits:** Read-only, no arbitrary-URL proxying, 64 KiB max request body, 100-item tool result cap, and 120 POSTs/minute rate limit per running app process. Full details are in [`docs/septa-mcp.md`](docs/septa-mcp.md).

---

## Architecture & Data Flow

```text
SEPTA APIs (TrainView JSON · Arrivals JSON · Schedules JSON · GTFS-RT Protobuf)
        │
        ├─► exporter.py           Polls Regional Rail every 30 s → in-memory cache + :8001/metrics
        ├─► rail_alerts.py        Polls rail GTFS-RT alerts every 60 s → active-only + freshness state
        └─► main.py (:5000)       Serves index.html, normalized /api/* endpoints, lazy Grafana proxy
                │
                ├─► Browser       Leaflet dark map, smooth rail glide, station boards, alerts modal
                └─► septa_mcp.py  Loopback Streamable HTTP MCP (:8765) proxied at /mcp
```

For deeper documentation, see:
- [`docs/septa-mcp.md`](docs/septa-mcp.md) — MCP tool behavior, filtering guarantees, and client setup
- [`LIVE_MAP_STACK.md`](LIVE_MAP_STACK.md) — Full stack overview and guide to adapting this map for other transit agencies
- [`docs/septa-rail-feed-review.md`](docs/septa-rail-feed-review.md) — SEPTA feed comparison, coordinate fixes, and data boundaries

---

## Run Locally

**Requirements:** Python 3.11+. Prometheus and Grafana are optional and start lazily only if someone visits `/grafana/`.

```sh
python -m pip install -r requirements.txt
python main.py
```

Open `http://localhost:5000`. The app fetches live data from SEPTA, so outbound internet access is required.

### Environment Variables

| Variable | Required? | Purpose |
| --- | --- | --- |
| `CARTO_BASEMAPS_API_KEY` | Recommended | Enables CARTO dark basemap tiles without an API-key watermark. Restrict the key to your site origins. |
| `GRAFANA_ADMIN_PASSWORD` | Optional | Sets a fixed Grafana admin password (auto-generated on startup if unset). |
| `PUBLIC_DOMAIN` | Optional | Overrides the public hostname used for Grafana subpath links and metadata. |

Do not commit secrets or local runtime folders (`grafana_data/`, `prometheus_data/`, `.env`).

---

## Running Tests

Unit tests (rail alerts, MCP validation, normalization, and methodology):

```sh
python -m unittest test_septa_mcp test_rail_alerts -v
```

Live MCP Streamable HTTP smoke test (with `python main.py` running in another terminal):

```sh
python test_septa_mcp_http.py
```

---

## Contributing & Hosting

- Issues and pull requests are welcome — especially for SEPTA feed resilience, accessibility, tests, and local MCP client guides.
- This repository includes `.replit` and `replit.nix` for Replit hosting. Pushing commits to GitHub does not automatically republish a Replit deployment; publish separately in Replit when ready.

## License & Attribution

- **Code:** Licensed under the [MIT License](LICENSE).
- **Third-party assets & data:** SEPTA APIs, GTFS feeds, SEPTA names/logos, OpenStreetMap data, and CARTO basemap tiles remain subject to their respective licenses, terms of service, and trademark rights. The MIT License applies only to the code in this repository.
