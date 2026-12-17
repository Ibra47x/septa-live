import json
import unittest
from unittest.mock import MagicMock, patch

from google.transit import gtfs_realtime_pb2 as pb

from rail_alerts import RailAlertsCache, parse_alerts


def fixture():
    feed = pb.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = 1000
    entity = feed.entity.add(id="advisory-1")
    alert = entity.alert
    alert.header_text.translation.add(text="<b>Track work</b>", language="en")
    alert.description_text.translation.add(text="Use <b>platform 2</b><br>Allow extra time.")
    alert.informed_entity.add(route_id="FOX")
    alert.informed_entity.add(route_id="FOX", stop_id="90225")
    return feed, alert


class RailAlertTests(unittest.TestCase):
    def test_plain_text_exact_ids_and_deduplication(self):
        feed, _ = fixture()
        result = parse_alerts(feed.SerializeToString(), 1000)["alerts"][0]
        self.assertEqual(result["header"], "Track work")
        self.assertEqual(result["description"], "Use platform 2 Allow extra time.")
        self.assertEqual(result["route_ids"], ["FOX"])
        self.assertEqual(result["stop_ids"], ["90225"])

    def test_active_period_boundaries_and_union(self):
        feed, alert = fixture()
        alert.active_period.add(start=900, end=1000)
        alert.active_period.add(start=1100, end=1200)
        for now, expected in [(899, 0), (900, 1), (999, 1), (1000, 0),
                              (1100, 1), (1200, 0)]:
            with self.subTest(now=now):
                self.assertEqual(len(parse_alerts(feed.SerializeToString(), now)["alerts"]), expected)

    def test_open_ended_period(self):
        feed, alert = fixture()
        alert.active_period.add(start=1000)
        self.assertEqual(len(parse_alerts(feed.SerializeToString(), 5000)["alerts"]), 1)

    def test_deleted_and_unrelated_entities(self):
        feed, _ = fixture()
        feed.entity[0].is_deleted = True
        feed.entity.add(id="vehicle").vehicle.vehicle.id = "123"
        self.assertEqual(parse_alerts(feed.SerializeToString(), 1000)["alerts"], [])

    def test_english_preferred(self):
        feed, alert = fixture()
        alert.header_text.Clear()
        alert.header_text.translation.add(language="es", text="Aviso")
        alert.header_text.translation.add(language="en-US", text="Advisory")
        self.assertEqual(parse_alerts(feed.SerializeToString(), 1000)["alerts"][0]["header"], "Advisory")

    def test_differential_and_invalid_payload_rejected(self):
        feed, _ = fixture()
        feed.header.incrementality = pb.FeedHeader.DIFFERENTIAL
        with self.assertRaises(ValueError):
            parse_alerts(feed.SerializeToString(), 1000)
        with self.assertRaises(Exception):
            parse_alerts(b"not protobuf", 1000)

    def test_failure_is_explicit_and_cached(self):
        cache = RailAlertsCache()
        with patch("rail_alerts.time.time", return_value=1000), \
                patch("rail_alerts.urllib.request.urlopen", side_effect=OSError) as fetch:
            result = json.loads(cache.get())
            cache.get()
        self.assertTrue(result["stale"])
        self.assertIsNotNone(result["error"])
        self.assertIsNone(result["fetched_at"])
        self.assertEqual(fetch.call_count, 1)

    def test_last_success_retained_on_failure(self):
        feed, _ = fixture()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = feed.SerializeToString()
        cache = RailAlertsCache()
        with patch("rail_alerts.time.time", return_value=1000), \
                patch("rail_alerts.urllib.request.urlopen", return_value=response):
            first = json.loads(cache.get())
            self.assertFalse(first["stale"])
        with patch("rail_alerts.time.time", return_value=1061), \
                patch("rail_alerts.urllib.request.urlopen", side_effect=OSError):
            result = json.loads(cache.get())
        self.assertEqual(result["alerts"], first["alerts"])
        self.assertEqual(result["fetched_at"], 1000)
        self.assertTrue(result["stale"])
        self.assertIsNotNone(result["error"])

    def test_old_and_missing_timestamp_not_claimed_fresh(self):
        for timestamp in [None, 1]:
            feed, _ = fixture()
            if timestamp is None:
                feed.header.ClearField("timestamp")
            else:
                feed.header.timestamp = timestamp
            response = MagicMock()
            response.__enter__.return_value.read.return_value = feed.SerializeToString()
            with patch("rail_alerts.time.time", return_value=10000), \
                    patch("rail_alerts.urllib.request.urlopen", return_value=response):
                self.assertTrue(json.loads(RailAlertsCache().get())["stale"])


if __name__ == "__main__":
    unittest.main()
