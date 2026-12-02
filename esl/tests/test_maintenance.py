"""检修许可与门店最少可用价签数测试。

覆盖任务书的关键规则：
- 下限默认 0；可用 = 在架且无未解除许可；签发即刻扣除；
- 签发 / 设置下限 / 退回 / 调拨的下限守卫与"拒绝不留部分变更"；
- 同一物理签同时只有一个未解除许可；申请编号重送幂等；
- 许可随物理签调拨、随门店清退保留；
- 撤销握手与"撤销 vs 离线开工"以终端实际动作先后为准；
- 开工/完工回报乱序、旧许可迟到回报、消息重送去重、旧消息不改新许可；
- 总部 SQLite 重启后继续处理未结束检修；
- 独立终端模拟端：离线执行、本地持久化、重启补发、撤销裁定与本地拒开工；
- HTTP 入口状态码与 JSON 形态。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.api import make_server                    # noqa: E402
from esl_service.domain import (                           # noqa: E402
    PERMIT_COMPLETED, PERMIT_REVOKED, PERMIT_STARTED,
    DomainError, ESLService,
)
from esl_service.store import EventStore                  # noqa: E402
from esl_service.terminal_agent import (                   # noqa: E402
    TerminalAgent, TERMINAL_VOIDED,
)

TID = "TERM-MAINT-1"
JIA, YI = "jia", "yi"


def report(message_id, permit_id, kind, **extra):
    body = {
        "message_id": message_id,
        "permit_id": permit_id,
        "kind": kind,
        "terminal_id": TID,
        "terminal_seq": extra.pop("terminal_seq", 1),
        "local_ltime": {"counter": extra.pop("lt", 1), "node": f"term:{TID}"},
        "occurred_at": "2026-12-02T00:00:00+00:00",
    }
    body.update(extra)
    return body


class DomainBase(unittest.TestCase):
    def setUp(self):
        self.store = EventStore(":memory:")
        self.svc = ESLService(self.store, node_id="hq")
        self.svc.register_store(JIA, "甲店")
        self.svc.register_store(YI, "乙店")
        for lid in ("A", "B", "C", "Y"):
            self.svc.register_label(lid)
        for lid in ("A", "B", "C"):
            self.svc.assign_label(lid, JIA, assignment_id=f"asg-jia-{lid}")
        self.svc.assign_label("Y", YI, assignment_id="asg-yi-Y")

    def reports(self, *msgs):
        return self.svc.receive_terminal_reports(TID, list(msgs))["results"]

    def event_types(self):
        return [e["type"] for e in self.store.load_all()]


class TestAvailabilityAndFloor(DomainBase):
    def test_default_floor_is_zero_and_counts(self):
        av = self.svc.get_store_availability(JIA)
        self.assertEqual(av["min_available"], 0)
        self.assertEqual(av["on_shelf_count"], 3)
        self.assertEqual(av["available_count"], 3)
        self.assertEqual(av["available_labels"], ["A", "B", "C"])
        self.assertTrue(av["floor_satisfied"])
        self.assertEqual(self.svc.snapshot()["store_floors"], {})

    def test_set_floor_within_available(self):
        out = self.svc.set_min_available(JIA, 2)
        self.assertEqual(out["min_available"], 2)
        self.assertEqual(out["available_count"], 3)
        self.assertTrue(out["floor_satisfied"])
        self.assertEqual(self.svc.floors[JIA], 2)
        self.assertEqual(self.svc.get_store(JIA)["min_available"], 2)

    def test_set_floor_above_available_rejected_without_change(self):
        before = len(self.store.load_all())
        with self.assertRaises(DomainError) as ctx:
            self.svc.set_min_available(JIA, 4)
        self.assertEqual(ctx.exception.code, "FLOOR_EXCEEDS_AVAILABLE")
        self.assertNotIn(JIA, self.svc.floors)  # 下限未落
        self.assertEqual(len(self.store.load_all()), before)  # 无事件

    def test_bad_floor_values(self):
        for bad in (-1, 1.5, "x", True):
            with self.assertRaises(DomainError) as ctx:
                self.svc.set_min_available(JIA, bad)
            self.assertEqual(ctx.exception.code, "BAD_FLOOR", bad)


class TestPermitIssuance(DomainBase):
    def test_issue_deducts_availability_immediately(self):
        p = self.svc.issue_permit("A", permit_id="MT-1")
        self.assertEqual(p["status"], "ISSUED")
        self.assertEqual(p["availability_effect"], "DEDUCTED")
        self.assertEqual(p["current_store_id"], JIA)
        av = self.svc.get_store_availability(JIA)
        self.assertEqual(av["available_count"], 2)
        self.assertEqual(av["available_labels"], ["B", "C"])
        self.assertEqual(av["maintenance_labels"][0]["permit_id"], "MT-1")
        cur = self.svc.get_current("A", store_id=JIA)
        self.assertEqual(cur["maintenance"]["permit_id"], "MT-1")

    def test_same_application_id_resend_returns_original(self):
        p1 = self.svc.issue_permit("A", permit_id="MT-1")
        p2 = self.svc.issue_permit("A", permit_id="MT-1")
        self.assertEqual(p1["permit_id"], p2["permit_id"])
        self.assertEqual(len([e for e in self.store.load_all()
                              if e["type"] == "PermitIssued"]), 1)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 2)
        # 同编号但标签不同 -> 冲突
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("B", permit_id="MT-1")
        self.assertEqual(ctx.exception.code, "PERMIT_ID_CONFLICT")

    def test_one_open_permit_per_physical_label(self):
        self.svc.issue_permit("A", permit_id="MT-1")
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("A", permit_id="MT-2")
        self.assertEqual(ctx.exception.code, "PERMIT_ALREADY_OPEN")
        self.assertNotIn("MT-2", self.svc.permits)

    def test_permit_requires_on_shelf_label(self):
        self.svc.register_label("OFF")
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("OFF", permit_id="MT-X")
        self.assertEqual(ctx.exception.code, "LABEL_NOT_ASSIGNED")
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("NOPE", permit_id="MT-Y")
        self.assertEqual(ctx.exception.code, "UNKNOWN_LABEL")

    def test_issue_breaching_floor_rejected_atomically(self):
        self.svc.set_min_available(JIA, 2)
        self.svc.issue_permit("A", permit_id="MT-1")  # 可用 3 -> 2，恰好达标
        before = len(self.store.load_all())
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("B", permit_id="MT-2")  # 2 -> 1 破下限
        self.assertEqual(ctx.exception.code, "FLOOR_BREACH")
        self.assertNotIn("MT-2", self.svc.permits)
        self.assertEqual(len(self.store.load_all()), before)  # 拒绝不留事件
        av = self.svc.get_store_availability(JIA)
        self.assertEqual(av["available_count"], 2)
        self.assertTrue(av["floor_satisfied"])

    def test_resolve_restores_and_allows_new_permit(self):
        self.svc.issue_permit("A", permit_id="MT-1")
        r = self.reports(report("M-C1", "MT-1", "COMPLETE"))[0]
        self.assertTrue(r["accepted"])
        self.assertEqual(r["permit"]["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)
        # 旧许可解除后，同一签可签发新许可
        p2 = self.svc.issue_permit("A", permit_id="MT-2")
        self.assertEqual(p2["status"], "ISSUED")
        self.assertEqual(self.svc.open_permit_by_label["A"], "MT-2")


class TestFloorOnReturnAndTransfer(DomainBase):
    def test_return_available_label_breaching_floor_rejected(self):
        self.svc.set_min_available(JIA, 3)
        before = len(self.store.load_all())
        with self.assertRaises(DomainError) as ctx:
            self.svc.return_label("A")
        self.assertEqual(ctx.exception.code, "FLOOR_BREACH")
        # 挂牌仍在，且没有发出退回事件
        self.assertEqual(self.svc.open_assignment["A"], "asg-jia-A")
        self.assertEqual(len(self.store.load_all()), before)

    def test_return_permit_label_does_not_change_available(self):
        self.svc.set_min_available(JIA, 2)
        self.svc.issue_permit("A", permit_id="MT-1")  # 可用 B,C = 2
        a = self.svc.return_label("A")  # 带未解除许可：本就不计可用
        self.assertEqual(a["label_id"], "A")
        av = self.svc.get_store_availability(JIA)
        self.assertEqual(av["on_shelf_count"], 2)
        self.assertEqual(av["available_count"], 2)
        self.assertTrue(av["floor_satisfied"])
        # 许可仍在且仍未解除（跟着物理签）
        self.assertEqual(self.svc.get_permit("MT-1")["status"], "ISSUED")

    def test_transfer_available_out_breaching_source_floor_is_atomic(self):
        self.svc.set_min_available(JIA, 3)
        before = len(self.store.load_all())
        with self.assertRaises(DomainError) as ctx:
            self.svc.transfer_label("A", YI, assignment_id="asg-yi-A")
        self.assertEqual(ctx.exception.code, "FLOOR_BREACH")
        # 源店挂牌原样保留；没有退回/调拨事件产生
        self.assertEqual(self.svc.open_assignment["A"], "asg-jia-A")
        self.assertNotIn("asg-yi-A", self.svc.assignments)
        self.assertEqual(len(self.store.load_all()), before)

    def test_transfer_carries_open_permit_and_keeps_floors(self):
        self.svc.set_min_available(JIA, 2)
        self.svc.issue_permit("A", permit_id="MT-1")  # 甲可用 B,C = 2
        self.svc.transfer_label("A", YI, assignment_id="asg-yi-A")
        # 甲店：A 已不在架；B,C 仍可用 2，下限不破
        jia = self.svc.get_store_availability(JIA)
        self.assertEqual(jia["on_shelf_count"], 2)
        self.assertEqual(jia["available_count"], 2)
        # 乙店：Y 可用；A 带未解除许可，不可用
        yi = self.svc.get_store_availability(YI)
        self.assertEqual(yi["on_shelf_count"], 2)
        self.assertEqual(yi["available_count"], 1)
        self.assertEqual(yi["maintenance_labels"][0]["label_id"], "A")
        self.assertEqual(yi["maintenance_labels"][0]["permit_id"], "MT-1")
        p = self.svc.get_permit("MT-1")
        self.assertEqual(p["current_store_id"], YI)
        # 乙店下限不能设到高于当前可用
        with self.assertRaises(DomainError) as ctx:
            self.svc.set_min_available(YI, 2)
        self.assertEqual(ctx.exception.code, "FLOOR_EXCEEDS_AVAILABLE")
        self.svc.set_min_available(YI, 1)  # 恰好达标
        # 完工回报后许可解除，乙店可用恢复为 2
        r = self.reports(report("M-C", "MT-1", "COMPLETE"))[0]
        self.assertEqual(r["permit"]["status"], PERMIT_COMPLETED)
        yi = self.svc.get_store_availability(YI)
        self.assertEqual(yi["available_count"], 2)
        self.assertTrue(yi["floor_satisfied"])

    def test_transfer_available_label_increases_destination(self):
        self.svc.transfer_label("B", YI, assignment_id="asg-yi-B")
        yi = self.svc.get_store_availability(YI)
        self.assertEqual(yi["available_count"], 2)  # Y + B

    def test_transfer_to_unknown_store_rejects_without_partial(self):
        before = len(self.store.load_all())
        with self.assertRaises(DomainError):
            self.svc.transfer_label("A", "nowhere")
        self.assertEqual(self.svc.open_assignment["A"], "asg-jia-A")
        self.assertEqual(len(self.store.load_all()), before)

    def test_transfer_with_reused_assignment_id_rejects_atomically(self):
        before = len(self.store.load_all())
        # 用源租用自己的单号作为新单号（且目标就是同店）：必须在发事件前拒绝
        with self.assertRaises(DomainError) as ctx:
            self.svc.transfer_label("A", JIA, assignment_id="asg-jia-A")
        self.assertEqual(ctx.exception.code, "ASSIGNMENT_ID_REUSED")
        self.assertEqual(self.svc.open_assignment["A"], "asg-jia-A")
        self.assertIsNone(self.svc.assignments["asg-jia-A"]["end"])
        self.assertEqual(len(self.store.load_all()), before)
        # 撞其它已用单号同样拒绝
        with self.assertRaises(DomainError):
            self.svc.transfer_label("A", YI, assignment_id="asg-jia-B")
        self.assertEqual(self.svc.open_assignment["A"], "asg-jia-A")
        self.assertEqual(len(self.store.load_all()), before)


class TestRevokeAndReports(DomainBase):
    def issue(self, pid="MT-1", lid="A"):
        return self.svc.issue_permit(lid, permit_id=pid)

    def test_revoke_request_keeps_deduction_until_ack(self):
        self.issue()
        p = self.svc.request_permit_revoke("MT-1", revoke_id="RV-1")
        self.assertEqual(p["status"], "REVOKE_REQUESTED")
        self.assertTrue(p["revoke_pending"])
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 2)
        # 重复请求幂等
        p2 = self.svc.request_permit_revoke("MT-1")
        self.assertEqual(p2["revoke_id"], "RV-1")
        self.assertEqual(len([e for e in self.store.load_all()
                              if e["type"] == "PermitRevokeRequested"]), 1)
        # 终端作废确认 -> 恢复
        r = self.reports(report("M-ACK", "MT-1", "REVOKE_ACK", revoke_id="RV-1"))[0]
        self.assertTrue(r["accepted"])
        self.assertEqual(r["permit"]["status"], PERMIT_REVOKED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)

    def test_revoke_after_start_rejected(self):
        self.issue()
        self.reports(report("M-S", "MT-1", "START"))
        with self.assertRaises(DomainError) as ctx:
            self.svc.request_permit_revoke("MT-1")
        self.assertEqual(ctx.exception.code, "PERMIT_ALREADY_STARTED")

    def test_race_start_first_then_denied_then_complete(self):
        self.issue()
        self.svc.request_permit_revoke("MT-1", revoke_id="RV-1")
        # 开工回报晚于撤销请求到达（离线先开工的事实）
        r1 = self.reports(report("M-S", "MT-1", "START"))[0]
        self.assertEqual(r1["permit"]["status"], PERMIT_STARTED)
        self.assertTrue(r1["permit"]["revoke_pending"])  # 撤销仍待裁定
        # 终端裁定：开工在先 -> DENIED
        r2 = self.reports(report("M-D", "MT-1", "REVOKE_DENIED",
                                 revoke_id="RV-1"))[0]
        self.assertEqual(r2["permit"]["status"], PERMIT_STARTED)
        self.assertFalse(r2["permit"]["revoke_pending"])
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 2)
        # 已开工必须等完工
        r3 = self.reports(report("M-C", "MT-1", "COMPLETE"))[0]
        self.assertEqual(r3["permit"]["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)

    def test_race_void_first_keeps_revoked_against_late_start(self):
        self.issue()
        self.svc.request_permit_revoke("MT-1", revoke_id="RV-1")
        self.reports(report("M-ACK", "MT-1", "REVOKE_ACK", revoke_id="RV-1"))
        self.assertEqual(self.svc.get_permit("MT-1")["status"], PERMIT_REVOKED)
        # 迟到的开工回报（旧许可的延迟消息）不能改变终态、不能重新扣减
        r = self.reports(report("M-S-LATE", "MT-1", "START", lt=99))[0]
        self.assertTrue(r["accepted"])
        p = self.svc.get_permit("MT-1")
        self.assertEqual(p["status"], PERMIT_REVOKED)
        self.assertIsNotNone(p["start"])  # 事实仍补记
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)

    def test_complete_can_arrive_before_start(self):
        self.issue()
        r = self.reports(report("M-C", "MT-1", "COMPLETE"))[0]
        self.assertEqual(r["permit"]["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)
        # 开工回报迟于完工回报
        r2 = self.reports(report("M-S-LATE", "MT-1", "START"))[0]
        self.assertTrue(r2["accepted"])
        self.assertEqual(self.svc.get_permit("MT-1")["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 3)

    def test_old_permit_late_report_cannot_change_new_permit(self):
        self.svc.issue_permit("A", permit_id="MT-1")
        self.reports(report("M-C1", "MT-1", "COMPLETE"))
        # 旧许可解除后，同一物理签签发新许可
        self.svc.issue_permit("A", permit_id="MT-2")
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 2)
        # 旧许可 MT-1 的迟到开工回报此时才到
        self.reports(report("M-OLD-S", "MT-1", "START", lt=77))
        p1 = self.svc.get_permit("MT-1")
        p2 = self.svc.get_permit("MT-2")
        self.assertEqual(p1["status"], PERMIT_COMPLETED)
        self.assertEqual(p2["status"], "ISSUED")
        # 标签 A 只被新许可扣一次
        self.assertEqual(self.svc.open_permit_by_label["A"], "MT-2")
        av = self.svc.get_store_availability(JIA)
        self.assertEqual(av["available_count"], 2)
        self.assertEqual([m["permit_id"] for m in av["maintenance_labels"]], ["MT-2"])

    def test_message_redelivery_is_idempotent(self):
        self.issue()
        msg = report("M-SAME", "MT-1", "START")
        r1 = self.reports(msg)[0]
        r2 = self.reports(json.loads(json.dumps(msg)))[0]  # 完全重送
        self.assertFalse(r1["duplicate"])
        self.assertTrue(r2["duplicate"])
        starts = [e for e in self.store.load_all()
                  if e["type"] == "PermitStartReported"]
        self.assertEqual(len(starts), 1)  # 消息重送不能重复生效
        # 同一 message_id 用于其它许可/类型 -> 冲突
        bad = report("M-SAME", "MT-1", "COMPLETE")
        r3 = self.reports(bad)[0]
        self.assertFalse(r3["accepted"])
        self.assertEqual(r3["error"], "MESSAGE_ID_CONFLICT")

    def test_unknown_permit_and_terminal_mismatch(self):
        r = self.reports(report("M-X", "MT-NOPE", "START"))[0]
        self.assertFalse(r["accepted"])
        self.assertEqual(r["error"], "UNKNOWN_PERMIT")
        self.svc.issue_permit("A", permit_id="MT-1")
        r = self.svc.receive_terminal_reports(
            "TERM-OTHER", [report("M-S", "MT-1", "START")])["results"][0]
        self.assertFalse(r["accepted"])
        self.assertEqual(r["error"], "TERMINAL_MISMATCH")

    def test_batch_partial_failure_continues(self):
        self.svc.issue_permit("A", permit_id="MT-1")
        results = self.svc.receive_terminal_reports(TID, [
            report("M-BAD", "MT-NOPE", "START"),
            report("M-OK", "MT-1", "START"),
        ])["results"]
        self.assertEqual([r["accepted"] for r in results], [False, True])


class TestHQRestartPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="esl-maint-hq-")
        self.db = os.path.join(self.tmp, "hq.db")
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")
        self.svc.register_store(JIA, "甲店")
        self.svc.register_label("A")
        self.svc.assign_label("A", JIA, assignment_id="asg-jia-A")
        self.svc.set_min_available(JIA, 0)
        self.svc.issue_permit("A", permit_id="MT-1")
        self.svc.request_permit_revoke("MT-1", revoke_id="RV-1")
        self.svc.receive_terminal_reports(TID, [
            report("M-S", "MT-1", "START", terminal_seq=1),
        ])

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def restart(self):
        self.store.close()
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")

    def test_state_replayed_and_work_continues_after_restart(self):
        self.restart()
        p = self.svc.get_permit("MT-1")
        self.assertEqual(p["status"], PERMIT_STARTED)  # REVOKE_REQUESTED + START
        self.assertTrue(p["revoke_pending"])
        self.assertEqual(p["start"]["message_id"], "M-S")
        self.assertEqual(self.svc.floors[JIA], 0)
        self.assertEqual(self.svc.open_permit_by_label["A"], "MT-1")
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 0)
        # 重启后继续处理未结束检修：终端完工回报被接受并恢复
        r = self.svc.receive_terminal_reports(TID, [
            report("M-C", "MT-1", "COMPLETE", terminal_seq=2),
        ])["results"][0]
        self.assertTrue(r["accepted"])
        self.assertEqual(r["permit"]["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 1)
        # 再重启，终态持久
        self.restart()
        self.assertEqual(self.svc.get_permit("MT-1")["status"], PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 1)


class TestDecommissionKeepsPermits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="esl-maint-dec-")
        self.db = os.path.join(self.tmp, "hq.db")
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")
        self.svc.register_store(JIA, "甲店")
        self.svc.register_store(YI, "乙店")
        self.svc.register_label("A", "跨店签")
        self.svc.register_label("B", "另一块")
        self.svc.assign_label("A", JIA, assignment_id="asg-jia-A")
        self.svc.assign_label("B", JIA, assignment_id="asg-jia-B")
        # 甲店原有业务资料（清退必须物理清除的标识）
        self.svc.create_price_change(
            "jia-PC-1", JIA, "A", 1000,
            change_ltime={"counter": 2, "node": "store:jia"})
        self.svc.confirm_write(
            "W-JIA-1", "TERM-JIA-1", JIA, "A", 1000,
            {"counter": 3, "node": "term:jia"}, change_id="jia-PC-1")
        self.svc.file_claim("T-1", JIA, "A", 1000)
        self.svc.set_min_available(JIA, 1)  # 2 块签、可用 2
        # 许可 MT-SURVIVE-1 挂在 A 上（签发后可用 1，恰好等于下限），始终未解除
        self.svc.issue_permit("A", permit_id="MT-SURVIVE-1")

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def restart(self):
        self.store.close()
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")

    def test_decommission_purges_store_but_keeps_open_permit(self):
        result = self.svc.decommission_store(JIA)
        self.assertEqual(result["state"], "COMPLETED")
        # 本店资料清除，下限清除
        self.assertNotIn(JIA, self.svc.stores)
        self.assertNotIn(JIA, self.svc.floors)
        with self.assertRaises(DomainError) as ctx:
            self.svc.get_claim("T-1")
        self.assertEqual(ctx.exception.code, "UNKNOWN_TICKET")
        # 未解除许可继续有效
        p = self.svc.get_permit("MT-SURVIVE-1")
        self.assertEqual(p["status"], "ISSUED")
        self.assertEqual(p["label_id"], "A")
        # 事件日志：许可事件保留，其它甲店事件删除
        types = [(e["type"], e["payload"].get("store_id"))
                 for e in self.store.load_all()]
        self.assertTrue(any(t == "PermitIssued" and sid == JIA for t, sid in types))
        self.assertFalse([e for e in self.store.load_all()
                          if e["type"] not in ("PermitIssued",
                                               "PermitRevokeRequested",
                                               "PermitStartReported",
                                               "PermitCompleteReported",
                                               "PermitRevokeConfirmed",
                                               "PermitRevokeDenied")
                          and e["payload"].get("store_id") == JIA])
        # 数据库原始字节：甲店独有标识消失，许可编号保留。
        # 短单号按 purge 自身的口径用"带引号的 JSON 字符串形态"匹配，
        # 避免与保留下来的共享终端号 TERM-MAINT-1 中的子串碰撞。
        with open(self.db, "rb") as f:
            data = f.read()
        for marker in ("甲店", "TERM-JIA-1", "jia-PC-1", "W-JIA-1",
                       '"T-1"', "asg-jia-A"):
            self.assertNotIn(marker.encode(), data, marker)
        self.assertIn(b"MT-SURVIVE-1", data)
        # 释放的标签 A 可挂牌到乙店；未解除许可跟签走、仍不可用
        self.svc.assign_label("A", YI, assignment_id="asg-yi-A")
        yi = self.svc.get_store_availability(YI)
        self.assertEqual(yi["on_shelf_count"], 1)
        self.assertEqual(yi["available_count"], 0)
        self.assertEqual(yi["maintenance_labels"][0]["permit_id"], "MT-SURVIVE-1")
        # 终端仍能看到该许可并完工 -> 乙店可用恢复
        sync = self.svc.terminal_sync(TID)
        self.assertIn("MT-SURVIVE-1", [p["permit_id"] for p in sync["permits"]])
        r = self.svc.receive_terminal_reports(TID, [
            report("M-S", "MT-SURVIVE-1", "START"),
            report("M-C", "MT-SURVIVE-1", "COMPLETE"),
        ])["results"]
        self.assertTrue(all(x["accepted"] for x in r))
        yi = self.svc.get_store_availability(YI)
        self.assertEqual(yi["available_count"], 1)
        # 重启后清退完成态与许可终态都保持
        self.restart()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual(self.svc.get_permit("MT-SURVIVE-1")["status"],
                         PERMIT_COMPLETED)
        self.assertEqual(self.svc.get_store_availability(YI)["available_count"], 1)

    def test_pending_revoke_survives_decommission_and_restart(self):
        # 丙店清退时许可处于 REVOKE_REQUESTED，撤销请求仍要能投递给终端
        self.svc.register_store("bing", "丙店")
        self.svc.register_label("D")
        self.svc.assign_label("D", "bing", assignment_id="asg-bing-D")
        self.svc.issue_permit("D", permit_id="MT-BING")
        self.svc.request_permit_revoke("MT-BING", revoke_id="RV-BING")
        self.svc.decommission_store("bing")
        sync = self.svc.terminal_sync(TID)
        reqs = {(r["permit_id"], r["revoke_id"]) for r in sync["revoke_requests"]}
        self.assertIn(("MT-BING", "RV-BING"), reqs)
        self.restart()
        sync = self.svc.terminal_sync(TID)
        reqs = [r for r in sync["revoke_requests"] if r["permit_id"] == "MT-BING"]
        self.assertEqual(len(reqs), 1)
        # 终端作废确认后许可解除
        r = self.svc.receive_terminal_reports(TID, [
            report("M-ACK-B", "MT-BING", "REVOKE_ACK",
                   revoke_id="RV-BING")])["results"][0]
        self.assertTrue(r["accepted"])
        self.assertEqual(r["permit"]["status"], PERMIT_REVOKED)


class HttpMaintenanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = EventStore(":memory:")
        cls.svc = ESLService(cls.store, node_id="hq")
        cls.server = make_server(cls.svc, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()

    def http(self, method, path, body=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def seed(self, sid="http-jia"):
        self.http("POST", "/api/stores", {"store_id": sid, "name": "HTTP甲"})
        self.http("POST", "/api/labels", {"label_id": f"{sid}-A"})
        self.http("POST", f"/api/labels/{sid}-A/assign", {"store_id": sid})

    def test_full_http_permit_flow(self):
        sid = "http-flow"
        self.seed(sid)  # 1 块在架签，下限默认 0
        code, av = self.http("GET", f"/api/stores/{sid}/availability")
        self.assertEqual(code, 200)
        self.assertEqual(av["available_count"], 1)
        # 下限高于当前可用 -> 拒绝且原值保持默认 0
        code, body = self.http("POST", f"/api/stores/{sid}/min-available",
                               {"min_available": 2})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "FLOOR_EXCEEDS_AVAILABLE")
        code, av = self.http("GET", f"/api/stores/{sid}/availability")
        self.assertEqual(av["min_available"], 0)

        code, p = self.http("POST", "/api/permits",
                            {"permit_id": "HTTP-MT-1", "label_id": f"{sid}-A"})
        self.assertEqual(code, 200)
        self.assertEqual(p["status"], "ISSUED")
        # 重送同一申请编号
        code, p2 = self.http("POST", "/api/permits",
                              {"permit_id": "HTTP-MT-1", "label_id": f"{sid}-A"})
        self.assertEqual(code, 200)
        self.assertEqual(p2["permit_id"], "HTTP-MT-1")

        code, av = self.http("GET", f"/api/stores/{sid}/availability")
        self.assertEqual(av["available_count"], 0)
        self.assertEqual(av["maintenance_count"], 1)
        self.assertTrue(av["floor_satisfied"])  # 下限仍为 0

    def test_http_floor_breach_blocks_issue(self):
        sid = "http-floor"
        self.seed(sid)  # 1 块签
        self.http("POST", f"/api/stores/{sid}/min-available", {"min_available": 1})
        code, body = self.http("POST", "/api/permits",
                               {"permit_id": "HTTP-MT-2", "label_id": f"{sid}-A"})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "FLOOR_BREACH")
        code, _ = self.http("GET", "/api/permits/HTTP-MT-2")
        self.assertEqual(code, 404)
        code, body = self.http("GET", "/api/permits/NOPE")
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "UNKNOWN_PERMIT")

    def test_http_reports_sync_and_queries(self):
        sid = "http-rep"
        self.seed(sid)
        self.http("POST", "/api/permits",
                  {"permit_id": "HTTP-MT-3", "label_id": f"{sid}-A"})
        code, sync = self.http("GET", f"/api/terminal/{TID}/sync")
        self.assertEqual(code, 200)
        self.assertIn("HTTP-MT-3", [p["permit_id"] for p in sync["permits"]])
        # 单条回报（非 batch 包装）
        code, resp = self.http("POST", f"/api/terminal/{TID}/reports",
                               report("HTTP-M-S", "HTTP-MT-3", "START"))
        self.assertEqual(code, 200)
        self.assertTrue(resp["results"][0]["accepted"])
        # 批量完工
        code, resp = self.http("POST", f"/api/terminal/{TID}/reports",
                               {"reports": [report("HTTP-M-C", "HTTP-MT-3",
                                                   "COMPLETE")]})
        self.assertEqual(code, 200)
        self.assertEqual(resp["results"][0]["permit"]["status"], PERMIT_COMPLETED)
        # 列表 / 按标签 / 全量可用性
        code, lst = self.http("GET", f"/api/permits?store_id={sid}")
        self.assertEqual(code, 200)
        self.assertEqual([p["permit_id"] for p in lst["permits"]], ["HTTP-MT-3"])
        code, lp = self.http("GET", f"/api/labels/{sid}-A/permits")
        self.assertEqual(code, 200)
        self.assertEqual(len(lp["permits"]), 1)
        code, allav = self.http("GET", "/api/availability")
        self.assertEqual(code, 200)
        self.assertTrue(any(s["store_id"] == sid for s in allav["stores"]))
        code, cur = self.http("GET", f"/api/labels/{sid}-A/current?store_id={sid}")
        self.assertEqual(code, 200)
        self.assertIsNone(cur["maintenance"])

    def test_http_revoke_flow(self):
        sid = "http-rev"
        self.seed(sid)
        self.http("POST", "/api/permits",
                  {"permit_id": "HTTP-MT-4", "label_id": f"{sid}-A"})
        code, p = self.http("POST", "/api/permits/HTTP-MT-4/revoke", {})
        self.assertEqual(code, 200)
        self.assertEqual(p["status"], "REVOKE_REQUESTED")
        code, sync = self.http("GET", f"/api/terminal/{TID}/sync")
        self.assertIn(("HTTP-MT-4"),
                      [r["permit_id"] for r in sync["revoke_requests"]])
        code, resp = self.http("POST", f"/api/terminal/{TID}/reports",
                               report("HTTP-M-ACK", "HTTP-MT-4", "REVOKE_ACK"))
        self.assertEqual(code, 200)
        self.assertEqual(resp["results"][0]["permit"]["status"], PERMIT_REVOKED)
        # 已解除后再撤销 -> 409
        code, body = self.http("POST", "/api/permits/HTTP-MT-4/revoke", {})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "PERMIT_RESOLVED")


class TestTerminalAgentOverHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = EventStore(":memory:")
        cls.svc = ESLService(cls.store, node_id="hq")
        cls.svc.register_store(JIA, "甲店")
        cls.svc.register_label("T-A")
        cls.svc.assign_label("T-A", JIA, assignment_id="asg-t-A")
        cls.server = make_server(cls.svc, host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.tmp = tempfile.mkdtemp(prefix="esl-term-")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.store.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def agent(self, name, online=True):
        return TerminalAgent(os.path.join(self.tmp, f"{name}.db"),
                            base_url=self.url, terminal_id=TID, online=online)

    def test_offline_start_complete_restart_and_resend(self):
        self.svc.issue_permit("T-A", permit_id="AG-MT-1")
        a1 = self.agent("flow1")
        sync = a1.sync()
        self.assertEqual(sync["pulled"], 1)
        a1.close()
        # 模拟终端重启 + 与总部断开：新进程/新实例、本地库接续
        a2 = self.agent("flow1", online=False)
        r1 = a2.start("AG-MT-1")
        self.assertTrue(r1["ok"])
        r2 = a2.complete("AG-MT-1")
        self.assertTrue(r2["ok"])
        off = a2.sync()
        self.assertFalse(off["connected"])
        self.assertEqual(len(off["pending_messages"]), 2)
        a2.close()
        # 恢复连接（再次重启的新实例）补发
        a3 = self.agent("flow1", online=True)
        sync = a3.sync()
        kinds = [p["kind"] for p in sync["pushed"]]
        self.assertEqual(kinds, ["START", "COMPLETE"])
        self.assertTrue(all(not p["duplicate"] for p in sync["pushed"]))
        self.assertEqual(sync["outbox_pending"], 0)
        # 再同步一次：无消息重发
        again = a3.sync()
        self.assertEqual(again["pushed"], [])
        a3.close()
        p = self.svc.get_permit("AG-MT-1")
        self.assertEqual(p["status"], PERMIT_COMPLETED)
        # 总部只收到每类一条事件（重送靠 message_id 去重）
        self.assertEqual(
            [e["type"] for e in self.store.load_all()
             if e["payload"].get("permit_id") == "AG-MT-1"
             and e["type"].startswith("Permit") and "Reported" in e["type"]],
            ["PermitStartReported", "PermitCompleteReported"])

    def test_void_race_terminal_refuses_later_start(self):
        self.svc.issue_permit("T-A", permit_id="AG-MT-2")
        a = self.agent("void")
        a.sync()
        self.svc.request_permit_revoke("AG-MT-2", revoke_id="RV-AG-2")
        sync = a.sync()
        self.assertEqual(sync["revoke_verdicts"][0]["verdict"], "ACK_VOIDED")
        a.close()
        p = self.svc.get_permit("AG-MT-2")
        self.assertEqual(p["status"], PERMIT_REVOKED)
        # 重启后的终端本地仍为 VOIDED，重新拉取许可后开工被拒
        a2 = self.agent("void")
        a2.sync()  # 总部重新下发同一许可
        r = a2.start("AG-MT-2")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "LOCAL_VOIDED")
        row = a2._get_permit_row("AG-MT-2")
        self.assertEqual(row["local_state"], TERMINAL_VOIDED)
        a2.close()

    def test_start_wins_revoke_denied_then_complete(self):
        self.svc.issue_permit("T-A", permit_id="AG-MT-3")
        a = self.agent("race")
        a.sync()
        a.close()
        # 离线开工（新实例 = 重启，且离线）
        off = self.agent("race", online=False)
        self.assertTrue(off.start("AG-MT-3")["ok"])
        off.close()
        # 总部此时请求撤销（不知道离线开工）
        self.svc.request_permit_revoke("AG-MT-3", revoke_id="RV-AG-3")
        on = self.agent("race", online=True)
        sync = on.sync()
        verdict = sync["revoke_verdicts"][0]
        self.assertEqual(verdict["verdict"], "DENIED")
        self.assertEqual([p["kind"] for p in sync["pushed"]],
                         ["START", "REVOKE_DENIED"])
        p = self.svc.get_permit("AG-MT-3")
        self.assertEqual(p["status"], PERMIT_STARTED)
        self.assertFalse(p["revoke_pending"])
        # 完工补发
        self.assertTrue(on.complete("AG-MT-3")["ok"])
        on.sync()
        on.close()
        self.assertEqual(self.svc.get_permit("AG-MT-3")["status"], PERMIT_COMPLETED)

    def test_sync_against_dead_hq_is_safe(self):
        a = TerminalAgent(os.path.join(self.tmp, "dead.db"),
                          base_url="http://127.0.0.1:1", terminal_id=TID)
        sync = a.sync()
        self.assertFalse(sync["connected"])
        self.assertIn("error", sync)
        a.close()


if __name__ == "__main__":
    unittest.main()
