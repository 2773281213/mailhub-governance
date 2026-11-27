"""实验性 IMAP IDLE 只读唤醒器（默认关闭，未经真实服务器长时间验证）。

安全与资源边界：
1. 默认关闭（``settings.imap_idle_enabled == '0'`` 且 ``MAILHUB_IMAP_IDLE != '1'``）：
   关闭状态下 ``start()`` / ``reconcile()`` 为严格空操作，不启动任何线程、不建立任何网络连接。
2. 严格只读协议白名单：仅允许 ``CAPABILITY`` / ``LOGIN`` / ``AUTHENTICATE`` / ``ID`` /
   ``EXAMINE`` / ``IDLE`` / ``DONE`` / ``NOOP`` / ``LOGOUT``。选箱固定用只读 ``EXAMINE INBOX``，
   绝不发送 ``SELECT``（读写）、``STORE``、``EXPUNGE`` 等任何会改动服务器状态的命令。
3. 连接上限与生命周期：每账户最多 1 条 IDLE 连接，全局最多 ``MAX_IDLE_CONNECTIONS`` 条；
   删除账户、修改账户凭据/主机/停用、关闭设置开关或应用停机时，立即中断底层 socket 并回收线程。
4. 防抖与退避协同：收到 ``* N EXISTS`` / ``* N RECENT`` 后按防抖窗口合并触发，调用
   ``sync.engine.trigger(acc_id, clear_backoff=False)``，绝不绕过同步连续失败退避。
"""
from __future__ import annotations

import base64
import logging
import os
import re
import socket
import ssl
import threading
import time
from typing import Callable

import db
import mail_client
import providers
import settings_schema
import sync

log = logging.getLogger("mailhub.idle")

MAX_IDLE_CONNECTIONS = 6
DEFAULT_IDLE_RENEW_SEC = 14 * 60.0      # RFC 2177 建议 <= 29 分钟续订一次，取 14 分钟
DEFAULT_DEBOUNCE_SEC = 1.5
BACKOFF_BASE_SEC = 2.0
BACKOFF_MAX_SEC = 300.0

ALLOWED_COMMANDS = frozenset({
    "CAPABILITY",
    "LOGIN",
    "AUTHENTICATE",
    "ID",
    "EXAMINE",
    "IDLE",
    "DONE",
    "NOOP",
    "LOGOUT",
})

_UNTAGGED_WAKE_RE = re.compile(rb"^\*\s+\d+\s+(EXISTS|RECENT)\b", re.I)
_CAPABILITY_LINE_RE = re.compile(rb"\bCAPABILITY\s+([^\r\n\]]+)", re.I)


def idle_enabled() -> bool:
    """实验性 IMAP IDLE 总开关：默认关闭。"""
    env_flag = os.environ.get("MAILHUB_IMAP_IDLE", "").strip().lower()
    if env_flag in ("1", "true", "yes", "on"):
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False
    try:
        return settings_schema.get_bool("imap_idle_enabled")
    except Exception:
        return False


def _quote_imap_string(value: str) -> bytes:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'.encode("utf-8")


def _account_fingerprint(acc: dict) -> tuple:
    return (
        str(acc.get("imap_host") or "").strip().lower(),
        int(acc.get("imap_port") or 993),
        str(acc.get("email") or "").strip().lower(),
        str(acc.get("auth_type") or "password"),
        str(acc.get("secret_enc") or ""),
        str(acc.get("oauth_refresh_enc") or ""),
        str(acc.get("provider") or ""),
        int(bool(acc.get("enabled"))),
    )


class _ReadOnlyImapIdleWire:
    """最小只读 IMAPS 协议封装，强制白名单命令检查，支持跨线程即时中断 socket。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        ssl_context_factory: Callable[[], ssl.SSLContext],
        connect_timeout: float = 15.0,
    ):
        self.host = host
        self.port = port
        self._ssl_context_factory = ssl_context_factory
        self._connect_timeout = connect_timeout
        self._sock_lock = threading.Lock()
        self._raw_sock: socket.socket | None = None
        self._ssl_sock: ssl.SSLSocket | None = None
        self._reader = None
        self._tag_seq = 0
        self._closed = False
        self.capabilities: set[str] = set()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=self._connect_timeout)
        try:
            ctx = self._ssl_context_factory()
            wrapped = ctx.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            raise
        with self._sock_lock:
            if self._closed:
                try:
                    wrapped.close()
                except OSError:
                    pass
                raise ConnectionAbortedError("IDLE 连接已取消")
            self._raw_sock = raw
            self._ssl_sock = wrapped
            self._reader = wrapped.makefile("rb")
        greeting = self._readline(timeout=self._connect_timeout)
        if not greeting.startswith(b"* OK"):
            raise RuntimeError("邮箱服务器未返回有效欢迎响应")
        self._parse_caps_from_line(greeting)

    def abort_and_close(self) -> None:
        """从任意线程立即中断阻塞读写并关闭底层 socket。"""
        with self._sock_lock:
            self._closed = True
            ssl_sock = self._ssl_sock
            raw_sock = self._raw_sock
            reader = self._reader
            self._ssl_sock = None
            self._raw_sock = None
            self._reader = None
        for s in (ssl_sock, raw_sock):
            if s is None:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass

    def _next_tag(self) -> bytes:
        self._tag_seq += 1
        return f"I{self._tag_seq:04d}".encode("ascii")

    def _assert_allowed(self, verb: str) -> str:
        upper = verb.strip().upper()
        if upper not in ALLOWED_COMMANDS:
            raise PermissionError(f"IMAP IDLE 只读唤醒器禁止发送命令：{verb!r}")
        return upper

    def _write_raw(self, data: bytes) -> None:
        with self._sock_lock:
            sock = self._ssl_sock
        if sock is None or self._closed:
            raise ConnectionAbortedError("IDLE 连接已关闭")
        sock.sendall(data)

    def _readline(self, timeout: float | None = None) -> bytes:
        with self._sock_lock:
            sock = self._ssl_sock
            reader = self._reader
        if sock is None or reader is None or self._closed:
            raise ConnectionAbortedError("IDLE 连接已关闭")
        sock.settimeout(timeout)
        line = reader.readline()
        if not line:
            raise EOFError("服务器已断开连接")
        if len(line) > 65536:
            raise RuntimeError("IMAP 响应单行过长")
        return line

    def _parse_caps_from_line(self, line: bytes) -> None:
        m = _CAPABILITY_LINE_RE.search(line)
        if not m:
            return
        tokens = m.group(1).decode("ascii", errors="ignore").upper().split()
        if tokens:
            self.capabilities.update(tokens)

    def _run_command(self, verb: str, arg_bytes: bytes = b"", timeout: float = 15.0) -> list[bytes]:
        checked = self._assert_allowed(verb)
        tag = self._next_tag()
        cmd = tag + b" " + checked.encode("ascii") + (b" " + arg_bytes if arg_bytes else b"") + b"\r\n"
        self._write_raw(cmd)
        lines: list[bytes] = []
        tag_prefix = tag + b" "
        while True:
            line = self._readline(timeout=timeout)
            self._parse_caps_from_line(line)
            if line.startswith(b"* BYE"):
                raise ConnectionResetError("邮箱服务器主动关闭连接")
            if line.startswith(tag_prefix):
                rest = line[len(tag_prefix):].lstrip()
                if not rest.upper().startswith(b"OK"):
                    raise RuntimeError(f"{checked} 被服务器拒绝")
                return lines
            lines.append(line)

    def refresh_capabilities(self) -> set[str]:
        self._run_command("CAPABILITY")
        return set(self.capabilities)

    def login_password(self, email_addr: str, password: str) -> None:
        args = _quote_imap_string(email_addr) + b" " + _quote_imap_string(password)
        self._run_command("LOGIN", args)

    def login_xoauth2(self, email_addr: str, access_token: str) -> None:
        checked = self._assert_allowed("AUTHENTICATE")
        tag = self._next_tag()
        sasl = f"user={email_addr}\x01auth=Bearer {access_token}\x01\x01".encode("utf-8")
        b64 = base64.b64encode(sasl)
        self._write_raw(tag + b" " + checked.encode("ascii") + b" XOAUTH2\r\n")
        line = self._readline(timeout=15.0)
        if line.startswith(b"+"):
            self._write_raw(b64 + b"\r\n")
            line = self._readline(timeout=15.0)
        tag_prefix = tag + b" "
        while not line.startswith(tag_prefix):
            self._parse_caps_from_line(line)
            if line.startswith(b"* BYE"):
                raise ConnectionResetError("邮箱服务器关闭连接")
            line = self._readline(timeout=15.0)
        if not line[len(tag_prefix):].lstrip().upper().startswith(b"OK"):
            raise RuntimeError("XOAUTH2 认证被拒绝")

    def send_imap_id(self) -> None:
        self._run_command("ID", mail_client.IMAP_ID_PAYLOAD.encode("ascii"))

    def examine_inbox(self) -> None:
        # 严格使用只读 EXAMINE，绝不使用读写 SELECT
        self._run_command("EXAMINE", b'"INBOX"')

    def idle_once(self, *, renew_sec: float, on_exists: Callable[[], None], stop_event: threading.Event) -> None:
        checked = self._assert_allowed("IDLE")
        tag = self._next_tag()
        self._write_raw(tag + b" " + checked.encode("ascii") + b"\r\n")
        cont = self._readline(timeout=15.0)
        if not cont.startswith(b"+"):
            raise RuntimeError("服务器未进入 IDLE 等待状态")
        deadline = time.monotonic() + max(0.05, renew_sec)
        try:
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    line = self._readline(timeout=remaining)
                except (socket.timeout, TimeoutError):
                    break
                if line.startswith(b"* BYE"):
                    raise ConnectionResetError("IDLE 期间服务器断开连接")
                if _UNTAGGED_WAKE_RE.match(line):
                    on_exists()
        finally:
            if not self._closed and not stop_event.is_set():
                self._assert_allowed("DONE")
                self._write_raw(b"DONE\r\n")
                tag_prefix = tag + b" "
                while True:
                    line = self._readline(timeout=10.0)
                    if line.startswith(b"* BYE"):
                        raise ConnectionResetError("退出 IDLE 时服务器断开")
                    if _UNTAGGED_WAKE_RE.match(line):
                        on_exists()
                    if line.startswith(tag_prefix):
                        break

    def logout_best_effort(self) -> None:
        if self._closed:
            return
        try:
            self._assert_allowed("LOGOUT")
            tag = self._next_tag()
            self._write_raw(tag + b" LOGOUT\r\n")
        except Exception:
            pass
        finally:
            self.abort_and_close()


class _AccountIdleWatcher:
    """单个账户的只读 IDLE 守护线程包装。"""

    def __init__(
        self,
        acc_id: int,
        fingerprint: tuple,
        *,
        manager: ImapIdleManager,
    ):
        self.acc_id = int(acc_id)
        self.fingerprint = fingerprint
        self._manager = manager
        self.stop_event = threading.Event()
        self._wire_lock = threading.Lock()
        self._wire: _ReadOnlyImapIdleWire | None = None
        self._debounce_lock = threading.Lock()
        self._debounce_timer: threading.Timer | None = None
        self.unsupported = False
        self.thread = threading.Thread(
            target=self._run,
            daemon=True,
            name=f"imap-idle-{self.acc_id}",
        )

    def start(self) -> None:
        self.thread.start()

    def stop(self, join_timeout: float = 2.0) -> None:
        self.stop_event.set()
        self._cancel_debounce()
        with self._wire_lock:
            wire = self._wire
        if wire is not None:
            wire.abort_and_close()
        if self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=join_timeout)

    def _cancel_debounce(self) -> None:
        with self._debounce_lock:
            timer = self._debounce_timer
            self._debounce_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_wakeup(self) -> None:
        if self.stop_event.is_set():
            return
        with self._debounce_lock:
            if self._debounce_timer is not None:
                return
            timer = threading.Timer(self._manager.debounce_sec, self._fire_wakeup)
            timer.daemon = True
            self._debounce_timer = timer
            timer.start()

    def _fire_wakeup(self) -> None:
        with self._debounce_lock:
            self._debounce_timer = None
        if self.stop_event.is_set() or not self._manager.enabled_fn():
            return
        # 复用 sync.engine.trigger，但传 clear_backoff=False：尊重连续失败退避，绝不绕过
        self._manager.trigger_fn(self.acc_id)

    def _load_fresh_account(self) -> dict | None:
        conn = db.get_conn()
        row = conn.execute("SELECT * FROM accounts WHERE id=? AND enabled=1", (self.acc_id,)).fetchone()
        return dict(row) if row else None

    def _run(self) -> None:
        failures = 0
        try:
            while not self.stop_event.is_set() and self._manager.enabled_fn():
                if sync._in_backoff(self.acc_id):
                    if self.stop_event.wait(min(5.0, self._manager.backoff_base_sec)):
                        break
                    continue
                acc = self._load_fresh_account()
                if not acc or _account_fingerprint(acc) != self.fingerprint:
                    break
                wire = _ReadOnlyImapIdleWire(
                    acc["imap_host"],
                    int(acc.get("imap_port") or 993),
                    ssl_context_factory=self._manager.ssl_context_factory,
                    connect_timeout=self._manager.connect_timeout,
                )
                with self._wire_lock:
                    if self.stop_event.is_set():
                        wire.abort_and_close()
                        break
                    self._wire = wire
                try:
                    secret = self._manager.secret_resolver(acc)
                    wire.connect()
                    if acc.get("auth_type") == "oauth":
                        wire.login_xoauth2(acc["email"], secret)
                    else:
                        wire.login_password(acc["email"], secret)
                    caps = wire.refresh_capabilities()
                    if "IDLE" not in caps:
                        log.info("账户 #%s 服务器未通告 IDLE 能力，自动回退轮询", self.acc_id)
                        self.unsupported = True
                        wire.logout_best_effort()
                        self._manager.mark_unsupported(self.acc_id, self.fingerprint)
                        break
                    if providers.needs_imap_id(acc.get("provider", "")) or bool(acc.get("need_id")):
                        wire.send_imap_id()
                    wire.examine_inbox()
                    failures = 0
                    while not self.stop_event.is_set() and self._manager.enabled_fn():
                        wire.idle_once(
                            renew_sec=self._manager.renew_sec,
                            on_exists=self._schedule_wakeup,
                            stop_event=self.stop_event,
                        )
                    wire.logout_best_effort()
                except Exception as exc:
                    wire.abort_and_close()
                    if self.stop_event.is_set():
                        break
                    failures += 1
                    delay = min(
                        self._manager.backoff_max_sec,
                        self._manager.backoff_base_sec * (2 ** max(0, failures - 1)),
                    )
                    log.debug(
                        "账户 #%s IDLE 连接中断（%s），%.1fs 后重试",
                        self.acc_id,
                        type(exc).__name__,
                        delay,
                    )
                    if self.stop_event.wait(delay):
                        break
                finally:
                    with self._wire_lock:
                        if self._wire is wire:
                            self._wire = None
        finally:
            self._cancel_debounce()
            self._manager._on_watcher_exit(self.acc_id, self)


class ImapIdleManager:
    """管理全部启用账户的实验性只读 IMAP IDLE 唤醒连接。"""

    def __init__(
        self,
        *,
        max_connections: int = MAX_IDLE_CONNECTIONS,
        renew_sec: float = DEFAULT_IDLE_RENEW_SEC,
        debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
        backoff_base_sec: float = BACKOFF_BASE_SEC,
        backoff_max_sec: float = BACKOFF_MAX_SEC,
        connect_timeout: float = 15.0,
        ssl_context_factory: Callable[[], ssl.SSLContext] = ssl.create_default_context,
        secret_resolver: Callable[[dict], str] = sync.resolve_secret,
        trigger_fn: Callable[[int], object] | None = None,
        enabled_fn: Callable[[], bool] = idle_enabled,
    ):
        self.max_connections = max(1, int(max_connections))
        self.renew_sec = float(renew_sec)
        self.debounce_sec = float(debounce_sec)
        self.backoff_base_sec = float(backoff_base_sec)
        self.backoff_max_sec = float(backoff_max_sec)
        self.connect_timeout = float(connect_timeout)
        self.ssl_context_factory = ssl_context_factory
        self.secret_resolver = secret_resolver
        self.trigger_fn = trigger_fn or (lambda acc_id: sync.engine.trigger(acc_id, clear_backoff=False))
        self.enabled_fn = enabled_fn
        self._lock = threading.Lock()
        self._watchers: dict[int, _AccountIdleWatcher] = {}
        # 记录已确认不支持 IDLE 的账户指纹，配置未变前不再重复建连探测
        self._unsupported: dict[int, tuple] = {}

    def start(self) -> None:
        """启动入口：开关未开启时严格空操作（不起任何线程、不建任何连接）。"""
        if not self.enabled_fn():
            return
        self.reconcile()

    def active_account_ids(self) -> list[int]:
        with self._lock:
            return sorted(
                acc_id for acc_id, w in self._watchers.items()
                if w.thread.is_alive() and not w.stop_event.is_set()
            )

    def mark_unsupported(self, acc_id: int, fingerprint: tuple) -> None:
        with self._lock:
            self._unsupported[int(acc_id)] = fingerprint

    def _on_watcher_exit(self, acc_id: int, watcher: _AccountIdleWatcher) -> None:
        with self._lock:
            if self._watchers.get(acc_id) is watcher:
                self._watchers.pop(acc_id, None)

    def stop_account(self, acc_id: int, join_timeout: float = 2.0) -> None:
        acc_id = int(acc_id)
        with self._lock:
            watcher = self._watchers.pop(acc_id, None)
            self._unsupported.pop(acc_id, None)
        if watcher is not None:
            watcher.stop(join_timeout=join_timeout)

    def stop_all(self, join_timeout: float = 2.0) -> None:
        with self._lock:
            watchers = list(self._watchers.values())
            self._watchers.clear()
            self._unsupported.clear()
        for w in watchers:
            w.stop(join_timeout=join_timeout)

    def reconcile(self) -> None:
        """按当前开关和 accounts 表对齐活跃的只读 IDLE 连接。"""
        if not self.enabled_fn():
            self.stop_all()
            return
        conn = db.get_conn()
        rows = conn.execute(
            """SELECT id, provider, email, imap_host, imap_port, auth_type,
                      secret_enc, oauth_refresh_enc, enabled
               FROM accounts WHERE enabled=1 ORDER BY id"""
        ).fetchall()
        desired: dict[int, tuple] = {}
        for r in rows:
            d = dict(r)
            host = (d.get("imap_host") or "").strip()
            if not host or host.endswith(".invalid"):
                continue
            desired[int(d["id"])] = _account_fingerprint(d)

        to_stop: list[_AccountIdleWatcher] = []
        to_start: list[_AccountIdleWatcher] = []
        with self._lock:
            # 清理已死线程引用
            for acc_id, existing in list(self._watchers.items()):
                if not existing.thread.is_alive():
                    self._watchers.pop(acc_id, None)
            # 停止已删除、已停用或凭据/服务器已变更的账户连接
            for acc_id, existing in list(self._watchers.items()):
                fp = desired.get(acc_id)
                if fp is None or fp != existing.fingerprint:
                    self._watchers.pop(acc_id, None)
                    self._unsupported.pop(acc_id, None)
                    to_stop.append(existing)
            # 清理配置已变更的不支持缓存
            for acc_id, cached_fp in list(self._unsupported.items()):
                if desired.get(acc_id) != cached_fp:
                    self._unsupported.pop(acc_id, None)
            # 为新账户建立连接（严守每账户 1 条与全局上限）
            for acc_id, fp in desired.items():
                if len(self._watchers) >= self.max_connections:
                    break
                if acc_id in self._watchers:
                    continue
                if self._unsupported.get(acc_id) == fp:
                    continue
                watcher = _AccountIdleWatcher(acc_id, fp, manager=self)
                self._watchers[acc_id] = watcher
                to_start.append(watcher)

        for w in to_stop:
            w.stop()
        for w in to_start:
            w.start()


manager = ImapIdleManager()
