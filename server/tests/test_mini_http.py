import http.client
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.cookies import SimpleCookie
from pathlib import Path
from select import select
from threading import Event, Thread
from urllib.parse import urlencode

from server.http import create_server
from server.runtime import RuntimeConfig


DEMO_SESSION = "/api/mini/demo-session"
HOST_SESSION = "/api/mini/host-session"
WECHAT_SESSION = "/api/mini/wechat-session"
BRIDGE_TOKEN = "local-test-bridge-token-" + "0" * 24
APP_ID = "wx" + "01" * 8
OTHER_APP_ID = "wx" + "ab" * 8
APP_SECRET = "synthetic-app-secret-for-tests"
OPEN_ID = "o1AbCdEfGhIjKlMnOpQrStUvWxYz"
OTHER_OPEN_ID = "o2AbCdEfGhIjKlMnOpQrStUvWxYz"
SCHOOL_GATEWAY_HOST = "campus-ev-school.internal"
DEMO_RESUME_SECONDS = 30 * 24 * 60 * 60


class Clock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now


class LocalAPI:
    def __init__(self, service):
        self.service = service
        self.port = service.server_port

    def request(self, method, path, body=None, token=None, headers=None):
        request_headers = {}
        encoded_body = None
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            encoded_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        request_headers.update(headers or {})

        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request(method, path, body=encoded_body, headers=request_headers)
            response = client.getresponse()
            payload = response.read()
            if response.headers.get_content_type() == "application/json":
                payload = json.loads(payload)
            return response.status, payload, response.headers


class MiniHTTPTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "charging.sqlite3"
        self.clock = Clock()

    @contextmanager
    def server(self, config=None, code2session=None, *, db_path=None):
        config = config if config is not None else RuntimeConfig()
        with create_server(
            self.db_path if db_path is None else db_path,
            port=0, config=config, code2session=code2session, clock=self.clock,
        ) as service:
            thread = Thread(target=service.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                yield LocalAPI(service)
            finally:
                service.shutdown()
                thread.join(timeout=5)

    @contextmanager
    def post_headers(self, api, path, content_lengths, headers=None):
        with closing(http.client.HTTPConnection("127.0.0.1", api.port, timeout=2)) as client:
            client.putrequest("POST", path)
            client.putheader("Content-Type", "application/json")
            for length in content_lengths:
                client.putheader("Content-Length", str(length))
            for name, value in (headers or {}).items():
                client.putheader(name, value)
            client.endheaders()
            yield client

    def get_success(self, api, method, path, body=None, token=None, headers=None):
        status, payload, _ = api.request(method, path, body, token, headers)
        self.assertIn(status, range(200, 300), payload)
        self.assertIsInstance(payload, dict)
        return payload

    def assert_rejected(self, response, *, status=None, code=None):
        actual_status, payload, _ = response
        if status is None:
            self.assertIn(actual_status, range(400, 500), payload)
        else:
            self.assertEqual(actual_status, status, payload)
        self.assertIsInstance(payload, dict)
        self.assertTrue(payload["error"]["message"])
        if code is not None:
            self.assertEqual(payload["error"]["code"], code)
        else:
            self.assertTrue(payload["error"]["code"])

    def demo_session(self, api, persona, token=None, *, resume_token=None):
        body = {"persona": persona}
        if resume_token is not None:
            body["resumeToken"] = resume_token
        return self.session(api, DEMO_SESSION, body, persona, token)

    def session(self, api, path, body, persona, token=None):
        status, payload, headers = api.request("POST", path, body, token=token)
        self.assertIn(status, range(200, 300), payload)
        self.assertEqual(payload["persona"], persona)
        self.assertIsInstance(payload["token"], str)
        self.assertTrue(payload["token"])
        self.assertIs(type(payload["expiresIn"]), int)
        self.assertGreater(payload["expiresIn"], 0)
        self.assertIsNone(headers.get("Set-Cookie"))
        if path == DEMO_SESSION:
            self.assertIsInstance(payload["resumeToken"], str)
            self.assertTrue(payload["resumeToken"])
            self.assertNotEqual(payload["resumeToken"], payload["token"])
        else:
            self.assertEqual(set(payload), {"token", "persona", "expiresIn"})
        return payload

    def available_connector(self, api, token):
        stations = self.get_success(api, "GET", "/api/stations", token=token)
        self.assertEqual(stations["capabilities"], {"deviceConnected": True, "canStart": True, "canStop": True})
        return next(
            connector["id"]
            for station in stations["stations"]
            for connector in station["connectors"]
            if connector["status"] == "available"
        )

    def quote(self, api, connector_id, token):
        query = urlencode({"connectorId": connector_id})
        return self.get_success(api, "GET", f"/api/quote?{query}", token=token)

    def start_order(self, api, connector_id, token, key="new-order"):
        return self.get_success(
            api, "POST", "/api/orders", {"connectorId": connector_id}, token,
            {"Idempotency-Key": key},
        )

    def test_native_demo_session_can_start_and_stop_but_not_operate(self):
        with self.server() as api:
            visitor = self.demo_session(api, "visitor")["token"]
            connector = self.available_connector(api, visitor)
            quote = self.quote(api, connector, visitor)
            self.assertEqual((quote["persona"], quote["mode"], quote["payableFen"]), ("visitor", "free", 0))
            order = self.start_order(api, connector, visitor)
            self.assertEqual(order["status"], "charging")
            self.assertIsNone(order["energyWh"])
            self.assertEqual(order["ruleVersion"], quote["ruleVersion"])
            order_path = f"/api/orders/{order['id']}"
            completed = self.get_success(
                api, "POST", f"{order_path}/stop", {}, visitor, {"Idempotency-Key": "stop-order"},
            )
            self.assertEqual((completed["status"], completed["payableFen"]), ("completed", 0))
            self.assertEqual(self.get_success(api, "GET", order_path, token=visitor), completed)
            for path in ("/api/admin/overview", "/api/admin/tariff-preview"):
                self.assert_rejected(api.request("GET", path, token=visitor))
            self.assert_rejected(api.request("POST", DEMO_SESSION, {"persona": "operator"}))

    def test_devtools_same_site_cors_headers_are_accepted_only_for_native_requests(self):
        referer = f"https://servicewechat.com/{APP_ID}/devtools/page-frame.html"
        devtools = {"Referer": referer, "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"}
        login = {"persona": "campus"}
        with self.server(RuntimeConfig(app_id=APP_ID)) as api:
            rejected_headers = {
                "missing Referer": {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors"},
                "untrusted Referer": {**devtools, "Referer": "https://example.test/page-frame.html"},
                "wrong AppID": {**devtools, "Referer": referer.replace(APP_ID, OTHER_APP_ID)},
                "external Origin": {**devtools, "Origin": "https://example.test"},
                "missing Fetch Mode": {"Referer": referer, "Sec-Fetch-Site": "same-site"},
                "wrong Fetch Mode": {**devtools, "Sec-Fetch-Mode": "navigate"},
            }
            for name, headers in rejected_headers.items():
                with self.subTest(name=name):
                    self.assert_rejected(api.request("POST", DEMO_SESSION, login, headers=headers), status=403)

            cookie_login = api.request("POST", "/api/demo/session", login, headers=devtools)
            self.assert_rejected(cookie_login, status=403)
            self.assertIsNone(cookie_login[2].get("Set-Cookie"))

            status, _, response_headers = api.request("POST", "/api/demo/session", login)
            self.assertIn(status, range(200, 300))
            cookies = SimpleCookie(response_headers.get("Set-Cookie"))
            cookie_header = "; ".join(cookie.OutputString(attrs=[]) for cookie in cookies.values())
            self.assertTrue(cookie_header)
            order_body = {"connectorId": "A-01"}
            start_headers = {**devtools, "Idempotency-Key": "devtools-start"}
            self.assert_rejected(
                api.request("POST", "/api/orders", order_body, headers={**start_headers, "Cookie": cookie_header}),
                status=403,
            )

            session = self.get_success(api, "POST", DEMO_SESSION, login, headers=devtools)
            self.assertEqual(session["persona"], "campus")
            token = session["token"]
            self.assert_rejected(
                api.request(
                    "POST", "/api/orders", order_body, token,
                    {**rejected_headers["untrusted Referer"], "Idempotency-Key": "devtools-start"},
                ), status=403,
            )
            order = self.get_success(api, "POST", "/api/orders", order_body, token, start_headers)
            self.assertEqual(order["status"], "charging")
            stopped = self.get_success(
                api, "POST", f"/api/orders/{order['id']}/stop", {}, token,
                {**devtools, "Idempotency-Key": "devtools-stop"},
            )
            self.assertEqual(stopped["status"], "completed")

        with self.server() as default_demo:
            session = self.get_success(default_demo, "POST", DEMO_SESSION, login, headers=devtools)
            self.assertEqual(session["persona"], "campus")

    def test_demo_renewal_switches_role_without_sharing_orders_across_devices(self):
        with self.server() as api:
            campus = self.demo_session(api, "campus")["token"]
            connector = self.available_connector(api, campus)
            order = self.start_order(api, connector, campus)
            order_path = f"/api/orders/{order['id']}"

            another_campus = self.demo_session(api, "campus")["token"]
            self.assertEqual(self.get_success(api, "GET", "/api/orders", token=another_campus)["orders"], [])
            self.assert_rejected(api.request("GET", order_path, token=another_campus))
            self.assert_rejected(api.request(
                "POST", "/api/orders", {"connectorId": connector}, another_campus,
                {"Idempotency-Key": "new-order"},
            ))
            self.assert_rejected(api.request(
                "POST", f"{order_path}/stop", {}, another_campus, {"Idempotency-Key": "other-device-stop"},
            ))

            renewed = self.demo_session(api, "campus", campus)["token"]
            self.assertEqual(self.get_success(api, "GET", order_path, token=renewed)["id"], order["id"])
            staff = self.demo_session(api, "staff", renewed)["token"]
            self.assertEqual(self.quote(api, connector, staff)["persona"], "staff")
            self.assertEqual(self.get_success(api, "GET", "/api/orders", token=staff)["orders"], [])
            self.assert_rejected(api.request("GET", order_path, token=staff))
            restored = self.demo_session(api, "campus", staff)["token"]
            self.assertEqual(self.get_success(api, "GET", order_path, token=restored)["status"], "charging")

    def test_invalid_or_expired_bearer_does_not_fall_back_to_valid_web_cookie(self):
        with self.server() as api:
            status, _, headers = api.request("POST", "/api/demo/session", {"persona": "campus"})
            self.assertIn(status, range(200, 300))
            cookies = SimpleCookie(headers.get("Set-Cookie"))
            cookie_headers = {"Cookie": "; ".join(cookie.OutputString(attrs=[]) for cookie in cookies.values())}
            self.assertTrue(cookies)

            session = self.demo_session(api, "campus")
            connector = self.available_connector(api, session["token"])
            web_order = self.get_success(
                api, "POST", "/api/orders", {"connectorId": connector},
                headers={**cookie_headers, "Idempotency-Key": "web-order"},
            )
            web_orders = self.get_success(api, "GET", "/api/orders", headers=cookie_headers)["orders"]
            self.assertEqual([order["id"] for order in web_orders], [web_order["id"]])
            mini_orders = self.get_success(
                api, "GET", "/api/orders", token=session["token"], headers=cookie_headers,
            )["orders"]
            self.assertEqual(mini_orders, [])

            self.assert_rejected(
                api.request("GET", "/api/orders", token="invalid", headers=cookie_headers), status=401,
            )
            self.assert_rejected(
                api.request("GET", "/api/orders", headers={**cookie_headers, "Authorization": "Basic invalid"}),
                status=401,
            )
            self.clock.now += session["expiresIn"] + 1
            self.assert_rejected(
                api.request("GET", "/api/orders", token=session["token"], headers=cookie_headers), status=401,
            )
            self.assert_rejected(
                api.request("POST", DEMO_SESSION, {"persona": "campus"}, token=session["token"]), status=401,
            )

    def test_cold_start_with_only_resume_token_can_complete_and_release_the_original_order(self):
        config = RuntimeConfig(ttl_seconds=15 * 60)
        with self.server(config) as api:
            session = self.demo_session(api, "campus")
            resume_token = session["resumeToken"]
            connector = self.available_connector(api, session["token"])
            self.assertEqual(connector, "A-01")
            order = self.start_order(api, connector, session["token"])
            order_path = f"/api/orders/{order['id']}"
            self.clock.now += 15 * 60 + 1
            self.assert_rejected(api.request("GET", order_path, token=session["token"]), status=401)

        with self.server(config) as restarted:
            recovered = self.demo_session(restarted, "campus", resume_token=resume_token)
            active = self.get_success(restarted, "GET", order_path, token=recovered["token"])
            self.assertEqual((active["id"], active["status"]), (order["id"], "charging"))
            stations = self.get_success(restarted, "GET", "/api/stations", token=recovered["token"])
            self.assertIn(
                (connector, "busy"),
                [(item["id"], item["status"]) for site in stations["stations"] for item in site["connectors"]],
            )
            completed = self.get_success(
                restarted, "POST", f"{order_path}/stop", {}, recovered["token"],
                {"Idempotency-Key": "cold-start-stop"},
            )
            self.assertEqual((completed["status"], completed["payableFen"]), ("completed", 0))
            self.assertEqual(self.available_connector(restarted, recovered["token"]), connector)

    def test_resume_token_is_only_for_demo_recovery_and_expires_after_thirty_days(self):
        with self.server() as api:
            session = self.demo_session(api, "campus")
            resume_token = session["resumeToken"]
            self.assert_rejected(api.request("GET", "/api/orders", token=resume_token), status=401)

            for invalid in ("invalid", session["token"], 123, None):
                body = {"persona": "campus", "resumeToken": invalid}
                self.assert_rejected(api.request("POST", DEMO_SESSION, body), status=401, code="invalid_demo_resume")

            self.demo_session(api, "campus", session["token"], resume_token=resume_token)
            other_device = self.demo_session(api, "campus")
            body = {"persona": "campus", "resumeToken": resume_token}
            self.assert_rejected(
                api.request("POST", DEMO_SESSION, body, other_device["token"]), status=401, code="invalid_demo_resume",
            )

            self.clock.now += DEMO_RESUME_SECONDS - 1
            self.assert_rejected(api.request("POST", DEMO_SESSION, body, session["token"]), status=401)
            self.demo_session(api, "campus", resume_token=resume_token)
            self.clock.now += 2
            self.assert_rejected(api.request("POST", DEMO_SESSION, body), status=401, code="invalid_demo_resume")

    def test_school_allows_read_only_requests_and_blocks_demo_and_device_actions(self):
        config = RuntimeConfig(mode="school", bridge_token=BRIDGE_TOKEN)
        with self.server(config) as api:
            school_session = self.session(
                api, HOST_SESSION, {"subject": "campus-user", "persona": "staff"}, "staff", BRIDGE_TOKEN,
            )
            token = school_session["token"]
            self.assertEqual(api.service.mini.driver(token).persona, "staff")
            for path in ("/", "/admin", "/style.css", "/api/admin/overview", "/api/admin/tariff-preview"):
                with self.subTest(path=path):
                    self.assert_rejected(api.request("GET", path, token=token))
            for path in ("/api/demo/session", DEMO_SESSION):
                with self.subTest(path=path):
                    self.assert_rejected(api.request("POST", path, {"persona": "campus"}))

            sample_order = "1" * 32
            for path in ("/api/stations", "/api/orders", f"/api/orders/{sample_order}"):
                self.assert_rejected(api.request("GET", path), status=401)
            stations = self.get_success(api, "GET", "/api/stations", token=token)
            self.assertEqual(stations, {
                "stations": [],
                "capabilities": {"deviceConnected": False, "canStart": False, "canStop": False},
            })
            self.assertEqual(self.get_success(api, "GET", "/api/orders", token=token), {"orders": []})
            self.assert_rejected(api.request("GET", f"/api/orders/{sample_order}", token=token), status=404)

            device_routes = (
                ("GET", "/api/quote?connectorId=A-01", None),
                ("POST", "/api/orders", {"connectorId": "A-01"}),
                ("POST", f"/api/orders/{sample_order}/stop", {}),
            )
            for method, path, body in device_routes:
                with self.subTest(method=method, path=path):
                    self.assert_rejected(
                        api.request(method, path, body, token, {"Idempotency-Key": "sample-command"}),
                        status=503, code="device_unavailable",
                    )

    def test_demo_rejects_school_identity_routes(self):
        with self.server() as api:
            self.assert_rejected(api.request("POST", HOST_SESSION, {"subject": "user-1", "persona": "staff"}))
            self.assert_rejected(api.request("POST", WECHAT_SESSION, {"code": "one"}))

    def test_school_gateway_accepts_driver_requests_and_keeps_host_exchange_private(self):
        with self.server() as demo:
            demo_session = self.demo_session(demo, "campus")
            self.assert_rejected(
                demo.request("GET", "/api/stations", headers={"Host": f"{SCHOOL_GATEWAY_HOST}:{demo.port}"}),
                status=403, code="invalid_host",
            )

        config = RuntimeConfig(mode="school", bridge_token=BRIDGE_TOKEN)
        school_db = self.db_path.with_name("school.sqlite3")
        with self.server(config, db_path=school_db) as school:
            gateway_headers = {"Host": f"{SCHOOL_GATEWAY_HOST}:{school.port}"}
            host_body = {"subject": "school-user", "persona": "staff"}
            session = self.session(school, HOST_SESSION, host_body, "staff", BRIDGE_TOKEN)
            stations = self.get_success(
                school, "GET", "/api/stations", token=session["token"], headers=gateway_headers,
            )
            self.assertFalse(stations["capabilities"]["deviceConnected"])
            self.assert_rejected(
                school.request("POST", HOST_SESSION, host_body, BRIDGE_TOKEN, gateway_headers), status=404,
            )
            demo_body = {"persona": "campus", "resumeToken": demo_session["resumeToken"]}
            self.assert_rejected(school.request("POST", DEMO_SESSION, demo_body), status=404)
            self.assert_rejected(school.request("POST", DEMO_SESSION, demo_body, headers=gateway_headers), status=404)

    def test_split_json_body_receives_complete_errors_without_a_second_read(self):
        config = RuntimeConfig(mode="school", app_id=APP_ID, bridge_token=BRIDGE_TOKEN)
        bridge_headers = {"Authorization": f"Bearer {BRIDGE_TOKEN}"}
        native_headers = {
            "Referer": f"https://servicewechat.com/{APP_ID}/devtools/page-frame.html",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
        }
        cases = (
            (DEMO_SESSION, {"persona": "campus"}, native_headers, 404, "not_found"),
            (
                HOST_SESSION, {"subject": "school-user", "persona": "staff"},
                {**bridge_headers, **native_headers}, 403, "invalid_origin",
            ),
            (HOST_SESSION, {"subject": "school-user", "persona": "operator"}, bridge_headers, 400, "invalid_persona"),
        )
        with self.server(config) as api:
            for path, data, headers, status, code in cases:
                with self.subTest(path=path, code=code):
                    body = json.dumps(data).encode("utf-8")
                    with self.post_headers(api, path, (len(body),), headers) as client:
                        readable, _, _ = select((client.sock,), (), (), 0.25)
                        self.assertFalse(readable, "The server responded or closed before the request body was sent")

                        client.send(body)
                        response = client.getresponse()
                        payload = json.loads(response.read())
                        self.assertEqual(response.headers.get_content_type(), "application/json")
                        self.assert_rejected((response.status, payload, response.headers), status=status, code=code)

    def test_early_rejection_does_not_wait_for_oversized_or_conflicting_lengths(self):
        with self.server(RuntimeConfig(mode="school")) as api:
            for lengths in ((4097,), (4, 5)):
                with self.subTest(content_lengths=lengths), self.post_headers(api, DEMO_SESSION, lengths) as client:
                    response = client.getresponse()
                    payload = json.loads(response.read())
                    self.assert_rejected((response.status, payload, response.headers), status=404, code="not_found")

    def test_school_without_bridge_or_wechat_config_fails_closed(self):
        with self.assertRaises(ValueError):
            RuntimeConfig(mode="school", bridge_token="a" * 31)
        with self.server(RuntimeConfig(mode="school")) as api:
            self.assert_rejected(
                api.request("POST", HOST_SESSION, {"subject": "user-1", "persona": "staff"}, token=BRIDGE_TOKEN),
                status=503, code="host_bridge_unconfigured",
            )
            self.assert_rejected(
                api.request("POST", WECHAT_SESSION, {"code": "one"}), status=503, code="wechat_unconfigured",
            )

    def test_wechat_codes_are_single_use_and_identity_uses_openid(self):
        config = RuntimeConfig(mode="school", app_id=APP_ID, app_secret=APP_SECRET)
        results = {"first-code": OPEN_ID, "next-code": OPEN_ID, "other-code": OTHER_OPEN_ID, "bad-openid": "bad id"}

        def exchange(code):
            return results.get(code)

        with self.server(config, code2session=exchange) as api:
            first = self.session(api, WECHAT_SESSION, {"code": "first-code"}, "visitor")
            again = self.session(api, WECHAT_SESSION, {"code": "next-code", "persona": "staff"}, "visitor")
            other = self.session(api, WECHAT_SESSION, {"code": "other-code"}, "visitor")
            first_driver = api.service.mini.driver(first["token"])
            self.assertEqual(api.service.mini.driver(again["token"]).subject, first_driver.subject)
            self.assertNotEqual(api.service.mini.driver(other["token"]).subject, first_driver.subject)
            for code in ("unknown-code", "bad-openid"):
                with self.subTest(code=code):
                    self.assert_rejected(api.request("POST", WECHAT_SESSION, {"code": code}), status=401)
            self.assert_rejected(api.request("POST", WECHAT_SESSION, {"code": ["first-code"]}), status=400)
            self.assert_rejected(
                api.request("POST", WECHAT_SESSION, {"code": "first-code"}),
                status=401, code="wechat_code_reused",
            )

        with self.server(config, code2session=exchange) as restarted:
            self.assertEqual(restarted.service.mini.driver(first["token"]).subject, first_driver.subject)
            self.assert_rejected(
                restarted.request("POST", WECHAT_SESSION, {"code": "first-code"}),
                status=401, code="wechat_code_reused",
            )

    def test_concurrent_wechat_code_exchange_can_issue_only_one_session(self):
        config = RuntimeConfig(mode="school", app_id=APP_ID, app_secret=APP_SECRET)
        exchange_started = Event()
        finish_exchange = Event()

        def exchange(code):
            exchange_started.set()
            finish_exchange.wait(timeout=6)
            return OPEN_ID

        body = {"code": "same-code"}
        with self.server(config, code2session=exchange) as api, ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(api.request, "POST", WECHAT_SESSION, body)
            try:
                self.assertTrue(exchange_started.wait(timeout=5))
                self.assert_rejected(
                    api.request("POST", WECHAT_SESSION, body), status=401, code="wechat_code_reused",
                )
            finally:
                finish_exchange.set()
            status, session, _ = first.result(timeout=5)
            self.assertIn(status, range(200, 300), session)
            self.assertEqual(session["persona"], "visitor")

    def test_host_role_changes_keep_subject_and_cannot_share_identity_with_wechat(self):
        config = RuntimeConfig(
            mode="school", bridge_token=BRIDGE_TOKEN, app_id=APP_ID, app_secret=APP_SECRET,
        )
        with self.server(config, code2session=lambda code: OPEN_ID) as api:
            host_body = {"subject": OPEN_ID, "persona": "visitor"}
            self.assert_rejected(api.request("POST", HOST_SESSION, host_body), status=401)
            self.assert_rejected(api.request("POST", HOST_SESSION, host_body, token="incorrect"), status=401)
            for bad_subject, bad_role in (("", "staff"), ([], "staff"), (OPEN_ID, "operator")):
                with self.subTest(subject=bad_subject, persona=bad_role):
                    self.assert_rejected(api.request(
                        "POST", HOST_SESSION, {"subject": bad_subject, "persona": bad_role}, token=BRIDGE_TOKEN,
                    ), status=400)

            visitor = self.session(api, HOST_SESSION, host_body, "visitor", BRIDGE_TOKEN)
            host_driver = api.service.mini.driver(visitor["token"])
            self.assert_rejected(api.request("POST", HOST_SESSION, host_body, token=visitor["token"]), status=401)
            self.clock.now += 5
            staff = self.session(api, HOST_SESSION, {**host_body, "persona": "staff"}, "staff", BRIDGE_TOKEN)
            self.assertEqual(api.service.mini.driver(staff["token"]).subject, host_driver.subject)
            self.clock.now += 5
            campus = self.session(api, HOST_SESSION, {**host_body, "persona": "campus"}, "campus", BRIDGE_TOKEN)
            self.assertEqual(api.service.mini.driver(campus["token"]).subject, host_driver.subject)
            self.clock.now += 5
            restored = self.session(api, HOST_SESSION, host_body, "visitor", BRIDGE_TOKEN)
            self.assertEqual(api.service.mini.driver(restored["token"]).subject, host_driver.subject)

            other = self.session(api, HOST_SESSION, {**host_body, "subject": OTHER_OPEN_ID}, "visitor", BRIDGE_TOKEN)
            self.assertNotEqual(api.service.mini.driver(other["token"]).subject, host_driver.subject)
            wechat = self.session(api, WECHAT_SESSION, {"code": "wechat-code"}, "visitor")
            self.assertNotEqual(api.service.mini.driver(wechat["token"]).subject, host_driver.subject)

    def test_school_native_referer_and_server_only_host_bridge(self):
        config = RuntimeConfig(mode="school", bridge_token=BRIDGE_TOKEN, app_id=APP_ID)
        with self.server(config, code2session=lambda code: OPEN_ID) as api:
            host_body = {"subject": "school-user", "persona": "staff"}
            origin_headers = (
                {"Origin": f"http://127.0.0.1:{api.port}"},
                {"Referer": f"https://servicewechat.com/{APP_ID}/devtools/page-frame.html"},
                {"Cookie": "local_test_browser=on"},
                {"Sec-Fetch-Site": "same-origin"},
                {
                    "Referer": f"https://servicewechat.com/{APP_ID}/devtools/page-frame.html",
                    "Sec-Fetch-Site": "same-site",
                    "Sec-Fetch-Mode": "cors",
                },
            )
            for headers in origin_headers:
                with self.subTest(headers=headers):
                    self.assert_rejected(
                        api.request("POST", HOST_SESSION, host_body, BRIDGE_TOKEN, headers), status=403,
                    )

            permitted_referer = f"https://servicewechat.com/{APP_ID}/devtools/page-frame.html"
            denied_referer = f"https://servicewechat.com/{OTHER_APP_ID}/devtools/page-frame.html"
            code_body = {"code": "wx-with-referer"}
            self.assert_rejected(
                api.request("POST", WECHAT_SESSION, code_body, headers={"Referer": denied_referer}), status=403,
            )
            self.assert_rejected(
                api.request(
                    "POST", WECHAT_SESSION, code_body,
                    headers={"Origin": "https://example.test", "Referer": permitted_referer},
                ), status=403,
            )
            wechat_headers = {"Origin": "https://servicewechat.com", "Referer": permitted_referer}
            self.assert_rejected(
                api.request(
                    "POST", WECHAT_SESSION, code_body, headers={**wechat_headers, "Referer": denied_referer},
                ), status=403,
            )
            session = self.get_success(
                api, "POST", WECHAT_SESSION, code_body, headers=wechat_headers,
            )
            self.assertEqual(session["persona"], "visitor")
            self.assert_rejected(
                api.request("GET", "/api/stations", token=session["token"], headers={"Referer": denied_referer}),
                status=403,
            )
            stations = self.get_success(
                api, "GET", "/api/stations", token=session["token"], headers=wechat_headers,
            )
            self.assertFalse(stations["capabilities"]["deviceConnected"])


if __name__ == "__main__":
    unittest.main()
