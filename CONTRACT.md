# 校园新能源汽车充电 · 接口与设备事件

默认演示库使用合成站点、枪口、驾驶人身份、计量和费率。充电驾驶人页可以作为微信普通分包接入校园自助打印的小程序宿主。

## 本地演示

驾驶人演示页和运营工作台共用 Python 和 SQLite 实现的 HTTP 服务，监听回环地址。模拟器使用与厂商无关的设备命令和事件。所有演示订单应收 0 分，运营可以独立试算付费费率。

## 前后端约定

页面与 API 同源，驾驶人页在 `/`，运营页在 `/admin`。页面与静态资源在 `web/`。API 成功响应直接返回以下 JSON，错误响应形如 `{"error":{"code":"…","message":"中文原因"}}`。演示会话由 `POST /api/demo/session` 建立，JSON 字段 `persona` 取 `campus`、`staff`、`visitor`、`operator`。使用本地演示 HttpOnly cookie，驾驶人与运营可分别使用独立 cookie 以支持同一浏览器双页联调，每个角色只能访问各自接口。演示会话仅用于本机。

| 接口 | 本批约定 |
| --- | --- |
| GET /api/stations | `{"stations":[{"id","name","connectors":[{"id","name","status"}]}]}`。至少一支枪可用、一支离线。枪口 id 也是本地模拟扫码参数；页面支持 `/?connector=...`。 |
| GET /api/quote?connectorId=… | `{"connectorId","persona","payableFen":0,"mode":"free","ruleVersion"}`；身份由服务端会话获取。 |
| POST /api/orders | body `{"connectorId":"…"}`；请求头 `Idempotency-Key`；返回订单。 |
| GET /api/orders | `{"orders":[订单]}`，仅本人。 |
| GET /api/orders/{id} | 本人订单。 |
| POST /api/orders/{id}/stop | body `{}`；同样使用 `Idempotency-Key`；返回订单。 |
| GET /api/admin/overview | `{"stations":[与上同],"orders":[订单],"events":[{"kind","orderId","at"}]}`，仅运营演示角色。 |
| GET /api/admin/tariff-preview | 仅运营。由计费包 `billing.tariff_preview()` 对同一组带分界读数的合成用量分别试算三种身份，响应 `{"ruleVersion":"…","sample":"中文时段及演示用量说明","rows":[{"persona":"campus/staff/visitor","energyWh":整数,"electricityFen":整数,"serviceFen":整数,"totalFen":整数}]}`。运营端就近说明试算费率，订单仍免费。 |

订单至少有 `id,connectorId,status,energyWh,payableFen,createdAt,ruleVersion`。驾驶人可见状态为 `starting | charging | stopping | completed | failed | uncertain`，枪口状态为 `available | busy | offline | fault`。提交请求与设备确认在领域中独立记录，即时模拟器可以同步给出确认。收到最终计量前 API 的 `energyWh` 为 `null`，已回传的电量是整数 Wh（包括实测为零）。金额用整数分，时间用带时区的 ISO 字符串。分步流程及新增字段见下节。

两位教职工可以拥有相同的优惠资格，各自只能读取、操作属于自己的订单；同一浏览器的演示主体应可在服务以原数据库重启后继续工作。适配器给订单模块的成功回执指交易确已开始或结束。厂商若只返回“命令已受理”，后续适配应等待交易事件或权威状态查询结果再做这个映射。

## 独立确认停充、计量和枪口释放

模拟器覆盖即时启停结果和延迟设备回执。

| 观察 | API 表达与规则 |
| --- | --- |
| 命令已受理，设备结果未到 | 适配器 `send` 返回 `"submitted"`，订单保持 `starting` 或 `stopping`。超时或中断后按原指令核查，状态为 `uncertain`。 |
| 确认已停充，账单没到 | 订单进入 `completed`，`settlementStatus: "pending"`，`energyWh: null`。可以退出页面，之后在历史订单刷新。 |
| 最终电量已对上同一交易 | `settlementStatus: "final"`、`energyWh` 为整数。未停充时 `settlementStatus` 为 `null`。即时演示和旧版已完成订单仍直接显示最终电量。 |
| 仍占枪或已拔枪 | 结束后若仍占用，`connectorReleasePending` 为 `true`，同枪保持 `busy`。确认释放后可接下一单，旧账单仍可独立补齐。枪口当前能否启动以站点接口为准。 |

设备适配器把实际结果转换为 `Receipt`、`FinalMeter` 或 `ConnectorReleased`，交给 `Store.apply_device_event`。最终计量和枪口释放可以先于停止确认被保存。回放按事件和所属订单去重，旧订单释放事件不能释放新订单。旧即时适配器的带电量停机确认仍同时表示停充、最终计量和枪已释放；使用这种返回形式的适配器需有完整依据。厂商的普通停止应答若只说明指令被接受，继续等待物理停充证据。

厂家接入时需补齐实际设备目录与枪码、站桩枪状态、厂商交易映射、回调验签及查询补偿。厂商能否标识车辆断电、故障或桩端主动结束也要用真实样例核实，这一批回放覆盖用户主动停充。最终结算若没有可对照的分时电量或费率分界读数，现有计费模块会保留缺口。

## 计费模块与服务的对接

`billing/` 是独立 Python 包。公开 `billing.free_quote(persona)`，返回含 `persona,payableFen,mode,ruleVersion` 的新字典供后端拼入枪口、持久化快照。费率试算采用带版本的自包含价格快照，电费和服务费分列。跨时段缺少分界读数时标出证据缺口。[计费说明](billing/README.md)

## 小程序原生驾驶人端

宿主工程位于[校园自助打印仓库](https://github.com/iloveqjh/campus-self-print)的 `miniprogram` 目录。从首页进入 `/campus-ev/pages/charge/index`，运营工作台仍在浏览器。微信开发者工具联调地址为 `http://127.0.0.1:8767`，数据库为 `.data/campus-ev-wechat.sqlite3`。浏览器演示默认 8765。

- 原生驾驶人用充电服务签发的短期 Bearer 请求现有订单 API。校方模式可以使用受信服务端交换的校园身份，或通过微信登录识别访客。开发者工具的可选演示身份只在本机使用。[原生登录和网关](server/README.md)
- 演示身份到期和重新编译后，可凭本机保存的专用恢复凭据找回同一身份的订单。设备连接、允许启动、允许结束分别由站点响应的 `capabilities.deviceConnected`、`canStart`、`canStop` 表示。已登录的学校账号可查询空目录和本人历史。未接设备时，报价和启停返回 `device_unavailable`。
- 精确枪号示例为 `?connector=A-01`，小程序码场景值为 `c=A-01`。厂商码样本到达后再决定其映射。所有控制均须由驾驶人确认。当前业务流程支持免费充电，收费方案另行接入。

## 本机验证

启动入口为 `python run.py`，默认回环端口 8765，支持 `--port`、`--db`。通过本机 HTTP 验证查枪、查价、模拟启停、订单查询和运营复核。运行命令见[演示说明](README.md#验证)。
