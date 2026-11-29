(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else if (root.document) {
    const start = () => api.createCursorController({ document: root.document, window: root });
    if (root.document.readyState === "loading") root.document.addEventListener("DOMContentLoaded", start, { once: true });
    else start();
  }
})(typeof window === "object" ? window : globalThis, function () {
  "use strict";
  const IDLE_DELAY_MS = 2500;
  const IDLE_CLASS = "ktv-cursor-idle";
  const PANEL_SELECTOR = 'dialog, [role="dialog"], [role="alertdialog"], #loginOverlay, #performanceEditor';
  const EDITABLE_SELECTOR = 'input:not([type="hidden"]), textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"], [role="combobox"]';

  function isVisible(element) {
    if (!element || !element.closest) return false;
    if (element.closest('[hidden], [inert], [aria-hidden="true"]')) return false;
    if (element.matches("dialog") && !element.hasAttribute("open")) return false;
    return element.getClientRects().length > 0;
  }

  function hasInteraction(document) {
    const active = document.activeElement;
    const editable = active && active.closest && active.closest(EDITABLE_SELECTOR);
    if (editable && isVisible(editable)) return true;
    return Array.from(document.querySelectorAll(PANEL_SELECTOR)).some(isVisible);
  }

  function containsPanel(node) {
    return Boolean(node && node.nodeType === 1 &&
      (node.matches(PANEL_SELECTOR) || node.querySelector(PANEL_SELECTOR)));
  }

  function createCursorController(options) {
    const document = options.document;
    const window = options.window;
    const root = document.documentElement;
    const setTimer = options.setTimeout || window.setTimeout.bind(window);
    const clearTimer = options.clearTimeout || window.clearTimeout.bind(window);
    const isInteracting = options.isInteracting || (() => hasInteraction(document));
    let timer = null;
    let generation = 0;
    let destroyed = false;
    let pageActive = true;
    let focused = typeof document.hasFocus !== "function" || document.hasFocus();
    let interactionState = Boolean(isInteracting());
    let lastPointer = null;
    const listeners = [];

    function eligible() {
      return !destroyed && pageActive && focused && !document.hidden &&
        Boolean(document.fullscreenElement) && !isInteracting();
    }

    function cancel() {
      generation++;
      if (timer !== null) clearTimer(timer);
      timer = null;
      root.classList.remove(IDLE_CLASS);
    }

    function wake() {
      cancel();
      interactionState = Boolean(isInteracting());
      if (!eligible()) return;
      const expectedGeneration = generation;
      timer = setTimer(() => {
        // A queued callback may run after clearTimeout, including after fullscreen exit.
        if (destroyed || expectedGeneration !== generation) return;
        timer = null;
        if (eligible()) root.classList.add(IDLE_CLASS);
      }, IDLE_DELAY_MS);
    }

    function pointerMove(event) {
      if (event.isTrusted === false || (event.pointerType && event.pointerType !== "mouse")) return;
      const point = [event.clientX, event.clientY];
      if (lastPointer && lastPointer[0] === point[0] && lastPointer[1] === point[1]) return;
      lastPointer = point;
      wake();
    }

    function listen(target, name, handler) {
      // Capture means an app handler cannot accidentally prevent the cursor waking.
      target.addEventListener(name, handler, { capture: true, passive: true });
      listeners.push([target, name, handler]);
    }

    listen(document, "fullscreenchange", () => { lastPointer = null; wake(); });
    listen(document, window.PointerEvent ? "pointermove" : "mousemove", pointerMove);
    for (const name of ["pointerdown", "mousedown", "click", "keydown", "wheel", "focusin", "focusout", "input"]) {
      listen(document, name, wake);
    }
    listen(document, "visibilitychange", () => { lastPointer = null; wake(); });
    // Capturing also receives focus/blur from controls. A button losing focus
    // after a click on empty space does not mean the browser lost focus.
    listen(window, "blur", event => {
      if (event.target !== window) return;
      focused = false; cancel();
    });
    listen(window, "focus", event => {
      if (event.target !== window) return;
      focused = true; lastPointer = null; wake();
    });
    listen(window, "pagehide", () => { pageActive = false; cancel(); });
    listen(window, "pageshow", () => { pageActive = true; focused = typeof document.hasFocus !== "function" || document.hasFocus(); wake(); });

    const observer = window.MutationObserver ? new window.MutationObserver(records => {
      const changedPanel = records.some(record => record.type === "attributes"
        ? containsPanel(record.target)
        : [...record.addedNodes, ...record.removedNodes].some(containsPanel));
      // Rendering can assign hidden=true repeatedly without changing visibility.
      // Only an actual interaction transition should restart the idle timer.
      if (changedPanel && Boolean(isInteracting()) !== interactionState) wake();
    }) : null;
    if (observer) observer.observe(root, {
      subtree: true, childList: true, attributes: true,
      attributeFilter: ["hidden", "open", "aria-hidden", "inert"],
    });
    wake();

    return {
      wake,
      destroy() {
        destroyed = true;
        cancel();
        if (observer) observer.disconnect();
        for (const [target, name, handler] of listeners) target.removeEventListener(name, handler, true);
      },
    };
  }

  return { createCursorController, hasInteraction, isVisible, IDLE_DELAY_MS, IDLE_CLASS };
});
