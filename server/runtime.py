"""Configuration for the local simulator and the isolated school service."""

from dataclasses import dataclass, field
import os
import re
from typing import Literal


Mode = Literal["demo", "school"]
BEARER_VALUE = re.compile(r"[A-Za-z0-9._~+/-]+=*")
WECHAT_APP_ID = re.compile(r"wx[0-9a-fA-F]{16}")


@dataclass(frozen=True)
class RuntimeConfig:
    mode: Mode = "demo"
    bridge_token: str | None = field(default=None, repr=False)
    app_id: str | None = None
    app_secret: str | None = field(default=None, repr=False)
    ttl_seconds: int = 900

    def __post_init__(self):
        if self.mode not in ("demo", "school"):
            raise ValueError("EV_MODE 须为 demo 或 school。")
        if self.bridge_token is not None and (
            not 32 <= len(self.bridge_token) <= 512 or not BEARER_VALUE.fullmatch(self.bridge_token)
        ):
            raise ValueError("EV_HOST_BRIDGE_TOKEN 须为 32 至 512 个 Bearer 令牌字符。")
        if self.app_id is not None and not WECHAT_APP_ID.fullmatch(self.app_id):
            raise ValueError("EV_WECHAT_APP_ID 格式无效。")
        if self.app_secret is not None and (
            self.app_id is None
            or not self.app_secret
            or any(not 33 <= ord(char) <= 126 for char in self.app_secret)
        ):
            raise ValueError("EV_WECHAT_APP_SECRET 须与有效的 EV_WECHAT_APP_ID 同时配置。")
        if type(self.ttl_seconds) is not int or not 1 <= self.ttl_seconds <= 900:
            raise ValueError("小程序会话有效期须为 1 至 900 秒。")

    @classmethod
    def from_env(cls):
        return cls(
            mode=os.environ.get("EV_MODE", "demo"),
            bridge_token=os.environ.get("EV_HOST_BRIDGE_TOKEN"),
            app_id=os.environ.get("EV_WECHAT_APP_ID"),
            app_secret=os.environ.get("EV_WECHAT_APP_SECRET"),
        )
