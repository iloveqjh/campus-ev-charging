"""Loopback HTTP for the browser demo and native mini-program APIs."""

from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote
import hmac
import json
import logging
import mimetypes
import re
import secrets

from billing import tariff_preview

from .demo_device import DelayedDemoDevice, replay_demo_event
from .mini import MiniSessions, NO_RESUME_TOKEN
from .runtime import BEARER_VALUE, WECHAT_APP_ID, RuntimeConfig
from .store import DRIVER_PERSONAS, DomainError, Driver, Store


LOOPBACK = "127.0.0.1"
SCHOOL_GATEWAY_HOST = "campus-ev-school.internal"
DEFAULT_PORT = 8765
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DRIVER_COOKIE = "campus_ev_driver"
OPERATOR_COOKIE = "campus_ev_operator"
DEMO_PERSONAS = DRIVER_PERSONAS | {"operator"}
MAX_BODY = 4096
LOGGER = logging.getLogger(__name__)
BEARER_HEADER = re.compile(rf"(?i:Bearer) +({BEARER_VALUE.pattern})")


class ChargingHTTPServer(ThreadingHTTPServer):
    def __init__(self, address, db_path, web_root, config, code2session, clock, delayed_demo):
        super().__init__(address, _RequestHandler)
        try:
            self.config = config
            self.delayed_demo = delayed_demo
            device = DelayedDemoDevice() if delayed_demo else None
            self.store = Store(db_path, device, mode=config.mode)
            self._session_secret = self.store.session_secret()
            self.mini = MiniSessions(config, self._session_secret, self.store, code2session=code2session, clock=clock)
        except BaseException:
            self.server_close()
            raise
        self.web_root = web_root
        port = self.server_port
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if config.mode == "school":
            self.hosts.add(f"{SCHOOL_GATEWAY_HOST}:{port}")
        if port == 80:
            self.hosts.update({"127.0.0.1", "localhost"})

    def session_token(self, payload):
        signature = hmac.digest(self._session_secret, payload.encode("ascii"), "sha256").hex()
        return f"{payload}.{signature}"

    def valid_session(self, token, payload):
        return token.isascii() and hmac.compare_digest(token, self.session_token(payload))

    def driver_session(self, token):
        payload, separator, _ = token.rpartition(".")
        browser_id, _, persona = payload.partition(".")
        if (
            separator
            and persona in DRIVER_PERSONAS
            and re.fullmatch(r"[0-9a-f]{32}", browser_id)
            and self.valid_session(token, payload)
        ):
            return browser_id, persona
        return None


def create_server(
    db_path, port=DEFAULT_PORT, web_root=None, *, config=None, code2session=None, clock=None,
    delayed_demo=False,
):
    if config is None:
        config = RuntimeConfig.from_env()
    if delayed_demo and config.mode != "demo":
        raise ValueError("只有本机演示模式可以启用分步设备模拟。")
    root = (Path(web_root) if web_root is not None else PROJECT_ROOT / "web").resolve()
    return ChargingHTTPServer((LOOPBACK, port), db_path, root, config, code2session, clock, delayed_demo)


class _RequestHandler(BaseHTTPRequestHandler):
    server: ChargingHTTPServer
    timeout = 10
    server_version = "CampusEV"
    sys_version = ""
    _body_read_started = False

    def do_GET(self):
        self._handle("GET")

    def do_HEAD(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_OPTIONS(self):
        self._handle("OPTIONS")

    def do_PUT(self):
        self._handle("PUT")

    def do_PATCH(self):
        self._handle("PATCH")

    def do_DELETE(self):
        self._handle("DELETE")

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler handles malformed request lines and unknown methods.
        self.close_connection = True
        if code == HTTPStatus.NOT_IMPLEMENTED:
            self._discard_unread_body()
            error = {"code": "method_not_allowed", "message": "此接口不支持该请求方法"}
        else:
            error = {"code": "invalid_http_request", "message": "HTTP 请求格式无效"}
        self._send_json({"error": error}, code)

    def log_message(self, format, *args):
        LOGGER.debug("%s", format % args)

    def _handle(self, method):
        self._body_read_started = False
        try:
            host = self._header("Host")
            if not host or host.lower() not in self.server.hosts:
                raise DomainError(403, "invalid_host", "仅允许访问当前本机服务地址")
            if method not in {"GET", "POST"}:
                raise DomainError(405, "method_not_allowed", "此接口不支持该请求方法")

            raw_path, _, query = self.path.partition("?")
            if not raw_path.startswith("/") or "#" in self.path:
                raise DomainError(400, "invalid_path", "请求路径无效")
            try:
                path = unquote(raw_path, errors="strict")
            except UnicodeDecodeError as error:
                raise DomainError(400, "invalid_path", "请求路径编码无效") from error
            if any(ord(character) < 32 or ord(character) == 127 for character in path):
                raise DomainError(400, "invalid_path", "请求路径无效")

            if path == "/api" or path.startswith("/api/"):
                self._handle_api(method, path, query, host.lower())
            elif self.server.config.mode != "demo":
                raise DomainError(404, "not_found", "页面或资源不存在")
            elif method == "GET":
                self._send_static(path)
            else:
                self._check_origin(host.lower())
                raise DomainError(405, "method_not_allowed", "此页面不支持该请求方法")
        except DomainError as error:
            self._discard_unread_body()
            self._send_json({"error": {"code": error.code, "message": error.message}}, error.status)
        except ConnectionError:
            self.close_connection = True
        except Exception:
            LOGGER.exception("本机充电服务请求失败")
            self._discard_unread_body()
            self._send_json({"error": {"code": "internal_error", "message": "本机服务处理失败"}}, 500)

    def _header(self, name):
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise DomainError(400, "invalid_header", f"{name} 请求头不可重复")
        return values[0].strip() if values else None

    def _check_origin(self, host):
        origin = self._header("Origin")
        fetch_site = self._header("Sec-Fetch-Site")
        # A native HTTP client may have neither header. Browsers identify cross-site requests.
        accepted_origins = self._loopback_origins(host)
        if origin is not None and origin.lower() not in accepted_origins:
            raise DomainError(403, "invalid_origin", "请在本机服务页面提交操作")
        if fetch_site is not None and fetch_site.lower() != "same-origin":
            raise DomainError(403, "invalid_origin", "请在本机服务页面提交操作")

    @staticmethod
    def _loopback_origins(host):
        return {f"http://{host}", f"http://{host.removesuffix(':80')}"}

    def _check_native_origin(self, host):
        referer = self._header("Referer")
        app_id = self.server.config.app_id
        app_id_pattern = re.escape(app_id) if app_id else WECHAT_APP_ID.pattern
        wechat_referer = referer is not None and re.fullmatch(
            rf"https://servicewechat\.com/{app_id_pattern}/[A-Za-z0-9_-]+/page-frame\.html",
            referer,
        )
        if wechat_referer:
            origin = self._header("Origin")
            fetch_site = self._header("Sec-Fetch-Site")
            fetch_mode = self._header("Sec-Fetch-Mode")
            if origin == "https://servicewechat.com" or (
                origin is None and fetch_site == "same-site" and fetch_mode == "cors"
            ):
                return
        self._check_origin(host)
        if wechat_referer or referer is None or any(
            referer == origin or referer.startswith(f"{origin}/")
            for origin in self._loopback_origins(host)
        ):
            return
        raise DomainError(403, "invalid_origin", "小程序请求来源无效")

    def _bearer(self):
        values = self.headers.get_all("Authorization", [])
        if not values:
            return None
        if len(values) == 1:
            match = BEARER_HEADER.fullmatch(values[0].strip())
            if match:
                return match[1]
        raise DomainError(401, "invalid_token", "小程序会话凭据无效")

    def _cookie(self, name):
        cookies = SimpleCookie()
        try:
            cookies.load(self._header("Cookie") or "")
        except CookieError:
            return ""
        cookie = cookies.get(name)
        return cookie.value if cookie else ""

    def _driver(self, method, host, *, public=False):
        token = self._bearer()
        if token is not None:
            self._check_native_origin(host)
            return self.server.mini.driver(token)
        if self.server.config.mode == "school":
            raise DomainError(401, "session_required", "请先建立小程序会话")
        if public:
            return None
        if method == "POST":
            self._check_origin(host)
        session = self.server.driver_session(self._cookie(DRIVER_COOKIE))
        if session is None:
            raise DomainError(401, "session_required", "请先选择驾驶人演示身份")
        browser_id, persona = session
        return Driver(persona=persona, subject=f"{browser_id}:{persona}")

    def _require_operator(self):
        if self._bearer() is not None or not self.server.valid_session(
            self._cookie(OPERATOR_COOKIE), "operator"
        ):
            raise DomainError(403, "operator_required", "请先建立运营演示会话")

    def _request_body_size(self):
        length = self._header("Content-Length") or ""
        if self._header("Transfer-Encoding") is not None or not re.fullmatch(r"[0-9]{1,10}", length):
            raise DomainError(400, "invalid_content_length", "请求长度无效")
        size = int(length)
        if size > MAX_BODY:
            raise DomainError(413, "request_too_large", "请求内容过长")
        return size

    def _read_body(self, size):
        self._body_read_started = True
        return self.rfile.read(size)

    def _discard_unread_body(self):
        if self._body_read_started or "Content-Length" not in self.headers:
            return
        if self.headers.get("Expect", "").strip().lower() == "100-continue":
            return
        # Closing with unread request bytes can reset a Windows connection before the error arrives.
        try:
            size = self._request_body_size()
            if size:
                self._read_body(size)
        except (DomainError, OSError):
            pass

    def _read_json(self):
        content_type = self._header("Content-Type")
        if not content_type or content_type.split(";", 1)[0].strip().lower() != "application/json":
            raise DomainError(415, "invalid_content_type", "请提交 JSON 请求")
        size = self._request_body_size()
        try:
            raw_body = self._read_body(size)
        except TimeoutError as error:
            raise DomainError(408, "request_timeout", "读取请求内容超时") from error
        if len(raw_body) != size:
            raise DomainError(400, "invalid_content_length", "请求内容不完整")
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            raise DomainError(400, "invalid_json", "请求正文须为有效的 JSON 对象") from error
        if not isinstance(data, dict):
            raise DomainError(400, "invalid_json", "请求正文须为有效的 JSON 对象")
        return data

    def _browser_session(self, host):
        self._check_origin(host)
        if self._bearer() is not None:
            raise DomainError(401, "invalid_token", "请在浏览器演示页选择身份")
        persona = self._read_json().get("persona")
        if not isinstance(persona, str) or persona not in DEMO_PERSONAS:
            raise DomainError(400, "invalid_persona", "演示身份无效")
        if persona == "operator":
            cookie_name, cookie_path = OPERATOR_COOKIE, "/api/admin"
            payload = persona
        else:
            cookie_name, cookie_path = DRIVER_COOKIE, "/api"
            session = self.server.driver_session(self._cookie(DRIVER_COOKIE))
            browser_id = session[0] if session else secrets.token_hex(16)
            payload = f"{browser_id}.{persona}"
        token = self.server.session_token(payload)
        cookie = f"{cookie_name}={token}; HttpOnly; SameSite=Strict; Path={cookie_path}"
        self._send_json({"persona": persona}, cookie=cookie)

    def _mini_session(self, method, path, host):
        mini = self.server.mini
        if self.server.config.mode == "demo":
            paths = {"/api/mini/demo-session"}
        else:
            paths = {"/api/mini/host-session", "/api/mini/wechat-session"}
        if path not in paths:
            raise DomainError(404, "not_found", "接口不存在")
        if method != "POST":
            raise DomainError(405, "method_not_allowed", "此接口不支持该请求方法")
        host_path = path == "/api/mini/host-session"
        if host_path:
            if host.rpartition(":")[0] == SCHOOL_GATEWAY_HOST:
                raise DomainError(404, "not_found", "接口不存在")
            if any(header in self.headers for header in ("Cookie", "Origin", "Referer", "Sec-Fetch-Site")):
                raise DomainError(403, "invalid_origin", "宿主身份交换仅接受服务器请求")
        else:
            self._check_native_origin(host)
        token = self._bearer()
        body = self._read_json()
        if path == "/api/mini/demo-session":
            return mini.demo(body.get("persona"), token, resume_token=body.get("resumeToken", NO_RESUME_TOKEN))
        if host_path:
            return mini.host(body.get("subject"), body.get("persona"), token)
        return mini.wechat(body.get("code"))

    def _handle_api(self, method, path, query, host):
        store = self.server.store
        if path.startswith("/api/mini/"):
            self._send_json(self._mini_session(method, path, host))
            return

        if path == "/api/demo/session" or path.startswith("/api/admin/"):
            if self.server.config.mode != "demo":
                raise DomainError(404, "not_found", "接口不存在")
        if path == "/api/demo/session":
            if method != "POST":
                raise DomainError(405, "method_not_allowed", "此接口不支持该请求方法")
            self._browser_session(host)
            return

        if method == "GET" and path == "/api/stations":
            self._driver(method, host, public=True)
            result = store.stations()
        elif method == "GET" and path == "/api/admin/overview":
            self._require_operator()
            result = store.overview()
            if self.server.delayed_demo:
                result["demoDeviceReplay"] = True
        elif path == "/api/admin/demo/device-event":
            if not self.server.delayed_demo:
                raise DomainError(404, "not_found", "接口不存在")
            if method != "POST":
                raise DomainError(405, "method_not_allowed", "此接口不支持该请求方法")
            self._check_origin(host)
            self._require_operator()
            result = replay_demo_event(store, self._read_json())
        elif method == "GET" and path == "/api/admin/tariff-preview":
            self._require_operator()
            result = tariff_preview()
        elif method == "GET" and path == "/api/quote":
            driver = self._driver(method, host)
            try:
                connector_ids = parse_qs(query, keep_blank_values=True, max_num_fields=16).get("connectorId", [])
            except ValueError as error:
                raise DomainError(400, "invalid_query", "报价查询参数无效") from error
            if len(connector_ids) != 1 or not connector_ids[0]:
                raise DomainError(400, "invalid_connector", "请选择充电枪")
            result = store.quote(driver, connector_ids[0])
        elif path == "/api/orders":
            driver = self._driver(method, host)
            if method == "GET":
                result = store.orders(driver)
            else:
                connector_id = self._read_json().get("connectorId")
                if not isinstance(connector_id, str) or not connector_id:
                    raise DomainError(400, "invalid_connector", "请选择充电枪")
                result = store.start(driver, connector_id, self._header("Idempotency-Key"))
        else:
            order_route = re.fullmatch(r"/api/orders/([^/]+)(/stop)?", path)
            if order_route is None:
                raise DomainError(404, "not_found", "接口不存在")
            order_id, stop_path = order_route.groups()
            if (method == "POST") != bool(stop_path):
                raise DomainError(405, "method_not_allowed", "此接口不支持该请求方法")
            driver = self._driver(method, host)
            if stop_path:
                if self._read_json():
                    raise DomainError(400, "invalid_stop_request", "停止操作只接收空 JSON 对象")
                result = store.stop(driver, order_id, self._header("Idempotency-Key"))
            else:
                result = store.order(driver, order_id)

        self._send_json(result)

    def _send_static(self, path):
        route = {"/": "index.html", "/admin": "admin.html", "/admin/": "admin.html"}.get(path, path[1:])
        parts = route.split("/")
        if "\\" in route or ":" in route or any(part in {"", ".", ".."} for part in parts):
            raise DomainError(404, "not_found", "页面或资源不存在")
        try:
            candidate = self.server.web_root.joinpath(*parts).resolve(strict=True)
            if candidate.is_relative_to(self.server.web_root) and candidate.is_file():
                body = candidate.read_bytes()
            else:
                raise DomainError(404, "not_found", "页面或资源不存在")
        except (OSError, RuntimeError) as error:
            raise DomainError(404, "not_found", "页面或资源不存在") from error
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        self._send(HTTPStatus.OK, body, content_type)

    def _send_json(self, data, status=HTTPStatus.OK, cookie=None):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(status, payload, "application/json; charset=utf-8", cookie)

    def _send(self, status, body, content_type, cookie=None):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
