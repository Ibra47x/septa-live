"""Read only SEPTA's dedicated Regional Rail service-alert feed."""

import json
import threading
import time
import urllib.request
from html.parser import HTMLParser

from google.transit import gtfs_realtime_pb2

FEED_URL = (
    "https://www3.septa.org/gtfsrt/septarail-pa-us/"
    "Service/rtServiceAlerts.pb"
)
CACHE_SECONDS = 60
STALE_SECONDS = 15 * 60


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "div", "li"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li"):
            self.parts.append(" ")


def _text(translated):
    translations = translated.translation
    preferred = next(
        (t for t in translations if t.language.lower().split("-")[0] == "en"),
        translations[0] if translations else None,
    )
    parser = _PlainText()
    parser.feed(preferred.text if preferred else "")
    return " ".join("".join(parser.parts).split())


def parse_alerts(payload, now):
    """Keep current alerts; GTFS active periods are a union of intervals."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(payload)
    if not feed.IsInitialized():
        raise ValueError("Incomplete rail alerts feed")
    if feed.header.incrementality != gtfs_realtime_pb2.FeedHeader.FULL_DATASET:
        raise ValueError("Rail alerts feed is not a full snapshot")
    result = []
    for entity in feed.entity:
        if entity.is_deleted or not entity.HasField("alert"):
            continue
        alert = entity.alert
        if alert.active_period and not any(
            (not period.HasField("start") or period.start <= now)
            and (not period.HasField("end") or now < period.end)
            for period in alert.active_period
        ):
            continue
        header, description = _text(alert.header_text), _text(alert.description_text)
        if not header and not description:
            continue
        result.append({
            "id": entity.id,
            "header": header or "Regional Rail advisory",
            "description": description,
            "route_ids": sorted({s.route_id for s in alert.informed_entity if s.route_id}),
            "stop_ids": sorted({s.stop_id for s in alert.informed_entity if s.stop_id}),
            "effect": gtfs_realtime_pb2.Alert.Effect.Name(alert.effect),
        })
    return {
        "alerts": result,
        "feed_timestamp": int(feed.header.timestamp) if feed.header.HasField("timestamp") else None,
        "fetched_at": now,
    }


class RailAlertsCache:
    """Cache successes and failures; retain last good data with an explicit warning."""

    def __init__(self):
        self._lock = threading.Lock()
        self._next_fetch = 0
        self._snapshot = None
        self._error = None

    def get(self):
        with self._lock:
            now = int(time.time())
            if now >= self._next_fetch:
                try:
                    request = urllib.request.Request(FEED_URL, headers={
                        "User-Agent": "SEPTA-Live-Map/1.0",
                    })
                    with urllib.request.urlopen(request, timeout=8) as response:
                        snapshot = parse_alerts(response.read(), now)
                    self._snapshot = snapshot
                    self._error = None
                except Exception as exc:
                    print(f"[RAIL ALERTS] Feed unavailable ({type(exc).__name__})")
                    self._error = "SEPTA rail advisories are temporarily unavailable."
                self._next_fetch = int(time.time()) + CACHE_SECONDS
            snapshot = self._snapshot or {
                "alerts": [], "feed_timestamp": None, "fetched_at": None,
            }
            timestamp = snapshot["feed_timestamp"]
            stale = bool(self._error or not timestamp or now - timestamp > STALE_SECONDS
                         or timestamp > now + CACHE_SECONDS)
            # Re-evaluate expiration on cached responses, not only on downloads.
            alerts = snapshot["alerts"]
            if self._snapshot and now >= self._snapshot["fetched_at"] + CACHE_SECONDS:
                stale = True
            return json.dumps({**snapshot, "alerts": alerts, "stale": stale,
                               "error": self._error}).encode()


rail_alerts_cache = RailAlertsCache()
