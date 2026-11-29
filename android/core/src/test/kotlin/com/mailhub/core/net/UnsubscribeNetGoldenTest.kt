package com.mailhub.core.net

import com.mailhub.core.golden.Golden
import com.mailhub.core.golden.str
import com.mailhub.core.golden.strList
import com.mailhub.core.golden.toPlain
import com.mailhub.core.imap.StrictHostnameVerifier
import java.net.Inet6Address
import java.net.InetAddress
import java.net.NetworkInterface
import org.junit.Test

/**
 * 回放 `golden/unsubscribe_net.json`（`scripts/golden/unsubscribe_net.py` 生成）：
 * SSRF 阻断网段边界、一键退订 URL 校验与退订头分类必须与 Python `unsubscribe.py` 逐条一致。
 *
 * `is_public_ip` 用例按字节构造 [InetAddress] 后走生产路径 [OneClickUnsubscribe.isPublicInetAddress]；
 * `::ffff:` 映射地址同时以 [Inet6Address]（保留映射形式）和 JDK 自动转换后的 IPv4 两种对象回放。
 */
class UnsubscribeNetGoldenTest {

    @Test
    fun unsubscribeNetMatchesPython() = Golden.replay("unsubscribe_net") { case ->
        val args = case.args
        when (case.fn) {
            "is_public_ip" -> checkPublicIp(args.str("ip"), case.expected.toPlain())
            "validate_one_click_url" -> Golden.diff(case.expected.toPlain(), validate(args.str("url")))
            "has_punycode_label" -> Golden.diff(
                case.expected.toPlain(),
                OneClickUnsubscribe.hasPunycodeLabel(args.str("host")),
            )
            "parse_unsubscribe_headers" -> {
                val (kind, target) = OneClickUnsubscribe.parseUnsubscribeHeaders(
                    args.strList("list_unsubscribe"),
                    args.strList("list_unsubscribe_post"),
                )
                Golden.diff(case.expected.toPlain(), listOf(kind, target))
            }
            else -> "未知的函数名 ${case.fn}"
        }
    }

    private fun checkPublicIp(ip: String, expected: Any?): String? {
        val bytes = (if (ip.contains(':')) StrictHostnameVerifier.ipv6Bytes(ip) else StrictHostnameVerifier.ipv4Bytes(ip))
            ?: return "无法解析规范 IP 字面量 $ip"
        val asResolved = InetAddress.getByAddress(bytes)
        Golden.diff(expected, OneClickUnsubscribe.isPublicInetAddress(asResolved))?.let { return "$it（$asResolved）" }
        if (bytes.size == 16) {
            val raw = Inet6Address.getByAddress(null, bytes, null as NetworkInterface?)
            Golden.diff(expected, OneClickUnsubscribe.isPublicInetAddress(raw))?.let { return "$it（Inet6Address 形式）" }
        }
        return Golden.diff(expected, OneClickUnsubscribe.isPublicIpLiteral(ip))?.let { "$it（字面量判定）" }
    }

    private fun validate(url: String): Map<String, Any?> = try {
        val parsed = OneClickUnsubscribe.validateOneClickUrl(url)
        mapOf("url" to parsed.url, "ascii_host" to parsed.asciiHost, "port" to parsed.port, "target" to parsed.target)
    } catch (error: UnsubscribeInvalidUrlException) {
        mapOf("raised" to "UnsubscribeInvalidUrlError", "message" to error.message)
    }
}
