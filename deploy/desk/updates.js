"use strict";

const $ = (id) => document.getElementById(id);
const native = new URL(location.origin);
native.port = document.body.dataset.console;
document.querySelectorAll(".web").forEach((link) => (link.href = native.href));
const prompts = {
  "sync-on": [
    "启用自动同步",
    "允许这台服务器从 GitHub 获取正式版。同步只会缓存，不会自动发布。",
    "ONLINE",
  ],
  "sync-off": [
    "暂停自动同步",
    "更新中心将停止向 GitHub 请求版本。现有缓存和已发布版本保持可用。",
    "OFFLINE",
  ],
  trial: ["开始管理员试用", "只有管理员设备会看到试用版。普通设备仍可获取原发布。", "TRIAL"],
  publish: [
    "向全部设备发布",
    "所有持有有效管理凭据的设备均可获取此版本。当前试用会结束。安装仍需本机确认。",
    "PUBLISH",
  ],
  "end-trial": ["结束管理员试用", "管理员设备将恢复使用全体发布通道。不会卸载已装版本。", "END"],
  withdraw: ["撤回分发", "同时停止全体发布和管理员试用。不会远程回退已升级的设备。", "STOP"],
};
let view = null,
  pending = null,
  busy = false,
  valid = false;
function element(tag, content = "", cls = "") {
  const node = document.createElement(tag);
  node.textContent = content;
  node.className = cls;
  return node;
}
function stamp(t) {
  return new Date(t * 1000).toLocaleString("zh-CN", { hour12: false });
}
function notice(value, success = false) {
  $("notice").textContent = value;
  $("notice").className = success ? "success" : "";
  $("notice").hidden = !value;
}
async function request(body) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), body ? 90000 : 15000);
  try {
    const response = await fetch("/api/updates", {
      method: body ? "POST" : "GET",
      cache: "no-store",
      credentials: "same-origin",
      signal: controller.signal,
      headers: { "Content-Type": "application/json", "X-ET-Control": "desk" },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (response.status === 401) {
      view = null;
      $("login").hidden = false;
      $("workspace").hidden = true;
      $("rows").replaceChildren();
      $("devices").replaceChildren();
      throw new Error("请重新登录。");
    }
    const data = await response.json();
    if (!response.ok) throw new Error(data.message || "更新中心暂时不可用。");
    return data;
  } catch (err) {
    if (controller.signal.aborted || ["TypeError", "SyntaxError"].includes(err.name)) {
      throw new Error(body ? "未收到确认，请先刷新核对发布状态。" : "管理连接中断，请刷新重试。");
    }
    throw err;
  } finally {
    clearTimeout(timeout);
  }
}
function releaseRow(item) {
  const row = element("div", "", "version-row");
  const info = element("div");
  const title = element("div", "", "version-title");
  const live = view.current?.id === item.id;
  const trial = view.trial?.id === item.id;
  const previous = view.previous?.id === item.id;
  title.append(
    element("strong", item.control),
    element(
      "span",
      live ? "已发布" : trial ? "试用中" : previous ? "曾发布" : "待确认",
      live ? "status active" : trial ? "status pending" : "status",
    ),
  );
  const detail = element("details");
  const checks = element("div", "", "checks");
  for (const [label, hash] of [
    ["通用包", item.digest],
    ["Windows 程序", item.clientDigests.windows],
    ["Linux 程序", item.clientDigests.linux],
    ["Windows 核心", item.coreDigests.windows],
    ["Linux 核心", item.coreDigests.linux],
  ]) {
    checks.append(element("span", label), element("code", hash));
  }
  detail.append(element("summary", "查看 SHA-256"), checks);
  info.append(
    title,
    element(
      "p",
      item.source +
        " · 核心 " +
        item.core +
        " · 通用包 " +
        (item.size / 1048576).toFixed(1) +
        " MiB",
    ),
    detail,
  );
  if (item.clientSizes) {
    info.append(
      element(
        "div",
        "控制程序下载量 · Windows " +
          Math.ceil(item.clientSizes.windows / 1024) +
          " KiB · Linux " +
          Math.ceil(item.clientSizes.linux / 1024) +
          " KiB",
        "meta",
      ),
    );
  }
  const actions = element("div", "", "actions");
  if (item.blocked) {
    info.append(element("p", item.blocked, "danger"));
  } else if (!live) {
    for (const [action, label] of [
      ["trial", "管理员试用"],
      ["publish", "向全体发布"],
    ]) {
      if (action === "trial" && trial) continue;
      const btn = element("button", label, action === "publish" ? "btn" : "");
      btn.disabled = busy || !valid;
      btn.onclick = () => ask(action, item);
      actions.append(btn);
    }
  }
  row.append(info, actions);
  return row;
}
function fleet() {
  if (!view) return;
  let matched = 0,
    missing = 0,
    assigned = 0;
  const rows = [];
  for (const d of view.devices) {
    const trial = d.admin && view.trial;
    const target = view.choices.find((item) => item.id === (trial || view.current)?.id);
    const ok = target && d.fresh && target.control === d.control && target.core === d.core;
    if (target) assigned++;
    if (!d.fresh) missing++;
    if (ok) matched++;
    if (ok && $("pendingOnly").checked) continue;
    const row = element("div", "", "member");
    function summary(title, detail) {
      const col = element("div");
      col.append(element("strong", title), element("div", detail, "minor"));
      return col;
    }
    const status = !d.fresh ? "无近期回报" : !target ? "未发布" : ok ? "已匹配" : "版本不同";
    const badge = element(
      "span",
      status,
      ok ? "status active" : target && d.fresh ? "status pending" : "status",
    );
    row.append(
      summary(d.name, d.admin ? "管理员" : "成员"),
      summary(d.fresh ? d.control : "—", d.fresh ? "当前核心 " + d.core : "当前版本未知"),
      summary(
        target?.control || "—",
        target ? (trial ? "试用核心 " : "发布核心 ") + target.core : "暂无目标版本",
      ),
      badge,
    );
    rows.push(row);
  }
  $("progress").textContent =
    "目标已匹配 " +
    matched +
    " / " +
    assigned +
    " · 共 " +
    view.devices.length +
    " 台设备，" +
    missing +
    " 台无近期回报";
  $("devices").replaceChildren(
    ...(rows.length ? rows : [element("p", "当前没有符合条件的设备。", "bar")]),
  );
}
function render() {
  $("refresh").disabled = busy;
  if (!view) return;
  for (const scope of ["current", "trial"]) {
    const record = view[scope];
    const item = view.choices.find((r) => r.id === record?.id);
    const trial = scope === "trial";
    $(scope).textContent = item ? item.control : trial ? "跟随全体发布" : "暂无可用版本";
    $(scope + "Label").textContent = item
      ? trial
        ? "试用中"
        : "已发布"
      : trial
        ? "未试用"
        : "尚未发布";
    $(scope + "Label").className = item ? (trial ? "status pending" : "status active") : "status";
    $(scope + "Detail").textContent = item
      ? "核心 " + item.core + " · " + stamp(record.issued)
      : trial
        ? "可先将候选版本提供给管理员设备。"
        : "请选择已核验的候选版本进行发布。";
  }
  $("sync").textContent = view.offline
    ? "离线模式，使用本站安装包或手工导入。"
    : view.syncing
      ? "正在同步正式版，现有发布保持可用…"
      : view.message;
  $("schedule").textContent = view.offline
    ? ""
    : view.next
      ? "下次检查 " + stamp(view.next)
      : "每 6 小时自动检查，缓存完成后等待人工发布。";
  $("syncNow").disabled = busy || !valid || view.offline || view.syncing;
  $("toggleSync").disabled = busy || !valid || view.syncing;
  $("toggleSync").textContent = view.offline ? "启用自动同步" : "暂停同步";
  $("bridge").hidden = !view.linkDigest;
  $("linkHash").textContent = view.linkDigest || "";
  $("end-trial").hidden = !view.trial;
  $("withdraw").hidden = !view.current;
  $("end-trial").disabled = $("withdraw").disabled = busy || !valid;
  $("rows").replaceChildren(...view.choices.map(releaseRow));
  fleet();
}
async function load(message = "", error = false) {
  if (busy || pending) return;
  busy = true;
  $("refresh").disabled = true;
  try {
    view = await request();
    valid = true;
    $("login").hidden = true;
    $("workspace").hidden = false;
    $("clock").textContent =
      "上次刷新 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
    notice(message, !error);
  } catch (err) {
    valid = false;
    $("clock").textContent = "等待连接";
    notice($("login").hidden ? err.message : "");
  } finally {
    busy = false;
    render();
  }
}
function ask(action, item) {
  if (busy || !view || !valid || pending) return;
  const [title, hint, word] = prompts[action];
  pending = { action, revision: view.revision, confirm: word };
  if (item) pending.id = item.id;
  $("question").textContent = title;
  $("hint").textContent =
    (item ? "Control " + item.control + " · 核心 " + item.core + "。" : "") + hint;
  $("digest").textContent = item ? "SHA-256 " + item.digest : "";
  $("verify-text").textContent = "输入 " + word + " 确认";
  $("verify").value = "";
  $("accept").disabled = true;
  $("confirm").showModal();
}
async function submit(body) {
  if (busy || !valid) return;
  busy = true;
  render();
  notice("正在核对请求，请稍候…", true);
  let error = "";
  try {
    await request(body);
  } catch (err) {
    error = err.message;
  } finally {
    busy = false;
  }
  if ($("login").hidden)
    await load(
      error ||
        (body.action === "refresh"
          ? "已请求同步。新缓存仍需确认发布。"
          : "操作完成。设备将在本机检查时获取发布信息。"),
      !!error,
    );
}
$("confirm-form").onsubmit = (event) => {
  event.preventDefault();
  if (!pending || $("accept").disabled || busy) return;
  const body = pending;
  pending = null;
  $("confirm").close();
  return submit(body);
};
$("verify").oninput = () => {
  $("accept").disabled = !pending || $("verify").value !== pending.confirm;
};
$("cancel").onclick = () => $("confirm").close();
$("confirm").onclose = () => {
  pending = null;
};
$("refresh").onclick = () => load();
$("pendingOnly").onchange = fleet;
$("syncNow").onclick = () => submit({ action: "refresh" });
$("toggleSync").onclick = () => ask(view?.offline ? "sync-on" : "sync-off");
for (const id of ["withdraw", "end-trial"]) $(id).onclick = () => ask(id);
let ticks = 0;
setInterval(() => {
  ticks += 1;
  if (!view || !valid || document.hidden || pending || busy) return;
  if (!view.syncing && ticks % 3) return;
  if ([...$("rows").querySelectorAll("details")].some((item) => item.open)) return;
  return load();
}, 4000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) load();
});
load();
