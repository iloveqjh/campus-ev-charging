"""Issue and verify scoped Mini Program driver sessions."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass
import hmac
import json
import re
from secrets import token_hex
from time import time
from urllib.parse import urlencode
from urllib.request import urlopen

from .runtime import RuntimeConfig
from .store import DRIVER_PERSONAS, DomainError, Driver, Store


TOKEN_FORMAT = re.compile(r"([A-Za-z0-9_-]{1,1024})\.([0-9a-f]{64})")
DRIVER_TOKEN_PURPOSE = "mini-driver-v1"
DEMO_RESUME_PURPOSE = "mini-demo-resume-v1"
DEMO_RESUME_SECONDS = 30 * 24 * 60 * 60
NO_RESUME_TOKEN = object()
WECHAT_IDENTIFIER = re.compile(r"[!-~]{1,256}")
CODE2SESSION_URL = "https://api.weixin.qq.com/sns/jscode2session"
WECHAT_CODE_REPLAY_SECONDS = 600


@dataclass(frozen=True)
class _Claims:
    scope: str
    subject: str
    persona: str


def _require_persona(persona: object) -> None:
    if not isinstance(persona, str) or persona not in DRIVER_PERSONAS:
        raise DomainError(400, "invalid_persona", "请选择校园、教职工或校外驾驶人身份。")


def _invalid_session() -> DomainError:
    return DomainError(401, "invalid_mini_session", "小程序充电会话已失效，请重新登录。")


def _wechat_unavailable() -> DomainError:
    return DomainError(503, "wechat_unavailable", "微信登录暂不可用，请稍后重新登录。")


def _exchange_wechat_code(app_id: str, app_secret: str, code: str) -> str | None:
    query = urlencode({
        "appid": app_id,
        "secret": app_secret,
        "js_code": code,
        "grant_type": "authorization_code",
    })
    try:
        with urlopen(f"{CODE2SESSION_URL}?{query}", timeout=5) as response:
            reply = json.loads(response.read(8192))
    except (OSError, ValueError, RecursionError):
        raise _wechat_unavailable() from None

    if not isinstance(reply, dict):
        raise _wechat_unavailable()
    result = reply.get("errcode", 0)
    if result in (40029, 40163, 40226):
        raise DomainError(401, "invalid_wechat_code", "微信登录凭证无效，请重新登录。")
    if result != 0:
        raise _wechat_unavailable()
    return reply.get("openid")


class MiniSessions:
    def __init__(
        self,
        config: RuntimeConfig,
        secret: bytes,
        store: Store,
        *,
        code2session: Callable[[str], str] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.config = config
        self._secret = secret
        self._store = store
        self._code2session = code2session
        self._clock = time if clock is None else clock

    def _digest(self, namespace: str, value: str) -> str:
        return hmac.digest(self._secret, f"{namespace}:{value}".encode("utf-8"), "sha256").hex()

    def _pack(self, purpose: str, payload: dict, ttl_seconds: int) -> str:
        claims = {
            **payload,
            "exp": int(self._clock()) + ttl_seconds,
            "nonce": token_hex(8),
        }
        encoded = urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode("ascii"))
        body = encoded.rstrip(b"=").decode("ascii")
        return f"{body}.{self._digest(purpose, body)}"

    def _unpack(self, purpose: str, token: object) -> dict | None:
        match = TOKEN_FORMAT.fullmatch(token) if isinstance(token, str) else None
        if match is None:
            return None
        body, signature = match.groups()
        if not hmac.compare_digest(signature, self._digest(purpose, body)):
            return None
        # Only payloads signed by this service reach the decoder.
        claims = json.loads(urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if claims["exp"] <= int(self._clock()):
            return None
        return claims

    def _issue(self, scope: str, subject: str, persona: str) -> dict:
        ttl = self.config.ttl_seconds
        payload = {"scope": scope, "subject": subject, "persona": persona}
        token = self._pack(DRIVER_TOKEN_PURPOSE, payload, ttl)
        return {"token": token, "persona": persona, "expiresIn": ttl}

    def _claims(self, token: str) -> _Claims:
        claims = self._unpack(DRIVER_TOKEN_PURPOSE, token)
        scopes = ("demo",) if self.config.mode == "demo" else ("host", "wechat")
        if claims is None or claims["scope"] not in scopes:
            raise _invalid_session()
        return _Claims(claims["scope"], claims["subject"], claims["persona"])

    def driver(self, token: str) -> Driver:
        claims = self._claims(token)
        subject = f"mini-{claims.scope}:{claims.subject}"
        if claims.scope == "demo":
            subject = f"{subject}:{claims.persona}"
        return Driver(persona=claims.persona, subject=subject)

    def demo(
        self, persona: object, token: str | None = None, *, resume_token: object = NO_RESUME_TOKEN
    ) -> dict:
        _require_persona(persona)
        if resume_token is NO_RESUME_TOKEN:
            subject = token_hex(16) if token is None else self._claims(token).subject
        else:
            claims = self._unpack(DEMO_RESUME_PURPOSE, resume_token)
            if claims is None:
                raise DomainError(401, "invalid_demo_resume", "演示恢复凭据无效或已过期。")
            subject = claims["subject"]
            if token is not None and self._claims(token).subject != subject:
                raise DomainError(401, "invalid_demo_resume", "演示恢复凭据与当前会话不一致。")
        session = self._issue("demo", subject, persona)
        session["resumeToken"] = self._pack(DEMO_RESUME_PURPOSE, {"subject": subject}, DEMO_RESUME_SECONDS)
        return session

    def host(self, subject: object, persona: object, token: str | None) -> dict:
        expected = self.config.bridge_token
        if expected is None:
            raise DomainError(503, "host_bridge_unconfigured", "校方身份桥接尚未配置。")
        if token is None or not token.isascii() or not hmac.compare_digest(expected, token):
            raise DomainError(401, "invalid_bridge_token", "校方身份桥接凭证无效。")
        _require_persona(persona)
        if (
            not isinstance(subject, str)
            or not 1 <= len(subject) <= 128
            or subject != subject.strip()
            or not subject.isprintable()
        ):
            raise DomainError(400, "invalid_host_subject", "校方身份标识格式无效。")
        return self._issue("host", self._digest("host-subject-v1", subject), persona)

    def wechat(self, code: object) -> dict:
        app_id, app_secret = self.config.app_id, self.config.app_secret
        if app_id is None or (app_secret is None and self._code2session is None):
            raise DomainError(503, "wechat_unconfigured", "微信登录尚未配置。")
        if not isinstance(code, str) or not WECHAT_IDENTIFIER.fullmatch(code):
            raise DomainError(400, "invalid_wechat_code", "缺少有效的微信登录凭证。")
        now = int(self._clock())
        digest = self._digest("wechat-code-v1", f"{app_id}:{code}")
        # A lost upstream response may still have consumed the code.
        if not self._store.claim_wechat_code(digest, now, now + WECHAT_CODE_REPLAY_SECONDS):
            raise DomainError(401, "wechat_code_reused", "微信登录凭证已使用，请重新登录。")
        if self._code2session is None:
            openid = _exchange_wechat_code(app_id, app_secret, code)
        else:
            try:
                openid = self._code2session(code)
            except DomainError:
                raise
            except Exception:
                raise _wechat_unavailable() from None
        if not isinstance(openid, str) or not WECHAT_IDENTIFIER.fullmatch(openid):
            raise DomainError(401, "invalid_wechat_identity", "无法核验微信身份，请重新登录。")
        subject = self._digest("wechat-subject-v1", f"{app_id}:{openid}")
        return self._issue("wechat", subject, "visitor")
