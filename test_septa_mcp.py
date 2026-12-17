import unittest
from unittest.mock import patch

import septa_mcp


class SeptaMcpToolTests(unittest.TestCase):
    def test_live_trains_use_the_site_snapshot_and_apply_line_and_delay_filters(self):
        data = [
            {"trainno": "100", "line": "Fox Chase", "delay_minutes": 5, "is_rail": True},
            {"trainno": "101", "line": "Trenton", "delay_minutes": 0, "is_rail": True},
            {"trainno": "bus-1", "line": "17", "delay_minutes": 3, "is_rail": False},
        ]
        with patch.object(septa_mcp, "_fetch_json", return_value=data) as fetch:
            result = septa_mcp.get_live_trains(mode="all", line="Fox Chase", only_delayed=True)
        fetch.assert_called_once_with("/api/trains?filter=all")
        self.assertEqual([vehicle["trainno"] for vehicle in result["vehicles"]], ["100"])
        self.assertEqual(result["total_matching"], 1)
        self.assertIn("freshness_note", result)

    def test_live_trains_reject_invalid_modes_and_limits(self):
        with self.assertRaisesRegex(septa_mcp.ToolError, "mode"):
            septa_mcp.get_live_trains(mode="raw")
        with self.assertRaisesRegex(septa_mcp.ToolError, "limit"):
            septa_mcp.get_live_trains(limit=101)

    def test_station_arrivals_require_a_known_station_and_use_normalized_endpoint(self):
        def fake_fetch(path, **kwargs):
            if path == "/api/stations":
                return [{"name": "Suburban Station", "lines": ["Paoli/Thorndale"]}]
            if path == "/api/routes":
                return {"features": [{"properties": {"name": "Paoli/Thorndale", "route_id": "PAO"}}]}
            if path.startswith("/api/arrivals?"):
                return [{"train_id": "100", "line": "Paoli/Thorndale", "depart_time": "8:30 AM"}]
            raise AssertionError(path)

        with patch.object(septa_mcp, "_fetch_json", side_effect=fake_fetch):
            result = septa_mcp.get_station_arrivals(" suburban station ", rail_line="Paoli/Thorndale")
        self.assertEqual(result["station"], "Suburban Station")
        self.assertEqual(result["arrivals"][0]["train_id"], "100")

    def test_station_arrivals_reject_arbitrary_names(self):
        with patch.object(septa_mcp, "_fetch_json", return_value=[]):
            with self.assertRaisesRegex(septa_mcp.ToolError, "Unknown station"):
                septa_mcp.get_station_arrivals("not a SEPTA station")

    def test_schedule_labels_actual_estimated_and_scheduled_times(self):
        def fake_fetch(path, **kwargs):
            if path.startswith("/api/schedule?"):
                return [
                    {"station": "Temple", "act_tm": "8:10 AM", "est_tm": "8:11 AM", "sched_tm": "8:12 AM"},
                    {"station": "Jefferson", "act_tm": "na", "est_tm": "8:20 AM", "sched_tm": "8:19 AM"},
                    {"station": "Suburban", "act_tm": "na", "est_tm": "na", "sched_tm": "8:25 AM"},
                ]
            if path == "/api/trains":
                return [{"trainno": "100", "line": "Fox Chase"}]
            raise AssertionError(path)

        with patch.object(septa_mcp, "_fetch_json", side_effect=fake_fetch):
            result = septa_mcp.get_train_schedule("100")
        self.assertTrue(result["currently_tracked"])
        self.assertEqual([stop["time_basis"] for stop in result["stops"]],
                         ["actual", "estimated", "scheduled"])

    def test_schedule_rejects_unsafe_train_number(self):
        with self.assertRaisesRegex(septa_mcp.ToolError, "train_number"):
            septa_mcp.get_train_schedule("100/../../other")

    def test_alerts_keep_stale_status_and_filter_to_exact_route_id(self):
        def fake_fetch(path, **kwargs):
            if path == "/api/routes":
                return {"features": [
                    {"properties": {"name": "Fox Chase", "route_id": "FOX"}},
                    {"properties": {"name": "Trenton", "route_id": "TRE"}},
                ]}
            if path == "/api/rail-alerts":
                return {
                    "alerts": [
                        {"id": "a", "route_ids": ["FOX"], "header": "Fox update"},
                        {"id": "b", "route_ids": ["TRE"], "header": "Trenton update"},
                        {"id": "c", "route_ids": [], "header": "System update"},
                    ],
                    "stale": True,
                    "error": "Feed unavailable",
                    "feed_timestamp": 10,
                    "fetched_at": 20,
                }
            raise AssertionError(path)

        with patch.object(septa_mcp, "_fetch_json", side_effect=fake_fetch):
            result = septa_mcp.get_rail_alerts("Fox Chase")
        self.assertTrue(result["stale"])
        self.assertEqual(result["feed_error"], "Feed unavailable")
        self.assertEqual({alert["id"] for alert in result["alerts"]}, {"a", "c"})
        self.assertEqual(result["alerts"][0]["route_names"], ["Fox Chase"])

    def test_methodology_explains_site_specific_filters(self):
        result = septa_mcp.get_transit_data_methodology()
        rules = " ".join(result["rules"])
        self.assertIn("0.5 km", rules)
        self.assertIn("direction", rules)
        self.assertIn("stale", rules)


if __name__ == "__main__":
    unittest.main()
