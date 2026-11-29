"""可扩展邮箱接入抽象层：统一协议会话契约、接入注册表与瞬态网络重试。

设计目的：
- 将 sync.py / oauth_auth.py 与具体协议实现（当前默认 IMAP）解耦；
- 未来接入 Gmail REST API、Microsoft Graph API 或 JMAP 时，只需实现
  MailConnector 并注册到 registry，无需改动同步编排和治理流水线；
- 为瞬态网络抖动（超时、连接重置）提供有限指数退避重试，同时绝不重试认证错误。
"""
from __future__ import annotations

import imaplib
import logging
import socket
import ssl
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import mail_client

log = logging.getLogger("mailhub.connectors")

# 瞬态网络故障重试参数：只针对偶发抖动，避免长时间阻塞同步 worker
DEFAULT_RETRY_ATTEMPTS = 2
RETRY_BASE_DELAY = 0.5
RETRY_MAX_DELAY = 4.0


@runtime_checkable
class MailboxSession(Protocol):
    """统一的邮箱会话协议：任何邮箱接入后端（IMAP / Graph / Gmail API / JMAP）均实现此接口。"""

    def select_inbox(self) -> int: ...
    def search_uids(self, last_uid: int) -> list[int]: ...
    def fetch_messages(self, uids: list[int]) -> tuple[list[dict], set[int]]: ...
    def fetch_flags(self, uids: list[int]) -> dict[int, set[str]]: ...
    def mark_read(self, uids: list[int], read: bool = True) -> None: ...
    def delete(self, uids: list[int]) -> str: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class ConnectorCapabilities:
    """接入后端的能力声明，供自检与诊断接口展示。"""

    protocol: str
    supports_oauth: bool = True
    supports_password: bool = True
    supports_read_state_sync: bool = True
    supports_idle: bool = False
    description: str = ""


def is_transient_error(exc: Exception) -> bool:
    """判断异常是否属于可安全重试的瞬态网络故障。

    认证失败、DNS 不存在、TLS 证书错误、主动拒绝连接以及业务层 RuntimeError/ValueError
    一律不重试，避免触发服务商风控或拉长用户等待时间。
    """
    if isinstance(exc, (RuntimeError, ValueError, imaplib.IMAP4.error, ssl.SSLError,
                        socket.gaierror, ConnectionRefusedError)):
        return False
    return isinstance(exc, (socket.timeout, TimeoutError, ConnectionResetError,
                            ConnectionAbortedError, BrokenPipeError))


class MailConnector(ABC):
    """邮箱接入器抽象基类。"""

    key: str = ""
    capabilities: ConnectorCapabilities

    @abstractmethod
    def can_handle(self, account: dict) -> bool:
        """当前接入器是否适用于该账户配置。"""

    @abstractmethod
    def open_session(self, account: dict, secret: str) -> MailboxSession:
        """建立并认证一个邮箱会话。"""


class ImapConnector(MailConnector):
    """标准 IMAPS 接入器（封装 mail_client.open_session，保持测试桩完全兼容）。"""

    key = "imap"
    capabilities = ConnectorCapabilities(
        protocol="imaps",
        supports_oauth=True,
        supports_password=True,
        supports_read_state_sync=True,
        supports_idle=False,
        description="标准 IMAP over TLS (993)，支持密码/授权码、XOAUTH2 与网易 RFC 2971 ID",
    )

    def can_handle(self, account: dict) -> bool:
        transport = str(account.get("transport") or "").strip().lower()
        return transport in ("", "imap", "imaps")

    def open_session(self, account: dict, secret: str) -> MailboxSession:
        return mail_client.open_session(account, secret)


class ConnectorRegistry:
    """邮箱接入注册表：按优先级匹配账户对应的接入器，并统一执行瞬态重试。"""

    def __init__(self):
        self._items: list[tuple[int, MailConnector]] = []

    def register(self, connector: MailConnector, *, priority: int = 100) -> None:
        self._items = [(p, c) for p, c in self._items if c.key != connector.key]
        self._items.append((priority, connector))
        self._items.sort(key=lambda item: (item[0], item[1].key))

    def unregister(self, key: str) -> None:
        self._items = [(p, c) for p, c in self._items if c.key != key]

    def get(self, key: str) -> MailConnector | None:
        target = (key or "").strip().lower()
        for _prio, connector in self._items:
            if connector.key == target:
                return connector
        return None

    def resolve(self, account: dict) -> MailConnector:
        requested = str(account.get("transport") or "").strip().lower()
        if requested:
            explicit = self.get(requested)
            if explicit is not None:
                return explicit
        for _prio, connector in self._items:
            if connector.can_handle(account):
                return connector
        fallback = self.get("imap")
        if fallback is not None:
            return fallback
        raise RuntimeError("没有可用的邮箱接入器")

    def open_session(
        self,
        account: dict,
        secret: str,
        *,
        retry: bool = True,
        max_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        base_delay: float = RETRY_BASE_DELAY,
        sleep_fn=time.sleep,
    ) -> MailboxSession:
        """解析对应接入器并打开会话；遇到瞬态网络故障时按指数退避重试。"""
        connector = self.resolve(account)
        attempts = max(1, int(max_attempts)) if retry else 1
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return connector.open_session(account, secret)
            except Exception as exc:
                last_exc = exc
                if attempt >= attempts or not is_transient_error(exc):
                    raise
                delay = min(RETRY_MAX_DELAY, base_delay * (2 ** (attempt - 1)))
                log.info(
                    "连接瞬态故障（connector=%s attempt=%d/%d type=%s），%.1fs 后重试",
                    connector.key, attempt, attempts, type(exc).__name__, delay,
                )
                sleep_fn(delay)
        assert last_exc is not None
        raise last_exc

    def describe(self) -> list[dict]:
        """导出已注册接入器的能力列表（不含任何凭据或账户信息）。"""
        return [
            {
                "key": c.key,
                "priority": prio,
                "protocol": c.capabilities.protocol,
                "supports_oauth": c.capabilities.supports_oauth,
                "supports_password": c.capabilities.supports_password,
                "supports_read_state_sync": c.capabilities.supports_read_state_sync,
                "supports_idle": c.capabilities.supports_idle,
                "description": c.capabilities.description,
            }
            for prio, c in self._items
        ]


registry = ConnectorRegistry()
registry.register(ImapConnector(), priority=100)


def open_session(account: dict, secret: str, *, retry: bool = True) -> MailboxSession:
    """模块级快捷入口：通过默认注册表建立邮箱会话。"""
    return registry.open_session(account, secret, retry=retry)
