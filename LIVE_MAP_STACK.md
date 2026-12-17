# Live Transit Map — Tech Stack & Replication Guide

> Hand this file to any AI agent to rebuild the live map backend + frontend for a different transit agency. Everything SEPTA-specific is called out with a `🔄 SWAP` tag.

---

## What This System Does

A zero-dependency, single-server live transit map that:

- Polls a transit agency's real-time vehicle API every 30 seconds
- Exposes the data through three internal JSON API endpoints
- Renders every vehicle on a Leaflet.js map in the browser with delay color-coding, popups, and a route overlay
- Optionally layers Prometheus + Grafana for analytics/dashboards (started lazily — no RAM cost until needed)

---

## Tech Stack

### Backend (Python 3, stdlib-first)

- **`main.py`** — single entry point; spawns all services via `threading` + `subprocess`
- **`http.server`** (stdlib) — lightweight HTTP server on port 5000; handles all public `/api/*` routes and proxies Grafana if requested
- **`requests`** — HTTP client for polling transit APIs
- **`gtfs-realtime-bindings`** (`google.transit.gtfs_realtime_pb2`) — parses GTFS-RT Protobuf feeds for bus/trolley positions
- **`prometheus_client`** — emits Prometheus Gauge metrics from `exporter.py` on port 8001
- **Prometheus** (binary, internal port 9090) — time-series store; scraped every 15 s from the exporter; lazy-started on first `/grafana/` request
- **Grafana** (binary, internal port 8000) — dashboard UI; lazy-started; admin-auth required; only the public dashboard token is proxied through port 5000

### Frontend (vanilla JS, no build step)

- **Leaflet.js** (v1.9, CDN) — map rendering, markers, popups, layer groups
- **CartoDB Dark Matter tiles** — dark base map tiles (OpenStreetMap data)
- **Vanilla JS** — all vehicle rendering, polling loop, legend, filter toggle, mobile drawer; no framework

### Data Sources

| Source | Format | Used For | `🔄 SWAP` |
|---|---|---|---|
| SEPTA TrainView REST API | JSON | Regional Rail live positions, delay, next stop | Replace with agency vehicle position REST API |
| SEPTA GTFS-RT Vehicle feed | Protobuf | Bus + Trolley live positions | Replace with agency GTFS-RT `/Vehicle/rtVehiclePosition.pb` |
| SEPTA GTFS-RT Trip Updates feed | Protobuf | Bus/Trolley next stop info | Replace with agency GTFS-RT `/Trip/rtTripUpdates.pb` |
| `septa_routes.json` | GeoJSON | Polylines for all rail lines drawn on map | Replace with agency route shapes (from GTFS `shapes.txt`) |
| `septa_stations.json` | GeoJSON | Station markers + search | Replace with agency stops (from GTFS `stops.txt`) |
| SEPTA Schedule API | JSON | Per-train stop times in popup | Replace with agency schedule API or GTFS static trip lookup |

---

## File Tree (Live Map Only)

```
project/
├── main.py                          # Entry point — orchestrates everything
│   ├── start_prometheus()           #   Launches Prometheus binary (lazy)
│   ├── start_grafana()              #   Launches Grafana binary (lazy)
│   ├── _fetch_gtfs_buses()          #   Fetches GTFS-RT bus/trolley feed  🔄 SWAP
│   ├── _get_live_trains()           #   Merges rail cache + live GTFS buses
│   └── _PublicProxyHandler.do_GET() #   HTTP router for all public routes
│       ├── GET /                    #     Serves index.html
│       ├── GET /api/trains          #     JSON: all rail vehicles
│       ├── GET /api/trains?filter=all #   JSON: rail + buses + trolleys
│       ├── GET /api/routes          #     JSON: GeoJSON route polylines (cached)
│       ├── GET /api/stations        #     JSON: station list (cached)
│       ├── GET /api/schedule        #     JSON: per-train stop schedule
│       └── GET /grafana/*           #     Reverse proxy → Grafana (triggers lazy start)
│
├── exporter.py                      # Data pipeline — rail only
│   ├── fetch_trainview()            #   Polls TrainView API → normalised dicts  🔄 SWAP
│   ├── fetch_all()                  #   Clears + re-emits all Prometheus gauges
│   ├── _live_trains (list)          #   In-memory cache read by main.py instantly
│   └── run_exporter()               #   Loop: fetch_all() every 30 s, serves :8001/metrics
│
├── prometheus.yml                   # Scrape config: localhost:8001/metrics every 15 s
│
├── index.html                       # Entire frontend (single file, ~1700 lines)
│   ├── <head> SEO block             #   Title, description, keywords, OG, JSON-LD  🔄 SWAP
│   ├── CSS                          #   Dark theme, header, legend, mobile drawer
│   ├── Leaflet map init             #   CartoDB Dark Matter tiles
│   ├── LINE_COLORS map              #   Line name → hex color  🔄 SWAP
│   ├── TROLLEY_ROUTES Set           #   Route IDs classified as trolleys  🔄 SWAP
│   ├── loadRoutes()                 #   Draws GeoJSON polylines on map
│   ├── makeBusIcon()                #   Badge icon for buses/trolleys
│   ├── railPopup() / busPopup()     #   Popup HTML builders
│   ├── fetchTrains()                #   Polls /api/trains every 30 s, updates markers
│   ├── setFilter('rail'|'all')      #   Toggles Rail Only / All Transit mode
│   ├── Legend drawer                #   Mobile: CSS slide drawer; desktop: floating panel
│   └── Auto-board detection         #   GPS heuristic to highlight user's vehicle
│
├── septa_routes.json                # GeoJSON FeatureCollection — rail line polylines  🔄 SWAP
└── septa_stations.json              # GeoJSON FeatureCollection — station points  🔄 SWAP
```

---

## Data Flow

```
Transit Agency APIs
        │
        ├─► TrainView REST (JSON)          ← exporter.py polls every 30 s
        │       └─► _live_trains[] cache  ← read instantly by main.py (no scrape lag)
        │       └─► Prometheus gauges     ← scraped by Prometheus → Grafana dashboards
        │
        └─► GTFS-RT Protobuf feeds        ← main.py fetches on-demand (only in "All Transit" mode)
                └─► bus/trolley list      ← merged with rail cache → /api/trains?filter=all
                                                         │
                                              Browser polls every 30 s
                                                         │
                                              Leaflet updates markers in-place
                                              (no full re-render — only diff)
```

---

## Replicating for a Different Transit Agency

### Step 1 — Replace the vehicle position source (`exporter.py`)

`fetch_trainview()` calls `https://www3.septa.org/api/TrainView/index.php` and expects a JSON list of objects with fields: `lat`, `lon`, `heading`, `trainno`, `line`, `SOURCE`, `dest`, `nextstop`, `late`, `service`.

**If your agency has a REST JSON API**, edit `fetch_trainview()` to hit that URL and map its fields to the same dict shape:

```python
{
    'trainno':   str,   # vehicle/run number shown in UI
    'lat':       float, # WGS84
    'lon':       float,
    'bearing':   float, # degrees, 0 = North
    'line':      str,   # route/line name — must match LINE_COLORS keys in index.html
    'source':    str,   # origin stop name
    'dest':      str,   # destination stop name
    'nextstop':  str,
    'direction': str,   # 'Inbound' | 'Outbound' (or derive from bearing)
    'status':    str,   # 'On Time' | 'N min late'
    'service':   str,   # 'LOCAL' | 'EXPRESS' etc.
    'late':      int,   # minutes late
}
```

**If your agency only has GTFS-RT**, skip `exporter.py` entirely and move all fetching into `_get_live_trains()` in `main.py` using the same Protobuf parsing pattern already in `_fetch_gtfs_buses()`.

### Step 2 — Replace the bus/trolley GTFS-RT feed (`main.py`)

Edit these two constants at the top of the `_fetch_gtfs_buses()` function:

```python
_GTFS_RT_URL      = "https://YOUR_AGENCY/gtfsrt/Vehicle/rtVehiclePosition.pb"
_TRIP_UPDATES_URL = "https://YOUR_AGENCY/gtfsrt/Trip/rtTripUpdates.pb"
```

The parsing code is generic GTFS-RT — no other changes needed unless the field mapping differs.

### Step 3 — Replace static route + station files

Generate from the agency's GTFS static feed:
- **`septa_routes.json`** — GeoJSON `FeatureCollection` where each `Feature` is a `LineString` with `properties.route_short_name` (matches `LINE_COLORS` key) and `properties.route_color`
- **`septa_stations.json`** — GeoJSON `FeatureCollection` where each `Feature` is a `Point` with `properties.stop_name` and `properties.stop_id`

Both files are read by `main.py` at startup and served from `/api/routes` and `/api/stations`.

### Step 4 — Update `LINE_COLORS` and `TROLLEY_ROUTES` in `index.html`

```js
// 🔄 Replace with your agency's line names and brand colors
var LINE_COLORS = {
  'Your Line A': '#hexcolor',
  'Your Line B': '#hexcolor',
  // ...
};

// 🔄 Route IDs that should render as trolleys (teal badge) vs buses (orange badge)
var TROLLEY_ROUTES = new Set(['10', '11', '13', ...]);
// If no trolleys, set this to: new Set()
```

### Step 5 — Update SEO in `index.html`

Replace every SEPTA-specific term in the `<head>` block:
- `<title>` — agency name + vehicle types
- `<meta name="description">` — mention specific lines/routes users search for
- `<meta name="keywords">` — "where is my [agency] bus/train", specific route numbers
- `<meta property="og:*">` — social share preview text
- JSON-LD `about[].name` — your agency name and Wikipedia/Wikidata link
- `geo.region` / `geo.placename` / `geo.position` — your city's coordinates

### Step 6 — Set environment variables

| Variable | Purpose |
|---|---|
| `GRAFANA_ADMIN_PASSWORD` | Fixed Grafana admin password (auto-generated if unset) |
| `PUBLIC_DOMAIN` | Override the public URL (auto-detected from Replit runtime if unset) |

---

## Key Design Decisions Worth Keeping

| Decision | Reason |
|---|---|
| In-memory `_live_trains[]` cache in `exporter.py` | `/api/trains` reads from RAM — no Prometheus scrape lag, no I/O on every poll |
| Prometheus + Grafana lazy-started | Saves ~375 MB RAM for every visitor who never opens `/grafana/` |
| `filter=all` only fetches GTFS-RT on demand | Avoids 2× API calls + Protobuf parse on every 30 s poll for Rail Only users |
| Markers updated in-place (not rebuilt) | `L.marker.setLatLng()` prevents full DOM churn on every refresh |
| Zero JS build step | `index.html` is self-contained — no Webpack, no Node, no build pipeline |
| `_consecutive_zeros` threshold before clearing | Distinguishes transient API blips from genuine end-of-service |
