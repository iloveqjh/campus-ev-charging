"""Vendor-neutral command and receipt types with a deterministic local simulator."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import uuid4


Action = Literal["start", "stop"]
Outcome = Literal["accept", "reject", "timeout"]
MAX_SAFE_ENERGY_WH = (1 << 53) - 1


@dataclass(frozen=True)
class Command:
    id: str
    order_id: str
    connector_id: str
    action: Action


@dataclass(frozen=True)
class Receipt:
    """Confirmed outcome. An accepted stop with energy also releases the connector."""

    event_id: str
    command_id: str
    order_id: str
    connector_id: str
    action: Action
    accepted: bool
    energy_wh: int | None = None


@dataclass(frozen=True)
class FinalMeter:
    """Final energy for this transaction, normalized to integer Wh."""

    event_id: str
    order_id: str
    connector_id: str
    energy_wh: int


@dataclass(frozen=True)
class ConnectorReleased:
    """The connector is available after this transaction's vehicle was removed."""

    event_id: str
    order_id: str
    connector_id: str


class DeviceAdapter(Protocol):
    def send(self, command: Command) -> Receipt | Literal["submitted"] | None:
        """Return a confirmation, an asynchronous submission, or None on timeout."""
        ...


class SimulatedDevice:
    def __init__(
        self, *, start: Outcome = "accept", stop: Outcome = "accept", energy_wh: int = 2400
    ):
        self.outcomes = {"start": start, "stop": stop}
        self.energy_wh = energy_wh

    def send(self, command: Command) -> Receipt | None:
        outcome = self.outcomes[command.action]
        if outcome == "timeout":
            return None
        accepted = outcome == "accept"
        return Receipt(
            event_id=uuid4().hex,
            command_id=command.id,
            order_id=command.order_id,
            connector_id=command.connector_id,
            action=command.action,
            accepted=accepted,
            energy_wh=self.energy_wh if accepted and command.action == "stop" else None,
        )
