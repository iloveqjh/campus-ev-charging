"""Manually deliver synthetic device events to a loopback demo."""

from typing import Literal

from .device import MAX_SAFE_ENERGY_WH, Command, ConnectorReleased, FinalMeter, Receipt
from .store import DomainError, Store


EVENT_ACTIONS = {
    "start_confirmed": "start",
    "stop_confirmed": "stop",
    "final_meter": "stop",
    "connector_released": "stop",
}


class DelayedDemoDevice:
    def send(self, command: Command) -> Literal["submitted"]:
        return "submitted"


def replay_demo_event(store: Store, data: dict) -> dict:
    name = data.get("event")
    order_id = data.get("orderId")
    if not isinstance(name, str) or name not in EVENT_ACTIONS:
        raise DomainError(400, "invalid_demo_event", "请选择有效的模拟设备事件。")
    fields = {"event", "orderId", "energyWh"} if name == "final_meter" else {"event", "orderId"}
    if data.keys() != fields or not isinstance(order_id, str) or not 0 < len(order_id) <= 128:
        raise DomainError(400, "invalid_demo_event", "请提交有效的模拟事件和订单号。")
    energy = data.get("energyWh")
    if name == "final_meter" and (type(energy) is not int or not 0 <= energy <= MAX_SAFE_ENERGY_WH):
        raise DomainError(400, "invalid_demo_energy", "最终电量须为非负整数 Wh。")
    try:
        order_id.encode("utf-8")
    except UnicodeEncodeError as error:
        raise DomainError(400, "invalid_demo_event", "请提交有效的订单号。") from error

    command = store.latest_device_command(order_id, EVENT_ACTIONS[name])
    if command is None:
        raise DomainError(404, "demo_command_not_found", "这笔订单尚无对应的启停请求。")
    event_id = f"demo:{command.id}:{name}"
    if name == "final_meter":
        event = FinalMeter(event_id, command.order_id, command.connector_id, energy)
    elif name == "connector_released":
        event = ConnectorReleased(event_id, command.order_id, command.connector_id)
    else:
        event = Receipt(event_id, command.id, command.order_id, command.connector_id, command.action, True)
    return {"applied": store.apply_device_event(event)}
