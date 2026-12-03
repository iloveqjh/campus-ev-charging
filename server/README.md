# 充电后端运行与小程序会话

后端通过 Python 3.10+ 标准库和本地 SQLite 运行。命令在充电仓库根目录执行，进程始终监听 `127.0.0.1`。同一份数据库由一个服务进程使用。

## 开发者工具和浏览器演示

默认 `EV_MODE=demo`。运行 `python run.py`，浏览器驾驶人页 `/` 和运营工作台 `/admin` 继续使用 `http://127.0.0.1:8765` 和各自的 HttpOnly Cookie。

微信开发者工具联调使用独立端口和 SQLite。请在充电仓库根目录运行下面的命令。

```powershell
python run.py --port 8767 --db .data/campus-ev-wechat.sqlite3
```

原生分包的开发配置使用 `http://127.0.0.1:8767`。复用此地址和数据库可继续查询或结束此前的演示订单。开发者工具如拦截本地 HTTP 请求，可在它的本地测试设置中跳过合法域名与 HTTPS 校验。

原生驾驶人先向 `POST /api/mini/demo-session` 提交 `{"persona":"staff"}`，身份可选 `campus`、`staff`、`visitor`。返回 `{"token":"…","persona":"staff","expiresIn":900,"resumeToken":"…"}`。驾驶人 Bearer 有效期 15 分钟，可在到期前向同一接口续期或切换身份。切换保留合成设备主体，每种身份有各自的示例订单，切回可查看原订单。无凭据的首次请求创建独立的合成主体。

客户端可在本地开发者工具环境保存演示 `resumeToken`。冷启动或驾驶人 Bearer 过期后，提交 `{"persona":"staff","resumeToken":"…"}` 恢复同一主体，省略旧 Bearer。每次成功都签发有效期 30 天的新恢复凭据。签名作用域限定在本机演示恢复，直接当作驾驶人 Bearer 会被拒绝。格式无效、篡改或过期的恢复凭据返回 `401 invalid_demo_resume`。学校模式和学校客户端的登录响应沿用三字段约定。

站点、报价、订单列表和详情沿用 `/api/stations`、`/api/quote?connectorId=…`、`/api/orders` 和 `/api/orders/{id}`。创建 `POST /api/orders` 和结束 `POST /api/orders/{id}/stop` 都使用 `Idempotency-Key`，以同一 key 重试同一操作。原生会话使用 `Authorization: Bearer <token>`。显式提供无效 Bearer 时返回 401。浏览器运营权限由独立运营 Cookie 建立。

## 本机分步设备模拟

使用 `--demo-device delayed` 启动独立演示。运营工作台在概览中取得 `demoDeviceReplay: true` 后显示回放控件。即时演示、校方模式与校方网关均不开放回放入口。

使用运营 Cookie 向 `POST /api/admin/demo/device-event` 提交订单号 `orderId` 与事件 `event`。合法事件为 `start_confirmed`、`stop_confirmed`、`final_meter`、`connector_released`。只有 `final_meter` 需要 `energyWh`，为 JavaScript 可精确表示的非负整数。响应 `{"applied":true}` 表示新增事件，`{"applied":false}` 表示已应用或已不适用。用同一订单回放即可验证重复不会再次写入。重启可保留未确认命令，并通过运营端继续确认。

未来适配真实设备时沿用 `server/device.py` 的事件语义。由厂商连接层建立本地订单号、命令号与厂商交易号的关系，核验来源、状态、关联与计量单位，随后写入领域事件。真实回调的协议、鉴权和主动查询待厂家确定。检查场景和现场接入顺序见[项目契约](../CONTRACT.md)及[项目入口](../README.md)。

## 学校后端桥接和微信登录

选择 `EV_MODE=school` 才开放下列身份接口。启动示例使用 PowerShell。

```powershell
$env:EV_MODE = 'school'
python run.py --port 8766 --db .data/campus-ev-school.sqlite3
```

两种模式默认使用不同数据库。已初始化的数据库绑定运行模式；旧版演示数据库沿用 demo。一旦学校身份接入，应保留学校数据库和备份，其中的签名密钥用于保持会话和主体映射。

| 会话入口 | 凭证和身份 |
| --- | --- |
| 私有 `POST /api/mini/host-session` | 校方后端从已认证的宿主用户取得稳定内部 `subject` 和经校验的 `persona`。使用仅在服务端保存的 `EV_HOST_BRIDGE_TOKEN`（随机生成，至少 32 个 Bearer 字符）作为 Authorization Bearer，请求体为 `{"subject":"example-student-id","persona":"campus"}`。 |
| 可选 `POST /api/mini/wechat-session` | 原生端调用 `wx.login` 后发送 `{"code":"…"}`。服务端配置同一小程序的 `EV_WECHAT_APP_ID` 和 `EV_WECHAT_APP_SECRET`，调用微信 `code2Session`。OpenID 映射到该 AppID 下的独立 `visitor` 主体。 [微信登录流程](https://developers.weixin.qq.com/miniprogram/dev/framework/open-ability/login.html) · [code2Session](https://developers.weixin.qq.com/miniprogram/dev/server/API/user-login/api_code2session) |

两种入口都返回 `token`、`persona` 和 `expiresIn`，有效期 900 秒。宿主接法是小程序从校方已登录 API 领取这份充电会话，校方后端在服务器内调用私有交换。校方后端应从自己的登录态和资格目录确定两项请求字段。桥接密钥和微信 AppSecret 由服务器的密钥注入机制提供，禁止写入小程序、代理配置或日志。校方后端每次续期重新读取资格，同一 `subject` 保持订单归属。不同学校账号和不同身份来源各有独立主体，微信登录和校方登录之间目前没有账号绑定。已经签发的会话在到期前继续生效。

微信登录 code 只用一次。服务在 SQLite 登记摘要再请求微信，重复或超时后让小程序重新 `wx.login`。服务只需 OpenID 建立身份，`session_key` 留在微信交换过程。 [wx.login](https://developers.weixin.qq.com/miniprogram/dev/api/open-api/login/wx.login.html)

学校模式的驾驶人认证后可查询本人订单。新库 `GET /api/orders` 返回 `{"orders":[]}`，`GET /api/orders/{id}` 按主体读取该笔记录，订单不存在或归属他人时返回 404。

学校站点目录目前为空，`GET /api/stations` 返回 `{"stations":[],"capabilities":{"deviceConnected":false,"canStart":false,"canStop":false}}`。演示模式返回合成站点，同三个字段均为 `true`。在正式设备与计费就绪前，学校模式的报价、启动和停止返回 `503 device_unavailable`，数据库不会新增模拟订单。演示会话、浏览器静态页面、运营演示和费率试算只在本机演示模式提供。

## 校园网关路径示例

[nginx-school.conf](nginx-school.conf) 可以放到 Nginx 的 `http` 配置内。替换域名、TLS 证书路径以及与学校实例对应的回环端口，执行 `nginx -t` 检查配置后再由校方启用。小程序请求基址形如 `https://charging.example.com/charging`，并在微信后台配置部署使用的 HTTPS 合法域名。 [微信网络限制](https://developers.weixin.qq.com/miniprogram/dev/framework/ability/network.html) · [Nginx 代理请求头](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)

- 保持 `EV_MODE=demo` 实例在本机，公网网关只连接独立的 `EV_MODE=school` 实例。使用微信登录时，在公网网关为登录请求配置限流，并设置与守护进程相配的连接上限。仅使用宿主身份时，可以省略网关中的 `/charging/api/mini/wechat-session`。
- 网关只放行原生站点、报价、订单和可选微信登录的明确方法及路径。对外路径去掉 `/charging` 前缀后转发至 `127.0.0.1:8766`，内部 `Host` 固定为学校模式专用的 `campus-ev-school.internal:8766`，无需 DNS 解析。即使上游端口错接演示实例，该 Host 也会被拒绝。应用不使用客户端提供的转发头来决定请求来源。
- `/api/mini/host-session` 仅由与充电服务同主机的校方后端通过回环交换。网关与应用都禁止学校网关 Host 调用私有交换，公网路由也保持关闭浏览器演示、运营和小程序演示入口。
- 浏览器 Cookie 写操作要求同源。原生会话和 Bearer 路由支持微信完整 Referer（`https://servicewechat.com/{AppID}/{版本}/page-frame.html`）。配置 AppID 后会核对该字段。微信请求可带 `Origin: https://servicewechat.com`，开发者工具发出无 Origin、`Sec-Fetch-Site: same-site`、`Sec-Fetch-Mode: cors` 的请求时也接受同样的 Referer。服务不提供跨源凭据响应，身份由会话或登录交换核验。 [wx.request](https://developers.weixin.qq.com/miniprogram/dev/api/network/request/wx.request.html)

## 本机复跑

```powershell
python -B -m unittest discover -s server/tests -v
python -B checks/smoke.py
```

测试使用临时 SQLite、合成身份和可注入的微信交换函数。本机执行范围包括浏览器 Cookie、原生 Bearer、演示冷启动和续期、并发 code 复用、权限隔离、模拟启停幂等，以及学校模式的只读查询和启停禁用。学校真实域名、宿主登录凭证、AppSecret 和正式设备由校方与厂商提供后联调。
