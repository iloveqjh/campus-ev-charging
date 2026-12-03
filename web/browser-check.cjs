const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { existsSync } = require('node:fs');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');
const { parseArgs } = require('node:util');

const project = path.resolve(__dirname, '..');
const timeoutMs = 12_000;

async function until(check, description) {
  const deadline = Date.now() + timeoutMs;
  let lastError;
  do {
    try {
      const value = await check();
      if (value) return value;
    } catch (error) {
      lastError = error;
    }
    await delay(125);
  } while (Date.now() < deadline);
  throw new Error(`等待超时：${description}`, { cause: lastError });
}

function launch(command, args) {
  const child = spawn(command, args, { cwd: project, windowsHide: true });
  let output = '';
  let launchError;
  const append = (chunk) => { output = (output + chunk.toString()).slice(-3500); };
  child.stdout.on('data', append);
  child.stderr.on('data', append);
  child.once('error', (error) => { launchError = error; });
  const closed = new Promise((resolve) => child.once('close', resolve));
  return {
    check() {
      if (launchError) throw launchError;
      if (child.exitCode !== null) throw new Error(`${command} 已退出。\n${output}`);
    },
    output: () => output,
    async close(graceful = false) {
      if (graceful) await Promise.race([closed, delay(1500)]);
      if (child.exitCode === null && child.signalCode === null) child.kill();
      await Promise.race([closed, delay(3000)]);
    },
  };
}

async function fetchStations(baseUrl) {
  const response = await fetch(`${baseUrl}/api/stations`, { signal: AbortSignal.timeout(900) });
  if (!response.ok) throw new Error(`枪口接口返回 HTTP ${response.status}`);
  const { stations } = await response.json();
  assert(Array.isArray(stations), '枪口接口应返回站点列表');
  return stations.flatMap((station) => station.connectors);
}

class Browser {
  constructor(socket) {
    this.socket = socket;
    this.counter = 0;
    this.pending = new Map();
    this.tabs = new Map();
    socket.addEventListener('message', ({ data }) => this.receive(JSON.parse(data)));
    socket.addEventListener('close', () => {
      for (const { reject } of this.pending.values()) reject(new Error('Edge 调试连接已关闭'));
    });
  }

  static async connect(url) {
    const socket = new WebSocket(url);
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        socket.close();
        reject(new Error('连接 Edge 调试端口超时'));
      }, 5000);
      socket.addEventListener('open', () => { clearTimeout(timer); resolve(); }, { once: true });
      socket.addEventListener('error', () => {
        clearTimeout(timer);
        reject(new Error('无法连接 Edge 调试端口'));
      }, { once: true });
    });
    return new Browser(socket);
  }

  receive(message) {
    if (!message.id) {
      this.tabs.get(message.sessionId)?.receive(message);
      return;
    }
    const pending = this.pending.get(message.id);
    if (!pending) return;
    if (message.error) pending.reject(new Error(message.error.message));
    else pending.resolve(message.result);
  }

  send(method, params = {}, sessionId) {
    const id = ++this.counter;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Edge 命令超时：${method}`)), 6000);
      this.pending.set(id, { resolve, reject, timer });
      this.socket.send(JSON.stringify({ id, method, params, sessionId }));
    }).finally(() => {
      clearTimeout(this.pending.get(id)?.timer);
      this.pending.delete(id);
    });
  }

  async tab(width, height, mobile = false) {
    const { targetId } = await this.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await this.send('Target.attachToTarget', { targetId, flatten: true });
    const tab = new Tab(this, sessionId);
    this.tabs.set(sessionId, tab);
    await Promise.all([
      tab.send('Page.enable'),
      tab.send('Runtime.enable'),
      tab.send('Network.enable'),
      tab.send('Emulation.setDeviceMetricsOverride', { width, height, mobile, deviceScaleFactor: 1 }),
    ]);
    return tab;
  }

  async close() {
    try {
      await this.send('Browser.close');
    } catch {
      // Edge may close the socket before it replies to the closing command.
    } finally {
      this.socket.close();
    }
  }
}

class Tab {
  constructor(browser, sessionId) {
    this.browser = browser;
    this.sessionId = sessionId;
    this.requests = [];
    this.exceptionMessages = [];
    this.loaded = 0;
  }

  receive({ method, params }) {
    if (method === 'Page.loadEventFired') this.loaded += 1;
    if (method === 'Network.requestWillBeSent') this.requests.push(params.request);
    if (method === 'Runtime.exceptionThrown') {
      this.exceptionMessages.push(params.exceptionDetails.exception?.description || params.exceptionDetails.text);
    }
  }

  send(method, params) {
    return this.browser.send(method, params, this.sessionId);
  }

  async navigate(url) {
    const before = this.loaded;
    const { errorText } = await this.send('Page.navigate', { url });
    assert(!errorText, `Edge 打开 ${url} 失败：${errorText}`);
    await until(() => this.loaded > before, `页面载入 ${url}`);
  }

  async reload() {
    const before = this.loaded;
    await this.send('Page.reload', { ignoreCache: true });
    await until(() => this.loaded > before, '驾驶人页面刷新');
  }

  async evaluate(fn, ...args) {
    const expression = `(${fn.toString()})(...${JSON.stringify(args)})`;
    const { result, exceptionDetails } = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
    return result.value;
  }

  waitFor(fn, description, ...args) {
    return until(() => this.evaluate(fn, ...args), description);
  }

  async click(selector) {
    await this.send('Page.bringToFront');
    const point = await this.waitFor((query) => {
      const element = document.querySelector(query);
      if (!element || element.matches(':disabled,[aria-disabled="true"]') || !element.getClientRects().length) return null;
      element.scrollIntoView({ block: 'center', inline: 'nearest' });
      const { left, top, width, height } = element.getBoundingClientRect();
      const x = left + width / 2;
      const y = top + height / 2;
      return element.contains(document.elementFromPoint(x, y)) ? { x, y } : null;
    }, `可点击的 ${selector}`, selector);
    const mouse = { ...point, button: 'left', clickCount: 1 };
    await this.send('Input.dispatchMouseEvent', { ...mouse, type: 'mousePressed' });
    await this.send('Input.dispatchMouseEvent', { ...mouse, type: 'mouseReleased' });
  }

  async triggerTwice(selector) {
    await this.waitFor((query) => {
      const button = document.querySelector(query);
      return button && !button.disabled && button.getClientRects().length;
    }, `可确认的 ${selector}`, selector);
    await this.evaluate((query) => {
      const button = document.querySelector(query);
      button.click();
      button.click();
    }, selector);
  }

  api(relativeUrl) {
    return this.evaluate(async (url) => {
      const response = await fetch(url, { cache: 'no-store' });
      return { status: response.status, data: await response.json() };
    }, relativeUrl);
  }

  assertOneMutation(pathname) {
    const requests = this.requests.filter((request) => request.method === 'POST' && new URL(request.url).pathname === pathname);
    assert.equal(requests.length, 1, `${pathname} 重复触发只应发送一个请求`);
    const key = Object.entries(requests[0].headers).find(([name]) => name.toLowerCase() === 'idempotency-key');
    assert(key?.[1]?.trim(), `${pathname} 应发送幂等键`);
  }

  async assertFits(width) {
    const sizes = await this.evaluate(() => ({
      viewport: window.innerWidth,
      content: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
    }));
    assert.equal(sizes.viewport, width, '页面应使用设定的测试视口宽度');
    assert(sizes.content <= width + 1, `页面出现横向溢出：${sizes.content}px / ${width}px`);
  }
}

function edgePath(override) {
  const windowsLocations = [process.env['PROGRAMFILES(X86)'], process.env.ProgramFiles, process.env.LOCALAPPDATA]
    .filter(Boolean)
    .map((directory) => path.join(directory, 'Microsoft', 'Edge', 'Application', 'msedge.exe'));
  return override || process.env.EDGE_PATH || windowsLocations.find(existsSync)
    || (process.platform === 'win32' ? 'msedge' : 'microsoft-edge');
}

async function assertConnector(tab, connectorId, label) {
  await tab.waitFor((id, status) => Array.from(document.querySelectorAll('[data-connector]')).some((button) => (
    button.dataset.connector === id && button.getAttribute('aria-pressed') === 'true' && button.textContent.includes(status)
  )), `扫码选中${label}枪口 ${connectorId}`, connectorId, label);
}

async function checkFlow(browser, baseUrl, connectors, capture) {
  const available = connectors.find(({ status }) => status === 'available');
  const offline = connectors.find(({ status }) => status === 'offline');
  assert(available && offline, '演示站点需要至少一支可用枪和一支离线枪');
  const driver = await browser.tab(390, 844, true);
  await driver.navigate(`${baseUrl}/?connector=${encodeURIComponent(available.id)}`);
  await assertConnector(driver, available.id, '可用');
  await driver.click('[data-persona="campus"]');
  await driver.waitFor(() => document.querySelector('#quote-amount')?.textContent.includes('0.00'), '驾驶人看到免费报价');
  await driver.waitFor(() => document.querySelector('#history-list')?.textContent.includes('暂无订单'), '首访订单为空');
  await driver.assertFits(390);
  const quote = await driver.api(`/api/quote?connectorId=${encodeURIComponent(available.id)}`);
  assert.equal(quote.status, 200);
  assert.equal(quote.data.connectorId, available.id);
  assert.equal(quote.data.persona, 'campus');
  assert.equal(quote.data.mode, 'free');
  assert.equal(quote.data.payableFen, 0);
  const before = await driver.api('/api/orders');
  assert.equal(before.status, 200);
  assert.deepEqual(before.data.orders, [], '浏览器自检只在空的隔离演示库上创建订单');
  assert([401, 403].includes((await driver.api('/api/admin/overview')).status), '驾驶人身份不可读取运营概览');
  assert([401, 403].includes((await driver.api('/api/admin/tariff-preview')).status), '费率试算仅运营可读取');
  await capture?.(driver, 'driver-quote.png');
  console.log('通过：390px 枪口扫码、身份选择与免费报价');

  await driver.click('#start-button');
  await driver.triggerTwice('#confirm-start');
  const orderId = await driver.waitFor(() => {
    const order = document.querySelector('#current-order[data-order-status="charging"]');
    return order?.textContent.includes('充电中') && order.dataset.orderId;
  }, '当前订单进入充电中');
  const orderPath = `/api/orders/${encodeURIComponent(orderId)}`;
  const charging = await driver.api(orderPath);
  assert.equal(charging.status, 200);
  assert.equal(charging.data.energyWh, null, '未回传的计量应由接口标为 null');
  await driver.waitFor(() => document.querySelector('#order-energy')?.textContent.includes('待回传'), '充电中提示电量待回传');
  await assertConnector(driver, available.id, '使用中');
  await driver.waitFor(() => document.querySelector('#start-button')?.disabled, '使用中的枪口不会再次启动');
  driver.assertOneMutation('/api/orders');
  await driver.reload();
  await driver.waitFor((id) => {
    const order = document.querySelector('#current-order[data-order-status="charging"]');
    return order?.dataset.orderId === id && order.textContent.includes('充电中');
  }, '刷新恢复同一笔充电订单', orderId);
  console.log('通过：模拟启动、重复确认防重及刷新恢复');

  const admin = await browser.tab(1366, 900);
  await admin.navigate(`${baseUrl}/admin`);
  await admin.click('#start-session');
  await admin.waitFor((id) => {
    const row = Array.from(document.querySelectorAll('#record-content tr[data-connector-id]')).find((item) => item.dataset.connectorId === id);
    return /使用中|占用/.test(row?.textContent || '');
  }, '运营台显示占用枪口', available.id);
  await admin.click('[data-view="orders"]');
  const adminRow = `#record-content tr[data-order-id=${JSON.stringify(orderId)}]`;
  await admin.waitFor((selector) => {
    const row = document.querySelector(selector);
    return row?.textContent.includes('充电中') && row.textContent.includes('待回传');
  }, '运营台显示充电中且电量待回传', adminRow);
  await admin.assertFits(1366);

  await driver.click('#stop-button');
  await driver.triggerTwice('#confirm-stop');
  const historySelector = `#history-list [data-order-id=${JSON.stringify(orderId)}][data-order-status="completed"]`;
  await driver.waitFor((selector) => document.querySelector(selector)?.textContent.includes('已结束'), '历史订单显示已结束', historySelector);
  driver.assertOneMutation(`${orderPath}/stop`);
  const completed = await driver.api(orderPath);
  assert.equal(completed.status, 200, '运营与驾驶人演示会话可在同一个 Edge 浏览器内共存');
  assert.equal(completed.data.status, 'completed');
  assert.equal(completed.data.connectorId, available.id);
  assert.equal(completed.data.payableFen, 0);
  assert.equal(completed.data.energyWh, 2400, '完成订单应包含默认模拟器回传的 2400 Wh');
  await driver.waitFor(() => document.querySelector('#order-energy')?.textContent.includes('2.400 kWh'), '结束后驾驶人看到已回传电量');
  await driver.click(`${historySelector} summary`);
  await driver.waitFor((selector, id, wattHours) => {
    const details = document.querySelector(selector);
    return details?.open && details.textContent.includes(id) && details.textContent.includes(`${(wattHours / 1000).toFixed(3)} kWh`);
  }, '展开后可查看服务生成的订单编号及电量', historySelector, orderId, completed.data.energyWh);
  await capture?.(driver, 'driver-receipt.png');
  console.log('通过：模拟结束、重复确认防重及持久化订单');

  await admin.click('#refresh');
  await admin.waitFor((selector) => {
    const row = document.querySelector(selector);
    return row?.textContent.includes('已完成') && Array.from(row.cells).some((cell) => /^2,?400$/.test(cell.textContent.trim()));
  }, '运营台刷新完成订单与回传电量', adminRow);
  const overview = await admin.api('/api/admin/overview');
  assert.equal(overview.status, 200);
  assert.notEqual(overview.data.demoDeviceReplay, true);
  assert.equal(await admin.evaluate(() => document.querySelector('[data-replay-action]') !== null), false);
  const adminOrder = overview.data.orders.find(({ id }) => id === orderId);
  assert.equal(adminOrder?.status, 'completed');
  assert.equal(adminOrder?.payableFen, 0);
  assert.equal(adminOrder?.energyWh, 2400);
  await capture?.(admin, 'operator-orders.png');
  // Exercise the presentation of a valid zero reading without writing another order.
  const zeroReading = { ...completed.data, energyWh: 0 };
  assert.equal(await driver.evaluate((order) => energy(order), zeroReading), '0.000 kWh');
  const zeroCell = await admin.evaluate((order) => {
    const columns = orderColumns([order]);
    const index = columns.findIndex((column) => column.label === '电量 (Wh)');
    const table = tableFor([order], columns, 'orderId', '');
    return table.querySelector('tbody tr').cells[index].textContent;
  }, zeroReading);
  assert.equal(zeroCell, '0', '运营端应显示已回传的有效 0 Wh');
  const orderEvents = overview.data.events.filter((event) => event.orderId === orderId);
  assert(orderEvents.length >= 2, '运营接口应有可按订单追溯的设备事件');
  await admin.click('[data-view="events"]');
  await admin.waitFor((selector, count) => document.querySelectorAll(selector).length === count, '运营台显示真实订单事件', adminRow, orderEvents.length);
  await admin.click('[data-view="exceptions"]');
  await admin.waitFor((id) => Array.from(document.querySelectorAll('#record-content tr[data-connector-id]'))
    .some((row) => row.dataset.connectorId === id && row.textContent.includes('离线')), '运营台异常列表显示离线枪口', offline.id);
  console.log(`通过：1366px 运营台读取同一订单与 ${orderEvents.length} 条服务事件，驾驶人会话仍有效`);

  const tariffPath = '/api/admin/tariff-preview';
  const tariffRequests = () => admin.requests.filter((request) => new URL(request.url).pathname === tariffPath);
  assert.equal(tariffRequests().length, 0, '展开费率前无需读取试算接口');
  await admin.click('[data-view="pricing"]');
  await admin.waitFor(() => document.querySelector('[data-view="pricing"]')?.closest('details')?.open
    && document.querySelector('#pricing-content tr[data-persona="visitor"]'), '展开费率后读取试算结果');
  assert.equal(tariffRequests().length, 1, '首次展开应读取一次试算接口');
  const pricing = await admin.api(tariffPath);
  assert.equal(pricing.status, 200);
  assert.deepEqual(pricing.data.rows.map(({ persona }) => persona).sort(), ['campus', 'staff', 'visitor']);
  assert(typeof pricing.data.sample === 'string' && pricing.data.sample.trim(), '试算接口应包含样例说明');
  const tariffColumns = [['electricityFen', '电费 (元)'], ['serviceFen', '服务费 (元)'], ['totalFen', '试算合计 (元)']];
  const expectedPrices = pricing.data.rows.map((item) => {
    const cells = tariffColumns.map(([field, heading]) => {
      const fen = item[field];
      assert(Number.isSafeInteger(fen) && fen >= 0, `${field} 应为非负整数分`);
      return { heading, amount: (fen / 100).toFixed(2) };
    });
    return { persona: item.persona, cells };
  });
  await admin.waitFor((expected, sample) => {
    const panel = document.querySelector('#pricing-content');
    const headings = Array.from(panel.querySelectorAll('thead th'), (header) => header.textContent.trim());
    const hasSample = Array.from(panel.querySelectorAll('p')).some((paragraph) => paragraph.textContent === sample);
    return hasSample && expected.every(({ persona, cells }) => {
      const row = panel.querySelector(`tr[data-persona="${persona}"]`);
      return cells.every(({ heading, amount }) => row?.cells[headings.indexOf(heading)]?.textContent.trim() === amount);
    });
  }, '三种身份的分项费率、试算合计及样例说明与接口一致', expectedPrices, pricing.data.sample);
  await admin.waitFor(() => /应收仍为\s*0\s*元/.test(document.querySelector('#pricing-content')?.textContent || ''), '试算区明确演示订单仍免费');
  await admin.assertFits(1366);
  await admin.click('[data-view="pricing"]');
  await admin.waitFor((id) => {
    const details = document.querySelector('[data-view="pricing"]')?.closest('details');
    return details && !details.open && Array.from(document.querySelectorAll('#record-content tr[data-connector-id]'))
      .some((row) => row.dataset.connectorId === id && row.getClientRects().length);
  }, '收起试算后保留运营异常记录', offline.id);
  console.log('通过：运营费率试算与实际订单的零应收同时核对');

  await driver.navigate(`${baseUrl}/?connector=${encodeURIComponent(offline.id)}`);
  await assertConnector(driver, offline.id, '离线');
  await driver.waitFor(() => {
    const button = document.querySelector('#start-button');
    return !button || button.disabled || !button.getClientRects().length;
  }, '离线枪口禁止启动');
  await driver.waitFor((selector) => !!document.querySelector(selector), '再次导航后历史订单仍可见', historySelector);
  driver.assertOneMutation('/api/orders');
  console.log('通过：离线枪口禁止启动，切换入口后历史仍可恢复');

  await driver.send('Network.setBlockedURLs', { urls: [`${baseUrl}/api/stations`] });
  await driver.click('#refresh-button');
  await driver.waitFor(() => document.querySelector('#notice[data-kind="error"]')?.textContent.includes('无法连接本地服务'), '驾驶人页面显示服务读取失败');
  await driver.send('Network.setBlockedURLs', { urls: [] });
  await driver.click('#refresh-button');
  await assertConnector(driver, offline.id, '离线');
  await driver.waitFor(() => document.querySelector('#notice')?.hidden && !document.querySelector('#refresh-button')?.disabled, '恢复连通后错误消失');
  assert.deepEqual([...driver.exceptionMessages, ...admin.exceptionMessages], [], '页面脚本不应有未处理异常');
  console.log('通过：服务读取失败有提示，恢复连通后可重新读取');
}

async function checkDelayedFlow(browser, baseUrl, connectors, capture) {
  const available = connectors.find(({ status }) => status === 'available');
  assert(available, '验收需要一支可用的模拟枪');
  const driver = await browser.tab(390, 844, true);
  await driver.navigate(`${baseUrl}/?connector=${encodeURIComponent(available.id)}`);
  await driver.click('[data-persona="staff"]');
  await driver.click('#start-button');
  await driver.click('#confirm-start');
  const orderId = await driver.waitFor(() => {
    return document.querySelector('#current-order[data-order-status="starting"]')?.dataset.orderId;
  }, '请求启动后等待设备确认');
  const orderPath = `/api/orders/${encodeURIComponent(orderId)}`;
  const admin = await browser.tab(1366, 900);
  await admin.navigate(`${baseUrl}/admin`);
  await admin.click('#start-session');
  await admin.click('[data-view="orders"]');
  const row = `#record-content tr[data-order-id=${JSON.stringify(orderId)}]`;
  const refreshDriver = () => driver.click('#refresh-button');
  async function replay(action) {
    await admin.click(`${row} [data-replay-action=${JSON.stringify(action)}]`);
    await admin.waitFor(() => document.querySelector('#notice')?.textContent.includes('事件已记录'), `模拟事件 ${action} 已写入`);
  }

  await replay('start_confirmed');
  await refreshDriver();
  await driver.click('#stop-button');
  await driver.click('#confirm-stop');
  await driver.waitFor(() => document.querySelector('#current-order')?.dataset.orderStatus === 'stopping', '停止指令等待设备确认');
  await admin.click('#refresh');
  await replay('stop_confirmed');
  await refreshDriver();
  await driver.waitFor(() => document.querySelector('#order-status')?.textContent.includes('待出账')
    && document.querySelector('#order-energy')?.textContent === '待回传'
    && document.querySelector('#stop-button')?.hidden, '司机看到停充待出账且无重复结束按钮');
  await driver.reload();
  await driver.waitFor((id) => document.querySelector('#current-order')?.dataset.orderId === id
    && document.querySelector('#order-status')?.textContent.includes('待出账'), '重载后恢复待出账卡片', orderId);
  await admin.waitFor((selector) => document.querySelector(selector)?.textContent.includes('已停充 · 待出账'), '运营看到待出账', row);
  const pending = await driver.api(orderPath);
  assert.equal(pending.data.status, 'completed');
  assert.equal(pending.data.energyWh, null);
  assert.equal(pending.data.connectorReleasePending, true);
  await assertConnector(driver, available.id, '使用中');
  await capture?.(admin, 'operator-replay.png');

  await replay('final_meter');
  await refreshDriver();
  await driver.waitFor((id) => {
    const historyOrder = [...document.querySelectorAll('#history-list [data-order-id]')].find(item => item.dataset.orderId === id);
    return historyOrder?.textContent.includes('已结束') && historyOrder.textContent.includes('2.400 kWh');
  }, '驾驶人历史订单更新最终电量', orderId);
  await driver.waitFor(() => document.querySelector('#order-energy')?.textContent === '2.400 kWh'
    && document.querySelector('#order-message')?.textContent.includes('拔枪'), '原进度卡片随最后电量更新，继续提示枪口占用');
  await assertConnector(driver, available.id, '使用中');
  assert.equal((await driver.api(orderPath)).data.energyWh, 2400);

  await replay('connector_released');
  await refreshDriver();
  await assertConnector(driver, available.id, '可用');
  await driver.waitFor(() => document.querySelector('#start-button')?.disabled === false, '再次允许使用已释放枪口');
  await admin.click('[data-view="events"]');
  await admin.waitFor(() => {
    const text = document.querySelector('#record-content')?.textContent;
    return text?.includes('收到最终电量') && text.includes('枪口恢复可用');
  }, '运营台显示出账和拔枪事件');
  await driver.assertFits(390);
  await admin.assertFits(1366);
  assert.deepEqual([...driver.exceptionMessages, ...admin.exceptionMessages], [], '页面脚本不应有未处理异常');
  console.log('通过：运营网页逐步模拟启停、最终电量和拔枪，驾驶人同步显示并可重载恢复');
}

async function main() {
  const { values } = parseArgs({ options: {
    'base-url': { type: 'string' },
    'screenshots': { type: 'string' },
    delayed: { type: 'boolean' },
    disposable: { type: 'boolean' },
    edge: { type: 'string' },
    python: { type: 'string' },
  } });
  let capture;
  if (values.screenshots) {
    assert(!values['base-url'], '截图只能使用脚本自动创建的隔离演示库');
    const directory = path.resolve(values.screenshots);
    await fs.mkdir(directory, { recursive: true });
    capture = async (tab, name) => {
      await tab.evaluate(() => window.scrollTo(0, 0));
      const { data } = await tab.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false });
      await fs.writeFile(path.join(directory, name), Buffer.from(data, 'base64'));
    };
  }
  let baseUrl;
  if (values['base-url']) {
    const url = new URL(values['base-url']);
    assert(values.disposable && url.protocol === 'http:' && url.hostname === '127.0.0.1' && url.href === `${url.origin}/`,
      '外部实例需用 --base-url http://127.0.0.1:端口 --disposable 指定自行启动的隔离演示库');
    baseUrl = url.origin;
  }
  const temporaryRoot = await fs.realpath(os.tmpdir());
  const temporaryDirectory = await fs.mkdtemp(path.join(temporaryRoot, 'campus-ev-browser-'));
  let service;
  let edge;
  let browser;
  try {
    if (!baseUrl) {
      service = launch(values.python || 'python', [
        '-B', '-X', 'utf8', '-u', 'run.py', '--port', '0', '--db', path.join(temporaryDirectory, 'isolated.sqlite'),
        ...(values.delayed ? ['--demo-device', 'delayed'] : []),
      ]);
      baseUrl = await until(() => {
        service.check();
        return service.output().match(/http:\/\/127\.0\.0\.1:\d+\b/)?.[0];
      }, '读取隔离服务分配的回环端口');
    }
    const connectors = await until(() => {
      service?.check();
      return fetchStations(baseUrl);
    }, '隔离演示服务就绪');
    const profile = path.join(temporaryDirectory, 'edge-profile');
    edge = launch(edgePath(values.edge), [
      '--headless=new', '--disable-gpu', '--disable-extensions', '--no-first-run', '--no-default-browser-check',
      `--user-data-dir=${profile}`, '--remote-debugging-port=0', 'about:blank',
    ]);
    const debuggerUrl = await until(async () => {
      edge.check();
      const [port, endpoint] = (await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).trim().split(/\r?\n/);
      return port && endpoint && `ws://127.0.0.1:${port}${endpoint}`;
    }, 'Edge 无头调试端口就绪');
    browser = await Browser.connect(debuggerUrl);
    await (values.delayed ? checkDelayedFlow : checkFlow)(browser, baseUrl, connectors, capture);
  } catch (error) {
    if (service?.output()) console.error(service.output());
    if (!browser && edge?.output()) console.error(edge.output());
    throw error;
  } finally {
    await browser?.close();
    await Promise.all([edge?.close(Boolean(browser)), service?.close()]);
    const resolvedDirectory = await fs.realpath(temporaryDirectory);
    assert(path.dirname(resolvedDirectory) === temporaryRoot && path.basename(resolvedDirectory).startsWith('campus-ev-browser-'),
      '临时目录必须位于系统临时目录下');
    await fs.rm(resolvedDirectory, { recursive: true, force: true, maxRetries: 5, retryDelay: 150 });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
