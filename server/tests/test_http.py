import http.client
import json
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlencode, urlsplit


PROJECT = Path(__file__).resolve().parents[2]


class ChargingHTTPTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.cookies = {}
        self.server = None
        self.addCleanup(self.stop_server)
        self.start_server()

    def start_server(self):
        log_path = self.scratch / "server.log"
        with log_path.open("wb") as log:
            self.server = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    str(PROJECT / "run.py"),
                    "--port",
                    "0",
                    "--db",
                    str(self.scratch / "charging.sqlite3"),
                ],
                cwd=PROJECT,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            output = log_path.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"http://127\.0\.0\.1:(\d+)", output)
            if match:
                self.port = int(match.group(1))
                self.origin = f"http://127.0.0.1:{self.port}"
                return
            if self.server.poll() is not None:
                break
            time.sleep(0.025)
        self.stop_server()
        self.fail(f"Local service did not start:\n{output}")

    def stop_server(self):
        if self.server is None:
            return
        if self.server.poll() is None:
            self.server.terminate()
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=5)

    def request(self, method, path, body=None, headers=None):
        request_headers = {}
        sent_cookies = []
        request_path = urlsplit(path).path
        for cookie in self.cookies.values():
            cookie_path = cookie["path"] or "/"
            if request_path == cookie_path or request_path.startswith(cookie_path.rstrip("/") + "/"):
                sent_cookies.append(f"{cookie.key}={cookie.coded_value}")
        if sent_cookies:
            request_headers["Cookie"] = "; ".join(sent_cookies)
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})

        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request(method, path, None if body is None else json.dumps(body), request_headers)
            response = client.getresponse()
            return response.status, response.headers, response.read()

    def json_request(self, method, path, body=None, headers=None):
        status, response_headers, payload = self.request(method, path, body, headers)
        self.assertEqual(response_headers.get_content_type(), "application/json", payload)
        return status, response_headers, json.loads(payload)

    def assert_success(self, status, payload):
        self.assertIn(status, range(200, 300), payload)

    def assert_client_error(self, status, payload):
        self.assertIn(status, range(400, 500), payload)
        self.assertIsInstance(payload["error"]["code"], str)
        self.assertIsInstance(payload["error"]["message"], str)
        self.assertTrue(payload["error"]["code"])
        self.assertTrue(payload["error"]["message"])

    def sign_in(self, persona):
        status, headers, payload = self.json_request(
            "POST", "/api/demo/session", {"persona": persona},
            {"Origin": self.origin, "Sec-Fetch-Site": "same-origin"},
        )
        self.assert_success(status, payload)
        cookies = SimpleCookie()
        for value in headers.get_all("Set-Cookie", []):
            cookies.load(value)
        self.assertTrue(cookies)
        for name, cookie in cookies.items():
            self.assertTrue(cookie["httponly"])
            self.cookies[name] = cookie

    def connector_statuses(self):
        status, _, payload = self.json_request("GET", "/api/stations")
        self.assert_success(status, payload)
        return {
            connector["id"]: connector["status"]
            for station in payload["stations"]
            for connector in station["connectors"]
        }

    def available_connector(self):
        return next(
            connector_id
            for connector_id, status in self.connector_statuses().items()
            if status == "available"
        )

    def overview(self):
        status, _, payload = self.json_request("GET", "/api/admin/overview")
        self.assert_success(status, payload)
        return payload

    def assert_timestamp(self, value):
        self.assertIsNotNone(datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset())

    def test_stations_and_free_quotes_follow_driver_session(self):
        self.sign_in("campus")
        connectors = self.connector_statuses()
        self.assertIn("available", connectors.values())
        self.assertIn("offline", connectors.values())
        connector_id = self.available_connector()
        query = urlencode({"connectorId": connector_id})

        for persona in ("campus", "staff", "visitor"):
            with self.subTest(persona=persona):
                self.sign_in(persona)
                status, _, quote = self.json_request("GET", f"/api/quote?{query}")
                self.assert_success(status, quote)
                self.assertEqual(quote["connectorId"], connector_id)
                self.assertEqual(quote["persona"], persona)
                self.assertEqual(quote["mode"], "free")
                self.assertIs(type(quote["payableFen"]), int)
                self.assertEqual(quote["payableFen"], 0)
                self.assertTrue(quote["ruleVersion"])

    def test_start_stop_retries_and_independent_device_events(self):
        self.sign_in("campus")
        connector_id = self.available_connector()
        query = urlencode({"connectorId": connector_id})
        status, _, quote = self.json_request("GET", f"/api/quote?{query}")
        self.assert_success(status, quote)
        self.sign_in("operator")

        start_headers = {"Idempotency-Key": "start-order-1", "Origin": self.origin}
        order_request = {"connectorId": connector_id}
        status, _, error = self.json_request("POST", "/api/orders", order_request)
        self.assert_client_error(status, error)
        status, _, order = self.json_request("POST", "/api/orders", order_request, start_headers)
        self.assert_success(status, order)
        self.assertEqual(order["status"], "charging")
        self.assertEqual(order["connectorId"], connector_id)
        self.assertEqual(order["ruleVersion"], quote["ruleVersion"])
        self.assertIsNone(order["energyWh"])
        self.assert_timestamp(order["createdAt"])
        self.assertEqual(self.connector_statuses()[connector_id], "busy")

        overview_after_start = self.overview()
        self.assertIsNone(overview_after_start["orders"][0]["energyWh"])
        events_after_start = overview_after_start["events"]
        status, _, replay = self.json_request("POST", "/api/orders", order_request, start_headers)
        self.assert_success(status, replay)
        self.assertEqual(replay["id"], order["id"])
        self.assertEqual(self.overview()["events"], events_after_start)

        order_path = f"/api/orders/{order['id']}"
        stop_headers = {"Idempotency-Key": "stop-order-1", "Origin": self.origin}
        status, _, stopped = self.json_request("POST", f"{order_path}/stop", {}, stop_headers)
        self.assert_success(status, stopped)
        self.assertEqual(stopped["id"], order["id"])
        self.assertEqual(stopped["status"], "completed")
        self.assertIs(type(stopped["payableFen"]), int)
        self.assertEqual(stopped["payableFen"], 0)
        self.assertIs(type(stopped["energyWh"]), int)
        self.assertGreaterEqual(stopped["energyWh"], 0)
        self.assertEqual(self.connector_statuses()[connector_id], "available")

        overview_after_stop = self.overview()
        status, _, replay = self.json_request("POST", f"{order_path}/stop", {}, stop_headers)
        self.assert_success(status, replay)
        self.assertEqual(replay["id"], order["id"])
        self.assertEqual(self.overview(), overview_after_stop)
        self.assertEqual([record["id"] for record in overview_after_stop["orders"]], [order["id"]])
        self.assertEqual(overview_after_stop["orders"][0]["energyWh"], stopped["energyWh"])
        order_events = [
            event for event in overview_after_stop["events"] if event["orderId"] == order["id"]
        ]
        self.assertGreaterEqual(len(order_events), 4)
        for event in order_events:
            self.assertTrue(event["kind"])
            self.assert_timestamp(event["at"])

        status, _, detail = self.json_request("GET", order_path)
        self.assert_success(status, detail)
        self.assertEqual(detail["status"], "completed")
        self.assertEqual(detail["energyWh"], stopped["energyWh"])
        status, _, listing = self.json_request("GET", "/api/orders")
        self.assert_success(status, listing)
        self.assertEqual([record["id"] for record in listing["orders"]], [order["id"]])

    def test_operator_and_driver_cookies_coexist_with_order_isolation(self):
        status, _, error = self.json_request("GET", "/api/admin/overview")
        self.assert_client_error(status, error)
        self.sign_in("operator")
        self.assertEqual(self.overview()["orders"], [])
        status, _, error = self.json_request("GET", "/api/orders")
        self.assert_client_error(status, error)

        operator_names = set(self.cookies)
        self.sign_in("campus")
        driver_names = self.cookies.keys() - operator_names
        self.assertTrue(driver_names)
        connector_id = self.available_connector()
        status, _, order = self.json_request(
            "POST", "/api/orders", {"connectorId": connector_id}, {"Idempotency-Key": "owner-start"}
        )
        self.assert_success(status, order)
        self.assertEqual(self.overview()["orders"][0]["id"], order["id"])

        operator_cookies = {name: self.cookies.pop(name) for name in operator_names}
        status, _, error = self.json_request("GET", "/api/admin/overview")
        self.assert_client_error(status, error)
        self.cookies.update(operator_cookies)
        self.sign_in("visitor")

        status, _, listing = self.json_request("GET", "/api/orders")
        self.assert_success(status, listing)
        self.assertEqual(listing["orders"], [])
        order_path = f"/api/orders/{order['id']}"
        status, _, error = self.json_request("GET", order_path)
        self.assert_client_error(status, error)
        status, _, error = self.json_request(
            "POST", f"{order_path}/stop", {}, {"Idempotency-Key": "unauthorized-stop"}
        )
        self.assert_client_error(status, error)
        self.assertEqual(self.overview()["orders"][0]["status"], "charging")

        self.sign_in("campus")
        status, _, detail = self.json_request("GET", order_path)
        self.assert_success(status, detail)
        self.assertEqual(detail["id"], order["id"])

    def test_separate_driver_sessions_of_same_persona_do_not_share_orders(self):
        self.sign_in("campus")
        connector_id = self.available_connector()
        status, _, order = self.json_request(
            "POST", "/api/orders", {"connectorId": connector_id}, {"Idempotency-Key": "shared-key"}
        )
        self.assert_success(status, order)
        owner_cookies = self.cookies

        self.cookies = {}
        self.sign_in("campus")
        status, _, listing = self.json_request("GET", "/api/orders")
        self.assert_success(status, listing)
        self.assertEqual(listing["orders"], [])

        status, _, error = self.json_request(
            "POST", "/api/orders", {"connectorId": connector_id}, {"Idempotency-Key": "shared-key"}
        )
        self.assert_client_error(status, error)

        order_path = f"/api/orders/{order['id']}"
        status, _, error = self.json_request("GET", order_path)
        self.assert_client_error(status, error)
        status, _, error = self.json_request(
            "POST", f"{order_path}/stop", {}, {"Idempotency-Key": "other-driver-stop"}
        )
        self.assert_client_error(status, error)

        self.cookies = owner_cookies
        status, _, detail = self.json_request("GET", order_path)
        self.assert_success(status, detail)
        self.assertEqual(detail["status"], "charging")

    def test_configured_database_keeps_open_order_after_restart(self):
        self.sign_in("staff")
        connector_id = self.available_connector()
        order_request = {"connectorId": connector_id}
        start_headers = {"Idempotency-Key": "restart-order"}
        status, _, order = self.json_request("POST", "/api/orders", order_request, start_headers)
        self.assert_success(status, order)
        self.assertTrue((self.scratch / "charging.sqlite3").is_file())

        self.stop_server()
        self.start_server()

        self.assertEqual(self.connector_statuses()[connector_id], "busy")
        status, _, detail = self.json_request("GET", f"/api/orders/{order['id']}")
        self.assert_success(status, detail)
        self.assertEqual(detail["id"], order["id"])
        self.assertIsNone(detail["energyWh"])
        status, _, replay = self.json_request("POST", "/api/orders", order_request, start_headers)
        self.assert_success(status, replay)
        self.assertEqual(replay["id"], order["id"])
        self.assertEqual(replay["status"], "charging")
        self.assertEqual(replay["ruleVersion"], order["ruleVersion"])
        self.assertIsNone(replay["energyWh"])

    def test_operator_tariff_preview_leaves_driver_orders_free(self):
        preview_path = "/api/admin/tariff-preview"
        self.sign_in("campus")
        status, _, error = self.json_request("GET", preview_path)
        self.assert_client_error(status, error)

        self.sign_in("operator")
        status, _, preview = self.json_request("GET", preview_path)
        self.assert_success(status, preview)
        self.assertTrue(preview["ruleVersion"])
        self.assertTrue(preview["sample"])
        rows = preview["rows"]
        self.assertCountEqual([row["persona"] for row in rows], ["campus", "staff", "visitor"])
        self.assertEqual(len({row["energyWh"] for row in rows}), 1)
        for row in rows:
            for field in ("energyWh", "electricityFen", "serviceFen", "totalFen"):
                self.assertIs(type(row[field]), int)
            self.assertGreater(row["energyWh"], 0)
            self.assertGreater(row["totalFen"], 0)
            self.assertEqual(row["totalFen"], row["electricityFen"] + row["serviceFen"])
        self.assertEqual(self.overview()["orders"], [])

        connector_id = self.available_connector()
        query = urlencode({"connectorId": connector_id})
        status, _, quote = self.json_request("GET", f"/api/quote?{query}")
        self.assert_success(status, quote)
        self.assertEqual((quote["mode"], quote["payableFen"]), ("free", 0))
        status, _, order = self.json_request(
            "POST", "/api/orders", {"connectorId": connector_id}, {"Idempotency-Key": "preview-isolation"}
        )
        self.assert_success(status, order)
        self.assertEqual(order["payableFen"], 0)
        self.assertEqual(order["ruleVersion"], quote["ruleVersion"])

    def test_nonlocal_hosts_and_cross_site_writes_are_rejected(self):
        bad_host = {"Host": f"localhost.example.test:{self.port}"}
        status, _, error = self.json_request("GET", "/api/stations", headers=bad_host)
        self.assert_client_error(status, error)

        status, _, error = self.json_request(
            "POST", "/api/demo/session", {"persona": "operator"}, {"Origin": "https://example.test"}
        )
        self.assert_client_error(status, error)

        self.sign_in("campus")
        connector_id = self.available_connector()
        rejected_headers = (
            {"Origin": "https://example.test"},
            {"Origin": f"http://localhost:{self.port}"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        )
        for headers in rejected_headers:
            with self.subTest(headers=headers):
                status, _, error = self.json_request(
                    "POST",
                    "/api/orders",
                    {"connectorId": connector_id},
                    {"Idempotency-Key": "cross-site-order", **headers},
                )
                self.assert_client_error(status, error)
        status, _, listing = self.json_request("GET", "/api/orders")
        self.assert_success(status, listing)
        self.assertEqual(listing["orders"], [])

    def test_static_requests_cannot_read_project_files(self):
        for path in ("/CONTRACT.md", "/run.py", "/../CONTRACT.md", "/%2e%2e/CONTRACT.md"):
            with self.subTest(path=path):
                status, _, payload = self.request("GET", path)
                self.assertIn(status, range(400, 500), payload)


if __name__ == "__main__":
    unittest.main()
