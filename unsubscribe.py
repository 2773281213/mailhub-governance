"""RFC 8058 安全一键退订（List-Unsubscribe-Post: List-Unsubscribe=One-Click）。

安全边界：
- 仅在同时具备 `List-Unsubscribe: <https://...>` 与 `List-Unsubscribe-Post: List-Unsubscribe=One-Click`
  且主机名为纯 ASCII 域名（含已编码的 `xn--` Punycode 标签）时提供 `one_click`；
- 原始含非 ASCII 字符的国际化主机名不做 IDNA 转换，一律降级为只读 `https_link`；
- 拒绝 IP 字面量（IPv4/IPv6/整数/十六进制）、非 `https`、含账号密码、非 443 端口的 URL；
- 出站请求强制绕过系统/环境变量代理：仅解析一次 DNS（受独立超时与总时限约束），逐个校验返回
  IP 均为公网全局单播地址（`::ffff:` 映射与 RFC 6052 NAT64 知名前缀 `64:ff9b::/96` 均解出内嵌
  IPv4 后按 IPv4 规则校验），随后按已校验的固定 IP 建立 TCP 连接，TLSv1.2+ 握手使用原始
  `ascii_host` 发送 SNI 并严格校验 SAN 证书，握手通过后才发送固定 26 字节请求体；
- 不跟随任何 `3xx` 重定向；只以最终状态行为准（跳过 1xx 临时响应），不读取响应体；
- 审计、日志、异常消息与 HTTP 响应中只允许出现 `ascii_host`，绝不暴露路径或查询串中的退订令牌。
"""
from __future__ import annotations

import contextvars
import ipaddress
import logging
import math
import re
import socket
import ssl
import threading
import time
import typing
import unicodedata
from dataclasses import dataclass

import httpcore

logger = logging.getLogger("mailhub.unsubscribe")

UNSUBSCRIBE_ONE_CLICK_BODY = b"List-Unsubscribe=One-Click"
UNSUBSCRIBE_CONTENT_TYPE = "application/x-www-form-urlencoded"
UNSUBSCRIBE_USER_AGENT = "MailHub-Unsubscribe/1.0"

MAX_UNSUBSCRIBE_URL_LEN = 2048
MAX_MAILTO_LEN = 512
DEFAULT_DNS_TIMEOUT = 5.0
DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_IO_TIMEOUT = 5.0
DEFAULT_TOTAL_TIMEOUT = 10.0

GLOBAL_MAX_REQUESTS = 10
GLOBAL_WINDOW_SECONDS = 60.0
FAILURE_COOLDOWN_SECONDS = 10.0

_ANGLE_TOKEN_RE = re.compile(r"<([^<>]+)>")
_FOLD_WS_RE = re.compile(r"(?:\r\n|\r|\n)[ \t]+")
_ASCII_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
# 末段是纯数字或 0x 十六进制（含不带数字的 "0x"，WHATWG URL 把它当作 IPv4 数字 0）即视为 IP 字面量
_NUMERIC_TLD_RE = re.compile(r"^(?:[0-9]+|0[xX][0-9a-fA-F]*)$")

# 显式阻断的非公网 / 保留 / 特殊用途网段（与 Kotlin OneClickUnsubscribe 逐条对齐）
_BLOCKED_IPV4_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),          # 当前网络 / 未指定
    ipaddress.ip_network("10.0.0.0/8"),         # RFC 1918 私网
    ipaddress.ip_network("100.64.0.0/10"),      # RFC 6598 运营商级 NAT (CGNAT)
    ipaddress.ip_network("127.0.0.0/8"),        # 环回
    ipaddress.ip_network("169.254.0.0/16"),     # 链路本地 / 云元数据 169.254.169.254
    ipaddress.ip_network("172.16.0.0/12"),      # RFC 1918 私网
    ipaddress.ip_network("192.0.0.0/24"),       # IETF 协议保留
    ipaddress.ip_network("192.0.2.0/24"),       # TEST-NET-1
    ipaddress.ip_network("192.88.99.0/24"),     # 6to4 中继任播（已废弃）
    ipaddress.ip_network("192.168.0.0/16"),     # RFC 1918 私网
    ipaddress.ip_network("198.18.0.0/15"),      # 基准测试网段
    ipaddress.ip_network("198.51.100.0/24"),    # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),     # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),        # 组播
    ipaddress.ip_network("240.0.0.0/4"),        # 保留及有限广播 255.255.255.255
)

_BLOCKED_IPV6_NETWORKS = (
    ipaddress.ip_network("::/96"),              # 含 ::、::1 与兼容映射
    ipaddress.ip_network("64:ff9b:1::/48"),     # RFC 8215 本地 NAT64 前缀（映射方式不定，整段拒绝）
    ipaddress.ip_network("100::/64"),           # RFC 6666 丢弃前缀
    ipaddress.ip_network("2001::/23"),          # IETF 协议分配（含 2001::/32 Teredo）
    ipaddress.ip_network("2001:db8::/32"),      # 文档示例前缀
    ipaddress.ip_network("2002::/16"),          # 6to4 隧道前缀
    ipaddress.ip_network("3fff::/20"),          # RFC 9637 文档示例前缀（显式列出，不依赖标准库版本）
    ipaddress.ip_network("fc00::/7"),           # 唯一本地地址 (ULA)
    ipaddress.ip_network("fe80::/10"),          # 链路本地地址
    ipaddress.ip_network("fec0::/10"),          # 已废弃站点本地地址
    ipaddress.ip_network("ff00::/8"),           # 组播
)

# RFC 6052 NAT64 知名前缀：IPv6-only 网络（DNS64 / 464XLAT）会把只有 A 记录的域名合成成
# 64:ff9b::a.b.c.d。不能整段拒绝（否则这类网络上的退订全部失败），而是取出低 32 位内嵌的
# IPv4 按 IPv4 规则校验：内嵌私网 / 环回 / 元数据地址照样拒绝。连接时仍连这个 IPv6 地址，由网关转换。
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")

_in_unsubscribe_http: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mailhub_in_unsubscribe_http", default=False
)


class _HttpcoreTraceSilenceFilter(logging.Filter):
    """屏蔽退订请求期间 httpcore 的 DEBUG 跟踪日志，防止响应头（如 Location）泄漏退订令牌。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _in_unsubscribe_http.get()


_trace_filter = _HttpcoreTraceSilenceFilter()
for _logger_name in ("httpcore", "httpcore.http11", "httpcore.connection"):
    logging.getLogger(_logger_name).addFilter(_trace_filter)


# ---------- 异常定义（消息只允许含 ascii_host，绝不含路径或查询串） ----------


class UnsubscribeError(Exception):
    """一键退订基础异常；只携带脱敏后的主机名与原因说明。"""

    def __init__(self, host: str, reason: str):
        self.host = host
        self.reason = reason
        super().__init__(f"{host}: {reason}" if host else reason)


class UnsubscribeInvalidUrlError(UnsubscribeError):
    """退订 URL 不符合 RFC 8058 安全一键退订格式。"""


class UnsubscribeBlockedError(UnsubscribeError):
    """安全策略拦截（如 DNS 解析到私网/保留 IP）。"""


class UnsubscribeTimeoutError(UnsubscribeError):
    """连接或读取退订服务器超时。"""


class UnsubscribeUpstreamError(UnsubscribeError):
    """退订服务器返回非 2xx、3xx 重定向、TLS 校验失败或连接失败。"""

    def __init__(self, host: str, reason: str, *, status_code: int = 0):
        super().__init__(host, reason)
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedOneClickUrl:
    url: str
    ascii_host: str
    port: int
    target: str


@dataclass(frozen=True)
class UnsubscribeResponse:
    status_code: int
    host: str


# ---------- 原始邮件头 UTF-8 提取（与 Kotlin MimeHeaders 逐行对齐） ----------


def _line_end(raw: bytes, start: int, end: int) -> int:
    idx = start
    while idx < end:
        b = raw[idx]
        if b == 0x0A:
            return idx + 1
        if b == 0x0D:
            return idx + 2 if (idx + 1 < end and raw[idx + 1] == 0x0A) else idx + 1
        idx += 1
    return end


def _matches_header_line(raw: bytes, start: int, end: int) -> bool:
    if start >= end:
        return False
    first = raw[start]
    if first in (0x20, 0x09):
        return True
    if raw[start:end].startswith(b"From "):
        return True
    idx = start
    while idx < end:
        b = raw[idx]
        if not (0x21 <= b <= 0x39 or 0x3B <= b <= 0x7E):
            break
        idx += 1
    return idx < end and raw[idx] == 0x3A


def extract_unsubscribe_raw_headers(raw_bytes: bytes) -> tuple[list[str], list[str]]:
    """从原始 RFC 5322 字节流提取 `List-Unsubscribe` 与 `List-Unsubscribe-Post` 头（UTF-8 解码）。

    Python 默认 `compat32` 策略会把头部中的原始 UTF-8 字节（RFC 6532 SMTPUTF8）替换成
    U+FFFD；这里直接按相同头部边界切分并以 UTF-8 解码（非法字节置 U+FFFD 后在解析阶段拒绝），
    保证含非 ASCII 主机名的退订头在 Python 与 Kotlin 双端得到完全一致的降级结果。
    """
    end = len(raw_bytes)
    pos = 0
    raw_lines: list[bytes] = []
    while pos < end:
        le = _line_end(raw_bytes, pos, end)
        if not _matches_header_line(raw_bytes, pos, le):
            break
        raw_lines.append(raw_bytes[pos:le])
        pos = le

    if len(raw_lines) > 1 and raw_lines[-1].startswith(b"From "):
        raw_lines.pop()

    list_unsub: list[str] = []
    list_unsub_post: list[str] = []
    last_name = ""
    last_chunks: list[bytes] = []

    def _flush():
        nonlocal last_name, last_chunks
        if not last_name:
            return
        key = last_name.lower()
        if key in ("list-unsubscribe", "list-unsubscribe-post"):
            first_line = last_chunks[0]
            colon = first_line.find(b":")
            merged = first_line[colon + 1:] + b"".join(last_chunks[1:])
            trimmed = merged.lstrip(b" \t\r\n").rstrip(b"\r\n")
            decoded = trimmed.decode("utf-8", errors="replace")
            if key == "list-unsubscribe":
                list_unsub.append(decoded)
            else:
                list_unsub_post.append(decoded)
        last_name = ""
        last_chunks = []

    for idx, line in enumerate(raw_lines):
        first = line[0]
        if first in (0x20, 0x09):
            if not last_name:
                continue
            last_chunks.append(line)
            continue
        _flush()
        if line.startswith(b"From "):
            if idx == 0:
                continue
            if idx == len(raw_lines) - 1:
                break
            continue
        colon = line.find(b":")
        if colon <= 0:
            continue
        last_name = line[:colon].decode("ascii", errors="replace")
        last_chunks = [line]

    _flush()
    return list_unsub, list_unsub_post


# ---------- URL 与退订头解析 ----------


def _has_forbidden_char(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code <= 0x20 or code == 0x7F or ch == "\ufffd" or ch.isspace():
            return True
        # 拒绝双向文本覆盖控制符，防止同形/倒序欺骗
        if 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069:
            return True
    return False


def _is_one_click_post_header(value: str) -> bool:
    if not value or "\ufffd" in value:
        return False
    unfolded = _FOLD_WS_RE.sub(" ", value)
    first_param = unfolded.split(";", 1)[0].strip(" \t\r\n").lower()
    return first_param == "list-unsubscribe=one-click"


def _is_valid_ascii_hostname(host_lower: str) -> bool:
    if not host_lower or len(host_lower) > 253:
        return False
    if host_lower.startswith(".") or host_lower.endswith(".") or ".." in host_lower:
        return False
    labels = host_lower.split(".")
    if len(labels) < 2:
        return False
    if _NUMERIC_TLD_RE.match(labels[-1]):
        return False
    for label in labels:
        if len(label) < 1 or len(label) > 63:
            return False
        if not _ASCII_LABEL_RE.match(label):
            return False
        if label.startswith("xn--") and len(label) < 5:
            return False
    return True


def _normalize_non_ascii_hostname(host_raw: str) -> str | None:
    """校验含非 ASCII 字符的原始主机名（仅用于只读 https_link 降级展示，绝不做 IDNA 转换）。"""
    if not host_raw or len(host_raw) > 253:
        return None
    if host_raw.startswith(".") or host_raw.endswith(".") or ".." in host_raw:
        return None
    nfkc = unicodedata.normalize("NFKC", host_raw)
    for bad in "/?#@:\\[]% \t\r\n":
        if bad in host_raw or bad in nfkc:
            return None
    for ch in host_raw:
        code = ord(ch)
        if code < 128 and not (
            "a" <= ch <= "z" or "A" <= ch <= "Z" or "0" <= ch <= "9" or ch in ".-"
        ):
            return None
    labels = host_raw.split(".")
    if len(labels) < 2:
        return None
    if _NUMERIC_TLD_RE.match(labels[-1]):
        return None
    for label in labels:
        if len(label) < 1 or len(label) > 63:
            return None
        if label.startswith("-") or label.endswith("-"):
            return None
    return "".join(ch.lower() if ord(ch) < 128 else ch for ch in host_raw)


def _classify_https_candidate(token: str, *, has_one_click_post: bool) -> tuple[str, str] | None:
    if len(token) > MAX_UNSUBSCRIBE_URL_LEN:
        return None
    after_scheme = token[8:].split("#", 1)[0]
    if not after_scheme:
        return None

    slash = after_scheme.find("/")
    qmark = after_scheme.find("?")
    if slash >= 0 and qmark >= 0:
        delim = min(slash, qmark)
    elif slash >= 0:
        delim = slash
    elif qmark >= 0:
        delim = qmark
    else:
        delim = len(after_scheme)

    netloc = after_scheme[:delim]
    rest = after_scheme[delim:]
    if not netloc:
        return None
    if any(ch in netloc for ch in "@\\[]"):
        return None
    if netloc.count(":") > 1:
        return None
    if ":" in netloc:
        host_raw, port_str = netloc.split(":", 1)
        if port_str != "443":
            return None
    else:
        host_raw = netloc

    if not rest:
        path_query = "/"
    elif rest.startswith("?"):
        path_query = "/" + rest
    else:
        path_query = rest

    if _has_forbidden_char(path_query):
        return None

    if all(ord(ch) < 128 for ch in host_raw):
        ascii_host = host_raw.lower()
        if not _is_valid_ascii_hostname(ascii_host):
            return None
        normalized = f"https://{ascii_host}{path_query}"
        if len(normalized) > MAX_UNSUBSCRIBE_URL_LEN:
            return None
        path_is_ascii = all(0x21 <= ord(ch) <= 0x7E for ch in path_query)
        if has_one_click_post and path_is_ascii:
            return ("one_click", normalized)
        return ("https_link", normalized)

    # 含非 ASCII 字符的国际化主机名：一律降级为只读 https_link，不做 IDNA 转换
    non_ascii_host = _normalize_non_ascii_hostname(host_raw)
    if not non_ascii_host:
        return None
    normalized = f"https://{non_ascii_host}{path_query}"
    if len(normalized) > MAX_UNSUBSCRIBE_URL_LEN:
        return None
    return ("https_link", normalized)


def _classify_mailto_candidate(token: str) -> str | None:
    if len(token) > MAX_MAILTO_LEN:
        return None
    rest = token[7:]
    if not rest:
        return None
    addr = rest.split("?", 1)[0]
    if "@" not in addr or addr.startswith("@") or addr.endswith("@"):
        return None
    if any(ch in addr for ch in "<>\"'\\"):
        return None
    return "mailto:" + rest


def parse_unsubscribe_headers(
    list_unsub_values: list[str],
    list_unsub_post_values: list[str],
) -> tuple[str, str]:
    """解析 `List-Unsubscribe` 与 `List-Unsubscribe-Post`，返回 `(kind, target)`。

    `kind` 取值：`'one_click' | 'https_link' | 'mailto' | ''`。
    优先采用第一个合法 `https://` URI；无合法 `https://` 时才回退采用第一个合法 `mailto:`。
    """
    has_post = any(_is_one_click_post_header(v) for v in (list_unsub_post_values or []))
    mailto_fallback = ""

    for header_val in list_unsub_values or []:
        if not header_val:
            continue
        for match in _ANGLE_TOKEN_RE.finditer(header_val):
            candidate = _FOLD_WS_RE.sub("", match.group(1)).strip(" \t\r\n")
            if not candidate or _has_forbidden_char(candidate):
                continue
            lower_prefix = candidate[:8].lower()
            if lower_prefix == "https://":
                classified = _classify_https_candidate(candidate, has_one_click_post=has_post)
                if classified is not None:
                    return classified
            elif lower_prefix.startswith("mailto:") and not mailto_fallback:
                valid_mailto = _classify_mailto_candidate(candidate)
                if valid_mailto is not None:
                    mailto_fallback = valid_mailto

    if mailto_fallback:
        return ("mailto", mailto_fallback)
    return ("", "")


def validate_one_click_url(url: str) -> ParsedOneClickUrl:
    """严格校验 `one_click` 执行目标 URL，仅接受纯 ASCII 主机名与默认 443 端口。"""
    if not url or _has_forbidden_char(url) or len(url) > MAX_UNSUBSCRIBE_URL_LEN:
        raise UnsubscribeInvalidUrlError("", "退订地址格式不合法")
    classified = (
        _classify_https_candidate(url, has_one_click_post=True)
        if url[:8].lower() == "https://"
        else None
    )
    if classified is None or classified[0] != "one_click":
        raise UnsubscribeInvalidUrlError("", "退订地址不满足安全一键退订要求")
    normalized = classified[1]
    without_scheme = normalized[8:]
    slash = without_scheme.find("/")
    ascii_host = without_scheme[:slash]
    target = without_scheme[slash:]
    return ParsedOneClickUrl(
        url=normalized,
        ascii_host=ascii_host,
        port=443,
        target=target,
    )


def extract_ascii_host(url: str) -> str:
    """从退订 URL 安全提取纯 ASCII 主机名；不合法或非纯 ASCII 时返回空串。"""
    try:
        return validate_one_click_url(url).ascii_host
    except UnsubscribeInvalidUrlError:
        return ""


def has_punycode_label(host: str) -> bool:
    """判断主机名是否包含 `xn--` 国际化域名标签（UI 提示核对，不做 Unicode 解码）。"""
    if not host:
        return False
    return any(label.startswith("xn--") for label in host.lower().split("."))


# ---------- 公网 IP 校验（SSRF 防护） ----------


def _is_public_ipv4(v4: ipaddress.IPv4Address) -> bool:
    for net in _BLOCKED_IPV4_NETWORKS:
        if v4 in net:
            return False
    return not (not v4.is_global or v4.is_private or v4.is_loopback or v4.is_link_local or v4.is_multicast or v4.is_reserved or v4.is_unspecified)


def is_public_ip(ip_text: str) -> bool:
    """判断 IP 字符串是否为允许出站直连的公网全局单播地址（含 `::ffff:` 与 NAT64 知名前缀解包）。"""
    if not ip_text or "%" in ip_text:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_text)
    except ValueError:
        return False

    if isinstance(ip_obj, ipaddress.IPv4Address):
        return _is_public_ipv4(ip_obj)

    # ::ffff:a.b.c.d 映射地址先解包还原为 IPv4 校验
    if ip_obj.ipv4_mapped is not None:
        return _is_public_ipv4(ip_obj.ipv4_mapped)

    # 64:ff9b::a.b.c.d（RFC 6052 知名前缀）取低 32 位内嵌 IPv4 校验
    if ip_obj in _NAT64_WELL_KNOWN_PREFIX:
        return _is_public_ipv4(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))

    for net in _BLOCKED_IPV6_NETWORKS:
        if ip_obj in net:
            return False

    return not (not ip_obj.is_global or ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified or ip_obj.is_site_local)


def _resolve_with_timeout(resolver, ascii_host: str, port: int, timeout: float):
    """在守护线程里调用一次解析器，最多等待 `timeout` 秒。

    `getaddrinfo` 本身没有超时参数，递归解析器无响应时会一直阻塞。这里用守护线程而不是线程池：
    线程池的工作线程会在解释器退出时被等待，卡死的解析会拖住服务关闭；守护线程不会。
    超时后不再等待也不重试，迟到的结果直接丢弃——整个请求仍然只解析一次。
    """
    outcome: dict[str, typing.Any] = {}
    done = threading.Event()

    def _run() -> None:
        try:
            outcome["infos"] = resolver(ascii_host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except BaseException as exc:  # noqa: BLE001 - 原样转交给调用线程处理
            outcome["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_run, name="mailhub-unsubscribe-dns", daemon=True).start()
    if not done.wait(max(0.0, timeout)):
        raise TimeoutError("dns resolution timed out")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["infos"]


def resolve_pinned_targets(
    ascii_host: str,
    port: int = 443,
    *,
    resolver=socket.getaddrinfo,
    ip_validator=is_public_ip,
    timeout: float | None = None,
) -> list[tuple[str, int]]:
    """仅执行一次 DNS 解析并校验全部返回地址均为公网单播 IP。

    只要任一返回记录命中私网/保留地址，立即整批拦截，封死混合记录与 DNS 重绑定攻击。
    给出 `timeout` 时解析受该时限约束（超时按「DNS 解析超时」处理）。
    """
    try:
        if timeout is None:
            infos = resolver(ascii_host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        else:
            infos = _resolve_with_timeout(resolver, ascii_host, port, timeout)
    except TimeoutError:
        raise UnsubscribeTimeoutError(ascii_host, "DNS 解析超时") from None
    except OSError:
        raise UnsubscribeUpstreamError(ascii_host, "DNS 解析失败") from None

    if not infos:
        raise UnsubscribeUpstreamError(ascii_host, "DNS 解析无可用记录")

    targets: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or len(sockaddr) < 2:
            continue
        raw_ip = str(sockaddr[0])
        resolved_port = int(sockaddr[1])
        if not ip_validator(raw_ip):
            raise UnsubscribeBlockedError(ascii_host, "解析到非公网或保留地址")
        # 若返回 ::ffff:公网IPv4，归一化为纯 IPv4 字面量再按 AF_INET 直连
        ip_obj = ipaddress.ip_address(raw_ip)
        connect_ip = (
            str(ip_obj.ipv4_mapped)
            if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None
            else str(ip_obj)
        )
        pair = (connect_ip, resolved_port)
        if pair not in seen:
            seen.add(pair)
            targets.append(pair)

    if not targets:
        raise UnsubscribeUpstreamError(ascii_host, "DNS 解析无可用记录")
    return targets


# ---------- 免猴子补丁固定 IP + TLSv1.2+ + SNI/SAN 直连传输层 ----------


def _remaining_timeout(deadline: float, phase_limit: float | None) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError("unsubscribe total deadline exceeded")
    if phase_limit is None:
        return rem
    return min(rem, phase_limit)


def build_default_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    # 与 Kotlin StrictHostnameVerifier 一致：只认 SAN，证书没有 SAN 时绝不回退到 CN
    ctx.hostname_checks_common_name = False
    return ctx


class _PinnedTlsStream(httpcore.NetworkStream):
    """绑定总截止时间的套接字流；`start_tls` 在写出任何请求字节前完成握手与主机名校验。"""

    def __init__(self, sock: socket.socket, *, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            self._sock.settimeout(_remaining_timeout(self._deadline, timeout))
            return self._sock.recv(max_bytes)
        except TimeoutError:
            raise httpcore.ReadTimeout("read timed out") from None
        except OSError as exc:
            raise httpcore.ReadError(type(exc).__name__) from None

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        try:
            view = memoryview(buffer)
            sent_total = 0
            while sent_total < len(view):
                self._sock.settimeout(_remaining_timeout(self._deadline, timeout))
                sent = self._sock.send(view[sent_total:])
                if sent <= 0:
                    raise httpcore.WriteError("socket connection broken")
                sent_total += sent
        except TimeoutError:
            raise httpcore.WriteTimeout("write timed out") from None
        except httpcore.WriteError:
            raise
        except OSError as exc:
            raise httpcore.WriteError(type(exc).__name__) from None

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        try:
            self._sock.settimeout(_remaining_timeout(self._deadline, timeout))
            tls_sock = ssl_context.wrap_socket(
                self._sock,
                server_hostname=server_hostname,
                do_handshake_on_connect=True,
            )
            return _PinnedTlsStream(tls_sock, deadline=self._deadline)
        except TimeoutError:
            self.close()
            raise httpcore.ConnectTimeout("tls handshake timed out") from None
        except ssl.SSLError as exc:
            self.close()
            err = httpcore.ConnectError("tls verification failed")
            err._mailhub_tls = True  # type: ignore[attr-defined]
            err._mailhub_tls_type = type(exc).__name__  # type: ignore[attr-defined]
            raise err from None
        except OSError as exc:
            self.close()
            raise httpcore.ConnectError(type(exc).__name__) from None

    def get_extra_info(self, info: str) -> typing.Any:
        if info == "ssl_object" and isinstance(self._sock, ssl.SSLSocket):
            return getattr(self._sock, "_sslobj", None)
        if info == "socket":
            return self._sock
        return None


class _PinnedIpBackend(httpcore.NetworkBackend):
    """只向已校验的固定 IP 建立 TCP 连接，绝不触发第二次 DNS 查询，也不读取代理配置。"""

    def __init__(
        self,
        expected_host: str,
        expected_port: int,
        pinned_targets: list[tuple[str, int]],
        *,
        deadline: float,
    ) -> None:
        self._expected_host = expected_host
        self._expected_port = expected_port
        self._targets = list(pinned_targets)
        self._deadline = deadline
        self.connected_targets: list[tuple[str, int]] = []

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore.NetworkStream:
        if host.lower() != self._expected_host or int(port) != self._expected_port:
            raise httpcore.ConnectError("unexpected connection origin")

        last_timeout = False
        for ip_str, target_port in self._targets:
            family = socket.AF_INET6 if ":" in ip_str else socket.AF_INET
            sock = None
            try:
                sock = socket.socket(family, socket.SOCK_STREAM)
                if socket_options:
                    for opt in socket_options:
                        sock.setsockopt(*opt)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(_remaining_timeout(self._deadline, timeout))
                sock.connect((ip_str, target_port))
                self.connected_targets.append((ip_str, target_port))
                return _PinnedTlsStream(sock, deadline=self._deadline)
            except TimeoutError:
                if sock is not None:
                    sock.close()
                last_timeout = True
                if time.monotonic() >= self._deadline:
                    break
            except OSError:
                if sock is not None:
                    sock.close()

        if last_timeout:
            raise httpcore.ConnectTimeout("tcp connect timed out")
        raise httpcore.ConnectError("tcp connect failed")


def execute_one_click(
    url: str,
    *,
    resolver=socket.getaddrinfo,
    ip_validator=is_public_ip,
    ssl_context: ssl.SSLContext | None = None,
    dns_timeout: float = DEFAULT_DNS_TIMEOUT,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    io_timeout: float = DEFAULT_IO_TIMEOUT,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
) -> UnsubscribeResponse:
    """执行 RFC 8058 一键退订 POST 请求。

    仅返回或抛出含 `ascii_host` 的结果/异常，绝不在日志或异常中输出 URL 路径与查询串。
    DNS 解析计入总时限：最多等 `dns_timeout` 秒，且不超过剩余总时长。
    """
    parsed = validate_one_click_url(url)
    host = parsed.ascii_host
    deadline = time.monotonic() + total_timeout

    pinned_targets = resolve_pinned_targets(
        host,
        parsed.port,
        resolver=resolver,
        ip_validator=ip_validator,
        timeout=min(dns_timeout, max(0.0, deadline - time.monotonic())),
    )

    ctx = build_default_ssl_context() if ssl_context is None else ssl_context
    backend = _PinnedIpBackend(host, parsed.port, pinned_targets, deadline=deadline)
    pool = httpcore.ConnectionPool(
        ssl_context=ctx,
        max_connections=1,
        max_keepalive_connections=0,
        keepalive_expiry=0.0,
        http1=True,
        http2=False,
        retries=0,
        network_backend=backend,
    )

    token = _in_unsubscribe_http.set(True)
    try:
        req = httpcore.Request(
            b"POST",
            httpcore.URL(
                scheme=b"https",
                host=host.encode("ascii"),
                port=None,
                target=parsed.target.encode("ascii"),
            ),
            headers=[
                (b"Host", host.encode("ascii")),
                (b"User-Agent", UNSUBSCRIBE_USER_AGENT.encode("ascii")),
                (b"Content-Type", UNSUBSCRIBE_CONTENT_TYPE.encode("ascii")),
                (b"Content-Length", str(len(UNSUBSCRIBE_ONE_CLICK_BODY)).encode("ascii")),
                (b"Connection", b"close"),
            ],
            content=UNSUBSCRIBE_ONE_CLICK_BODY,
            extensions={
                "timeout": {
                    "connect": connect_timeout,
                    "read": io_timeout,
                    "write": io_timeout,
                    "pool": connect_timeout,
                }
            },
        )
        resp = pool.handle_request(req)
        try:
            # 与 Kotlin 一致：拿到最终状态行即止（httpcore 已跳过 1xx），不读取响应体
            status = int(resp.status)
        finally:
            resp.close()
    except (httpcore.TimeoutException, TimeoutError):
        logger.warning("一键退订请求超时：host=%s", host)
        raise UnsubscribeTimeoutError(host, "请求超时") from None
    except httpcore.ConnectError as exc:
        if getattr(exc, "_mailhub_tls", False):
            logger.warning("一键退订 TLS 校验失败：host=%s", host)
            raise UnsubscribeUpstreamError(
                host, "TLS 证书或主机名校验失败"
            ) from None
        logger.warning("一键退订直连失败：host=%s", host)
        raise UnsubscribeUpstreamError(
            host,
            "无法直连目标服务器（安全策略已绕过系统代理直连固定公网 IP；"
            "若当前网络必须经代理出站，请在外部浏览器打开退订链接）",
        ) from None
    except Exception as exc:  # noqa: BLE001 - 出站后的任何失败都必须映射成受控的 502
        # httpcore 1.x 没有统一的 HTTPError 基类：协议错误（ProtocolError）、读写中断（NetworkError）、
        # 畸形响应、ssl / OSError 都走这里。必须 from None 切断异常链——h11 的报错原文可能含响应头
        # （如带令牌的 Location），不能让它进入 traceback 与日志；日志只记主机与异常类型。
        logger.warning("一键退订 HTTP 协议交互失败：host=%s type=%s", host, type(exc).__name__)
        raise UnsubscribeUpstreamError(host, "上游响应协议异常") from None
    finally:
        _in_unsubscribe_http.reset(token)
        pool.close()

    if 200 <= status < 300:
        return UnsubscribeResponse(status_code=status, host=host)
    if 300 <= status < 400:
        logger.warning("一键退订拒绝跟随重定向：host=%s status=%d", host, status)
        raise UnsubscribeUpstreamError(
            host, f"拒绝跟随 HTTP {status} 重定向", status_code=status
        )
    logger.warning("一键退订上游返回非 2xx：host=%s status=%d", host, status)
    raise UnsubscribeUpstreamError(
        host, f"HTTP {status}", status_code=status
    )


# ---------- 并发互斥、单封冷却与全局速率限制 ----------


@dataclass(frozen=True)
class ThrottleVerdict:
    allowed: bool
    in_progress: bool = False
    retry_after: int = 0
    reason: str = ""


class UnsubscribeThrottle:
    """控制单封并发互斥、失败后 10 秒冷却及全局每 60 秒最多 10 次请求。"""

    def __init__(
        self,
        *,
        clock=time.time,
        max_requests: int = GLOBAL_MAX_REQUESTS,
        window_seconds: float = GLOBAL_WINDOW_SECONDS,
        failure_cooldown_seconds: float = FAILURE_COOLDOWN_SECONDS,
    ) -> None:
        self._clock = clock
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._failure_cooldown = failure_cooldown_seconds
        self._lock = threading.Lock()
        self._inflight: set[int] = set()
        self._recent_ts: list[float] = []
        self._cooldown_until: dict[int, float] = {}

    def begin(self, msg_id: int) -> ThrottleVerdict:
        now = float(self._clock())
        with self._lock:
            if msg_id in self._inflight:
                return ThrottleVerdict(
                    allowed=False,
                    in_progress=True,
                    reason="该邮件正在执行退订请求，请勿重复提交",
                )

            cutoff = now - self._window_seconds
            self._recent_ts = [ts for ts in self._recent_ts if ts > cutoff]
            expired_ids = [mid for mid, until in self._cooldown_until.items() if until <= now]
            for mid in expired_ids:
                self._cooldown_until.pop(mid, None)

            cooldown_until = self._cooldown_until.get(msg_id, 0.0)
            if cooldown_until > now:
                wait = max(1, math.ceil(cooldown_until - now))
                return ThrottleVerdict(
                    allowed=False,
                    retry_after=wait,
                    reason=f"该邮件刚刚退订失败，请 {wait} 秒后再试",
                )

            if len(self._recent_ts) >= self._max_requests:
                oldest = self._recent_ts[0]
                wait = max(1, math.ceil((oldest + self._window_seconds) - now))
                return ThrottleVerdict(
                    allowed=False,
                    retry_after=wait,
                    reason=f"退订请求过于频繁，请 {wait} 秒后再试",
                )

            self._inflight.add(msg_id)
            self._recent_ts.append(now)
            return ThrottleVerdict(allowed=True)

    def is_in_progress(self, msg_id: int) -> bool:
        """先于幂等判断检查占用，覆盖网络完成到成功状态落库之间的竞态窗口。"""
        with self._lock:
            return msg_id in self._inflight

    def finish(self, msg_id: int, *, record_cooldown: bool) -> None:
        now = float(self._clock())
        with self._lock:
            self._inflight.discard(msg_id)
            if record_cooldown:
                self._cooldown_until[msg_id] = now + self._failure_cooldown
            else:
                self._cooldown_until.pop(msg_id, None)

    def reset(self) -> None:
        with self._lock:
            self._inflight.clear()
            self._recent_ts.clear()
            self._cooldown_until.clear()


throttle = UnsubscribeThrottle()
