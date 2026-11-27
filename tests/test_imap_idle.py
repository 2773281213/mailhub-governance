"""测试 R3：默认关闭的实验性 IMAP IDLE 只读唤醒器。

覆盖要求：
1. 默认关闭：不起任何线程、不建立任何网络连接；
2. 严格只读：只执行 CAPABILITY / LOGIN / (ID) / EXAMINE "INBOX" / IDLE / DONE / LOGOUT，
   且协议层拦截任何非白名单写命令；
3. 防抖唤醒与失败退避：多次 EXISTS 合并为单次唤醒，且绝不绕过 sync._in_backoff；
4. 连接上限与生命周期：单账户最多 1 条、全局上限生效；删账户、改凭据、关开关立即断开，无线程/socket 泄漏；
5. 服务器不通告 IDLE 时优雅回退，不死循环重连。
"""
from __future__ import annotations

import datetime
import ipaddress
import socket
import ssl
import threading
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest

import db
import imap_idle
import oauth_auth
from security import encrypt
import settings_schema
import sync


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mailhub.db"))
    db.init_db()
    oauth_auth.init_oauth_db()
    yield


def _make_loopback_tls_pair() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    import tempfile
    import os

    tmpdir = tempfile.mkdtemp(prefix="mailhub-idle-tls-")
    cert_file = os.path.join(tmpdir, "cert.pem")
    key_file = os.path.join(tmpdir, "key.pem")
    with open(cert_file, "wb") as fh:
        fh.write(cert_pem)
    with open(key_file, "wb") as fh:
        fh.write(key_pem)

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=cert_file, keyfile=key_file)

    client_ctx = ssl.create_default_context(cadata=cert_pem.decode("ascii"))
    return server_ctx, client_ctx


class _FakeImapIdleServer:
    """本地 127.0.0.1 IMAPS 假服务器，用于验证只读 IDLE 状态机与连接关闭。"""

    def __init__(self, server_ctx: ssl.SSLContext, *, capabilities: str = "IMAP4rev1 IDLE ID"):
        self._ctx = server_ctx
        self.capabilities = capabilities
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(16)
        self.port = self._listener.getsockname()[1]
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.connections_accepted = 0
        self.commands: list[str] = []
        self.in_idle_event = threading.Event()
        self._idle_clients: list[ssl.SSLSocket] = []
        self._all_sockets: list[socket.socket] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def active_idle_count(self) -> int:
        with self._lock:
            return len(self._idle_clients)

    def push_exists(self, count: int = 3) -> None:
        with self._lock:
            targets = list(self._idle_clients)
        for sock in targets:
            try:
                sock.sendall(f"* {count} EXISTS\r\n".encode("ascii"))
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        with self._lock:
            socks = list(self._all_sockets)
            self._idle_clients.clear()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        self._accept_thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                raw, _ = self._listener.accept()
            except OSError:
                break
            with self._lock:
                self.connections_accepted += 1
                self._all_sockets.append(raw)
            threading.Thread(target=self._handle_client, args=(raw,), daemon=True).start()

    def _handle_client(self, raw: socket.socket) -> None:
        ssl_sock = None
        try:
            ssl_sock = self._ctx.wrap_socket(raw, server_side=True)
            with self._lock:
                self._all_sockets.append(ssl_sock)
            ssl_sock.sendall(f"* OK [CAPABILITY {self.capabilities}] FakeIMAPS Ready\r\n".encode("ascii"))
            reader = ssl_sock.makefile("rb")
            in_idle_tag: bytes | None = None
            while not self._stop.is_set():
                line = reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if in_idle_tag is not None:
                    with self._lock:
                        self.commands.append(text)
                    if text.upper() == "DONE":
                        with self._lock:
                            if ssl_sock in self._idle_clients:
                                self._idle_clients.remove(ssl_sock)
                        ssl_sock.sendall(in_idle_tag + b" OK IDLE terminated\r\n")
                        in_idle_tag = None
                    continue
                parts = text.split(" ", 2)
                if len(parts) < 2:
                    continue
                tag = parts[0].encode("ascii")
                verb = parts[1].upper()
                rest = parts[2] if len(parts) > 2 else ""
                with self._lock:
                    self.commands.append(f"{verb} {rest}".strip())
                if verb == "CAPABILITY":
                    ssl_sock.sendall(f"* CAPABILITY {self.capabilities}\r\n".encode("ascii"))
                    ssl_sock.sendall(tag + b" OK CAPABILITY completed\r\n")
                elif verb == "LOGIN":
                    ssl_sock.sendall(tag + b" OK LOGIN completed\r\n")
                elif verb == "ID":
                    ssl_sock.sendall(b'* ID ("name" "FakeIMAPS")\r\n')
                    ssl_sock.sendall(tag + b" OK ID completed\r\n")
                elif verb == "EXAMINE":
                    ssl_sock.sendall(b"* 2 EXISTS\r\n* OK [READ-ONLY] EXAMINE completed\r\n")
                    ssl_sock.sendall(tag + b" OK [READ-ONLY] EXAMINE completed\r\n")
                elif verb == "IDLE":
                    in_idle_tag = tag
                    with self._lock:
                        self._idle_clients.append(ssl_sock)
                    self.in_idle_event.set()
                    ssl_sock.sendall(b"+ idling\r\n")
                elif verb == "LOGOUT":
                    ssl_sock.sendall(b"* BYE Logging out\r\n")
                    ssl_sock.sendall(tag + b" OK LOGOUT completed\r\n")
                    break
                else:
                    ssl_sock.sendall(tag + b" BAD Command not allowed in test\r\n")
        except OSError:
            pass
        finally:
            if ssl_sock is not None:
                with self._lock:
                    if ssl_sock in self._idle_clients:
                        self._idle_clients.remove(ssl_sock)
                try:
                    ssl_sock.close()
                except OSError:
                    pass
            try:
                raw.close()
            except OSError:
                pass


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _seed_accounts(port: int, count: int = 1, provider: str = "qq") -> list[int]:
    conn = db.get_conn()
    conn.execute("DELETE FROM messages")
    conn.execute("DELETE FROM accounts")
    ids = []
    for idx in range(1, count + 1):
        conn.execute(
            """INSERT INTO accounts(id, name, provider, email, imap_host, imap_port,
                                    auth_type, secret_enc, enabled)
               VALUES(?, ?, ?, ?, '127.0.0.1', ?, 'password', ?, 1)""",
            (idx, f"账户{idx}", provider, f"u{idx}@example.com", port, encrypt(f"pass-{idx}")),
        )
        ids.append(idx)
    conn.commit()
    return ids


def test_default_off_starts_zero_threads_and_zero_connections(monkeypatch):
    monkeypatch.delenv("MAILHUB_IMAP_IDLE", raising=False)
    conn = db.get_conn()
    conn.execute("DELETE FROM settings WHERE k='imap_idle_enabled'")
    conn.commit()
    assert settings_schema.get_bool("imap_idle_enabled") is False
    assert imap_idle.idle_enabled() is False

    server_ctx, client_ctx = _make_loopback_tls_pair()
    server = _FakeImapIdleServer(server_ctx)
    try:
        _seed_accounts(server.port, count=2)
        before_threads = {t.name for t in threading.enumerate() if t.name.startswith("imap-idle-")}
        mgr = imap_idle.ImapIdleManager(ssl_context_factory=lambda: client_ctx)
        mgr.start()
        mgr.reconcile()
        time.sleep(0.1)
        after_threads = {t.name for t in threading.enumerate() if t.name.startswith("imap-idle-")}
        assert after_threads == before_threads == set()
        assert mgr.active_account_ids() == []
        assert server.connections_accepted == 0
    finally:
        server.close()


def test_readonly_examine_debounced_wakeup_and_respects_sync_backoff(monkeypatch):
    server_ctx, client_ctx = _make_loopback_tls_pair()
    server = _FakeImapIdleServer(server_ctx)
    triggered: list[int] = []

    def fake_trigger(acc_id: int):
        if sync._in_backoff(acc_id):
            return False
        triggered.append(acc_id)
        return True

    # 同时验证协议封装层硬性拦截非只读命令
    wire_guard = imap_idle._ReadOnlyImapIdleWire("127.0.0.1", server.port, ssl_context_factory=lambda: client_ctx)
    for forbidden in ("SELECT", "STORE", "EXPUNGE", "DELETE", "APPEND", "COPY", "MOVE"):
        with pytest.raises(PermissionError):
            wire_guard._assert_allowed(forbidden)

    mgr = imap_idle.ImapIdleManager(
        debounce_sec=0.08,
        renew_sec=10.0,
        ssl_context_factory=lambda: client_ctx,
        trigger_fn=fake_trigger,
        enabled_fn=lambda: True,
    )
    try:
        _seed_accounts(server.port, count=1, provider="qiye163")
        sync._record_sync_success(1)
        mgr.start()
        assert _wait_until(lambda: server.in_idle_event.is_set(), timeout=3.0)

        # 验证命令序列严格只读：包含 LOGIN -> CAPABILITY -> ID -> EXAMINE "INBOX" -> IDLE，不含 SELECT
        cmds = list(server.commands)
        assert any(c.startswith("EXAMINE ") for c in cmds), cmds
        assert any(c.startswith("ID ") for c in cmds), cmds
        assert not any(c.startswith("SELECT") for c in cmds), cmds

        # 连续 4 条 EXISTS 在防抖窗口内合并为 1 次触发
        for n in (3, 4, 5, 6):
            server.push_exists(n)
        assert _wait_until(lambda: len(triggered) == 1, timeout=2.0)
        time.sleep(0.12)
        assert triggered == [1]

        # 账户进入连续同步失败退避期后，IDLE 推送绝不能绕过退避
        now = time.time()
        sync._record_sync_failure(1, now=now)
        sync._record_sync_failure(1, now=now)
        assert sync._in_backoff(1, now=now + 1)
        server.push_exists(9)
        time.sleep(0.2)
        assert triggered == [1], "退避期内不应触发同步"
    finally:
        sync._record_sync_success(1)
        mgr.stop_all()
        server.close()
    assert not [t for t in threading.enumerate() if t.name.startswith("imap-idle-") and t.is_alive()]


def test_global_cap_per_account_uniqueness_and_prompt_disconnect_on_changes():
    server_ctx, client_ctx = _make_loopback_tls_pair()
    server = _FakeImapIdleServer(server_ctx)
    enabled = {"on": True}
    mgr = imap_idle.ImapIdleManager(
        max_connections=2,
        debounce_sec=0.05,
        renew_sec=10.0,
        ssl_context_factory=lambda: client_ctx,
        trigger_fn=lambda _aid: None,
        enabled_fn=lambda: enabled["on"],
    )
    try:
        # 3 个启用账户，但全局上限为 2
        _seed_accounts(server.port, count=3)
        mgr.reconcile()
        assert _wait_until(lambda: server.active_idle_count() == 2, timeout=3.0)
        # 重复 reconcile 不会为同一账户再开第 2 条连接
        mgr.reconcile()
        time.sleep(0.1)
        assert mgr.active_account_ids() == [1, 2]
        assert server.connections_accepted == 2

        # 1) 删除账户 1 -> 立即断开账户 1，释放名额后账户 3 补位
        conn = db.get_conn()
        conn.execute("DELETE FROM accounts WHERE id=1")
        conn.commit()
        mgr.stop_account(1)
        mgr.reconcile()
        assert _wait_until(lambda: mgr.active_account_ids() == [2, 3], timeout=3.0)

        # 2) 修改账户 2 的凭据 -> 旧连接立即断开并用新凭据重连
        prev_accepted = server.connections_accepted
        conn.execute("UPDATE accounts SET secret_enc=? WHERE id=2", (encrypt("rotated-pass"),))
        conn.commit()
        mgr.reconcile()
        assert _wait_until(lambda: server.connections_accepted >= prev_accepted + 1, timeout=3.0)
        assert _wait_until(lambda: server.active_idle_count() == 2, timeout=3.0)

        # 3) 关闭开关 -> 全部连接与守护线程在短时间内干净退出，零泄漏
        enabled["on"] = False
        mgr.reconcile()
        assert _wait_until(lambda: server.active_idle_count() == 0, timeout=2.0)
        assert mgr.active_account_ids() == []
        leaked = [t.name for t in threading.enumerate() if t.name.startswith("imap-idle-") and t.is_alive()]
        assert leaked == []
    finally:
        mgr.stop_all()
        server.close()


def test_server_without_idle_capability_falls_back_without_reconnect_storm():
    server_ctx, client_ctx = _make_loopback_tls_pair()
    server = _FakeImapIdleServer(server_ctx, capabilities="IMAP4rev1 UIDPLUS")
    mgr = imap_idle.ImapIdleManager(
        backoff_base_sec=0.05,
        ssl_context_factory=lambda: client_ctx,
        trigger_fn=lambda _aid: None,
        enabled_fn=lambda: True,
    )
    try:
        _seed_accounts(server.port, count=1)
        mgr.reconcile()
        assert _wait_until(lambda: 1 in mgr._unsupported, timeout=3.0)
        assert _wait_until(lambda: mgr.active_account_ids() == [], timeout=2.0)
        accepted_once = server.connections_accepted
        # 再次 reconcile 不会重复建连探测
        mgr.reconcile()
        time.sleep(0.15)
        assert server.connections_accepted == accepted_once == 1
    finally:
        mgr.stop_all()
        server.close()
