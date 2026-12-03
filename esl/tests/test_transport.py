"""运输交割（跨店调拨运单 / 分批交货）测试。

覆盖：
- 登记运单：整批离架、在途占用、发货店下限整批校验、旧入口不能取走；
- 承运人与收货店记录任意先后到达，双方到齐才新建挂牌；
- 部分交割、运单不得提前结清、逐签接受/拒收且决定不可反改；
- 拒收退回：承运人与发货店（或总部仓库）都确认后才重新挂牌；
- 门店清退改向：收货店冻结 -> 尚未交割的签退回；发货店冻结 -> 退总部仓库；
  已交割到退出门店的签被释放；退出门店交接资料清除、其他运单不受影响；
- 业务编号重送幂等、同编号改内容拒绝；中断重启后两方只报一方/退回中/
  部分交割的运单都能续办，且不留下半笔在途占用或挂牌。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.domain import DomainError, ESLService      # noqa: E402
from esl_service.store import EventStore                     # noqa: E402

JIA, YI, BING = "jia", "yi", "bing"
LABELS = ("D1", "D2", "D3")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "esl.db")
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")
        for sid, name in ((JIA, "甲店"), (YI, "乙店"), (BING, "丙店")):
            self.svc.register_store(sid, name)
        for lid in LABELS:
            self.svc.register_label(lid)
            self.svc.assign_label(lid, JIA, assignment_id=f"asg-jia-{lid}")

    def tearDown(self):
        try:
            self.store.close()
        finally:
            for f in os.listdir(self.tmp):
                os.remove(os.path.join(self.tmp, f))
            os.rmdir(self.tmp)

    def restart(self):
        self.store.close()
        self.store = EventStore(self.db)
        self.svc = ESLService(self.store, node_id="hq")

    def events(self, etype=None):
        evs = self.store.load_all()
        return [e for e in evs if e["type"] == etype] if etype else evs

    def case(self, shipment_id, label_id):
        for c in self.svc.get_shipment(shipment_id)["labels"]:
            if c["label_id"] == label_id:
                return c
        self.fail(f"{label_id} 不在运单 {shipment_id}")

    def labels(self, shipment_id):
        return {c["label_id"]: c
                for c in self.svc.get_shipment(shipment_id)["labels"]}

    def ship(self, label_ids=("D1", "D2"), shipment_id="S1",
             from_store=JIA, to_store=YI):
        return self.svc.register_shipment(shipment_id, from_store, to_store,
                                          list(label_ids))


class TestRegister(Base):
    def test_batch_leaves_shelves_and_enters_transit(self):
        out = self.ship()
        self.assertEqual(out["status"], "IN_TRANSIT")
        self.assertEqual(out["label_count"], 2)
        self.assertEqual(out["in_transit_count"], 2)
        self.assertEqual(sorted(out["awaiting"]),
                         ["CARRIER_DELIVERY", "RECEIVER_DECISION"])
        # 整批离开原挂牌；历史租金到期，没有新挂牌
        for lid in ("D1", "D2"):
            self.assertNotIn(lid, self.svc.open_assignment)
            self.assertTrue(self.svc.get_label_shipment_status(lid)["in_transport"])
        old = self.svc.assignments["asg-jia-D1"]
        self.assertEqual(old["end_reason"], "shipped")
        self.assertIsNotNone(old["end"])
        self.assertEqual(self.svc.get_store_availability(JIA)["on_shelf_count"], 1)

    def test_floor_is_checked_for_whole_batch(self):
        self.svc.set_min_available(JIA, 2)  # 3 块可用，最多走 1 块
        before = len(self.events())
        with self.assertRaises(DomainError) as ctx:
            self.ship()
        self.assertEqual(ctx.exception.code, "FLOOR_BREACH")
        self.assertEqual(len(self.events()), before)  # 整批拒绝，无部分变更
        self.assertEqual(set(self.svc.open_assignment), set(LABELS))

    def test_floor_allows_batch_within_limit(self):
        self.svc.set_min_available(JIA, 2)
        self.ship(("D1",))
        self.assertEqual(self.svc.get_store_availability(JIA)["available_count"], 2)
        self.assertTrue(self.svc.get_store_availability(JIA)["floor_satisfied"])

    def test_requires_distinct_stores_and_assigned_labels(self):
        with self.assertRaises(DomainError) as ctx:
            self.ship(from_store=JIA, to_store=JIA)
        self.assertEqual(ctx.exception.code, "SAME_STORE")
        self.svc.register_label("Y1")
        self.svc.assign_label("Y1", YI, assignment_id="asg-yi-Y1")
        with self.assertRaises(DomainError) as ctx:
            self.ship(("D1", "Y1"))
        self.assertEqual(ctx.exception.code, "LABEL_NOT_AT_SENDER")
        self.assertIn("D1", self.svc.open_assignment)  # 整批拒绝

    def test_no_duplicate_label_in_shipment(self):
        with self.assertRaises(DomainError) as ctx:
            self.ship(("D1", "D1"))
        self.assertEqual(ctx.exception.code, "DUPLICATE_LABEL")

    def test_shipment_id_resend_idempotent_and_conflict(self):
        self.ship()
        n = len(self.events())
        again = self.ship()
        self.assertEqual(again["shipment_id"], "S1")
        self.assertEqual(len(self.events()), n)  # 未重复落事件
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_shipment("S1", JIA, BING, ["D1", "D2"])
        self.assertEqual(ctx.exception.code, "SHIPMENT_ID_CONFLICT")

    def test_in_transit_label_cannot_be_taken_by_legacy_or_other_shipment(self):
        self.ship(("D1",))
        with self.assertRaises(DomainError) as ctx:
            self.svc.assign_label("D1", BING, assignment_id="asg-bing-D1")
        self.assertEqual(ctx.exception.code, "LABEL_IN_TRANSIT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.return_label("D1")
        self.assertEqual(ctx.exception.code, "LABEL_IN_TRANSIT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.transfer_label("D1", BING)
        self.assertEqual(ctx.exception.code, "LABEL_IN_TRANSIT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_shipment("S2", JIA, BING, ["D1"])
        self.assertEqual(ctx.exception.code, "LABEL_IN_SHIPMENT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.issue_permit("D1")
        self.assertEqual(ctx.exception.code, "LABEL_IN_TRANSIT")
        # 在途签不接受新上架价（按既有规则留痕拒绝）
        ch = self.svc.create_price_change("pc-x", JIA, "D1", 1000)
        self.assertEqual(ch["status"], "REJECTED")


class TestPartialDelivery(Base):
    def test_both_sides_required_before_assignment(self):
        self.ship()
        self.svc.carrier_deliver("S1", "D1")
        self.assertEqual(self.case("S1", "D1")["status"], "IN_TRANSIT")
        self.assertNotIn("D1", self.svc.open_assignment)
        self.assertEqual(self.case("S1", "D1")["awaiting"], ["RECEIVER_DECISION"])
        out = self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertEqual(self.labels("S1")["D1"]["status"], "ACCEPTED")
        self.assertEqual(self.svc.open_assignment["D1"], "asg-ship-S1-D1")
        self.assertEqual(self.svc.assignments["asg-ship-S1-D1"]["store_id"], YI)
        # 运单尚未结清：D2 还在等双方
        self.assertEqual(out["status"], "IN_TRANSIT")
        self.assertEqual(out["accepted_count"], 1)
        self.assertEqual(out["in_transit_count"], 1)

    def test_receiver_record_may_arrive_first(self):
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertEqual(self.case("S1", "D1")["status"], "IN_TRANSIT")
        self.assertEqual(self.case("S1", "D1")["awaiting"], ["CARRIER_DELIVERY"])
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.carrier_deliver("S1", "D1")
        self.assertEqual(self.case("S1", "D1")["status"], "ACCEPTED")
        self.assertIn("D1", self.svc.open_assignment)

    def test_wrong_counterparty_or_direction_does_not_settle(self):
        self.ship(("D1",))
        with self.assertRaises(DomainError) as ctx:
            self.svc.carrier_deliver("S1", "D1", counterparty=BING)
        self.assertEqual(ctx.exception.code, "COUNTERPARTY_MISMATCH")
        with self.assertRaises(DomainError) as ctx:
            self.svc.carrier_deliver("S1", "D1", direction="RETURN")
        self.assertEqual(ctx.exception.code, "DIRECTION_MISMATCH")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.carrier_deliver("S1", "D1", counterparty=YI)
        self.assertIn("D1", self.svc.open_assignment)

    def test_decision_cannot_be_changed(self):
        self.ship(("D1", "D2"))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.receiver_decide("S1", "D1", "REJECT")
        self.assertEqual(ctx.exception.code, "RECEIVER_ALREADY_DECIDED")
        self.svc.receiver_decide("S1", "D2", "REJECT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.receiver_decide("S1", "D2", "ACCEPT")
        self.assertEqual(ctx.exception.code, "RECEIVER_ALREADY_DECIDED")

    def test_shipment_completes_only_after_all_labels(self):
        self.ship()
        for lid in ("D1", "D2"):
            self.svc.carrier_deliver("S1", lid)
            self.svc.receiver_decide("S1", lid, "ACCEPT")
        out = self.svc.get_shipment("S1")
        self.assertEqual(out["status"], "COMPLETE")
        self.assertEqual(out["accepted_count"], 2)
        self.assertEqual(out["awaiting"], [])

    def test_records_are_idempotent_and_conflicts_rejected(self):
        self.ship(("D1",))
        self.svc.carrier_deliver("S1", "D1", record_id="R-1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT", record_id="R-2")
        n = len(self.events())
        self.svc.carrier_deliver("S1", "D1", record_id="R-1")  # 重送
        self.svc.receiver_decide("S1", "D1", "ACCEPT", record_id="R-2")
        self.assertEqual(len(self.events()), n)
        # 同编号但内容不同（另一块签）不能复用
        self.ship(("D2",), shipment_id="S2")
        with self.assertRaises(DomainError) as ctx:
            self.svc.receiver_decide("S2", "D2", "REJECT", record_id="R-2")
        self.assertEqual(ctx.exception.code, "RECORD_ID_CONFLICT")
        self.assertEqual(self.case("S2", "D2")["awaiting"],
                         ["CARRIER_DELIVERY", "RECEIVER_DECISION"])

    def test_permit_follows_label_during_delivery(self):
        pid = self.svc.issue_permit("D1", permit_id="MT-1")
        self.assertEqual(pid["current_store_id"], JIA)
        self.ship(("D1", "D2"))
        # 在途时许可仍随物理签扣减发货店可用（本就不计可用）
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.svc.carrier_deliver("S1", "D1")
        cur = self.svc.get_current("D1", store_id=YI)
        self.assertEqual(cur["maintenance"]["permit_id"], "MT-1")
        self.assertEqual(self.svc.get_store_availability(YI)["available_count"],
                         self.svc.get_store_availability(YI)["on_shelf_count"] - 1)

    def test_late_confirmation_from_old_store_still_accepted(self):
        self.svc.create_price_change(
            "jia-PC-1", JIA, "D1", 1000,
            change_ltime={"counter": 2, "node": "store:jia"})
        self.ship(("D1", "D2"))
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        conf = self.svc.confirm_write(
            "W-JIA-1", "TERM-JIA-1", JIA, "D1", 1000,
            {"counter": 3, "node": "term:jia"}, change_id="jia-PC-1")
        self.assertEqual(conf["status"], "ACCEPTED")  # 迟到补票仍按原规则
        hist = self.svc.get_history("D1", store_id=JIA)
        self.assertEqual(hist["intervals"][0]["price_cents"], 1000)
        # 新店当前价为空白，只有它自己确认后才产生
        self.assertIsNone(self.svc.get_current("D1", store_id=YI)["confirmed"])


class TestReturn(Base):
    def _reject(self, lid="D2", shipment_id="S1"):
        self.svc.receiver_decide(shipment_id, lid, "REJECT")

    def test_rejected_needs_both_return_confirmations(self):
        self.ship()
        self._reject()
        c = self.case("S1", "D2")
        self.assertEqual(c["status"], "RETURN_PENDING")
        self.assertEqual(c["return_to"], "SENDER")
        self.assertEqual(sorted(c["awaiting"]), ["CARRIER_RETURN", "SENDER_RETURN"])
        self.assertEqual(self.svc.get_shipment("S1")["status"], "RETURNING")
        # 承运人一方确认：还不挂牌
        self.svc.carrier_deliver("S1", "D2")
        self.assertEqual(self.case("S1", "D2")["status"], "RETURN_PENDING")
        self.assertNotIn("D2", self.svc.open_assignment)
        # 发货店确认后才在发货店重新挂牌
        self.svc.confirm_return("S1", "D2", "SENDER")
        c = self.case("S1", "D2")
        self.assertEqual(c["status"], "RETURNED")
        self.assertEqual(self.svc.open_assignment["D2"],
                         "asg-ret-RET-S1-D2-D2")
        self.assertEqual(self.svc.assignments[
            "asg-ret-RET-S1-D2-D2"]["store_id"], JIA)

    def test_sender_confirmation_first_then_carrier(self):
        self.ship(("D1",))
        self._reject("D1")
        self.svc.confirm_return("S1", "D1", "SENDER")
        self.assertNotIn("D1", self.svc.open_assignment)
        self.assertEqual(self.case("S1", "D1")["awaiting"], ["CARRIER_RETURN"])
        self.svc.carrier_deliver("S1", "D1")
        self.assertIn("D1", self.svc.open_assignment)

    def test_receiver_accept_cannot_be_rejected_and_shipment_not_complete_early(self):
        self.ship(("D1", "D2",))
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self._reject("D2")
        out = self.svc.get_shipment("S1")
        self.assertEqual(out["status"], "RETURNING")
        self.assertEqual(out["accepted_count"], 1)
        self.assertEqual(out["returning_count"], 1)
        # 拒收的签不能重新挂到收货店
        self.svc.carrier_deliver("S1", "D2")
        self.svc.confirm_return("S1", "D2", "SENDER")
        self.assertEqual(self.svc.assignments["asg-ret-RET-S1-D2-D2"]["store_id"], JIA)
        self.assertEqual(out["label_count"], 2)

    def test_return_needs_correct_party(self):
        self.ship(("D1",))
        self._reject("D1")
        with self.assertRaises(DomainError) as ctx:
            self.svc.confirm_return("S1", "D1", "WAREHOUSE")
        self.assertEqual(ctx.exception.code, "BAD_PARTY")


class TestDecommissionRedirect(Base):
    def test_receiver_frozen_unsettled_labels_return(self):
        self.ship(("D1", "D2"))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.svc.carrier_deliver("S1", "D1")
        self.assertIn("D1", self.svc.open_assignment)
        # D2 尚未交割给乙店 -> 清退后改向退回
        self.svc.decommission_store(YI)
        d2 = self.case("S1", "D2")
        self.assertEqual(d2["status"], "RETURN_PENDING")
        self.assertEqual(d2["return_to"], "SENDER")
        self.assertEqual(d2["return_store_id"], JIA)
        self.assertEqual(sorted(d2["awaiting"]), ["CARRIER_RETURN", "SENDER_RETURN"])
        # 已交割到乙店的 D1 按原清退规则释放，可被其他门店挂牌
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.assign_label("D1", BING, assignment_id="asg-bing-D1")
        # 原接收方乙店的记录不能用于新交接
        self.assertIsNone(d2["receiver"])

    def test_sender_frozen_returns_go_to_warehouse(self):
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "REJECT")
        self.assertEqual(self.case("S1", "D1")["return_store_id"], JIA)
        self.svc.decommission_store(JIA)
        c = self.case("S1", "D1")
        self.assertEqual(c["return_to"], "WAREHOUSE")
        wh = self.svc.get_warehouse()["warehouse_store_id"]
        self.assertEqual(c["return_store_id"], wh)
        self.assertEqual(sorted(c["awaiting"]), ["CARRIER_RETURN", "WAREHOUSE_RETURN"])
        # 承运人 + 仓库双方确认后才在仓库重新挂牌
        self.svc.carrier_deliver("S1", "D1")
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.confirm_return("S1", "D1", "WAREHOUSE")
        c = self.case("S1", "D1")
        self.assertEqual(c["status"], "RETURNED")
        self.assertEqual(self.svc.assignments[c["assignment_id"]]["store_id"], wh)

    def test_sender_frozen_after_carrier_confirmed_requires_both_again(self):
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "REJECT")
        self.svc.carrier_deliver("S1", "D1")          # 承运人已交给发货店
        self.svc.decommission_store(JIA)               # 发货店冻结，改交仓库
        c = self.case("S1", "D1")
        self.assertEqual(c["return_to"], "WAREHOUSE")
        self.assertIsNone(c["return_carrier"])         # 承运人须重新确认
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.carrier_deliver("S1", "D1")
        self.assertNotIn("D1", self.svc.open_assignment)
        self.svc.confirm_return("S1", "D1", "WAREHOUSE")
        c = self.case("S1", "D1")
        self.assertEqual(c["status"], "RETURNED")
        self.assertEqual(self.svc.assignments[c["assignment_id"]]["store_id"],
                         c["return_store_id"])

    def test_sender_frozen_before_return_uses_warehouse(self):
        self.ship(("D1", "D2"))
        self.svc.decommission_store(JIA)
        # 仍在途的签不受发货店冻结影响，收货店照收
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertIn("D1", self.svc.open_assignment)
        self.assertEqual(self.svc.assignments[
            self.svc.open_assignment["D1"]]["store_id"], YI)
        # 拒收则改交总部仓库
        self.svc.receiver_decide("S1", "D2", "REJECT")
        c = self.case("S1", "D2")
        self.assertEqual(c["return_to"], "WAREHOUSE")
        self.svc.carrier_deliver("S1", "D2")
        self.svc.confirm_return("S1", "D2", "WAREHOUSE")
        self.assertEqual(self.svc.assignments[
            self.case("S1", "D2")["assignment_id"]]["store_id"],
            c["return_store_id"])

    def test_cleared_store_records_removed_other_shipments_survive(self):
        # 另一家店（丙店）的已完成交割及尚在途签继续有效
        self.svc.register_label("D9")
        self.svc.assign_label("D9", BING, assignment_id="asg-bing-D9")
        self.svc.register_shipment("S9", BING, JIA, ["D9"])
        self.svc.carrier_deliver("S9", "D9")
        # 乙店为收货店的运单（部分交割）
        self.ship(("D1", "D2"))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.svc.carrier_deliver("S1", "D1")  # D1 已实际交割到乙店
        self.svc.decommission_store(YI)
        # 乙店作为接收方的记录被清除；未交割的签改向退回发货店后继续跟踪，
        # 运单不再包含已交割到乙店并随清退释放的 D1。
        out = self.svc.get_shipment("S1")
        labels = {c["label_id"]: c for c in out["labels"]}
        self.assertEqual(labels["D2"]["status"], "RETURN_PENDING")
        self.assertEqual(labels["D2"]["return_store_id"], JIA)
        # D1 已交割给乙店并按清退规则释放：其交接资料随乙店清除，不再跟随运单
        self.assertNotIn("D1", labels)
        self.assertNotIn("D1", self.svc.open_assignment)
        # 丙店 -> 甲店的运单仍有效
        out = self.svc.get_shipment("S9")
        self.assertEqual(out["labels"][0]["status"], "IN_TRANSIT")
        self.svc.receiver_decide("S9", "D9", "ACCEPT")
        self.assertIn("D9", self.svc.open_assignment)

    def test_cleared_shipment_id_not_reusable(self):
        self.ship(("D1",), shipment_id="S1", to_store=YI)
        self.svc.decommission_store(YI)
        self.svc.register_label("D8")
        self.svc.assign_label("D8", JIA, assignment_id="asg-jia-D8")
        # 已清退门店的运单号仍被占用（不能拿旧运单完成后来的一次交割）
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_shipment("S1", JIA, BING, ["D8"])
        self.assertIn(ctx.exception.code,
                      ("SHIPMENT_ID_RETIRED", "SHIPMENT_ID_CONFLICT"))

    def test_warehouse_can_be_registered_explicitly(self):
        out = self.svc.register_warehouse("WH-1", "中心仓")
        self.assertEqual(out["warehouse_store_id"], "WH-1")
        self.assertTrue(out["registered"])
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "REJECT")
        self.svc.decommission_store(JIA)
        c = self.case("S1", "D1")
        self.assertEqual(c["return_store_id"], "WH-1")


class TestRestartAndReplay(Base):
    def test_restart_mid_partial_delivery(self):
        self.ship(("D1", "D2"))
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D2", "REJECT")
        self.restart()
        out = self.svc.get_shipment("S1")
        self.assertEqual(out["labels"][0]["status"], "IN_TRANSIT")
        self.assertEqual(out["labels"][0]["awaiting"], ["RECEIVER_DECISION"])
        self.assertEqual(out["labels"][1]["status"], "RETURN_PENDING")
        self.assertEqual(out["status"], "RETURNING")
        # 续办：D1 收货 -> 挂牌；D2 双方退回确认 -> 回发货店挂牌
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertIn("D1", self.svc.open_assignment)
        self.svc.carrier_deliver("S1", "D2")
        self.svc.confirm_return("S1", "D2", "SENDER")
        self.assertIn("D2", self.svc.open_assignment)
        self.assertEqual(self.svc.get_shipment("S1")["status"], "COMPLETE")

    def test_restart_does_not_duplicate_assignments(self):
        self.ship(("D1",))
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        n_assign = len(self.events("LabelAssigned"))
        self.restart()
        self.assertEqual(len(self.events("LabelAssigned")), n_assign)
        self.assertEqual(self.svc.open_assignment["D1"], "asg-ship-S1-D1")
        self.assertEqual(len([a for a in self.svc.assignments.values()
                              if a["label_id"] == "D1"]), 2)

    def test_restart_after_decommission_redirect(self):
        self.ship(("D1", "D2"))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.svc.carrier_deliver("S1", "D1")  # D1 已实际交割到乙店
        self.svc.decommission_store(YI)
        self.restart()
        d2 = self.case("S1", "D2")
        self.assertEqual(d2["status"], "RETURN_PENDING")
        self.assertEqual(d2["return_store_id"], JIA)
        self.assertNotIn("D1", self.svc.open_assignment)
        # 续办退回
        self.svc.carrier_deliver("S1", "D2")
        self.svc.confirm_return("S1", "D2", "SENDER")
        self.assertIn("D2", self.svc.open_assignment)

    def test_restart_after_partial_return(self):
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "REJECT")
        self.svc.carrier_deliver("S1", "D1")
        self.restart()
        self.assertEqual(self.case("S1", "D1")["awaiting"], ["SENDER_RETURN"])
        self.svc.confirm_return("S1", "D1", "SENDER")
        self.assertIn("D1", self.svc.open_assignment)

    def test_restart_keeps_warehouse_target(self):
        self.ship(("D1",))
        self.svc.receiver_decide("S1", "D1", "REJECT")
        self.svc.decommission_store(JIA)
        wh = self.case("S1", "D1")["return_store_id"]
        self.restart()
        c = self.case("S1", "D1")
        self.assertEqual(c["return_store_id"], wh)
        self.assertEqual(c["awaiting"],
                         ["CARRIER_RETURN", "WAREHOUSE_RETURN"])


class TestQueries(Base):
    def test_list_and_state(self):
        self.ship(("D1", "D2"))
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertEqual(len(self.svc.list_shipments(store_id=YI)), 1)
        self.assertEqual(len(self.svc.list_shipments(store_id=BING)), 0)
        self.assertEqual(len(self.svc.list_shipments(status="IN_TRANSIT")), 1)
        snap = self.svc.snapshot()
        self.assertEqual(snap["shipments"][0]["shipment_id"], "S1")
        self.assertIn("warehouse", snap)

    def test_label_shipment_status(self):
        self.assertTrue(self.svc.get_label_shipment_status("D1")["in_transport"] is False)
        self.ship(("D1",))
        st = self.svc.get_label_shipment_status("D1")
        self.assertTrue(st["in_transport"])
        self.assertEqual(st["case"]["status"], "IN_TRANSIT")

    def test_unknown_shipment(self):
        with self.assertRaises(DomainError) as ctx:
            self.svc.get_shipment("nope")
        self.assertEqual(ctx.exception.code, "UNKNOWN_SHIPMENT")
        with self.assertRaises(DomainError) as ctx:
            self.svc.receiver_decide("S1", "D1", "ACCEPT")
        self.assertEqual(ctx.exception.code, "UNKNOWN_SHIPMENT_LABEL")


if __name__ == "__main__":
    unittest.main()


class TestLateAndRedeemEdges(Base):
    def test_late_receiver_record_cannot_refill_cleared_store(self):
        self.ship(("D1",))
        self.svc.decommission_store(YI)
        # 接收方已清退：迟到的收货记录不能把资料写回，也不能完成新交接
        with self.assertRaises(DomainError):
            self.svc.receiver_decide("S1", "D1", "ACCEPT")
        c = self.case("S1", "D1")
        self.assertEqual(c["status"], "RETURN_PENDING")
        self.assertEqual(c["return_to"], "SENDER")
        self.assertNotIn("D1", self.svc.open_assignment)
        # 承运人只能按新方向（退回发货店）登记
        with self.assertRaises(DomainError) as ctx:
            self.svc.carrier_deliver("S1", "D1", direction="FORWARD")
        self.assertEqual(ctx.exception.code, "DIRECTION_MISMATCH")

    def test_cleared_shipment_cannot_settle_a_later_delivery(self):
        self.ship(("D1",), shipment_id="OLD", to_store=YI)
        self.svc.decommission_store(YI)
        self.svc.register_label("D7")
        self.svc.assign_label("D7", JIA, assignment_id="asg-jia-D7")
        with self.assertRaises(DomainError) as ctx:
            self.svc.carrier_deliver("OLD", "D7")
        self.assertEqual(ctx.exception.code, "UNKNOWN_SHIPMENT_LABEL")
        new = self.svc.register_shipment("NEW", JIA, BING, ["D7"])
        self.assertEqual(new["in_transit_count"], 1)
        self.assertEqual(self.svc.list_shipments(store_id=YI), [])

    def test_registration_is_atomic_on_any_bad_label(self):
        self.svc.register_label("Y1")
        self.svc.assign_label("Y1", YI, assignment_id="asg-yi-Y1")
        before = len(self.events())
        with self.assertRaises(DomainError):
            self.ship(("D1", "D2", "Y1"))
        self.assertEqual(len(self.events()), before)
        self.assertEqual(self.svc.open_assignment["D1"], "asg-jia-D1")
        self.assertNotIn("S1", self.svc.shipments)

    def test_one_open_assignment_per_label_through_delivery(self):
        self.ship(("D1",))
        self.svc.carrier_deliver("S1", "D1")
        self.svc.receiver_decide("S1", "D1", "ACCEPT")
        open_for_d1 = [a for a in self.svc.assignments.values()
                       if a["label_id"] == "D1" and a["end"] is None]
        self.assertEqual(len(open_for_d1), 1)
        self.assertEqual(open_for_d1[0]["assignment_id"], "asg-ship-S1-D1")
        self.restart()
        open_for_d1 = [a for a in self.svc.assignments.values()
                       if a["label_id"] == "D1" and a["end"] is None]
        self.assertEqual(len(open_for_d1), 1)

    def test_receiver_decommission_purges_handoff_bytes(self):
        self.svc.register_shipment("S1", JIA, YI, ["D1", "D2"],
                                   carrier_id="CARRIER-SECRET")
        self.svc.carrier_deliver("S1", "D1", record_id="CAR-REC-SECRET")
        self.svc.receiver_decide("S1", "D1", "ACCEPT",
                                 record_id="YI-REC-SECRET")
        self.svc.carrier_deliver("S1", "D2")
        self.svc.decommission_store(YI)
        with open(self.db, "rb") as f:
            raw = f.read()
        for needle in ("CARRIER-SECRET", "CAR-REC-SECRET",
                       "YI-REC-SECRET", "乙店"):
            self.assertNotIn(needle.encode(), raw, needle)
        # 重启后改向后的交接仍可续办
        self.restart()
        d2 = self.case("S1", "D2")
        self.assertEqual(d2["status"], "RETURN_PENDING")
        self.svc.carrier_deliver("S1", "D2")
        self.svc.confirm_return("S1", "D2", "SENDER")
        self.assertIn("D2", self.svc.open_assignment)


class TestRetiredIdsAcrossRestart(Base):
    def test_retired_shipment_id_blocked_after_restart(self):
        self.ship(("D1",), shipment_id="OLD", to_store=YI)
        self.svc.carrier_deliver("OLD", "D1")
        self.svc.receiver_decide("OLD", "D1", "ACCEPT")  # 已交割到乙店
        self.assertEqual(self.svc.get_shipment("OLD")["status"], "COMPLETE")
        self.svc.decommission_store(YI)
        self.restart()
        self.svc.register_label("D8")
        self.svc.assign_label("D8", JIA, assignment_id="asg-jia-D8")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_shipment("OLD", JIA, BING, ["D8"])
        self.assertEqual(ctx.exception.code, "SHIPMENT_ID_RETIRED")

    def test_record_ids_and_pending_states_survive_restart(self):
        self.ship(("D1", "D2"))
        self.svc.carrier_deliver("S1", "D1", record_id="R-CAR")
        self.restart()
        # 承运人编号仍占用：同一编号用于收货方会被拒绝
        with self.assertRaises(DomainError) as ctx:
            self.svc.receiver_decide("S1", "D1", "ACCEPT", record_id="R-CAR")
        self.assertEqual(ctx.exception.code, "RECORD_ID_CONFLICT")
        self.svc.receiver_decide("S1", "D1", "ACCEPT", record_id="R-REC")
        self.restart()
        self.svc.receiver_decide("S1", "D1", "ACCEPT", record_id="R-REC")
        self.assertEqual(len([e for e in self.events("ShipmentReceived")
                              if e["payload"]["label_id"] == "D1"]), 1)
