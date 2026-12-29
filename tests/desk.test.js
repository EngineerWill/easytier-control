"use strict";

// Browser-free interactions. No network, timers, certificates or live device data.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

const asset = (name) => readFileSync(join(__dirname, "../deploy/desk", name), "utf8");
const html = asset("index.html");
const source = asset("desk.js");

function element(tag) {
  return {
    tag,
    children: [],
    dataset: {},
    value: "",
    textContent: "",
    classList: { toggle() {} },
    append(...children) {
      this.children.push(...children);
    },
    replaceChildren(...children) {
      this.children = children;
    },
    addEventListener(event, callback) {
      this[event] = callback;
    },
    setAttribute(key, value) {
      this[key] = value;
    },
    showModal() {
      this.open = true;
    },
    close(value) {
      this.open = false;
      this.returnValue = value;
      this.onclose();
    },
    querySelectorAll(selector) {
      return this.children.flatMap((child) =>
        child.tag === selector ? [child] : child.querySelectorAll(selector),
      );
    },
  };
}

const device = {
  id: "a".repeat(32),
  name: "pc-12345678",
  label: "办公室",
  code: "AABB1234",
  platform: "Windows",
  state: "pending",
  created: 1000,
  expires: 1900,
};
const snapshot = {
  rows: [device],
  paused: false,
  now: 1050,
  expires: 5000,
  host: "test",
  sha256: "f".repeat(64),
};
const response = (body, status = 200) => ({ ok: status === 200, status, json: async () => body });

async function openDesk(first = response(snapshot), network = false) {
  const markup = network ? asset("network.html") : html;
  const elements = Object.fromEntries(
    [...markup.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, element("div")]),
  );
  const page = {
    ...elements,
    web: element("a"),
    replies: [first],
    calls: [],
    buttons: () => elements.rows.querySelectorAll("button"),
  };
  const document = {
    body: { dataset: { console: "12443" } },
    createElement: element,
    getElementById: (id) => elements[id],
    querySelector: () => element("div"),
    querySelectorAll: () => [page.web],
    addEventListener() {},
  };
  await runInNewContext(network ? asset("network.js") : source, {
    document,
    URL,
    AbortController,
    location: { origin: "https://10.1.0.1:12445" },
    setInterval(callback) {
      page.poll = callback;
    },
    setTimeout(callback) {
      page.timeout = callback;
    },
    clearTimeout() {},
    fetch(path, options) {
      page.calls.push({ path, ...options });
      assert.ok(page.replies.length, "unexpected request " + path);
      const result = page.replies.shift();
      return typeof result === "function" ? result(options) : result;
    },
  });
  return page;
}

test("login and expired sessions hide the approval list", async () => {
  const page = await openDesk(response({}, 401));
  assert.equal(page.web.href, "https://10.1.0.1:12443/");
  assert.equal(page.login.hidden, false);
  assert.equal(page.workspace.hidden, true);
  page.replies.push(response(snapshot), response({}, 401));
  await page.refresh.onclick();
  assert.equal(page.workspace.hidden, false);
  page.query.value = "办公室";
  page.notice.textContent = "previous operation";
  const approve = page.buttons()[1].onclick();
  page.confirm.close("ok");
  await approve;
  assert.equal(page.login.hidden, false);
  assert.equal(page.workspace.hidden, true);
  assert.equal(page.rows.children.length, 0);
  assert.equal(page.query.value, "");
  assert.equal(page.notice.textContent, "");
  assert.equal(page.download.hidden, true);
  assert.equal(page.calls.length, 3);
});

test("duplicate labels require confirmation of the selected identity and code", async () => {
  const second = { ...device, id: "b".repeat(32), name: "pc-87654321", code: "1122ABCD" };
  const page = await openDesk(response({ ...snapshot, rows: [device, second] }));
  page.query.value = "1122 abcd";
  page.query.input();
  assert.equal(page.rows.children.length, 1);
  const cancel = page.buttons()[0].onclick();
  assert.ok(page.hint.textContent.includes(second.name));
  assert.equal(page.pair.textContent, "1122 ABCD");
  page.poll();
  page.confirm.close("cancel");
  await cancel;
  assert.equal(page.calls.length, 1);
  page.replies.push(
    response({ ok: true }),
    response({ ...snapshot, rows: [{ ...second, state: "active" }] }),
  );
  const approve = page.buttons()[1].onclick();
  page.confirm.close("ok");
  await approve;
  const request = page.calls[1];
  assert.equal(request.path, "/api/decision");
  assert.equal(request.headers["X-ET-Control"], "desk");
  assert.deepEqual(JSON.parse(request.body), {
    id: second.id,
    code: second.code,
    action: "approve",
  });
  assert.match(page.notice.textContent, /已批准/);
  page.all.onclick();
  assert.equal(page.buttons().length, 0);
  assert.equal(page.rows.querySelectorAll("span")[0].textContent, "已完成入网");
});

test("stalled reads disable stale actions, then recover on refresh", async () => {
  const page = await openDesk();
  page.replies.push(
    ({ signal }) =>
      new Promise((resolve, reject) =>
        signal.addEventListener("abort", () => reject(signal.reason)),
      ),
  );
  const request = page.refresh.onclick();
  assert.ok(page.buttons().every((b) => b.disabled));
  page.timeout();
  await request;
  assert.match(page.notice.textContent, /管理网/);
  assert.equal(page.download.hidden, true);
  assert.equal(page.rotateBtn.disabled, true);
  page.query.input();
  assert.ok(page.buttons().every((b) => b.disabled));
  page.replies.push(response(snapshot));
  await page.refresh.onclick();
  assert.equal(page.download.hidden, false);
  assert.ok(page.buttons().every((b) => !b.disabled));
});

test("a conflicting decision refreshes the record without repeating the write", async () => {
  const page = await openDesk();
  page.replies.push(response({ message: "申请已处理" }, 409), response({ ...snapshot, rows: [] }));
  const refuse = page.buttons()[0].onclick();
  page.confirm.close("ok");
  await refuse;
  assert.equal(page.calls.length, 3);
  assert.equal(JSON.parse(page.calls[1].body).action, "reject");
  assert.equal(page.calls[2].method, "GET");
  assert.equal(page.rows.children.length, 0);
  assert.equal(page.notice.textContent, "申请已处理");
});

test("a lost write response is never retried or reported as successful", async () => {
  const page = await openDesk();
  page.replies.push(() => {
    throw new TypeError("connection reset");
  }, response(snapshot));
  const rotate = page.rotateBtn.onclick();
  page.confirm.close("ok");
  await rotate;
  assert.equal(page.calls.filter((r) => r.method === "POST").length, 1);
  assert.equal(page.calls.at(-1).method, "GET");
  assert.match(page.notice.textContent, /未能确认/);
  assert.doesNotMatch(page.notice.textContent, /已更换/);
});

test("expired and paused packages show different remedies", async () => {
  const page = await openDesk(response({ ...snapshot, paused: true }));
  assert.ok(page.buttons().every((b) => b.disabled));
  assert.equal(page.download.hidden, true);
  assert.equal(page.rotateBtn.disabled, true);
  page.replies.push(response({ ...snapshot, expires: 1000, rows: [] }));
  await page.refresh.onclick();
  assert.match(page.expiry.textContent, /已过期/);
  assert.equal(page.download.hidden, true);
  assert.equal(page.rotateBtn.disabled, false);
  page.replies.push(response({ ok: true }), response(snapshot));
  const rotate = page.rotateBtn.onclick();
  page.confirm.close("ok");
  await rotate;
  assert.equal(page.calls[2].path, "/api/rotate");
  assert.equal(page.download.hidden, false);
});

const managedDevice = {
  id: "user-1",
  name: "test-machine",
  version: "v1.1.0",
  member: true,
  fresh: true,
  age: 4,
  running: true,
  connected: true,
  ip: "10.240.62.2",
  assigned: "10.240.62.2",
  peers: 1,
  cidr: "10.240.62.0/24",
};
const overview = {
  revision: "first",
  cidr: "10.240.62.0/24",
  web_cidr: "10.240.62.0/24",
  running: true,
  matches: true,
  secure: true,
  relay_peers: 1,
  rollback: false,
  devices: [
    managedDevice,
    { ...managedDevice, id: "second", name: "other-pc", fresh: false, age: 49 },
  ],
};
const submit = (page) => page["confirm-form"].onsubmit({ preventDefault() {} });
const enter = (page, word) => {
  page.verify.value = word;
  page.verify.oninput();
};

test("operations require a session and disable stale or offline rows", async () => {
  const page = await openDesk(response(overview), true);
  assert.equal(page.buttons().length, 4);
  assert.equal(!!page.buttons()[0].disabled, false);
  assert.ok(page.buttons()[2].disabled);
  page.replies.push(response({}, 503), response({}, 401));
  await page.poll();
  assert.equal(page.subnet.disabled, true);
  assert.ok(page.buttons().every((b) => b.disabled));
  await page.refresh.onclick();
  assert.equal(page.workspace.hidden, true);
  assert.equal(page.rows.children.length, 0);
});

test("device restart preserves the chosen identity while the dialog is open", async () => {
  const page = await openDesk(response(overview), true);
  page.buttons()[1].onclick();
  assert.match(page.hint.textContent, /test-machine/);
  enter(page, "restart");
  await submit(page);
  await page.poll();
  assert.equal(page.calls.length, 1);
  enter(page, "RESTART");
  page.replies.push(response({ ok: true }), response(overview));
  await submit(page);
  assert.deepEqual(JSON.parse(page.calls[1].body), {
    action: "restart",
    confirm: "restart",
    device: managedDevice.id,
    revision: "first",
  });
  assert.equal(page.calls[1].path, "/api/control");
});

test("subnet conflict never reports success or repeats a write", async () => {
  const page = await openDesk(response(overview), true);
  page.subnet.onclick();
  enter(page, "CHANGE");
  assert.ok(page.accept.disabled);
  page.next.value = "10.126.126.0/24";
  page.next.oninput();
  page.replies.push(response({ message: "路由冲突" }, 409), response(overview), response(overview));
  await submit(page);
  await page.poll();
  assert.equal(page.calls.filter((x) => x.method === "POST").length, 1);
  assert.equal(page.cidr.textContent, overview.cidr);
  assert.match(page.notice.textContent, /路由冲突/);
});

test("key mismatch offers controlled recovery without exposing a secret", async () => {
  const page = await openDesk(response({ ...overview, matches: false }), true);
  assert.equal(page["restore-key"].hidden, false);
  assert.equal(page["rotate-key"].disabled, true);
  page["restore-key"].onclick();
  assert.match(page.hint.textContent, /泄露/);
  enter(page, "RESTORE");
  page.replies.push(response({ ok: true }), response(overview));
  await submit(page);
  assert.deepEqual(JSON.parse(page.calls[1].body), {
    action: "restore-key",
    confirm: "restore-key",
    revision: "first",
  });
  assert.equal(page["restore-key"].hidden, true);
  assert.equal(page.key.textContent, "已对齐");
});
