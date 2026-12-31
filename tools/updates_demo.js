// Fictional offline demonstration. This file is not in either installer.
const location = { origin: "https://demo.invalid" };
const now = () => Math.floor(Date.now() / 1000);
const sample = (id, source, control) => ({
  id,
  source,
  control,
  core: "v2.7.2",
  digest: id.repeat(64),
  coreDigests: { windows: "1".repeat(64), linux: "2".repeat(64) },
  clientDigests: { windows: "3".repeat(64), linux: "4".repeat(64) },
  clientSizes: { windows: 228795, linux: 211456 },
  size: 88000000,
});
const released = sample("a", "本站安装包", "v1.2.0");
const fresh = sample("b", "自动缓存", "v1.2.1");
const meta = {
  revision: "1",
  offline: false,
  syncing: false,
  checked: now() - 140,
  next: now() + 21460,
  message: "两种系统的程序已缓存并通过校验。",
  choices: [fresh, released],
  current: { id: released.id, issued: now() - 7200 },
  trial: null,
  previous: null,
  devices: ["admin-desktop", "office-linux", "work-laptop", "backup-node"].map((name, i) => ({
    name,
    admin: i === 0,
    fresh: i !== 3,
    age: i !== 3 ? 4 : 310,
    control: released.control,
    core: released.core,
  })),
};
const answer = (body, status = 200) => ({
  ok: status === 200,
  status,
  json: async () => JSON.parse(JSON.stringify(body)),
});
const fetch = async (path, options) => {
  if (path !== "/api/updates") throw new Error("演示只支持本站更新中心。");
  if (!options.body) return answer(meta);
  const op = JSON.parse(options.body);
  if (op.action === "refresh") {
    meta.message = "模拟同步已完成。已缓存的候选版本仍需手动发布。";
    meta.checked = now();
    meta.next = now() + 21600;
    return answer({ ok: true });
  }
  if (op.revision !== meta.revision) return answer({ message: "版本已变化，请刷新。" }, 409);
  if (op.action === "trial") meta.trial = { id: op.id, issued: now() };
  if (op.action === "publish") {
    meta.previous = meta.current;
    meta.current = { id: op.id, issued: now() };
    meta.trial = null;
    released.blocked =
      op.id === fresh.id ? "低于当前发布版本。需要回退时请在设备本机使用菜单 7。" : "";
  }
  if (op.action === "end-trial") meta.trial = null;
  if (op.action === "sync-on" || op.action === "sync-off") meta.offline = op.action === "sync-off";
  if (op.action === "withdraw") {
    meta.previous = meta.current;
    meta.current = null;
    meta.trial = null;
    released.blocked = "";
  }
  meta.revision = String(Number(meta.revision) + 1);
  return answer({ ok: true });
};
document.getElementById("reset").onclick = () => window.location.reload();
document.getElementById("apply-demo").onclick = () => {
  let count = 0;
  for (const device of meta.devices) {
    const target = (device.admin && meta.trial) || meta.current;
    if (!device.fresh || !target) continue;
    const chosen = meta.choices.find((item) => item.id === target.id);
    if (chosen.control > device.control) {
      device.control = chosen.control;
      count++;
    }
  }
  load(count ? "模拟完成，" + count + " 台在线设备已更新。" : "请先试用或发布一个新版本。");
};
