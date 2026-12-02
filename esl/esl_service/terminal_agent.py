"""独立维修终端模拟端（纯 Python 标准库，可单独运行）。

职责
====
- 从总部 ``GET /api/terminal/{tid}/sync`` 拉取发给本终端的检修许可与撤销请求；
- 与总部断开时仍可在本地执行已收到的许可：``start`` / ``complete``，
  每次动作写入终端自己的 SQLite（动作日志 + 发件箱），进程重启后状态不丢；
- 恢复连接后 ``sync`` 把发件箱中的回报按原 message_id 补发（总部按
  message_id 幂等去重，重送不会重复生效）；
- 处理总部撤销请求时，以**终端本地动作日志的实际先后**为准：
  本地已先开工 -> 回 ``REVOKE_DENIED``（已开工要等完工）；
  尚未开工 -> 本地置 ``VOIDED`` 并回 ``REVOKE_ACK``（作废后即使许可被
  重新下发，``start`` 也会被本地拒绝）。

用法（在 esl/ 目录下）::

    python3 esl_service/terminal_agent.py --db term.db sync
    python3 esl_service/terminal_agent.py --db term.db start MT-1
    python3 esl_service/terminal_agent.py --db term.db --offline start MT-1
    python3 esl_service/terminal_agent.py --db term.db complete MT-1
    python3 esl_service/terminal_agent.py --db term.db sync      # 重连发件箱
    python3 esl_service/terminal_agent.py --db term.db status

所有命令向 stdout 输出 JSON；连接失败时命令仍安全返回（消息保留在本地发件箱）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):  # 直接以脚本方式运行：把项目根目录加入 sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from esl_service.clock import LamportClock  # noqa: E402
else:
    from .clock import LamportClock  # noqa: E402

TERMINAL_RECEIVED = "RECEIVED"
TERMINAL_STARTED = "STARTED"
TERMINAL_COMPLETED = "COMPLETED"
TERMINAL_VOIDED = "VOIDED"

DEFAULT_TERMINAL_ID = "TERM-MAINT-1"
DEFAULT_URL = "http://127.0.0.1:8080"


class AgentError(Exception):
    """终端本地业务错误（如对未收到/已作废许可开工）。"""


class AgentConnectionError(AgentError):
    """无法连接总部（离线）。"""


class AgentRemoteError(AgentError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TerminalAgent:
    """单维修终端：本地 SQLite 状态机 + 发件箱 + 极简 HTTP 客户端。"""

    def __init__(self, db_path: str, base_url: str = DEFAULT_URL,
                 terminal_id: str = DEFAULT_TERMINAL_ID, online: bool = True):
        self.db_path = db_path
        self.base_url = base_url.rstrip("/")
        self.terminal_id = terminal_id
        self.online = online
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS local_permits (
                    permit_id            TEXT PRIMARY KEY,
                    label_id             TEXT NOT NULL,
                    hq_status            TEXT,
                    revoke_id            TEXT,
                    revoke_outstanding   INTEGER NOT NULL DEFAULT 0,
                    revoke_processed_id  TEXT,
                    local_state          TEXT NOT NULL,
                    updated_at           TEXT
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id   TEXT NOT NULL UNIQUE,
                    permit_id    TEXT NOT NULL,
                    kind         TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    sent         INTEGER NOT NULL DEFAULT 0,
                    created_at   TEXT
                );
                CREATE TABLE IF NOT EXISTS action_log (
                    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
                    permit_id  TEXT,
                    action     TEXT NOT NULL,
                    message_id TEXT,
                    at         TEXT
                );
                CREATE TABLE IF NOT EXISTS kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """)
        self.clock = LamportClock(f"term:{terminal_id}",
                                  counter=int(self._kv_get("clock_counter", 0)))

    # ------------------------------------------------------------------
    # 本地持久化基础
    # ------------------------------------------------------------------
    def _kv_get(self, key: str, default=None):
        row = self._conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(row["v"]) if row else default

    def _kv_set(self, key: str, value) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, json.dumps(value)))

    def _tick_clock(self) -> dict:
        t = self.clock.tick().to_dict()
        self._kv_set("clock_counter", self.clock.counter)
        return t

    def _log_action(self, permit_id: str | None, action: str,
                     message_id: str | None = None) -> int:
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO action_log(permit_id,action,message_id,at)"
                " VALUES(?,?,?,?)",
                (permit_id, action, message_id, _now()))
        return int(cur.lastrowid)

    def _enqueue(self, permit_id: str, kind: str, report: dict) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO outbox(message_id,permit_id,kind,"
                "payload_json,sent,created_at) VALUES(?,?,?,?,0,?)",
                (report["message_id"], permit_id, kind,
                 json.dumps(report, ensure_ascii=False, sort_keys=True), _now()))

    def _get_permit_row(self, permit_id: str):
        return self._conn.execute(
            "SELECT * FROM local_permits WHERE permit_id=?", (permit_id,)).fetchone()

    def _set_local_state(self, permit_id: str, state: str,
                         revoke_processed_id: str | None = None) -> None:
        with self._conn:
            if revoke_processed_id is None:
                self._conn.execute(
                    "UPDATE local_permits SET local_state=?, updated_at=? "
                    "WHERE permit_id=?", (state, _now(), permit_id))
            else:
                self._conn.execute(
                    "UPDATE local_permits SET local_state=?, "
                    "revoke_processed_id=?, updated_at=? WHERE permit_id=?",
                    (state, revoke_processed_id, _now(), permit_id))

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _http_request(self, method: str, path: str, body: dict | None = None):
        url = f"{self.base_url}{path}"
        data = (json.dumps(body, ensure_ascii=False).encode("utf-8")
                if body is not None else None)
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8"))
            except Exception:
                err = {"error": "HTTP_ERROR", "message": str(e)}
            raise AgentRemoteError(e.code, err.get("error", "HTTP_ERROR"),
                                   err.get("message", str(e)))
        except (urllib.error.URLError, OSError) as e:
            raise AgentConnectionError(f"无法连接总部 {url}: {e}")

    def _post_report(self, report: dict) -> dict:
        _, resp = self._http_request(
            "POST", f"/api/terminal/{self.terminal_id}/reports", report)
        results = resp.get("results") or []
        if not results:
            raise AgentRemoteError(500, "BAD_RESPONSE", "总部未返回回报处理结果")
        return results[0]

    def _pull_permits(self) -> list:
        _, resp = self._http_request(
            "GET", f"/api/terminal/{self.terminal_id}/sync")
        return resp.get("permits", [])

    # ------------------------------------------------------------------
    # 终端动作（离线可用；先落本地状态与发件箱）
    # ------------------------------------------------------------------
    def start(self, permit_id: str) -> dict:
        row = self._get_permit_row(permit_id)
        if row is None:
            raise AgentError(
                f"终端本地没有许可 {permit_id}：请先在联网时执行 sync 拉取许可")
        state = row["local_state"]
        if state == TERMINAL_VOIDED:
            self._log_action(permit_id, "START_REFUSED_VOIDED")
            return {"permit_id": permit_id, "ok": False,
                    "reason": "LOCAL_VOIDED",
                    "message": f"许可 {permit_id} 已作废，终端拒绝开工"
                               "（旧许可即使重新下发也不能开工）"}
        if state == TERMINAL_STARTED:
            return {"permit_id": permit_id, "ok": True, "duplicate": True,
                    "local_state": state,
                    "message": f"许可 {permit_id} 已开工，开工回报已在发件箱"}
        if state == TERMINAL_COMPLETED:
            return {"permit_id": permit_id, "ok": True, "duplicate": True,
                    "local_state": state,
                    "message": f"许可 {permit_id} 已完工"}
        seq = self._log_action(permit_id, "START")
        report = {
            "message_id": f"MSG-{permit_id}-START",
            "permit_id": permit_id,
            "kind": "START",
            "terminal_id": self.terminal_id,
            "terminal_seq": seq,
            "local_ltime": self._tick_clock(),
            "occurred_at": _now(),
        }
        self._enqueue(permit_id, "START", report)
        self._set_local_state(permit_id, TERMINAL_STARTED)
        return {"permit_id": permit_id, "ok": True, "local_state": TERMINAL_STARTED,
                "message_id": report["message_id"], "terminal_seq": seq,
                "message": f"许可 {permit_id} 已在本地开始检修（可离线），"
                           "开工回报已排队，恢复连接后补发"}

    def complete(self, permit_id: str) -> dict:
        row = self._get_permit_row(permit_id)
        if row is None:
            raise AgentError(
                f"终端本地没有许可 {permit_id}：请先在联网时执行 sync 拉取许可")
        state = row["local_state"]
        if state == TERMINAL_VOIDED:
            return {"permit_id": permit_id, "ok": False,
                    "reason": "LOCAL_VOIDED",
                    "message": f"许可 {permit_id} 已作废，不能登记完工"}
        if state == TERMINAL_COMPLETED:
            return {"permit_id": permit_id, "ok": True, "duplicate": True,
                    "local_state": state,
                    "message": f"许可 {permit_id} 已完工，完工回报已在发件箱"}
        if state != TERMINAL_STARTED:
            raise AgentError(
                f"许可 {permit_id} 本地状态为 {state}，必须先 start 才能 complete")
        seq = self._log_action(permit_id, "COMPLETE")
        report = {
            "message_id": f"MSG-{permit_id}-COMPLETE",
            "permit_id": permit_id,
            "kind": "COMPLETE",
            "terminal_id": self.terminal_id,
            "terminal_seq": seq,
            "local_ltime": self._tick_clock(),
            "occurred_at": _now(),
        }
        self._enqueue(permit_id, "COMPLETE", report)
        self._set_local_state(permit_id, TERMINAL_COMPLETED)
        return {"permit_id": permit_id, "ok": True,
                "local_state": TERMINAL_COMPLETED,
                "message_id": report["message_id"], "terminal_seq": seq,
                "message": f"许可 {permit_id} 已在本地完工（可离线），"
                           "完工回报已排队，恢复连接后补发"}

    # ------------------------------------------------------------------
    # 同步：补发 -> 拉取 -> 裁定撤销 -> 补发裁定
    # ------------------------------------------------------------------
    def sync(self) -> dict:
        if not self.online:
            pending = self._outbox_pending()
            return {"connected": False, "offline": True,
                    "outbox_pending": len(pending),
                    "pending_messages": [r["message_id"] for r in pending],
                    "message": "离线模式：不访问总部；本地动作与发件箱已持久化"}
        summary = {"connected": True, "pushed": [], "pulled": 0,
                   "revoke_verdicts": [], "outbox_pending": 0}
        # 1) 先补发本地发件箱（含离线开工/完工），保证总部先看到实际动作
        summary["pushed"].extend(self._flush_outbox())
        # 2) 拉取总部许可与尚未裁定的撤销请求
        try:
            _, resp = self._http_request(
                "GET", f"/api/terminal/{self.terminal_id}/sync")
        except AgentConnectionError as e:
            summary["connected"] = False
            summary["error"] = str(e)
            summary["outbox_pending"] = len(self._outbox_pending())
            return summary
        permits = resp.get("permits", [])
        revoke_requests = resp.get("revoke_requests", [])
        summary["pulled"] = len(permits)
        for p in permits:
            self._upsert_remote_permit(p)
        # 3) 以本地动作先后裁定每一个未处理的撤销请求
        summary["revoke_verdicts"].extend(self._process_revocations(revoke_requests))
        # 4) 补发撤销裁定
        summary["pushed"].extend(self._flush_outbox())
        summary["outbox_pending"] = len(self._outbox_pending())
        return summary

    def _flush_outbox(self) -> list:
        pushed = []
        rows = self._conn.execute(
            "SELECT * FROM outbox WHERE sent=0 ORDER BY id").fetchall()
        for row in rows:
            report = json.loads(row["payload_json"])
            try:
                result = self._post_report(report)
            except AgentConnectionError as e:
                # 断网：保留未发送，下次 sync（或重启后）原样重发同一 message_id
                return pushed
            if result.get("accepted"):
                with self._conn:
                    self._conn.execute(
                        "UPDATE outbox SET sent=1 WHERE id=?", (row["id"],))
                pushed.append({"message_id": row["message_id"],
                              "kind": row["kind"],
                              "duplicate": bool(result.get("duplicate"))})
            else:
                # 总部业务拒绝（如编号冲突）：保留消息并把错误抛出，避免静默丢事实
                raise AgentRemoteError(
                    409, result.get("error", "REPORT_REJECTED"),
                    result.get("message", "回报被总部拒绝"))
        return pushed

    def _outbox_pending(self) -> list:
        return [dict(r) for r in self._conn.execute(
            "SELECT message_id, permit_id, kind FROM outbox WHERE sent=0 "
            "ORDER BY id").fetchall()]

    def _upsert_remote_permit(self, p: dict) -> None:
        pid = p["permit_id"]
        outstanding = 1 if p.get("revoke_pending") else 0
        row = self._get_permit_row(pid)
        if row is None:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO local_permits(permit_id,label_id,hq_status,"
                    "revoke_id,revoke_outstanding,revoke_processed_id,"
                    "local_state,updated_at) VALUES(?,?,?,?,?,NULL,?,?)",
                    (pid, p["label_id"], p.get("status"), p.get("revoke_id"),
                     outstanding, TERMINAL_RECEIVED, _now()))
        else:
            # 只更新总部侧字段；local_state 与已处理撤销号由终端本地权威持有，
            # 重新下发旧许可不能把 VOIDED/STARTED 冲掉。
            with self._conn:
                self._conn.execute(
                    "UPDATE local_permits SET label_id=?, hq_status=?, "
                    "revoke_id=?, revoke_outstanding=?, updated_at=? "
                    "WHERE permit_id=?",
                    (p["label_id"], p.get("status"), p.get("revoke_id"),
                     outstanding, _now(), pid))

    def _process_revocations(self, revoke_requests: list) -> list:
        """对总部投递的每个未裁定撤销请求，按终端本地动作先后作出裁定。"""
        verdicts = []
        for req in revoke_requests:
            rid = req.get("revoke_id")
            pid = req.get("permit_id")
            if not pid or not rid:
                continue
            row = self._get_permit_row(pid)
            if row is None:
                # 许可快照应已先 upsert；防御性跳过（下次 sync 重试）。
                continue
            if row["revoke_processed_id"] == rid:
                continue
            if row["local_state"] in (TERMINAL_STARTED, TERMINAL_COMPLETED):
                # 撤销到达前终端已实际开工（甚至完工）-> 开工在先，撤销无效。
                seq = self._log_action(pid, "REVOKE_DENIED")
                report = {
                    "message_id": f"MSG-{pid}-REVOKE-DENIED-{rid}",
                    "permit_id": pid,
                    "kind": "REVOKE_DENIED",
                    "terminal_id": self.terminal_id,
                    "terminal_seq": seq,
                    "local_ltime": self._tick_clock(),
                    "occurred_at": _now(),
                    "revoke_id": rid,
                }
                self._enqueue(pid, "REVOKE_DENIED", report)
                self._set_local_state(pid, row["local_state"],
                                      revoke_processed_id=rid)
                verdicts.append({"permit_id": pid, "verdict": "DENIED",
                                 "message_id": report["message_id"],
                                 "reason": "STARTED_BEFORE_REVOKE"})
            else:
                # 尚未开工（RECEIVED）：撤销成立，本地作废且此后拒绝开工。
                seq = self._log_action(pid, "VOID")
                report = {
                    "message_id": f"MSG-{pid}-REVOKE-ACK-{rid}",
                    "permit_id": pid,
                    "kind": "REVOKE_ACK",
                    "terminal_id": self.terminal_id,
                    "terminal_seq": seq,
                    "local_ltime": self._tick_clock(),
                    "occurred_at": _now(),
                    "revoke_id": rid,
                }
                self._enqueue(pid, "REVOKE_ACK", report)
                self._set_local_state(pid, TERMINAL_VOIDED,
                                      revoke_processed_id=rid)
                verdicts.append({"permit_id": pid, "verdict": "ACK_VOIDED",
                                 "message_id": report["message_id"],
                                 "reason": "NOT_STARTED_BEFORE_REVOKE"})
        return verdicts

    def status(self) -> dict:
        permits = [dict(r) for r in self._conn.execute(
            "SELECT permit_id,label_id,hq_status,revoke_id,"
            "revoke_outstanding,revoke_processed_id,local_state "
            "FROM local_permits ORDER BY permit_id").fetchall()]
        actions = [dict(r) for r in self._conn.execute(
            "SELECT seq,permit_id,action,message_id,at FROM action_log "
            "ORDER BY seq DESC LIMIT 20").fetchall()]
        return {"terminal_id": self.terminal_id, "db": self.db_path,
                "online": self.online, "permits": permits,
                "outbox_pending": self._outbox_pending(),
                "recent_actions": actions}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="电子价签检修许可 · 独立维修终端模拟端（SQLite 本地状态 + 发件箱）")
    parser.add_argument("--db", default=os.environ.get("TERMINAL_DB", "terminal.db"),
                        help="终端本地 SQLite 文件（默认 terminal.db）")
    parser.add_argument("--url", default=os.environ.get("HQ_URL", DEFAULT_URL),
                        help="总部服务地址（默认 http://127.0.0.1:8080）")
    parser.add_argument("--terminal-id",
                        default=os.environ.get("TERMINAL_ID", DEFAULT_TERMINAL_ID))
    parser.add_argument("--offline", action="store_true",
                        help="离线模式：不访问总部（动作照常持久化，消息排队）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync", help="补发发件箱、拉取许可、处理撤销请求")
    p_start = sub.add_parser("start", help="对已收到的许可离线/在线登记开工")
    p_start.add_argument("permit_id")
    p_complete = sub.add_parser("complete", help="登记检修完工")
    p_complete.add_argument("permit_id")
    sub.add_parser("status", help="查看终端本地许可与发件箱")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    agent = TerminalAgent(args.db, base_url=args.url,
                          terminal_id=args.terminal_id, online=not args.offline)
    try:
        if args.command == "sync":
            result = agent.sync()
        elif args.command == "start":
            result = agent.start(args.permit_id)
        elif args.command == "complete":
            result = agent.complete(args.permit_id)
        else:  # status
            result = agent.status()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok", True) is not False else 2
    except AgentError as e:
        print(json.dumps({"error": getattr(e, "code", "AGENT_ERROR"),
                          "message": str(e)}, ensure_ascii=False, indent=2),
              file=sys.stderr)
        return 1
    finally:
        agent.close()


if __name__ == "__main__":
    raise SystemExit(main())
