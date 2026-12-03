"""Exercise the local public HTTP entry points against a fresh disposable database."""

import json
import os
import socket
import subprocess
import sys
import time
import unittest
from contextlib import contextmanager
from http.cookiejar import CookieJar
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


PROJECT = Path(__file__).resolve().parents[1]
REPLAY_PATH = "/api/admin/demo/device-event"


class Client:
    def __init__(self, base):
        self.base = base
        self.http = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(self, path, payload=None, *, key=None, token=None, expected=(200, 201, 202, 204)):
        headers = {"Accept": "application/json"}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers.update({"Content-Type": "application/json", "Origin": self.base})
        if key is not None:
            headers["Idempotency-Key"] = key
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(self.base + path, data=data, headers=headers)
        try:
            response = self.http.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read().decode()
            if response.status not in expected:
                raise AssertionError(f"{request.method} {path}: HTTP {response.status}: {raw[:400]}")
            return json.loads(raw) if raw else None

    def login(self, persona):
        self.request("/api/demo/session", {"persona": persona})


@contextmanager
def run_service(db_path, port, *, delayed=False, mode="demo"):
    base = f"http://127.0.0.1:{port}"
    args = [sys.executable, "-B", "-X", "utf8", str(PROJECT / "run.py"), "--db", str(db_path), "--port", str(port)]
    if delayed:
        args.extend(("--demo-device", "delayed"))
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("EV_")}
    env["EV_MODE"] = mode
    proc = subprocess.Popen(
        args, cwd=PROJECT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Server exited: {proc.stderr.read()}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.2):
                    break
            except OSError:
                time.sleep(.08)
        else:
            raise TimeoutError("Server did not start")
        yield base
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stderr.close()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def connectors(stations):
    return {gun["id"]: gun for station in stations for gun in station["connectors"]}


def wait_order(client, path, status):
    deadline = time.monotonic() + 6
    while True:
        order = client.request(path)
        if order["status"] == status:
            return order
        if time.monotonic() > deadline:
            raise AssertionError(f"{path}: expected {status}, got {order['status']}")
        time.sleep(.1)


class ChargingSmoke(unittest.TestCase):
    def test_driver_operator_and_restart(self):
        with TemporaryDirectory(prefix="campus-ev-smoke-") as temp:
            db, port = Path(temp) / "smoke.db", free_port()
            with run_service(db, port) as base:
                driver, visitor, colleague = Client(base), Client(base), Client(base)
                driver.login("staff")
                visitor.login("visitor")
                colleague.login("staff")
                driver.request("/api/admin/overview", expected=(401, 403))
                guns = connectors(driver.request("/api/stations")["stations"])
                self.assertIn("offline", [gun["status"] for gun in guns.values()])
                gun_id = next(gun["id"] for gun in guns.values() if gun["status"] == "available")
                offer = driver.request("/api/quote?" + urlencode({"connectorId": gun_id}))
                self.assertEqual((offer["persona"], offer["mode"], offer["payableFen"]),
                                 ("staff", "free", 0))
                start = {"connectorId": gun_id}
                first = driver.request("/api/orders", start, key="smoke-driver-start")
                order_id = first["id"]
                path = "/api/orders/" + quote(order_id, safe="")
                self.assertIsNone(wait_order(driver, path, "charging")["energyWh"])
                duplicate = driver.request("/api/orders", start, key="smoke-driver-start")
                self.assertEqual(duplicate["id"], order_id)
                visitor.request("/api/orders", start, key="smoke-visitor-start", expected=(409,))
                visitor.request(path, expected=(403, 404))
                self.assertEqual(visitor.request("/api/orders")["orders"], [])
                self.assertEqual(colleague.request("/api/orders")["orders"], [])
                colleague.request(path, expected=(403, 404))
                colleague.request(path + "/stop", {}, key="colleague-stop", expected=(403, 404))

            with run_service(db, port) as base:
                driver.login("staff")
                current = wait_order(driver, path, "charging")
                self.assertEqual(current["connectorId"], gun_id)
                self.assertEqual(current["ruleVersion"], offer["ruleVersion"])
                self.assertIsNone(current["energyWh"])
                driver.login("operator")
                self.assertIsNone(driver.request("/api/admin/overview")["orders"][0]["energyWh"])
                self.assertEqual(connectors(driver.request("/api/stations")["stations"])[gun_id]["status"],
                                 "busy")
                driver.request(path + "/stop", {}, key="smoke-driver-stop")
                done = wait_order(driver, path, "completed")
                self.assertEqual(done["payableFen"], 0)
                self.assertEqual(done["energyWh"], 2400)
                self.assertEqual(driver.request(path + "/stop", {}, key="smoke-driver-stop")["id"],
                                 order_id)
                self.assertEqual([row["id"] for row in driver.request("/api/orders")["orders"]],
                                 [order_id])
                overview = driver.request("/api/admin/overview")
                self.assertEqual(connectors(overview["stations"])[gun_id]["status"], "available")
                self.assertEqual([row["id"] for row in overview["orders"]], [order_id])
                self.assertEqual(overview["orders"][0]["status"], "completed")
                self.assertEqual(overview["orders"][0]["energyWh"], 2400)
                self.assertTrue(any(event["orderId"] == order_id for event in overview["events"]))
                preview = driver.request("/api/admin/tariff-preview")
                rows = preview["rows"]
                self.assertEqual({row["persona"] for row in rows}, {"campus", "staff", "visitor"})
                self.assertEqual(len({row["energyWh"] for row in rows}), 1)
                self.assertEqual(len({row["totalFen"] for row in rows}), 3)
                self.assertTrue(all(row["electricityFen"] + row["serviceFen"] == row["totalFen"]
                                    for row in rows))
                self.assertEqual(driver.request(path)["payableFen"], 0)
                print(f"HTTP smoke: staff / {gun_id} / {order_id} / {done['energyWh']} Wh / 0 fen")


class DelayedDeviceSmoke(unittest.TestCase):
    def assert_order(self, order, status, settlement=None, energy=None):
        self.assertEqual((order["status"], order.get("settlementStatus"), order["energyWh"], order["payableFen"]),
                         (status, settlement, energy, 0))

    def assert_gun(self, client, gun_id, status, *, token=None):
        stations = client.request("/api/stations", token=token)["stations"]
        self.assertEqual(connectors(stations)[gun_id]["status"], status)

    def replay(self, operator, order_id, event, *, applied=True, **payload):
        body = {"orderId": order_id, "event": event, **payload}
        self.assertEqual(operator.request(REPLAY_PATH, body, expected=(200,)), {"applied": applied})

    def test_stopped_order_survives_restart_and_bill_does_not_release_connector(self):
        with TemporaryDirectory(prefix="campus-ev-delayed-") as temp:
            db, port = Path(temp) / "replay.db", free_port()
            with run_service(db, port, delayed=True) as base:
                driver, visitor, operator = Client(base), Client(base), Client(base)
                session = driver.request("/api/mini/demo-session", {"persona": "staff"})
                token = session["token"]
                visitor.login("visitor")
                operator.login("operator")
                stations = driver.request("/api/stations", token=token)["stations"]
                gun_id = next(gun["id"] for gun in connectors(stations).values()
                              if gun["status"] == "available")
                start = {"connectorId": gun_id}
                order = driver.request("/api/orders", start, key="staff-start", token=token)
                order_id = order["id"]
                order_path = f"/api/orders/{order_id}"
                self.assert_order(order, "starting")
                self.assert_gun(driver, gun_id, "busy", token=token)
                self.assertEqual(driver.request("/api/orders", start, key="staff-start", token=token), order)
                driver.request(REPLAY_PATH, {"orderId": order_id, "event": "start_confirmed"},
                               token=token, expected=(403,))
                visitor.request(REPLAY_PATH, {"orderId": order_id, "event": "start_confirmed"}, expected=(403,))
                visitor.request("/api/orders", start, key="visitor-start", expected=(409,))
                self.assert_order(driver.request(order_path, token=token), "starting")

                self.replay(operator, order_id, "start_confirmed")
                self.replay(operator, order_id, "start_confirmed", applied=False)
                self.assert_order(driver.request(order_path, token=token), "charging")
                stop = driver.request(order_path + "/stop", {}, key="staff-stop", token=token)
                self.assert_order(stop, "stopping")
                self.assertEqual(driver.request(order_path + "/stop", {}, key="staff-stop", token=token), stop)
                self.replay(operator, order_id, "stop_confirmed")
                stopped = driver.request(order_path, token=token)
                self.assert_order(stopped, "completed", "pending")
                self.assertIs(stopped["connectorReleasePending"], True)
                self.assert_gun(driver, gun_id, "busy", token=token)
                visitor.request("/api/orders", start, key="visitor-start", expected=(409,))

            with run_service(db, port, delayed=True):
                recovered = driver.request("/api/mini/demo-session", {
                    "persona": "staff", "resumeToken": session["resumeToken"],
                })
                token = recovered["token"]
                pending = driver.request(order_path, token=token)
                self.assert_order(pending, "completed", "pending")
                self.assertEqual(pending, stopped)
                self.assertEqual(driver.request("/api/orders", token=token)["orders"], [pending])
                overview = operator.request("/api/admin/overview")
                self.assertEqual(overview["orders"], [pending])
                self.assertEqual(connectors(overview["stations"])[gun_id]["status"], "busy")

                for invalid in (None, True, -1, 1.5, "0"):
                    with self.subTest(invalid=invalid):
                        operator.request(REPLAY_PATH, {
                            "orderId": order_id, "event": "final_meter", "energyWh": invalid,
                        }, expected=(400,))
                self.replay(operator, order_id, "final_meter", energyWh=0)
                self.replay(operator, order_id, "final_meter", applied=False, energyWh=999)
                final = driver.request(order_path, token=token)
                self.assert_order(final, "completed", "final", 0)
                self.assertIs(final["connectorReleasePending"], True)
                self.assertEqual(driver.request(order_path + "/stop", {}, key="staff-stop", token=token), final)
                self.assert_gun(driver, gun_id, "busy", token=token)
                visitor.request("/api/orders", start, key="visitor-start", expected=(409,))

                self.replay(operator, order_id, "connector_released")
                self.assert_gun(driver, gun_id, "available", token=token)
                self.assertIs(driver.request(order_path, token=token)["connectorReleasePending"], False)
                replacement = visitor.request("/api/orders", start, key="visitor-start")
                self.assertNotEqual(replacement["id"], order_id)
                self.replay(operator, order_id, "connector_released", applied=False)
                self.replay(operator, order_id, "stop_confirmed", applied=False)
                self.assert_gun(visitor, gun_id, "busy")

                next_id = replacement["id"]
                next_path = f"/api/orders/{next_id}"
                self.replay(operator, next_id, "start_confirmed")
                visitor.request(next_path + "/stop", {}, key="visitor-stop")
                self.replay(operator, next_id, "stop_confirmed")
                self.replay(operator, next_id, "connector_released")
                released = visitor.request(next_path)
                self.assert_order(released, "completed", "pending")
                self.assertIs(released["connectorReleasePending"], False)
                next_driver_order = driver.request("/api/orders", start, key="staff-next", token=token)
                self.replay(operator, next_id, "final_meter", energyWh=1800)
                self.assert_order(visitor.request(next_path), "completed", "final", 1800)
                self.assert_order(driver.request(f"/api/orders/{next_driver_order['id']}", token=token), "starting")
                self.assert_gun(driver, gun_id, "busy", token=token)

    def test_early_release_and_meter_survive_interrupted_stop(self):
        with TemporaryDirectory(prefix="campus-ev-delayed-") as temp:
            db, port = Path(temp) / "early-events.db", free_port()
            with run_service(db, port, delayed=True) as base:
                driver, operator = Client(base), Client(base)
                driver.login("campus")
                operator.login("operator")
                stations = driver.request("/api/stations")["stations"]
                gun_id = next(gun["id"] for gun in connectors(stations).values()
                              if gun["status"] == "available")
                order = driver.request("/api/orders", {"connectorId": gun_id}, key="early-start")
                order_id = order["id"]
                order_path = f"/api/orders/{order_id}"
                self.replay(operator, order_id, "start_confirmed")
                operator.request(REPLAY_PATH, {"orderId": order_id, "event": "connector_released"},
                                 expected=(404,))
                driver.request(order_path + "/stop", {}, key="early-stop")
                self.replay(operator, order_id, "connector_released")
                self.replay(operator, order_id, "final_meter", energyWh=750)
                self.assert_order(driver.request(order_path), "stopping")
                self.assert_gun(driver, gun_id, "busy")

            with run_service(db, port, delayed=True):
                self.assert_order(driver.request(order_path), "uncertain")
                self.assert_gun(driver, gun_id, "busy")
                self.replay(operator, order_id, "stop_confirmed")
                self.assert_order(driver.request(order_path), "completed", "final", 750)
                self.assert_gun(driver, gun_id, "available")

    def test_replay_route_only_enabled_in_delayed_demo(self):
        with TemporaryDirectory(prefix="campus-ev-modes-") as temp:
            body = {"orderId": "sample", "event": "start_confirmed"}
            db, port = Path(temp) / "default.db", free_port()
            with run_service(db, port) as base:
                operator = Client(base)
                operator.login("operator")
                operator.request(REPLAY_PATH, body, expected=(404,))
            db, port = Path(temp) / "school.db", free_port()
            with run_service(db, port, mode="school") as base:
                Client(base).request(REPLAY_PATH, body, expected=(404,))


if __name__ == "__main__":
    unittest.main()
