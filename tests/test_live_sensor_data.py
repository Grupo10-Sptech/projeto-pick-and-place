import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import run_project


class FakeInfluxRecord:
    def __init__(self, values=None, timestamp=None, value=None):
        self.values = values or {}
        self.timestamp = timestamp
        self.value = value

    def get_time(self):
        return self.timestamp

    def get_value(self):
        return self.value


class LiveSensorDataTests(unittest.TestCase):
    def test_sensor_metrics_survive_incident_count_failure(self):
        readings = {
            "samples": [{
                "sequence": 1,
                "temperature": 29.0,
                "vibration": 0.7,
                "temperature_threshold": 38.0,
                "vibration_threshold": 1.2,
            }],
            "total_samples": 1,
        }

        with (
            patch.object(run_project, "get_live_sensor_data", return_value=readings),
            patch.object(
                run_project,
                "get_machine_stops_today_count",
                side_effect=RuntimeError("Athena indisponível"),
            ),
            patch("builtins.print"),
        ):
            result = run_project.get_sensor_dashboard_data("pick-and-place-01")

        self.assertEqual(result["samples"], readings["samples"])
        self.assertEqual(result["total_samples"], 1)
        self.assertEqual(
            result["machine_stops_error"],
            "Contagem de paradas indisponível.",
        )
        self.assertNotIn("machine_stops_today", result)

    def test_sensor_dashboard_rejects_empty_influx_results(self):
        with patch.object(
            run_project,
            "get_live_sensor_data",
            return_value={"samples": [], "total_samples": 0},
        ):
            with self.assertRaisesRegex(RuntimeError, "leituras recentes"):
                run_project.get_sensor_dashboard_data("pick-and-place-01")

    def test_live_data_uses_recent_influx_readings_and_total(self):
        earlier = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        later = datetime(2026, 12, 9, 20, 1, tzinfo=timezone.utc)
        sample_table = SimpleNamespace(records=[
            FakeInfluxRecord(
                {"temperature": 29.0, "vibration": 0.7},
                later,
            ),
            FakeInfluxRecord(
                {"temperature": 28.5, "vibration": 0.6},
                earlier,
            ),
        ])
        count_table = SimpleNamespace(records=[
            FakeInfluxRecord(value=125),
        ])
        query_api = MagicMock()
        query_api.query.side_effect = [[sample_table], [count_table]]
        client = MagicMock()
        client.__enter__.return_value = client
        client.query_api.return_value = query_api

        with (
            patch.dict(os.environ, {"INFLUX_TOKEN": "test-token"}),
            patch("run_project.InfluxDBClient", return_value=client),
        ):
            result = run_project.get_live_sensor_data("pick-and-place-01")

        self.assertEqual(result["total_samples"], 125)
        self.assertEqual(
            [sample["temperature"] for sample in result["samples"]],
            [28.5, 29.0],
        )
        self.assertEqual(
            [sample["sequence"] for sample in result["samples"]],
            [124, 125],
        )
        self.assertEqual(
            result["samples"][0]["temperature_threshold"],
            run_project.TEMPERATURE_THRESHOLD_C,
        )
        self.assertEqual(
            result["samples"][0]["vibration_threshold"],
            run_project.VIBRATION_THRESHOLD_G,
        )
        self.assertEqual(query_api.query.call_count, 2)


if __name__ == "__main__":
    unittest.main()
