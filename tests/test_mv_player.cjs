"use strict";
// Run with: node tests/test_mv_player.cjs. No network, browser, or phone is used.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { Player, defaultEnabled, ContextContinuity } = require("../ktv_sync/static/mv-player.js");

const tests = [];
const test = (name, body) => tests.push([name, body]);
const flush = async () => { for (let i = 0; i < 8; i += 1) await Promise.resolve(); };
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return { promise, resolve, reject }; };
const context = (extra = {}) => ({ serverSessionId: "session-a", trackGeneration: 1, trackKey: "song-a", metadataKey: "title-a|artist-a", durationMs: 200000, state: "PLAYING", positionMs: 12000, speed: 1, connected: true, fresh: true, visible: true, ...extra });
const ready = (c, extra = {}) => ({ ...c, status: "ready", url: "https://test.vod.126.net/video.mp4", id: "mv-a", provider: "netease", match: "linked", ...extra });

class FakeVideo {
  constructor() {
    this.handlers = new Map(); this.paused = true; this.muted = false; this.defaultMuted = false; this.volume = 1;
    this.readyState = 0; this.duration = 200; this.playbackRate = 1; this.seeking = false; this._time = 0; this._src = "";
    this.seeks = []; this.playCalls = 0; this.pauseCalls = 0; this.playBehavior = null; this.attributes = {};
    this.buffered = { length: 1, start: () => 0, end: () => 200 };
  }
  addEventListener(name, fn) { if (!this.handlers.has(name)) this.handlers.set(name, new Set()); this.handlers.get(name).add(fn); }
  removeEventListener(name, fn) { this.handlers.get(name)?.delete(fn); }
  emit(name) { for (const fn of [...(this.handlers.get(name) || [])]) fn({ target: this }); }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; if (name === "src") this._src = ""; }
  set src(value) { assert.equal(this.muted, true); assert.equal(this.defaultMuted, true); assert.equal(this.volume, 0); this._src = value; }
  get src() { return this._src; }
  set currentTime(value) { this._time = value; this.seeks.push(value); this.seeking = true; }
  get currentTime() { return this._time; }
  finishSeek() { this.seeking = false; this.emit("seeked"); }
  load() { if (!this._src) this.readyState = 0; }
  pause() { this.paused = true; this.pauseCalls += 1; }
  play() {
    assert.equal(this.muted, true); assert.equal(this.defaultMuted, true); assert.equal(this.volume, 0);
    this.playCalls += 1; this.paused = false;
    if (this.playBehavior) return this.playBehavior();
    this.emit("playing"); return Promise.resolve();
  }
  loadFrames() { this.readyState = 1; this.emit("loadedmetadata"); this.readyState = 4; this.emit("canplay"); if (this.seeking) this.finishSeek(); }
}

function harness(resolver, createVideo) {
  let time = 1000, serial = 0;
  const timers = new Map(), requests = [], videos = [], statuses = [], visible = [], unmounted = [];
  const player = new Player({
    now: () => time,
    setTimeout: (fn, delay) => { const id = ++serial; timers.set(id, { fn, due: time + delay }); return id; },
    clearTimeout: (id) => timers.delete(id),
    fetchMetadata: (c, signal) => { requests.push({ context: c, signal }); return resolver ? resolver(c, signal, requests.length) : Promise.resolve(ready(c)); },
    createVideo: () => { const video = createVideo ? createVideo() : new FakeVideo(); videos.push(video); return video; },
    mountVideo() {}, unmountVideo: (video) => unmounted.push(video),
    onStatus: (value) => statuses.push(value), onVisibility: (value) => visible.push(value),
  });
  return {
    player, requests, videos, statuses, visible, unmounted, timers,
    get status() { return statuses.at(-1); }, get shown() { return visible.at(-1) === true; },
    advance(ms) {
      const end = time + ms;
      for (;;) {
        const due = [...timers.entries()].filter(([, item]) => item.due <= end).sort((a, b) => a[1].due - b[1].due)[0];
        if (!due) break;
        time = due[1].due; timers.delete(due[0]); due[1].fn();
      }
      time = end;
    },
    async start(c = context()) { player.update(c); player.setEnabled(true); await flush(); const video = videos.at(-1); if (video) { video.loadFrames(); await flush(); } return video; },
  };
}

test("mobile and desktop defaults, data/motion limits, and saved device override", () => {
  for (const width of [390, 768, 899, 1280]) assert.equal(defaultEnabled({ width }), true);
  for (const opts of [{ width: 390, saveData: true }, { width: 1280, saveData: true }, { width: 1280, reducedMotion: true }]) assert.equal(defaultEnabled(opts), false);
  assert.equal(defaultEnabled({ saved: "true", width: 390, saveData: true, reducedMotion: true }), true);
  assert.equal(defaultEnabled({ saved: "false", width: 1920 }), false);
  assert.equal(defaultEnabled({ saved: "false", width: 390 }), false);
});

test("disabled player never looks up or mounts video", async () => {
  const h = harness(); h.player.update(context()); await flush(); assert.equal(h.requests.length, 0); assert.equal(h.videos.length, 0);
});

test("source and every play are muted before loading; clock uses seconds", async () => {
  const h = harness(); const video = await h.start(); assert.equal(video.currentTime, 12); assert.equal(h.shown, true);
  assert.equal(video.controls, false); assert.equal(video.loop, false); assert.equal(video.playsInline, true);
  assert.equal(video.disablePictureInPicture, true);
  assert.equal(video.attributes.disablepictureinpicture, "");
  video.muted = false; video.defaultMuted = false; video.volume = 1; video.emit("volumechange");
  assert.equal(video.muted, true); assert.equal(video.defaultMuted, true); assert.equal(video.volume, 0);
});

test("phone speed changes playbackRate, never scales the video timeline", async () => {
  const h = harness(); const video = await h.start(context({ speed: 2, positionMs: 60000 }));
  assert.equal(video.currentTime, 60); assert.equal(video.playbackRate, 2);
});

test("steady clock does not seek every animation frame", async () => {
  const h = harness(); const video = await h.start(); const count = video.seeks.length;
  for (let i = 1; i <= 60; i += 1) { h.advance(16); video._time = 12 + i * .016; h.player.update(context({ positionMs: 12000 + i * 16 })); }
  assert.equal(video.seeks.length, count); assert.equal(video.playCalls, 1);
});

test("seek while playing returns the picture even without another playing event", async () => {
  const h = harness(); const video = await h.start(); h.advance(100); h.player.update(context({ positionMs: 60000 }));
  assert.equal(video.currentTime, 60); assert.equal(h.shown, true); const plays = video.playCalls;
  video.finishSeek(); assert.equal(h.shown, true); assert.equal(video.playCalls, plays);
});

test("buffering waits for frames instead of repeatedly chasing the phone with seeks", async () => {
  const h = harness(); const video = await h.start(); const count = video.seeks.length;
  video.readyState = 1; video.emit("waiting");
  for (let i = 1; i <= 7; i += 1) { h.advance(1000); h.player.update(context({ positionMs: 12000 + i * 1000 })); }
  assert.equal(video.seeks.length, count); assert.equal(h.shown, true); assert.equal(h.status.kind, "loading"); assert.match(h.status.message, /缓冲/);
  video.readyState = 4; video.emit("canplay"); assert.equal(video.currentTime, 19); video.finishSeek();
  assert.equal(h.shown, true);
});

test("normal drift waits for target plus future frames; explicit seek bypasses that guard", async () => {
  const h = harness(); const video = await h.start(); const count = video.seeks.length;
  video.buffered = { length: 1, start: () => 0, end: () => 14 };
  video.readyState = 1; video.emit("waiting");
  for (let i = 1; i <= 4; i += 1) { h.advance(1000); h.player.update(context({ positionMs: 12000 + i * 1000 })); }
  video.readyState = 4; video.emit("canplay"); assert.equal(video.seeks.length, count); assert.equal(h.shown, true);
  video.buffered = { length: 1, start: () => 12, end: () => 16.5 }; h.advance(300); h.player.update(context({ positionMs: 16300 }));
  assert.equal(video.seeks.length, count);
  video.buffered = { length: 1, start: () => 12, end: () => 18 }; h.advance(300); h.player.update(context({ positionMs: 16600 }));
  assert.equal(video.currentTime, 16.6); video.finishSeek(); assert.equal(h.shown, true);
  h.player.update(context({ positionMs: 60000 })); assert.equal(video.currentTime, 60);
});

test("drift near the video end accepts the shorter remaining buffered range", async () => {
  const h = harness(); const video = await h.start(context({ positionMs: 197000 }));
  h.advance(2800); h.player.update(context({ positionMs: 199800 })); assert.equal(video.currentTime, 199.8);
});

test("a second explicit phone seek is retained while the first media seek is pending", async () => {
  const h = harness(); const video = await h.start();
  h.player.update(context({ positionMs: 60000 })); assert.equal(video.seeking, true);
  h.player.update(context({ positionMs: 100000 })); assert.equal(video.currentTime, 60);
  video.finishSeek(); assert.equal(video.currentTime, 100); video.finishSeek(); assert.equal(h.shown, true);
});

test("pause, buffering, stale, disconnect, background, and invalid speed all stop and hide", async () => {
  for (const patch of [{ state: "PAUSED" }, { state: "BUFFERING" }, { fresh: false }, { connected: false }, { visible: false }, { speed: 0 }, { speed: 5 }]) {
    const h = harness(); const video = await h.start(); h.player.update(context(patch));
    assert.equal(video.paused, true); assert.equal(h.shown, false); h.player.destroy();
  }
});

test("resume seeks to current phone position before restarting", async () => {
  const h = harness(); const video = await h.start(); h.player.update(context({ state: "PAUSED" }));
  h.player.update(context({ positionMs: 30000 })); assert.equal(video.currentTime, 30); assert.equal(video.seeking, true);
  video.finishSeek(); await flush(); assert.equal(video.paused, false); assert.equal(h.shown, true);
});

test("pending play resolving after background cannot restart video", async () => {
  const play = deferred(); const h = harness(null, () => { const video = new FakeVideo(); video.playBehavior = () => play.promise; return video; });
  const video = await h.start(); h.player.update(context({ visible: false }));
  video.paused = false; play.resolve(); await flush(); assert.equal(video.paused, true); assert.equal(h.shown, false);
});

test("late metadata from previous song is discarded and aborted", async () => {
  const first = deferred(), second = deferred(); const h = harness((c, signal, count) => count === 1 ? first.promise : second.promise);
  h.player.update(context()); h.player.setEnabled(true); h.player.update(context({ trackGeneration: 2, trackKey: "song-b" }));
  assert.equal(h.requests[0].signal.aborted, true);
  first.resolve(ready(context())); await flush(); assert.equal(h.videos.length, 0);
  second.resolve(ready(context({ trackGeneration: 2, trackKey: "song-b" }))); await flush(); assert.equal(h.videos.length, 1);
});

test("old play promises and old media events cannot change the new song", async () => {
  const play = deferred(); let count = 0;
  const h = harness(null, () => { const video = new FakeVideo(); if (++count === 1) video.playBehavior = () => play.promise; return video; });
  const first = await h.start(); h.player.update(context({ trackGeneration: 2, trackKey: "song-b" })); await flush();
  const second = h.videos.at(-1); second.loadFrames(); await flush(); first.paused = false; first.emit("playing"); play.resolve(); await flush();
  assert.equal(first.paused, true); assert.equal(first.src, ""); assert.equal(second.paused, false); assert.equal(h.shown, true);
});

test("same-key corrected title reloads; minor duration jitter does not", async () => {
  const h = harness(); const first = await h.start();
  for (const durationMs of [200001, 199960, 200070, 200000]) h.player.update(context({ durationMs }));
  assert.equal(h.requests.length, 1); assert.equal(first.src.includes("video.mp4"), true);
  h.player.update(context({ metadataKey: "corrected-title|artist-a" })); await flush();
  assert.equal(first.src, ""); assert.equal(h.requests.length, 2);
});

test("unsafe or unrelated media addresses are rejected without mounting", async () => {
  for (const url of ["http://test.vod.126.net/video.mp4", "https://test.vod.126.net.evil.test/video.mp4", "https://test.vod.126.net/video.html", "https://user:pass@test.vod.126.net/video.mp4"]) {
    const h = harness((c) => Promise.resolve(ready(c, { url }))); await h.start();
    assert.equal(h.videos.length, 0); assert.equal(h.status.kind, "error"); assert.equal(h.requests.length, 1);
  }
});

test("no match and 409 do not continually retry on animation ticks", async () => {
  for (const resolver of [(c) => Promise.resolve({ ...c, status: "not_found" }), () => Promise.reject(Object.assign(new Error("changed"), { status: 409 }))]) {
    const h = harness(resolver); await h.start();
    for (let i = 0; i < 30; i += 1) { h.advance(1000); h.player.update(context()); }
    await flush(); assert.equal(h.requests.length, 1); assert.equal(h.shown, false);
  }
});

test("lookup timeout aborts at 30 seconds and allows only one automatic retry", async () => {
  const h = harness(() => new Promise(() => {})); h.player.update(context()); h.player.setEnabled(true);
  h.advance(29999); assert.equal(h.requests[0].signal.aborted, false); h.advance(1); assert.equal(h.requests[0].signal.aborted, true);
  h.advance(2500); assert.equal(h.requests.length, 2); h.advance(30000); h.advance(90000);
  assert.equal(h.requests.length, 2); assert.equal(h.status.kind, "error"); assert.equal(h.status.retryable, true);
});

test("media load errors fall back, retry once, and stay bounded", async () => {
  const h = harness(); const first = await h.start(); first.emit("error"); assert.equal(h.shown, false); assert.equal(first.src, "");
  h.advance(2500); await flush(); const second = h.videos.at(-1); second.emit("error"); h.advance(90000);
  assert.equal(h.requests.length, 2); assert.equal(h.status.kind, "error");
});

test("background does not let a paused load watchdog become a permanent error", async () => {
  const h = harness(); h.player.update(context()); h.player.setEnabled(true); await flush(); const video = h.videos[0];
  h.player.update(context({ visible: false })); h.advance(30000); assert.equal(video.src.includes("video.mp4"), true); assert.equal(h.status.kind, "waiting");
  h.player.update(context()); video.loadFrames(); await flush(); assert.equal(h.shown, true);
});

test("autoplay rejection does not retry forever and exposes manual retry", async () => {
  const h = harness(null, () => { const video = new FakeVideo(); video.playBehavior = () => Promise.reject(Object.assign(new Error("blocked"), { name: "NotAllowedError" })); return video; });
  await h.start(); h.advance(90000); assert.equal(h.requests.length, 1); assert.equal(h.status.retryable, true); assert.match(h.status.message, /浏览器/);
});

test("video ending early never loops or stretches; seeking back can resume", async () => {
  const h = harness(); const video = await h.start(); video.duration = 20; h.player.update(context({ positionMs: 25000 }));
  assert.equal(video.paused, true); assert.equal(h.shown, true); assert.equal(h.status.kind, "ended");
  h.player.update(context({ positionMs: 5000 })); video.finishSeek(); await flush(); assert.equal(video.currentTime, 5); assert.equal(video.paused, false);
});

test("device toggle releases src; re-enable gets a current resource", async () => {
  const h = harness(); const first = await h.start(); h.player.setEnabled(false);
  assert.equal(first.src, ""); assert.equal(first.paused, true); assert.equal(h.shown, false);
  h.player.update(context({ positionMs: 40000 })); h.player.setEnabled(true); await flush(); const second = h.videos.at(-1); second.loadFrames(); await flush();
  assert.notEqual(first, second); assert.equal(second.currentTime, 40);
});

test("metadata/video creation exceptions do not cause unbounded lookup", async () => {
  const h = harness(null, () => { throw new Error("video creation failed"); }); await h.start();
  for (let i = 0; i < 10; i += 1) h.player.update(context());
  assert.equal(h.requests.length, 1); assert.equal(h.status.kind, "error");
});

test("browser native timers are not invoked with Player as their receiver", () => {
  const receiver = []; const sandbox = {
    module: { exports: {} }, URL, AbortController, performance: { now: () => 0 },
    setTimeout: function () { receiver.push(this); return 1; }, clearTimeout: function () { receiver.push(this); },
  };
  vm.runInNewContext(fs.readFileSync(__dirname + "/../ktv_sync/static/mv-player.js", "utf8"), sandbox);
  const player = new sandbox.module.exports.Player({ createVideo: () => new FakeVideo(), fetchMetadata: () => Promise.resolve(null) });
  player.setEnabled(true); player.setEnabled(false); assert.ok(receiver.length); assert.equal(receiver.includes(player), false);
});

test("MV initialization failure cannot stop the main page startup", () => {
  const source = fs.readFileSync(__dirname + "/../ktv_sync/static/app.js", "utf8");
  const start = source.indexOf("  function initializeMusicVideo() {");
  const end = source.indexOf("  function createMusicVideoPlayer() {", start);
  assert.ok(start >= 0 && end > start);
  const sandbox = { musicVideoPlayer: { destroy() { throw new Error("also failed"); } }, createMusicVideoPlayer() { throw new Error("initialization failed"); }, dom: { mvBackdrop: {}, appShell: { classList: { remove() {} } }, mvToggle: {}, mvStatus: {}, mvRetry: {} } };
  vm.runInNewContext(source.slice(start, end) + "\ninitializeMusicVideo(); mainContinued = true;", sandbox);
  assert.equal(sandbox.mainContinued, true); assert.equal(sandbox.musicVideoPlayer, null); assert.equal(sandbox.dom.mvToggle.disabled, true);
});

test("brief stale samples extrapolate the existing video for at most four seconds", () => {
  let now = 0; const guard = new ContextContinuity({now:()=>now});
  guard.update(context()); now = 1500;
  const held = guard.update(context({fresh:false, connected:false, recoverable:true}));
  assert.equal(held.fresh,true); assert.equal(held.positionMs,13500); assert.equal(held.recovering,true);
  now = 4001; assert.equal(guard.update(context({fresh:false})).fresh,false);
  const restored = guard.update(context({positionMs:20000})); assert.equal(restored.positionMs,20000); assert.equal(restored.recovering,undefined);
});
test("continuity never starts from stale state or masks pause, tab hiding, seek or a new song", () => {
  let now = 0; const guard = new ContextContinuity({now:()=>now});
  assert.equal(guard.update(context({fresh:false})).fresh,false);
  for (const change of [{state:'PAUSED'}, {visible:false}, {trackKey:'new'}, {metadataKey:'new'}, {speed:0}, {recoverable:false}]) {
    guard.update(context()); now+=100;
    const result=guard.update(context({...change, fresh:false})); assert.equal(result.fresh,false); assert.equal(result.recovering,undefined);
  }
  guard.update(context()); now+=100;
  assert.equal(guard.update(context({positionMs:60000})).positionMs,60000);
});

async function run() {
  const passed = [];
  for (const [name, body] of tests) {
    try { await body(); passed.push(name); }
    catch (error) { error.message = name + ": " + error.message; throw error; }
  }
  return { count: passed.length, passed };
}

module.exports = run;
if (require.main === module) run().then(({ count }) => console.log(`PASS ${count} MV player checks (no network or phone)`)).catch((error) => { console.error(error); process.exitCode = 1; });
