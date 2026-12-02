#!/usr/bin/env python3
"""示例场景（不依赖 HTTP，直接驱动领域核心）：

同一标签 ESL-1 先在甲店显示 10 元，被移到乙店显示 8 元，甲店凭据迟到。

运行：python3 examples/scenario.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from esl_service.clock import LamportClock, LTime
from esl_service.domain import ESLService
from esl_service.simulator import SimulatedTerminal, StoreNode
from esl_service.store import EventStore


def yuan(cents):
    return f"{cents / 100:.2f} 元"


def main():
    svc = ESLService(EventStore(":memory:"), node_id="hq")
    svc.register_store("jia", "甲店")
    svc.register_store("yi", "乙店")
    svc.register_label("ESL-1", "可跨店转借价签")

    jia = StoreNode("jia", LamportClock("store:jia"))
    yi = StoreNode("yi", LamportClock("store:yi"))
    term_jia = SimulatedTerminal("TERM-JIA-1", "jia", LamportClock("term:jia"))
    term_yi = SimulatedTerminal("TERM-YI-1", "yi", LamportClock("term:yi"))

    print("== 1. 标签挂牌到甲店 ==")
    asg = svc.assign_label("ESL-1", "jia", assignment_id="asg-jia-1")
    jia.clock.observe(LTime.parse(asg["start"]))

    print("== 2. 甲店离线开改价单 10 元，手持机写入在架标签（确认暂未送达）==")
    ch10 = jia.new_change("ESL-1", 1000)
    svc.create_price_change(**ch10)
    late_conf = term_jia.write("ESL-1", ch10["change_id"], 1000,
                               change_ltime=LTime.parse(ch10["change_ltime"]))
    print(f"   确认消息 {late_conf['confirmation_id']} 在路上（凭据迟到）")

    print("== 3. 总部先收到退回 + 调拨乙店 ==")
    svc.transfer_label("ESL-1", "yi", assignment_id="asg-yi-1",
                       reported_ltime=jia.clock.now().to_dict())
    yi.clock.observe(LTime.parse(svc.assignments["asg-yi-1"]["start"]))

    print("== 4. 乙店改价 8 元并确认 ==")
    ch8 = yi.new_change("ESL-1", 800)
    svc.create_price_change(**ch8)
    svc.confirm_write(**term_yi.write("ESL-1", ch8["change_id"], 800,
                                      change_ltime=LTime.parse(ch8["change_ltime"])))
    cur = svc.get_current("ESL-1", store_id="yi")
    print(f"   乙店当前在架价: {yuan(cur['confirmed']['price_cents'])}")

    print("== 5. 凭据未到前，消费者拿甲店旧票（10 元）理赔 ==")
    claim = svc.file_claim("T-EARLY", "jia", "ESL-1", 1000)
    print(f"   判定: {claim['status']}（只开单未确认 ≠ 实际展示）")

    print("== 6. 甲店迟到的写入确认送达：补票 ==")
    result = svc.confirm_write(**late_conf)
    print(f"   {result['confirmation_id']} -> {result['status']}")

    print("== 7. 补票后旧票可据此处理 ==")
    claim = svc.file_claim("T-LATE", "jia", "ESL-1", 1000)
    print(f"   判定: {claim['status']}")
    for iv in svc.get_history("ESL-1")["intervals"]:
        print(f"   历史区间 {iv['interval_id']}: {iv['store_id']} "
              f"{yuan(iv['price_cents'])} [{iv['start']} ~ {iv['end']}]")

    print("== 8. 旧门店试图开新价 -> 禁止 ==")
    jia.clock.observe(LTime.parse(svc.assignments["asg-jia-1"]["end"].to_dict()))
    ch9 = jia.new_change("ESL-1", 900)
    print(f"   {svc.create_price_change(**ch9)['status']}")

    print("== 9. 终态与待发送同价但可区分 ==")
    for _ in range(2):
        svc.create_price_change(**yi.new_change("ESL-1", 800))
    cur = svc.get_current("ESL-1", store_id="yi")
    print(f"   confirmed: {yuan(cur['confirmed']['price_cents'])}; "
          f"pending: {[p['change_id'] for p in cur['pending']]}")

    print("== 10. 总部纠正甲店历史展示批 -> 退出理赔依据 ==")
    jia_iv = svc.get_history("ESL-1", store_id="jia")["intervals"][0]
    svc.correct_interval("CORR-1", jia_iv["interval_id"], reason="摆错标价")
    claim = svc.file_claim("T-AFTER-CORR", "jia", "ESL-1", 1000)
    print(f"   纠正后理赔判定: {claim['status']}")


def decommission_scenario():
    """门店清退示例：甲店有效理赔 -> 登记待付款 -> 冻结清理 -> 付款仍可结清。"""
    svc = ESLService(EventStore(":memory:"), node_id="hq")
    svc.register_store("jia", "甲店")
    svc.register_store("yi", "乙店")
    svc.register_label("ESL-1", "可跨店转借价签")
    svc.register_label("ESL-2", "另一块签")

    print("== 1. 甲店展示 10 元，消费者凭据有效 ==")
    svc.assign_label("ESL-1", "jia", assignment_id="asg-jia-1")
    svc.assign_label("ESL-2", "jia", assignment_id="asg-jia-2")
    svc.create_price_change("jia-PC-1", "jia", "ESL-1", 1000,
                            change_ltime={"counter": 2, "node": "store:jia"})
    svc.confirm_write("W-JIA-1", "TERM-JIA-1", "jia", "ESL-1", 1000,
                      {"counter": 3, "node": "term:jia"}, change_id="jia-PC-1")
    claim = svc.file_claim("T-1", "jia", "ESL-1", 1000)
    print(f"   凭据判定: {claim['status']}")

    print("== 2. 总部凭有效凭据登记待付款项，并结清其中一笔 ==")
    print("  ", svc.register_payment("PAY-1", "jia", "T-1", 1000))
    svc.file_claim("T-2", "jia", "ESL-1", 1000)
    print("  ", svc.register_payment("PAY-2", "jia", "T-2", 600))
    svc.settle_payment("PAY-1")

    print("== 3. 受理清退：冻结 -> 清理 -> 完成；只保留冻结时尚待付的付款 ==")
    result = svc.decommission_store("jia")
    print(f"   清退状态: {result['state']}；保留付款: {result['payments']}")

    print("== 4. 清退后：原门店不可再注册；原资料查询不到 ==")
    try:
        svc.register_store("jia", "甲店复业")
    except Exception as e:
        print("  ", e)
    try:
        svc.get_claim("T-1")
    except Exception as e:
        print("  ", e)

    print("== 5. 甲店标签释放，可正常挂牌到乙店；乙店继续工作 ==")
    svc.assign_label("ESL-1", "yi", assignment_id="asg-yi-1")
    svc.create_price_change("yi-PC-1", "yi", "ESL-1", 800,
                            change_ltime={"counter": 10, "node": "store:yi"})
    svc.confirm_write("W-YI-1", "TERM-YI-1", "yi", "ESL-1", 800,
                      {"counter": 11, "node": "term:yi"}, change_id="yi-PC-1")
    print("   乙店当前在架价:",
          yuan(svc.get_current("ESL-1", store_id="yi")["confirmed"]["price_cents"]))
    print("   甲店历史查询:",
          svc.get_history("ESL-1", store_id="jia")["intervals"])

    print("== 6. 清退后凭付款编号仍可查询与结清 ==")
    print("  ", svc.get_payment("PAY-2"))
    print("  ", svc.settle_payment("PAY-2"))


if __name__ == "__main__":
    import sys
    if "--decommission" in sys.argv:
        decommission_scenario()
    else:
        main()
