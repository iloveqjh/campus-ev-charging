"""Check environment config, legacy databases, and the WeChat HTTPS exchange."""

from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from server.mini import MiniSessions
from server.runtime import RuntimeConfig
from server.store import DomainError, Driver, Store


APP_ID = "wx" + "01" * 8
APP_SECRET = "synthetic-app-secret-for-tests"


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "ev.sqlite3"

    def test_legacy_demo_database_retains_secret_and_rejects_school_mode(self):
        original = Store(self.db)
        # An existing instance from the browser-only release has no mode marker.
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DELETE FROM settings WHERE key = 'runtime_mode'")
            db.commit()
        with self.assertRaisesRegex(ValueError, "运行模式"):
            Store(self.db, mode="school")
        self.assertEqual(Store(self.db).session_secret(), original.session_secret())

    def test_school_database_is_not_reusable_as_demo(self):
        school = Store(self.db, mode="school")
        self.assertIsNone(school.device)
        with self.assertRaisesRegex(ValueError, "运行模式"):
            Store(self.db)
        self.assertEqual(Store(self.db, mode="school").session_secret(), school.session_secret())

    def test_school_history_reads_existing_orders_by_owner_without_a_device(self):
        school = Store(self.db, mode="school")
        owner = Driver("staff", "mini-host:owner")
        other = Driver("staff", "mini-host:other")
        self.assertEqual(school.orders(owner), {"orders": []})
        self.assertEqual(school.stations(), {
            "stations": [],
            "capabilities": {"deviceConnected": False, "canStart": False, "canStop": False},
        })
        price = json.dumps({"payableFen": 15, "ruleVersion": "history-test"})
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                """INSERT INTO orders(id, driver_subject, connector_id, status, energy_wh, created_at, price_snapshot)
                   VALUES ('historical-order', ?, 'school-test-gun', 'completed', 250, ?, ?)""",
                (owner.subject, "2026-12-02T17:00:00+08:00", price),
            )
            db.commit()

        record = school.order(owner, "historical-order")
        self.assertEqual(record["energyWh"], 250)
        self.assertEqual(record["payableFen"], 15)
        self.assertEqual(school.orders(owner), {"orders": [record]})
        self.assertEqual(school.orders(other), {"orders": []})
        with self.assertRaises(DomainError) as unavailable:
            school.order(other, record["id"])
        self.assertEqual((unavailable.exception.status, unavailable.exception.code), (404, "order_not_found"))
        for operation, args in (
            (school.quote, (owner, "school-test-gun")),
            (school.start, (owner, "school-test-gun", "start-attempt")),
            (school.stop, (owner, record["id"], "stop-attempt")),
        ):
            with self.assertRaises(DomainError) as error:
                operation(*args)
            self.assertEqual((error.exception.status, error.exception.code), (503, "device_unavailable"))
        self.assertEqual(school.orders(owner), {"orders": [record]})

    def test_config_rejects_invalid_environment_without_echoing_secrets(self):
        with patch.dict("os.environ", {"EV_MODE": "school", "EV_HOST_BRIDGE_TOKEN": "short-secret"}, clear=True):
            with self.assertRaisesRegex(ValueError, "EV_HOST_BRIDGE_TOKEN") as error:
                RuntimeConfig.from_env()
            self.assertNotIn("short-secret", str(error.exception))


class WechatExchangeTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Store(Path(temp.name) / "school.sqlite3", mode="school")
        config = RuntimeConfig(mode="school", app_id=APP_ID, app_secret=APP_SECRET)
        self.sessions = MiniSessions(config, store.session_secret(), store)

    def test_https_exchange_sends_required_fields_and_returns_only_driver_session(self):
        upstream = {"openid": "synthetic-openid", "session_key": "synthetic-wechat-session-key"}
        with patch("server.mini.urlopen", return_value=BytesIO(json.dumps(upstream).encode())) as opened:
            session = self.sessions.wechat("one+use/code=")
        url, = opened.call_args.args
        self.assertEqual(opened.call_args.kwargs, {"timeout": 5})
        address = urlsplit(url)
        self.assertEqual(
            (address.scheme, address.netloc, address.path),
            ("https", "api.weixin.qq.com", "/sns/jscode2session"),
        )
        self.assertEqual(parse_qs(address.query), {
            "appid": [APP_ID],
            "secret": [APP_SECRET],
            "js_code": ["one+use/code="],
            "grant_type": ["authorization_code"],
        })
        self.assertEqual(set(session), {"token", "persona", "expiresIn"})
        self.assertEqual(self.sessions.driver(session["token"]).persona, "visitor")
        self.assertNotIn("synthetic-openid", self.sessions.driver(session["token"]).subject)

    def test_upstream_timeout_consumes_attempt_and_public_error_is_sanitized(self):
        with patch("server.mini.urlopen", side_effect=TimeoutError(APP_SECRET)) as opened:
            with self.assertRaises(DomainError) as timeout_error:
                self.sessions.wechat("missing-result")
            with self.assertRaises(DomainError) as replay_error:
                self.sessions.wechat("missing-result")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual((timeout_error.exception.status, timeout_error.exception.code), (503, "wechat_unavailable"))
        self.assertNotIn(APP_SECRET, timeout_error.exception.message)
        self.assertEqual((replay_error.exception.status, replay_error.exception.code), (401, "wechat_code_reused"))

    def test_provider_invalid_code_is_reported_as_unauthorized(self):
        with patch("server.mini.urlopen", return_value=BytesIO(b'{"errcode":40029}')):
            with self.assertRaises(DomainError) as error:
                self.sessions.wechat("invalid-code")
        self.assertEqual((error.exception.status, error.exception.code), (401, "invalid_wechat_code"))


if __name__ == "__main__":
    unittest.main()
