/* The phone owns audio. The page displays lyrics and sends explicit playback requests. */
"use strict";

(() => {
  const appBase = new URL("./", document.baseURI);
  const inviteParameters = new URLSearchParams(location.hash.slice(1));
  let inviteToken = inviteParameters.get("key");
  if (inviteParameters.has("key")) {
    inviteParameters.delete("key");
    const cleanUrl = new URL(location.href);
    cleanUrl.hash = inviteParameters.toString();
    history.replaceState(history.state, "", cleanUrl.pathname + cleanUrl.search + cleanUrl.hash);
  }
  const appUrl = (path) => new URL(path.replace(/^\/+/, ""), appBase);
  const byId = (id) => document.getElementById(id);
  const dom = Object.fromEntries([
    "appShell", "homeTopbar", "homeFooter", "pureLyricsToggle", "giftPendingBadge",
    "phonePlaybackButton", "phonePlaybackLabel", "phonePlaybackStatus", "phonePauseIcon", "phoneResumeIcon",
    "mvBackdrop", "mvMedia", "mvToggle", "mvStatus", "mvRetry",
    "performanceEditor", "performanceClose", "performanceSongTitle", "performanceForm", "performanceSingerOne", "performanceSingerTwo", "performanceDedication", "performanceCount", "performanceStatus", "performanceAdd", "performancePlay",
    "connectionBadge", "connectionLabel", "settingsOpen", "settingsClose", "settingsPanel", "panelBackdrop",
    "fullscreenButton", "playbackLabel", "trackTitle", "trackArtist", "nextSingerReminder", "nextSingerTitle", "nextSingerName", "notice", "noticeText",
    "reconnectButton", "lyricViewport", "lyricList", "plainLyricsNotice", "emptyState", "emptyTitle", "emptyDescription", "emptyAction",
    "accessibleLyric", "elapsedTime", "durationTime", "progressTrack", "progressFill", "lyricMode", "syncLabel",
    "globalLater", "globalEarlier", "offsetReadout", "totalOffset", "offsetReset", "globalOffsetInput", "trackOffsetInput",
    "lyricsFormat", "searchForm", "lyricQuery", "searchButton", "searchStatus", "candidateList", "lyricFile",
    "lyricsSource", "lyricsWarnings", "panelReconnect", "deviceName", "deviceStatus", "connectionMessage", "actionError", "toast",
    "cloudAccess", "logoutButton", "loginOverlay", "loginForm", "accessCode", "loginButton", "loginStatus",
    "songPanelOpen", "songPanelClose", "songPanel", "songQueueBadge", "songAvailability", "songCommandStatus", "songCommandTitle", "songCommandMessage", "homeNextButton", "homeNextLabel",
    "songSearchTab", "songQueueTab", "songQueueCount", "songSearchView", "songQueueView", "songSearchForm", "songQuery", "songSearchButton", "songSearchStatus", "songSearchResults",
    "songQueueList", "songQueueEmpty", "songGoSearch", "songActionError", "songNextHint", "songNextButton", "songNextDescription",
    "autoNextCard", "autoNextLabel", "autoNextStatus", "autoNextToggle", "autoNextRetry",
    "settingsAccountGate", "settingsAccountMessage", "settingsAccountOpen", "accountCard", "accountTitle", "accountDescription", "accountEmail", "accountLogout", "googleButton", "accountRetry", "accountStatus",
    "songHistoryTab", "songHistoryView", "songHistoryRefresh", "songHistoryStatus", "songHistoryList",
    "playbackHistoryTab", "playbackHistoryView", "playbackHistoryRefresh", "playbackHistoryForm", "playbackHistoryQuery", "playbackHistorySearch", "playbackHistoryStatus", "playbackHistoryList", "playbackHistoryMore", "playbackHistoryLogin",
    "randomSongPick", "randomSongPickLabel", "randomSongStatus", "randomSongResult", "randomSongDetails", "randomSongChoose",
    "interactionOpen", "interactionClose", "interactionPanel", "interactionDisplay", "interactionLoginGate", "interactionLoginMessage", "interactionLogin", "sendFlower", "blessingForm", "blessingText", "blessingCount", "sendBlessing", "interactionStatus", "showInteractions",
    "giftDisplay", "requestRocket", "requestCarnival", "giftStatus", "myGifts", "giftRefresh", "myGiftList", "giftAdminSection", "giftPendingCount", "giftAdminList",
  ].map((id) => [id, byId(id)]));

  let snapshot = null;
  let lastSeq = -1;
  let serverSessionId = null;
  let receivedAt = 0;
  let anchorAt = 0;
  let socket = null;
  let connectionEpoch = 0;
  let serviceConnected = false;
  let reconnectTimer = null;
  let reconnectDelay = 800;
  let serverClockOffset = null;
  let clockEpoch = 0;
  let lyricsSignature = null;
  let lines = [];
  let plainLyrics = false;
  let hasTimedWords = false;
  let lineElements = [];
  let wordElements = [];
  let activeIndex = -2;
  let forceJump = false;
  let lastRenderedSecond = null;
  let lastProgress = null;
  let previousStale = null;
  let nextSingerSignature = null;
  let musicVideoPlayer = null;
  let musicVideoStatus = { loading: false };
  let pureLyricsEnabled = true;
  let chromeIdle = false;
  let chromeIdleTimer = null;
  let keyboardNavigation = false;
  let wakePointer = null;
  const wakeKeys = new Set();
  let performanceTarget = null;
  let performanceSubmitting = null;
  let performanceReturnFocus = null;
  let focusGiftReviews = false;
  let pendingSettings = {};
  let settingsTimer = null;
  let savingSettings = false;
  let searchEpoch = 0;
  let lastCandidatesSignature = "";
  let toastTimer = null;
  let lastFocus = null;
  let waitingForFreshState = false;
  let resumeFrozenPosition = null;
  let lastResumeWall = -Infinity;
  let lastFrameAt = performance.now();
  let lastFrameWall = Date.now();
  let appInfo = { mode: "local", authRequired: false, authenticated: true };
  let bootstrapComplete = false;
  let bootstrapPending = false;
  let loginPending = false;
  let account = { required: false, configured: false, user: null, csrfToken: null, clientId: null, isAdmin: false, isBarAdmin: false };
  let accountReady = false;
  let accountEpoch = 0;
  let accountLoadError = "";
  let googleSdkPromise = null;
  let googleAttempt = 0;
  let googlePhase = "idle";
  let googleMessage = "";
  let googleError = false;
  let historyEpoch = 0;
  let historyPending = false;
  let playbackHistoryEpoch = 0;
  let playbackHistoryPending = false;
  let playbackHistoryItems = [];
  let playbackHistoryRows = [];
  let playbackHistoryCursor = null;
  let playbackHistoryTotal = null;
  let playbackHistoryRevision = -1;
  let playbackHistoryObservedRevision = -1;
  let playbackHistoryQuery = "";
  let playbackHistoryLoaded = false;
  let playbackHistoryError = "";
  let playbackHistoryDirty = false;
  let randomSongEpoch = 0;
  let randomSongPending = false;
  let randomSongItem = null;
  let randomSongPreviousId = null;
  let songControl = { available: false, message: "", queue: [], command: null, autoNext: null, playbackControl: null, revision: -1 };
  let songQueueSignature = null;
  let songSearchEpoch = 0;
  let songSearchPending = false;
  let songSearchedQuery = "";
  let songResultRows = [];
  let songQueueRows = [];
  let localPlayRequest = null;
  let localPlaybackAction = null;
  let playbackRequestError = "";
  let autoNextRequest = null;
  let queueMoveRequest = null;
  let interactionRequest = null;
  let interactionSessionId = null;
  let interactionCursor = -1;
  let interactionSupported = false;
  let interactionNeedsBaseline = true;
  let interactionsVisible = true;
  let interactionMessage = "";
  let interactionError = false;
  let activeGift = null;
  let giftEpoch = 0;
  let giftLoading = false;
  let giftLoaded = false;
  let giftConfigured = false;
  let giftListIsAdmin = false;
  let giftItems = [];
  let giftTotal = 0;
  let giftPendingCount = 0;
  let giftMutation = null;
  let giftMessage = "";
  let giftLoadError = "";
  let giftActionError = false;
  let giftListSignature = null;
  let giftReviewRows = [];
  const seenInteractions = new Set();
  const activeInteractions = new Map();
  const interactionStorageKey = `ktv.showInteractions:${appBase.pathname}`;
  const pureLyricsStorageKey = `ktv.pureLyrics:${appBase.pathname}`;
  const musicVideoStorageKey = `ktv.musicVideo:${appBase.pathname}`;
  try { interactionsVisible = localStorage.getItem(interactionStorageKey) !== "false"; } catch (_) { /* Viewing preferences are optional. */ }
  try { pureLyricsEnabled = localStorage.getItem(pureLyricsStorageKey) !== "false"; } catch (_) { /* The default still works without storage. */ }
  const pendingSongAdds = new Map();
  const pendingSongRemoves = new Set();
  const songRequestIds = new Map();

  const finite = (value) => typeof value === "number" && Number.isFinite(value);
  const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
  const stateName = () => String(snapshot?.playback?.state ?? "UNKNOWN").toUpperCase();
  const generation = () => snapshot?.trackGeneration;
  const settings = () => ({ globalOffsetMs: 0, trackOffsetMs: 0, ...snapshot?.settings, ...pendingSettings });
  const offsetTotal = () => Number(settings().globalOffsetMs) + Number(settings().trackOffsetMs);
  const elapsedAge = (now = performance.now()) => Math.max(0, now - receivedAt);
  const sampleAge = (now = performance.now()) => Math.max(0, Number(snapshot?.connection?.lastSampleAgeMs ?? 0)) + elapsedAge(now);
  const stale = (now = performance.now()) => waitingForFreshState || !snapshot || snapshot.playback?.syncStatus === "stale" || sampleAge(now) >= 3000;

  function initializeMusicVideo() {
    try { createMusicVideoPlayer(); }
    catch (_) {
      try { musicVideoPlayer?.destroy(); } catch (_) { /* Initialization cannot interrupt the lyrics page. */ }
      musicVideoPlayer = null;
      dom.mvBackdrop.hidden = true;
      dom.appShell.classList.remove("has-mv");
      dom.mvToggle.disabled = true;
      dom.mvStatus.textContent = "MV 背景暂不可用，歌词照常显示。";
      dom.mvRetry.hidden = true;
    }
  }

  let relatedBackdrops = null;
  let musicVideoContinuity = null;
  function createMusicVideoPlayer() {
    const api = globalThis.KTVMusicVideo;
    if (!api?.Player) { dom.mvToggle.disabled = true; dom.mvStatus.textContent = "MV 背景暂不可用，歌词照常显示。"; return; }
    let saved = null;
    try { saved = localStorage.getItem(musicVideoStorageKey); } catch (_) { /* Defaults work when local storage is unavailable. */ }
    const enabled = api.defaultEnabled({ saved, width: window.innerWidth, saveData: navigator.connection?.saveData === true, reducedMotion: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches === true });
    musicVideoContinuity = new api.ContextContinuity();
    relatedBackdrops = new globalThis.KTVBackdrops(
      () => musicVideoPlayer?.setEnabled(dom.mvToggle.checked && !relatedBackdrops.overrideNative),
      async (selection, binding) => {
        const result = await request("/api/background", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ selection, binding }) });
        acceptSnapshot(result);
        syncMusicVideo();
      });
    musicVideoPlayer = new api.Player({
      onMetadata: result => relatedBackdrops.metadata(result),
      createVideo: () => { const video = document.createElement("video"); video.id = "mvVideo"; return video; },
      mountVideo: (video) => dom.mvMedia.replaceChildren(video),
      unmountVideo: (video) => video.remove(),
      onVisibility: (visible) => { dom.mvBackdrop.hidden = !visible; dom.appShell.classList.toggle("has-mv", visible); },
      onStatus: (value) => {
        musicVideoStatus = value;
        dom.mvStatus.textContent = value.message;
        dom.mvStatus.classList.toggle("is-error", value.kind === "error");
        dom.mvRetry.hidden = !value.retryable;
      },
      fetchMetadata: async (context, signal) => {
        const parameters = new URLSearchParams({ trackGeneration: String(context.trackGeneration), trackKey: context.trackKey, serverSessionId: context.serverSessionId });
        const response = await fetch(appUrl(`api/mv?${parameters}`), { cache: "no-store", credentials: "same-origin", signal });
        if (!response.ok) { const error = new Error("MV 暂不可用"); error.status = response.status; throw error; }
        return await response.json();
      },
    });
    dom.mvToggle.checked = enabled;
    musicVideoPlayer.setEnabled(enabled);
  }

  function syncMusicVideo(now = performance.now()) {
    if (!musicVideoPlayer) return;
    try {
      const track = snapshot?.track;
      const mvContext = musicVideoContinuity.update({
        serverSessionId: snapshot?.serverSessionId || "", trackGeneration: generation(), trackKey: track?.key || "",
        metadataKey: JSON.stringify([track?.title, track?.artist, track?.album]), durationMs: snapshot?.playback?.durationMs,
        state: stateName(), positionMs: playbackPosition(now, snapshot?.playback?.durationMs || Infinity), speed: snapshot?.playback?.speed,
        connected: serviceConnected && snapshot?.connection?.status === "connected",
        fresh: finite(snapshot?.connection?.lastSampleAgeMs) && !stale(now) && snapshot?.playback?.syncStatus === "estimated",
        recoverable: ['estimated', 'stale'].includes(snapshot?.playback?.syncStatus),
        visible: !document.hidden,
      });
      relatedBackdrops?.update(mvContext, dom.mvToggle.checked, musicVideoPlayer.shown, musicVideoStatus.kind, snapshot?.backgroundSelection);
      dom.mvStatus.hidden = Boolean(dom.mvToggle.checked && relatedBackdrops?.overrideNative);
      if (musicVideoPlayer.enabled !== (dom.mvToggle.checked && !relatedBackdrops?.overrideNative)) musicVideoPlayer.setEnabled(dom.mvToggle.checked && !relatedBackdrops?.overrideNative);
      musicVideoPlayer.update(mvContext);
      dom.mvRetry.disabled = !serviceConnected || !track || document.hidden || musicVideoStatus.loading;
    } catch (_) {
      try { musicVideoPlayer.destroy(); relatedBackdrops?.remove(); if (relatedBackdrops) relatedBackdrops.ambient.hidden = true; } catch (_) { /* Video errors cannot stop lyrics. */ }
      musicVideoPlayer = null;
      dom.mvBackdrop.hidden = true;
      dom.appShell.classList.remove("has-mv");
      dom.mvToggle.disabled = true;
      dom.mvStatus.textContent = "MV 背景暂不可用，歌词照常显示。";
      dom.mvRetry.hidden = true;
    }
  }

  function chromeMustStayVisible() {
    const focused = document.activeElement;
    return !pureLyricsEnabled || document.hidden || !dom.settingsPanel.hidden || !dom.songPanel.hidden || !dom.interactionPanel.hidden || !dom.loginOverlay.hidden
      || Boolean(focused?.matches?.("input,textarea,select,[contenteditable='true']"))
      || Boolean(keyboardNavigation && focused?.closest?.("button,a[href],input,textarea,select,[tabindex]"));
  }

  function setChromeIdle(value) {
    chromeIdle = value;
    dom.appShell.classList.toggle("is-pure-idle", value);
    dom.homeTopbar.inert = value;
    dom.homeFooter.inert = value;
  }

  function checkChromeIdle() {
    clearTimeout(chromeIdleTimer);
    if (!chromeMustStayVisible()) setChromeIdle(true);
    else if (pureLyricsEnabled && !document.hidden) chromeIdleTimer = setTimeout(checkChromeIdle, 6000);
  }

  function wakeChrome() {
    if (chromeIdle) setChromeIdle(false);
    clearTimeout(chromeIdleTimer);
    dom.pureLyricsToggle.checked = pureLyricsEnabled;
    if (pureLyricsEnabled && !document.hidden) chromeIdleTimer = setTimeout(checkChromeIdle, 6000);
  }

  function onWakePointer(event) {
    keyboardNavigation = false;
    const wasIdle = chromeIdle;
    wakePointer = null;
    wakeChrome();
    if (wasIdle) {
      wakePointer = { id: event.pointerId, until: performance.now() + 1800 };
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }

  function onWakeClick(event) {
    if (!wakePointer) return;
    const suppress = performance.now() <= wakePointer.until && (event.pointerId == null || event.pointerId === wakePointer.id || event.pointerId === -1);
    wakePointer = null;
    if (suppress) { event.preventDefault(); event.stopImmediatePropagation(); }
  }

  function onWakeKey(event) {
    keyboardNavigation = true;
    const wasIdle = chromeIdle;
    wakeChrome();
    const key = event.code || event.key;
    if ((wasIdle && event.key !== "Tab" || wakeKeys.has(key)) && !event.ctrlKey && !event.metaKey && !event.altKey) {
      wakeKeys.add(key);
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }

  function formatTime(ms) {
    if (!finite(ms)) return "—:—";
    const seconds = Math.floor(Math.max(0, ms) / 1000);
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  }

  function playbackPosition(now = performance.now(), duration = snapshot?.track?.durationMs) {
    if (waitingForFreshState) return resumeFrozenPosition;
    const value = snapshot?.playback?.positionMs;
    if (!finite(value)) return null;
    let position = value;
    const playback = snapshot.playback;
    if (stateName() === "PLAYING" && finite(playback.speed) && playback.syncStatus !== "unavailable" && playback.syncStatus !== "stale") {
      const budget = Math.max(0, 3000 - Number(snapshot.connection?.lastSampleAgeMs ?? 0));
      const safeNow = Math.min(now, receivedAt + budget);
      position += Math.max(0, safeNow - anchorAt) * playback.speed;
    }
    return clamp(position, 0, finite(duration) && duration > 0 ? duration : Number.MAX_SAFE_INTEGER);
  }

  function renderNextSingerReminder(now = performance.now()) {
    const duration = snapshot?.playback?.durationMs;
    const speed = snapshot?.playback?.speed;
    const automatic = songControl.autoNext;
    const nextSong = songControl.queue[0];
    const position = finite(duration) && duration > 0 ? playbackPosition(now, duration) : null;
    const remaining = finite(position) && finite(speed) && speed > 0 ? (duration - position) / speed : null;
    const visible = !document.hidden && Boolean(snapshot?.track?.key) && serviceConnected && snapshot?.connection?.status === "connected" && songControl.available
      && finite(snapshot?.connection?.lastSampleAgeMs) && !stale(now) && snapshot?.playback?.syncStatus === "estimated"
      && stateName() === "PLAYING" && automatic?.enabled === true && automatic.status === "watching"
      && !songPlaybackBusy() && !autoNextRequest && !queueMoveRequest && Boolean(nextSong)
      && finite(duration) && duration > 0 && duration <= 86400000 && finite(remaining) && remaining > 0 && remaining <= 30000;
    if (!visible) {
      if (nextSingerSignature !== null) {
        nextSingerSignature = null;
        dom.nextSingerTitle.textContent = "";
        dom.nextSingerName.textContent = "";
      }
      if (!dom.nextSingerReminder.hidden) dom.nextSingerReminder.hidden = true;
      return;
    }
    const title = String(nextSong.title || "未命名歌曲");
    const singers = performanceSingers(nextSong.performance);
    const name = singers.length ? singers.join(" / ") : typeof nextSong.requestedBy?.name === "string" && nextSong.requestedBy.name.trim() ? nextSong.requestedBy.name.trim() : "下一位歌友";
    const signature = JSON.stringify([snapshot.track?.key, nextSong.entryId, title, name]);
    if (signature !== nextSingerSignature) {
      nextSingerSignature = signature;
      dom.nextSingerTitle.textContent = title;
      dom.nextSingerName.textContent = name;
    }
    if (dom.nextSingerReminder.hidden) dom.nextSingerReminder.hidden = false;
  }

  async function request(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 18000);
    try {
      const headers = new Headers(options.headers);
      if ((account.required || path.startsWith("/api/gifts")) && account.csrfToken && options.method && options.method !== "GET" && !path.startsWith("/api/auth/google")) headers.set("X-KTV-CSRF", account.csrfToken);
      const response = await fetch(appUrl(path), { cache: "no-store", credentials: "same-origin", ...options, headers, signal: controller.signal });
      const contentType = response.headers.get("content-type") || "";
      const body = contentType.includes("application/json") ? await response.json() : await response.text();
      if (!response.ok) {
        const code = typeof body === "object" && body ? body.code : null;
        const googleAuthError = ["login_required", "csrf_invalid"].includes(code) || path.startsWith("/api/auth/google");
        const message = code === "login_required" ? "请先使用 Google 账号登录，再进行此操作。" : code === "csrf_invalid" ? "登录状态已更新，请重试刚才的操作。" : response.status === 401 && appInfo.authRequired && !googleAuthError ? (path.endsWith("/login") ? "访问码不正确或已失效，请重新输入。" : "访问已过期，请重新输入访问码。") : typeof body === "string" ? body : body.error || body.message || `请求失败（${response.status}）`;
        const error = new Error(message);
        error.status = response.status;
        error.code = code;
        if (code === "login_required") {
          clearAccountSession();
          googleMessage = message;
          renderAccount();
        } else if (code === "csrf_invalid") void refreshAccount();
        else if (response.status === 401 && appInfo.authRequired && !googleAuthError && !account.required && !path.endsWith("/login")) requireLogin(message);
        throw error;
      }
      return body;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("请求超时，请检查本地服务或网络连接。");
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function post(path, body) {
    return request(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }

  function errorMessage(error) {
    return error instanceof Error ? error.message : String(error);
  }

  function showError(error) {
    const message = errorMessage(error);
    if (!dom.loginOverlay.hidden) {
      dom.loginStatus.textContent = message;
      dom.loginStatus.classList.add("is-error");
      return;
    }
    dom.actionError.textContent = message;
    dom.actionError.hidden = false;
    showToast(message);
  }

  function clearError() {
    dom.actionError.hidden = true;
    dom.actionError.textContent = "";
  }

  function showToast(message) {
    clearTimeout(toastTimer);
    dom.toast.textContent = message;
    dom.toast.hidden = false;
    toastTimer = setTimeout(() => { dom.toast.hidden = true; }, 4200);
  }

  function canUseProtectedActions() {
    return accountReady && (!account.required || Boolean(account.configured && account.user && account.csrfToken));
  }

  function accountGateMessage() {
    if (!accountReady) return accountLoadError || "正在确认登录状态…";
    if (!account.required) return "";
    if (!account.configured) return "Google 登录尚未配置，暂时不能点歌";
    return "使用 Google 账号登录后，可以点歌和调整歌词。";
  }

  function guardAccount() {
    if (canUseProtectedActions()) return true;
    showToast(accountGateMessage());
    return false;
  }

  function publishAccountState(ready = accountReady) {
    window.dispatchEvent(new CustomEvent("ktv-account-change", { detail: {
      userId: ready ? account.user?.id || null : null,
      isBarAdmin: Boolean(ready && account.user && account.isBarAdmin), ready: Boolean(ready),
    } }));
  }

  function clearAccountSession() {
    accountEpoch += 1;
    account = { ...account, required: true, user: null, csrfToken: null, isAdmin: false, isBarAdmin: false };
    accountReady = true;
    publishAccountState();
    googleAttempt += 1;
    googlePhase = "idle";
    dom.googleButton.replaceChildren();
    clearPrivateViews();
  }

  function clearPrivateViews() {
    closePerformanceEditor(false);
    pendingSongAdds.clear();
    resetGifts();
    interactionRequest = null;
    interactionMessage = "";
    interactionError = false;
    dom.blessingText.value = "";
    songSearchEpoch += 1;
    songSearchPending = false;
    historyEpoch += 1;
    historyPending = false;
    dom.songHistoryList.replaceChildren();
    dom.songHistoryStatus.textContent = "";
    if (!dom.songHistoryView.hidden) selectSongTab("queue");
    renderSongResults([]);
    dom.songSearchStatus.textContent = "找到喜欢的歌，立即播放或加入歌单。";
    dom.songSearchButton.textContent = "搜索";
    clearTimeout(settingsTimer);
    pendingSettings = {};
    renderSettings();
    songRequestIds.clear();
  }

  async function refreshAccount() {
    const epoch = ++accountEpoch;
    try {
      let result;
      try { result = await request("/api/account"); }
      catch (error) {
        if (error.status !== 404 || appInfo.mode !== "local") throw error;
        result = { required: false, configured: false, user: null }; // Older local servers remain usable.
      }
      if (epoch !== accountEpoch) return;
      const previousUser = account.user?.id;
      const previousAdmin = account.isAdmin;
      account = { required: Boolean(result.required), configured: Boolean(result.configured), user: result.user || null, csrfToken: result.csrfToken || null, clientId: result.clientId || null, isAdmin: result.isAdmin === true, isBarAdmin: result.isBarAdmin === true };
      accountReady = true;
      accountLoadError = "";
      if (previousUser !== account.user?.id) clearPrivateViews();
      else if (previousAdmin !== account.isAdmin) resetGifts();
    } catch (error) {
      if (epoch !== accountEpoch) return;
      accountReady = false;
      accountLoadError = "暂时无法确认登录状态，请重试。";
    }
    if (epoch === accountEpoch) {
      publishAccountState();
      renderAccount();
      if ((!dom.interactionPanel.hidden || account.isAdmin) && interactionAccountAllowed() && !giftLoaded) void loadGifts();
    }
  }

  function renderAccount() {
    const allowed = canUseProtectedActions();
    const signedIn = accountReady && account.required && Boolean(account.user);
    renderSongPanelContext();
    dom.accountTitle.textContent = signedIn ? (account.user.name || "已登录 Google 账号") : "登录后，点一首喜欢的歌";
    dom.accountDescription.textContent = signedIn ? "“我的点歌”仅展示当前账号的记录。" : accountGateMessage();
    dom.accountEmail.hidden = !signedIn || !account.user.email;
    dom.accountEmail.textContent = signedIn ? account.user.email || "" : "";
    dom.accountLogout.hidden = !signedIn;
    dom.accountLogout.disabled = googlePhase === "logout";
    dom.googleButton.hidden = signedIn || !accountReady || !account.configured || !["ready", "waiting"].includes(googlePhase);
    dom.googleButton.inert = googlePhase !== "ready";
    dom.accountRetry.hidden = signedIn || (accountReady && !account.required) || (accountReady && !account.configured);
    dom.accountRetry.disabled = ["preparing", "verifying", "logout"].includes(googlePhase);
    dom.accountRetry.textContent = !accountReady ? "重新确认登录状态" : googlePhase === "preparing" ? "正在准备登录…" : googlePhase === "idle" ? "准备 Google 登录" : "重新准备 Google 登录";
    dom.accountStatus.textContent = accountLoadError || googleMessage || (!signedIn && account.required ? "公开歌词与大家的歌单，无需登录即可观看。" : "");
    dom.accountStatus.classList.toggle("is-error", Boolean(accountLoadError || googleError));
    dom.songHistoryTab.hidden = !signedIn;
    dom.settingsAccountGate.hidden = allowed;
    dom.settingsAccountMessage.textContent = accountGateMessage();
    for (const button of [dom.globalLater, dom.globalEarlier, dom.offsetReset, dom.globalOffsetInput, dom.panelReconnect, dom.reconnectButton]) button.disabled = !allowed;
    dom.trackOffsetInput.disabled = !allowed || !snapshot?.track;
    dom.searchButton.disabled = !allowed || !snapshot?.track;
    dom.lyricQuery.disabled = !allowed;
    dom.lyricFile.disabled = !allowed || !snapshot?.track;
    for (const button of dom.candidateList.querySelectorAll("button")) button.disabled = !allowed;
    dom.songQuery.disabled = !allowed;
    dom.songSearchButton.disabled = !allowed || songSearchPending;
    renderSongControl();
    renderInteractionControls();
  }

  function loadGoogleSdk() {
    if (window.google?.accounts?.id) return Promise.resolve(window.google.accounts.id);
    if (googleSdkPromise) return googleSdkPromise;
    googleSdkPromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      let settled = false;
      script.src = "https://accounts.google.com/gsi/client";
      script.async = true;
      script.defer = true;
      const timeout = setTimeout(() => fail(), 15000);
      function fail() {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        script.remove();
        googleSdkPromise = null;
        reject(new Error("Google 登录组件未能加载，请检查网络后重试。"));
      }
      script.onload = () => {
        if (settled) return;
        clearTimeout(timeout);
        if (window.google?.accounts?.id) { settled = true; resolve(window.google.accounts.id); }
        else fail();
      };
      script.onerror = fail;
      document.head.appendChild(script);
    });
    return googleSdkPromise;
  }

  async function prepareGoogleLogin() {
    if (["preparing", "verifying", "logout"].includes(googlePhase)) return;
    if (!accountReady) await refreshAccount();
    if (!accountReady || !account.required || !account.configured || account.user) return;
    const attempt = ++googleAttempt;
    googlePhase = "preparing";
    googleMessage = "正在准备安全登录…";
    googleError = false;
    dom.googleButton.replaceChildren();
    renderAccount();
    try {
      const gis = await loadGoogleSdk();
      if (attempt !== googleAttempt) return;
      const challenge = await post("/api/auth/google/challenge", {});
      if (attempt !== googleAttempt) return;
      if (!challenge.clientId || !challenge.nonce || !challenge.csrfToken) throw new Error("登录配置不完整，请联系网站管理员。");
      gis.initialize({
        client_id: challenge.clientId,
        nonce: challenge.nonce,
        auto_select: false,
        ux_mode: "popup",
        callback: (response) => { void completeGoogleLogin(response, challenge, attempt); },
      });
      googlePhase = "ready";
      googleMessage = "选择 Google 账号登录，无需提供 Gmail 权限。";
      renderAccount();
      gis.renderButton(dom.googleButton, {
        type: "standard", theme: "outline", size: "large", text: "signin_with", shape: "rectangular", locale: "zh_CN",
        width: Math.max(200, Math.min(360, dom.googleButton.clientWidth || 280)),
        click_listener: () => {
          if (attempt !== googleAttempt || googlePhase !== "ready") return;
          googlePhase = "waiting";
          googleMessage = "请在 Google 窗口完成登录。若窗口未打开或已关闭，允许弹出窗口后重新准备登录。";
          // Defer making the official button inert until its click opens the popup.
          setTimeout(() => { if (attempt === googleAttempt) renderAccount(); }, 0);
        },
      });
    } catch (error) {
      if (attempt !== googleAttempt) return;
      googlePhase = "idle";
      googleMessage = errorMessage(error);
      googleError = true;
      renderAccount();
    }
  }

  async function completeGoogleLogin(response, challenge, attempt) {
    if (attempt !== googleAttempt || googlePhase === "verifying") return;
    googlePhase = "verifying";
    googleMessage = "正在确认 Google 账号…";
    googleError = false;
    renderAccount();
    try {
      if (!response?.credential) throw new Error("未收到 Google 登录结果，请重新准备登录。");
      await post("/api/auth/google", { credential: response.credential, csrfToken: challenge.csrfToken });
      if (attempt !== googleAttempt) return;
      await refreshAccount();
      if (!accountReady || !account.user) throw new Error("登录未生效，请允许此网站使用 Cookie 后重试。");
      googlePhase = "idle";
      googleMessage = "已登录，可以开始点歌了。";
      dom.googleButton.replaceChildren();
      clearSongError();
      showToast("Google 登录成功");
    } catch (error) {
      if (attempt !== googleAttempt) return;
      googlePhase = "idle";
      googleMessage = errorMessage(error);
      googleError = true;
    }
    renderAccount();
  }

  async function logoutGoogle() {
    if (!account.user || googlePhase === "logout") return;
    googlePhase = "logout";
    renderAccount();
    try {
      await request("/api/auth/google/logout", { method: "POST", headers: { "X-KTV-CSRF": account.csrfToken || "" } });
      window.google?.accounts?.id?.disableAutoSelect();
      clearAccountSession();
      googleMessage = "已退出登录。歌词和大家的歌单仍可观看。";
      googleError = false;
      await refreshAccount();
    } catch (error) {
      googleMessage = errorMessage(error);
      googleError = true;
    } finally {
      googlePhase = "idle";
      renderAccount();
    }
  }

  async function loadSongHistory() {
    if (!account.user || !canUseProtectedActions() || historyPending) return;
    const epoch = ++historyEpoch;
    historyPending = true;
    dom.songHistoryRefresh.disabled = true;
    dom.songHistoryStatus.textContent = "正在读取我的点歌…";
    try {
      const response = await request("/api/account/history");
      if (epoch !== historyEpoch) return;
      const items = Array.isArray(response.items) ? response.items : [];
      const fragment = document.createDocumentFragment();
      const labels = { queued: "已加入歌单", sent: "已发送到手机", succeeded: "手机已执行", failed: "未完成", removed: "已移除" };
      for (const item of items) {
        const card = document.createElement("article");
        card.className = "song-card history-card";
        const detail = document.createElement("p");
        detail.className = `history-detail${item.status === "failed" ? " is-failed" : ""}`;
        const time = finite(item.createdAtMs) ? new Date(item.createdAtMs).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
        detail.textContent = [labels[item.status] || "处理中", time].filter(Boolean).join(" · ");
        const main = songDetails(item.song || {});
        appendPerformanceDetails(main, item.performance, item.requestedBy?.name || account.user?.name || "");
        card.append(main, detail);
        fragment.appendChild(card);
      }
      dom.songHistoryList.replaceChildren(fragment);
      dom.songHistoryStatus.textContent = items.length ? "只显示当前账号的点歌记录。" : "还没有点歌记录，找一首喜欢的歌吧。";
    } catch (error) {
      if (epoch === historyEpoch) dom.songHistoryStatus.textContent = errorMessage(error);
    } finally {
      if (epoch === historyEpoch) { historyPending = false; dom.songHistoryRefresh.disabled = false; }
    }
  }

  function acceptPlaybackHistorySummary(summary, reset = false) {
    if (reset) {
      resetRandomSong();
      playbackHistoryEpoch += 1;
      playbackHistoryPending = false;
      playbackHistoryItems = [];
      playbackHistoryCursor = null;
      playbackHistoryTotal = null;
      playbackHistoryRevision = -1;
      playbackHistoryObservedRevision = -1;
      playbackHistoryLoaded = false;
      playbackHistoryDirty = false;
      playbackHistoryError = "";
      renderPlaybackHistory();
    }
    if (!summary || !finite(summary.revision) || summary.revision <= playbackHistoryObservedRevision) return;
    playbackHistoryObservedRevision = summary.revision;
    playbackHistoryDirty = playbackHistoryLoaded && summary.revision > playbackHistoryRevision;
    renderPlaybackHistoryStatus();
    if (!dom.playbackHistoryView.hidden && !playbackHistoryLoaded && !playbackHistoryPending) void loadPlaybackHistory();
  }

  async function loadPlaybackHistory(more = false) {
    if (more && (playbackHistoryPending || !playbackHistoryCursor)) return;
    const query = dom.playbackHistoryQuery.value.trim();
    if (more && query !== playbackHistoryQuery) return;
    const epoch = ++playbackHistoryEpoch;
    const session = serverSessionId;
    const cursor = more ? playbackHistoryCursor : null;
    if (!more && query !== playbackHistoryQuery) {
      playbackHistoryItems = [];
      playbackHistoryCursor = null;
      playbackHistoryLoaded = false;
      renderPlaybackHistory();
    }
    playbackHistoryQuery = query;
    playbackHistoryPending = true;
    playbackHistoryError = "";
    renderPlaybackHistoryStatus();
    const parameters = new URLSearchParams({ limit: "40" });
    if (query) parameters.set("query", query);
    if (cursor) parameters.set("before", cursor);
    try {
      const response = await request(`/api/playback-history?${parameters}`);
      if (epoch !== playbackHistoryEpoch || session !== serverSessionId || query !== dom.playbackHistoryQuery.value.trim()) return;
      const items = Array.isArray(response.items) ? response.items.filter((item) => typeof item?.id === "string" && item.id && typeof item.title === "string") : [];
      const combined = more ? [...playbackHistoryItems, ...items] : items;
      const unique = new Map();
      for (const item of combined) if (!unique.has(item.id)) unique.set(item.id, item);
      playbackHistoryItems = [...unique.values()];
      playbackHistoryCursor = typeof response.nextCursor === "string" && response.nextCursor ? response.nextCursor : null;
      playbackHistoryTotal = finite(response.total) ? response.total : null;
      playbackHistoryRevision = finite(response.revision) ? response.revision : playbackHistoryRevision;
      playbackHistoryLoaded = true;
      playbackHistoryDirty = playbackHistoryObservedRevision > playbackHistoryRevision;
      renderPlaybackHistory();
    } catch (error) {
      if (epoch === playbackHistoryEpoch && session === serverSessionId) playbackHistoryError = error.status === 404 ? "当前服务暂未提供播放历史。" : errorMessage(error);
    } finally {
      if (epoch === playbackHistoryEpoch) { playbackHistoryPending = false; renderPlaybackHistoryStatus(); }
    }
  }

  function renderPlaybackHistoryStatus() {
    dom.playbackHistoryRefresh.disabled = playbackHistoryPending;
    dom.playbackHistorySearch.disabled = playbackHistoryPending;
    dom.playbackHistoryMore.disabled = playbackHistoryPending;
    dom.playbackHistoryMore.hidden = !playbackHistoryCursor || !playbackHistoryLoaded;
    dom.playbackHistoryMore.textContent = playbackHistoryPending ? "加载中…" : "加载更多";
    dom.playbackHistoryRefresh.textContent = playbackHistoryDirty ? "有更新 · 刷新" : "刷新";
    dom.playbackHistoryStatus.classList.toggle("is-error", Boolean(playbackHistoryError));
    dom.playbackHistoryStatus.textContent = playbackHistoryPending ? "正在读取播放历史…" : playbackHistoryError || (!playbackHistoryLoaded ? "可以搜索歌名或歌手，查看记录到的播放。" : !playbackHistoryItems.length ? (playbackHistoryQuery ? "没有找到这首歌，试试其他关键词。" : "暂时没有播放记录。手机开始播放后，这里会陆续记下听过的歌曲。") : `已显示 ${playbackHistoryItems.length} 首${finite(playbackHistoryTotal) ? ` · 共 ${playbackHistoryTotal} 首` : ""}${playbackHistoryDirty ? " · 有新的播放记录，刷新后查看。" : ""}`);
  }

  function renderPlaybackHistory() {
    playbackHistoryRows = [];
    const fragment = document.createDocumentFragment();
    for (const item of playbackHistoryItems) {
      const card = document.createElement("article");
      card.className = "song-card playback-history-card";
      const details = songDetails(item);
      const when = document.createElement("p");
      when.className = "playback-history-time";
      const date = finite(item.lastPlayedAtMs) ? new Date(item.lastPlayedAtMs) : null;
      when.textContent = date && !Number.isNaN(date.getTime()) ? `最近播放 · ${date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : "较早播放";
      details.appendChild(when);
      const actions = document.createElement("div");
      actions.className = "song-card-actions";
      if (typeof item.songId === "string" && item.songId) {
        const song = { id: item.songId, title: item.title, artist: item.artist, album: item.album, durationMs: item.durationMs };
        const add = document.createElement("button");
        add.type = "button";
        add.className = "song-add-button";
        add.textContent = "+ 加入歌单";
        add.setAttribute("aria-label", `将播放历史中的 ${item.title} 加入歌单`);
        add.addEventListener("click", () => { void addSong(song); });
        const play = document.createElement("button");
        play.type = "button";
        play.className = "song-play-button";
        play.textContent = "立即播放";
        play.setAttribute("aria-label", `再次播放 ${item.title}`);
        play.addEventListener("click", () => { void playSong(song); });
        const performanceButton = makePerformanceButton(song);
        details.appendChild(performanceButton);
        actions.append(add, play);
        playbackHistoryRows.push({ song, add, play, performanceButton });
      } else {
        const search = document.createElement("button");
        search.type = "button";
        search.className = "song-add-button";
        search.textContent = "搜索这首";
        search.setAttribute("aria-label", `搜索 ${item.title}，登录后可以点歌`);
        search.addEventListener("click", () => searchPlaybackSong(item));
        actions.appendChild(search);
      }
      card.append(details, actions);
      fragment.appendChild(card);
    }
    dom.playbackHistoryList.replaceChildren(fragment);
    renderPlaybackHistoryStatus();
    renderPlaybackHistoryActions();
  }

  function renderPlaybackHistoryActions() {
    renderRandomSongActions();
    const queuedIds = new Set(songControl.queue.map((song) => song.id));
    for (const row of playbackHistoryRows) {
      const pending = pendingSongAdds.has(row.song.id);
      const queued = queuedIds.has(row.song.id);
      row.add.disabled = !canUseProtectedActions() || pending || queued;
      row.add.textContent = pending ? "加入中…" : queued ? "已加入" : "+ 加入歌单";
      row.performanceButton.disabled = !canUseProtectedActions() || Boolean(performanceSubmitting);
      row.play.disabled = !canRequestPlayback();
    }
  }

  function resetRandomSong() {
    randomSongEpoch += 1;
    randomSongPending = false;
    randomSongItem = null;
    randomSongPreviousId = null;
    dom.randomSongResult.hidden = true;
    dom.randomSongDetails.replaceChildren();
    dom.randomSongStatus.hidden = true;
    dom.randomSongStatus.textContent = "";
    dom.randomSongStatus.classList.remove("is-error");
    renderRandomSongActions();
  }

  async function pickRandomSong() {
    if (randomSongPending) return;
    const epoch = ++randomSongEpoch;
    const session = serverSessionId;
    randomSongPending = true;
    randomSongItem = null;
    dom.randomSongResult.hidden = true;
    dom.randomSongStatus.hidden = false;
    dom.randomSongStatus.classList.remove("is-error");
    dom.randomSongStatus.textContent = "正在从播放历史中抽选…";
    renderRandomSongActions();
    const parameters = new URLSearchParams();
    if (randomSongPreviousId) parameters.set("exclude", randomSongPreviousId);
    try {
      const response = await request("/api/playback-history/random" + (parameters.size ? "?" + parameters : ""));
      if (epoch !== randomSongEpoch || session !== serverSessionId) return;
      const item = response.item;
      if (item == null && response.total === 0) {
        dom.randomSongStatus.textContent = "还没有播放历史，先搜索一首喜欢的歌吧。";
        return;
      }
      if (!item || typeof item.id !== "string" || !/^[0-9a-f]{64}$/.test(item.id)
          || typeof item.title !== "string" || !item.title || typeof item.artist !== "string") {
        throw new Error("暂时没有抽到歌曲，请再试一次。");
      }
      randomSongItem = item;
      randomSongPreviousId = item.id;
      dom.randomSongDetails.replaceChildren(songDetails(item));
      dom.randomSongResult.hidden = false;
      dom.randomSongStatus.textContent = `抽中了 · ${item.title}${finite(response.total) ? ` · 来自 ${response.total} 首播放历史` : ""}`;
    } catch (error) {
      if (epoch !== randomSongEpoch || session !== serverSessionId) return;
      dom.randomSongStatus.classList.add("is-error");
      dom.randomSongStatus.textContent = error.status === 404 ? "随机选歌暂时不可用，请稍后重试。" : errorMessage(error);
    } finally {
      if (epoch === randomSongEpoch) { randomSongPending = false; renderRandomSongActions(); }
    }
  }

  function randomSongSelection() {
    const item = randomSongItem;
    if (!item || typeof item.songId !== "string" || !/^[1-9][0-9]{0,15}$/.test(item.songId)) return null;
    return { id: item.songId, title: item.title, artist: item.artist, album: item.album, durationMs: item.durationMs };
  }

  function renderRandomSongActions() {
    const song = randomSongSelection();
    const adding = Boolean(song && pendingSongAdds.has(song.id));
    const queued = Boolean(song && songControl.queue.some(entry => entry.id === song.id));
    dom.randomSongPick.disabled = randomSongPending || adding;
    dom.randomSongPick.setAttribute("aria-busy", String(randomSongPending));
    dom.randomSongPickLabel.textContent = randomSongPending ? "正在抽选…" : randomSongPreviousId ? "再抽一首" : "随机选一首";
    dom.randomSongChoose.disabled = !randomSongItem || randomSongPending || adding || queued;
    dom.randomSongChoose.textContent = adding ? "加入中…" : queued ? "已在歌单" : !song ? "搜索这首 · 选择版本"
      : canUseProtectedActions() ? "就唱这首 · 加入歌单" : "登录后点这首";
  }

  function chooseRandomSong() {
    if (randomSongPending || !randomSongItem) return;
    const song = randomSongSelection();
    if (!song) { searchPlaybackSong(randomSongItem); return; }
    if (!canUseProtectedActions()) {
      selectSongTab("search");
      showToast(accountGateMessage());
      dom.accountCard.scrollIntoView({ block: "nearest" });
      return;
    }
    void addSong(song);
  }

  function searchPlaybackSong(item) {
    songSearchEpoch += 1;
    songSearchPending = false;
    dom.songQuery.value = [item.title, item.artist].filter(Boolean).join(" ");
    songSearchedQuery = "";
    dom.songSearchButton.textContent = "搜索";
    dom.songSearchButton.disabled = !canUseProtectedActions();
    dom.songSearchStatus.textContent = canUseProtectedActions() ? "已填入这首歌，点击搜索选择想听的版本。" : "登录后可搜索这首歌，并加入歌单或播放。";
    renderSongResults([]);
    selectSongTab("search", true);
    if (canUseProtectedActions()) dom.songQuery.focus();
    else {
      showToast(accountGateMessage());
      dom.accountCard.scrollIntoView({ block: "nearest" });
      if (account.configured) void prepareGoogleLogin();
    }
  }

  async function calibrateClock() {
    const epoch = ++clockEpoch;
    const samples = [];
    for (let i = 0; i < 4; i += 1) {
      const start = performance.now();
      const startWall = Date.now();
      try {
        const response = await request("/api/clock");
        const end = performance.now();
        if (epoch !== clockEpoch) return;
        if (end - start > 2000 || Math.abs((Date.now() - startWall) - (end - start)) > 1000) continue;
        if (finite(response.serverTimeMs)) samples.push({ rtt: end - start, offset: response.serverTimeMs - (start + end) / 2 });
      } catch (_) {
        break; // A received-time anchor is still usable when clock calibration fails.
      }
    }
    if (epoch !== clockEpoch || !samples.length) return;
    samples.sort((a, b) => a.rtt - b.rtt);
    serverClockOffset = samples[0].offset;
    if (snapshot && finite(snapshot.serverTimeMs)) anchorAt = snapshot.serverTimeMs - serverClockOffset;
  }

  function acceptSnapshot(next) {
    if (!next || next.type !== "state") return;
    const newSession = next.serverSessionId && next.serverSessionId !== serverSessionId;
    if (newSession) {
      const isRestart = serverSessionId !== null;
      serverSessionId = next.serverSessionId;
      lastSeq = -1;
      closePerformanceEditor(false);
      pendingSongAdds.clear();
      resetGifts();
      if (isRestart) {
        serverClockOffset = null;
        void calibrateClock();
      }
    }
    if (finite(next.seq) && next.seq < lastSeq) return;
    if (!newSession && next.seq === lastSeq && finite(snapshot?.serverTimeMs) && next.serverTimeMs < snapshot.serverTimeMs) return;
    const now = performance.now();
    const before = playbackPosition(now);
    const changedTrack = snapshot?.trackGeneration !== next.trackGeneration || snapshot?.track?.key !== next.track?.key || newSession;
    if (finite(next.seq)) lastSeq = next.seq;
    snapshot = next;
    acceptSongControl(next.songControl, Boolean(newSession));
    acceptPlaybackHistorySummary(next.playbackHistory, Boolean(newSession));
    waitingForFreshState = false;
    receivedAt = now;
    anchorAt = finite(next.serverTimeMs) && finite(serverClockOffset) ? next.serverTimeMs - serverClockOffset : now;
    acceptInteractions(next.interactions);
    if (changedTrack) {
      delete pendingSettings.trackOffsetMs;
      searchEpoch += 1;
      dom.candidateList.replaceChildren();
      dom.searchStatus.textContent = "";
      dom.lyricQuery.value = [next.track?.title, next.track?.artist].filter(Boolean).join(" ");
      lastCandidatesSignature = "";
      clearError();
    }
    const after = playbackPosition(now);
    if (changedTrack || (finite(before) && finite(after) && Math.abs(after - before) > 1100)) forceJump = true;
    renderSnapshot(changedTrack);
  }

  function renderSnapshot(changedTrack = false) {
    const track = snapshot?.track;
    dom.trackTitle.textContent = track?.title || "让歌声留在此刻";
    dom.trackArtist.textContent = track?.artist || (track ? "歌手信息暂不可用" : "在手机上播放，歌词会出现在这里");
    const pageTitle = track?.title ? `${track.title} · 大猿的小屋` : "大猿的小屋 · 家庭 KTV 歌词";
    if (window.KtvBarAlerts) window.KtvBarAlerts.setTitle(pageTitle);
    else document.title = pageTitle;
    dom.durationTime.textContent = formatTime(track?.durationMs);
    dom.trackOffsetInput.disabled = !track || !canUseProtectedActions();
    dom.searchButton.disabled = !track || !canUseProtectedActions();
    dom.lyricFile.disabled = !track || !canUseProtectedActions();
    dom.deviceName.textContent = snapshot?.connection?.device || "尚未选择设备";
    dom.connectionMessage.textContent = snapshot?.connection?.message || "请保持手机与 Mac 在同一 Wi-Fi 下，并开启无线调试。";
    renderConnection();
    renderSettings();

    const lyrics = snapshot?.lyrics || {};
    const signature = `${serverSessionId}|${generation()}|${snapshot?.lyricsVersion ?? JSON.stringify([lyrics.status, lyrics.format, lyrics.lines])}`;
    if (signature !== lyricsSignature || changedTrack) {
      lyricsSignature = signature;
      const contentLines = Array.isArray(lyrics.lines) ? lyrics.lines.filter((line) => typeof line.text === "string") : [];
      plainLyrics = String(lyrics.format).toUpperCase() === "PLAIN" || (contentLines.length > 0 && contentLines.every((line) => !finite(line.startMs)));
      lines = plainLyrics ? contentLines : contentLines.filter((line) => finite(line.startMs)).slice().sort((a, b) => a.startMs - b.startMs);
      renderLyrics();
    }
    const hasLyrics = lyrics.status === "ready" && lines.length > 0;
    dom.lyricViewport.hidden = !hasLyrics;
    dom.lyricViewport.classList.toggle("is-plain", plainLyrics);
    dom.lyricViewport.tabIndex = plainLyrics && hasLyrics ? 0 : -1;
    dom.lyricViewport.setAttribute("aria-label", plainLyrics ? "文本歌词，无时间轴，可手动滚动" : "同步歌词");
    dom.plainLyricsNotice.hidden = !hasLyrics || !plainLyrics;
    dom.emptyState.hidden = hasLyrics;
    const format = (lyrics.format || "").toUpperCase();
    dom.lyricMode.textContent = hasLyrics ? (plainLyrics ? "文本歌词" : hasTimedWords ? "逐字歌词" : "逐行歌词") : "等待歌词";
    dom.lyricsFormat.textContent = hasLyrics ? (plainLyrics ? "无时间轴" : format === "YRC" && !hasTimedWords ? "YRC · 逐行回退" : format || "LRC") : "未加载";
    dom.lyricsSource.textContent = [lyrics.source ? `来源：${lyrics.source}` : "", lyrics.message || ""].filter(Boolean).join(" · ") || "歌词来源会显示在这里";
    const warnings = Array.isArray(lyrics.warnings) ? lyrics.warnings.filter((warning) => typeof warning === "string") : [];
    dom.lyricsWarnings.textContent = warnings.join("\n");
    dom.lyricsWarnings.hidden = !warnings.length;
    renderConnection();
    if (!hasLyrics) {
      dom.accessibleLyric.textContent = "";
      renderEmptyState();
    }
    if (Array.isArray(lyrics.candidates) && lyrics.candidates.length) {
      const candidateSignature = `${generation()}|${JSON.stringify(lyrics.candidates)}`;
      if (candidateSignature !== lastCandidatesSignature) {
        lastCandidatesSignature = candidateSignature;
        renderCandidates(lyrics.candidates, generation());
        dom.searchStatus.textContent = "已按匹配程度排序，可手动更换歌词版本。";
      }
    }
  }

  function renderConnection() {
    syncMusicVideo();
    const connection = snapshot?.connection;
    const status = connection?.status || "starting";
    const hasStaleSample = stale();
    const labels = { connected: "手机已连接", reconnecting: "正在重连手机", disconnected: "手机未连接", starting: "正在连接手机" };
    const needsLogin = appInfo.authRequired && !appInfo.authenticated;
    const label = needsLogin ? "等待访问码" : !serviceConnected ? (appInfo.mode === "cloud" ? "云端连接中" : "本地服务连接中") : labels[status] || "连接状态未知";
    dom.connectionLabel.textContent = label;
    dom.connectionBadge.classList.toggle("is-connected", serviceConnected && status === "connected");
    dom.connectionBadge.classList.toggle("is-error", status === "disconnected" || (snapshot && !serviceConnected));
    dom.deviceStatus.textContent = label;
    dom.syncLabel.textContent = !snapshot?.track ? "等待播放" : plainLyrics ? "无时间轴" : hasStaleSample ? "同步已冻结" : snapshot.playback?.syncStatus === "unavailable" ? "时间不可用" : "时间估算";
    let message = "";
    if (!serviceConnected && snapshot) message = appInfo.mode === "cloud" ? "云端连接已断开，正在重新连接…" : "本地服务已断开，正在重新连接…";
    else if (status === "disconnected" || status === "reconnecting") message = connection?.message || "手机连接已断开，歌词进度已冻结。";
    else if (snapshot?.track && hasStaleSample) message = "暂时没有收到手机进度，歌词已暂停跟随。";
    else if (snapshot?.track && snapshot.playback?.syncStatus === "unavailable") message = "手机暂未提供有效进度，无法同步歌词。";
    dom.noticeText.textContent = message;
    dom.notice.hidden = !message;
    dom.reconnectButton.hidden = serviceConnected && status === "connected" && !hasStaleSample;
    // A stale paused sample must not masquerade as a current phone pause.
    const showPaused = Boolean(snapshot?.track && stateName() === "PAUSED"
      && serviceConnected && status === "connected" && !hasStaleSample);
    dom.playbackLabel.textContent = "已暂停";
    dom.playbackLabel.parentElement.hidden = !showPaused;
    renderSongControl();
    renderInteractionControls();
  }

  function renderSettings() {
    const values = settings();
    const total = offsetTotal();
    dom.totalOffset.textContent = `${total > 0 ? "+" : ""}${total} ms`;
    if (document.activeElement !== dom.globalOffsetInput) dom.globalOffsetInput.value = values.globalOffsetMs;
    if (document.activeElement !== dom.trackOffsetInput) dom.trackOffsetInput.value = values.trackOffsetMs;
  }

  function renderEmptyState() {
    const lyrics = snapshot?.lyrics || {};
    let title = "等待音乐响起";
    let description = "在小米手机打开网易云音乐「随心唱」\n手机继续连接蓝牙音箱，麦克风照常使用";
    let action = "歌词与连接设置 ↗";
    if (snapshot?.track) {
      const states = {
        loading: ["正在寻找歌词", "正在自动匹配并加载当前歌曲的歌词。"],
        choose: ["暂未找到可用歌词", "可以搜索更多歌词，或导入本地 LRC / YRC 文件。"],
        not_found: ["暂未找到可用歌词", "可以搜索更多歌词，或导入本地 LRC / YRC 文件。"],
        error: ["歌词暂时无法加载", "可以稍后重试搜索，或导入本地歌词继续使用。"],
        empty: ["这首歌暂无同步歌词", "可以尝试其他版本，或导入带时间戳的歌词文件。"],
      };
      [title, description] = states[lyrics.status] || ["等待这首歌的歌词", "也可以搜索歌词，或导入本地 LRC / YRC 文件。"];
      if (lyrics.message && lyrics.status !== "choose") description = lyrics.message;
      action = "搜索或导入歌词 ↗";
    }
    dom.emptyTitle.textContent = title;
    dom.emptyDescription.textContent = description;
    dom.emptyAction.textContent = action;
  }

  function renderLyrics() {
    dom.accessibleLyric.textContent = "";
    const fragment = document.createDocumentFragment();
    lineElements = [];
    wordElements = [];
    hasTimedWords = false;
    lines.forEach((line) => {
      const element = document.createElement("div");
      element.className = "lyric-line";
      const words = [];
      const validWords = !plainLyrics && Array.isArray(line.words) && line.words.length && line.words.every((word) => typeof word.text === "string" && finite(word.startMs) && finite(word.endMs) && word.endMs >= word.startMs && word.startMs >= line.startMs && (!finite(line.endMs) || word.endMs <= line.endMs));
      if (validWords) {
        hasTimedWords = true;
        line.words.forEach((word) => {
          const span = document.createElement("span");
          span.className = "word";
          span.textContent = word.text;
          element.appendChild(span);
          words.push({ element: span, start: word.startMs, end: word.endMs, lastFill: -1 });
        });
      } else {
        element.textContent = line.text || "· · ·";
      }
      fragment.appendChild(element);
      lineElements.push(element);
      wordElements.push(words);
    });
    dom.lyricList.replaceChildren(fragment);
    dom.lyricViewport.scrollTop = 0;
    if (plainLyrics) dom.lyricList.style.transform = "none";
    activeIndex = -2;
    forceJump = true;
  }

  function findLine(time) {
    let low = 0;
    let high = lines.length - 1;
    let index = -1;
    while (low <= high) {
      const middle = Math.floor((low + high) / 2);
      if (lines[middle].startMs <= time) { index = middle; low = middle + 1; }
      else high = middle - 1;
    }
    return index;
  }

  function centerLine(index, immediate = false) {
    if (plainLyrics || !lineElements.length || dom.lyricViewport.hidden) return;
    const line = lineElements[Math.max(0, index)];
    const target = dom.lyricViewport.clientHeight / 2 - line.offsetTop - line.offsetHeight / 2;
    if (immediate) dom.lyricList.classList.add("no-transition");
    dom.lyricList.style.transform = `translateY(${target}px)`;
    if (immediate) {
      void dom.lyricList.offsetHeight;
      dom.lyricList.classList.remove("no-transition");
    }
  }

  function setActiveLine(index) {
    const oldIndex = activeIndex;
    activeIndex = index;
    lineElements.forEach((element, i) => {
      element.classList.toggle("is-current", i === index);
      element.classList.toggle("is-near", Math.abs(i - index) === 1);
      element.classList.toggle("is-past", i < index);
      if (i === index) element.setAttribute("aria-current", "true");
      else element.removeAttribute("aria-current");
    });
    dom.accessibleLyric.textContent = lines[index]?.text || "";
    centerLine(index, forceJump || Math.abs(index - oldIndex) > 3);
    forceJump = false;
  }

  function animate() {
    const now = performance.now();
    const wall = Date.now();
    if (!document.hidden && (now - lastFrameAt > 5000 || wall - lastFrameWall > 5000 || Math.abs((wall - lastFrameWall) - (now - lastFrameAt)) > 2000)) refreshAfterResume();
    lastFrameAt = now;
    lastFrameWall = wall;
    const position = playbackPosition(now);
    const isStale = stale(now);
    syncMusicVideo(now);
    renderNextSingerReminder(now);
    if (isStale !== previousStale) {
      previousStale = isStale;
      renderConnection();
    }
    const second = finite(position) ? Math.floor(position / 1000) : null;
    if (second !== lastRenderedSecond) {
      lastRenderedSecond = second;
      dom.elapsedTime.textContent = formatTime(position);
    }
    const duration = snapshot?.track?.durationMs;
    const progress = finite(duration) && duration > 0 && finite(position) ? clamp(position / duration, 0, 1) : 0;
    if (progress !== lastProgress) {
      lastProgress = progress;
      dom.progressFill.style.transform = `scaleX(${progress})`;
      dom.progressTrack.setAttribute("aria-valuenow", String(Math.round(progress * 100)));
      dom.progressTrack.setAttribute("aria-valuetext", `${formatTime(position)} / ${formatTime(duration)}`);
    }
    if (!plainLyrics && lines.length && !dom.lyricViewport.hidden) {
      const time = finite(position) ? position + offsetTotal() : -Infinity;
      const index = findLine(time);
      if (index !== activeIndex || forceJump) setActiveLine(index);
      if (index >= 0) {
        wordElements[index].forEach((word) => {
          const value = !finite(word.start) || !finite(word.end) ? 0 : word.end > word.start ? clamp((time - word.start) / (word.end - word.start), 0, 1) : time >= word.start ? 1 : 0;
          const fill = Math.round(value * 1000) / 10;
          if (fill !== word.lastFill) {
            word.element.style.setProperty("--fill", `${fill}%`);
            word.lastFill = fill;
          }
        });
      }
    }
    requestAnimationFrame(animate);
  }

  function scheduleSettings(patch) {
    if (!guardAccount()) { renderSettings(); return; }
    Object.assign(pendingSettings, patch);
    renderSettings();
    clearTimeout(settingsTimer);
    settingsTimer = setTimeout(saveSettings, 140);
  }

  async function saveSettings() {
    if (!canUseProtectedActions()) { pendingSettings = {}; renderSettings(); return; }
    if (savingSettings || !Object.keys(pendingSettings).length) return;
    const sent = { ...pendingSettings };
    const sentGeneration = generation();
    savingSettings = true;
    try {
      clearError();
      const body = "trackOffsetMs" in sent ? { ...sent, trackGeneration: sentGeneration } : sent;
      const result = await post("/api/settings", body);
      if (result?.type === "state") acceptSnapshot(result);
      else acceptSnapshot(await request("/api/state"));
      for (const [key, value] of Object.entries(sent)) {
        if (key === "trackOffsetMs" && generation() !== sentGeneration) continue;
        if (pendingSettings[key] === value) delete pendingSettings[key];
      }
    } catch (error) {
      for (const [key, value] of Object.entries(sent)) if (pendingSettings[key] === value) delete pendingSettings[key];
      showError(error);
    } finally {
      savingSettings = false;
      renderSettings();
      if (Object.keys(pendingSettings).length) void saveSettings();
    }
  }

  function adjustGlobal(delta) {
    if (!guardAccount()) return;
    const value = clamp(Number(settings().globalOffsetMs) + delta, -60000, 60000);
    scheduleSettings({ globalOffsetMs: value });
    showToast(`歌词${delta > 0 ? "提前" : "延后"} 100 ms`);
  }

  function openPanel() {
    wakeChrome();
    if (!dom.interactionPanel.hidden) closeInteractionPanel();
    if (!dom.songPanel.hidden) closeSongPanel();
    lastFocus = document.activeElement;
    dom.settingsPanel.hidden = false;
    dom.panelBackdrop.hidden = false;
    dom.settingsOpen.setAttribute("aria-expanded", "true");
    document.querySelector(".app-shell").inert = true;
    dom.settingsClose.focus();
  }

  function closePanel() {
    dom.settingsPanel.hidden = true;
    dom.panelBackdrop.hidden = true;
    dom.settingsOpen.setAttribute("aria-expanded", "false");
    document.querySelector(".app-shell").inert = false;
    if (lastFocus instanceof HTMLElement) lastFocus.focus();
    wakeChrome();
  }

  function openSongPanel() {
    wakeChrome();
    if (!dom.interactionPanel.hidden) closeInteractionPanel();
    if (!dom.settingsPanel.hidden) closePanel();
    lastFocus = document.activeElement;
    dom.songPanel.hidden = false;
    dom.panelBackdrop.hidden = false;
    dom.songPanelOpen.setAttribute("aria-expanded", "true");
    document.querySelector(".app-shell").inert = true;
    renderSongControl();
    renderAccount();
    if (!accountReady) void refreshAccount().then(() => prepareGoogleLogin());
    else if (googlePhase === "idle") void prepareGoogleLogin();
    dom.songPanelClose.focus();
  }

  function closeSongPanel() {
    closePerformanceEditor(false);
    dom.songPanel.hidden = true;
    dom.panelBackdrop.hidden = true;
    dom.songPanelOpen.setAttribute("aria-expanded", "false");
    document.querySelector(".app-shell").inert = false;
    if (lastFocus instanceof HTMLElement) lastFocus.focus();
    wakeChrome();
  }

  function selectSongTab(tab, focus = false) {
    closePerformanceEditor(false);
    if (tab === "history" && !account.user) tab = "queue";
    const tabs = [[dom.songSearchTab, dom.songSearchView, "search"], [dom.songQueueTab, dom.songQueueView, "queue"], [dom.playbackHistoryTab, dom.playbackHistoryView, "playback"], [dom.songHistoryTab, dom.songHistoryView, "history"]];
    for (const [button, view, name] of tabs) {
      const selected = name === tab;
      view.hidden = !selected;
      button.classList.toggle("is-selected", selected);
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      if (focus && selected) button.focus();
      if (selected) button.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
    renderSongPanelContext();
    if (tab === "history") void loadSongHistory();
    if (tab === "playback") void loadPlaybackHistory();
  }

  function renderSongPanelContext() {
    const viewingPlayback = !dom.playbackHistoryView.hidden;
    dom.accountCard.hidden = viewingPlayback || (accountReady && !account.required);
    dom.autoNextCard.hidden = viewingPlayback;
    dom.playbackHistoryLogin.hidden = canUseProtectedActions();
  }

  async function fullscreen() {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else if (document.documentElement.requestFullscreen) await document.documentElement.requestFullscreen();
      else showToast("当前浏览器不支持网页全屏，请使用浏览器的全屏菜单。");
    } catch (_) {
      showToast("无法进入全屏，请使用浏览器的全屏菜单。");
    }
  }

  function renderCandidates(candidates, forGeneration) {
    const fragment = document.createDocumentFragment();
    candidates.forEach((candidate) => {
      const button = document.createElement("button");
      button.className = "candidate";
      button.type = "button";
      button.disabled = !canUseProtectedActions();
      const main = document.createElement("span");
      main.className = "candidate-main";
      const title = document.createElement("span");
      title.className = "candidate-title";
      title.textContent = candidate.title || "未命名歌曲";
      const description = document.createElement("span");
      description.className = "candidate-description";
      description.textContent = [candidate.artist, candidate.album, candidate.provider].filter(Boolean).join(" · ");
      main.append(title, description);
      const duration = document.createElement("span");
      duration.className = "candidate-duration";
      duration.textContent = finite(candidate.durationMs) && candidate.durationMs > 0 ? formatTime(candidate.durationMs) : "选择";
      button.append(main, duration);
      button.addEventListener("click", async () => {
        if (!guardAccount()) return;
        if (generation() !== forGeneration) { showError("歌曲已切换，请重新搜索当前歌曲。"); return; }
        button.disabled = true;
        clearError();
        try {
          await post("/api/lyrics/select", { candidate, trackGeneration: forGeneration });
          if (generation() === forGeneration) {
            acceptSnapshot(await request("/api/state"));
            if (generation() === forGeneration) showToast("已选择歌词版本");
          }
        } catch (error) { showError(error); }
        finally { button.disabled = !canUseProtectedActions(); }
      });
      fragment.appendChild(button);
    });
    dom.candidateList.replaceChildren(fragment);
  }

  async function searchLyrics(event) {
    event.preventDefault();
    if (!guardAccount()) return;
    if (!snapshot?.track) { showError("请先在手机上播放一首歌。"); return; }
    const epoch = ++searchEpoch;
    const forGeneration = generation();
    dom.searchButton.disabled = true;
    dom.searchStatus.textContent = "正在搜索匹配版本…";
    dom.candidateList.replaceChildren();
    clearError();
    try {
      const response = await post("/api/lyrics/search", { query: dom.lyricQuery.value.trim() || undefined });
      if (epoch !== searchEpoch || generation() !== forGeneration) return;
      if (response.trackGeneration !== undefined && response.trackGeneration !== forGeneration) return;
      const candidates = Array.isArray(response.candidates) ? response.candidates : [];
      renderCandidates(candidates, forGeneration);
      dom.searchStatus.textContent = candidates.length ? `找到 ${candidates.length} 个结果，已按匹配程度排序，可手动更换歌词版本。` : "没有找到可用歌词，可以尝试修改搜索词或导入本地歌词。";
    } catch (error) {
      if (epoch === searchEpoch) { dom.searchStatus.textContent = errorMessage(error); showError(error); }
    } finally {
      if (epoch === searchEpoch) dom.searchButton.disabled = !snapshot?.track || !canUseProtectedActions();
    }
  }

  async function importLyrics() {
    if (!guardAccount()) { dom.lyricFile.value = ""; return; }
    const file = dom.lyricFile.files?.[0];
    if (!file) return;
    const forGeneration = generation();
    if (!snapshot?.track) { showError("请先在手机上播放一首歌，再导入它的歌词。"); dom.lyricFile.value = ""; return; }
    if (file.size > 2 * 1024 * 1024) { showError("歌词文件请小于 2 MB。"); dom.lyricFile.value = ""; return; }
    dom.lyricFile.disabled = true;
    clearError();
    try {
      const form = new FormData();
      form.append("trackGeneration", String(forGeneration));
      form.append("file", file);
      await request("/api/lyrics/import", { method: "POST", body: form });
      if (generation() === forGeneration) {
        acceptSnapshot(await request("/api/state"));
        if (generation() === forGeneration) showToast(`已导入 ${file.name}`);
      }
    } catch (error) { showError(error); }
    finally { dom.lyricFile.value = ""; dom.lyricFile.disabled = !snapshot?.track || !canUseProtectedActions(); }
  }

  function songPlaybackBusy() {
    return Boolean(localPlayRequest) || ["pending", "sent"].includes(songControl.command?.status) || songControl.autoNext?.status === "pending";
  }

  function canRequestPlayback() {
    return canUseProtectedActions() && serviceConnected && songControl.available && !songPlaybackBusy() && !autoNextRequest && !queueMoveRequest;
  }

  function canChangeAutoNext() {
    return canUseProtectedActions() && serviceConnected && Boolean(songControl.autoNext) && !songPlaybackBusy() && !autoNextRequest && !queueMoveRequest;
  }

  function acceptSongControl(next, reset = false) {
    if (reset) {
      songControl = { available: false, message: "", queue: [], command: null, autoNext: null, playbackControl: null, revision: -1 };
      songQueueSignature = null;
      autoNextRequest = null;
      queueMoveRequest = null;
      localPlayRequest = null;
      localPlaybackAction = null;
      playbackRequestError = "";
    }
    if (!next || typeof next !== "object") { renderSongControl(); return; }
    if (finite(next.revision) && next.revision < songControl.revision) return;
    const previousRevision = songControl.revision;
    const previousCommand = songControl.command;
    songControl = {
      available: next.available === true,
      message: typeof next.message === "string" ? next.message : "",
      queue: Array.isArray(next.queue) ? next.queue.filter((entry) => entry?.entryId && typeof entry.id === "string") : [],
      command: next.command && typeof next.command === "object" ? next.command : null,
      playbackControl: next.playbackControl && typeof next.playbackControl === "object" ? {
        available: next.playbackControl.available === true,
        state: ["PLAYING", "PAUSED"].includes(next.playbackControl.state) ? next.playbackControl.state : null,
        message: typeof next.playbackControl.message === "string" ? next.playbackControl.message : "",
      } : null,
      autoNext: next.autoNext && typeof next.autoNext === "object" ? { enabled: next.autoNext.enabled === true, status: ["off", "waiting", "watching", "pending", "blocked"].includes(next.autoNext.status) ? next.autoNext.status : "waiting", message: typeof next.autoNext.message === "string" ? next.autoNext.message : "" } : null,
      revision: finite(next.revision) ? next.revision : songControl.revision,
    };
    renderSongControl();
    if (previousRevision !== songControl.revision && !dom.songHistoryView.hidden) void loadSongHistory();
    const command = songControl.command;
    if (command && previousCommand?.id === command.id && previousCommand.status !== command.status) {
      if (command.status === "succeeded") showToast(command.trigger === "auto" ? "自动接唱 · 手机已执行播放" : command.message || "手机已执行点歌请求");
      else if (command.status === "failed") showToast(command.trigger === "auto" ? "接唱已暂停，请检查后重开或手动下一首。" : command.message || "点歌未完成，请稍后重试");
    }
  }

  function renderSongControl() {
    renderNextSingerReminder();
    renderPerformanceEditor();
    const queue = songControl.queue;
    const ready = serviceConnected && songControl.available;
    dom.songAvailability.textContent = !serviceConnected ? "正在连接歌词服务…" : songControl.message || (ready ? "手机已就绪，可以点歌" : "手机暂不可用，可以先加入歌单");
    dom.songAvailability.classList.toggle("is-ready", ready);
    dom.songQueueCount.textContent = String(queue.length);
    dom.songQueueBadge.textContent = queue.length > 99 ? "99+" : String(queue.length);
    dom.songQueueBadge.hidden = !queue.length;
    dom.songQueueEmpty.hidden = queue.length > 0;
    dom.songNextButton.disabled = !canRequestPlayback() || queue.length === 0;
    renderHomeNext();
    renderPhonePlayback();
    dom.songNextHint.textContent = queue.length ? `下一首 · ${queue[0].title || "未命名歌曲"}` : "歌单还没有歌曲";
    renderAutoNext();
    const signature = JSON.stringify(queue);
    if (signature !== songQueueSignature) {
      songQueueSignature = signature;
      renderSongQueue();
    }
    const queuedIds = new Set(queue.map((song) => song.id));
    for (const row of songResultRows) {
      row.play.disabled = !canRequestPlayback();
      const adding = pendingSongAdds.has(row.song.id);
      const queued = queuedIds.has(row.song.id);
      row.add.disabled = !canUseProtectedActions() || adding || queued;
      row.add.textContent = adding ? "加入中…" : queued ? "已加入" : "+ 加入歌单";
      row.performanceButton.disabled = !canUseProtectedActions() || Boolean(performanceSubmitting);
    }
    for (const row of songQueueRows) {
      row.play.disabled = !canRequestPlayback() || pendingSongRemoves.has(row.song.entryId);
      row.remove.disabled = !canUseProtectedActions() || pendingSongRemoves.has(row.song.entryId) || Boolean(queueMoveRequest);
      const index = queue.findIndex((entry) => entry.entryId === row.song.entryId);
      const movingDisabled = !canMoveQueue() || pendingSongRemoves.has(row.song.entryId);
      row.up.disabled = movingDisabled || index <= 0;
      row.top.disabled = movingDisabled || index <= 0;
      row.down.disabled = movingDisabled || index < 0 || index >= queue.length - 1;
    }
    renderPlaybackHistoryActions();
    const command = songControl.command;
    const status = localPlayRequest ? "pending" : command?.status;
    const automatic = command?.trigger === "auto" && !localPlayRequest;
    const transportAction = localPlayRequest ? localPlaybackAction : (["pause", "resume"].includes(command?.action) ? command.action : null);
    const actionLabel = transportAction === "pause" ? "暂停" : "继续播放";
    const titles = transportAction ? { pending: `等待手机${actionLabel}`, sent: `正在确认手机${actionLabel}`, succeeded: `手机已${actionLabel}`, failed: `${actionLabel}未完成` } : automatic ? { pending: "自动接唱 · 等待手机响应", sent: "自动接唱 · 正在打开下一首", succeeded: "自动接唱 · 手机已执行播放", failed: "自动接唱已暂停" } : { pending: "等待手机响应", sent: "正在手机上打开歌曲", succeeded: "手机已执行点歌", failed: "点歌未完成" };
    dom.songCommandStatus.hidden = !titles[status];
    dom.songCommandStatus.className = `song-command-status${status === "failed" ? " is-failed" : status === "succeeded" ? " is-succeeded" : ""}`;
    dom.songCommandTitle.textContent = localPlayRequest ? (transportAction ? `正在发送${actionLabel}请求` : "正在发送点歌请求") : titles[status] || "";
    const requestedBy = publicPersonName(command?.requestedBy);
    const operatedBy = publicPersonName(command?.operatedBy);
    const singers = performanceSingers(command?.performance);
    const attribution = transportAction ? (operatedBy ? `操作人：${operatedBy}` : "") : [requestedBy ? `点歌人：${requestedBy}` : "", singers.length ? `演唱：${singers.join(" / ")}` : "", automatic && !command?.operatedBy ? "系统自动接唱" : operatedBy && command?.operatedBy?.id !== command?.requestedBy?.id ? `${operatedBy} 切歌` : ""].filter(Boolean).join(" · ");
    dom.songCommandMessage.textContent = localPlayRequest ? "手机处理期间，请稍候。" : [command?.song?.title || command?.track?.title, command?.message, attribution, automatic && status === "failed" ? "请检查后重开自动接唱，或手动切下一首。" : ""].filter(Boolean).join(" · ");
  }

  function renderAutoNext() {
    const automatic = songControl.autoNext;
    const enabled = automatic?.enabled === true;
    const status = enabled ? automatic.status : "off";
    const labels = { off: "未启用", waiting: "等待中", watching: "已开启", pending: "接唱中", blocked: "已暂停" };
    const messages = {
      off: "未启用，准备好再手动切下一首。",
      waiting: songControl.queue.length ? "已开启，等待手机播放状态后自动接唱。" : "已开启，歌单有歌时唱完自动接下一首。",
      watching: "唱完当前歌曲，按歌单顺序自动接下一首。",
      pending: "正在自动接唱，请稍候。",
      blocked: "接唱已暂停，请检查后重开或手动下一首。",
    };
    dom.autoNextToggle.setAttribute("aria-checked", String(enabled));
    dom.autoNextToggle.disabled = !canChangeAutoNext();
    dom.autoNextToggle.classList.toggle("is-enabled", enabled);
    dom.autoNextCard.classList.toggle("is-blocked", status === "blocked");
    dom.autoNextLabel.textContent = autoNextRequest ? "更新中…" : labels[status];
    let message = messages[status];
    if (status === "blocked" && automatic.message && !message.includes(automatic.message)) message += ` ${automatic.message}`;
    else if (status !== "blocked" && automatic?.message) message = automatic.message;
    if (!automatic) message = "未启用。当前服务暂不支持自动接唱，请手动切下一首。";
    else if (autoNextRequest) message = "正在更新自动接唱设置…";
    else if (!serviceConnected && status !== "blocked") message = "正在恢复网页连接，暂时无法修改自动接唱。";
    dom.autoNextStatus.textContent = message;
    dom.autoNextRetry.hidden = status !== "blocked";
    dom.autoNextRetry.disabled = !canChangeAutoNext();
    dom.songNextDescription.textContent = !enabled ? "不自动切歌，准备好再点下一首。" : status === "blocked" ? "接唱已暂停，可重开或手动下一首。" : status === "pending" ? "正在自动接唱，请稍候。" : status === "waiting" ? "等待播放就绪，唱完按顺序接下一首。" : "唱完自动接下一首，也可手动切歌。";
  }

  function publicPersonName(person) {
    return person && (person.name || person.maskedEmail) || "";
  }

  function performanceSingers(value) {
    return Array.isArray(value?.singers) ? value.singers.filter((name) => typeof name === "string" && name.trim()).slice(0, 2).map((name) => Array.from(name.trim()).slice(0, 32).join("")) : [];
  }

  function appendPerformanceDetails(main, value, requester = "") {
    const singers = performanceSingers(value);
    const name = singers.length ? singers.join(" / ") : requester;
    if (name) {
      const singing = document.createElement("p");
      singing.className = "song-performance";
      singing.textContent = `演唱 · ${name}`;
      main.appendChild(singing);
    }
    if (typeof value?.dedication === "string" && value.dedication.trim()) {
      const dedication = document.createElement("p");
      dedication.className = "song-dedication";
      dedication.textContent = `随歌祝福 · ${Array.from(value.dedication.trim()).slice(0, 60).join("")}`;
      main.appendChild(dedication);
    }
  }

  function makePerformanceButton(song) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "performance-open text-button";
    button.textContent = "演唱 / 祝福 ↗";
    button.setAttribute("aria-label", `为 ${song.title} 填写演唱人或随歌祝福`);
    button.addEventListener("click", () => openPerformanceEditor(song, button));
    return button;
  }

  function scrollInsidePanel(element, selector) {
    const container = element.closest(selector);
    if (!container) return;
    const delta = element.getBoundingClientRect().top - container.getBoundingClientRect().top;
    container.scrollTop = Math.max(0, container.scrollTop + delta - 18);
  }

  function openPerformanceEditor(song, trigger) {
    if (!guardAccount() || performanceSubmitting || !song?.id) return;
    performanceReturnFocus = trigger;
    performanceTarget = { song, accountId: account.user?.id, session: serverSessionId };
    dom.performanceSingerOne.value = "";
    dom.performanceSingerTwo.value = "";
    dom.performanceDedication.value = "";
    dom.performanceSingerOne.placeholder = account.user?.name ? `留空默认 ${account.user.name}` : "留空由自己演唱";
    dom.performanceSongTitle.textContent = [song.title, song.artist].filter(Boolean).join(" · ");
    dom.performanceStatus.textContent = "可指定朋友演唱，或填写两位昵称一起合唱。每个昵称最多 32 字。";
    dom.performanceStatus.classList.remove("is-error");
    dom.performanceEditor.hidden = false;
    renderPerformanceEditor();
    scrollInsidePanel(dom.performanceEditor, ".song-panel-content");
    dom.performanceSingerOne.focus({ preventScroll: true });
  }

  function closePerformanceEditor(restoreFocus = true) {
    performanceTarget = null;
    performanceSubmitting = null;
    dom.performanceEditor.hidden = true;
    dom.performanceSingerOne.value = "";
    dom.performanceSingerTwo.value = "";
    dom.performanceDedication.value = "";
    if (restoreFocus && performanceReturnFocus?.isConnected) performanceReturnFocus.focus();
    performanceReturnFocus = null;
  }

  function readPerformance() {
    let firstSinger = dom.performanceSingerOne.value.trim();
    const partner = dom.performanceSingerTwo.value.trim();
    if (!firstSinger && partner) {
      const ownName = typeof account.user?.name === "string" ? account.user.name : "";
      const cleaned = ownName.normalize("NFC").replace(/\s/gu, " ").replace(/\p{C}/gu, "").replace(/ +/g, " ").trim();
      firstSinger = Array.from(cleaned).slice(0, 32).join("").trim() || "歌友";
    }
    const singers = [firstSinger, partner].filter(Boolean);
    const dedication = dom.performanceDedication.value.trim();
    if (singers.some((name) => Array.from(name).length > 32)) throw new Error("每位演唱人的昵称最多 32 字。");
    if (Array.from(dedication).length > 60) throw new Error("随歌祝福最多 60 字。");
    return { singers, dedication };
  }

  function renderPerformanceEditor() {
    if (!performanceTarget || dom.performanceEditor.hidden) return;
    const pending = Boolean(performanceSubmitting);
    const song = performanceTarget.song;
    const queued = songControl.queue.some((entry) => entry.id === song.id);
    dom.performanceCount.textContent = `${Array.from(dom.performanceDedication.value).length} / 60 字`;
    dom.performanceAdd.disabled = pending || !canUseProtectedActions() || queued || pendingSongAdds.has(song.id);
    dom.performanceAdd.textContent = pending && performanceSubmitting.action === "add" ? "加入中…" : queued ? "已在歌单" : "加入歌单";
    dom.performancePlay.disabled = pending || !canRequestPlayback();
    dom.performancePlay.textContent = pending && performanceSubmitting.action === "play" ? "发送中…" : "立即播放";
    for (const field of [dom.performanceSingerOne, dom.performanceSingerTwo, dom.performanceDedication]) field.disabled = pending;
    dom.performanceClose.disabled = pending;
  }

  async function submitPerformance(action) {
    if (!performanceTarget || performanceSubmitting || !["add", "play"].includes(action)) return;
    let value;
    try { value = readPerformance(); }
    catch (error) { dom.performanceStatus.textContent = error.message; dom.performanceStatus.classList.add("is-error"); return; }
    const target = performanceTarget;
    const pending = { target, action };
    performanceSubmitting = pending;
    dom.performanceStatus.textContent = "正在提交…";
    dom.performanceStatus.classList.remove("is-error");
    renderPerformanceEditor();
    const success = action === "add" ? await addSong(target.song, value) : await playSong(target.song, null, value);
    if (performanceTarget !== target || target.accountId !== account.user?.id || target.session !== serverSessionId) return;
    if (performanceSubmitting === pending) performanceSubmitting = null;
    if (success) closePerformanceEditor();
    else { dom.performanceStatus.textContent = "暂未完成，请查看提示后重试。"; dom.performanceStatus.classList.add("is-error"); }
    renderSongControl();
  }

  function songDetails(song) {
    const main = document.createElement("div");
    main.className = "song-card-main";
    const title = document.createElement("h3");
    title.className = "song-card-title";
    title.textContent = song.title || "未命名歌曲";
    const artist = document.createElement("p");
    artist.className = "song-card-artist";
    artist.textContent = song.artist || "歌手信息暂不可用";
    const detail = document.createElement("p");
    detail.className = "song-card-detail";
    detail.textContent = [song.album, finite(song.durationMs) && song.durationMs > 0 ? formatTime(song.durationMs) : ""].filter(Boolean).join(" · ");
    main.append(title, artist, detail);
    return main;
  }

  function renderSongResults(results) {
    songResultRows = [];
    const fragment = document.createDocumentFragment();
    for (const song of results) {
      const card = document.createElement("article");
      card.className = "song-card";
      const actions = document.createElement("div");
      actions.className = "song-card-actions";
      const add = document.createElement("button");
      add.type = "button";
      add.className = "song-add-button";
      add.textContent = "+ 加入歌单";
      add.setAttribute("aria-label", `将 ${song.title} 加入歌单`);
      add.addEventListener("click", () => addSong(song));
      const play = document.createElement("button");
      play.type = "button";
      play.className = "song-play-button";
      play.textContent = "立即播放";
      play.setAttribute("aria-label", `立即播放 ${song.title}`);
      play.addEventListener("click", () => playSong(song));
      actions.append(add, play);
      const details = songDetails(song);
      const performanceButton = makePerformanceButton(song);
      details.appendChild(performanceButton);
      card.append(details, actions);
      fragment.appendChild(card);
      songResultRows.push({ song, add, play, performanceButton });
    }
    dom.songSearchResults.replaceChildren(fragment);
    renderSongControl();
  }

  function renderSongQueue() {
    songQueueRows = [];
    const fragment = document.createDocumentFragment();
    songControl.queue.forEach((song, index) => {
      const card = document.createElement("article");
      card.className = "song-card song-queue-card";
      const order = document.createElement("span");
      order.className = "song-queue-order";
      order.textContent = String(index + 1).padStart(2, "0");
      const actions = document.createElement("div");
      actions.className = "song-queue-actions";
      const play = document.createElement("button");
      play.type = "button";
      play.className = "song-play-button";
      play.textContent = "播放";
      play.setAttribute("aria-label", `播放歌单中的 ${song.title}`);
      play.addEventListener("click", () => playSong(song, song.entryId));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "song-remove-button";
      remove.textContent = "移除";
      remove.setAttribute("aria-label", `从歌单移除 ${song.title}`);
      remove.addEventListener("click", () => removeSong(song));
      actions.append(play, remove);
      const moves = document.createElement("div");
      moves.className = "song-queue-moves";
      const moveButtons = {};
      for (const [direction, label, description] of [["up", "↑ 上移", "上移"], ["down", "↓ 下移", "下移"], ["top", "置顶下一曲", "置顶为下一首"]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "song-move-button";
        button.textContent = label;
        button.setAttribute("aria-label", `将 ${song.title} ${description}`);
        button.addEventListener("click", () => { void moveQueueSong(song, direction); });
        moves.appendChild(button);
        moveButtons[direction] = button;
      }
      const details = songDetails(song);
      const requester = publicPersonName(song.requestedBy);
      if (requester) {
        const attribution = document.createElement("p");
        attribution.className = "song-requester";
        attribution.textContent = `点歌人 · ${requester}`;
        details.appendChild(attribution);
      }
      appendPerformanceDetails(details, song.performance, song.requestedBy?.name || "");
      card.append(order, details, moves, actions);
      fragment.appendChild(card);
      songQueueRows.push({ song, play, remove, ...moveButtons });
    });
    dom.songQueueList.replaceChildren(fragment);
  }

  async function searchSongs(event) {
    event.preventDefault();
    if (!guardAccount()) return;
    const query = dom.songQuery.value.trim();
    if (!query) { dom.songSearchStatus.textContent = "输入歌名或歌手，找一首想唱的歌。"; return; }
    if (songSearchPending && query === songSearchedQuery) return;
    const epoch = ++songSearchEpoch;
    songSearchedQuery = query;
    songSearchPending = true;
    dom.songSearchButton.disabled = true;
    dom.songSearchButton.textContent = "搜索中…";
    dom.songSearchStatus.textContent = "正在查找歌曲…";
    clearSongError();
    renderSongResults([]);
    try {
      const result = await post("/api/songs/search", { query });
      if (epoch !== songSearchEpoch || query !== dom.songQuery.value.trim()) return;
      if (result.ok === false || result.error) throw new Error(result.message || result.error || "歌曲搜索暂不可用");
      const results = Array.isArray(result.results) ? result.results.filter((song) => typeof song?.id === "string" && song.id) : [];
      renderSongResults(results);
      dom.songSearchStatus.textContent = results.length ? `找到 ${results.length} 首歌曲 · 选择喜欢的版本` : "暂时没有找到，试试其他歌名或歌手。";
    } catch (error) {
      if (epoch === songSearchEpoch) dom.songSearchStatus.textContent = errorMessage(error);
    } finally {
      if (epoch === songSearchEpoch) {
        songSearchPending = false;
        dom.songSearchButton.disabled = !canUseProtectedActions();
        dom.songSearchButton.textContent = "搜索";
      }
    }
  }

  function createRequestId() {
    if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
    const bytes = new Uint8Array(16);
    if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(bytes);
    else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  function requestIdFor(key) {
    if (!songRequestIds.has(key)) songRequestIds.set(key, createRequestId());
    return songRequestIds.get(key);
  }

  function clearSongError() {
    dom.songActionError.hidden = true;
    dom.songActionError.textContent = "";
  }

  function showSongError(error) {
    if (!dom.loginOverlay.hidden) { showError(error); return; }
    dom.songActionError.textContent = errorMessage(error);
    dom.songActionError.hidden = false;
    showToast(errorMessage(error));
  }

  function applySongResponse(response) {
    if (response?.ok === false || response?.error) throw new Error(response.message || response.error || "点歌请求未完成");
    if (response?.songControl) acceptSongControl(response.songControl);
  }

  async function addSong(song, performanceData = null) {
    if (!guardAccount()) return false;
    if (pendingSongAdds.has(song.id) || songControl.queue.some((entry) => entry.id === song.id)) return false;
    const key = `add:${song.id}:${JSON.stringify(performanceData)}`;
    const requestId = requestIdFor(key);
    const session = serverSessionId;
    const accountId = account.user?.id;
    const pending = { session, accountId };
    pendingSongAdds.set(song.id, pending);
    clearSongError();
    renderSongControl();
    try {
      const response = await post("/api/queue/add", { songId: song.id, requestId, ...(performanceData ? { performance: performanceData } : {}) });
      if (session !== serverSessionId || accountId !== account.user?.id) return false;
      applySongResponse(response);
      songRequestIds.delete(key);
      showToast(`已加入歌单 · ${song.title}`);
      return true;
    } catch (error) {
      if (session === serverSessionId && accountId === account.user?.id) {
        if (finite(error.status) && error.status < 500) songRequestIds.delete(key);
        showSongError(error);
      }
      return false;
    } finally { if (pendingSongAdds.get(song.id) === pending) pendingSongAdds.delete(song.id); renderSongControl(); }
  }

  async function removeSong(song) {
    if (!guardAccount()) return;
    if (pendingSongRemoves.has(song.entryId)) return;
    const session = serverSessionId;
    pendingSongRemoves.add(song.entryId);
    clearSongError();
    renderSongControl();
    try {
      const response = await post("/api/queue/remove", { entryId: song.entryId });
      if (session !== serverSessionId) return;
      applySongResponse(response);
      showToast("已从歌单移除");
    } catch (error) { showSongError(error); }
    finally { pendingSongRemoves.delete(song.entryId); renderSongControl(); }
  }

  function canMoveQueue() {
    return canUseProtectedActions() && serviceConnected && !songPlaybackBusy() && !autoNextRequest && !queueMoveRequest && !pendingSongRemoves.size;
  }

  async function moveQueueSong(song, direction) {
    if (!guardAccount() || !canMoveQueue() || !["up", "down", "top"].includes(direction)) return;
    const index = songControl.queue.findIndex((entry) => entry.entryId === song.entryId);
    if (index < 0 || (["up", "top"].includes(direction) && index === 0) || (direction === "down" && index === songControl.queue.length - 1)) return;
    const key = `move:${song.entryId}:${direction}`;
    const pending = { session: serverSessionId, entryId: song.entryId };
    const focused = document.activeElement;
    queueMoveRequest = pending;
    clearSongError();
    renderSongControl();
    try {
      const response = await post("/api/queue/move", { entryId: song.entryId, direction, requestId: requestIdFor(key) });
      songRequestIds.delete(key);
      if (pending.session !== serverSessionId) return;
      applySongResponse(response);
      showToast(direction === "top" ? `已设为下一首 · ${song.title}` : "已调整歌单顺序");
    } catch (error) {
      if (finite(error.status)) songRequestIds.delete(key);
      if (pending.session === serverSessionId) showSongError(error);
    } finally {
      if (queueMoveRequest === pending) queueMoveRequest = null;
      renderSongControl();
      if (pending.session === serverSessionId && (document.activeElement === document.body || document.activeElement === focused)) {
        const row = songQueueRows.find((entry) => entry.song.entryId === song.entryId);
        const nextFocus = row && [row[direction], row.up, row.down, row.top, row.play, row.remove].find((button) => !button.disabled);
        if (focused?.classList?.contains("song-move-button")) nextFocus?.focus();
      }
    }
  }

  function openInteractionPanel() {
    wakeChrome();
    focusGiftReviews = account.isAdmin && giftListIsAdmin && giftPendingCount > 0;
    if (!dom.settingsPanel.hidden) closePanel();
    if (!dom.songPanel.hidden) closeSongPanel();
    lastFocus = document.activeElement;
    dom.interactionPanel.hidden = false;
    dom.panelBackdrop.hidden = false;
    dom.interactionOpen.setAttribute("aria-expanded", "true");
    document.querySelector(".app-shell").inert = true;
    dom.interactionClose.focus();
    renderInteractionControls();
    if (!accountReady) void refreshAccount();
    else if (interactionAccountAllowed()) void loadGifts();
  }

  function closeInteractionPanel() {
    focusGiftReviews = false;
    dom.interactionPanel.hidden = true;
    dom.panelBackdrop.hidden = true;
    dom.interactionOpen.setAttribute("aria-expanded", "false");
    document.querySelector(".app-shell").inert = false;
    if (lastFocus instanceof HTMLElement) lastFocus.focus();
    wakeChrome();
  }

  function interactionAccountAllowed() {
    return accountReady && Boolean(account.configured && account.user && account.csrfToken);
  }

  function canSendInteraction() {
    return interactionAccountAllowed() && serviceConnected && interactionSupported && !interactionRequest;
  }

  function renderInteractionControls() {
    const allowed = interactionAccountAllowed();
    dom.interactionLoginGate.hidden = allowed;
    dom.interactionLoginMessage.textContent = !accountReady ? accountGateMessage() : account.required && !account.configured ? "Google 登录尚未配置，暂时不能送花或祝福。" : account.required ? "登录后，免费送花或留一句祝福。" : "送花与祝福需要 Google 登录，请使用已开启登录的云端页面。";
    dom.interactionLogin.hidden = !accountReady || !account.required || !account.configured;
    dom.sendFlower.disabled = !canSendInteraction();
    dom.blessingText.disabled = !allowed || Boolean(interactionRequest);
    const text = dom.blessingText.value.trim();
    const length = Array.from(dom.blessingText.value).length;
    dom.blessingCount.textContent = `${length} / 60 字`;
    dom.sendBlessing.disabled = !canSendInteraction() || !text || Array.from(text).length > 60;
    for (const button of dom.interactionPanel.querySelectorAll("[data-blessing]")) button.disabled = !allowed || Boolean(interactionRequest);
    dom.showInteractions.checked = interactionsVisible;
    dom.interactionStatus.textContent = interactionRequest ? "正在送出你的心意…" : interactionMessage || (!serviceConnected ? "正在连接，连接恢复后即可送出。" : !interactionSupported ? "当前服务暂未开启送花与祝福。" : "祝福会公开展示，请勿填写手机号等私人信息。");
    dom.interactionStatus.classList.toggle("is-error", interactionError && !interactionRequest);
    renderGiftControls();
  }

  function interactionNow(provided) {
    const now = performance.now();
    const estimated = finite(serverClockOffset) ? now + serverClockOffset : finite(snapshot?.serverTimeMs) ? snapshot.serverTimeMs + Math.max(0, now - receivedAt) : null;
    return finite(provided) ? Math.max(provided, finite(estimated) ? estimated : provided) : estimated;
  }

  function resetGifts() {
    giftEpoch += 1;
    giftLoading = false;
    giftLoaded = false;
    giftConfigured = false;
    giftListIsAdmin = false;
    giftItems = [];
    giftTotal = 0;
    giftPendingCount = 0;
    giftMutation = null;
    giftMessage = "";
    giftLoadError = "";
    giftActionError = false;
    giftListSignature = null;
    giftReviewRows = [];
    focusGiftReviews = false;
    dom.giftPendingBadge.hidden = true;
    dom.giftPendingBadge.textContent = "";
    dom.interactionOpen.setAttribute("aria-label", "送花 / 祝福");
    dom.myGiftList.replaceChildren();
    dom.giftAdminList.replaceChildren();
    dom.myGifts.hidden = true;
    dom.giftAdminSection.hidden = true;
  }

  function acceptGiftList(result) {
    if (!result || !Array.isArray(result.items)) throw new Error("礼物申请列表暂时不可用，请重试。");
    const previousPending = giftItems.find((item) => item.status === "pending" && item.user?.id === account.user?.id);
    giftItems = result.items.filter((item) => item && typeof item.id === "string" && ["rocket", "carnival"].includes(item.kind) && ["pending", "approved", "rejected"].includes(item.status)).slice(0, 100);
    for (const item of giftItems) {
      if (item.status === "pending" && item.user?.id === account.user?.id) songRequestIds.delete(`gift:${item.kind}`);
    }
    const changed = previousPending && giftItems.find((item) => item.id === previousPending.id && item.status !== "pending");
    if (changed && !giftMutation) {
      giftMessage = `你的${giftLabel(changed.kind)}申请${changed.status === "approved" ? "已批准" : "未通过"}。`;
      giftActionError = false;
    }
    giftConfigured = result.configured === true;
    giftListIsAdmin = result.isAdmin === true;
    giftTotal = Number.isSafeInteger(result.total) ? result.total : giftItems.length;
    giftPendingCount = Number.isSafeInteger(result.pendingCount) ? result.pendingCount : giftItems.filter((item) => item.status === "pending").length;
    giftLoaded = true;
    giftLoadError = "";
  }

  function giftLabel(kind) { return kind === "rocket" ? "火箭" : "嘉年华"; }

  function giftPendingForUser() {
    return giftItems.some((item) => item.status === "pending" && item.user?.id === account.user?.id);
  }

  function canRequestGift() {
    return interactionAccountAllowed() && serviceConnected && giftLoaded && giftConfigured && !giftMutation && !giftPendingForUser();
  }

  function canReviewGifts() {
    return interactionAccountAllowed() && account.isAdmin && giftListIsAdmin && serviceConnected && giftLoaded && giftConfigured && !giftMutation;
  }

  function makeGiftRow(gift, admin = false) {
    const row = document.createElement("article");
    row.className = `gift-request-row is-${gift.status}`;
    const heading = document.createElement("div");
    heading.className = "gift-request-row-heading";
    const title = document.createElement("strong");
    const name = Array.from(String(gift.user?.name || "歌友")).slice(0, 40).join("");
    title.textContent = `${admin ? `${name} · ` : ""}${giftLabel(gift.kind)}`;
    const status = document.createElement("span");
    status.textContent = { pending: "待管理员确认", approved: "已批准", rejected: "未通过" }[gift.status];
    heading.append(title, status);
    const meta = document.createElement("p");
    meta.className = "gift-request-meta";
    const date = finite(gift.createdAtMs) ? new Date(gift.createdAtMs) : null;
    const time = date && !Number.isNaN(date.getTime()) ? date.toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
    meta.textContent = `${gift.kind === "rocket" ? "一杯解锁" : "三杯解锁"}${time ? ` · ${time}` : ""}`;
    row.append(heading, meta);
    if (admin && gift.status === "pending") {
      const actions = document.createElement("div");
      actions.className = "gift-review-actions";
      const approve = document.createElement("button");
      approve.type = "button";
      approve.className = "gift-approve-button";
      approve.textContent = "批准并展示";
      approve.setAttribute("aria-label", `批准 ${name} 的${giftLabel(gift.kind)}申请并展示`);
      approve.addEventListener("click", () => { void decideGift(gift.id, "approved"); });
      const reject = document.createElement("button");
      reject.type = "button";
      reject.className = "gift-reject-button";
      reject.textContent = "拒绝";
      reject.setAttribute("aria-label", `拒绝 ${name} 的${giftLabel(gift.kind)}申请`);
      reject.addEventListener("click", () => { void decideGift(gift.id, "rejected"); });
      actions.append(approve, reject);
      row.appendChild(actions);
      giftReviewRows.push({ gift, approve, reject });
    }
    return row;
  }

  function renderGiftControls() {
    const allowed = interactionAccountAllowed();
    const admin = allowed && giftLoaded && account.isAdmin && giftListIsAdmin;
    const own = allowed ? giftItems.filter((item) => item.user?.id === account.user?.id) : [];
    dom.requestRocket.disabled = !canRequestGift();
    dom.requestCarnival.disabled = !canRequestGift();
    dom.requestRocket.textContent = giftMutation?.kind === "rocket" ? "正在申请…" : "申请解锁";
    dom.requestCarnival.textContent = giftMutation?.kind === "carnival" ? "正在申请…" : "申请解锁";
    dom.myGifts.hidden = !allowed;
    dom.giftRefresh.disabled = giftLoading || Boolean(giftMutation) || !serviceConnected;
    dom.giftRefresh.textContent = giftLoading ? "刷新中…" : "刷新";
    dom.giftAdminSection.hidden = !admin;
    dom.giftPendingCount.textContent = `${giftPendingCount} 条待确认`;
    const signature = JSON.stringify([allowed, admin, account.user?.id, giftLoaded, giftItems]);
    if (signature !== giftListSignature) {
      giftListSignature = signature;
      giftReviewRows = [];
      dom.myGiftList.replaceChildren();
      dom.giftAdminList.replaceChildren();
      for (const gift of own) dom.myGiftList.appendChild(makeGiftRow(gift));
      if (allowed && giftLoaded && !own.length) {
        const empty = document.createElement("p");
        empty.className = "gift-empty-note";
        empty.textContent = "还没有礼物申请。";
        dom.myGiftList.appendChild(empty);
      }
      if (admin) {
        for (const gift of giftItems) dom.giftAdminList.appendChild(makeGiftRow(gift, true));
        if (!giftItems.length) {
          const empty = document.createElement("p");
          empty.className = "gift-empty-note";
          empty.textContent = "目前没有待确认的申请。";
          dom.giftAdminList.appendChild(empty);
        }
      }
    }
    for (const row of giftReviewRows) {
      row.approve.disabled = !canReviewGifts();
      row.reject.disabled = !canReviewGifts();
      row.approve.textContent = giftMutation?.id === row.gift.id && giftMutation.decision === "approved" ? "正在批准…" : "批准并展示";
      row.reject.textContent = giftMutation?.id === row.gift.id && giftMutation.decision === "rejected" ? "正在处理…" : "拒绝";
    }
    let message = "";
    if (!allowed) message = "使用 Google 登录后，可向管理员申请解锁。";
    else if (giftMutation) message = giftMutation.kind ? "正在提交申请…" : "正在提交审核结果…";
    else if (giftLoadError) message = giftLoadError;
    else if (giftLoaded && !giftConfigured) message = "礼物审批暂未配置，请联系管理员。";
    else if (!serviceConnected) message = "正在连接，连接恢复后可以申请或审核。";
    else if (!giftLoaded) message = giftLoading ? "正在读取礼物申请…" : "打开面板后会更新申请状态。";
    else if (giftMessage) message = giftMessage;
    else if (giftPendingForUser()) message = "你有一份申请待管理员确认，处理后可再次申请。";
    else message = "申请不会立即展示；管理员批准后，所有观看页面会看到礼物。";
    dom.giftStatus.textContent = message;
    dom.giftStatus.classList.toggle("is-error", allowed && !giftMutation && Boolean(giftLoadError || giftActionError));
    const badgeCount = admin && giftConfigured && !giftLoadError ? giftPendingCount : 0;
    dom.giftPendingBadge.hidden = badgeCount <= 0;
    dom.giftPendingBadge.textContent = badgeCount > 99 ? "99+" : badgeCount > 0 ? String(badgeCount) : "";
    dom.interactionOpen.setAttribute("aria-label", badgeCount > 0 ? `送花 / 祝福，${badgeCount} 条礼物申请待审批` : "送花 / 祝福");
    if (focusGiftReviews && admin && !dom.interactionPanel.hidden) {
      focusGiftReviews = false;
      scrollInsidePanel(dom.giftAdminSection, ".interaction-content");
      dom.giftAdminSection.focus({ preventScroll: true });
    }
  }

  async function loadGifts() {
    if (!interactionAccountAllowed() || giftLoading || giftMutation) return;
    const pending = { epoch: ++giftEpoch, accountId: account.user.id, session: serverSessionId };
    giftLoading = true;
    renderGiftControls();
    const current = () => pending.epoch === giftEpoch && pending.accountId === account.user?.id && pending.session === serverSessionId;
    try {
      const result = await request("/api/gifts");
      if (!current()) return;
      acceptGiftList(result);
    } catch (error) {
      if (!current()) return;
      giftLoaded = false;
      giftLoadError = error.status === 404 ? "当前服务暂未开启礼物申请。" : errorMessage(error);
    } finally {
      if (current()) { giftLoading = false; renderGiftControls(); }
    }
  }

  async function submitGift(kind) {
    if (!["rocket", "carnival"].includes(kind) || !canRequestGift()) return;
    const key = `gift:${kind}`;
    const pending = { epoch: ++giftEpoch, accountId: account.user.id, session: serverSessionId, kind };
    giftLoading = false;
    giftMutation = pending;
    giftMessage = "";
    giftActionError = false;
    renderGiftControls();
    const current = () => giftMutation === pending && pending.epoch === giftEpoch && pending.accountId === account.user?.id && pending.session === serverSessionId;
    try {
      const result = await post("/api/gifts/request", { kind, requestId: requestIdFor(key) });
      if (!current()) return;
      if (!result?.ok) throw new Error(result?.message || result?.error || "申请未能提交，请重试。");
      acceptGiftList(result.gifts);
      songRequestIds.delete(key);
      giftMessage = result.gift?.status === "approved" ? "这份申请已批准，状态已更新。" : result.gift?.status === "rejected" ? "这份申请未通过，状态已更新。" : "申请已提交，等待管理员确认。";
      showToast(giftMessage);
    } catch (error) {
      if (current()) {
        if (finite(error.status) && error.status >= 400 && error.status < 500) songRequestIds.delete(key);
        giftMessage = errorMessage(error); giftActionError = true; showToast(giftMessage);
      }
    } finally {
      if (current()) { giftMutation = null; renderGiftControls(); }
    }
  }

  async function decideGift(id, decision) {
    if (!canReviewGifts() || !["approved", "rejected"].includes(decision) || !giftItems.some((item) => item.id === id && item.status === "pending")) return;
    const pending = { epoch: ++giftEpoch, accountId: account.user.id, session: serverSessionId, id, decision };
    giftLoading = false;
    giftMutation = pending;
    giftMessage = "";
    giftActionError = false;
    renderGiftControls();
    const current = () => giftMutation === pending && pending.epoch === giftEpoch && pending.accountId === account.user?.id && pending.session === serverSessionId;
    try {
      const result = await post(`/api/gifts/${encodeURIComponent(id)}/decision`, { decision });
      if (!current()) return;
      if (!result?.ok) throw new Error(result?.message || result?.error || "审核结果未能提交，请重试。");
      acceptGiftList(result.gifts);
      if (result.changed && decision === "approved" && result.event) acceptInteractions(result.interactions, result.event, result.serverTimeMs);
      giftMessage = !result.changed ? "该申请已处理，状态已更新。" : decision === "approved" ? "已批准，礼物已公开展示。" : "已拒绝这份申请。";
      showToast(giftMessage);
    } catch (error) {
      if (current()) { giftMessage = errorMessage(error); giftActionError = true; showToast(giftMessage); }
    } finally {
      if (current()) { giftMutation = null; renderGiftControls(); }
    }
  }

  function clearInteractionDisplay() {
    for (const active of activeInteractions.values()) clearTimeout(active.timer);
    activeInteractions.clear();
    dom.interactionDisplay.replaceChildren();
    clearGiftDisplay();
  }

  function clearGiftDisplay() {
    if (activeGift) clearTimeout(activeGift.timer);
    activeGift = null;
    dom.giftDisplay.replaceChildren();
  }

  function displayMajorGift(event, name, text, remainingMs) {
    clearGiftDisplay();
    const duration = Math.min(11000, remainingMs);
    const celebration = document.createElement("div");
    celebration.className = `gift-celebration is-${event.kind}`;
    celebration.style.setProperty("--gift-duration", `${duration}ms`);
    const centerpiece = document.createElement("div");
    centerpiece.className = event.kind === "rocket" ? "gift-rocket" : "gift-crown";
    centerpiece.textContent = event.kind === "rocket" ? "🚀" : "👑";
    celebration.appendChild(centerpiece);
    if (event.kind === "carnival") {
      const colors = ["#f4d78e", "#d0f1b5", "#e8b4b5", "#a9d8d0"];
      for (let i = 0; i < 24; i += 1) {
        const confetti = document.createElement("i");
        confetti.className = "gift-confetti";
        confetti.style.setProperty("--confetti-x", `${(i * 37) % 100}%`);
        confetti.style.setProperty("--confetti-color", colors[i % colors.length]);
        confetti.style.setProperty("--confetti-delay", `${(i % 6) * 70}ms`);
        confetti.style.setProperty("--confetti-turn", `${(i % 2 ? -1 : 1) * (270 + i * 31)}deg`);
        celebration.appendChild(confetti);
      }
    }
    const copy = document.createElement("div");
    copy.className = "gift-celebration-copy";
    const heading = document.createElement("strong");
    heading.textContent = `${name} · ${event.kind === "rocket" ? "火箭升空" : "嘉年华"}`;
    const caption = document.createElement("span");
    caption.textContent = text || "为此刻的歌声喝彩";
    copy.append(heading, caption);
    celebration.appendChild(copy);
    const remove = () => { if (activeGift?.id === event.id) clearGiftDisplay(); };
    activeGift = { id: event.id, timer: setTimeout(remove, duration), element: celebration };
    celebration.addEventListener("animationend", (animation) => { if (animation.target === celebration) remove(); });
    dom.giftDisplay.appendChild(celebration);
  }

  function displayInteraction(event, providedTime) {
    if (!event || typeof event.id !== "string" || !event.id || !Number.isSafeInteger(event.seq) || !["flower", "blessing", "dedication", "rocket", "carnival"].includes(event.kind)) return;
    if (seenInteractions.has(event.id)) return;
    seenInteractions.add(event.id);
    while (seenInteractions.size > 256) seenInteractions.delete(seenInteractions.values().next().value);
    const now = interactionNow(providedTime);
    const expiry = Math.min(event.expiresAtMs, event.createdAtMs + 15000);
    if (!finite(now) || !finite(event.createdAtMs) || !finite(event.expiresAtMs) || event.createdAtMs > now + 1000 || expiry <= now) return;
    if (!interactionsVisible || document.hidden) return;
    const name = Array.from(String(event.user?.name || "歌友")).slice(0, 24).join("");
    const text = event.kind === "flower" ? "送出一朵花 🌷" : Array.from(String(event.text || "")).slice(0, 60).join("");
    if (["rocket", "carnival"].includes(event.kind)) { displayMajorGift(event, name, text, expiry - now); return; }
    if (!text) return;
    const visibleLimit = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? 1 : 2;
    while (activeInteractions.size >= visibleLimit) {
      const [oldId, oldest] = activeInteractions.entries().next().value;
      clearTimeout(oldest.timer);
      oldest.element.remove();
      activeInteractions.delete(oldId);
    }
    const occupied = new Set([...activeInteractions.values()].map((item) => item.lane));
    const lane = [0, 1].find((value) => !occupied.has(value));
    const item = document.createElement("div");
    item.className = `interaction-bubble${event.kind === "flower" ? " is-flower" : event.kind === "dedication" ? " is-dedication" : ""}`;
    const songTitle = event.kind === "dedication" && typeof event.song?.title === "string" ? Array.from(event.song.title).slice(0, 24).join("") : "";
    item.textContent = event.kind === "dedication" ? `${name} 的随歌祝福${songTitle ? ` ·《${songTitle}》` : ""} · ${text}` : `${name} · ${text}`;
    const duration = Math.min(event.kind === "dedication" || event.kind === "blessing" && Array.from(text).length > 20 ? 14500 : 10000, expiry - now);
    item.style.setProperty("--interaction-lane", String(lane));
    item.style.setProperty("--interaction-duration", `${duration}ms`);
    const remove = () => { item.remove(); activeInteractions.delete(event.id); };
    const timer = setTimeout(remove, duration);
    activeInteractions.set(event.id, { lane, timer, element: item });
    item.addEventListener("animationend", remove, { once: true });
    dom.interactionDisplay.appendChild(item);
  }

  function acceptInteractions(next, explicitEvent = null, providedTime = null) {
    if (!next || typeof next.sessionId !== "string" || !next.sessionId || !Number.isSafeInteger(next.latestSeq) || next.latestSeq < 0) {
      interactionSupported = false;
      return;
    }
    interactionSupported = true;
    const newSession = interactionSessionId !== next.sessionId;
    if (newSession || interactionNeedsBaseline) {
      if (newSession) {
        interactionSessionId = next.sessionId;
        seenInteractions.clear();
        clearInteractionDisplay();
        interactionCursor = next.latestSeq;
      } else interactionCursor = Math.max(interactionCursor, next.latestSeq);
      interactionNeedsBaseline = false;
    } else {
      const events = Array.isArray(next.events) ? next.events.slice(-40).filter((event) => Number.isSafeInteger(event?.seq) && event.seq > interactionCursor && event.seq <= next.latestSeq).sort((a, b) => a.seq - b.seq) : [];
      for (const event of events) displayInteraction(event, providedTime);
      interactionCursor = Math.max(interactionCursor, next.latestSeq);
    }
    if (explicitEvent && Number.isSafeInteger(explicitEvent.seq) && explicitEvent.seq <= next.latestSeq) displayInteraction(explicitEvent, providedTime);
  }

  async function sendInteraction(kind) {
    if (!interactionAccountAllowed()) { openSongPanel(); return; }
    if (!canSendInteraction() || !["flower", "blessing"].includes(kind)) return;
    const text = kind === "blessing" ? dom.blessingText.value.trim() : "";
    if (kind === "blessing" && (!text || Array.from(text).length > 60)) return;
    const key = `interaction:${kind}:${text}`;
    const pending = { session: serverSessionId, accountId: account.user.id };
    interactionRequest = pending;
    interactionMessage = "";
    interactionError = false;
    renderInteractionControls();
    try {
      const response = await post("/api/interactions", { kind, ...(kind === "blessing" ? { text } : {}), requestId: requestIdFor(key) });
      songRequestIds.delete(key);
      if (pending.session !== serverSessionId || pending.accountId !== account.user?.id) return;
      if (response?.ok === false || response?.error) throw new Error(response.message || response.error || "暂时未能送出，请重试。");
      acceptInteractions(response.interactions, response.event, response.serverTimeMs);
      if (kind === "blessing" && dom.blessingText.value.trim() === text) dom.blessingText.value = "";
      interactionMessage = kind === "flower" ? "一朵花已送出，谢谢你的鼓励。" : "祝福已送出，让这一刻更温暖。";
      showToast(interactionMessage);
    } catch (error) {
      if (finite(error.status)) songRequestIds.delete(key);
      if (pending.session === serverSessionId) { interactionMessage = errorMessage(error); interactionError = true; }
    } finally {
      if (interactionRequest === pending) interactionRequest = null;
      renderInteractionControls();
    }
  }

  async function playSong(song, entryId = null, performanceData = null) {
    if (!canRequestPlayback()) return false;
    const body = { songId: song.id };
    if (entryId) body.entryId = entryId;
    else if (performanceData) body.performance = performanceData;
    return await sendPlaybackRequest("/api/control/play", body, `play:${song.id}:${entryId || ""}:${JSON.stringify(entryId ? null : performanceData)}`);
  }

  async function playNextSong() {
    if (!canRequestPlayback() || !songControl.queue.length) return;
    await sendPlaybackRequest("/api/control/next", {}, "next");
  }

  function phonePlaybackUnavailableReason() {
    if (!serviceConnected) return "歌词服务未连接，暂时无法控制手机。";
    if (!canUseProtectedActions()) return "登录后可暂停或继续手机播放，请打开点歌页登录。";
    if (songPlaybackBusy()) return "正在处理播放请求，请等待手机确认。";
    if (autoNextRequest || queueMoveRequest) return "正在更新歌单或接唱设置，请稍候。";
    const control = songControl.playbackControl;
    if (!control?.available) return control?.message || "采集端不支持暂停/继续，请更新并重新启动采集端。";
    if (stale()) return "手机状态已过期，连接恢复后可暂停或继续播放。";
    if (!["PLAYING", "PAUSED"].includes(control.state)) return "等待手机提供播放状态。";
    return "";
  }

  function renderPhonePlayback() {
    const control = songControl.playbackControl;
    const command = songControl.command;
    const commandAction = ["pause", "resume"].includes(command?.action) ? command.action : null;
    const action = localPlayRequest ? localPlaybackAction : commandAction;
    const pending = Boolean(localPlayRequest && localPlaybackAction) || Boolean(!localPlayRequest && commandAction && ["pending", "sent"].includes(command.status));
    const reason = phonePlaybackUnavailableReason();
    const paused = control?.state === "PAUSED";
    dom.phonePlaybackButton.disabled = Boolean(reason);
    dom.phonePlaybackButton.setAttribute("aria-busy", String(pending));
    dom.phonePlaybackLabel.textContent = pending ? (action === "pause" ? "暂停中…" : "继续中…") : paused ? "继续播放" : control?.state === "PLAYING" ? "暂停播放" : "暂停 / 继续";
    dom.phonePauseIcon.toggleAttribute("hidden", paused);
    dom.phoneResumeIcon.toggleAttribute("hidden", !paused);
    dom.phonePlaybackButton.title = reason || (paused ? "继续手机上的当前歌曲" : "暂停手机上的当前歌曲");
    const failed = !reason && (playbackRequestError || (commandAction && command.status === "failed" ? command.message : ""));
    const pendingMessage = localPlayRequest ? "正在发送请求，等待手机确认…" : command?.message || "请求已发送，等待手机确认…";
    dom.phonePlaybackStatus.textContent = pending && serviceConnected && canUseProtectedActions() ? pendingMessage : reason || failed || (paused ? "手机已暂停，可继续当前歌曲。" : "手机正在播放，声音仍由手机输出。");
    dom.phonePlaybackStatus.classList.toggle("is-error", Boolean(failed));
  }

  async function controlPhonePlayback() {
    if (phonePlaybackUnavailableReason()) return false;
    const action = songControl.playbackControl.state === "PAUSED" ? "resume" : "pause";
    // Keep a retry tied to its explicit action and original song. No state is
    // changed locally: only a later phone sample can update pause/resume UI.
    const key = `transport:${action}:${generation()}:${snapshot?.track?.key || ""}`;
    return await sendPlaybackRequest(`/api/control/${action}`, {}, key, action);
  }

  function homeNextUnavailableReason() {
    if (!serviceConnected) return "歌词服务未连接，连接恢复后可以切下一首。";
    if (songPlaybackBusy()) return "正在处理播放请求，请等待手机响应。";
    if (autoNextRequest || queueMoveRequest) return "正在更新歌单或接唱设置，请稍候。";
    if (!songControl.queue.length) return "歌单还没有歌曲，请先点歌。";
    if (!songControl.available) return songControl.message || "手机暂不可用，连接恢复后可以切下一首。";
    if (!accountReady) return accountGateMessage();
    return "";
  }

  function renderHomeNext() {
    const reason = homeNextUnavailableReason();
    const busy = songPlaybackBusy();
    dom.homeNextButton.disabled = Boolean(reason);
    const transportBusy = Boolean(localPlaybackAction) || (["pause", "resume"].includes(songControl.command?.action) && ["pending", "sent"].includes(songControl.command?.status));
    dom.homeNextLabel.textContent = busy ? (transportBusy ? "请稍候" : "切歌中") : "切下一首";
    dom.homeNextButton.setAttribute("aria-busy", String(busy));
    dom.homeNextButton.title = reason || (canUseProtectedActions() ? `切到下一首 · ${songControl.queue[0]?.title || "未命名歌曲"}` : "登录后可切下一首，点击打开账号登录。");
  }

  async function playNextFromHome() {
    if (homeNextUnavailableReason()) return;
    if (!canUseProtectedActions()) {
      openSongPanel();
      selectSongTab("search", true);
      dom.accountCard.scrollIntoView({ block: "nearest" });
      return;
    }
    await playNextSong();
  }

  async function setAutoNext(enabled) {
    if (!guardAccount() || !canChangeAutoNext()) return;
    if (songControl.autoNext.enabled === enabled && songControl.autoNext.status !== "blocked") return;
    const pending = { enabled, session: serverSessionId };
    autoNextRequest = pending;
    clearSongError();
    renderSongControl();
    try {
      const response = await post("/api/control/auto-next", { enabled });
      if (pending.session !== serverSessionId) return;
      applySongResponse(response);
      if (songControl.autoNext?.enabled === enabled) showToast(songControl.autoNext.status === "blocked" ? "接唱已暂停，请检查后重开或手动下一首。" : enabled ? "已开启自动接唱" : "已关闭自动接唱");
    } catch (error) {
      if (pending.session === serverSessionId) showSongError(error);
    } finally {
      if (autoNextRequest === pending) autoNextRequest = null;
      renderSongControl();
    }
  }

  async function sendPlaybackRequest(path, body, key, action = null) {
    const requestId = requestIdFor(key);
    const session = serverSessionId;
    const accountId = account.user?.id;
    localPlayRequest = requestId;
    localPlaybackAction = action;
    playbackRequestError = "";
    clearSongError();
    renderSongControl();
    try {
      const response = await post(path, { ...body, requestId });
      if (session !== serverSessionId || accountId !== account.user?.id) return false;
      applySongResponse(response);
      songRequestIds.delete(key);
      return true;
    } catch (error) {
      if (session === serverSessionId && accountId === account.user?.id) {
        if (finite(error.status) && error.status < 500) songRequestIds.delete(key);
        if (action) playbackRequestError = errorMessage(error);
        showSongError(error);
      }
      return false;
    } finally {
      if (localPlayRequest === requestId) {
        localPlayRequest = null;
        localPlaybackAction = null;
      }
      renderSongControl();
    }
  }

  function applyAppInfo(info) {
    appInfo = {
      mode: info.mode === "cloud" ? "cloud" : "local",
      authRequired: Boolean(info.authRequired),
      authenticated: !info.authRequired || Boolean(info.authenticated),
    };
    dom.cloudAccess.hidden = appInfo.mode !== "cloud" || !appInfo.authenticated;
    dom.logoutButton.hidden = !appInfo.authRequired || !appInfo.authenticated;
    if (!appInfo.authRequired) {
      dom.loginOverlay.hidden = true;
      dom.accessCode.value = "";
      if (dom.settingsPanel.hidden && dom.songPanel.hidden && dom.interactionPanel.hidden) document.querySelector(".app-shell").inert = false;
    }
    renderConnection();
  }

  function showLogin(message = "") {
    if (!appInfo.authRequired) return;
    if (!dom.settingsPanel.hidden) closePanel();
    if (!dom.songPanel.hidden) closeSongPanel();
    if (!dom.interactionPanel.hidden) closeInteractionPanel();
    const wasHidden = dom.loginOverlay.hidden;
    dom.loginOverlay.hidden = false;
    document.querySelector(".app-shell").inert = true;
    dom.loginStatus.textContent = message;
    dom.loginStatus.classList.toggle("is-error", Boolean(message));
    if (wasHidden) dom.accessCode.focus();
  }

  function requireLogin(message = "") {
    if (!appInfo.authRequired) return;
    publishAccountState(false);
    clearTimeout(reconnectTimer);
    clearTimeout(settingsTimer);
    connectionEpoch += 1;
    clockEpoch += 1;
    if (socket) { socket.onclose = null; socket.close(); socket = null; }
    serviceConnected = false;
    snapshot = null;
    lastSeq = -1;
    serverSessionId = null;
    serverClockOffset = null;
    lyricsSignature = null;
    pendingSettings = {};
    acceptSongControl(null, true);
    resumeFrozenPosition = null;
    waitingForFreshState = true;
    applyAppInfo({ mode: "cloud", authRequired: true, authenticated: false });
    renderSnapshot();
    showLogin(message);
  }

  async function authenticate(token) {
    if (loginPending) return;
    if (!token) { showLogin("请输入访问码。"); return; }
    loginPending = true;
    dom.loginButton.disabled = true;
    dom.loginStatus.classList.remove("is-error");
    dom.loginStatus.textContent = "正在连接你的歌词页面…";
    try {
      await post("/api/login", { token });
      const info = await request("/api/info");
      if (info.authRequired && !info.authenticated) throw new Error("登录未生效，请确认浏览器允许此网站使用 Cookie 后重试。");
      applyAppInfo(info);
      dom.accessCode.value = "";
      dom.loginOverlay.hidden = true;
      document.querySelector(".app-shell").inert = false;
      bootstrapComplete = true;
      void refreshAccount();
      connect();
      dom.settingsOpen.focus();
    } catch (error) {
      dom.loginStatus.textContent = errorMessage(error);
      dom.loginStatus.classList.add("is-error");
    } finally {
      loginPending = false;
      dom.loginButton.disabled = false;
    }
  }

  async function bootstrap() {
    if (bootstrapPending) return;
    bootstrapPending = true;
    clearTimeout(reconnectTimer);
    try {
      let info;
      try { info = await request("/api/info"); }
      catch (error) {
        if (error.status !== 404) throw error;
        info = { mode: "local", authRequired: false, authenticated: true }; // Compatibility with older local installations.
      }
      applyAppInfo(info);
      bootstrapComplete = true;
      void refreshAccount();
      const token = inviteToken;
      inviteToken = null;
      if (appInfo.authRequired && !appInfo.authenticated) {
        showLogin();
        if (appInfo.mode === "cloud" && token) void authenticate(token);
      } else connect();
    } catch (error) {
      dom.notice.hidden = false;
      dom.noticeText.textContent = "暂时无法连接歌词服务，正在重试…";
      reconnectTimer = setTimeout(bootstrap, 2000);
    } finally {
      bootstrapPending = false;
    }
  }

  async function logout() {
    if (!appInfo.authRequired) return;
    dom.logoutButton.disabled = true;
    try {
      await post("/api/logout", {});
      requireLogin();
      dom.loginStatus.textContent = "已退出访问。输入访问码可重新连接。";
      dom.loginStatus.classList.remove("is-error");
    } catch (error) { showError(error); }
    finally { dom.logoutButton.disabled = false; }
  }

  async function reconnect() {
    if (!guardAccount()) return;
    clearError();
    dom.reconnectButton.disabled = true;
    dom.panelReconnect.disabled = true;
    try {
      if (!bootstrapComplete) { await bootstrap(); return; }
      if (appInfo.authRequired && !appInfo.authenticated) { showLogin(); return; }
      if (!serviceConnected) connect();
      await post("/api/reconnect", {});
      showToast("正在重新连接手机");
      acceptSnapshot(await request("/api/state"));
    } catch (error) { showError(error); }
    finally { dom.reconnectButton.disabled = !canUseProtectedActions(); dom.panelReconnect.disabled = !canUseProtectedActions(); }
  }

  function connect() {
    if (!bootstrapComplete) { void bootstrap(); return; }
    if (appInfo.authRequired && !appInfo.authenticated) { showLogin(); return; }
    clearTimeout(reconnectTimer);
    const epoch = ++connectionEpoch;
    if (socket) { socket.onclose = null; socket.close(); }
    serviceConnected = false;
    interactionNeedsBaseline = true;
    clearInteractionDisplay();
    renderConnection();
    lastSeq = -1;
    void request("/api/state").then((value) => { if (epoch === connectionEpoch) acceptSnapshot(value); }).catch(() => {});
    const socketUrl = appUrl("ws");
    socketUrl.protocol = socketUrl.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(socketUrl);
    socket.onopen = () => {
      if (epoch !== connectionEpoch) return;
      serviceConnected = true;
      reconnectDelay = 800;
      renderConnection();
      void calibrateClock();
    };
    socket.onmessage = (event) => {
      if (epoch !== connectionEpoch) return;
      try { acceptSnapshot(JSON.parse(event.data)); }
      catch (_) { showError("收到无法读取的同步数据，请尝试重新连接。"); }
    };
    socket.onerror = () => { if (epoch === connectionEpoch) socket.close(); };
    socket.onclose = async () => {
      if (epoch !== connectionEpoch) return;
      serviceConnected = false;
      interactionNeedsBaseline = true;
      clearInteractionDisplay();
      renderConnection();
      if (appInfo.mode === "cloud" && appInfo.authRequired) {
        try {
          const info = await request("/api/info");
          if (epoch !== connectionEpoch) return;
          applyAppInfo(info);
          if (appInfo.authRequired && !appInfo.authenticated) { requireLogin("访问已过期，请重新输入访问码。"); return; }
        } catch (_) { /* A network interruption still uses the normal retry below. */ }
      }
      if (epoch !== connectionEpoch) return;
      reconnectTimer = setTimeout(connect, reconnectDelay);
      reconnectDelay = Math.min(10000, Math.round(reconnectDelay * 1.7));
    };
  }

  function refreshAfterResume() {
    if (!bootstrapComplete || (appInfo.authRequired && !appInfo.authenticated)) return;
    const wall = Date.now();
    if (Math.abs(wall - lastResumeWall) < 1200) return;
    lastResumeWall = wall;
    interactionNeedsBaseline = true;
    clearInteractionDisplay();
    void refreshAccount();
    resumeFrozenPosition = playbackPosition();
    waitingForFreshState = true;
    serverClockOffset = null;
    clockEpoch += 1;
    forceJump = true;
    renderConnection();
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      connect(); // Fetches a full state and calibrates on the new WebSocket connection.
    } else {
      void calibrateClock();
      void request("/api/state").then(acceptSnapshot).catch(() => connect());
    }
  }

  document.addEventListener("pointerdown", onWakePointer, { capture: true, passive: false });
  document.addEventListener("click", onWakeClick, true);
  document.addEventListener("pointercancel", () => { wakePointer = null; }, true);
  document.addEventListener("pointermove", (event) => { if (event.pointerType === "mouse") wakeChrome(); }, { passive: true });
  document.addEventListener("keydown", onWakeKey, true);
  document.addEventListener("keyup", (event) => { wakeKeys.delete(event.code || event.key); }, true);
  document.addEventListener("focusin", () => { if (!chromeIdle) wakeChrome(); });
  document.addEventListener("focusout", () => { if (!chromeIdle) wakeChrome(); });
  document.addEventListener("wheel", wakeChrome, { passive: true });
  dom.pureLyricsToggle.addEventListener("change", () => {
    pureLyricsEnabled = dom.pureLyricsToggle.checked;
    try { localStorage.setItem(pureLyricsStorageKey, String(pureLyricsEnabled)); } catch (_) { /* Keep the preference for this tab when storage is unavailable. */ }
    wakeChrome();
  });
  dom.mvToggle.addEventListener("change", () => {
    const enabled = dom.mvToggle.checked;
    try { localStorage.setItem(musicVideoStorageKey, String(enabled)); } catch (_) { /* The current tab still honors the choice. */ }
    musicVideoPlayer?.setEnabled(enabled);
    syncMusicVideo();
  });
  dom.mvRetry.addEventListener("click", () => { musicVideoPlayer?.retry(); syncMusicVideo(); });
  dom.performanceClose.addEventListener("click", () => closePerformanceEditor());
  dom.performanceForm.addEventListener("submit", (event) => { event.preventDefault(); void submitPerformance("add"); });
  dom.performancePlay.addEventListener("click", () => { void submitPerformance("play"); });
  dom.performanceDedication.addEventListener("input", renderPerformanceEditor);
  dom.settingsOpen.addEventListener("click", openPanel);
  dom.emptyAction.addEventListener("click", openPanel);
  dom.offsetReadout.addEventListener("click", openPanel);
  dom.settingsClose.addEventListener("click", closePanel);
  dom.panelBackdrop.addEventListener("click", () => { if (!dom.interactionPanel.hidden) closeInteractionPanel(); else if (!dom.songPanel.hidden) closeSongPanel(); else closePanel(); });
  dom.interactionOpen.addEventListener("click", openInteractionPanel);
  dom.interactionClose.addEventListener("click", closeInteractionPanel);
  dom.interactionLogin.addEventListener("click", () => { openSongPanel(); dom.accountCard.scrollIntoView({ block: "nearest" }); });
  dom.sendFlower.addEventListener("click", () => { void sendInteraction("flower"); });
  dom.blessingForm.addEventListener("submit", (event) => { event.preventDefault(); void sendInteraction("blessing"); });
  const updateBlessingText = (event) => {
    if (!event?.isComposing) dom.blessingText.value = Array.from(dom.blessingText.value).slice(0, 60).join("");
    renderInteractionControls();
  };
  dom.blessingText.addEventListener("input", updateBlessingText);
  dom.blessingText.addEventListener("compositionend", updateBlessingText);
  for (const button of dom.interactionPanel.querySelectorAll("[data-blessing]")) {
    button.addEventListener("click", () => { dom.blessingText.value = button.dataset.blessing; renderInteractionControls(); dom.blessingText.focus(); });
  }
  dom.showInteractions.addEventListener("change", () => {
    interactionsVisible = dom.showInteractions.checked;
    try { localStorage.setItem(interactionStorageKey, String(interactionsVisible)); } catch (_) { /* The current tab still honors the choice. */ }
    if (!interactionsVisible) clearInteractionDisplay();
  });
  dom.requestRocket.addEventListener("click", () => { void submitGift("rocket"); });
  dom.requestCarnival.addEventListener("click", () => { void submitGift("carnival"); });
  dom.giftRefresh.addEventListener("click", () => { giftMessage = ""; giftActionError = false; void loadGifts(); });
  dom.songPanelOpen.addEventListener("click", openSongPanel);
  dom.songPanelClose.addEventListener("click", closeSongPanel);
  dom.songSearchTab.addEventListener("click", () => selectSongTab("search"));
  dom.songQueueTab.addEventListener("click", () => selectSongTab("queue"));
  dom.songHistoryTab.addEventListener("click", () => selectSongTab("history"));
  dom.playbackHistoryTab.addEventListener("click", () => selectSongTab("playback"));
  dom.playbackHistoryRefresh.addEventListener("click", () => { void loadPlaybackHistory(); });
  dom.randomSongPick.addEventListener("click", () => { void pickRandomSong(); });
  dom.randomSongChoose.addEventListener("click", chooseRandomSong);
  dom.playbackHistoryLogin.addEventListener("click", () => {
    selectSongTab("search", true);
    dom.accountCard.scrollIntoView({ block: "nearest" });
    if (account.configured) void prepareGoogleLogin();
  });
  dom.playbackHistoryMore.addEventListener("click", () => { void loadPlaybackHistory(true); });
  dom.playbackHistoryForm.addEventListener("submit", (event) => { event.preventDefault(); void loadPlaybackHistory(); });
  dom.playbackHistoryQuery.addEventListener("input", () => {
    if (dom.playbackHistoryQuery.value.trim() === playbackHistoryQuery && !playbackHistoryPending) return;
    playbackHistoryEpoch += 1;
    playbackHistoryPending = false;
    playbackHistoryItems = [];
    playbackHistoryCursor = null;
    playbackHistoryTotal = null;
    playbackHistoryLoaded = false;
    playbackHistoryError = "";
    playbackHistoryDirty = false;
    renderPlaybackHistory();
  });
  dom.songHistoryRefresh.addEventListener("click", () => { void loadSongHistory(); });
  dom.accountRetry.addEventListener("click", () => { void prepareGoogleLogin(); });
  dom.accountLogout.addEventListener("click", () => { void logoutGoogle(); });
  dom.settingsAccountOpen.addEventListener("click", () => { openSongPanel(); dom.accountCard.scrollIntoView({ block: "nearest" }); });
  dom.songGoSearch.addEventListener("click", () => { selectSongTab("search"); dom.songQuery.focus(); });
  dom.songSearchForm.addEventListener("submit", searchSongs);
  dom.songQuery.addEventListener("input", () => {
    if (dom.songQuery.value.trim() === songSearchedQuery) return;
    songSearchEpoch += 1;
    songSearchPending = false;
    dom.songSearchButton.disabled = !canUseProtectedActions();
    dom.songSearchButton.textContent = "搜索";
    dom.songSearchStatus.textContent = dom.songQuery.value.trim() ? "点击搜索，查找这首歌。" : "找到喜欢的歌，立即播放或加入歌单。";
    renderSongResults([]);
  });
  dom.songNextButton.addEventListener("click", playNextSong);
  dom.homeNextButton.addEventListener("click", () => { void playNextFromHome(); });
  dom.phonePlaybackButton.addEventListener("click", () => { void controlPhonePlayback(); });
  dom.autoNextToggle.addEventListener("click", () => { void setAutoNext(!songControl.autoNext?.enabled); });
  dom.autoNextRetry.addEventListener("click", () => { void setAutoNext(true); });
  for (const tab of [dom.songSearchTab, dom.songQueueTab, dom.playbackHistoryTab, dom.songHistoryTab]) {
    tab.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      const tabs = [[dom.songSearchTab, "search"], [dom.songQueueTab, "queue"], [dom.playbackHistoryTab, "playback"], [dom.songHistoryTab, "history"]].filter(([button]) => !button.hidden);
      const index = tabs.findIndex(([button]) => button === tab);
      const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : (index + (event.key === "ArrowLeft" ? -1 : 1) + tabs.length) % tabs.length;
      selectSongTab(tabs[next][1], true);
    });
  }
  dom.fullscreenButton.addEventListener("click", fullscreen);
  dom.globalLater.addEventListener("click", () => adjustGlobal(-100));
  dom.globalEarlier.addEventListener("click", () => adjustGlobal(100));
  dom.offsetReset.addEventListener("click", () => scheduleSettings(snapshot?.track ? { globalOffsetMs: 0, trackOffsetMs: 0 } : { globalOffsetMs: 0 }));
  for (const [input, key] of [[dom.globalOffsetInput, "globalOffsetMs"], [dom.trackOffsetInput, "trackOffsetMs"]]) {
    input.addEventListener("change", () => {
      const value = Number(input.value);
      if (!Number.isInteger(value) || Math.abs(value) > 60000) {
        showError("请输入 −60000 到 60000 之间的整数毫秒数。");
        input.value = settings()[key];
        return;
      }
      scheduleSettings({ [key]: value });
    });
  }
  dom.searchForm.addEventListener("submit", searchLyrics);
  dom.lyricFile.addEventListener("change", importLyrics);
  dom.reconnectButton.addEventListener("click", reconnect);
  dom.panelReconnect.addEventListener("click", reconnect);
  dom.loginForm.addEventListener("submit", (event) => {
    event.preventDefault();
    void authenticate(dom.accessCode.value.trim());
  });
  dom.logoutButton.addEventListener("click", logout);

  document.addEventListener("keydown", (event) => {
    if (!dom.loginOverlay.hidden) {
      if (event.key === "Tab") {
        const last = dom.loginButton.disabled ? dom.accessCode : dom.loginButton;
        if (event.shiftKey && document.activeElement === dom.accessCode) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); dom.accessCode.focus(); }
      }
      return;
    }
    if (!dom.interactionPanel.hidden) {
      if (event.key === "Escape") { closeInteractionPanel(); return; }
      if (event.key === "Tab") {
        const focusable = [...dom.interactionPanel.querySelectorAll("button:not(:disabled),input:not(:disabled),textarea:not(:disabled),a[href]")].filter((element) => element.getClientRects().length);
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      }
      return;
    }
    if (!dom.songPanel.hidden) {
      if (event.key === "Escape") { if (!dom.performanceEditor.hidden) closePerformanceEditor(); else closeSongPanel(); return; }
      if (event.key === "Tab") {
        const focusable = [...dom.songPanel.querySelectorAll("button:not(:disabled):not([tabindex='-1']),input:not(:disabled),textarea:not(:disabled),a[href],iframe,[tabindex='0']")].filter((element) => element.getClientRects().length && !element.closest("[inert]"));
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      }
      return;
    }
    if (event.key === "Escape" && !dom.settingsPanel.hidden) { closePanel(); return; }
    if (event.key === "Tab" && !dom.settingsPanel.hidden) {
      const focusable = [...dom.settingsPanel.querySelectorAll("button:not(:disabled),input:not(:disabled),[tabindex='0']")].filter((element) => element.getClientRects().length);
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
    if (event.ctrlKey || event.metaKey || event.altKey || event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement || event.target?.isContentEditable) return;
    if (event.key === "ArrowLeft") { event.preventDefault(); adjustGlobal(-100); }
    else if (event.key === "ArrowRight") { event.preventDefault(); adjustGlobal(100); }
    else if (event.key.toLowerCase() === "f") { event.preventDefault(); void fullscreen(); }
  });
  document.addEventListener("fullscreenchange", () => {
    dom.fullscreenButton.setAttribute("aria-label", document.fullscreenElement ? "退出全屏" : "进入全屏");
  });
  document.addEventListener("visibilitychange", () => {
    wakePointer = null;
    wakeKeys.clear();
    if (!document.hidden) { wakeChrome(); refreshAfterResume(); }
    else { clearTimeout(chromeIdleTimer); interactionNeedsBaseline = true; clearInteractionDisplay(); renderNextSingerReminder(); syncMusicVideo(); }
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) { wakeChrome(); refreshAfterResume(); } });
  window.addEventListener("resize", () => centerLine(activeIndex, true));
  new ResizeObserver(() => centerLine(activeIndex, true)).observe(dom.lyricViewport);
  setInterval(() => { if (serviceConnected && !document.hidden) void calibrateClock(); }, 30000);
  setInterval(() => { if ((!dom.interactionPanel.hidden || accountReady && account.isAdmin) && !document.hidden && serviceConnected) void loadGifts(); }, 5000);
  wakeChrome();
  initializeMusicVideo();
  renderSnapshot();
  renderAccount();
  void bootstrap();
  requestAnimationFrame(animate);
})();
