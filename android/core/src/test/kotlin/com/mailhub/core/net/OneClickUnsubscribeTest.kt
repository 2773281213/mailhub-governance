package com.mailhub.core.net

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.Inet6Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.nio.charset.StandardCharsets
import java.util.concurrent.atomic.AtomicInteger

/**
 * [OneClickUnsubscribe] 的纯逻辑测试（不建立网络连接，可在设备上回放）。
 *
 * 网段边界、URL 校验与退订头分类和 Python 的逐条对齐由 [UnsubscribeNetGoldenTest] 覆盖；
 * 真实 TLS 握手 / SNI / SAN / 超时 / 代理的端到端测试在 `src/jvmTest` 的 OneClickUnsubscribeTlsTest。
 */
class OneClickUnsubscribeTest {

    @Test
    fun whitespaceMatchesPythonStrIsspaceForEveryCodePoint() {
        // 由 Python 3.13.3（Unicode 15.1）`[c for c in range(0x110000) if chr(c).isspace()]` 得出
        val python = buildSet {
            addAll(0x09..0x0D)
            addAll(0x1C..0x20)
            add(0x85)
            add(0xA0)
            add(0x1680)
            addAll(0x2000..0x200A)
            addAll(listOf(0x2028, 0x2029, 0x202F, 0x205F, 0x3000))
        }
        val mismatches = (0..0x10FFFF).filter { OneClickUnsubscribe.isPythonSpace(it) != (it in python) }
        assertEquals("与 Python isspace 不一致的码点：${mismatches.take(20).map { "U+%04X".format(it) }}", 0, mismatches.size)
    }

    @Test
    fun schemePrefixIsComparedAsAsciiOnly() {
        // ſ（U+017F）与 ı（U+0131）在 Unicode 忽略大小写下等于 s / i，但 Python 的 lower() 不会把它们变成 ASCII
        val (kind, target) = OneClickUnsubscribe.parseUnsubscribeHeaders(
            listOf("<httpſ://list.shop.example/u?t=1>, <maılto:x@shop.example>, <mailto:leave@shop.example>"),
            listOf("List-Unsubscribe=One-Click"),
        )
        assertEquals("mailto" to "mailto:leave@shop.example", kind to target)
        assertEquals("", OneClickUnsubscribe.extractAsciiHost("httpſ://list.shop.example/u"))
        assertEquals("list.shop.example", OneClickUnsubscribe.extractAsciiHost("HtTpS://List.Shop.Example/u"))
    }

    @Test
    fun ipLiteralHostsInEveryNotationAreRejected() {
        val rejected = listOf(
            "https://1.2.3.4/u", "https://127.1/u", "https://2130706433/u", "https://0x7f000001/u",
            "https://0x7f.0.0.1/u", "https://0177.0.0.1/u", "https://1.0x/u", "https://127.0.0.0X/u",
            "https://[::1]/u", "https://[::ffff:127.0.0.1]/u", "https://user@list.shop.example/u",
            "https://list.shop.example:8443/u", "http://list.shop.example/u",
        )
        for (url in rejected) {
            assertEquals("必须拒绝 $url", "", OneClickUnsubscribe.extractAsciiHost(url))
        }
        assertEquals("a.0xg", OneClickUnsubscribe.extractAsciiHost("https://a.0xg/u"))
    }

    @Test
    fun invalidUrlErrorsNeverEchoTheToken() {
        for (url in listOf("https://1.2.3.4/u?token=secret-a", "https://list.shop.example/a b?token=secret-b")) {
            try {
                OneClickUnsubscribe.validateOneClickUrl(url)
                throw AssertionError("应拒绝 $url")
            } catch (error: UnsubscribeInvalidUrlException) {
                assertFalse(error.message.orEmpty().contains("secret"))
                assertEquals("", error.host)
            }
        }
    }

    @Test
    fun mixedPublicAndPrivateDnsAnswersRejectTheWholeSetAfterOneLookup() {
        val calls = AtomicInteger()
        val connects = AtomicInteger()
        val dns = UnsubscribeDns { _, _ ->
            calls.incrementAndGet()
            listOf(
                InetSocketAddress(InetAddress.getByAddress(byteArrayOf(8, 8, 8, 8)), 443),
                InetSocketAddress(InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1)), 443),
            )
        }
        val transport = OneClickUnsubscribeTransport(dns = dns, onTargetConnected = { connects.incrementAndGet() })
        try {
            transport.execute("https://list.shop.example/unsub?token=private-answer")
            throw AssertionError("混入非公网地址时必须整批拒绝")
        } catch (error: UnsubscribeBlockedException) {
            assertEquals("list.shop.example", error.host)
            assertFalse(error.message.orEmpty().contains("private-answer"))
        }
        assertEquals("一键退订 DNS 只解析一次", 1, calls.get())
        assertEquals("拦截发生在任何连接之前", 0, connects.get())
    }

    @Test
    fun dnsFailuresMapToTokenFreeUpstreamOrTimeoutErrors() {
        val empty = OneClickUnsubscribeTransport(dns = { _, _ -> emptyList() })
        try {
            empty.execute("https://list.shop.example/u?token=t1")
            throw AssertionError("空解析结果必须失败")
        } catch (error: UnsubscribeUpstreamException) {
            assertEquals("DNS 解析无可用记录", error.reason)
        }
        val timeout = OneClickUnsubscribeTransport(dns = { _, _ -> throw java.net.SocketTimeoutException("x") })
        try {
            timeout.execute("https://list.shop.example/u?token=t2")
            throw AssertionError("DNS 超时必须失败")
        } catch (error: UnsubscribeTimeoutException) {
            assertEquals("DNS 解析超时", error.reason)
        }
    }

    @Test
    fun hungDnsLookupTimesOutWithinBudgetAndResolvesOnce() {
        val calls = AtomicInteger()
        val release = java.util.concurrent.CountDownLatch(1)
        val transport = OneClickUnsubscribeTransport(
            dns = { _, _ ->
                calls.incrementAndGet()
                release.await(5, java.util.concurrent.TimeUnit.SECONDS)
                listOf(InetSocketAddress(InetAddress.getByAddress(byteArrayOf(93, -72, -40, 34)), 443))
            },
            dnsTimeoutMs = 200,
        )
        val started = System.nanoTime()
        try {
            transport.execute("https://list.shop.example/u?token=hung-dns")
            throw AssertionError("DNS 卡死时必须按超时失败")
        } catch (error: UnsubscribeTimeoutException) {
            assertEquals("DNS 解析超时", error.reason)
            assertFalse(error.message.orEmpty().contains("hung-dns"))
        } finally {
            release.countDown()
        }
        val elapsedMs = (System.nanoTime() - started) / 1_000_000
        assertTrue("应在 DNS 超时附近返回，实际 ${elapsedMs}ms", elapsedMs < 2_000)
        assertEquals("超时后不重试，只解析一次", 1, calls.get())
    }

    @Test
    fun dnsTimeoutIsCappedByTheTotalDeadline() {
        val release = java.util.concurrent.CountDownLatch(1)
        val transport = OneClickUnsubscribeTransport(
            dns = { _, _ ->
                release.await(5, java.util.concurrent.TimeUnit.SECONDS)
                emptyList()
            },
            dnsTimeoutMs = 5_000,
            totalTimeoutMs = 200,
        )
        val started = System.nanoTime()
        try {
            transport.execute("https://list.shop.example/u")
            throw AssertionError("总时限先到时必须按超时失败")
        } catch (error: UnsubscribeTimeoutException) {
            assertEquals("DNS 解析超时", error.reason)
        } finally {
            release.countDown()
        }
        assertTrue((System.nanoTime() - started) / 1_000_000 < 2_000)
    }

    @Test
    fun nat64WellKnownPrefixIsJudgedByTheEmbeddedIpv4() {
        fun nat64(a: Int, b: Int, c: Int, d: Int): InetAddress = InetAddress.getByAddress(
            byteArrayOf(0, 0x64, 0xFF.toByte(), 0x9B.toByte(), 0, 0, 0, 0, 0, 0, 0, 0,
                a.toByte(), b.toByte(), c.toByte(), d.toByte()),
        )
        assertTrue(OneClickUnsubscribe.isPublicInetAddress(nat64(93, 184, 216, 34)))
        assertTrue(OneClickUnsubscribe.isPublicInetAddress(nat64(8, 8, 8, 8)))
        for (blocked in listOf(listOf(127, 0, 0, 1), listOf(10, 0, 0, 1), listOf(169, 254, 169, 254),
            listOf(100, 64, 0, 1), listOf(192, 168, 1, 1), listOf(0, 0, 0, 0), listOf(224, 0, 0, 1))) {
            assertFalse("内嵌 $blocked 必须拒绝",
                OneClickUnsubscribe.isPublicInetAddress(nat64(blocked[0], blocked[1], blocked[2], blocked[3])))
        }
        // 本地 NAT64 前缀 64:ff9b:1::/48 映射方式不定，内嵌公网也整段拒绝
        val localUse = InetAddress.getByAddress(
            byteArrayOf(0, 0x64, 0xFF.toByte(), 0x9B.toByte(), 0, 1, 0, 0, 0, 0, 0, 0, 8, 8, 8, 8),
        )
        assertFalse(OneClickUnsubscribe.isPublicInetAddress(localUse))
    }

    @Test
    fun dns64MixedAnswersStillRejectTheWholeSet() {
        val connects = AtomicInteger()
        fun nat64(d: ByteArray) = InetAddress.getByAddress(
            byteArrayOf(0, 0x64, 0xFF.toByte(), 0x9B.toByte(), 0, 0, 0, 0, 0, 0, 0, 0) + d,
        )
        val transport = OneClickUnsubscribeTransport(
            dns = { _, _ ->
                listOf(
                    InetSocketAddress(nat64(byteArrayOf(93, -72, -40, 34)), 443),
                    InetSocketAddress(nat64(byteArrayOf(127, 0, 0, 1)), 443),
                )
            },
            onTargetConnected = { connects.incrementAndGet() },
        )
        try {
            transport.execute("https://list.shop.example/u")
            throw AssertionError("内嵌私网的合成地址必须整批拒绝")
        } catch (error: UnsubscribeBlockedException) {
            assertEquals("list.shop.example", error.host)
        }
        assertEquals(0, connects.get())
    }

    @Test
    fun scopedAndMappedIpv6AnswersAreClassifiedLikePython() {
        val linkLocalScoped = Inet6Address.getByAddress(
            null,
            byteArrayOf(-2, -128, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1),
            1,
        )
        assertFalse(OneClickUnsubscribe.isPublicInetAddress(linkLocalScoped))
        val publicScoped = Inet6Address.getByAddress(
            null,
            byteArrayOf(0x20, 0x01, 0x48, 0x60, 0x48, 0x60, 0, 0, 0, 0, 0, 0, 0, 0, -120, -120),
            3,
        )
        assertFalse("带 scope 的地址与 Python 一样按非公网处理", OneClickUnsubscribe.isPublicInetAddress(publicScoped))
        val mappedPublic = Inet6Address.getByAddress(
            null,
            byteArrayOf(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, -1, -1, 8, 8, 8, 8),
            null as java.net.NetworkInterface?,
        )
        assertTrue(OneClickUnsubscribe.isPublicInetAddress(mappedPublic))
        val mappedPrivate = Inet6Address.getByAddress(
            null,
            byteArrayOf(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, -1, -1, 10, 0, 0, 1),
            null as java.net.NetworkInterface?,
        )
        assertFalse(OneClickUnsubscribe.isPublicInetAddress(mappedPrivate))
    }

    @Test
    fun statusLineParserAcceptsOnlyWellFormedHttp1Lines() {
        fun parse(text: String): Int? {
            val bytes = text.toByteArray(StandardCharsets.ISO_8859_1)
            return OneClickUnsubscribe.parseHttpStatusLine(bytes, bytes.size)
        }
        assertEquals(204, parse("HTTP/1.1 204 No Content\r\n"))
        assertEquals(200, parse("HTTP/1.0 200\r\n"))
        assertEquals(302, parse("HTTP/1.1 302 Found\n"))
        assertNull(parse("HTTP/2 200\r\n"))
        assertNull(parse("HTTP/1.1 20 OK\r\n"))
        assertNull(parse("HTTP/1.1 200 OK"))
        // 原因短语允许 obs-text 与较长文本（与 h11 一致），整体长度由读取端的 4KB 预算约束
        assertEquals(200, parse("HTTP/1.1 200 é\r\n"))
        assertEquals(200, parse("HTTP/1.1 200 " + "x".repeat(300) + "\r\n"))
        assertNull(parse("HTTP/1.1 200 O\u0001K\r\n"))
        assertNull(parse("HTTP/1.1 200 O\u007fK\r\n"))
        assertNull(parse("\r\nHTTP/1.1 200 OK\r\n"))
    }
}
