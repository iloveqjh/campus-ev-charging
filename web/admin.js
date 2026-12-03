"use strict";

const stationStatuses = {
  available: "可用",
  busy: "占用",
  offline: "离线",
  fault: "故障",
};

const orderStatuses = {
  starting: "启动中",
  charging: "充电中",
  stopping: "结束中",
  completed: "已完成",
  settlement_pending: "已停充 · 待出账",
  failed: "失败",
  uncertain: "待确认",
};

const personas = { campus: "校内白名单", staff: "教职工", visitor: "校外人员" };
const eventLabels = {
  start_requested: "提交启动请求",
  start_confirmed: "设备确认启动",
  start_rejected: "设备拒绝启动",
  start_timed_out: "启动确认超时",
  start_dispatch_error: "启动命令发送失败",
  start_invalid_receipt: "启动回执无效",
  start_interrupted: "启动确认中断",
  stop_requested: "提交结束请求",
  stop_confirmed: "设备确认结束",
  stop_rejected: "设备拒绝结束",
  stop_timed_out: "结束确认超时",
  stop_dispatch_error: "结束命令发送失败",
  stop_invalid_receipt: "结束回执无效",
  stop_interrupted: "结束确认中断",
  final_meter_received: "收到最终电量",
  connector_released: "枪口恢复可用",
};
const replayActions = {
  start_confirmed: "确认开始充电",
  stop_confirmed: "确认停止充电",
  final_meter: "回传 2,400 Wh",
  connector_released: "模拟拔枪",
};
const orderInProgress = new Set(["starting", "charging", "stopping", "uncertain"]);
const connectorExceptions = new Set(["offline", "fault"]);
const orderExceptions = new Set(["failed", "uncertain"]);
const orderDisplayStatus = (item) => item.status === "completed" && item.settlementStatus === "pending"
  ? "settlement_pending" : item.status;

const views = {
  stations: { title: "站点与枪口", placeholder: "搜索站点或枪口", statuses: stationStatuses },
  orders: { title: "充电订单", placeholder: "搜索订单号或枪口", statuses: orderStatuses },
  events: { title: "设备事件", placeholder: "搜索事件或订单号" },
  exceptions: { title: "异常", placeholder: "搜索异常订单或枪口" },
};

const dateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});
const energyFormat = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });

const byId = (id) => document.getElementById(id);
const start = byId("start-session");
const refresh = byId("refresh");
const search = byId("search");
const statusFilter = byId("status-filter");
const dashboard = byId("dashboard");
const notice = byId("notice");
const content = byId("record-content");
const heading = byId("view-heading");
const pricingPanel = byId("pricing-panel");
const pricingContent = byId("pricing-content");
const navigation = Array.from(document.querySelectorAll("a[data-view]"));

let data = null;
let pending = false;
let replaying = false;
let tariff = null;
let tariffPending = false;
let tariffError = "";
let view = null;

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(path, body) {
  const options = { cache: "no-store", signal: AbortSignal.timeout(10000) };
  if (body) {
    options.method = "POST";
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const json = await response.json().catch(() => null);
  if (!response.ok) {
    throw new HttpError(response.status, json?.error?.message ?? `服务返回 ${response.status}。`);
  }
  return json;
}

function showNotice(message = "", tone = "") {
  notice.hidden = !message;
  notice.textContent = message;
  notice.dataset.tone = tone;
}

function updateBusy() {
  refresh.disabled = pending || replaying;
  start.disabled = pending;
  dashboard.setAttribute("aria-busy", String(pending || replaying));
  pricingContent.setAttribute("aria-busy", String(tariffPending));
  content.querySelectorAll("[data-replay-action]").forEach((button) => { button.disabled = pending || replaying; });
}

function reasonFor(error) {
  if (error.name === "TimeoutError") return "本机服务响应超时。";
  if (error instanceof TypeError) return "无法读取本机服务，请检查服务是否运行。";
  return error.message;
}

async function loadOverview(openSession = false) {
  if (pending || replaying) return false;
  pending = true;
  updateBusy();
  showNotice(openSession ? "正在开启运营演示…" : "正在读取运营数据…");

  try {
    if (openSession) await api("/api/demo/session", { persona: "operator" });
    const next = await api("/api/admin/overview");
    if (!next || ![next.stations, next.orders, next.events].every(Array.isArray)) {
      throw new Error("服务返回的运营数据格式不正确。");
    }
    const connectors = next.stations.flatMap((station) => station.connectors.map((connector) => ({
      ...connector,
      stationId: station.id,
      stationName: station.name,
    })));
    const connectorById = new Map(connectors.map((connector) => [connector.id, connector]));
    data = { ...next, connectors, connectorById };
    byId("session-card").hidden = true;
    byId("refresh-controls").hidden = false;
    byId("updated-at").textContent = `更新于 ${clock.format(new Date())}`;
    dashboard.hidden = false;
    renderMetrics();
    renderRecords();
    showNotice();
    if (openSession) heading.focus();
    if (pricingPanel.open) loadTariff(true);
    return true;
  } catch (error) {
    if (error.status === 401 || error.status === 403) {
      data = null;
      tariff = null;
      dashboard.hidden = true;
      byId("refresh-controls").hidden = true;
      byId("session-card").hidden = false;
      showNotice(openSession ? error.message : "", "error");
    } else {
      const reason = reasonFor(error);
      if (openSession) {
        byId("session-card").hidden = false;
        showNotice(`开启运营演示失败。${reason}`, "error");
      } else {
        byId("refresh-controls").hidden = false;
        showNotice(`刷新运营数据失败。${reason}${data ? "下方保留上次读取的记录。" : ""}`, "error");
      }
    }
    return false;
  } finally {
    pending = false;
    updateBusy();
  }
}

async function loadTariff(force = false) {
  if (!data || tariffPending || (tariff && !force && !tariffError)) return;
  tariffPending = true;
  tariffError = "";
  updateBusy();
  renderTariff();
  try {
    const next = await api("/api/admin/tariff-preview");
    if (!next || typeof next.ruleVersion !== "string" || typeof next.sample !== "string" || !Array.isArray(next.rows)) {
      throw new Error("服务返回的试算数据格式不正确。");
    }
    if (data) tariff = next;
  } catch (error) {
    tariffError = `费率试算读取失败。${reasonFor(error)}点「刷新数据」重试。`;
  } finally {
    tariffPending = false;
    updateBusy();
    renderTariff();
  }
}

function renderMetrics() {
  byId("available-count").textContent = data.connectors.filter((item) => item.status === "available").length;
  byId("active-count").textContent = data.orders.filter((item) => orderInProgress.has(item.status)).length;
  byId("down-count").textContent = data.connectors.filter((item) => connectorExceptions.has(item.status)).length;
  byId("exception-count").textContent = data.orders.filter((item) => orderExceptions.has(item.status)).length;
}

function create(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function statusTag(status, labels) {
  const tag = create("span", labels[status] ?? status, "status");
  tag.dataset.status = status;
  return tag;
}

function timeTag(value) {
  const timestamp = Date.parse(value);
  if (Number.isNaN(timestamp)) return value;
  const tag = create("time", dateTime.format(timestamp));
  tag.dateTime = value;
  tag.title = value;
  return tag;
}

function column(label, value, className = "") {
  return { label, value, className };
}

function tableFor(rows, columns, idField, emptyMessage, idFor = (item) => item.id) {
  if (!rows.length) return create("p", emptyMessage, "empty");
  const wrap = create("div", undefined, "table-wrap");
  const table = create("table");
  const header = table.createTHead().insertRow();
  for (const field of columns) {
    const cell = create("th", field.label, field.className);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const item of rows) {
    const row = body.insertRow();
    row.dataset[idField] = idFor(item) ?? "";
    for (const field of columns) {
      const cell = row.insertCell();
      const value = field.value(item);
      cell.className = field.className;
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  wrap.append(table);
  return wrap;
}

function connectorName(id) {
  return data.connectorById.get(id)?.name;
}

function connectorDescription(id) {
  const name = connectorName(id);
  return name ? `${name} · ${id}` : id;
}

function amount(fen) {
  return (fen / 100).toFixed(2);
}

function replayControls(order, pendingAction) {
  let actions = [];
  if (order.status === "starting" || (order.status === "uncertain" && pendingAction === "start_requested")) {
    actions = ["start_confirmed"];
  } else if (order.status === "stopping" || (order.status === "uncertain" && pendingAction === "stop_requested")) {
    actions = ["stop_confirmed"];
  } else if (order.status === "completed") {
    if (order.settlementStatus === "pending") actions.push("final_meter");
    if (order.connectorReleasePending) actions.push("connector_released");
  }
  if (!actions.length) return null;
  const controls = create("div", undefined, "replay-actions");
  for (const action of actions) {
    const button = create("button", replayActions[action]);
    button.type = "button";
    button.dataset.replayAction = action;
    button.disabled = pending || replaying;
    button.addEventListener("click", () => replayDeviceEvent(order.id, action));
    controls.append(button);
  }
  return controls;
}

async function replayDeviceEvent(orderId, event) {
  if (pending || replaying || data?.demoDeviceReplay !== true) return;
  replaying = true;
  updateBusy();
  showNotice("正在提交模拟设备事件…");
  try {
    const body = { orderId, event };
    if (event === "final_meter") body.energyWh = 2400;
    const result = await api("/api/admin/demo/device-event", body);
    replaying = false;
    if (await loadOverview()) {
      showNotice(result.applied ? "模拟设备事件已记录。" : "这笔订单已更新，请按当前状态操作。");
      [...content.querySelectorAll("tr[data-order-id]")].find((row) => row.dataset.orderId === orderId)
        ?.querySelector("[data-replay-action]")?.focus();
    }
  } catch (error) {
    showNotice(`提交模拟设备事件失败。${reasonFor(error)}`, "error");
  } finally {
    replaying = false;
    updateBusy();
  }
}

const connectorColumns = [
  column("站点", (item) => item.stationName),
  column("枪口", (item) => item.name),
  column("枪口编号", (item) => item.id, "code"),
  column("状态", (item) => statusTag(item.status, stationStatuses)),
];

function orderColumns(orders) {
  const columns = [
    column("订单号", (item) => item.id, "code"),
    column("枪口", (item) => connectorDescription(item.connectorId)),
    column("状态", (item) => statusTag(orderDisplayStatus(item), orderStatuses)),
    column("电量 (Wh)", (item) => {
      if (item.energyWh === null && (orderInProgress.has(item.status) || item.settlementStatus === "pending")) return "待回传";
      return Number.isSafeInteger(item.energyWh) ? energyFormat.format(item.energyWh) : "—";
    }, "number"),
    column("应收 (元)", (item) => amount(item.payableFen), "number"),
    column("创建时间", (item) => timeTag(item.createdAt)),
    column("规则版本", (item) => item.ruleVersion, "code"),
  ];
  if (orders.some((item) => item.persona)) {
    columns.splice(2, 0, column("身份", (item) => personas[item.persona] ?? item.persona));
  }
  if (data?.demoDeviceReplay === true) {
    const pendingActions = new Map();
    for (const item of data.events) {
      if ((item.kind === "start_requested" || item.kind === "stop_requested") && !pendingActions.has(item.orderId)) {
        pendingActions.set(item.orderId, item.kind);
      }
    }
    columns.push(column("模拟设备操作", (item) => replayControls(item, pendingActions.get(item.id))));
  }
  return columns;
}

function orderTable(orders, emptyMessage) {
  return tableFor(orders, orderColumns(orders), "orderId", emptyMessage);
}

function eventColumns(events) {
  const columns = [
    column("时间", (item) => timeTag(item.at)),
    column("事件", (item) => {
      const label = create("span", eventLabels[item.kind] ?? item.kind);
      label.title = item.kind;
      return label;
    }),
    column("订单号", (item) => item.orderId, "code"),
  ];
  if (events.some((item) => item.connectorId)) {
    columns.push(column("枪口", (item) => connectorDescription(item.connectorId)));
  }
  return columns;
}

const pricingColumns = [
  column("身份", (item) => personas[item.persona] ?? item.persona),
  column("电量 (Wh)", (item) => energyFormat.format(item.energyWh), "number"),
  column("电费 (元)", (item) => amount(item.electricityFen), "number"),
  column("服务费 (元)", (item) => amount(item.serviceFen), "number"),
  column("试算合计 (元)", (item) => amount(item.totalFen), "number"),
];

function renderTariff() {
  const context = create("div", undefined, "pricing-context");
  context.append(create("strong", "费率和电量均为模拟数据，演示订单应收仍为 0 元。"));
  pricingContent.replaceChildren(context);
  if (tariffPending) {
    context.append(create("p", "正在读取试算费率…"));
    return;
  }
  if (tariffError) {
    const error = create("p", tariffError);
    error.setAttribute("role", "status");
    context.append(error);
    return;
  }
  if (!tariff) return;
  const version = create("p", "试算规则版本 ");
  version.append(create("code", tariff.ruleVersion));
  context.append(create("p", tariff.sample), version);
  pricingContent.append(tableFor(tariff.rows, pricingColumns, "persona", "暂无费率试算记录。", (item) => item.persona));
}

function findMatches(rows, fields, statusFor = (item) => item.status) {
  const query = search.value.trim().toLowerCase();
  const status = statusFilter.hidden ? "" : statusFilter.value;
  return rows.filter((item) => (
    (!status || statusFor(item) === status) &&
    (!query || fields(item).some((field) => String(field ?? "").toLowerCase().includes(query)))
  ));
}

function renderRecords() {
  if (!data) return;
  const emptyMessage = search.value.trim() || (!statusFilter.hidden && statusFilter.value)
    ? "没有符合筛选条件的记录。"
    : null;
  const connectors = () => findMatches(data.connectors, (item) => [item.stationName, item.stationId, item.name, item.id]);
  const orders = () => findMatches(
    data.orders, (item) => [item.id, item.connectorId, connectorName(item.connectorId)], orderDisplayStatus,
  );
  let count;

  switch (view) {
    case "orders": {
      const filtered = orders();
      count = `${filtered.length} 笔订单`;
      content.replaceChildren(orderTable(filtered, emptyMessage ?? "暂无充电订单。"));
      break;
    }
    case "events": {
      const filtered = findMatches(data.events, (item) => [
        item.kind, eventLabels[item.kind], item.orderId, item.connectorId, connectorName(item.connectorId),
      ]);
      count = `${filtered.length} 条事件`;
      content.replaceChildren(tableFor(filtered, eventColumns(filtered), "orderId", emptyMessage ?? "暂无设备事件。", (item) => item.orderId));
      break;
    }
    case "exceptions": {
      const affectedConnectors = connectors().filter((item) => connectorExceptions.has(item.status));
      const affectedOrders = orders().filter((item) => orderExceptions.has(item.status));
      count = `${affectedConnectors.length} 支异常枪口 · ${affectedOrders.length} 笔异常订单`;
      const connectorGroup = create("section", undefined, "exception-group");
      connectorGroup.append(
        create("h3", "异常枪口"),
        tableFor(affectedConnectors, connectorColumns, "connectorId", emptyMessage ?? "暂无离线或故障枪口。"),
      );
      const orderGroup = create("section", undefined, "exception-group");
      orderGroup.append(
        create("h3", "异常订单"),
        orderTable(affectedOrders, emptyMessage ?? "暂无失败或待确认订单。"),
      );
      content.replaceChildren(connectorGroup, orderGroup);
      break;
    }
    default: {
      const filtered = connectors();
      count = `${new Set(filtered.map((item) => item.stationId)).size} 个站点 · ${filtered.length} 支枪口`;
      content.replaceChildren(tableFor(filtered, connectorColumns, "connectorId", emptyMessage ?? "暂无枪口记录。"));
    }
  }
  byId("record-count").textContent = count;
}

function syncView() {
  if (location.hash === "#workspace" && view) return;
  const fragment = location.hash.slice(1);
  const selected = Object.hasOwn(views, fragment) ? fragment : "stations";
  if (selected === view) return;
  view = selected;
  const settings = views[view];
  heading.textContent = settings.title;
  search.placeholder = settings.placeholder;
  search.value = "";
  statusFilter.replaceChildren(new Option("全部状态", ""));
  statusFilter.hidden = !settings.statuses;
  for (const [key, label] of Object.entries(settings.statuses ?? {})) {
    statusFilter.add(new Option(label, key));
  }
  for (const link of navigation) {
    if (link.dataset.view === view) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  renderRecords();
}

start.addEventListener("click", () => loadOverview(true));
refresh.addEventListener("click", () => loadOverview());
search.addEventListener("input", renderRecords);
statusFilter.addEventListener("change", renderRecords);
pricingPanel.addEventListener("toggle", () => {
  if (pricingPanel.open && !pending) loadTariff();
});
window.addEventListener("hashchange", syncView);
document.querySelectorAll(".metric, a[data-view]").forEach((link) => {
  link.addEventListener("click", (event) => {
    if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && !dashboard.hidden) {
      requestAnimationFrame(() => {
        syncView();
        heading.focus();
      });
    }
  });
});
syncView();
loadOverview();
