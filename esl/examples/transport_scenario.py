#!/usr/bin/env python3
"""运输交割全流程示例：分批交货、双方记录乱序、拒收退回、清退改向、重启续办。

运行：
    python3 examples/transport_scenario.py                # 临时目录
    python3 examples/transport_scenario.py --dir /tmp/x   # 指定目录
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from esl_service.domain import DomainError, ESLService   # noqa: E402
from esl_service.store import EventStore                 # noqa: E402

JIA, YI, BING = "jia", "yi", "bing"


def show(svc, shipment_id, note):
    sh = svc.get_shipment(shipment_id)
    rows = []
    for c in sh["labels"]:
        rows.append(f"{c['label_id']}:{c['status']}"
                    f"{'/' + ','.join(c['awaiting']) if c['awaiting'] else ''}")
    print(f"- {note}: 运单 {sh['status']}  " + "  ".join(rows))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=None)
    args = ap.parse_args()
    tmp = args.dir or tempfile.mkdtemp(prefix="esl-transport-")
    os.makedirs(tmp, exist_ok=True)
    db = os.path.join(tmp, "esl.db")
    if os.path.exists(db):
        os.remove(db)

    def open_service():
        return ESLService(EventStore(db), node_id="hq")

    svc = open_service()
    for sid, name in ((JIA, "甲店"), (YI, "乙店"), (BING, "丙店")):
        svc.register_store(sid, name)
    for lid in ("D1", "D2", "D3"):
        svc.register_label(lid)
        svc.assign_label(lid, JIA, assignment_id=f"asg-jia-{lid}")

    print("== 1. 总部登记运单：整批离架进入在途 ==")
    svc.register_shipment("WAY-1", JIA, YI, ["D1", "D2", "D3"],
                          carrier_id="CARRIER-A")
    show(svc, "WAY-1", "登记后")
    assert not any(lid in svc.open_assignment for lid in ("D1", "D2", "D3"))
    # 旧入口不能取走在途签
    try:
        svc.transfer_label("D1", BING)
        raise AssertionError("在途签不应能被直接调拨")
    except DomainError as e:
        print(f"  旧调拨入口被拒绝: {e.code}")

    print("== 2. 两方记录乱序到达：双方到齐才挂牌 ==")
    svc.receiver_decide("WAY-1", "D1", "ACCEPT")     # 收货店先报
    show(svc, "WAY-1", "仅收货店")
    assert "D1" not in svc.open_assignment
    svc.carrier_deliver("WAY-1", "D1")               # 承运人后报
    show(svc, "WAY-1", "双方到齐")
    assert svc.open_assignment["D1"] == "asg-ship-WAY-1-D1"

    print("== 3. 部分交割：运单不能提前结清 ==")
    svc.carrier_deliver("WAY-1", "D2")
    svc.receiver_decide("WAY-1", "D2", "REJECT")
    show(svc, "WAY-1", "D2 拒收")
    assert svc.get_shipment("WAY-1")["status"] == "RETURNING"
    # 拒收决定不可反改
    try:
        svc.receiver_decide("WAY-1", "D2", "ACCEPT")
        raise AssertionError("拒收后不应能改接受")
    except DomainError as e:
        print(f"  反改被拒绝: {e.code}")

    print("== 4. 服务中断重启：在途占用、交割结果与挂牌都续办 ==")
    svc = open_service()
    show(svc, "WAY-1", "重启后")
    assert "D1" in svc.open_assignment
    # 承运人与发货店都确认退回后才在发货店重新挂牌
    svc.confirm_return("WAY-1", "D2", "SENDER")
    assert "D2" not in svc.open_assignment
    svc.carrier_deliver("WAY-1", "D2")
    show(svc, "WAY-1", "退回双方确认")
    assert svc.assignments[svc.open_assignment["D2"]]["store_id"] == JIA

    print("== 5. 收货店冻结：尚未交割给它的签改为退回 ==")
    svc.decommission_store(YI)
    svc = open_service()
    d3 = {c["label_id"]: c for c in svc.get_shipment("WAY-1")["labels"]}["D3"]
    print(f"- D3 改向: {d3['status']} 退回 {d3['return_to']} "
          f"({d3['return_store_id']}) 待 {d3['awaiting']}")
    assert d3["return_to"] == "SENDER"

    print("== 6. 发货店冻结：应退给它的签改交总部仓库 ==")
    svc.decommission_store(JIA)
    d3 = {c["label_id"]: c for c in svc.get_shipment("WAY-1")["labels"]}["D3"]
    wh = svc.get_warehouse()["warehouse_store_id"]
    print(f"- D3 改为退回总部仓库 {wh}，待 {d3['awaiting']}")
    assert d3["return_to"] == "WAREHOUSE"
    svc.carrier_deliver("WAY-1", "D3")
    assert "D3" not in svc.open_assignment
    svc.confirm_return("WAY-1", "D3", "WAREHOUSE")
    assert svc.assignments[svc.open_assignment["D3"]]["store_id"] == wh
    print(f"- D3 已在 {wh} 重新挂牌: {svc.open_assignment['D3']}")

    # 重启后仍一致
    svc = open_service()
    show(svc, "WAY-1", "重启后最终")
    print(f"- 总部仓库: {svc.get_warehouse()}")
    print(f"\n完成。数据库：{db}")


if __name__ == "__main__":
    main()
