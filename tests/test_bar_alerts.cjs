"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const core = require("../ktv_sync/static/bar-alerts.js");
const root = __dirname + "/../ktv_sync/static/";
const source = fs.readFileSync(root + "bar-alerts.js", "utf8");
const tests = [], test = (name, run) => tests.push([name, run]);
function section(start, end, text = source) {
  const first = text.indexOf(start), last = text.indexOf(end, first);
  assert(first >= 0 && last > first, "function boundaries exist");
  return text.slice(first, last);
}
function soundContext(overrides = {}) {
  const ctx = {
    state: "suspended", currentTime: 0, destination: {}, tones: 0, closes: 0,
    async resume() { this.state = "running"; },
    async close() { this.state = "closed"; this.closes++; },
    createOscillator() { return { type: "", frequency: { setValueAtTime() {} }, connect() {}, start: () => { ctx.tones++; }, stop() {}, disconnect() {} }; },
    createGain() { return { gain: { setValueAtTime() {}, linearRampToValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {}, disconnect() {} }; },
    ...overrides,
  }; return ctx;
}
const devices = {
  iphone: { userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148 Safari/604.1", platform: "iPhone", maxTouchPoints: 5 },
  androidPhone: { userAgent: "Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/131.0.0.0 Mobile Safari/537.36", platform: "Linux armv8l", maxTouchPoints: 5, userAgentData: { mobile: true } },
  androidTablet: { userAgent: "Mozilla/5.0 (Linux; Android 14; SM-X710) Chrome/131.0.0.0 Safari/537.36", platform: "Linux armv8l", maxTouchPoints: 5, userAgentData: { mobile: false } },
  ipad: { userAgent: "Mozilla/5.0 (iPad; CPU OS 17_6 like Mac OS X) Mobile/15E148 Safari/604.1", platform: "iPad", maxTouchPoints: 5 },
  desktopIpad: { userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) Version/18.0 Safari/605.1.15", platform: "MacIntel", maxTouchPoints: 5 },
  desktopAndroidTablet: { userAgent: "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36", platform: "Linux x86_64", maxTouchPoints: 5, userAgentData: { mobile: false, platform: "Linux" } },
  mac: { userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/131.0.0.0 Safari/537.36", platform: "MacIntel", maxTouchPoints: 0, userAgentData: { mobile: false } },
  touchWindows: { userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36", platform: "Win32", maxTouchPoints: 10, userAgentData: { mobile: false } },
};
test("phones and Android tablets keep KTV alerts even without a mobile client hint", () => {
  for (const name of ["iphone", "androidPhone", "androidTablet", "ipad"]) assert.equal(core.isMobileOrTablet(devices[name]), true, name);
  assert.equal(core.isMobileOrTablet({ userAgent: "Mozilla/5.0 (iPod touch) Mobile Safari/604.1" }), true);
  assert.equal(core.isMobileOrTablet({ userAgent: "reduced agent", userAgentData: { mobile: true } }), true);
});
test("desktop-mode iPads remain enabled while Macs and touchscreen Windows computers do not", () => {
  assert.equal(core.isMobileOrTablet(devices.desktopIpad), true);
  assert.equal(core.isMobileOrTablet(devices.mac), false);
  assert.equal(core.isMobileOrTablet({ ...devices.mac, maxTouchPoints: 1 }), false);
  assert.equal(core.isMobileOrTablet(devices.touchWindows), false);
  assert.equal(core.isMobileOrTablet(), false);
});
test("Linux desktop-mode Android tablets need both multi-touch and a coarse pointer", () => {
  assert.equal(core.isMobileOrTablet(devices.desktopAndroidTablet, true), true);
  assert.equal(core.isMobileOrTablet(devices.desktopAndroidTablet, false), false);
  assert.equal(core.isMobileOrTablet({ ...devices.desktopAndroidTablet, maxTouchPoints: 0 }, true), false);
  assert.equal(core.isMobileOrTablet({ ...devices.desktopAndroidTablet, maxTouchPoints: 1 }, true), false);
  assert.equal(core.isMobileOrTablet(devices.touchWindows, true), false);
  assert.equal(core.isMobileOrTablet(devices.mac, true), false);
});
function startupFixture({ lyrics = true, device, width = 1440, coarsePointer = false, Channel } = {}) {
  const reachedDom = new Error("reached reminder initialization");
  const counts = { dom: 0, requests: 0, timers: 0, audio: 0, listeners: 0, media: 0 }, handlers = new Map();
  const scope = {
    navigator: device, innerWidth: width, URL, location: { origin: "https://example.test" }, BroadcastChannel: Channel,
    document: { title: "正在唱的歌", baseURI: "https://example.test/ktv/", getElementById: id => lyrics && id === "appShell" ? {} : null,
      createElement() { counts.dom++; throw reachedDom; }, addEventListener() { counts.listeners++; } },
    window: { addEventListener(name, callback) { counts.listeners++; handlers.set(name, callback); }, AudioContext: function () { counts.audio++; },
      matchMedia() { counts.media++; return { matches: coarsePointer }; } },
    fetch() { counts.requests++; }, setTimeout() { counts.timers++; },
  };
  vm.createContext(scope);
  return { counts, scope, reachedDom, emit: detail => handlers.get("ktv-account-change")?.({ detail }), run: () => vm.runInContext(source, scope) };
}
test("computer KTV startup creates no overlay, title counter, audio or polling", () => {
  for (const device of [devices.mac, devices.touchWindows, undefined]) {
    for (const width of [320, 1920]) {
      const f = startupFixture({ device, width }); f.run();
      assert.deepEqual(f.counts, { dom: 0, requests: 0, timers: 0, audio: 0, listeners: 1, media: 1 });
      assert.equal(f.scope.document.title, "正在唱的歌"); assert.equal(f.scope.window.KtvBarAlerts, undefined);
    }
  }
});
test("phone and wide iPad KTV pages continue into the existing reminder initialization", () => {
  for (const device of [devices.iphone, devices.androidTablet, devices.desktopIpad, devices.desktopAndroidTablet]) {
    for (const width of [320, 1366]) {
      const f = startupFixture({ device, width, coarsePointer: true }); assert.throws(f.run, error => error === f.reachedDom);
      assert.equal(f.counts.dom, 1);
    }
  }
});
test("bar menu and admin pages retain their reminder initialization on desktop", () => {
  for (const device of [devices.mac, devices.touchWindows]) {
    const f = startupFixture({ lyrics: false, device }); assert.throws(f.run, error => error === f.reachedDom);
    assert.equal(f.counts.dom, 1); assert.equal(f.counts.media, 0);
  }
});
test("desktop KTV only broadcasts known administrator invalidations without identity data", () => {
  const messages = [], channels = [];
  class Channel {
    constructor(name) { this.name = name; this.closed = false; channels.push(this); }
    postMessage(message) { messages.push(message); }
    close() { this.closed = true; }
  }
  const f = startupFixture({ device: devices.mac, Channel }); f.run();
  const admin = userId => ({ ready: true, isBarAdmin: true, userId, email: "not-forwarded@example.test" });
  f.emit({ ready: false }); f.emit(admin("a")); f.emit(admin("a"));
  assert.equal(messages.length, 0);
  f.emit({ ready: false }); f.emit({ ready: false });
  assert.equal(messages.length, 1);
  f.emit(admin("a")); f.emit(admin("b")); f.emit({ ready: true, isBarAdmin: false, userId: null });
  assert.equal(messages.length, 3);
  for (const message of messages) { assert.deepEqual(Object.keys(message), ["type"]); assert.equal(message.type, "account-change"); }
  assert(channels.every(channel => channel.name === "ktv-bar-alerts:/ktv" && channel.closed));
  assert.equal(f.counts.dom + f.counts.requests + f.counts.timers + f.counts.audio, 0);
});
test("desktop invalidation falls back to the existing timestamp signal when broadcast is unavailable", () => {
  for (const Channel of [undefined, class { constructor() { throw new Error("blocked"); } },
    class { postMessage() { throw new Error("blocked"); } close() {} }]) {
    const writes = []; let accountChange;
    core.forwardAccountInvalidation({ addEventListener: (_name, callback) => { accountChange = callback; } },
      "https://example.test/ktv/index.html", "https://example.test", Channel, (key, value) => writes.push([key, value]));
    accountChange({ detail: { ready: true, isBarAdmin: true, userId: "a" } });
    accountChange({ detail: { ready: true, isBarAdmin: false, userId: null } });
    accountChange({ detail: { ready: true, isBarAdmin: false, userId: null } });
    assert.equal(writes.length, 1);
    assert.equal(writes[0][0], "ktv-bar-alerts:account-signal:v1:" + encodeURIComponent("https://example.test/ktv"));
    assert.match(writes[0][1], /^\d+$/);
  }
});
test("desktop invalidation rejects foreign or ambiguous app roots without requesting app info", () => {
  for (const baseURI of ["https://other.test/ktv/", "https://example.test/nested/ktv/", "https://example.test/ktv%2Fother/", "not a url"]) {
    let listeners = 0;
    core.forwardAccountInvalidation({ addEventListener() { listeners++; } }, baseURI, "https://example.test", undefined, () => { throw new Error("must not write"); });
    assert.equal(listeners, 0);
  }
  let accountChange, written;
  core.forwardAccountInvalidation({ addEventListener: (_name, callback) => { accountChange = callback; } }, "https://example.test/index.html",
    "https://example.test", undefined, key => { written = key; });
  accountChange({ detail: { ready: true, isBarAdmin: true, userId: "a" } }); accountChange({ detail: { ready: false } });
  assert.equal(written, "ktv-bar-alerts:account-signal:v1:" + encodeURIComponent("https://example.test"));
});
test("notification summary requires exact current user and safe counters", () => {
  const data = { userId: "admin-a", pendingCount: 2, preparingCount: 1, totalCount: 10, latestSequence: 12 };
  assert.deepEqual(core.summary(data, "admin-a"), data);
  assert.throws(() => core.summary(data, "admin-b"), error => error.identityMismatch);
  for (const bad of [-1, NaN, Infinity, 1.5, "1", Number.MAX_SAFE_INTEGER + 1])
    assert.throws(() => core.summary({ ...data, latestSequence: bad }, "admin-a"));
});
test("first snapshot is a baseline, status-only changes are not new orders", () => {
  assert.deepEqual(core.observeSequence(null, 80), { first: true, isNew: false, sequence: 80 });
  assert.equal(core.observeSequence(80, 80).isNew, false);
  assert.equal(core.observeSequence(80, 81).isNew, true);
  assert.equal(core.observeSequence(80, 79).isNew, false);
});
test("dynamic song titles preserve a single count prefix and restore on clear", () => {
  const scope = { document: { title: "歌一" }, window: {}, identity: { userId: "a" }, data: { pendingCount: 2 }, stale: false, baseTitle: "歌一", titleFor: core.titleFor };
  vm.createContext(scope); vm.runInContext(section("  function renderTitle()", "  function render()"), scope);
  scope.renderTitle(); assert.equal(scope.document.title, "[吧台 2 待制作] 歌一");
  scope.window.KtvBarAlerts.setTitle("歌二");
  assert.equal(scope.document.title, "[吧台 2 待制作] 歌二");
  scope.data.pendingCount = 3; scope.renderTitle();
  assert.equal(scope.document.title, "[吧台 3 待制作] 歌二");
  scope.identity = null; scope.renderTitle(); assert.equal(scope.document.title, "歌二");
});
test("automatic enable verifies actual running context without a test tone", async () => {
  const ctx = soundContext(), controller = new core.SoundController(() => ctx);
  assert.equal(await controller.enable(), true); assert.equal(controller.running(), true); assert.equal(ctx.tones, 0);
  assert.equal(controller.play(), true); assert.equal(ctx.tones, 2);
});
test("resume failure and still-suspended contexts never report enabled", async () => {
  for (const resume of [async function () { throw new Error("blocked"); }, async function () {}]) {
    const ctx = soundContext({ resume }), controller = new core.SoundController(() => ctx);
    assert.equal(await controller.enable(), false); assert.equal(controller.running(), false); assert.equal(ctx.tones, 0);
  }
});
test("browser suspension and iOS interruption revoke sound until actual resume", async () => {
  for (const state of ["suspended", "interrupted"]) {
    const ctx = soundContext(), controller = new core.SoundController(() => ctx);
    await controller.enable(); ctx.state = state; ctx.onstatechange();
    assert.equal(controller.running(), false); assert.match(controller.message, /轻触页面任意位置/);
    assert.equal(controller.play(), false); assert.equal(await controller.activate({ type: "touchend", isTrusted: true }), true);
    assert.equal(ctx.tones, 0);
  }
});
test("logout during a pending resume cannot reactivate old-account audio", async () => {
  let finish;
  const ctx = soundContext({ resume() { return new Promise(resolve => { finish = () => { this.state = "running"; resolve(); }; }); } });
  const controller = new core.SoundController(() => ctx);
  const enabling = controller.enable(); controller.disable(); finish();
  assert.equal(await enabling, false); assert.equal(controller.running(), false); assert.equal(ctx.tones, 0);
});
test("audio-node errors revoke sound and report a retry state", async () => {
  const ctx = soundContext({ createOscillator() { throw new Error("device closed"); } });
  const controller = new core.SoundController(() => ctx);
  assert.equal(await controller.enable(), true); assert.equal(controller.play(), false);
  assert.equal(controller.running(), false); assert.match(controller.message, /重试/); assert.equal(ctx.closes, 1);
});
test("a trusted gesture retries an indefinitely pending autoplay resume without a tone", async () => {
  let resumes = 0;
  const ctx = soundContext({ resume() { resumes++; if (resumes === 1) return new Promise(() => {}); this.state = "running"; return Promise.resolve(); } });
  const controller = new core.SoundController(() => ctx), first = controller.enable();
  assert.equal(controller.running(), false); assert.equal(controller.enable(), first); assert.equal(resumes, 1);
  assert.equal(await controller.activate({ type: "click", isTrusted: true }), true);
  assert.equal(resumes, 2); assert.equal(ctx.tones, 0); assert.equal(controller.running(), true);
});
test("synthetic events and non-activation keys cannot initialize audio", async () => {
  let contexts = 0; const controller = new core.SoundController(() => { contexts++; return soundContext(); });
  for (const event of [{ type: "click", isTrusted: false }, { type: "touchend" }, { type: "mousemove", isTrusted: true },
    { type: "keydown", isTrusted: true, key: "Escape" }, { type: "keydown", isTrusted: true, key: "a", ctrlKey: true },
    { type: "keydown", isTrusted: true, key: "a", repeat: true }]) assert.equal(controller.activate(event), undefined);
  assert.equal(contexts, 0);
  assert.equal(await controller.activate({ type: "keydown", isTrusted: true, key: "Enter" }), true);
  assert.equal(contexts, 1);
});
test("old resume callbacks and state changes cannot overwrite a new-account controller", async () => {
  let finish; const oldContext = soundContext({ resume() { return new Promise(resolve => { finish = resolve; }); } });
  const newContext = soundContext(); let first = true;
  const controller = new core.SoundController(() => { if (first) { first = false; return oldContext; } return newContext; });
  const oldPromise = controller.enable(), oldStateChange = oldContext.onstatechange;
  controller.disable(); assert.equal(await controller.enable(), true);
  oldContext.state = "suspended"; oldStateChange(); finish(); await oldPromise;
  assert.equal(controller.context, newContext); assert.equal(controller.running(), true);
  assert.equal(oldContext.tones + newContext.tones, 0);
});
test("two tabs serialize and sound a sequence only once", async () => {
  let marker = 1, tones = 0, chain = Promise.resolve();
  const exclusive = callback => { const next = chain.then(callback); chain = next.catch(() => {}); return next; };
  const args = { sequence: 2, exclusive, current: () => true, eligible: () => true, read: () => marker,
    write: value => { marker = value; }, play: () => { tones++; return true; }, committed() {} };
  const results = await Promise.all([core.claimSound(args), core.claimSound(args)]);
  assert.deepEqual(results, [true, false]); assert.equal(tones, 1); assert.equal(marker, 2);
  assert.equal(await core.claimSound(args), false); assert.equal(tones, 1);
});
test("a stale queued lock callback neither sounds nor writes a marker", async () => {
  let current = true, run, writes = 0, tones = 0;
  const waiting = core.claimSound({ sequence: 2, exclusive: cb => new Promise(resolve => { run = () => resolve(cb()); }), current: () => current,
    eligible: () => true, read: () => 1, write: () => writes++, play: () => { tones++; return true; }, committed() {} });
  current = false; run(); assert.equal(await waiting, false); assert.equal(writes, 0); assert.equal(tones, 0);
});
test("failed audio playback never consumes a new-order marker", async () => {
  let marker = 1;
  const args = { sequence: 2, exclusive: cb => cb(), current: () => true, eligible: () => true, read: () => marker,
    write: value => { marker = value; }, play: () => false, committed() {} };
  assert.equal(await core.claimSound(args), false); assert.equal(marker, 1);
});
test("eligibility is rechecked after reading shared storage", async () => {
  let eligible = true, played = false;
  const result = await core.claimSound({ sequence: 2, exclusive: cb => cb(), current: () => true, eligible: () => eligible,
    read: () => { eligible = false; return 1; }, write() { throw new Error("must not write"); }, play() { played = true; }, committed() {} });
  assert.equal(result, false); assert.equal(played, false);
});
function soundScope({ hidden = true, focused = false, locks = true, running = true, shared = { marker: 1, sounds: 0 } } = {}) {
  const scope = {
    navigator: { locks: locks ? { request: async (_key, _options, callback) => callback({}) } : undefined },
    storageHealthy: true, disposed: false, document: { hidden, hasFocus: () => focused },
    sound: { running: () => running, play: () => { shared.sounds++; return true; } },
    soundBusy: false, soundFloor: 1, epoch: 3, identity: { userId: "a" },
    scopeKey: () => "origin:/ktv:a", readMarker: () => shared.marker,
    writeMarker: (_key, value) => { shared.marker = value; }, publish() {}, claimSound: core.claimSound,
  };
  vm.createContext(scope); vm.runInContext(section("  function canSound()", "  async function tick()"), scope);
  return { scope, shared };
}
test("a running background page may sound under Web Locks, visible tab then deduplicates", async () => {
  const shared = { marker: 1, sounds: 0 };
  const hidden = soundScope({ hidden: true, shared }), visible = soundScope({ hidden: false, focused: true, shared });
  await hidden.scope.soundFor(2, 3, "a"); await visible.scope.soundFor(2, 3, "a");
  assert.equal(shared.sounds, 1); assert.equal(shared.marker, 2);
});
test("a suspended background page leaves the marker for an eligible foreground tab", async () => {
  const shared = { marker: 1, sounds: 0 };
  await soundScope({ hidden: true, running: false, shared }).scope.soundFor(2, 3, "a");
  assert.equal(shared.marker, 1);
  await soundScope({ hidden: false, focused: true, shared }).scope.soundFor(2, 3, "a");
  assert.equal(shared.marker, 2); assert.equal(shared.sounds, 1);
});
test("without locks only a visible focused page can sound", async () => {
  for (const options of [{ hidden: true, focused: true }, { hidden: false, focused: false }]) {
    const f = soundScope({ ...options, locks: false }); await f.scope.soundFor(2, 3, "a"); assert.equal(f.shared.sounds, 0);
  }
  const active = soundScope({ hidden: false, focused: true, locks: false });
  await active.scope.soundFor(2, 3, "a"); assert.equal(active.shared.sounds, 1);
});
test("the first-entry sound floor prevents history from sounding", async () => {
  const f = soundScope({ hidden: false, focused: true }); f.scope.soundFloor = 80;
  await f.scope.soundFor(80, 3, "a"); assert.equal(f.shared.sounds, 0);
  await f.scope.soundFor(81, 3, "a"); assert.equal(f.shared.sounds, 1);
});
test("sound markers are isolated by user, app base and origin", () => {
  const scope = { identity: { userId: "a" }, location: { origin: "https://example.test" }, base: "/ktv" };
  vm.createContext(scope); vm.runInContext(section("  function scopeKey(", "  function authSignalKey()"), scope);
  const first = scope.scopeKey(); scope.identity.userId = "b"; const second = scope.scopeKey();
  scope.base = "/other"; const third = scope.scopeKey(); scope.location.origin = "https://second.test"; const fourth = scope.scopeKey();
  assert.equal(new Set([first, second, third, fourth]).size, 4);
});
function tickFixture(json) {
  const scope = {
    disposed: false, inFlight: false, rerunSoon: false, base: "/ktv", epoch: 3,
    identity: { userId: "a" }, identityCheckedAt: Date.now(), data: null, observedSequence: null, soundFloor: null, stale: false,
    document: { hidden: false }, resolveBase: async () => "/ktv", verifyIdentity: async () => true,
    json, summary: core.summary, observeSequence: core.observeSequence, render() {}, visualNotice() { scope.visuals++; },
    visuals: 0, soundFor: async () => { scope.sounds++; }, sounds: 0, enables: 0, sound: { enable() { scope.enables++; return new Promise(() => {}); } },
    scheduled: [], schedule: value => { scope.scheduled.push(value); },
    clear: () => { scope.identity = null; scope.data = null; scope.epoch++; },
  };
  vm.createContext(scope); vm.runInContext(section("  async function tick()", "  function schedule("), scope);
  return scope;
}
const data = seq => ({ userId: "a", pendingCount: 2, preparingCount: 0, totalCount: seq, latestSequence: seq });
test("first notification poll establishes a baseline without playing historical orders", async () => {
  const f = tickFixture(async () => data(10)); await f.tick();
  assert.equal(f.observedSequence, 10); assert.equal(f.soundFloor, 10); assert.equal(f.visuals, 0); assert.equal(f.sounds, 0);
  assert.equal(f.enables, 1); assert.equal(f.inFlight, false); assert.equal(f.scheduled.at(-1), 5000);
});
test("private notification failure or no verified admin never initializes audio", async () => {
  for (const status of [401, 403]) {
    const f = tickFixture(async () => { throw Object.assign(new Error("not authorized"), { status }); });
    await f.tick(); assert.equal(f.enables, 0); assert.equal(f.identity, null);
  }
  const f = tickFixture(async () => { throw new Error("must not fetch notifications"); });
  f.identity = null; await f.tick(); assert.equal(f.enables, 0);
});
test("page activation requires live verified reminder state and does not skip pending orders", () => {
  const events = [], scope = { identity: { userId: "a" }, data: data(11), stale: false, disposed: false, soundFloor: 10,
    sound: { activate: event => events.push(event) } };
  vm.createContext(scope); vm.runInContext(section("  function activateSound(", "  function listenForSound("), scope);
  const event = { type: "click", isTrusted: true }; scope.activateSound(event);
  assert.equal(events.length, 1); assert.equal(scope.soundFloor, 10);
  for (const [key, value] of [["identity", null], ["data", null], ["stale", true], ["disposed", true]]) {
    const saved = scope[key]; scope[key] = value; scope.activateSound(event); scope[key] = saved;
  }
  assert.equal(events.length, 1);
});
test("sound gesture listeners are removable for pagehide and never block page interaction", () => {
  const changes = [], scope = { document: {
    addEventListener: (...args) => changes.push(["add", ...args]), removeEventListener: (...args) => changes.push(["remove", ...args]),
  }, activateSound() {} };
  vm.createContext(scope); vm.runInContext(section("  function listenForSound(", "  listenForSound(true)"), scope);
  scope.listenForSound(true); scope.listenForSound(false);
  assert.deepEqual(changes.map(change => change.slice(0, 2)), [["add", "click"], ["add", "touchend"], ["add", "keydown"], ["remove", "click"], ["remove", "touchend"], ["remove", "keydown"]]);
  for (const [, , callback, options] of changes) { assert.equal(callback, scope.activateSound); assert.equal(options.capture, true); assert.equal(options.passive, true); }
  assert.match(section('  window.addEventListener("pagehide"', '  schedule(0);\n})();'), /listenForSound\(false\)/);
  assert.match(section('  window.addEventListener("pageshow"', '  schedule(0);\n})();'), /listenForSound\(true\)/);
});
test("new order sequence alerts even when pending count is unchanged", async () => {
  let sequence = 10; const f = tickFixture(async () => data(sequence));
  await f.tick(); sequence = 11; await f.tick();
  assert.equal(f.visuals, 1); assert.equal(f.data.pendingCount, 2);
  await f.tick(); assert.equal(f.visuals, 1);
});
test("late previous-account notification responses cannot repopulate a cleared account", async () => {
  let finish; const f = tickFixture(() => new Promise(resolve => { finish = resolve; }));
  const request = f.tick(); await new Promise(resolve => setImmediate(resolve)); f.clear(); finish(data(10)); await request;
  assert.equal(f.identity, null); assert.equal(f.data, null); assert.equal(f.visuals, 0); assert.equal(f.sounds, 0);
});
test("a mismatched server user clears private reminder state", async () => {
  const f = tickFixture(async () => ({ ...data(10), userId: "other" })); await f.tick();
  assert.equal(f.identity, null); assert.equal(f.data, null);
});
test("notification failure is recoverable without treating a retry as a new order", async () => {
  let failed = false;
  const f = tickFixture(async () => { if (failed) throw new Error("offline"); return data(10); });
  await f.tick(); failed = true; await f.tick(); assert.equal(f.stale, true);
  failed = false; await f.tick(); assert.equal(f.stale, false); assert.equal(f.visuals, 0);
});
test("an identity invalidation during a request schedules an immediate retry", async () => {
  const f = tickFixture(async () => data(10)); f.rerunSoon = true; await f.tick();
  assert.equal(f.scheduled.at(-1), 0);
});
test("account lifecycle events contain only minimal identity flags", () => {
  for (const [file, start, end, scope] of [
    ["bar.js", "  function publishAccountState()", "  function setAccount(", { state: { accountReady: true, account: { user: { id: "a", email: "private@example.test" }, csrfToken: "private-csrf", isBarAdmin: true } } }],
    ["app.js", "  function publishAccountState(", "  function clearAccountSession()", { accountReady: true, account: { user: { id: "a", email: "private@example.test" }, csrfToken: "private-csrf", isBarAdmin: true } }],
  ]) {
    let received;
    scope.window = { dispatchEvent: event => { received = event; } };
    scope.CustomEvent = class { constructor(type, options) { this.type = type; this.detail = options.detail; } };
    vm.createContext(scope); vm.runInContext(section(start, end, fs.readFileSync(root + file, "utf8")), scope);
    scope.publishAccountState(); assert.deepEqual(Object.keys(received.detail).sort(), ["isBarAdmin", "ready", "userId"]);
    assert.equal(received.type, "ktv-account-change"); assert.equal(received.detail.isBarAdmin, true);
    assert(!JSON.stringify(received).includes("private"));
  }
});
test("resource integration reaches KTV, bar and bar admin without OS notification permission", () => {
  for (const name of ["index.html", "bar.html", "bar-admin.html"]) {
    const html = fs.readFileSync(root + name, "utf8"); assert(html.includes("bar-alerts.css")); assert(html.includes("bar-alerts.js"));
  }
  const ktv = fs.readFileSync(root + "index.html", "utf8");
  assert(ktv.includes("fullscreen-cursor.css")); assert(ktv.includes("fullscreen-cursor.js"));
  assert(!source.includes("Notification.requestPermission"));
  assert(!source.includes("innerHTML")); assert(!source.includes("csrfToken")); assert(!source.includes("owner@example.com"));
  assert(!source.includes("soundButton")); assert(source.includes('node("span", "ktv-bar-alerts-sound-status"'));
});
(async () => {
  for (const [name, run] of tests) { await run(); console.log("PASS " + name); }
  console.log(tests.length + " bar alert tests passed");
})().catch(error => { console.error(error); process.exitCode = 1; });

