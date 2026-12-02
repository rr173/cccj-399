#!/usr/bin/env python3
"""检修许可端到端示例（真实 HTTP + 独立终端模拟端子进程）。

演示任务书的全部关键流程，每一步都带断言：
  1. 门店下限默认 0；设置下限不得高于当前可用；
  2. 签发许可即刻扣除可用；下限拦截签发/退回/调拨，被拒操作不留变更；
  3. 维修终端离线开工/完工，进程重启后补发消息，总部按消息编号去重；
  4. 撤销 vs 离线开工：未开工 -> 作废确认，旧许可重发也不能开工；
     已先开工 -> 撤销被拒绝，必须等完工；
  5. 开工回报晚于完工、旧许可回报晚于新许可签发，均不改变新许可；
  6. 调拨后未解除许可跟物理签走，到新店仍不可用；新店下限同样受保护；
  7. 门店清退按原约定清除本店资料、释放挂牌，但未解除许可继续有效；
  8. 总部进程重启后继续处理未结束检修；终端同样靠本地 SQLite 接续。

运行：
    python3 examples/maintenance_scenario.py
    python3 examples/maintenance_scenario.py --dir /tmp/maint-demo --port 18090
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TID = "TERM-MAINT-1"


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Demo:
    def __init__(self, workdir: Path, port: int):
        self.workdir = workdir
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.db = self.workdir / "hq.db"
        self.term_db = self.workdir / "term.db"
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.hq_log = open(self.workdir / "hq.log", "w", encoding="utf-8")
        self.hq = None
        self.failures: list[str] = []
        self.steps = 0

    # ---- 输出与断言 ----
    def section(self, title: str) -> None:
        self.steps += 1
        print(f"\n{'=' * 72}\n步骤 {self.steps}：{title}\n{'=' * 72}")

    def say(self, msg: str) -> None:
        print(f"  {msg}")

    def check(self, cond: bool, ok_msg: str, bad_msg: str) -> None:
        if cond:
            print(f"  ✓ {ok_msg}")
        else:
            print(f"  ✗ {bad_msg}")
            self.failures.append(bad_msg)

    # ---- HQ 进程 ----
    def start_hq(self) -> None:
        cmd = [sys.executable, str(ROOT / "run.py"),
               "--db", str(self.db), "--host", "127.0.0.1", "--port", str(self.port)]
        self.hq = subprocess.Popen(cmd, cwd=str(ROOT),
                                   stdout=self.hq_log, stderr=subprocess.STDOUT)
        self.wait_up()

    def restart_hq(self) -> None:
        self.say("重启总部进程（同一 SQLite 文件）……")
        self.hq.terminate()
        try:
            self.hq.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.hq.kill()
        self.hq = None
        self.start_hq()

    def wait_up(self, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                status, _ = self.http("GET", "/api/state")
                if status == 200:
                    return
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(0.3)
        raise RuntimeError(f"总部未在 {timeout}s 内启动: {last}；见 {self.workdir/'hq.log'}")

    def stop_hq(self) -> None:
        if self.hq is not None and self.hq.poll() is None:
            self.hq.terminate()
            try:
                self.hq.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.hq.kill()
        self.hq_log.close()

    # ---- HTTP ----
    def http(self, method: str, path: str, body=None):
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode("utf-8"))
            except Exception:
                payload = {"error": "HTTP_ERROR", "message": str(e)}
            return e.code, payload

    def post(self, path: str, body=None):
        return self.http("POST", path, body or {})

    def get(self, path: str):
        return self.http("GET", path)

    # ---- 终端 CLI 子进程（每次调用都是一个新进程 = 终端重启）----
    def term(self, *args, offline: bool = False) -> dict:
        cmd = [sys.executable, str(ROOT / "esl_service" / "terminal_agent.py"),
               "--db", str(self.term_db), "--url", self.base,
               "--terminal-id", TID]
        if offline:
            cmd.append("--offline")
        cmd.extend(args)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError:
            data = {"_stdout": p.stdout, "_stderr": p.stderr}
        data["_rc"] = p.returncode
        return data

    def report(self, mid: str, pid: str, kind: str, **extra) -> dict:
        body = {
            "message_id": mid, "permit_id": pid, "kind": kind,
            "terminal_id": TID, "terminal_seq": extra.pop("seq", 1),
            "local_ltime": {"counter": extra.pop("lt", 1),
                            "node": f"term:{TID}"},
            "occurred_at": "2026-12-02T12:00:00+00:00",
        }
        body.update(extra)
        return body

    # ---- 场景 ----
    def run(self) -> int:
        try:
            self.start_hq()
            self.setup_stores()
            self.step_floor_defaults()
            self.step_issue_deduct_and_guards()
            self.step_offline_terminal_restart_resend()
            self.step_revoke_void_wins()
            self.step_revoke_start_wins()
            self.step_out_of_order_and_new_permit()
            self.step_transfer_carries_permit()
            self.step_decommission_and_hq_restart()
            self.step_final_overview()
        finally:
            self.stop_hq()
        print("\n" + "#" * 72)
        if self.failures:
            print(f"演示完成，但有 {len(self.failures)} 项断言失败：")
            for f in self.failures:
                print("  - " + f)
            print(f"运行目录（数据库/终端库/日志）: {self.workdir}")
            return 1
        print("全部断言通过 ✓")
        print(f"运行目录: {self.workdir}")
        print("可继续用 curl 访问，例如：")
        print(f"  curl {self.base}/api/availability")
        print(f"  curl {self.base}/api/permits")
        return 0

    def setup_stores(self) -> None:
        self.post("/api/stores", {"store_id": "jia", "name": "甲店"})
        self.post("/api/stores", {"store_id": "yi", "name": "乙店"})
        self.post("/api/stores", {"store_id": "bing", "name": "丙店"})
        for lid in ("D1", "D2", "D3"):
            self.post("/api/labels", {"label_id": lid})
            self.post(f"/api/labels/{lid}/assign", {"store_id": "jia",
                                                      "assignment_id": f"asg-jia-{lid}"})
        self.post("/api/labels", {"label_id": "Y1"})
        self.post("/api/labels/Y1/assign", {"store_id": "yi",
                                             "assignment_id": "asg-yi-Y1"})
        self.post("/api/labels", {"label_id": "G1"})
        self.post("/api/labels/G1/assign", {"store_id": "bing",
                                             "assignment_id": "asg-bing-G1"})
        self.say("已登记 甲店(D1/D2/D3)、乙店(Y1)、丙店(G1) 并完成挂牌")

    def step_floor_defaults(self) -> None:
        self.section("门店最少可用下限：默认 0，设置不得高于当前可用")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["min_available"] == 0 and av["available_count"] == 3,
                   f"甲店默认下限 0、可用 3（实际 min={av['min_available']}, "
                   f"avail={av['available_count']}）", "默认下限/可用数不符")
        code, out = self.post("/api/stores/jia/min-available",
                               {"min_available": 2})
        self.check(code == 200 and out["floor_satisfied"],
                   "设置甲店下限=2 成功（当前可用 3）", f"设置下限失败: {code} {out}")
        code, body = self.post("/api/stores/jia/min-available",
                                {"min_available": 4})
        self.check(code == 409 and body["error"] == "FLOOR_EXCEEDS_AVAILABLE",
                   "下限设为 4 被拒 FLOOR_EXCEEDS_AVAILABLE",
                   f"预期 409 FLOOR_EXCEEDS_AVAILABLE，实际 {code} {body}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["min_available"] == 2, "被拒后原下限仍为 2（无部分变更）",
                   f"下限被改成 {av['min_available']}")

    def step_issue_deduct_and_guards(self) -> None:
        self.section("签发许可即刻扣可用性；下限拦截签发/退回/调拨")
        code, p = self.post("/api/permits",
                             {"permit_id": "MT-DEMO-J1", "label_id": "D1"})
        self.check(code == 200 and p["status"] == "ISSUED",
                   "对 D1 签发许可 MT-DEMO-J1", f"签发失败: {code} {p}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 2 and
                   [m["permit_id"] for m in av["maintenance_labels"]] == ["MT-DEMO-J1"],
                   "签发即刻扣除：甲店可用 2（D2/D3），D1 检修中",
                   f"可用性异常: {av}")
        _, p2 = self.post("/api/permits",
                           {"permit_id": "MT-DEMO-J1", "label_id": "D1"})
        self.check(p2["permit_id"] == "MT-DEMO-J1",
                   "同一申请编号重送只返回原许可", "幂等重送返回了不同许可")
        code, body = self.post("/api/permits",
                                {"permit_id": "MT-DEMO-J2", "label_id": "D2"})
        self.check(code == 409 and body["error"] == "FLOOR_BREACH",
                   "再签 D2 会使可用 1 < 下限 2 -> FLOOR_BREACH 拒绝",
                   f"预期 FLOOR_BREACH，实际 {code} {body}")
        code, _ = self.get("/api/permits/MT-DEMO-J2")
        self.check(code == 404, "被拒许可编号不存在（未留下许可）",
                   f"被拒许可竟可查询: HTTP {code}")
        code, body = self.post("/api/labels/D2/return", {})
        self.check(code == 409 and body["error"] == "FLOOR_BREACH",
                   "退回可用签 D2 破下限 -> 拒绝", f"退回拦截异常: {code} {body}")
        code, body = self.post("/api/labels/D2/transfer",
                                {"to_store_id": "yi", "assignment_id": "asg-yi-D2"})
        self.check(code == 409 and body["error"] == "FLOOR_BREACH",
                   "调拨 D2 出甲店破下限 -> 拒绝（整笔调拨不发生）",
                   f"调拨拦截异常: {code} {body}")
        code, cur = self.get("/api/labels/D2/current?store_id=jia")
        self.check(code == 200 and cur["store_id"] == "jia",
                   "拒绝后 D2 仍挂在甲店（无部分变更）",
                   f"D2 归属异常: {code} {cur}")

    def step_offline_terminal_restart_resend(self) -> None:
        self.section("终端离线执行 + 进程重启 + 补发；消息重送去重")
        s = self.term("sync")
        self.check(s.get("pulled") == 1, f"终端首次同步拉到 {s.get('pulled')} 张许可",
                   f"终端同步异常: {s}")
        r1 = self.term("--offline", "start", "MT-DEMO-J1")
        self.check(r1.get("ok") is True, "断开总部：终端在本地登记开工（SQLite 持久化）",
                   f"离线开工失败: {r1}")
        r2 = self.term("--offline", "complete", "MT-DEMO-J1")
        self.check(r2.get("ok") is True,
                   "新进程（模拟终端重启）在本地登记完工，回报排队",
                   f"离线完工失败: {r2}")
        s = self.term("sync")
        pushed = [(p["kind"], p["duplicate"]) for p in s.get("pushed", [])]
        self.check(pushed == [("START", False), ("COMPLETE", False)],
                   f"重连补发 START+COMPLETE: {pushed}", f"补发内容异常: {s}")
        _, p = self.get("/api/permits/MT-DEMO-J1")
        self.check(p["status"] == "COMPLETED" and p["availability_effect"] == "RESTORED",
                   "总部收到完工 -> 许可解除、可用性恢复", f"许可状态: {p['status']}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 3, "甲店可用恢复为 3",
                   f"可用数 {av['available_count']}")
        s2 = self.term("sync")
        self.check(s2.get("pushed") == [], "再次同步无消息重发（发件箱已清）",
                   f"仍有待发: {s2.get('pushed')}")
        code, resp = self.post(f"/api/terminal/{TID}/reports",
                                self.report("MSG-MT-DEMO-J1-START",
                                            "MT-DEMO-J1", "START"))
        self.check(code == 200 and resp["results"][0]["duplicate"] is True,
                   "同一消息编号重送总部：幂等去重，不重复生效",
                   f"消息重送去重异常: {code} {resp}")

    def step_revoke_void_wins(self) -> None:
        self.section("撤销相遇未开工：作废确认生效；旧许可重发也不能开工")
        self.post("/api/permits", {"permit_id": "MT-DEMO-J2", "label_id": "D1"})
        self.term("sync")
        code, p = self.post("/api/permits/MT-DEMO-J2/revoke", {})
        self.check(code == 200 and p["status"] == "REVOKE_REQUESTED",
                   "总部请求撤销 MT-DEMO-J2（可用性仍扣除）", f"撤销请求异常: {p}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 2, "撤销等待裁定期间可用仍为 2",
                   f"可用数 {av['available_count']}")
        s = self.term("sync")
        v = s.get("revoke_verdicts", [])
        self.check(len(v) == 1 and v[0]["verdict"] == "ACK_VOIDED",
                   f"终端裁定未开工 -> 本地作废并回 ACK: {v}", f"裁定异常: {s}")
        _, p = self.get("/api/permits/MT-DEMO-J2")
        self.check(p["status"] == "REVOKED", "总部收到作废确认 -> 许可 REVOKED、恢复可用",
                   f"状态 {p['status']}")
        r = self.term("start", "MT-DEMO-J2")
        self.check(r.get("ok") is False and r.get("reason") == "LOCAL_VOIDED",
                   "对已作废许可执行开工 -> 终端本地拒绝（rc=2）",
                   f"作废许可竟可开工: {r}")
        self.term("sync")  # 总部可能重新下发该许可
        r2 = self.term("start", "MT-DEMO-J2")
        self.check(r2.get("ok") is False and r2.get("reason") == "LOCAL_VOIDED",
                   "旧作废许可即使重新送到终端，再次开工仍被拒绝",
                   f"重发后开工未被拒: {r2}")

    def step_revoke_start_wins(self) -> None:
        self.section("撤销相遇离线开工：以终端实际先完成的动作为准（开工在先）")
        self.post("/api/permits", {"permit_id": "MT-DEMO-J3", "label_id": "D1"})
        self.term("sync")
        self.term("--offline", "start", "MT-DEMO-J3")  # 离线先开工并持久化
        code, p = self.post("/api/permits/MT-DEMO-J3/revoke", {})
        self.check(code == 200 and p["status"] == "REVOKE_REQUESTED",
                   "总部尚不知离线开工，撤销请求被受理", f"撤销异常: {p}")
        s = self.term("sync")  # 新进程重连：先补 START，再裁定撤销
        v = s.get("revoke_verdicts", [])
        pushed = [x["kind"] for x in s.get("pushed", [])]
        self.check(len(v) == 1 and v[0]["verdict"] == "DENIED"
                   and pushed == ["START", "REVOKE_DENIED"],
                   f"终端发现本地已先开工 -> 回 DENIED；补发顺序 {pushed}，裁定 {v}",
                   f"开工在先场景异常: {s}")
        _, p = self.get("/api/permits/MT-DEMO-J3")
        self.check(p["status"] == "STARTED" and p.get("revoke_denied") is not None
                   and p["revoke_pending"] is False,
                   "总部：撤销被拒，许可保持 STARTED，继续扣除可用性",
                   f"许可状态异常: {p['status']} pending={p['revoke_pending']}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 2, "已开工许可仍扣减，甲店可用 2",
                   f"可用数 {av['available_count']}")
        self.term("--offline", "complete", "MT-DEMO-J3")
        self.term("sync")
        _, p = self.get("/api/permits/MT-DEMO-J3")
        self.check(p["status"] == "COMPLETED", "已开工许可等完工 -> COMPLETED 解除",
                   f"最终状态 {p['status']}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 3, "完工后甲店可用恢复 3",
                   f"可用数 {av['available_count']}")

    def step_out_of_order_and_new_permit(self) -> None:
        self.section("乱序回报与旧许可迟到消息不得影响新许可")
        self.post("/api/permits", {"permit_id": "MT-DEMO-J4", "label_id": "D2"})
        # 完工回报先到（模拟开工回报丢失/迟滞）
        code, resp = self.post(f"/api/terminal/{TID}/reports",
                                self.report("M-DEMO-J4-C", "MT-DEMO-J4",
                                             "COMPLETE", seq=10))
        self.check(code == 200 and resp["results"][0]["permit"]["status"] == "COMPLETED",
                   "COMPLETE 先到：J4 直接完工解除", f"完工回报异常: {resp}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 3, "J4 解除后甲店可用 3",
                   f"可用数 {av['available_count']}")
        # 同一签签发新许可 J5
        code, p5 = self.post("/api/permits",
                               {"permit_id": "MT-DEMO-J5", "label_id": "D2"})
        self.check(code == 200 and p5["status"] == "ISSUED",
                   "旧许可解除后 D2 可签发新许可 J5", f"新许可异常: {p5}")
        # 旧许可 J4 的开工回报此刻才迟到
        code, resp = self.post(f"/api/terminal/{TID}/reports",
                                self.report("M-DEMO-J4-S-LATE", "MT-DEMO-J4",
                                             "START", seq=11, lt=99))
        self.check(code == 200 and resp["results"][0]["accepted"],
                   "旧许可迟到 START 被接受留痕", f"迟到开工被拒: {resp}")
        _, p4 = self.get("/api/permits/MT-DEMO-J4")
        _, p5 = self.get("/api/permits/MT-DEMO-J5")
        self.check(p4["status"] == "COMPLETED" and p4["start"] is not None
                   and p5["status"] == "ISSUED",
                   "J4 保持 COMPLETED（补记开工），J5 保持 ISSUED 不受旧消息影响",
                   f"p4={p4['status']} p5={p5['status']}")
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 2 and
                   [m["permit_id"] for m in av["maintenance_labels"]] == ["MT-DEMO-J5"],
                   "D2 只被新许可 J5 扣一次（甲店可用 2，检修明细仅 J5）",
                   f"可用性异常: {av}")
        # 用终端正常流程结清 J5
        self.term("sync")
        self.term("start", "MT-DEMO-J5")
        self.term("complete", "MT-DEMO-J5")
        self.term("sync")
        _, p5 = self.get("/api/permits/MT-DEMO-J5")
        self.check(p5["status"] == "COMPLETED", "J5 经终端流程完工",
                   f"J5 状态 {p5['status']}")

    def step_transfer_carries_permit(self) -> None:
        self.section("调拨携带未解除许可：到新店仍不可用；下限同样守卫新店")
        self.post("/api/stores/jia/min-available", {"min_available": 0})
        self.post("/api/permits", {"permit_id": "MT-DEMO-J6", "label_id": "D3"})
        _, av = self.get("/api/stores/jia/availability")
        self.check(av["available_count"] == 2, "J6 签发后甲店可用 2（D1/D2）",
                   f"甲店可用 {av['available_count']}")
        code, tr = self.post("/api/labels/D3/transfer",
                               {"to_store_id": "yi", "assignment_id": "asg-yi-D3"})
        self.check(code == 200 and tr["store_id"] == "yi",
                   "D3（带未解除 J6）调拨甲店 -> 乙店成功", f"调拨失败: {code} {tr}")
        _, jia = self.get("/api/stores/jia/availability")
        self.check(jia["on_shelf_count"] == 2 and jia["available_count"] == 2,
                   "甲店：D3 本就因许可不计可用，移出后可用数仍为 2",
                   f"甲店状态异常: {jia}")
        _, yi = self.get("/api/stores/yi/availability")
        self.check(yi["on_shelf_count"] == 2 and yi["available_count"] == 1 and
                   [(m["label_id"], m["permit_id"]) for m in yi["maintenance_labels"]]
                   == [("D3", "MT-DEMO-J6")],
                   "乙店：Y1 可用，随签而来的 D3/J6 仍不可用", f"乙店状态异常: {yi}")
        code, body = self.post("/api/stores/yi/min-available", {"min_available": 2})
        self.check(code == 409 and body["error"] == "FLOOR_EXCEEDS_AVAILABLE",
                   "乙店当前可用 1，下限设 2 被拒", f"乙店下限守卫异常: {code} {body}")
        code, _ = self.post("/api/stores/yi/min-available", {"min_available": 1})
        self.check(code == 200, "乙店下限设 1（恰等于可用）成功", "乙店下限设置失败")
        self.term("sync")
        self.term("start", "MT-DEMO-J6")
        self.term("complete", "MT-DEMO-J6")
        self.term("sync")
        _, yi = self.get("/api/stores/yi/availability")
        self.check(yi["available_count"] == 2 and yi["maintenance_count"] == 0,
                   "J6 完工解除后乙店可用恢复为 2（Y1+D3），下限达标",
                   f"乙店最终状态异常: {yi}")

    def step_decommission_and_hq_restart(self) -> None:
        self.section("门店清退：清除本店资料/释放挂牌，未解除许可继续有效；总部重启续办")
        # 丙店原有业务资料（清退应物理清除）
        self.post("/api/price-changes", {
            "change_id": "bing-PC-1", "store_id": "bing", "label_id": "G1",
            "price": 5, "change_ltime": {"counter": 2, "node": "store:bing"}})
        self.post("/api/confirmations", {
            "confirmation_id": "W-BING-1", "terminal_id": "TERM-BING-1",
            "store_id": "bing", "label_id": "G1", "price": 5,
            "change_id": "bing-PC-1",
            "write_ltime": {"counter": 3, "node": "term:bing"}})
        self.post("/api/claims", {"ticket_id": "T-BING-1", "store_id": "bing",
                                  "label_id": "G1", "claimed_price": 5})
        code, p = self.post("/api/permits",
                             {"permit_id": "MT-DEMO-B1", "label_id": "G1"})
        self.check(code == 200 and p["status"] == "ISSUED",
                   "丙店 G1 签发未解除许可 B1", f"签发失败: {p}")
        self.term("sync")  # 终端已收到 B1，但不执行
        code, dec = self.post("/api/decommissions", {"store_id": "bing"})
        self.check(code == 200 and dec["state"] == "COMPLETED",
                   "丙店清退完成（清理+字节校验通过；保留的许可事件不影响清退）",
                   f"清退失败: {code} {dec}")
        code, bp = self.get("/api/permits/MT-DEMO-B1")
        self.check(code == 200 and bp["status"] == "ISSUED",
                   "清退后许可 B1 仍可查询且未解除（许可跟着物理签继续有效）",
                   f"B1 查询异常: {code} {bp}")
        code, ds = self.get("/api/stores/bing")
        self.check(code == 200 and ds.get("state") == "COMPLETED",
                   "按门店编号仍可查到清退结果", f"清退记录查询异常: {ds}")
        code, tr = self.post("/api/labels/G1/assign", {"store_id": "yi",
                                                         "assignment_id": "asg-yi-G1"})
        self.check(code == 200 and tr["store_id"] == "yi",
                   "丙店释放的 G1 可挂牌到乙店", f"挂牌失败: {tr}")
        _, yi = self.get("/api/stores/yi/availability")
        self.check(yi["available_count"] == 2 and
                   any(m["permit_id"] == "MT-DEMO-B1" for m in yi["maintenance_labels"]),
                   "G1 带着 B1 到乙店仍不可用（乙店可用 2：Y1/D3）",
                   f"乙店状态异常: {yi}")
        # 总部重启
        self.restart_hq()
        _, bp = self.get("/api/permits/MT-DEMO-B1")
        self.check(bp["status"] == "ISSUED" and bp["current_store_id"] == "yi",
                   "总部重启后 B1 仍未解除且归属乙店（事件重放恢复）",
                   f"重启后 B1 异常: {bp}")
        _, yi = self.get("/api/stores/yi/availability")
        self.check(yi["available_count"] == 2 and yi["maintenance_count"] == 1,
                   "重启后乙店可用数/检修明细一致", f"重启后可用性异常: {yi}")
        # 终端侧也是新进程：离线开工+完工（终端库持久化），再补发
        r1 = self.term("--offline", "start", "MT-DEMO-B1")
        self.check(r1.get("ok") is True, "终端重启后对 B1 离线开工成功",
                   f"终端开工失败: {r1}")
        r2 = self.term("--offline", "complete", "MT-DEMO-B1")
        self.check(r2.get("ok") is True, "终端重启后离线完工成功",
                   f"终端完工失败: {r2}")
        s = self.term("sync")
        self.check([p["kind"] for p in s.get("pushed", [])] == ["START", "COMPLETE"],
                   "重连后补发 B1 开工/完工", f"补发异常: {s}")
        _, bp = self.get("/api/permits/MT-DEMO-B1")
        self.check(bp["status"] == "COMPLETED", "总部重启后续办 B1 完工并解除",
                   f"B1 最终状态 {bp['status']}")
        _, yi = self.get("/api/stores/yi/availability")
        self.check(yi["available_count"] == 3 and yi["maintenance_count"] == 0,
                   "乙店最终 3 块签全部可用", f"乙店最终状态异常: {yi}")

    def step_final_overview(self) -> None:
        self.section("总览：全部门店可用数量与许可状态")
        _, av = self.get("/api/availability")
        print("  门店可用数量：")
        for s in av["stores"]:
            print(f"    - {s['store_id']:<6} 下限={s['min_available']} "
                  f"在架={s['on_shelf_count']} 可用={s['available_count']} "
                  f"检修中={s['maintenance_count']} 达标={s['floor_satisfied']}")
        _, pl = self.get("/api/permits")
        print("  检修许可：")
        for p in pl["permits"]:
            print(f"    - {p['permit_id']:<16} 标签={p['label_id']:<4} "
                  f"现店={p['current_store_id']:<5} 状态={p['status']:<18} "
                  f"可用性={p['availability_effect']}")
        code, events = self.get("/api/events")
        permit_events = [e["type"] for e in events["events"]
                         if e["type"].startswith("Permit") or e["type"] == "MinAvailableSet"]
        self.say(f"事件日志中检修相关事件 {len(permit_events)} 条；"
                 f"总事件 {len(events['events'])} 条（均落 SQLite，重启可重放）")


def main() -> int:
    parser = argparse.ArgumentParser(description="检修许可端到端示例")
    parser.add_argument("--dir", default=None, help="运行目录（默认临时目录）")
    parser.add_argument("--port", type=int, default=0, help="总部端口（默认自动）")
    args = parser.parse_args()
    workdir = Path(args.dir) if args.dir else Path(
        tempfile.mkdtemp(prefix="esl-maint-demo-"))
    port = args.port or free_port()
    demo = Demo(workdir, port)
    return demo.run()


if __name__ == "__main__":
    raise SystemExit(main())
