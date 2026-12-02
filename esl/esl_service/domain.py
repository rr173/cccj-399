"""领域核心：换价、展签移交、写入确认（补票）、纠正、理赔、门店清退。

设计要点
========
1. 事件溯源：每个命令先落事件日志再应用到内存投影；重启后重放恢复，
   因此"重启后还能跟踪消费者凭据"，也绝不会"拿当前价格倒算旧显示"。
2. 同一块物理签任一时刻最多一个未关闭的租用（挂牌点）。
3. 改价单生命周期：PENDING -> CONFIRMED / REJECTED。
   - 门店只能为"当前挂在本店"的标签开价；标签退回/调拨后，
     旧门店再开新价一律 REJECTED（禁止旧门店继续生成新的上架价）。
   - 例外（离线当天改价）：改价单携带门店本地逻辑时间，若该时间落在
     此门店某个已关闭租用的 [start, end] 窗口内，说明是退回前离线开的单，
     允许补录为 PENDING。
4. 写入确认可迟到（补票）：即使总部已收到退回/调拨消息，只要改价单有效，
   确认仍被接受，显示区间补入旧租用期的历史。
5. 显示区间（历史展示批）只由"已确认写入"产生。
6. 理赔依据按 (物理签, 门店) 隔离。
7. 终态价与待发送价即使数值相同，也以状态区分。
8. 门店清退：受理即冻结该店；冻结后旧终端改价、确认、更正、理赔一律拒绝，
   门店编号不可再注册。清退只保留冻结时尚待付的付款单（付款编号、门店编号、
   金额、付款状态），清退完成后该店资料不可从旧查询/全量状态/事件日志/
   SQLite 文件或中间文件恢复，其余门店照常工作。
"""
from __future__ import annotations

import threading
import uuid

from . import events as E
from .clock import LTime, LamportClock
from .store import COMPLETED, FROZEN, PAYMENT_PENDING, PAYMENT_SETTLED, EventStore

PENDING = "PENDING"
CONFIRMED = "CONFIRMED"
REJECTED = "REJECTED"

CLAIM_VALID = "VALID"
CLAIM_INVALID = "INVALID"

# ---- 检修许可状态机 ----
# ISSUED             许可已签发（可用性已扣除），终端尚未回报开工
# REVOKE_REQUESTED   总部已请求撤销、等待终端裁定（可用性仍扣除）
# STARTED            终端已实际开工（开工回报已被总部收到，或撤销被终端拒绝）
# COMPLETED          收到实际完工回报 -> 许可解除，可用性恢复（终态）
# REVOKED            收到终端确认作废且无法再开工 -> 许可解除，可用性恢复（终态）
PERMIT_ISSUED = "ISSUED"
PERMIT_REVOKE_REQUESTED = "REVOKE_REQUESTED"
PERMIT_STARTED = "STARTED"
PERMIT_COMPLETED = "COMPLETED"
PERMIT_REVOKED = "REVOKED"

PERMIT_RESOLVED = {PERMIT_COMPLETED, PERMIT_REVOKED}

# 本次只考虑总部与一个维修终端；未显式指定终端时使用该固定终端号。
DEFAULT_MAINT_TERMINAL = "TERM-MAINT-1"

# 终端回报类型 -> 事件类型
PERMIT_REPORT_EVENTS = {
    "START": E.PERMIT_START_REPORTED,
    "COMPLETE": E.PERMIT_COMPLETE_REPORTED,
    "REVOKE_ACK": E.PERMIT_REVOKE_CONFIRMED,
    "REVOKE_DENIED": E.PERMIT_REVOKE_DENIED,
}


class DomainError(Exception):
    """业务校验失败。code 供 API 层映射 HTTP 状态码。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _serialized(fn):
    """命令/查询串行化：清退与其它操作并发时按实际受理顺序落定。"""
    import functools

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _lt(value) -> LTime | None:
    return LTime.parse(value) if value is not None else None


def yuan_to_cents(price) -> int:
    """价格一律以"分"存储与比较，避免浮点误差。"""
    if isinstance(price, bool):
        raise ValueError("价格必须是数字")
    if isinstance(price, int):
        return price * 100
    if isinstance(price, float):
        return int(round(price * 100))
    if isinstance(price, str):
        return int(round(float(price) * 100))
    raise ValueError(f"非法价格: {price!r}")


class ESLService:
    def __init__(self, event_store: EventStore, node_id: str = "hq"):
        self.event_store = event_store
        self.node_id = node_id
        self.clock = LamportClock(node_id)
        # 命令串行化：清退与付款登记/结清并发时，按实际受理顺序落定。
        self._lock = threading.RLock()
        # ---- 投影（全部由事件重放得到）----
        self.stores: dict = {}
        self.labels: dict = {}
        self.assignments: dict = {}          # assignment_id -> 租用
        self.open_assignment: dict = {}      # label_id -> assignment_id（未关闭）
        self.changes: dict = {}              # change_id -> 改价单
        self.confirmations: dict = {}        # confirmation_id -> 已接受确认
        self.rejected_confirmations: dict = {}
        self.intervals: dict = {}            # interval_id -> 显示区间
        self.intervals_by_assignment: dict = {}
        self.corrections: dict = {}
        self.claims: dict = {}               # ticket_id -> 消费者凭据
        # ---- 清退 / 付款（清退完成后仍保留的最小事实）----
        self.decommissioned: dict = {}       # store_id -> {store_id,state,...}
        self.payments: dict = {}             # payment_id -> {payment_id,store_id,amount_cents,status}
        self.claim_payments: dict = {}       # claim_id -> payment_id（清退后删除）
        # ---- 检修许可 / 门店下限（全部由事件重放得到）----
        self.floors: dict = {}               # store_id -> 最少可用价签数（缺省 0）
        self.permits: dict = {}              # permit_id -> 许可投影
        self.open_permit_by_label: dict = {}  # label_id -> 未解除 permit_id
        self.permit_messages: dict = {}      # 终端回报 message_id -> {permit_id,kind}（重送去重）
        # 重启：先载入清退登记（决定冻结/不可再注册），再重放事件日志
        self._reload_from_store()
        # 中断恢复：FROZEN 的清退从冻结阶段继续完成。
        # 防御性检查：已标 COMPLETED 但库中仍有该店事件时，同样重新清理，
        # 以免重启后从残留事件把资料“复活”。
        for store_id, rec in list(self.decommissioned.items()):
            if rec["state"] == FROZEN:
                try:
                    self._complete_decommission(store_id)
                except Exception:
                    # 恢复失败时保持 FROZEN（数据库/投影仍可看到未完成），
                    # 绝不报告完成；再次重启或显式受理会继续重试。
                    pass
            elif rec["state"] == COMPLETED and self._has_store_events(store_id):
                try:
                    self._complete_decommission(store_id, force=True)
                except Exception:
                    pass

    def _reload_from_store(self) -> None:
        """按数据库中的事实重建全部内存投影（重启与清理失败回滚共用）。"""
        self.stores.clear()
        self.assignments.clear()
        self.open_assignment.clear()
        self.changes.clear()
        self.confirmations.clear()
        self.rejected_confirmations.clear()
        self.intervals.clear()
        self.intervals_by_assignment.clear()
        self.corrections.clear()
        self.claims.clear()
        self.floors.clear()
        self.permits.clear()
        self.open_permit_by_label.clear()
        self.permit_messages.clear()
        self.decommissioned = self.event_store.decommission_records()
        self.payments = {p["payment_id"]: p
                         for p in self.event_store.list_payments()}
        self.claim_payments = self.event_store.claim_payment_links()
        floor = self.event_store.get_meta("clock_floor")
        if floor:
            self.clock.counter = max(self.clock.counter, int(floor))
        for ev in self.event_store.load_all():
            self.clock.observe(LTime.parse(ev["ltime"]))
            self._apply(ev)
        for label_id, aid in list(self.open_assignment.items()):
            if aid not in self.assignments:
                self.open_assignment.pop(label_id, None)

    # ------------------------------------------------------------------
    # 事件发射与应用
    # ------------------------------------------------------------------
    def _emit(self, event_type: str, payload: dict, observe=()) -> dict:
        for t in observe:
            if t is not None:
                self.clock.observe(LTime.parse(t))
        lt = self.clock.tick()
        ev = {
            "event_id": f"{self.node_id}-{lt.counter}",
            "type": event_type,
            "ltime": lt.to_dict(),
            "payload": payload,
        }
        self.event_store.append(ev)
        self._apply(ev)
        return ev

    def _apply(self, ev: dict) -> None:
        handler = getattr(self, "_on_" + ev["type"], None)
        if handler is None:
            raise DomainError("UNKNOWN_EVENT", f"未知事件类型 {ev['type']}")
        handler(ev)

    # ------------------------------------------------------------------
    # 门店 / 标签登记
    # ------------------------------------------------------------------
    @_serialized
    def register_store(self, store_id: str, name: str = "") -> dict:
        if store_id in self.decommissioned:
            raise DomainError(
                "STORE_DECOMMISSIONED",
                f"门店 {store_id} 已清退，原门店编号不能再注册")
        if store_id in self.stores:
            return self.stores[store_id]
        self._emit(E.STORE_REGISTERED, {"store_id": store_id, "name": name})
        return self.stores[store_id]

    @_serialized
    def register_label(self, label_id: str, note: str = "") -> dict:
        if label_id in self.labels:
            return self.labels[label_id]
        self._emit(E.LABEL_REGISTERED, {"label_id": label_id, "note": note})
        return self.labels[label_id]

    def _on_StoreRegistered(self, ev):
        p = ev["payload"]
        self.stores[p["store_id"]] = {"store_id": p["store_id"], "name": p.get("name", "")}

    def _on_LabelRegistered(self, ev):
        p = ev["payload"]
        self.labels[p["label_id"]] = {"label_id": p["label_id"], "note": p.get("note", "")}

    # ------------------------------------------------------------------
    # 展签移交：挂牌 / 退回 / 调拨
    # ------------------------------------------------------------------
    @_serialized
    def assign_label(self, label_id: str, store_id: str,
                     assignment_id: str | None = None, reported_ltime=None) -> dict:
        self._require_label(label_id)
        self._require_active_store(store_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is not None:
            current = self.assignments[open_id]
            if current["store_id"] == store_id and (assignment_id in (None, open_id)):
                return current  # 幂等重放
            raise DomainError(
                "LABEL_ALREADY_ASSIGNED",
                f"标签 {label_id} 仍挂在 {self._store_display(current['store_id'])}，"
                "请先退回或调拨",
            )
        # 自动挂牌单号由单调递增的逻辑时钟派生：即使清退删除了旧单号，
        # 后续也不会复用同一编号（避免把新租用误认成旧租用）。
        assignment_id = assignment_id or f"asg-{label_id}-{self.clock.counter + 1}"
        if assignment_id in self.assignments:
            existing = self.assignments[assignment_id]
            if existing["store_id"] == store_id and existing["end"] is None:
                return existing
            raise DomainError(
                "ASSIGNMENT_ID_REUSED",
                f"挂牌单号 {assignment_id} 已被使用，请换一个单号",
            )
        self._emit(
            E.LABEL_ASSIGNED,
            {"assignment_id": assignment_id, "label_id": label_id, "store_id": store_id},
            observe=[reported_ltime],
        )
        return self.assignments[assignment_id]

    @_serialized
    def return_label(self, label_id: str, store_id: str | None = None,
                     reason: str = "returned", reported_ltime=None) -> dict:
        self._require_label(label_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is None:
            raise DomainError("LABEL_NOT_ASSIGNED", f"标签 {label_id} 当前未挂牌")
        a = self.assignments[open_id]
        if store_id is not None and a["store_id"] != store_id:
            raise DomainError(
                "STORE_MISMATCH",
                f"标签 {label_id} 挂在 {self._store_display(a['store_id'])}，不是 {store_id}",
            )
        # 下限预检：必须在发出任何事件之前完成，拒绝则不留变更。
        self._check_removal_floor(a)
        self._emit(
            E.LABEL_RETURNED,
            {"assignment_id": open_id, "label_id": label_id,
             "store_id": a["store_id"], "reason": reason},
            observe=[reported_ltime],
        )
        return self.assignments[open_id]

    @_serialized
    def transfer_label(self, label_id: str, to_store_id: str,
                       assignment_id: str | None = None, reported_ltime=None) -> dict:
        """调拨：退回当前门店并挂到另一家店（同一块签任一时刻只有一个挂牌点）。

        整个调拨在发出第一个事件前完成全部校验（含源店下限与新单号冲突），
        因此被拒绝的调拨不会留下"已退回未挂牌"的部分变更。
        带未解除检修许可的签随物理签走：源店移除不改变其可用数（本就不计），
        目标店挂牌后仍不可用；目标店挂牌只会增加/不变可用数，不可能跌破下限。
        """
        self._require_label(label_id)
        self._require_active_store(to_store_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is None:
            raise DomainError("LABEL_NOT_ASSIGNED", f"标签 {label_id} 当前未挂牌")
        a = self.assignments[open_id]
        # 新挂牌单号必须在"退回之后"仍可用：这里在发出任何事件前按最终状态
        # 严格预检（含调用方把源租用单号当新单号、或与其它租用撞号），
        # 保证 assign 阶段不会再因单号冲突失败而留下已退回的部分变更。
        if assignment_id is not None and assignment_id in self.assignments:
            raise DomainError(
                "ASSIGNMENT_ID_REUSED",
                f"挂牌单号 {assignment_id} 已被使用，请换一个单号",
            )
        self._check_removal_floor(a)
        self.return_label(label_id, reason="transferred", reported_ltime=reported_ltime)
        return self.assign_label(label_id, to_store_id, assignment_id=assignment_id,
                                 reported_ltime=reported_ltime)

    def _check_removal_floor(self, assignment: dict) -> None:
        """退回/调出标签对源店可用数量的下限校验。

        可用 = 在架且没有未解除检修许可。带未解除许可的签签发时已扣除，
        移除它不改变可用数；普通可用签被移除会使可用数减一，减后仍须 >= 下限。
        """
        label_id = assignment["label_id"]
        store_id = assignment["store_id"]
        pid = self.open_permit_by_label.get(label_id)
        p = self.permits.get(pid) if pid else None
        if p is not None and p["status"] not in PERMIT_RESOLVED:
            return
        available = len(self._available_label_ids(store_id))
        floor = self.floors.get(store_id, 0)
        if available - 1 < floor:
            raise DomainError(
                "FLOOR_BREACH",
                f"门店 {self._store_display(store_id)} 的最少可用价签下限为 {floor}，"
                f"退回/调出标签 {label_id} 后可用数为 {available - 1}，将跌破下限；"
                "操作已拒绝且未留下任何变更",
            )

    def _available_label_ids(self, store_id: str) -> list:
        """某店当前"可用"的在架标签：已挂牌且无未解除检修许可。"""
        out = []
        for label_id, aid in self.open_assignment.items():
            a = self.assignments.get(aid)
            if a is None or a["store_id"] != store_id:
                continue
            pid = self.open_permit_by_label.get(label_id)
            p = self.permits.get(pid) if pid else None
            if p is not None and p["status"] not in PERMIT_RESOLVED:
                continue  # 有未解除许可：不可用
            out.append(label_id)
        return sorted(out)

    def _on_LabelAssigned(self, ev):
        p = ev["payload"]
        a = {
            "assignment_id": p["assignment_id"],
            "label_id": p["label_id"],
            "store_id": p["store_id"],
            "start": LTime.parse(ev["ltime"]),
            "end": None,
            "end_reason": None,
        }
        self.assignments[a["assignment_id"]] = a
        self.open_assignment[a["label_id"]] = a["assignment_id"]
        self.intervals_by_assignment.setdefault(a["assignment_id"], [])

    def _on_LabelReturned(self, ev):
        p = ev["payload"]
        a = self.assignments[p["assignment_id"]]
        a["end"] = LTime.parse(ev["ltime"])
        a["end_reason"] = p.get("reason", "returned")
        self.open_assignment.pop(a["label_id"], None)
        # 关闭该租用最后一段显示区间
        self._recompute_intervals(a["assignment_id"])

    # ------------------------------------------------------------------
    # 换价：创建改价单（门店当天可离线开单）
    # ------------------------------------------------------------------
    @_serialized
    def create_price_change(self, change_id: str, store_id: str, label_id: str,
                            price_cents: int, change_ltime=None) -> dict:
        if change_id in self.changes:
            return self.changes[change_id]  # 幂等
        self._require_active_store(store_id)
        self._require_label(label_id)
        clt = _lt(change_ltime)

        assignment = self._authorized_assignment(store_id, label_id, clt)
        if assignment is None:
            # 旧门店/无关门店试图生成新的上架价：拒绝并留痕
            self._emit(
                E.PRICE_CHANGE_REJECTED,
                {"change_id": change_id, "store_id": store_id, "label_id": label_id,
                 "price_cents": price_cents,
                 "change_ltime": clt.to_dict() if clt else None,
                 "reason": "STORE_DOES_NOT_HOLD_LABEL"},
                observe=[clt],
            )
            return self.changes[change_id]

        self._emit(
            E.PRICE_CHANGE_CREATED,
            {"change_id": change_id, "store_id": store_id, "label_id": label_id,
             "assignment_id": assignment["assignment_id"],
             "price_cents": price_cents,
             "change_ltime": clt.to_dict() if clt else None},
            observe=[clt],
        )
        return self.changes[change_id]

    def _authorized_assignment(self, store_id: str, label_id: str,
                               clt: LTime | None) -> dict | None:
        """判断门店是否有权为该标签开价。

        - 标签当前挂在本店：可以。
        - 标签已退回/调拨：仅当改价单的逻辑时间落在本店某个已关闭租用
          的 [start, end] 窗口内（退回前离线开的单），允许补录。
        - 否则：无权（禁止旧门店继续生成新的上架价）。
        """
        open_id = self.open_assignment.get(label_id)
        if open_id is not None and self.assignments[open_id]["store_id"] == store_id:
            return self.assignments[open_id]
        if clt is not None:
            candidates = [
                a for a in self.assignments.values()
                if a["label_id"] == label_id and a["store_id"] == store_id
                and a["end"] is not None
                and a["start"].key() <= clt.key() <= a["end"].key()
            ]
            if candidates:
                return candidates[-1]
        return None

    def _on_PriceChangeCreated(self, ev):
        p = ev["payload"]
        self.changes[p["change_id"]] = {
            "change_id": p["change_id"],
            "store_id": p["store_id"],
            "label_id": p["label_id"],
            "assignment_id": p["assignment_id"],
            "price_cents": p["price_cents"],
            "change_ltime": _lt(p.get("change_ltime")),
            "status": PENDING,
            "confirmation_id": None,
            "rejected_reason": None,
        }

    def _on_PriceChangeRejected(self, ev):
        p = ev["payload"]
        self.changes[p["change_id"]] = {
            "change_id": p["change_id"],
            "store_id": p["store_id"],
            "label_id": p["label_id"],
            "assignment_id": None,
            "price_cents": p["price_cents"],
            "change_ltime": _lt(p.get("change_ltime")),
            "status": REJECTED,
            "confirmation_id": None,
            "rejected_reason": p.get("reason", "STORE_DOES_NOT_HOLD_LABEL"),
        }

    # ------------------------------------------------------------------
    # 手持机写入确认（可迟到 = 补票）
    # ------------------------------------------------------------------
    @_serialized
    def confirm_write(self, confirmation_id: str, terminal_id: str, store_id: str,
                      label_id: str, price_cents: int, write_ltime,
                      change_id: str | None = None, change_ltime=None,
                      terminal_seq: int | None = None) -> dict:
        if confirmation_id in self.confirmations:
            return self.confirmations[confirmation_id]  # 幂等
        if confirmation_id in self.rejected_confirmations:
            return self.rejected_confirmations[confirmation_id]
        wlt = _lt(write_ltime)
        if wlt is None:
            raise DomainError("MISSING_WRITE_LTIME", "写入确认必须携带逻辑时间")
        rec = self.decommissioned.get(store_id)
        if rec is not None:
            # 已受理清退：旧终端的确认一律拒绝，且**不落事件**（避免把
            # 终端号/单据号等资料重新写回数据库）。
            raise DomainError(
                "STORE_FROZEN",
                f"门店 {store_id} 已受理清退（{rec['state']}），写入确认不再受理"
                "（如该确认早于冻结送达，请在受理清退前接收）")
        # 未被清退的门店也必须仍登记在册（防止任意门店编号写资料）
        self._require_store(store_id)

        # 1) 解析改价单；未知改价单可凭确认中携带的信息补录
        change = self.changes.get(change_id) if change_id else None
        if change is None:
            if change_id is None or change_ltime is None:
                return self._reject_confirmation(
                    confirmation_id, terminal_id, store_id, label_id, price_cents,
                    wlt, "UNKNOWN_CHANGE",
                    "确认引用的改价单不存在，且未携带可补录的改价单信息",
                )
            # 补录可能因门店清退而被拒，此时仍按拒绝留痕
            self.create_price_change(change_id, store_id, label_id, price_cents,
                                     change_ltime=change_ltime)
            if change_id in self.changes:
                change = self.changes[change_id]
        if change is None:
            return self._reject_confirmation(
                confirmation_id, terminal_id, store_id, label_id, price_cents,
                wlt, "UNKNOWN_CHANGE",
                "改价单无法补录（门店未持有标签或无有效租用）",
                change_id=change_id)

        # 2) 校验确认与改价单一致
        problem = None
        if change["status"] == REJECTED:
            problem = ("CHANGE_REJECTED", "改价单已被拒绝（旧门店无权开价），确认无效")
        elif change["store_id"] != store_id or change["label_id"] != label_id:
            problem = ("CHANGE_MISMATCH", "确认与改价单的门店/标签不一致")
        elif change["price_cents"] != price_cents:
            problem = ("PRICE_MISMATCH", "确认价格与改价单不一致")
        elif change["status"] == CONFIRMED:
            problem = ("CHANGE_ALREADY_CONFIRMED", "改价单已被其它确认写入")
        if problem:
            return self._reject_confirmation(
                confirmation_id, terminal_id, store_id, label_id, price_cents,
                wlt, problem[0], problem[1], change_id=change_id,
            )

        # 3) 接受（即使标签此时已退回/调拨他店 —— 迟到的补票）
        self._emit(
            E.WRITE_CONFIRMED,
            {"confirmation_id": confirmation_id, "terminal_id": terminal_id,
             "terminal_seq": terminal_seq, "store_id": store_id, "label_id": label_id,
             "change_id": change["change_id"], "assignment_id": change["assignment_id"],
             "price_cents": price_cents, "write_ltime": wlt.to_dict()},
            observe=[wlt],
        )
        return self.confirmations[confirmation_id]

    def _reject_confirmation(self, confirmation_id, terminal_id, store_id, label_id,
                             price_cents, wlt, code, message, change_id=None) -> dict:
        self._emit(
            E.CONFIRMATION_REJECTED,
            {"confirmation_id": confirmation_id, "terminal_id": terminal_id,
             "store_id": store_id, "label_id": label_id, "price_cents": price_cents,
             "change_id": change_id, "write_ltime": wlt.to_dict(),
             "reason": code, "message": message},
            observe=[wlt],
        )
        return self.rejected_confirmations[confirmation_id]

    def _on_WriteConfirmed(self, ev):
        p = ev["payload"]
        conf = {
            "confirmation_id": p["confirmation_id"],
            "terminal_id": p["terminal_id"],
            "terminal_seq": p.get("terminal_seq"),
            "store_id": p["store_id"],
            "label_id": p["label_id"],
            "change_id": p["change_id"],
            "assignment_id": p["assignment_id"],
            "price_cents": p["price_cents"],
            "write_ltime": _lt(p["write_ltime"]),
            "status": "ACCEPTED",
        }
        self.confirmations[conf["confirmation_id"]] = conf
        change = self.changes[p["change_id"]]
        change["status"] = CONFIRMED
        change["confirmation_id"] = conf["confirmation_id"]
        # 产生一段"已核对"的显示区间（历史展示批）
        interval = {
            "interval_id": f"iv-{conf['confirmation_id']}",
            "assignment_id": p["assignment_id"],
            "label_id": p["label_id"],
            "store_id": p["store_id"],
            "price_cents": p["price_cents"],
            "start": conf["write_ltime"],
            "end": None,
            "confirmation_id": conf["confirmation_id"],
            "corrected": False,
            "correction_id": None,
        }
        self.intervals[interval["interval_id"]] = interval
        lst = self.intervals_by_assignment.setdefault(p["assignment_id"], [])
        lst.append(interval)
        self._recompute_intervals(p["assignment_id"])

    def _on_ConfirmationRejected(self, ev):
        p = ev["payload"]
        self.rejected_confirmations[p["confirmation_id"]] = {
            "confirmation_id": p["confirmation_id"],
            "terminal_id": p["terminal_id"],
            "store_id": p["store_id"],
            "label_id": p["label_id"],
            "price_cents": p["price_cents"],
            "change_id": p.get("change_id"),
            "write_ltime": _lt(p["write_ltime"]),
            "status": "REJECTED",
            "reason": p["reason"],
            "message": p.get("message", ""),
        }

    def _recompute_intervals(self, assignment_id: str) -> None:
        """按写入逻辑时间重排区间并修复边界（支持迟到的确认乱序插入）。"""
        lst = self.intervals_by_assignment.get(assignment_id, [])
        lst.sort(key=lambda iv: (iv["start"].key(), iv["confirmation_id"]))
        a = self.assignments[assignment_id]
        for i, iv in enumerate(lst):
            if i + 1 < len(lst):
                iv["end"] = lst[i + 1]["start"]
            else:
                iv["end"] = a["end"]  # 租用未关闭时为 None（展示中）

    # ------------------------------------------------------------------
    # 总部纠正历史展示批
    # ------------------------------------------------------------------
    @_serialized
    def correct_interval(self, correction_id: str, interval_id: str,
                         action: str = "VOID", replacement_price_cents: int | None = None,
                         reason: str = "") -> dict:
        if correction_id in self.corrections:
            return self.corrections[correction_id]
        if interval_id not in self.intervals:
            raise DomainError("UNKNOWN_INTERVAL", f"显示区间 {interval_id} 不存在")
        if action not in ("VOID", "REPLACE"):
            raise DomainError("BAD_ACTION", "action 只能是 VOID 或 REPLACE")
        if action == "REPLACE" and replacement_price_cents is None:
            raise DomainError("MISSING_REPLACEMENT", "REPLACE 必须给出替代价格")
        self._require_active_store(self.intervals[interval_id]["store_id"])
        iv = self.intervals[interval_id]
        self._emit(
            E.INTERVAL_CORRECTED,
            {"correction_id": correction_id, "interval_id": interval_id,
             "label_id": iv["label_id"], "store_id": iv["store_id"],
             "action": action, "replacement_price_cents": replacement_price_cents,
             "reason": reason},
        )
        return self.corrections[correction_id]

    def _on_IntervalCorrected(self, ev):
        p = ev["payload"]
        corr = {
            "correction_id": p["correction_id"],
            "interval_id": p["interval_id"],
            "label_id": p["label_id"],
            "store_id": p["store_id"],
            "action": p["action"],
            "replacement_price_cents": p.get("replacement_price_cents"),
            "reason": p.get("reason", ""),
        }
        self.corrections[corr["correction_id"]] = corr
        iv = self.intervals[p["interval_id"]]
        iv["corrected"] = True
        iv["correction_id"] = corr["correction_id"]

    # ------------------------------------------------------------------
    # 消费者凭据（理赔）
    # ------------------------------------------------------------------
    @_serialized
    def file_claim(self, ticket_id: str, store_id: str, label_id: str,
                   claimed_price_cents: int, seen_ltime=None) -> dict:
        """登记消费者凭据。只有"曾实际展示且未被纠正"的价格可作为理赔依据。"""
        if ticket_id in self.claims:
            return self.claims[ticket_id]  # 幂等
        rec = self.decommissioned.get(store_id)
        if rec is not None:
            raise DomainError(
                "STORE_DECOMMISSIONED",
                f"门店 {store_id} 已清退，不再登记该店理赔凭据")
        self._require_store(store_id)
        self._require_label(label_id)
        slt = _lt(seen_ltime)
        basis = [
            iv["interval_id"]
            for iv in self.intervals.values()
            if iv["label_id"] == label_id and iv["store_id"] == store_id
            and not iv["corrected"]
            and iv["price_cents"] == claimed_price_cents
            and (slt is None or self._covers(iv, slt))
        ]
        basis.sort()
        status = CLAIM_VALID if basis else CLAIM_INVALID
        self._emit(
            E.CLAIM_FILED,
            {"ticket_id": ticket_id, "store_id": store_id, "label_id": label_id,
             "claimed_price_cents": claimed_price_cents,
             "seen_ltime": slt.to_dict() if slt else None,
             "status": status, "basis_interval_ids": basis},
            observe=[slt],
        )
        return self.claims[ticket_id]

    @staticmethod
    def _covers(interval: dict, t: LTime) -> bool:
        if not (interval["start"].key() <= t.key()):
            return False
        end = interval["end"]
        return end is None or t.key() <= end.key()

    def _on_ClaimFiled(self, ev):
        p = ev["payload"]
        self.claims[p["ticket_id"]] = {
            "ticket_id": p["ticket_id"],
            "store_id": p["store_id"],
            "label_id": p["label_id"],
            "claimed_price_cents": p["claimed_price_cents"],
            "seen_ltime": _lt(p.get("seen_ltime")),
            "status": p["status"],
            "basis_interval_ids": list(p["basis_interval_ids"]),
        }

    # ------------------------------------------------------------------
    # 门店清退：付款登记 / 结清 / 冻结 / 完成
    # ------------------------------------------------------------------
    @_serialized
    def register_payment(self, payment_id: str, store_id: str, claim_id: str,
                         amount_cents: int) -> dict:
        """凭有效理赔凭据登记待付款项。一个有效理赔只对应一笔付款。

        付款编号可由 caller 指定（总部给出），需在该门店内唯一。
        """
        if not payment_id or not store_id or not claim_id:
            raise DomainError("MISSING_FIELD", "付款编号、门店编号与凭据号必填")
        existing = self.payments.get(payment_id)
        if existing is not None:
            if (self.claim_payments.get(claim_id) == payment_id
                    and existing["store_id"] == store_id
                    and int(existing["amount_cents"]) == int(amount_cents)):
                return self._public_payment(existing)  # 幂等重放
            raise DomainError(
                "PAYMENT_ID_CONFLICT",
                f"付款编号 {payment_id} 已被其他登记占用")
        if claim_id in self.claim_payments:
            raise DomainError(
                "CLAIM_ALREADY_PAID",
                f"理赔 {claim_id} 已登记付款 {self.claim_payments[claim_id]}，不能重复登记")
        rec = self.decommissioned.get(store_id)
        if rec is not None:
            # 清退受理即冻结：冻结之后才受理的登记不接受（冻结前的已进快照）。
            raise DomainError(
                "STORE_FROZEN",
                f"门店 {store_id} 已受理清退（{rec['state']}），不再登记新的待付款项")
        self._require_store(store_id)
        claim = self.claims.get(claim_id)
        if claim is None:
            raise DomainError("UNKNOWN_CLAIM", f"理赔凭据 {claim_id} 不存在")
        if claim["status"] != CLAIM_VALID:
            raise DomainError(
                "CLAIM_NOT_VALID", f"理赔凭据 {claim_id} 无效，不能登记待付款项")
        if claim["store_id"] != store_id:
            raise DomainError(
                "CLAIM_STORE_MISMATCH",
                f"理赔凭据 {claim_id} 属于门店 {claim['store_id']}，不是 {store_id}")
        if int(amount_cents) <= 0:
            raise DomainError("BAD_AMOUNT", "金额必须为正")
        # 付款单与原凭据的关联只保存在可清理的 claim_payments 表中，
        # 清退完成后删除；payments 表仅有 payment_id/store_id/amount/status。
        rec_pay = {"payment_id": payment_id, "store_id": store_id,
                   "amount_cents": int(amount_cents), "status": PAYMENT_PENDING}
        self.event_store.register_payment_record(rec_pay, claim_id)
        self.claim_payments[claim_id] = payment_id
        self.payments[payment_id] = dict(rec_pay)
        return self._public_payment(self.payments[payment_id])

    @_serialized
    def settle_payment(self, payment_id: str) -> dict:
        """登记结清（只改状态，不对接真实支付渠道）。"""
        p = self.payments.get(payment_id)
        if p is None:
            raise DomainError("UNKNOWN_PAYMENT", f"付款 {payment_id} 不存在")
        if p["status"] == PAYMENT_SETTLED:
            return self._public_payment(p)  # 重复结清幂等
        # 冻结时尚待付的记录在清退后仍保留，因此结清在清退前后都可受理；
        # 受理顺序由命令锁串行化：冻结前受理的结清已反映在快照里。
        self.event_store.set_payment_status(payment_id, PAYMENT_SETTLED)
        p["status"] = PAYMENT_SETTLED
        return self._public_payment(p)

    @_serialized
    def decommission_store(self, store_id: str) -> dict:
        """受理门店清退：冻结 -> （当前请求内）清理 -> 完成。

        返回结果前完成所有清理与验证；中断则留 FROZEN 供重启后续做。
        `GET /api/decommissions/{store_id}` 可随时查看 FROZEN/COMPLETED。
        """
        rec = self.decommissioned.get(store_id)
        if rec is not None and rec["state"] == COMPLETED:
            return self._public_decommission(store_id)  # 幂等
        if rec is None:
            # 已被清退却丢失登记的数据库不视为可清退，避免把它当作新店。
            self._require_store(store_id)
            pending = [
                {"payment_id": p["payment_id"], "amount_cents": p["amount_cents"]}
                for p in self.payments.values()
                if p["store_id"] == store_id and p["status"] == PAYMENT_PENDING
            ]
            started = self._now_str()
            floor = max(self.clock.counter,
                        max([ev["ltime"]["counter"]
                             for ev in self.event_store.load_all()] or [0]))
            # 冻结与待付快照在同一事务提交：随后崩溃也能恢复。
            self.event_store.freeze_store(store_id, started, pending, floor)
            self.decommissioned[store_id] = {
                "store_id": store_id, "state": FROZEN,
                "started_at": started, "finished_at": None}
            # 清退只保留冻结时尚待付的记录（此前已结清的付款单不保留）。
            keep = {p["payment_id"] for p in pending}
            self.payments = {
                pid: p for pid, p in self.payments.items()
                if p["store_id"] != store_id or pid in keep}
        self._complete_decommission(store_id)
        return self._public_decommission(store_id)

    def _has_store_events(self, store_id: str) -> bool:
        # 检修许可事件按新约定在清退后保留（物理签事实），不属于"残留的本店资料"。
        return any(isinstance(ev["payload"], dict)
                   and ev["type"] not in E.PERMIT_EVENT_TYPES
                   and ev["payload"].get("store_id") == store_id
                   for ev in self.event_store.load_all())

    def _complete_decommission(self, store_id: str, force: bool = False) -> None:
        """从冻结阶段的快照继续清理；全部验证成功后才标记 COMPLETED。

        可重复执行（重启/中断后）：冻结时仍待付的付款单是唯一保留依据。
        顺序：先清理数据库，再（在回调中）清理内存投影并验证，最后才写完成。
        任何一步失败，投影与数据库保持可重放一致，清退停在 FROZEN。
        """
        rec = self.decommissioned[store_id]
        if rec["state"] == COMPLETED and not force:
            return
        snapshot = self.event_store.pending_snapshot(store_id)
        expected_ids = [p["payment_id"] for p in snapshot]

        expected = []
        for exp in snapshot:
            got = self.payments.get(exp["payment_id"])
            if got is None:
                raise DomainError("PAYMENT_SNAPSHOT_LOST",
                                  f"待付记录丢失: {exp['payment_id']}")
            expected.append({"payment_id": exp["payment_id"],
                             "amount_cents": int(exp["amount_cents"])})
        stale = [p["payment_id"] for p in self.payments.values()
                 if p["store_id"] == store_id and p["payment_id"] not in expected_ids]
        if stale:
            raise DomainError("PAYMENT_SNAPSHOT_MISMATCH",
                              "冻结后出现未经快照的付款: " + ",".join(sorted(stale)))

        other_names = [s.get("name", "") for s in self.stores.values()
                       if s["store_id"] != store_id and s.get("name")]

        def finish_projection():
            self._purge_projection(store_id)
            self._verify_purged(store_id, expected_ids)

        try:
            self.event_store.purge_store(
                store_id, other_names, expected, self._now_str(),
                finish_projection, fail_hook=self._purge_fail_hook,
                already_completed=(rec["state"] == COMPLETED))
            self.decommissioned[store_id]["state"] = COMPLETED
            if rec.get("finished_at") is None:
                self.decommissioned[store_id]["finished_at"] = self._now_str()
        except Exception:
            # 失败时不报告完成；以数据库为准重建投影，避免继续从内存
            # 提供数据库已删除的资料（或反之）。残留的 FROZEN 登记保证
            # 重启后从当前阶段继续，而不是重新冻结丢失快照。
            self._reload_from_store()
            raise

    def _purge_projection(self, store_id: str) -> None:
        self.stores.pop(store_id, None)
        # 门店下限是门店资料，随清退清除；检修许可属于物理签事实，保留。
        self.floors.pop(store_id, None)
        for cid in [c["change_id"] for c in self.changes.values()
                    if c["store_id"] == store_id]:
            self.changes.pop(cid, None)
        for cid in [c["confirmation_id"] for c in self.confirmations.values()
                    if c["store_id"] == store_id]:
            self.confirmations.pop(cid, None)
        for cid in [c["confirmation_id"] for c in self.rejected_confirmations.values()
                    if c["store_id"] == store_id]:
            self.rejected_confirmations.pop(cid, None)
        for iv_id in [i["interval_id"] for i in self.intervals.values()
                      if i["store_id"] == store_id]:
            iv = self.intervals.pop(iv_id, None)
            if iv is not None:
                lst = self.intervals_by_assignment.get(iv["assignment_id"], [])
                if iv in lst:
                    lst.remove(iv)
        for cid in [c["correction_id"] for c in self.corrections.values()
                    if c["store_id"] == store_id]:
            self.corrections.pop(cid, None)
        for tid in [t["ticket_id"] for t in self.claims.values()
                    if t["store_id"] == store_id]:
            self.claims.pop(tid, None)
        removed = [aid for aid, a in self.assignments.items()
                   if a["store_id"] == store_id]
        for aid in removed:
            self.assignments.pop(aid, None)
            self.intervals_by_assignment.pop(aid, None)
        # 任何指向已删租用的挂牌索引都必须释放（含中断后重放的残留）
        for label_id, aid in list(self.open_assignment.items()):
            if aid not in self.assignments:
                self.open_assignment.pop(label_id, None)
        # 凭据-付款关联在清退后不保留
        for claim_id, link in list(self.claim_payments.items()):
            link_store = (link["store_id"] if isinstance(link, dict)
                          else self.payments.get(link, {}).get("store_id"))
            if link_store == store_id:
                self.claim_payments.pop(claim_id, None)

    def _verify_purged(self, store_id: str, expected_ids: list) -> None:
        """完成标记前校验内存投影中已无该店资料。不合格则抛异常保持 FROZEN。"""
        if store_id in self.stores:
            raise DomainError("PURGE_INCOMPLETE", "门店资料未清除")
        if store_id in self.floors:
            raise DomainError("PURGE_INCOMPLETE", "门店最少可用下限未清除")
        for coll in (self.changes, self.confirmations, self.rejected_confirmations,
                     self.intervals, self.corrections, self.claims,
                     self.assignments):
            for rec in coll.values():
                if rec.get("store_id") == store_id:
                    raise DomainError("PURGE_INCOMPLETE", "该店记录仍在投影中")
        for claim_id, pid in self.claim_payments.items():
            if pid in expected_ids:
                raise DomainError("PURGE_INCOMPLETE", "凭据关联未清除")
        for label_id, aid in list(self.open_assignment.items()):
            if aid not in self.assignments:
                raise DomainError("PURGE_INCOMPLETE", f"标签 {label_id} 悬挂挂牌")
        if self.decommissioned.get(store_id) is None:
            raise DomainError("PURGE_INCOMPLETE", "清退登记丢失")
        for pid in expected_ids:
            got = self.payments.get(pid)
            if got is None or int(got["amount_cents"]) <= 0:
                raise DomainError("PAYMENT_SNAPSHOT_LOST",
                                  f"待付记录丢失: {pid}")

    def _purge_fail_hook(self, stage: str) -> None:
        """测试/演练用的中断点：在完成标记前后抛异常，验证可恢复。

        只在显式设置 ``svc._test_fail_at`` 时生效，生产路径不会触发。
        """
        hook = getattr(self, "_test_fail_at", None)
        if hook and hook == stage:
            raise RuntimeError(f"模拟清退中断: {stage}")

    @_serialized
    def get_decommission(self, store_id: str) -> dict:
        return self._public_decommission(store_id)

    @_serialized
    def new_payment_id(self) -> str:
        """未指定付款编号时，由总部生成一个不重复的付款编号。"""
        while True:
            pid = f"PAY-{self.node_id}-{self.clock.tick().counter:06d}"
            if pid not in self.payments:
                return pid

    @_serialized
    def list_payments(self, store_id: str | None = None) -> list:
        """付款列表；清退完成后按门店编号只能看到保留的付款单。"""
        if store_id is not None:
            rec = self.decommissioned.get(store_id)
            if rec is None and store_id not in self.stores:
                raise DomainError("UNKNOWN_STORE", f"门店 {store_id} 不存在")
        return [self._public_payment(p) for p in
                sorted(self.payments.values(), key=lambda p: p["payment_id"])
                if store_id is None or p["store_id"] == store_id]

    @_serialized
    def get_store(self, store_id: str) -> dict:
        """门店查询：清退后只返回清退结果与保留付款，不再含门店资料。"""
        if store_id in self.stores:
            out = dict(self.stores[store_id])
            out["min_available"] = self.floors.get(store_id, 0)
            avail = self._availability_public(store_id)
            out["available_count"] = avail["available_count"]
            out["on_shelf_count"] = avail["on_shelf_count"]
            out["maintenance_count"] = avail["maintenance_count"]
            return out
        if store_id in self.decommissioned:
            return self._public_decommission(store_id)
        raise DomainError("UNKNOWN_STORE", f"门店 {store_id} 不存在")

    @_serialized
    def payment_for_claim(self, claim_id: str) -> dict:
        """按原凭据号查付款（仅清退完成前可用；清退后关联已删除）。"""
        if claim_id not in self.claim_payments:
            raise DomainError("UNKNOWN_PAYMENT",
                              f"理赔 {claim_id} 没有可用付款关联")
        return self.get_payment(self.claim_payments[claim_id])

    @_serialized
    def get_payment(self, payment_id: str) -> dict:
        if payment_id not in self.payments:
            raise DomainError("UNKNOWN_PAYMENT", f"付款 {payment_id} 不存在")
        return self._public_payment(self.payments[payment_id])

    def _public_payment(self, p: dict) -> dict:
        return {"payment_id": p["payment_id"], "store_id": p["store_id"],
                "amount_cents": p["amount_cents"], "status": p["status"]}

    def _public_decommission(self, store_id: str) -> dict:
        rec = self.decommissioned.get(store_id)
        if rec is None:
            raise DomainError("UNKNOWN_DECOMMISSION",
                              f"门店 {store_id} 没有清退登记")
        return {
            "store_id": store_id,
            "state": rec["state"],
            "started_at": rec["started_at"],
            "finished_at": rec["finished_at"],
            "payments": [self._public_payment(p) for p in
                         sorted(self.payments.values(),
                                key=lambda p: p["payment_id"])
                         if p["store_id"] == store_id],
        }

    @staticmethod
    def _now_str() -> str:
        import datetime
        return datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds")

    # ------------------------------------------------------------------
    # 检修许可：门店下限 / 签发 / 撤销 / 终端离线回报
    # ------------------------------------------------------------------
    @_serialized
    def set_min_available(self, store_id: str, min_available: int) -> dict:
        """总部按店设置最少可用价签数（默认 0）。

        设置本身也不能让门店跌破下限：新下限不得高于当前可用数，否则拒绝
        且不落任何事件（原下限保持不变）。
        """
        self._require_active_store(store_id)
        if isinstance(min_available, bool) or not isinstance(min_available, int):
            raise DomainError("BAD_FLOOR", "最少可用价签数必须是非负整数")
        if min_available < 0:
            raise DomainError("BAD_FLOOR", "最少可用价签数不能为负")
        available = len(self._available_label_ids(store_id))
        if min_available > available:
            raise DomainError(
                "FLOOR_EXCEEDS_AVAILABLE",
                f"门店 {self._store_display(store_id)} 当前可用 {available} 块价签，"
                f"不能把最少可用数设为 {min_available}（设置后即跌破下限）；未做变更",
            )
        self._emit(E.MIN_AVAILABLE_SET,
                   {"store_id": store_id, "min_available": min_available})
        return self.get_store_availability(store_id)

    @_serialized
    def get_store_availability(self, store_id: str) -> dict:
        """门店当前可用数量与检修明细。仅对仍营业（未清退）的门店开放。"""
        self._require_active_store(store_id)
        return self._availability_public(store_id)

    @_serialized
    def list_availability(self) -> list:
        return [self._availability_public(sid)
                for sid in sorted(self.stores)]

    def _availability_public(self, store_id: str) -> dict:
        on_shelf, available, maintenance = self._availability_parts(store_id)
        floor = self.floors.get(store_id, 0)
        return {
            "store_id": store_id,
            "min_available": floor,
            "on_shelf_count": len(on_shelf),
            "available_count": len(available),
            "maintenance_count": len(maintenance),
            "available_labels": available,
            "maintenance_labels": maintenance,
            "floor_satisfied": len(available) >= floor,
        }

    def _availability_parts(self, store_id: str):
        """返回 (在架标签, 可用标签, 检修中标签明细)。可用 = 在架且无未解除许可。"""
        on_shelf, available, maintenance = [], [], []
        for label_id, aid in self.open_assignment.items():
            a = self.assignments.get(aid)
            if a is None or a["store_id"] != store_id:
                continue
            on_shelf.append(label_id)
            pid = self.open_permit_by_label.get(label_id)
            p = self.permits.get(pid) if pid else None
            if p is not None and p["status"] not in PERMIT_RESOLVED:
                maintenance.append({
                    "label_id": label_id,
                    "permit_id": p["permit_id"],
                    "status": p["status"],
                    "terminal_id": p["terminal_id"],
                })
            else:
                available.append(label_id)
        return sorted(on_shelf), sorted(available), sorted(
            maintenance, key=lambda m: m["permit_id"])

    @_serialized
    def issue_permit(self, label_id: str, permit_id: str | None = None,
                     terminal_id: str | None = None) -> dict:
        """对一块**在架**物理签签发检修许可（申请编号即 permit_id）。

        - 同一申请编号重送只返回原许可（幂等，不重复扣减）；
        - 同一物理签同时只能有一个未解除许可；
        - 签发即刻把该签从可用中扣除（无需等终端开工回报）；
        - 扣除后门店可用数不得低于其下限，否则拒绝且不产生任何事件。
        """
        terminal_id = terminal_id or DEFAULT_MAINT_TERMINAL
        if permit_id is not None and permit_id in self.permits:
            existing = self.permits[permit_id]
            if existing["label_id"] != label_id:
                raise DomainError(
                    "PERMIT_ID_CONFLICT",
                    f"申请编号 {permit_id} 已用于标签 {existing['label_id']}，"
                    f"不能再用于 {label_id}")
            return self._public_permit(existing)
        self._require_label(label_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is None:
            raise DomainError(
                "LABEL_NOT_ASSIGNED",
                f"标签 {label_id} 当前不在架（未挂牌），只能对在架签签发检修许可")
        store_id = self.assignments[open_id]["store_id"]
        self._require_active_store(store_id)
        old_pid = self.open_permit_by_label.get(label_id)
        if old_pid is not None:
            old = self.permits.get(old_pid)
            if old is not None and old["status"] not in PERMIT_RESOLVED:
                raise DomainError(
                    "PERMIT_ALREADY_OPEN",
                    f"标签 {label_id} 已有未解除检修许可 {old_pid}"
                    f"（状态 {old['status']}）；同一物理签同时只能有一个未解除许可")
        floor = self.floors.get(store_id, 0)
        available = self._available_label_ids(store_id)  # 目标签无未解除许可，在其中
        if len(available) - 1 < floor:
            raise DomainError(
                "FLOOR_BREACH",
                f"门店 {self._store_display(store_id)} 最少可用下限为 {floor}，"
                f"对标签 {label_id} 签发许可后可用数为 {len(available) - 1}，"
                "将跌破下限；签发已拒绝且未留下任何变更",
            )
        if not permit_id:
            permit_id = f"MT-{self.node_id}-{self.clock.counter + 1:06d}"
            while permit_id in self.permits:
                permit_id = f"MT-{self.node_id}-{self.clock.tick():06d}"
        self._emit(
            E.PERMIT_ISSUED,
            {"permit_id": permit_id, "label_id": label_id, "store_id": store_id,
             "terminal_id": terminal_id, "issued_at": self._now_str()},
        )
        return self._public_permit(self.permits[permit_id])

    @_serialized
    def request_permit_revoke(self, permit_id: str,
                              revoke_id: str | None = None) -> dict:
        """总部请求撤销**尚未开始**的许可。

        只是撤销请求：可用性继续扣除，直到收到终端作废确认或完工回报。
        总部已知开工（STARTED）后不允许撤销；REVOKE_REQUESTED 重复请求幂等。
        签发门店即使已清退，许可作为物理签事实仍可撤销/完工。
        """
        p = self.permits.get(permit_id)
        if p is None:
            raise DomainError("UNKNOWN_PERMIT", f"检修许可 {permit_id} 不存在")
        if p["status"] == PERMIT_REVOKE_REQUESTED:
            return self._public_permit(p)
        if p["status"] == PERMIT_STARTED:
            raise DomainError(
                "PERMIT_ALREADY_STARTED",
                f"许可 {permit_id} 已有开工回报，已开工的许可须等完工，不能撤销")
        if p["status"] == PERMIT_COMPLETED:
            raise DomainError("PERMIT_RESOLVED",
                               f"许可 {permit_id} 已完工解除，无需撤销")
        if p["status"] == PERMIT_REVOKED:
            raise DomainError("PERMIT_RESOLVED",
                               f"许可 {permit_id} 已作废解除，无需撤销")
        if not revoke_id:
            revoke_id = f"RV-{self.node_id}-{self.clock.counter + 1:06d}"
        self._emit(
            E.PERMIT_REVOKE_REQUESTED,
            {"permit_id": permit_id, "revoke_id": revoke_id,
             "requested_at": self._now_str()},
        )
        return self._public_permit(self.permits[permit_id])

    @_serialized
    def terminal_sync(self, terminal_id: str) -> dict:
        """终端拉取：该终端名下全部许可的最新总部状态 + 尚未裁定的撤销请求。

        ``revoke_requests`` 只含总部已发出、但还没收到终端 ACK/DENIED 的撤销；
        即使开工回报先到使许可状态变为 STARTED，撤销请求仍会继续投递，直到
        终端按本地动作先后给出裁定。
        """
        if not terminal_id:
            raise DomainError("MISSING_FIELD", "缺少 terminal_id")
        mine = [p for p in self.permits.values() if p["terminal_id"] == terminal_id]
        permits = [self._public_permit(p)
                   for p in sorted(mine, key=lambda x: x["permit_id"])]
        revoke_requests = [
            {"permit_id": p["permit_id"], "revoke_id": p["revoke_id"],
             "requested_at": p.get("revoke_requested_at")}
            for p in sorted(mine, key=lambda x: x["permit_id"])
            if p.get("revoke_pending") and p.get("revoke_id")]
        return {"terminal_id": terminal_id, "permits": permits,
                "revoke_requests": revoke_requests,
                "clock": {"counter": self.clock.counter, "node": self.clock.node}}

    @_serialized
    def receive_terminal_reports(self, terminal_id: str, reports: list) -> dict:
        """接收终端回报（可批量）。每条回报以 message_id 幂等去重。

        回报种类：
        - START         离线/在线开工事实（可能迟于 COMPLETE 到达）；
        - COMPLETE      实际完工 -> 解除许可、恢复可用性；
        - REVOKE_ACK    终端确认撤销已生效、许可作废且无法再开工 -> 解除；
        - REVOKE_DENIED 终端处理撤销时本地已先完成开工 -> 撤销无效，等完工。

        旧许可的迟到回报按 permit_id 路由到旧许可，绝不改变新许可。
        单条坏消息只在结果中标记 accepted=False，不影响同批其它消息。
        """
        if not isinstance(reports, list) or not reports:
            raise DomainError("MISSING_REPORTS", "reports 必须是非空数组")
        results = []
        for report in reports:
            results.append(self._receive_one_report(terminal_id, report or {}))
        return {"terminal_id": terminal_id, "results": results}

    def _receive_one_report(self, terminal_id: str, report: dict) -> dict:
        message_id = report.get("message_id")
        permit_id = report.get("permit_id")
        kind = report.get("kind")
        try:
            if not message_id or not permit_id or not kind:
                raise DomainError("MISSING_FIELD",
                                  "回报必须包含 message_id/permit_id/kind")
            if kind not in PERMIT_REPORT_EVENTS:
                raise DomainError("BAD_REPORT_KIND",
                                  f"未知回报类型 {kind}")
            body_terminal = report.get("terminal_id")
            if body_terminal and body_terminal != terminal_id:
                raise DomainError("TERMINAL_MISMATCH",
                                  f"回报终端 {body_terminal} 与路径终端 {terminal_id} 不一致")
            seen = self.permit_messages.get(message_id)
            if seen is not None:
                if seen["permit_id"] != permit_id or seen["kind"] != kind:
                    raise DomainError(
                        "MESSAGE_ID_CONFLICT",
                        f"消息编号 {message_id} 已用于其它回报")
                p = self.permits.get(permit_id)
                return {"message_id": message_id, "accepted": True,
                        "duplicate": True,
                        "permit": self._public_permit(p) if p else None}
            p = self.permits.get(permit_id)
            if p is None:
                raise DomainError("UNKNOWN_PERMIT", f"检修许可 {permit_id} 不存在")
            if p["terminal_id"] != terminal_id:
                raise DomainError("TERMINAL_MISMATCH",
                                  f"许可 {permit_id} 不属于终端 {terminal_id}")
            payload = {
                "message_id": message_id,
                "permit_id": permit_id,
                "terminal_id": terminal_id,
                "terminal_seq": report.get("terminal_seq"),
                "local_ltime": report.get("local_ltime"),
                "occurred_at": report.get("occurred_at"),
                "revoke_id": report.get("revoke_id") or p.get("revoke_id"),
            }
            self._emit(PERMIT_REPORT_EVENTS[kind], payload,
                       observe=[report.get("local_ltime")])
            return {"message_id": message_id, "accepted": True,
                    "duplicate": False,
                    "permit": self._public_permit(self.permits[permit_id])}
        except DomainError as e:
            return {"message_id": message_id, "accepted": False,
                    "error": e.code, "message": e.message}

    @_serialized
    def list_permits(self, label_id: str | None = None, store_id: str | None = None,
                     status: str | None = None, terminal_id: str | None = None) -> list:
        out = []
        for p in self.permits.values():
            if label_id is not None and p["label_id"] != label_id:
                continue
            if status is not None and p["status"] != status:
                continue
            if terminal_id is not None and p["terminal_id"] != terminal_id:
                continue
            if store_id is not None and self._permit_current_store(p) != store_id:
                continue
            out.append(self._public_permit(p))
        out.sort(key=lambda x: (x["issued_ltime"]["counter"],
                                x["issued_ltime"]["node"], x["permit_id"]))
        return out

    @_serialized
    def list_label_permits(self, label_id: str) -> list:
        self._require_label(label_id)
        return self.list_permits(label_id=label_id)

    @_serialized
    def get_permit(self, permit_id: str) -> dict:
        p = self.permits.get(permit_id)
        if p is None:
            raise DomainError("UNKNOWN_PERMIT", f"检修许可 {permit_id} 不存在")
        return self._public_permit(p)

    def _permit_current_store(self, p: dict) -> str:
        """许可跟随物理签：标签当前挂牌店；未挂牌（清退释放/退回）时回落到签发店。"""
        aid = self.open_assignment.get(p["label_id"])
        if aid is not None and aid in self.assignments:
            return self.assignments[aid]["store_id"]
        return p["issued_store_id"]

    # ---- 许可事件应用（重放）----
    def _on_MinAvailableSet(self, ev):
        p = ev["payload"]
        self.floors[p["store_id"]] = int(p["min_available"])

    def _on_PermitIssued(self, ev):
        p = ev["payload"]
        rec = {
            "permit_id": p["permit_id"],
            "label_id": p["label_id"],
            "terminal_id": p["terminal_id"],
            "issued_store_id": p["store_id"],
            "status": PERMIT_ISSUED,
            "issued_ltime": LTime.parse(ev["ltime"]),
            "issued_at": p.get("issued_at"),
            "revoke_id": None,
            "revoke_requested_at": None,
            # 撤销请求是否尚未收到终端裁定（ACK/DENIED）。START 回报不清除它，
            # 因为"撤销与离线开工相遇"时终端仍需就该撤销请求给出裁定。
            "revoke_pending": False,
            "start": None,
            "complete": None,
            "revoke_ack": None,
            "revoke_denied": None,
        }
        self.permits[rec["permit_id"]] = rec
        self.open_permit_by_label[rec["label_id"]] = rec["permit_id"]

    def _on_PermitRevokeRequested(self, ev):
        p = ev["payload"]
        rec = self.permits[p["permit_id"]]
        rec["revoke_id"] = p["revoke_id"]
        rec["revoke_requested_at"] = p.get("requested_at")
        rec["revoke_pending"] = True
        if rec["status"] == PERMIT_ISSUED:
            rec["status"] = PERMIT_REVOKE_REQUESTED

    def _on_PermitStartReported(self, ev):
        self._apply_permit_report(ev, "START")

    def _on_PermitCompleteReported(self, ev):
        self._apply_permit_report(ev, "COMPLETE")

    def _on_PermitRevokeConfirmed(self, ev):
        self._apply_permit_report(ev, "REVOKE_ACK")

    def _on_PermitRevokeDenied(self, ev):
        self._apply_permit_report(ev, "REVOKE_DENIED")

    def _apply_permit_report(self, ev: dict, kind: str) -> None:
        p = ev["payload"]
        message_id = p["message_id"]
        self.permit_messages[message_id] = {
            "permit_id": p["permit_id"], "kind": kind}
        rec = self.permits[p["permit_id"]]
        fact = {
            "message_id": message_id,
            "terminal_seq": p.get("terminal_seq"),
            "ltime": _lt(p.get("local_ltime")),
            "occurred_at": p.get("occurred_at"),
            "revoke_id": p.get("revoke_id"),
        }
        if kind == "START":
            if rec["start"] is None:
                rec["start"] = fact
            # 迟到的开工回报（可能晚于完工/作废）只补记事实，不回退终态。
            if rec["status"] in (PERMIT_ISSUED, PERMIT_REVOKE_REQUESTED):
                rec["status"] = PERMIT_STARTED
        elif kind == "COMPLETE":
            if rec["complete"] is None:
                rec["complete"] = fact
            # 实际完工是法定解除路径之一，同时终结尚未裁定的撤销请求。
            rec["revoke_pending"] = False
            # 实际完工是法定解除路径之一；已解除的许可保持终态（重复/迟到消息）。
            if rec["status"] not in PERMIT_RESOLVED:
                rec["status"] = PERMIT_COMPLETED
                self.open_permit_by_label.pop(rec["label_id"], None)
        elif kind == "REVOKE_ACK":
            if rec["revoke_ack"] is None:
                rec["revoke_ack"] = fact
            rec["revoke_pending"] = False
            # 终端在本地先作废：许可解除。若总部已先收到开工（STARTED），
            # 说明开工动作在先，仍须等完工，不被 ACK 回退。
            if rec["status"] in (PERMIT_ISSUED, PERMIT_REVOKE_REQUESTED):
                rec["status"] = PERMIT_REVOKED
                self.open_permit_by_label.pop(rec["label_id"], None)
        elif kind == "REVOKE_DENIED":
            if rec["revoke_denied"] is None:
                rec["revoke_denied"] = fact
            rec["revoke_pending"] = False
            # 终端裁定：处理撤销时本地已先开工 -> 撤销无效，按已开工等完工。
            if rec["status"] in (PERMIT_ISSUED, PERMIT_REVOKE_REQUESTED):
                rec["status"] = PERMIT_STARTED

    def _public_report_fact(self, fact: dict | None) -> dict | None:
        if fact is None:
            return None
        return {
            "message_id": fact["message_id"],
            "terminal_seq": fact.get("terminal_seq"),
            "local_ltime": self._lt_dict(fact.get("ltime")),
            "occurred_at": fact.get("occurred_at"),
            "revoke_id": fact.get("revoke_id"),
        }

    def _public_permit(self, p: dict) -> dict:
        return {
            "permit_id": p["permit_id"],
            "label_id": p["label_id"],
            "terminal_id": p["terminal_id"],
            "store_id": p["issued_store_id"],
            "current_store_id": self._permit_current_store(p),
            "status": p["status"],
            "availability_effect": (
                "DEDUCTED" if p["status"] not in PERMIT_RESOLVED else "RESTORED"),
            "issued_ltime": self._lt_dict(p["issued_ltime"]),
            "issued_at": p.get("issued_at"),
            "revoke_id": p.get("revoke_id"),
            "revoke_requested_at": p.get("revoke_requested_at"),
            "revoke_pending": p.get("revoke_pending", False),
            "start": self._public_report_fact(p.get("start")),
            "complete": self._public_report_fact(p.get("complete")),
            "revoke_ack": self._public_report_fact(p.get("revoke_ack")),
            "revoke_denied": self._public_report_fact(p.get("revoke_denied")),
        }

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @_serialized
    def get_current(self, label_id: str, store_id: str | None = None) -> dict:
        """当前在架价：已确认价（CONFIRMED）与待发送改价单（PENDING）分列。"""
        self._require_label(label_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is None:
            raise DomainError("LABEL_NOT_ASSIGNED", f"标签 {label_id} 当前未挂牌")
        a = self.assignments[open_id]
        if store_id is not None and a["store_id"] != store_id:
            raise DomainError(
                "LABEL_NOT_AT_STORE",
                f"标签 {label_id} 当前不在 {store_id}"
                f"（在 {self._store_display(a['store_id'])}）",
            )
        lst = self.intervals_by_assignment.get(open_id, [])
        confirmed = None
        if lst:
            last = lst[-1]
            confirmed = {
                "price_cents": last["price_cents"],
                "since": last["start"],
                "confirmation_id": last["confirmation_id"],
                "corrected": last["corrected"],
                "status": CONFIRMED,
            }
        pending = [
            self._public_change(c)
            for c in self.changes.values()
            if c["label_id"] == label_id and c["assignment_id"] == open_id
            and c["status"] == PENDING
        ]
        pending.sort(key=lambda c: c["change_id"])
        maint_pid = self.open_permit_by_label.get(label_id)
        maint = self.permits.get(maint_pid) if maint_pid else None
        maintenance = (self._public_permit(maint)
                       if maint is not None and maint["status"] not in PERMIT_RESOLVED
                       else None)
        return {
            "label_id": label_id,
            "store_id": a["store_id"],
            "assignment_id": open_id,
            "confirmed": confirmed,
            "pending": pending,
            "maintenance": maintenance,
        }

    @_serialized
    def get_history(self, label_id: str, store_id: str | None = None) -> dict:
        """已核对的历史显示区间（只含实际展示过的价格）。"""
        self._require_label(label_id)
        out = []
        for a in self.assignments.values():
            if a["label_id"] != label_id:
                continue
            for iv in self.intervals_by_assignment.get(a["assignment_id"], []):
                if store_id is not None and iv["store_id"] != store_id:
                    continue
                out.append(self._public_interval(iv))
        out.sort(key=lambda x: (x["start"]["counter"], x["start"]["node"],
                                x["interval_id"]))
        return {"label_id": label_id, "intervals": out}

    @_serialized
    def get_claim_basis(self, label_id: str, store_id: str) -> dict:
        """消费者理赔依据：曾实际展示且未被纠正的价格区间。"""
        self._require_label(label_id)
        self._require_active_store(store_id)
        basis = [
            self._public_interval(iv)
            for iv in self.intervals.values()
            if iv["label_id"] == label_id and iv["store_id"] == store_id
            and not iv["corrected"]
        ]
        basis.sort(key=lambda x: (x["start"]["counter"], x["start"]["node"],
                                  x["interval_id"]))
        return {"label_id": label_id, "store_id": store_id, "basis": basis}

    @_serialized
    def get_claim(self, ticket_id: str) -> dict:
        if ticket_id not in self.claims:
            raise DomainError("UNKNOWN_TICKET", f"凭据 {ticket_id} 不存在")
        claim = dict(self.claims[ticket_id])
        claim["basis_currently_corrected"] = any(
            self.intervals[i]["corrected"]
            for i in claim["basis_interval_ids"] if i in self.intervals
        )
        return claim

    @_serialized
    def list_changes(self, label_id: str) -> list:
        self._require_label(label_id)
        out = [self._public_change(c) for c in self.changes.values()
               if c["label_id"] == label_id]
        out.sort(key=lambda c: c["change_id"])
        return out

    @_serialized
    def snapshot(self) -> dict:
        return {
            "stores": sorted(self.stores.values(), key=lambda s: s["store_id"]),
            "labels": sorted(self.labels.values(), key=lambda l: l["label_id"]),
            "assignments": [self._public_assignment(a)
                            for a in sorted(self.assignments.values(),
                                            key=lambda a: a["assignment_id"])],
            "changes": [self._public_change(c) for c in
                        sorted(self.changes.values(), key=lambda c: c["change_id"])],
            "confirmations": [self._public_confirmation(c) for c in
                              sorted(self.confirmations.values(),
                                     key=lambda c: c["confirmation_id"])],
            "rejected_confirmations": [
                self._public_confirmation(c)
                for c in sorted(self.rejected_confirmations.values(),
                                key=lambda c: c["confirmation_id"])],
            "intervals": [self._public_interval(iv) for iv in
                          sorted(self.intervals.values(),
                                 key=lambda i: i["interval_id"])],
            "corrections": sorted(self.corrections.values(),
                                  key=lambda c: c["correction_id"]),
            "claims": [self.get_claim(t) for t in sorted(self.claims)],
            "payments": [self._public_payment(p) for p in
                         sorted(self.payments.values(),
                                key=lambda p: p["payment_id"])],
            "decommissioned": [
                {"store_id": sid, "state": rec["state"],
                 "started_at": rec["started_at"],
                 "finished_at": rec["finished_at"],
                 "payments": [self._public_payment(p) for p in
                              sorted(self.payments.values(),
                                     key=lambda p: p["payment_id"])
                              if p["store_id"] == sid]}
                for sid, rec in sorted(self.decommissioned.items())],
            "store_floors": dict(sorted(self.floors.items())),
            "availability": [self._availability_public(sid)
                            for sid in sorted(self.stores)],
            "permits": [self._public_permit(p)
                        for p in sorted(self.permits.values(),
                                        key=lambda p: p["permit_id"])],
            "clock": {"counter": self.clock.counter, "node": self.clock.node},
        }

    # ------------------------------------------------------------------
    # 序列化辅助（LTime -> dict）
    # ------------------------------------------------------------------
    @staticmethod
    def _lt_dict(t):
        return t.to_dict() if t is not None else None

    def _public_assignment(self, a):
        return {
            "assignment_id": a["assignment_id"],
            "label_id": a["label_id"],
            "store_id": a["store_id"],
            "start": self._lt_dict(a["start"]),
            "end": self._lt_dict(a["end"]),
            "end_reason": a["end_reason"],
        }

    def _public_change(self, c):
        return {
            "change_id": c["change_id"],
            "store_id": c["store_id"],
            "label_id": c["label_id"],
            "assignment_id": c["assignment_id"],
            "price_cents": c["price_cents"],
            "change_ltime": self._lt_dict(c["change_ltime"]),
            "status": c["status"],
            "confirmation_id": c["confirmation_id"],
            "rejected_reason": c["rejected_reason"],
        }

    def _public_confirmation(self, c):
        out = {
            "confirmation_id": c["confirmation_id"],
            "terminal_id": c["terminal_id"],
            "store_id": c["store_id"],
            "label_id": c["label_id"],
            "price_cents": c["price_cents"],
            "write_ltime": self._lt_dict(c["write_ltime"]),
            "status": c["status"],
        }
        if c["status"] == "ACCEPTED":
            out.update({
                "terminal_seq": c.get("terminal_seq"),
                "change_id": c["change_id"],
                "assignment_id": c["assignment_id"],
            })
        else:
            out.update({"reason": c.get("reason"), "message": c.get("message")})
        return out

    def _public_interval(self, iv):
        return {
            "interval_id": iv["interval_id"],
            "assignment_id": iv["assignment_id"],
            "label_id": iv["label_id"],
            "store_id": iv["store_id"],
            "price_cents": iv["price_cents"],
            "start": self._lt_dict(iv["start"]),
            "end": self._lt_dict(iv["end"]),
            "confirmation_id": iv["confirmation_id"],
            "corrected": iv["corrected"],
            "correction_id": iv["correction_id"],
        }

    # ------------------------------------------------------------------
    def _require_store(self, store_id):
        if store_id not in self.stores:
            raise DomainError("UNKNOWN_STORE", f"门店 {store_id} 不存在")

    def _require_active_store(self, store_id):
        rec = self.decommissioned.get(store_id)
        if rec is not None:
            raise DomainError(
                "STORE_DECOMMISSIONED",
                f"门店 {store_id} 已清退（{rec['state']}），不能继续在该店操作")
        self._require_store(store_id)

    def _store_display(self, store_id):
        s = self.stores.get(store_id)
        if s and s.get("name"):
            return s["name"]
        return store_id

    def _require_label(self, label_id):
        if label_id not in self.labels:
            raise DomainError("UNKNOWN_LABEL", f"标签 {label_id} 不存在")
