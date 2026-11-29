"""RFC 8058 安全一键退订测试：头解析、纯 ASCII/xn--/非 ASCII 降级、SSRF 全矩阵、
计数型 DNS 重绑定防护、本地自签名 TLS 端到端校验、限流/幂等/并发锁，以及令牌零泄漏断言。
"""
from __future__ import annotations

import datetime as dt
import logging
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Self

import httpcore
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient

import app as mailhub_app
import db
import mail_client
import oauth_auth
import unsubscribe
from security import hash_password

ADMIN_PASSWORD = "test-unsubscribe-pass"


# ---------- 本地自签名 TLS HTTP/1.1 测试桩 ----------


def _make_tls_contexts(
    tmp_path: Path,
    san_dns_names: list[str],
    *,
    common_name: str = "list.example.test",
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "MailHub Test CA")])
    now = dt.datetime.now(dt.UTC)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(hours=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    builder = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(hours=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
    )
    if san_dns_names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(n) for n in san_dns_names]),
            critical=False,
        )
    leaf_cert = builder.sign(ca_key, hashes.SHA256())

    ca_pem = tmp_path / "ca.pem"
    cert_pem = tmp_path / "leaf.pem"
    key_pem = tmp_path / "leaf.key"
    ca_pem.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    cert_pem.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_pem.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(certfile=str(cert_pem), keyfile=str(key_pem))

    client_ctx = ssl.create_default_context(cafile=str(ca_pem))
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    client_ctx.verify_mode = ssl.CERT_REQUIRED
    client_ctx.check_hostname = True
    return server_ctx, client_ctx


class _LocalTlsUnsubscribeServer:
    def __init__(
        self,
        server_ctx: ssl.SSLContext,
        *,
        status_line: bytes = b"HTTP/1.1 200 OK",
        extra_headers: list[bytes] | None = None,
        response_body: bytes = b"ok",
        delay_seconds: float = 0.0,
    ) -> None:
        self.server_ctx = server_ctx
        self.status_line = status_line
        self.extra_headers = extra_headers or []
        self.response_body = response_body
        self.delay_seconds = delay_seconds

        self.observed_sni: list[str | None] = []
        self.observed_tls_versions: list[str | None] = []
        self.requests: list[bytes] = []
        self.app_bytes_after_handshake: list[bytes] = []

        def _sni_cb(ssl_sock, server_name, _ctx):
            self.observed_sni.append(server_name)

        self.server_ctx.sni_callback = _sni_cb
        self._lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._lsock.bind(("127.0.0.1", 0))
        self._lsock.listen(5)
        self._lsock.settimeout(0.2)
        self.port = self._lsock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(timeout=3.0)
        self._lsock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                raw_conn, _ = self._lsock.accept()
            except (TimeoutError, OSError):
                continue
            with raw_conn:
                raw_conn.settimeout(3.0)
                try:
                    tls_conn = self.server_ctx.wrap_socket(raw_conn, server_side=True)
                except ssl.SSLError:
                    continue
                with tls_conn:
                    self.observed_tls_versions.append(tls_conn.version())
                    tls_conn.settimeout(1.5)
                    buf = bytearray()
                    try:
                        while b"\r\n\r\n" not in buf and len(buf) < 16384:
                            chunk = tls_conn.recv(4096)
                            if not chunk:
                                break
                            buf.extend(chunk)
                        if b"\r\n\r\n" in buf:
                            head, rest = bytes(buf).split(b"\r\n\r\n", 1)
                            clen = 0
                            for line in head.split(b"\r\n")[1:]:
                                if line.lower().startswith(b"content-length:"):
                                    clen = int(line.split(b":", 1)[1].strip())
                            body = bytearray(rest)
                            while len(body) < clen:
                                chunk = tls_conn.recv(4096)
                                if not chunk:
                                    break
                                body.extend(chunk)
                            full_req = head + b"\r\n\r\n" + bytes(body)
                            self.requests.append(full_req)
                            self.app_bytes_after_handshake.append(full_req)
                        else:
                            self.app_bytes_after_handshake.append(bytes(buf))
                    except (ssl.SSLError, OSError):
                        self.app_bytes_after_handshake.append(bytes(buf))
                        continue

                    if not buf:
                        continue
                    if self.delay_seconds > 0:
                        time.sleep(self.delay_seconds)
                    hdrs = [
                        self.status_line,
                        b"Content-Type: text/plain",
                        f"Content-Length: {len(self.response_body)}".encode("ascii"),
                        b"Connection: close",
                        *self.extra_headers,
                        b"",
                        b"",
                    ]
                    try:
                        tls_conn.sendall(b"\r\n".join(hdrs) + self.response_body)
                    except (ssl.SSLError, OSError):
                        pass


# ---------- 1. 邮件头与 URL/IDN/IP 字面量规则测试 ----------


def test_parse_unsubscribe_headers_ascii_punycode_and_non_ascii_downgrade():
    post = ["List-Unsubscribe=One-Click"]

    # 纯 ASCII 主机名 -> one_click
    assert unsubscribe.parse_unsubscribe_headers(
        ["<https://List.Shop.Example:443/unsub?token=abc#frag>"],
        post,
    ) == ("one_click", "https://list.shop.example/unsub?token=abc")
    assert not unsubscribe.has_punycode_label("list.shop.example")

    # 头里原本就是 xn-- 的 Punycode 标签 -> 按纯 ASCII 接受为 one_click，UI 侧标记国际化域名
    assert unsubscribe.parse_unsubscribe_headers(
        ["<https://XN--FIQS8S.Shop.Example/unsub?token=abc>"],
        ["List-Unsubscribe=One-Click; extra=1"],
    ) == ("one_click", "https://xn--fiqs8s.shop.example/unsub?token=abc")
    assert unsubscribe.has_punycode_label("xn--fiqs8s.shop.example")

    # 含非 ASCII 字符的原始主机名（中文、德语 ß、希腊语 ς）-> 绝不做 IDNA 转换，一律降级 https_link
    for raw_host, expected_host in [
        ("退订.Shop.Example", "退订.shop.example"),
        ("müller-straße.Shop.Example", "müller-straße.shop.example"),
        ("τέλος.Shop.Example", "τέλος.shop.example"),
    ]:
        kind, target = unsubscribe.parse_unsubscribe_headers(
            [f"<https://{raw_host}/unsub?token=abc>"],
            post,
        )
        assert kind == "https_link"
        assert target == f"https://{expected_host}/unsub?token=abc"

    # 无 List-Unsubscribe-Post -> https_link
    assert unsubscribe.parse_unsubscribe_headers(
        ["<https://list.shop.example/unsub?id=1>"],
        [],
    ) == ("https_link", "https://list.shop.example/unsub?id=1")

    # mailto 与 https 并存时优先 https；仅 mailto 时标记 mailto
    assert unsubscribe.parse_unsubscribe_headers(
        ["<mailto:leave@shop.example>, <https://list.shop.example/u?t=1>"],
        post,
    ) == ("one_click", "https://list.shop.example/u?t=1")
    assert unsubscribe.parse_unsubscribe_headers(
        ["<mailto:leave@shop.example?subject=unsubscribe>"],
        post,
    ) == ("mailto", "mailto:leave@shop.example?subject=unsubscribe")

    # RFC 5322 折行长退订链接
    assert unsubscribe.parse_unsubscribe_headers(
        ["<https://list.shop.example/unsub\r\n ?token=folded123>"],
        ["\r\n List-Unsubscribe=One-Click"],
    ) == ("one_click", "https://list.shop.example/unsub?token=folded123")


@pytest.mark.parametrize(
    "bad_uri",
    [
        "<http://list.shop.example/unsub>",                 # 明文 HTTP
        "<https://1.2.3.4/unsub>",                          # IPv4 字面量
        "<https://127.0.0.1/unsub>",                        # 环回 IPv4
        "<https://127.1/unsub>",                            # 简写 IPv4
        "<https://0x7f.0.0.1/unsub>",                       # 十六进制 IPv4
        "<https://2130706433/unsub>",                       # 整数字面量 / 单段主机名
        "<https://0177.0.0.1/unsub>",                       # 八进制 IPv4
        "<https://1.0x/unsub>",                             # 末段 0x（WHATWG 视为 IPv4 数字 0）
        "<https://127.0.0.0X/unsub>",                       # 末段大写 0X
        "<https://[::1]/unsub>",                            # IPv6 字面量
        "<https://[2001:db8::1]/unsub>",                    # IPv6 字面量
        "<https://localhost/unsub>",                        # 单段主机名
        "<https://list.shop.example:8443/unsub>",           # 非 443 端口
        "<https://list.shop.example:0/unsub>",              # 非法端口
        "<https://user:pass@list.shop.example/unsub>",      # userinfo
        "<https://xn--.shop.example/unsub>",                # 空 punycode 标签
        "<https://-bad.shop.example/unsub>",                # 连字符开头
        "<https://evil\uff0fhost.example/unsub>",           # NFKC 全角斜杠走私
        "<javascript:alert(1)>",                            # 危险协议
        "https://list.shop.example/no-angle-brackets",      # 缺少尖括号
        "<https://list.shop.example/" + ("a" * 2100) + ">", # 超长 URL
    ],
)
def test_parse_unsubscribe_headers_rejects_unsafe_uris(bad_uri: str):
    assert unsubscribe.parse_unsubscribe_headers(
        [bad_uri], ["List-Unsubscribe=One-Click"]
    ) == ("", "")


def test_mail_client_parse_message_handles_raw_utf8_smptutf8_unsubscribe_header():
    raw_eml = (
        b"From: Digest <digest@shop.example>\r\n"
        b"To: user@corp.example\r\n"
        b"Subject: Weekly Digest\r\n"
        b"Date: Tue, 05 Nov 2024 10:30:00 +0800\r\n"
        b"Message-ID: <utf8-unsub-1@shop.example>\r\n"
        + "List-Unsubscribe: <https://退订.shop.example/u?t=xyz>\r\n".encode()
        + b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
        b"\r\n"
        b"Hello world.\r\n"
    )
    parsed = mail_client.parse_message(raw_eml)
    assert parsed["unsubscribe"] == 1
    assert parsed["unsubscribe_kind"] == "https_link"
    assert parsed["unsubscribe_target"] == "https://退订.shop.example/u?t=xyz"


# ---------- 2. SSRF 全网段矩阵测试（含 ::ffff: 映射） ----------


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "0.0.0.0",
        "0.1.2.3",
        "10.0.0.1",
        "10.255.255.255",
        "100.64.0.1",
        "100.127.255.254",
        "127.0.0.1",
        "127.255.255.254",
        "169.254.169.254",
        "169.254.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.0.0.1",
        "192.0.2.1",
        "192.88.99.1",
        "192.168.0.1",
        "198.18.0.1",
        "198.19.255.254",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:100.64.0.1",
        "::ffff:169.254.169.254",
        "::ffff:172.16.0.1",
        "::ffff:192.168.1.1",
        "64:ff9b::127.0.0.1",          # NAT64 知名前缀：按内嵌 IPv4 判定
        "64:ff9b::10.0.0.1",
        "64:ff9b::100.64.0.1",
        "64:ff9b::169.254.169.254",
        "64:ff9b::192.168.1.1",
        "64:ff9b::0.0.0.0",
        "64:ff9b::224.0.0.1",
        "64:ff9b:1::10.0.0.1",
        "64:ff9b:1::8.8.8.8",         # 本地 NAT64 前缀映射方式不定：内嵌公网也整段拒绝
        "100::1",
        "2001::1",
        "2001:db8::1",
        "2002:7f00:1::1",
        "3fff::1",                    # RFC 9637 文档前缀
        "3fff:fff:ffff::1",
        "fc00::1",
        "fd12:3456:789a::1",
        "fe80::1",
        "fe80::1%eth0",
        "fec0::1",
        "ff02::1",
    ],
)
def test_ssrf_ip_matrix_blocks_all_non_public_addresses(blocked_ip: str):
    assert not unsubscribe.is_public_ip(blocked_ip)

    def _fake_resolver(_host, port, *_args):
        family = socket.AF_INET6 if ":" in blocked_ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (blocked_ip, port))]

    with pytest.raises(unsubscribe.UnsubscribeBlockedError):
        unsubscribe.resolve_pinned_targets(
            "list.shop.example", 443, resolver=_fake_resolver
        )


@pytest.mark.parametrize(
    "public_ip,expected_connect_ip",
    [
        ("93.184.216.34", "93.184.216.34"),
        ("1.1.1.1", "1.1.1.1"),
        ("::ffff:93.184.216.34", "93.184.216.34"),
        ("2606:2800:220:1:248:1893:25c8:1946", "2606:2800:220:1:248:1893:25c8:1946"),
        # DNS64 合成地址：内嵌公网 IPv4 放行，但仍连 IPv6 地址本身（由 NAT64 网关转换）
        ("64:ff9b::93.184.216.34", "64:ff9b::5db8:d822"),
    ],
)
def test_ssrf_ip_matrix_allows_global_unicast_and_rejects_mixed_records(
    public_ip: str, expected_connect_ip: str
):
    assert unsubscribe.is_public_ip(public_ip)

    def _ok_resolver(_host, port, *_args):
        family = socket.AF_INET6 if ":" in public_ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (public_ip, port))]

    assert unsubscribe.resolve_pinned_targets(
        "list.shop.example", 443, resolver=_ok_resolver
    ) == [(expected_connect_ip, 443)]

    # 混合记录：一条公网 + 一条私网也必须整批拒绝
    def _mixed_resolver(_host, port, *_args):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port)),
        ]

    with pytest.raises(unsubscribe.UnsubscribeBlockedError):
        unsubscribe.resolve_pinned_targets(
            "list.shop.example", 443, resolver=_mixed_resolver
        )


def test_dns64_mixed_records_reject_embedded_private_address():
    """DNS64 网络上一条内嵌公网、一条内嵌私网的合成地址，仍按「任一非公网即整批拒绝」处理。"""

    def _resolver(_host, port, *_args):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("64:ff9b::5db8:d822", port, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("64:ff9b::7f00:1", port, 0, 0)),
        ]

    with pytest.raises(unsubscribe.UnsubscribeBlockedError):
        unsubscribe.resolve_pinned_targets("list.shop.example", 443, resolver=_resolver)


def test_hung_dns_resolution_times_out_within_budget_and_resolves_once():
    """解析器卡死时按 DNS 超时失败（映射为 504），不会无限阻塞，也不会二次解析。"""
    calls = []
    release = threading.Event()

    def _hung_resolver(host, port, *_args):
        calls.append(host)
        release.wait(5.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

    started = time.monotonic()
    try:
        with pytest.raises(unsubscribe.UnsubscribeTimeoutError) as excinfo:
            unsubscribe.execute_one_click(
                "https://list.shop.example/unsub?token=SECRET-TOKEN",
                resolver=_hung_resolver,
                dns_timeout=0.2,
            )
    finally:
        release.set()
    elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert calls == ["list.shop.example"]
    assert "DNS 解析超时" in str(excinfo.value)
    assert "SECRET-TOKEN" not in str(excinfo.value)


def test_dns_timeout_is_capped_by_remaining_total_deadline():
    """DNS 超时不超过总时限：总时限比 DNS 超时更短时，以总时限为准。"""
    release = threading.Event()

    def _hung_resolver(_host, port, *_args):
        release.wait(5.0)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]

    started = time.monotonic()
    try:
        with pytest.raises(unsubscribe.UnsubscribeTimeoutError):
            unsubscribe.execute_one_click(
                "https://list.shop.example/unsub",
                resolver=_hung_resolver,
                dns_timeout=5.0,
                total_timeout=0.2,
            )
    finally:
        release.set()
    assert time.monotonic() - started < 2.0


def test_dns_resolver_errors_pass_through_the_timeout_wrapper():
    def _failing_resolver(*_args):
        raise socket.gaierror("no such host")

    with pytest.raises(unsubscribe.UnsubscribeUpstreamError) as excinfo:
        unsubscribe.resolve_pinned_targets(
            "list.shop.example", 443, resolver=_failing_resolver, timeout=1.0
        )
    assert "DNS 解析失败" in str(excinfo.value)


# ---------- 3. 计数型 DNS 重绑定防护 + 本地自签 TLS 桩端到端测试 ----------


def test_local_tls_e2e_single_dns_lookup_sni_san_body_and_proxy_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 设置无效代理环境变量，验证退订请求完全绕过环境代理
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1")

    server_ctx, client_ctx = _make_tls_contexts(
        tmp_path, ["list.example.test", "xn--fiqs8s.example.test"]
    )
    large_body = b"X" * 16384  # 验证超过 4KB 的响应被安全截断关闭

    with _LocalTlsUnsubscribeServer(
        server_ctx,
        status_line=b"HTTP/1.1 200 OK",
        response_body=large_body,
    ) as srv:
        calls = 0

        def _counting_rebind_resolver(host: str, _port: int, *_args):
            nonlocal calls
            calls += 1
            if calls == 1:
                assert host == "list.example.test"
                return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", srv.port))]
            # 若发生第二次解析，返回非法环回并报错，证明重绑定不可能生效
            raise AssertionError("DNS resolver must not be called more than once")

        res = unsubscribe.execute_one_click(
            "https://list.example.test/unsub?token=e2e_tok_42",
            resolver=_counting_rebind_resolver,
            ip_validator=lambda ip: ip == "127.0.0.1",
            ssl_context=client_ctx,
        )
        assert res.status_code == 200
        assert res.host == "list.example.test"
        assert calls == 1
        assert srv.observed_sni == ["list.example.test"]
        assert srv.observed_tls_versions[0] in ("TLSv1.2", "TLSv1.3")
        assert len(srv.requests) == 1

        raw_req = srv.requests[0]
        head_bytes, body_bytes = raw_req.split(b"\r\n\r\n", 1)
        lines = head_bytes.decode("ascii").split("\r\n")
        assert lines[0] == "POST /unsub?token=e2e_tok_42 HTTP/1.1"
        headers_lower = {
            k.strip().lower(): v.strip()
            for k, v in (line.split(":", 1) for line in lines[1:])
        }
        assert headers_lower["host"] == "list.example.test"
        assert headers_lower["content-type"] == "application/x-www-form-urlencoded"
        assert headers_lower["content-length"] == "26"
        assert body_bytes == b"List-Unsubscribe=One-Click"
        assert len(body_bytes) == 26

        # Punycode xn-- 主机名端到端握手与 Host/SNI 校验
        res_idn = unsubscribe.execute_one_click(
            "https://xn--fiqs8s.example.test/unsub?token=idn_1",
            resolver=lambda _h, _p, *_a: [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", srv.port))
            ],
            ip_validator=lambda ip: ip == "127.0.0.1",
            ssl_context=client_ctx,
        )
        assert res_idn.status_code == 200
        assert res_idn.host == "xn--fiqs8s.example.test"
        assert srv.observed_sni[-1] == "xn--fiqs8s.example.test"


def test_local_tls_san_mismatch_aborts_before_sending_any_request_bytes(tmp_path: Path):
    # 证书 SAN 只有 other.example.test（即使 CN 写成 list.example.test 也不得通过）
    server_ctx, client_ctx = _make_tls_contexts(
        tmp_path,
        ["other.example.test"],
        common_name="list.example.test",
    )
    with _LocalTlsUnsubscribeServer(server_ctx) as srv:
        with pytest.raises(unsubscribe.UnsubscribeUpstreamError) as exc_info:
            unsubscribe.execute_one_click(
                "https://list.example.test/unsub?token=never_sent_secret",
                resolver=lambda _h, _p, *_a: [
                    (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", srv.port))
                ],
                ip_validator=lambda ip: ip == "127.0.0.1",
                ssl_context=client_ctx,
            )
        assert "never_sent_secret" not in str(exc_info.value)
        assert srv.requests == []
        assert all(b == b"" for b in srv.app_bytes_after_handshake)


def test_local_tls_refuses_3xx_redirect(tmp_path: Path):
    server_ctx, client_ctx = _make_tls_contexts(tmp_path, ["list.example.test"])
    with _LocalTlsUnsubscribeServer(
        server_ctx,
        status_line=b"HTTP/1.1 302 Found",
        extra_headers=[b"Location: https://127.0.0.1/internal?leak=secret_redirect_tok"],
    ) as srv:
        with pytest.raises(unsubscribe.UnsubscribeUpstreamError) as exc_info:
            unsubscribe.execute_one_click(
                "https://list.example.test/unsub?token=secret_redirect_tok",
                resolver=lambda _h, _p, *_a: [
                    (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", srv.port))
                ],
                ip_validator=lambda ip: ip == "127.0.0.1",
                ssl_context=client_ctx,
            )
        assert exc_info.value.status_code == 302
        assert "拒绝跟随 HTTP 302 重定向" in exc_info.value.reason
        assert "secret_redirect_tok" not in str(exc_info.value)


# ---------- 4. FastAPI 接口、区分式 409 错误码、限流/幂等与令牌零泄漏断言 ----------


@pytest.fixture()
def unsub_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "unsub_api.db"
    monkeypatch.setattr(db, "DB_PATH", str(db_file))
    db._local.conn = None
    db._local.path = None
    db.init_db()
    oauth_auth.init_oauth_db()
    db.set_setting("admin_hash", hash_password(ADMIN_PASSWORD))
    unsubscribe.throttle.reset()

    conn = db.get_conn()
    conn.execute(
        "INSERT INTO accounts(name, provider, email, imap_host, imap_port, created_ts) "
        "VALUES('Main','custom','u@corp.example','imap.corp.example',993,1700000000)"
    )
    conn.commit()

    client = TestClient(mailhub_app.app, base_url="https://testserver")
    resp = client.post("/api/login", json={"password": ADMIN_PASSWORD})
    assert resp.status_code == 200
    yield client
    unsubscribe.throttle.reset()


def _insert_msg(
    *,
    uid: int,
    category: str = "订阅",
    risk_level: str = "none",
    unsubscribe_flag: int = 1,
    unsubscribe_kind: str = "one_click",
    unsubscribe_target: str = "https://list.example.test/private/path/99?token=SUPER_SECRET_TOKEN_XYZ",
    unsubscribed_ts: float = 0.0,
) -> int:
    conn = db.get_conn()
    cur = conn.execute(
        """INSERT INTO messages(
               account_id, uid, msg_id, subject, sender_name, sender_addr,
               date_ts, snippet, body_text, category, risk_level,
               unsubscribe, unsubscribe_kind, unsubscribe_target, unsubscribed_ts, created_ts
           ) VALUES (1,?,?,?,?,?,1700000100,'snip','body',?,?,?,?,?,?,1700000100)""",
        (
            uid,
            f"<m-{uid}@shop.example>",
            f"Newsletter #{uid}",
            "Shop Weekly",
            "news@shop.example",
            category,
            risk_level,
            unsubscribe_flag,
            unsubscribe_kind,
            unsubscribe_target,
            unsubscribed_ts,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_api_unsubscribe_confirm_vs_in_progress_409_and_idempotency(
    unsub_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    msg_id = _insert_msg(uid=101)

    # 1) 未传 confirmed=true -> 409 code=confirm_required，不写审计
    r_unconfirmed = unsub_client.post(f"/api/messages/{msg_id}/unsubscribe", json={"confirmed": False})
    assert r_unconfirmed.status_code == 409
    assert r_unconfirmed.json()["detail"]["code"] == "confirm_required"
    assert db.get_conn().execute("SELECT COUNT(*) c FROM audit_log").fetchone()["c"] == 0

    # 2) 并发冲突 -> 409 code=in_progress（与 confirm_required 明确区分）
    entered = threading.Event()
    release = threading.Event()
    exec_calls = []

    def _slow_exec(url: str) -> unsubscribe.UnsubscribeResponse:
        exec_calls.append(url)
        entered.set()
        release.wait(timeout=5.0)
        return unsubscribe.UnsubscribeResponse(status_code=204, host="list.example.test")

    monkeypatch.setattr(unsubscribe, "execute_one_click", _slow_exec)

    first_res: dict = {}

    def _run_first():
        with TestClient(mailhub_app.app, base_url="https://testserver") as c2:
            c2.cookies.update(unsub_client.cookies)
            resp = c2.post(f"/api/messages/{msg_id}/unsubscribe", json={"confirmed": True})
            first_res["status"] = resp.status_code
            first_res["json"] = resp.json()

    worker = threading.Thread(target=_run_first)
    worker.start()
    assert entered.wait(timeout=3.0)

    r_conflict = unsub_client.post(f"/api/messages/{msg_id}/unsubscribe", json={"confirmed": True})
    assert r_conflict.status_code == 409
    assert r_conflict.json()["detail"]["code"] == "in_progress"
    assert r_conflict.json()["detail"]["code"] != r_unconfirmed.json()["detail"]["code"]

    release.set()
    worker.join(timeout=5.0)
    assert first_res["status"] == 200
    assert first_res["json"]["already_unsubscribed"] is False
    assert first_res["json"]["host"] == "list.example.test"
    assert first_res["json"]["unsubscribed_ts"] > 0
    assert len(exec_calls) == 1

    # 3) 再次点击同一封 -> 200 幂等返回，不再发网络请求，也不再新增审计
    r_repeat = unsub_client.post(f"/api/messages/{msg_id}/unsubscribe", json={"confirmed": True})
    assert r_repeat.status_code == 200
    assert r_repeat.json()["already_unsubscribed"] is True
    assert r_repeat.json()["unsubscribed_ts"] == first_res["json"]["unsubscribed_ts"]
    assert len(exec_calls) == 1

    detail = unsub_client.get(f"/api/messages/{msg_id}").json()
    assert detail["unsubscribe_kind"] == "one_click"
    assert detail["unsubscribed_ts"] == first_res["json"]["unsubscribed_ts"]

    audits = db.get_conn().execute(
        "SELECT action, tier, allowed, reversible, reason FROM audit_log WHERE action='unsubscribe'"
    ).fetchall()
    assert len(audits) == 1
    assert audits[0]["tier"] == "C"
    assert audits[0]["allowed"] == 1
    assert audits[0]["reversible"] == 0
    assert "HTTP 204" in audits[0]["reason"]


def test_api_unsubscribe_risky_blocked_and_unsupported_kinds(unsub_client: TestClient):
    risky_id = _insert_msg(uid=201, risk_level="high")
    susp_id = _insert_msg(uid=202, category="可疑")
    link_id = _insert_msg(
        uid=203,
        unsubscribe_kind="https_link",
        unsubscribe_target="https://list.example.test/page",
    )
    mailto_id = _insert_msg(
        uid=204,
        unsubscribe_kind="mailto",
        unsubscribe_target="mailto:leave@shop.example",
    )

    for mid in (risky_id, susp_id):
        resp = unsub_client.post(f"/api/messages/{mid}/unsubscribe", json={"confirmed": True})
        assert resp.status_code == 403
        assert "禁止自动退订" in resp.json()["detail"]

    for mid in (link_id, mailto_id):
        resp = unsub_client.post(f"/api/messages/{mid}/unsubscribe", json={"confirmed": True})
        assert resp.status_code == 400

    assert unsub_client.post("/api/messages/999999/unsubscribe", json={"confirmed": True}).status_code == 404


def test_api_unsubscribe_failure_cooldown_and_global_rate_limit(
    unsub_client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    now_box = [1700001000.0]
    custom_throttle = unsubscribe.UnsubscribeThrottle(clock=lambda: now_box[0])
    monkeypatch.setattr(unsubscribe, "throttle", custom_throttle)

    msg_fail = _insert_msg(uid=301)
    monkeypatch.setattr(
        unsubscribe,
        "execute_one_click",
        lambda _url: (_ for _ in ()).throw(
            unsubscribe.UnsubscribeUpstreamError("list.example.test", "HTTP 500", status_code=500)
        ),
    )
    r1 = unsub_client.post(f"/api/messages/{msg_fail}/unsubscribe", json={"confirmed": True})
    assert r1.status_code == 502

    # 10 秒冷却期内重试同一封 -> 429 + Retry-After
    now_box[0] += 3.0
    r_cool = unsub_client.post(f"/api/messages/{msg_fail}/unsubscribe", json={"confirmed": True})
    assert r_cool.status_code == 429
    assert int(r_cool.headers["Retry-After"]) == 7

    # 过了 10 秒冷却后可再次尝试；连续触发满 60 秒 10 次上限后第 11 次返回 429
    now_box[0] += 11.0
    monkeypatch.setattr(
        unsubscribe,
        "execute_one_click",
        lambda _url: unsubscribe.UnsubscribeResponse(status_code=200, host="list.example.test"),
    )
    custom_throttle.reset()
    mids = [_insert_msg(uid=400 + i) for i in range(11)]
    for mid in mids[:10]:
        ok_resp = unsub_client.post(f"/api/messages/{mid}/unsubscribe", json={"confirmed": True})
        assert ok_resp.status_code == 200
    over_resp = unsub_client.post(f"/api/messages/{mids[10]}/unsubscribe", json={"confirmed": True})
    assert over_resp.status_code == 429
    assert int(over_resp.headers["Retry-After"]) >= 1


def test_token_and_path_never_leak_to_logs_audit_or_error_responses(
    unsub_client: TestClient,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    secret_path = "/secret-unsub-path-8848"
    secret_token = "ULTRA_SECRET_QUERY_TOKEN_991122"
    full_url = f"https://list.example.test{secret_path}?token={secret_token}&u=alice"

    caplog.set_level(logging.DEBUG)

    # 场景 A：本地真实 TLS 桩返回 302 且 Location 头故意回显 secret_token（验证 httpcore DEBUG 也不泄漏）
    server_ctx, client_ctx = _make_tls_contexts(tmp_path, ["list.example.test"])
    with _LocalTlsUnsubscribeServer(
        server_ctx,
        status_line=b"HTTP/1.1 302 Found",
        extra_headers=[f"Location: https://evil.example/next?tok={secret_token}".encode("ascii")],
    ) as srv:
        m_302 = _insert_msg(uid=501, unsubscribe_target=full_url)
        orig_exec = unsubscribe.execute_one_click
        monkeypatch.setattr(
            unsubscribe,
            "execute_one_click",
            lambda u: orig_exec(
                u,
                resolver=lambda _h, _p, *_a: [
                    (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", srv.port))
                ],
                ip_validator=lambda ip: ip == "127.0.0.1",
                ssl_context=client_ctx,
            ),
        )
        r_302 = unsub_client.post(f"/api/messages/{m_302}/unsubscribe", json={"confirmed": True})
        assert r_302.status_code == 502
        assert "拒绝跟随 HTTP 302 重定向" in r_302.json()["detail"]
        assert secret_token not in r_302.text
        assert secret_path not in r_302.text

    # 逐类测试 SSRF 拦截(403)、TLS 失败(502)、超时(504)
    bad_dir = tmp_path / "mismatch"
    bad_dir.mkdir(exist_ok=True)
    bad_s_ctx, bad_c_ctx = _make_tls_contexts(bad_dir, ["wrong.example.test"])
    with _LocalTlsUnsubscribeServer(bad_s_ctx) as bad_srv:
        m_tls = _insert_msg(uid=502, unsubscribe_target=full_url)
        monkeypatch.setattr(
            unsubscribe,
            "execute_one_click",
            lambda u: orig_exec(
                u,
                resolver=lambda _h, _p, *_a: [
                    (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", bad_srv.port))
                ],
                ip_validator=lambda ip: ip == "127.0.0.1",
                ssl_context=bad_c_ctx,
            ),
        )
        r_tls = unsub_client.post(f"/api/messages/{m_tls}/unsubscribe", json={"confirmed": True})
        assert r_tls.status_code == 502
        assert secret_token not in r_tls.text
        assert secret_path not in r_tls.text

    # 场景 C：SSRF 拦截 -> 403
    m_ssrf = _insert_msg(uid=503, unsubscribe_target=full_url)
    monkeypatch.setattr(
        unsubscribe,
        "execute_one_click",
        lambda u: orig_exec(
            u,
            resolver=lambda _h, p, *_a: [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("169.254.169.254", p))
            ],
        ),
    )
    r_ssrf = unsub_client.post(f"/api/messages/{m_ssrf}/unsubscribe", json={"confirmed": True})
    assert r_ssrf.status_code == 403
    assert secret_token not in r_ssrf.text
    assert secret_path not in r_ssrf.text

    # 场景 D：超时 -> 504
    m_timeout = _insert_msg(uid=504, unsubscribe_target=full_url)
    monkeypatch.setattr(
        unsubscribe,
        "execute_one_click",
        lambda u: orig_exec(
            u,
            resolver=lambda _h, _p, *_a: (_ for _ in ()).throw(TimeoutError("dns slow")),
        ),
    )
    r_timeout = unsub_client.post(f"/api/messages/{m_timeout}/unsubscribe", json={"confirmed": True})
    assert r_timeout.status_code == 504
    assert secret_token not in r_timeout.text
    assert secret_path not in r_timeout.text

    # 汇总断言：应用日志与 audit_log 全表均不含任何路径或查询串令牌，且均只记录 list.example.test
    assert secret_token not in caplog.text
    assert secret_path not in caplog.text
    audit_rows = db.get_conn().execute("SELECT reason, undo_payload FROM audit_log").fetchall()
    assert len(audit_rows) >= 4
    for row in audit_rows:
        assert secret_token not in (row["reason"] or "")
        assert secret_path not in (row["reason"] or "")
        assert secret_token not in (row["undo_payload"] or "")
        assert "list.example.test" in (row["reason"] or "")


# ---------- 出站后协议 / 读写错误的受控映射（httpcore 1.x 没有 HTTPError 基类） ----------


def _public_resolver(_host, port, *_args):
    return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port))]


@pytest.mark.parametrize(
    "failure",
    [
        httpcore.ReadError("peer reset"),
        httpcore.WriteError("broken pipe"),
        httpcore.RemoteProtocolError("illegal header line: bytearray(b'Location https://x.example/u?token=LEAK')"),
        httpcore.LocalProtocolError("bad request"),
        ValueError("unexpected"),
    ],
)
def test_protocol_and_io_failures_after_connect_map_to_token_free_upstream_error(monkeypatch, failure):
    def _boom(self, request):
        raise failure

    monkeypatch.setattr(httpcore.ConnectionPool, "handle_request", _boom)
    with pytest.raises(unsubscribe.UnsubscribeUpstreamError) as info:
        unsubscribe.execute_one_click(
            "https://list.shop.example/unsub?token=LEAK", resolver=_public_resolver
        )
    assert info.value.reason == "上游响应协议异常"
    assert info.value.host == "list.shop.example"
    assert "LEAK" not in str(info.value)
    # 异常链必须被切断，traceback 里看不到含响应头原文的底层异常
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_default_tls_context_never_falls_back_to_common_name():
    ctx = unsubscribe.build_default_ssl_context()
    assert ctx.hostname_checks_common_name is False
    assert ctx.check_hostname is True
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
