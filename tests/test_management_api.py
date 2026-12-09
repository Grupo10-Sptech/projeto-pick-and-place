import os
import unittest
from datetime import datetime
from io import BytesIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

import management_api
from incident_report import build_incidents_workbook
from openpyxl import load_workbook


class ManagementApiTests(unittest.TestCase):
    def setUp(self):
        management_api._query_cache.clear()

    def test_local_source_loads_incidents_from_influx(self):
        start = datetime(2026, 12, 9, tzinfo=ZoneInfo("America/Sao_Paulo"))
        end = datetime(2026, 12, 10, tzinfo=ZoneInfo("America/Sao_Paulo"))
        expected = [{"machine": "pick-and-place-01", "reason": "vibracao"}]

        with (
            patch.dict(os.environ, {"INCIDENT_DATA_SOURCE": "influx"}),
            patch.object(management_api, "INCIDENT_QUERY_CACHE_SECONDS", 0),
            patch.object(
                management_api,
                "_load_influx_incidents",
                return_value=expected,
            ) as load_influx,
            patch.object(management_api, "_load_athena_incidents") as load_athena,
        ):
            result = management_api.get_incidents(start, end)

        self.assertEqual(result, expected)
        load_influx.assert_called_once_with(start, end)
        load_athena.assert_not_called()

    def test_alert_summary_uses_selected_athena_source(self):
        expected = {"count": 1, "incidents": []}

        with (
            patch.dict(os.environ, {"INCIDENT_DATA_SOURCE": "athena"}),
            patch.object(management_api, "INCIDENT_QUERY_CACHE_SECONDS", 0),
            patch.object(
                management_api,
                "_load_athena_alert_summary",
                return_value=expected,
            ) as load_athena,
            patch.object(management_api, "_load_influx_alert_summary") as load_influx,
        ):
            result = management_api.get_alert_summary()

        self.assertEqual(result, expected)
        load_athena.assert_called_once()
        load_influx.assert_not_called()

    def test_athena_incidents_include_sensor_values_for_history(self):
        start = datetime(2026, 12, 9, tzinfo=ZoneInfo("America/Sao_Paulo"))
        end = datetime(2026, 12, 10, tzinfo=ZoneInfo("America/Sao_Paulo"))
        athena_rows = [[
            "pick-and-place-02",
            "2026-12-09 15:20:00",
            "temperatura_e_vibracao",
            "40.5",
            "1.4",
        ]]

        with patch.object(management_api, "_run_athena", return_value=athena_rows):
            result = management_api._load_athena_incidents(start, end)

        self.assertEqual(result[0]["machine"], "pick-and-place-02")
        self.assertEqual(result[0]["reason"], "temperatura_e_vibracao")
        self.assertEqual(result[0]["temperature"], 40.5)
        self.assertEqual(result[0]["vibration"], 1.4)

    def test_management_metrics_count_combined_incidents_from_selected_source(self):
        now = datetime.now(ZoneInfo("America/Sao_Paulo"))
        incidents = [
            {
                "time": now.isoformat(),
                "reason": "temperatura_e_vibracao",
                "machine": "pick-and-place-01",
            },
            {
                "time": now.isoformat(),
                "reason": "temperatura",
                "machine": "pick-and-place-02",
            },
        ]

        with (
            patch.dict(os.environ, {"INCIDENT_DATA_SOURCE": "influx"}),
            patch.object(management_api, "get_incidents", return_value=incidents),
        ):
            result = management_api.get_management_data("24h")

        self.assertEqual(result["incidents"]["total"], 2)
        self.assertEqual(result["incidents"]["combined_total"], 1)
        self.assertEqual(result["source"], "InfluxDB local")

    def test_incident_report_accepts_normalized_athena_records(self):
        workbook_bytes = build_incidents_workbook(
            [{
                "time": "2026-12-09T15:20:00",
                "machine": "pick-and-place-02",
                "reason": "temperatura_e_vibracao",
                "temperature": 40.5,
                "vibration": 1.4,
            }],
            ZoneInfo("America/Sao_Paulo"),
        )
        workbook = load_workbook(BytesIO(workbook_bytes), read_only=True)
        row = next(workbook.active.iter_rows(min_row=2, values_only=True))

        self.assertEqual(row[1], "Máquina 2")
        self.assertEqual(row[2:4], (40.5, 1.4))
        self.assertEqual(row[4], "Sim")


if __name__ == "__main__":
    unittest.main()
