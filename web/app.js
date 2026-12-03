"use strict";

const personaNames = {
  campus: "校内白名单",
  staff: "教职工",
  visitor: "校外人员",
};
const connectorStates = { available: "可用", busy: "使用中", offline: "离线", fault: "故障" };
const orderStates = {
  starting: "启动中", charging: "充电中", stopping: "结束中",
  completed: "已结束", failed: "失败", uncertain: "待核实",
  settlement_pending: "已停充 · 待出账",
};
const orderMessages = {
  starting: "等待模拟设备确认启动。",
  stopping: "等待模拟设备确认结束。",
  failed: "模拟操作失败，可在我的订单查看记录。",
  uncertain: "设备确认结果待核实，可刷新查看更新。",
};
const liveStatuses = new Set(["starting", "charging", "stopping", "uncertain"]);
const driverPersonaStorage = "campus-ev-driver-persona";
const dateTime = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "short" });
const byId = (id) => document.getElementById(id);
const identity = byId("identity-details");
const identityButtons = [...identity.querySelectorAll("[data-persona]")];
const connectorList = byId("connector-list");
const historyList = byId("history-list");
const currentOrder = byId("current-order");
const startButton = byId("start-button");
const stopButton = byId("stop-button");
const refreshButton = byId("refresh-button");
const dialog = byId("confirm-dialog");
const state = {
  stations: null,
  stationsReady: false,
  selected: new URLSearchParams(location.search).get("connector"),
  persona: null,
  signedIn: false,
  orders: null,
  ordersReady: false,
  focusedOrderId: null,
  quote: null,
  quoteIssue: "",
  action: "",
};
let pendingConfirmation = null;
let connectorSignature = "";
let historySignature = "";
let polling = false;

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function api(path, { body, key } = {}) {
  const options = {
    cache: "no-store",
    credentials: "same-origin",
    signal: AbortSignal.timeout(10000),
  };
  if (body !== undefined) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    if (key) options.headers["Idempotency-Key"] = key;
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError("无法连接本地服务，请稍后刷新。", 0);
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(data?.error?.message || `本地服务返回错误（${response.status}）。`, response.status);
  }
  if (!data) throw new ApiError("本地服务返回的数据无法读取。", 0);
  return data;
}

function setText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function announce(message, kind = "info") {
  const notice = byId("notice");
  notice.dataset.kind = kind;
  notice.hidden = !message;
  setText(notice, message);
}

function sessionValue(key, value) {
  try {
    if (value === undefined) return sessionStorage.getItem(key);
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
  } catch {
    return null;
  }
}

function resetSession() {
  state.persona = null;
  state.signedIn = false;
  state.orders = null;
  state.ordersReady = false;
  state.focusedOrderId = null;
  state.quote = null;
  state.quoteIssue = "";
  sessionValue(driverPersonaStorage, null);
  identity.open = true;
}

function allConnectors() {
  return state.stations?.flatMap((station) => station.connectors) || [];
}

function chosenConnector() {
  return allConnectors().find((connector) => connector.id === state.selected);
}

function ongoingOrder() {
  const orders = state.orders || [];
  const ongoing = orders.filter((order) => liveStatuses.has(order.status));
  return ongoing.find((order) => order.id === state.focusedOrderId)
    || ongoing.find((order) => order.connectorId === state.selected)
    || ongoing[0];
}

function displayedOrder() {
  return ongoingOrder() || state.orders?.find((order) => order.id === state.focusedOrderId)
    || state.orders?.find(settlementPending);
}

function orderIdPath(id) {
  return `/api/orders/${encodeURIComponent(id)}`;
}

function money(fen) {
  return Number.isSafeInteger(fen) ? `¥${(fen / 100).toFixed(2)}` : "—";
}

function settlementPending(order) {
  return order.status === "completed" && order.settlementStatus === "pending";
}

function energy(order) {
  if (order.energyWh === null && (liveStatuses.has(order.status) || settlementPending(order))) return "待回传";
  return Number.isSafeInteger(order.energyWh) ? `${(order.energyWh / 1000).toFixed(3)} kWh` : "—";
}

function timestamp(iso) {
  const date = new Date(iso ?? "");
  return Number.isNaN(date.valueOf()) ? "—" : dateTime.format(date);
}

function connectorName(id) {
  return allConnectors().find((connector) => connector.id === id)?.name || id;
}

function label(element, value, map) {
  element.dataset.status = value;
  setText(element, map[value] || "未知");
}

function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value !== undefined) element.textContent = value;
  return element;
}

function renderConnectors() {
  const signature = JSON.stringify([state.stations, state.selected, !state.stations && Boolean(state.action)]);
  if (connectorSignature !== signature) {
    connectorSignature = signature;
    const activeId = document.activeElement?.dataset.connector;
    const stations = (state.stations || []).map((station) => {
      const section = node("div");
      section.append(node("p", "station-name", station.name));
      const list = node("div", "station-connectors");
      for (const connector of station.connectors) {
        const button = node("button", "connector");
        button.type = "button";
        button.dataset.connector = connector.id;
        button.setAttribute("aria-pressed", String(connector.id === state.selected));
        const status = node("span", "status");
        label(status, connector.status, connectorStates);
        button.append(node("span", "", connector.name), status);
        list.append(button);
      }
      if (!station.connectors.length) list.append(node("p", "empty", "该站点暂无枪口。"));
      section.append(list);
      return section;
    });
    const empty = state.stations ? "暂无演示枪口。"
      : state.action ? "正在加载枪口…" : "暂时无法获取枪口，可刷新重试。";
    connectorList.replaceChildren(...(stations.length ? stations : [node("p", "empty", empty)]));
    if (activeId) {
      [...connectorList.querySelectorAll("button")].find((button) => button.dataset.connector === activeId)?.focus();
    }
  }
  connectorList.querySelectorAll("button").forEach((button) => {
    button.disabled = Boolean(state.action);
  });
  const unresolved = state.stations && state.selected !== null && !chosenConnector();
  setText(byId("connector-context"), unresolved ? "扫码枪口未找到" : "");
}

function renderQuote() {
  let quoteDetail = "选择演示身份后查看";
  let hint = "";
  const connector = chosenConnector();
  const free = state.quote?.mode === "free" && state.quote?.payableFen === 0;
  const active = ongoingOrder();
  byId("quote-area").hidden = Boolean(active);
  if (!connector) {
    quoteDetail = "请选择一个枪口";
  } else if (state.signedIn) {
    quoteDetail = state.quoteIssue || (state.quote ? (free ? "演示免费" : "报价与演示规则不符") : "正在查询应收");
  }
  if (state.stations && !state.stationsReady) {
    hint = "暂时无法核对枪口状态，请刷新。";
  } else if (connector && connector.status !== "available") {
    hint = connector.status === "busy" ? "枪口使用中，请选择其他枪口。" : "枪口暂不可用，请选择其他枪口。";
  } else if (state.signedIn && !state.ordersReady && !state.action) {
    hint = "暂时无法核对订单，请刷新。";
  }
  setText(byId("quote-amount"), money(state.quote?.payableFen));
  setText(byId("quote-detail"), quoteDetail);
  setText(byId("start-hint"), hint);
  startButton.disabled = Boolean(state.action) || !state.ordersReady || !state.stationsReady
    || !free || connector?.status !== "available" || Boolean(active);
  setText(startButton, state.action === "start" ? "正在提交…" : "模拟启动");
}

function renderCurrentOrder() {
  const order = displayedOrder();
  document.querySelector(".page-layout").dataset.live = String(Boolean(ongoingOrder()));
  currentOrder.dataset.orderId = order?.id || "";
  currentOrder.dataset.orderStatus = order?.status || "";
  const status = byId("order-status");
  const empty = byId("order-empty");
  status.hidden = !order;
  byId("order-content").hidden = !order;
  empty.hidden = Boolean(order);
  if (!order) {
    const message = state.signedIn && !state.ordersReady
      ? "暂时无法核对订单。"
      : "有进行中的订单时会显示在这里。";
    setText(empty, message);
    return;
  }
  label(status, settlementPending(order) ? "settlement_pending" : order.status, orderStates);
  setText(byId("order-connector"), connectorName(order.connectorId));
  setText(byId("order-energy"), energy(order));
  byId("order-energy-hint").hidden = order.energyWh !== null || !liveStatuses.has(order.status);
  setText(byId("order-payable"), money(order.payableFen));
  setText(byId("order-message"), order.connectorReleasePending
    ? "拔枪后，枪口才会恢复可用。" : orderMessages[order.status] || "");
  stopButton.hidden = order.status !== "charging";
  stopButton.disabled = Boolean(state.action);
  setText(stopButton, state.action === "stop" ? "正在提交…" : "模拟结束");
}

function renderHistory() {
  const orders = state.orders || [];
  const empty = !state.signedIn ? "选择演示身份后查看。"
    : state.ordersReady ? "暂无订单。" : "暂时无法获取订单，可刷新重试。";
  const signature = JSON.stringify([orders, empty, orders.map((order) => connectorName(order.connectorId))]);
  if (signature === historySignature) return;
  historySignature = signature;
  const expanded = new Set([...historyList.querySelectorAll("details[open]")].map((item) => item.dataset.orderId));
  const items = orders.map((order) => {
    const item = node("details", "history-item");
    item.dataset.orderId = order.id;
    item.dataset.orderStatus = order.status;
    item.open = expanded.has(order.id);
    const summary = node("summary");
    const headline = node("span", "history-summary");
    const status = node("span", "status");
    label(status, settlementPending(order) ? "settlement_pending" : order.status, orderStates);
    headline.append(node("span", "", connectorName(order.connectorId)), status);
    summary.append(headline);
    const fields = node("dl", "history-details");
    for (const [title, value] of [
      ["时间", timestamp(order.createdAt)],
      ["订单号", order.id],
      ["充电量", energy(order)],
      ["应收", money(order.payableFen)],
    ]) {
      fields.append(node("dt", "", title), node("dd", "", value));
    }
    item.append(summary, fields);
    if (liveStatuses.has(order.status)) {
      const button = node("button", "button secondary", "查看进度");
      button.type = "button";
      button.dataset.focusOrder = order.id;
      item.append(button);
    }
    return item;
  });
  historyList.replaceChildren(...(items.length ? items : [node("p", "empty", empty)]));
}

function render() {
  setText(byId("identity-current"), personaNames[state.persona] || (state.signedIn ? "已进入演示" : "请选择"));
  for (const button of identityButtons) {
    button.disabled = Boolean(state.action);
    button.setAttribute("aria-pressed", String(button.dataset.persona === state.persona));
  }
  refreshButton.disabled = Boolean(state.action);
  renderConnectors();
  renderQuote();
  renderCurrentOrder();
  renderHistory();
}

async function refreshSnapshot() {
  const [stations, orders] = await Promise.allSettled([api("/api/stations"), api("/api/orders")]);
  state.stationsReady = stations.status === "fulfilled";
  if (stations.status === "fulfilled") {
    state.stations = stations.value.stations;
    if (state.selected === null) {
      const connectors = allConnectors();
      state.selected = (connectors.find((connector) => connector.status === "available") || connectors[0])?.id ?? null;
    }
  }

  if (orders.status === "fulfilled") {
    if (!state.signedIn) {
      state.signedIn = true;
      state.persona = sessionValue(driverPersonaStorage);
      identity.open = false;
    }
    state.orders = [...orders.value.orders].sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt));
    state.focusedOrderId ||= state.orders.find(settlementPending)?.id ?? null;
    state.ordersReady = true;
  } else if ([401, 403].includes(orders.reason.status)) {
    resetSession();
  } else {
    state.ordersReady = false;
    throw orders.reason;
  }

  if (stations.status === "rejected") throw stations.reason;
  await refreshQuote();
}

async function refreshQuote() {
  state.quote = null;
  state.quoteIssue = "";
  if (!state.signedIn || !chosenConnector()) return;
  try {
    const connectorId = new URLSearchParams({ connectorId: state.selected });
    state.quote = await api(`/api/quote?${connectorId}`);
    if (Object.hasOwn(personaNames, state.quote.persona)) {
      state.persona = state.quote.persona;
      sessionValue(driverPersonaStorage, state.persona);
    }
  } catch (error) {
    if ([401, 403].includes(error.status)) resetSession();
    else state.quoteIssue = error.message;
  }
}

async function run(action, work) {
  if (state.action) return;
  state.action = action;
  announce("");
  render();
  try {
    await work();
  } catch (error) {
    if ([401, 403].includes(error.status)) resetSession();
    announce(error.message, "error");
  } finally {
    state.action = "";
    render();
  }
}

function selectPersona(persona) {
  if (persona === state.persona && state.signedIn) {
    identity.open = false;
    return;
  }
  void run("identity", async () => {
    await api("/api/demo/session", { body: { persona } });
    resetSession();
    state.persona = persona;
    state.signedIn = true;
    sessionValue(driverPersonaStorage, persona);
    identity.open = false;
    await refreshSnapshot();
  });
}

function selectConnector(connectorId) {
  if (state.action || connectorId === state.selected) return;
  state.selected = connectorId;
  state.quote = null;
  state.quoteIssue = "";
  const url = new URL(location.href);
  url.searchParams.set("connector", connectorId);
  history.replaceState(null, "", url);
  void run("quote", refreshQuote);
}

function upsertOrder(order) {
  state.orders = [order, ...(state.orders || []).filter((item) => item.id !== order.id)];
}

async function submitOrder(action, target) {
  const attemptKey = JSON.stringify(["campus-ev-order-action", state.persona, action, target]);
  const previous = JSON.parse(sessionValue(attemptKey) || "null");
  const orderIds = action === "start"
    ? state.orders.filter((order) => order.connectorId === target).map((order) => order.id)
    : [];
  // Reuse the key while a retry may be replaying a lost response.
  const alreadyVisible = previous && orderIds.some((id) => !previous.orderIds.includes(id));
  const attempt = previous && !alreadyVisible ? previous : { key: crypto.randomUUID(), orderIds };
  sessionValue(attemptKey, JSON.stringify(attempt));
  let order;
  try {
    order = action === "start"
      ? await api("/api/orders", { body: { connectorId: target }, key: attempt.key })
      : await api(`${orderIdPath(target)}/stop`, { body: {}, key: attempt.key });
  } catch (error) {
    const unknownOutcome = error.status === 0 || error.status >= 500;
    if (!unknownOutcome) sessionValue(attemptKey, null);
    await refreshSnapshot().catch(() => {});
    if (unknownOutcome) {
      throw new Error("提交结果暂未确认，请查看订单。重试同一操作会沿用原请求。");
    }
    throw error;
  }
  sessionValue(attemptKey, null);
  upsertOrder(order);
  state.focusedOrderId = order.id;
  try {
    await refreshSnapshot();
  } catch (error) {
    announce(`订单已更新。刷新枪口与订单时遇到问题。 ${error.message}`, "error");
  }
}

function confirmAction(action) {
  if (state.action || dialog.open) return;
  const order = ongoingOrder();
  const isStart = action === "start";
  if (isStart ? startButton.disabled : order?.status !== "charging") return;
  const target = isStart ? state.selected : order.id;
  const name = connectorName(isStart ? target : order.connectorId);
  const description = isStart
    ? `${name} · 本次应收 ${money(state.quote.payableFen)}。`
    : `${name} · 提交后由模拟设备确认结束。`;
  setText(byId("confirm-title"), isStart ? "确认模拟启动？" : "确认模拟结束？");
  setText(byId("confirm-description"), description);
  byId("confirm-start").hidden = !isStart;
  byId("confirm-stop").hidden = isStart;
  pendingConfirmation = { action, target };
  dialog.returnValue = "";
  dialog.showModal();
}

for (const button of identityButtons) {
  button.addEventListener("click", () => selectPersona(button.dataset.persona));
}
connectorList.addEventListener("click", (event) => {
  const button = event.target.closest("[data-connector]");
  if (button) selectConnector(button.dataset.connector);
});
historyList.addEventListener("click", (event) => {
  const button = event.target.closest("[data-focus-order]");
  if (!button) return;
  state.focusedOrderId = button.dataset.focusOrder;
  renderCurrentOrder();
  currentOrder.scrollIntoView({ block: "nearest" });
});
refreshButton.addEventListener("click", () => void run("refresh", refreshSnapshot));
startButton.addEventListener("click", () => confirmAction("start"));
stopButton.addEventListener("click", () => confirmAction("stop"));
dialog.addEventListener("close", () => {
  const pending = pendingConfirmation;
  pendingConfirmation = null;
  if (!pending || pending.action !== dialog.returnValue) return;
  void run(pending.action, () => submitOrder(pending.action, pending.target)).then(() => {
    const notice = byId("notice");
    if (!notice.hidden) notice.scrollIntoView({ block: "nearest" });
    else byId("order-title").focus();
  });
});

async function pollOrder() {
  const displayed = displayedOrder();
  const current = ongoingOrder()
    || (displayed && settlementPending(displayed) ? displayed : state.orders?.find(settlementPending));
  if (document.hidden || !current || state.action || dialog.open || polling) return;
  // Poll without disabling controls or interrupting a choice already in progress.
  polling = true;
  try {
    const updated = await api(orderIdPath(current.id));
    if (state.action || dialog.open || !state.orders?.includes(current)) return;
    upsertOrder(updated);
    if (!liveStatuses.has(updated.status) && (liveStatuses.has(current.status) || settlementPending(current))) {
      state.focusedOrderId = updated.id;
    }
    renderCurrentOrder();
    if (updated.status !== current.status || updated.settlementStatus !== current.settlementStatus) {
      renderHistory();
      if (!liveStatuses.has(updated.status)) void run("refresh", refreshSnapshot);
    }
  } catch (error) {
    if (state.action || dialog.open || !state.orders?.includes(current)) return;
    if (error.status === 404) {
      void run("refresh", refreshSnapshot);
      return;
    }
    if ([401, 403].includes(error.status)) resetSession();
    announce(error.message, "error");
    render();
  } finally {
    polling = false;
  }
}

void run("refresh", refreshSnapshot);
setInterval(() => void pollOrder(), 2500);
