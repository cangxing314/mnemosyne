"""铁匠铺的一口价、排期和可用材料由存档规则决定。"""

from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.memory.models import MemoryEvent
from app.world.actions import execute_action
from app.world.models import ActionReceipt, ForgeOrder, ForgeStock

WorkKey = Literal["dagger", "sickle"]
ForgePreset = Literal["spare", "reserved_only"]
FORGE_WORK = {
    "dagger": {"name": "打一把铁匕首", "price": 30, "iron": 1},
    "sickle": {"name": "修镰刀", "price": 12, "iron": 1},
}
DAY_NAMES = ("今日", "明日")
DEFAULT_AVAILABLE_IRON = 2
DEFAULT_RESERVED_IRON = 1
QUOTE_ACTION = "forge_quote"
CONFIRM_ACTION = "forge_confirm"


def seed_forge_demo(session: Session, save_id: int, preset: ForgePreset) -> None:
    session.add(ForgeStock(save_id=save_id, available_iron=int(preset == "spare"),
                          reserved_iron=DEFAULT_RESERVED_IRON))
    session.add(ForgeOrder(save_id=save_id, work_key="dagger", status="queued", delivery_day=0,
                          price=FORGE_WORK["dagger"]["price"]))


def _orders(session: Session, save_id: int) -> list[ForgeOrder]:
    return list(session.scalars(select(ForgeOrder).where(ForgeOrder.save_id == save_id).order_by(ForgeOrder.id)))


def _order_view(order: ForgeOrder) -> dict:
    return {"id": order.id, "work_key": order.work_key, "name": FORGE_WORK[order.work_key]["name"],
            "status": order.status, "delivery_day": order.delivery_day, "price": order.price}


def forge_view(session: Session, save_id: int | None) -> dict:
    stock = session.get(ForgeStock, save_id) if save_id is not None else None
    pending = (session.get(ActionReceipt, (save_id, stock.pending_quote_id))
               if stock and stock.pending_quote_id else None)
    return {
        "catalog": FORGE_WORK,
        "available_iron": stock.available_iron if stock else DEFAULT_AVAILABLE_IRON,
        "reserved_iron": stock.reserved_iron if stock else DEFAULT_RESERVED_IRON,
        "orders": [_order_view(order) for order in _orders(session, save_id)] if save_id is not None else [],
        "pending_quote": pending.result if pending else None,
    }


def _plan(orders: list[ForgeOrder], available_iron: int, work_key: WorkKey,
          max_copper: int | None, due_day: int | None, pause_order_id: int | None) -> dict:
    work = FORGE_WORK[work_key]
    queued = [order for order in orders if order.status == "queued"]
    pause_order = next((order for order in queued if order.id == pause_order_id), None)
    if pause_order_id is not None and (pause_order is None or pause_order.work_key == work_key):
        return {"ok": False, "code": "forge_unknown_order"}
    if any(order.work_key == work_key for order in queued):
        return {"ok": False, "code": "forge_already_scheduled"}
    if max_copper is not None and work["price"] > max_copper:
        return {"ok": False, "code": "forge_over_budget", "price": work["price"], "max_copper": max_copper}
    if work["iron"] > available_iron:
        return {"ok": False, "code": "forge_no_iron"}

    slots_taken = {order.delivery_day for order in queued if order is not pause_order}
    latest_day = due_day if due_day is not None else len(DAY_NAMES) - 1
    delivery_day = next((day for day in range(latest_day + 1) if day not in slots_taken), None)
    if delivery_day is None:
        return {"ok": False, "code": "forge_no_slot"}
    return {
        "ok": True, "code": "forge_quoted", "work_key": work_key, "name": work["name"],
        "price": work["price"], "iron": work["iron"], "delivery_day": delivery_day,
        "max_copper": max_copper, "due_day": due_day,
        "pause_order": _order_view(pause_order) if pause_order else None,
    }


def quote_work(save_id: int, action_id: str, source_event_id: int | None, *, work_key: WorkKey,
               quote: str, max_copper: int | None, due_day: int | None, pause_order_id: int | None) -> dict:
    args = {"source_event_id": source_event_id, "work_key": work_key, "quote": quote,
            "max_copper": max_copper, "due_day": due_day, "pause_order_id": pause_order_id}

    def apply(session):
        source = session.get(MemoryEvent, source_event_id) if source_event_id is not None else None
        if source is None or source.save_id != save_id or source.kind != "player_turn":
            return {"ok": False, "code": "forge_invalid_quote"}
        excerpt = quote.strip()
        if not excerpt or excerpt not in source.text:
            return {"ok": False, "code": "forge_invalid_quote"}

        stock = session.get(ForgeStock, save_id)
        available = stock.available_iron if stock else DEFAULT_AVAILABLE_IRON
        plan = _plan(_orders(session, save_id), available, work_key, max_copper, due_day, pause_order_id)
        if not plan["ok"]:
            if stock is not None:
                stock.pending_quote_id = None
            return plan
        if stock is None:
            stock = ForgeStock(save_id=save_id, available_iron=DEFAULT_AVAILABLE_IRON,
                               reserved_iron=DEFAULT_RESERVED_IRON)
            session.add(stock)
        stock.pending_quote_id = action_id
        return {**plan, "quote_id": action_id, "source_event_id": source.id, "source_quote": excerpt}

    return execute_action(save_id, action_id, QUOTE_ACTION, args, apply)


def confirm_work(save_id: int, action_id: str, quote_id: str) -> dict:
    def apply(session):
        stock = session.get(ForgeStock, save_id)
        orders = _orders(session, save_id)
        previous = next((order for order in orders if order.quote_id == quote_id), None)
        if previous is not None:
            return {"ok": True, "code": "forge_already_confirmed", "order": _order_view(previous)}
        if stock is None or quote_id != stock.pending_quote_id:
            return {"ok": False, "code": "forge_quote_inactive"}
        receipt = session.get(ActionReceipt, (save_id, quote_id))
        if receipt is None or receipt.name != QUOTE_ACTION or receipt.result.get("code") != "forge_quoted":
            return {"ok": False, "code": "forge_quote_inactive"}

        quote = receipt.result
        pause_order_id = quote["pause_order"]["id"] if quote["pause_order"] else None
        plan = _plan(orders, stock.available_iron, quote["work_key"], quote["max_copper"],
                     quote["due_day"], pause_order_id)
        stock.pending_quote_id = None
        if not plan["ok"] or any(plan[key] != quote[key] for key in ("price", "iron", "delivery_day")):
            return {"ok": False, "code": "forge_quote_changed"}

        paused = next((order for order in orders if order.id == pause_order_id), None)
        if paused is not None:
            paused.status = "paused"
        order = ForgeOrder(save_id=save_id, work_key=quote["work_key"], status="queued",
                          delivery_day=quote["delivery_day"], price=quote["price"], quote_id=quote_id)
        session.add(order)
        stock.available_iron -= quote["iron"]
        session.flush()
        return {
            "ok": True, "code": "forge_confirmed", "quote_id": quote_id, "order": _order_view(order),
            "paused_order_id": pause_order_id, "available_iron": stock.available_iron,
            "reserved_iron": stock.reserved_iron, "source_event_id": quote["source_event_id"],
        }

    return execute_action(save_id, action_id, CONFIRM_ACTION, {"quote_id": quote_id}, apply)
