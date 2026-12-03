# 校园新能源汽车充电

驾驶人可以选枪、查看报价、模拟启停和查询订单。运营工作台使用同一份数据查看枪口、订单、设备事件和费率试算。可使用独立网页，也可从校园自助打印小程序进入微信原生充电分包。

## 驾驶人与运营

| 驾驶人选枪与报价 | 驾驶人订单与用电量 |
| --- | --- |
| <img src="screenshots/driver-quote.png" width="300" alt="驾驶人选择校园身份和 A-01 演示枪，查看 0 元报价"> | <img src="screenshots/driver-receipt.png" width="300" alt="模拟充电已结束，账单为 2.400 kWh 和 0 元"> |

运营工作台能查看同一笔完成订单、计量和费用，也能回放停止确认、最终计量和枪口释放。以下截图由本机隔离演示库生成。

![运营工作台查看合成订单与计量结果](screenshots/operator-orders.png)

## 本地运行

在仓库根目录使用 Python 3.10 或更新版本。服务依赖 Python 标准库，数据保存在本机 SQLite。

```bash
python run.py
```

1. 打开[驾驶人网页](http://127.0.0.1:8765/?connector=A-01)，选一个演示身份，在 A-01 枪口查看报价并开始充电。
2. 打开[运营工作台](http://127.0.0.1:8765/admin)，进入演示会话，在「订单」查看刚生成的记录。
3. 在驾驶人网页结束充电，刷新运营工作台并对照电量和应收金额。浏览器使用同一个 SQLite 文件时，服务重启后仍可查到订单。

站点、枪口、驾驶人身份、电量和费率均为合成数据，演示订单应收 0 元。运营端「费率试算」可查看校园白名单、教职工和访客的分时计费示例。

### 回放设备事件

```bash
python run.py --demo-device delayed --port 8768
```

打开[驾驶人页](http://127.0.0.1:8768/?connector=A-01)和[运营工作台](http://127.0.0.1:8768/admin)。驾驶人提交启动后，由运营在订单行确认开始。驾驶人提交结束后，由运营确认停止，再模拟最终电量和枪口释放。刷新驾驶人页可查看当前状态和账单。

![运营工作台逐步模拟停止确认、最终计量与枪口释放](screenshots/operator-replay.png)

### 微信开发者工具联调

由[校园自助打印仓库](https://github.com/iloveqjh/campus-self-print)提供微信宿主及原生充电分包。用快捷脚本时，将两个仓库检出到同一级目录。

1. 启动独立的本机实例。

   ```bash
   python run.py --port 8767 --db .data/campus-ev-wechat.sqlite3
   ```

2. 在微信开发者工具导入打印仓库里的 `miniprogram` 目录，普通编译后从首页点「新能源充电」。也可用启动页 `campus-ev/pages/charge/index` 和参数 `connector=A-01` 直达演示枪口。
3. 在小程序完成演示订单，打开[微信联调运营工作台](http://127.0.0.1:8767/admin)核对。

Windows 可双击 [启动微信充电联调.cmd](启动微信充电联调.cmd)，脚本默认查找同级打印仓库的 `../campus-self-print/miniprogram`。若检出目录不同，可运行 `& ".\启动微信充电联调.cmd" -MiniRoot "D:\projects\campus-self-print\miniprogram"`。开发版或体验版配置离线演示时，可扫码 `ev:PREVIEW-01` 或点「用示例码」，用同一会话查看模拟结果。

### 设备与身份接入

校园部署模式具备身份交换、订单查询和设备事件适配边界。正式设备目录、厂商回执、启停控制和支付接入需要部署方实施。演示服务仅供本机使用。对公网开放接口时，使用独立的校园部署实例与 HTTPS 网关。

- [原生会话、环境变量及网关配置](server/README.md)
- [接口、订单状态及设备事件](CONTRACT.md)
- [分时费率、账单快照复算与计费试算](billing/README.md)
- [充电产品与开源实现调研](调研/校园充电产品与开源项目调研.md)

## 验证

```bash
python -B -m unittest discover -s server/tests -v
python -B -m unittest -v billing.test_billing
python -B checks/smoke.py -v
```

有 Node.js 22 或更新版本及支持 DevTools 的 Chromium 系浏览器时，可执行两种浏览器演示流程。脚本默认启动 Microsoft Edge，也可用 `--edge` 指定浏览器可执行文件。脚本会创建隔离的浏览器配置和演示库。要重拍图，可在命令末尾添加 `--screenshots screenshots`。

```bash
node web/browser-check.cjs
node web/browser-check.cjs --delayed
```

## 许可证

项目源码采用 [MIT 许可证](LICENSE)。
