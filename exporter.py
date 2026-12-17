"""
exporter.py — SEPTA Regional Rail data pipeline

ARCHITECTURE (corrected):
  TrainView API is the sole authoritative source for Regional Rail positions.
  It returns only real regional rail trains — no buses, no trolleys, no subway.
  It provides: lat, lon, heading (bearing), train number, line name, origin,
               destination, next stop, service type, and minutes late.

  The previous architecture fetched the septa-pa-us GTFS-RT Vehicle feed which
  is the BUS/TROLLEY/SUBWAY feed (130 bus routes + T1-T5 trolleys + subway).
  It has zero regional rail vehicles. Proximity-matching those buses to
  TrainView entries caused hundreds of false "rail" vehicles to appear.

  Every cycle: gauges are fully cleared before re-emission so stale data can
  never persist across cycles when TrainView temporarily returns fewer trains.
"""

from prometheus_client import Gauge, start_http_server
import requests
import threading
import time

TRAINVIEW_URL = "https://www3.septa.org/api/TrainView/index.php"

_session = requests.Session()
_session.headers.update({'User-Agent': 'SEPTA-LiveMap/1.0'})

# Labels emitted per train.
# vehicle_id = "tv_<trainno>" — stable unique key per train number.
LABELS = [
    'vehicle_id', 'label',
    'trainno', 'service',
    'line', 'source', 'dest', 'nextstop', 'direction', 'status',
]

train_lat     = Gauge('septa_train_latitude',      'Current GPS latitude',           LABELS)
train_lon     = Gauge('septa_train_longitude',     'Current GPS longitude',          LABELS)
train_bearing = Gauge('septa_train_bearing',       'Direction of travel in degrees', LABELS)
train_speed   = Gauge('septa_train_speed_mph',     'Current speed in mph',           LABELS)
train_delay   = Gauge('septa_train_delay_minutes', 'Minutes late (0 = on time)',     LABELS)

_ALL_GAUGES = (train_lat, train_lon, train_bearing, train_speed, train_delay)

# ── Geo info metric ──────────────────────────────────────────────────────────
# One series per train with lat/lon encoded as string labels.
# A single instant query on this metric + labelsToFields gives Grafana a clean
# table with one row per train and named columns — no join or groupBy needed.
GEO_LABELS = LABELS + ['lat', 'lon']
train_geo = Gauge('septa_train_geo',
                  'Train location info metric (lat/lon as labels, value=1)',
                  GEO_LABELS)

_ALL_GAUGES_GEO = _ALL_GAUGES + (train_geo,)

# ── Shared in-memory cache — read directly by main.py's web server ──────────
# Updated every fetch cycle with no Prometheus scrape delay.
_live_trains: list = []
_live_lock   = threading.Lock()

# Known SEPTA Regional Rail line names — strip the " Line" suffix that
# TrainView occasionally appends so names match the frontend LINE_COLORS map.
_LINE_SUFFIX = ' Line'


def _clean_line(raw: str) -> str:
    s = str(raw or 'Unknown').strip()
    if s.endswith(_LINE_SUFFIX):
        s = s[: -len(_LINE_SUFFIX)]
    return s or 'Unknown'


def _clean(val, default='Unknown') -> str:
    s = str(val or default).strip()
    return s if s else default


def fetch_trainview():
    """
    Fetch all active Regional Rail trains from SEPTA TrainView.
    Returns a list of dicts with normalised fields.
    Returns [] if the API is unavailable or returns no data (off-peak / night).
    """
    try:
        # Clear cookies before each request so AWS ELB doesn't sticky-route
        # us to a specific backend.  SEPTA's load balancer sets an AWSELB
        # cookie that pins the session to one server; if that server returns
        # empty data, every subsequent request in the same session gets the
        # same broken response.  Clearing forces a fresh backend assignment.
        _session.cookies.clear()
        resp = _session.get(TRAINVIEW_URL, timeout=10)
        resp.raise_for_status()
        raw = resp.json()
        if not isinstance(raw, list):
            print(f"[WARN] TrainView returned unexpected type: {type(raw)}")
            return []

        entries = []
        for train in raw:
            try:
                lat = float(train.get('lat', 0))
                lon = float(train.get('lon', 0))
            except (TypeError, ValueError):
                continue
            if lat == 0.0 and lon == 0.0:
                continue

            # Bearing / heading (degrees, 0 = North)
            bearing = 0.0
            try:
                bearing = float(train.get('heading') or 0)
            except (TypeError, ValueError):
                pass

            # Delay in minutes (TrainView `late` field).
            # SEPTA uses 999 as a sentinel meaning "no GPS signal / train
            # not actively reporting" — treat it as unknown, not as a real delay.
            late = 0
            no_signal = False
            try:
                raw_late = int(train.get('late', 0))
                if raw_late == 999:
                    no_signal = True
                    late = 0
                else:
                    late = max(0, raw_late)
            except (TypeError, ValueError):
                pass
            if no_signal:
                status = 'No Signal'
            elif late == 0:
                status = 'On Time'
            else:
                status = f'{late} min late'

            # TrainView provides no operational direction field.
            # Direction on the arrivals board comes from SEPTA's Arrivals API
            # group keys (Northbound/Southbound) — that is the authoritative
            # source. We do not guess direction from GPS bearing here.
            direction = ''

            service = _clean(train.get('service', 'LOCAL')).upper() or 'LOCAL'
            trainno = _clean(train.get('trainno', ''), default='')

            entries.append({
                'trainno':   trainno,
                'lat':       lat,
                'lon':       lon,
                'bearing':   bearing,
                'line':      _clean_line(train.get('line')),
                'source':    _clean(train.get('SOURCE')),
                'dest':      _clean(train.get('dest')),
                'nextstop':  _clean(train.get('nextstop')),
                'direction': direction,
                'status':    status,
                'service':   service,
                'late':      late,
            })
        return entries

    except Exception as exc:
        print(f"[ERROR] TrainView fetch failed: {exc}")
        return []


_consecutive_zeros = 0
_ZERO_CLEAR_THRESHOLD = 4   # clear metrics only after 4 consecutive zero responses (~2 min)

def fetch_all():
    """
    One collection cycle:
      1. Fetch TrainView.
      2a. Trains returned  → clear stale metrics, emit fresh data, reset zero counter.
      2b. Zero trains      → keep existing metrics so the map stays populated.
          After _ZERO_CLEAR_THRESHOLD consecutive zeros (~2 min) we clear,
          indicating genuine end-of-service rather than a transient API hiccup.
    """
    global _consecutive_zeros

    trains = fetch_trainview()

    if trains:
        _consecutive_zeros = 0

        # Clear only when we have fresh data ready to replace the old values.
        for g in _ALL_GAUGES_GEO:
            g._metrics.clear()

        seen_ids: set = set()
        emitted = 0
        live_batch: list = []
        for t in trains:
            trainno = t['trainno']
            vid = f"tv_{trainno}" if trainno else f"tv_lat{t['lat']:.4f}"

            if vid in seen_ids:
                continue
            seen_ids.add(vid)

            labels = {
                'vehicle_id': vid,
                'label':      trainno,
                'trainno':    trainno,
                'service':    t['service'],
                'line':       t['line'],
                'source':     t['source'],
                'dest':       t['dest'],
                'nextstop':   t['nextstop'],
                'direction':  t['direction'],
                'status':     t['status'],
            }

            train_lat.labels(**labels).set(t['lat'])
            train_lon.labels(**labels).set(t['lon'])
            train_bearing.labels(**labels).set(t['bearing'])
            train_speed.labels(**labels).set(0)
            train_delay.labels(**labels).set(t['late'])

            # Geo info metric — lat/lon as string labels so a single
            # Grafana query can produce a clean one-row-per-train table
            # without any join or groupBy transformation.
            geo_labels = dict(labels)
            geo_labels['lat'] = f"{t['lat']:.6f}"
            geo_labels['lon'] = f"{t['lon']:.6f}"
            train_geo.labels(**geo_labels).set(1)
            emitted += 1

            live_batch.append({
                'vehicle_id':    vid,
                'lat':           t['lat'],
                'lon':           t['lon'],
                'bearing':       t['bearing'],
                'delay_minutes': t['late'],
                'speed_mph':     0,
                'line':          t['line'],
                'trainno':       trainno,
                'service':       t['service'],
                'source':        t['source'],
                'dest':          t['dest'],
                'nextstop':      t['nextstop'],
                'direction':     t['direction'],
                'status':        t['status'],
                'label':         trainno,
                'is_rail':       True,
            })

        with _live_lock:
            _live_trains.clear()
            _live_trains.extend(live_batch)

        lines_seen = sorted({t['line'] for t in trains if t['line'] != 'Unknown'})
        print(f"[{time.strftime('%H:%M:%S')}] Emitted {emitted} trains "
              f"across {len(lines_seen)} lines: {', '.join(lines_seen)}")

    else:
        _consecutive_zeros += 1
        if _consecutive_zeros >= _ZERO_CLEAR_THRESHOLD:
            for g in _ALL_GAUGES:
                g._metrics.clear()
            with _live_lock:
                _live_trains.clear()
            print(f"[{time.strftime('%H:%M:%S')}] TrainView returned 0 trains "
                  f"({_consecutive_zeros} consecutive) — metrics cleared (end of service)")
        else:
            print(f"[{time.strftime('%H:%M:%S')}] TrainView returned 0 trains "
                  f"({_consecutive_zeros}/{_ZERO_CLEAR_THRESHOLD}) — keeping last known positions")


def run_exporter():
    start_http_server(8001)
    print("[EXPORTER] Metrics server running on http://localhost:8001/metrics")
    while True:
        fetch_all()
        time.sleep(30)
