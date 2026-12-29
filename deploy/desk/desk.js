"use strict";

const $ = (id) => document.getElementById(id);
const captions = {
  pending: "待审批",
  approved: "已批准，等待领取",
  offered: "等待确认领取",
  received: "同步业务网中",
  active: "已完成入网",
  rejected: "已拒绝",
  expired: "已过期",
  review: "需人工检查",
};
const fmt = (n, year = false) =>
  new Date(n * 1000).toLocaleString("zh-CN", {
    year: year ? "numeric" : undefined,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
const pair = (code) => code.slice(0, 4) + " " + code.slice(4);
const normalize = (text) => text.replaceAll(" ", "").toLowerCase();
const native = new URL(location.origin);
native.port = document.body.dataset.console;
document.querySelectorAll(".web").forEach((e) => (e.href = native.href));

let data = [];
let pending = true;
let busy = false;
let dialogOpen = false;
let paused = true;
let actionError = "";

function msg(text = "", success = false) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
  $("notice").classList.toggle("success", success);
}

function setBusy(value) {
  busy = value;
  $("workspace").setAttribute("aria-busy", busy);
  $("refresh").disabled = busy;
  $("rotateBtn").disabled = busy || paused;
  $("rows")
    .querySelectorAll("button")
    .forEach((button) => (button.disabled = busy || paused));
}

function el(tag, text, klass) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (klass) node.className = klass;
  return node;
}

function requestRow(row) {
  const tr = el("tr");
  const cell = el("td");
  const device = el("div", null, "device");
  const icon = el("div", null, "mini");
  icon.innerHTML = '<svg aria-hidden="true"><use href="#pc"/></svg>';
  const info = el("div");
  info.append(el("strong", row.label), el("div", row.platform + " · " + row.name, "meta"));
  device.append(icon, info);
  cell.append(device);
  const code = el("td", pair(row.code), "pair");
  const date = el("td", fmt(row.created));
  if (row.state === "pending") date.append(el("div", fmt(row.expires) + " 到期", "meta"));
  const state = el("td");
  state.append(el("span", captions[row.state] || row.state, "status " + row.state));
  const actions = el("td");
  if (row.state === "pending") {
    const deny = el("button", "拒绝", "danger");
    const allow = el("button", "批准入网", "btn");
    deny.disabled = allow.disabled = busy || paused;
    deny.onclick = () => decide(row, false);
    allow.onclick = () => decide(row, true);
    const group = el("div", null, "actions");
    group.append(deny, allow);
    actions.append(group);
  } else {
    actions.textContent = "—";
  }
  tr.append(cell, code, date, state, actions);
  return tr;
}

function render() {
  $("count").textContent = data.filter((d) => d.state === "pending").length;
  $("pending").setAttribute("aria-pressed", pending);
  $("all").setAttribute("aria-pressed", !pending);
  const term = normalize($("query").value);
  const view = data.filter(
    (d) =>
      (!pending || d.state === "pending") &&
      [d.name, d.label, d.code, d.platform].some((value) => normalize(value).includes(term)),
  );
  const body = $("rows");
  body.replaceChildren();
  $("empty").hidden = !!view.length;
  document.querySelector(".scroll").hidden = !view.length;
  $("emptytitle").textContent = term
    ? "没有匹配的设备"
    : pending
      ? "没有待审批的设备"
      : "暂无申请记录";
  $("emptytext").textContent = term
    ? "请尝试其他设备名或核对码。"
    : "将通用包发给新用户，设备提交申请后会出现在这里。";
  view.forEach((row) => body.append(requestRow(row)));
}

async function api(path, value) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), value ? 120000 : 25000);
  try {
    const response = await fetch("/api/" + path, {
      method: value ? "POST" : "GET",
      cache: "no-store",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-ET-Control": "desk" },
      body: value ? JSON.stringify(value) : undefined,
      signal: controller.signal,
    });
    if (response.status === 401) {
      $("login").hidden = false;
      $("workspace").hidden = true;
      $("download").hidden = true;
      $("query").value = "";
      paused = true;
      actionError = "";
      data = [];
      msg();
      render();
      throw new Error("请登录网络控制台后返回本页。");
    }
    const obj = await response.json();
    if (!response.ok) throw new Error(obj.message || "操作未成功，请刷新后核对。");
    return obj;
  } catch (error) {
    if (controller.signal.aborted || error.name === "TypeError" || error.name === "SyntaxError") {
      throw new Error(
        value
          ? "未能确认操作结果。请先刷新核对，避免重复操作。"
          : "无法刷新申请记录，请检查管理网连接。恢复同步前已暂停操作。",
      );
    }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

async function refresh(confirmation = "") {
  if (busy || dialogOpen) return;
  setBusy(true);
  try {
    const obj = await api("requests");
    const expired = obj.expires <= obj.now;
    paused = !!obj.paused;
    $("workspace").hidden = false;
    $("login").hidden = true;
    $("sync").textContent = "上次更新 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
    $("expiry").textContent = paused
      ? "接入凭据正在恢复，暂时无法下载或申请。"
      : expired
        ? "通用包已过期，请更换接入凭据后重新分发。"
        : obj.host + " · 初始凭据有效至 " + fmt(obj.expires, true);
    $("digest").textContent = "SHA-256 " + obj.sha256;
    $("download").hidden = paused || expired;
    data = obj.rows;
    render();
    msg(actionError || confirmation, !actionError && !!confirmation);
  } catch (error) {
    // Keep the last known list readable, but never approve or rotate from a stale view.
    paused = true;
    $("download").hidden = true;
    $("sync").textContent = $("login").hidden ? "刷新失败" : "等待登录";
    msg($("login").hidden ? error.message : "");
  } finally {
    setBusy(false);
  }
}

function confirmAction(title, hint, code, action, danger = false) {
  if (busy || paused || dialogOpen) return Promise.resolve(false);
  $("question").textContent = title;
  $("hint").textContent = hint;
  $("pair").textContent = code;
  $("accept").textContent = action;
  $("accept").classList.toggle("danger", danger);
  dialogOpen = true;
  const dialog = $("confirm");
  dialog.returnValue = "cancel";
  dialog.showModal();
  return new Promise(
    (resolve) =>
      (dialog.onclose = () => {
        dialogOpen = false;
        resolve(dialog.returnValue === "ok");
      }),
  );
}

async function post(path, body, confirmation) {
  setBusy(true);
  actionError = "";
  msg();
  if (path === "rotate") $("download").hidden = true;
  $("sync").textContent = "正在提交…";
  try {
    await api(path, body);
  } catch (error) {
    if ($("login").hidden) actionError = error.message;
  } finally {
    setBusy(false);
  }
  // A failed response may still mean another operator has handled this request.
  // Refresh once without resending the decision.
  if ($("login").hidden) await refresh(confirmation);
  else $("sync").textContent = "等待登录";
}

async function decide(row, approved) {
  const identity = "设备「" + row.label + "」 · " + row.name + "。";
  const confirmed = await confirmAction(
    approved ? "批准加入业务网？" : "拒绝此申请？",
    identity +
      (approved
        ? "请向申请人核对号码。确认后将签发独立凭据并授权业务网。"
        : "拒绝后该设备无法领取凭据。"),
    pair(row.code),
    approved ? "核对无误，批准" : "确认拒绝",
    !approved,
  );
  if (!confirmed) return;
  await post(
    "decision",
    { id: row.id, code: row.code, action: approved ? "approve" : "reject" },
    identity + (approved ? "已批准，可在全部记录中查看同步进度。" : "已拒绝申请。"),
  );
}

$("rotateBtn").onclick = async () => {
  const confirmed = await confirmAction(
    "更换通用接入凭据？",
    "旧包和未领取的申请将失效。已完成接入的设备继续使用各自的独立凭据。请重新下载并分发通用包。",
    "",
    "确认更换",
    true,
  );
  if (confirmed) await post("rotate", { confirm: "rotate" }, "已更换接入凭据，请下载并分发新包。");
};
$("query").addEventListener("input", render);
$("pending").onclick = () => {
  pending = true;
  render();
};
$("all").onclick = () => {
  pending = false;
  render();
};
$("refresh").onclick = () => {
  actionError = "";
  return refresh();
};
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
setInterval(() => {
  if (!document.hidden) refresh();
}, 5000);
refresh();
