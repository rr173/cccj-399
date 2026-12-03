"""运输交割（跨店调拨运单 / 承运人、收货方、发货方交接）。

本模块以 Mixin 形式挂到 :class:`~.domain.ESLService` 上，实现"跨店调拨电子价签
时货车分批交货"：

- 总部登记运单：一批**在发货店挂牌**的价签整批交承运人，整批离架进入在途；
- 承运人逐签登记已交给收货方，收货店逐签登记接受/拒收；两方记录可任意先后到达，
  双方就同一运单、价签、方向与接收方都确认后才在新门店新建挂牌；
- 拒收的签转为待退回：承运人与发货店（发货店已冻结时为总部仓库）都确认
  退回交接后才重新挂牌；
- 门店清退时的改向：尚未交割给收货店的签改为退回；应退给已冻结发货店的签
  改交总部仓库（须承运人与仓库均确认）；已交割到该店的签按原清退规则释放；
  退出门店的交接资料随清退清除，其他门店的运单继续有效。

所有事实都是事件日志中的新事件类型，沿用既有 SQLite 库、Lamport 时钟与命令锁；
事件重放即可恢复在途占用、交割结果与挂牌，不会留下半笔。
"""
from __future__ import annotations

import functools
from typing import Optional

from . import events as E
from .clock import LTime
from .errors import DomainError

# ---- 单签交接阶段 ----
ST_IN_TRANSIT = "IN_TRANSIT"
ST_RETURN_PENDING = "RETURN_PENDING"
ST_ACCEPTED = "ACCEPTED"
ST_RETURNED = "RETURNED"
ST_LEGACY = "CLEARED"          # 交割到已清退门店的签（不再跟踪）

# ---- 运单整体状态 ----
SHIP_IN_TRANSIT = "IN_TRANSIT"
SHIP_RETURNING = "RETURNING"
SHIP_COMPLETE = "COMPLETE"

# ---- 收货决定 ----
DEC_ACCEPT = "ACCEPT"
DEC_REJECT = "REJECT"
_DECISION_WORDS = {
    "ACCEPT": DEC_ACCEPT, "ACCEPTED": DEC_ACCEPT, "接收": DEC_ACCEPT,
    "REJECT": DEC_REJECT, "REJECTED": DEC_REJECT, "拒收": DEC_REJECT,
}

# ---- 退回接收方 ----
RETURN_SENDER = "SENDER"
RETURN_WAREHOUSE = "WAREHOUSE"

# ---- 退回交接参与方 ----
PARTY_CARRIER = "CARRIER"

# 总部仓库：未显式登记时按需自动建店（保留编号）。
DEFAULT_WAREHOUSE_ID = "HQ-WAREHOUSE"
DEFAULT_WAREHOUSE_NAME = "总部仓库"

_PERMIT_RESOLVED = frozenset({"COMPLETED", "REVOKED"})


def _serialized(fn):
    """复用域核心的命令串行化锁。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _lt(value):
    return LTime.parse(value) if value is not None else None


def _norm_ids(label_ids) -> list:
    if isinstance(label_ids, str):
        label_ids = [label_ids]
    if not isinstance(label_ids, (list, tuple)) or not label_ids:
        raise DomainError("MISSING_FIELD", "label_ids 必须是非空数组")
    out = []
    for lid in label_ids:
        if not isinstance(lid, str) or not lid:
            raise DomainError("BAD_LABEL_ID", f"非法价签编号: {lid!r}")
        if lid in out:
            raise DomainError("DUPLICATE_LABEL", f"运单内重复的价签 {lid}")
        out.append(lid)
    return out


class TransportMixin:
    """运输交割投影与命令（全部由事件重放得到）。"""

    # ------------------------------------------------------------------
    # 投影重置
    # ------------------------------------------------------------------
    def _reset_transport_projection(self) -> None:
        self.shipments: dict = {}            # shipment_id -> 运单
        self.transport_cases: dict = {}      # label_id -> 当前承运/退回中的单签
        self.shipment_records: dict = {}     # 业务编号 -> 归属（同号改内容拒绝）
        self.scheduled_stores: dict = {}     # store_id -> 角色登记（总部仓库）
        self.warehouse_store_id: Optional[str] = None
        self._retired_shipments: set = set()  # 已随清退删除、不得复用的运单号

    # ------------------------------------------------------------------
    # 总部仓库
    # ------------------------------------------------------------------
    def _allocate_warehouse_if_needed(self, reason: str) -> str:
        """取已登记的总部仓库；未登记时按保留编号自动建店。"""
        sid = self.warehouse_store_id
        if sid is not None and sid in self.stores and sid not in self.decommissioned:
            return sid
        for cand, info in self.scheduled_stores.items():
            if info.get("role") == "WAREHOUSE" and cand in self.stores \
                    and cand not in self.decommissioned:
                self.warehouse_store_id = cand
                return cand
        sid = DEFAULT_WAREHOUSE_ID
        if sid in self.decommissioned:
            raise DomainError("HQ_WAREHOUSE_UNAVAILABLE",
                              "总部仓库编号已被清退，无法接收退回的价签")
        if sid not in self.stores:
            self._emit(E.STORE_REGISTERED,
                       {"store_id": sid, "name": DEFAULT_WAREHOUSE_NAME})
        self._emit(E.SCHEDULED_STORE_REGISTERED,
                   {"store_id": sid, "role": "WAREHOUSE",
                    "scheduled_at": self._now_str(), "reason": reason})
        self.warehouse_store_id = sid
        return sid

    @_serialized
    def register_warehouse(self, store_id: Optional[str] = None,
                           name: str = DEFAULT_WAREHOUSE_NAME) -> dict:
        """指定（或按需创建）总部仓库，用于接收退给已冻结发货店的价签。"""
        store_id = store_id or DEFAULT_WAREHOUSE_ID
        if store_id in self.decommissioned:
            raise DomainError("HQ_WAREHOUSE_UNAVAILABLE",
                              f"门店 {store_id} 已清退，不能作为总部仓库")
        if store_id not in self.stores:
            self._emit(E.STORE_REGISTERED, {"store_id": store_id, "name": name})
        if self.scheduled_stores.get(store_id, {}).get("role") != "WAREHOUSE":
            self._emit(E.SCHEDULED_STORE_REGISTERED,
                       {"store_id": store_id, "role": "WAREHOUSE",
                        "scheduled_at": self._now_str(), "reason": "REGISTER"})
        self.warehouse_store_id = store_id
        self._sync_warehouse_alias()
        return self.get_warehouse()

    @_serialized
    def get_warehouse(self) -> dict:
        self._sync_warehouse_alias()
        sid = self.warehouse_store_id
        if sid is None:
            return {"warehouse_store_id": None, "registered": False}
        active = sid in self.stores and sid not in self.decommissioned
        return {
            "warehouse_store_id": sid,
            "registered": active,
            "name": (self.stores.get(sid) or {}).get("name", ""),
            "available_count": len(self._available_label_ids(sid)) if active else 0,
        }

    def _sync_warehouse_alias(self) -> None:
        if self.warehouse_store_id is None:
            for sid, info in self.scheduled_stores.items():
                if info.get("role") == "WAREHOUSE":
                    self.warehouse_store_id = sid
                    break

    def _on_ScheduledStoreRegistered(self, ev):
        p = ev["payload"]
        self.scheduled_stores[p["store_id"]] = {
            "store_id": p["store_id"], "role": p.get("role", ""),
            "scheduled_at": p.get("scheduled_at"),
        }
        if p.get("role") == "WAREHOUSE" and self.warehouse_store_id is None:
            self.warehouse_store_id = p["store_id"]

    # ------------------------------------------------------------------
    # 登记运单（整批离架，全有或全无）
    # ------------------------------------------------------------------
    @_serialized
    def register_shipment(self, shipment_id: Optional[str],
                          from_store_id: str, to_store_id: str, label_ids,
                          carrier_id: Optional[str] = None,
                          registered_at: Optional[str] = None) -> dict:
        label_ids = _norm_ids(label_ids)
        if not from_store_id or not to_store_id:
            raise DomainError("MISSING_FIELD", "发货店与收货店必填")
        if from_store_id == to_store_id:
            raise DomainError("SAME_STORE", "发货店与收货店必须不同")
        if not shipment_id:
            shipment_id = f"SHP-{self.node_id}-{self.clock.counter + 1:06d}"
        existing = self.shipments.get(shipment_id)
        if existing is not None:
            if (existing["from_store_id"] == from_store_id
                    and existing["to_store_id"] == to_store_id
                    and existing["label_ids"] == label_ids
                    and (carrier_id or existing.get("carrier_id")) ==
                    (existing.get("carrier_id") or carrier_id)):
                return self.get_shipment(shipment_id)  # 同编号同内容重送
            raise DomainError(
                "SHIPMENT_ID_CONFLICT",
                f"运单编号 {shipment_id} 已存在且内容不同，不能改写")
        if shipment_id in self._retired_shipments:
            raise DomainError(
                "SHIPMENT_ID_RETIRED",
                f"运单编号 {shipment_id} 属于已清退门店的交接资料，不能复用")

        self._require_shipment_store(from_store_id, "发货店")
        self._require_shipment_store(to_store_id, "收货店")

        for lid in label_ids:
            self._require_label(lid)
            occupied = self.shipment_by_label_get(lid)
            if occupied is not None:
                raise DomainError(
                    "LABEL_IN_SHIPMENT",
                    f"价签 {lid} 已在运输交割中（{occupied}），不能被另一张运单取走")
            aid = self.open_assignment.get(lid)
            if aid is None or self.assignments[aid]["store_id"] != from_store_id:
                where = (self.assignments[aid]["store_id"]
                         if aid is not None else None)
                raise DomainError(
                    "LABEL_NOT_AT_SENDER",
                    f"价签 {lid} 当前未挂在发货店 {from_store_id}"
                    + (f"（在 {where}）" if where else "（未挂牌）"))

        # 整批离架的下限校验：拒绝在发事件之前完成，一块不合格即整批拒绝。
        available = len(self._available_label_ids(from_store_id))
        leaving = 0
        for lid in label_ids:
            pid = self.open_permit_by_label.get(lid)
            p = self.permits.get(pid) if pid else None
            if p is None or p["status"] in _PERMIT_RESOLVED:
                leaving += 1
        floor = self.floors.get(from_store_id, 0)
        if available - leaving < floor:
            raise DomainError(
                "FLOOR_BREACH",
                f"门店 {self._store_display(from_store_id)} 最少可用下限为 {floor}，"
                f"整批 {len(label_ids)} 块签离架后可用数为 {available - leaving}，"
                "将跌破下限；整批拒绝且未留下任何变更")

        closed = [{"assignment_id": self.open_assignment[lid], "label_id": lid}
                  for lid in label_ids if lid in self.open_assignment]
        self._emit(
            E.SHIPMENT_REGISTERED,
            {"shipment_id": shipment_id, "store_id": from_store_id,
             "to_store_id": to_store_id, "label_ids": list(label_ids),
             "closed_assignments": closed,
             "carrier_id": carrier_id,
             "registered_at": registered_at or self._now_str()},
        )
        return self.get_shipment(shipment_id)

    def _require_shipment_store(self, store_id: str, role: str) -> None:
        rec = self.decommissioned.get(store_id)
        if rec is not None:
            raise DomainError("STORE_DECOMMISSIONED",
                              f"{role} {store_id} 已清退（{rec['state']}）")
        if store_id not in self.stores:
            raise DomainError("UNKNOWN_STORE", f"{role} {store_id} 不存在")

    def shipment_by_label_get(self, label_id: str):
        """价签当前被哪个未结束的交接占用（运单号或退回单号）。"""
        case = self.transport_cases.get(label_id)
        if case is not None and case["status"] in (ST_IN_TRANSIT, ST_RETURN_PENDING):
            return (f"运单 {case['shipment_id']}" if case["status"] == ST_IN_TRANSIT
                    else f"退回 {case.get('return_id')}")
        return None

    def _on_ShipmentRegistered(self, ev):
        p = ev["payload"]
        lt = LTime.parse(ev["ltime"])
        cases = []
        for lid in p["label_ids"]:
            case = self._blank_case(p["shipment_id"], lid,
                                    p["store_id"], p["to_store_id"])
            cases.append(case)
            self.transport_cases[lid] = case
        # 整批离架：关闭原挂牌（退回原因 shipped）。关闭关系随运单事件一起
        # 落盘，重放后原挂牌不会复活，也不会留下半笔在途。
        for closed in p.get("closed_assignments") or []:
            a = self.assignments.get(closed["assignment_id"])
            if a is not None and a["end"] is None:
                a["end"] = lt
                a["end_reason"] = "shipped"
                self._recompute_intervals(a["assignment_id"])
        for case in cases:
            aid = self.open_assignment.get(case["label_id"])
            if aid is not None and self.assignments.get(aid, {}).get("end") is not None:
                self.open_assignment.pop(case["label_id"], None)
        self.shipments[p["shipment_id"]] = {
            "shipment_id": p["shipment_id"],
            "from_store_id": p["store_id"],
            "to_store_id": p["to_store_id"],
            "carrier_id": p.get("carrier_id"),
            "registered_at": p.get("registered_at"),
            "ltime": lt,
            "label_ids": list(p["label_ids"]),
            "cases": cases,
            "closed_assignments": list(p.get("closed_assignments") or []),
            "status": SHIP_IN_TRANSIT,
        }
        self._recompute_shipment_status(p["shipment_id"])

    @staticmethod
    def _blank_case(shipment_id, label_id, from_store_id, to_store_id) -> dict:
        return {
            "shipment_id": shipment_id,
            "label_id": label_id,
            "from_store_id": from_store_id,
            "to_store_id": to_store_id,
            "status": ST_IN_TRANSIT,
            "decision": None,
            "carrier": None,                 # 正向：承运人 -> 收货方
            "receiver": None,                # 收货店接受/拒收记录
            "assignment_id": None,
            "return_id": None,
            "return_to": None,               # SENDER / WAREHOUSE
            "return_store_id": None,
            "return_carrier": None,
            "return_receiver_side": None,
            "history": [],
        }

    # ------------------------------------------------------------------
    # 承运人 / 收货店逐签登记
    # ------------------------------------------------------------------
    def _case_or_error(self, shipment_id: str, label_id: str) -> dict:
        case = self.transport_cases.get(label_id)
        if case is None or case["shipment_id"] != shipment_id:
            raise DomainError(
                "UNKNOWN_SHIPMENT_LABEL",
                f"运单 {shipment_id} 中没有在途价签 {label_id}")
        return case

    @_serialized
    def carrier_deliver(self, shipment_id: str, label_id: str,
                        direction: Optional[str] = None,
                        counterparty: Optional[str] = None,
                        record_id: Optional[str] = None,
                        message_id: Optional[str] = None,
                        recorded_at: Optional[str] = None) -> dict:
        """承运人登记"已把某块签交给收货方"。

        收货方由当前运送方向决定：正向交给收货店；退回交给发货店或总部仓库。
        可与收货店的记录任意先后到达。
        """
        case = self._case_or_error(shipment_id, label_id)
        if case["status"] in (ST_ACCEPTED, ST_RETURNED, ST_LEGACY):
            if record_id or message_id:
                existing = case.get("carrier") or {}
                if (record_id or message_id) == existing.get("record_id"):
                    return self.get_shipment(shipment_id)  # 重送幂等
            raise DomainError("SHIPMENT_ALREADY_SETTLED",
                              f"价签 {label_id} 的交接已完成，不能再登记承运交付")
        expected_dir = "FORWARD" if case["status"] == ST_IN_TRANSIT else "RETURN"
        direction = (direction or expected_dir).upper()
        if direction != expected_dir:
            raise DomainError(
                "DIRECTION_MISMATCH",
                f"价签 {label_id} 当前方向为 {expected_dir}，登记为 {direction}")
        target = (case["to_store_id"] if direction == "FORWARD"
                  else case["return_store_id"])
        counterparty = counterparty or target
        if counterparty != target:
            raise DomainError(
                "COUNTERPARTY_MISMATCH",
                f"价签 {label_id} 的{direction}接收方应为 {target}，不是 {counterparty}")
        if case["status"] == ST_RETURN_PENDING:
            if case["return_carrier"] is not None:
                return self.get_shipment(shipment_id)  # 重复登记视为重送
            slot, other = "return_carrier", "return_receiver_side"
            rid = record_id or message_id
            if rid is not None and case[other] is not None \
                    and case[other].get("record_id") == rid:
                raise DomainError("RECORD_ID_CONFLICT",
                                  f"交接记录编号 {rid} 已用于同一段交接的另一方")
        else:
            if case["carrier"] is not None:
                return self.get_shipment(shipment_id)  # 重复登记视为重送
            rid = record_id or message_id
            if rid is not None and case["receiver"] is not None \
                    and case["receiver"].get("record_id") == rid:
                raise DomainError("RECORD_ID_CONFLICT",
                                  f"交接记录编号 {rid} 已用于收货方记录")
        rid = rid or self._new_record_id("carrier")
        self._check_record_free(rid, shipment_id, label_id, "CARRIER_DELIVERY",
                                direction=direction)
        payload = {
            "shipment_id": shipment_id, "label_id": label_id,
            "store_id": counterparty, "direction": direction,
            "counterparty": counterparty, "record_id": rid,
            "recorded_at": recorded_at or self._now_str(),
        }
        # 若本记录使双方到齐，由本事件原子地完成挂牌。
        aid = self._forward_settle_id(case) if direction == "FORWARD" else None
        if direction == "FORWARD" and case["receiver"] is not None \
                and case["receiver"]["decision"] == DEC_ACCEPT:
            payload["assignment_id"] = aid
        if direction == "RETURN" and case["return_receiver_side"] is not None:
            payload["assignment_id"] = self._return_settle_id(case)
        self._emit(E.SHIPMENT_CARRIER_DELIVERED, payload)
        return self.get_shipment(shipment_id)

    def _check_record_free(self, rid, shipment_id, label_id, kind, **extra) -> None:
        """业务编号全局唯一：同编号重送由调用方先按原内容返回，这里拦改内容。"""
        if not rid:
            return
        seen = self.shipment_records.get(rid)
        if seen is None:
            return
        if (seen.get("shipment_id") == shipment_id
                and seen.get("label_id") == label_id
                and seen.get("kind") == kind
                and all(seen.get(k) == v for k, v in extra.items())):
            return
        raise DomainError(
            "RECORD_ID_CONFLICT",
            f"交接记录编号 {rid} 已用于其它运单/价签/交接内容")

    @_serialized
    def receiver_decide(self, shipment_id: str, label_id: str, decision: str,
                        record_id: Optional[str] = None,
                        message_id: Optional[str] = None,
                        recorded_at: Optional[str] = None) -> dict:
        """收货店逐签登记接受或拒收；决定作出后不可反改。"""
        case = self._case_or_error(shipment_id, label_id)
        decision = _DECISION_WORDS.get(str(decision or "").upper())
        if decision is None:
            raise DomainError("BAD_DECISION", "decision 只能是 ACCEPT 或 REJECT")
        if case["status"] != ST_IN_TRANSIT or case["receiver"] is not None:
            existing = case["receiver"] or {}
            seen = record_id or message_id
            same_decision = existing.get("decision") == decision
            # 原样重送（同决定、无编号或同编号）幂等；改决定一律拒绝。
            if same_decision and (seen is None
                                  or seen == existing.get("record_id")):
                return self.get_shipment(shipment_id)
            if seen and self.shipment_records.get(seen) is not None:
                raise DomainError(
                    "RECORD_ID_CONFLICT",
                    f"交接记录编号 {seen} 已用于其它运单/价签/决定")
            raise DomainError(
                "RECEIVER_ALREADY_DECIDED",
                f"价签 {label_id} 已有收货决定（{existing.get('decision') or case['decision'] or case['status']}），"
                "不能反改")
        rid = record_id or message_id
        if rid is not None and case["carrier"] is not None \
                and case["carrier"].get("record_id") == rid:
            raise DomainError("RECORD_ID_CONFLICT",
                              f"交接记录编号 {rid} 已用于承运人记录")
        if decision == DEC_ACCEPT:
            self._require_shipment_store(case["to_store_id"], "收货店")
        rid = rid or self._new_record_id("receiver")
        self._check_record_free(rid, shipment_id, label_id, "RECEIVER",
                                decision=decision)
        payload = {"shipment_id": shipment_id, "label_id": label_id,
                   "store_id": case["to_store_id"], "decision": decision,
                   "record_id": rid,
                   "recorded_at": recorded_at or self._now_str()}
        if decision == DEC_ACCEPT:
            if case["carrier"] is not None:
                payload["assignment_id"] = self._forward_settle_id(case)
            self._emit(E.SHIPMENT_RECEIVED, payload)
        else:
            return_id = f"RET-{shipment_id}-{label_id}"
            return_to, return_store = self._return_target_for(
                case, reason="RECEIVER_REJECTED")
            payload.update({"return_id": return_id, "return_to": return_to,
                            "return_store_id": return_store})
            self._emit(E.SHIPMENT_REJECTED, payload)
        return self.get_shipment(shipment_id)

    @_serialized
    def confirm_return(self, shipment_id: str, label_id: str, party: str,
                       counterparty: Optional[str] = None,
                       record_id: Optional[str] = None,
                       message_id: Optional[str] = None,
                       recorded_at: Optional[str] = None) -> dict:
        """退回交接确认：承运人与退回接收方各报一次，到齐才重新挂牌。"""
        case = self._case_or_error(shipment_id, label_id)
        if case["status"] != ST_RETURN_PENDING:
            raise DomainError(
                "NOT_RETURNING",
                f"价签 {label_id} 当前不在退回交接中（{case['status']}）")
        party = str(party or "").upper()
        target = case["return_store_id"]
        expected_party = RETURN_WAREHOUSE if case["return_to"] == RETURN_WAREHOUSE \
            else RETURN_SENDER
        if party not in (PARTY_CARRIER, expected_party):
            raise DomainError(
                "BAD_PARTY",
                f"退回接收方为 {case['return_to']}，party 只能是 CARRIER 或 "
                f"{expected_party}")
        counterparty = counterparty or target
        if counterparty != target:
            raise DomainError("COUNTERPARTY_MISMATCH",
                              f"退回接收方应为 {target}，不是 {counterparty}")
        slot = "return_carrier" if party == PARTY_CARRIER else "return_receiver_side"
        rid = record_id or message_id
        existing = case.get(slot)
        if existing is not None:
            if rid is None or existing.get("record_id") == rid:
                return self.get_shipment(shipment_id)  # 重送幂等
            raise DomainError("RECORD_ID_CONFLICT",
                              f"交接记录编号 {rid} 与既有退回确认冲突")
        other = "return_receiver_side" if slot == "return_carrier" else "return_carrier"
        if rid is not None and case.get(other) is not None \
                and case[other].get("record_id") == rid:
            raise DomainError("RECORD_ID_CONFLICT",
                              f"交接记录编号 {rid} 已用于同一段交接的另一方")
        rid = rid or self._new_record_id("return")
        self._check_record_free(rid, shipment_id, label_id, "RETURN_CONFIRM",
                                party=party)
        payload = {"shipment_id": shipment_id, "label_id": label_id,
                   "store_id": target, "return_id": case["return_id"],
                   "party": party, "counterparty": target, "record_id": rid,
                   "recorded_at": recorded_at or self._now_str()}
        if case.get(other) is not None:
            payload["assignment_id"] = self._return_settle_id(case)
        self._emit(E.SHIPMENT_RETURN_CONFIRMED, payload)
        return self.get_shipment(shipment_id)

    @staticmethod
    def _forward_settle_id(case: dict) -> str:
        return f"asg-ship-{case['shipment_id']}-{case['label_id']}"

    @staticmethod
    def _return_settle_id(case: dict) -> str:
        return f"asg-ret-{case['return_id']}-{case['label_id']}"

    def _new_record_id(self, prefix: str) -> str:
        return f"{prefix}-{self.clock.counter + 1:06d}-{self.clock.node}"

    def _return_target_for(self, case: dict, reason: str):
        """退回接收方：发货店仍营业则退发货店，否则退总部仓库。"""
        sender = case["from_store_id"]
        if sender in self.stores and sender not in self.decommissioned:
            return RETURN_SENDER, sender
        return RETURN_WAREHOUSE, self._allocate_warehouse_if_needed(reason)

    # ------------------------------------------------------------------
    # 事件应用
    # ------------------------------------------------------------------
    def _on_ShipmentCarrierDelivered(self, ev):
        p = ev["payload"]
        case = self.transport_cases.get(p["label_id"])
        if case is None:
            return
        fact = {"record_id": p["record_id"], "direction": p["direction"],
                "counterparty": p["counterparty"],
                "recorded_at": p.get("recorded_at")}
        self.shipment_records[p["record_id"]] = {
            "shipment_id": p["shipment_id"], "label_id": p["label_id"],
            "kind": "CARRIER_DELIVERY", "direction": p["direction"]}
        if p["direction"] == "FORWARD" and case["status"] == ST_IN_TRANSIT:
            if case["carrier"] is None:
                case["carrier"] = fact
        elif p["direction"] == "RETURN" and case["status"] == ST_RETURN_PENDING:
            if case["return_carrier"] is None:
                case["return_carrier"] = fact
        case["history"].append({"kind": "CARRIER_DELIVERED", **fact})
        self._maybe_assign(case, p.get("assignment_id"), ev)
        self._recompute_shipment_status(case["shipment_id"])

    def _on_ShipmentReceived(self, ev):
        p = ev["payload"]
        case = self.transport_cases.get(p["label_id"])
        if case is None:
            return
        self.shipment_records[p["record_id"]] = {
            "shipment_id": p["shipment_id"], "label_id": p["label_id"],
            "kind": "RECEIVER", "decision": p.get("decision")}
        if case["status"] == ST_IN_TRANSIT and case["receiver"] is None:
            case["receiver"] = {"record_id": p["record_id"],
                                "decision": DEC_ACCEPT,
                                "recorded_at": p.get("recorded_at")}
            case["decision"] = DEC_ACCEPT
            case["history"].append({"kind": "RECEIVER_ACCEPTED",
                                    "record_id": p["record_id"],
                                    "recorded_at": p.get("recorded_at")})
        self._maybe_assign(case, p.get("assignment_id"), ev)
        self._recompute_shipment_status(case["shipment_id"])

    def _on_ShipmentRejected(self, ev):
        p = ev["payload"]
        case = self.transport_cases.get(p["label_id"])
        if case is None or case["status"] != ST_IN_TRANSIT:
            return
        self.shipment_records[p["record_id"]] = {
            "shipment_id": p["shipment_id"], "label_id": p["label_id"],
            "kind": "RECEIVER", "decision": DEC_REJECT}
        case["receiver"] = {"record_id": p["record_id"],
                            "decision": DEC_REJECT,
                            "recorded_at": p.get("recorded_at")}
        case["decision"] = DEC_REJECT
        case["status"] = ST_RETURN_PENDING
        case["return_id"] = p["return_id"]
        case["return_to"] = p["return_to"]
        case["return_store_id"] = p["return_store_id"]
        case["return_carrier"] = None
        case["return_receiver_side"] = None
        case["history"].append({"kind": "RECEIVER_REJECTED",
                                "record_id": p["record_id"],
                                "recorded_at": p.get("recorded_at"),
                                "return_to": p["return_to"],
                                "return_store_id": p["return_store_id"]})
        self._recompute_shipment_status(case["shipment_id"])

    def _on_ShipmentReturnConfirmed(self, ev):
        p = ev["payload"]
        case = self.transport_cases.get(p["label_id"])
        if case is None:
            return
        fact = {"record_id": p["record_id"], "party": p["party"],
                "counterparty": p["counterparty"],
                "recorded_at": p.get("recorded_at")}
        self.shipment_records[p["record_id"]] = {
            "shipment_id": p["shipment_id"], "label_id": p["label_id"],
            "kind": "RETURN_CONFIRM", "party": p["party"]}
        if case["status"] == ST_RETURN_PENDING:
            if p["party"] == PARTY_CARRIER:
                if case["return_carrier"] is None:
                    case["return_carrier"] = fact
            else:
                if case["return_receiver_side"] is None:
                    case["return_receiver_side"] = fact
            case["history"].append({"kind": "RETURN_CONFIRMED", **fact})
            self._maybe_assign(case, p.get("assignment_id"), ev)
        else:
            case["history"].append({"kind": "RETURN_CONFIRMED_LATE", **fact})
        self._recompute_shipment_status(case["shipment_id"])

    def _maybe_assign(self, case: dict, assignment_id, ev: dict) -> None:
        """双方到齐且事件携带挂牌单号时，由该事件原子地新建挂牌。"""
        if not assignment_id:
            return
        if case["status"] == ST_IN_TRANSIT:
            if case["carrier"] is None or case["receiver"] is None \
                    or case["receiver"]["decision"] != DEC_ACCEPT:
                return
            if case["carrier"]["counterparty"] != case["to_store_id"]:
                return
            case["status"] = ST_ACCEPTED
            store_id = case["to_store_id"]
        elif case["status"] == ST_RETURN_PENDING:
            if case["return_carrier"] is None \
                    or case["return_receiver_side"] is None:
                return
            case["status"] = ST_RETURNED
            store_id = case["return_store_id"]
        else:
            return
        case["assignment_id"] = assignment_id
        if assignment_id not in self.assignments:
            self._record_transport_assignment(case, assignment_id, store_id,
                                              ev["ltime"])
        self._recompute_shipment_status(case["shipment_id"])

    def _record_transport_assignment(self, case: dict, assignment_id: str,
                                     store_id: str, ltime: dict) -> None:
        """与 LabelAssigned 相同的投影，但使用所属事件的逻辑时间。"""
        a = {
            "assignment_id": assignment_id,
            "label_id": case["label_id"],
            "store_id": store_id,
            "start": LTime.parse(ltime),
            "end": None,
            "end_reason": None,
        }
        self.assignments[assignment_id] = a
        self.open_assignment[a["label_id"]] = assignment_id
        self.intervals_by_assignment.setdefault(assignment_id, [])

    def _recompute_shipment_status(self, shipment_id: str) -> None:
        sh = self.shipments.get(shipment_id)
        if sh is None:
            return
        statuses = [c["status"] for c in sh["cases"]]
        if all(s in (ST_ACCEPTED, ST_RETURNED, ST_LEGACY) for s in statuses):
            sh["status"] = SHIP_COMPLETE
        elif any(s in (ST_RETURN_PENDING, ST_RETURNED) for s in statuses):
            sh["status"] = SHIP_RETURNING
        else:
            sh["status"] = SHIP_IN_TRANSIT

    # ------------------------------------------------------------------
    # 门店清退改向（在清理数据库前调用；事件以仍在营业的一方归属，可存活）
    # ------------------------------------------------------------------
    def _redirect_transport_for_decommission(self, store_id: str) -> None:
        """清退冻结后、清理前，改向仍在进行的交接并清除退出方记录。

        以 ``store_id`` 为仍在营业的一方（发货方 / 收货方 / 退回接收方）的
        自包含延续事件落盘；原运单事件随后会被清退删除，重启重放即由延续
        事件恢复。同一方向重复调用按 ``redirect_action`` 幂等。
        """
        snapshots = []
        for sh in list(self.shipments.values()):
            for case in list(sh["cases"]):
                if case["status"] in (ST_IN_TRANSIT, ST_RETURN_PENDING):
                    snapshots.append((sh, case))
        for sh, case in snapshots:
            action = None
            if case["to_store_id"] == store_id:
                if case["status"] == ST_IN_TRANSIT:
                    action = "RECEIVER_DECOMMISSIONED"
                elif case["status"] == ST_RETURN_PENDING:
                    action = "CLEAR_RECEIVER_RECORDS"
            elif case["from_store_id"] == store_id:
                if case["status"] == ST_RETURN_PENDING \
                        and case["return_to"] == RETURN_SENDER:
                    action = "SENDER_DECOMMISSIONED"
                elif case["status"] == ST_IN_TRANSIT:
                    action = "SENDER_IN_TRANSIT"
            if action is None:
                continue
            if action in (case.get("redirect_actions") or []):
                # 同一改向动作已由仍在营业的一方重放恢复：重复受理同一
                # 门店清退时不得重复改写；另一方随后清退仍需再次改向。
                continue
            self._emit_redirect_event(sh, case, store_id, action)

    def _emit_redirect_event(self, sh: dict, case: dict, store_id: str,
                             action: str) -> None:
        """写自包含的延续事件；退出方的门店归属、记录与承运信息一并清除。

        承运人事实（不含承运人编号/记录单号/门店编号）予以保留，因为它是
        承运人侧的交接记录，不属于退出门店资料；记录单号来自退出门店时
        会触发新交接的编号冲突，可能把旧资料带回来，故一律不带出。
        """
        # 退出方的门店编号、单号与记录一律不带入延续事件；只保留仍营业
        # 一方的交接事实。这样清退后数据库中不会残留该店（或更早已清退
        # 门店）的标识。
        from_store = self._live_store(case["from_store_id"])
        original_to = self._live_store(case["to_store_id"])
        closed = [
            ca for ca in (sh.get("closed_assignments") or [])
            if self.assignments.get(ca.get("assignment_id"), {}).get("store_id")
            != store_id]
        data = {
            "shipment_id": sh["shipment_id"],
            "label_id": case["label_id"],
            "from_store_id": from_store,
            "original_to_store_id": original_to,
            "status": case["status"],
            "decision": case["decision"],
            "carrier": case["carrier"],
            "receiver": case["receiver"],
            "return_id": case["return_id"],
            "return_to": case["return_to"],
            "return_store_id": case["return_store_id"],
            "return_receiver_side": case["return_receiver_side"],
            "shipment_ltime": sh["ltime"].to_dict() if sh.get("ltime") else None,
            "closed_assignments": closed,
            "action": action,
            "store_id": self._redirect_owner(case, store_id, action),
        }
        # 承运人记录若以退出方为接收方，属于与退出方之间的交接资料，
        # 不能带入新交接；以仍在营业一方为接收方的记录予以保留。
        carrier_fact = case["carrier"]
        if carrier_fact is not None and carrier_fact.get("counterparty") == store_id:
            carrier_fact = None
        return_carrier_fact = case["return_carrier"]
        if return_carrier_fact is not None \
                and return_carrier_fact.get("counterparty") == store_id:
            return_carrier_fact = None
        data["carrier"] = carrier_fact
        data["return_carrier"] = return_carrier_fact
        if action == "RECEIVER_DECOMMISSIONED":
            return_to, return_store = self._return_target_for(
                case, reason="REDIRECTED_RETURN")
            data.update({
                "status": ST_RETURN_PENDING,
                "decision": DEC_REJECT,
                "receiver": None,
                "carrier": None,
                "return_id": f"RET-{sh['shipment_id']}-{case['label_id']}",
                "return_to": return_to,
                "return_store_id": return_store,
                "return_carrier": None,
                "return_receiver_side": None,
                "store_id": return_store,
            })
        elif action == "CLEAR_RECEIVER_RECORDS":
            data.update({"receiver": None,
                         "return_carrier": case["return_carrier"],
                         "store_id": case["return_store_id"]})
        elif action == "SENDER_DECOMMISSIONED":
            warehouse = self._allocate_warehouse_if_needed("RETURN_TO_WAREHOUSE")
            data.update({
                "return_to": RETURN_WAREHOUSE,
                "return_store_id": warehouse,
                # 退回接收方改为总部仓库：原发货店的确认不保留；承运人此前
                # 登记的"交给发货店"也不再满足"承运人与仓库均确认"。
                "return_carrier": None,
                "return_receiver_side": None,
                "store_id": warehouse,
            })
        elif action == "SENDER_IN_TRANSIT":
            data["store_id"] = case["to_store_id"]
        self._emit(E.SHIPMENT_REDIRECTED, data)

    def _live_store(self, store_id):
        """仍在营业则返回编号，否则 None（不把已清退门店写回事件）。"""
        if store_id in self.stores and store_id not in self.decommissioned:
            return store_id
        return None

    def _redirect_owner(self, case: dict, store_id: str, action: str) -> str:
        if action in ("RECEIVER_DECOMMISSIONED",):
            return case["from_store_id"]
        if action in ("SENDER_DECOMMISSIONED", "SENDER_IN_TRANSIT"):
            return case["to_store_id"]
        return case["return_store_id"]

    def _on_ShipmentRedirected(self, ev):
        p = ev["payload"]
        shipment = self.shipments.get(p["shipment_id"])
        if shipment is None:
            shipment = {
                "shipment_id": p["shipment_id"],
                "from_store_id": p["from_store_id"],
                "to_store_id": p.get("original_to_store_id"),
                "carrier_id": None,
                "registered_at": None,
                "ltime": _lt(p.get("shipment_ltime")),
                "label_ids": [],
                "cases": [],
                "closed_assignments": list(p.get("closed_assignments") or []),
                "status": SHIP_IN_TRANSIT,
            }
            self.shipments[p["shipment_id"]] = shipment
            for closed in shipment["closed_assignments"]:
                a = self.assignments.get(closed.get("assignment_id"))
                if a is not None and a["end"] is None:
                    a["end"] = _lt(p.get("shipment_ltime")) or LTime.parse(ev["ltime"])
                    a["end_reason"] = "shipped"
                    self._recompute_intervals(a["assignment_id"])
                self.open_assignment.pop(closed.get("label_id"), None)
        shipment.setdefault("label_ids", [])
        case = self.transport_cases.get(p["label_id"])
        if case is None:
            case = self._blank_case(p["shipment_id"], p["label_id"],
                                    p["from_store_id"],
                                    p.get("original_to_store_id"))
            self.transport_cases[p["label_id"]] = case
            shipment["cases"].append(case)
        if p["action"] in (case.get("redirect_actions") or []):
            return  # 重复的改向事件
        if p["label_id"] not in shipment["label_ids"]:
            shipment["label_ids"].append(p["label_id"])
        shipment["label_ids"].sort(key=lambda lid: (
            {c["label_id"]: i for i, c in enumerate(shipment["cases"])}.get(lid, 0)))
        for key in ("status", "decision", "carrier", "receiver", "return_id",
                    "return_to", "return_store_id", "return_carrier",
                    "return_receiver_side"):
            case[key] = p.get(key)
        case["status"] = p["status"]
        case["redirect_action"] = p["action"]
        case["redirect_actions"] = list(case.get("redirect_actions") or []) \
            + [p["action"]]
        case["history"].append({"kind": "REDIRECTED", "action": p["action"],
                                "recorded_at": None})
        # 退出方的记录不得参与新交接：承运人记录保留，接收侧记录已清空。
        self._recompute_shipment_status(p["shipment_id"])

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @_serialized
    def get_shipment(self, shipment_id: str) -> dict:
        sh = self.shipments.get(shipment_id)
        if sh is None:
            raise DomainError("UNKNOWN_SHIPMENT", f"运单 {shipment_id} 不存在")
        return self._public_shipment(sh)

    @_serialized
    def list_shipments(self, store_id: Optional[str] = None,
                       status: Optional[str] = None) -> list:
        out = []
        for sh in self.shipments.values():
            if store_id is not None and store_id not in (
                    sh["from_store_id"], sh["to_store_id"]):
                continue
            if status is not None and sh.get("status") != status:
                continue
            out.append(self._public_shipment(sh))
        out.sort(key=lambda s: (s["registered_ltime"]["counter"]
                                if s.get("registered_ltime") else 0,
                                s["shipment_id"]))
        return out

    @_serialized
    def get_label_shipment_status(self, label_id: str) -> dict:
        case = self.transport_cases.get(label_id)
        if case is None:
            return {"label_id": label_id, "in_transport": False}
        return {"label_id": label_id,
                "in_transport": case["status"] in (ST_IN_TRANSIT,
                                                   ST_RETURN_PENDING),
                "case": self._public_case(case)}

    def _public_shipment(self, sh: dict) -> dict:
        cases = [self._public_case(c) for c in sh["cases"]]
        awaiting = sorted({a for c in cases for a in c["awaiting"]})
        return {
            "shipment_id": sh["shipment_id"],
            "from_store_id": sh["from_store_id"],
            "to_store_id": sh["to_store_id"],
            "carrier_id": sh.get("carrier_id"),
            "status": sh.get("status"),
            "registered_at": sh.get("registered_at"),
            "registered_ltime": self._lt_dict(sh.get("ltime")),
            "label_count": len(sh["label_ids"]),
            "accepted_count": sum(1 for c in cases
                                  if c["status"] == ST_ACCEPTED),
            "returned_count": sum(1 for c in cases
                                  if c["status"] == ST_RETURNED),
            "in_transit_count": sum(1 for c in cases
                                    if c["status"] == ST_IN_TRANSIT),
            "returning_count": sum(1 for c in cases
                                   if c["status"] == ST_RETURN_PENDING),
            "awaiting": awaiting,
            "labels": cases,
        }

    def _public_case(self, c: dict) -> dict:
        awaiting = []
        if c["status"] == ST_IN_TRANSIT:
            if c["carrier"] is None:
                awaiting.append("CARRIER_DELIVERY")
            if c["receiver"] is None:
                awaiting.append("RECEIVER_DECISION")
        elif c["status"] == ST_RETURN_PENDING:
            if c["return_carrier"] is None:
                awaiting.append("CARRIER_RETURN")
            if c["return_receiver_side"] is None:
                awaiting.append("WAREHOUSE_RETURN"
                                if c["return_to"] == RETURN_WAREHOUSE
                                else "SENDER_RETURN")
        return {
            "label_id": c["label_id"],
            "status": c["status"],
            "decision": c["decision"],
            "carrier": c["carrier"],
            "receiver": c["receiver"],
            "assignment_id": c["assignment_id"],
            "return_id": c["return_id"],
            "return_to": c["return_to"],
            "return_store_id": c["return_store_id"],
            "return_carrier": c["return_carrier"],
            "return_receiver_side": c["return_receiver_side"],
            "redirect_action": c.get("redirect_action"),
            "awaiting": awaiting,
        }

    def _transport_snapshot(self) -> dict:
        return {
            "shipments": [self._public_shipment(sh) for sh in
                          sorted(self.shipments.values(),
                                 key=lambda s: s["shipment_id"])],
            "warehouse": self.get_warehouse(),
        }
