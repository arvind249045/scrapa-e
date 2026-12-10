"""Offline checks for session sampling and Porter fare output."""
import csv
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "saved_scripts" / "porter_fare.py"
SHEET_URL = "https://example.test/sessions.csv"
CUSTOMERS = [
    {"customer": {"auth_token": "token-one", "mobile": "1111111111",
                  "uuid": "11111111-1111-4111-8111-111111111111"}},
    {"customer": {"auth_token": "token-two", "mobile": "2222222222",
                  "uuid": "22222222-2222-4222-8222-222222222222"}},
]


def sheet_csv():
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=["TOKEN", "date", "platform"])
    writer.writeheader()
    writer.writerow({"TOKEN": json.dumps(CUSTOMERS[0]), "date": "2026-09-28",
                     "platform": "Android"})
    writer.writerow({"TOKEN": json.dumps(CUSTOMERS[1]), "date": "2026-09-28",
                     "platform": "iOS"})
    return stream.getvalue()


class Response:
    def __init__(self, status_code, data=None, text=""):
        self.status_code = status_code
        self.data = data
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise OSError("HTTP error")

    def json(self):
        return self.data


class PorterFareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.http = types.SimpleNamespace(
            get=lambda *args, **kwargs: None,
            post=lambda *args, **kwargs: None,
            RequestException=OSError,
        )
        with mock.patch.dict(os.environ, {"DATASETS_DIR": self.temp.name}, clear=True), \
                mock.patch.dict(sys.modules, {"requests": self.http}):
            self.script = runpy.run_path(str(SCRIPT), init_globals={
                "mcp_params": lambda: {},
                "mcp_save": lambda result: None,
            })
        self.env = {"PORTER_TOKEN_SHEET_URL": SHEET_URL,
                    "PORTER_TOKEN_CACHE_PATH": str(Path(self.temp.name) / "session-cache.json"),
                    "DATASETS_DIR": self.temp.name}
        self.params = {"from_lat": 28.6315, "from_lng": 77.2167,
                       "to_lat": 28.6129, "to_lng": 77.2295}
        self.sheet = Response(200, text=sheet_csv())
        self.quote = Response(200, data={"vehicle_wise_quotations": [
            {"vehicle_id": 97, "fare_info": {"fare": 150}, "quotation_uuid": "quote-1"},
            {"vehicle_id": 1, "fare_info": {"fare": 250}, "quotation_uuid": "quote-2"},
        ]})

    def test_random_session_and_all_microtypes(self):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get", return_value=self.sheet) as get, \
                mock.patch.object(self.http, "post", return_value=self.quote) as post, \
                mock.patch.object(self.script["secrets"], "choice", side_effect=lambda xs: xs[-1]):
            result = self.script["run"](self.params)
        self.assertEqual(result["fare_count"], 2)
        self.assertEqual(result["platform"], "iOS")
        self.assertEqual(len(result["token_id"]), 12)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["headers"]["auth-token"], "token-two")
        self.assertEqual(post.call_args.kwargs["headers"]["mobile"], "2222222222")
        self.assertEqual(post.call_args.kwargs["json"]["order"]["customer_mobile"], "2222222222")
        self.assertNotIn("token-two", str(result))
        self.assertNotIn("2222222222", str(result))

    def test_session_sheet_is_cached_across_runs(self):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get", return_value=self.sheet) as get, \
                mock.patch.object(self.http, "post", return_value=self.quote):
            first = self.script["run"](self.params)
            second = self.script["run"](self.params)
        self.assertEqual(first["status"], "success")
        self.assertEqual(second["status"], "success")
        self.assertEqual(get.call_count, 1)

    def test_optional_vehicle_filters(self):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get", return_value=self.sheet), \
                mock.patch.object(self.http, "post", return_value=self.quote):
            result = self.script["run"]({**self.params, "vehicle_type": "Tata Ace"})
        self.assertEqual(result["fare_count"], 1)
        self.assertEqual(result["fares"][0]["vehicle_id"], 1)

    def test_access_rejection_does_not_try_another_session(self):
        for status in (401, 403, 429):
            with self.subTest(status=status), \
                    mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(self.http, "get", return_value=self.sheet), \
                    mock.patch.object(self.http, "post", return_value=Response(status)) as post:
                result = self.script["run"](self.params)
                self.assertEqual(result["http_status"], status)
                self.assertEqual(post.call_count, 1)
                self.assertNotIn("token-one", str(result))

    def test_invalid_coordinate_does_not_fetch_sheet(self):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get") as get:
            with self.assertRaises(ValueError):
                self.script["run"]({**self.params, "from_lat": float("nan")})
        get.assert_not_called()

    def test_saved_artifact_has_provenance_without_credentials(self):
        saved = []
        globals_for_main = self.script["main"].__globals__
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get", return_value=self.sheet), \
                mock.patch.object(self.http, "post", return_value=self.quote), \
                mock.patch.dict(globals_for_main, {
                    "mcp_params": lambda: self.params, "mcp_save": saved.append,
                }):
            self.script["main"]()
        self.assertEqual(saved[0]["records_written"], 2)
        artifact = Path(saved[0]["artifacts"][0])
        data = json.loads(artifact.read_text(encoding="utf-8"))
        self.assertEqual(data["fare_count"], 2)
        self.assertIn("source_fetched_at", data)
        for secret in ("token-one", "token-two", "1111111111", "2222222222"):
            self.assertNotIn(secret, artifact.read_text(encoding="utf-8"))

    def test_sheet_requires_valid_sessions(self):
        bad_sheet = Response(200, text="TOKEN,date\ninvalid,2026-09-28\n")
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(self.http, "get", return_value=bad_sheet):
            with self.assertRaises(RuntimeError):
                self.script["load_sessions"]()


if __name__ == "__main__":
    unittest.main()
