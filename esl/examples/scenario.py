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


if __name__ == "__main__":
    main()
