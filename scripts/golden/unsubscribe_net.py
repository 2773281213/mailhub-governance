"""导出 unsubscribe.py 安全判定（SSRF 公网 IP、一键退订 URL 校验、退订头分类）的金标语料。

Kotlin 端 com.mailhub.core.net.OneClickUnsubscribe 必须与这里逐条一致：

    python scripts/golden/unsubscribe_net.py           # 重新生成 JSON
    python scripts/golden/unsubscribe_net.py --check   # 检查是否与当前 Python 实现一致

用例来源：
- is_public_ip：两张阻断网段表里每个网段的首地址、末地址与紧邻的两个外侧地址，外加它们的
  `::ffff:` 映射形式与若干公网样本。只用 getaddrinfo 会返回的规范写法（Kotlin 侧按字节构造
  InetAddress 回放，走的就是生产路径 isPublicInetAddress）；
- validate_one_click_url：IP 字面量各种写法（整数 / 十六进制 / 八进制 / 简写 / 末段 0x）、
  userinfo、非 443 端口、非 https、Unicode 大小写折叠（ſ）、Python isspace 认定的空白字符、
  双向控制符、非 ASCII 主机与路径、长度边界；
- parse_unsubscribe_headers：直接给头值，覆盖 mailto 回退、Post 头判定与上面的字符边界。
"""
from __future__ import annotations

import ipaddress
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common  # noqa: E402

_common.prepare_imports()

import unsubscribe  # noqa: E402

ONE_CLICK_POST = ["List-Unsubscribe=One-Click"]


def _boundary_ips() -> list[str]:
    """每个阻断网段的首、末地址及其外侧邻居；去重后保持出现顺序。"""
    out: list[str] = []
    for net in (*unsubscribe._BLOCKED_IPV4_NETWORKS, *unsubscribe._BLOCKED_IPV6_NETWORKS):
        first, last = int(net.network_address), int(net.broadcast_address)
        max_value = (1 << net.max_prefixlen) - 1
        for value in (first - 1, first, last, last + 1):
            if 0 <= value <= max_value:
                out.append(str(ipaddress.ip_address(value) if net.version == 4
                               else ipaddress.IPv6Address(value)))
    samples_v4 = ["1.1.1.1", "8.8.8.8", "93.184.216.34", "223.255.255.255", "255.255.255.255"]
    samples_v6 = ["2001:4860:4860::8888", "2606:4700:4700::1111", "2400:cb00::1", "3fff::1",
                  "4000::1", "1000::1", "fe00::1", "::"]
    # NAT64 知名前缀 64:ff9b::/96 按内嵌 IPv4 判定：公网放行，私网 / 环回 / 元数据 / CGNAT 拒绝；
    # 前缀本身的首末地址与外侧邻居、以及本地前缀 64:ff9b:1::/48 内的公网内嵌地址也一并钉住。
    samples_nat64 = ["64:ff9b::808:808", "64:ff9b::5db8:d822", "64:ff9b::a00:1", "64:ff9b::7f00:1",
                     "64:ff9b::a9fe:a9fe", "64:ff9b::c0a8:101", "64:ff9b::6440:1", "64:ff9b::e000:1",
                     "64:ff9b::", "64:ff9b::ffff:ffff", "64:ff9a:ffff:ffff:ffff:ffff:ffff:ffff",
                     "64:ff9b::1:0:0", "64:ff9b:1::808:808"]
    samples_v6 += samples_nat64
    v4 = [ip for ip in out if ":" not in ip] + samples_v4
    mapped = [f"::ffff:{ip}" for ip in v4]
    seen: set[str] = set()
    ordered: list[str] = []
    for ip in [*out, *samples_v4, *samples_v6, *mapped]:
        canonical = str(ipaddress.ip_address(ip))
        if canonical not in seen:
            seen.add(canonical)
            ordered.append(canonical)
    return ordered


URLS = [
    # 合法 one_click
    "https://list.shop.example/unsub?token=a",
    "HTTPS://LIST.Shop.Example:443/u?x=1#frag",
    "https://list.shop.example",
    "https://list.shop.example?x=1",
    "https://xn--fiqs8s.shop.example/u",
    "https://a.0xg/u",
    "https://list.shop.example/%00%20",
    # IP 字面量的各种写法
    "https://1.2.3.4/u",
    "https://127.1/u",
    "https://2130706433/u",
    "https://0x7f000001/u",
    "https://0x7f.0.0.1/u",
    "https://0177.0.0.1/u",
    "https://1.0x/u",
    "https://127.0.0.0X/u",
    "https://[::1]/u",
    "https://[2001:db8::1]:443/u",
    # userinfo / 端口 / 协议
    "https://user@list.shop.example/u",
    "https://user:pw@list.shop.example/u",
    "https://list.shop.example\\@evil.example/u",
    "https://list.shop.example:8443/u",
    "https://list.shop.example:/u",
    "https://list.shop.example:0443/u",
    "https://list.shop.example:443:443/u",
    "http://list.shop.example/u",
    "httpſ://list.shop.example/u",
    "ftp://list.shop.example/u",
    "",
    # Python str.isspace() 认定的空白与其他禁止字符
    "https://list.shop.example/a b",
    "https://list.shop.example/a\u0085b",
    "https://list.shop.example/a b",
    "https://list.shop.example/a b",
    "https://list.shop.example/a　b",
    "https://list.shop.example/a b",
    "https://list.shop.example/a b",
    "https://list.shop.example/a‮b",
    "https://list.shop.example/a⁦b",
    "https://list.shop.example/a�b",
    "https://list.shop.example/a​b",
    "https://list.shop.example/a᠎b",
    # 非 ASCII 路径 / 主机：只读 https_link，不允许一键执行
    "https://list.shop.example/café",
    "https://退订.shop.example/u",
    "https://list.shop.examplе/u",
    # 主机名结构
    "https://localhost/u",
    "https://-bad.example/u",
    "https://bad-.example/u",
    "https://a..b.example/u",
    "https://.a.example/u",
    "https://a.example./u",
    "https://xn--.example/u",
    "https://under_score.example/u",
    "https://" + "a" * 63 + ".example/u",
    "https://" + "a" * 64 + ".example/u",
    "https://" + ".".join(["a" * 60] * 4) + ".io/u",
    # 长度边界：规范化后正好 2048 与 2049
    "https://list.shop.example/" + "p" * (2048 - len("https://list.shop.example/")),
    "https://list.shop.example/" + "p" * (2049 - len("https://list.shop.example/")),
]

HEADER_CASES = [
    ("empty", [], []),
    ("blank_value", [""], ONE_CLICK_POST),
    ("long_s_and_dotless_i_schemes",
     ["<httpſ://list.shop.example/u?t=1>, <maılto:x@shop.example>, <mailto:leave@shop.example>"],
     ONE_CLICK_POST),
    ("nbsp_path_skipped", ["<https://list.shop.example/u?t= x>, <https://list.shop.example/ok>"],
     ONE_CLICK_POST),
    ("nel_path_skipped", ["<https://list.shop.example/u?t=\u0085x>, <https://list.shop.example/ok>"],
     ONE_CLICK_POST),
    ("figure_space_path_skipped", ["<https://list.shop.example/ >, <https://list.shop.example/ok>"],
     ONE_CLICK_POST),
    ("narrow_nbsp_path_skipped", ["<https://list.shop.example/ >, <mailto:leave@shop.example>"],
     ONE_CLICK_POST),
    ("hex_zero_tld_skipped", ["<https://1.0x/u>, <https://list.shop.example/ok>"], ONE_CLICK_POST),
    ("kelvin_sign_post", ["<https://list.shop.example/u>"], ["List-Unsubscribe=One-ClicK"]),
    ("dotted_capital_i_post", ["<https://list.shop.example/u>"], ["Lİst-Unsubscribe=One-Click"]),
    ("replacement_char_post", ["<https://list.shop.example/u>"], ["List-Unsubscribe=One-Click�"]),
    ("post_extra_params", ["<https://list.shop.example/u>"], ["list-unsubscribe=one-click ; foo=bar"]),
    ("post_wrong_value", ["<https://list.shop.example/u>"], ["List-Unsubscribe=One-Click-Now"]),
    ("post_second_header", ["<https://list.shop.example/u>"], ["foo", "List-Unsubscribe=One-Click"]),
    ("non_ascii_path_link", ["<https://list.shop.example/café>"], ONE_CLICK_POST),
    ("cyrillic_host_link", ["<https://list.shop.examplе/u>"], ONE_CLICK_POST),
    ("non_ascii_host_nfkc_slash", ["<https://ex／ample.com/u>"], ONE_CLICK_POST),
    ("mailto_invalid_then_valid", ["<mailto:@x.example>, <mailto:a@>, <mailto:a\"b@x.example>, <mailto:ok@x.example>"],
     []),
    ("mailto_before_https_prefers_https", ["<mailto:ok@x.example>", "<https://list.shop.example/u>"], []),
    ("https_link_without_post", ["<https://list.shop.example/u>"], []),
    ("no_angle_brackets", ["https://list.shop.example/u"], ONE_CLICK_POST),
    ("folded_candidate", ["<https://list.shop.example/a\r\n\tb>"], ONE_CLICK_POST),
]


def build_cases() -> list[dict]:
    cases: list[dict] = []
    for ip in _boundary_ips():
        cases.append({"id": f"ip:{ip}", "fn": "is_public_ip", "args": {"ip": ip},
                      "expected": unsubscribe.is_public_ip(ip)})
    for index, url in enumerate(URLS):
        try:
            parsed = unsubscribe.validate_one_click_url(url)
            expected: dict = {"url": parsed.url, "ascii_host": parsed.ascii_host,
                              "port": parsed.port, "target": parsed.target}
        except unsubscribe.UnsubscribeInvalidUrlError as exc:
            expected = {"raised": "UnsubscribeInvalidUrlError", "message": str(exc)}
        cases.append({"id": f"url:{index:02d}", "fn": "validate_one_click_url", "args": {"url": url},
                      "expected": expected})
        cases.append({"id": f"punycode:{index:02d}", "fn": "has_punycode_label",
                      "args": {"host": url[8:].split("/", 1)[0]},
                      "expected": unsubscribe.has_punycode_label(url[8:].split("/", 1)[0])})
    for case_id, values, post in HEADER_CASES:
        kind, target = unsubscribe.parse_unsubscribe_headers(values, post)
        cases.append({"id": f"headers:{case_id}", "fn": "parse_unsubscribe_headers",
                      "args": {"list_unsubscribe": values, "list_unsubscribe_post": post},
                      "expected": [kind, target]})
    return cases


if __name__ == "__main__":
    _common.run("unsubscribe_net", build_cases)
