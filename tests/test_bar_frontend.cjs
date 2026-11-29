"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const core = require("../ktv_sync/static/bar.js");
const source = fs.readFileSync(__dirname + "/../ktv_sync/static/bar.js", "utf8");
const tests = [];
const test = (name, run) => tests.push([name, run]);
const drinks = Array.from({ length: 14 }, (_, i) => ({ id: "drink-" + i, name: "酒 " + i }));
function section(start, end) {
  const first = source.indexOf(start), last = source.indexOf(end, first);
  assert(first >= 0 && last > first, "function boundaries exist");
  return source.slice(first, last);
}
test("saved drafts reject unknown drinks and malformed quantities", () => {
  assert.deepEqual(core.validCart({ "drink-0": 2, missing: 1, "drink-1": 0, "drink-2": 7, "drink-3": true, "drink-4": 1.5 }, drinks), { "drink-0": 2 });
});
test("draft recovery never exceeds twelve cups or ten kinds", () => {
  const cart = core.validCart(Object.fromEntries(drinks.map(d => [d.id, 1])), drinks);
  assert.equal(Object.keys(cart).length, 10);
  const many = core.validCart({ "drink-0": 6, "drink-1": 6, "drink-2": 1 }, drinks);
  assert.equal(core.totalCups(many), 12); assert(!Object.hasOwn(many, "drink-2"));
});
test("order payload sorts identifiers and contains no supplied identity or price", () => {
  assert.deepEqual(core.orderBody({ z: 1, a: 2 }, "  不要蛋清  "), { items: [{ drinkId: "a", quantity: 2 }, { drinkId: "z", quantity: 1 }], note: "不要蛋清" });
});
test("menu photos use versioned same-origin paths and reject unsafe or missing metadata", () => {
  const drink = { id: "gin-tonic", name: "金汤力", glass: "高球杯", imageVersion: "0123456789abcdef" };
  assert.deepEqual(core.drinkImage(drink, "/ktv"), {
    src: "/ktv/bar/drinks/gin-tonic.webp?v=0123456789abcdef",
    alt: "金汤力，盛在高球杯中", width: 768, height: 768,
  });
  for (const bad of ["../config", "https://elsewhere.test/picture", "gin-tonic?secret=1"])
    assert.equal(core.drinkImage({ ...drink, id: bad }, "/ktv"), null);
  assert.equal(core.drinkImage({ ...drink, imageVersion: "" }, "/ktv"), null);
  assert.equal(core.drinkImage(drink, "//elsewhere.test"), null);
});
function menuFixture() {
  class Node {
    constructor(tag, className, text) { this.tag = tag; this.className = className; this.textContent = text; this.children = []; this.events = {}; this.hidden = false; this.classList = { add() {} }; }
    append(...items) { this.children.push(...items); }
    appendChild(item) { this.children.push(item); }
    replaceChildren(...items) { this.children = items; }
    setAttribute(key, value) { this[key] = value; }
    addEventListener(name, callback) { this.events[name] = callback; }
  }
  const menu = JSON.parse(fs.readFileSync(__dirname + "/../ktv_sync/bar_menu.json", "utf8"));
  for (const drink of menu.drinks) drink.imageVersion = "0123456789abcdef";
  const nodes = { menuGrid: new Node("div"), menuCount: new Node("span") }, selections = [];
  const scope = { state: { menu, category: "all", cart: {}, submitting: false, attempt: null }, base: "/ktv",
    $: id => nodes[id], el: (tag, cls, text) => new Node(tag, cls, text), drinkImage: core.drinkImage,
    button: (text, cls, action, label) => { const node = new Node("button", cls, text); node.label = label; node.events.click = action; return node; },
    changeCount: (id, delta) => selections.push([id, delta]),
  };
  vm.createContext(scope); vm.runInContext(section("  function renderMenu()", "  function renderCart()"), scope);
  scope.renderMenu();
  return { menu, nodes, selections };
}
test("all eighteen menu cards retain recipes and order actions beside accessible lazy photos", () => {
  const f = menuFixture(), cards = f.nodes.menuGrid.children, paths = new Set();
  assert.equal(cards.length, 18);
  cards.forEach((card, i) => {
    const drink = f.menu.drinks[i], [frame, heading, meta, ingredients, actions] = card.children;
    const image = frame.children.find(node => node.tag === "img");
    assert.equal(image.src, "/ktv/bar/drinks/" + drink.id + ".webp?v=0123456789abcdef");
    paths.add(image.src); assert(image.alt.includes(drink.name)); assert(image.alt.includes(drink.glass));
    assert.equal(image.width, 768); assert.equal(image.height, 768);
    assert.equal(image.loading, "lazy"); assert.equal(image.decoding, "async");
    assert.equal(ingredients.children.length, drink.ingredients.length);
    ingredients.children.forEach((row, n) => assert.equal(row.children[1].textContent, drink.ingredients[n].amount));
    actions.children[1].events.click();
    assert.deepEqual(f.selections[i], [drink.id, 1]);
  });
  assert.equal(paths.size, 18);
});
test("a failed photo keeps its reserved frame, recipe and selection button", () => {
  const f = menuFixture(), card = f.nodes.menuGrid.children[0], frame = card.children[0];
  const fallback = frame.children.find(node => node.className === "drink-photo-fallback");
  const image = frame.children.find(node => node.tag === "img"), childCount = frame.children.length;
  image.events.load(); assert.equal(fallback.hidden, true);
  image.events.error(); assert.equal(image.hidden, true); assert.equal(fallback.hidden, false);
  assert.equal(card.children[0], frame); assert.equal(frame.children.length, childCount);
  card.children[4].children[1].events.click(); assert.deepEqual(f.selections[0], ["gin-tonic", 1]);
});
test("exactly the four requested drinks receive the recommendation ribbon", () => {
  const f = menuFixture(), marked = [];
  f.nodes.menuGrid.children.forEach((card, index) => {
    const ribbon = card.children[0].children.find(node => node.className === "drink-ribbon");
    if (!ribbon) return;
    assert.equal(ribbon.children[0].textContent, "女生推荐");
    marked.push(f.menu.drinks[index].id);
  });
  assert.deepEqual(marked, ["gin-tonic", "tequila-sunrise", "mojito", "pina-colada"]);
});
test("ambiguous retries preserve the same request id", () => {
  const body = core.orderBody({ "drink-0": 2 }, "");
  const first = core.retryAttempt(null, body, "user-a", () => "first-key");
  const again = core.retryAttempt(first, body, "user-a", () => { throw new Error("must not generate second key"); });
  assert.strictEqual(again, first);
});
test("an unresolved attempt cannot silently move to another account or body", () => {
  const body = core.orderBody({ "drink-0": 1 }, "");
  const first = core.retryAttempt(null, body, "user-a", () => "first-key");
  assert.throws(() => core.retryAttempt(first, body, "user-b", () => "x"), /账号/);
  assert.throws(() => core.retryAttempt(first, core.orderBody({ "drink-1": 1 }, ""), "user-a", () => "x"), /原点单/);
});
test("valid stored pending attempts survive reload while malformed ones are rejected", () => {
  const body = core.orderBody({ "drink-0": 1 }, "少甜");
  const attempt = core.retryAttempt(null, body, "user-a", () => "saved-key");
  assert.deepEqual(core.validAttempt(attempt, drinks), attempt);
  assert.equal(core.validAttempt({ ...attempt, signature: "wrong" }, drinks), null);
  assert.equal(core.validAttempt({ ...attempt, payload: { ...attempt.payload, requestId: "<bad>" } }, drinks), null);
  assert.equal(core.validAttempt({ ...attempt, payload: { ...attempt.payload, items: [{ drinkId: "drink-0", quantity: 1 }, { drinkId: "drink-0", quantity: 1 }] } }, drinks), null);
});
test("paginated orders deduplicate ids while taking newer versions", () => {
  assert.deepEqual(core.mergeOrders([{ id: "a", version: 1 }], [{ id: "a", version: 2 }, { id: "b", version: 0 }]), [{ id: "a", version: 2 }, { id: "b", version: 0 }]);
});
test("terminal order states expose no management actions", () => {
  assert.deepEqual(core.allowedActions("pending"), ["preparing", "completed", "cancelled"]);
  assert.deepEqual(core.allowedActions("preparing"), ["completed", "cancelled"]);
  for (const state of ["completed", "cancelled", "unknown"]) assert.deepEqual(core.allowedActions(state), []);
});
function submitFixture(post) {
  const nodes = {};
  const messages = [];
  const state = { accountReady: true, account: { user: { id: "user-a" } }, cart: { "drink-0": 1 }, note: "少甜", attempt: null, submitting: false };
  let counter = 0, saved = 0;
  const scope = { state, retryAttempt: core.retryAttempt, orderBody: core.orderBody, totalCups: core.totalCups,
    newId: () => "id-" + ++counter, post, writeDraft: () => saved++, renderCart() {}, renderMenu() {},
    $: id => nodes[id] ||= { value: "少甜", disabled: false, textContent: "" },
    status: (node, message) => { node.textContent = message; messages.push(message); },
    closeDialog() {}, openDialog() {}, toast() {}, loadOrders: async () => {},
  };
  vm.createContext(scope);
  vm.runInContext(section("  async function submitOrder()", "  function timeLabel("), scope);
  return { scope, state, nodes, messages, saved: () => saved };
}
test("double click creates one pending request and success clears the draft", async () => {
  let finish; const calls = [];
  const f = submitFixture((path, payload) => { calls.push({ path, payload }); return new Promise(resolve => { finish = resolve; }); });
  const active = f.scope.submitOrder(); await f.scope.submitOrder();
  assert.equal(calls.length, 1); assert.equal(f.state.submitting, true);
  assert.equal(calls[0].path, "/api/bar/orders"); assert.deepEqual(Object.keys(calls[0].payload).sort(), ["items", "note", "requestId"]);
  finish({ ok: true }); await active;
  assert.equal(f.state.attempt, null); assert.equal(core.totalCups(f.state.cart), 0); assert.equal(f.state.note, ""); assert.equal(f.state.submitting, false);
});
test("lost response keeps the draft and exact id for retry", async () => {
  const calls = [];
  const f = submitFixture(async (path, body) => { calls.push({ ...body }); if (calls.length === 1) throw new Error("network down"); return { ok: true }; });
  await f.scope.submitOrder();
  assert.equal(f.state.attempt.payload.requestId, "id-1"); assert.equal(f.state.cart["drink-0"], 1);
  assert(f.messages.some(message => /不会重复/.test(message)));
  await f.scope.submitOrder(); assert.equal(calls[0].requestId, calls[1].requestId); assert.equal(f.state.attempt, null);
});
test("definitive validation failure allows correcting the order", async () => {
  const f = submitFixture(async () => { const error = new Error("备注过长"); error.status = 400; error.code = "invalid_note"; throw error; });
  await f.scope.submitOrder(); assert.equal(f.state.attempt, null); assert.equal(f.state.cart["drink-0"], 1);
});
test("timeout then auth rejection preserves the original attempt through re-login", async () => {
  for (const authStatus of [401, 403]) {
    const ids = [];
    const f = submitFixture(async (_path, body) => {
      ids.push(body.requestId);
      if (ids.length === 1) throw new Error("response lost after possible commit");
      if (ids.length === 2) { const error = new Error("login expired"); error.status = authStatus; throw error; }
      return { ok: true };
    });
    await f.scope.submitOrder();
    await f.scope.submitOrder();
    assert.equal(f.state.attempt.payload.requestId, "id-1");
    f.state.account.user = { id: "user-b" };
    await f.scope.submitOrder();
    assert.equal(ids.length, 2, "a different account must never send the old intent");
    f.state.account.user = { id: "user-a" };
    await f.scope.submitOrder();
    assert.deepEqual(ids, ["id-1", "id-1", "id-1"]);
    assert.equal(f.state.attempt, null);
  }
});
test("validation rejection after a lost response does not abandon an ambiguous original order", async () => {
  let count = 0;
  const f = submitFixture(async () => {
    if (++count === 1) throw new Error("response lost");
    const error = new Error("menu changed"); error.status = 400; error.code = "invalid_order"; throw error;
  });
  await f.scope.submitOrder(); await f.scope.submitOrder();
  assert.equal(f.state.attempt.payload.requestId, "id-1");
});
test("anonymous submit does not make a network request", async () => {
  let calls = 0; const f = submitFixture(async () => { calls++; });
  f.state.account.user = null; await f.scope.submitOrder(); assert.equal(calls, 0);
});
function requestFixture(fetch) {
  let expired = 0;
  const scope = { state: { epoch: 1, account: { csrfToken: "session-csrf" } }, base: "/ktv",
    Headers, AbortController, setTimeout, clearTimeout, fetch,
    expireAccount: () => expired++, refreshAccount: async () => {},
  };
  vm.createContext(scope);
  vm.runInContext(section("  async function request(", "  const post ="), scope);
  return { scope, expired: () => expired };
}
test("mutations use same-origin credentials and session CSRF", async () => {
  let captured;
  const f = requestFixture(async (url, options) => { captured = { url, options }; return { ok: true, json: async () => ({ ok: true }) }; });
  await f.scope.request("/api/bar/orders", { method: "POST", body: "{}" });
  assert.equal(captured.url, "/ktv/api/bar/orders");
  assert.equal(captured.options.credentials, "same-origin");
  assert.equal(captured.options.headers.get("X-KTV-CSRF"), "session-csrf");
  assert.equal(captured.options.headers.get("Content-Type"), "application/json");
});
test("login expiration only invalidates the account that initiated the request", async () => {
  let respond;
  const f = requestFixture(() => new Promise(resolve => { respond = resolve; }));
  const pending = f.scope.request("/api/bar/orders");
  f.scope.state.epoch++;
  respond({ ok: false, status: 401, json: async () => ({ code: "login_required", error: "login expired" }) });
  await assert.rejects(pending);
  assert.equal(f.expired(), 0);
});
test("current session expiration clears private views through account expiration", async () => {
  const f = requestFixture(async () => ({ ok: false, status: 401, json: async () => ({ code: "login_required", error: "login expired" }) }));
  await assert.rejects(f.scope.request("/api/bar/orders"));
  assert.equal(f.expired(), 1);
});
test("pages contain no hardcoded admin identity or raw HTML injection surfaces", () => {
  assert(!source.includes("innerHTML"));
  assert(!source.includes("owner@example.com"));
  const root = __dirname + "/../ktv_sync/static/";
  for (const name of ["bar.html", "bar-admin.html"]) {
    const html = fs.readFileSync(root + name, "utf8");
    assert(html.includes('meta name="ktv-base-path" content="__KTV_BASE_PATH__"'));
    assert(html.includes('id="accountDialog"')); assert(!html.includes("¥"));
  }
  assert(fs.readFileSync(root + "index.html", "utf8").includes('class="bar-open-link" href="bar/"'));
});
(async () => {
  for (const [name, run] of tests) { await run(); console.log("PASS " + name); }
  console.log(tests.length + " bar frontend tests passed");
})().catch(error => { console.error(error); process.exitCode = 1; });

