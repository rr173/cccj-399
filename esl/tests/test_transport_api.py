"""运输交割 HTTP 入口测试：真实起服务，走 urllib。"""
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
from esl_service.store import EventStore          # noqa: E402


class ShipmentHttpTest(unittest.TestCase):
    def setUp(self):
        self.store = EventStore(":memory:")
        self.svc = ESLService(self.store, node_id="hq")
        self.server = make_server(self.svc, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        for sid, name in (("jia", "甲店"), ("yi", "乙店")):
            self.http("POST", "/api/stores", {"store_id": sid, "name": name})
        for lid in ("D1", "D2"):
            self.http("POST", "/api/labels", {"label_id": lid})
            self.http("POST", f"/api/labels/{lid}/assign", {"store_id": "jia"})

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.store.close()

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

    def test_full_shipment_flow_over_http(self):
        code, sh = self.http("POST", "/api/shipments", {
            "shipment_id": "WAY-1", "from_store_id": "jia",
            "to_store_id": "yi", "label_ids": ["D1", "D2"],
            "carrier_id": "CARRIER-A"})
        self.assertEqual(code, 200)
        self.assertEqual(sh["label_count"], 2)
        self.assertEqual(sh["in_transit_count"], 2)

        # 运单重送幂等；同编号改内容 409
        code, again = self.http("POST", "/api/shipments", {
            "shipment_id": "WAY-1", "from_store_id": "jia",
            "to_store_id": "yi", "label_ids": ["D1", "D2"],
            "carrier_id": "CARRIER-A"})
        self.assertEqual(code, 200)
        self.assertEqual(again["shipment_id"], "WAY-1")
        code, err = self.http("POST", "/api/shipments", {
            "shipment_id": "WAY-1", "from_store_id": "jia",
            "to_store_id": "yi", "label_ids": ["D1"]})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "SHIPMENT_ID_CONFLICT")

        # 承运人先登记 D1，收货店接收（双方到齐才挂牌）
        code, out = self.http(
            "POST", "/api/shipments/WAY-1/labels/D1/carrier-delivery",
            {"counterparty": "yi", "record_id": "CAR-1"})
        self.assertEqual(code, 200)
        code, out = self.http(
            "POST", "/api/shipments/WAY-1/labels/D1/receive",
            {"decision": "ACCEPT", "record_id": "REC-1"})
        self.assertEqual(code, 200)
        labels = {c["label_id"]: c for c in out["labels"]}
        self.assertEqual(labels["D1"]["status"], "ACCEPTED")
        self.assertEqual(labels["D2"]["status"], "IN_TRANSIT")
        self.assertEqual(out["status"], "IN_TRANSIT")

        # D2 拒收 -> 待退回（承运人 + 发货店）
        code, out = self.http(
            "POST", "/api/shipments/WAY-1/labels/D2/receive",
            {"decision": "REJECT", "record_id": "REC-2"})
        self.assertEqual(code, 200)
        labels = {c["label_id"]: c for c in out["labels"]}
        self.assertEqual(labels["D2"]["status"], "RETURN_PENDING")
        self.assertEqual(sorted(labels["D2"]["awaiting"]),
                         ["CARRIER_RETURN", "SENDER_RETURN"])
        code, out = self.http(
            "POST", "/api/shipments/WAY-1/labels/D2/carrier-delivery",
            {"record_id": "CAR-2"})
        self.assertEqual(code, 200)
        code, out = self.http(
            "POST", "/api/shipments/WAY-1/labels/D2/return",
            {"party": "SENDER", "record_id": "RET-2"})
        self.assertEqual(code, 200)
        labels = {c["label_id"]: c for c in out["labels"]}
        self.assertEqual(labels["D2"]["status"], "RETURNED")
        self.assertEqual(out["status"], "COMPLETE")

        # 查询入口
        code, one = self.http("GET", "/api/shipments/WAY-1")
        self.assertEqual(code, 200)
        self.assertEqual(one["awaiting"], [])
        code, allsh = self.http("GET", "/api/shipments?store_id=yi")
        self.assertEqual(code, 200)
        self.assertEqual(len(allsh["shipments"]), 1)
        code, st = self.http("GET", "/api/labels/D1/shipment")
        self.assertEqual(code, 200)
        self.assertEqual(st["case"]["status"], "ACCEPTED")
        code, state = self.http("GET", "/api/state")
        self.assertEqual(code, 200)
        self.assertEqual(len(state["shipments"]), 1)

    def test_business_errors_and_status_codes(self):
        code, err = self.http("POST", "/api/shipments", {
            "shipment_id": "S", "from_store_id": "jia",
            "to_store_id": "jia", "label_ids": ["D1"]})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "SAME_STORE")
        code, err = self.http("GET", "/api/shipments/nope")
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "UNKNOWN_SHIPMENT")
        self.http("POST", "/api/shipments", {
            "shipment_id": "S2", "from_store_id": "jia",
            "to_store_id": "yi", "label_ids": ["D1", "D2"]})
        # 旧入口在途 409
        code, err = self.http("POST", "/api/labels/D1/transfer",
                              {"to_store_id": "yi"})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "LABEL_IN_TRANSIT")
        # 决定不可反改
        code, _ = self.http("POST", "/api/shipments/S2/labels/D1/receive",
                            {"decision": "REJECT"})
        self.assertEqual(code, 200)
        code, err = self.http("POST", "/api/shipments/S2/labels/D1/receive",
                              {"decision": "ACCEPT"})
        self.assertEqual(code, 409)
        self.assertEqual(err["error"], "RECEIVER_ALREADY_DECIDED")
        # 收货店冻结后尚未交割的签改为退回
        self.http("POST", "/api/decommissions", {"store_id": "yi"})
        code, out = self.http("GET", "/api/shipments/S2")
        self.assertEqual(code, 200)
        labels = {c["label_id"]: c for c in out["labels"]}
        self.assertEqual(labels["D2"]["status"], "RETURN_PENDING")
        self.assertEqual(labels["D2"]["return_to"], "SENDER")
        code, wh = self.http("GET", "/api/warehouse")
        self.assertEqual(code, 200)
        self.assertIn("warehouse_store_id", wh)


if __name__ == "__main__":
    unittest.main()
