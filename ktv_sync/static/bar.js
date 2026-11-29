(() => {
  "use strict";
  const STATUS = { pending: "待制作", preparing: "制作中", completed: "已完成", cancelled: "已取消" };
  const TOTAL_LIMIT = 12;
  function validCart(cart, drinks) {
    const ids = new Set(drinks.map(drink => drink.id));
    const result = {};
    let total = 0;
    for (const [id, count] of Object.entries(cart || {})) {
      if (!ids.has(id) || !Number.isInteger(count) || count < 1 || count > 6) continue;
      if (Object.keys(result).length >= 10 || total + count > TOTAL_LIMIT) continue;
      result[id] = count; total += count;
    }
    return result;
  }
  function totalCups(cart) { return Object.values(cart).reduce((sum, number) => sum + number, 0); }
  function orderBody(cart, note) {
    return { items: Object.entries(cart).sort(([a], [b]) => a.localeCompare(b)).map(([drinkId, quantity]) => ({ drinkId, quantity })), note: note.trim() };
  }
  function fingerprint(body) { return JSON.stringify(body); }
  function drinkImage(drink, base = "") {
    if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(drink.id || "")
      || !/^[0-9a-f]{16}$/.test(drink.imageVersion || "")
      || !/^(?:\/[A-Za-z0-9_-]+)?$/.test(base)) return null;
    return { src: base + "/bar/drinks/" + drink.id + ".webp?v=" + drink.imageVersion,
      alt: drink.name + "，盛在" + (drink.glass || "酒杯") + "中", width: 768, height: 768 };
  }
  function mergeOrders(previous, incoming) {
    const records = new Map(previous.map(order => [order.id, order]));
    for (const order of incoming) records.set(order.id, order);
    return Array.from(records.values());
  }
  function allowedActions(status) {
    return status === "pending" ? ["preparing", "completed", "cancelled"] : status === "preparing" ? ["completed", "cancelled"] : [];
  }
  function retryAttempt(existing, body, userId, makeId) {
    const signature = fingerprint(body);
    if (existing) {
      if (existing.userId !== userId) throw new Error("请使用刚才点单的 Google 账号登录后重试。");
      if (existing.signature !== signature) throw new Error("上一份点单还在确认中，请先重试原点单。");
      return existing;
    }
    return { userId, signature, payload: { ...body, requestId: makeId() } };
  }
  function validAttempt(value, drinks) {
    if (!value || typeof value.userId !== "string" || typeof value.payload?.requestId !== "string"
      || !/^[A-Za-z0-9_.:-]{1,128}$/.test(value.payload.requestId) || !Array.isArray(value.payload.items)
      || typeof value.payload.note !== "string" || Array.from(value.payload.note).length > 160) return null;
    const cart = {};
    for (const item of value.payload.items) {
      if (!item || typeof item.drinkId !== "string" || Object.hasOwn(cart, item.drinkId)) return null;
      cart[item.drinkId] = item.quantity;
    }
    const valid = validCart(cart, drinks);
    if (!Object.keys(valid).length || fingerprint(valid) !== fingerprint(cart)) return null;
    const body = orderBody(valid, value.payload.note);
    if (fingerprint(body) !== value.signature) return null;
    return { userId: value.userId, signature: value.signature, payload: { ...body, requestId: value.payload.requestId } };
  }
  function chooseWheelIndex(count, random = Math.random) {
    if (!Number.isInteger(count) || count < 1) throw new RangeError("酒单为空");
    const sample = random();
    if (!Number.isFinite(sample) || sample < 0 || sample >= 1) throw new RangeError("随机数不可用");
    return Math.floor(sample * count);
  }
  function wheelTargetRotation(index, count, current = 0) {
    if (!Number.isInteger(count) || count < 1 || !Number.isInteger(index) || index < 0 || index >= count
      || !Number.isFinite(current)) throw new RangeError("转盘位置无效");
    const destination = (360 - index * 360 / count) % 360;
    const present = ((current % 360) + 360) % 360;
    return current + 1800 + (destination - present + 360) % 360;
  }
  function createWheelSpin(options) {
    let generation = 0, animation = null, busy = false, angle = 0, result = null;
    return {
      get busy() { return busy; },
      get result() { return result; },
      cancel() {
        generation += 1; busy = false; result = null; angle = 0;
        const previous = animation; animation = null;
        previous?.cancel();
      },
      async spin(drinks) {
        if (busy || !Array.isArray(drinks) || !drinks.length) return null;
        const index = chooseWheelIndex(drinks.length, options.random);
        const chosen = drinks[index], from = angle, to = wheelTargetRotation(index, drinks.length, from);
        const token = ++generation;
        busy = true; result = null;
        options.onStart?.();
        try {
          animation = options.animate(from, to, options.reducedMotion?.() ? 0 : 4200);
          await animation.finished;
          if (token !== generation) return null;
          const completed = animation;
          angle = to; animation = null; busy = false; result = chosen;
          options.onResult?.(chosen, index, to);
          completed?.cancel();
          return chosen;
        } catch (error) {
          if (token !== generation) return null;
          busy = false; animation = null; result = null;
          options.onError?.(error);
          return null;
        }
      },
    };
  }
  const core = { validCart, totalCups, orderBody, fingerprint, drinkImage, mergeOrders, allowedActions, retryAttempt, validAttempt,
    chooseWheelIndex, wheelTargetRotation, createWheelSpin };
  if (typeof module !== "undefined" && module.exports) module.exports = core;
  if (typeof document === "undefined") return;

  const $ = id => document.getElementById(id);
  const base = document.querySelector('meta[name="ktv-base-path"]')?.content || "";
  const isAdminPage = document.body.dataset.page === "admin";
  const DRAFT_KEY = "ktv-bar-draft-v1:" + base;
  const state = {
    menu: null, cart: {}, note: "", category: "all", attempt: null, submitting: false,
    account: null, accountReady: false, accountError: "", epoch: 0, lastAccount: 0,
    orders: [], ordersOffset: 0, ordersMore: false, ordersBusy: false,
    adminOrders: [], adminOffset: 0, adminMore: false, adminBusy: false, adminFilter: "active",
    loginPhase: "idle", loginAttempt: 0, googlePromise: null, pendingOrderIds: new Set(),
  };
  let pollTimer = null, toastTimer = null, accountPromise = null;
  let randomWheel = null;
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = String(text);
    return node;
  }
  function button(text, className, action, label) {
    const node = el("button", className, text); node.type = "button";
    if (label) node.setAttribute("aria-label", label);
    node.addEventListener("click", action);
    return node;
  }
  function status(node, message, error = false) {
    if (!node) return;
    node.textContent = message || ""; node.classList.toggle("is-error", error);
  }
  function toast(message) {
    clearTimeout(toastTimer); $("toast").textContent = message; $("toast").hidden = false;
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
  }
  function openDialog(id) {
    const dialog = $(id);
    if (!dialog.open) dialog.showModal();
  }
  function closeDialog(id) { if ($(id)?.open) $(id).close(); }
  function writeDraft() {
    if (isAdminPage) return;
    try { sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ cart: state.cart, note: state.note, attempt: state.attempt })); } catch (_) { /* Private mode can disable storage. */ }
  }
  function loadDraft() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(DRAFT_KEY) || "null");
      if (!saved || typeof saved !== "object") return;
      state.cart = validCart(saved.cart, state.menu.drinks);
      state.note = typeof saved.note === "string" ? Array.from(saved.note).slice(0, 160).join("") : "";
      state.attempt = validAttempt(saved.attempt, state.menu.drinks);
      if (state.attempt) {
        state.cart = Object.fromEntries(state.attempt.payload.items.map(item => [item.drinkId, item.quantity]));
        state.note = state.attempt.payload.note;
        status($("orderStatus"), "上一份点单尚未确认，请点击重试提交。重复提交不会重复落单。", true);
      }
      $("orderNote").value = state.note;
    } catch (_) { /* A malformed saved draft is ignored. */ }
  }
  function clearPrivateViews() {
    state.epoch += 1; state.orders = []; state.adminOrders = [];
    state.ordersMore = false; state.adminMore = false;
    if ($("ordersList")) $("ordersList").replaceChildren();
    if ($("adminOrders")) $("adminOrders").replaceChildren();
    if ($("ordersMore")) $("ordersMore").hidden = true;
    if ($("adminMore")) $("adminMore").hidden = true;
  }
  function publishAccountState() {
    window.dispatchEvent(new CustomEvent("ktv-account-change", { detail: {
      userId: state.accountReady ? state.account?.user?.id || null : null,
      isBarAdmin: Boolean(state.accountReady && state.account?.user && state.account.isBarAdmin),
      ready: state.accountReady,
    } }));
  }
  function setAccount(account) {
    const next = account || {};
    if (state.account?.user?.id !== next.user?.id || state.account?.isBarAdmin !== next.isBarAdmin) clearPrivateViews();
    state.account = next; state.accountReady = true; state.accountError = "";
    publishAccountState();
    renderAccount();
    if (!isAdminPage) renderCart();
    else renderAdminGate();
  }
  function expireAccount(message) {
    state.loginAttempt += 1;
    setAccount({ ...state.account, user: null, csrfToken: null, isBarAdmin: false });
    status($("accountStatus"), message, true);
  }
  async function request(path, options = {}) {
    const requestEpoch = state.epoch;
    const headers = new Headers(options.headers || {});
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    if (options.method && options.method !== "GET" && state.account?.csrfToken)
      headers.set("X-KTV-CSRF", state.account.csrfToken);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    let response;
    try {
      response = await fetch(base + path, { ...options, headers, credentials: "same-origin", cache: "no-store", signal: controller.signal });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const message = data.error || data.message || "请求未完成，请稍后重试。";
        const error = new Error(message); error.status = response.status; error.code = data.code || "";
        if (requestEpoch === state.epoch && data.code === "login_required") expireAccount("登录已过期，请重新使用 Google 账号登录。");
        else if (requestEpoch === state.epoch && data.code === "csrf_invalid") void refreshAccount(true);
        throw error;
      }
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("网络响应超时，请重试。");
      if (error instanceof TypeError) throw new Error("暂时无法连接服务器，请检查网络后重试。");
      throw error;
    } finally { clearTimeout(timeout); }
  }
  const post = (path, payload) => request(path, { method: "POST", body: JSON.stringify(payload) });
  async function refreshAccount(force = false) {
    if (accountPromise) return accountPromise;
    if (!force && state.accountReady && Date.now() - state.lastAccount < 30000) return;
    accountPromise = (async () => {
      try {
        const result = await request("/api/account");
        setAccount(result); state.lastAccount = Date.now();
      } catch (error) {
        state.accountReady = false; state.accountError = error.message;
        publishAccountState();
        clearPrivateViews(); renderAccount(); if (isAdminPage) renderAdminGate(); else renderCart();
      }
    })().finally(() => { accountPromise = null; });
    return accountPromise;
  }
  function renderAccount() {
    const user = state.accountReady && state.account?.user;
    $("accountOpen").textContent = user ? (user.name || "我的账号") : "Google 登录";
    $("accountOpen").title = user ? "查看当前登录账号" : "使用 Google 账号登录";
    $("adminLink").hidden = !user || state.account?.isBarAdmin !== true || isAdminPage;
    $("accountTitle").textContent = user ? "已经入座，慢慢挑" : "登录后，点一杯喜欢的";
    $("accountDescription").textContent = user ? "与 KTV 共用登录。我的点单只展示这个账号的记录。" : "与 KTV 共用 Google 登录，酒单无需登录即可查看。";
    $("accountIdentity").hidden = !user;
    $("accountIdentity").textContent = user ? (user.name || "") + (user.email ? " · " + user.email : "") : "";
    $("logoutButton").hidden = !user;
    $("logoutButton").disabled = state.loginPhase === "logout" || state.submitting;
    $("googleButton").hidden = !!user || !["ready", "waiting"].includes(state.loginPhase);
    $("googleButton").inert = state.loginPhase !== "ready";
    $("loginPrepare").hidden = !!user;
    $("loginPrepare").disabled = ["preparing", "verifying", "logout"].includes(state.loginPhase);
    $("loginPrepare").textContent = !state.accountReady ? "重新确认登录状态" : state.loginPhase === "preparing" ? "正在准备登录…" : state.loginPhase === "ready" || state.loginPhase === "waiting" ? "重新准备 Google 登录" : "准备 Google 登录";
    if (state.accountError) status($("accountStatus"), state.accountError, true);
    else if (!user && state.accountReady && !state.account?.configured) status($("accountStatus"), "Google 登录暂不可用，请联系吧台。酒单仍可查看。", true);
  }
  function loadGoogleSdk() {
    if (window.google?.accounts?.id) return Promise.resolve(window.google.accounts.id);
    if (state.googlePromise) return state.googlePromise;
    state.googlePromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      let settled = false;
      const fail = () => {
        if (settled) return; settled = true; clearTimeout(timeout);
        script.remove(); state.googlePromise = null;
        reject(new Error("Google 登录组件未能加载，请检查网络后重试。"));
      };
      const timeout = setTimeout(fail, 15000);
      script.src = "https://accounts.google.com/gsi/client"; script.async = true; script.defer = true;
      script.onerror = fail;
      script.onload = () => {
        if (settled) return;
        if (!window.google?.accounts?.id) return fail();
        settled = true; clearTimeout(timeout); resolve(window.google.accounts.id);
      };
      document.head.appendChild(script);
    });
    return state.googlePromise;
  }
  async function prepareLogin() {
    if (["preparing", "verifying", "logout"].includes(state.loginPhase)) return;
    await refreshAccount(true);
    if (!state.accountReady || state.account?.user || !state.account?.configured) return;
    const attempt = ++state.loginAttempt;
    state.loginPhase = "preparing"; $("googleButton").replaceChildren();
    status($("accountStatus"), "正在准备安全登录…"); renderAccount();
    try {
      const gis = await loadGoogleSdk();
      if (attempt !== state.loginAttempt) return;
      const challenge = await post("/api/auth/google/challenge", {});
      if (attempt !== state.loginAttempt) return;
      if (!challenge.clientId || !challenge.nonce || !challenge.csrfToken) throw new Error("登录配置不完整，请联系吧台。");
      gis.initialize({
        client_id: challenge.clientId, nonce: challenge.nonce, auto_select: false, ux_mode: "popup",
        callback: response => { void completeLogin(response, challenge, attempt); },
      });
      state.loginPhase = "ready"; renderAccount();
      gis.renderButton($("googleButton"), {
        type: "standard", theme: "outline", size: "large", text: "signin_with", shape: "rectangular",
        locale: "zh_CN", width: Math.max(200, Math.min(360, $("googleButton").clientWidth || 280)),
        click_listener: () => {
          if (attempt !== state.loginAttempt || state.loginPhase !== "ready") return;
          state.loginPhase = "waiting"; status($("accountStatus"), "请在 Google 窗口完成登录。窗口关闭后可以重新准备登录。");
          setTimeout(renderAccount, 0);
        },
      });
      status($("accountStatus"), "选择 Google 账号登录，无需提供 Gmail 权限。");
    } catch (error) {
      if (attempt !== state.loginAttempt) return;
      state.loginPhase = "idle"; status($("accountStatus"), error.message, true); renderAccount();
    }
  }
  async function completeLogin(response, challenge, attempt) {
    if (attempt !== state.loginAttempt || state.loginPhase === "verifying") return;
    state.loginPhase = "verifying"; status($("accountStatus"), "正在确认 Google 账号…"); renderAccount();
    try {
      if (!response?.credential) throw new Error("未收到 Google 登录结果，请重新准备登录。");
      await post("/api/auth/google", { credential: response.credential, csrfToken: challenge.csrfToken });
      if (attempt !== state.loginAttempt) return;
      await refreshAccount(true);
      if (!state.accountReady || !state.account?.user) throw new Error("登录未生效，请允许本站使用 Cookie 后重试。");
      state.loginPhase = "idle"; $("googleButton").replaceChildren();
      status($("accountStatus"), "已登录，可以点单了。"); renderAccount(); closeDialog("accountDialog");
      toast("Google 登录成功");
      if (isAdminPage) void loadAdmin();
      else if ($("ordersDialog").open) void loadOrders();
    } catch (error) {
      if (attempt !== state.loginAttempt) return;
      state.loginPhase = "idle"; status($("accountStatus"), error.message, true); renderAccount();
    }
  }
  async function logout() {
    if (!state.account?.user || state.loginPhase === "logout" || state.submitting) return;
    state.loginPhase = "logout"; renderAccount();
    try {
      await post("/api/auth/google/logout", {});
      state.loginAttempt += 1; window.google?.accounts?.id?.disableAutoSelect();
      setAccount({ ...state.account, user: null, csrfToken: null, isBarAdmin: false });
      status($("accountStatus"), "已退出登录。酒单和本机的选择清单仍然保留。");
      if ($("ordersDialog")?.open) renderOrders();
    } catch (error) { status($("accountStatus"), error.message, true); }
    finally { state.loginPhase = "idle"; renderAccount(); }
  }
  function openAccount() { openDialog("accountDialog"); void refreshAccount(true); }
  async function loadMenu() {
    status($("menuStatus"), "正在翻开酒单…"); $("menuStatus").hidden = false; $("menuRetry").hidden = true;
    if ($("randomOpen")) $("randomOpen").disabled = true;
    try {
      const menu = await request("/api/bar/menu");
      if (!Array.isArray(menu.drinks) || !Array.isArray(menu.categories)) throw new Error("酒单数据暂时不可用，请稍后重试。");
      state.menu = menu; loadDraft(); renderCategories(); renderMenu(); renderCart();
      $("menuStatus").hidden = true;
      if ($("randomOpen")) $("randomOpen").disabled = !menu.drinks.length;
    } catch (error) {
      status($("menuStatus"), error.message, true); $("menuRetry").hidden = false;
      $("menuCount").textContent = "酒单暂未加载";
    }
  }
  function renderCategories() {
    $("categories").replaceChildren();
    for (const category of [{ id: "all", name: "全部" }, ...state.menu.categories]) {
      const item = button(category.name, "category-tab", () => {
        state.category = category.id; renderCategories(); renderMenu();
      });
      item.classList.toggle("is-active", state.category === category.id);
      item.setAttribute("aria-pressed", String(state.category === category.id)); $("categories").appendChild(item);
    }
  }
  function secureWheelRandom() {
    if (!globalThis.crypto?.getRandomValues) return Math.random();
    return globalThis.crypto.getRandomValues(new Uint32Array(1))[0] / 4294967296;
  }
  function drawRandomWheel(drinks) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 400 400"); svg.setAttribute("class", "wheel-svg");
    const palette = ["#293e33", "#803e49", "#f0e6cf", "#a78d58", "#4c6350", "#63303b"];
    const step = 360 / drinks.length;
    const point = degrees => [200 + 194 * Math.sin(degrees * Math.PI / 180), 200 - 194 * Math.cos(degrees * Math.PI / 180)];
    drinks.forEach((drink, index) => {
      const start = point((index - .5) * step), end = point((index + .5) * step);
      const sector = document.createElementNS(ns, drinks.length === 1 ? "circle" : "path");
      sector.setAttribute("class", "wheel-sector");
      if (drinks.length === 1) {
        sector.setAttribute("cx", "200"); sector.setAttribute("cy", "200"); sector.setAttribute("r", "194");
      } else sector.setAttribute("d", `M200 200 L${start.join(" ")} A194 194 0 ${step > 180 ? 1 : 0} 1 ${end.join(" ")} Z`);
      sector.setAttribute("fill", palette[index % palette.length]);
      svg.appendChild(sector);
      const label = document.createElementNS(ns, "text");
      label.setAttribute("class", "wheel-label");
      label.setAttribute("transform", `translate(200 200) rotate(${index * step}) translate(0 -130) rotate(90)`);
      label.setAttribute("text-anchor", "middle"); label.setAttribute("dominant-baseline", "middle");
      label.setAttribute("fill", index % palette.length === 2 || index % palette.length === 3 ? "#26372d" : "#fff9ed");
      label.textContent = drink.name; svg.appendChild(label);
    });
    $("wheelRotor").replaceChildren(svg);
    $("wheelRotor").style.transform = "rotate(0deg)";
  }
  function renderRandomResult(drink) {
    const result = $("randomResult"); result.replaceChildren();
    const visual = drinkVisual(drink); visual.classList.add("random-result-image");
    const image = visual.querySelector("img"); if (image) image.loading = "eager";
    const ingredients = el("dl", "ingredient-list");
    for (const ingredient of drink.ingredients || []) {
      const row = el("div", "ingredient-row");
      row.append(el("dt", "ingredient-name", ingredient.name + (ingredient.optional ? "（可不加）" : "")),
        el("dd", "ingredient-amount", ingredient.amount)); ingredients.appendChild(row);
    }
    result.append(visual, el("h3", "random-result-name", drink.name), el("p", "random-result-english", drink.english || ""),
      el("p", "random-result-meta", [drink.glass, drink.ice].filter(Boolean).join(" · ")), ingredients);
    result.hidden = false;
  }
  function updateRandomAdd() {
    if (!$("randomAdd")) return;
    const chosen = randomWheel?.result;
    $("randomAdd").hidden = !chosen;
    $("randomAdd").disabled = !chosen || state.submitting || !!state.attempt || (state.cart[chosen.id] || 0) >= 6
      || totalCups(state.cart) >= TOTAL_LIMIT || (!state.cart[chosen.id] && Object.keys(state.cart).length >= 10);
    $("randomAdd").textContent = state.submitting || state.attempt ? "请先确认上一份点单"
      : chosen && $("randomAdd").disabled ? "这一轮已达点单上限" : "就选这杯 · 加入点单";
  }
  function setupRandomWheel() {
    const dialog = $("randomDialog"), rotor = $("wheelRotor");
    randomWheel = createWheelSpin({
      random: secureWheelRandom,
      reducedMotion: () => window.matchMedia("(prefers-reduced-motion: reduce)").matches,
      animate(from, to, duration) {
        if (!duration || typeof rotor.animate !== "function") {
          rotor.style.transform = `rotate(${to}deg)`;
          return { finished: Promise.resolve(), cancel() {} };
        }
        const animation = rotor.animate([{ transform: `rotate(${from}deg)` }, { transform: `rotate(${to}deg)` }],
          { duration, easing: "cubic-bezier(.13,.76,.13,1)", fill: "forwards" });
        return animation;
      },
      onStart() {
        dialog.classList.add("is-spinning"); $("randomSpin").disabled = true;
        $("randomSpin").textContent = "正在转动…"; $("randomResult").hidden = true; $("randomAdd").hidden = true;
        $("randomStatus").textContent = "让转盘替你选一杯…";
      },
      onResult(drink, index, angle) {
        if (!dialog.open) return;
        rotor.style.transform = `rotate(${angle}deg)`;
        dialog.classList.remove("is-spinning"); $("randomSpin").disabled = false;
        $("randomSpin").textContent = "再转一次"; renderRandomResult(drink); updateRandomAdd();
        $("randomStatus").textContent = "今晚的幸运一杯：" + drink.name;
      },
      onError() {
        dialog.classList.remove("is-spinning"); $("randomSpin").disabled = false;
        $("randomSpin").textContent = "再转一次"; $("randomStatus").textContent = "转盘刚刚打了个盹，请再转一次。";
      },
    });
    const cancel = () => {
      randomWheel.cancel(); rotor.style.transform = "rotate(0deg)"; dialog.classList.remove("is-spinning");
      $("randomSpin").disabled = false; $("randomSpin").textContent = "再转一次";
      $("randomResult").hidden = true; $("randomAdd").hidden = true;
    };
    dialog.addEventListener("cancel", cancel);
    dialog.addEventListener("close", () => { if (!dialog.open) cancel(); });
    $("randomOpen").addEventListener("click", () => {
      if (!state.menu?.drinks?.length) return;
      cancel(); drawRandomWheel(state.menu.drinks);
      $("randomHint").textContent = "从全部 " + state.menu.drinks.length + " 款酒中随机挑选，每款机会相同。";
      openDialog("randomDialog"); void randomWheel.spin(state.menu.drinks);
    });
    $("randomSpin").addEventListener("click", () => { if (dialog.open) void randomWheel.spin(state.menu.drinks); });
    $("randomAdd").addEventListener("click", () => {
      const drink = randomWheel.result;
      if (!drink || randomWheel.busy) return;
      const before = state.cart[drink.id] || 0;
      changeCount(drink.id, 1); updateRandomAdd();
      if ((state.cart[drink.id] || 0) === before + 1) {
        closeDialog("randomDialog"); toast("已将“" + drink.name + "”加入这一轮。");
      }
    });
  }
  function changeCount(id, delta) {
    if (state.submitting || state.attempt || !state.menu) return;
    const active = document.activeElement;
    const fromCart = $("cartItems").contains(active);
    const focusLabel = active?.getAttribute("aria-label");
    const value = (state.cart[id] || 0) + delta;
    if (value > 6) return toast("每款最多选 6 杯。");
    if (delta > 0 && totalCups(state.cart) >= TOTAL_LIMIT) return toast("每单最多 12 杯，可以先提交这一轮。");
    if (delta > 0 && !state.cart[id] && Object.keys(state.cart).length >= 10) return toast("每单最多选 10 款。");
    if (value <= 0) delete state.cart[id]; else state.cart[id] = value;
    status($("orderStatus"), ""); writeDraft(); renderMenu(); renderCart();
    const area = fromCart ? $("cartItems") : $("menuGrid");
    const name = state.menu.drinks.find(drink => drink.id === id)?.name || "";
    const candidates = Array.from(area.querySelectorAll("button"));
    const focus = candidates.find(node => node.getAttribute("aria-label") === focusLabel)
      || candidates.find(node => node.getAttribute("aria-label") === (value > 0 ? "增加一杯" : "选择") + name);
    if (focus && !focus.disabled) focus.focus({ preventScroll: true });
  }
  function quantityControls(drink, count) {
    const group = el("div", "quantity-controls");
    group.setAttribute("role", "group"); group.setAttribute("aria-label", drink.name + "杯数");
    const minus = button("−", "quantity-button", () => changeCount(drink.id, -1), "减少一杯" + drink.name);
    const plus = button("+", "quantity-button", () => changeCount(drink.id, 1), "增加一杯" + drink.name);
    minus.disabled = state.submitting || !!state.attempt || count === 0;
    plus.disabled = state.submitting || !!state.attempt || count >= 6 || totalCups(state.cart) >= TOTAL_LIMIT;
    group.append(minus, el("span", "quantity-value", String(count)), plus);
    return group;
  }
  function renderMenu() {
    const drinks = state.menu.drinks.filter(drink => state.category === "all" || drink.category === state.category);
    $("menuCount").textContent = drinks.length + " 款 · 配方在此，喜欢就点";
    $("menuGrid").replaceChildren();
    for (const drink of drinks) {
      const card = el("article", "drink-card");
      const heading = el("div", "drink-card-heading");
      const names = el("div", "drink-names");
      names.append(el("h3", "drink-name", drink.name), el("p", "drink-english", drink.english || ""));
      heading.append(el("span", "drink-number", drink.number || "•"), names);
      const meta = el("p", "drink-meta", [drink.glass, drink.ice].filter(Boolean).join(" · "));
      const ingredients = el("dl", "ingredient-list");
      for (const ingredient of drink.ingredients || []) {
        const row = el("div", "ingredient-row");
        row.append(el("dt", "ingredient-name", ingredient.name + (ingredient.optional ? "（可不加）" : "")),
          el("dd", "ingredient-amount", ingredient.amount)); ingredients.appendChild(row);
      }
      const actions = el("div", "drink-actions");
      const count = state.cart[drink.id] || 0;
      if (count) {
        actions.append(el("span", "selected-caption", "已选入这一轮"), quantityControls(drink, count));
        card.classList.add("is-selected");
      } else {
        const add = button("点这杯 ＋", "add-drink", () => changeCount(drink.id, 1), "选择" + drink.name);
        add.disabled = state.submitting || !!state.attempt;
        actions.append(el("span", "drink-category", state.menu.categories.find(cat => cat.id === drink.category)?.name || ""), add);
      }
      card.append(drinkVisual(drink), heading, meta, ingredients, actions); $("menuGrid").appendChild(card);
    }
  }
  function drinkVisual(drink) {
    const frame = el("div", "drink-visual");
    const fallback = el("span", "drink-photo-fallback", drink.name);
    fallback.setAttribute("aria-hidden", "true");
    frame.appendChild(fallback);
    if (["gin-tonic", "tequila-sunrise", "mojito", "pina-colada"].includes(drink.id)) {
      const ribbon = el("span", "drink-ribbon");
      ribbon.appendChild(el("span", "", "女生推荐"));
      frame.appendChild(ribbon);
    }
    const asset = drinkImage(drink, base);
    if (!asset) return frame;
    const picture = el("img", "drink-photo");
    picture.alt = asset.alt; picture.width = asset.width; picture.height = asset.height;
    picture.loading = "lazy"; picture.decoding = "async";
    picture.addEventListener("load", () => { fallback.hidden = true; });
    picture.addEventListener("error", () => { picture.hidden = true; fallback.hidden = false; });
    picture.src = asset.src;
    frame.appendChild(picture);
    return frame;
  }
  function renderCart() {
    if (!state.menu || isAdminPage) return;
    const items = $("cartItems"); items.replaceChildren();
    const count = totalCups(state.cart);
    if (!count) items.appendChild(el("p", "cart-empty", "还没选好？从酒单里，挑一杯今晚的心情。"));
    for (const [id, quantity] of Object.entries(state.cart)) {
      const drink = state.menu.drinks.find(item => item.id === id);
      if (!drink) continue;
      const row = el("div", "cart-item");
      const heading = el("div", "cart-item-heading");
      heading.append(el("strong", "", drink.name), el("span", "", drink.english));
      const actions = el("div", "cart-item-actions");
      actions.appendChild(quantityControls(drink, quantity));
      row.append(heading, actions); items.appendChild(row);
    }
    $("orderNote").disabled = state.submitting || !!state.attempt;
    $("noteCount").textContent = Array.from(state.note).length + " / 160";
    const user = state.accountReady && state.account?.user;
    const mismatch = state.attempt && user && state.attempt.userId !== user.id;
    $("reviewOrder").disabled = !count || state.submitting || !!mismatch;
    $("reviewOrder").textContent = state.submitting ? "正在提交…" : !count ? "先挑一杯喜欢的" : !user ? "登录后提交点单" : mismatch ? "请切回原账号重试" : state.attempt ? "重试提交 · " + count + " 杯" : "确认点单 · " + count + " 杯";
    $("cartLoginHint").textContent = user ? "提交后可在“我的点单”查看制作状态。" : "使用 Google 账号登录后提交点单。";
    $("mobileCartDock").hidden = !count;
    $("dockCount").textContent = "已选 " + count + " 杯";
    document.body.classList.toggle("has-cart", count > 0);
    updateRandomAdd();
  }
  function reviewOrder() {
    if (!state.accountReady || !state.account?.user) return openAccount();
    if (!totalCups(state.cart) || state.submitting) return;
    if (state.attempt && state.attempt.userId !== state.account.user.id) return toast("请切回刚才点单的账号后重试。");
    $("confirmItems").replaceChildren();
    for (const [id, quantity] of Object.entries(state.cart)) {
      const row = el("div", "confirm-item");
      row.append(el("span", "", state.menu.drinks.find(drink => drink.id === id)?.name || id), el("strong", "", quantity + " 杯"));
      $("confirmItems").appendChild(row);
    }
    $("confirmNote").textContent = state.note.trim() ? "备注：" + state.note.trim() : "";
    $("confirmNote").hidden = !state.note.trim();
    status($("confirmStatus"), state.attempt ? "上次提交尚未确认。此次会重试同一份点单，不会重复落单。" : "确认后交给吧台，稍等片刻。");
    $("submitOrder").textContent = state.attempt ? "重试同一份点单" : "确认提交";
    openDialog("confirmDialog");
  }
  function newId() {
    if (crypto.randomUUID) return crypto.randomUUID();
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
  }
  async function submitOrder() {
    if (state.submitting || !state.accountReady || !state.account?.user || !totalCups(state.cart)) return;
    const retrying = Boolean(state.attempt);
    try {
      state.attempt = retryAttempt(state.attempt, orderBody(state.cart, state.note), state.account.user.id, newId);
    } catch (error) { status($("confirmStatus"), error.message, true); return; }
    writeDraft(); state.submitting = true; renderCart(); renderMenu();
    $("submitOrder").disabled = true; $("confirmBack").disabled = true;
    status($("confirmStatus"), "正在交给吧台，请稍候…");
    try {
      await post("/api/bar/orders", state.attempt.payload);
      state.attempt = null; state.cart = {}; state.note = ""; $("orderNote").value = ""; writeDraft();
      closeDialog("confirmDialog"); status($("orderStatus"), "已交给吧台，在“我的点单”查看进度。");
      toast("点单成功，吧台已经收到。"); openDialog("ordersDialog"); await loadOrders();
    } catch (error) {
      // A previous lost response may already have committed. Even an auth or
      // validation rejection on a later retry cannot prove that it did not.
      const definitiveFirstRejection = !retrying && [400, 429].includes(error.status)
        && ["invalid_order", "invalid_note", "invalid_request", "too_many_orders", "bar_busy", "order_rate_limited"].includes(error.code);
      if (definitiveFirstRejection) { state.attempt = null; writeDraft(); }
      const message = state.attempt ? error.message + " 请重试原点单，不会重复落单。" : error.message;
      status($("confirmStatus"), message, true); status($("orderStatus"), message, true);
    } finally {
      state.submitting = false; $("submitOrder").disabled = false; $("confirmBack").disabled = false;
      $("submitOrder").textContent = state.attempt ? "重试同一份点单" : "确认提交";
      renderCart(); renderMenu();
    }
  }
  function timeLabel(ms) {
    const date = new Date(ms);
    if (!Number.isFinite(date.getTime())) return "时间待更新";
    return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(date);
  }
  function orderCard(order, admin = false) {
    const card = el("article", "order-card"); card.dataset.orderId = order.id;
    const top = el("div", "order-topline");
    top.append(el("span", "order-number", "点单 #" + String(order.id).slice(-6).toUpperCase()),
      el("span", "status-chip status-" + (Object.hasOwn(STATUS, order.status) ? order.status : "unknown"), STATUS[order.status] || "状态待更新"));
    card.appendChild(top);
    if (admin) card.appendChild(el("h3", "order-person", order.user?.name || "已登录用户"));
    card.appendChild(el("p", "order-time", timeLabel(order.createdAtMs)));
    const drinks = el("ul", "order-drinks");
    for (const item of order.items || []) {
      const li = el("li", "order-drink"); li.append(el("span", "", item.name), el("strong", "", "× " + item.quantity)); drinks.appendChild(li);
    }
    card.appendChild(drinks);
    if (order.note) card.appendChild(el("p", "order-note", "备注：" + order.note));
    const actions = el("div", "order-actions");
    if (admin) {
      for (const next of allowedActions(order.status)) {
        const label = { preparing: "开始制作", completed: "标记完成", cancelled: "取消点单" }[next];
        const control = button(label, next === "cancelled" ? "text-button danger-button" : "secondary-button", () => void updateOrder(order, next, true));
        control.disabled = state.pendingOrderIds.has(order.id); actions.appendChild(control);
      }
    } else if (order.status === "pending") {
      const cancel = button("取消这份点单", "text-button danger-button", () => void updateOrder(order, "cancelled", false));
      cancel.disabled = state.pendingOrderIds.has(order.id); actions.appendChild(cancel);
    }
    if (actions.childElementCount) card.appendChild(actions);
    return card;
  }
  async function updateOrder(order, next, admin) {
    if (state.pendingOrderIds.has(order.id)) return;
    if (next === "cancelled" && !window.confirm("确定取消这份点单吗？")) return;
    const epoch = state.epoch; state.pendingOrderIds.add(order.id);
    if (admin) renderAdminOrders(); else renderOrders();
    try {
      const endpoint = admin ? "/api/bar/admin/orders/" + encodeURIComponent(order.id) + "/status" : "/api/bar/orders/" + encodeURIComponent(order.id) + "/cancel";
      await post(endpoint, { expectedVersion: order.version, ...(admin ? { status: next } : {}) });
      if (epoch !== state.epoch) return;
      toast(next === "cancelled" ? "点单已取消" : "已更新为“" + STATUS[next] + "”");
      if (admin) await loadAdmin(false, true); else await loadOrders(false, true);
    } catch (error) {
      if (epoch !== state.epoch) return;
      status(admin ? $("adminStatus") : $("ordersStatus"), error.message, true);
      if (error.status === 409) { if (admin) await loadAdmin(false, true); else await loadOrders(false, true); }
    } finally {
      state.pendingOrderIds.delete(order.id); if (admin) renderAdminOrders(); else renderOrders();
    }
  }
  function renderOrders() {
    const root = $("ordersList"); root.replaceChildren();
    if (!state.accountReady || !state.account?.user) {
      root.appendChild(el("div", "empty-card", "登录后，可以查看自己的点单与制作进度。"));
      root.appendChild(button("使用 Google 账号登录", "primary-button", openAccount));
      $("ordersMore").hidden = true; return;
    }
    if (!state.orders.length && !state.ordersBusy) root.appendChild(el("div", "empty-card", "还没有点单。挑一杯喜欢的，今晚慢慢喝。"));
    for (const order of state.orders) root.appendChild(orderCard(order));
    $("ordersMore").hidden = !state.ordersMore; $("ordersMore").disabled = state.ordersBusy;
  }
  async function loadOrders(append = false, quiet = false) {
    if (state.ordersBusy) return;
    if (!state.accountReady || !state.account?.user) { renderOrders(); return; }
    const epoch = state.epoch; state.ordersBusy = true; $("ordersRefresh").disabled = true;
    if (!quiet) status($("ordersStatus"), "正在查看点单…");
    try {
      const offset = append ? state.ordersOffset : 0;
      const result = await request("/api/bar/orders?limit=30&offset=" + offset);
      if (epoch !== state.epoch) return;
      state.orders = append ? mergeOrders(state.orders, result.orders || []) : result.orders || [];
      state.ordersOffset = result.nextOffset ?? state.orders.length; state.ordersMore = result.hasMore === true;
      status($("ordersStatus"), "");
    } catch (error) { if (epoch === state.epoch) status($("ordersStatus"), error.message, true); }
    finally { state.ordersBusy = false; $("ordersRefresh").disabled = false; renderOrders(); }
  }
  function openOrders() { openDialog("ordersDialog"); renderOrders(); void loadOrders(); }
  function renderAdminGate() {
    const allowed = state.accountReady && state.account?.user && state.account.isBarAdmin === true;
    $("adminWorkspace").hidden = !allowed; $("adminGate").hidden = !!allowed;
    if (!allowed) {
      $("adminOrders").replaceChildren(); $("adminCounts").replaceChildren();
      const heading = $("adminGate").querySelector("h2"), description = $("adminGate").querySelector("p");
      heading.textContent = !state.accountReady ? "暂时无法确认管理权限" : !state.account?.user ? "请先登录管理员账号" : "这个账号没有吧台管理权限";
      description.textContent = !state.accountReady ? state.accountError || "请重新确认登录状态。" : !state.account?.user ? "与 KTV 共用 Google 登录。" : "可以返回酒单点单，只有管理员能查看全部订单。";
      $("adminLogin").textContent = !state.accountReady ? "重新确认登录" : state.account?.user ? "查看当前账号" : "Google 登录";
    }
  }
  function renderAdminFilters() {
    $("adminFilters").replaceChildren();
    for (const [id, label] of [["active", "待处理"], ["pending", "待制作"], ["preparing", "制作中"], ["completed", "已完成"], ["cancelled", "已取消"], ["all", "全部"]]) {
      const node = button(label, "category-tab", () => {
        if (state.adminFilter === id || state.adminBusy) return;
        state.adminFilter = id; state.adminOrders = []; renderAdminFilters(); void loadAdmin();
      });
      node.setAttribute("aria-pressed", String(state.adminFilter === id)); node.classList.toggle("is-active", state.adminFilter === id);
      $("adminFilters").appendChild(node);
    }
  }
  function renderAdminCounts(counts) {
    $("adminCounts").replaceChildren();
    for (const [id, label] of [["pending", "等你调一杯"], ["preparing", "正在制作"], ["completed", "已经完成"], ["total", "全部点单"]]) {
      const card = el("div", "count-card");
      card.append(el("span", "", label), el("strong", "count-number", Number.isInteger(counts[id]) ? counts[id] : "—"));
      $("adminCounts").appendChild(card);
    }
  }
  function renderAdminOrders() {
    $("adminOrders").replaceChildren();
    if (!state.accountReady || state.account?.isBarAdmin !== true || !state.account?.user) return;
    if (!state.adminOrders.length && !state.adminBusy) $("adminOrders").appendChild(el("div", "empty-card", "这里暂时没有点单，吧台可以歇一会儿。"));
    for (const order of state.adminOrders) $("adminOrders").appendChild(orderCard(order, true));
    $("adminMore").hidden = !state.adminMore; $("adminMore").disabled = state.adminBusy;
  }
  async function loadAdmin(append = false, quiet = false) {
    if (state.adminBusy || !state.accountReady || !state.account?.user || state.account.isBarAdmin !== true) return;
    const epoch = state.epoch; state.adminBusy = true; $("adminRefresh").disabled = true;
    if (!quiet) status($("adminStatus"), "正在查看吧台点单…");
    try {
      const offset = append ? state.adminOffset : 0;
      const result = await request("/api/bar/admin/orders?status=" + encodeURIComponent(state.adminFilter) + "&limit=50&offset=" + offset);
      if (epoch !== state.epoch) return;
      state.adminOrders = append ? mergeOrders(state.adminOrders, result.orders || []) : result.orders || [];
      state.adminOffset = result.nextOffset ?? state.adminOrders.length; state.adminMore = result.hasMore === true;
      renderAdminCounts(result.counts || {}); status($("adminStatus"), "");
      $("adminUpdated").textContent = "更新于 " + new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
    } catch (error) {
      if (epoch !== state.epoch) return;
      if (error.status === 403) { setAccount({ ...state.account, isBarAdmin: false }); renderAdminGate(); }
      status($("adminStatus"), error.message, true);
    } finally { state.adminBusy = false; $("adminRefresh").disabled = false; renderAdminOrders(); }
  }
  function schedulePoll() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(async () => {
      if (!document.hidden) {
        if (Date.now() - state.lastAccount > 45000) await refreshAccount(true);
        // Keep older pages in view until the person explicitly refreshes.
        if (isAdminPage && state.adminOffset <= 50) await loadAdmin(false, true);
        else if (!isAdminPage && $("ordersDialog").open && state.ordersOffset <= 30) await loadOrders(false, true);
      }
      schedulePoll();
    }, isAdminPage ? 8000 : 12000);
  }
  for (const close of document.querySelectorAll("[data-close]")) close.addEventListener("click", () => closeDialog(close.dataset.close));
  for (const dialog of document.querySelectorAll("dialog")) dialog.addEventListener("click", event => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  });
  $("accountOpen").addEventListener("click", openAccount);
  $("loginPrepare").addEventListener("click", () => void prepareLogin());
  $("logoutButton").addEventListener("click", () => void logout());
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      void refreshAccount(true).then(() => { if (isAdminPage) void loadAdmin(false, true); else if ($("ordersDialog").open) void loadOrders(false, true); });
    }
  });
  window.addEventListener("pagehide", () => { clearTimeout(pollTimer); clearTimeout(toastTimer); });
  window.addEventListener("pageshow", () => { schedulePoll(); });
  if (isAdminPage) {
    $("adminLogin").addEventListener("click", openAccount);
    $("adminRefresh").addEventListener("click", () => void refreshAccount(true).then(() => loadAdmin()));
    $("adminMore").addEventListener("click", () => void loadAdmin(true));
    renderAdminFilters();
    void refreshAccount(true).then(() => loadAdmin());
  } else {
    setupRandomWheel();
    $("menuRetry").addEventListener("click", () => void loadMenu());
    $("reviewOrder").addEventListener("click", reviewOrder);
    $("orderNote").addEventListener("input", () => {
      state.note = Array.from($("orderNote").value).slice(0, 160).join(""); $("orderNote").value = state.note;
      $("noteCount").textContent = Array.from(state.note).length + " / 160"; writeDraft();
    });
    $("myOrdersOpen").addEventListener("click", openOrders); $("cartOrdersOpen").addEventListener("click", openOrders);
    $("ordersRefresh").addEventListener("click", () => void refreshAccount(true).then(() => loadOrders()));
    $("ordersMore").addEventListener("click", () => void loadOrders(true));
    $("confirmBack").addEventListener("click", () => closeDialog("confirmDialog"));
    $("submitOrder").addEventListener("click", () => void submitOrder());
    $("cartJump").addEventListener("click", () => { $("cartPanel").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" }); $("cartPanel").focus({ preventScroll: true }); });
    void Promise.all([loadMenu(), refreshAccount(true)]);
  }
  schedulePoll();
})();

