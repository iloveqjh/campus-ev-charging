"""Exercise the lifecycle at the persistent store and device boundary."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from billing import free_quote
from server.device import MAX_SAFE_ENERGY_WH, Command, ConnectorReleased, FinalMeter, Receipt, SimulatedDevice
from server.store import DomainError, Driver, Store


AVAILABLE = "A-01"
OFFLINE = "A-02"
CAMPUS = Driver("campus", "first-browser:campus")
STAFF = Driver("staff", "first-browser:staff")
OTHER_STAFF = Driver("staff", "second-browser:staff")
VISITOR = Driver("visitor", "first-browser:visitor")


class RecordingDevice(SimulatedDevice):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.commands: list[Command] = []

    def send(self, command):
        self.commands.append(command)
        return super().send(command)


class BlockingDevice(RecordingDevice):
    def __init__(self):
        super().__init__()
        self.entered = Event()
        self.release = Event()

    def send(self, command):
        self.entered.set()
        if not self.release.wait(8):
            raise TimeoutError("test did not release the device")
        return super().send(command)


class InterruptedDevice(RecordingDevice):
    def send(self, command):
        self.commands.append(command)
        raise KeyboardInterrupt


class SubmittedDevice(RecordingDevice):
    def send(self, command):
        self.commands.append(command)
        return "submitted"


def confirmation(command, event_id, *, energy_wh=None):
    return Receipt(
        event_id, command.id, command.order_id, command.connector_id, command.action, True, energy_wh
    )


class StoreTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_path = Path(temp.name) / "charging.sqlite3"

    def assert_domain_error(self, code, operation, *args):
        with self.assertRaises(DomainError) as error:
            operation(*args)
        self.assertEqual(error.exception.code, code)

    def assert_connector(self, store, expected):
        stations = store.stations()["stations"]
        statuses = {c["id"]: c["status"] for c in stations[0]["connectors"]}
        self.assertEqual(statuses, {AVAILABLE: expected, OFFLINE: "offline"})

    def events(self, store):
        return [event["kind"] for event in reversed(store.overview()["events"])]

    def test_free_quote_and_persisted_price_snapshot(self):
        store = Store(self.db_path)
        quote = {"connectorId": AVAILABLE, **free_quote("staff")}
        self.assertEqual(store.quote(STAFF, AVAILABLE), quote)
        self.assert_connector(store, "available")
        self.assert_domain_error("connector_unavailable", store.start, STAFF, OFFLINE, "offline")
        self.assert_domain_error("connector_not_found", store.quote, STAFF, "missing")

        order = store.start(STAFF, AVAILABLE, "start")
        self.assertEqual(order["status"], "charging")
        self.assertIsNone(order["energyWh"])
        self.assertIsNone(store.overview()["orders"][0]["energyWh"])
        self.assertIsNotNone(datetime.fromisoformat(order["createdAt"]).utcoffset())
        self.assert_connector(store, "busy")
        with closing(sqlite3.connect(self.db_path)) as db:
            price_json, stored_energy_wh = db.execute(
                "SELECT price_snapshot, energy_wh FROM orders WHERE id = ?", (order["id"],)
            ).fetchone()
        self.assertEqual(json.loads(price_json), quote)
        self.assertEqual(stored_energy_wh, 0)

        next_quote = {**free_quote("staff"), "ruleVersion": "free-demo-next"}
        with patch("server.store.free_quote", return_value=next_quote):
            self.assertEqual(store.quote(STAFF, AVAILABLE)["ruleVersion"], "free-demo-next")
            done = store.stop(STAFF, order["id"], "stop")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["settlementStatus"], "final")
        self.assertFalse(done["connectorReleasePending"])
        self.assertEqual(done["energyWh"], 2400)
        self.assertEqual(done["payableFen"], 0)
        self.assertEqual(done["ruleVersion"], quote["ruleVersion"])
        self.assert_connector(store, "available")
        self.assertEqual(
            self.events(store),
            ["start_requested", "start_confirmed", "stop_requested", "stop_confirmed"],
        )

    def test_concurrent_start_sees_committed_reservation_and_dispatches_once(self):
        device = BlockingDevice()
        store = Store(self.db_path, device)
        with ThreadPoolExecutor() as pool:
            first = pool.submit(store.start, CAMPUS, AVAILABLE, "shared-key")
            try:
                self.assertTrue(device.entered.wait(5))
                seen = store.orders(CAMPUS)["orders"]
                self.assertEqual([order["status"] for order in seen], ["starting"])
                self.assertIsNone(seen[0]["energyWh"])
                self.assert_connector(store, "busy")
                duplicate = pool.submit(store.start, CAMPUS, AVAILABLE, "shared-key")
                self.assertEqual(duplicate.result(timeout=5), seen[0])
                competitor = pool.submit(store.start, OTHER_STAFF, AVAILABLE, "shared-key")
                self.assert_domain_error("connector_unavailable", competitor.result, 5)
            finally:
                device.release.set()
            active = first.result(timeout=5)
        self.assertEqual(active["id"], seen[0]["id"])
        self.assertEqual(active["status"], "charging")
        self.assertEqual(store.start(CAMPUS, AVAILABLE, "shared-key"), active)
        self.assertEqual(len(device.commands), 1)
        self.assert_domain_error("idempotency_conflict", store.start, CAMPUS, OFFLINE, "shared-key")
        self.assertEqual(self.events(store), ["start_requested", "start_confirmed"])

    def test_start_rejection_releases_connector_and_keeps_idempotency(self):
        device = RecordingDevice(start="reject")
        store = Store(self.db_path, device)
        rejected = store.start(VISITOR, AVAILABLE, "reject")
        self.assertEqual(rejected["status"], "failed")
        self.assertIsNone(rejected["energyWh"])
        self.assert_connector(store, "available")
        self.assertEqual(store.start(VISITOR, AVAILABLE, "reject")["id"], rejected["id"])
        self.assertEqual(len(device.commands), 1)
        next_order = store.start(STAFF, AVAILABLE, "next")
        self.assertNotEqual(next_order["id"], rejected["id"])
        self.assertEqual(self.events(store), ["start_requested", "start_rejected"] * 2)

    def test_late_start_checks_binding_and_deduplicates_device_events(self):
        device = RecordingDevice(start="timeout", stop="timeout")
        store = Store(self.db_path, device)
        order = store.start(CAMPUS, AVAILABLE, "start")
        self.assertEqual(order["status"], "uncertain")
        self.assertIsNone(order["energyWh"])
        self.assert_connector(store, "busy")
        self.assert_domain_error("invalid_order_state", store.stop, CAMPUS, order["id"], "stop")
        event = confirmation(device.commands[0], "receipt-1")
        for wrong in (
            replace(event, command_id="different"),
            replace(event, order_id="different"),
            replace(event, connector_id=OFFLINE),
            replace(event, action="stop", energy_wh=1200),
        ):
            self.assertFalse(store.apply_receipt(wrong))
        self.assertTrue(store.apply_receipt(event))
        self.assertFalse(store.apply_receipt(event))
        self.assertFalse(store.apply_receipt(replace(event, event_id="duplicate-with-new-id")))
        self.assertEqual(store.order(CAMPUS, order["id"])["status"], "charging")

        self.assertEqual(store.stop(CAMPUS, order["id"], "stop")["status"], "uncertain")
        stop_event = confirmation(device.commands[1], "receipt-1", energy_wh=1500)
        self.assertFalse(store.apply_receipt(stop_event))
        self.assertTrue(store.apply_receipt(replace(stop_event, event_id="receipt-2")))
        self.assertEqual(store.order(CAMPUS, order["id"])["energyWh"], 1500)
        self.assert_connector(store, "available")
        self.assertEqual(
            self.events(store),
            ["start_requested", "start_timed_out", "start_confirmed",
             "stop_requested", "stop_timed_out", "stop_confirmed"],
        )

    def test_stop_rejection_keeps_charging_and_requires_new_key_to_retry(self):
        device = RecordingDevice(stop="reject")
        store = Store(self.db_path, device)
        order = store.start(CAMPUS, AVAILABLE, "start")
        self.assertEqual(store.orders(VISITOR), {"orders": []})
        self.assert_domain_error("order_not_found", store.order, VISITOR, order["id"])
        self.assert_domain_error("order_not_found", store.stop, VISITOR, order["id"], "stop")
        self.assert_domain_error("driver_required", store.orders, Driver("operator", "operator"))
        rejected = store.stop(CAMPUS, order["id"], "stop")
        self.assertEqual(rejected["status"], "charging")
        self.assertEqual(store.stop(CAMPUS, order["id"], "stop"), rejected)
        self.assert_connector(store, "busy")
        self.assertEqual(len(device.commands), 2)
        device.outcomes["stop"] = "accept"
        done = store.stop(CAMPUS, order["id"], "retry-stop")
        self.assertEqual(done["status"], "completed")
        self.assert_domain_error("invalid_order_state", store.stop, CAMPUS, order["id"], "again")
        self.assert_connector(store, "available")

    def test_stop_timeout_survives_restart_and_invalid_meter_reading(self):
        device = RecordingDevice(stop="timeout")
        store = Store(self.db_path, device)
        order = store.start(CAMPUS, AVAILABLE, "start")
        self.assertEqual(store.stop(CAMPUS, order["id"], "stop")["status"], "uncertain")

        replacement = RecordingDevice()
        restarted = Store(self.db_path, replacement)
        self.assert_connector(restarted, "busy")
        waiting = restarted.stop(CAMPUS, order["id"], "stop")
        self.assertEqual(waiting["status"], "uncertain")
        self.assertIsNone(waiting["energyWh"])
        self.assert_domain_error("invalid_order_state", restarted.stop, CAMPUS, order["id"], "new")
        self.assertFalse(replacement.commands)
        stopped = confirmation(device.commands[1], "late-stop", energy_wh=0)
        for invalid in (-1, True, 1.5, MAX_SAFE_ENERGY_WH + 1, 1 << 63):
            self.assertFalse(restarted.apply_receipt(replace(stopped, energy_wh=invalid)))
        self.assert_connector(restarted, "busy")
        self.assertTrue(restarted.apply_receipt(stopped))
        completed = Store(self.db_path).order(CAMPUS, order["id"])
        self.assertEqual(completed["status"], "completed")
        self.assertIs(type(completed["energyWh"]), int)
        self.assertEqual(completed["energyWh"], 0)
        new_order = restarted.start(STAFF, AVAILABLE, "start")
        self.assertFalse(restarted.apply_receipt(replace(stopped, event_id="stale-stop")))
        self.assertEqual(restarted.order(STAFF, new_order["id"])["status"], "charging")
        self.assert_connector(restarted, "busy")

    def test_submitted_commands_and_separate_stop_meter_and_release(self):
        device = SubmittedDevice()
        store = Store(self.db_path, device)
        order = store.start(CAMPUS, AVAILABLE, "start")
        order_id = order["id"]
        self.assertEqual(order["status"], "starting")
        self.assertIsNone(order["settlementStatus"])
        self.assert_connector(store, "busy")
        start = store.latest_device_command(order_id, "start")
        self.assertEqual(start, device.commands[0])
        self.assertIsNone(store.latest_device_command(order_id, "stop"))
        self.assertEqual(store.start(CAMPUS, AVAILABLE, "start"), order)
        self.assertTrue(store.apply_device_event(confirmation(start, "started")))

        stopping = store.stop(CAMPUS, order_id, "stop")
        self.assertEqual(stopping["status"], "stopping")
        self.assertIsNone(stopping["settlementStatus"])
        stop = store.latest_device_command(order_id, "stop")
        self.assertEqual(stop, device.commands[1])
        self.assertTrue(store.apply_device_event(confirmation(stop, "stopped")))
        done = store.stop(CAMPUS, order_id, "stop")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["settlementStatus"], "pending")
        self.assertTrue(done["connectorReleasePending"])
        self.assertIsNone(done["energyWh"])
        self.assert_connector(store, "busy")
        self.assert_domain_error("connector_unavailable", store.start, STAFF, AVAILABLE, "start")
        self.assertEqual(len(device.commands), 2)

        meter = FinalMeter("final", order_id, AVAILABLE, 0)
        for invalid in (True, -1, 0.5, MAX_SAFE_ENERGY_WH + 1, 1 << 63, None):
            self.assertFalse(store.apply_device_event(replace(meter, energy_wh=invalid)))
        self.assertFalse(store.apply_device_event(replace(meter, connector_id=OFFLINE)))
        self.assertFalse(store.apply_device_event(replace(meter, event_id="stopped")))
        self.assertTrue(store.apply_device_event(meter))
        self.assertFalse(store.apply_device_event(meter))
        self.assertFalse(store.apply_device_event(replace(meter, event_id="new-id", energy_wh=9000)))
        final = store.order(CAMPUS, order_id)
        self.assertEqual(final["settlementStatus"], "final")
        self.assertEqual(final["energyWh"], 0)
        self.assertTrue(final["connectorReleasePending"])
        self.assert_connector(store, "busy")

        release = ConnectorReleased("available", order_id, AVAILABLE)
        self.assertTrue(store.apply_device_event(release))
        self.assert_connector(store, "available")
        self.assertFalse(store.order(CAMPUS, order_id)["connectorReleasePending"])
        new = store.start(STAFF, AVAILABLE, "start")
        self.assertFalse(store.apply_device_event(replace(release, event_id="stale")))
        self.assertEqual(store.order(STAFF, new["id"])["status"], "starting")
        self.assert_connector(store, "busy")
        self.assertEqual(
            self.events(store),
            ["start_requested", "start_confirmed", "stop_requested", "stop_confirmed",
             "final_meter_received", "connector_released", "start_requested"],
        )

    def test_out_of_order_meter_and_release_survive_restart_without_releasing_early(self):
        device = RecordingDevice(stop="timeout")
        store = Store(self.db_path, device)
        order_id = store.start(CAMPUS, AVAILABLE, "start")["id"]
        meter = FinalMeter("early-meter", order_id, AVAILABLE, 1900)
        self.assertFalse(store.apply_device_event(meter))
        self.assertEqual(store.stop(CAMPUS, order_id, "stop")["status"], "uncertain")
        release = ConnectorReleased("early-release", order_id, AVAILABLE)
        self.assertTrue(store.apply_device_event(release))
        self.assertTrue(store.apply_device_event(meter))
        restarted = Store(self.db_path)
        waiting = restarted.order(CAMPUS, order_id)
        self.assertEqual(waiting["status"], "uncertain")
        self.assertIsNone(waiting["energyWh"])
        self.assert_connector(restarted, "busy")
        stop = device.commands[1]
        self.assertEqual(restarted.latest_device_command(order_id, "stop"), stop)
        self.assertFalse(restarted.apply_device_event(release))
        self.assertFalse(restarted.apply_device_event(meter))
        self.assertFalse(restarted.apply_device_event(confirmation(stop, "contradictory", energy_wh=800)))
        self.assertTrue(restarted.apply_device_event(confirmation(stop, "confirmed")))
        finished = restarted.overview()["orders"][0]
        self.assertEqual(finished["energyWh"], 1900)
        self.assertEqual(finished["settlementStatus"], "final")
        self.assertFalse(finished["connectorReleasePending"])
        self.assertEqual(restarted.latest_device_command(order_id, "stop"), stop)
        self.assert_connector(restarted, "available")

    def test_rejected_stop_does_not_attach_prior_observations_to_retry(self):
        device = RecordingDevice(stop="timeout")
        store = Store(self.db_path, device)
        order_id = store.start(CAMPUS, AVAILABLE, "start")["id"]
        store.stop(CAMPUS, order_id, "first-stop")
        meter = FinalMeter("first-meter", order_id, AVAILABLE, 2000)
        release = ConnectorReleased("first-release", order_id, AVAILABLE)
        self.assertTrue(store.apply_device_event(meter))
        self.assertTrue(store.apply_device_event(release))
        rejection = replace(confirmation(device.commands[1], "rejected"), accepted=False)
        self.assertTrue(store.apply_device_event(rejection))
        self.assertEqual(store.order(CAMPUS, order_id)["status"], "charging")
        self.assert_connector(store, "busy")

        store.stop(CAMPUS, order_id, "retry")
        self.assertFalse(store.apply_device_event(meter))
        self.assertFalse(store.apply_device_event(release))
        self.assertTrue(store.apply_device_event(confirmation(device.commands[2], "confirmed")))
        self.assertEqual(store.order(CAMPUS, order_id)["settlementStatus"], "pending")
        self.assert_connector(store, "busy")

    def test_released_connector_can_start_next_order_before_previous_meter_arrives(self):
        device = RecordingDevice(stop="timeout")
        store = Store(self.db_path, device)
        old = store.start(CAMPUS, AVAILABLE, "start")
        store.stop(CAMPUS, old["id"], "stop")
        self.assertTrue(store.apply_device_event(confirmation(device.commands[1], "stopped")))
        self.assertTrue(store.apply_device_event(ConnectorReleased("release", old["id"], AVAILABLE)))
        self.assert_connector(store, "available")
        new = store.start(STAFF, AVAILABLE, "start")
        self.assertTrue(store.apply_device_event(FinalMeter("old-final", old["id"], AVAILABLE, 2650)))
        self.assertEqual(store.order(CAMPUS, old["id"])["energyWh"], 2650)
        self.assertEqual(store.order(STAFF, new["id"]), new)
        self.assert_connector(store, "busy")

    def test_existing_database_keeps_legacy_completed_zero_and_active_orders(self):
        store = Store(self.db_path, RecordingDevice(energy_wh=0))
        order = store.start(CAMPUS, AVAILABLE, "start")
        store.stop(CAMPUS, order["id"], "stop")
        active = store.start(STAFF, AVAILABLE, "start")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("DROP TABLE stop_progress")
            db.execute("DROP INDEX accepted_stop_by_order")
        restarted = Store(self.db_path)
        final = restarted.order(CAMPUS, order["id"])
        self.assertEqual(final["energyWh"], 0)
        self.assertEqual(final["settlementStatus"], "final")
        self.assertFalse(final["connectorReleasePending"])
        self.assertEqual(restarted.order(STAFF, active["id"]), active)
        self.assert_connector(restarted, "busy")

    def test_legacy_unsafe_meter_value_stays_final_without_rounding_on_wire(self):
        store = Store(self.db_path)
        order_id = store.start(CAMPUS, AVAILABLE, "start")["id"]
        store.stop(CAMPUS, order_id, "stop")
        original = MAX_SAFE_ENERGY_WH + 2
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("UPDATE orders SET energy_wh = ? WHERE id = ?", (original, order_id))

        order = Store(self.db_path).order(CAMPUS, order_id)
        self.assertEqual(order["settlementStatus"], "final")
        self.assertIsNone(order["energyWh"])
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT energy_wh FROM orders").fetchone()[0], original)

    def test_restart_marks_previously_pending_command_uncertain_without_resending(self):
        device = InterruptedDevice()
        store = Store(self.db_path, device)
        with self.assertRaises(KeyboardInterrupt):
            store.start(CAMPUS, AVAILABLE, "interrupted")
        order = store.orders(CAMPUS)["orders"][0]
        self.assertEqual(order["status"], "starting")

        replacement = RecordingDevice()
        restarted = Store(self.db_path, replacement)
        same = restarted.start(CAMPUS, AVAILABLE, "interrupted")
        self.assertEqual(same["id"], order["id"])
        self.assertEqual(same["status"], "uncertain")
        self.assert_connector(restarted, "busy")
        self.assert_domain_error("connector_unavailable", restarted.start, STAFF, AVAILABLE, "next")
        self.assertEqual(self.events(restarted), ["start_requested", "start_interrupted"])
        self.assertTrue(restarted.apply_receipt(confirmation(device.commands[0], "late-start")))
        self.assertEqual(Store(self.db_path).order(CAMPUS, order["id"])["status"], "charging")
        self.assertFalse(replacement.commands)

    def test_adapter_exception_cannot_overwrite_processed_confirmation(self):
        class ConfirmsAndRaises:
            def send(self, command):
                self.assertion = store.apply_receipt(confirmation(command, "accepted-before-error"))
                raise OSError("adapter closed")

        device = ConfirmsAndRaises()
        store = Store(self.db_path, device)
        order = store.start(CAMPUS, AVAILABLE, "start")
        self.assertTrue(device.assertion)
        self.assertEqual(order["status"], "charging")
        self.assertEqual(self.events(store), ["start_requested", "start_confirmed"])

    def test_invalid_device_event_id_keeps_connector_uncertain(self):
        class InvalidReceiptDevice:
            def send(self, command):
                return confirmation(command, chr(0xD800))

        store = Store(self.db_path, InvalidReceiptDevice())
        order = store.start(CAMPUS, AVAILABLE, "invalid-event")
        self.assertEqual(order["status"], "uncertain")
        self.assert_connector(store, "busy")
        self.assertEqual(self.events(store), ["start_requested", "start_invalid_receipt"])

    def test_driver_subject_separates_ownership_and_idempotency_within_persona(self):
        store = Store(self.db_path)
        own = store.start(STAFF, AVAILABLE, "start")
        self.assertEqual(store.orders(OTHER_STAFF), {"orders": []})
        self.assert_domain_error("order_not_found", store.stop, OTHER_STAFF, own["id"], "stop")
        self.assert_domain_error("connector_unavailable", store.start, OTHER_STAFF, AVAILABLE, "start")
        store.stop(STAFF, own["id"], "stop")
        other = store.start(OTHER_STAFF, AVAILABLE, "start")
        self.assertNotEqual(own["id"], other["id"])
        self.assertEqual([order["id"] for order in store.orders(STAFF)["orders"]], [own["id"]])
        self.assertEqual(Store(self.db_path).session_secret(), store.session_secret())


if __name__ == "__main__":
    unittest.main()
