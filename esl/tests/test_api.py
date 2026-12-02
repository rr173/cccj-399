"""HTTP API 测试：真实起服务，走 urllib 请求。"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.api import make_server          # noqa: E402
from esl_service.domain import ESLService        # noqa: E402
from esl_service.store import EventStore         # noqa: E402


class HttpTest(unittest.TestCase):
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
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_full_flow_over_http(self):
        code, _ = self.http("POST", "/api/stores", {"store_id": "jia", "name": "甲店"})
        self.assertEqual(code, 200)
        code, _ = self.http("POST", "/api/stores", {"store_id": "yi", "name": "乙店"})
        self.assertEqual(code, 200)
        code, _ = self.http("POST", "/api/labels", {"label_id": "ESL-1"})
        self.assertEqual(code, 200)
        code, _ = self.http("POST", "/api/labels/ESL-1/assign", {"store_id": "jia"})
        self.assertEqual(code, 200)

        # 甲店改价 10 元并确认
        code, ch = self.http("POST", "/api/price-changes", {
            "change_id": "jia-PC-1", "store_id": "jia", "label_id": "ESL-1",
            "price": 10, "change_ltime": {"counter": 2, "node": "store:jia"}})
        self.assertEqual(code, 200)
        self.assertEqual(ch["status"], "PENDING")
        self.assertEqual(ch["price_cents"], 1000)
        code, conf = self.http("POST", "/api/confirmations", {
            "confirmation_id": "W-1", "terminal_id": "TERM-JIA-1", "store_id": "jia",
            "label_id": "ESL-1", "price": 10, "change_id": "jia-PC-1",
            "write_ltime": {"counter": 3, "node": "term:jia"}})
        self.assertEqual(code, 200)
        self.assertEqual(conf["status"], "ACCEPTED")

        code, cur = self.http("GET", "/api/labels/ESL-1/current?store_id=jia")
        self.assertEqual(cur["confirmed"]["price_cents"], 1000)

        # 调拨乙店，乙店改 8 元并确认
        code, _ = self.http("POST", "/api/labels/ESL-1/transfer",
                            {"to_store_id": "yi",
                             "reported_ltime": {"counter": 4, "node": "store:jia"}})
        self.assertEqual(code, 200)
        code, _ = self.http("POST", "/api/price-changes", {
            "change_id": "yi-PC-1", "store_id": "yi", "label_id": "ESL-1",
            "price": 8, "change_ltime": {"counter": 6, "node": "store:yi"}})
        self.assertEqual(code, 200)
        code, _ = self.http("POST", "/api/confirmations", {
            "confirmation_id": "W-2", "terminal_id": "TERM-YI-1", "store_id": "yi",
            "label_id": "ESL-1", "price": 8, "change_id": "yi-PC-1",
            "write_ltime": {"counter": 7, "node": "term:yi"}})
        self.assertEqual(code, 200)

        # 甲店旧门店开新价 -> REJECTED
        code, ch = self.http("POST", "/api/price-changes", {
            "change_id": "jia-PC-2", "store_id": "jia", "label_id": "ESL-1",
            "price": 9, "change_ltime": {"counter": 9, "node": "store:jia"}})
        self.assertEqual(code, 200)
        self.assertEqual(ch["status"], "REJECTED")

        # 理赔：甲店 10 元（实际展示过）有效；9 元（从未展示）无效
        code, claim = self.http("POST", "/api/claims", {
            "ticket_id": "T-1", "store_id": "jia", "label_id": "ESL-1",
            "claimed_price": 10})
        self.assertEqual(claim["status"], "VALID")
        code, claim = self.http("POST", "/api/claims", {
            "ticket_id": "T-2", "store_id": "jia", "label_id": "ESL-1",
            "claimed_price": 9})
        self.assertEqual(claim["status"], "INVALID")

        # 凭据可查询
        code, claim = self.http("GET", "/api/claims/T-1")
        self.assertEqual(code, 200)
        self.assertEqual(claim["status"], "VALID")

        # 历史与事件日志
        code, hist = self.http("GET", "/api/labels/ESL-1/history")
        self.assertEqual(len(hist["intervals"]), 2)
        code, events = self.http("GET", "/api/events")
        self.assertGreater(len(events["events"]), 5)

    def test_unknown_label_409(self):
        code, body = self.http("GET", "/api/labels/NOPE/current")
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "UNKNOWN_LABEL")

    def test_unknown_ticket_404(self):
        code, body = self.http("GET", "/api/claims/NOPE")
        self.assertEqual(code, 404)

    def test_decommission_and_payments_over_http(self):
        self.http("POST", "/api/admin/reset")
        for sid, name in (("jia", "甲店"), ("yi", "乙店")):
            code, _ = self.http("POST", "/api/stores", {"store_id": sid, "name": name})
            self.assertEqual(code, 200)
        self.http("POST", "/api/labels", {"label_id": "ESL-1"})
        self.http("POST", "/api/labels/ESL-1/assign", {"store_id": "jia"})
        self.http("POST", "/api/price-changes", {
            "change_id": "jia-PC-1", "store_id": "jia", "label_id": "ESL-1",
            "price": 10, "change_ltime": {"counter": 2, "node": "store:jia"}})
        self.http("POST", "/api/confirmations", {
            "confirmation_id": "W-JIA-1", "terminal_id": "TERM-JIA-1",
            "store_id": "jia", "label_id": "ESL-1", "price": 10,
            "change_id": "jia-PC-1",
            "write_ltime": {"counter": 3, "node": "term:jia"}})
        code, claim = self.http("POST", "/api/claims", {
            "ticket_id": "T-1", "store_id": "jia", "label_id": "ESL-1",
            "claimed_price": 10})
        self.assertEqual(claim["status"], "VALID")

        code, pay = self.http("POST", "/api/payments", {
            "payment_id": "PAY-1", "store_id": "jia", "claim_id": "T-1",
            "amount": 10})
        self.assertEqual(code, 200)
        self.assertEqual(pay["status"], "PENDING")

        code, decom = self.http("POST", "/api/decommissions", {"store_id": "jia"})
        self.assertEqual(code, 200)
        self.assertEqual(decom["state"], "COMPLETED")
        self.assertEqual(decom["payments"][0]["payment_id"], "PAY-1")

        # 清退后按付款编号可查询与结清
        self.assertEqual(self.http("GET", "/api/payments/PAY-1")[0], 200)
        code, settled = self.http("POST", "/api/payments/PAY-1/settle")
        self.assertEqual(code, 200)
        self.assertEqual(settled["status"], "SETTLED")

        # 清退后：原门店不可再注册、凭据不可查、事件日志无该店资料
        code, body = self.http("POST", "/api/stores", {"store_id": "jia"})
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "STORE_DECOMMISSIONED")
        self.assertEqual(self.http("GET", "/api/claims/T-1")[0], 404)
        code, events = self.http("GET", "/api/events")
        self.assertFalse([e for e in events["events"]
                          if e["payload"].get("store_id") == "jia"])
        # 清退结果与全量状态仍可按门店编号查看
        code, dec = self.http("GET", "/api/decommissions/jia")
        self.assertEqual(dec["state"], "COMPLETED")
        code, state = self.http("GET", "/api/state")
        self.assertNotIn("jia", [s["store_id"] for s in state["stores"]])
        self.assertIn("jia", [d["store_id"] for d in state["decommissioned"]])
        # 标签已释放，可重新挂牌到其他门店
        code, asg = self.http("POST", "/api/labels/ESL-1/assign",
                              {"store_id": "yi"})
        self.assertEqual(code, 200)
        self.assertEqual(asg["store_id"], "yi")
        # 还原演示环境，避免影响同一服务上的其他测试
        self.http("POST", "/api/admin/reset")

    def test_frontend_served(self):
        url = f"http://127.0.0.1:{self.port}/"
        with urllib.request.urlopen(url) as resp:
            html = resp.read().decode("utf-8")
        self.assertIn("电子价签", html)


if __name__ == "__main__":
    unittest.main()
