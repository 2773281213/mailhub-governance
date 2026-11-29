package com.mailhub.core.net

import com.mailhub.core.Clock
import com.mailhub.core.SystemClock
import com.mailhub.core.imap.StrictHostnameVerifier
import java.io.IOException
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.nio.charset.StandardCharsets
import java.security.KeyStore
import java.text.Normalizer
import java.util.Locale
import java.util.concurrent.Callable
import java.util.concurrent.ExecutionException
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import java.util.concurrent.atomic.AtomicBoolean
import java.util.logging.Logger
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.SNIHostName
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLException
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.SSLSocket
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManagerFactory
import kotlin.math.ceil

/**
 * RFC 8058 安全一键退订（`List-Unsubscribe-Post: List-Unsubscribe=One-Click`），逐条对齐 `unsubscribe.py`。
 *
 * 安全约束：
 * - `one_click` 只接受**纯 ASCII 主机名**（含头里原本写成 `xn--` 的 Punycode 标签），不做任何 IDNA 转换；
 *   含非 ASCII 字符的原始主机名一律降级为只读 `https_link`；
 * - 拒绝 IP 字面量（IPv4/IPv6/简写/十六进制/整数字面量）、非 `https`、含 `userinfo`、非 `443` 端口；
 * - 单次 DNS 解析（受独立超时与总截止时间约束）后逐个校验返回地址均为公网全局单播 IP（`::ffff:` 映射与
 *   RFC 6052 NAT64 知名前缀 `64:ff9b::/96` 均取出内嵌 IPv4 按 IPv4 规则校验），任一命中保留网段即整批拦截；
 * - 使用 `Socket(Proxy.NO_PROXY)` 直连已校验的固定 IP（绕过系统代理、消除二次解析重绑定窗口）；
 * - 仅启用 `TLSv1.2` / `TLSv1.3`，显式设置 `SNIHostName(asciiHost)`，必须在 `startHandshake()` 完成且
 *   [StrictHostnameVerifier] 校验通过之后才写出任何 HTTP 请求字节；
 * - 连接超时 5s，总交互截止时间 10s；手写最小 HTTP/1.1 读取器只解析状态行、不解析响应体语义、最多读取 4KB、
 *   拒绝跟随任何 `3xx` 重定向；
 * - 日志、异常文本、审计原因与 HTTP 响应中只允许出现 `asciiHost`，绝不出现路径或查询串令牌。
 */
object OneClickUnsubscribe {

    const val ONE_CLICK_BODY_TEXT: String = "List-Unsubscribe=One-Click"
    val ONE_CLICK_BODY_BYTES: ByteArray = ONE_CLICK_BODY_TEXT.toByteArray(StandardCharsets.US_ASCII)
    const val CONTENT_TYPE: String = "application/x-www-form-urlencoded"
    const val USER_AGENT: String = "MailHub-Unsubscribe/1.0"

    const val MAX_UNSUBSCRIBE_URL_LEN: Int = 2048
    const val MAX_MAILTO_LEN: Int = 512
    const val MAX_RESPONSE_BYTES: Int = 4096
    const val DEFAULT_DNS_TIMEOUT_MS: Int = 5_000
    const val DEFAULT_CONNECT_TIMEOUT_MS: Int = 5_000
    const val DEFAULT_IO_TIMEOUT_MS: Int = 5_000
    const val DEFAULT_TOTAL_TIMEOUT_MS: Int = 10_000

    const val GLOBAL_MAX_REQUESTS: Int = 10
    const val GLOBAL_WINDOW_SECONDS: Double = 60.0
    const val FAILURE_COOLDOWN_SECONDS: Double = 10.0

    private val ANGLE_TOKEN_RE = Regex("<([^<>]+)>")
    private val FOLD_WS_RE = Regex("(?:\\r\\n|\\r|\\n)[ \\t]+")
    private val ASCII_LABEL_RE = Regex("^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
    // 末段是纯数字或 0x 十六进制（含不带数字的 "0x"，WHATWG URL 把它当作 IPv4 数字 0）即视为 IP 字面量
    private val NUMERIC_TLD_RE = Regex("^(?:[0-9]+|0[xX][0-9a-fA-F]*)$")
    private val STATUS_LINE_RE = Regex("^HTTP/1\\.[01] ([0-9]{3})(?: .*)?$")

    private data class CidrBlock(val network: ByteArray, val prefixBits: Int) {
        fun contains(address: ByteArray): Boolean {
            if (address.size != network.size) return false
            val fullBytes = prefixBits / 8
            val remBits = prefixBits % 8
            for (i in 0 until fullBytes) {
                if (address[i] != network[i]) return false
            }
            if (remBits > 0) {
                val mask = (0xFF shl (8 - remBits)) and 0xFF
                if ((address[fullBytes].toInt() and mask) != (network[fullBytes].toInt() and mask)) {
                    return false
                }
            }
            return true
        }
    }

    private fun ipv4Cidr(ip: String, prefix: Int): CidrBlock =
        CidrBlock(checkNotNull(StrictHostnameVerifier.ipv4Bytes(ip)), prefix)

    private fun ipv6Cidr(ip: String, prefix: Int): CidrBlock =
        CidrBlock(checkNotNull(StrictHostnameVerifier.ipv6Bytes(ip)), prefix)

    // 与 Python unsubscribe._BLOCKED_IPV4_NETWORKS 逐条一致
    private val BLOCKED_IPV4_CIDRS = listOf(
        ipv4Cidr("0.0.0.0", 8),
        ipv4Cidr("10.0.0.0", 8),
        ipv4Cidr("100.64.0.0", 10),
        ipv4Cidr("127.0.0.0", 8),
        ipv4Cidr("169.254.0.0", 16),
        ipv4Cidr("172.16.0.0", 12),
        ipv4Cidr("192.0.0.0", 24),
        ipv4Cidr("192.0.2.0", 24),
        ipv4Cidr("192.88.99.0", 24),
        ipv4Cidr("192.168.0.0", 16),
        ipv4Cidr("198.18.0.0", 15),
        ipv4Cidr("198.51.100.0", 24),
        ipv4Cidr("203.0.113.0", 24),
        ipv4Cidr("224.0.0.0", 4),
        ipv4Cidr("240.0.0.0", 4),
    )

    // 与 Python unsubscribe._BLOCKED_IPV6_NETWORKS 逐条一致
    private val BLOCKED_IPV6_CIDRS = listOf(
        ipv6Cidr("::", 96),
        ipv6Cidr("64:ff9b:1::", 48),
        ipv6Cidr("100::", 64),
        ipv6Cidr("2001::", 23),
        ipv6Cidr("2001:db8::", 32),
        ipv6Cidr("2002::", 16),
        ipv6Cidr("3fff::", 20),
        ipv6Cidr("fc00::", 7),
        ipv6Cidr("fe80::", 10),
        ipv6Cidr("fec0::", 10),
        ipv6Cidr("ff00::", 8),
    )

    // 与 Python unsubscribe._NAT64_WELL_KNOWN_PREFIX 一致：不整段拒绝，取低 32 位内嵌 IPv4 按 IPv4 规则校验
    private val NAT64_WELL_KNOWN_PREFIX = ipv6Cidr("64:ff9b::", 96)

    // ---------- 原始邮件头 UTF-8 提取（与 Python extract_unsubscribe_raw_headers 对齐） ----------

    fun extractUnsubscribeRawHeaders(raw: ByteArray): Pair<List<String>, List<String>> {
        val end = raw.size
        var pos = 0
        val lineRanges = ArrayList<IntRange>()
        while (pos < end) {
            val le = lineEnd(raw, pos, end)
            if (!matchesHeaderLine(raw, pos, le)) {
                break
            }
            lineRanges += pos until le
            pos = le
        }
        if (lineRanges.size > 1 && startsWithAscii(raw, lineRanges.last().first, end, "From ")) {
            lineRanges.removeAt(lineRanges.size - 1)
        }

        val listUnsub = ArrayList<String>()
        val listUnsubPost = ArrayList<String>()
        var lastName = ""
        val lastRanges = ArrayList<IntRange>()

        fun flush() {
            if (lastName.isEmpty()) return
            val key = lastName.lowercase(Locale.ROOT)
            if (key == "list-unsubscribe" || key == "list-unsubscribe-post") {
                val firstRange = lastRanges[0]
                var colonPos = firstRange.first
                while (colonPos <= firstRange.last && (raw[colonPos].toInt() and 0xFF) != 0x3A) {
                    colonPos++
                }
                val totalCapacity = lastRanges.sumOf { it.last - it.first + 1 }
                val out = ByteArray(totalCapacity)
                var writeIdx = 0
                val firstStart = colonPos + 1
                val firstLen = (firstRange.last + 1) - firstStart
                if (firstLen > 0) {
                    System.arraycopy(raw, firstStart, out, 0, firstLen)
                    writeIdx += firstLen
                }
                for (i in 1 until lastRanges.size) {
                    val r = lastRanges[i]
                    val len = r.last - r.first + 1
                    System.arraycopy(raw, r.first, out, writeIdx, len)
                    writeIdx += len
                }
                var trimStart = 0
                while (trimStart < writeIdx) {
                    val b = out[trimStart].toInt() and 0xFF
                    if (b == 0x20 || b == 0x09 || b == 0x0D || b == 0x0A) trimStart++ else break
                }
                var trimEnd = writeIdx
                while (trimEnd > trimStart) {
                    val b = out[trimEnd - 1].toInt() and 0xFF
                    if (b == 0x0D || b == 0x0A) trimEnd-- else break
                }
                val decoded = String(out, trimStart, trimEnd - trimStart, StandardCharsets.UTF_8)
                if (key == "list-unsubscribe") {
                    listUnsub += decoded
                } else {
                    listUnsubPost += decoded
                }
            }
            lastName = ""
            lastRanges.clear()
        }

        for ((idx, range) in lineRanges.withIndex()) {
            val first = raw[range.first].toInt() and 0xFF
            if (first == 0x20 || first == 0x09) {
                if (lastName.isEmpty()) continue
                lastRanges += range
                continue
            }
            flush()
            if (startsWithAscii(raw, range.first, range.last + 1, "From ")) {
                if (idx == 0) continue
                if (idx == lineRanges.size - 1) break
                continue
            }
            var colon = range.first
            while (colon <= range.last && (raw[colon].toInt() and 0xFF) != 0x3A) {
                colon++
            }
            if (colon <= range.first || colon > range.last) continue
            lastName = String(raw, range.first, colon - range.first, StandardCharsets.US_ASCII)
            lastRanges += range
        }
        flush()
        return listUnsub to listUnsubPost
    }

    private fun lineEnd(raw: ByteArray, start: Int, end: Int): Int {
        var idx = start
        while (idx < end) {
            val b = raw[idx].toInt() and 0xFF
            if (b == 0x0A) return idx + 1
            if (b == 0x0D) {
                return if (idx + 1 < end && (raw[idx + 1].toInt() and 0xFF) == 0x0A) idx + 2 else idx + 1
            }
            idx++
        }
        return end
    }

    private fun matchesHeaderLine(raw: ByteArray, start: Int, end: Int): Boolean {
        if (start >= end) return false
        val first = raw[start].toInt() and 0xFF
        if (first == 0x20 || first == 0x09) return true
        if (startsWithAscii(raw, start, end, "From ")) return true
        var idx = start
        while (idx < end) {
            val b = raw[idx].toInt() and 0xFF
            val fieldText = b in 0x21..0x39 || b in 0x3B..0x7E
            if (!fieldText) break
            idx++
        }
        return idx < end && (raw[idx].toInt() and 0xFF) == 0x3A
    }

    private fun startsWithAscii(raw: ByteArray, start: Int, end: Int, text: String): Boolean {
        if (end - start < text.length) return false
        for (i in text.indices) {
            if ((raw[start + i].toInt() and 0xFF) != text[i].code) return false
        }
        return true
    }

    // ---------- URL 与退订头解析 ----------

    /**
     * 对齐 Python `str.isspace()`：通用类别 Zs 或双向类别 WS/B/S。
     * `Character.isWhitespace` 不含 U+00A0 / U+2007 / U+202F（不换行空格）与 U+0085（NEL），
     * 用 `isSpaceChar`（Zs/Zl/Zp）补齐，再单独补 U+0085。
     */
    internal fun isPythonSpace(cp: Int): Boolean =
        cp == 0x85 || Character.isWhitespace(cp) || Character.isSpaceChar(cp)

    /** 只按 ASCII 忽略大小写比较前缀，对齐 Python `token[:n].lower() == prefix`（避免 ſ、ı 等 Unicode 折叠误配）。 */
    private fun startsWithAsciiIgnoreCase(text: String, prefix: String): Boolean {
        if (text.length < prefix.length) return false
        for (i in prefix.indices) {
            val ch = text[i]
            val lower = if (ch in 'A'..'Z') ch + ('a' - 'A') else ch
            if (lower != prefix[i]) return false
        }
        return true
    }

    private fun hasForbiddenChar(text: String): Boolean {
        var i = 0
        while (i < text.length) {
            val cp = text.codePointAt(i)
            if (cp <= 0x20 || cp == 0x7F || cp == 0xFFFD || isPythonSpace(cp)) {
                return true
            }
            if (cp in 0x202A..0x202E || cp in 0x2066..0x2069) {
                return true
            }
            i += Character.charCount(cp)
        }
        return false
    }

    private fun isOneClickPostHeader(value: String): Boolean {
        if (value.isEmpty() || value.contains('\uFFFD')) return false
        val unfolded = FOLD_WS_RE.replace(value, " ")
        val firstParam = unfolded.substringBefore(';').trim(' ', '\t', '\r', '\n').lowercase(Locale.ROOT)
        return firstParam == "list-unsubscribe=one-click"
    }

    private fun isValidAsciiHostname(hostLower: String): Boolean {
        if (hostLower.isEmpty() || hostLower.length > 253) return false
        if (hostLower.startsWith('.') || hostLower.endsWith('.') || hostLower.contains("..")) return false
        val labels = hostLower.split('.')
        if (labels.size < 2) return false
        if (NUMERIC_TLD_RE.matches(labels.last())) return false
        for (label in labels) {
            if (label.isEmpty() || label.length > 63) return false
            if (!ASCII_LABEL_RE.matches(label)) return false
            if (label.startsWith("xn--") && label.length < 5) return false
        }
        return true
    }

    private fun codePointCount(text: String): Int = text.codePointCount(0, text.length)

    private fun normalizeNonAsciiHostname(hostRaw: String): String? {
        if (hostRaw.isEmpty() || codePointCount(hostRaw) > 253) return null
        if (hostRaw.startsWith('.') || hostRaw.endsWith('.') || hostRaw.contains("..")) return null
        val nfkc = Normalizer.normalize(hostRaw, Normalizer.Form.NFKC)
        for (bad in "/?#@:\\[]% \t\r\n") {
            if (hostRaw.indexOf(bad) >= 0 || nfkc.indexOf(bad) >= 0) return null
        }
        for (ch in hostRaw) {
            if (ch.code < 128 && !(ch in 'a'..'z' || ch in 'A'..'Z' || ch in '0'..'9' || ch == '.' || ch == '-')) {
                return null
            }
        }
        val labels = hostRaw.split('.')
        if (labels.size < 2) return null
        if (NUMERIC_TLD_RE.matches(labels.last())) return null
        for (label in labels) {
            val len = codePointCount(label)
            if (len < 1 || len > 63) return null
            if (label.startsWith('-') || label.endsWith('-')) return null
        }
        val sb = StringBuilder(hostRaw.length)
        for (ch in hostRaw) {
            sb.append(if (ch in 'A'..'Z') ch.lowercaseChar() else ch)
        }
        return sb.toString()
    }

    private fun classifyHttpsCandidate(token: String, hasOneClickPost: Boolean): Pair<String, String>? {
        if (codePointCount(token) > MAX_UNSUBSCRIBE_URL_LEN) return null
        val afterScheme = token.substring(8).substringBefore('#')
        if (afterScheme.isEmpty()) return null

        val slash = afterScheme.indexOf('/')
        val qmark = afterScheme.indexOf('?')
        val delim = when {
            slash >= 0 && qmark >= 0 -> minOf(slash, qmark)
            slash >= 0 -> slash
            qmark >= 0 -> qmark
            else -> afterScheme.length
        }

        val netloc = afterScheme.substring(0, delim)
        val rest = afterScheme.substring(delim)
        if (netloc.isEmpty()) return null
        if (netloc.any { it == '@' || it == '\\' || it == '[' || it == ']' }) return null
        val colonCount = netloc.count { it == ':' }
        if (colonCount > 1) return null
        val hostRaw = if (colonCount == 1) {
            val portStr = netloc.substringAfter(':')
            if (portStr != "443") return null
            netloc.substringBefore(':')
        } else {
            netloc
        }

        val pathQuery = when {
            rest.isEmpty() -> "/"
            rest.startsWith('?') -> "/$rest"
            else -> rest
        }
        if (hasForbiddenChar(pathQuery)) return null

        if (hostRaw.all { it.code < 128 }) {
            val asciiHost = hostRaw.lowercase(Locale.ROOT)
            if (!isValidAsciiHostname(asciiHost)) return null
            val normalized = "https://$asciiHost$pathQuery"
            if (codePointCount(normalized) > MAX_UNSUBSCRIBE_URL_LEN) return null
            val pathIsAscii = pathQuery.all { it.code in 0x21..0x7E }
            return if (hasOneClickPost && pathIsAscii) {
                "one_click" to normalized
            } else {
                "https_link" to normalized
            }
        }

        val nonAsciiHost = normalizeNonAsciiHostname(hostRaw) ?: return null
        val normalized = "https://$nonAsciiHost$pathQuery"
        if (codePointCount(normalized) > MAX_UNSUBSCRIBE_URL_LEN) return null
        return "https_link" to normalized
    }

    private fun classifyMailtoCandidate(token: String): String? {
        if (codePointCount(token) > MAX_MAILTO_LEN) return null
        val rest = token.substring(7)
        if (rest.isEmpty()) return null
        val addr = rest.substringBefore('?')
        if ('@' !in addr || addr.startsWith('@') || addr.endsWith('@')) return null
        if (addr.any { it == '<' || it == '>' || it == '"' || it == '\'' || it == '\\' }) return null
        return "mailto:$rest"
    }

    fun parseUnsubscribeHeaders(
        listUnsubValues: List<String>,
        listUnsubPostValues: List<String>,
    ): Pair<String, String> {
        val hasPost = listUnsubPostValues.any(::isOneClickPostHeader)
        var mailtoFallback = ""

        for (headerVal in listUnsubValues) {
            if (headerVal.isEmpty()) continue
            for (match in ANGLE_TOKEN_RE.findAll(headerVal)) {
                val candidate = FOLD_WS_RE.replace(match.groupValues[1], "").trim(' ', '\t', '\r', '\n')
                if (candidate.isEmpty() || hasForbiddenChar(candidate)) continue
                if (startsWithAsciiIgnoreCase(candidate, "https://")) {
                    val classified = classifyHttpsCandidate(candidate, hasPost)
                    if (classified != null) return classified
                } else if (startsWithAsciiIgnoreCase(candidate, "mailto:")) {
                    if (mailtoFallback.isEmpty()) {
                        val validMailto = classifyMailtoCandidate(candidate)
                        if (validMailto != null) mailtoFallback = validMailto
                    }
                }
            }
        }

        return if (mailtoFallback.isNotEmpty()) "mailto" to mailtoFallback else "" to ""
    }

    fun validateOneClickUrl(url: String): ParsedOneClickUrl {
        if (url.isEmpty() || hasForbiddenChar(url) || codePointCount(url) > MAX_UNSUBSCRIBE_URL_LEN) {
            throw UnsubscribeInvalidUrlException("", "退订地址格式不合法")
        }
        val classified = if (startsWithAsciiIgnoreCase(url, "https://")) {
            classifyHttpsCandidate(url, hasOneClickPost = true)
        } else {
            null
        }
        if (classified == null || classified.first != "one_click") {
            throw UnsubscribeInvalidUrlException("", "退订地址不满足安全一键退订要求")
        }
        val normalized = classified.second
        val withoutScheme = normalized.substring(8)
        val slash = withoutScheme.indexOf('/')
        val asciiHost = withoutScheme.substring(0, slash)
        val target = withoutScheme.substring(slash)
        return ParsedOneClickUrl(
            url = normalized,
            asciiHost = asciiHost,
            port = 443,
            target = target,
        )
    }

    fun extractAsciiHost(url: String): String = try {
        validateOneClickUrl(url).asciiHost
    } catch (_: UnsubscribeInvalidUrlException) {
        ""
    }

    fun hasPunycodeLabel(host: String): Boolean {
        if (host.isEmpty()) return false
        return host.lowercase(Locale.ROOT).split('.').any { it.startsWith("xn--") }
    }

    // ---------- 公网 IP 校验（SSRF 全网段矩阵，含 ::ffff: 映射解包） ----------

    internal fun isPublicIpv4Bytes(bytes: ByteArray): Boolean {
        if (bytes.size != 4) return false
        return BLOCKED_IPV4_CIDRS.none { it.contains(bytes) }
    }

    internal fun unwrapIpv4MappedBytes(bytes: ByteArray): ByteArray? {
        if (bytes.size != 16) return null
        for (i in 0 until 10) {
            if (bytes[i].toInt() != 0) return null
        }
        if ((bytes[10].toInt() and 0xFF) != 0xFF || (bytes[11].toInt() and 0xFF) != 0xFF) {
            return null
        }
        return bytes.copyOfRange(12, 16)
    }

    /** RFC 6052 知名前缀 `64:ff9b::/96` 内的地址返回低 32 位内嵌的 IPv4，否则返回 null。 */
    internal fun unwrapNat64WellKnownBytes(bytes: ByteArray): ByteArray? {
        if (bytes.size != 16 || !NAT64_WELL_KNOWN_PREFIX.contains(bytes)) return null
        return bytes.copyOfRange(12, 16)
    }

    internal fun isPublicIpv6Bytes(bytes: ByteArray): Boolean {
        if (bytes.size != 16) return false
        val mappedV4 = unwrapIpv4MappedBytes(bytes)
        if (mappedV4 != null) {
            return isPublicIpv4Bytes(mappedV4)
        }
        val nat64V4 = unwrapNat64WellKnownBytes(bytes)
        if (nat64V4 != null) {
            return isPublicIpv4Bytes(nat64V4)
        }
        if (BLOCKED_IPV6_CIDRS.any { it.contains(bytes) }) {
            return false
        }
        // IANA Global Unicast 仅分配在 2000::/3；其余未分配/保留段全部拒绝
        return (bytes[0].toInt() and 0xE0) == 0x20
    }

    fun isPublicInetAddress(address: InetAddress): Boolean = when (address) {
        is Inet4Address -> isPublicIpv4Bytes(address.address)
        is Inet6Address -> {
            if (address.scopeId != 0 || address.scopedInterface != null) {
                false
            } else {
                isPublicIpv6Bytes(address.address)
            }
        }
        else -> false
    }

    /** 纯本地字面量公网判定（绝不触发 DNS 查询）。 */
    fun isPublicIpLiteral(ipText: String): Boolean {
        if (ipText.isEmpty() || ipText.contains('%')) return false
        return if (ipText.contains(':')) {
            val v6 = StrictHostnameVerifier.ipv6Bytes(ipText) ?: return false
            isPublicIpv6Bytes(v6)
        } else {
            val v4 = StrictHostnameVerifier.ipv4Bytes(ipText) ?: return false
            isPublicIpv4Bytes(v4)
        }
    }

    /**
     * 解析以 CR 或 LF 结尾的 HTTP/1.x 状态行，返回状态码。原因短语允许 obs-text（0x80-0xFF，
     * 与 h11 一致），拒绝其他控制字符；没有行尾（连接中途断开）视为无效。
     */
    internal fun parseHttpStatusLine(buffer: ByteArray, length: Int): Int? {
        if (length <= 0) return null
        var lineEndIdx = -1
        for (i in 0 until minOf(length, buffer.size)) {
            val b = buffer[i].toInt() and 0xFF
            if (b == 0x0A || b == 0x0D) {
                lineEndIdx = i
                break
            }
            if ((b < 0x20 && b != 0x09) || b == 0x7F) return null
        }
        if (lineEndIdx <= 0) return null
        val line = String(buffer, 0, lineEndIdx, StandardCharsets.ISO_8859_1)
        val match = STATUS_LINE_RE.matchEntire(line) ?: return null
        return match.groupValues[1].toIntOrNull()
    }

    internal fun defaultTlsSocketFactory(): SSLSocketFactory {
        val tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
        tmf.init(null as KeyStore?)
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, tmf.trustManagers, null)
        return ctx.socketFactory
    }
}

data class ParsedOneClickUrl(
    val url: String,
    val asciiHost: String,
    val port: Int,
    val target: String,
)

data class UnsubscribeHttpResult(
    val statusCode: Int,
    val host: String,
)

/** 异常消息只允许含 `host`（`asciiHost`），绝不携带路径或查询串令牌。 */
sealed class UnsubscribeException(
    val host: String,
    val reason: String,
) : Exception(if (host.isNotEmpty()) "$host: $reason" else reason)

class UnsubscribeInvalidUrlException(host: String, reason: String) : UnsubscribeException(host, reason)

class UnsubscribeBlockedException(host: String, reason: String) : UnsubscribeException(host, reason)

class UnsubscribeTimeoutException(host: String, reason: String) : UnsubscribeException(host, reason)

class UnsubscribeUpstreamException(
    host: String,
    reason: String,
    val statusCode: Int = 0,
) : UnsubscribeException(host, reason)

/** 可注入的 DNS 解析器：生产环境只调一次 `InetAddress.getAllByName`，测试可注入计数型桩。 */
fun interface UnsubscribeDns {
    @Throws(IOException::class)
    fun lookup(asciiHost: String, port: Int): List<InetSocketAddress>

    companion object {
        val SYSTEM: UnsubscribeDns = UnsubscribeDns { asciiHost, port ->
            InetAddress.getAllByName(asciiHost).map { InetSocketAddress(it, port) }
        }
    }
}

/** `LocalApi` 调用的退订传输层抽象；金标回放与单测可注入假实现。 */
fun interface UnsubscribeTransport {
    @Throws(UnsubscribeException::class)
    fun execute(url: String): UnsubscribeHttpResult
}

/**
 * 固定公网 IP 直连 + `TLSv1.2+` + `SNIHostName` + [StrictHostnameVerifier] 生产传输实现。
 */
class OneClickUnsubscribeTransport(
    private val dns: UnsubscribeDns = UnsubscribeDns.SYSTEM,
    private val ipValidator: (InetAddress) -> Boolean = OneClickUnsubscribe::isPublicInetAddress,
    private val sslSocketFactoryProvider: () -> SSLSocketFactory = OneClickUnsubscribe::defaultTlsSocketFactory,
    private val hostnameVerifier: HostnameVerifier = StrictHostnameVerifier,
    private val dnsTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_DNS_TIMEOUT_MS,
    private val connectTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_CONNECT_TIMEOUT_MS,
    private val totalTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_TOTAL_TIMEOUT_MS,
    private val ioTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_IO_TIMEOUT_MS,
    private val nanoClock: () -> Long = System::nanoTime,
    private val onTargetConnected: ((InetSocketAddress) -> Unit)? = null,
) : UnsubscribeTransport {

    private val log: Logger = Logger.getLogger("com.mailhub.core.net.OneClickUnsubscribe")

    override fun execute(url: String): UnsubscribeHttpResult {
        val parsed = OneClickUnsubscribe.validateOneClickUrl(url)
        val host = parsed.asciiHost
        val deadlineNanos = nanoClock() + totalTimeoutMs.toLong() * 1_000_000L

        val pinnedTargets = resolvePinnedTargets(host, parsed.port, deadlineNanos)
        val rawSocket = connectPinnedSocket(host, pinnedTargets, deadlineNanos)

        // 看门狗：SO_TIMEOUT 只约束单次底层 read，对方逐字节滴灌就能无限拖长握手或单个 TLS 记录。
        // 到总截止时间直接关闭底层 socket，阻塞中的读写随即失败，再统一按超时映射。
        val timedOut = AtomicBoolean(false)
        val watchdog = DEADLINE_WATCHDOG.schedule(
            {
                timedOut.set(true)
                closeQuietly(rawSocket)
            },
            maxOf(0L, deadlineNanos - nanoClock()),
            TimeUnit.NANOSECONDS,
        )
        var sslSocket: SSLSocket? = null
        var verified = false
        try {
            val factory = sslSocketFactoryProvider()
            val wrapped = factory.createSocket(rawSocket, host, rawSocket.port, true) as SSLSocket
            sslSocket = wrapped

            val allowedProtocols = wrapped.supportedProtocols
                .filter { it == "TLSv1.2" || it == "TLSv1.3" }
                .toTypedArray()
            if (allowedProtocols.isEmpty()) {
                throw SSLException("TLSv1.2+ not supported")
            }
            wrapped.enabledProtocols = allowedProtocols

            val sslParams = wrapped.sslParameters
            sslParams.serverNames = listOf(SNIHostName(host))
            wrapped.sslParameters = sslParams

            // 握手完成且 StrictHostnameVerifier 校验通过之后，才允许写出任何请求字节。
            // 握手阶段上限与 Python start_tls 一致：取连接超时（5s）与剩余总时长中较小者。
            wrapped.soTimeout = remainingMillis(deadlineNanos, connectTimeoutMs)
            wrapped.startHandshake()
            if (!hostnameVerifier.verify(host, wrapped.session)) {
                throw SSLPeerUnverifiedException("Certificate SAN verification failed")
            }
            verified = true

            val requestHead = buildString(256) {
                append("POST ").append(parsed.target).append(" HTTP/1.1\r\n")
                append("Host: ").append(host).append("\r\n")
                append("User-Agent: ").append(OneClickUnsubscribe.USER_AGENT).append("\r\n")
                append("Content-Type: ").append(OneClickUnsubscribe.CONTENT_TYPE).append("\r\n")
                append("Content-Length: ").append(OneClickUnsubscribe.ONE_CLICK_BODY_BYTES.size).append("\r\n")
                append("Connection: close\r\n\r\n")
            }.toByteArray(StandardCharsets.US_ASCII)

            wrapped.soTimeout = remainingMillis(deadlineNanos, ioTimeoutMs)
            val out = wrapped.outputStream
            out.write(requestHead)
            out.write(OneClickUnsubscribe.ONE_CLICK_BODY_BYTES)
            out.flush()

            val status = readFinalStatus(wrapped, deadlineNanos)
            return when {
                status in 200..299 -> UnsubscribeHttpResult(statusCode = status, host = host)
                status in 300..399 -> {
                    log.warning("一键退订拒绝跟随重定向：host=$host status=$status")
                    throw UnsubscribeUpstreamException(
                        host,
                        "拒绝跟随 HTTP $status 重定向",
                        statusCode = status,
                    )
                }
                else -> {
                    log.warning("一键退订上游返回非 2xx：host=$host status=$status")
                    throw UnsubscribeUpstreamException(
                        host,
                        "HTTP $status",
                        statusCode = status,
                    )
                }
            }
        } catch (e: UnsubscribeException) {
            throw e
        } catch (e: IOException) {
            throw mapIoFailure(e, host, verified = verified, timedOut = timedOut.get())
        } finally {
            watchdog.cancel(false)
            sslSocket?.let(::closeQuietly)
            closeQuietly(rawSocket)
        }
    }

    /**
     * 读最终状态行：跳过 1xx 临时响应（101 除外，与 httpcore 一致），状态行和被跳过的头块
     * 全部计入同一个 4KB 预算；拿到最终状态行即止，不读后面的响应头和响应体。
     */
    private fun readFinalStatus(socket: SSLSocket, deadlineNanos: Long): Int {
        val input = socket.inputStream
        val line = ByteArray(OneClickUnsubscribe.MAX_RESPONSE_BYTES)
        var consumed = 0

        // 读一行（含行尾 LF）到 line，返回长度；连接在行首就结束时返回 -1
        fun readLine(): Int {
            var length = 0
            while (true) {
                if (consumed >= OneClickUnsubscribe.MAX_RESPONSE_BYTES) {
                    throw IOException("Response head exceeds the read budget")
                }
                socket.soTimeout = remainingMillis(deadlineNanos, ioTimeoutMs)
                val next = input.read()
                if (next < 0) return if (length == 0) -1 else length
                consumed++
                line[length++] = next.toByte()
                if (next == '\n'.code) return length
            }
        }

        while (true) {
            val length = readLine()
            val status = if (length < 0) null else OneClickUnsubscribe.parseHttpStatusLine(line, length)
            if (status == null) throw IOException("Invalid HTTP status line")
            if (status !in 100..199 || status == 101) return status
            while (true) {
                val headerLength = readLine()
                if (headerLength < 0) throw IOException("Truncated interim response")
                val blank = headerLength == 1 || (headerLength == 2 && line[0] == '\r'.code.toByte())
                if (blank) break
            }
        }
    }

    /**
     * 按阶段把底层失败映射成和 Python 相同的原因：超时一律「请求超时」；握手与主机名校验之前，
     * TLS 失败是「TLS 证书或主机名校验失败」，连接被重置等套接字错误归为「无法直连」；
     * 校验通过之后的任何读写或协议错误都是「上游响应协议异常」。
     */
    private fun mapIoFailure(
        error: IOException,
        host: String,
        verified: Boolean,
        timedOut: Boolean,
    ): UnsubscribeException = when {
        timedOut || error is SocketTimeoutException || error.cause is SocketTimeoutException -> {
            log.warning("一键退订请求超时：host=$host")
            UnsubscribeTimeoutException(host, "请求超时")
        }
        verified -> {
            log.warning("一键退订 HTTP 协议交互失败：host=$host")
            UnsubscribeUpstreamException(host, "上游响应协议异常")
        }
        error is SSLException && error.cause !is SocketException -> {
            log.warning("一键退订 TLS 校验失败：host=$host")
            UnsubscribeUpstreamException(host, "TLS 证书或主机名校验失败")
        }
        else -> {
            log.warning("一键退订直连失败：host=$host")
            UnsubscribeUpstreamException(host, DIRECT_CONNECT_FAILURE)
        }
    }

    /**
     * 在守护线程里调用一次 [UnsubscribeDns]，最多等待 [timeoutMs] 毫秒。
     *
     * `InetAddress.getAllByName` 没有超时参数，递归解析器无响应时会一直阻塞；超时后不再等待也不重试，
     * 迟到的结果直接丢弃——整个请求仍然只解析一次。线程是守护线程，卡死的解析不会拖住进程退出。
     */
    private fun lookupWithTimeout(asciiHost: String, port: Int, timeoutMs: Int): List<InetSocketAddress> {
        val future = DNS_EXECUTOR.submit(Callable { dns.lookup(asciiHost, port) })
        try {
            return future.get(timeoutMs.toLong(), TimeUnit.MILLISECONDS)
        } catch (_: TimeoutException) {
            future.cancel(true)
            throw SocketTimeoutException("dns resolution timed out")
        } catch (_: InterruptedException) {
            future.cancel(true)
            Thread.currentThread().interrupt()
            throw SocketTimeoutException("dns resolution interrupted")
        } catch (e: ExecutionException) {
            when (val cause = e.cause) {
                is IOException -> throw cause
                is RuntimeException -> throw cause
                is Error -> throw cause
                else -> throw IOException("dns resolution failed")
            }
        }
    }

    private fun resolvePinnedTargets(asciiHost: String, port: Int, deadlineNanos: Long): List<InetSocketAddress> {
        val rawTargets = try {
            lookupWithTimeout(asciiHost, port, remainingMillis(deadlineNanos, dnsTimeoutMs))
        } catch (_: SocketTimeoutException) {
            throw UnsubscribeTimeoutException(asciiHost, "DNS 解析超时")
        } catch (_: UnknownHostException) {
            throw UnsubscribeUpstreamException(asciiHost, "DNS 解析失败")
        } catch (_: IOException) {
            throw UnsubscribeUpstreamException(asciiHost, "DNS 解析失败")
        }

        if (rawTargets.isEmpty()) {
            throw UnsubscribeUpstreamException(asciiHost, "DNS 解析无可用记录")
        }

        val out = ArrayList<InetSocketAddress>(rawTargets.size)
        val seenKeys = HashSet<String>(rawTargets.size * 2)
        for (sockAddr in rawTargets) {
            val addr = sockAddr.address
                ?: throw UnsubscribeUpstreamException(asciiHost, "DNS 解析无可用记录")
            if (!ipValidator(addr)) {
                throw UnsubscribeBlockedException(asciiHost, "解析到非公网或保留地址")
            }
            val connectAddr = if (addr is Inet6Address) {
                val mapped = OneClickUnsubscribe.unwrapIpv4MappedBytes(addr.address)
                if (mapped != null) InetAddress.getByAddress(mapped) else addr
            } else {
                addr
            }
            val resolvedPort = sockAddr.port
            val dedupeKey = "${connectAddr.hostAddress}:$resolvedPort"
            if (seenKeys.add(dedupeKey)) {
                out += InetSocketAddress(connectAddr, resolvedPort)
            }
        }
        if (out.isEmpty()) {
            throw UnsubscribeUpstreamException(asciiHost, "DNS 解析无可用记录")
        }
        return out
    }

    private fun connectPinnedSocket(
        host: String,
        targets: List<InetSocketAddress>,
        deadlineNanos: Long,
    ): Socket {
        var sawTimeout = false
        for (target in targets) {
            val socket = Socket(Proxy.NO_PROXY)
            try {
                socket.tcpNoDelay = true
                val budgetMs = remainingMillis(deadlineNanos, connectTimeoutMs)
                socket.connect(target, budgetMs)
                onTargetConnected?.invoke(target)
                return socket
            } catch (_: SocketTimeoutException) {
                try {
                    socket.close()
                } catch (_: IOException) {
                }
                sawTimeout = true
                if (nanoClock() >= deadlineNanos) break
            } catch (_: IOException) {
                try {
                    socket.close()
                } catch (_: IOException) {
                }
            }
        }
        if (sawTimeout) {
            log.warning("一键退订请求超时：host=$host")
            throw UnsubscribeTimeoutException(host, "请求超时")
        }
        log.warning("一键退订直连失败：host=$host")
        throw UnsubscribeUpstreamException(host, DIRECT_CONNECT_FAILURE)
    }

    private fun remainingMillis(deadlineNanos: Long, phaseCapMs: Int): Int {
        val remNanos = deadlineNanos - nanoClock()
        if (remNanos <= 0L) {
            throw SocketTimeoutException("unsubscribe total deadline exceeded")
        }
        val remMs = ((remNanos + 999_999L) / 1_000_000L).coerceAtLeast(1L)
        return minOf(remMs, phaseCapMs.toLong()).toInt()
    }

    private fun closeQuietly(socket: Socket) {
        try {
            socket.close()
        } catch (_: IOException) {
        }
    }

    private companion object {
        /** 与 Python 一致的直连失败原因（提示代理取舍，只含主机、不含令牌）。 */
        const val DIRECT_CONNECT_FAILURE: String =
            "无法直连目标服务器（安全策略已绕过系统代理直连固定公网 IP；" +
                "若当前网络必须经代理出站，请在外部浏览器打开退订链接）"

        /** DNS 解析线程：按需创建的守护线程，空闲 60 秒回收；卡死的解析不会阻止进程退出。 */
        val DNS_EXECUTOR: ExecutorService by lazy {
            Executors.newCachedThreadPool { runnable ->
                Thread(runnable, "mailhub-unsubscribe-dns").apply { isDaemon = true }
            }
        }

        /** 总截止时间看门狗：单个守护线程，取消的任务立即移出队列。 */
        val DEADLINE_WATCHDOG: ScheduledThreadPoolExecutor by lazy {
            ScheduledThreadPoolExecutor(1) { runnable ->
                Thread(runnable, "mailhub-unsubscribe-deadline").apply { isDaemon = true }
            }.apply { removeOnCancelPolicy = true }
        }
    }
}

data class ThrottleVerdict(
    val allowed: Boolean,
    val inProgress: Boolean = false,
    val retryAfter: Int = 0,
    val reason: String = "",
)

/** 单封并发互斥、失败后 10 秒冷却与全局每 60 秒最多 10 次限流（对齐 `unsubscribe.UnsubscribeThrottle`）。 */
class UnsubscribeThrottle(
    private val clock: Clock = SystemClock,
    private val maxRequests: Int = OneClickUnsubscribe.GLOBAL_MAX_REQUESTS,
    private val windowSeconds: Double = OneClickUnsubscribe.GLOBAL_WINDOW_SECONDS,
    private val failureCooldownSeconds: Double = OneClickUnsubscribe.FAILURE_COOLDOWN_SECONDS,
) {
    private val lock = Any()
    private val inflight = HashSet<Long>()
    private val recentTs = ArrayList<Double>()
    private val cooldownUntil = HashMap<Long, Double>()

    /** 先于幂等判断检查占用，覆盖网络完成到成功状态落库之间的竞态窗口。 */
    fun isInProgress(msgId: Long): Boolean = synchronized(lock) { msgId in inflight }

    fun begin(msgId: Long): ThrottleVerdict {
        val now = clock.now()
        synchronized(lock) {
            if (msgId in inflight) {
                return ThrottleVerdict(
                    allowed = false,
                    inProgress = true,
                    reason = "该邮件正在执行退订请求，请勿重复提交",
                )
            }

            val cutoff = now - windowSeconds
            recentTs.removeAll { it <= cutoff }
            val expired = cooldownUntil.entries.filter { it.value <= now }.map { it.key }
            for (id in expired) {
                cooldownUntil.remove(id)
            }

            val until = cooldownUntil[msgId] ?: 0.0
            if (until > now) {
                val wait = maxOf(1, ceil(until - now).toInt())
                return ThrottleVerdict(
                    allowed = false,
                    retryAfter = wait,
                    reason = "该邮件刚刚退订失败，请 $wait 秒后再试",
                )
            }

            if (recentTs.size >= maxRequests) {
                val oldest = recentTs.first()
                val wait = maxOf(1, ceil((oldest + windowSeconds) - now).toInt())
                return ThrottleVerdict(
                    allowed = false,
                    retryAfter = wait,
                    reason = "退订请求过于频繁，请 $wait 秒后再试",
                )
            }

            inflight.add(msgId)
            recentTs.add(now)
            return ThrottleVerdict(allowed = true)
        }
    }

    fun finish(msgId: Long, recordCooldown: Boolean) {
        val now = clock.now()
        synchronized(lock) {
            inflight.remove(msgId)
            if (recordCooldown) {
                cooldownUntil[msgId] = now + failureCooldownSeconds
            } else {
                cooldownUntil.remove(msgId)
            }
        }
    }

    fun reset() {
        synchronized(lock) {
            inflight.clear()
            recentTs.clear()
            cooldownUntil.clear()
        }
    }
}
