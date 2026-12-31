"use strict";

const $ = (id) => document.getElementById(id);
const native = new URL(location.origin);
native.port = document.body.dataset.console;
document.querySelectorAll(".web").forEach((link) => (link.href = native.href));
const messages = {
  pending: "已发送，等待设备回报",
  done: "设备已执行",
  failed: "执行失败，请检查设备",
  uncertain: "设备已接收，结果待核对",
  expired: "未收到执行结果，请检查设备",
};
const titles = {
  subnet: [
    "更换业务网段",
    "先核对在线终端的路由和固定地址。变更会中断现有业务连接，自动分配的 IP 可能改变。",
    "CHANGE",
  ],
  "rotate-key": [
    "更换业务密钥",
    "服务器会生成新的随机密钥，同步控制台和中继。无需复制密钥，业务连接会短暂中断。",
    "ROTATE",
  ],
  "restore-key": [
    "恢复中继密钥",
    "将中继原密钥重新下发。如原密钥已泄露或不再可信，请取消。",
    "RESTORE",
  ],
  rollback: [
    "回退业务配置",
    "恢复上一次的业务网段和密钥。只在原密钥仍可信时使用。不会回退成员和授权。",
    "ROLLBACK",
  ],
  "restart-relay": ["重启公网业务中继", "中继连接将中断。管理网和网页仍将运行。", "RESTART"],
  recover: ["处理未完成的变更", "核对中台记录与备份，继续被中断的同步或恢复原配置。", "RECOVER"],
  restart: ["重启业务实例", "仅重启这台设备的业务进程。远程业务连接会短暂断开。", "RESTART"],
  resync: ["重新接收配置", "让这台设备重新连接配置服务，保留本地缓存和管理连接。", "SYNC"],
};
let data = null,
  busy = false,
  valid = false,
  confirmation = null,
  errorText = "";
function notice(text, success = false) {
  $("notice").hidden = !text;
  $("notice").textContent = text;
  $("notice").classList.toggle("success", success);
}
function text(tag, value, style) {
  const el = document.createElement(tag);
  if (style) el.className = style;
  el.textContent = value;
  return el;
}
function fact(id, value, good) {
  $(id).textContent = value;
  $(id).className = good === undefined ? "" : good ? "good" : "problem";
}
async function request(body) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), body ? 150000 : 15000);
  try {
    const res = await fetch("/api/control", {
      method: body ? "POST" : "GET",
      cache: "no-store",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-ET-Control": "desk" },
      signal: controller.signal,
      body: body ? JSON.stringify(body) : undefined,
    });
    if (res.status === 401) {
      data = null;
      $("login").hidden = false;
      $("workspace").hidden = true;
      $("rows").replaceChildren();
      $("query").value = "";
      errorText = "";
      throw new Error("请先登录网络控制台。");
    }
    const msg = await res.json();
    if (!res.ok) throw new Error(msg.message || "操作未完成，请核对当前状态。");
    return msg;
  } catch (e) {
    if (controller.signal.aborted || e.name === "SyntaxError" || e.name === "TypeError") {
      throw new Error(
        body ? "未收到确认。请刷新核对实际结果，勿重复提交。" : "管理网连接中断，暂时无法操作。",
      );
    }
    throw e;
  } finally {
    clearTimeout(timer);
  }
}
function deviceRow(d) {
  const tr = document.createElement("tr");
  const cell = (label, child, style = "") => {
    const td = document.createElement("td");
    td.dataset.label = label;
    td.className = style;
    td.append(child);
    tr.append(td);
    return td;
  };
  const title = cell("", text("strong", d.name));
  title.append(
    text("div", (d.admin ? "管理员" : "成员") + " · " + (d.version || "版本未知"), "meta"),
  );
  const heartbeat = cell(
    "管理回报",
    text(
      "span",
      d.fresh ? "在线" : d.registered ? "等待回报" : "无近期回报",
      d.fresh ? "good" : "warning",
    ),
  );
  heartbeat.append(text("div", d.age === null ? "尚未收到" : d.age + " 秒前", "meta"));
  cell("分配地址", text("span", d.member ? d.assigned || "分配中" : "未授权"), "ip");
  const vip = cell("实际业务 IP", text("span", d.fresh ? d.ip || "无地址" : "—"), "ip");
  if (d.fresh && d.member && d.assigned !== d.ip)
    vip.append(text("div", "等待同步", "meta warning"));
  if (d.fresh && d.cidr !== data.cidr) vip.append(text("div", "网段未同步", "meta warning"));
  if (d.fresh && d.blocked) vip.append(text("div", "请检查本机路由冲突", "meta problem"));
  if (d.fresh && !d.running) vip.append(text("div", "进程未运行", "meta problem"));
  if (d.fresh && d.member && d.running && d.connected === false)
    vip.append(text("div", "仅本机，未接通", "meta problem"));
  if (d.fresh && d.member && d.running && d.connected === true && d.ip === d.assigned)
    vip.append(text("div", "已连接对端", "meta good"));
  cell("其他终端", text("span", d.fresh && d.peers != null ? String(d.peers) : "—"));
  const group = text("div", "", "actions");
  const controls = cell("", group);
  for (const [action, label] of [
    ["resync", "重新同步"],
    ["restart", "重启业务"],
  ]) {
    const button = text("button", label);
    button.disabled =
      busy ||
      !valid ||
      !d.fresh ||
      d.blocked ||
      data.recovery ||
      !!data.stage ||
      d.command?.state === "pending";
    button.onclick = () => ask(action, d);
    group.append(button);
  }
  if (d.command) controls.append(text("div", messages[d.command.state] || "请核对状态", "meta"));
  return tr;
}
function renderRows() {
  if (!data) return;
  const term = $("query").value.trim().toLowerCase();
  const list = data.devices.filter((d) =>
    [d.name, d.ip, d.assigned].some((t) => t?.toLowerCase().includes(term)),
  );
  $("count").textContent = String(list.length);
  $("rows").replaceChildren(...list.map(deviceRow));
  $("empty").hidden = !!list.length;
}
function render() {
  $("refresh").disabled = busy;
  if (!data) return;
  const fresh = data.devices.filter((d) => d.fresh).length;
  fact("cidr", data.cidr);
  $("cidr-detail").textContent =
    data.web_cidr === data.cidr ? "中台与本站一致" : "控制台为 " + (data.web_cidr || "未分配");
  fact("relay", data.running ? "运行中" : "已停止", data.running);
  $("relay-detail").textContent =
    data.relay_peers === null ? "中继状态待核对" : "中继可见 " + data.relay_peers + " 台业务设备";
  fact("key", data.matches ? "已对齐" : "不一致", data.matches);
  $("key-detail").textContent = data.secure ? "中台与中继 · 安全模式已开启" : "请检查安全模式";
  fact("online", fresh + " / " + data.devices.length);
  $("online-detail").textContent = "最近 30 秒回报的设备";
  $("last").textContent =
    data.stage ||
    (data.recovery
      ? "发现未完成的变更。请核对后恢复。"
      : data.changed
        ? "上次变更 " + new Date(data.changed * 1000).toLocaleString("zh-CN")
        : "每次变更前保存私密备份。");
  $("restore-key").hidden = data.matches;
  $("recover").hidden = !data.recovery;
  for (const id of [
    "subnet",
    "rotate-key",
    "restore-key",
    "rollback",
    "restart-relay",
    "recover",
  ]) {
    $(id).disabled =
      !valid ||
      busy ||
      !!data.stage ||
      (data.recovery && id !== "recover") ||
      (id === "rollback" && !data.rollback) ||
      (!data.matches && ["rotate-key", "subnet"].includes(id));
  }
  renderRows();
}
async function refresh(message = "") {
  if (busy || confirmation) return;
  busy = true;
  $("refresh").disabled = true;
  try {
    data = await request();
    $("workspace").hidden = false;
    $("login").hidden = true;
    valid = true;
    $("sync").textContent = "上次更新 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
    notice(errorText || message, !errorText && !!message);
  } catch (e) {
    valid = false;
    $("sync").textContent = "等待连接";
    notice($("login").hidden ? e.message : "");
  } finally {
    busy = false;
    render();
  }
}
function ask(action, device) {
  if (!valid || busy || !data || confirmation) return;
  const [title, hint, word] = titles[action];
  confirmation = { action, confirm: action, revision: data.revision };
  if (device) confirmation.device = device.id;
  $("question").textContent = title;
  const offline = data.devices.filter((d) => d.member && !d.fresh).length;
  const target =
    action === "rollback" && data.previous
      ? "将回到 " +
        data.previous.cidr +
        "，" +
        (data.previous.key_changed ? "业务密钥也会恢复。" : "业务密钥保持不变。")
      : "";
  $("hint").textContent =
    (device ? device.name + "。" : "") +
    target +
    hint +
    (!device && offline ? "有 " + offline + " 台成员未回报，请留意离线设备重连时的状态。" : "");
  $("verify-text").textContent = "输入 " + word + " 确认";
  $("verify").value = "";
  $("next").value = "";
  $("cidr-label").hidden = action !== "subnet";
  $("accept").disabled = true;
  $("confirm").showModal();
}
function validate() {
  if (confirmation)
    $("accept").disabled =
      $("verify").value !== titles[confirmation.action][2] ||
      (confirmation.action === "subnet" && !$("next").value.trim());
}
$("confirm-form").onsubmit = async (e) => {
  e.preventDefault();
  if (!confirmation || busy || $("accept").disabled) return;
  const body = confirmation;
  if (body.action === "subnet") body.cidr = $("next").value.trim();
  confirmation = null;
  $("confirm").close();
  busy = true;
  render();
  errorText = "";
  $("sync").textContent = "提交中…";
  notice(body.cidr ? "正在检查在线设备路由，请保持管理连接…" : "正在核对并执行操作…");
  try {
    await request(body);
  } catch (err) {
    errorText = err.message;
  } finally {
    busy = false;
  }
  notice(errorText);
  if ($("login").hidden)
    await refresh(
      body.device ? "请求已发送，等待设备回报。" : "已完成服务器操作，请核对设备同步情况。",
    );
};
for (const id of ["subnet", "rollback", "rotate-key", "restart-relay", "recover", "restore-key"])
  $(id).onclick = () => ask(id);
$("confirm").onclose = () => {
  confirmation = null;
};
$("cancel").onclick = () => $("confirm").close();
$("verify").oninput = $("next").oninput = validate;
$("query").oninput = renderRows;
$("refresh").onclick = () => {
  errorText = "";
  return refresh();
};
document.querySelectorAll(".web").forEach((link) => (link.rel = "noopener noreferrer"));
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden) return refresh();
}, 6000);
refresh();
