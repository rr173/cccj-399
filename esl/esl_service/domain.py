"""领域核心：换价、展签移交、写入确认（补票）、纠正、理赔。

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
   确认必须引用一张已知的改价单（或在确认中携带改价单完整信息以便补录），
   即"已验证的旧写入事实"。
5. 显示区间（历史展示批）只由"已确认写入"产生：只下发未确认的价格
   从未实际展示，不能进入消费者理赔依据。
6. 理赔依据按 (物理签, 门店) 隔离：礼券/货架更换后的新标签不承接旧价责任。
7. 终态价与待发送价即使数值相同，也以状态区分（CONFIRMED vs PENDING）。
"""
from __future__ import annotations

from . import events as E
from .clock import LTime, LamportClock
from .store import EventStore

PENDING = "PENDING"
CONFIRMED = "CONFIRMED"
REJECTED = "REJECTED"

CLAIM_VALID = "VALID"
CLAIM_INVALID = "INVALID"


class DomainError(Exception):
    """业务校验失败。code 供 API 层映射 HTTP 状态码。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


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
        # 重启：重放事件日志
        for ev in self.event_store.load_all():
            self.clock.observe(LTime.parse(ev["ltime"]))
            self._apply(ev)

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
        if self.event_store.append(ev):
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
    def register_store(self, store_id: str, name: str = "") -> dict:
        if store_id in self.stores:
            return self.stores[store_id]
        self._emit(E.STORE_REGISTERED, {"store_id": store_id, "name": name})
        return self.stores[store_id]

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
    def assign_label(self, label_id: str, store_id: str,
                     assignment_id: str | None = None, reported_ltime=None) -> dict:
        self._require_label(label_id)
        self._require_store(store_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is not None:
            current = self.assignments[open_id]
            if current["store_id"] == store_id and (assignment_id in (None, open_id)):
                return current  # 幂等重放
            raise DomainError(
                "LABEL_ALREADY_ASSIGNED",
                f"标签 {label_id} 仍挂在 {current['store_id']}，请先退回或调拨",
            )
        assignment_id = assignment_id or f"asg-{label_id}-{len(self.assignments) + 1}"
        if assignment_id in self.assignments:
            return self.assignments[assignment_id]
        self._emit(
            E.LABEL_ASSIGNED,
            {"assignment_id": assignment_id, "label_id": label_id, "store_id": store_id},
            observe=[reported_ltime],
        )
        return self.assignments[assignment_id]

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
                f"标签 {label_id} 挂在 {a['store_id']}，不是 {store_id}",
            )
        self._emit(
            E.LABEL_RETURNED,
            {"assignment_id": open_id, "label_id": label_id,
             "store_id": a["store_id"], "reason": reason},
            observe=[reported_ltime],
        )
        return self.assignments[open_id]

    def transfer_label(self, label_id: str, to_store_id: str,
                       assignment_id: str | None = None, reported_ltime=None) -> dict:
        """调拨：退回当前门店并挂到另一家店（同一块签任一时刻只有一个挂牌点）。"""
        self.return_label(label_id, reason="transferred", reported_ltime=reported_ltime)
        return self.assign_label(label_id, to_store_id, assignment_id=assignment_id,
                                 reported_ltime=reported_ltime)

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
    def create_price_change(self, change_id: str, store_id: str, label_id: str,
                            price_cents: int, change_ltime=None) -> dict:
        if change_id in self.changes:
            return self.changes[change_id]  # 幂等
        self._require_store(store_id)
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

        # 1) 解析改价单；未知改价单可凭确认中携带的信息补录（已验证的旧写入事实）
        change = self.changes.get(change_id) if change_id else None
        if change is None:
            if change_id is None or change_ltime is None:
                return self._reject_confirmation(
                    confirmation_id, terminal_id, store_id, label_id, price_cents,
                    wlt, "UNKNOWN_CHANGE",
                    "确认引用的改价单不存在，且未携带可补录的改价单信息",
                )
            self.create_price_change(change_id, store_id, label_id, price_cents,
                                     change_ltime=change_ltime)
            change = self.changes[change_id]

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
    def file_claim(self, ticket_id: str, store_id: str, label_id: str,
                   claimed_price_cents: int, seen_ltime=None) -> dict:
        """登记消费者凭据。只有"曾实际展示且未被纠正"的价格可作为理赔依据。"""
        if ticket_id in self.claims:
            return self.claims[ticket_id]  # 幂等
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
    # 查询
    # ------------------------------------------------------------------
    def get_current(self, label_id: str, store_id: str | None = None) -> dict:
        """当前在架价：已确认价（CONFIRMED）与待发送改价单（PENDING）分列，
        即使数值相同也可区分。"""
        self._require_label(label_id)
        open_id = self.open_assignment.get(label_id)
        if open_id is None:
            raise DomainError("LABEL_NOT_ASSIGNED", f"标签 {label_id} 当前未挂牌")
        a = self.assignments[open_id]
        if store_id is not None and a["store_id"] != store_id:
            raise DomainError(
                "LABEL_NOT_AT_STORE",
                f"标签 {label_id} 当前不在 {store_id}（在 {a['store_id']}）",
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
        return {
            "label_id": label_id,
            "store_id": a["store_id"],
            "assignment_id": open_id,
            "confirmed": confirmed,
            "pending": pending,
        }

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

    def get_claim_basis(self, label_id: str, store_id: str) -> dict:
        """消费者理赔依据：曾实际展示且未被纠正的价格区间。"""
        self._require_label(label_id)
        self._require_store(store_id)
        basis = [
            self._public_interval(iv)
            for iv in self.intervals.values()
            if iv["label_id"] == label_id and iv["store_id"] == store_id
            and not iv["corrected"]
        ]
        basis.sort(key=lambda x: (x["start"]["counter"], x["start"]["node"],
                                  x["interval_id"]))
        return {"label_id": label_id, "store_id": store_id, "basis": basis}

    def get_claim(self, ticket_id: str) -> dict:
        if ticket_id not in self.claims:
            raise DomainError("UNKNOWN_TICKET", f"凭据 {ticket_id} 不存在")
        claim = dict(self.claims[ticket_id])
        # 附注：依据区间当前是否已被纠正（理赔按登记时判定，纠正不回溯）
        claim["basis_currently_corrected"] = any(
            self.intervals[i]["corrected"]
            for i in claim["basis_interval_ids"] if i in self.intervals
        )
        return claim

    def list_changes(self, label_id: str) -> list:
        self._require_label(label_id)
        out = [self._public_change(c) for c in self.changes.values()
               if c["label_id"] == label_id]
        out.sort(key=lambda c: c["change_id"])
        return out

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

    def _require_label(self, label_id):
        if label_id not in self.labels:
            raise DomainError("UNKNOWN_LABEL", f"标签 {label_id} 不存在")
