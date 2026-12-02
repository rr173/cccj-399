"""领域核心测试：覆盖任务书中的关键规则。

示例主线：同一标签 ESL-1 先在甲店显示 10 元，被移到乙店显示 8 元，
甲店的写入确认（凭据）迟到。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.clock import LamportClock, LTime          # noqa: E402
from esl_service.domain import (                           # noqa: E402
    CONFIRMED, PENDING, REJECTED, CLAIM_INVALID, CLAIM_VALID,
    DomainError, ESLService,
)
from esl_service.simulator import SimulatedTerminal, StoreNode  # noqa: E402
from esl_service.store import EventStore                   # noqa: E402

JIA, YI, LABEL = "jia", "yi", "ESL-1"


class Base(unittest.TestCase):
    def setUp(self):
        self.store = EventStore(":memory:")
        self.svc = ESLService(self.store, node_id="hq")
        self.svc.register_store(JIA, "甲店")
        self.svc.register_store(YI, "乙店")
        self.svc.register_label(LABEL, "可跨店转借价签")
        self.jia = StoreNode(JIA, LamportClock("store:jia"))
        self.yi = StoreNode(YI, LamportClock("store:yi"))
        self.term_jia = SimulatedTerminal("TERM-JIA-1", JIA, LamportClock("term:jia"))
        self.term_yi = SimulatedTerminal("TERM-YI-1", YI, LamportClock("term:yi"))

    # ---- 常用流程 ----
    def assign_to_jia(self):
        asg = self.svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
        self.jia.clock.observe(LTime.parse(asg["start"]))
        return asg

    def jia_change(self, cents):
        ch = self.jia.new_change(LABEL, cents)
        self.svc.create_price_change(**ch)
        return ch

    def jia_confirm(self, ch):
        conf = self.term_jia.write(LABEL, ch["change_id"], ch["price_cents"],
                                   change_ltime=LTime.parse(ch["change_ltime"]))
        return self.svc.confirm_write(**conf)

    def transfer_to_yi(self):
        """总部收到退回、重新发给乙店（退回消息携带甲店逻辑时钟）。"""
        self.svc.transfer_label(LABEL, YI, assignment_id="asg-yi-1",
                                reported_ltime=self.jia.clock.now().to_dict())
        asg = self.svc.assignments["asg-yi-1"]
        self.yi.clock.observe(LTime.parse(asg["start"]))
        return asg

    def yi_change_and_confirm(self, cents):
        ch = self.yi.new_change(LABEL, cents)
        self.svc.create_price_change(**ch)
        conf = self.term_yi.write(LABEL, ch["change_id"], ch["price_cents"],
                                  change_ltime=LTime.parse(ch["change_ltime"]))
        self.svc.confirm_write(**conf)
        return ch, conf


class TestBasicFlow(Base):
    def test_basic_price_flow(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)  # 10 元
        cur = self.svc.get_current(LABEL, store_id=JIA)
        self.assertIsNone(cur["confirmed"])                 # 未确认前没有在架价
        self.assertEqual([p["change_id"] for p in cur["pending"]], [ch["change_id"]])

        self.jia_confirm(ch)
        cur = self.svc.get_current(LABEL, store_id=JIA)
        self.assertEqual(cur["confirmed"]["price_cents"], 1000)
        self.assertEqual(cur["confirmed"]["status"], CONFIRMED)
        self.assertEqual(cur["pending"], [])

        hist = self.svc.get_history(LABEL, store_id=JIA)["intervals"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["price_cents"], 1000)
        self.assertIsNone(hist[0]["end"])                   # 展示中

    def test_assign_twice_requires_return(self):
        self.assign_to_jia()
        with self.assertRaises(DomainError) as ctx:
            self.svc.assign_label(LABEL, YI)
        self.assertEqual(ctx.exception.code, "LABEL_ALREADY_ASSIGNED")

    def test_query_current_after_return_fails(self):
        self.assign_to_jia()
        self.svc.return_label(LABEL)
        with self.assertRaises(DomainError) as ctx:
            self.svc.get_current(LABEL)
        self.assertEqual(ctx.exception.code, "LABEL_NOT_ASSIGNED")


class TestLateConfirmationAfterTransfer(Base):
    """核心示例：甲店 10 元 -> 调拨乙店 8 元 -> 甲店凭据迟到。"""

    def setUp(self):
        super().setUp()
        self.assign_to_jia()
        self.ch10 = self.jia_change(1000)                   # 甲店开 10 元
        # 店员已用手持机写入在架标签，但确认消息暂未送达总部（凭据迟到）
        self.late_conf = self.term_jia.write(
            LABEL, self.ch10["change_id"], 1000,
            change_ltime=LTime.parse(self.ch10["change_ltime"]))
        # 总部先收到退回 + 调拨乙店的消息
        self.transfer_to_yi()
        self.ch8, _ = self.yi_change_and_confirm(800)       # 乙店 8 元已确认

    def test_current_at_yi_is_8(self):
        cur = self.svc.get_current(LABEL, store_id=YI)
        self.assertEqual(cur["confirmed"]["price_cents"], 800)

    def test_late_confirmation_accepted_as_backfill(self):
        result = self.svc.confirm_write(**self.late_conf)   # 迟到的甲店凭据
        self.assertEqual(result["status"], "ACCEPTED")
        hist = self.svc.get_history(LABEL)
        self.assertEqual(len(hist["intervals"]), 2)
        jia_iv = [i for i in hist["intervals"] if i["store_id"] == JIA][0]
        yi_iv = [i for i in hist["intervals"] if i["store_id"] == YI][0]
        self.assertEqual(jia_iv["price_cents"], 1000)       # 甲确实展示过 10 元
        self.assertEqual(yi_iv["price_cents"], 800)
        self.assertIsNotNone(jia_iv["end"])                 # 随退回而结束
        # 甲店的区间落在旧租用内，不会污染乙店的当前价
        cur = self.svc.get_current(LABEL, store_id=YI)
        self.assertEqual(cur["confirmed"]["price_cents"], 800)

    def test_old_ticket_valid_after_late_confirmation(self):
        self.svc.confirm_write(**self.late_conf)
        claim = self.svc.file_claim("T-001", JIA, LABEL, 1000)
        self.assertEqual(claim["status"], CLAIM_VALID)      # 甲确实见到 10 元
        self.assertEqual(len(claim["basis_interval_ids"]), 1)

    def test_old_ticket_invalid_without_display(self):
        # 凭据未到达前：甲店 10 元从未被证实展示 -> 旧票不可据此处理
        claim = self.svc.file_claim("T-002", JIA, LABEL, 1000)
        self.assertEqual(claim["status"], CLAIM_INVALID)
        # 乙店 8 元已实际展示 -> 可处理
        claim2 = self.svc.file_claim("T-003", YI, LABEL, 800)
        self.assertEqual(claim2["status"], CLAIM_VALID)


class TestOpenedButNeverDisplayed(Base):
    """另一段历史：只"打开"（下发）了 10 元但从未成功显示 -> 旧票不可据此处理。"""

    def test_pending_change_is_not_claim_basis(self):
        self.assign_to_jia()
        self.jia_change(1000)                               # 只开单，未写入确认
        cur = self.svc.get_current(LABEL, store_id=JIA)
        self.assertIsNone(cur["confirmed"])                 # 没有在架价
        self.assertEqual(len(cur["pending"]), 1)            # 只有待发送
        claim = self.svc.file_claim("T-100", JIA, LABEL, 1000)
        self.assertEqual(claim["status"], CLAIM_INVALID)
        self.assertEqual(self.svc.get_claim_basis(LABEL, JIA)["basis"], [])
        self.assertEqual(self.svc.get_history(LABEL)["intervals"], [])


class TestOldStoreCannotOpenNewPrices(Base):
    def setUp(self):
        super().setUp()
        self.assign_to_jia()
        self.ch10 = self.jia_change(1000)
        self.jia_confirm(self.ch10)
        self.transfer_to_yi()

    def test_fresh_change_from_old_store_rejected(self):
        # 甲店已知退回（时钟观察到退回之后），再开新价 -> 拒绝
        self.jia.clock.observe(LTime.parse(
            self.svc.assignments["asg-jia-1"]["end"].to_dict()))
        ch = self.jia.new_change(LABEL, 900)
        result = self.svc.create_price_change(**ch)
        self.assertEqual(result["status"], REJECTED)
        self.assertEqual(result["rejected_reason"], "STORE_DOES_NOT_HOLD_LABEL")

    def test_offline_change_before_return_accepted(self):
        # 退回前离线开的单（逻辑时间落在旧租用窗口内），事后同步 -> 允许补录
        asg = self.svc.assignments["asg-jia-1"]
        offline_ltime = LTime(asg["end"].counter - 1, "store:jia")  # 退回之前
        offline = {
            "change_id": "jia-PC-offline1",
            "store_id": JIA,
            "label_id": LABEL,
            "price_cents": 950,
            "change_ltime": offline_ltime.to_dict(),
        }
        result = self.svc.create_price_change(**offline)
        self.assertEqual(result["status"], PENDING)
        # 其确认也可迟到补票
        conf = self.term_jia.write(LABEL, offline["change_id"], 950,
                                   change_ltime=offline_ltime)
        result = self.svc.confirm_write(**conf)
        self.assertEqual(result["status"], "ACCEPTED")
        prices = [i["price_cents"] for i in
                  self.svc.get_history(LABEL, store_id=JIA)["intervals"]]
        self.assertEqual(prices, [1000, 950])               # 按写入时间排序

    def test_other_store_never_holding_label_rejected(self):
        ch = self.yi.new_change("ESL-1", 700)
        ch["change_id"] = "yi-PC-0099"
        # 乙店此时确实持有标签（调拨后），应允许；换一个从未持有的门店试试
        self.svc.register_store("bing", "丙店")
        bad = {"change_id": "bing-PC-1", "store_id": "bing", "label_id": LABEL,
               "price_cents": 700, "change_ltime": LTime(1, "store:bing").to_dict()}
        result = self.svc.create_price_change(**bad)
        self.assertEqual(result["status"], REJECTED)


class TestPendingAndConfirmedDistinguishable(Base):
    """终态和所有待发送价格相同，必须可区分。"""

    def test_same_price_different_status(self):
        self.assign_to_jia()
        ch1 = self.jia_change(800)
        self.jia_confirm(ch1)                               # 终态：8 元已确认
        ch2 = self.jia_change(800)                          # 待发送：同为 8 元
        ch3 = self.jia_change(800)                          # 待发送：同为 8 元
        cur = self.svc.get_current(LABEL, store_id=JIA)
        self.assertEqual(cur["confirmed"]["price_cents"], 800)
        self.assertEqual(cur["confirmed"]["status"], CONFIRMED)
        pending_ids = [p["change_id"] for p in cur["pending"]]
        self.assertEqual(pending_ids, sorted([ch2["change_id"], ch3["change_id"]]))
        self.assertTrue(all(p["status"] == PENDING for p in cur["pending"]))
        self.assertTrue(all(p["price_cents"] == 800 for p in cur["pending"]))
        # 数值相同但状态/单据不同 -> 可区分
        all_ids = [cur["confirmed"]["confirmation_id"]] + pending_ids
        self.assertEqual(len(set(all_ids)), 3)


class TestCorrection(Base):
    def test_correction_excludes_claim_basis(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        interval_id = self.svc.get_history(LABEL)["intervals"][0]["interval_id"]

        claim_before = self.svc.file_claim("T-200", JIA, LABEL, 1000)
        self.assertEqual(claim_before["status"], CLAIM_VALID)

        # 总部发现摆错标价，纠正该历史展示批
        self.svc.correct_interval("CORR-1", interval_id, action="VOID",
                                  reason="摆错标价")
        self.assertEqual(self.svc.get_claim_basis(LABEL, JIA)["basis"], [])
        claim_after = self.svc.file_claim("T-201", JIA, LABEL, 1000)
        self.assertEqual(claim_after["status"], CLAIM_INVALID)

        # 历史仍在（事件不篡改），只是标记为已纠正
        hist = self.svc.get_history(LABEL)["intervals"]
        self.assertTrue(hist[0]["corrected"])
        # 已登记的旧票按登记时判定，但能看到依据已被纠正
        old = self.svc.get_claim("T-200")
        self.assertEqual(old["status"], CLAIM_VALID)
        self.assertTrue(old["basis_currently_corrected"])

    def test_correction_replace_records_reference_price(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        interval_id = self.svc.get_history(LABEL)["intervals"][0]["interval_id"]
        corr = self.svc.correct_interval("CORR-2", interval_id, action="REPLACE",
                                         replacement_price_cents=900, reason="应为 9 元")
        self.assertEqual(corr["replacement_price_cents"], 900)
        # 替代价从未实际展示 -> 仍不进入理赔依据
        claim = self.svc.file_claim("T-202", JIA, LABEL, 900)
        self.assertEqual(claim["status"], CLAIM_INVALID)


class TestNewLabelDoesNotInheritLiability(Base):
    """礼券/货架更换后的新标签不承接旧价责任。"""

    def test_replacement_label_has_own_basis(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        self.svc.return_label(LABEL)
        # 货架更换：换一块新物理签
        self.svc.register_label("ESL-2", "更换后的新签")
        self.svc.assign_label("ESL-2", JIA, assignment_id="asg-jia-2")
        self.assertEqual(self.svc.get_claim_basis("ESL-2", JIA)["basis"], [])
        claim = self.svc.file_claim("T-300", JIA, "ESL-2", 1000)
        self.assertEqual(claim["status"], CLAIM_INVALID)    # 不承接 ESL-1 的 10 元


class TestNoBackDerivation(Base):
    """物理签复用、新方案生效后，不能拿当前价格倒算旧显示。"""

    def test_current_price_does_not_leak_across_assignments(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        self.transfer_to_yi()
        # 乙店尚未确认任何写入前：当前在架价为空，而不是甲店的 10 元
        cur = self.svc.get_current(LABEL, store_id=YI)
        self.assertIsNone(cur["confirmed"])
        # 历史仍完整保留甲店的展示区间（事件溯源，而非由当前价倒算）
        hist = self.svc.get_history(LABEL, store_id=JIA)["intervals"]
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["price_cents"], 1000)


class TestConfirmationValidation(Base):
    def test_unknown_change_rejected(self):
        self.assign_to_jia()
        result = self.svc.confirm_write(
            confirmation_id="W-X", terminal_id="T", store_id=JIA, label_id=LABEL,
            price_cents=1000, write_ltime=LTime(1, "term:jia").to_dict(),
            change_id="no-such-change")
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason"], "UNKNOWN_CHANGE")

    def test_confirmation_can_backfill_change(self):
        """确认携带完整改价单信息时，可补录改价单并确认（已验证的旧写入事实）。"""
        self.assign_to_jia()
        result = self.svc.confirm_write(
            confirmation_id="W-BF", terminal_id="TERM-JIA-1", store_id=JIA,
            label_id=LABEL, price_cents=1000,
            write_ltime=LTime(3, "term:jia").to_dict(),
            change_id="jia-PC-bf", change_ltime=LTime(2, "store:jia").to_dict())
        self.assertEqual(result["status"], "ACCEPTED")
        self.assertEqual(self.svc.changes["jia-PC-bf"]["status"], CONFIRMED)

    def test_price_mismatch_rejected(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        result = self.svc.confirm_write(
            confirmation_id="W-PM", terminal_id="T", store_id=JIA, label_id=LABEL,
            price_cents=999, write_ltime=LTime(3, "term:jia").to_dict(),
            change_id=ch["change_id"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason"], "PRICE_MISMATCH")

    def test_confirmation_for_rejected_change_rejected(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        self.transfer_to_yi()
        self.jia.clock.observe(LTime.parse(
            self.svc.assignments["asg-jia-1"]["end"].to_dict()))
        bad = self.jia.new_change(LABEL, 900)
        self.svc.create_price_change(**bad)                 # -> REJECTED
        result = self.svc.confirm_write(
            confirmation_id="W-RJ", terminal_id="T", store_id=JIA, label_id=LABEL,
            price_cents=900, write_ltime=LTime(9, "term:jia").to_dict(),
            change_id=bad["change_id"])
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason"], "CHANGE_REJECTED")


class TestClaimTimeWindow(Base):
    def test_seen_ltime_must_fall_in_display_interval(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        self.jia_confirm(ch)
        self.transfer_to_yi()
        # 甲店的展示区间 [写入时间, 退回时间]
        iv = self.svc.get_history(LABEL, store_id=JIA)["intervals"][0]
        ok = self.svc.file_claim("T-400", JIA, LABEL, 1000, seen_ltime=iv["start"])
        self.assertEqual(ok["status"], CLAIM_VALID)
        early = self.svc.file_claim("T-401", JIA, LABEL, 1000,
                                    seen_ltime={"counter": 0, "node": "receipt"})
        self.assertEqual(early["status"], CLAIM_INVALID)    # 展示开始之前
        late = self.svc.file_claim("T-402", JIA, LABEL, 1000,
                                   seen_ltime={"counter": 999, "node": "receipt"})
        self.assertEqual(late["status"], CLAIM_INVALID)     # 退回之后


class TestIdempotency(Base):
    def test_replays_are_idempotent(self):
        self.assign_to_jia()
        ch = self.jia_change(1000)
        again = self.svc.create_price_change(**ch)
        self.assertEqual(again["change_id"], ch["change_id"])
        self.assertEqual(len(self.svc.changes), 1)

        conf = self.term_jia.write(LABEL, ch["change_id"], 1000,
                                   change_ltime=LTime.parse(ch["change_ltime"]))
        self.svc.confirm_write(**conf)
        self.svc.confirm_write(**conf)                      # 重复确认
        self.assertEqual(len(self.svc.confirmations), 1)
        self.assertEqual(len(self.svc.intervals), 1)

        self.svc.file_claim("T-500", JIA, LABEL, 1000)
        self.svc.file_claim("T-500", JIA, LABEL, 1000)      # 重复登记
        self.assertEqual(len(self.svc.claims), 1)


class TestRestartPersistence(unittest.TestCase):
    """重启后仍能跟踪消费者凭据：事件日志落盘，重放恢复。"""

    def test_restart_recovers_everything(self):
        tmp = tempfile.mkdtemp()
        db = os.path.join(tmp, "esl.db")
        try:
            store = EventStore(db)
            svc = ESLService(store, node_id="hq")
            svc.register_store(JIA, "甲店")
            svc.register_store(YI, "乙店")
            svc.register_label(LABEL)
            svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
            svc.create_price_change("jia-PC-1", JIA, LABEL, 1000,
                                    change_ltime={"counter": 2, "node": "store:jia"})
            svc.confirm_write("W-1", "TERM-JIA-1", JIA, LABEL, 1000,
                              {"counter": 3, "node": "term:jia"},
                              change_id="jia-PC-1")
            svc.transfer_label(LABEL, YI, assignment_id="asg-yi-1",
                               reported_ltime={"counter": 4, "node": "store:jia"})
            svc.create_price_change("yi-PC-1", YI, LABEL, 800,
                                    change_ltime={"counter": 6, "node": "store:yi"})
            svc.confirm_write("W-2", "TERM-YI-1", YI, LABEL, 800,
                              {"counter": 7, "node": "term:yi"},
                              change_id="yi-PC-1")
            svc.file_claim("T-900", JIA, LABEL, 1000)
            svc.file_claim("T-901", YI, LABEL, 800)
            store.close()

            # ---- 模拟重启：同一数据库文件重新打开 ----
            store2 = EventStore(db)
            svc2 = ESLService(store2, node_id="hq")
            self.assertEqual(svc2.get_claim("T-900")["status"], CLAIM_VALID)
            self.assertEqual(svc2.get_claim("T-901")["status"], CLAIM_VALID)
            cur = svc2.get_current(LABEL, store_id=YI)
            self.assertEqual(cur["confirmed"]["price_cents"], 800)
            hist = svc2.get_history(LABEL)["intervals"]
            self.assertEqual(len(hist), 2)
            # 重启后业务可继续：新改价单正常开
            svc2.create_price_change("yi-PC-2", YI, LABEL, 850,
                                     change_ltime={"counter": 8, "node": "store:yi"})
            cur = svc2.get_current(LABEL, store_id=YI)
            self.assertEqual([p["change_id"] for p in cur["pending"]], ["yi-PC-2"])
            store2.close()
        finally:
            for f in (db,):
                if os.path.exists(f):
                    os.remove(f)
            os.rmdir(tmp)


if __name__ == "__main__":
    unittest.main()
