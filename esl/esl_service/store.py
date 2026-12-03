"""SQLite 持久化层。

两部分事实：

1. ``events`` —— 业务事件日志（门店、挂牌、改价、确认、纠正、理赔……）。
   启动时全量重放重建内存投影。门店清退会把该门店的事件**物理删除**并
   ``VACUUM``，因此其余门店的既有数据可直接接续、无需人工重录。
2. ``decommissioned_stores`` / ``payments`` —— 清退登记与清退后仍保留的付款单。
   保留字段只有：付款编号、门店编号、金额、付款状态。原票、展示价与
   原凭据关联都不随付款单保留（``claim_payments`` 只是清理用的临时关联）。

清退分阶段持久化：``FROZEN -> COMPLETED``。
- ``freeze_store`` 单事务写入清退登记、待付快照与时钟下限；
- 清理（删除事件、VACUUM、字节级检查）与投影校验成功后才写 ``COMPLETED``；
- 进程在任意阶段中断，重启后看到 ``FROZEN`` 就从该阶段继续。数据库里若
  仍能恢复该店资料，或待付快照丢失，绝不会写入 ``COMPLETED``。

存储边界为服务管理的文件：删除使用 ``secure_delete`` 覆盖页内容，随后
``VACUUM`` 重写数据库；不使用 WAL，提交后不残留 journal/wal/shm 中间文件。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading

from .events import PERMIT_EVENT_TYPES

FROZEN = "FROZEN"
COMPLETED = "COMPLETED"

PAYMENT_PENDING = "PENDING"
PAYMENT_SETTLED = "SETTLED"


def _payload_strings(value) -> list:
    """递归收集 payload 中的字符串/数字**值**（不含键名，键名是格式噪声）。"""
    out = []
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            out.extend(_payload_strings(v))
    elif isinstance(value, (list, tuple)):
        for v in value:
            out.extend(_payload_strings(v))
    return out


class EventStore:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            # secure_delete：删除/覆盖的页内容被零填充；临时排序不进磁盘。
            self._conn.execute("PRAGMA secure_delete=ON")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            # 不用 WAL，避免删除后旧内容残留在 -wal 中。
            try:
                self._conn.execute("PRAGMA journal_mode=DELETE")
            except sqlite3.DatabaseError:
                pass
            # 既有数据库直接接续：只补建缺失的表。
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id       TEXT NOT NULL UNIQUE,
                    type           TEXT NOT NULL,
                    ltime_counter  INTEGER NOT NULL,
                    ltime_node     TEXT NOT NULL,
                    payload        TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decommissioned_stores (
                    store_id     TEXT PRIMARY KEY,
                    state        TEXT NOT NULL,
                    started_at   TEXT NOT NULL,
                    finished_at  TEXT,
                    pending_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS payments (
                    payment_id   TEXT PRIMARY KEY,
                    store_id     TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    status       TEXT NOT NULL
                );
                -- 仅用于“一个理赔只对应一笔付款”和清理，不随付款单保留。
                CREATE TABLE IF NOT EXISTS claim_payments (
                    claim_id   TEXT PRIMARY KEY,
                    payment_id TEXT NOT NULL,
                    store_id   TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # 既有数据库直接接续：老版本没有 pending_json 列时补上。
            cols = {r["name"] for r in self._conn.execute(
                "PRAGMA table_info(decommissioned_stores)").fetchall()}
            if "pending_json" not in cols:
                self._conn.execute(
                    "ALTER TABLE decommissioned_stores ADD COLUMN"
                    " pending_json TEXT NOT NULL DEFAULT '[]'")
            self._conn.commit()

    # ------------------------------------------------------------------
    # 事件日志
    # ------------------------------------------------------------------
    def append(self, event: dict) -> bool:
        """写入事件；event_id 已存在时返回 False（幂等重放）。"""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO events(event_id, type, ltime_counter, ltime_node, payload)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (
                        event["event_id"],
                        event["type"],
                        int(event["ltime"]["counter"]),
                        str(event["ltime"]["node"]),
                        json.dumps(event["payload"], ensure_ascii=False, sort_keys=True),
                    ),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def load_all(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, type, ltime_counter, ltime_node, payload"
                " FROM events ORDER BY seq"
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "type": r["type"],
                "ltime": {"counter": r["ltime_counter"], "node": r["ltime_node"]},
                "payload": json.loads(r["payload"]),
            }
            for r in rows
        ]

    def unique_store_strings(self, store_id: str, other_store_names: list) -> list:
        """该店独有、且不在任何保留事件/保留门店名称中的标识。

        这些值一旦出现在数据库字节中即可判定为未清除的残留。
        """
        with self._lock:
            events = self.load_all()
        mine, shared = set(), set()
        for ev in events:
            # 检修许可事件是物理签生命周期事实，门店清退时按业务约定保留，
            # 不参与"该店独有标识"的推导与残留判定。
            if ev["type"] in PERMIT_EVENT_TYPES:
                continue
            p = ev["payload"]
            if not isinstance(p, dict):
                continue
            vals = set(_payload_strings(p))
            if p.get("store_id") == store_id:
                mine.update(vals)
            else:
                shared.update(vals)
        shared.update(n for n in (other_store_names or []) if n)
        # 已随清退结束的运单号只需保留单号本身（不含任何门店归属或交接
        # 内容），用于拒绝旧运单号被后来的一次交割复用，不参与残留判定。
        shared.update(self.retired_shipment_ids())
        # 通用方向/角色词不是门店独有标识：它们会合法地出现在仍在营业
        # 一方的交接事件与总部仓库登记里。
        shared.update({"RETURN", "FORWARD", "SENDER", "WAREHOUSE", "CARRIER"})
        return sorted(mine - shared - {store_id})

    def reset(self) -> None:
        """清空事件日志、清退登记与付款单（仅用于演示/测试环境）。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for table in ("events", "decommissioned_stores", "payments",
                              "claim_payments", "meta"):
                    self._conn.execute(f"DELETE FROM {table}")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            self._conn.execute("VACUUM")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def crash_for_test(self) -> None:
        """模拟进程崩溃（测试用）：直接丢弃连接，下次打开同一文件即重启。"""
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # meta：逻辑时钟下限（删除事件后仍保持单调）
    # ------------------------------------------------------------------
    def get_meta(self, key: str):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    # ------------------------------------------------------------------
    # 已结束的运单号（仅编号本身，不随门店清退丢失）
    # ------------------------------------------------------------------
    def retire_shipment(self, shipment_id: str) -> None:
        with self._lock:
            ids = set(self.get_meta("retired_shipments") or [])
            if shipment_id in ids:
                return
            ids.add(shipment_id)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('retired_shipments', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(sorted(ids)),))
            self._conn.commit()

    def retired_shipment_ids(self) -> list:
        return list(self.get_meta("retired_shipments") or [])

    # ------------------------------------------------------------------
    # 清退登记 / 付款单
    # ------------------------------------------------------------------
    def decommission_records(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT store_id, state, started_at, finished_at"
                " FROM decommissioned_stores").fetchall()
        return {
            r["store_id"]: {
                "store_id": r["store_id"],
                "state": r["state"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
            }
            for r in rows
        }

    def pending_snapshot(self, store_id: str) -> list:
        with self._lock:
            row = self._conn.execute(
                "SELECT pending_json FROM decommissioned_stores WHERE store_id=?",
                (store_id,)).fetchone()
        return json.loads(row["pending_json"]) if row else []

    def list_payments(self, store_id: str | None = None) -> list:
        with self._lock:
            if store_id is None:
                rows = self._conn.execute(
                    "SELECT payment_id, store_id, amount_cents, status"
                    " FROM payments ORDER BY payment_id").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payment_id, store_id, amount_cents, status"
                    " FROM payments WHERE store_id=? ORDER BY payment_id",
                    (store_id,)).fetchall()
        return [
            {
                "payment_id": r["payment_id"],
                "store_id": r["store_id"],
                "amount_cents": int(r["amount_cents"]),
                "status": r["status"],
            }
            for r in rows
        ]

    def insert_payment(self, payment: dict) -> bool:
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO payments(payment_id, store_id, amount_cents, status)"
                    " VALUES (?, ?, ?, ?)",
                    (payment["payment_id"], payment["store_id"],
                     int(payment["amount_cents"]), payment["status"]),
                )
                self._conn.commit()
                return True
            except sqlite3.IntegrityError:
                self._conn.rollback()
                return False

    def register_payment_record(self, payment: dict, claim_id: str) -> bool:
        """原子写入凭据关联与付款单；两者一起成功或一起失败。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO claim_payments(claim_id, payment_id, store_id)"
                    " VALUES (?, ?, ?)",
                    (claim_id, payment["payment_id"], payment["store_id"]))
                self._conn.execute(
                    "INSERT INTO payments(payment_id, store_id, amount_cents, status)"
                    " VALUES (?, ?, ?, ?)",
                    (payment["payment_id"], payment["store_id"],
                     int(payment["amount_cents"]), payment["status"]))
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def set_payment_status(self, payment_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE payments SET status=? WHERE payment_id=?",
                (status, payment_id))
            self._conn.commit()

    def claim_payment_links(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT claim_id, payment_id, store_id FROM claim_payments").fetchall()
        return {r["claim_id"]: {"payment_id": r["payment_id"],
                                "store_id": r["store_id"]} for r in rows}

    def freeze_store(self, store_id: str, started_at: str, pending: list,
                     clock_floor: int) -> None:
        """写入清退登记并只保留冻结时 ``PENDING`` 的付款。

        已冻结时（重启重试）保持首份快照：不覆盖状态、不丢已结清/已登记款项。
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT state FROM decommissioned_stores WHERE store_id=?",
                    (store_id,)).fetchone()
                if row is None:
                    self._conn.execute(
                        "INSERT INTO decommissioned_stores"
                        "(store_id, state, started_at, pending_json)"
                        " VALUES (?, ?, ?, ?)",
                        (store_id, FROZEN, started_at,
                         json.dumps(pending, ensure_ascii=False, sort_keys=True)))
                    # 清退只保留冻结时尚待付的记录。
                    self._conn.execute(
                        "DELETE FROM payments WHERE store_id=? AND status!=?",
                        (store_id, PAYMENT_PENDING))
                    self._conn.execute(
                        "DELETE FROM claim_payments WHERE store_id=?"
                        " AND payment_id NOT IN (SELECT payment_id FROM payments"
                        " WHERE store_id=?)", (store_id, store_id))
                old_floor = self._conn.execute(
                    "SELECT value FROM meta WHERE key='clock_floor'").fetchone()
                floor = int(clock_floor)
                if old_floor:
                    floor = max(floor, int(json.loads(old_floor["value"])))
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('clock_floor', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(floor),))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def mark_completed(self, store_id: str, finished_at: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE decommissioned_stores SET state=?, finished_at=?"
                " WHERE store_id=?", (COMPLETED, finished_at, store_id))
            self._conn.commit()

    # ------------------------------------------------------------------
    # 清理：删除该店事件 -> VACUUM -> 验证 -> 才允许标记完成
    # ------------------------------------------------------------------
    def purge_store(self, store_id: str, other_store_names: list,
                    expected_payments: list, finished_at: str,
                    verify_projection, fail_hook=None,
                    already_completed: bool = False) -> dict:
        """物理清除该店资料；全部验证通过后才写 COMPLETED。

        依次：
        1. 计算“该店独有”的敏感标识（名称、终端号、单据号……）；
        2. 删除该店事件（按 payload 中的门店归属判定）；
        3. VACUUM 重写数据库（secure_delete 覆盖已删页）；
        4. 校验事件表、付款快照、数据库原始字节、中间文件；
        5. 调用 ``verify_projection`` 校验内存投影；
        6. 写 COMPLETED。
        任一步失败抛异常，清退保持 FROZEN，重启后可从中断处继续。
        """
        with self._lock:
            # 删除前先算出该店独有的标识（删除后就不能再从事件里推导）。
            # 与保留事件共享的值（标签号、通用原因码）不参与判定；门店编号
            # 按保留字段（清退登记/付款单）仍在库中。
            needles = self.unique_store_strings(store_id, other_store_names)

            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._delete_store_events_tx(store_id)
                self._conn.execute(
                    "DELETE FROM claim_payments WHERE store_id=?", (store_id,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA optimize")

            if fail_hook is not None:
                fail_hook("after_vacuum")

            rows = self._conn.execute(
                "SELECT event_id FROM events"
                " WHERE type NOT IN (" + ",".join("?" * len(PERMIT_EVENT_TYPES)) + ")"
                " AND (json_extract(payload, '$.store_id') = ?"
                " OR (type <> 'ShipmentRedirected' AND ("
                "      json_extract(payload, '$.to_store_id') = ?"
                "   OR json_extract(payload, '$.from_store_id') = ?"
                "   OR json_extract(payload, '$.original_to_store_id') = ?"
                "   OR json_extract(payload, '$.return_store_id') = ?)))",
                (*sorted(PERMIT_EVENT_TYPES), store_id, store_id,
                 store_id, store_id, store_id)).fetchall()
            if rows:
                raise sqlite3.DatabaseError(
                    "该门店事件仍在事件表中: "
                    + ",".join(r["event_id"] for r in rows))
            if self._conn.execute(
                    "SELECT 1 FROM claim_payments WHERE store_id=?", (store_id,)
            ).fetchone():
                raise sqlite3.DatabaseError("凭据关联仍在库中")

            # 待付快照必须完整保留（不因清理而丢失）。
            retained = {p["payment_id"]: p for p in self.list_payments(store_id)}
            for exp in expected_payments:
                got = retained.get(exp["payment_id"])
                if got is None or int(got["amount_cents"]) != int(exp["amount_cents"]):
                    raise sqlite3.DatabaseError(
                        f"待付记录丢失或金额不一致: {exp['payment_id']}")
                if got["status"] not in (PAYMENT_PENDING, PAYMENT_SETTLED):
                    raise sqlite3.DatabaseError("付款状态非法")
            extra = set(retained) - {e["payment_id"] for e in expected_payments}
            if extra:
                raise sqlite3.DatabaseError(
                    "冻结后仍有未快照的付款记录: " + ",".join(sorted(extra)))

            if os.path.exists(self.path):
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            leaks = self._scan_file(needles, other_store_names)
            if leaks:
                raise sqlite3.DatabaseError(
                    "数据库文件中仍可恢复该店资料: " + ",".join(leaks[:5]))
            for suffix in ("-journal", "-wal", "-shm", "-vacuum"):
                p = self.path + suffix
                if os.path.exists(p):
                    raise sqlite3.DatabaseError(f"残留中间文件: {p}")
            if self.path != ":memory:" and not os.path.exists(self.path):
                raise sqlite3.DatabaseError("数据库文件丢失")
            if self.path != ":memory:":
                # 完成前再扫一遍事件日志中是否还有该店独有标识（防止清理
                # 之外残留的副本，例如极端情况下的事件重写）。
                # 保留的检修许可事件不在清理范围内，跳过。改向事件已由
                # 删除步骤按归属店筛选（归属仍在营业的一方），其重述的
                # 交接事实可能包含与退出方共享的通用词，不参与标识判定。
                leftover = [
                    ev["event_id"] for ev in self.load_all()
                    if ev["type"] not in PERMIT_EVENT_TYPES
                    and isinstance(ev["payload"], dict)
                    and ev["type"] != "ShipmentRedirected"
                    and any(n in json.dumps(ev["payload"], ensure_ascii=False)
                            for n in needles)]
                # 改向事件只允许仍营业一方的归属；退出方编号不得作为
                # 归属店或改向来源出现在库中。
                redirect_left = [
                    ev["event_id"] for ev in self.load_all()
                    if ev["type"] == "ShipmentRedirected"
                    and (ev["payload"].get("store_id") == store_id
                        or ev["payload"].get("redirected_from") == store_id
                        or ev["payload"].get("from_store_id") == store_id
                        or ev["payload"].get("original_to_store_id") == store_id
                        or ev["payload"].get("return_store_id") == store_id
                        or any((ca or {}).get("store_id") == store_id
                               for ca in ev["payload"].get(
                                   "closed_assignments") or []))]
                if redirect_left:
                    raise sqlite3.DatabaseError(
                        "改向事件仍指向已清退门店: "
                        + ",".join(redirect_left[:5]))
                if leftover:
                    raise sqlite3.DatabaseError(
                        "事件日志仍含该店资料: " + ",".join(leftover[:5]))

            verify_projection()
            if fail_hook is not None:
                fail_hook("before_complete")
            if not already_completed:
                self.mark_completed(store_id, finished_at)
            return {"finished_at": finished_at}

    def _delete_store_events_tx(self, store_id: str) -> int:
        """删除 payload 中出现该门店编号的全部事件（检修许可事件保留）。

        运输交割事件属于"交接资料"，按运单涉及的门店判定归属：发货店、
        原收货店、退回接收方或改向后的归属店命中即删除。仍在进行的交接
        由冻结后写入的改向事件（归属仍在营业的一方）延续。
        """
        permit_placeholders = ",".join("?" * len(PERMIT_EVENT_TYPES))
        cur = self._conn.execute(
            f"DELETE FROM events WHERE type NOT IN ({permit_placeholders})"
            " AND (json_extract(payload, '$.store_id') = ?"
            " OR (type <> 'ShipmentRedirected' AND ("
            "      json_extract(payload, '$.to_store_id') = ?"
            "   OR json_extract(payload, '$.from_store_id') = ?"
            "   OR json_extract(payload, '$.original_to_store_id') = ?"
            "   OR json_extract(payload, '$.return_store_id') = ?))"
            " OR (json_type(payload, '$.store_id') IS NULL"
            "     AND instr(payload, ?) > 0))",
            (*sorted(PERMIT_EVENT_TYPES),
             store_id, store_id, store_id, store_id, store_id,
             json.dumps(store_id)))
        return cur.rowcount or 0

    def _scan_file(self, needles: list, other_store_names: list) -> list:
        """在数据库原始字节中查找不应残留的标识。

        与仍在服务的门店同名时无法区分（保留门店本来就有同名），跳过该名称。
        """
        if not os.path.exists(self.path) or not self.path:
            return []
        skip = set(other_store_names or [])
        targets = [n for n in needles if n and n not in skip]
        found = []
        with open(self.path, "rb") as f:
            data = f.read()
        for n in targets:
            # 事件 payload 以 JSON 存储，标识以带引号的字符串出现；按带引号
            # 的形态匹配，避免 "T1" 命中时间戳等无关子串。
            raw = json.dumps(n, ensure_ascii=False).encode("utf-8")
            if raw in data:
                found.append(str(n))
        return found
