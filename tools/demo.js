// Only embedded in the offline example. This file is excluded from installation ZIPs.
const location = { origin: "https://demo.invalid" };
let subnet = "10.240.62.0/24";
let previous = null;
let matches = true;
let changed = null;
let revision = 1;
const sampleDevices = [
  ["admin-workstation", 2, true, true, true],
  ["office-server", 1, false, true, true],
  ["studio-laptop", 3, false, true, true],
  ["backup-node", 4, false, false, true],
  ["ops-admin", 0, true, true, false],
];
const receipts = {};
const sampleData = () => ({
  revision: String(revision),
  cidr: subnet,
  web_cidr: subnet,
  matches,
  secure: true,
  running: true,
  relay_peers: matches ? 3 : 0,
  stage: "",
  recovery: false,
  rollback: !!previous && matches,
  changed,
  devices: sampleDevices.map(([name, suffix, admin, fresh, member], index) => {
    const assigned = member ? subnet.split(".").slice(0, 3).join(".") + "." + suffix : null;
    return {
      id: String(index + 1),
      name,
      admin,
      member,
      fresh,
      assigned,
      registered: fresh,
      age: fresh ? index + 1 : 124,
      ip: fresh ? assigned : null,
      peers: matches && member ? 2 : 0,
      connected: matches && member,
      running: true,
      cidr: subnet,
      version: "v1.1.0",
      core: "v2.7.2",
      command: receipts[index + 1],
    };
  }),
});
const response = (payload, status = 200) => ({
  status,
  ok: status === 200,
  json: async () => payload,
});
const fetch = async (path, options) => {
  if (path !== "/api/control") throw new Error("演示页不支持其他接口。");
  if (!options.body) return response(sampleData());
  const msg = JSON.parse(options.body);
  if (msg.revision !== String(revision))
    return response({ message: "模拟站点已变化，请刷新。" }, 409);
  if (msg.action === "subnet") {
    if (msg.cidr === subnet) return response({ message: "请输入与当前不同的网段。" }, 409);
    if (msg.cidr === "10.126.126.0/24")
      return response({ message: "office-server 路由冲突，未修改配置。" }, 409);
    if (
      !/^10\.(?:\d|[1-9]\d|1\d\d|2[0-4]\d|25[0-5])\.(?:\d|[1-9]\d|1\d\d|2[0-4]\d|25[0-5])\.0\/24$/.test(
        msg.cidr,
      ) ||
      msg.cidr === "10.240.61.0/24"
    )
      return response({ message: "演示支持 10.x.x.0/24，不能与管理网重叠。" }, 409);
    previous = subnet;
    subnet = msg.cidr;
  }
  if (msg.action === "rotate-key") {
    previous = subnet;
    matches = true;
  }
  if (msg.action === "restore-key") matches = true;
  if (msg.action === "rollback" && previous) [subnet, previous] = [previous, subnet];
  if (msg.device) receipts[msg.device] = { action: msg.action, state: "done" };
  changed = Math.floor(Date.now() / 1000);
  revision++;
  return response({ ok: true });
};
document.getElementById("break").onclick = () => {
  matches = false;
  revision++;
  errorText = "";
  refresh();
};
document.getElementById("reset").onclick = () => window.location.reload();
