"""纯标准库 HTTP API + 静态前端服务。

路由（全部 JSON 输入输出）：
  POST /api/stores                       登记门店        {store_id, name}
  POST /api/labels                       登记标签        {label_id, note}
  POST /api/labels/{id}/assign           挂牌            {store_id, assignment_id?, reported_ltime?}
  POST /api/labels/{id}/return           退回            {store_id?, reported_ltime?}
  POST /api/labels/{id}/transfer         调拨            {to_store_id, assignment_id?, reported_ltime?}
  POST /api/price-changes                创建改价单      {change_id, store_id, label_id, price|price_cents, change_ltime?}
  POST /api/confirmations                写入确认(补票)  {confirmation_id, terminal_id, store_id, label_id,
                                                        price|price_cents, write_ltime, change_id?, change_ltime?, terminal_seq?}
  POST /api/corrections                  纠正展示批      {correction_id, interval_id, action, replacement_price?, reason}
  POST /api/claims                       登记消费者凭据  {ticket_id, store_id, label_id, claimed_price|claimed_price_cents, seen_ltime?}
  GET  /api/labels/{id}/current?store_id= 当前在架价（confirmed 与 pending 分列）
  GET  /api/labels/{id}/history?store_id=  已核对的历史显示区间
  GET  /api/labels/{id}/changes            全部改价单（含 REJECTED）
  GET  /api/labels/{id}/claim-basis?store_id= 理赔依据
  GET  /api/claims/{ticket_id}             查询消费者凭据（重启后仍可查）
  POST /api/payments                       凭有效理赔登记待付款项
                                           {payment_id?, store_id, claim_id, amount|amount_cents}
  GET  /api/payments?store_id=             列出付款（清退后仍可查）
  GET  /api/claims/payment?claim_id=       按原凭据查付款（清退前有效）
  GET  /api/payments/{payment_id}          查询付款（清退后仍可查）
  POST /api/payments/{payment_id}/settle   登记结清（只改状态）
  POST /api/decommissions                  受理门店清退 {store_id}（冻结 -> 清理 -> 完成）
  GET  /api/decommissions/{store_id}       查询清退结果与保留的付款单
                                           （别名：GET /api/stores/{id}/decommission）
  POST /api/stores/{id}/min-available     设置门店最少可用价签数 {min_available}（默认 0）
  GET  /api/stores/{id}/availability      门店可用数量与检修明细
  GET  /api/availability                   全部门店的可用数量/下限
  POST /api/permits                        签发检修许可 {permit_id?, label_id, terminal_id?}
  POST /api/permits/{id}/revoke           总部请求撤销未开工许可 {revoke_id?}
  GET  /api/permits?label_id=&store_id=&status=  检修许可列表
  GET  /api/permits/{id}                   检修许可详情（含各次回报）
  GET  /api/labels/{id}/permits            某物理签的全部检修许可
  POST /api/shipments                      登记运单（整批签离架进入在途）
                                           {shipment_id?, from_store_id, to_store_id,
                                            label_ids, carrier_id?, registered_at?}
  GET  /api/shipments?store_id=&status=    运单列表（含每块签的去向与待交接方）
  GET  /api/shipments/{sid}                运单详情（逐签：已接收/待退回/还缺哪一方）
  POST /api/shipments/{sid}/labels/{lid}/carrier-delivery
                                           承运人登记已交给收货方 {direction?, counterparty?, record_id?}
  POST /api/shipments/{sid}/labels/{lid}/receive
                                           收货店接受/拒收 {decision: ACCEPT|REJECT, record_id?}
  POST /api/shipments/{sid}/labels/{lid}/return
                                           退回交接确认 {party: CARRIER|SENDER|WAREHOUSE, record_id?}
  GET  /api/labels/{id}/shipment           某物理签当前运输交割状态
  POST /api/warehouse                      指定/创建总部仓库 {store_id?, name?}
  GET  /api/warehouse                      总部仓库
  GET  /api/terminal/{tid}/sync           维修终端拉取许可与撤销请求
  POST /api/terminal/{tid}/reports        终端回报（单条或 {reports:[...]}）
  GET  /api/events                         事件日志
  GET  /api/state                          全量投影快照（含 shipments / warehouse）
  POST /api/admin/reset                    清空（仅演示用）
  GET  /                                   演示前端
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .domain import DomainError, ESLService, yuan_to_cents

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _price_cents(body: dict, *names) -> int:
    """从请求体解析价格：price（元，数字）或 price_cents（分，整数）。"""
    for name in names:
        if name.endswith("_cents") and name in body and body[name] is not None:
            return int(body[name])
    for name in names:
        if not name.endswith("_cents") and name in body and body[name] is not None:
            return yuan_to_cents(body[name])
    raise DomainError("MISSING_PRICE", f"缺少价格字段（{'/'.join(names)}）")


def _floor_value(body: dict) -> int:
    """解析最少可用价签数：接受整数、整数值浮点或数字字符串。"""
    value = body.get("min_available")
    if value is None:
        raise DomainError("MISSING_FIELD", "缺少字段 min_available")
    if isinstance(value, bool):
        raise DomainError("BAD_FLOOR", "min_available 必须是非负整数")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            f = float(value)
        except ValueError:
            raise DomainError("BAD_FLOOR", f"非法下限值: {value!r}")
        if f.is_integer():
            return int(f)
    raise DomainError("BAD_FLOOR", "min_available 必须是非负整数")


class Api:
    """把 HTTP 层与领域服务解耦，便于测试。"""

    def __init__(self, service: ESLService):
        self.service = service
        self.lock = threading.Lock()

    # ---------------- 命令 ----------------
    def post(self, path: str, body: dict):
        with self.lock:
            return self._post(path, body or {})

    def _post(self, path: str, body: dict):
        s = self.service
        if path == "/api/stores":
            return s.register_store(_req(body, "store_id"), body.get("name", ""))
        if path == "/api/labels":
            return s.register_label(_req(body, "label_id"), body.get("note", ""))
        m = re.fullmatch(r"/api/labels/([^/]+)/(assign|return|transfer)", path)
        if m:
            label_id, action = m.group(1), m.group(2)
            if action == "assign":
                return s.assign_label(label_id, _req(body, "store_id"),
                                      assignment_id=body.get("assignment_id"),
                                      reported_ltime=body.get("reported_ltime"))
            if action == "return":
                return s.return_label(label_id, store_id=body.get("store_id"),
                                      reported_ltime=body.get("reported_ltime"))
            return s.transfer_label(label_id, _req(body, "to_store_id"),
                                    assignment_id=body.get("assignment_id"),
                                    reported_ltime=body.get("reported_ltime"))
        if path == "/api/price-changes":
            change = s.create_price_change(
                _req(body, "change_id"), _req(body, "store_id"),
                _req(body, "label_id"),
                _price_cents(body, "price", "price_cents"),
                change_ltime=body.get("change_ltime"),
            )
            return change
        if path == "/api/confirmations":
            return s.confirm_write(
                _req(body, "confirmation_id"), _req(body, "terminal_id"),
                _req(body, "store_id"), _req(body, "label_id"),
                _price_cents(body, "price", "price_cents"),
                _req(body, "write_ltime"),
                change_id=body.get("change_id"),
                change_ltime=body.get("change_ltime"),
                terminal_seq=body.get("terminal_seq"),
            )
        if path == "/api/corrections":
            replacement = None
            if body.get("replacement_price") is not None:
                replacement = yuan_to_cents(body["replacement_price"])
            elif body.get("replacement_price_cents") is not None:
                replacement = int(body["replacement_price_cents"])
            return s.correct_interval(
                _req(body, "correction_id"), _req(body, "interval_id"),
                action=body.get("action", "VOID"),
                replacement_price_cents=replacement,
                reason=body.get("reason", ""),
            )
        if path == "/api/claims":
            return s.file_claim(
                _req(body, "ticket_id"), _req(body, "store_id"),
                _req(body, "label_id"),
                _price_cents(body, "claimed_price", "claimed_price_cents"),
                seen_ltime=body.get("seen_ltime"),
            )
        if path == "/api/payments":
            payment_id = body.get("payment_id")
            if not payment_id:
                # 总部给出付款编号：先由时钟取一个确定性前缀，再落库防冲突。
                payment_id = s.new_payment_id()
            return s.register_payment(
                payment_id, _req(body, "store_id"),
                _req(body, "claim_id") if body.get("claim_id") else
                _req(body, "ticket_id"),
                _price_cents(body, "amount", "amount_cents"))
        m = re.fullmatch(r"/api/payments/([^/]+)/settle", path)
        if m:
            return s.settle_payment(m.group(1))
        if path == "/api/decommissions":
            return s.decommission_store(_req(body, "store_id"))
        if path == "/api/stores/decommission":
            return s.decommission_store(_req(body, "store_id"))
        m = re.fullmatch(r"/api/stores/([^/]+)/decommission", path)
        if m:
            return s.decommission_store(m.group(1))
        if path == "/api/shipments":
            return s.register_shipment(
                body.get("shipment_id") or body.get("waybill_id"),
                _req(body, "from_store_id"), _req(body, "to_store_id"),
                body.get("label_ids") if body.get("label_ids") is not None
                else body.get("labels"),
                carrier_id=body.get("carrier_id"),
                registered_at=body.get("registered_at"),
            )
        m = re.fullmatch(
            r"/api/shipments/([^/]+)/labels/([^/]+)/(carrier-delivery|receive|return)",
            path)
        if m:
            sid, lid, action = m.groups()
            if action == "carrier-delivery":
                return s.carrier_deliver(
                    sid, lid, direction=body.get("direction"),
                    counterparty=body.get("counterparty"),
                    record_id=body.get("record_id") or body.get("message_id"))
            if action == "receive":
                return s.receiver_decide(
                    sid, lid, _req(body, "decision"),
                    record_id=body.get("record_id") or body.get("message_id"))
            return s.confirm_return(
                sid, lid, _req(body, "party"),
                counterparty=body.get("counterparty"),
                record_id=body.get("record_id") or body.get("message_id"))
        if path == "/api/warehouse":
            return s.register_warehouse(body.get("store_id"), body.get("name", "总部仓库"))
        m = re.fullmatch(r"/api/stores/([^/]+)/min-available", path)
        if m:
            return s.set_min_available(m.group(1), _floor_value(body))
        if path == "/api/permits":
            return s.issue_permit(
                _req(body, "label_id"),
                permit_id=body.get("permit_id"),
                terminal_id=body.get("terminal_id"),
            )
        m = re.fullmatch(r"/api/permits/([^/]+)/revoke", path)
        if m:
            return s.request_permit_revoke(m.group(1),
                                           revoke_id=body.get("revoke_id"))
        m = re.fullmatch(r"/api/terminal/([^/]+)/reports", path)
        if m:
            reports = body.get("reports")
            if reports is None:
                reports = [body]  # 单条回报
            return s.receive_terminal_reports(m.group(1), reports)
        if path == "/api/admin/reset":
            s.event_store.reset()
            fresh = type(s)(s.event_store, node_id=s.node_id)
            self.service = fresh
            return {"reset": True}
        raise DomainError("NOT_FOUND", f"未知路由 POST {path}")

    # ---------------- 查询 ----------------
    def get(self, path: str, query: dict):
        # 领域服务自身也串行化命令；这里的锁额外保证 reset 期间不换服务实例。
        with self.lock:
            return self._get(path, query)

    def _get(self, path: str, query: dict):
        s = self.service
        store_id = query.get("store_id", [None])[0]
        m = re.fullmatch(
            r"/api/labels/([^/]+)/(current|history|changes|claim-basis|permits)",
            path)
        if m:
            label_id, what = m.group(1), m.group(2)
            if what == "current":
                return s.get_current(label_id, store_id=store_id)
            if what == "history":
                return s.get_history(label_id, store_id=store_id)
            if what == "changes":
                return {"label_id": label_id, "changes": s.list_changes(label_id)}
            if what == "permits":
                return {"label_id": label_id, "permits": s.list_label_permits(label_id)}
            if not store_id:
                raise DomainError("MISSING_STORE", "claim-basis 需要 store_id 参数")
            return s.get_claim_basis(label_id, store_id)
        if path == "/api/availability":
            return {"stores": s.list_availability()}
        m = re.fullmatch(r"/api/stores/([^/]+)/availability", path)
        if m:
            return s.get_store_availability(m.group(1))
        if path == "/api/permits":
            return {"permits": s.list_permits(
                label_id=query.get("label_id", [None])[0],
                store_id=store_id,
                status=query.get("status", [None])[0],
                terminal_id=query.get("terminal_id", [None])[0])}
        m = re.fullmatch(r"/api/permits/([^/]+)", path)
        if m:
            return s.get_permit(m.group(1))
        if path == "/api/shipments":
            return {"shipments": s.list_shipments(
                store_id=store_id, status=query.get("status", [None])[0])}
        m = re.fullmatch(r"/api/shipments/([^/]+)", path)
        if m:
            return s.get_shipment(m.group(1))
        if path == "/api/warehouse":
            return s.get_warehouse()
        m = re.fullmatch(r"/api/labels/([^/]+)/shipment", path)
        if m:
            return s.get_label_shipment_status(m.group(1))
        m = re.fullmatch(r"/api/terminal/([^/]+)/sync", path)
        if m:
            return s.terminal_sync(m.group(1))
        if path == "/api/claims/payment":
            claim_id = query.get("claim_id", [None])[0]
            if not claim_id:
                raise DomainError("MISSING_FIELD", "缺少 claim_id 参数")
            return s.payment_for_claim(claim_id)
        m = re.fullmatch(r"/api/claims/([^/]+)", path)
        if m:
            return s.get_claim(m.group(1))
        if path == "/api/payments":
            sid = query.get("store_id", [None])[0]
            return {"payments": s.list_payments(sid)}
        m = re.fullmatch(r"/api/payments/([^/]+)", path)
        if m:
            return s.get_payment(m.group(1))
        m = re.fullmatch(r"/api/decommissions/([^/]+)", path)
        if m:
            return s.get_decommission(m.group(1))
        m = re.fullmatch(r"/api/stores/([^/]+)/decommission", path)
        if m:
            return s.get_decommission(m.group(1))
        m = re.fullmatch(r"/api/stores/([^/]+)", path)
        if m:
            return s.get_store(m.group(1))
        if path == "/api/events":
            return {"events": s.event_store.load_all()}
        if path == "/api/state":
            return s.snapshot()
        raise DomainError("NOT_FOUND", f"未知路由 GET {path}")


def _req(body: dict, key: str):
    value = body.get(key)
    if value is None or value == "":
        raise DomainError("MISSING_FIELD", f"缺少字段 {key}")
    return value


class Handler(BaseHTTPRequestHandler):
    api: Api = None  # 由 make_server 注入

    # ---- 工具 ----
    def _send_json(self, code: int, obj):
        data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_static(self, path: Path, content_type: str):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise DomainError("BAD_JSON", "请求体不是合法 JSON")

    def _handle(self, method: str):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if method == "GET" and path == "/":
                return self._send_static(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            if method == "GET" and path == "/app.js":
                return self._send_static(STATIC_DIR / "app.js", "application/javascript; charset=utf-8")
            if method == "POST":
                result = self.api.post(path, self._read_body())
                return self._send_json(200, _jsonable(result))
            if method == "GET":
                query = urllib.parse.parse_qs(parsed.query)
                result = self.api.get(path, query)
                return self._send_json(200, _jsonable(result))
            raise DomainError("METHOD_NOT_ALLOWED", method)
        except DomainError as e:
            code = 404 if e.code in ("NOT_FOUND", "UNKNOWN_TICKET",
                                     "UNKNOWN_CLAIM", "UNKNOWN_PAYMENT",
                                     "UNKNOWN_DECOMMISSION", "UNKNOWN_PERMIT",
                                     "UNKNOWN_SHIPMENT", "UNKNOWN_SHIPMENT_LABEL") else 409
            self._send_json(code, {"error": e.code, "message": e.message})
        except Exception as e:  # noqa: BLE001 - 兜底，返回 500 而不中断服务
            self._send_json(500, {"error": "INTERNAL", "message": str(e)})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def log_message(self, fmt, *args):  # 静音访问日志
        pass


def _jsonable(obj):
    from .clock import LTime
    if isinstance(obj, LTime):
        return obj.to_dict()
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def make_server(service: ESLService, host: str = "127.0.0.1", port: int = 8080):
    api = Api(service)
    handler = type("BoundHandler", (Handler,), {"api": api})
    return ThreadingHTTPServer((host, port), handler)
