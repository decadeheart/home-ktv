"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const core = require("../ktv_sync/static/fullscreen-cursor.js");
const tests = [];
const test = (name, run) => tests.push([name, run]);

function eventTarget() {
  const handlers = new Map();
  return {
    addEventListener(name, handler) {
      if (!handlers.has(name)) handlers.set(name, new Set());
      handlers.get(name).add(handler);
    },
    removeEventListener(name, handler) { handlers.get(name)?.delete(handler); },
    emit(name, values = {}) {
      const event = { type: name, target: this, isTrusted: true, ...values };
      for (const handler of handlers.get(name) || []) handler(event);
      return event;
    },
    listenerCount() { return [...handlers.values()].reduce((n, set) => n + set.size, 0); },
  };
}

function element(options = {}) {
  const node = {
    nodeType: 1, parent: null, hidden: false, inert: false, ariaHidden: false,
    panel: false, nativeDialog: false, open: false, editable: false, rendered: true,
    children: [], ...options,
    matches(selector) {
      if (selector === "dialog") return this.nativeDialog;
      if (selector.startsWith("dialog,")) return this.panel || this.nativeDialog;
      return false;
    },
    hasAttribute(name) { return Boolean(this[name]); },
    closest(selector) {
      for (let current = this; current; current = current.parent) {
        if (selector.startsWith("[hidden]") && (current.hidden || current.inert || current.ariaHidden)) return current;
        if (selector.startsWith("input:") && current.editable) return current;
      }
      return null;
    },
    getClientRects() { return this.rendered ? [{}] : []; },
    querySelector(selector) {
      for (const child of this.children) {
        if (child.matches(selector)) return child;
        const nested = child.querySelector(selector);
        if (nested) return nested;
      }
      return null;
    },
  };
  return node;
}

function fixture(options = {}) {
  let now = 0, nextId = 0, blocked = false;
  const timers = new Map(), allCallbacks = new Map(), classes = new Set();
  const root = element();
  root.classList = { add: value => classes.add(value), remove: value => classes.delete(value) };
  const document = {
    ...eventTarget(), documentElement: root, fullscreenElement: null, hidden: false,
    activeElement: null, panels: [], hasFocus: () => true,
    querySelectorAll() { return this.panels; },
  };
  let observer, observerDisconnected = false;
  const window = {
    ...eventTarget(), PointerEvent: options.pointer === false ? undefined : function PointerEvent() {},
    MutationObserver: class {
      constructor(callback) { observer = callback; }
      observe() {}
      disconnect() { observerDisconnected = true; }
    },
  };
  const controller = core.createCursorController({
    document, window,
    ...(options.realInteraction ? {} : { isInteracting: () => blocked }),
    setTimeout(callback, delay) {
      const id = ++nextId;
      timers.set(id, { callback, at: now + delay });
      allCallbacks.set(id, callback);
      return id;
    },
    clearTimeout: id => timers.delete(id),
  });
  return {
    document, window, root, controller, timers, allCallbacks,
    hidden: () => classes.has(core.IDLE_CLASS),
    setBlocked(value) { blocked = value; },
    setFullscreen(value = true) {
      document.fullscreenElement = value ? root : null;
      document.emit("fullscreenchange");
    },
    move(x, y, extra = {}) {
      document.emit(options.pointer === false ? "mousemove" : "pointermove", { clientX: x, clientY: y, pointerType: "mouse", ...extra });
    },
    mutate(records) { observer(records); },
    disconnected: () => observerDisconnected,
    advance(milliseconds) {
      const until = now + milliseconds;
      while (true) {
        const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        if (!next || next[1].at > until) break;
        now = next[1].at;
        timers.delete(next[0]);
        next[1].callback();
      }
      now = until;
    },
  };
}

test("window size never activates cursor hiding outside real fullscreen", () => {
  const f = fixture();
  f.window.innerWidth = 1920; f.window.innerHeight = 1080;
  f.move(1, 2); f.advance(30000);
  assert.equal(f.hidden(), false); assert.equal(f.timers.size, 0);
});
test("fullscreen waits 2.5 seconds, then actual movement restores the cursor", () => {
  const f = fixture(); f.setFullscreen();
  f.advance(2499); assert.equal(f.hidden(), false);
  f.advance(1); assert.equal(f.hidden(), true);
  f.move(20, 30); assert.equal(f.hidden(), false);
  f.advance(2499); assert.equal(f.hidden(), false);
  f.advance(1); assert.equal(f.hidden(), true);
});
test("duplicate mouse events do not keep the cursor visible", () => {
  const f = fixture(); f.setFullscreen(); f.move(20, 30);
  f.advance(2000); f.move(20, 30);
  f.advance(500); assert.equal(f.hidden(), true);
  f.move(21, 30); assert.equal(f.hidden(), false);
});
test("touch, pen and scripted movement do not wake an idle mouse cursor", () => {
  const f = fixture(); f.setFullscreen(); f.advance(2500);
  f.move(20, 30, { pointerType: "touch" });
  f.move(20, 30, { pointerType: "pen" });
  f.move(20, 30, { isTrusted: false });
  assert.equal(f.hidden(), true);
});
test("clicks, keyboard and wheel reveal the cursor without swallowing events", () => {
  const f = fixture(); f.setFullscreen();
  for (const name of ["pointerdown", "mousedown", "click", "keydown", "wheel"]) {
    f.advance(2500); assert.equal(f.hidden(), true);
    f.document.emit(name, {
      preventDefault() { throw new Error("cursor module must not prevent actions"); },
      stopPropagation() { throw new Error("cursor module must not suppress actions"); },
    });
    assert.equal(f.hidden(), false);
    assert.equal(f.timers.size, 1);
  }
});
test("exiting fullscreen restores immediately and invalidates queued callbacks", () => {
  const f = fixture(); f.setFullscreen();
  const stale = [...f.allCallbacks.values()].at(-1);
  f.advance(2500); assert.equal(f.hidden(), true);
  f.setFullscreen(false); assert.equal(f.hidden(), false);
  stale(); f.advance(5000);
  assert.equal(f.hidden(), false); assert.equal(f.timers.size, 0);
});
test("old callbacks cannot hide early or replace a newer idle timer", () => {
  const f = fixture(); f.setFullscreen();
  const stale = [...f.allCallbacks.values()].at(-1);
  f.advance(2000); f.move(1, 1); stale();
  assert.equal(f.hidden(), false); assert.equal(f.timers.size, 1);
  f.advance(2499); assert.equal(f.hidden(), false);
  f.advance(1); assert.equal(f.hidden(), true);
});
test("active text entry keeps the cursor visible until focus leaves", () => {
  const f = fixture({ realInteraction: true }); f.setFullscreen(); f.advance(2500);
  f.document.activeElement = element({ editable: true });
  f.document.emit("focusin");
  assert.equal(f.hidden(), false); f.advance(5000); assert.equal(f.hidden(), false);
  f.document.activeElement = null; f.document.emit("focusout");
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("opening and closing a non-native dialog immediately reconciles idle state", () => {
  const f = fixture({ realInteraction: true });
  const panel = element({ panel: true, hidden: true }); f.document.panels.push(panel);
  f.setFullscreen(); f.advance(2500); assert.equal(f.hidden(), true);
  panel.hidden = false;
  f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  assert.equal(f.hidden(), false); f.advance(5000); assert.equal(f.hidden(), false);
  panel.hidden = true;
  f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("hidden login ancestors, inert dialogs and closed native dialogs do not block", () => {
  const f = fixture({ realInteraction: true });
  const login = element({ panel: true, parent: element({ hidden: true }) });
  f.document.panels = [login, element({ panel: true, inert: true }), element({ nativeDialog: true }), element({ panel: true, rendered: false })];
  f.setFullscreen(); f.advance(2500); assert.equal(f.hidden(), true);
  login.parent.hidden = false;
  login.parent.children.push(login);
  f.mutate([{ type: "attributes", target: login.parent }]);
  assert.equal(f.hidden(), false);
});
test("repeated hidden assignments from renders do not postpone the fullscreen idle deadline", () => {
  const f = fixture({ realInteraction: true });
  const panel = element({ panel: true, hidden: true }); f.document.panels.push(panel);
  f.setFullscreen();
  for (let elapsed = 0; elapsed < 2400; elapsed += 100) {
    f.advance(100);
    panel.hidden = true;
    f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  }
  assert.equal(f.hidden(), false);
  f.advance(100); assert.equal(f.hidden(), true);
  f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  assert.equal(f.hidden(), true, "an unchanged closed panel must not wake an idle cursor");
  panel.hidden = false;
  f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  assert.equal(f.hidden(), false, "a real open transition must wake immediately");
  f.advance(5000); assert.equal(f.hidden(), false);
  panel.hidden = true;
  f.mutate([{ type: "attributes", attributeName: "hidden", target: panel }]);
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("contenteditable descendants and aria hidden ancestors are handled", () => {
  const document = { activeElement: element({ parent: element({ editable: true }) }), querySelectorAll: () => [] };
  assert.equal(core.hasInteraction(document), true);
  document.activeElement.parent.ariaHidden = true;
  assert.equal(core.hasInteraction(document), false);
});
test("dynamic native dialogs are detected without reacting to lyric updates", () => {
  const f = fixture({ realInteraction: true }); f.setFullscreen(); f.advance(2000);
  f.mutate([{ type: "childList", addedNodes: [element()], removedNodes: [] }]);
  f.advance(500); assert.equal(f.hidden(), true);
  const panel = element({ nativeDialog: true, open: true }); f.document.panels.push(panel);
  f.mutate([{ type: "childList", addedNodes: [panel], removedNodes: [] }]);
  assert.equal(f.hidden(), false);
  panel.open = false; f.mutate([{ type: "attributes", target: panel }]);
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("backgrounding, window blur and page cache restore always leave cursor visible first", () => {
  const f = fixture(); f.setFullscreen(); f.advance(2500);
  f.document.hidden = true; f.document.emit("visibilitychange");
  assert.equal(f.hidden(), false); assert.equal(f.timers.size, 0);
  f.document.hidden = false; f.document.emit("visibilitychange");
  f.advance(2500); assert.equal(f.hidden(), true);
  f.window.emit("blur"); assert.equal(f.hidden(), false);
  f.document.emit("keydown"); f.advance(5000); assert.equal(f.hidden(), false);
  f.window.emit("focus"); f.advance(2500); assert.equal(f.hidden(), true);
  f.window.emit("pagehide"); assert.equal(f.hidden(), false); assert.equal(f.timers.size, 0);
  f.window.emit("pageshow"); assert.equal(f.hidden(), false);
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("captured control blur does not pretend that the browser window lost focus", () => {
  const f = fixture(); f.setFullscreen();
  const fullscreenButton = element();
  f.window.emit("blur", { target: fullscreenButton });
  f.document.emit("focusout", { target: fullscreenButton });
  f.document.emit("click", { target: f.root });
  f.advance(2500); assert.equal(f.hidden(), true);
  f.window.emit("blur");
  f.window.emit("focus", { target: fullscreenButton });
  f.document.emit("click");
  f.advance(2500); assert.equal(f.hidden(), false, "element focus cannot override a real window blur");
  f.window.emit("focus"); f.advance(2500); assert.equal(f.hidden(), true);
});
test("mousemove fallback works when PointerEvent is unavailable", () => {
  const f = fixture({ pointer: false }); f.setFullscreen(); f.advance(2500);
  f.move(5, 6); assert.equal(f.hidden(), false);
  f.advance(2500); assert.equal(f.hidden(), true);
});
test("destroy removes cursor hiding, timer, observer and event listeners", () => {
  const f = fixture(); f.setFullscreen();
  const stale = [...f.allCallbacks.values()].at(-1);
  f.advance(2500); f.controller.destroy(); stale(); f.document.emit("click");
  assert.equal(f.hidden(), false); assert.equal(f.timers.size, 0);
  assert.equal(f.document.listenerCount(), 0); assert.equal(f.window.listenerCount(), 0);
  assert.equal(f.disconnected(), true);
});
test("cursor CSS covers descendants and pseudo elements despite button styles", () => {
  const css = fs.readFileSync(__dirname + "/../ktv_sync/static/fullscreen-cursor.css", "utf8");
  assert.match(css, /html\.ktv-cursor-idle \*/);
  assert.match(css, /\*::before/); assert.match(css, /\*::after/);
  assert.match(css, /cursor:\s*none\s*!important/);
});

let failures = 0;
for (const [name, run] of tests) {
  try { run(); console.log("PASS", name); }
  catch (error) { failures++; console.error("FAIL", name, error); }
}
console.log(`${tests.length - failures}/${tests.length} fullscreen cursor tests passed`);
process.exitCode = failures ? 1 : 0;
