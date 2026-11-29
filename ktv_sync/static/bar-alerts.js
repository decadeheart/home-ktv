(() => {
  "use strict";
  const natural = value => Number.isSafeInteger(value) && value >= 0;
  function isMobileOrTablet(device = {}, coarsePointer = false) {
    const userAgent = typeof device.userAgent === "string" ? device.userAgent : "";
    if (/Android|iPhone|iPad|iPod/i.test(userAgent)) return true;
    // iPadOS can identify as a Mac when requesting desktop websites. A Mac's
    // trackpad does not count as touchscreen contact points.
    if (device.platform === "MacIntel" && device.maxTouchPoints > 1) return true;
    // Chrome on some Android tablets defaults to a Linux desktop user agent.
    // Require both multi-touch and a coarse input; viewport size is irrelevant.
    if (/\bX11\b.*\bLinux\b/i.test(userAgent) && /\b(?:Chrome|Chromium)\//.test(userAgent)
      && device.maxTouchPoints > 1 && coarsePointer === true) return true;
    return device.userAgentData?.mobile === true;
  }
  function forwardAccountInvalidation(target, baseURI, origin, Channel, writeSignal) {
    let base;
    try {
      const appRoot = new URL("./", baseURI);
      if (appRoot.origin !== origin) return;
      base = appRoot.pathname.replace(/\/$/, "");
      if (!/^(?:\/[A-Za-z0-9_-]+)?$/.test(base)) return;
    } catch (_) { return; }
    let previousAdmin = null;
    target.addEventListener("ktv-account-change", event => {
      const detail = event.detail || {};
      const nextAdmin = detail.ready === true && detail.isBarAdmin === true && typeof detail.userId === "string" && detail.userId
        ? detail.userId : null;
      const changed = previousAdmin !== null && previousAdmin !== nextAdmin;
      previousAdmin = nextAdmin;
      if (!changed) return;
      let channel;
      try {
        if (typeof Channel === "function") {
          channel = new Channel("ktv-bar-alerts:" + base);
          channel.postMessage({ type: "account-change" });
          return;
        }
      } catch (_) {
        // Fall back to the same account invalidation signal used by bar pages.
      } finally { try { channel?.close(); } catch (_) {} }
      try { writeSignal("ktv-bar-alerts:account-signal:v1:" + encodeURIComponent(origin + base), String(Date.now())); } catch (_) {}
    });
  }
  function summary(data, userId) {
    if (!data || data.userId !== userId) throw Object.assign(new Error("提醒账号已变化"), { identityMismatch: true });
    if (!["pendingCount", "preparingCount", "totalCount", "latestSequence"].every(key => natural(data[key])))
      throw new Error("提醒数据与当前账号不匹配");
    return { userId, pendingCount: data.pendingCount, preparingCount: data.preparingCount,
      totalCount: data.totalCount, latestSequence: data.latestSequence };
  }
  function titleFor(title, count) { return count > 0 ? "[吧台 " + count + " 待制作] " + title : title; }
  function observeSequence(previous, next) {
    return { first: previous === null, isNew: previous !== null && next > previous, sequence: next };
  }
  async function claimSound({ sequence, exclusive, current, eligible, read, write, play, committed }) {
    return exclusive(() => {
      if (!current() || !eligible()) return false;
      const previous = read();
      if (!current() || !eligible() || (natural(previous) && previous >= sequence)) return false;
      // play() schedules the short tone synchronously. No asynchronous gap may
      // exist between the current-account check, playback and the sequence write.
      if (!play() || !current()) return false;
      write(sequence);
      if (current()) committed(sequence);
      return true;
    });
  }
  class SoundController {
    constructor(createContext, changed = () => {}) {
      this.createContext = createContext; this.changed = changed;
      this.context = null; this.enabled = false; this.generation = 0; this.message = "";
      this.pending = null;
    }
    running() { return this.enabled && this.context?.state === "running"; }
    enable({ retry = false } = {}) {
      if (this.running()) return Promise.resolve(true);
      if (this.pending && !retry) return this.pending;
      const generation = ++this.generation;
      this.enabled = false; this.message = "轻触页面任意位置即可启用提示音";
      try {
        if (!this.context || this.context.state === "closed") {
          this.context = this.createContext();
          const ownedContext = this.context;
          this.context.onstatechange = () => {
            if (this.context !== ownedContext) return;
            this.updateState();
          };
        }
        const context = this.context;
        // Call resume synchronously so a trusted page gesture can unlock audio.
        // Autoplay denial may leave this promise pending indefinitely. Callers
        // never await it to poll orders, and a later gesture may retry it.
        const resuming = context.resume();
        this.updateState();
        const finish = () => {
          if (generation !== this.generation || context !== this.context) return false;
          this.pending = null;
          this.updateState();
          return this.running();
        };
        this.pending = Promise.resolve(resuming).then(finish, finish);
        return this.pending;
      } catch (_) {
        this.pending = null;
        this.enabled = false;
        if (!this.context) this.message = "此浏览器暂不支持提示音，请留意页面提醒。";
        this.changed(); return Promise.resolve(false);
      }
    }
    updateState() {
      this.enabled = this.context?.state === "running";
      this.message = this.enabled ? "新点单将自动提醒；后台可能受浏览器暂停限制。" : "轻触页面任意位置即可启用提示音";
      this.changed();
    }
    activate(event) {
      if (event?.isTrusted !== true || !["click", "touchend", "keydown"].includes(event.type)) return;
      if (event.type === "keydown" && (event.repeat || event.ctrlKey || event.altKey || event.metaKey
        || ["Escape", "Shift", "Control", "Alt", "Meta"].includes(event.key))) return;
      return this.enable({ retry: true });
    }
    play() {
      if (!this.running()) return false;
      try {
        const context = this.context, now = context.currentTime;
        for (const [offset, frequency] of [[0, 659.25], [.16, 880]]) {
          const oscillator = context.createOscillator(), gain = context.createGain();
          oscillator.type = "sine"; oscillator.frequency.setValueAtTime(frequency, now + offset);
          gain.gain.setValueAtTime(0, now + offset);
          gain.gain.linearRampToValueAtTime(.10, now + offset + .025);
          gain.gain.exponentialRampToValueAtTime(.001, now + offset + .22);
          oscillator.connect(gain); gain.connect(context.destination);
          oscillator.start(now + offset); oscillator.stop(now + offset + .24);
          oscillator.onended = () => { oscillator.disconnect(); gain.disconnect(); };
        }
        return true;
      } catch (_) {
        this.disable("提示音暂不可用，轻触页面任意位置重试。"); return false;
      }
    }
    disable(message = "轻触页面任意位置即可启用提示音") {
      ++this.generation; this.enabled = false; this.pending = null; this.message = message;
      const context = this.context; this.context = null;
      if (context) {
        context.onstatechange = null;
        if (context.state !== "closed") { try { void Promise.resolve(context.close()).catch(() => {}); } catch (_) {} }
      }
      this.changed();
    }
  }
  const core = { natural, isMobileOrTablet, forwardAccountInvalidation, summary, titleFor, observeSequence, claimSound, SoundController };
  if (typeof module !== "undefined" && module.exports) module.exports = core;
  if (typeof document === "undefined") return;

  const isLyricsPage = Boolean(document.getElementById("appShell"));
  // The computer KTV screen is used for projection. Do not initialize any bar
  // overlays, title counters, audio or polling there; bar pages still work on
  // every device. Device traits avoid hiding alerts on a wide or docked iPad.
  if (isLyricsPage) {
    let coarsePointer = false;
    try { coarsePointer = window.matchMedia?.("(any-pointer: coarse)").matches === true; } catch (_) {}
    if (!isMobileOrTablet(typeof navigator === "undefined" ? undefined : navigator, coarsePointer)) {
      // Keep other open bar pages in sync on logout without starting reminders
      // on the projection screen. Only an invalidation type leaves this page.
      forwardAccountInvalidation(window, document.baseURI, location.origin,
        typeof BroadcastChannel === "undefined" ? undefined : BroadcastChannel,
        (key, value) => localStorage.setItem(key, value));
      return;
    }
  }

  const originalTitle = document.title;
  let baseTitle = originalTitle, base = null, basePromise = null;
  let identity = null, epoch = 0, identityCheckedAt = 0, data = null, observedSequence = null;
  let soundFloor = null, soundBusy = false, stale = false, disposed = false;
  let inFlight = false, rerunSoon = false, timer = null, flashTimer = null, noticeTimer = null;
  let channel = null, storageHealthy = true;
  const controllers = new Set(), memory = new Map();
  const node = (tag, className, text) => {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = text;
    return result;
  };
  const panel = node("aside", "ktv-bar-alerts");
  panel.id = "ktvBarAlerts"; panel.hidden = true; panel.setAttribute("aria-label", "吧台点单提醒");
  if (isLyricsPage) panel.classList.add("ktv-bar-alerts--lyrics");
  const row = node("div", "ktv-bar-alerts-row");
  const link = node("a", "ktv-bar-alerts-link");
  const icon = node("span", "ktv-bar-alerts-icon", "✦"); icon.setAttribute("aria-hidden", "true");
  const copy = node("span", "ktv-bar-alerts-copy");
  const heading = node("strong", "", "吧台点单");
  const detail = node("span", "", "正在同步…");
  copy.append(heading, detail); link.append(icon, copy);
  const soundStatus = node("span", "ktv-bar-alerts-sound-status", "等待声音许可");
  row.append(link, soundStatus);
  const help = node("p", "ktv-bar-alerts-help", "轻触页面任意位置即可启用提示音");
  const notice = node("p", "ktv-bar-alerts-notice");
  notice.setAttribute("role", "status"); notice.setAttribute("aria-live", "polite"); notice.setAttribute("aria-atomic", "true");
  panel.append(row, help, notice); document.body.appendChild(panel);
  const sound = new SoundController(() => {
    const Context = window.AudioContext || window.webkitAudioContext;
    if (!Context) throw new Error("此浏览器不支持提示音，请查看页面提醒。");
    return new Context();
  }, () => render());

  function renderTitle() { document.title = titleFor(baseTitle, identity && data && !stale ? data.pendingCount : 0); }
  window.KtvBarAlerts = Object.freeze({
    setTitle(title) { if (typeof title === "string" && title) { baseTitle = title; renderTitle(); } },
  });
  function render() {
    panel.hidden = !identity || !data;
    renderTitle();
    if (panel.hidden) return;
    link.href = base + "/bar/admin/";
    heading.textContent = stale ? "吧台提醒暂未同步" : data.pendingCount ? data.pendingCount + " 单待制作" : "吧台暂无待制作";
    detail.textContent = stale ? "连接恢复后自动更新 · 点击查看后台" : (data.preparingCount ? data.preparingCount + " 单制作中 · " : "") + "查看吧台 →";
    panel.classList.toggle("ktv-bar-alerts--pending", !stale && data.pendingCount > 0);
    panel.classList.toggle("ktv-bar-alerts--stale", stale);
    const running = sound.running();
    soundStatus.textContent = running ? "提示音已开启" : sound.context ? "等待声音许可" : "声音暂不可用";
    soundStatus.classList.toggle("is-ready", running);
    help.textContent = sound.message || "轻触页面任意位置即可启用提示音";
  }
  function scopeKey(userId = identity?.userId) {
    return "ktv-bar-alerts:sounded:v1:" + encodeURIComponent(location.origin + base) + ":" + encodeURIComponent(userId || "");
  }
  function authSignalKey() { return "ktv-bar-alerts:account-signal:v1:" + encodeURIComponent(location.origin + base); }
  function readMarker(key) {
    let value = memory.get(key);
    try {
      const raw = localStorage.getItem(key);
      if (raw !== null && /^[0-9]+$/.test(raw) && natural(Number(raw))) value = Math.max(value ?? 0, Number(raw));
    } catch (_) { storageHealthy = false; }
    return value;
  }
  function writeMarker(key, sequence) {
    memory.set(key, Math.max(memory.get(key) ?? 0, sequence));
    try { localStorage.setItem(key, String(memory.get(key))); } catch (_) { storageHealthy = false; }
  }
  function publish(type, values = {}) {
    if (channel) { try { channel.postMessage({ type, ...values }); } catch (_) {} }
    else if (type === "account-change" && base !== null) {
      try { localStorage.setItem(authSignalKey(), String(Date.now())); } catch (_) {}
    }
  }
  function clear({ broadcast = false } = {}) {
    ++epoch; identity = null; data = null; observedSequence = null; soundFloor = null; stale = false;
    identityCheckedAt = 0;
    for (const controller of controllers) controller.abort();
    controllers.clear();
    clearTimeout(flashTimer); clearTimeout(noticeTimer);
    panel.classList.remove("ktv-bar-alerts--new");
    notice.textContent = "";
    sound.disable();
    render();
    if (broadcast) publish("account-change");
  }
  async function json(url, requestEpoch) {
    const controller = new AbortController(); controllers.add(controller);
    const timeout = setTimeout(() => controller.abort(), 10000);
    try {
      const response = await fetch(url, { credentials: "same-origin", cache: "no-store", signal: controller.signal, headers: { Accept: "application/json" } });
      const body = await response.json().catch(() => ({}));
      if (requestEpoch !== epoch || disposed) throw Object.assign(new Error("stale response"), { obsolete: true });
      if (!response.ok) throw Object.assign(new Error("request failed"), { status: response.status });
      return body;
    } finally { clearTimeout(timeout); controllers.delete(controller); }
  }
  function connectChannel() {
    if (channel || typeof BroadcastChannel === "undefined") return;
    try {
      channel = new BroadcastChannel("ktv-bar-alerts:" + base);
      channel.onmessage = event => {
        const message = event.data;
        if (message?.type === "account-change") { clear(); schedule(0); }
        else if (message?.type === "sounded" && identity && message.userId === identity.userId && natural(message.sequence)) {
          const key = scopeKey();
          memory.set(key, Math.max(memory.get(key) ?? 0, message.sequence));
        }
      };
    } catch (_) { channel = null; }
  }
  async function resolveBase() {
    if (base !== null) return base;
    if (basePromise) return basePromise;
    basePromise = (async () => {
      const meta = document.querySelector('meta[name="ktv-base-path"]');
      if (meta) {
        if (!/^(?:\/[A-Za-z0-9_-]+)?$/.test(meta.content)) throw new Error("invalid base path");
        base = meta.content;
      } else {
        // KTV serves index.html at its app root. Use its existing explicit
        // /api/info contract rather than deriving paths from bar subroutes.
        const appRoot = new URL("./", document.baseURI);
        if (appRoot.origin !== location.origin) throw new Error("invalid app origin");
        const info = await json(new URL("api/info", appRoot), epoch);
        if (!/^(?:\/[A-Za-z0-9_-]+)?$/.test(info.basePath)) throw new Error("invalid base path");
        base = info.basePath;
      }
      connectChannel(); return base;
    })().finally(() => { basePromise = null; });
    return basePromise;
  }
  async function verifyIdentity(requestEpoch) {
    const account = await json(base + "/api/account", requestEpoch);
    if (requestEpoch !== epoch) return false;
    const next = account.isBarAdmin === true && typeof account.user?.id === "string" && account.user.id
      ? { userId: account.user.id } : null;
    if (identity?.userId !== next?.userId) {
      const hadIdentity = !!identity;
      clear({ broadcast: hadIdentity });
      identity = next;
    }
    identityCheckedAt = Date.now();
    return !!identity;
  }
  function visualNotice() {
    clearTimeout(flashTimer); clearTimeout(noticeTimer);
    panel.classList.add("ktv-bar-alerts--new");
    notice.textContent = "有新点单，吧台需要你看一眼。";
    flashTimer = setTimeout(() => panel.classList.remove("ktv-bar-alerts--new"), 6000);
    noticeTimer = setTimeout(() => { notice.textContent = ""; }, 9000);
  }
  function canSound() {
    const usingLocks = !!navigator.locks?.request && storageHealthy;
    return !disposed && sound.running() && (usingLocks || (!document.hidden && document.hasFocus()));
  }
  async function soundFor(sequence, requestEpoch, userId) {
    if (soundBusy || soundFloor === null || sequence <= soundFloor || !canSound()) return;
    soundBusy = true;
    const key = scopeKey(userId);
    const current = () => !disposed && requestEpoch === epoch && identity?.userId === userId;
    const exclusive = callback => navigator.locks?.request
      ? navigator.locks.request(key, { mode: "exclusive", ifAvailable: true }, lock => lock ? callback() : false)
      : Promise.resolve(callback());
    try {
      const played = await claimSound({
        sequence, exclusive, current, eligible: canSound,
        read: () => readMarker(key),
        write: value => { if (current()) writeMarker(key, value); },
        play: () => current() && canSound() && sound.play(),
        committed: value => { if (current()) publish("sounded", { userId, sequence: value }); },
      });
      if (current() && played) soundFloor = Math.max(soundFloor, sequence);
    } catch (_) {
      // A failed lock must not claim a sequence or start a second competing tone.
    } finally { soundBusy = false; }
  }
  async function tick() {
    if (disposed || inFlight) return;
    inFlight = true;
    try {
      await resolveBase();
      if (disposed) return;
      if (!identityCheckedAt || Date.now() - identityCheckedAt >= 30000) await verifyIdentity(epoch);
      if (!identity) { render(); return; }
      const requestEpoch = epoch, userId = identity.userId;
      const result = summary(await json(base + "/api/bar/admin/notifications", requestEpoch), userId);
      if (requestEpoch !== epoch || identity?.userId !== userId) return;
      const transition = observeSequence(observedSequence, result.latestSequence);
      observedSequence = result.latestSequence; data = result; stale = false;
      // First entry is only a baseline. A background page with a genuinely
      // running audio context may play under Web Locks before claiming a marker.
      if (transition.first) soundFloor = result.latestSequence;
      // Only a verified administrator with a successful private snapshot can
      // initialize audio. Resume never blocks polling or consumes a sequence.
      void sound.enable();
      render();
      if (transition.isNew && !document.hidden) visualNotice();
      if (!transition.first) await soundFor(result.latestSequence, requestEpoch, userId);
    } catch (error) {
      if (error.obsolete || disposed) return;
      if (error.status === 401 || error.status === 403 || error.identityMismatch) clear();
      else if (identity && data) { stale = true; render(); }
    } finally {
      inFlight = false;
      const delay = rerunSoon ? 0 : identity ? (document.hidden ? 20000 : 5000) : 30000;
      rerunSoon = false; schedule(delay);
    }
  }
  function schedule(delay) {
    if (disposed) return;
    if (inFlight && delay === 0) { rerunSoon = true; return; }
    clearTimeout(timer); timer = setTimeout(() => { void tick(); }, delay);
  }
  function activateSound(event) {
    if (!identity || !data || stale || disposed) return;
    // No test tone: activation only prepares future order notifications, and
    // does not move the original first-snapshot baseline forward.
    void sound.activate(event);
  }
  function listenForSound(listen) {
    const method = listen ? "addEventListener" : "removeEventListener";
    for (const type of ["click", "touchend", "keydown"])
      document[method](type, activateSound, { capture: true, passive: true });
  }
  listenForSound(true);
  window.addEventListener("ktv-account-change", event => {
    const detail = event.detail || {};
    const unchanged = detail.ready === true && detail.isBarAdmin === true && detail.userId === identity?.userId;
    if (unchanged) return;
    const hadIdentity = !!identity;
    clear({ broadcast: hadIdentity });
    // The event only invalidates or schedules a check. It cannot grant access.
    schedule(0);
  });
  window.addEventListener("storage", event => {
    if (base === null) return;
    if (event.key === authSignalKey()) { clear(); schedule(0); }
    else if (identity && event.key === scopeKey() && /^[0-9]+$/.test(event.newValue || "") && natural(Number(event.newValue))) {
      memory.set(event.key, Math.max(memory.get(event.key) ?? 0, Number(event.newValue)));
    }
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { identityCheckedAt = 0; schedule(0); }
    else schedule(20000);
  });
  window.addEventListener("focus", () => { if (!document.hidden) schedule(0); });
  window.addEventListener("pagehide", () => {
    disposed = true; listenForSound(false); clearTimeout(timer); clear(); if (channel) { channel.close(); channel = null; }
  });
  window.addEventListener("pageshow", () => {
    if (disposed) { disposed = false; listenForSound(true); if (base !== null) connectChannel(); schedule(0); }
  });
  schedule(0);
})();

