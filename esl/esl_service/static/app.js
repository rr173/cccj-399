/* 演示前端：确定性模拟终端 + Lamport 逻辑时钟。
 * 同样的操作序列产生完全相同的消息（终端号固定、序号递增、时钟确定）。
 */
"use strict";

// ---------- 确定性逻辑时钟 ----------
class Lamport {
  constructor(node) { this.node = node; this.c = 0; }
  tick() { this.c += 1; return { counter: this.c, node: this.node }; }
  observe(t) { if (t) this.c = Math.max(this.c, t.counter); }
  now() { return { counter: this.c, node: this.node }; }
}

// ---------- 确定性模拟手持终端 ----------
class SimTerminal {
  constructor(terminalId, storeId, clock) {
    this.terminalId = terminalId;
    this.storeId = storeId;
    this.clock = clock;
    this.seq = 0;
  }
  // 店员用手持机把改价写入在架标签，生成确认消息（可先不发送 = 凭据迟到）
  write(labelId, change) {
    if (change.change_ltime) this.clock.observe(change.change_ltime);
    this.seq += 1;
    return {
      confirmation_id: `${this.terminalId}-W${String(this.seq).padStart(4, "0")}`,
      terminal_id: this.terminalId,
      terminal_seq: this.seq,
      store_id: this.storeId,
      label_id: labelId,
      change_id: change.change_id,
      price: change.price,
      write_ltime: this.clock.tick(),
      change_ltime: change.change_ltime || null,
    };
  }
}

// ---------- 门店本地节点：可离线开改价单 ----------
class StoreNode {
  constructor(storeId) {
    this.storeId = storeId;
    this.clock = new Lamport("store:" + storeId);
    this.seq = 0;
  }
  newChange(labelId, price) {
    this.seq += 1;
    return {
      change_id: `${this.storeId}-PC-${String(this.seq).padStart(4, "0")}`,
      store_id: this.storeId,
      label_id: labelId,
      price: price,
      change_ltime: this.clock.tick(),
    };
  }
}

// ---------- HTTP ----------
async function api(method, path, body) {
  const resp = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(`${data.error}: ${data.message}`);
  return data;
}

// ---------- UI 工具 ----------
const $ = (id) => document.getElementById(id);
const fmtYuan = (cents) => (cents / 100).toFixed(2) + " 元";
const fmtLt = (t) => (t ? `${t.counter}@${t.node}` : "—");

function logStep(msg) {
  const el = $("scenario-log");
  el.innerHTML += `<div class="step">▸ ${msg}</div>`;
  el.scrollTop = el.scrollHeight;
}
function logLine(msg, cls) {
  const el = $("scenario-log");
  el.innerHTML += `<div class="${cls || ""}">&nbsp;&nbsp;${msg}</div>`;
  el.scrollTop = el.scrollHeight;
}
function show(targetId, obj) {
  $(targetId).textContent = JSON.stringify(obj, null, 2);
}

function pill(status) {
  return `<span class="pill ${status}">${status}</span>`;
}

async function refreshIntervals() {
  try {
    const label = $("q-label").value || "ESL-1";
    const hist = await api("GET", `/api/labels/${encodeURIComponent(label)}/history`);
    if (!hist.intervals.length) {
      $("intervals-table").innerHTML = '<span class="muted">（暂无已核对的显示区间）</span>';
      return;
    }
    let html = "<table><tr><th>区间</th><th>门店</th><th>价格</th><th>开始</th><th>结束</th><th>状态</th></tr>";
    for (const iv of hist.intervals) {
      html += `<tr><td>${iv.interval_id}</td><td>${iv.store_id}</td>` +
        `<td>${fmtYuan(iv.price_cents)}</td><td>${fmtLt(iv.start)}</td><td>${fmtLt(iv.end)}</td>` +
        `<td>${iv.corrected ? pill("REJECTED") + " 已纠正" : pill("CONFIRMED") + " 有效"}</td></tr>`;
    }
    $("intervals-table").innerHTML = html + "</table>";
  } catch (e) {
    $("intervals-table").innerHTML = `<span class="muted">${e.message}</span>`;
  }
}

// ---------- 示例场景 ----------
async function runScenario() {
  $("btn-run").disabled = true;
  $("scenario-log").innerHTML = "";
  try {
    logStep("0. 清空并初始化：登记甲店/乙店、标签 ESL-1");
    await api("POST", "/api/admin/reset");
    await api("POST", "/api/stores", { store_id: "jia", name: "甲店" });
    await api("POST", "/api/stores", { store_id: "yi", name: "乙店" });
    await api("POST", "/api/labels", { label_id: "ESL-1", note: "可跨店转借" });

    const jia = new StoreNode("jia"), yi = new StoreNode("yi");
    const termJia = new SimTerminal("TERM-JIA-1", "jia", new Lamport("term:jia"));
    const termYi = new SimTerminal("TERM-YI-1", "yi", new Lamport("term:yi"));

    logStep("1. 总部把 ESL-1 挂牌到甲店");
    const asg = await api("POST", "/api/labels/ESL-1/assign", { store_id: "jia" });
    jia.clock.observe(asg.start);

    logStep("2. 甲店（离线）开改价单：10 元，并用手持机写入在架标签");
    const ch10 = jia.newChange("ESL-1", 10);
    const r1 = await api("POST", "/api/price-changes", ch10);
    logLine(`改价单 ${ch10.change_id} → ${r1.status}`);
    const lateConf = termJia.write("ESL-1", ch10);
    logLine(`手持机已写入，确认消息 ${lateConf.confirmation_id} 暂未送达总部（凭据迟到）`, "bad");

    logStep("3. 总部先收到退回消息，并把标签重新发给乙店");
    const asgYi = await api("POST", "/api/labels/ESL-1/transfer",
      { to_store_id: "yi", reported_ltime: jia.clock.now() });
    yi.clock.observe(asgYi.start);

    logStep("4. 乙店改价 8 元并写入确认");
    const ch8 = yi.newChange("ESL-1", 8);
    await api("POST", "/api/price-changes", ch8);
    await api("POST", "/api/confirmations", termYi.write("ESL-1", ch8));
    const cur1 = await api("GET", "/api/labels/ESL-1/current?store_id=yi");
    logLine(`乙店当前在架价 = ${fmtYuan(cur1.confirmed.price_cents)}（CONFIRMED）`, "ok");

    logStep("5. 此时消费者拿甲店旧票（10 元）来理赔：凭据未到，甲店 10 元从未被证实展示");
    const claimEarly = await api("POST", "/api/claims",
      { ticket_id: "T-JIA-10-EARLY", store_id: "jia", label_id: "ESL-1", claimed_price: 10 });
    logLine(`理赔判定 → ${claimEarly.status}（只开单未确认 ≠ 实际展示）`, "bad");

    logStep("6. 甲店迟到的写入确认送达总部：补票");
    const backfill = await api("POST", "/api/confirmations", lateConf);
    logLine(`迟到凭据 ${backfill.confirmation_id} → ${backfill.status}（已验证的旧写入事实）`, "ok");

    logStep("7. 补票后：甲店确实展示过 10 元，旧票可据此处理");
    const claimLate = await api("POST", "/api/claims",
      { ticket_id: "T-JIA-10-LATE", store_id: "jia", label_id: "ESL-1", claimed_price: 10 });
    logLine(`理赔判定 → ${claimLate.status}`, "ok");
    const hist = await api("GET", "/api/labels/ESL-1/history");
    logLine(`历史显示区间 ${hist.intervals.length} 段：` +
      hist.intervals.map((i) => `${i.store_id}=${fmtYuan(i.price_cents)}`).join("，"));

    logStep("8. 甲店（旧门店）试图再开新价 9 元 → 禁止");
    const ch9 = jia.newChange("ESL-1", 9);
    const rej = await api("POST", "/api/price-changes", ch9);
    logLine(`改价单 ${ch9.change_id} → ${rej.status}（${rej.rejected_reason}）`, "bad");

    logStep("9. 乙店再开两张 8 元待发送改价单：终态与待发送同价但可区分");
    const p1 = yi.newChange("ESL-1", 8), p2 = yi.newChange("ESL-1", 8);
    await api("POST", "/api/price-changes", p1);
    await api("POST", "/api/price-changes", p2);
    const cur2 = await api("GET", "/api/labels/ESL-1/current?store_id=yi");
    logLine(`confirmed=${fmtYuan(cur2.confirmed.price_cents)}；` +
      `pending=[${cur2.pending.map((p) => p.change_id + "(8 元)").join(", ")}]`, "ok");

    logStep("10. 总部发现甲店当时摆错标价：纠正该历史展示批");
    const jiaIv = hist.intervals.find((i) => i.store_id === "jia");
    await api("POST", "/api/corrections",
      { correction_id: "CORR-1", interval_id: jiaIv.interval_id, action: "VOID", reason: "摆错标价" });
    const claimAfter = await api("POST", "/api/claims",
      { ticket_id: "T-JIA-10-AFTER-CORR", store_id: "jia", label_id: "ESL-1", claimed_price: 10 });
    logLine(`纠正后再次理赔 → ${claimAfter.status}（已纠正的展示批退出理赔依据）`, "bad");

    logStep("场景结束。可在下方继续查询 / 手动操作；重启服务后凭据与历史仍在。", "ok");
    await refreshIntervals();
    await Promise.all([refreshAvailability(), refreshPermits()]);
  } catch (e) {
    logLine("场景执行出错：" + e.message, "bad");
  } finally {
    $("btn-run").disabled = false;
  }
}

// ---------- 绑定 ----------
$("btn-run").onclick = runScenario;
$("btn-reset").onclick = async () => {
  await api("POST", "/api/admin/reset");
  $("scenario-log").innerHTML = "";
  show("query-result", { reset: true });
  await refreshIntervals();
  await Promise.all([refreshAvailability(), refreshPermits()]);
};
$("btn-current").onclick = async () =>
  show("query-result", await api("GET",
    `/api/labels/${encodeURIComponent($("q-label").value)}/current?store_id=${$("q-store").value}`));
$("btn-history").onclick = async () => {
  show("query-result", await api("GET",
    `/api/labels/${encodeURIComponent($("q-label").value)}/history`));
  await refreshIntervals();
};
$("btn-basis").onclick = async () =>
  show("query-result", await api("GET",
    `/api/labels/${encodeURIComponent($("q-label").value)}/claim-basis?store_id=${$("q-store").value}`));
$("btn-changes").onclick = async () =>
  show("query-result", await api("GET",
    `/api/labels/${encodeURIComponent($("q-label").value)}/changes`));
$("btn-events").onclick = async () => show("query-result", await api("GET", "/api/events"));
$("btn-state").onclick = async () => show("query-result", await api("GET", "/api/state"));
$("btn-claim").onclick = async () => {
  try {
    const r = await api("POST", "/api/claims", {
      ticket_id: $("c-ticket").value,
      store_id: $("c-store").value,
      label_id: $("c-label").value,
      claimed_price: parseFloat($("c-price").value),
    });
    show("action-result", r);
  } catch (e) { show("action-result", { error: e.message }); }
};
$("btn-correct").onclick = async () => {
  try {
    const r = await api("POST", "/api/corrections", {
      correction_id: "CORR-" + Date.now(),
      interval_id: $("x-interval").value,
      action: "VOID",
      reason: $("x-reason").value,
    });
    show("action-result", r);
    await refreshIntervals();
  } catch (e) { show("action-result", { error: e.message }); }
};

// ---------- 检修许可 / 可用数量 ----------
const PERMIT_PILL = {
  ISSUED: "PENDING", REVOKE_REQUESTED: "PENDING", STARTED: "PENDING",
  COMPLETED: "CONFIRMED", REVOKED: "REJECTED",
};

async function refreshAvailability() {
  try {
    const all = await api("GET", "/api/availability");
    let html = "<table><tr><th>门店</th><th>下限</th><th>在架</th><th>可用</th>" +
      "<th>检修中</th><th>下限校验</th><th>检修标签</th></tr>";
    for (const s of all.stores) {
      const maint = s.maintenance_labels
        .map((m) => `${m.label_id}(${m.permit_id}/${m.status})`).join("，") || "—";
      html += `<tr><td>${s.store_id}</td><td>${s.min_available}</td><td>${s.on_shelf_count}</td>` +
        `<td><b>${s.available_count}</b></td><td>${s.maintenance_count}</td>` +
        `<td>${s.floor_satisfied ? '<span class="pill CONFIRMED">达标</span>'
          : '<span class="pill REJECTED">破限</span>'}</td><td>${maint}</td></tr>`;
    }
    $("availability-table").innerHTML = html + "</table>";
  } catch (e) {
    $("availability-table").innerHTML = `<span class="muted">${e.message}</span>`;
  }
}

async function refreshPermits() {
  try {
    const data = await api("GET", "/api/permits");
    if (!data.permits.length) {
      $("permits-table").innerHTML = '<span class="muted">（暂无检修许可）</span>';
      return;
    }
    let html = "<table><tr><th>申请编号</th><th>标签</th><th>签发店</th><th>当前店</th>" +
      "<th>状态</th><th>可用性</th><th>开工</th><th>完工/作废</th></tr>";
    for (const p of data.permits.slice().reverse()) {
      const pillCls = PERMIT_PILL[p.status] || "PENDING";
      const finish = p.complete
        ? `完工 ${p.complete.message_id}`
        : p.revoke_ack ? `作废确认 ${p.revoke_ack.message_id}`
        : p.revoke_denied ? `撤销被拒 ${p.revoke_denied.message_id}` : "—";
      html += `<tr><td>${p.permit_id}</td><td>${p.label_id}</td><td>${p.store_id}</td>` +
        `<td>${p.current_store_id}</td>` +
        `<td><span class="pill ${pillCls}">${p.status}</span></td>` +
        `<td>${p.availability_effect === "DEDUCTED" ? "扣除中" : "已恢复"}</td>` +
        `<td>${p.start ? p.start.message_id : "—"}</td><td>${finish}</td></tr>`;
    }
    $("permits-table").innerHTML = html + "</table>";
  } catch (e) {
    $("permits-table").innerHTML = `<span class="muted">${e.message}</span>`;
  }
}

$("btn-floor").onclick = async () => {
  try {
    const r = await api("POST",
      `/api/stores/${encodeURIComponent($("m-store").value)}/min-available`,
      { min_available: parseInt($("m-floor").value, 10) });
    show("maint-result", r);
    await refreshAvailability();
  } catch (e) { show("maint-result", { error: e.message }); }
};
$("btn-avail").onclick = refreshAvailability;
$("btn-permits").onclick = refreshPermits;
$("btn-permit").onclick = async () => {
  try {
    const body = { label_id: $("m-label").value };
    const pid = $("m-permit").value.trim();
    if (pid) body.permit_id = pid;
    const r = await api("POST", "/api/permits", body);
    show("maint-result", r);
    $("m-permit").value = "";
    await Promise.all([refreshAvailability(), refreshPermits()]);
  } catch (e) { show("maint-result", { error: e.message }); }
};

refreshIntervals();
refreshAvailability();
refreshPermits();
