# Threat Model

## Project Overview

This project is a publicly accessible SEPTA Regional Rail live map deployed on Replit Autoscale. A single Python entry point (`main.py`) launches a public web wrapper on port 5000, Grafana on port 8000, Prometheus on port 9090, and a Python exporter on port 8001. The browser frontend in `index.html` renders live train locations and schedule details sourced from SEPTA APIs, Prometheus, and static route/station files.

Production scope is limited to code and services reachable from the public autoscale deployment. In this deployment model, only the primary web port is publicly reachable; auxiliary local ports remain internal unless they are intentionally re-exposed through the wrapper. Runtime caches (`grafana_data/`, `prometheus_data/`) are production data stores; `attached_assets/`, `scripts/`, and `__pycache__/` are usually dev-only unless another reachable surface exposes them.

## Assets

- **Service availability and integrity** — the public map depends on the wrapper, Grafana, Prometheus, and the exporter remaining online and serving untampered data. Administrative access to those services can disrupt the application or alter what visitors see.
- **Administrative credentials and sessions** — Grafana admin credentials are generated and used by `main.py` to configure Grafana and public dashboards. Compromise would grant full control over dashboards and data sources.
- **Operational data** — Prometheus stores live vehicle positions, route metadata, and other application state. While most transit data is public, write access would allow defacement, false operational information, or service disruption.
- **Visitor browser trust** — the frontend renders upstream SEPTA-derived data and local JSON into DOM and popup HTML. Any injection into that rendering path would execute in visitors’ browsers.
- **Application secrets and local runtime files** — environment secrets and runtime files in `grafana_data/` must not become reachable through public routes or administrative APIs.

## Trust Boundaries

- **Public internet to wrapper server** — all visitors can reach the wrapper on external port 80, so every request to `_PublicProxyHandler` must be treated as untrusted.
- **Wrapper server to local services** — `main.py` proxies selected requests from the public wrapper to Grafana and queries Prometheus locally. Prefix-based routing mistakes can turn the wrapper into a privilege-bypass path.
- **Application to third-party SEPTA APIs** — `exporter.py` and schedule lookups consume TrainView and GTFS APIs. Those responses are untrusted and must not be allowed to alter execution, inject content, or exhaust resources.
- **Browser to application JSON APIs** — `/api/trains`, `/api/routes`, `/api/stations`, and `/api/schedule` return data consumed by DOM-building code in `index.html`. Client-side rendering must assume those values are hostile.
- **Application to local data stores** — Grafana’s SQLite database and Prometheus TSDB are writable by the app. If the wrapper accidentally exposes administrative routes across this boundary, anonymous visitors can attack those internal services.

## Scan Anchors

- **Production entry points:** `main.py`, `index.html`, `.replit`, `exporter.py`, `prometheus.yml`, `grafana/dashboards/`
- **Highest-risk areas:** `_PublicProxyHandler` in `main.py`, Grafana/public dashboard setup in `main.py`, frontend popup/legend rendering in `index.html`
- **Public vs authenticated vs admin surfaces:** wrapper APIs under `/api/*` are public; Grafana and Prometheus are intended to remain internal in autoscale unless the wrapper exposes them
- **Usually dev-only areas:** `attached_assets/`, `scripts/`, `__pycache__/`, design artifacts, and local build metadata unless another public route exposes them

## Threat Categories

### Spoofing

The app relies on Grafana admin credentials and Replit deployment routing. Administrative surfaces MUST require strong authentication and MUST not be reachable through the public wrapper except for intentionally public dashboard content.

### Tampering

Prometheus and Grafana store the state that drives the public map. The wrapper MUST canonicalize and constrain proxied paths so users cannot tamper with internal services by smuggling alternate paths or methods through an allowlisted prefix.

### Information Disclosure

Public visitors should only receive the live map, its supporting public JSON, and intentionally shared dashboard content. Runtime files, administrative interfaces, stack traces, internal metrics, and configuration details MUST not be exposed through wrapper behavior.

### Denial of Service

The service depends on repeated polling of SEPTA APIs and continuous availability of Prometheus/Grafana. Public endpoints and any accidentally exposed admin/debug surfaces MUST not allow unauthenticated reload, shutdown, expensive queries, or other actions that can disrupt availability.

### Elevation of Privilege

No public request should be able to reach privileged Grafana or Prometheus functionality. All proxying, administrative configuration, and local-service exposure MUST preserve the boundary between anonymous visitors and administrative control. Browser-rendered content from upstream data MUST not permit script injection that would let an attacker execute code in visitors’ sessions.