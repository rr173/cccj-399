"""门店清退测试：冻结、付款保留、不可恢复清理、其余门店照常。"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.domain import DomainError, ESLService      # noqa: E402
from esl_service.store import EventStore                     # noqa: E402

JIA, YI, LABEL, LABEL2 = "jia", "yi", "ESL-1", "ESL-2"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "esl.db")
        self.store = EventStore(self.db)
        self.svc = self._open()
        self.svc.register_store(JIA, "甲店")
        self.svc.register_store(YI, "乙店")
        self.svc.register_label(LABEL, "可跨店转借")
        self.svc.register_label(LABEL2, "第二块签")

    def restart(self):
        self.store.close()
        self.store = EventStore(self.db)
        self.svc = self._open()

    def _open(self):
        return ESLService(self.store, node_id="hq")

    def tearDown(self):
        try:
            self.store.close()
        finally:
            for f in os.listdir(self.tmp):
                os.remove(os.path.join(self.tmp, f))
            os.rmdir(self.tmp)

    # ---- 常用流程 ----
    def jia_flow(self, ticket="T-1"):
        """甲店挂牌、10 元确认、有效理赔，返回 ticket。"""
        self.svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
        self.svc.create_price_change(
            "jia-PC-1", JIA, LABEL, 1000,
            change_ltime={"counter": 2, "node": "store:jia"})
        self.svc.confirm_write(
            "W-JIA-1", "TERM-JIA-1", JIA, LABEL, 1000,
            {"counter": 3, "node": "term:jia"}, change_id="jia-PC-1")
        claim = self.svc.file_claim(ticket, JIA, LABEL, 1000)
        self.assertEqual(claim["status"], "VALID")
        return ticket

    def yi_flow(self):
        """乙店另一块签正常工作，用于清退后对照。"""
        self.svc.assign_label(LABEL2, YI, assignment_id="asg-yi-1")
        self.svc.create_price_change(
            "yi-PC-1", YI, LABEL2, 800,
            change_ltime={"counter": 12, "node": "store:yi"})
        self.svc.confirm_write(
            "W-YI-1", "TERM-YI-1", YI, LABEL2, 800,
            {"counter": 13, "node": "term:yi"}, change_id="yi-PC-1")
        self.svc.file_claim("T-YI", YI, LABEL2, 800)

    def file_db_bytes(self):
        with open(self.db, "rb") as f:
            return f.read()


class TestPaymentBeforeDecommission(Base):
    def test_valid_claim_registers_payment(self):
        self.jia_flow()
        pay = self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.assertEqual(pay["status"], "PENDING")
        self.assertEqual(pay["payment_id"], "P-1")
        self.assertEqual(pay["amount_cents"], 1000)
        # 一个有效理赔只对应一笔付款
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_payment("P-2", JIA, "T-1", 1000)
        self.assertEqual(ctx.exception.code, "CLAIM_ALREADY_PAID")
        # 重复登记同一付款编号是幂等重放
        again = self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.assertEqual(again["payment_id"], "P-1")
        self.assertEqual(len(self.svc.payments), 1)

    def test_invalid_claim_cannot_register(self):
        self.svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
        self.svc.file_claim("T-BAD", JIA, LABEL, 1000)  # 从未确认展示
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_payment("P-1", JIA, "T-BAD", 1000)
        self.assertEqual(ctx.exception.code, "CLAIM_NOT_VALID")

    def test_settle_is_idempotent(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.assertEqual(self.svc.settle_payment("P-1")["status"], "SETTLED")
        self.assertEqual(self.svc.settle_payment("P-1")["status"], "SETTLED")
        self.assertEqual(len(self.svc.payments), 1)


class TestDecommissionRetainsPendingOnly(Base):
    def test_only_pending_payments_survive(self):
        self.svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
        self.svc.create_price_change(
            "jia-PC-1", JIA, LABEL, 1000,
            change_ltime={"counter": 2, "node": "store:jia"})
        self.svc.confirm_write(
            "W-JIA-1", "TERM-JIA-1", JIA, LABEL, 1000,
            {"counter": 3, "node": "term:jia"}, change_id="jia-PC-1")
        self.svc.file_claim("T-1", JIA, LABEL, 1000)
        self.svc.file_claim("T-2", JIA, LABEL, 1000)
        self.svc.register_payment("P-SETTLED", JIA, "T-1", 1000)
        self.svc.register_payment("P-PENDING", JIA, "T-2", 500)
        self.svc.settle_payment("P-SETTLED")

        result = self.svc.decommission_store(JIA)
        self.assertEqual(result["state"], "COMPLETED")
        kept = result["payments"]
        self.assertEqual([p["payment_id"] for p in kept], ["P-PENDING"])
        self.assertEqual(kept[0]["status"], "PENDING")
        # 只保留付款编号、门店编号、金额、付款状态
        self.assertEqual(set(kept[0]), {"payment_id", "store_id", "amount_cents",
                                        "status"})
        with self.assertRaises(DomainError) as ctx:
            self.svc.get_payment("P-SETTLED")
        self.assertEqual(ctx.exception.code, "UNKNOWN_PAYMENT")
        # 清退后凭付款编号仍可查询与结清
        self.assertEqual(self.svc.get_payment("P-PENDING")["status"], "PENDING")
        self.assertEqual(self.svc.settle_payment("P-PENDING")["status"], "SETTLED")

    def test_settle_after_decommission_allowed(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.decommission_store(JIA)
        # 冻结时尚待付，清退完成后凭付款编号仍可结清
        self.assertEqual(self.svc.get_payment("P-1")["status"], "PENDING")
        self.assertEqual(self.svc.settle_payment("P-1")["status"], "SETTLED")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_payment("P-2", JIA, "T-1", 1000)
        self.assertEqual(ctx.exception.code, "STORE_FROZEN")

    def test_snapshot_fixed_at_freeze(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc._test_fail_at = "before_complete"
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)   # 冻结后中断
        self.svc._test_fail_at = None
        # 中断期间再登记/结清都不影响冻结快照
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_payment("P-2", JIA, "T-1", 1000)
        self.assertEqual(ctx.exception.code, "STORE_FROZEN")
        self.restart()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual([p["payment_id"] for p in
                         self.svc.get_decommission(JIA)["payments"]], ["P-1"])


class TestFreezeBlocksOldStore(Base):
    def test_old_terminal_cannot_write_after_freeze(self):
        self.jia_flow()
        self.svc._test_fail_at = "after_vacuum"
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)   # 已冻结、清理未完成
        self.svc._test_fail_at = None
        with self.assertRaises(DomainError) as ctx:
            self.svc.confirm_write(
                "W-LATE", "TERM-JIA-1", JIA, LABEL, 1000,
                {"counter": 30, "node": "term:jia"}, change_id="jia-PC-1")
        self.assertEqual(ctx.exception.code, "STORE_FROZEN")
        with self.assertRaises(DomainError) as ctx:
            self.svc.create_price_change("jia-PC-2", JIA, LABEL, 900)
        self.assertEqual(ctx.exception.code, "STORE_DECOMMISSIONED")
        with self.assertRaises(DomainError):
            self.svc.correct_interval("CORR-LATE", "iv-W-JIA-1")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_store(JIA, "甲店复业")
        self.assertEqual(ctx.exception.code, "STORE_DECOMMISSIONED")

    def test_old_confirmations_not_persisted_after_complete(self):
        self.jia_flow()
        self.svc.decommission_store(JIA)
        before = self.file_db_bytes()
        with self.assertRaises(DomainError):
            self.svc.confirm_write(
                "W-OLD-2", "TERM-JIA-1", JIA, LABEL, 1000,
                {"counter": 40, "node": "term:jia"}, change_id="jia-PC-1")
        self.assertEqual(self.file_db_bytes(), before)  # 没有写回任何事件


class TestLabelsAndOtherStores(Base):
    def test_labels_held_by_store_are_released(self):
        self.svc.assign_label(LABEL, JIA, assignment_id="asg-jia-1")
        self.svc.assign_label(LABEL2, JIA, assignment_id="asg-jia-2")
        self.svc.decommission_store(JIA)
        self.assertIsNone(self.svc.open_assignment.get(LABEL))
        # 后续正常挂牌操作可以继续使用这些签
        self.assertEqual(
            self.svc.assign_label(LABEL, YI, assignment_id="asg-yi-1")["store_id"], YI)
        self.assertEqual(
            self.svc.assign_label(LABEL2, YI, assignment_id="asg-yi-2")["store_id"], YI)

    def test_label_transferred_earlier_keeps_working(self):
        self.jia_flow()
        self.svc.transfer_label(LABEL, YI, assignment_id="asg-yi-1",
                                reported_ltime={"counter": 4, "node": "store:jia"})
        self.svc.create_price_change(
            "yi-PC-1", YI, LABEL, 800,
            change_ltime={"counter": 6, "node": "store:yi"})
        self.svc.confirm_write(
            "W-YI-1", "TERM-YI-1", YI, LABEL, 800,
            {"counter": 7, "node": "term:yi"}, change_id="yi-PC-1")
        self.svc.decommission_store(JIA)
        cur = self.svc.get_current(LABEL, store_id=YI)
        self.assertEqual(cur["confirmed"]["price_cents"], 800)
        self.assertEqual(cur["assignment_id"], "asg-yi-1")

    def test_other_store_history_claim_and_new_writes_work(self):
        self.yi_flow()
        self.jia_flow()
        self.svc.decommission_store(JIA)
        cur = self.svc.get_current(LABEL2, store_id=YI)
        self.assertEqual(cur["confirmed"]["price_cents"], 800)
        hist = self.svc.get_history(LABEL2)
        self.assertEqual(len(hist["intervals"]), 1)
        self.assertEqual(hist["intervals"][0]["store_id"], YI)
        self.assertEqual(self.svc.get_claim("T-YI")["status"], "VALID")
        # 清退后乙店照常开价、确认、理赔
        self.svc.create_price_change(
            "yi-PC-2", YI, LABEL2, 900,
            change_ltime={"counter": 20, "node": "store:yi"})
        self.svc.confirm_write(
            "W-YI-2", "TERM-YI-1", YI, LABEL2, 900,
            {"counter": 21, "node": "term:yi"}, change_id="yi-PC-2")
        self.assertEqual(self.svc.get_current(LABEL2, store_id=YI)
                         ["confirmed"]["price_cents"], 900)
        # 甲店标签在乙店的历史不包含甲店资料
        self.assertEqual(self.svc.get_history(LABEL)["intervals"], [])


class TestIrreversiblePurge(Base):
    def test_queries_and_snapshot_no_longer_expose_store(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.decommission_store(JIA)
        snap = self.svc.snapshot()
        self.assertNotIn(JIA, [s["store_id"] for s in snap["stores"]])
        for key in ("changes", "confirmations", "rejected_confirmations",
                    "intervals", "corrections", "claims", "assignments"):
            self.assertFalse([r for r in snap[key] if r.get("store_id") == JIA], key)
        with self.assertRaises(DomainError) as ctx:
            self.svc.get_claim("T-1")
        self.assertEqual(ctx.exception.code, "UNKNOWN_TICKET")
        events = self.store.load_all()
        self.assertFalse([e for e in events
                          if e["payload"].get("store_id") == JIA])

    def test_db_file_and_journals_cannot_recover(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.decommission_store(JIA)
        data = self.file_db_bytes()
        for marker in ("甲店", "TERM-JIA-1", "jia-PC-1", "W-JIA-1",
                       "iv-W-JIA-1", "asg-jia-1", "T-1"):
            self.assertNotIn(marker.encode(), data, marker)
        for suffix in ("-journal", "-wal", "-shm"):
            self.assertFalse(os.path.exists(self.db + suffix), suffix)
        # 保留字段仍在（可按门店编号查到清退结果与付款）
        result = self.svc.get_decommission(JIA)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual(result["payments"][0]["payment_id"], "P-1")

    def test_restart_keeps_purge_and_retained_payments(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.decommission_store(JIA)
        self.restart()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual(self.svc.get_payment("P-1")["store_id"], JIA)
        self.assertEqual(self.svc.get_history(LABEL)["intervals"], [])
        with self.assertRaises(DomainError):
            self.svc.register_store(JIA)
        # 清退后结清仍可受理
        self.assertEqual(self.svc.settle_payment("P-1")["status"], "SETTLED")


class TestInterruptedDecommission(Base):
    def test_crash_after_freeze_recovers_on_restart(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc._test_fail_at = "after_vacuum"
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)
        self.svc._test_fail_at = None
        # 中断时不得报告完成
        self.assertEqual(self.store.decommission_records()[JIA]["state"], "FROZEN")
        self.store.crash_for_test()
        self.store = EventStore(self.db)
        self.svc = self._open()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual(self.svc.get_payment("P-1")["status"], "PENDING")
        self.assertEqual(self.svc.get_history(LABEL)["intervals"], [])

    def test_crash_right_after_freeze(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.store.freeze_store(
            JIA, "started", [{"payment_id": "P-1", "amount_cents": 1000}], 100)
        self.store.crash_for_test()
        self.store = EventStore(self.db)
        self.svc = self._open()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual(self.svc.get_payment("P-1")["amount_cents"], 1000)

    def test_not_complete_if_store_data_still_recoverable(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        original = self.svc.event_store.purge_store

        def broken_purge(*a, **kw):
            # 模拟清理失败：删除被绕过
            raise RuntimeError("清理失败")

        self.svc.event_store.purge_store = broken_purge
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)
        self.svc.event_store.purge_store = original
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "FROZEN")
        # 数据仍在 -> 不允许报告完成
        self.assertEqual(self.svc.get_claim("T-1")["status"], "VALID")

    def test_legacy_sqlite_continues(self):
        self.jia_flow()
        self.restart()
        self.assertEqual(self.svc.get_claim("T-1")["status"], "VALID")
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.decommission_store(JIA)
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")


class TestExactReceiptOrder(Base):
    """冻结前后的实际受理顺序必须一致。"""

    def test_freeze_then_settle_keeps_pending_status(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc._test_fail_at = "after_vacuum"   # 冻结后停在清理中途
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)
        self.svc._test_fail_at = None
        # 冻结快照里是 PENDING，因此清退完成后仍保留并可结清
        self.store.crash_for_test()
        self.store = EventStore(self.db)
        self.svc = self._open()
        self.assertEqual(self.svc.get_decommission(JIA)["state"], "COMPLETED")
        self.assertEqual([p["payment_id"] for p in
                         self.svc.get_decommission(JIA)["payments"]], ["P-1"])
        self.assertEqual(self.svc.get_payment("P-1")["status"], "PENDING")

    def test_settle_then_freeze_drops_payment(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc.settle_payment("P-1")
        self.svc._test_fail_at = "after_vacuum"
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)
        self.svc._test_fail_at = None
        self.store.crash_for_test()
        self.store = EventStore(self.db)
        self.svc = self._open()
        self.assertEqual(self.svc.get_decommission(JIA)["payments"], [])
        with self.assertRaises(DomainError):
            self.svc.get_payment("P-1")


class TestHTTPDecommission(Base):
    def test_http_flow(self):
        import json
        import threading
        import urllib.error
        import urllib.request
        from esl_service.api import make_server

        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        server = make_server(self.svc, host="127.0.0.1", port=0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def http(method, path, body=None):
                data = (json.dumps(body).encode() if body is not None else None)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}", data=data, method=method,
                    headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            code, body = http("POST", "/api/decommissions", {"store_id": JIA})
            self.assertEqual(code, 200)
            self.assertEqual(body["state"], "COMPLETED")
            code, body = http("GET", "/api/decommissions/jia")
            self.assertEqual(body["payments"][0]["payment_id"], "P-1")
            code, body = http("POST", "/api/payments/P-1/settle")
            self.assertEqual(body["status"], "SETTLED")
            code, body = http("GET", "/api/stores/jia")
            self.assertEqual(body["state"], "COMPLETED")
            code, body = http("GET", "/api/claims/payment?claim_id=T-1")
            self.assertEqual(code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_accepts_amount_in_cents(self):
        import json
        import threading
        import urllib.request
        from esl_service.api import make_server

        self.jia_flow()
        server = make_server(self.svc, host="127.0.0.1", port=0)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/payments",
                data=json.dumps({"payment_id": "P-2", "store_id": JIA,
                                 "claim_id": "T-1", "amount_cents": 1000}).encode(),
                method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as r:
                body = json.loads(r.read())
            self.assertEqual(body["amount_cents"], 1000)
        finally:
            server.shutdown()
            server.server_close()


class TestFreezeBeforeCleanup(Base):
    """冻结一经受理即生效，不等清理完成。"""

    def test_old_store_blocked_while_frozen(self):
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        self.svc._test_fail_at = "after_vacuum"
        with self.assertRaises(RuntimeError):
            self.svc.decommission_store(JIA)
        self.svc._test_fail_at = None
        # 中断后仍在 FROZEN：旧门店的改价、登记、凭据都已被冻结
        with self.assertRaises(DomainError) as ctx:
            self.svc.file_claim("T-LATE", JIA, LABEL, 1000)
        self.assertEqual(ctx.exception.code, "STORE_DECOMMISSIONED")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_store(JIA)
        self.assertEqual(ctx.exception.code, "STORE_DECOMMISSIONED")
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_payment("P-NEW", JIA, "T-1", 1000)
        self.assertEqual(ctx.exception.code, "STORE_FROZEN")


class TestConcurrentOrdering(Base):
    """清退与付款登记/结清并发：结果须与冻结前后的实际受理顺序一致。"""

    def test_store_registration_after_decom_fails(self):
        self.svc.decommission_store(JIA)
        with self.assertRaises(DomainError) as ctx:
            self.svc.register_store(JIA, "甲店复业")
        self.assertEqual(ctx.exception.code, "STORE_DECOMMISSIONED")

    def test_concurrent_register_and_decommission(self):
        import threading
        self.jia_flow()
        self.svc.register_payment("P-BASE", JIA, "T-1", 1000)
        self.svc.settle_payment("P-BASE")
        # 另一张有效凭据，准备与清退并发登记
        self.svc.file_claim("T-2", JIA, LABEL, 1000)
        results = {}

        def do_pay():
            try:
                results["pay"] = self.svc.register_payment("P-RACE", JIA, "T-2", 700)
            except DomainError as e:
                results["pay"] = e.code

        def do_decom():
            results["decom"] = self.svc.decommission_store(JIA)["state"]

        t1 = threading.Thread(target=do_pay)
        t2 = threading.Thread(target=do_decom)
        t1.start(); t2.start(); t1.join(); t2.join()
        decom = results["decom"]
        self.assertEqual(decom, "COMPLETED")
        pay = results["pay"]
        if isinstance(pay, dict):
            # 登记先被受理 -> 必须保留（冻结时仍待付）
            self.assertEqual(self.svc.get_payment("P-RACE")["status"], "PENDING")
        else:
            # 清退先被受理 -> 登记被拒，且不会留下付款
            self.assertEqual(pay, "STORE_FROZEN")
            with self.assertRaises(DomainError):
                self.svc.get_payment("P-RACE")
        # 冻结前的已结清付款一律不保留
        with self.assertRaises(DomainError):
            self.svc.get_payment("P-BASE")

    def test_concurrent_settle_and_decommission(self):
        import threading
        self.jia_flow()
        self.svc.register_payment("P-1", JIA, "T-1", 1000)
        results = {}

        def do_settle():
            try:
                results["settle"] = self.svc.settle_payment("P-1")["status"]
            except DomainError as e:
                results["settle"] = e.code

        def do_decom():
            results["decom"] = self.svc.decommission_store(JIA)["state"]

        t1 = threading.Thread(target=do_settle)
        t2 = threading.Thread(target=do_decom)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(results["decom"], "COMPLETED")
        if results.get("settle") == "SETTLED":
            # 结清先被受理 -> 冻结时已不是待付，清退后不保留
            with self.assertRaises(DomainError):
                self.svc.get_payment("P-1")
        else:
            raise AssertionError(results)


if __name__ == "__main__":
    unittest.main()
