"""SQLite order lifecycle and reconciliation of local device receipts."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from secrets import token_bytes
import sqlite3
from uuid import uuid4

from billing import free_quote

from .device import (
    MAX_SAFE_ENERGY_WH,
    Action,
    Command,
    ConnectorReleased,
    DeviceAdapter,
    FinalMeter,
    Receipt,
    SimulatedDevice,
)
from .runtime import Mode


DRIVER_PERSONAS = frozenset({"campus", "staff", "visitor"})
STATION_ID = "campus-demo"
STATION_NAME = "校园模拟充电站"
CONNECTORS = {
    "A-01": ("1 号枪", "available"),
    "A-02": ("2 号枪", "offline"),
}
ACTIVE = ("starting", "charging", "stopping", "uncertain")
WAITING = {"start": "starting", "stop": "stopping"}
RECEIPT_RESULTS = {
    ("start", True): ("charging", "start_confirmed"),
    ("start", False): ("failed", "start_rejected"),
    ("stop", True): ("completed", "stop_confirmed"),
    ("stop", False): ("charging", "stop_rejected"),
}
SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS wechat_codes (
    digest TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS wechat_codes_by_expiry ON wechat_codes(expires_at);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    driver_subject TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('starting', 'charging', 'stopping', 'completed', 'failed', 'uncertain')),
    energy_wh INTEGER NOT NULL DEFAULT 0 CHECK (energy_wh >= 0),
    created_at TEXT NOT NULL,
    price_snapshot TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_order_per_connector
    ON orders(connector_id) WHERE status IN ('starting', 'charging', 'stopping', 'uncertain');
CREATE INDEX IF NOT EXISTS orders_by_subject ON orders(driver_subject, created_at);
CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    action TEXT NOT NULL CHECK (action IN ('start', 'stop')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'timed_out', 'accepted', 'rejected'))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_command_per_order
    ON commands(order_id) WHERE state IN ('pending', 'timed_out');
CREATE INDEX IF NOT EXISTS accepted_stop_by_order
    ON commands(order_id) WHERE action = 'stop' AND state = 'accepted';
CREATE TABLE IF NOT EXISTS stop_progress (
    command_id TEXT PRIMARY KEY REFERENCES commands(id),
    final_energy_wh INTEGER CHECK (final_energy_wh >= 0),
    connector_released INTEGER NOT NULL DEFAULT 0 CHECK (connector_released IN (0, 1))
);
CREATE TABLE IF NOT EXISTS requests (
    driver_subject TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('start', 'stop')),
    request_key TEXT NOT NULL,
    target_id TEXT NOT NULL,
    order_id TEXT NOT NULL REFERENCES orders(id),
    PRIMARY KEY (driver_subject, action, request_key)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    command_id TEXT NOT NULL REFERENCES commands(id),
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    device_event_id TEXT UNIQUE
);
COMMIT;
"""

COMMAND_WITH_ORDER = """
SELECT commands.*, orders.connector_id, orders.status
FROM commands JOIN orders ON orders.id = commands.order_id
"""

ORDER_WITH_SETTLEMENT = """
SELECT orders.*, progress.command_id AS split_stop_id, progress.final_energy_wh,
       progress.connector_released
FROM orders
LEFT JOIN commands
    ON commands.order_id = orders.id AND commands.action = 'stop' AND commands.state = 'accepted'
LEFT JOIN stop_progress AS progress ON progress.command_id = commands.id
"""


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Driver:
    persona: str
    subject: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _order_json(row: sqlite3.Row) -> dict:
    price = json.loads(row["price_snapshot"])
    energy_wh = settlement = None
    if row["status"] == "completed":
        energy_wh = row["final_energy_wh"] if row["split_stop_id"] else row["energy_wh"]
        settlement = "pending" if energy_wh is None else "final"
        # Preserve old rows while keeping integers outside the JSON client range off the wire.
        if not _valid_energy(energy_wh):
            energy_wh = None
    return {
        "id": row["id"],
        "connectorId": row["connector_id"],
        "status": row["status"],
        "settlementStatus": settlement,
        "connectorReleasePending": row["status"] == "completed" and row["connector_released"] == 0,
        "energyWh": energy_wh,
        "payableFen": price["payableFen"],
        "createdAt": row["created_at"],
        "ruleVersion": price["ruleVersion"],
    }


def _require_driver(driver: Driver) -> None:
    if driver.persona not in DRIVER_PERSONAS or not driver.subject:
        raise DomainError(403, "driver_required", "请使用驾驶人身份。")


def _require_key(key: str | None) -> None:
    if not key or len(key) > 128 or any(char < "!" or char > "~" for char in key):
        raise DomainError(400, "invalid_idempotency_key", "请提供有效的 Idempotency-Key 请求头。")


def _connector(connector_id: str) -> tuple[str, str]:
    if connector_id not in CONNECTORS:
        raise DomainError(404, "connector_not_found", "未找到这个枪口。")
    return CONNECTORS[connector_id]


def _valid_device_identifier(value: str) -> bool:
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_energy(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_SAFE_ENERGY_WH


class Store:
    def __init__(
        self, db_path: str | Path, device: DeviceAdapter | None = None, *, mode: Mode = "demo"
    ):
        if mode not in ("demo", "school"):
            raise ValueError("数据库运行模式须为 demo 或 school。")
        if mode == "school" and device is not None:
            raise ValueError("学校运行模式的设备适配器尚未接入。")
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.device = SimulatedDevice() if mode == "demo" and device is None else device
        db = self._connect()
        try:
            db.executescript(SCHEMA)
        finally:
            db.close()

        with self._transaction(write=True) as db:
            settings = dict(db.execute("SELECT key, value FROM settings").fetchall())
            stored_mode = settings.get("runtime_mode")
            if stored_mode is None:
                # Previously initialized databases were created by the local demo.
                stored_mode = "demo" if "session_secret" in settings else mode
            if stored_mode != mode:
                raise ValueError("数据库属于另一种运行模式，请用 --db 指定独立文件。")
            db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('runtime_mode', ?)", (mode,))
            if "session_secret" not in settings:
                db.execute("INSERT INTO settings(key, value) VALUES ('session_secret', ?)", (token_bytes(32),))
            if self.device is not None:
                # A process can exit before or after sending a committed command.
                pending = db.execute(COMMAND_WITH_ORDER + " WHERE commands.state = 'pending'").fetchall()
                for command in pending:
                    self._record_uncertain(db, command, "interrupted")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @contextmanager
    def _transaction(self, *, write: bool = False):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    def session_secret(self) -> bytes:
        with self._transaction() as db:
            return db.execute(
                "SELECT value FROM settings WHERE key = 'session_secret'"
            ).fetchone()["value"]

    def claim_wechat_code(self, digest: str, now: int, expires_at: int) -> bool:
        with self._transaction(write=True) as db:
            db.execute("DELETE FROM wechat_codes WHERE expires_at <= ?", (now,))
            recorded = db.execute(
                "INSERT OR IGNORE INTO wechat_codes(digest, expires_at) VALUES (?, ?)",
                (digest, expires_at),
            )
            return recorded.rowcount == 1

    def _require_device(self) -> DeviceAdapter:
        if self.device is None:
            raise DomainError(503, "device_unavailable", "充电设备尚未接入。")
        return self.device

    @staticmethod
    def _occupied(db: sqlite3.Connection) -> set[str]:
        occupied = db.execute(
            """SELECT connector_id FROM orders WHERE status IN (?, ?, ?, ?)
               UNION
               SELECT orders.connector_id FROM stop_progress
               JOIN commands ON commands.id = stop_progress.command_id
               JOIN orders ON orders.id = commands.order_id
               WHERE commands.state = 'accepted' AND stop_progress.connector_released = 0""",
            ACTIVE,
        )
        return {row["connector_id"] for row in occupied}

    def _stations(self, db: sqlite3.Connection) -> list[dict]:
        occupied = self._occupied(db)
        connectors = [
            {
                "id": connector_id,
                "name": name,
                "status": "busy" if connector_id in occupied else status,
            }
            for connector_id, (name, status) in CONNECTORS.items()
        ]
        return [{"id": STATION_ID, "name": STATION_NAME, "connectors": connectors}]

    def stations(self) -> dict:
        connected = self.device is not None
        stations = []
        if connected:
            with self._transaction() as db:
                stations = self._stations(db)
        return {
            "stations": stations,
            "capabilities": {"deviceConnected": connected, "canStart": connected, "canStop": connected},
        }

    def quote(self, driver: Driver, connector_id: str) -> dict:
        _require_driver(driver)
        self._require_device()
        _connector(connector_id)
        return {"connectorId": connector_id, **free_quote(driver.persona)}

    @staticmethod
    def _owned_order(db: sqlite3.Connection, subject: str, order_id: str) -> sqlite3.Row:
        row = db.execute(
            ORDER_WITH_SETTLEMENT + " WHERE orders.id = ? AND orders.driver_subject = ?",
            (order_id, subject),
        ).fetchone()
        if row is None:
            raise DomainError(404, "order_not_found", "未找到你的订单。")
        return row

    def order(self, driver: Driver, order_id: str) -> dict:
        _require_driver(driver)
        with self._transaction() as db:
            return _order_json(self._owned_order(db, driver.subject, order_id))

    def orders(self, driver: Driver) -> dict:
        _require_driver(driver)
        with self._transaction() as db:
            rows = db.execute(
                ORDER_WITH_SETTLEMENT + " WHERE orders.driver_subject = ?"
                " ORDER BY orders.created_at DESC, orders.rowid DESC",
                (driver.subject,),
            )
            return {"orders": [_order_json(row) for row in rows]}

    def _replay(
        self, db: sqlite3.Connection, subject: str, action: Action, key: str, target: str
    ) -> dict | None:
        previous = db.execute(
            """SELECT target_id, order_id FROM requests
               WHERE driver_subject = ? AND action = ? AND request_key = ?""",
            (subject, action, key),
        ).fetchone()
        if previous is None:
            return None
        if previous["target_id"] != target:
            raise DomainError(409, "idempotency_conflict", "这个请求标识已用于其他订单操作。")
        return _order_json(self._owned_order(db, subject, previous["order_id"]))

    @staticmethod
    def _event(
        db: sqlite3.Connection, command_id: str, kind: str, device_event_id: str | None = None
    ) -> None:
        db.execute(
            "INSERT INTO events(command_id, kind, at, device_event_id) VALUES (?, ?, ?, ?)",
            (command_id, kind, _now(), device_event_id),
        )

    def _request_command(
        self,
        db: sqlite3.Connection,
        *,
        subject: str,
        action: Action,
        key: str,
        target: str,
        order_id: str,
        connector_id: str,
    ) -> Command:
        command = Command(uuid4().hex, order_id, connector_id, action)
        db.execute(
            "INSERT INTO commands(id, order_id, action, state) VALUES (?, ?, ?, 'pending')",
            (command.id, order_id, action),
        )
        db.execute(
            """INSERT INTO requests(driver_subject, action, request_key, target_id, order_id)
               VALUES (?, ?, ?, ?, ?)""",
            (subject, action, key, target, order_id),
        )
        self._event(db, command.id, f"{action}_requested")
        return command

    def start(self, driver: Driver, connector_id: str, key: str) -> dict:
        _require_driver(driver)
        device = self._require_device()
        _require_key(key)
        with self._transaction(write=True) as db:
            replay = self._replay(db, driver.subject, "start", key, connector_id)
            if replay is not None:
                return replay
            _, status = _connector(connector_id)
            if status != "available" or connector_id in self._occupied(db):
                raise DomainError(409, "connector_unavailable", "这个枪口当前无法启动充电。")
            order_id = uuid4().hex
            snapshot = json.dumps(self.quote(driver, connector_id), ensure_ascii=False)
            db.execute(
                """INSERT INTO orders(id, driver_subject, connector_id, status, created_at, price_snapshot)
                   VALUES (?, ?, ?, 'starting', ?, ?)""",
                (order_id, driver.subject, connector_id, _now(), snapshot),
            )
            command = self._request_command(
                db, subject=driver.subject, action="start", key=key,
                target=connector_id, order_id=order_id, connector_id=connector_id,
            )
        return self._dispatch(driver, command, device)

    def stop(self, driver: Driver, order_id: str, key: str) -> dict:
        _require_driver(driver)
        device = self._require_device()
        _require_key(key)
        with self._transaction(write=True) as db:
            order = self._owned_order(db, driver.subject, order_id)
            replay = self._replay(db, driver.subject, "stop", key, order_id)
            if replay is not None:
                return replay
            if order["status"] != "charging":
                raise DomainError(409, "invalid_order_state", "此订单当前无法停止充电。")
            db.execute("UPDATE orders SET status = 'stopping' WHERE id = ?", (order_id,))
            command = self._request_command(
                db, subject=driver.subject, action="stop", key=key,
                target=order_id, order_id=order_id, connector_id=order["connector_id"],
            )
        return self._dispatch(driver, command, device)

    def _dispatch(self, driver: Driver, command: Command, device: DeviceAdapter) -> dict:
        # The device call is outside the transaction that reserves the connector.
        try:
            receipt = device.send(command)
        except Exception:
            self._mark_uncertain(command.id, "dispatch_error")
        else:
            if receipt == "submitted":
                return self.order(driver, command.order_id)
            if receipt is None:
                self._mark_uncertain(command.id, "timed_out")
            elif not isinstance(receipt, Receipt) or receipt.command_id != command.id:
                self._mark_uncertain(command.id, "invalid_receipt")
            elif not self.apply_receipt(receipt):
                self._mark_uncertain(command.id, "invalid_receipt")
        return self.order(driver, command.order_id)

    def _record_uncertain(self, db: sqlite3.Connection, command: sqlite3.Row, reason: str) -> None:
        action = command["action"]
        if command["state"] != "pending" or command["status"] != WAITING[action]:
            return
        db.execute("UPDATE commands SET state = 'timed_out' WHERE id = ?", (command["id"],))
        db.execute("UPDATE orders SET status = 'uncertain' WHERE id = ?", (command["order_id"],))
        self._event(db, command["id"], f"{action}_{reason}")

    def _mark_uncertain(self, command_id: str, reason: str) -> None:
        with self._transaction(write=True) as db:
            command = db.execute(
                COMMAND_WITH_ORDER + " WHERE commands.id = ?", (command_id,)
            ).fetchone()
            self._record_uncertain(db, command, reason)

    def latest_device_command(self, order_id: str, action: Action) -> Command | None:
        with self._transaction() as db:
            command = db.execute(
                COMMAND_WITH_ORDER
                + " WHERE commands.order_id = ? AND commands.action = ? ORDER BY commands.rowid DESC LIMIT 1",
                (order_id, action),
            ).fetchone()
            if command is None:
                return None
            return Command(command["id"], command["order_id"], command["connector_id"], command["action"])

    @staticmethod
    def _seen_event(db: sqlite3.Connection, event_id: str) -> bool:
        return db.execute("SELECT 1 FROM events WHERE device_event_id = ?", (event_id,)).fetchone() is not None

    @staticmethod
    def _update_stop_progress(
        db: sqlite3.Connection, command_id: str, energy: int | None, released: bool,
    ) -> None:
        db.execute(
            """INSERT INTO stop_progress(command_id, final_energy_wh, connector_released)
               VALUES (?, ?, ?)
               ON CONFLICT(command_id) DO UPDATE SET
                   final_energy_wh = COALESCE(excluded.final_energy_wh, stop_progress.final_energy_wh),
                   connector_released = MAX(excluded.connector_released, stop_progress.connector_released)""",
            (command_id, energy, released),
        )

    def apply_receipt(self, receipt: Receipt) -> bool:
        """Apply a trusted device event once. A timed-out command may be resolved later."""
        self._require_device()
        if (
            not isinstance(receipt, Receipt)
            or not _valid_device_identifier(receipt.event_id)
            or not _valid_device_identifier(receipt.command_id)
            or type(receipt.accepted) is not bool
        ):
            return False
        energy = receipt.energy_wh
        stop_confirmed = receipt.action == "stop" and receipt.accepted
        if energy is not None and (not stop_confirmed or not _valid_energy(energy)):
            return False

        with self._transaction(write=True) as db:
            command = db.execute(
                COMMAND_WITH_ORDER + " WHERE commands.id = ?", (receipt.command_id,)
            ).fetchone()
            if (
                command is None
                or command["order_id"] != receipt.order_id
                or command["connector_id"] != receipt.connector_id
                or command["action"] != receipt.action
                or command["state"] not in ("pending", "timed_out")
            ):
                return False
            expected = WAITING[receipt.action] if command["state"] == "pending" else "uncertain"
            if command["status"] != expected:
                return False
            if self._seen_event(db, receipt.event_id):
                return False

            if stop_confirmed:
                progress = db.execute(
                    "SELECT final_energy_wh FROM stop_progress WHERE command_id = ?", (receipt.command_id,)
                ).fetchone()
                if progress and energy is not None and progress["final_energy_wh"] not in (None, energy):
                    return False
                if progress or energy is None:
                    self._update_stop_progress(db, receipt.command_id, energy, released=energy is not None)

            status, kind = RECEIPT_RESULTS[receipt.action, receipt.accepted]
            db.execute(
                "UPDATE commands SET state = ? WHERE id = ?",
                ("accepted" if receipt.accepted else "rejected", receipt.command_id),
            )
            db.execute(
                "UPDATE orders SET status = ?, energy_wh = COALESCE(?, energy_wh) WHERE id = ?",
                (status, energy, receipt.order_id),
            )
            self._event(db, receipt.command_id, kind, receipt.event_id)
            return True

    def apply_device_event(self, event: Receipt | FinalMeter | ConnectorReleased) -> bool:
        """Record a trusted, order-correlated observation without exposing a public callback."""
        if isinstance(event, Receipt):
            return self.apply_receipt(event)
        self._require_device()
        if not isinstance(event, (FinalMeter, ConnectorReleased)) or not all(
            _valid_device_identifier(value) for value in (event.event_id, event.order_id, event.connector_id)
        ):
            return False

        meter = isinstance(event, FinalMeter)
        energy = event.energy_wh if meter else None
        if meter and not _valid_energy(energy):
            return False

        with self._transaction(write=True) as db:
            stop = db.execute(
                """SELECT commands.id, commands.state, progress.command_id AS split_stop_id,
                          progress.final_energy_wh, progress.connector_released
                   FROM commands JOIN orders ON orders.id = commands.order_id
                   LEFT JOIN stop_progress AS progress ON progress.command_id = commands.id
                   WHERE orders.id = ? AND orders.connector_id = ? AND commands.action = 'stop'
                     AND commands.state IN ('pending', 'timed_out', 'accepted')""",
                (event.order_id, event.connector_id),
            ).fetchone()
            if stop is None or (stop["state"] == "accepted" and stop["split_stop_id"] is None):
                return False
            observed = stop["final_energy_wh"] is not None if meter else stop["connector_released"]
            if observed or self._seen_event(db, event.event_id):
                return False
            self._update_stop_progress(db, stop["id"], energy, released=not meter)
            kind = "final_meter_received" if meter else "connector_released"
            self._event(db, stop["id"], kind, event.event_id)
            return True

    def overview(self) -> dict:
        self._require_device()
        with self._transaction() as db:
            orders = db.execute(ORDER_WITH_SETTLEMENT + " ORDER BY orders.created_at DESC, orders.rowid DESC")
            events = db.execute(
                """SELECT events.kind, commands.order_id AS orderId, events.at
                   FROM events JOIN commands ON commands.id = events.command_id
                   ORDER BY events.id DESC"""
            )
            return {
                "stations": self._stations(db),
                "orders": [_order_json(row) for row in orders],
                "events": [dict(row) for row in events],
            }
