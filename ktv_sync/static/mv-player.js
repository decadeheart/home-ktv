/* A display-only, permanently muted follower of the phone's playback clock. */
(function (root, factory) {
  "use strict";
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.KTVMusicVideo = api;
})(typeof globalThis === "object" ? globalThis : this, function () {
  "use strict";
  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const identityOf = (context) => context?.trackKey && context?.serverSessionId && Number.isSafeInteger(context.trackGeneration)
    ? JSON.stringify([context.serverSessionId, context.trackGeneration, context.trackKey]) : "";

  function defaultEnabled({ saved, saveData, reducedMotion }) {
    if (saved === "true" || saved === "false") return saved === "true";
    return !saveData && !reducedMotion;
  }

  class ContextContinuity {
    constructor({ now = () => performance.now(), graceMs = 4000 } = {}) { this.now = now; this.graceMs = graceMs; this.good = null; }
    update(context) {
      const c = { ...context }, now = this.now();
      const same = this.good && identityOf(c) === identityOf(this.good.context) && c.metadataKey === this.good.context.metadataKey;
      if (!same || !c.visible || c.state !== 'PLAYING' || !finite(c.speed) || c.speed <= 0 || c.recoverable === false) this.good = null;
      if (c.visible && c.connected && c.fresh && c.state === 'PLAYING' && finite(c.positionMs) && c.speed > 0) {
        this.good = { context: c, at: now };
        return c;
      }
      if (this.good && c.recoverable !== false && now - this.good.at <= this.graceMs) {
        const previous = this.good.context;
        const position = previous.positionMs + (now - this.good.at) * previous.speed;
        return { ...c, connected: true, fresh: true, recovering: true,
          positionMs: Math.min(position, finite(previous.durationMs) && previous.durationMs > 0 ? previous.durationMs : Infinity) };
      }
      return c;
    }
  }

  class Player {
    constructor(options) {
      this.options = options;
      this.now = options.now || (() => performance.now());
      this.setTimer = options.setTimeout || ((callback, delay) => setTimeout(callback, delay));
      this.clearTimer = options.clearTimeout || ((timer) => clearTimeout(timer));
      this.enabled = false;
      this.context = null;
      this.identity = "";
      this.durationReference = null;
      this.epoch = 0;
      this.video = null;
      this.listeners = [];
      this.request = null;
      this.playRequest = null;
      this.loadTimer = null;
      this.retryTimer = null;
      this.attempts = 0;
      this.terminal = false;
      this.terminalState = null;
      this.ready = false;
      this.buffering = false;
      this.shown = false;
      this.hasShownFrames = false;
      this.lastStatus = "";
      this.lastSyncAt = -Infinity;
      this.lastSeekAt = -Infinity;
      this.lastManualRetry = -Infinity;
      this.needsSeek = true;
      this.destroyed = false;
      this.status("off", "已关闭静音 MV，继续显示歌词。", false);
    }

    status(kind, message, retryable = false) {
      const value = { kind, message, retryable: Boolean(retryable && this.enabled && this.identity), loading: ["loading", "retrying"].includes(kind) };
      const signature = JSON.stringify(value);
      if (signature === this.lastStatus) return;
      this.lastStatus = signature;
      this.options.onStatus?.(value);
    }

    show(value) {
      if (value) this.hasShownFrames = true;
      if (this.shown === value) return;
      this.shown = value;
      this.options.onVisibility?.(value);
    }

    silence(video) {
      if (!video) return;
      if (!video.muted) video.muted = true;
      if (!video.defaultMuted) video.defaultMuted = true;
      if (video.volume !== 0) video.volume = 0;
    }

    pause() {
      this.playRequest = null;
      this.clearTimer(this.loadTimer);
      this.loadTimer = null;
      this.show(false);
      if (this.video) {
        this.silence(this.video);
        if (!this.video.paused) this.video.pause();
      }
    }

    cancelRequest() {
      const pending = this.request;
      this.request = null;
      if (pending) {
        this.clearTimer(pending.timer);
        pending.abort.abort();
      }
    }

    unload() {
      this.pause();
      this.hasShownFrames = false;
      this.clearTimer(this.loadTimer);
      this.loadTimer = null;
      const video = this.video;
      this.video = null;
      this.ready = false;
      this.buffering = false;
      this.needsSeek = true;
      for (const [target, name, handler] of this.listeners) target.removeEventListener(name, handler);
      this.listeners = [];
      if (video) {
        video.pause();
        video.removeAttribute("src");
        video.load();
        this.options.unmountVideo?.(video);
      }
    }

    reset() {
      this.epoch += 1;
      this.cancelRequest();
      this.clearTimer(this.retryTimer);
      this.retryTimer = null;
      this.unload();
      this.attempts = 0;
      this.terminal = false;
      this.terminalState = null;
      this.lastSyncAt = -Infinity;
      this.lastSeekAt = -Infinity;
    }

    setEnabled(value) {
      if (this.destroyed) return;
      const next = value === true;
      if (this.enabled === next) return;
      this.enabled = next;
      this.reset();
      this.update(this.context);
    }

    canRun() {
      const c = this.context;
      return Boolean(this.enabled && this.identity && c?.visible && c.connected && c.fresh && c.state === "PLAYING"
        && finite(c.positionMs) && c.positionMs >= 0 && finite(c.speed) && c.speed > 0 && c.speed <= 4);
    }

    update(context) {
      if (this.destroyed) return;
      const next = context || null;
      const identity = identityOf(next);
      const before = this.context;
      const wasRunning = this.canRun();
      const metadataChanged = this.identity === identity && before?.metadataKey !== next?.metadataKey;
      const durationChanged = finite(next?.durationMs) && next.durationMs > 0
        && (!finite(this.durationReference) || Math.abs(next.durationMs - this.durationReference) >= 1000);
      const seek = before && next && finite(before.positionMs) && finite(next.positionMs)
        && Math.abs(next.positionMs - before.positionMs - (wasRunning ? Math.max(0, this.now() - (this.updatedAt ?? this.now())) * before.speed : 0)) > 1000;
      if (identity !== this.identity || metadataChanged || durationChanged) {
        this.reset();
        this.durationReference = finite(next?.durationMs) ? next.durationMs : null;
      }
      this.context = next ? { ...next } : null;
      this.identity = identity;
      this.updatedAt = this.now();
      if (!this.enabled) { this.pause(); this.status("off", "已关闭静音 MV，继续显示歌词。", false); return; }
      if (!this.identity) { this.pause(); this.status("empty", "播放歌曲后，会自动寻找对应的静音 MV。", false); return; }
      if (!this.canRun()) {
        this.pause();
        if (this.request) { this.cancelRequest(); this.attempts = Math.max(0, this.attempts - 1); }
        this.clearTimer(this.retryTimer);
        this.retryTimer = null;
        const message = !next.visible ? "页面在后台，MV 已暂停。" : !next.connected || !next.fresh ? "等待手机的最新播放进度，暂时只显示歌词。" : next.state === "PAUSED" ? "手机已暂停，暂时只显示歌词。" : "等待手机开始播放，暂时只显示歌词。";
        this.status("waiting", message, this.terminal);
        this.needsSeek = true;
        return;
      }
      if (seek || !wasRunning) this.needsSeek = true;
      if (!this.video && !this.request && !this.retryTimer && !this.terminal) { void this.lookup(); return; }
      if (this.terminal && !this.video && !this.retryTimer && this.terminalState) this.status(this.terminalState.kind, this.terminalState.message, true);
      if (this.video) this.sync();
    }

    async lookup() {
      if (!this.canRun() || this.request || this.terminal || this.destroyed) return;
      const epoch = this.epoch;
      const context = { ...this.context };
      const pending = { epoch, abort: new AbortController(), timer: null };
      this.request = pending;
      this.attempts += 1;
      this.status("loading", "正在寻找并加载对应 MV…", false);
      const current = () => !this.destroyed && this.request === pending && this.epoch === epoch;
      pending.timer = this.setTimer(() => {
        if (!current()) return;
        this.request = null;
        pending.abort.abort();
        this.fail("MV 查询超时，已恢复纯歌词。", true);
      }, 30000);
      try {
        const result = await this.options.fetchMetadata(context, pending.abort.signal);
        if (!current()) return;
        this.clearTimer(pending.timer);
        this.request = null;
        if (identityOf(result) !== this.identity) {
          this.terminal = true;
          this.terminalState = { kind: "waiting", message: "歌曲状态已更新，等待最新 MV 信息。" };
          this.status(this.terminalState.kind, this.terminalState.message, true);
          return;
        }
        this.options.onMetadata?.(result);
        if (result.status !== "ready") {
          if (result.status === "unavailable") { this.fail("MV 暂时无法读取，继续显示歌词。", true); return; }
          this.terminal = true;
          this.terminalState = { kind: "not_found", message: "这首歌使用相关视频或动态氛围背景。" };
          this.status(this.terminalState.kind, this.terminalState.message, true);
          return;
        }
        let url;
        try { url = new URL(result.url); } catch (_) { this.fail("MV 地址不可用，继续显示歌词。", false); return; }
        if (url.protocol !== "https:" || !url.hostname.endsWith(".vod.126.net") || !/\.mp4$/i.test(url.pathname) || url.username || url.password) { this.fail("MV 地址不可用，继续显示歌词。", false); return; }
        if (!this.canRun()) return;
        try { this.attach(url.href, result, epoch); }
        catch (_) { if (this.epoch === epoch) this.fail("MV 暂时无法加载，继续显示歌词。", false); }
      } catch (error) {
        if (!current()) return;
        this.clearTimer(pending.timer);
        this.request = null;
        if (error?.status === 409) {
          this.terminal = true;
          this.terminalState = { kind: "waiting", message: "歌曲状态已更新，等待最新 MV 信息。" };
          this.status(this.terminalState.kind, this.terminalState.message, true);
        } else this.fail("MV 暂时无法读取，继续显示歌词。", true);
      }
    }

    attach(url, metadata, epoch) {
      this.unload();
      const video = this.options.createVideo();
      this.video = video;
      this.metadata = metadata;
      this.terminalState = null;
      this.silence(video);
      video.controls = false;
      video.loop = false;
      video.playsInline = true;
      video.disablePictureInPicture = true;
      video.preload = "metadata";
      video.setAttribute("muted", "");
      video.setAttribute("playsinline", "");
      video.setAttribute("webkit-playsinline", "");
      video.setAttribute("disablepictureinpicture", "");
      video.setAttribute("aria-hidden", "true");
      video.tabIndex = -1;
      const current = () => !this.destroyed && this.epoch === epoch && this.video === video;
      const listen = (name, handler) => { video.addEventListener(name, handler); this.listeners.push([video, name, handler]); };
      listen("volumechange", () => { this.silence(video); });
      listen("loadedmetadata", () => { if (current()) { this.needsSeek = true; this.sync(); } });
      listen("canplay", () => { if (current()) { this.ready = true; this.buffering = false; this.lastSyncAt = -Infinity; this.clearTimer(this.loadTimer); this.loadTimer = null; this.sync(); } });
      listen("seeked", () => { if (current()) this.sync(); });
      listen("playing", () => {
        this.silence(video);
        if (!current() || !this.canRun()) { video.pause(); if (current()) this.show(false); return; }
        if (!video.seeking) {
          this.buffering = false;
          this.clearTimer(this.loadTimer);
          this.loadTimer = null;
          this.sync();
        }
      });
      const waitForFrames = () => {
        if (!current() || !this.canRun()) return;
        this.buffering = true;
        this.show(this.hasShownFrames);
        this.status("loading", "MV 正在缓冲，歌词照常显示。", false);
        this.watchLoad(epoch, video);
      };
      listen("waiting", waitForFrames);
      listen("stalled", () => { if (!video.paused) waitForFrames(); });
      listen("ended", () => { if (current()) { this.show(this.canRun() && this.hasShownFrames); this.status("ended", "视频已结束，保留当前画面等待歌曲结束。", false); } });
      listen("error", () => { if (current()) this.fail("MV 加载失败，已恢复纯歌词。", true); });
      this.options.mountVideo?.(video);
      video.src = url;
      video.load();
      if (current()) this.watchLoad(epoch, video);
    }

    watchLoad(epoch, video) {
      if (this.loadTimer) return;
      this.loadTimer = this.setTimer(() => {
        this.loadTimer = null;
        if (this.epoch === epoch && this.video === video) this.fail("MV 加载超时，已恢复纯歌词。", true);
      }, 12000);
    }

    targetBuffered(video, target) {
      const end = finite(video.duration) && video.duration > 0 ? Math.min(target + 0.8, video.duration - 0.05) : target + 0.8;
      try {
        for (let i = 0; i < video.buffered.length; i += 1) {
          if (video.buffered.start(i) <= target && video.buffered.end(i) >= end) return true;
        }
      } catch (_) { /* Missing or changing ranges are treated as still buffering. */ }
      return false;
    }

    sync() {
      const video = this.video;
      if (!video) return;
      try {
        this.silence(video);
        if (!this.canRun()) { this.pause(); return; }
        if (!this.ready || video.readyState < 2) this.watchLoad(this.epoch, video);
        if (video.readyState < 1) return;
        if (this.ready && video.readyState < 2) {
          this.buffering = true;
          this.show(this.hasShownFrames);
          this.status("loading", "MV 正在缓冲，歌词照常显示。", false);
        }
        const target = this.context.positionMs / 1000;
        if (finite(video.duration) && video.duration > 0 && target >= video.duration - 0.05) {
          this.pause();
          this.show(this.hasShownFrames);
          this.status("ended", "视频已结束，保留当前画面等待歌曲结束。", false);
          return;
        }
        const now = this.now();
        if (this.needsSeek || now - this.lastSyncAt >= 250) {
          this.lastSyncAt = now;
          const difference = Math.abs(video.currentTime - target);
          const correctDrift = this.ready && video.readyState >= 2 && !this.buffering && difference > 0.9 && this.targetBuffered(video, target);
          let assignedSeek = false;
          if (!video.seeking && (this.needsSeek && difference > 0.12 || correctDrift) && (this.needsSeek || now - this.lastSeekAt >= 800)) {
            this.show(this.hasShownFrames);
            this.lastSeekAt = now;
            video.currentTime = target;
            assignedSeek = true;
          }
          if (!video.seeking || assignedSeek) this.needsSeek = false;
        }
        if (video.playbackRate !== this.context.speed) video.playbackRate = this.context.speed;
        if (this.ready && video.readyState >= 2 && !this.buffering && !video.seeking && !video.paused && Math.abs(video.currentTime - target) <= 0.9) {
          this.clearTimer(this.loadTimer);
          this.loadTimer = null;
          this.show(true);
          this.status("playing", this.metadata?.match === "search" ? "正在显示匹配到的静音 MV。" : "正在显示这首歌的静音 MV。", false);
        } else if (!video.seeking && Math.abs(video.currentTime - target) > 0.9 && !this.targetBuffered(video, target)) {
          this.show(this.hasShownFrames);
          this.status("loading", "MV 正在缓冲并对齐进度，歌词照常显示。", false);
          this.watchLoad(this.epoch, video);
        }
        if (!this.ready || video.readyState < 2 || video.seeking || this.playRequest || !video.paused) return;
        const pending = { video, epoch: this.epoch };
        this.playRequest = pending;
        this.silence(video);
        Promise.resolve(video.play()).then(() => {
          this.silence(video);
          const current = !this.destroyed && this.video === video && this.epoch === pending.epoch;
          if (!current || !this.canRun()) video.pause();
          if (this.playRequest === pending) this.playRequest = null;
        }).catch((error) => {
          if (this.playRequest !== pending || this.video !== video || this.epoch !== pending.epoch) return;
          this.playRequest = null;
          if (!this.canRun()) { this.pause(); return; }
          this.fail(error?.name === "NotAllowedError" ? "浏览器暂未允许播放静音 MV，可点击重试。" : "MV 暂时无法播放，继续显示歌词。", error?.name !== "NotAllowedError");
        });
      } catch (_) {
        this.fail("MV 暂时无法同步，继续显示歌词。", false);
      }
    }

    fail(message, retry) {
      this.unload();
      this.terminal = true;
      this.terminalState = { kind: "error", message };
      this.status("error", message, true);
      if (retry && this.attempts < 2 && this.canRun() && !this.destroyed) {
        const epoch = this.epoch;
        this.status("retrying", "MV 暂时不可用，稍后再试一次；歌词照常显示。", false);
        this.retryTimer = this.setTimer(() => {
          this.retryTimer = null;
          if (this.epoch !== epoch || !this.canRun()) return;
          this.terminal = false;
          void this.lookup();
        }, 2500);
      }
    }

    retry() {
      if (!this.enabled || !this.identity || this.request || this.now() - this.lastManualRetry < 2000 || this.destroyed) return;
      this.lastManualRetry = this.now();
      this.reset();
      this.update(this.context);
    }

    destroy() {
      this.destroyed = true;
      this.reset();
      this.enabled = false;
    }
  }

  return { Player, defaultEnabled, ContextContinuity };
});
